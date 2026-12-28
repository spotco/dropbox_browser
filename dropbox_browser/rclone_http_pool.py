"""Persistent per-remote ``rclone serve http`` loopback pool.

Eliminates per-HTTP-range ``rclone cat`` subprocess cold starts (~800-1800 ms
each on cloud remotes) by keeping at most one read-only, localhost-only,
randomly-authenticated ``rclone serve http <remote>:`` helper per active
remote backend.

All streams are still proxied through ``dropbox_browser``'s ``/file`` handler
so backend pinning, ``ArtifactIdentity``, backpressure throttling, disconnect
cancellation, and session lifecycle remain centralized. If ``rclone serve http``
is disabled, unavailable, or fails to start (e.g. ``fake_rclone.py`` in unit
tests), callers fall back transparently to ``rclone cat``.
"""

from __future__ import annotations

import base64
import http.client
import io
import re
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

_LISTEN_URL_RE = re.compile(r"http://127\.0\.0\.1:(\d+)")
_DEFAULT_IDLE_TTL_SECONDS = 600.0
_DEFAULT_STARTUP_TIMEOUT_SECONDS = 12.0
_DEFAULT_REQUEST_TIMEOUT_SECONDS = 30.0
_VFS_READ_CHUNK_SIZE = "8M"
_VFS_READ_CHUNK_SIZE_LIMIT = "64M"
_DIR_CACHE_TIME = "24h"
_POLL_INTERVAL = "1m"


def _split_remote_target(target: str) -> tuple[str, str] | None:
    """Split ``remote:rel/path`` into ``(remote_name, rel_path)`` or None for local paths."""
    if not target or ":" not in target:
        return None
    remote_name, rel_path = target.split(":", 1)
    # Reject Windows drive letters (e.g. ``C:\foo``) and empty remote names.
    if len(remote_name) <= 1 or "/" in remote_name or "\\" in remote_name:
        return None
    return remote_name, rel_path


def _kill_sidecar_process(proc: subprocess.Popen[bytes]) -> None:
    from .rclone import _kill_process_tree

    _kill_process_tree(proc)
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass


class _EmptyBytesReader(io.BytesIO):
    def read1(self, size: int = -1) -> bytes:
        return b""


class RcloneHttpRangeStream:
    """Duck-typed stream handle returned by :class:`RcloneHttpServePool`."""

    def __init__(
        self,
        conn: http.client.HTTPConnection | None,
        response: http.client.HTTPResponse | None,
        *,
        stdout: Any | None = None,
    ) -> None:
        self._conn = conn
        self._response = response
        self.stdout: Any = stdout if stdout is not None else response
        self._lock = threading.Lock()
        self._closed = False
        self._aborted = False

    def poll(self) -> int | None:
        with self._lock:
            return 0 if self._closed else None

    def set_read_timeout(self, timeout_seconds: float) -> bool:
        """Adjust the underlying loopback socket timeout for bounded prefetch draining."""
        with self._lock:
            if self._closed or self._aborted:
                return False
            conn = self._conn
            resp = self._response
        sock = getattr(conn, "sock", None)
        if sock is None and resp is not None:
            fp = getattr(resp, "fp", None)
            sock = getattr(fp, "_sock", None)
        if sock is None:
            return False
        try:
            sock.settimeout(max(0.01, float(timeout_seconds)))
            return True
        except OSError:
            return False

    def abort(self) -> None:
        """Immediately close the underlying socket so rclone cancels the upstream range read."""
        with self._lock:
            if self._aborted and self._closed:
                return
            self._aborted = True
            self._closed = True
            conn = self._conn
            resp = self._response
            self._conn = None
            self._response = None
        if conn is not None:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(2)  # SHUT_RDWR
                except OSError:
                    pass
            try:
                conn.close()
            except Exception:
                pass
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            conn = self._conn
            resp = self._response
            self._conn = None
            self._response = None
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@dataclass
class _SidecarInstance:
    key: tuple[str, tuple[str, ...]]
    remote_name: str
    port: int
    auth_header: str
    process: subprocess.Popen[bytes]
    started_at: float
    last_used_at: float
    stderr_lines: list[str] = field(default_factory=list)

    def is_alive(self) -> bool:
        try:
            return self.process.poll() is None
        except Exception:
            return False

    def touch(self) -> None:
        self.last_used_at = time.monotonic()


