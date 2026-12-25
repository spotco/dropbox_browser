from __future__ import annotations

import json
import shlex
import sys
import threading
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
import subprocess
from typing import Any, Callable, Iterator, Literal

from . import logoutput, logstore
from .config import TEMP_DIR
from .errors import BrowserError


class RcloneCancelled(Exception):
    """Raised when a cancelable background rclone command is terminated."""


class RcloneTimeoutError(BrowserError):
    def __init__(self, message: str, attempts: int):
        super().__init__(HTTPStatus.GATEWAY_TIMEOUT, message)
        self.attempts = attempts


_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_SUBPROCESS_POPEN = subprocess.Popen


def _kill_process_tree(process: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32" and isinstance(process, _ORIG_SUBPROCESS_POPEN):
        pid = getattr(process, "pid", None)
        if isinstance(pid, int) and pid > 0:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5.0,
                )
            except Exception:
                pass
    try:
        poll = getattr(process, "poll", None)
        if not callable(poll) or poll() is None:
            process.kill()
    except OSError:
        pass


def _kill_and_reap(process: subprocess.Popen[bytes], *, timeout: float = 2.0) -> tuple[bytes, bytes]:
    """Terminate a process tree and reap pipes with a strict timeout so Windows grandchild handles never deadlock."""
    _kill_process_tree(process)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return (stdout or b"", stderr or b"")
    except Exception:
        return (b"", b"")


class RcloneCancelToken:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._cancel_event = threading.Event()
        self._process: subprocess.Popen[bytes] | None = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def wait(self, timeout: float) -> bool:
        return self._cancel_event.wait(timeout)

    def attach(self, process: subprocess.Popen[bytes]) -> bool:
        with self._lock:
            self._process = process
            return not self._cancelled

    def detach(self, process: subprocess.Popen[bytes]) -> None:
        with self._lock:
            if self._process is process:
                self._process = None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._cancel_event.set()
            process = self._process
        if process is not None and process.poll() is None:
            if sys.platform == "win32" and isinstance(process, _ORIG_SUBPROCESS_POPEN):
                threading.Thread(
                    target=_kill_process_tree,
                    args=(process,),
                    daemon=True,
                    name="rclone-kill-tree",
                ).start()
            else:
                try:
                    process.kill()
                except OSError:
                    pass


@dataclass(frozen=True)
class RcloneRetryPolicy:
    max_attempts: int = 25
    min_timeout: float = 60.0
    timeout_per_gib: float = 1800.0
    max_initial_timeout: float = 3600.0
    timeout_multiplier: float = 2.0
    max_timeout: float = 7200.0
    retry_sleep: tuple[float, ...] = (1.0, 2.0, 5.0)
    idle_timeout: float = 90.0
    connect_timeout: float = 30.0

    def timeout_for_attempt(self, attempt: int, size_bytes: int | None = None) -> float:
        size_gib = max(0, size_bytes or 0) / float(1024 ** 3)
        initial = min(self.max_initial_timeout, self.min_timeout + self.timeout_per_gib * size_gib)
        return min(self.max_timeout, initial * (self.timeout_multiplier ** max(0, attempt - 1)))

    def io_timeout_args(self) -> list[str]:
        args: list[str] = []
        if self.idle_timeout > 0:
            args.extend(["--timeout", f"{self.idle_timeout:g}s"])
        if self.connect_timeout > 0:
            args.extend(["--contimeout", f"{self.connect_timeout:g}s"])
        return args

    def sleep_before_attempt(self, attempt: int) -> float:
        if attempt <= 1 or not self.retry_sleep:
            return 0.0
        index = min(attempt - 2, len(self.retry_sleep) - 1)
        return self.retry_sleep[index]


DEFAULT_WRITE_RETRY_POLICY = RcloneRetryPolicy()


def write_retry_policy_from_config(config: dict[str, Any] | None = None) -> RcloneRetryPolicy:
    """Build a write retry policy from app config keys, falling back to defaults.

    Config keys (all optional):
    - RcloneWriteMaxAttempts
    - RcloneWriteMinTimeoutSeconds
    - RcloneWriteTimeoutPerGibSeconds
    - RcloneWriteMaxInitialTimeoutSeconds
    - RcloneWriteTimeoutMultiplier
    - RcloneWriteMaxTimeoutSeconds
    """
    defaults = DEFAULT_WRITE_RETRY_POLICY
    cfg = config or {}

    def _positive_int(key: str, default: int, *, minimum: int = 1, maximum: int = 100) -> int:
        raw = cfg.get(key, default)
        try:
            value = int(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            value = default
        if value < minimum:
            return minimum
        if value > maximum:
            return maximum
        return value

    def _non_negative_float(key: str, default: float, *, maximum: float = 24 * 60 * 60.0) -> float:
        raw = cfg.get(key, default)
        try:
            value = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            value = default
        if value < 0:
            return 0.0
        if value > maximum:
            return maximum
        return value

    max_attempts = _positive_int("RcloneWriteMaxAttempts", defaults.max_attempts)
    min_timeout = _non_negative_float("RcloneWriteMinTimeoutSeconds", defaults.min_timeout)
    timeout_per_gib = _non_negative_float("RcloneWriteTimeoutPerGibSeconds", defaults.timeout_per_gib)
    max_initial_timeout = _non_negative_float(
        "RcloneWriteMaxInitialTimeoutSeconds",
        defaults.max_initial_timeout,
    )
    timeout_multiplier = _non_negative_float(
        "RcloneWriteTimeoutMultiplier",
        defaults.timeout_multiplier,
        maximum=16.0,
    )
    if timeout_multiplier < 1.0:
        timeout_multiplier = 1.0
    max_timeout = _non_negative_float("RcloneWriteMaxTimeoutSeconds", defaults.max_timeout)
    idle_timeout = _non_negative_float(
        "RcloneWriteIdleTimeoutSeconds",
        defaults.idle_timeout,
        maximum=3600.0,
    )
    connect_timeout = _non_negative_float(
        "RcloneWriteConnectTimeoutSeconds",
        defaults.connect_timeout,
        maximum=600.0,
    )
    # Keep caps ordered so later attempts are never shorter than the initial budget.
    max_initial_timeout = max(min_timeout, max_initial_timeout)
    max_timeout = max(max_initial_timeout, max_timeout)
    return RcloneRetryPolicy(
        max_attempts=max_attempts,
        min_timeout=min_timeout,
        timeout_per_gib=timeout_per_gib,
        max_initial_timeout=max_initial_timeout,
        timeout_multiplier=timeout_multiplier,
        max_timeout=max_timeout,
        retry_sleep=defaults.retry_sleep,
        idle_timeout=idle_timeout,
        connect_timeout=connect_timeout,
    )


_RETRYABLE_PROVIDER_THROTTLE_MARKERS = (
    "too_many_write_operations",
    "too many write operations",
    "too_many_requests",
    "too many requests",
    "rate limit",
    "ratelimitexceeded",
    "userratelimitexceeded",
    "http 429",
    "status 429",
    "429 too many",
    "please retry",
)

_NON_RETRYABLE_QUOTA_MARKERS = (
    "storagequotaexceeded",
    "insufficient_space",
    "insufficient space",
)

_BACKEND_COMMAND_UNSUPPORTED_MARKERS = (
    "command not found",
    "doesn't support backend commands",
    "does not support backend commands",
    'unknown command "backend"',
)


@dataclass(frozen=True)
class BackendThumbnailResult:
    ok: bool
    backend: str = ""
    content_type: str = ""
    bytes_written: int = 0
    version: str = ""
    reason: str = ""
    detail: str = ""


@dataclass(frozen=True)
class BackendThumbnailBatchItem:
    target: str
    ok: bool
    out_path: str = ""
    content_type: str = ""
    bytes_written: int = 0
    version: str = ""
    reason: str = ""
    detail: str = ""


@dataclass(frozen=True)
class BackendThumbnailBatchResult:
    ok: bool
    backend: str = ""
    count: int = 0
    items: tuple[BackendThumbnailBatchItem, ...] = ()
    reason: str = ""
    detail: str = ""


@dataclass(frozen=True)
class BackendChangeEntry:
    op: str
    id: str = ""
    parent_id: str = ""
    parents: tuple[str, ...] = ()
    path: str = ""
    name: str = ""
    is_dir: bool = False
    size: int | None = None
    mod_time: str = ""
    hash: str = ""
    mime_type: str = ""
    rev: str = ""
    trashed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "id": self.id,
            "parent_id": self.parent_id,
            "parents": list(self.parents),
            "path": self.path,
            "name": self.name,
            "is_dir": self.is_dir,
            "size": self.size,
            "mod_time": self.mod_time,
            "hash": self.hash,
            "mime_type": self.mime_type,
            "rev": self.rev,
            "trashed": self.trashed,
        }


