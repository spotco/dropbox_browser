from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
import threading
import time
from typing import Any, BinaryIO, Callable
from urllib.parse import quote


@dataclass(frozen=True)
class ByteRange:
    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start + 1


@dataclass(frozen=True)
class StreamPlan:
    status: HTTPStatus
    start: int
    end: int
    length: int
    file_size: int
    is_partial: bool


@dataclass(frozen=True)
class StreamCopyThrottleDecision:
    cancel: bool = False
    sleep_seconds: float = 0.0
    throttle_mode: str = "unthrottled"
    ahead_seconds: float | None = None


@dataclass(frozen=True)
class StreamCopyStats:
    bytes_copied: int
    sleep_seconds_total: float
    decision_samples: int
    last_throttle_mode: str
    last_ahead_seconds: float | None


class RangeNotSatisfiable(ValueError):
    """Raised when a syntactically valid Range header cannot fit the file."""


class StreamCopyCancelled(Exception):
    """Raised when a controlled stream copy is cancelled by the caller."""

    def __init__(self, decision: StreamCopyThrottleDecision):
        super().__init__(decision.throttle_mode)
        self.decision = decision


def stream_headers(
    plan: StreamPlan,
    *,
    content_type: str,
    disposition: str,
    filename: str,
) -> list[tuple[str, str]]:
    headers = [
        ("Content-Type", content_type),
        ("Content-Disposition", content_disposition(disposition, filename)),
        ("Accept-Ranges", "bytes"),
        ("Content-Length", str(plan.length)),
    ]
    if plan.is_partial:
        headers.append(("Content-Range", content_range(plan)))
    return headers


def unsatisfiable_range_headers(file_size: int) -> list[tuple[str, str]]:
    return [
        ("Content-Range", f"bytes */{file_size}"),
        ("Content-Length", "0"),
        ("Accept-Ranges", "bytes"),
    ]


def content_range(plan: StreamPlan) -> str:
    return f"bytes {plan.start}-{plan.end}/{plan.file_size}"


def content_disposition(disposition: str, filename: str) -> str:
    safe_disposition = "attachment" if disposition == "attachment" else "inline"
    fallback = filename.encode("ascii", "replace").decode("ascii")
    fallback = "".join("_" if ord(ch) < 32 or ch in {'"', "\\"} else ch for ch in fallback).strip()
    if not fallback:
        fallback = "download"
    return f'{safe_disposition}; filename="{fallback}"; filename*=UTF-8\'\'{quote(filename)}'


def is_client_disconnect(exc: BaseException) -> bool:
    return isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError))


def plan_stream(range_header: str | None, file_size: int) -> StreamPlan:
    byte_range = parse_byte_range(range_header, file_size)
    if byte_range is None:
        return StreamPlan(
            status=HTTPStatus.OK,
            start=0,
            end=max(file_size - 1, 0),
            length=file_size,
            file_size=file_size,
            is_partial=False,
        )
    return StreamPlan(
        status=HTTPStatus.PARTIAL_CONTENT,
        start=byte_range.start,
        end=byte_range.end,
        length=byte_range.length,
        file_size=file_size,
        is_partial=True,
    )


class StallGuardedReader:
    """Stream reader wrapper with first-byte timing and a single-thread idle stall watchdog.

    Only counts time spent actively blocked inside ``handle.read()`` so intentional
    inter-read throttle sleeps (such as HLS read-ahead pacing) never trigger a false stall.
    """

    def __init__(
        self,
        handle: Any,
        *,
        started_at: float | None = None,
        on_first_read: Callable[[], None] | None = None,
        idle_timeout: float | None = None,
        on_stall: Callable[[], None] | None = None,
    ) -> None:
        self._handle = handle
        self._started_at = time.monotonic() if started_at is None else float(started_at)
        self._on_first_read = on_first_read
        self._idle_timeout = float(idle_timeout) if idle_timeout is not None and idle_timeout > 0 else None
        self._on_stall = on_stall
        self._first_read_notified = False
        self.stalled = False
        self.first_byte_elapsed_ms: float | None = None
        self.bytes_read = 0

        self._lock = threading.Lock()
        self._read_started_at: float | None = None
        self._closed_event = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        if self._idle_timeout is not None and self._on_stall is not None:
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop,
                daemon=True,
                name="stream-stall-watchdog",
            )
            self._watchdog_thread.start()

    def _watchdog_loop(self) -> None:
        assert self._idle_timeout is not None
        poll_interval = min(0.5, max(0.05, self._idle_timeout / 4.0))
        while not self._closed_event.wait(poll_interval):
            trigger = False
            with self._lock:
                if self._read_started_at is not None and not self.stalled:
                    if (time.monotonic() - self._read_started_at) >= self._idle_timeout:
                        self.stalled = True
                        trigger = True
            if trigger and self._on_stall is not None:
                try:
                    self._on_stall()
                except Exception:
                    pass
                return

    def read(self, size: int = -1):
        if self._watchdog_thread is not None:
            with self._lock:
                self._read_started_at = time.monotonic()
        read1 = getattr(self._handle, "read1", None)
        try:
            if callable(read1) and size > 0:
                chunk = read1(size)
            else:
                chunk = self._handle.read(size)
        finally:
            if self._watchdog_thread is not None:
                with self._lock:
                    self._read_started_at = None
        if not self._first_read_notified:
            self._first_read_notified = True
            if self._on_first_read is not None:
                self._on_first_read()
        if self.stalled and not chunk:
            raise TimeoutError(f"Remote stream stalled with no data for {self._idle_timeout or 0.0:.1f}s")
        if chunk:
            self.bytes_read += len(chunk)
            if self.first_byte_elapsed_ms is None:
                self.first_byte_elapsed_ms = round((time.monotonic() - self._started_at) * 1000, 3)
        return chunk

    def close(self) -> None:
        self._closed_event.set()
        self._handle.close()


