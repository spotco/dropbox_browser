"""Bounded in-memory byte-range cache for remote `/file` streams.

Containers such as OpenDML AVI (`indx` superindexes) cause `ffprobe` and
`ffmpeg` to issue dozens of tiny back-and-forth HTTP `Range` seeks across the
file header and paired stream sub-indexes before decoding a single frame.
Because `rclone serve http` runs with `--vfs-cache-mode off` (and `rclone cat`
is one subprocess per range), each seek would otherwise trigger a fresh remote
round trip.

This module caches bounded byte-range windows keyed by immutable
``(rclone_target, source_version, file_size)`` tuples so repeated seeks within
already-fetched windows (and across `probe` -> `session` -> mid-file seeks)
are served directly from RAM without extra upstream requests.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import io
import threading
import time
from typing import Any, Callable

DEFAULT_RANGE_CACHE_WINDOW_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_RANGE_CACHE_MAX_TOTAL_BYTES = 32 * 1024 * 1024  # 32 MiB
DEFAULT_RANGE_CACHE_TTL_SECONDS = 300.0
DEFAULT_RANGE_CACHE_PREFETCH_DRAIN_SECONDS = 0.35
# Serve cached prefix in 64 KiB steps so loopback TCP backpressure naturally
# detects early client disconnects before opening an unnecessary upstream tail.
CACHED_PREFIX_READ_STEP_BYTES = 64 * 1024

RangeCacheKey = tuple[str, str, int]


@dataclass
class _CachedWindow:
    key: RangeCacheKey
    start: int
    data: bytes
    stored_at: float

    @property
    def end(self) -> int:
        return self.start + len(self.data)


class RemoteRangeCache:
    """Thread-safe bounded LRU cache of immutable remote byte-range windows."""

    def __init__(
        self,
        *,
        window_bytes: int = DEFAULT_RANGE_CACHE_WINDOW_BYTES,
        max_total_bytes: int = DEFAULT_RANGE_CACHE_MAX_TOTAL_BYTES,
        ttl_seconds: float = DEFAULT_RANGE_CACHE_TTL_SECONDS,
    ) -> None:
        self.window_bytes = max(64 * 1024, int(window_bytes))
        self.max_total_bytes = max(self.window_bytes, int(max_total_bytes))
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._lru: OrderedDict[tuple[RangeCacheKey, int], _CachedWindow] = OrderedDict()
        self._by_key: dict[RangeCacheKey, dict[int, _CachedWindow]] = {}
        self._total_bytes = 0

    def _remove_locked(self, entry_id: tuple[RangeCacheKey, int]) -> None:
        win = self._lru.pop(entry_id, None)
        if win is None:
            return
        self._total_bytes = max(0, self._total_bytes - len(win.data))
        key_map = self._by_key.get(win.key)
        if key_map is not None:
            key_map.pop(win.start, None)
            if not key_map:
                self._by_key.pop(win.key, None)

    def _prune_expired_for_key_locked(self, key: RangeCacheKey, now: float) -> None:
        key_map = self._by_key.get(key)
        if not key_map:
            return
        expired_starts = [
            start
            for start, win in key_map.items()
            if (now - win.stored_at) >= self.ttl_seconds
        ]
        for start in expired_starts:
            self._remove_locked((key, start))

    def get_slice(self, key: RangeCacheKey, offset: int, length: int) -> bytes | None:
        """Return the longest cached prefix starting at ``offset`` (up to ``length``)."""
        if length <= 0 or offset < 0:
            return None
        now = time.monotonic()
        with self._lock:
            self._prune_expired_for_key_locked(key, now)
            key_map = self._by_key.get(key)
            if not key_map:
                return None
            best: _CachedWindow | None = None
            best_end = -1
            for win in key_map.values():
                if win.start <= offset < win.end and win.end > best_end:
                    best = win
                    best_end = win.end
            if best is None:
                return None
            entry_id = (key, best.start)
            if entry_id in self._lru:
                self._lru.move_to_end(entry_id)
            rel_start = offset - best.start
            rel_end = min(len(best.data), rel_start + length)
            return best.data[rel_start:rel_end]

    def put_window(self, key: RangeCacheKey, start_offset: int, data: bytes) -> None:
        """Store a contiguous byte window starting at ``start_offset``."""
        if start_offset < 0 or not data:
            return
        payload = bytes(data[: self.window_bytes])
        if not payload:
            return
        new_end = start_offset + len(payload)
        now = time.monotonic()
        with self._lock:
            self._prune_expired_for_key_locked(key, now)
            key_map = self._by_key.get(key)
            if key_map:
                subsumed_starts: list[int] = []
                for existing in key_map.values():
                    if existing.start <= start_offset and existing.end >= new_end:
                        # Existing non-expired window already covers this range.
                        entry_id = (key, existing.start)
                        if entry_id in self._lru:
                            self._lru.move_to_end(entry_id)
                        return
                    if existing.start >= start_offset and existing.end <= new_end:
                        subsumed_starts.append(existing.start)
                for old_start in subsumed_starts:
                    self._remove_locked((key, old_start))

            entry_id = (key, start_offset)
            if entry_id in self._lru:
                self._remove_locked(entry_id)
            win = _CachedWindow(key=key, start=start_offset, data=payload, stored_at=now)
            self._lru[entry_id] = win
            self._by_key.setdefault(key, {})[start_offset] = win
            self._total_bytes += len(payload)
            while self._total_bytes > self.max_total_bytes and self._lru:
                oldest_id = next(iter(self._lru))
                self._remove_locked(oldest_id)

    def invalidate_target(self, rclone_target: str) -> None:
        with self._lock:
            to_remove = [eid for eid in self._lru if eid[0][0] == rclone_target]
            for eid in to_remove:
                self._remove_locked(eid)

    def invalidate_prefix(self, target_prefix: str) -> None:
        prefix = str(target_prefix or "")
        if not prefix:
            return
        with self._lock:
            if prefix.endswith(":"):
                to_remove = [eid for eid in self._lru if eid[0][0].startswith(prefix)]
            else:
                slash_prefix = prefix.rstrip("/") + "/"
                to_remove = [
                    eid
                    for eid in self._lru
                    if eid[0][0] == prefix or eid[0][0].startswith(slash_prefix)
                ]
            for eid in to_remove:
                self._remove_locked(eid)

    def clear(self) -> None:
        with self._lock:
            self._lru.clear()
            self._by_key.clear()
            self._total_bytes = 0

    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes


def _is_in_memory_stream(handle: Any) -> bool:
    if isinstance(handle, (io.BytesIO, io.BufferedIOBase)):
        return isinstance(handle, io.BytesIO)
    return not callable(getattr(handle, "fileno", None))


class RangeCacheCaptureReader:
    """Tee wrapper that captures the leading ``max_capture_bytes`` read from a stream."""

    def __init__(
        self,
        src: Any,
        *,
        max_capture_bytes: int,
        expected_length: int,
        can_drain: bool = False,
        set_read_timeout: Callable[[float], bool] | None = None,
    ) -> None:
        self._src = src
        self._max_capture_bytes = max(0, min(int(max_capture_bytes), max(0, int(expected_length))))
        self._can_drain = bool(can_drain)
        self._set_read_timeout = set_read_timeout
        self._buf = bytearray()
        self._eof = False

    @property
    def captured_length(self) -> int:
        return len(self._buf)

    def captured_bytes(self) -> bytes:
        return bytes(self._buf)

    def read(self, size: int = -1) -> bytes:
        chunk = self._src.read(size)
        if not chunk:
            self._eof = True
            return chunk
        remaining_cap = self._max_capture_bytes - len(self._buf)
        if remaining_cap > 0:
            self._buf.extend(chunk[:remaining_cap])
        return chunk

    def drain_for_cache(
        self,
        *,
        max_seconds: float = DEFAULT_RANGE_CACHE_PREFETCH_DRAIN_SECONDS,
    ) -> None:
        """Top up the leading capture window from an already-open healthy stream.

        Called only on early client disconnect so adjacent container index
        structures (such as paired OpenDML AVI ``ix00``/``ix01`` chunks) are
        cached from the upstream fetch that is already in flight.
        """
        if not self._can_drain or self._eof or max_seconds <= 0:
            return
        if len(self._buf) >= self._max_capture_bytes:
            return
        if getattr(self._src, "stalled", False):
            return
        deadline = time.monotonic() + float(max_seconds)
        while len(self._buf) < self._max_capture_bytes:
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0.01:
                break
            if self._set_read_timeout is not None:
                if not self._set_read_timeout(remaining_time):
                    break
            want = min(65536, self._max_capture_bytes - len(self._buf))
            try:
                chunk = self._src.read(want)
            except Exception:
                break
            if not chunk:
                self._eof = True
                break
            self._buf.extend(chunk[: self._max_capture_bytes - len(self._buf)])

    def close(self) -> None:
        self._src.close()


class LazyCachedRangeReader:
    """Serves a cached prefix from RAM and opens an upstream tail only if needed."""

    def __init__(
        self,
        cached_prefix: bytes,
        *,
        tail_offset: int,
        tail_length: int,
        open_tail_fn: Callable[[int, int], Any] | None,
        prefix_step_bytes: int = CACHED_PREFIX_READ_STEP_BYTES,
    ) -> None:
        self._prefix = memoryview(cached_prefix)
        self._prefix_pos = 0
        self._prefix_step = max(4096, int(prefix_step_bytes))
        self._tail_offset = int(tail_offset)
        self._tail_length = max(0, int(tail_length))
        self._open_tail_fn = open_tail_fn
        self._tail_reader: Any = None
        self.tail_opened = False
        self.bytes_read = 0
        self.first_byte_elapsed_ms: float | None = 0.0

    def read(self, size: int = -1) -> bytes:
        if self._prefix_pos < len(self._prefix):
            avail = len(self._prefix) - self._prefix_pos
            take = min(avail, self._prefix_step)
            if size > 0:
                take = min(take, size)
            chunk = self._prefix[self._prefix_pos : self._prefix_pos + take].tobytes()
            self._prefix_pos += len(chunk)
            self.bytes_read += len(chunk)
            return chunk
        if self._tail_length <= 0 or self._open_tail_fn is None:
            return b""
        if not self.tail_opened:
            self.tail_opened = True
            self._tail_reader = self._open_tail_fn(self._tail_offset, self._tail_length)
        if self._tail_reader is None:
            return b""
        chunk = self._tail_reader.read(size)
        if chunk:
            self.bytes_read += len(chunk)
        return chunk

    def close(self) -> None:
        if self._tail_reader is not None:
            try:
                self._tail_reader.close()
            except Exception:
                pass


def stream_supports_bounded_drain(http_stream: Any, raw_stdout: Any) -> tuple[bool, Callable[[float], bool] | None]:
    """Return ``(can_drain, set_read_timeout_fn)`` for an opened remote stream."""
    if http_stream is not None:
        setter = getattr(http_stream, "set_read_timeout", None)
        if callable(setter):
            return True, setter
        return False, None
    if _is_in_memory_stream(raw_stdout):
        return True, None
    return False, None