@dataclass(frozen=True)
class BackendChangesResult:
    ok: bool
    schema: int = 1
    backend: str = ""
    scope: str = "root"
    recursive: bool = True
    root_path: str = ""
    root_id: str = ""
    drive_id: str = ""
    cursor: str = ""
    list_page_token: str = ""
    has_more: bool = False
    reset: bool = False
    entries: tuple[BackendChangeEntry, ...] = ()
    reason: str = ""
    detail: str = ""


def is_backend_command_unsupported_message(message: str) -> bool:
    """True when rclone reports that a backend command is unavailable (e.g. stock rclone)."""
    normalized = (message or "").strip().casefold()
    if not normalized:
        return False
    return any(marker in normalized for marker in _BACKEND_COMMAND_UNSUPPORTED_MARKERS)


def _remote_capability_scope(remote: str) -> str:
    text = str(remote or "").strip()
    colon = text.find(":")
    if colon > 0:
        return text[:colon + 1].casefold()
    return text.casefold()


def _looks_like_rclone_remote(value: str) -> bool:
    colon_index = value.find(":")
    if colon_index <= 0:
        return False
    prefix = value[:colon_index]
    if len(prefix) == 1 and prefix.isalpha():
        return False
    return "\\" not in prefix and "/" not in prefix


def _is_remote_target(value: str | Path) -> bool:
    return _looks_like_rclone_remote(str(value))


def _is_local_upload(source: str | Path, destination: str | Path) -> bool:
    return not _is_remote_target(source) and _is_remote_target(destination)


def _is_remote_to_remote(source: str | Path, destination: str | Path) -> bool:
    return _is_remote_target(source) and _is_remote_target(destination)


def is_retryable_provider_throttle_message(message: str) -> bool:
    normalized = (message or "").strip().casefold()
    if not normalized:
        return False
    if any(marker in normalized for marker in _NON_RETRYABLE_QUOTA_MARKERS):
        return False
    return any(marker in normalized for marker in _RETRYABLE_PROVIDER_THROTTLE_MARKERS)


def is_retryable_provider_throttle_error(exc: BaseException) -> bool:
    if isinstance(exc, BrowserError) and exc.status in {
        HTTPStatus.BAD_REQUEST,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.NOT_FOUND,
        HTTPStatus.CONFLICT,
        HTTPStatus.NOT_IMPLEMENTED,
    }:
        return False
    return is_retryable_provider_throttle_message(str(exc))


def is_retryable_dropbox_throttle_message(message: str) -> bool:
    return is_retryable_provider_throttle_message(message)


def is_directory_not_found_message(message: str) -> bool:
    """True when rclone reported that the listed directory does not exist.

    ``rclone lsjson`` exits with code 3 and logs ``directory not found`` for a
    missing folder.  That is the only listing failure that may be treated as a
    real, empty Dropbox folder; every other failure is transient or unknown.
    """
    return "directory not found" in (message or "").casefold()