def copy_exact(src: BinaryIO, dst: BinaryIO, count: int, buffer_size: int = 1024 * 1024) -> None:
    remaining = count
    while remaining > 0:
        chunk = src.read(min(buffer_size, remaining))
        if not chunk:
            break
        dst.write(chunk)
        remaining -= len(chunk)


def copy_exact_with_throttle(
    src: BinaryIO,
    dst: BinaryIO,
    count: int,
    *,
    decision_fn: Callable[[], StreamCopyThrottleDecision],
    sleep_fn: Callable[[float], None] = time.sleep,
    buffer_size: int = 1024 * 1024,
) -> StreamCopyStats:
    remaining = count
    bytes_copied = 0
    bytes_since_throttle = 0
    need_initial_decision = True
    last_decision_at = time.monotonic()
    sleep_seconds_total = 0.0
    decision_samples = 0
    last_throttle_mode = "unthrottled"
    last_ahead_seconds: float | None = None
    quantum = max(1, int(buffer_size))
    while remaining > 0:
        now = time.monotonic()
        if need_initial_decision or bytes_since_throttle >= quantum:
            decision = decision_fn()
            decision_samples += 1
            last_decision_at = now
            last_throttle_mode = str(decision.throttle_mode or "unthrottled")
            last_ahead_seconds = decision.ahead_seconds
            if decision.cancel:
                raise StreamCopyCancelled(decision)
            sleep_seconds = max(0.0, float(decision.sleep_seconds or 0.0))
            if sleep_seconds > 0:
                sleep_fn(sleep_seconds)
                sleep_seconds_total += sleep_seconds
            if last_throttle_mode == "pause_input" and sleep_seconds > 0:
                # Stay paused without advancing another byte quantum while the
                # encoder is at or above the max ahead-buffer watermark.
                need_initial_decision = True
                continue
            if need_initial_decision:
                need_initial_decision = False
                bytes_since_throttle = 0
            else:
                bytes_since_throttle -= quantum
        elif (now - last_decision_at) >= 0.5:
            # Stay responsive to cancellation on slow links without sleeping
            # again until a full byte quantum has been transferred.
            decision = decision_fn()
            decision_samples += 1
            last_decision_at = now
            last_throttle_mode = str(decision.throttle_mode or "unthrottled")
            last_ahead_seconds = decision.ahead_seconds
            if decision.cancel:
                raise StreamCopyCancelled(decision)
        chunk = src.read(min(quantum, remaining))
        if not chunk:
            break
        dst.write(chunk)
        chunk_len = len(chunk)
        remaining -= chunk_len
        bytes_copied += chunk_len
        bytes_since_throttle += chunk_len
    return StreamCopyStats(
        bytes_copied=bytes_copied,
        sleep_seconds_total=sleep_seconds_total,
        decision_samples=decision_samples,
        last_throttle_mode=last_throttle_mode,
        last_ahead_seconds=last_ahead_seconds,
    )


def copy_file_range(src: BinaryIO, dst: BinaryIO, plan: StreamPlan) -> None:
    src.seek(plan.start)
    copy_exact(src, dst, plan.length)


def parse_byte_range(range_header: str | None, file_size: int) -> ByteRange | None:
    """Parse a single HTTP bytes range against a known file size.

    Returns None when the header is absent or is not a single bytes range. Raises
    RangeNotSatisfiable for valid bytes ranges that do not overlap the file.
    """
    if range_header is None:
        return None
    value = range_header.strip()
    unit, separator, spec = value.partition("=")
    if separator != "=" or unit.strip().lower() != "bytes":
        return None
    spec = spec.strip()
    if "," in spec or "-" not in spec:
        return None

    first, last = (part.strip() for part in spec.split("-", 1))
    if not first and not last:
        return None
    if file_size < 0:
        raise ValueError("file_size must be non-negative")
    if file_size == 0:
        raise RangeNotSatisfiable("empty file has no satisfiable byte ranges")

    if first:
        if not first.isdecimal() or (last and not last.isdecimal()):
            return None
        start = int(first)
        end = int(last) if last else file_size - 1
        if start >= file_size:
            raise RangeNotSatisfiable("range starts beyond end of file")
        if end < start:
            raise RangeNotSatisfiable("range end precedes start")
        return ByteRange(start, min(end, file_size - 1))

    if not last.isdecimal():
        return None
    suffix_length = int(last)
    if suffix_length <= 0:
        raise RangeNotSatisfiable("suffix range length must be positive")
    if suffix_length >= file_size:
        return ByteRange(0, file_size - 1)
    return ByteRange(file_size - suffix_length, file_size - 1)