class RcloneHttpServePool:
    """Lazy pool of authenticated loopback ``rclone serve http`` helpers."""

    def __init__(
        self,
        rclone_client: Any,
        *,
        idle_ttl_seconds: float = _DEFAULT_IDLE_TTL_SECONDS,
        startup_timeout_seconds: float = _DEFAULT_STARTUP_TIMEOUT_SECONDS,
        request_timeout_seconds: float = _DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._rclone = rclone_client
        self._idle_ttl_seconds = max(10.0, float(idle_ttl_seconds))
        self._startup_timeout_seconds = max(1.0, float(startup_timeout_seconds))
        self._request_timeout_seconds = max(2.0, float(request_timeout_seconds))
        self._lock = threading.Lock()
        self._key_locks: dict[tuple[str, tuple[str, ...]], threading.Lock] = {}
        self._instances: dict[tuple[str, tuple[str, ...]], _SidecarInstance] = {}
        self._executable_supported: dict[Any, bool] = {}
        self._shutdown = False
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None

    def _exe_identity(self) -> Any:
        exe_fn = getattr(self._rclone, "_executable_identity", None)
        if callable(exe_fn):
            try:
                return exe_fn()
            except Exception:
                pass
        exe = str(getattr(self._rclone, "executable", "") or "")
        try:
            p = Path(exe)
            if p.is_file():
                st = p.stat()
                return (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            pass
        return exe

    def is_supported_for_executable(self) -> bool | None:
        exe_id = self._exe_identity()
        with self._lock:
            return self._executable_supported.get(exe_id)

    def _set_executable_supported(self, supported: bool) -> None:
        exe_id = self._exe_identity()
        with self._lock:
            self._executable_supported[exe_id] = bool(supported)

    def _ensure_reaper_started_locked(self) -> None:
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        interval = min(60.0, max(5.0, self._idle_ttl_seconds / 4.0))

        def _reap_loop() -> None:
            while not self._reaper_stop.wait(interval):
                self._reap_idle_instances()

        thread = threading.Thread(
            target=_reap_loop,
            daemon=True,
            name="rclone-http-pool-reaper",
        )
        self._reaper_thread = thread
        thread.start()

    def _reap_idle_instances(self) -> None:
        now = time.monotonic()
        expired: list[_SidecarInstance] = []
        with self._lock:
            for key, inst in list(self._instances.items()):
                if not inst.is_alive() or (now - inst.last_used_at) >= self._idle_ttl_seconds:
                    expired.append(self._instances.pop(key))
        for inst in expired:
            _kill_sidecar_process(inst.process)

    def _get_key_lock(self, key: tuple[str, tuple[str, ...]]) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def _start_sidecar(
        self,
        remote_name: str,
        extra_args: tuple[str, ...],
    ) -> _SidecarInstance | None:
        user = secrets.token_urlsafe(12)
        password = secrets.token_urlsafe(24)
        auth_header = "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        cmd = self._rclone.command(
            "serve",
            "http",
            f"{remote_name}:",
            "--addr",
            "127.0.0.1:0",
            "--read-only",
            "--user",
            user,
            "--pass",
            password,
            "--dir-cache-time",
            _DIR_CACHE_TIME,
            "--poll-interval",
            _POLL_INTERVAL,
            "--vfs-cache-mode",
            "off",
            "--vfs-read-chunk-size",
            _VFS_READ_CHUNK_SIZE,
            "--vfs-read-chunk-size-limit",
            _VFS_READ_CHUNK_SIZE_LIMIT,
            *extra_args,
        )
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except OSError:
            self._set_executable_supported(False)
            return None

        ready_event = threading.Event()
        found_port: list[int] = []
        stderr_lines: list[str] = []
        stderr_pipe = proc.stderr

        def _drain_stderr() -> None:
            if stderr_pipe is None:
                ready_event.set()
                return
            try:
                while True:
                    raw = stderr_pipe.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8", "replace").strip()
                    if not text:
                        continue
                    if len(stderr_lines) < 40:
                        stderr_lines.append(text)
                    if not found_port:
                        match = _LISTEN_URL_RE.search(text)
                        if match is not None:
                            try:
                                port_val = int(match.group(1))
                                if 1 <= port_val <= 65535:
                                    found_port.append(port_val)
                                    ready_event.set()
                            except ValueError:
                                pass
            except Exception:
                pass
            finally:
                ready_event.set()
                try:
                    stderr_pipe.close()
                except Exception:
                    pass

        drain_thread = threading.Thread(
            target=_drain_stderr,
            daemon=True,
            name=f"rclone-serve-http-{remote_name}",
        )
        drain_thread.start()
        ready_event.wait(timeout=self._startup_timeout_seconds)

        if not found_port or proc.poll() is not None:
            _kill_sidecar_process(proc)
            # If rclone rejected the subcommand (e.g. fake_rclone.py or unsupported
            # flags), cache unsupported so we don't retry on every request.
            joined = " ".join(stderr_lines).casefold()
            if (
                "unknown command" in joined
                or "unsupported" in joined
                or "invalid" in joined
                or "usage:" in joined
                or (proc.returncode is not None and proc.returncode != 0 and not found_port)
            ):
                self._set_executable_supported(False)
            return None

        self._set_executable_supported(True)
        now = time.monotonic()
        return _SidecarInstance(
            key=(remote_name, extra_args),
            remote_name=remote_name,
            port=found_port[0],
            auth_header=auth_header,
            process=proc,
            started_at=now,
            last_used_at=now,
            stderr_lines=stderr_lines,
        )

    def ensure_sidecar(
        self,
        target: str,
        *,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> _SidecarInstance | None:
        split = _split_remote_target(target)
        if split is None:
            return None
        remote_name, _rel_path = split
        norm_extra = tuple(str(a) for a in (extra_args or ()))
        key = (remote_name, norm_extra)
        with self._lock:
            if self._shutdown:
                return None
            if self._executable_supported.get(self._exe_identity()) is False:
                return None
            existing = self._instances.get(key)
            if existing is not None and existing.is_alive():
                existing.touch()
                return existing

        key_lock = self._get_key_lock(key)
        with key_lock:
            with self._lock:
                if self._shutdown:
                    return None
                if self._executable_supported.get(self._exe_identity()) is False:
                    return None
                existing = self._instances.get(key)
                if existing is not None and existing.is_alive():
                    existing.touch()
                    return existing
                if existing is not None:
                    self._instances.pop(key, None)
                    _kill_sidecar_process(existing.process)

            inst = self._start_sidecar(remote_name, norm_extra)
            if inst is None:
                return None

            with self._lock:
                if self._shutdown:
                    _kill_sidecar_process(inst.process)
                    return None
                self._instances[key] = inst
                self._ensure_reaper_started_locked()
            return inst

    def _invalidate_sidecar(self, inst: _SidecarInstance) -> None:
        with self._lock:
            current = self._instances.get(inst.key)
            if current is inst:
                self._instances.pop(inst.key, None)
        _kill_sidecar_process(inst.process)

    def open_range_stream(
        self,
        target: str,
        *,
        offset: int | None = None,
        count: int | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
        timeout_seconds: float | None = None,
    ) -> RcloneHttpRangeStream | None:
        """Open a ranged HTTP stream against the pooled loopback ``rclone serve http``.

        Returns ``None`` if the sidecar cannot serve this target so callers can
        fall back transparently to ``rclone cat``.
        """
        split = _split_remote_target(target)
        if split is None:
            return None
        _remote_name, rel_path = split
        if count is not None and int(count) == 0:
            return RcloneHttpRangeStream(None, None, stdout=_EmptyBytesReader(b""))

        encoded_path = "/" + quote(rel_path.lstrip("/"), safe="/")
        headers = {
            "Authorization": "",
            "Connection": "close",
        }
        want_partial = offset is not None or count is not None
        if want_partial:
            start = max(0, int(offset or 0))
            if count is not None and int(count) > 0:
                end = start + int(count) - 1
                headers["Range"] = f"bytes={start}-{end}"
            else:
                headers["Range"] = f"bytes={start}-"

        req_timeout = float(timeout_seconds) if timeout_seconds is not None else self._request_timeout_seconds

        for attempt in range(2):
            inst = self.ensure_sidecar(target, extra_args=extra_args)
            if inst is None:
                return None
            headers["Authorization"] = inst.auth_header
            conn: http.client.HTTPConnection | None = None
            try:
                conn = http.client.HTTPConnection("127.0.0.1", inst.port, timeout=req_timeout)
                conn.request("GET", encoded_path, headers=headers)
                resp = conn.getresponse()
            except OSError:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                # Sidecar may have crashed; evict and retry once.
                if not inst.is_alive():
                    self._invalidate_sidecar(inst)
                    if attempt == 0:
                        continue
                return None

            inst.touch()
            status = int(resp.status)
            if want_partial and status == 206:
                return RcloneHttpRangeStream(conn, resp)
            if not want_partial and status == 200:
                return RcloneHttpRangeStream(conn, resp)
            # If we asked for a range starting at 0 covering the full file,
            # some HTTP servers return 200; allow that only when offset == 0.
            if want_partial and status == 200 and int(offset or 0) == 0:
                return RcloneHttpRangeStream(conn, resp)

            # Unexpected status (404 / 416 / 5xx) — close and let caller fall back to rclone cat.
            try:
                resp.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
            return None

        return None

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for inst in self._instances.values() if inst.is_alive())

    def shutdown(self) -> None:
        self._reaper_stop.set()
        with self._lock:
            self._shutdown = True
            instances = list(self._instances.values())
            self._instances.clear()
        for inst in instances:
            _kill_sidecar_process(inst.process)