class RcloneClient:
    def __init__(
        self,
        executable: str,
        config: str | None,
        log_commands: bool = True,
        *,
        serve_http_enabled: bool = True,
    ):
        self.executable = executable
        self.config = config
        self.log_commands = log_commands
        self.serve_http_enabled = bool(serve_http_enabled)
        self._http_serve_pool_guard = threading.Lock()
        self._http_serve_pool: Any = None
        self.write_retry_policy = DEFAULT_WRITE_RETRY_POLICY
        # Optional callback returning (completed, dispatched) for the current page.
        # Set externally after construction.
        self.progress_fn: Callable[[], tuple[int, int]] | None = None
        self._progress_context = threading.local()
        self._lsjson_inflight_guard = threading.Lock()
        self._lsjson_inflight: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._lsjson_parsed_inflight_guard = threading.Lock()
        self._lsjson_parsed_inflight: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._stream_log_guard = threading.Lock()
        self._stream_logs: dict[int, tuple[list[str], int, int, float, Path | None]] = {}
        self._shutdown_guard = threading.Lock()
        self._shutdown_event = threading.Event()
        self._active_process_guard = threading.Lock()
        self._active_processes: set[subprocess.Popen[bytes]] = set()
        self._backend_command_guard = threading.Lock()
        self._backend_command_support: dict[tuple[Any, str, str], bool] = {}
        self._backend_command_probe_locks: dict[tuple[Any, str, str], threading.Lock] = {}
        self._changes_poll_guard = threading.Lock()
        self._changes_poll_locks: dict[str, threading.Lock] = {}

    def _executable_identity(self) -> Any:
        exe = str(self.executable or "")
        try:
            path = Path(exe)
            if path.is_file():
                st = path.stat()
                return (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            pass
        return exe

    def _backend_command_key(self, remote: str, command_name: str) -> tuple[Any, str, str]:
        return (self._executable_identity(), _remote_capability_scope(remote), str(command_name))

    def supports_backend_command(self, remote: str, command_name: str) -> bool | None:
        key = self._backend_command_key(remote, command_name)
        with self._backend_command_guard:
            return self._backend_command_support.get(key)

    def _set_backend_command_support(self, remote: str, command_name: str, supported: bool) -> None:
        key = self._backend_command_key(remote, command_name)
        with self._backend_command_guard:
            self._backend_command_support[key] = bool(supported)

    def clear_backend_command_cache(self) -> None:
        with self._backend_command_guard:
            self._backend_command_support.clear()
            self._backend_command_probe_locks.clear()

    @contextmanager
    def _backend_command_probe_gate(
        self,
        remote: str,
        command_name: str,
        *,
        cancel_token: RcloneCancelToken | None = None,
    ) -> Iterator[bool | None]:
        """Serialize only the first unknown-capability probe per (executable, remote, command).

        Once cached as True or False, callers never contend on the probe lock.
        """
        key = self._backend_command_key(remote, command_name)
        with self._backend_command_guard:
            cached = self._backend_command_support.get(key)
            if cached is not None:
                probe_lock = None
            else:
                probe_lock = self._backend_command_probe_locks.get(key)
                if probe_lock is None:
                    probe_lock = threading.Lock()
                    self._backend_command_probe_locks[key] = probe_lock
        if probe_lock is None:
            yield cached
            return
        acquired = False
        while not acquired:
            if self._shutdown_event.is_set() or (cancel_token is not None and cancel_token.cancelled):
                raise RcloneCancelled()
            acquired = probe_lock.acquire(timeout=0.05)
        try:
            with self._backend_command_guard:
                cached = self._backend_command_support.get(key)
            if cached is not None:
                probe_lock.release()
                acquired = False
            yield cached
        finally:
            if acquired:
                probe_lock.release()

    def _get_http_serve_pool(self) -> Any:
        if not self.serve_http_enabled or self._shutdown_event.is_set():
            return None
        pool = self._http_serve_pool
        if pool is not None:
            return pool
        with self._http_serve_pool_guard:
            if self._http_serve_pool is None and self.serve_http_enabled and not self._shutdown_event.is_set():
                from .rclone_http_pool import RcloneHttpServePool

                self._http_serve_pool = RcloneHttpServePool(
                    self,
                    request_timeout_seconds=float(self.STREAM_IDLE_TIMEOUT_SECONDS),
                )
            return self._http_serve_pool

    def ensure_http_serve_ready(
        self,
        target: str | None,
        *,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> bool:
        if not target or not self.serve_http_enabled:
            return False
        pool = self._get_http_serve_pool()
        if pool is None:
            return False
        return pool.ensure_sidecar(target, extra_args=extra_args) is not None

    def open_http_range_stream(
        self,
        target: str,
        *,
        offset: int | None = None,
        count: int | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
        timeout_seconds: float | None = None,
    ) -> Any:
        if not self.serve_http_enabled:
            return None
        pool = self._get_http_serve_pool()
        if pool is None:
            return None
        return pool.open_range_stream(
            target,
            offset=offset,
            count=count,
            extra_args=extra_args,
            timeout_seconds=timeout_seconds,
        )

    def shutdown(self) -> None:
        with self._shutdown_guard:
            if self._shutdown_event.is_set():
                return
            self._shutdown_event.set()
        with self._http_serve_pool_guard:
            http_pool = self._http_serve_pool
            self._http_serve_pool = None
        if http_pool is not None:
            try:
                http_pool.shutdown()
            except Exception:
                pass
        with self._active_process_guard:
            active_processes = list(self._active_processes)
        for process in active_processes:
            poll = getattr(process, "poll", None)
            if callable(poll):
                try:
                    if poll() is not None:
                        continue
                except Exception:
                    pass
            _kill_process_tree(process)

    def command(self, *args: str) -> list[str]:
        cmd = [self.executable]
        if self.config:
            cmd += ["--config", self.config]
        cmd += list(args)
        return cmd

    def _track_process(self, process: subprocess.Popen[bytes]) -> None:
        with self._active_process_guard:
            self._active_processes.add(process)
            shutting_down = self._shutdown_event.is_set()
        if shutting_down:
            _kill_process_tree(process)
            raise RcloneCancelled()

    def _untrack_process(self, process: subprocess.Popen[bytes]) -> None:
        with self._active_process_guard:
            self._active_processes.discard(process)

    def _log_start(self, cmd: list[str]) -> tuple[int, int]:
        """Log command start to logstore and terminal. Returns (logstore_id, logoutput_id)."""
        msg = shlex.join(cmd)
        logstore_id = logstore.append("rclone", "[...] " + msg)
        logoutput_id = logoutput.log_start("[...] " + msg) if self.log_commands else 0
        return (logstore_id, logoutput_id)

    def _log_complete(
        self, cmd: list[str], prefix: str, elapsed: float,
        logstore_id: int, logoutput_id: int,
    ) -> None:
        """Update the start log entry with timing and progress."""
        msg = prefix + " " + shlex.join(cmd)
        logstore.update(logstore_id, msg, elapsed=elapsed)
        if self.log_commands:
            logoutput.log_complete(logoutput_id, msg, elapsed)

    def _log_retry_event(self, message: str) -> None:
        logstore.append("rclone", message)
        if self.log_commands:
            logoutput.log_plain(time.strftime("%H:%M:%S"), message)

    def _lsjson_target(self, args: tuple[str, ...]) -> str | None:
        if len(args) >= 3 and args[0] == "lsjson" and args[-2] == "--":
            return args[-1]
        return None

    @contextmanager
    def progress_context(self, progress_fn: Callable[[], str]) -> Iterator[None]:
        previous = getattr(self._progress_context, "fn", None)
        self._progress_context.fn = progress_fn
        try:
            yield
        finally:
            if previous is None:
                try:
                    del self._progress_context.fn
                except AttributeError:
                    pass
            else:
                self._progress_context.fn = previous

    LSJSON_TIMEOUT_SECONDS = 45.0
    LSJSON_MAX_TIMEOUT_SECONDS = 300.0
    LSJSON_RECURSIVE_TIMEOUT_SECONDS = 300.0
    LSJSON_IO_TIMEOUT_SECONDS = 30.0
    LSJSON_CONNECT_TIMEOUT_SECONDS = 15.0
    STAT_TIMEOUT_SECONDS = 20.0
    STREAM_IDLE_TIMEOUT_SECONDS = 30.0
    BACKEND_THUMBNAIL_TIMEOUT_SECONDS = 15.0
    BACKEND_THUMBNAIL_BATCH_MAX = 25
    BACKEND_CHANGES_TIMEOUT_SECONDS = 120.0
    supports_stat_fast_path = True

    @contextmanager
    def _serialize_changes_poll(
        self,
        remote: str,
        *,
        cancel_token: RcloneCancelToken | None = None,
    ) -> Iterator[None]:
        """Serialize cursor polls per remote backend so root and folder scopes never overlap."""
        lock_key = _remote_capability_scope(remote)
        with self._changes_poll_guard:
            lock = self._changes_poll_locks.get(lock_key)
            if lock is None:
                lock = threading.Lock()
                self._changes_poll_locks[lock_key] = lock
        acquired = False
        while not acquired:
            if self._shutdown_event.is_set() or (cancel_token is not None and cancel_token.cancelled):
                raise RcloneCancelled()
            acquired = lock.acquire(timeout=0.05)
        try:
            yield
        finally:
            lock.release()

    def _run_popen_once(
        self,
        cmd: list[str],
        input_file: Any | None,
        cancel_token: RcloneCancelToken | None,
        *,
        timeout: float | None = None,
    ) -> tuple[subprocess.CompletedProcess[bytes] | None, bytes]:
        """Run one tracked/cancelable subprocess attempt. Returns ``(completed, timeout_stderr)``."""
        if (cancel_token is not None and cancel_token.cancelled) or self._shutdown_event.is_set():
            raise RcloneCancelled()
        process = subprocess.Popen(
            cmd,
            stdin=input_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._track_process(process)
        if cancel_token is not None and not cancel_token.attach(process):
            _kill_process_tree(process)
        try:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _stdout, stderr = _kill_and_reap(process, timeout=2.0)
                if (cancel_token is not None and cancel_token.cancelled) or self._shutdown_event.is_set():
                    raise RcloneCancelled()
                return None, stderr or b""
            if (cancel_token is not None and cancel_token.cancelled) or self._shutdown_event.is_set():
                raise RcloneCancelled()
            return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr), b""
        finally:
            if cancel_token is not None:
                cancel_token.detach(process)
            self._untrack_process(process)
            if ((cancel_token is not None and cancel_token.cancelled) or self._shutdown_event.is_set()) and process.poll() is None:
                _kill_process_tree(process)

    def _run_cancelable(
        self,
        cmd: list[str],
        input_file: Any | None,
        cancel_token: RcloneCancelToken | None,
        *,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        completed, _ = self._run_popen_once(cmd, input_file, cancel_token, timeout=timeout)
        if completed is None:
            raise RcloneTimeoutError(
                f"rclone timed out after {timeout or 0.0:.1f}s: {shlex.join(cmd)}",
                attempts=1,
            )
        return completed

    def _wait_retry_sleep(self, sleep_seconds: float, cancel_token: RcloneCancelToken | None) -> bool:
        if sleep_seconds <= 0:
            return self._shutdown_event.is_set() or (cancel_token is not None and cancel_token.cancelled)
        deadline = time.monotonic() + sleep_seconds
        while True:
            if self._shutdown_event.is_set() or (cancel_token is not None and cancel_token.cancelled):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            step = min(0.05, remaining)
            if cancel_token is not None:
                if cancel_token.wait(step):
                    return True
            elif self._shutdown_event.wait(step):
                return True

    def _run_with_retry(
        self,
        cmd: list[str],
        input_file: Any | None,
        policy: RcloneRetryPolicy,
        size_bytes: int | None,
        started_at: float,
        before_attempt: Callable[[], None] | None = None,
        open_input: Callable[[], Any] | None = None,
        cancel_token: RcloneCancelToken | None = None,
    ) -> tuple[subprocess.CompletedProcess[bytes], int]:
        attempts = max(1, policy.max_attempts)
        command_text = shlex.join(cmd)
        last_timeout = 0.0
        last_stderr = b""
        for attempt in range(1, attempts + 1):
            if self._shutdown_event.is_set() or (cancel_token is not None and cancel_token.cancelled):
                raise RcloneCancelled()
            sleep_seconds = policy.sleep_before_attempt(attempt)
            if sleep_seconds > 0 and self._wait_retry_sleep(sleep_seconds, cancel_token):
                raise RcloneCancelled()
            timeout = policy.timeout_for_attempt(attempt, size_bytes)
            if attempt > 1:
                self._log_retry_event(
                    f"[retry attempt={attempt}/{attempts} timeout={timeout:.2f}s size={size_bytes or 0}B] {command_text}"
                )
            if cancel_token is not None and cancel_token.cancelled:
                raise RcloneCancelled()
            if before_attempt is not None:
                before_attempt()
            if cancel_token is not None and cancel_token.cancelled:
                raise RcloneCancelled()
            opened_handle: Any | None = None
            attempt_input = input_file
            if open_input is not None:
                opened_handle = open_input()
                attempt_input = opened_handle
            elif attempt_input is not None:
                seek = getattr(attempt_input, "seek", None)
                if callable(seek):
                    seek(0)
            try:
                completed, timeout_stderr = self._run_popen_once(cmd, attempt_input, cancel_token, timeout=timeout)
                if completed is None:
                    last_timeout = timeout
                    last_stderr = timeout_stderr
                    next_timeout = policy.timeout_for_attempt(attempt + 1, size_bytes) if attempt < attempts else 0.0
                    if attempt < attempts:
                        self._log_retry_event(
                            f"[{timeout:.2f}s timeout attempt={attempt}/{attempts} next={next_timeout:.2f}s "
                            f"size={size_bytes or 0}B killed] {command_text}"
                        )
                        continue
                    stderr_text = last_stderr.decode("utf-8", "replace").strip()
                    detail = f": {stderr_text}" if stderr_text else ""
                    total_elapsed = time.monotonic() - started_at
                    raise RcloneTimeoutError(
                        f"rclone timed out after {attempts} attempt(s), last timeout {last_timeout:.2f}s, "
                        f"elapsed {total_elapsed:.2f}s{detail}",
                        attempts,
                    )
                return completed, attempt
            finally:
                if opened_handle is not None:
                    try:
                        opened_handle.close()
                    except OSError:
                        pass
        raise BrowserError(HTTPStatus.GATEWAY_TIMEOUT, "rclone timed out before starting.")

    def run(
        self,
        *args: str,
        input_file: Any | None = None,
        cancel_token: RcloneCancelToken | None = None,
        retry_policy: RcloneRetryPolicy | None = None,
        size_bytes: int | None = None,
        flight_key: Any | None = None,
        bypass_singleflight: bool = False,
        before_attempt: Callable[[], None] | None = None,
        open_input: Callable[[], Any] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        lsjson_target = self._lsjson_target(args)
        effective_timeout = timeout
        if effective_timeout is None and lsjson_target is not None:
            if "--stat" in args:
                effective_timeout = min(self.STAT_TIMEOUT_SECONDS, self.LSJSON_TIMEOUT_SECONDS)
            elif "-R" in args or "--recursive" in args:
                effective_timeout = max(self.LSJSON_TIMEOUT_SECONDS, self.LSJSON_RECURSIVE_TIMEOUT_SECONDS)
            else:
                effective_timeout = self.LSJSON_TIMEOUT_SECONDS
        inflight_key: tuple[Any, ...] | None = None
        if (
            lsjson_target is not None
            and not bypass_singleflight
            and input_file is None
        ):
            inflight_key = (args[:-2], lsjson_target, flight_key)
            with self._lsjson_inflight_guard:
                inflight = self._lsjson_inflight.get(inflight_key)
                if inflight is None:
                    if cancel_token is None:
                        inflight = {"event": threading.Event(), "result": None, "error": None}
                        self._lsjson_inflight[inflight_key] = inflight
                        owner = True
                    else:
                        owner = False
                else:
                    owner = False
            if inflight is not None and not owner:
                wait_deadline = (
                    time.monotonic() + float(effective_timeout) + 5.0
                    if effective_timeout is not None
                    else None
                )
                while not inflight["event"].wait(0.05):
                    if self._shutdown_event.is_set() or (cancel_token is not None and cancel_token.cancelled):
                        raise RcloneCancelled()
                    if wait_deadline is not None and time.monotonic() >= wait_deadline:
                        raise RcloneTimeoutError(
                            f"Timed out waiting for in-flight rclone command: {shlex.join(self.command(*args))}",
                            attempts=1,
                        )
                if self._shutdown_event.is_set() or (cancel_token is not None and cancel_token.cancelled):
                    raise RcloneCancelled()
                if inflight["error"] is not None:
                    raise inflight["error"]
                return inflight["result"]
        else:
            inflight = None
            owner = False

        cmd = self.command(*args)
        logstore_id, logoutput_id = self._log_start(cmd)
        t0 = time.monotonic()
        attempt_count = 1
        try:
            if retry_policy is not None:
                result, attempt_count = self._run_with_retry(
                    cmd,
                    input_file,
                    retry_policy,
                    size_bytes,
                    t0,
                    before_attempt=before_attempt,
                    open_input=open_input,
                    cancel_token=cancel_token,
                )
            elif cancel_token is not None or subprocess.run is _ORIG_SUBPROCESS_RUN:
                result = self._run_cancelable(cmd, input_file, cancel_token, timeout=effective_timeout)
            else:
                try:
                    result = subprocess.run(
                        cmd,
                        stdin=input_file,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False,
                        timeout=effective_timeout,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise RcloneTimeoutError(
                        f"rclone timed out after {effective_timeout or 0.0:.1f}s: {shlex.join(cmd)}",
                        attempts=1,
                    ) from exc
        except FileNotFoundError as exc:
            error = BrowserError(HTTPStatus.INTERNAL_SERVER_ERROR, f"rclone was not found: {exc}")
            if inflight is not None:
                inflight["error"] = error
            raise error from exc
        except RcloneCancelled as exc:
            if inflight is not None:
                inflight["error"] = exc
            elapsed = time.monotonic() - t0
            prefix = f"[{elapsed:.2f}s canceled]"
            self._log_complete(cmd, prefix, elapsed, logstore_id, logoutput_id)
            raise
        except RcloneTimeoutError as exc:
            if inflight is not None:
                inflight["error"] = exc
            elapsed = time.monotonic() - t0
            prefix = f"[{elapsed:.2f}s timeout exhausted attempts={exc.attempts}]"
            self._log_complete(cmd, prefix, elapsed, logstore_id, logoutput_id)
            raise
        except Exception as exc:
            if inflight is not None:
                inflight["error"] = exc
            raise
        finally:
            if inflight is not None and owner:
                if "result" in locals():
                    inflight["result"] = result
                inflight["event"].set()
                with self._lsjson_inflight_guard:
                    if inflight_key is not None and self._lsjson_inflight.get(inflight_key) is inflight:
                        self._lsjson_inflight.pop(inflight_key, None)
        elapsed = time.monotonic() - t0
        context_progress_fn = getattr(self._progress_context, "fn", None)
        if context_progress_fn is not None:
            progress_str = context_progress_fn()
            prefix = f"[{elapsed:.2f}s {progress_str}"
        elif self.progress_fn:
            done, total = self.progress_fn()
            progress_str = f"{done}/{total}"
            prefix = f"[{elapsed:.2f}s {progress_str}]"
        else:
            progress_str = ""
            prefix = f"[{elapsed:.2f}s]"
        if attempt_count > 1:
            prefix = prefix[:-1] + f" attempt={attempt_count}/{max(1, (retry_policy or self.write_retry_policy).max_attempts)}]"
        self._log_complete(cmd, prefix, elapsed, logstore_id, logoutput_id)
        return result

    def lsjson(
        self,
        target: str,
        *,
        flight_key: Any | None = None,
        bypass_singleflight: bool = False,
        extra_args: tuple[str, ...] | list[str] = (),
        include_hash: bool = False,
        recursive: bool = False,
        timeout_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        args_list = list(extra_args)
        if recursive and "-R" not in args_list and "--recursive" not in args_list:
            args_list.append("-R")
        if include_hash and "--hash" not in args_list:
            args_list.append("--hash")
        if self.LSJSON_IO_TIMEOUT_SECONDS > 0 and "--timeout" not in args_list:
            args_list.extend(["--timeout", f"{self.LSJSON_IO_TIMEOUT_SECONDS:g}s"])
        if self.LSJSON_CONNECT_TIMEOUT_SECONDS > 0 and "--contimeout" not in args_list:
            args_list.extend(["--contimeout", f"{self.LSJSON_CONNECT_TIMEOUT_SECONDS:g}s"])

        parsed_key: tuple[Any, ...] | None = None
        parsed_inflight: dict[str, Any] | None = None
        parsed_owner = False
        if not bypass_singleflight:
            parsed_key = (tuple(args_list), target, flight_key)
            with self._lsjson_parsed_inflight_guard:
                parsed_inflight = self._lsjson_parsed_inflight.get(parsed_key)
                if parsed_inflight is None:
                    parsed_inflight = {"event": threading.Event(), "items": None, "error": None}
                    self._lsjson_parsed_inflight[parsed_key] = parsed_inflight
                    parsed_owner = True
            if not parsed_owner and parsed_inflight is not None:
                effective_timeout = timeout_seconds
                if effective_timeout is None:
                    if "-R" in args_list or "--recursive" in args_list:
                        effective_timeout = max(self.LSJSON_TIMEOUT_SECONDS, self.LSJSON_RECURSIVE_TIMEOUT_SECONDS)
                    else:
                        effective_timeout = self.LSJSON_TIMEOUT_SECONDS
                wait_deadline = time.monotonic() + float(effective_timeout) + 5.0 if effective_timeout is not None else None
                while not parsed_inflight["event"].wait(0.05):
                    if self._shutdown_event.is_set():
                        raise RcloneCancelled()
                    if wait_deadline is not None and time.monotonic() >= wait_deadline:
                        raise RcloneTimeoutError(
                            f"Timed out waiting for in-flight rclone lsjson: {target}",
                            attempts=1,
                        )
                if self._shutdown_event.is_set():
                    raise RcloneCancelled()
                if parsed_inflight["error"] is not None:
                    raise parsed_inflight["error"]
                shared_items = parsed_inflight["items"]
                return [dict(item) if isinstance(item, dict) else item for item in shared_items]

        try:
            proc = self.run(
                "lsjson",
                *args_list,
                "--",
                target,
                flight_key=flight_key,
                bypass_singleflight=bypass_singleflight,
                timeout=timeout_seconds,
            )
            if proc.returncode != 0:
                message = proc.stderr.decode("utf-8", "replace").strip() or "Could not list Dropbox folder."
                raise BrowserError(HTTPStatus.BAD_GATEWAY, message)
            if not proc.stdout.strip():
                parsed_items: list[dict[str, Any]] = []
            else:
                parsed_items = json.loads(proc.stdout.decode("utf-8"))
            if parsed_owner and parsed_inflight is not None:
                parsed_inflight["items"] = parsed_items
            return parsed_items
        except BaseException as exc:
            if parsed_owner and parsed_inflight is not None:
                parsed_inflight["error"] = exc
            raise
        finally:
            if parsed_owner and parsed_inflight is not None:
                parsed_inflight["event"].set()
                with self._lsjson_parsed_inflight_guard:
                    if parsed_key is not None and self._lsjson_parsed_inflight.get(parsed_key) is parsed_inflight:
                        self._lsjson_parsed_inflight.pop(parsed_key, None)

    def lsjson_entry(
        self,
        parent_target: str,
        name: str,
        *,
        extra_args: tuple[str, ...] | list[str] = (),
        cancel_token: RcloneCancelToken | None = None,
        timeout_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        """Perform a targeted O(1) live lookup for one direct child file using
        ``rclone lsjson --files-from-raw <tmp> --no-traverse`` so per-file sync
        guards never re-list huge flat folders like ``Camera Uploads``.

        Note: on ``allows_duplicate_names=True`` providers such as Google Drive,
        rclone's ``NewObject`` stops at the first matching file under
        ``--files-from-raw --no-traverse`` and does not enumerate duplicate
        siblings. Full duplicate-sibling detection is enforced during plan and
        revalidation full listings.
        """
        if not name or name in (".", "..") or any(ch in name for ch in ("\n", "\r", "\x00", "/")):
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                f"Invalid single-entry lookup name: {name!r}.",
            )
        args_list = list(extra_args)

        def _has_flag(flag: str) -> bool:
            prefix = f"{flag}="
            return any(a == flag or a.startswith(prefix) for a in args_list)

        if self.LSJSON_IO_TIMEOUT_SECONDS > 0 and not _has_flag("--timeout"):
            args_list.extend(["--timeout", f"{self.LSJSON_IO_TIMEOUT_SECONDS:g}s"])
        if self.LSJSON_CONNECT_TIMEOUT_SECONDS > 0 and not _has_flag("--contimeout"):
            args_list.extend(["--contimeout", f"{self.LSJSON_CONNECT_TIMEOUT_SECONDS:g}s"])
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        temp_list_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=TEMP_DIR,
                prefix="rclone-lsjson-entry-",
                suffix=".txt",
                delete=False,
                newline="\n",
            ) as handle:
                temp_list_path = Path(handle.name)
                handle.write(name)
            effective_timeout = timeout_seconds if timeout_seconds is not None else self.STAT_TIMEOUT_SECONDS
            proc = self.run(
                "lsjson",
                "--files-from-raw",
                str(temp_list_path),
                "--no-traverse",
                *args_list,
                "--",
                parent_target,
                bypass_singleflight=True,
                cancel_token=cancel_token,
                timeout=effective_timeout,
            )
            stderr_text = proc.stderr.decode("utf-8", "replace").strip()
            stderr_lines = [line.rstrip().casefold() for line in stderr_text.splitlines()]
            if any(
                line.endswith(": duplicate object found in source - ignoring")
                or line.endswith(": duplicate directory found in source - ignoring")
                for line in stderr_lines
            ):
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Duplicate sibling {name!r} detected on remote.",
                )
            if proc.returncode != 0:
                if any(line.endswith(": is a directory not a file") for line in stderr_lines):
                    return [{"Name": name, "Path": name, "IsDir": True, "Size": 0}]
                if any(line.endswith(": directory not found") for line in stderr_lines):
                    return []
                message = stderr_text or "Could not inspect remote file."
                raise BrowserError(HTTPStatus.BAD_GATEWAY, message)
            if not proc.stdout.strip():
                return []
            try:
                parsed = json.loads(proc.stdout.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise BrowserError(
                    HTTPStatus.BAD_GATEWAY,
                    "Remote file lookup returned invalid JSON.",
                ) from exc
            if not isinstance(parsed, list):
                raise BrowserError(HTTPStatus.BAD_GATEWAY, "Remote file lookup returned unexpected data.")
            return parsed
        finally:
            if temp_list_path is not None:
                try:
                    temp_list_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def stat(
        self,
        target: str,
        *,
        include_hash: bool = False,
        include_modtime: bool = False,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> dict[str, Any]:
        args = ["lsjson", "--stat"]
        if not include_modtime:
            args.append("--no-modtime")
        args.append("--no-mimetype")
        if include_hash:
            args.append("--hash")
        args.extend(extra_args)
        args += ["--", target]
        proc = self.run(*args)
        if proc.returncode != 0:
            message = proc.stderr.decode("utf-8", "replace").strip() or "Could not stat Dropbox path."
            raise BrowserError(HTTPStatus.BAD_GATEWAY, message)
        if not proc.stdout.strip():
            raise BrowserError(HTTPStatus.NOT_FOUND, "Remote file not found.")
        data = json.loads(proc.stdout.decode("utf-8"))
        if not isinstance(data, dict):
            raise BrowserError(HTTPStatus.BAD_GATEWAY, "Could not stat Dropbox path.")
        return data

    def backend_thumbnail(
        self,
        remote: str,
        rel_path: str = "",
        *,
        out_path: str | Path,
        size: int | str = 128,
        format: str = "jpeg",
        mode: str | None = None,
        file_id: str | None = None,
        file_size: int | None = None,
        cancel_token: RcloneCancelToken | None = None,
        timeout_seconds: float | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> BackendThumbnailResult:
        """Fetch one cloud-generated thumbnail via ``rclone backend thumbnail``."""
        out_str = str(out_path or "").strip()
        if not out_str:
            raise ValueError("out_path is required for backend_thumbnail.")
        clean_id = (file_id or "").strip()
        if not clean_id and not rel_path:
            raise ValueError("Either rel_path or file_id is required for backend_thumbnail.")

        effective_timeout = (
            self.BACKEND_THUMBNAIL_TIMEOUT_SECONDS
            if timeout_seconds is None
            else max(1.0, float(timeout_seconds))
        )
        args: list[str] = ["backend", "thumbnail"]
        if extra_args:
            args.extend(extra_args)
        if self.LSJSON_IO_TIMEOUT_SECONDS > 0 and "--timeout" not in args:
            io_timeout = min(self.LSJSON_IO_TIMEOUT_SECONDS, effective_timeout)
            args.extend(["--timeout", f"{max(1.0, io_timeout):g}s"])
        if self.LSJSON_CONNECT_TIMEOUT_SECONDS > 0 and "--contimeout" not in args:
            args.extend(["--contimeout", f"{self.LSJSON_CONNECT_TIMEOUT_SECONDS:g}s"])
        args.extend(["-o", f"out={out_str}"])
        if size is not None and str(size).strip():
            args.extend(["-o", f"size={size}"])
        if format is not None and str(format).strip():
            args.extend(["-o", f"format={format}"])
        if mode is not None and str(mode).strip():
            args.extend(["-o", f"mode={mode}"])
        if clean_id:
            args.extend(["-o", f"id={clean_id}"])
        if file_size is not None:
            args.extend(["-o", f"file_size={int(file_size)}"])
        args.extend(["--", remote])
        if not clean_id:
            args.append(rel_path)

        with self._backend_command_probe_gate(remote, "thumbnail", cancel_token=cancel_token) as cached_support:
            if cached_support is False:
                return BackendThumbnailResult(
                    ok=False,
                    reason="command_unsupported",
                    detail="cached_unsupported",
                )
            proc = self.run(*args, cancel_token=cancel_token, timeout=effective_timeout)
            if proc.returncode != 0:
                stderr_text = proc.stderr.decode("utf-8", "replace").strip()
                if is_backend_command_unsupported_message(stderr_text):
                    self._set_backend_command_support(remote, "thumbnail", False)
                    return BackendThumbnailResult(
                        ok=False,
                        reason="command_unsupported",
                        detail=stderr_text,
                    )
                return BackendThumbnailResult(
                    ok=False,
                    reason="error",
                    detail=stderr_text or f"exit_code_{proc.returncode}",
                )
            raw_stdout = proc.stdout.decode("utf-8", "replace").strip()
            if not raw_stdout:
                return BackendThumbnailResult(
                    ok=False,
                    reason="error",
                    detail="empty_response",
                )
            try:
                payload = json.loads(raw_stdout)
            except ValueError:
                return BackendThumbnailResult(
                    ok=False,
                    reason="error",
                    detail="invalid_json",
                )
            if not isinstance(payload, dict) or "ok" not in payload:
                return BackendThumbnailResult(
                    ok=False,
                    reason="error",
                    detail="invalid_payload",
                )
            self._set_backend_command_support(remote, "thumbnail", True)
        try:
            bytes_written = int(payload.get("bytes") or 0)
        except (TypeError, ValueError):
            bytes_written = 0
        return BackendThumbnailResult(
            ok=bool(payload.get("ok")),
            backend=str(payload.get("backend") or ""),
            content_type=str(payload.get("content_type") or ""),
            bytes_written=bytes_written,
            version=str(payload.get("version") or ""),
            reason=str(payload.get("reason") or ""),
            detail=str(payload.get("detail") or ""),
        )

    def backend_thumbnails_batch(
        self,
        remote: str,
        rel_paths: list[str] | tuple[str, ...],
        *,
        out_dir: str | Path,
        size: int | str = 128,
        format: str = "jpeg",
        mode: str | None = None,
        cancel_token: RcloneCancelToken | None = None,
        timeout_seconds: float | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> BackendThumbnailBatchResult:
        """Fetch up to 25 Dropbox thumbnails in one RPC via ``rclone backend thumbnails-batch``."""
        targets = [str(p) for p in rel_paths if str(p)]
        if not targets:
            raise ValueError("rel_paths must contain at least 1 target for backend_thumbnails_batch.")
        if len(targets) > self.BACKEND_THUMBNAIL_BATCH_MAX:
            raise ValueError(
                f"backend_thumbnails_batch supports at most {self.BACKEND_THUMBNAIL_BATCH_MAX} targets, got {len(targets)}."
            )
        out_dir_str = str(out_dir or "").strip()
        if not out_dir_str:
            raise ValueError("out_dir is required for backend_thumbnails_batch.")

        effective_timeout = (
            max(self.BACKEND_THUMBNAIL_TIMEOUT_SECONDS, 30.0)
            if timeout_seconds is None
            else max(1.0, float(timeout_seconds))
        )
        args: list[str] = ["backend", "thumbnails-batch"]
        if extra_args:
            args.extend(extra_args)
        if self.LSJSON_IO_TIMEOUT_SECONDS > 0 and "--timeout" not in args:
            io_timeout = min(self.LSJSON_IO_TIMEOUT_SECONDS, effective_timeout)
            args.extend(["--timeout", f"{max(1.0, io_timeout):g}s"])
        if self.LSJSON_CONNECT_TIMEOUT_SECONDS > 0 and "--contimeout" not in args:
            args.extend(["--contimeout", f"{self.LSJSON_CONNECT_TIMEOUT_SECONDS:g}s"])
        args.extend(["-o", f"out_dir={out_dir_str}"])
        if size is not None and str(size).strip():
            args.extend(["-o", f"size={size}"])
        if format is not None and str(format).strip():
            args.extend(["-o", f"format={format}"])
        if mode is not None and str(mode).strip():
            args.extend(["-o", f"mode={mode}"])
        args.extend(["--", remote, *targets])

        with self._backend_command_probe_gate(remote, "thumbnails-batch", cancel_token=cancel_token) as cached_support:
            if cached_support is False:
                return BackendThumbnailBatchResult(
                    ok=False,
                    reason="command_unsupported",
                    detail="cached_unsupported",
                )
            proc = self.run(*args, cancel_token=cancel_token, timeout=effective_timeout)
            if proc.returncode != 0:
                stderr_text = proc.stderr.decode("utf-8", "replace").strip()
                if is_backend_command_unsupported_message(stderr_text):
                    self._set_backend_command_support(remote, "thumbnails-batch", False)
                    return BackendThumbnailBatchResult(
                        ok=False,
                        reason="command_unsupported",
                        detail=stderr_text,
                    )
                return BackendThumbnailBatchResult(
                    ok=False,
                    reason="error",
                    detail=stderr_text or f"exit_code_{proc.returncode}",
                )
            raw_stdout = proc.stdout.decode("utf-8", "replace").strip()
            if not raw_stdout:
                return BackendThumbnailBatchResult(
                    ok=False,
                    reason="error",
                    detail="empty_response",
                )
            try:
                payload = json.loads(raw_stdout)
            except ValueError:
                return BackendThumbnailBatchResult(
                    ok=False,
                    reason="error",
                    detail="invalid_json",
                )
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                return BackendThumbnailBatchResult(
                    ok=False,
                    reason="error",
                    detail="invalid_payload",
                )
            self._set_backend_command_support(remote, "thumbnails-batch", True)
        parsed_items: list[BackendThumbnailBatchItem] = []
        for raw_item in payload.get("items", []):
            if not isinstance(raw_item, dict):
                continue
            try:
                item_bytes = int(raw_item.get("bytes") or 0)
            except (TypeError, ValueError):
                item_bytes = 0
            parsed_items.append(
                BackendThumbnailBatchItem(
                    target=str(raw_item.get("target") or ""),
                    ok=bool(raw_item.get("ok")),
                    out_path=str(raw_item.get("out_path") or ""),
                    content_type=str(raw_item.get("content_type") or ""),
                    bytes_written=item_bytes,
                    version=str(raw_item.get("version") or ""),
                    reason=str(raw_item.get("reason") or ""),
                    detail=str(raw_item.get("detail") or ""),
                )
            )
        try:
            count = int(payload.get("count", len(parsed_items)))
        except (TypeError, ValueError):
            count = len(parsed_items)
        return BackendThumbnailBatchResult(
            ok=True,
            backend=str(payload.get("backend") or ""),
            count=count,
            items=tuple(parsed_items),
        )

    def backend_changes(
        self,
        remote: str,
        *,
        cursor: str = "",
        cursor_only: bool = False,
        recursive: bool | None = None,
        limit: int | None = None,
        max_pages: int | None = None,
        list_page_token: str = "",
        cancel_token: RcloneCancelToken | None = None,
        timeout_seconds: float | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> BackendChangesResult:
        """Fetch an initial listing or incremental delta via ``rclone backend changes``."""
        target = str(remote or "").strip()
        if not target:
            raise ValueError("remote is required for backend_changes.")
        clean_cursor = str(cursor or "").strip()
        clean_page_token = str(list_page_token or "").strip()
        if clean_cursor and cursor_only:
            raise ValueError("Cannot specify both cursor and cursor_only=True.")
        if clean_cursor and clean_page_token:
            raise ValueError("Cannot specify both cursor and list_page_token.")
        if clean_page_token and cursor_only:
            raise ValueError("Cannot specify both list_page_token and cursor_only=True.")
        if limit is not None and int(limit) < 0:
            raise ValueError("limit must be >= 0.")
        if max_pages is not None and int(max_pages) < 0:
            raise ValueError("max_pages must be >= 0.")

        effective_timeout = (
            self.BACKEND_CHANGES_TIMEOUT_SECONDS
            if timeout_seconds is None
            else max(5.0, float(timeout_seconds))
        )
        args: list[str] = ["backend", "changes"]
        if extra_args:
            args.extend(extra_args)
        if self.LSJSON_IO_TIMEOUT_SECONDS > 0 and "--timeout" not in args:
            io_timeout = min(max(self.LSJSON_IO_TIMEOUT_SECONDS, 60.0), effective_timeout)
            args.extend(["--timeout", f"{max(1.0, io_timeout):g}s"])
        if self.LSJSON_CONNECT_TIMEOUT_SECONDS > 0 and "--contimeout" not in args:
            args.extend(["--contimeout", f"{self.LSJSON_CONNECT_TIMEOUT_SECONDS:g}s"])
        if clean_cursor:
            args.extend(["-o", f"cursor={clean_cursor}"])
        if cursor_only:
            args.extend(["-o", "cursor_only=true"])
        if recursive is not None:
            args.extend(["-o", f"recursive={'true' if recursive else 'false'}"])
        if limit is not None and int(limit) > 0:
            args.extend(["-o", f"limit={int(limit)}"])
        if max_pages is not None and int(max_pages) > 0:
            args.extend(["-o", f"max_pages={int(max_pages)}"])
        if clean_page_token:
            args.extend(["-o", f"list_page_token={clean_page_token}"])
        args.extend(["--", target])

        with self._serialize_changes_poll(target, cancel_token=cancel_token):
            with self._backend_command_probe_gate(target, "changes", cancel_token=cancel_token) as cached_support:
                if cached_support is False:
                    return BackendChangesResult(
                        ok=False,
                        reason="command_unsupported",
                        detail="cached_unsupported",
                    )
                proc = self.run(*args, cancel_token=cancel_token, timeout=effective_timeout)
                if proc.returncode != 0:
                    stderr_text = proc.stderr.decode("utf-8", "replace").strip()
                    if is_backend_command_unsupported_message(stderr_text):
                        self._set_backend_command_support(target, "changes", False)
                        return BackendChangesResult(
                            ok=False,
                            reason="command_unsupported",
                            detail=stderr_text,
                        )
                    return BackendChangesResult(
                        ok=False,
                        reason="error",
                        detail=stderr_text or f"exit_code_{proc.returncode}",
                    )
                raw_stdout = proc.stdout.decode("utf-8", "replace").strip()
                if not raw_stdout:
                    return BackendChangesResult(
                        ok=False,
                        reason="error",
                        detail="empty_response",
                    )
                try:
                    payload = json.loads(raw_stdout)
                except ValueError:
                    return BackendChangesResult(
                        ok=False,
                        reason="error",
                        detail="invalid_json",
                    )
                if not isinstance(payload, dict) or "schema" not in payload or not isinstance(payload.get("entries"), list):
                    return BackendChangesResult(
                        ok=False,
                        reason="error",
                        detail="invalid_payload",
                    )
                try:
                    schema_ver = int(payload.get("schema") or 0)
                except (TypeError, ValueError):
                    return BackendChangesResult(
                        ok=False,
                        reason="error",
                        detail="invalid_schema",
                    )
                if schema_ver != 1:
                    return BackendChangesResult(
                        ok=False,
                        reason="unsupported_schema",
                        detail=f"schema={schema_ver}",
                    )
                self._set_backend_command_support(target, "changes", True)

        parsed_entries: list[BackendChangeEntry] = []
        for raw_entry in payload.get("entries", []):
            if not isinstance(raw_entry, dict):
                continue
            raw_size = raw_entry.get("size")
            size_val: int | None
            if raw_size is None:
                size_val = None
            else:
                try:
                    size_val = int(raw_size)
                except (TypeError, ValueError):
                    size_val = None
            raw_parents = raw_entry.get("parents")
            parents_tuple = (
                tuple(str(p) for p in raw_parents if str(p))
                if isinstance(raw_parents, list)
                else ()
            )
            parsed_entries.append(
                BackendChangeEntry(
                    op=str(raw_entry.get("op") or "upsert"),
                    id=str(raw_entry.get("id") or ""),
                    parent_id=str(raw_entry.get("parent_id") or ""),
                    parents=parents_tuple,
                    path=str(raw_entry.get("path") or ""),
                    name=str(raw_entry.get("name") or ""),
                    is_dir=bool(raw_entry.get("is_dir")),
                    size=size_val,
                    mod_time=str(raw_entry.get("mod_time") or ""),
                    hash=str(raw_entry.get("hash") or ""),
                    mime_type=str(raw_entry.get("mime_type") or ""),
                    rev=str(raw_entry.get("rev") or ""),
                    trashed=bool(raw_entry.get("trashed")),
                )
            )

        return BackendChangesResult(
            ok=True,
            schema=schema_ver,
            backend=str(payload.get("backend") or ""),
            scope=str(payload.get("scope") or "root"),
            recursive=bool(payload.get("recursive", True)),
            root_path=str(payload.get("root_path") or ""),
            root_id=str(payload.get("root_id") or ""),
            drive_id=str(payload.get("drive_id") or ""),
            cursor=str(payload.get("cursor") or ""),
            list_page_token=str(payload.get("list_page_token") or ""),
            has_more=bool(payload.get("has_more")),
            reset=bool(payload.get("reset")),
            entries=tuple(parsed_entries),
        )

    def copy_file_overwrite(
        self,
        source: str | Path,
        destination: str | Path,
        size_bytes: int | None = None,
        *,
        before_attempt: Callable[[], None] | None = None,
        ignore_times: bool = False,
        cancel_token: RcloneCancelToken | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> None:
        if _is_local_upload(source, destination):
            source_path = Path(str(source))
            if size_bytes is not None:
                upload_size = size_bytes
            else:
                if source_path.is_symlink() or not source_path.is_file():
                    raise BrowserError(HTTPStatus.NOT_FOUND, "Local file not found.")
                upload_size = source_path.stat().st_size

            def _open_upload_handle() -> Any:
                if source_path.is_symlink() or not source_path.is_file():
                    raise BrowserError(HTTPStatus.NOT_FOUND, "Local file not found.")
                try:
                    return source_path.open("rb")
                except FileNotFoundError as exc:
                    raise BrowserError(HTTPStatus.NOT_FOUND, "Local file not found.") from exc

            io_timeout_args = self.write_retry_policy.io_timeout_args()
            proc = self.run(
                "rcat",
                "--size",
                str(upload_size),
                *io_timeout_args,
                *extra_args,
                "--",
                str(destination),
                retry_policy=self.write_retry_policy,
                size_bytes=upload_size,
                before_attempt=before_attempt,
                open_input=_open_upload_handle,
                cancel_token=cancel_token,
            )
            if proc.returncode != 0:
                message = proc.stderr.decode("utf-8", "replace").strip() or "File sync failed."
                raise BrowserError(HTTPStatus.BAD_GATEWAY, message)
            return
        force_ignore_times = bool(ignore_times) or _is_remote_to_remote(source, destination)
        args = ["copyto"]
        if force_ignore_times:
            args.append("--ignore-times")
        args.extend(self.write_retry_policy.io_timeout_args())
        if extra_args:
            args.extend(extra_args)
        args += ["--", str(source), str(destination)]
        proc = self.run(
            *args,
            retry_policy=self.write_retry_policy,
            size_bytes=size_bytes,
            before_attempt=before_attempt,
            cancel_token=cancel_token,
        )
        if proc.returncode != 0:
            message = proc.stderr.decode("utf-8", "replace").strip() or "File sync failed."
            raise BrowserError(HTTPStatus.BAD_GATEWAY, message)

    def download_file_bounded(
        self,
        source: str | Path,
        destination: str | Path,
        *,
        size_bytes: int | None = None,
        timeout_seconds: float = 15.0,
        max_attempts: int = 2,
        cancel_token: RcloneCancelToken | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> None:
        """Download a remote file to a local temp path with a strict interactive timeout budget.

        Used for interactive asset generation (such as image thumbnails) so a hung
        remote never inherits the 25-attempt / 600s write retry policy.
        """
        bounded_timeout = max(2.0, float(timeout_seconds))
        policy = RcloneRetryPolicy(
            max_attempts=max(1, int(max_attempts)),
            min_timeout=bounded_timeout,
            timeout_per_gib=0.0,
            max_initial_timeout=bounded_timeout,
            timeout_multiplier=1.0,
            max_timeout=bounded_timeout,
            retry_sleep=(0.5,),
        )
        args = ["copyto"]
        if extra_args:
            args.extend(extra_args)
        args += ["--", str(source), str(destination)]
        proc = self.run(
            *args,
            retry_policy=policy,
            size_bytes=size_bytes,
            cancel_token=cancel_token,
        )
        if proc.returncode != 0:
            message = proc.stderr.decode("utf-8", "replace").strip() or "Remote file download failed."
            raise BrowserError(HTTPStatus.BAD_GATEWAY, message)

    def mkdir(
        self,
        target: str,
        *,
        cancel_token: RcloneCancelToken | None = None,
        before_attempt: Callable[[], None] | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> None:
        proc = self.run(
            "mkdir",
            *extra_args,
            "--",
            target,
            retry_policy=self.write_retry_policy,
            size_bytes=0,
            before_attempt=before_attempt,
            cancel_token=cancel_token,
        )
        if proc.returncode != 0:
            message = proc.stderr.decode("utf-8", "replace").strip() or "Folder sync failed."
            raise BrowserError(HTTPStatus.BAD_GATEWAY, message)

    def _cat_command_for_target(
        self,
        target: str,
        *,
        offset: int | None = None,
        count: int | None = None,
        remote_form: Literal["files-from", "direct"] = "files-from",
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> tuple[list[str], Path | None]:
        args = ["cat"]
        if extra_args:
            args.extend(extra_args)
        temp_list_path: Path | None = None
        cat_target = target
        if _is_remote_target(target) and remote_form != "direct":
            if remote_form != "files-from":
                raise ValueError(f"Unsupported remote_form: {remote_form}")
            remote_name, rel_path = target.split(":", 1)
            cat_target = remote_name + ":"
            TEMP_DIR.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=TEMP_DIR,
                prefix="rclone-cat-files-",
                suffix=".txt",
                delete=False,
                newline="\n",
            ) as handle:
                handle.write(rel_path)
                temp_list_path = Path(handle.name)
            args += ["--files-from", str(temp_list_path), "--no-traverse"]
        if offset is not None:
            args += ["--offset", str(offset)]
        if count is not None:
            args += ["--count", str(count)]
        args += ["--", cat_target]
        return self.command(*args), temp_list_path

    def open_cat(
        self,
        target: str,
        offset: int | None = None,
        count: int | None = None,
        *,
        remote_form: Literal["files-from", "direct"] = "files-from",
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> subprocess.Popen[bytes]:
        cmd, temp_list_path = self._cat_command_for_target(
            target,
            offset=offset,
            count=count,
            remote_form=remote_form,
            extra_args=extra_args,
        )
        logstore_id, logoutput_id = self._log_start(cmd)
        started_at = time.monotonic()
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self._track_process(process)
            with self._stream_log_guard:
                self._stream_logs[id(process)] = (cmd, logstore_id, logoutput_id, started_at, temp_list_path)
            return process
        except BaseException as exc:
            if temp_list_path is not None:
                try:
                    temp_list_path.unlink(missing_ok=True)
                except OSError:
                    pass
            elapsed = time.monotonic() - started_at
            if isinstance(exc, RcloneCancelled):
                self._log_complete(cmd, f"[{elapsed:.2f}s canceled]", elapsed, logstore_id, logoutput_id)
                raise
            if isinstance(exc, FileNotFoundError):
                self._log_complete(cmd, f"[{elapsed:.2f}s error]", elapsed, logstore_id, logoutput_id)
                raise BrowserError(HTTPStatus.INTERNAL_SERVER_ERROR, f"rclone was not found: {exc}") from exc
            raise

    def finish_cat(self, process: subprocess.Popen[bytes], stream_error: Exception | None = None) -> None:
        with self._stream_log_guard:
            state = self._stream_logs.pop(id(process), None)
        self._untrack_process(process)
        # Ensure any still-running cat process is terminated cleanly before draining stderr
        # so finish_cat can never deadlock on a hung rclone process.
        poll = getattr(process, "poll", None)
        still_running = False
        if callable(poll):
            try:
                still_running = poll() is None
            except Exception:
                still_running = False
        if still_running:
            _kill_process_tree(process)
            wait = getattr(process, "wait", None)
            if callable(wait):
                try:
                    wait(timeout=2.0)
                except Exception:
                    pass
        if state is None:
            return
        cmd, logstore_id, logoutput_id, started_at, temp_list_path = state
        elapsed = time.monotonic() - started_at
        stderr_text = ""
        if process.stderr is not None:
            # Only drain stderr if the process has exited (or drain with a strict 1s bound).
            exited = True
            if callable(poll):
                try:
                    exited = poll() is not None
                except Exception:
                    exited = True
            if exited:
                stderr_holder: list[str] = []

                def _drain_stderr() -> None:
                    try:
                        stderr_holder.append(process.stderr.read().decode("utf-8", "replace").strip())  # type: ignore[union-attr]
                    except Exception:
                        pass

                reader = threading.Thread(target=_drain_stderr, daemon=True, name="rclone-cat-stderr")
                reader.start()
                reader.join(timeout=1.0)
                if stderr_holder:
                    stderr_text = stderr_holder[0]
        if temp_list_path is not None:
            try:
                temp_list_path.unlink(missing_ok=True)
            except OSError:
                pass
        if stream_error is not None:
            if isinstance(stream_error, (BrokenPipeError, ConnectionAbortedError)):
                prefix = f"[{elapsed:.2f}s client disconnected]"
            else:
                prefix = f"[{elapsed:.2f}s error]"
        elif process.returncode and process.returncode != 0:
            detail = f": {stderr_text}" if stderr_text else ""
            prefix = f"[{elapsed:.2f}s error rc={process.returncode}{detail}]"
        else:
            prefix = f"[{elapsed:.2f}s streamed]"
        self._log_complete(cmd, prefix, elapsed, logstore_id, logoutput_id)
