from __future__ import annotations

from collections import OrderedDict
from contextlib import nullcontext
import gzip
import hashlib
import json as _json
import ipaddress
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlencode, urlparse

from . import logoutput, logstore, syncstate, workertrace
from .backends import BackendConfigError, RcloneBackendAdapter, rclone_flags_for_adapter, rclone_lsjson_flags_for_adapter
from .cacheio import replace_file_atomic
from .rclone import _kill_process_tree
from .clientlog import append_client_log
from .comparison import PRESENCE_MISSING
from .errors import BrowserError
from .formatting import display_date, file_type, human_size, status_class
from .listing_response_cache import get_listing_response_cache
from .music import MUSIC_ENDPOINT_PREFIX, handle_music_get
from .namekeys import filename_compare_key
from .read_resolver import ReadRequestContext, ResolvedReadSource
from .paths import (
    AmbiguousPathError,
    CanonicalPathError,
    ResolutionStatus,
    UnsupportedPathError,
    canonical_basename,
    canonical_path,
    child_canonical_path,
    PATH_SCHEMA_CANONICAL,
    http_path_param,
    http_path_schema,
    parse_http_path,
    logical_segments,
    parent_canonical_path,
    remote_target,
    safe_join_local,
)
from .services import DropboxBrowser, diff_label
from .streaming import (
    RangeNotSatisfiable,
    StallGuardedReader,
    StreamPlan,
    copy_exact,
    copy_exact_with_throttle,
    copy_file_range,
    is_client_disconnect,
    plan_stream,
    StreamCopyCancelled,
    StreamCopyStats,
    stream_headers,
    unsatisfiable_range_headers,
)
from .syncjobs import SyncJobManager
from .thumbnails import ThumbnailResult, is_thumbnailable_image, thumbnail_source_for_row
from .video_thumbnails import VideoThumbnailResult, is_video_thumbnailable, video_thumbnail_source_for_row
from .video import (
    HLS_INIT_SEGMENT_NAME,
    VIDEO_ENDPOINT_PREFIX,
    clear_video_disk_caches,
    extract_all_remote_subtitles_to_webvtt,
    extract_remote_subtitle_window_to_webvtt,
    extract_remote_subtitles_to_webvtt,
    handle_video_get,
    parse_playback_sync_token,
    parse_optional_video_playback_seconds,
    parse_subtitle_window_duration_seconds,
    parse_video_playback_seconds,
    parse_video_playback_state,
    parse_video_start_seconds,
    parse_video_transition_token,
    probe_remote_media,
    log_video_debug,
    video_session_manager,
)
from .views import (
    PHOTO_MAP_VENDOR_ASSETS,
    backend_folder_links_for_page,
    dropbox_home_url,
    error_html,
    folder_page_title,
    icon_for_entry,
    page_html,
    preview_html,
    remote_web_link_for_backend,
)


ASSET_DIR = Path(__file__).resolve().parent / "assets"


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    """Replace path only after the full byte string is on disk in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as tmp:
            tmp.write(data)
            tmp_path = Path(tmp.name)
        replace_file_atomic(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
ASSET_ROUTE_PREFIX = "/assets/"
_ASSET_VERSION_TOKEN_RE = re.compile(r"^[0-9a-f]{6,32}$")
PHOTO_MAP_ENDPOINT_PREFIX = "/photo-map/endpoints/"
TAGGED_INPUT_COPY_BUFFER_SIZE = 2 * 1024 * 1024
PHOTO_MAP_MAX_JSON_BODY_BYTES = 2 * 1024 * 1024
LOCAL_FILE_MAX_BODY_BYTES = 8 * 1024 * 1024
STATIC_ASSET_CACHE_MAX_AGE_SECONDS = 60 * 60


_FirstByteTimingReader = StallGuardedReader


_EPHEMERAL_READ_PINS_LOCK = threading.Lock()


def _register_ephemeral_read_pin(app: Any, resolved: ResolvedReadSource) -> str:
    token = uuid.uuid4().hex
    with _EPHEMERAL_READ_PINS_LOCK:
        pins = getattr(app, "_ephemeral_read_pins", None)
        if not isinstance(pins, dict):
            pins = {}
            setattr(app, "_ephemeral_read_pins", pins)
        pins[token] = resolved
    return token


def _unregister_ephemeral_read_pin(app: Any, token: str) -> None:
    if not token:
        return
    with _EPHEMERAL_READ_PINS_LOCK:
        pins = getattr(app, "_ephemeral_read_pins", None)
        if isinstance(pins, dict):
            pins.pop(token, None)


def _lookup_ephemeral_read_pin(
    app: Any,
    token: str,
    rel_path: str,
    pinned_backend_id: str | None,
    pinned_version: str | None,
) -> tuple[ResolvedReadSource | None, str]:
    if not token:
        return None, "missing"
    with _EPHEMERAL_READ_PINS_LOCK:
        pins = getattr(app, "_ephemeral_read_pins", None)
        pin = pins.get(token) if isinstance(pins, dict) else None
    if pin is None:
        return None, "expired"
    if pin.canonical_path != rel_path:
        return None, "path_mismatch"
    if pinned_backend_id and pin.resolved_backend_id != pinned_backend_id:
        return None, "backend_mismatch"
    if pinned_version and pin.source_version != pinned_version:
        return None, "pinned_version_mismatch"
    return pin, "ok"


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "DropboxBrowser/0.1"

    def _send_no_store_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")

    def _send_html_asset_cache_headers(self) -> None:
        if bool(getattr(self.server, "cache_static_assets", True)):
            self.send_header("Cache-Control", f"public, max-age={STATIC_ASSET_CACHE_MAX_AGE_SECONDS}")
            return
        self._send_no_store_headers()

    def _client_accepts_gzip(self) -> bool:
        headers = getattr(self, "headers", None)
        header = headers.get("Accept-Encoding", "") if headers is not None else ""
        if not header:
            return False
        for raw_part in header.split(","):
            part = raw_part.strip().lower()
            if not part:
                continue
            coding, _, params = part.partition(";")
            if coding.strip() != "gzip":
                continue
            if not params:
                return True
            q_value = 1.0
            for param in params.split(";"):
                key, eq, val = param.strip().partition("=")
                if eq and key.strip() == "q":
                    try:
                        q_value = float(val.strip())
                    except ValueError:
                        q_value = 0.0
            if q_value > 0.0:
                return True
        return False

    def _maybe_gzip_body(self, body: bytes, *, min_bytes: int = 1024) -> tuple[bytes, bool]:
        if len(body) >= min_bytes and self._client_accepts_gzip():
            return gzip.compress(body, compresslevel=1), True
        return body, False

    def _send_raw_json_bytes(
        self,
        status: HTTPStatus,
        raw_body: bytes,
        *,
        gzipped_body: bytes | None = None,
    ) -> None:
        if len(raw_body) >= 1024 and self._client_accepts_gzip():
            body = gzipped_body if gzipped_body is not None else gzip.compress(raw_body, compresslevel=1)
            compressed = True
        else:
            body = raw_body
            compressed = False
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Vary", "Accept-Encoding")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError):
            pass

    def _send_json(self, status: HTTPStatus, payload: dict[str, object]) -> None:
        raw_body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_raw_json_bytes(status, raw_body)

    def _send_json_error(self, status: HTTPStatus, message: str, details: dict[str, object] | None = None) -> None:
        payload: dict[str, object] = {
            "status": "error",
            "message": message,
        }
        if details:
            payload.update(details)
        body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @property
    def app(self) -> DropboxBrowser:
        return self.server.app  # type: ignore[attr-defined]

    @property
    def sync_jobs(self) -> SyncJobManager:
        if self.app.sync_jobs is None:
            self.app.sync_jobs = SyncJobManager(self.app, workers=1)
        return self.app.sync_jobs

    @property
    def localhost_only_access(self) -> bool:
        return bool(getattr(self.server, "localhost_only_access", True))

    def _client_is_loopback(self) -> bool:
        host = str((self.client_address or ("", 0))[0]).strip()
        if not host:
            return False
        if host == "localhost":
            return True
        normalized = host.split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(normalized)
        except ValueError:
            if normalized.startswith("::ffff:"):
                try:
                    return ipaddress.ip_address(normalized.split(":", 3)[-1]).is_loopback
                except ValueError:
                    return False
            return False
        if addr.is_loopback:
            return True
        # IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1) is not is_loopback on some Pythons.
        ipv4_mapped = getattr(addr, "ipv4_mapped", None)
        return bool(ipv4_mapped is not None and ipv4_mapped.is_loopback)

    def _enforce_localhost_only_access(self) -> None:
        if not self.localhost_only_access:
            return
        if self._client_is_loopback():
            return
        raise BrowserError(HTTPStatus.FORBIDDEN, "Only localhost clients may access this server.")

    def _internal_http_base_url(self) -> str:
        port = getattr(self.server, "internal_http_port", None)
        if port is None:
            port = int(self.server.server_address[1])  # type: ignore[attr-defined]
        return f"http://127.0.0.1:{int(port)}"

    def _parse_single_backend_param(
        self,
        params: dict[str, list[str]],
        key: str = "backend",
    ) -> str | None:
        if key not in params:
            return None
        values = params[key]
        if len(values) != 1:
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"Repeated {key!r} parameter is not allowed.")
        raw = values[0]
        adapter = self.app.backend_registry.get(raw)
        return adapter.backend_id

    @staticmethod
    def _parse_single_optional_param(
        params: dict[str, list[str]],
        key: str,
    ) -> str | None:
        if key not in params:
            return None
        values = params[key]
        if len(values) != 1:
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"Repeated {key!r} parameter is not allowed.")
        return values[0]

    def _reject_unsupported_nondefault_backend(
        self,
        params: dict[str, list[str]],
        *,
        operation: str,
    ) -> None:
        backend_id = self._parse_single_backend_param(params, "backend")
        if backend_id is None:
            return
        adapter = self.app.backend_registry.get(backend_id)
        if backend_id != self.app.backend_registry.default_backend_id or adapter.is_local:
            raise BrowserError(
                HTTPStatus.NOT_IMPLEMENTED,
                f"{operation} is not yet supported for backend {backend_id!r}.",
            )

    def _resolve_browse_backend_access(
        self,
        params: dict[str, list[str]],
        *,
        operation: str,
    ):
        backend_id = self._parse_single_backend_param(params, "backend")
        adapter = (
            self.app.backend_registry.get(backend_id)
            if backend_id is not None
            else self.app.backend_registry.default_backend
        )
        if not adapter.capabilities.readable:
            raise BrowserError(
                HTTPStatus.FORBIDDEN,
                f"Backend {adapter.backend_id!r} is not readable.",
            )
        return backend_id, adapter

    def _enforce_legacy_route_backend_access(
        self,
        params: dict[str, list[str]],
        *,
        operation: str,
        require_writable: bool = False,
        local_write_only: bool = False,
    ) -> None:
        backend_id = self._parse_single_backend_param(params, "backend")
        if local_write_only:
            if backend_id is not None:
                adapter = self.app.backend_registry.get(backend_id)
                if not adapter.is_local:
                    raise BrowserError(
                        HTTPStatus.NOT_IMPLEMENTED,
                        f"{operation} is not yet supported for backend {backend_id!r}.",
                    )
            local_adapter = self.app.backend_registry.local_backend
            if local_adapter is not None and not local_adapter.capabilities.writable:
                raise BrowserError(
                    HTTPStatus.FORBIDDEN,
                    f"Backend {local_adapter.backend_id!r} does not allow writes.",
                )
            return

        default_adapter = self.app.backend_registry.default_backend
        if backend_id is not None:
            adapter = self.app.backend_registry.get(backend_id)
            if backend_id != default_adapter.backend_id or adapter.is_local:
                raise BrowserError(
                    HTTPStatus.NOT_IMPLEMENTED,
                    f"{operation} is not yet supported for backend {backend_id!r}.",
                )
        else:
            adapter = default_adapter
            if adapter.is_local:
                raise BrowserError(
                    HTTPStatus.NOT_IMPLEMENTED,
                    f"{operation} requires a remote default backend; active default backend is {adapter.backend_id!r}.",
                )
        if not adapter.capabilities.readable:
            raise BrowserError(
                HTTPStatus.FORBIDDEN,
                f"Backend {adapter.backend_id!r} is not readable.",
            )
        if require_writable and not adapter.capabilities.writable:
            raise BrowserError(
                HTTPStatus.FORBIDDEN,
                f"Backend {adapter.backend_id!r} does not allow writes.",
            )

    def _enforce_sync_direction_capabilities(self, *, to_remote: bool) -> None:
        default_adapter = self.app.backend_registry.default_backend
        local_adapter = self.app.backend_registry.local_backend
        if default_adapter.is_local:
            raise BrowserError(
                HTTPStatus.NOT_IMPLEMENTED,
                f"Sync requires a remote default backend; active default backend is {default_adapter.backend_id!r}.",
            )
        if to_remote:
            if not default_adapter.capabilities.writable:
                raise BrowserError(
                    HTTPStatus.FORBIDDEN,
                    f"Backend {default_adapter.backend_id!r} does not allow writes.",
                )
            if local_adapter is not None and not local_adapter.capabilities.readable:
                raise BrowserError(
                    HTTPStatus.FORBIDDEN,
                    f"Backend {local_adapter.backend_id!r} is not readable.",
                )
        else:
            if not default_adapter.capabilities.readable:
                raise BrowserError(
                    HTTPStatus.FORBIDDEN,
                    f"Backend {default_adapter.backend_id!r} is not readable.",
                )
            if local_adapter is not None and not local_adapter.capabilities.writable:
                raise BrowserError(
                    HTTPStatus.FORBIDDEN,
                    f"Backend {local_adapter.backend_id!r} does not allow writes.",
                )

    def serve_backends_endpoint(self) -> None:
        self._send_json(HTTPStatus.OK, self.app.public_backend_metadata())

    def do_GET(self) -> None:
        try:
            self._enforce_localhost_only_access()
            parsed = urlparse(self.path)
            if parsed.path == "/browse/endpoints/backends":
                self.serve_backends_endpoint()
            elif parsed.path == "/file":
                self.serve_file(parsed.query, inline=True)
            elif parsed.path == "/download":
                self.serve_file(parsed.query, inline=False)
            elif parsed.path == "/preview":
                self.render_preview(parsed.query)
            else:
                query_params = parse_qs(parsed.query, keep_blank_values=True) if parsed.query else {}
                if parsed.path in {"/logs", "/sync-status"} or parsed.path.startswith(ASSET_ROUTE_PREFIX):
                    if query_params:
                        self._reject_unsupported_nondefault_backend(query_params, operation=parsed.path)
                elif (
                    parsed.path in {"/", "/browse/endpoints/listing", "/browse/endpoints/search", "/folder-info", "/thumbnail", "/open-remote"}
                    or parsed.path.startswith(PHOTO_MAP_ENDPOINT_PREFIX)
                    or parsed.path.startswith(MUSIC_ENDPOINT_PREFIX)
                    or parsed.path.startswith(VIDEO_ENDPOINT_PREFIX)
                ):
                    self._resolve_browse_backend_access(query_params, operation=parsed.path)
                else:
                    self._enforce_legacy_route_backend_access(query_params, operation=parsed.path)
                if parsed.path == "/":
                    self.render_index(parsed.query)
                elif parsed.path == "/browse/endpoints/listing":
                    self.serve_browse_listing_endpoint(parsed.query)
                elif parsed.path == "/browse/endpoints/search":
                    self.serve_browse_search_endpoint(parsed.query)
                elif parsed.path == "/thumbnail":
                    self.serve_thumbnail(parsed.query)
                elif parsed.path == "/logs":
                    self.serve_logs(parsed.query)
                elif parsed.path == "/sync-status":
                    self.serve_sync_status(parsed.query)
                elif parsed.path == "/folder-info":
                    self.serve_folder_info(parsed.query)
                elif parsed.path == "/open-remote":
                    self.serve_open_remote(parsed.query)
                elif parsed.path.startswith(PHOTO_MAP_ENDPOINT_PREFIX):
                    self.serve_photo_map_endpoint(parsed.path, parsed.query)
                elif parsed.path.startswith(MUSIC_ENDPOINT_PREFIX):
                    self.serve_music_endpoint(parsed.path, parsed.query)
                elif parsed.path.startswith(VIDEO_ENDPOINT_PREFIX):
                    self.serve_video_endpoint(parsed.path, parsed.query)
                elif parsed.path.startswith(ASSET_ROUTE_PREFIX):
                    self.serve_asset(parsed.path)
                else:
                    raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")
        except BrowserError as exc:
            self.render_error(exc.status, exc.message)
        except Exception as exc:
            self.render_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def do_HEAD(self) -> None:
        try:
            self._enforce_localhost_only_access()
            parsed = urlparse(self.path)
            if parsed.path == "/file":
                self.serve_file(parsed.query, inline=True, head_only=True)
            elif parsed.path == "/download":
                self.serve_file(parsed.query, inline=False, head_only=True)
            elif parsed.path == "/preview":
                self.render_preview(parsed.query, head_only=True)
            else:
                query_params = parse_qs(parsed.query, keep_blank_values=True) if parsed.query else {}
                if parsed.path.startswith(ASSET_ROUTE_PREFIX):
                    if query_params:
                        self._reject_unsupported_nondefault_backend(query_params, operation=parsed.path)
                elif parsed.path in {"/", "/thumbnail", VIDEO_ENDPOINT_PREFIX + "thumbnail"}:
                    self._resolve_browse_backend_access(query_params, operation=parsed.path)
                else:
                    self._enforce_legacy_route_backend_access(query_params, operation=parsed.path)
                if parsed.path == "/":
                    self.render_index(parsed.query, head_only=True)
                elif parsed.path == "/thumbnail":
                    self.serve_thumbnail(parsed.query, head_only=True)
                elif parsed.path == VIDEO_ENDPOINT_PREFIX + "thumbnail":
                    self.serve_video_thumbnail(parsed.query, head_only=True)
                elif parsed.path.startswith(ASSET_ROUTE_PREFIX):
                    self.serve_asset(parsed.path, head_only=True)
                else:
                    raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")
        except BrowserError as exc:
            self.render_error(exc.status, exc.message, head_only=True)
        except Exception as exc:
            self.render_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc), head_only=True)

    def _drain_unread_request_body(self, max_bytes: int = 65536) -> None:
        if getattr(self, "_request_body_consumed", False):
            return
        raw_length = self.headers.get("Content-Length")
        if not raw_length:
            return
        try:
            length = int(raw_length)
        except ValueError:
            return
        if 0 < length <= max_bytes:
            prev_timeout = self.connection.gettimeout()
            try:
                self.connection.settimeout(0.05)
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read1(remaining) if hasattr(self.rfile, "read1") else self.rfile.read(remaining)
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass
            finally:
                try:
                    self.connection.settimeout(prev_timeout)
                except OSError:
                    pass
            self._request_body_consumed = True

    def do_POST(self) -> None:
        self._request_body_consumed = False
        try:
            self._enforce_localhost_only_access()
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query, keep_blank_values=True) if parsed.query else {}
            if parsed.path == "/client-log":
                if query_params:
                    self._reject_unsupported_nondefault_backend(query_params, operation=parsed.path)
            elif parsed.path == "/local-file":
                self._enforce_legacy_route_backend_access(
                    query_params,
                    operation=parsed.path,
                    local_write_only=True,
                )
            elif parsed.path == "/refresh-cache":
                if query_params:
                    self._resolve_browse_backend_access(query_params, operation=parsed.path)
            elif parsed.path in {"/sync", "/sync-batch-plan", "/sync-batch", "/sync-cancel", "/open-local-folder"}:
                pass
            elif parsed.path.startswith(PHOTO_MAP_ENDPOINT_PREFIX) or parsed.path.startswith(VIDEO_ENDPOINT_PREFIX):
                if query_params:
                    self._resolve_browse_backend_access(query_params, operation=parsed.path)
            else:
                self._enforce_legacy_route_backend_access(query_params, operation=parsed.path)
            if parsed.path == "/sync":
                self.handle_sync(query_params)
            elif parsed.path == "/local-file":
                self.handle_local_file()
            elif parsed.path == "/sync-batch-plan":
                self.handle_sync_batch_plan(query_params)
            elif parsed.path == "/sync-batch":
                self.handle_sync_batch(query_params)
            elif parsed.path == "/sync-cancel":
                self.handle_sync_cancel()
            elif parsed.path == "/local-only-delete-bat":
                self.handle_local_only_delete_bat()
            elif parsed.path == "/refresh-cache":
                self.handle_refresh_cache()
            elif parsed.path == "/client-log":
                self.handle_client_log()
            elif parsed.path == "/open-local-folder":
                self.handle_open_local_folder()
            elif parsed.path.startswith(PHOTO_MAP_ENDPOINT_PREFIX):
                self.handle_photo_map_endpoint(parsed.path)
            elif parsed.path.startswith(VIDEO_ENDPOINT_PREFIX):
                self.serve_video_endpoint_post(parsed.path)
            else:
                raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")
        except BrowserError as exc:
            self._drain_unread_request_body()
            if isinstance(exc.details, dict) and exc.details.get("json_error"):
                payload = {"error": exc.message}
                for key, value in exc.details.items():
                    if key != "json_error":
                        payload[key] = value
                body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self.send_response(exc.status)
                self.send_header("Content-Type", "application/json")
                self._send_no_store_headers()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.render_error(exc.status, exc.message)
        except Exception as exc:
            self._drain_unread_request_body()
            self.render_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def _redirect_canonical_page(self, route: str, params: dict[str, list[str]], **paths: str) -> bool:
        canonical = {key: [value] for key, value in paths.items() if key in params}
        schema = [str(PATH_SCHEMA_CANONICAL)]
        if not canonical or (params.get("path_schema") == schema and all(
            params[key] == value for key, value in canonical.items()
        )):
            return False
        query = urlencode({**params, **canonical, "path_schema": schema}, doseq=True)
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", route + "?" + query)
        self._send_no_store_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()
        return True

    @staticmethod
    def _browse_client_context(params: dict[str, list[str]]) -> tuple[str | None, int | None]:
        raw_client = (params.get("client_id", [""])[0] or "").strip()
        client_id = raw_client or None
        raw_seq = (params.get("nav_seq", [""])[0] or "").strip()
        nav_seq: int | None = None
        if raw_seq:
            try:
                parsed = int(raw_seq)
                if parsed >= 0:
                    nav_seq = parsed
            except (TypeError, ValueError):
                nav_seq = None
        return client_id, nav_seq

    def render_index(self, query: str, head_only: bool = False) -> None:
        render_started = time.perf_counter()
        params = parse_qs(query, keep_blank_values=True)
        backend_id, active_adapter = self._resolve_browse_backend_access(params, operation="/")
        active_only = params.get("active_only", [""])[0] == "1"
        path_remote = active_adapter.root if not active_adapter.is_local else None
        rel_path = http_path_param(params, remote=path_remote)
        reveal = http_path_param(params, remote=path_remote, key="reveal")
        if self._redirect_canonical_page("/", params, path=rel_path, reveal=reveal):
            return
        sort_key = "name"
        direction = "asc"
        use_shell_only = bool(getattr(self.app, "client_render", False))
        if use_shell_only:
            body = page_html(
                self.app,
                rel_path,
                [],
                sort_key,
                direction,
                params.get("msg", [""])[0],
                None,
                None,
                active_backend_id=active_adapter.backend_id,
                active_only=active_only,
            )
            self.send_html(
                HTTPStatus.OK,
                body,
                head_only=head_only,
            )
            return
        force_refresh = params.get("refresh", [""])[0] == "1"
        client_id, nav_seq = self._browse_client_context(params)
        page_time = time.time()
        snapshot = self.app.build_browse_snapshot(
            rel_path,
            sort_key,
            direction,
            force_refresh=force_refresh,
            page_time=page_time,
            queue_current_folder_metadata=True,
            load_child_folder_metadata=True,
            client_id=client_id,
            nav_seq=nav_seq,
            backend_id=backend_id,
            active_only=active_only,
        )

        html_started = time.perf_counter()
        body = page_html(
            self.app,
            snapshot.rel_path,
            snapshot.entries,
            snapshot.sort_key,
            snapshot.direction,
            params.get("msg", [""])[0],
            snapshot.folder_cache_map or None,
            snapshot.current_folder_cache,
            active_backend_id=active_adapter.backend_id,
            active_only=active_only,
        )
        html_elapsed_ms = round((time.perf_counter() - html_started) * 1000, 3)
        total_elapsed_ms = round((time.perf_counter() - render_started) * 1000, 3)
        if total_elapsed_ms >= workertrace.SLOW_OPERATION_THRESHOLD_MS:
            workertrace.record_diagnostic(
                "slow_render_index",
                rel_path=snapshot.rel_path,
                remote_path=snapshot.remote_path,
                force_refresh=snapshot.force_refresh,
                head_only=head_only,
                listing_source=snapshot.listing_source,
                row_count=len(snapshot.entries),
                timings_ms=dict(snapshot.timings_ms),
                html_elapsed_ms=html_elapsed_ms,
                total_elapsed_ms=total_elapsed_ms,
            )
        workertrace.append(
            "navigation_render_complete",
            rel_path=snapshot.rel_path,
            remote_path=snapshot.remote_path,
            force_refresh=snapshot.force_refresh,
            head_only=head_only,
            row_count=len(snapshot.entries),
            remote_folder_count=snapshot.remote_folder_count,
            folder_cache_hits=snapshot.folder_cache_hits,
            folder_cache_missing=snapshot.folder_cache_missing,
            folder_cache_requests=snapshot.folder_cache_requests,
            child_metadata_cached_hits=snapshot.folder_cache_hits,
            child_metadata_missing_count=snapshot.folder_cache_missing,
            child_metadata_requests_queued=snapshot.folder_cache_requests,
            child_metadata_requests_deferred=snapshot.folder_cache_missing,
            listing_source=snapshot.listing_source,
            notify_elapsed_ms=snapshot.timings_ms["notify"],
            list_elapsed_ms=snapshot.timings_ms["list"],
            current_cache_elapsed_ms=snapshot.timings_ms["current_cache"],
            folder_map_elapsed_ms=snapshot.timings_ms["folder_map"],
            status_elapsed_ms=snapshot.timings_ms["status"],
            sort_elapsed_ms=snapshot.timings_ms["sort"],
            html_elapsed_ms=html_elapsed_ms,
            total_elapsed_ms=total_elapsed_ms,
        )
        self.send_html(
            HTTPStatus.OK,
            body,
            head_only=head_only,
        )

    def render_preview(self, query: str, head_only: bool = False) -> None:
        params = parse_qs(query, keep_blank_values=True)
        rel_path = http_path_param(params, remote=self.app.remote)
        backend_id = self._parse_single_backend_param(params, "backend")
        pinned_backend_id = self._parse_single_backend_param(params, "pinned_backend")
        raw_pinned_ver = self._parse_single_optional_param(params, "pinned_version")
        pinned_version = (raw_pinned_ver or "").strip() or None
        raw_strict = self._parse_single_optional_param(params, "strict")
        strict_source = (raw_strict or "").strip().lower() in {"1", "true", "yes"}
        raw_source = self._parse_single_optional_param(params, "source")
        if raw_source is not None and raw_source not in {"remote", "local"}:
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"Unsupported source: {raw_source!r}.")
        default_backend = self.app.backend_registry.default_backend
        source = raw_source if raw_source is not None else ("local" if default_backend.is_local else "remote")
        if backend_id is None and pinned_backend_id is None and not default_backend.is_local and source != "remote":
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Only remote video previews are supported.")
        if self._redirect_canonical_page("/preview", params, path=rel_path):
            return
        if not rel_path:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Media preview is not available for this file type.")
        media_kind = "video" if is_video_thumbnailable(rel_path, False) else "photo" if is_thumbnailable_image(rel_path, False) else None
        if media_kind is None:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Media preview is not available for this file type.")
        resolved_pinned_backend: str | None = pinned_backend_id
        resolved_pinned_version: str | None = pinned_version
        effective_source = source
        if backend_id is not None or pinned_backend_id is not None or default_backend.is_local:
            ctx = ReadRequestContext(
                rel_path=rel_path,
                requested_backend_id=backend_id,
                legacy_source=raw_source,  # type: ignore[arg-type]
                strict_source=strict_source,
                pinned_backend_id=pinned_backend_id,
                pinned_version=pinned_version,
            )
            resolved = self.app.resolve_read_source(ctx)
            resolved_pinned_backend = resolved.resolved_backend_id
            resolved_pinned_version = resolved.source_version
            effective_source = "local" if resolved.is_local else "remote"
        elif not default_backend.capabilities.readable:
            raise BrowserError(
                HTTPStatus.FORBIDDEN,
                f"Backend {default_backend.backend_id!r} is not readable.",
            )
        self.send_html(
            HTTPStatus.OK,
            preview_html(
                rel_path=rel_path,
                source=effective_source,
                media_kind=media_kind,
                backend_id=backend_id or resolved_pinned_backend,
                pinned_backend_id=resolved_pinned_backend,
                pinned_version=resolved_pinned_version,
            ),
            head_only=head_only,
        )

    def _resolve_remote_file(self, rel_path: str) -> tuple[str, int]:
        # Directory listings prove identity. A stat is only a size fallback
        # when the unique sibling row does not include one, because a stat
        # can resolve a normalized spelling that lsjson still lists twice.
        resolved_rel_path, siblings = self.app.validate_remote_path(rel_path)
        name = canonical_basename(resolved_rel_path)
        chosen = siblings.get(name, [])
        if len(chosen) > 1:
            raise AmbiguousPathError("Remote file match is ambiguous.")
        if not chosen:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Remote file not found.")
        entry = chosen[0]
        if bool(entry.get("IsDir")):
            raise BrowserError(HTTPStatus.NOT_FOUND, "Remote file not found.")
        size = entry.get("Size")
        if size is not None:
            return resolved_rel_path, int(size)
        remote_path = remote_target(self.app.remote, resolved_rel_path)
        try:
            item = self.app.rclone.stat(remote_path)
        except BrowserError as exc:
            if exc.status != HTTPStatus.BAD_GATEWAY:
                raise
            raise BrowserError(HTTPStatus.BAD_GATEWAY, "Dropbox listing did not include the remote file size.") from exc
        if item.get("IsDir"):
            raise BrowserError(HTTPStatus.NOT_FOUND, "Remote file not found.")
        stat_size = item.get("Size")
        if stat_size is None:
            raise BrowserError(HTTPStatus.BAD_GATEWAY, "Dropbox listing did not include the remote file size.")
        return resolved_rel_path, int(stat_size)

    def _send_file_headers(
        self,
        *,
        plan: StreamPlan,
        content_type: str,
        disposition: str,
        name: str,
        resolved: ResolvedReadSource | None = None,
    ) -> None:
        self.send_response(plan.status)
        for key, value in stream_headers(plan, content_type=content_type, disposition=disposition, filename=name):
            self.send_header(key, value)
        if resolved is not None:
            self.send_header("X-Requested-Backend", resolved.requested_backend_id)
            self.send_header("X-Resolved-Backend", resolved.resolved_backend_id)
            self.send_header("X-Source-Version", resolved.source_version)
            if resolved.content_id:
                self.send_header("X-Content-Identity", resolved.content_id)
            if resolved.fallback_used:
                self.send_header("X-Source-Fallback", "1")
        self._send_no_store_headers()
        self.end_headers()

    def _send_unsatisfiable_range(self, file_size: int) -> None:
        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
        for key, value in unsatisfiable_range_headers(file_size):
            self.send_header(key, value)
        self._send_no_store_headers()
        self.end_headers()

    def serve_file(self, query: str, inline: bool, head_only: bool = False) -> None:
        params = parse_qs(query, keep_blank_values=True)
        rel_path = http_path_param(params, remote=self.app.remote)
        backend_id = self._parse_single_backend_param(params, "backend")
        pinned_backend_id = self._parse_single_backend_param(params, "pinned_backend")
        raw_pinned_ver = self._parse_single_optional_param(params, "pinned_version")
        pinned_version = (raw_pinned_ver or "").strip() or None
        raw_strict = self._parse_single_optional_param(params, "strict")
        strict_source = (raw_strict or "").strip().lower() in {"1", "true", "yes"}
        raw_source = self._parse_single_optional_param(params, "source")
        if raw_source is not None and raw_source not in {"remote", "local"}:
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"Unsupported source: {raw_source!r}.")
        legacy_source = raw_source
        video_session_id = (self._parse_single_optional_param(params, "video_session_id") or "").strip() or None
        default_backend = self.app.backend_registry.default_backend
        tagged_fast_path_eligible = (
            video_session_id is not None
            and legacy_source != "local"
        )
        tagged_request = tagged_fast_path_eligible
        name = canonical_basename(rel_path)
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        disposition = "inline" if inline else "attachment"

        # Explicit backend/pinned requests and legacy local/remote reads all share
        # the single Phase 1 read resolver (except active tagged video sessions
        # whose pinned metadata is already cached on the session).
        range_header = self.headers.get("Range")
        request_started = time.monotonic()
        remote_resolution_started = request_started
        remote_rel_path = rel_path
        remote_resolution_ms: float | None = None
        validation_result = "untagged"
        tagged_input_metadata = None
        tagged_video_session_manager = video_session_manager(self.app)
        resolved: ResolvedReadSource | None = None
        stream_adapter: RcloneBackendAdapter | None = None

        if tagged_request:
            log_video_debug(
                self.app,
                "tagged_input_http_request",
                session_id=video_session_id,
                requested_rel_path=rel_path,
                range_header=("" if range_header is None else range_header),
                head_only=head_only,
            )
            tagged_input_metadata, validation_result = tagged_video_session_manager.tagged_input_file_metadata(
                video_session_id,
                rel_path,
                expected_pinned_version=pinned_version,
            )
            if validation_result == "pinned_version_mismatch":
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    "Pinned source version does not match active video session.",
                )

        if tagged_input_metadata is not None:
            session_obj = tagged_input_metadata.session
            session_backend_id = session_obj.pinned_backend_id or session_obj.backend_id or default_backend.backend_id
            session_adapter = self.app.backend_registry.get(session_backend_id)
            if not session_adapter.capabilities.readable or session_adapter.is_local:
                tagged_input_metadata = None
            else:
                remote_rel_path = tagged_input_metadata.rel_path
                file_size = tagged_input_metadata.file_size
                remote_resolution_ms = 0.0
                rclone_target = session_obj.rclone_target or session_adapter.target(remote_rel_path)
                if isinstance(session_adapter, RcloneBackendAdapter):
                    stream_adapter = session_adapter
                rclone_client = (
                    session_adapter.rclone or self.app.rclone
                    if isinstance(session_adapter, RcloneBackendAdapter)
                    else self.app.rclone
                )
        loopback_pin_token = (params.get("loopback_pin", [""])[0] or "").strip()
        if tagged_input_metadata is None and loopback_pin_token:
            ephemeral_pin, pin_status = _lookup_ephemeral_read_pin(
                self.app,
                loopback_pin_token,
                rel_path,
                pinned_backend_id,
                pinned_version,
            )
            if pin_status == "pinned_version_mismatch":
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    "Pinned source version no longer matches; refusing to splice stream.",
                )
            if ephemeral_pin is not None and not ephemeral_pin.is_local:
                pin_adapter = self.app.backend_registry.get(ephemeral_pin.resolved_backend_id)
                if pin_adapter.capabilities.readable and isinstance(pin_adapter, RcloneBackendAdapter):
                    resolved = ephemeral_pin
                    remote_rel_path = ephemeral_pin.canonical_path
                    file_size = ephemeral_pin.size
                    rclone_target = str(ephemeral_pin.physical_path)
                    stream_adapter = pin_adapter
                    rclone_client = pin_adapter.rclone or self.app.rclone

        if tagged_input_metadata is None and resolved is None:
            ctx = ReadRequestContext(
                rel_path=rel_path,
                requested_backend_id=backend_id,
                legacy_source=raw_source,  # type: ignore[arg-type]
                strict_source=strict_source,
                pinned_backend_id=pinned_backend_id,
                pinned_version=pinned_version,
            )
            resolve_bid = pinned_backend_id or backend_id or self.app.backend_registry.default_backend_id
            resolve_ctx = self._pause_background_io("file_resolve", backend_id=resolve_bid) if not head_only else nullcontext()
            with resolve_ctx:
                resolved = self.app.resolve_read_source(ctx)
            if resolved.is_local:
                local_file = resolved.physical_path
                assert isinstance(local_file, Path)
                file_size = resolved.size
                try:
                    plan = plan_stream(range_header, file_size)
                except RangeNotSatisfiable:
                    self._send_unsatisfiable_range(file_size)
                    return
                self._send_file_headers(
                    plan=plan,
                    content_type=content_type,
                    disposition=disposition,
                    name=name,
                    resolved=resolved,
                )
                if head_only:
                    return
                with local_file.open("rb") as handle:
                    try:
                        copy_file_range(handle, self.wfile, plan)
                    except Exception as exc:
                        if is_client_disconnect(exc):
                            return
                        raise
                return
            remote_rel_path = resolved.canonical_path
            file_size = resolved.size
            rclone_target = str(resolved.physical_path)
            resolved_adapter = self.app.backend_registry.get(resolved.resolved_backend_id)
            if isinstance(resolved_adapter, RcloneBackendAdapter):
                stream_adapter = resolved_adapter
            rclone_client = (
                resolved_adapter.rclone or self.app.rclone
                if isinstance(resolved_adapter, RcloneBackendAdapter)
                else self.app.rclone
            )
            if tagged_request:
                remote_resolution_ms = round((time.monotonic() - remote_resolution_started) * 1000, 3)

        if file_size < 0:
            raise BrowserError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                "Remote file has unknown size (for example, a native cloud document) and cannot be streamed directly.",
            )
        try:
            plan = plan_stream(range_header, file_size)
        except RangeNotSatisfiable:
            if tagged_request:
                log_video_debug(
                    self.app,
                    "tagged_input_http_complete",
                    session_id=video_session_id,
                    requested_rel_path=rel_path,
                    rel_path=remote_rel_path,
                    range_header=("" if range_header is None else range_header),
                    validation_result=validation_result,
                    remote_resolution_ms=remote_resolution_ms,
                    selected_start=None,
                    selected_count=None,
                    file_size=file_size,
                    rclone_command_form="not_opened",
                    open_cat_to_first_byte_ms=None,
                    bytes_copied=0,
                    stream_duration_ms=0.0,
                    outcome="range_not_satisfiable",
                )
            self._send_unsatisfiable_range(file_size)
            return
        self._send_file_headers(
            plan=plan,
            content_type=content_type,
            disposition=disposition,
            name=name,
            resolved=resolved,
        )
        if head_only:
            if tagged_request:
                log_video_debug(
                    self.app,
                    "tagged_input_http_complete",
                    session_id=video_session_id,
                    requested_rel_path=rel_path,
                    rel_path=remote_rel_path,
                    range_header=("" if range_header is None else range_header),
                    validation_result=validation_result,
                    remote_resolution_ms=remote_resolution_ms,
                    selected_start=plan.start,
                    selected_count=plan.length,
                    file_size=file_size,
                    rclone_command_form=("cat_offset_count" if plan.is_partial else "cat_full"),
                    open_cat_to_first_byte_ms=None,
                    bytes_copied=0,
                    stream_duration_ms=0.0,
                    outcome="head_only",
                )
            return

        stream_backend_id = (
            stream_adapter.backend_id
            if stream_adapter is not None
            else (resolved.resolved_backend_id if resolved is not None else (backend_id or self.app.backend_registry.default_backend_id))
        )
        pause_bg_ctx = self._pause_background_io("file_stream", backend_id=stream_backend_id)
        pause_bg_ctx.__enter__()
        pause_bg_lock = threading.Lock()
        pause_bg_exited = False
        pause_bg_safety_timer: threading.Timer | None = None

        def _release_pause_bg() -> None:
            nonlocal pause_bg_exited
            with pause_bg_lock:
                if pause_bg_exited:
                    return
                pause_bg_exited = True
                timer = pause_bg_safety_timer
            if timer is not None:
                timer.cancel()
            pause_bg_ctx.__exit__(None, None, None)

        try:
            open_cat_started = time.monotonic()
            cat_flags = rclone_flags_for_adapter(stream_adapter) if stream_adapter is not None else ()
            try:
                proc = rclone_client.open_cat(
                    rclone_target,
                    offset=plan.start if plan.is_partial else None,
                    count=plan.length if plan.is_partial else None,
                    extra_args=cat_flags,
                )
            except TypeError:
                proc = rclone_client.open_cat(
                    rclone_target,
                    offset=plan.start if plan.is_partial else None,
                    count=plan.length if plan.is_partial else None,
                )
        except Exception:
            _release_pause_bg()
            raise
        # Keep background workers paused until the first byte arrives (with a 5s safety cap)
        # so rclone authentication / first-byte latency is protected without starving background work
        # during long steady-state streams.
        pause_bg_safety_timer = threading.Timer(5.0, _release_pause_bg)
        pause_bg_safety_timer.daemon = True
        pause_bg_safety_timer.start()
        open_cat_duration_ms = round((time.monotonic() - open_cat_started) * 1000, 3)
        assert proc.stdout is not None
        stream_idle_timeout = float(getattr(rclone_client, "STREAM_IDLE_TIMEOUT_SECONDS", 30.0))
        timed_stdout = _FirstByteTimingReader(
            proc.stdout,
            started_at=open_cat_started,
            on_first_read=_release_pause_bg,
            idle_timeout=stream_idle_timeout,
            on_stall=lambda: _kill_process_tree(proc),
        )
        stream_error: Exception | None = None
        wait_error: Exception | None = None
        stream_stats: StreamCopyStats | None = None
        outcome = "completed"
        try:
            if video_session_id is None:
                copy_exact(timed_stdout, self.wfile, plan.length)
            else:
                stream_stats = copy_exact_with_throttle(
                    timed_stdout,
                    self.wfile,
                    plan.length,
                    decision_fn=lambda: tagged_video_session_manager.tagged_input_throttle_decision(
                        video_session_id,
                        remote_rel_path,
                    ),
                    buffer_size=TAGGED_INPUT_COPY_BUFFER_SIZE,
                )
        except Exception as exc:
            stream_error = exc
            if isinstance(exc, StreamCopyCancelled):
                outcome = "stream_cancelled"
                log_video_debug(
                    self.app,
                    "tagged_input_stream_cancelled",
                    session_id=video_session_id,
                    rel_path=remote_rel_path,
                    throttle_mode=exc.decision.throttle_mode,
                    ahead_seconds=exc.decision.ahead_seconds,
                    sleep_seconds=float(exc.decision.sleep_seconds or 0.0),
                )
                if getattr(proc, "poll", lambda: None)() is None:
                    _kill_process_tree(proc)
                return
            if is_client_disconnect(exc):
                outcome = "client_disconnect"
                if getattr(proc, "poll", lambda: None)() is None:
                    _kill_process_tree(proc)
                return
            if getattr(proc, "poll", lambda: None)() is None:
                _kill_process_tree(proc)
            outcome = "stream_error"
            raise
        finally:
            _release_pause_bg()
            timed_stdout.close()
            try:
                proc.wait(timeout=10.0)
            except Exception as exc:
                wait_error = exc
                outcome = "wait_error"
                _kill_process_tree(proc)
            finally:
                rclone_client.finish_cat(proc, stream_error or wait_error)
            if tagged_request:
                bytes_copied = (
                    stream_stats.bytes_copied
                    if stream_stats is not None
                    else timed_stdout.bytes_read
                )
                log_video_debug(
                    self.app,
                    "tagged_input_http_complete",
                    session_id=video_session_id,
                    requested_rel_path=rel_path,
                    rel_path=remote_rel_path,
                    range_header=("" if range_header is None else range_header),
                    validation_result=validation_result,
                    remote_resolution_ms=remote_resolution_ms,
                    selected_start=plan.start,
                    selected_count=plan.length,
                    file_size=file_size,
                    rclone_command_form=("cat_offset_count" if plan.is_partial else "cat_full"),
                    open_cat_duration_ms=open_cat_duration_ms,
                    open_cat_to_first_byte_ms=timed_stdout.first_byte_elapsed_ms,
                    bytes_copied=bytes_copied,
                    stream_duration_ms=round((time.monotonic() - request_started) * 1000, 3),
                    outcome=outcome,
                )
            if wait_error is not None:
                raise wait_error
        if video_session_id is not None and stream_stats is not None:
            log_video_debug(
                self.app,
                "tagged_input_stream_complete",
                session_id=video_session_id,
                rel_path=remote_rel_path,
                bytes_copied=stream_stats.bytes_copied,
                sleep_seconds_total=stream_stats.sleep_seconds_total,
                decision_samples=stream_stats.decision_samples,
                throttle_mode=stream_stats.last_throttle_mode,
                ahead_seconds=stream_stats.last_ahead_seconds,
            )

    def _validate_legacy_pin_params(
        self,
        params: dict[str, list[str]],
        *,
        rel_path: str,
        source: str,
        operation: str,
        allow_local_pin: bool = False,
    ) -> tuple[str | None, str | None, str | None, ResolvedReadSource | None]:
        if source not in {"remote", "local"}:
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"Unsupported source: {source!r}.")
        backend_id = self._parse_single_backend_param(params, "backend")
        pinned_backend_id = self._parse_single_backend_param(params, "pinned_backend")
        raw_pinned_ver = self._parse_single_optional_param(params, "pinned_version")
        pinned_version = (raw_pinned_ver or "").strip() or None
        default_id = self.app.backend_registry.default_backend_id
        if backend_id is not None and pinned_backend_id is None:
            backend_adapter = self.app.backend_registry.get(backend_id)
            if source == "local" and not backend_adapter.is_local:
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    f"Conflicting parameters: source='local' cannot be combined with non-local backend {backend_id!r}.",
                )
            if source == "remote" and backend_adapter.is_local:
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    f"Conflicting parameters: source='remote' cannot be combined with local backend {backend_id!r}.",
                )
        if pinned_backend_id is not None:
            pinned_adapter = self.app.backend_registry.get(pinned_backend_id)
            if pinned_adapter.is_local:
                if not allow_local_pin or source != "local":
                    raise BrowserError(
                        HTTPStatus.NOT_IMPLEMENTED,
                        f"{operation} is not yet supported for pinned backend {pinned_backend_id!r}.",
                    )
            elif pinned_backend_id != default_id:
                raise BrowserError(
                    HTTPStatus.NOT_IMPLEMENTED,
                    f"{operation} is not yet supported for pinned backend {pinned_backend_id!r}.",
                )
            elif source == "local":
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    f"Conflicting parameters: source='local' cannot be combined with non-local pinned backend {pinned_backend_id!r}.",
                )
        resolved: ResolvedReadSource | None = None
        if pinned_version is not None:
            effective_pinned_backend = pinned_backend_id
            if effective_pinned_backend is None:
                if source == "local" and self.app.backend_registry.local_backend is not None:
                    effective_pinned_backend = self.app.backend_registry.local_backend.backend_id
                else:
                    effective_pinned_backend = default_id
            ctx = ReadRequestContext(
                rel_path=rel_path,
                requested_backend_id=backend_id,
                legacy_source=None if (backend_id is not None or pinned_backend_id is not None) else source,  # type: ignore[arg-type]
                strict_source=True,
                pinned_backend_id=effective_pinned_backend,
                pinned_version=pinned_version,
            )
            resolved = self.app.resolve_read_source(ctx)
        return backend_id, pinned_backend_id, pinned_version, resolved

    def _resolve_media_read_source(
        self,
        params: dict[str, list[str]],
        *,
        rel_path: str,
        operation: str,
    ) -> tuple[ResolvedReadSource, Any, bool]:
        """Resolve one media read/thumbnail/probe/subtitle/HLS request via the single read resolver.

        Precedence (Phase 5A H1):
        - When ``backend`` or ``pinned_backend`` is present, forward ``legacy_source`` ONLY if
          the caller explicitly passed ``source`` (never default absent ``source`` to ``remote``).
        - When neither ``backend`` nor ``pinned_backend`` is present and ``source`` is explicit,
          forward ``legacy_source`` directly (so ``source=remote`` under ``DefaultBackend=local``
          keeps returning 501).
        - When none of ``backend``, ``pinned_backend``, or ``source`` is present, use the active
          default backend (legacy strict-remote when default is remote; local when default is local).
        """
        del operation
        backend_id = self._parse_single_backend_param(params, "backend")
        pinned_backend_id = self._parse_single_backend_param(params, "pinned_backend")
        raw_pinned_ver = self._parse_single_optional_param(params, "pinned_version")
        pinned_version = (raw_pinned_ver or "").strip() or None
        raw_strict = self._parse_single_optional_param(params, "strict")
        strict_source = (raw_strict or "").strip().lower() in {"1", "true", "yes"}
        raw_source = self._parse_single_optional_param(params, "source")
        if raw_source is not None and raw_source not in {"remote", "local"}:
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"Unsupported source: {raw_source!r}.")

        default_adapter = self.app.backend_registry.default_backend
        if backend_id is not None or pinned_backend_id is not None:
            effective_legacy_source = raw_source
        elif raw_source is not None:
            effective_legacy_source = raw_source
        elif not default_adapter.is_local:
            effective_legacy_source = "remote"
        else:
            effective_legacy_source = None

        ctx = ReadRequestContext(
            rel_path=rel_path,
            requested_backend_id=backend_id,
            legacy_source=effective_legacy_source,  # type: ignore[arg-type]
            strict_source=strict_source,
            pinned_backend_id=pinned_backend_id,
            pinned_version=pinned_version,
        )
        resolved = self.app.resolve_read_source(ctx)
        resolved_adapter = self.app.backend_registry.get(resolved.resolved_backend_id)
        preserve_legacy_key = bool(
            backend_id is None
            and pinned_backend_id is None
            and pinned_version is None
            and (
                resolved.is_local
                or (
                    resolved.resolved_backend_id == "dropbox"
                    and default_adapter.backend_id == "dropbox"
                    and not default_adapter.is_local
                    and getattr(resolved_adapter, "root", None) == self.app.remote
                )
            )
        )
        return resolved, resolved_adapter, preserve_legacy_key

    def _photo_map_cache_namespace(self, adapter: Any) -> str | None:
        default_adapter = self.app.backend_registry.default_backend
        if (
            not adapter.is_local
            and adapter.backend_id == "dropbox"
            and default_adapter.backend_id == "dropbox"
            and getattr(adapter, "root", None) == self.app.remote
        ):
            return None
        return str(adapter.cache_namespace)

    def serve_thumbnail(self, query: str, head_only: bool = False) -> None:
        params = parse_qs(query, keep_blank_values=True)
        backend_id, active_adapter = self._resolve_browse_backend_access(params, operation="/thumbnail")
        path_remote = None if active_adapter.is_local else active_adapter.root
        rel_path = http_path_param(params, remote=path_remote)
        resolved, resolved_adapter, preserve_legacy_key = self._resolve_media_read_source(
            params,
            rel_path=rel_path,
            operation="/thumbnail",
        )
        service = self.app.thumbnail_service
        if service is None:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Thumbnail service is unavailable.")
        descriptor = service.descriptor_for_resolved_source(
            resolved,
            preserve_legacy_key=preserve_legacy_key,
        )
        rclone_client = (
            resolved_adapter.rclone or self.app.rclone
            if isinstance(resolved_adapter, RcloneBackendAdapter)
            else self.app.rclone
        )
        thumb_extra_args = (
            rclone_flags_for_adapter(resolved_adapter)
            if isinstance(resolved_adapter, RcloneBackendAdapter)
            else ()
        )
        pause_bg = (
            getattr(self.app.folder_cache, "pause_background_for_thumbnails", None)
            if self.app.folder_cache is not None and descriptor is not None and not descriptor.cache_path.exists()
            else None
        )
        if callable(pause_bg):
            try:
                thumb_pause_ctx = pause_bg(backend_id=resolved.resolved_backend_id)
            except TypeError:
                thumb_pause_ctx = pause_bg()
            with thumb_pause_ctx:
                try:
                    result = service.ensure_thumbnail(descriptor, rclone_client=rclone_client, extra_args=thumb_extra_args)
                except TypeError:
                    result = service.ensure_thumbnail(descriptor, rclone_client=rclone_client)
        else:
            try:
                result = service.ensure_thumbnail(descriptor, rclone_client=rclone_client, extra_args=thumb_extra_args)
            except TypeError:
                result = service.ensure_thumbnail(descriptor, rclone_client=rclone_client)
        self._send_thumbnail_result(result, head_only=head_only)

    def _send_thumbnail_result(self, result: ThumbnailResult, *, head_only: bool = False) -> None:
        if result.ok:
            assert result.path is not None
            body_size = result.path.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self._send_no_store_headers()
            self.send_header("Content-Length", str(body_size))
            self.end_headers()
            if head_only:
                return
            self.wfile.write(result.path.read_bytes())
            return
        if result.status == "unsupported":
            raise BrowserError(HTTPStatus.NOT_FOUND, "Thumbnail is not available for this file type.")
        if result.status in {"disabled", "failed", "timeout", "oversized"}:
            raise BrowserError(HTTPStatus.NOT_FOUND, result.error_message or "Thumbnail is unavailable.")
        raise BrowserError(HTTPStatus.NOT_FOUND, "Thumbnail was not found.")

    def serve_video_thumbnail(self, query: str, head_only: bool = False) -> None:
        params = parse_qs(query, keep_blank_values=True)
        backend_id, active_adapter = self._resolve_browse_backend_access(params, operation="/video/endpoints/thumbnail")
        path_remote = None if active_adapter.is_local else active_adapter.root
        rel_path = http_path_param(params, remote=path_remote)
        resolved, _resolved_adapter, preserve_legacy_key = self._resolve_media_read_source(
            params,
            rel_path=rel_path,
            operation="/video/endpoints/thumbnail",
        )
        service = self.app.video_thumbnail_service
        if service is None:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Video thumbnail service is unavailable.")
        descriptor = service.descriptor_for_resolved_source(
            resolved,
            preserve_legacy_key=preserve_legacy_key,
        )
        input_url = None
        pin_token = ""
        if not resolved.is_local:
            pin_token = _register_ephemeral_read_pin(self.app, resolved)
            input_params: dict[str, object] = {
                "path": resolved.canonical_path,
                "path_schema": PATH_SCHEMA_CANONICAL,
                "backend": resolved.requested_backend_id,
                "pinned_backend": resolved.resolved_backend_id,
                "pinned_version": resolved.source_version,
                "strict": "1",
                "loopback_pin": pin_token,
            }
            input_url = self._internal_http_base_url() + "/file?" + urlencode(input_params)
        pause_bg = (
            getattr(self.app.folder_cache, "pause_background_for_thumbnails", None)
            if self.app.folder_cache is not None and descriptor is not None and not descriptor.cache_path.exists()
            else None
        )
        try:
            if callable(pause_bg):
                try:
                    vthumb_pause_ctx = pause_bg(backend_id=resolved.resolved_backend_id)
                except TypeError:
                    vthumb_pause_ctx = pause_bg()
                with vthumb_pause_ctx:
                    result = service.ensure_thumbnail(descriptor, remote_input_url=input_url)
            else:
                result = service.ensure_thumbnail(descriptor, remote_input_url=input_url)
        finally:
            if pin_token:
                _unregister_ephemeral_read_pin(self.app, pin_token)
        self._send_video_thumbnail_result(result, head_only=head_only)

    def _send_video_thumbnail_result(self, result: VideoThumbnailResult, *, head_only: bool = False) -> None:
        if result.ok:
            assert result.path is not None
            body_size = result.path.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self._send_no_store_headers()
            self.send_header("Content-Length", str(body_size))
            self.end_headers()
            if not head_only:
                self.wfile.write(result.path.read_bytes())
            return
        if result.status == "unsupported":
            raise BrowserError(HTTPStatus.NOT_FOUND, "Video thumbnail is not available for this file type.")
        raise BrowserError(HTTPStatus.NOT_FOUND, result.error_message or "Video thumbnail is unavailable.")

    def serve_logs(self, query: str) -> None:
        params = parse_qs(query)
        since = int(params.get("since", ["0"])[0])
        since_upd = int(params.get("since_upd", ["0"])[0])
        body = _json.dumps(logstore.entries_since(since, since_upd)).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _browse_route_query_extras(
        self,
        *,
        backend_id: str | None = None,
        active_only: bool = False,
    ) -> dict[str, object]:
        extras: dict[str, object] = {}
        default_id = self.app.backend_registry.default_backend.backend_id
        if backend_id and backend_id != default_id:
            extras["backend"] = backend_id
        if active_only:
            extras["active_only"] = "1"
        return extras

    def _browse_breadcrumb_items(
        self,
        rel_path: str,
        *,
        backend_id: str | None = None,
        active_only: bool = False,
        root_name: str = "Dropbox",
    ) -> list[dict[str, str]]:
        extras = self._browse_route_query_extras(backend_id=backend_id, active_only=active_only)
        root_href = ("/?" + urlencode(extras)) if extras else "/"
        items = [{"name": root_name, "path": "", "href": root_href}]
        segments = logical_segments(rel_path) if rel_path else []
        for index, part in enumerate(segments, start=1):
            current = canonical_path(segments[:index])
            params: dict[str, object] = {"path": current, "path_schema": PATH_SCHEMA_CANONICAL}
            params.update(extras)
            items.append({
                "name": part,
                "path": current,
                "href": "/?" + urlencode(params),
            })
        return items

    def _serialize_browse_row(
        self,
        rel_path: str,
        row: dict[str, object],
        *,
        current_folder_cache: dict[str, object] | None,
        folder_cache_map: dict[str, object] | None,
        active_only: bool = False,
        _ctx: dict[str, object] | None = None,
    ) -> dict[str, object]:
        name = str(row["name"])
        child_path = child_canonical_path(rel_path, name)
        is_dir = bool(row["is_dir"])
        status = str(row.get("status_label") or ("Both" if row["remote"] and row["local"] else "Dropbox Only" if row["remote"] else "Local Only"))
        type_label = file_type(name, is_dir)
        icon_name = icon_for_entry(name, is_dir)
        if _ctx is not None:
            current_file_statuses = _ctx["current_file_statuses"]
            local_id = _ctx["local_id"]
            quoted_local_id = _ctx["quoted_local_id"]
            has_local_root = bool(_ctx["has_local_root"])
        else:
            has_local_root = bool(self.app.local_root)
            current_file_statuses = ((current_folder_cache or {}).get("file_statuses") or {}) if has_local_root else {}
            local_adapter = self.app.backend_registry.local_backend
            local_id = local_adapter.backend_id if local_adapter is not None else None
            quoted_local_id = quote_plus(local_id) if local_id else None
        source = "remote" if row["remote"] else "local"
        active_backend_id = row.get("active_backend_id")
        is_multi_row = "replicas" in row
        readable_in_active_view = bool(row.get("readable_in_active_view", True))
        if _ctx is not None and active_backend_id == _ctx["active_backend_id"]:
            route_extras = _ctx["route_extras"]
            quoted_active_id = _ctx["quoted_active_id"]
        else:
            active_id_key = str(active_backend_id) if active_backend_id else None
            route_extras = self._browse_route_query_extras(
                backend_id=active_id_key,
                active_only=active_only,
            )
            quoted_active_id = quote_plus(active_id_key) if active_id_key else None
        encoded_child_path = quote_plus(child_path)
        thumbnailable = is_thumbnailable_image(name, is_dir)
        video_thumbnailable = is_video_thumbnailable(name, is_dir)
        if is_dir:
            original_file_href = None
            download_href = None
            preview_href = None
            folder_params: dict[str, object] = {"path": child_path, "path_schema": PATH_SCHEMA_CANONICAL}
            folder_params.update(route_extras)
            folder_href = "/?" + urlencode(folder_params)
        else:
            folder_href = None
            if is_multi_row or active_backend_id:
                original_file_href = None
                download_href = None
                preview_href = None
            else:
                preview_query = f"path={encoded_child_path}&source={source}&path_schema={PATH_SCHEMA_CANONICAL}"
                original_file_href = "/file?" + preview_query
                download_href = "/download?" + preview_query
                preview_href = (
                    "/preview?" + preview_query
                    if video_thumbnailable and source == "remote"
                    else original_file_href
                )
        local_copy_path = None
        if self.app.local_root and row.get("local"):
            local_copy_path = row.get("local_path")
            if not local_copy_path:
                try:
                    display_path = self.app.local_display_path(
                        child_path,
                        backend_id=active_backend_id,
                        cache_only=True,
                    )
                except TypeError:
                    display_path = self.app.local_display_path(child_path)
                local_copy_path = str(display_path) if display_path is not None else None

        if is_dir:
            cached_folder = (
                (folder_cache_map or {}).get(name)
                if (row.get("remote") or is_multi_row or row.get("cached_size") is not None)
                else None
            )
            count_display = ""
            if is_multi_row:
                active_backend_id = row.get("active_backend_id")
                replicas_map = row.get("replicas") if isinstance(row.get("replicas"), dict) else {}
                active_rep = replicas_map.get(active_backend_id) if active_backend_id else None
                active_missing = isinstance(active_rep, dict) and active_rep.get("state") == PRESENCE_MISSING
                comp = row.get("comparison") if isinstance(row.get("comparison"), dict) else {}
                pending_backends = comp.get("pending_backends")
                if active_missing:
                    size_value = None
                    date_value = None
                    size_display = "—"
                    date_display = "—"
                    count_display = ""
                    metadata_complete = True
                else:
                    size_value = row.get("display_size") if row.get("display_size") is not None else row.get("cached_size")
                    date_value = row.get("display_mtime") if row.get("display_mtime") is not None else row.get("cached_mtime")
                    size_display = human_size(int(size_value)) if size_value is not None else "—"
                    date_display = display_date(float(date_value) if isinstance(date_value, (int, float)) else None)
                    if isinstance(pending_backends, list) and active_backend_id:
                        metadata_complete = active_backend_id not in pending_backends
                    else:
                        metadata_complete = bool(comp.get("complete", False))
                    if isinstance(cached_folder, dict):
                        file_count = cached_folder.get("file_count")
                        if file_count is not None:
                            count_display = f"{int(file_count):,} files"
            elif row.get("remote"):
                size_value = row.get("cached_size")
                date_value = row.get("cached_mtime")
                size_display = human_size(int(size_value)) if size_value is not None else "—"
                date_display = display_date(date_value if isinstance(date_value, (int, float)) else None)
                metadata_complete = False
                if isinstance(cached_folder, dict):
                    metadata_complete = bool(cached_folder.get("complete", False))
                    file_count = cached_folder.get("file_count")
                    if file_count is not None:
                        count_display = f"{int(file_count):,} files"
            else:
                size_value = row.get("cached_size")
                date_value = row.get("cached_mtime") if row.get("cached_mtime") is not None else row.get("local_mtime")
                size_display = human_size(int(size_value)) if size_value is not None else "—"
                date_display = display_date(date_value if isinstance(date_value, (int, float)) else None)
                metadata_complete = True
                if isinstance(cached_folder, dict):
                    metadata_complete = bool(cached_folder.get("complete", True))
                    file_count = cached_folder.get("file_count")
                    if file_count is not None:
                        count_display = f"{int(file_count):,} files"
            sync_directions: list[str] = []
        else:
            if is_multi_row and row.get("display_size") is not None:
                size_value = row.get("display_size")
            else:
                size_value = row.get("remote_size") if row.get("remote_size") is not None else row.get("local_size")
            if is_multi_row and row.get("display_mtime") is not None:
                date_value = row.get("display_mtime") or 0
            else:
                date_value = max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0) or 0
            size_display = human_size(int(size_value)) if size_value is not None else "—"
            date_display = display_date(float(date_value) if date_value else None)
            if (
                not is_multi_row
                and not row.get("ambiguous")
                and self.app.local_root
                and row.get("remote")
                and row.get("local")
                and name in current_file_statuses
            ):
                file_status = current_file_statuses.get(name, {})
                status = diff_label(file_status.get("diff_status"))
            sync_directions = []
            if self.app.local_root:
                if status == "Local Only":
                    sync_directions = ["local_to_dropbox"]
                elif status == "Dropbox Only":
                    sync_directions = ["dropbox_to_local"]
                elif status == "Has Diffs":
                    sync_directions = ["local_to_dropbox", "dropbox_to_local"]
            count_display = ""
            metadata_complete = True

        read_source_id = str(row.get("read_source") or "") if row.get("read_source") else None
        use_backend_thumbnail_params = bool(is_multi_row or active_backend_id is not None)
        thumbnail_source: str | None = None
        thumbnail_href: str | None = None
        video_thumbnail_source: str | None = None
        video_thumbnail_href: str | None = None
        multi_query: str | None = None
        if readable_in_active_view and not is_dir:
            if use_backend_thumbnail_params and active_backend_id:
                active_id_str = str(active_backend_id)
                multi_query = f"backend={quoted_active_id or quote_plus(active_id_str)}&path={encoded_child_path}&path_schema={PATH_SCHEMA_CANONICAL}"
                if local_id and read_source_id == local_id and active_id_str != local_id:
                    multi_query += f"&pinned_backend={quoted_local_id or quote_plus(local_id)}"
                resolved_thumb_source = "local" if (local_id and (read_source_id == local_id or active_id_str == local_id)) else "remote"
                if thumbnailable:
                    thumbnail_source = resolved_thumb_source
                    thumbnail_href = "/thumbnail?" + multi_query
                if video_thumbnailable:
                    video_thumbnail_source = resolved_thumb_source
                    video_thumbnail_href = "/video/endpoints/thumbnail?" + multi_query
            else:
                thumbnail_source = thumbnail_source_for_row(row, status_label=status) if thumbnailable else None
                if thumbnail_source is not None:
                    thumbnail_href = f"/thumbnail?path={encoded_child_path}&source={thumbnail_source}&path_schema={PATH_SCHEMA_CANONICAL}"
                video_thumbnail_source = video_thumbnail_source_for_row(row, status_label=status) if video_thumbnailable else None
                if video_thumbnail_source is not None:
                    video_thumbnail_href = f"/video/endpoints/thumbnail?path={encoded_child_path}&source={video_thumbnail_source}&path_schema={PATH_SCHEMA_CANONICAL}"

        sort_date_value = (
            date_value
            if is_multi_row
            else (
                row.get("cached_mtime")
                if is_dir and row.get("cached_mtime") is not None
                else max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0)
            )
        ) or 0
        sort_size_value = (
            size_value or 0
            if is_multi_row
            else (
                row.get("cached_size") or 0
                if is_dir
                else row.get("remote_size") or row.get("local_size") or 0
            )
        )
        ambiguous = bool(row.get("ambiguous"))
        if ambiguous or bool(row.get("type_conflict", False)):
            sync_directions = []

        if is_multi_row or active_backend_id:
            if not readable_in_active_view:
                original_file_href = None
                download_href = None
                preview_href = None
                source = None
            elif not is_dir and active_backend_id:
                if multi_query is None:
                    active_id_str = str(active_backend_id)
                    multi_query = f"backend={quote_plus(active_id_str)}&path={encoded_child_path}&path_schema={PATH_SCHEMA_CANONICAL}"
                    if local_id and read_source_id == local_id and active_id_str != local_id:
                        multi_query += f"&pinned_backend={quote_plus(local_id)}"
                original_file_href = "/file?" + multi_query
                download_href = "/download?" + multi_query
                preview_href = "/preview?" + multi_query if video_thumbnailable else original_file_href
                source = str(row.get("read_source") or active_backend_id)

        payload = {
            "id": f'{"folder" if is_dir else "file"}:{child_path}',
            "display_name": name,
            "path": child_path,
            "kind": "folder" if is_dir else "file",
            "is_dir": is_dir,
            "type_label": type_label,
            "icon_name": icon_name,
            "icon_href": "/assets/icons/material-icon-theme/" + icon_name,
            "thumbnailable": thumbnailable,
            "thumbnail_source": thumbnail_source,
            "thumbnail_href": thumbnail_href,
            "video_thumbnailable": video_thumbnailable,
            "video_thumbnail_source": video_thumbnail_source,
            "video_thumbnail_href": video_thumbnail_href,
            "media_kind": "video" if video_thumbnailable else "photo" if thumbnailable else None,
            "status_label": status,
            "status_class": status_class(status),
            "remote": bool(row["remote"]),
            "local": bool(row["local"]),
            "source": None if is_dir else source,
            "size_display": size_display,
            "count_display": count_display,
            "date_display": date_display,
            "metadata_complete": metadata_complete,
            "sort_name": filename_compare_key(name),
            "sort_type": type_label,
            "sort_status": status,
            "sort_size": int(sort_size_value),
            "sort_date": float(sort_date_value),
            "local_copy_path": local_copy_path,
            "preview_href": preview_href,
            "original_file_href": original_file_href,
            "download_href": download_href,
            "folder_href": folder_href,
            "sync": {
                "allowed": bool(self.app.local_root and not is_dir and not ambiguous and bool(sync_directions)),
                "directions": sync_directions,
            },
        }
        if ambiguous:
            payload["ambiguous"] = True
        if is_multi_row:
            payload["replicas"] = row["replicas"]
            payload["comparison"] = row["comparison"]
            payload["metadata_source"] = row.get("metadata_source")
            payload["readable_in_active_view"] = readable_in_active_view
            payload["read_source"] = row.get("read_source")
            payload["type_conflict"] = bool(row.get("type_conflict", False))
        return payload

    def _serialize_browse_rows_compact(
        self,
        rel_path: str,
        entries: list[dict[str, object]],
        *,
        current_folder_cache: dict[str, object] | None,
        folder_cache_map: dict[str, object] | None,
        active_only: bool = False,
        local_root_prefix: str | None = None,
        row_serialize_ctx: dict[str, object],
        multi_backend: bool = False,
        backend_states: dict[str, dict[str, object]] | None = None,
    ) -> tuple[list[list[object]], dict[str, object]]:
        has_local_root = bool(row_serialize_ctx["has_local_root"])
        current_file_statuses = row_serialize_ctx["current_file_statuses"]
        local_id = row_serialize_ctx["local_id"]
        quoted_local_id = row_serialize_ctx["quoted_local_id"]
        ctx_active_id = row_serialize_ctx["active_backend_id"]
        quoted_active_id = row_serialize_ctx["quoted_active_id"]
        route_extras = row_serialize_ctx["route_extras"]
        route_extras_query = ("&" + urlencode(route_extras)) if route_extras else ""

        effective_active_id = str(ctx_active_id) if (multi_backend and ctx_active_id) else None
        if not multi_backend and entries:
            first_active = entries[0].get("active_backend_id")
            if first_active:
                effective_active_id = str(first_active)
        effective_quoted_active_id = (
            quoted_active_id
            if (effective_active_id and effective_active_id == ctx_active_id)
            else (quote_plus(effective_active_id) if effective_active_id else None)
        )

        local_path_prefix = ""
        if local_root_prefix:
            local_path_prefix = local_root_prefix if local_root_prefix.endswith(os.sep) else (local_root_prefix + os.sep)

        rel_prefix = (rel_path + "/") if rel_path else ""

        type_table: list[str] = []
        type_idx_map: dict[str, int] = {}
        icon_table: list[str] = []
        icon_idx_map: dict[str, int] = {}
        status_table: list[str] = []
        status_idx_map: dict[str, int] = {}
        str_table: list[str] = []
        str_idx_map: dict[str, int] = {}
        state_table: list[str] = []
        state_idx_map: dict[str, int] = {}
        sync_dirs_table: list[list[str]] = [[]]
        sync_dirs_idx_map: dict[tuple[str, ...], int] = {(): 0}
        comparison_table: list[dict[str, object]] = []
        comparison_idx_map: dict[object, int] = {}

        backend_states_map = backend_states if isinstance(backend_states, dict) else {}
        backend_specs: list[dict[str, object]] = [
            {
                "backend_id": adapter.backend_id,
                "label": adapter.label or adapter.backend_id,
                "short_label": adapter.short_label or adapter.backend_id[:1].upper(),
                "cached_at": (backend_states_map.get(adapter.backend_id) or {}).get("cached_at"),
            }
            for adapter in self.app.backend_registry.backends
        ]
        backend_order = [str(spec["backend_id"]) for spec in backend_specs]

        def intern(table: list[str], idx_map: dict[str, int], value: str) -> int:
            idx = idx_map.get(value)
            if idx is None:
                idx = len(table)
                table.append(value)
                idx_map[value] = idx
            return idx

        def intern_comp(comp: dict[str, object]) -> int:
            if len(comp) <= 13:
                try:
                    eq_groups = comp.get("equality_groups")
                    eq_key = (
                        tuple((k, tuple(v)) for k, v in eq_groups.items())
                        if isinstance(eq_groups, dict)
                        else None
                    )
                    key: object = (
                        comp.get("policy"),
                        comp.get("content_identity"),
                        comp.get("complete"),
                        comp.get("partial"),
                        comp.get("all_equal"),
                        comp.get("known_diff"),
                        comp.get("type_conflict"),
                        comp.get("ambiguous"),
                        tuple(comp.get("pending_backends") or ()),
                        tuple(comp.get("error_backends") or ()),
                        tuple(comp.get("ambiguous_backends") or ()),
                        tuple(comp.get("unsupported_backends") or ()),
                        eq_key,
                    )
                    if len(comp) != sum(
                        1
                        for k in (
                            "policy", "content_identity", "complete", "partial",
                            "all_equal", "known_diff", "type_conflict", "ambiguous",
                            "pending_backends", "error_backends", "ambiguous_backends",
                            "unsupported_backends", "equality_groups",
                        )
                        if k in comp
                    ):
                        key = _json.dumps(comp, sort_keys=True, separators=(",", ":"))
                except TypeError:
                    key = _json.dumps(comp, sort_keys=True, separators=(",", ":"))
            else:
                key = _json.dumps(comp, sort_keys=True, separators=(",", ":"))
            idx = comparison_idx_map.get(key)
            if idx is None:
                idx = len(comparison_table)
                comparison_table.append(comp)
                comparison_idx_map[key] = idx
            return idx

        _BASE_REP_KEYS = frozenset((
            "backend_id", "label", "short_label", "state", "is_dir", "exact_name",
            "size", "mtime", "provider_id", "hashes", "equality_group",
            "complete", "partial", "error", "reason", "cached_at",
            "file_count", "recursive_size",
        ))
        _PRESENT_STATES = ("present", "stale")
        _EMPTY_DICT: dict[str, object] = {}
        _fc_map = folder_cache_map or {}
        compact_rows: list[list[object]] = []
        append_row = compact_rows.append

        for row in entries:
            name = str(row["name"])
            if "/" not in name and "\\" not in name and "%" not in name:
                child_path = (rel_prefix + name) if rel_prefix else name
                path_override: str | None = None
            else:
                child_path = child_canonical_path(rel_path, name)
                default_path = (rel_prefix + name) if rel_prefix else name
                path_override = None if child_path == default_path else child_path

            is_dir = bool(row["is_dir"])
            remote_flag = bool(row["remote"])
            local_flag = bool(row["local"])
            status = str(
                row.get("status_label")
                or ("Both" if remote_flag and local_flag else "Dropbox Only" if remote_flag else "Local Only")
            )
            type_label = file_type(name, is_dir)
            icon_name = icon_for_entry(name, is_dir)
            source: str | None = "remote" if remote_flag else "local"
            active_backend_id = row.get("active_backend_id")
            is_multi_row = "replicas" in row
            readable_in_active_view = bool(row.get("readable_in_active_view", True))
            thumbnailable = is_thumbnailable_image(name, is_dir)
            video_thumbnailable = is_video_thumbnailable(name, is_dir)

            local_copy_path: str | None = None
            if has_local_root and local_flag:
                raw_lp = row.get("local_path")
                if raw_lp:
                    local_copy_path = str(raw_lp)
                else:
                    try:
                        display_path = self.app.local_display_path(
                            child_path,
                            backend_id=active_backend_id,
                            cache_only=True,
                        )
                    except TypeError:
                        display_path = self.app.local_display_path(child_path)
                    local_copy_path = str(display_path) if display_path is not None else None

            if is_dir:
                cached_folder = (
                    _fc_map.get(name)
                    if (remote_flag or is_multi_row or row.get("cached_size") is not None)
                    else None
                )
                count_display = ""
                if is_multi_row:
                    replicas_map = row.get("replicas") if isinstance(row.get("replicas"), dict) else {}
                    active_rep = replicas_map.get(active_backend_id) if active_backend_id else None
                    active_missing = isinstance(active_rep, dict) and active_rep.get("state") == PRESENCE_MISSING
                    comp_dict = row.get("comparison") if isinstance(row.get("comparison"), dict) else {}
                    pending_backends = comp_dict.get("pending_backends")
                    if active_missing:
                        size_value = None
                        date_value = None
                        size_display = "—"
                        date_display = "—"
                        metadata_complete = True
                    else:
                        size_value = row.get("display_size") if row.get("display_size") is not None else row.get("cached_size")
                        date_value = row.get("display_mtime") if row.get("display_mtime") is not None else row.get("cached_mtime")
                        size_display = human_size(int(size_value)) if size_value is not None else "—"
                        date_display = display_date(float(date_value) if isinstance(date_value, (int, float)) else None)
                        if isinstance(pending_backends, list) and active_backend_id:
                            metadata_complete = active_backend_id not in pending_backends
                        else:
                            metadata_complete = bool(comp_dict.get("complete", False))
                        if isinstance(cached_folder, dict):
                            file_count = cached_folder.get("file_count")
                            if file_count is not None:
                                count_display = f"{int(file_count):,} files"
                elif remote_flag:
                    size_value = row.get("cached_size")
                    date_value = row.get("cached_mtime")
                    size_display = human_size(int(size_value)) if size_value is not None else "—"
                    date_display = display_date(date_value if isinstance(date_value, (int, float)) else None)
                    metadata_complete = False
                    if isinstance(cached_folder, dict):
                        metadata_complete = bool(cached_folder.get("complete", False))
                        file_count = cached_folder.get("file_count")
                        if file_count is not None:
                            count_display = f"{int(file_count):,} files"
                else:
                    size_value = row.get("cached_size")
                    date_value = row.get("cached_mtime") if row.get("cached_mtime") is not None else row.get("local_mtime")
                    size_display = human_size(int(size_value)) if size_value is not None else "—"
                    date_display = display_date(date_value if isinstance(date_value, (int, float)) else None)
                    metadata_complete = True
                    if isinstance(cached_folder, dict):
                        metadata_complete = bool(cached_folder.get("complete", True))
                        file_count = cached_folder.get("file_count")
                        if file_count is not None:
                            count_display = f"{int(file_count):,} files"
                sync_dirs: tuple[str, ...] = ()
            else:
                if is_multi_row and row.get("display_size") is not None:
                    size_value = row.get("display_size")
                else:
                    size_value = row.get("remote_size") if row.get("remote_size") is not None else row.get("local_size")
                if is_multi_row and row.get("display_mtime") is not None:
                    date_value = row.get("display_mtime") or 0
                else:
                    date_value = max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0) or 0
                size_display = human_size(int(size_value)) if size_value is not None else "—"
                date_display = display_date(float(date_value) if date_value else None)
                if (
                    not is_multi_row
                    and not row.get("ambiguous")
                    and has_local_root
                    and remote_flag
                    and local_flag
                    and name in current_file_statuses
                ):
                    file_status = current_file_statuses.get(name, {})
                    status = diff_label(file_status.get("diff_status"))
                if has_local_root:
                    if status == "Local Only":
                        sync_dirs = ("local_to_dropbox",)
                    elif status == "Dropbox Only":
                        sync_dirs = ("dropbox_to_local",)
                    elif status == "Has Diffs":
                        sync_dirs = ("local_to_dropbox", "dropbox_to_local")
                    else:
                        sync_dirs = ()
                else:
                    sync_dirs = ()
                count_display = ""
                metadata_complete = True

            read_source_id = str(row.get("read_source") or "") if row.get("read_source") else None
            use_backend_thumbnail_params = bool(is_multi_row or active_backend_id is not None)
            thumb_source: str | None = None
            if readable_in_active_view and not is_dir:
                if use_backend_thumbnail_params and active_backend_id:
                    active_id_str = str(active_backend_id)
                    if thumbnailable or video_thumbnailable:
                        thumb_source = (
                            "local"
                            if (local_id and (read_source_id == local_id or active_id_str == local_id))
                            else "remote"
                        )
                else:
                    if thumbnailable:
                        thumb_source = thumbnail_source_for_row(row, status_label=status)
                    elif video_thumbnailable:
                        thumb_source = video_thumbnail_source_for_row(row, status_label=status)

            sort_date_value = (
                date_value
                if is_multi_row
                else (
                    row.get("cached_mtime")
                    if is_dir and row.get("cached_mtime") is not None
                    else max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0)
                )
            ) or 0
            sort_size_value = (
                size_value or 0
                if is_multi_row
                else (
                    row.get("cached_size") or 0
                    if is_dir
                    else row.get("remote_size") or row.get("local_size") or 0
                )
            )
            ambiguous = bool(row.get("ambiguous"))
            type_conflict = bool(row.get("type_conflict", False))
            if ambiguous or type_conflict:
                sync_dirs = ()

            if is_multi_row or active_backend_id:
                if not readable_in_active_view:
                    source = None
                elif not is_dir and active_backend_id:
                    source = str(row.get("read_source") or active_backend_id)

            sync_allowed = bool(has_local_root and not is_dir and not ambiguous and bool(sync_dirs))
            sync_dirs_idx = sync_dirs_idx_map.get(sync_dirs)
            if sync_dirs_idx is None:
                sync_dirs_idx = len(sync_dirs_table)
                sync_dirs_table.append(list(sync_dirs))
                sync_dirs_idx_map[sync_dirs] = sync_dirs_idx

            flags = (
                (1 if is_dir else 0)
                | (2 if remote_flag else 0)
                | (4 if local_flag else 0)
                | (8 if thumbnailable else 0)
                | (16 if video_thumbnailable else 0)
                | (32 if metadata_complete else 0)
                | (64 if ambiguous else 0)
                | (128 if readable_in_active_view else 0)
                | (256 if type_conflict else 0)
                | (512 if is_multi_row else 0)
                | (1024 if sync_allowed else 0)
            )

            if name.isascii():
                sort_name_val: str | None = None
            else:
                ck = filename_compare_key(name)
                sort_name_val = None if ck == name.lower() else ck

            local_copy_encoded: str | None = None
            if local_copy_path is not None:
                if local_path_prefix and local_copy_path.startswith(local_path_prefix):
                    local_copy_encoded = local_copy_path[len(local_path_prefix):]
                else:
                    local_copy_encoded = "\x00" + local_copy_path

            source_idx = None if (is_dir or source is None) else intern(str_table, str_idx_map, source)
            thumb_src_idx = None if thumb_source is None else intern(str_table, str_idx_map, thumb_source)

            comp_idx: int | None = None
            meta_src_idx: int | None = None
            read_src_idx: int | None = None
            compact_replicas: list[list[object]] | None = None
            if is_multi_row:
                comp_obj = row.get("comparison")
                if isinstance(comp_obj, dict):
                    comp_idx = intern_comp(comp_obj)
                meta_src = row.get("metadata_source")
                if meta_src is not None:
                    meta_src_idx = intern(str_table, str_idx_map, str(meta_src))
                if read_source_id is not None:
                    read_src_idx = intern(str_table, str_idx_map, read_source_id)
                reps_dict = row["replicas"]
                compact_replicas = []
                for idx_b, bid in enumerate(backend_order):
                    rep = reps_dict.get(bid)
                    if not isinstance(rep, dict):
                        compact_replicas.append(None)  # type: ignore[arg-type]
                        continue
                    rep_state = str(rep.get("state") or "")
                    st_idx = intern(state_table, state_idx_map, rep_state)
                    present_like = rep_state in _PRESENT_STATES
                    expected_is_dir = is_dir if present_like else None
                    expected_exact = name if present_like else None
                    expected_complete = present_like or rep_state == "missing"
                    spec_b = backend_specs[idx_b]
                    expected_cached_at = spec_b["cached_at"] if present_like else None
                    extra: dict[str, object] | None = None
                    if rep.get("is_dir") != expected_is_dir:
                        extra = {"is_dir": rep.get("is_dir")}
                    if rep.get("exact_name") != expected_exact:
                        if extra is None:
                            extra = {}
                        extra["exact_name"] = rep.get("exact_name")
                    if rep.get("provider_id") is not None:
                        if extra is None:
                            extra = {}
                        extra["provider_id"] = rep.get("provider_id")
                    rep_hashes = rep.get("hashes")
                    if rep_hashes != _EMPTY_DICT:
                        if extra is None:
                            extra = {}
                        extra["hashes"] = rep_hashes
                    if rep.get("complete") is not expected_complete:
                        if extra is None:
                            extra = {}
                        extra["complete"] = rep.get("complete")
                    if rep.get("partial", False) is not False:
                        if extra is None:
                            extra = {}
                        extra["partial"] = rep.get("partial")
                    if rep.get("error") is not None:
                        if extra is None:
                            extra = {}
                        extra["error"] = rep.get("error")
                    if rep.get("reason") is not None:
                        if extra is None:
                            extra = {}
                        extra["reason"] = rep.get("reason")
                    if rep.get("cached_at") != expected_cached_at:
                        if extra is None:
                            extra = {}
                        extra["cached_at"] = rep.get("cached_at")
                    if rep.get("file_count") is not None:
                        if extra is None:
                            extra = {}
                        extra["file_count"] = rep.get("file_count")
                    if rep.get("recursive_size") is not None:
                        if extra is None:
                            extra = {}
                        extra["recursive_size"] = rep.get("recursive_size")
                    if rep.get("label") != spec_b["label"]:
                        if extra is None:
                            extra = {}
                        extra["label"] = rep.get("label")
                    if rep.get("short_label") != spec_b["short_label"]:
                        if extra is None:
                            extra = {}
                        extra["short_label"] = rep.get("short_label")
                    if not _BASE_REP_KEYS.issuperset(rep):
                        for rk, rv in rep.items():
                            if rk not in _BASE_REP_KEYS:
                                if extra is None:
                                    extra = {}
                                extra[rk] = rv
                    if extra is None:
                        compact_replicas.append([st_idx, rep.get("size"), rep.get("mtime"), rep.get("equality_group")])
                    else:
                        compact_replicas.append([st_idx, rep.get("size"), rep.get("mtime"), rep.get("equality_group"), extra])

            append_row([
                name,
                path_override,
                flags,
                intern(type_table, type_idx_map, type_label),
                intern(icon_table, icon_idx_map, icon_name),
                intern(status_table, status_idx_map, status),
                source_idx,
                size_display,
                count_display,
                date_display,
                sort_name_val,
                int(sort_size_value),
                float(sort_date_value),
                local_copy_encoded,
                thumb_src_idx,
                sync_dirs_idx,
                comp_idx,
                meta_src_idx,
                read_src_idx,
                compact_replicas,
            ])

        compact_meta: dict[str, object] = {
            "active_backend_id": effective_active_id,
            "quoted_active_id": effective_quoted_active_id,
            "local_backend_id": local_id,
            "quoted_local_id": quoted_local_id,
            "route_extras_query": route_extras_query,
            "local_path_prefix": local_path_prefix,
            "backends": backend_specs,
            "type_table": type_table,
            "icon_table": icon_table,
            "status_table": status_table,
            "str_table": str_table,
            "state_table": state_table,
            "sync_dirs_table": sync_dirs_table,
            "comparison_table": comparison_table,
        }
        return compact_rows, compact_meta

    def _notify_browse_page_load(
        self,
        active_adapter: Any,
        rel_path: str,
        client_id: str | None,
        nav_seq: int | None,
    ) -> None:
        fc = getattr(self.app, "folder_cache", None)
        if fc is not None and hasattr(fc, "notify_page_load"):
            try:
                fc.notify_page_load(
                    time.time(),
                    page_key=f"{active_adapter.backend_id}:{rel_path}",
                    client_id=client_id,
                    nav_seq=nav_seq,
                )
            except TypeError:
                fc.notify_page_load(time.time(), page_key=rel_path)

    def serve_browse_listing_endpoint(self, query: str) -> None:
        started = time.perf_counter()
        params = parse_qs(query, keep_blank_values=True)
        backend_id, active_adapter = self._resolve_browse_backend_access(
            params,
            operation="/browse/endpoints/listing",
        )
        active_only = params.get("active_only", [""])[0] == "1"
        path_remote = active_adapter.root if not active_adapter.is_local else None
        rel_path = http_path_param(params, remote=path_remote)
        sort_key = params.get("sort", ["name"])[0]
        direction = params.get("dir", ["asc"])[0]
        force_refresh = params.get("refresh", [""])[0] == "1"
        client_id, nav_seq = self._browse_client_context(params)
        use_compact = (
            params.get("compact", [""])[0] == "1"
            or (self.headers.get("X-Browse-Compact", "").strip() == "1" if getattr(self, "headers", None) is not None else False)
        )
        response_cache = get_listing_response_cache(self.app)
        if not force_refresh:
            response_cache_key = response_cache.build_cache_key(
                self.app,
                rel_path,
                active_adapter.backend_id,
                active_only,
                sort_key,
                direction,
                use_compact,
            )
            if response_cache_key is not None:
                cached_resp = response_cache.get(response_cache_key)
                if cached_resp is not None:
                    raw_cached, gz_cached, cached_row_count = cached_resp
                    self._notify_browse_page_load(active_adapter, rel_path, client_id, nav_seq)
                    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
                    workertrace.append(
                        "browse_listing_endpoint_complete",
                        rel_path=rel_path,
                        remote_path=active_adapter.target(rel_path) if not active_adapter.is_local else active_adapter.backend_id,
                        force_refresh=False,
                        listing_source="response_cache",
                        row_count=cached_row_count,
                        client_render=bool(getattr(self.app, "client_render", False)),
                        total_elapsed_ms=elapsed_ms,
                    )
                    self._send_raw_json_bytes(HTTPStatus.OK, raw_cached, gzipped_body=gz_cached)
                    return

        def _produce_listing_response() -> tuple[bytes, bytes | None, int]:
            return self._build_browse_listing_response(
                started=started,
                rel_path=rel_path,
                sort_key=sort_key,
                direction=direction,
                force_refresh=force_refresh,
                client_id=client_id,
                nav_seq=nav_seq,
                backend_id=backend_id,
                active_adapter=active_adapter,
                active_only=active_only,
                use_compact=use_compact,
                response_cache=response_cache,
            )

        if force_refresh:
            raw_body, gz_body, _row_count = _produce_listing_response()
            self._send_raw_json_bytes(HTTPStatus.OK, raw_body, gzipped_body=gz_body)
            return

        flight_key = (
            rel_path,
            active_adapter.backend_id,
            active_only,
            sort_key,
            direction,
            use_compact,
        )
        (raw_body, gz_body, row_count), coalesced = response_cache.run_singleflight(
            flight_key,
            _produce_listing_response,
        )
        if coalesced:
            self._notify_browse_page_load(active_adapter, rel_path, client_id, nav_seq)
            elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            workertrace.append(
                "browse_listing_endpoint_complete",
                rel_path=rel_path,
                remote_path=active_adapter.target(rel_path) if not active_adapter.is_local else active_adapter.backend_id,
                force_refresh=False,
                listing_source="singleflight_coalesced",
                row_count=row_count,
                client_render=bool(getattr(self.app, "client_render", False)),
                total_elapsed_ms=elapsed_ms,
            )
        self._send_raw_json_bytes(HTTPStatus.OK, raw_body, gzipped_body=gz_body)

    def _build_browse_listing_response(
        self,
        *,
        started: float,
        rel_path: str,
        sort_key: str,
        direction: str,
        force_refresh: bool,
        client_id: str | None,
        nav_seq: int | None,
        backend_id: str | None,
        active_adapter: Any,
        active_only: bool,
        use_compact: bool,
        response_cache: Any,
    ) -> tuple[bytes, bytes | None, int]:
        snapshot = self.app.build_browse_snapshot(
            rel_path,
            sort_key,
            direction,
            force_refresh=force_refresh,
            page_time=time.time(),
            queue_current_folder_metadata=True,
            load_child_folder_metadata=True,
            client_id=client_id,
            nav_seq=nav_seq,
            backend_id=backend_id,
            active_only=active_only,
        )
        current_local_folder = None
        local_note = "Local comparison disabled"
        local_root_prefix = None
        local_root_name = None
        if self.app.local_root:
            try:
                display_path = self.app.local_display_path(
                    snapshot.rel_path,
                    backend_id=active_adapter.backend_id,
                    cache_only=True,
                )
            except TypeError:
                display_path = self.app.local_display_path(snapshot.rel_path)
            current_local_folder = str(display_path) if display_path is not None else None
            local_note = f"Comparing with {self.app.local_root}"
            parent = str(self.app.local_root.parent)
            local_root_name = self.app.local_root.name or str(self.app.local_root)
            if not parent or parent == ".":
                local_root_prefix = ""
            elif parent.endswith(("\\", "/")):
                local_root_prefix = parent
            else:
                local_root_prefix = parent + "\\"
        active_id = snapshot.active_backend_id or active_adapter.backend_id
        refresh_params: dict[str, object] = {
            "path": snapshot.rel_path,
            "refresh": "1",
            "path_schema": PATH_SCHEMA_CANONICAL,
        }
        refresh_params.update(
            self._browse_route_query_extras(backend_id=active_id, active_only=active_only)
        )
        refresh_href = "/?" + urlencode(refresh_params)
        next_sort_direction = {
            key: ("desc" if snapshot.sort_key == key and snapshot.direction == "asc" else "asc")
            for key in ("name", "type", "status", "size", "date")
        }
        pending_metadata_paths = [
            child_canonical_path(snapshot.rel_path, str(entry["name"]))
            for entry in snapshot.entries
            if (
                bool(entry["is_dir"])
                and (
                    (
                        snapshot.multi_backend
                        and (
                            len((entry.get("comparison") or {}).get("pending_backends")) > 0
                            if isinstance((entry.get("comparison") or {}).get("pending_backends"), list)
                            else not bool((entry.get("comparison") or {}).get("complete"))
                        )
                    )
                    or (
                        not snapshot.multi_backend
                        and bool(entry["remote"])
                        and (
                            snapshot.folder_cache_map.get(str(entry["name"])) is None
                            or not bool((snapshot.folder_cache_map.get(str(entry["name"])) or {}).get("complete"))
                        )
                    )
                )
            )
        ]
        public_backends = self.app.public_backend_metadata()
        selection_payload = {
            "active_backend": snapshot.active_backend_id or active_adapter.backend_id,
            "default_backend": public_backends["default_backend"],
            "local_backend": public_backends["local_backend"],
            "active_only": bool(snapshot.active_only),
            "comparison_policy": "name_type_size",
            "content_identity": False,
            "backends": public_backends["backends"],
        }
        if snapshot.backend_states is not None:
            selection_payload["backend_states"] = snapshot.backend_states
        if snapshot.pending_comparison_backends:
            selection_payload["pending_comparison_backends"] = list(snapshot.pending_comparison_backends)
        remote_web_url, remote_web_label = remote_web_link_for_backend(
            self.app,
            active_adapter,
            snapshot.rel_path,
        )
        page_title = folder_page_title(
            self.app.remote,
            snapshot.rel_path,
            backend_label=active_adapter.label or active_adapter.backend_id,
            backend_root=(active_adapter.backend_id if active_adapter.is_local else active_adapter.root),
        )
        local_adapter = self.app.backend_registry.local_backend
        local_id = local_adapter.backend_id if local_adapter is not None else None
        row_serialize_ctx: dict[str, object] = {
            "has_local_root": bool(self.app.local_root),
            "current_file_statuses": ((snapshot.current_folder_cache or {}).get("file_statuses") or {}) if self.app.local_root else {},
            "local_id": local_id,
            "quoted_local_id": quote_plus(local_id) if local_id else None,
            "active_backend_id": active_id,
            "quoted_active_id": quote_plus(str(active_id)) if active_id else None,
            "route_extras": self._browse_route_query_extras(
                backend_id=str(active_id) if active_id else None,
                active_only=active_only,
            ),
        }
        if use_compact:
            serialized_rows, compact_meta = self._serialize_browse_rows_compact(
                snapshot.rel_path,
                snapshot.entries,
                current_folder_cache=snapshot.current_folder_cache,
                folder_cache_map=snapshot.folder_cache_map,
                active_only=active_only,
                local_root_prefix=local_root_prefix,
                row_serialize_ctx=row_serialize_ctx,
                multi_backend=bool(snapshot.multi_backend),
                backend_states=snapshot.backend_states,
            )
        else:
            compact_meta = None
            serialized_rows = [
                self._serialize_browse_row(
                    snapshot.rel_path,
                    row,
                    current_folder_cache=snapshot.current_folder_cache,
                    folder_cache_map=snapshot.folder_cache_map,
                    active_only=active_only,
                    _ctx=row_serialize_ctx,
                )
                for row in snapshot.entries
            ]
        payload = {
            "page": {
                "title": page_title,
                "remote": active_adapter.backend_id if active_adapter.is_local else active_adapter.root,
                "backend": snapshot.active_backend_id or active_adapter.backend_id,
                "path": snapshot.rel_path,
                "local_note": local_note,
                "current_local_folder": current_local_folder,
                "local_root_prefix": local_root_prefix,
                "local_root_name": local_root_name,
                "dropbox_home_url": dropbox_home_url(snapshot.rel_path),
                "remote_web_url": remote_web_url,
                "remote_web_label": remote_web_label,
                "backend_links": backend_folder_links_for_page(
                    self.app,
                    snapshot.rel_path,
                    current_local_folder,
                ),
                "refresh_href": refresh_href,
            },
            "selection": selection_payload,
            "breadcrumbs": self._browse_breadcrumb_items(
                snapshot.rel_path,
                backend_id=active_id,
                active_only=active_only,
                root_name=active_adapter.config.label or "Dropbox",
            ),
            "rows": serialized_rows,
            "pending_metadata_paths": pending_metadata_paths,
            "current_folder_info": {
                "path": snapshot.rel_path,
                "poll_current_file_statuses": bool(self.app.local_root) or bool(snapshot.pending_comparison_backends),
                "pending_comparison_backends": list(snapshot.pending_comparison_backends),
            },
            "sort": {
                "available": ["name", "type", "status", "size", "date"],
                "current_key": snapshot.sort_key,
                "current_direction": snapshot.direction,
                "next_direction": next_sort_direction,
            },
            "listing": {
                "source": snapshot.listing_source,
                "force_refresh": snapshot.force_refresh,
                "row_count": len(snapshot.entries),
                "remote_folder_count": snapshot.remote_folder_count,
                "remote_error": snapshot.remote_error,
                "stale": bool(snapshot.listing_stale),
                "stale_cached_at": snapshot.stale_cached_at,
                "stale_cached_display": display_date(snapshot.stale_cached_at) if snapshot.stale_cached_at else None,
            },
            "timings_ms": dict(snapshot.timings_ms),
        }
        if use_compact and compact_meta is not None:
            payload["compact_schema"] = 1
            payload["compact_meta"] = compact_meta
        json_elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        if json_elapsed_ms >= workertrace.SLOW_OPERATION_THRESHOLD_MS:
            workertrace.record_diagnostic(
                "slow_browse_listing_endpoint",
                rel_path=snapshot.rel_path,
                remote_path=snapshot.remote_path,
                force_refresh=snapshot.force_refresh,
                listing_source=snapshot.listing_source,
                row_count=len(snapshot.entries),
                remote_folder_count=snapshot.remote_folder_count,
                folder_cache_hits=snapshot.folder_cache_hits,
                folder_cache_missing=snapshot.folder_cache_missing,
                folder_cache_requests=snapshot.folder_cache_requests,
                client_render=bool(getattr(self.app, "client_render", False)),
                timings_ms=dict(snapshot.timings_ms),
                total_elapsed_ms=json_elapsed_ms,
            )
        workertrace.append(
            "browse_listing_endpoint",
            rel_path=snapshot.rel_path,
            remote_path=snapshot.remote_path,
            force_refresh=snapshot.force_refresh,
            listing_source=snapshot.listing_source,
            row_count=len(snapshot.entries),
            remote_folder_count=snapshot.remote_folder_count,
            folder_cache_hits=snapshot.folder_cache_hits,
            folder_cache_missing=snapshot.folder_cache_missing,
            folder_cache_requests=snapshot.folder_cache_requests,
            client_render=bool(getattr(self.app, "client_render", False)),
            notify_elapsed_ms=snapshot.timings_ms["notify"],
            list_elapsed_ms=snapshot.timings_ms["list"],
            current_cache_elapsed_ms=snapshot.timings_ms["current_cache"],
            folder_map_elapsed_ms=snapshot.timings_ms["folder_map"],
            status_elapsed_ms=snapshot.timings_ms["status"],
            sort_elapsed_ms=snapshot.timings_ms["sort"],
            total_elapsed_ms=json_elapsed_ms,
        )
        workertrace.append(
            "browse_listing_endpoint_complete",
            rel_path=snapshot.rel_path,
            remote_path=snapshot.remote_path,
            force_refresh=snapshot.force_refresh,
            listing_source=snapshot.listing_source,
            row_count=len(snapshot.entries),
            remote_folder_count=snapshot.remote_folder_count,
            folder_cache_hits=snapshot.folder_cache_hits,
            folder_cache_missing=snapshot.folder_cache_missing,
            folder_cache_requests=snapshot.folder_cache_requests,
            client_render=bool(getattr(self.app, "client_render", False)),
            notify_elapsed_ms=snapshot.timings_ms["notify"],
            list_elapsed_ms=snapshot.timings_ms["list"],
            current_cache_elapsed_ms=snapshot.timings_ms["current_cache"],
            folder_map_elapsed_ms=snapshot.timings_ms["folder_map"],
            status_elapsed_ms=snapshot.timings_ms["status"],
            sort_elapsed_ms=snapshot.timings_ms["sort"],
            total_elapsed_ms=json_elapsed_ms,
        )
        raw_body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
        gz_body: bytes | None = None
        if len(raw_body) >= 1024 and self._client_accepts_gzip():
            gz_body = gzip.compress(raw_body, compresslevel=1)
        if (
            not force_refresh
            and len(snapshot.entries) >= 50
            and not snapshot.listing_stale
            and snapshot.listing_source != "stale_while_revalidate"
            and not snapshot.remote_error
            and not pending_metadata_paths
            and not snapshot.pending_comparison_backends
        ):
            store_key = response_cache.build_cache_key(
                self.app,
                snapshot.rel_path,
                active_id,
                active_only,
                snapshot.sort_key,
                snapshot.direction,
                use_compact,
            )
            if store_key is not None:
                if gz_body is None and len(raw_body) >= 1024:
                    gz_body = gzip.compress(raw_body, compresslevel=1)
                response_cache.put(store_key, raw_body, gz_body, len(snapshot.entries))
        return raw_body, gz_body, len(snapshot.entries)

    def _serve_search_session_payload(self, payload: dict, *, started: float) -> None:
        result_serialization_started = time.perf_counter()
        serialized_results = [
            dict(
                self._serialize_browse_row(
                    parent_canonical_path(str(row["path"])),
                    row,
                    current_folder_cache=None,
                    folder_cache_map=(
                        {str(row["name"]): row.get("search_child_folder_cache")}
                        if bool(row.get("is_dir"))
                        else None
                    ),
                ),
                relative_path=str(row.get("relative_path") or ""),
            )
            for row in payload.get("results", [])
        ]
        result_serialization_elapsed_ms = round((time.perf_counter() - result_serialization_started) * 1000, 3)
        payload["results"] = serialized_results
        status = payload.get("status")
        if isinstance(status, dict):
            status["response_serialization_elapsed_ms"] = result_serialization_elapsed_ms
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        search = payload.get("search") if isinstance(payload.get("search"), dict) else {}
        status = payload.get("status") if isinstance(payload.get("status"), dict) else {}
        workertrace.append(
            "browse_search_endpoint",
            rel_path=str((payload.get("root") or {}).get("path") or ""),
            remote_path=str((payload.get("root") or {}).get("remote_path") or ""),
            recursive=bool(search.get("recursive", True)),
            query=str(search.get("query") or ""),
            session_id=payload.get("session_id"),
            cache_status=status.get("cache_status"),
            complete=bool(status.get("complete")),
            pending=bool(status.get("pending")),
            search_scan_complete=bool(status.get("search_scan_complete")),
            result_count=int(search.get("result_count") or 0),
            batch_result_count=len(serialized_results),
            first_batch_result_count=int(search.get("first_batch_result_count") or 0),
            scanned_folder_count=int(search.get("scanned_folder_count") or 0),
            scanned_direct_item_count=int(status.get("scanned_direct_item_count") or 0),
            hydrated_row_count=int(status.get("hydrated_row_count") or 0),
            folder_cache_record_read_count=int(status.get("folder_cache_record_read_count") or 0),
            planning_elapsed_ms=float(status.get("planning_elapsed_ms") or 0.0),
            candidate_scan_elapsed_ms=float(status.get("candidate_scan_elapsed_ms") or 0.0),
            row_hydration_elapsed_ms=float(status.get("row_hydration_elapsed_ms") or 0.0),
            response_serialization_elapsed_ms=result_serialization_elapsed_ms,
            client_render=bool(getattr(self.app, "client_render", False)),
            total_elapsed_ms=elapsed_ms,
        )
        self._send_json(HTTPStatus.OK, payload)

    def serve_browse_search_endpoint(self, query: str) -> None:
        started = time.perf_counter()
        params = parse_qs(query, keep_blank_values=True)
        backend_id, active_adapter = self._resolve_browse_backend_access(params, operation="/browse/endpoints/search")
        active_only = params.get("active_only", [""])[0].strip().lower() in {"1", "true", "yes"}
        path_remote = None if active_adapter.is_local else active_adapter.root
        rel_path = http_path_param(params, remote=path_remote)
        recursive = params.get("recursive", ["1"])[0]
        if recursive not in {"1", "true", "True"}:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Recursive cached search requires recursive=1.")
        session_mode = params.get("session", [""])[0]
        session_id = params.get("session_id", [""])[0]
        effective_search_backend = active_adapter.backend_id if (backend_id is not None or active_adapter.is_local) else None
        if session_mode == "1" or session_id:
            try:
                limit = int(params.get("limit", ["100"])[0])
            except (TypeError, ValueError):
                raise BrowserError(HTTPStatus.BAD_REQUEST, "Search limit must be an integer.")
            if limit < 1 or limit > 5000:
                raise BrowserError(HTTPStatus.BAD_REQUEST, "Search limit must be between 1 and 5000.")
            if session_id and params.get("cancel", [""])[0] in {"1", "true", "True"}:
                payload = self.app.cancel_cached_search_session(
                    session_id,
                    backend_id=active_adapter.backend_id if backend_id is not None else None,
                )
            elif session_id:
                payload = self.app.poll_cached_search_session(
                    session_id,
                    limit=limit,
                    backend_id=active_adapter.backend_id if backend_id is not None else None,
                )
            else:
                payload = self.app.start_cached_search_session(
                    rel_path,
                    params.get("query", [""])[0],
                    recursive=True,
                    limit=limit,
                    backend_id=effective_search_backend,
                    active_only=active_only,
                )
            self._serve_search_session_payload(payload, started=started)
            return
        snapshot = self.app.build_cached_recursive_search(
            rel_path,
            params.get("query", [""])[0],
            backend_id=effective_search_backend,
            active_only=active_only,
            recursive=True,
        )
        root_label = canonical_basename(snapshot.rel_path) or str(getattr(active_adapter.config, "label", "") or active_adapter.backend_id or "Dropbox")
        result_serialization_started = time.perf_counter()
        serialized_results = [
            dict(
                self._serialize_browse_row(
                    parent_canonical_path(str(row["path"])),
                    row,
                    current_folder_cache=None,
                    folder_cache_map=(
                        {str(row["name"]): row.get("search_child_folder_cache")}
                        if bool(row.get("is_dir"))
                        else None
                    ),
                ),
                relative_path=str(row.get("relative_path") or ""),
            )
            for row in snapshot.entries
        ]
        result_serialization_elapsed_ms = round((time.perf_counter() - result_serialization_started) * 1000, 3)
        payload = {
            "root": {
                "remote_path": snapshot.remote_path,
                "path": snapshot.rel_path,
                "display_name": root_label,
            },
            "search": {
                "query": snapshot.query,
                "recursive": True,
                "result_count": len(snapshot.entries),
                "scanned_folder_count": snapshot.scanned_folder_count,
                "scanned_direct_item_count": snapshot.scanned_direct_item_count,
                "hydrated_row_count": snapshot.hydrated_row_count,
                "first_batch_result_count": len(serialized_results),
            },
            "status": {
                "cache_status": snapshot.cache_status,
                "complete": snapshot.complete,
                "pending": snapshot.pending,
                "pending_folder_count": snapshot.pending_folder_count,
                "queued_folder_count": snapshot.queued_folder_count,
                "missing_folder_count": snapshot.missing_folder_count,
                "missing_listing_count": snapshot.missing_listing_count,
                "message": (
                    "Cached recursive search is complete."
                    if snapshot.complete
                    else "Recursive search is loading cached metadata."
                    if snapshot.pending
                    else "Recursive search results are partial until more cached listings arrive."
                    if snapshot.cache_status == "partial"
                    else "No cached recursive search data is available for this folder yet."
                ),
                "generated_at": snapshot.generated_at,
                "scanned_direct_item_count": snapshot.scanned_direct_item_count,
                "hydrated_row_count": snapshot.hydrated_row_count,
                "folder_cache_record_read_count": snapshot.folder_cache_record_read_count,
                "planning_elapsed_ms": snapshot.planning_elapsed_ms,
                "candidate_scan_elapsed_ms": snapshot.candidate_scan_elapsed_ms,
                "row_hydration_elapsed_ms": snapshot.row_hydration_elapsed_ms,
                "response_serialization_elapsed_ms": result_serialization_elapsed_ms,
                "snapshot_cache_hit": snapshot.snapshot_cache_hit,
                "snapshot_cache_entry_count": len(getattr(self.app, "_search_snapshot_cache", [])),
            },
            "results": serialized_results,
        }
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        if elapsed_ms >= workertrace.SLOW_OPERATION_THRESHOLD_MS:
            workertrace.record_diagnostic(
                "slow_browse_search_endpoint",
                rel_path=snapshot.rel_path,
                remote_path=snapshot.remote_path,
                recursive=True,
                query=snapshot.query,
                cache_status=snapshot.cache_status,
                complete=snapshot.complete,
                pending=snapshot.pending,
                result_count=len(snapshot.entries),
                scanned_folder_count=snapshot.scanned_folder_count,
                queued_folder_count=snapshot.queued_folder_count,
                pending_folder_count=snapshot.pending_folder_count,
                missing_folder_count=snapshot.missing_folder_count,
                missing_listing_count=snapshot.missing_listing_count,
                scanned_direct_item_count=snapshot.scanned_direct_item_count,
                hydrated_row_count=snapshot.hydrated_row_count,
                first_batch_result_count=len(serialized_results),
                folder_cache_record_read_count=snapshot.folder_cache_record_read_count,
                planning_elapsed_ms=snapshot.planning_elapsed_ms,
                candidate_scan_elapsed_ms=snapshot.candidate_scan_elapsed_ms,
                row_hydration_elapsed_ms=snapshot.row_hydration_elapsed_ms,
                response_serialization_elapsed_ms=result_serialization_elapsed_ms,
                snapshot_cache_hit=snapshot.snapshot_cache_hit,
                snapshot_cache_entry_count=len(getattr(self.app, "_search_snapshot_cache", [])),
                client_render=bool(getattr(self.app, "client_render", False)),
                total_elapsed_ms=elapsed_ms,
            )
        workertrace.append(
            "browse_search_endpoint",
            rel_path=snapshot.rel_path,
            remote_path=snapshot.remote_path,
            recursive=True,
            query=snapshot.query,
            cache_status=snapshot.cache_status,
            complete=snapshot.complete,
            pending=snapshot.pending,
            result_count=len(snapshot.entries),
            scanned_folder_count=snapshot.scanned_folder_count,
            queued_folder_count=snapshot.queued_folder_count,
            pending_folder_count=snapshot.pending_folder_count,
            missing_folder_count=snapshot.missing_folder_count,
            missing_listing_count=snapshot.missing_listing_count,
            scanned_direct_item_count=snapshot.scanned_direct_item_count,
            hydrated_row_count=snapshot.hydrated_row_count,
            first_batch_result_count=len(serialized_results),
            folder_cache_record_read_count=snapshot.folder_cache_record_read_count,
            planning_elapsed_ms=snapshot.planning_elapsed_ms,
            candidate_scan_elapsed_ms=snapshot.candidate_scan_elapsed_ms,
            row_hydration_elapsed_ms=snapshot.row_hydration_elapsed_ms,
            response_serialization_elapsed_ms=result_serialization_elapsed_ms,
            snapshot_cache_hit=snapshot.snapshot_cache_hit,
            snapshot_cache_entry_count=len(getattr(self.app, "_search_snapshot_cache", [])),
            client_render=bool(getattr(self.app, "client_render", False)),
            total_elapsed_ms=elapsed_ms,
        )
        self._send_json(HTTPStatus.OK, payload)

    def serve_sync_status(self, query: str) -> None:
        params = parse_qs(query)
        op_id = params.get("id", [""])[0]
        op = syncstate.get(op_id)
        if op is None:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Sync operation not found.")
        body = _json.dumps(op).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve_folder_info(self, query: str) -> None:
        started = time.perf_counter()
        params = parse_qs(query, keep_blank_values=True)
        backend_id, active_adapter = self._resolve_browse_backend_access(params, operation="/folder-info")

        schema = http_path_schema(params)
        path_remote = active_adapter.root if not active_adapter.is_local else None
        rel_paths: list[str] = []
        seen_paths: set[str] = set()
        for rel_path_raw in params.get("paths", []):
            rel_path = parse_http_path(rel_path_raw, schema, remote=path_remote)
            if rel_path not in seen_paths:
                rel_paths.append(rel_path)
                seen_paths.add(rel_path)
        current_rel = http_path_param(params, remote=path_remote, key="current") if "current" in params else None
        if current_rel is not None and current_rel not in seen_paths:
            rel_paths.append(current_rel)
        client_id, nav_seq = self._browse_client_context(params)
        active_only = params.get("active_only", [""])[0] == "1"
        use_multi = (
            backend_id is not None
            or active_only
            or not self.app.backend_registry.is_legacy_browse_topology()
        )
        if use_multi:
            poll = self.app.poll_folder_info(
                rel_paths,
                current_rel=current_rel,
                backend_id=active_adapter.backend_id,
                active_only=active_only,
                client_id=client_id,
                nav_seq=nav_seq,
            )
            workertrace.append(
                "folder_info_poll",
                path_count=len(rel_paths),
                requested_count=poll["requested_count"],
                backend_id=active_adapter.backend_id,
                current_rel=current_rel,
                client_id=client_id,
                stale_nav=poll["stale_nav"],
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
            )
            body = _json.dumps({
                "results": poll["results"],
                "selection": {
                    "active_backend": active_adapter.backend_id,
                    "comparison_policy": "name_type_size",
                    "content_identity": False,
                },
            }).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self._send_no_store_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        cache = self.app.folder_cache
        request_page_time: float | None = None
        stale_nav = False
        browse_consumer: str | None = None
        if cache:
            is_stale_fn = getattr(cache, "is_stale_client_nav", None)
            if callable(is_stale_fn):
                stale_nav = bool(is_stale_fn(client_id, nav_seq))
            if not stale_nav:
                touch_fn = getattr(cache, "touch_browse_client", None)
                if callable(touch_fn):
                    touch_fn(client_id, current_rel)
            if current_rel is not None:
                consumer_fn = getattr(cache, "browse_consumer", None)
                browse_consumer = consumer_fn(current_rel, client_id) if callable(consumer_fn) else f"browse:{current_rel}"
            if current_rel is not None and hasattr(cache, "page_epoch_for"):
                try:
                    request_page_time = cache.page_epoch_for(current_rel, client_id=client_id)
                except TypeError:
                    request_page_time = cache.page_epoch_for(current_rel)
            else:
                request_page_time = time.time()
        results: dict = {}
        requested_count = 0
        status_counts: dict[str, int] = {}
        for rel_path in rel_paths:
            if not cache:
                results[rel_path] = {"status": "unavailable"}
                status_counts["unavailable"] = status_counts.get("unavailable", 0) + 1
                continue
            full_remote = remote_target(self.app.remote, rel_path)
            st = cache.status(full_remote)
            status_counts[st] = status_counts.get(st, 0) + 1
            if st in ("complete", "partial"):
                data = cache.get(full_remote) or {}
                sz = data.get("size")
                fc = data.get("file_count")
                file_statuses = data.get("file_statuses", {})
                if rel_path == current_rel and self.app.local_root:
                    file_statuses = self.app.file_statuses_for_entries(self.app.list_entries(rel_path))
                results[rel_path] = {
                    "status": st,
                    "complete": data.get("complete", st == "complete"),
                    "diff_status": data.get("diff_status"),
                    "diff_complete": data.get("diff_complete", False),
                    "first_diff_path": data.get("first_diff_path"),
                    "file_statuses": file_statuses,
                    "size_display": human_size(sz) if sz is not None else "—",
                    "size_sort_value": sz or 0,
                    "count_display": f"{fc:,} files" if fc is not None else "",
                    "date_display": display_date(data.get("newest_mtime")),
                    "date_sort_value": data.get("newest_mtime") or 0,
                }
                if st == "partial" and not stale_nav and hasattr(cache, "record_state"):
                    # Retain this client's demand on partial folders and resume
                    # any idle/disk-only/post-cooldown descendants; active work
                    # dedupes in O(1). Stale nav_seq is rechecked atomically under lock.
                    cache.request(
                        full_remote,
                        request_page_time,
                        consumer=browse_consumer,
                        client_id=client_id,
                        nav_seq=nav_seq,
                    )
            else:
                # calculating or pending — ensure it's queued unless stale nav
                if not stale_nav:
                    try:
                        cache.request(
                            full_remote,
                            request_page_time,
                            consumer=browse_consumer,
                            client_id=client_id,
                            nav_seq=nav_seq,
                        )
                    except TypeError:
                        cache.request(
                            full_remote,
                            request_page_time,
                            consumer=browse_consumer,
                        )
                    requested_count += 1
                results[rel_path] = {"status": "calculating", "complete": False}
        workertrace.append(
            "folder_info_poll",
            path_count=len(rel_paths),
            requested_count=requested_count,
            status_counts=status_counts,
            current_rel=current_rel,
            request_page_time=request_page_time,
            client_id=client_id,
            stale_nav=stale_nav,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
        )
        body = _json.dumps({"results": results}).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve_music_endpoint(self, path: str, query: str) -> None:
        started = time.perf_counter()
        status, payload = handle_music_get(self.app, path, query)
        endpoint = path.removeprefix(MUSIC_ENDPOINT_PREFIX)
        if endpoint == "library":
            params = parse_qs(query, keep_blank_values=True)
            payload_status = payload.get("status", {}) if isinstance(payload, dict) else {}
            payload_root = payload.get("root", {}) if isinstance(payload, dict) else {}
            workertrace.append(
                "music_library_poll",
                endpoint=endpoint,
                query_path=params.get("path", [""])[0],
                root_remote_path=payload_root.get("remote_path") if isinstance(payload_root, dict) else None,
                http_status=int(status),
                cache_status=payload_status.get("cache_status") if isinstance(payload_status, dict) else None,
                complete=payload_status.get("complete") if isinstance(payload_status, dict) else None,
                pending=payload_status.get("pending") if isinstance(payload_status, dict) else None,
                pending_folder_count=payload_status.get("pending_folder_count") if isinstance(payload_status, dict) else None,
                queued_folder_count=payload_status.get("queued_folder_count") if isinstance(payload_status, dict) else None,
                missing_folder_count=payload_status.get("missing_folder_count") if isinstance(payload_status, dict) else None,
                folder_count=len(payload.get("folders", [])) if isinstance(payload, dict) else None,
                song_count=len(payload.get("songs", [])) if isinstance(payload, dict) else None,
                snapshot_cache_hit=payload_status.get("snapshot_cache_hit") if isinstance(payload_status, dict) else None,
                snapshot_build_count=payload_status.get("snapshot_build_count") if isinstance(payload_status, dict) else None,
                recursive_record_read_count=payload_status.get("recursive_record_read_count") if isinstance(payload_status, dict) else None,
                recursive_traversal_folder_count=payload_status.get("recursive_traversal_folder_count") if isinstance(payload_status, dict) else None,
                payload_build_elapsed_ms=payload_status.get("payload_build_elapsed_ms") if isinstance(payload_status, dict) else None,
                snapshot_cache_revision=payload_status.get("snapshot_cache_revision") if isinstance(payload_status, dict) else None,
                client_poll_seq=params.get("poll_seq", [""])[0],
                client_poll_delay_ms=params.get("poll_delay_ms", [""])[0],
                client_poll_refresh=params.get("poll_refresh", [""])[0],
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
            )
        body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _video_resolve_kwargs(
        self,
        params: dict[str, list[str]],
        *,
        operation: str,
    ) -> dict[str, Any]:
        req_backend_id, active_adapter = self._resolve_browse_backend_access(params, operation=operation)
        req_pinned_backend = self._parse_single_backend_param(params, "pinned_backend")
        req_pinned_version = (self._parse_single_optional_param(params, "pinned_version") or "").strip() or None
        path_remote = None if active_adapter.is_local else active_adapter.root
        rel_path = http_path_param(params, remote=path_remote)
        resolved, resolved_adapter, preserve_legacy_key = self._resolve_media_read_source(
            params,
            rel_path=rel_path,
            operation=operation,
        )
        local_path = resolved.physical_path if resolved.is_local and isinstance(resolved.physical_path, Path) else None
        rclone_client = (
            resolved_adapter.rclone or self.app.rclone
            if isinstance(resolved_adapter, RcloneBackendAdapter)
            else None
        )
        rclone_target = None if resolved.is_local else str(resolved.physical_path)
        use_legacy_unpinned = bool(
            preserve_legacy_key
            and req_backend_id is None
            and req_pinned_backend is None
            and req_pinned_version is None
            and not resolved.is_local
        )
        return {
            "rel_path": resolved.canonical_path,
            "file_size": resolved.size,
            "backend_id": None if use_legacy_unpinned else resolved.requested_backend_id,
            "pinned_backend_id": None if use_legacy_unpinned else (req_pinned_backend or resolved.resolved_backend_id),
            "pinned_version": None if use_legacy_unpinned else (req_pinned_version or (resolved.source_version if (req_pinned_backend or resolved.is_local) else None)),
            "source_version": None if use_legacy_unpinned else resolved.source_version,
            "backend_fingerprint": None if use_legacy_unpinned else resolved.backend_fingerprint,
            "local_path": local_path,
            "fallback_used": resolved.fallback_used,
            "rclone_client": rclone_client,
            "rclone_target": rclone_target,
            "preserve_legacy_key": preserve_legacy_key,
        }

    def _video_pause_backend_id(self, vkw: dict[str, Any]) -> str | None:
        if vkw.get("local_path") is not None:
            local_adapter = self.app.backend_registry.local_backend
            return local_adapter.backend_id if local_adapter is not None else None
        return (
            vkw.get("pinned_backend_id")
            or vkw.get("backend_id")
            or self.app.backend_registry.default_backend_id
        )

    def _pause_background_io(
        self,
        reason: str,
        *,
        backend_id: str | None = None,
        grace_seconds: float | None = None,
    ):
        fc = getattr(self.app, "folder_cache", None)
        pause_fn = getattr(fc, "pause_background_for_foreground_io", None) if fc is not None else None
        if callable(pause_fn):
            kwargs: dict[str, Any] = {"reason": reason, "backend_id": backend_id}
            if grace_seconds is not None:
                kwargs["grace_seconds"] = grace_seconds
            try:
                ctx = pause_fn(**kwargs)
            except TypeError:
                ctx = pause_fn(reason=reason)
            if hasattr(ctx, "__enter__") and hasattr(ctx, "__exit__"):
                return ctx
        return nullcontext()

    def serve_video_endpoint(self, path: str, query: str) -> None:
        endpoint = path.removeprefix(VIDEO_ENDPOINT_PREFIX)
        if endpoint == "thumbnail":
            self.serve_video_thumbnail(query)
            return
        if endpoint == "probe":
            params = parse_qs(query, keep_blank_values=True)
            vkw = self._video_resolve_kwargs(params, operation="/video/endpoints/probe")
            base_url = self._internal_http_base_url()
            with self._pause_background_io("video_probe", backend_id=self._video_pause_backend_id(vkw)):
                payload = probe_remote_media(
                    self.app,
                    base_url=base_url,
                    **vkw,
                )
            status = HTTPStatus.OK
        elif endpoint == "subtitles/all":
            params = parse_qs(query, keep_blank_values=True)
            vkw = self._video_resolve_kwargs(params, operation="/video/endpoints/subtitles/all")
            base_url = self._internal_http_base_url()
            with self._pause_background_io("video_subtitles", backend_id=self._video_pause_backend_id(vkw)):
                payload = extract_all_remote_subtitles_to_webvtt(
                    self.app,
                    base_url=base_url,
                    **vkw,
                )
            body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._send_no_store_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        elif endpoint == "subtitles":
            params = parse_qs(query, keep_blank_values=True)
            vkw = self._video_resolve_kwargs(params, operation="/video/endpoints/subtitles")
            track_raw = params.get("track", [""])[0].strip()
            if not track_raw:
                raise BrowserError(HTTPStatus.BAD_REQUEST, "Subtitle track is required.")
            try:
                subtitle_stream_index = int(track_raw)
            except ValueError as exc:
                raise BrowserError(HTTPStatus.BAD_REQUEST, "Subtitle track must be an integer stream index.") from exc
            base_url = self._internal_http_base_url()
            with self._pause_background_io("video_subtitles", backend_id=self._video_pause_backend_id(vkw)):
                body, language = extract_remote_subtitles_to_webvtt(
                    self.app,
                    subtitle_stream_index=subtitle_stream_index,
                    base_url=base_url,
                    **vkw,
                )
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/vtt; charset=utf-8")
            self._send_no_store_headers()
            if language:
                self.send_header("Content-Language", language)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        elif endpoint == "subtitles/window":
            params = parse_qs(query, keep_blank_values=True)
            vkw = self._video_resolve_kwargs(params, operation="/video/endpoints/subtitles/window")
            track_raw = params.get("track", [""])[0].strip()
            if not track_raw:
                raise BrowserError(HTTPStatus.BAD_REQUEST, "Subtitle track is required.")
            try:
                subtitle_stream_index = int(track_raw)
            except ValueError as exc:
                raise BrowserError(HTTPStatus.BAD_REQUEST, "Subtitle track must be an integer stream index.") from exc
            window_start_seconds = parse_video_start_seconds(params.get("start", [""])[0])
            window_duration_seconds = parse_subtitle_window_duration_seconds(params.get("duration", [""])[0])
            window_status = params.get("window_status", ["requested"])[0].strip() or "requested"
            playback_sync_token = parse_playback_sync_token(params.get("playback_sync_token", [""])[0])
            base_url = self._internal_http_base_url()
            with self._pause_background_io("video_subtitles", backend_id=self._video_pause_backend_id(vkw)):
                payload = extract_remote_subtitle_window_to_webvtt(
                    self.app,
                    subtitle_stream_index=subtitle_stream_index,
                    base_url=base_url,
                    window_start_seconds=window_start_seconds,
                    window_duration_seconds=window_duration_seconds,
                    window_status=window_status,
                    playback_sync_token=playback_sync_token,
                    **vkw,
                )
            body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._send_no_store_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        elif endpoint == "session/file":
            params = parse_qs(query, keep_blank_values=True)
            session_id = params.get("id", [""])[0]
            name = params.get("name", [""])[0]
            asset_path, content_type = video_session_manager(self.app).session_asset(session_id, name)
            body = asset_path.read_bytes()
            if asset_path.suffix.casefold() == ".m3u8":
                init_url = "/video/endpoints/session/file?" + urlencode({
                    "id": session_id,
                    "name": HLS_INIT_SEGMENT_NAME,
                })
                body = body.replace(
                    f'#EXT-X-MAP:URI="{HLS_INIT_SEGMENT_NAME}"'.encode("utf-8"),
                    f'#EXT-X-MAP:URI="{init_url}"'.encode("utf-8"),
                )
                if b"#EXT-X-START:" not in body:
                    newline = b"\r\n" if b"\r\n" in body else b"\n"
                    start_tag = b"#EXT-X-START:TIME-OFFSET=0,PRECISE=YES" + newline
                    if b"#EXT-X-INDEPENDENT-SEGMENTS" + newline in body:
                        body = body.replace(
                            b"#EXT-X-INDEPENDENT-SEGMENTS" + newline,
                            b"#EXT-X-INDEPENDENT-SEGMENTS" + newline + start_tag,
                        )
                    else:
                        body = body.replace(b"#EXTM3U" + newline, b"#EXTM3U" + newline + start_tag)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self._send_no_store_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        else:
            status, payload = handle_video_get(self.app, path, query)
        body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve_video_endpoint_post(self, path: str) -> None:
        try:
            endpoint = path.removeprefix(VIDEO_ENDPOINT_PREFIX)
            params = self._read_form(skip_backend_guard=True)
            if endpoint == "session":
                vkw = self._video_resolve_kwargs(params, operation="/video/endpoints/session")
                client_id = params.get("client_id", [""])[0].strip()[:128]
                audio_stream_index_raw = params.get("audio_stream_index", [""])[0].strip()
                audio_stream_index = int(audio_stream_index_raw) if audio_stream_index_raw else None
                subtitle_stream_index_raw = params.get("subtitle_stream_index", [""])[0].strip()
                subtitle_stream_index = int(subtitle_stream_index_raw) if subtitle_stream_index_raw else None
                subtitle_stroke_enabled = params.get("subtitle_stroke_enabled", ["1"])[0].strip() != "0"
                subtitle_shadow_enabled = params.get("subtitle_shadow_enabled", ["1"])[0].strip() != "0"
                force_subtitle_burn_in = params.get("force_subtitle_burn_in", [""])[0].strip() == "1"
                subtitle_font_size_raw = params.get("subtitle_font_size_px", [""])[0].strip()
                subtitle_font_size_px = int(subtitle_font_size_raw) if subtitle_font_size_raw else None
                subtitle_offset_raw = params.get("subtitle_offset_px", [""])[0].strip()
                subtitle_offset_px = int(subtitle_offset_raw) if subtitle_offset_raw else None
                subtitle_display_height_raw = params.get("subtitle_display_height_px", [""])[0].strip()
                subtitle_display_height_px = int(subtitle_display_height_raw) if subtitle_display_height_raw else None
                subtitle_background_enabled = params.get("subtitle_background_enabled", [""])[0].strip() == "1"
                start_time_seconds = parse_video_start_seconds(params.get("start_time_seconds", [""])[0])
                force_video_transcode = params.get("force_video_transcode", [""])[0].strip() == "1"
                force_audio_transcode = params.get("force_audio_transcode", [""])[0].strip() == "1"
                transition_token = parse_video_transition_token(params.get("transition_token", [""])[0])
                base_url = self._internal_http_base_url()
                session_pause_ctx = (
                    self._pause_background_io("video_session", backend_id=self._video_pause_backend_id(vkw))
                    if vkw.get("local_path") is None
                    else nullcontext()
                )
                with session_pause_ctx:
                    payload = video_session_manager(self.app).create_session(
                        base_url=base_url,
                        client_id=client_id,
                        audio_stream_index=audio_stream_index,
                        subtitle_stream_index=subtitle_stream_index,
                        subtitle_stroke_enabled=subtitle_stroke_enabled,
                        subtitle_shadow_enabled=subtitle_shadow_enabled,
                        subtitle_font_size_px=subtitle_font_size_px,
                        subtitle_offset_px=subtitle_offset_px,
                        subtitle_display_height_px=subtitle_display_height_px,
                        subtitle_background_enabled=subtitle_background_enabled,
                        force_subtitle_burn_in=force_subtitle_burn_in,
                        start_time_seconds=start_time_seconds,
                        force_video_transcode=force_video_transcode,
                        force_audio_transcode=force_audio_transcode,
                        transition_token=transition_token,
                        **vkw,
                    )
                status = HTTPStatus.OK
            elif endpoint == "session/stop":
                session_id = params.get("id", [""])[0].strip() or None
                client_id = params.get("client_id", [""])[0].strip()[:128]
                transition_token = parse_video_transition_token(params.get("transition_token", [""])[0])
                payload = video_session_manager(self.app).stop_session(
                    session_id,
                    client_id=client_id,
                    transition_token=transition_token,
                )
                status = HTTPStatus.OK
            elif endpoint == "session/progress":
                session_id = params.get("id", [""])[0].strip()
                if not session_id:
                    raise BrowserError(HTTPStatus.BAD_REQUEST, "Video session id is required.")
                client_id = params.get("client_id", [""])[0].strip()[:128]
                playback_seconds = parse_video_playback_seconds(params.get("playback_seconds", [""])[0])
                media_seconds = parse_optional_video_playback_seconds(params.get("playback_media_seconds", [""])[0])
                playback_state = parse_video_playback_state(params.get("playback_state", [""])[0])
                playback_sync_token = parse_playback_sync_token(params.get("playback_sync_token", [""])[0])
                payload = video_session_manager(self.app).update_session_progress(
                    session_id=session_id,
                    playback_seconds=playback_seconds,
                    media_seconds=media_seconds,
                    playback_state=playback_state,
                    playback_sync_token=playback_sync_token,
                    client_id=client_id,
                )
                status = HTTPStatus.OK
            elif endpoint == "cache/clear":
                payload = {
                    "status": "ok",
                    "cleared": clear_video_disk_caches(self.app),
                }
                status = HTTPStatus.OK
            else:
                raise BrowserError(HTTPStatus.NOT_FOUND, "Video endpoint not found.")
        except BrowserError as exc:
            self._send_json_error(exc.status, exc.message, exc.details)
            return
        body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def serve_open_remote(self, query: str) -> None:
        params = parse_qs(query, keep_blank_values=True)
        backend_id = (params.get("backend") or [""])[0].strip()
        rel_path = http_path_param(params, remote=self.app.remote)
        registry = getattr(self.app, "backend_registry", None)
        if registry is None:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Backend registry unavailable.")
        effective_id = backend_id or registry.default_backend_id
        try:
            adapter = registry.get(effective_id)
        except Exception as exc:
            raise BrowserError(HTTPStatus.NOT_FOUND, f"Unknown backend: {effective_id}") from exc
        if getattr(adapter, "is_local", False) or not callable(getattr(adapter, "web_folder_url", None)):
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Backend does not have a web folder URL.")
        url = adapter.web_folder_url(
            rel_path,
            listing_cache=getattr(self.app, "listing_cache", None),
            folder_cache=getattr(self.app, "folder_cache", None),
        )
        if (
            rel_path
            and getattr(adapter, "provider_kind", None) == "gdrive"
            and (not url or url == "https://drive.google.com/drive/my-drive")
        ):
            rclone = getattr(adapter, "rclone", None) or getattr(self.app, "rclone", None)
            stat_fn = getattr(rclone, "stat", None)
            if callable(stat_fn):
                try:
                    info = stat_fn(
                        adapter.target(rel_path),
                        extra_args=rclone_lsjson_flags_for_adapter(adapter),
                    )
                    if isinstance(info, dict) and bool(info.get("IsDir")):
                        folder_id = str(info.get("ID") or "").strip()
                        if folder_id:
                            url = f"https://drive.google.com/drive/folders/{quote(folder_id, safe='')}"
                except Exception:
                    pass
            if not url:
                url = "https://drive.google.com/drive/my-drive"
        if not url:
            raise BrowserError(HTTPStatus.NOT_FOUND, "No web URL available for this backend.")
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", url)
        self._send_no_store_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def handle_open_local_folder(self) -> None:
        client_host = str(self.client_address[0] or "") if self.client_address else ""
        try:
            is_loopback = ipaddress.ip_address(client_host).is_loopback
        except ValueError:
            is_loopback = client_host in {"localhost", "127.0.0.1", "::1"}
        if not is_loopback:
            raise BrowserError(
                HTTPStatus.FORBIDDEN,
                "Opening a local folder is only allowed from localhost.",
                {"json_error": True},
            )
        local_root = getattr(self.app, "local_root", None)
        if local_root is None:
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "Local folder comparison is not configured.",
                {"json_error": True},
            )
        params = self._read_form(skip_backend_guard=True)
        rel_path = http_path_param(params, remote=self.app.remote)
        root_resolved = Path(local_root).resolve()
        if not root_resolved.is_dir():
            raise BrowserError(
                HTTPStatus.NOT_FOUND,
                "Local root folder does not exist.",
                {"json_error": True},
            )
        target_dir: Path | None = None
        try:
            display_path = self.app.local_display_path(rel_path, cache_only=True)
        except TypeError:
            display_path = self.app.local_display_path(rel_path)
        if display_path is not None:
            candidate = Path(display_path).resolve()
            try:
                candidate.relative_to(root_resolved)
            except ValueError:
                candidate = root_resolved
            while not candidate.is_dir() and candidate != root_resolved and candidate.parent != candidate:
                candidate = candidate.parent
            if candidate.is_dir():
                target_dir = candidate
        if target_dir is None:
            target_dir = root_resolved
        try:
            if sys.platform == "win32":
                subprocess.Popen(["explorer.exe", str(target_dir)])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target_dir)])
            else:
                subprocess.Popen(["xdg-open", str(target_dir)])
        except OSError as exc:
            raise BrowserError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"Could not open local folder: {exc}",
                {"json_error": True},
            ) from exc
        self._send_json_response(HTTPStatus.OK, {"ok": True, "path": str(target_dir)})

    def handle_client_log(self) -> None:
        params = self._read_form(allow_local_default=True)
        details_raw = params.get("details", ["{}"])[0]
        try:
            details = _json.loads(details_raw) if details_raw else {}
        except _json.JSONDecodeError:
            details = {"raw": details_raw}
        if not isinstance(details, dict):
            details = {"value": details}
        logged = append_client_log(self.app, {
            "subsystem": params.get("subsystem", [""])[0],
            "level": params.get("level", ["info"])[0],
            "message": params.get("message", [""])[0],
            "url": params.get("url", [""])[0],
            "details": details,
            "path": params.get("path", [""])[0],
            "session_id": params.get("session_id", [""])[0],
            "playback_mode": params.get("playback_mode", [""])[0],
            "current_time": params.get("current_time", [""])[0],
        })
        body = _json.dumps({"status": "ok", "logged": logged}).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _resolve_photo_map_folder_content_ids(
        self,
        active_adapter: Any,
        folder_path: str,
        *,
        compute_local_hash: bool = False,
        target_paths: set[str] | None = None,
    ) -> dict[str, tuple[str, int, float | None]]:
        """Return ``{child_rel_path: (content_id, size_bytes, mod_time_seconds)}`` from cached listing or local dir."""
        identity_store = getattr(self.app, "artifact_identity", None)
        if identity_store is None or active_adapter is None:
            return {}
        import hashlib as _hashlib
        from .artifact_identity import BackendVersionRef
        from .read_resolver import _compute_source_version, _parse_mod_time_seconds

        results: dict[str, tuple[str, int, float | None]] = {}
        if getattr(active_adapter, "is_local", False):
            try:
                from .browse_service import _merged_cached_cloud_siblings
                from .windows_names import (
                    decode_rclone_literal_escapes,
                    match_sibling_names,
                    resolve_local_source,
                )

                if folder_path:
                    loc_res = resolve_local_source(
                        active_adapter.root_path.resolve(),
                        folder_path,
                        sibling_names_for_parent=lambda p: _merged_cached_cloud_siblings(self.app, p),
                        legacy_when_unlisted=True,
                    )
                    if loc_res.status not in {ResolutionStatus.EXACT, ResolutionStatus.COMPATIBILITY} or not isinstance(loc_res.physical_path, Path):
                        return results
                    folder_dir = loc_res.physical_path
                else:
                    folder_dir = active_adapter.root_path.resolve()
                if not folder_dir.is_dir():
                    return results
                local_files: list[Path] = []
                for child in folder_dir.iterdir():
                    try:
                        if child.is_symlink() or not child.is_file():
                            continue
                        local_files.append(child)
                    except Exception:
                        continue
                local_to_canonical: dict[str, list[str]] = {}
                cloud_siblings = _merged_cached_cloud_siblings(self.app, folder_path)
                if cloud_siblings and local_files:
                    match_res = match_sibling_names(
                        cloud_siblings,
                        [p.name for p in local_files],
                    ).matched_names()
                    for cloud_name, local_name in match_res.items():
                        local_to_canonical.setdefault(local_name, []).append(cloud_name)
                for local_file in local_files:
                    try:
                        st = local_file.stat()
                        ver = _compute_source_version(
                            active_adapter.backend_id,
                            active_adapter.fingerprint,
                            local_file.resolve(),
                            int(st.st_size),
                            str(st.st_mtime_ns),
                        )
                        candidate_rels: list[str] = [child_canonical_path(folder_path, local_file.name)]
                        for cname in local_to_canonical.get(local_file.name, ()):
                            crel = child_canonical_path(folder_path, cname)
                            if crel not in candidate_rels:
                                candidate_rels.append(crel)
                        decoded = decode_rclone_literal_escapes(local_file.name)
                        if decoded and decoded != local_file.name:
                            drel = child_canonical_path(folder_path, decoded)
                            if drel not in candidate_rels:
                                candidate_rels.append(drel)
                        local_sha256: str | None = None
                        for cand_rel in candidate_rels:
                            if target_paths is not None and cand_rel not in target_paths:
                                continue
                            ref = BackendVersionRef(active_adapter.backend_id, active_adapter.fingerprint, cand_rel, ver)
                            cid = identity_store.resolve_content_id(ref)
                            if cid is None and compute_local_hash and 0 <= int(st.st_size) <= 64 * 1024 * 1024:
                                if local_sha256 is None:
                                    hasher = _hashlib.sha256()
                                    with local_file.open("rb") as fh:
                                        while True:
                                            chunk = fh.read(65536)
                                            if not chunk:
                                                break
                                            hasher.update(chunk)
                                    local_sha256 = hasher.hexdigest()
                                cid = identity_store.resolve_content_id(ref, hashes={"sha256": local_sha256})
                            if cid:
                                results[cand_rel] = (cid, int(st.st_size), float(st.st_mtime))
                    except Exception:
                        continue
            except Exception:
                return results
            return results

        raw_items: list[dict[str, Any]] | None = None
        listing_cache = getattr(self.app, "listing_cache", None)
        if listing_cache is not None:
            for ns in (active_adapter.cache_namespace, "legacy"):
                try:
                    cached = listing_cache.get(active_adapter.target(folder_path), namespace=ns)
                except Exception:
                    cached = None
                if isinstance(cached, list):
                    raw_items = [item for item in cached if isinstance(item, dict)]
                    break
        if raw_items is None and getattr(self.app, "folder_cache", None) is not None:
            getter = getattr(self.app.folder_cache, "get_for_backend", None)
            if callable(getter):
                try:
                    rec = getter(active_adapter.backend_id, folder_path)
                    direct = rec.get("direct_items") if isinstance(rec, dict) else None
                    if isinstance(direct, list):
                        raw_items = [item for item in direct if isinstance(item, dict)]
                except Exception:
                    raw_items = None
        if not raw_items:
            return results
        for raw_item in raw_items:
            if raw_item.get("IsDir"):
                continue
            name = str(raw_item.get("Name") or "")
            size_val = raw_item.get("Size")
            if not name or size_val is None:
                continue
            try:
                child_rel = child_canonical_path(folder_path, name)
                mod_time = str(raw_item.get("ModTime") or "")
                item_id = str(raw_item.get("ID") or "")
                ver = _compute_source_version(
                    active_adapter.backend_id,
                    active_adapter.fingerprint,
                    active_adapter.target(child_rel),
                    int(size_val),
                    f"{item_id}|{mod_time}",
                )
                ref = BackendVersionRef(active_adapter.backend_id, active_adapter.fingerprint, child_rel, ver)
                cid = identity_store.resolve_content_id(ref, hashes=raw_item.get("Hashes"))
                if cid:
                    results[child_rel] = (cid, int(size_val), _parse_mod_time_seconds(mod_time))
            except Exception:
                continue
        return results

    def serve_photo_map_endpoint(self, path: str, query: str) -> None:
        endpoint = path.removeprefix(PHOTO_MAP_ENDPOINT_PREFIX)
        if endpoint != "cache":
            raise BrowserError(HTTPStatus.NOT_FOUND, "Photo Map endpoint not found.")
        params = parse_qs(query, keep_blank_values=True)
        req_backend_id, active_adapter = self._resolve_browse_backend_access(params, operation=path)
        path_remote = None if active_adapter.is_local else active_adapter.root
        folder_path = http_path_param(params, remote=path_remote)
        backend_ns = self._photo_map_cache_namespace(active_adapter)
        entries = self.app.photo_map_cache.read(folder_path, backend_namespace=backend_ns)
        seen_paths = {str(e.get("path") or "") for e in entries if isinstance(e, dict)}
        folder_cids = self._resolve_photo_map_folder_content_ids(
            active_adapter,
            folder_path,
            compute_local_hash=self.app.photo_map_cache.has_content_entries(),
        )
        if folder_cids:
            from .photo_map_cache import photo_map_cache_key
            for child_rel, (cid, size_bytes, mod_sec) in folder_cids.items():
                if child_rel in seen_paths:
                    continue
                shared_meta = self.app.photo_map_cache.read_by_content_id(cid)
                if shared_meta is None:
                    continue
                entries.append({
                    "path": child_rel,
                    "source_path": child_rel,
                    "size": size_bytes,
                    "modified_time": mod_sec,
                    "cache_key": photo_map_cache_key(child_rel, size_bytes, mod_sec),
                    **shared_meta,
                })
                seen_paths.add(child_rel)
        response: dict[str, object] = {"status": "ok", "path": folder_path, "entries": entries}
        if req_backend_id is not None or backend_ns is not None:
            response["backend"] = active_adapter.backend_id
        self._send_photo_map_json(response)

    def handle_photo_map_endpoint(self, path: str) -> None:
        endpoint = path.removeprefix(PHOTO_MAP_ENDPOINT_PREFIX)
        if endpoint != "cache":
            raise BrowserError(HTTPStatus.NOT_FOUND, "Photo Map endpoint not found.")
        payload = self._read_json_body()
        if not isinstance(payload, dict):
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Photo Map cache body must be an object.")
        backend_params: dict[str, list[str]] = {}
        if "backend" in payload and payload["backend"] is not None:
            raw_backend = payload["backend"]
            if not isinstance(raw_backend, str):
                raise BrowserError(HTTPStatus.BAD_REQUEST, "Backend ID must be a string.")
            backend_params["backend"] = [raw_backend]
        req_backend_id, active_adapter = self._resolve_browse_backend_access(backend_params, operation=path)
        entries = payload.get("entries")
        raw_path = payload.get("path", "")
        if not isinstance(raw_path, str):
            raise CanonicalPathError("Photo Map cache path must be a string.")
        schema = str(payload["path_schema"]) if "path_schema" in payload else None
        path_remote = None if active_adapter.is_local else active_adapter.root
        folder_path = parse_http_path(raw_path, schema, remote=path_remote)
        backend_ns = self._photo_map_cache_namespace(active_adapter)
        written = self.app.photo_map_cache.write_batch(folder_path, entries, backend_namespace=backend_ns)
        written_paths = {
            str(entry.get("path") or entry.get("source_path") or "")
            for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, dict) and str(entry.get("path") or entry.get("source_path") or "")
        }
        folder_cids = self._resolve_photo_map_folder_content_ids(
            active_adapter,
            folder_path,
            compute_local_hash=bool(written_paths),
            target_paths=written_paths or None,
        )
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("status") or "").strip() == "error":
                    continue
                entry_path = str(entry.get("path") or entry.get("source_path") or "")
                # Trust ONLY server-resolved content_id; never accept untrusted client-supplied content_id.
                cid = folder_cids[entry_path][0] if entry_path in folder_cids else ""
                if cid:
                    try:
                        self.app.photo_map_cache.write_by_content_id(cid, entry)
                    except BrowserError:
                        pass
        response: dict[str, object] = {"status": "ok", "path": folder_path, "written": written}
        if req_backend_id is not None or backend_ns is not None:
            response["backend"] = active_adapter.backend_id
        self._send_photo_map_json(response)

    def _send_photo_map_json(self, payload: dict[str, object]) -> None:
        body = _json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> object:
        raw_length = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Invalid JSON request length.") from exc
        if length < 0 or length > PHOTO_MAP_MAX_JSON_BODY_BYTES:
            raise BrowserError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Photo Map JSON request is too large.")
        raw = self.rfile.read(length)
        self._request_body_consumed = True
        try:
            return _json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, _json.JSONDecodeError) as exc:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Photo Map request body must be valid JSON.") from exc

    def serve_asset(self, request_path: str, head_only: bool = False) -> None:
        rel = unquote(request_path.removeprefix(ASSET_ROUTE_PREFIX))
        if "\\" in rel:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")
        parts = Path(rel).parts
        if not parts or any(part in {"", ".", ".."} for part in parts):
            raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")
        if parts[0] == "v":
            if len(parts) < 3 or not _ASSET_VERSION_TOKEN_RE.fullmatch(parts[1]):
                raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")
            parts = parts[2:]
            rel = "/".join(parts)
        vendor_content_type = PHOTO_MAP_VENDOR_ASSETS.get(rel)
        if vendor_content_type is not None:
            content_type = vendor_content_type
        elif parts == ("app.css",) or (len(parts) == 2 and parts[0] == "css" and parts[1].endswith(".css")):
            content_type = "text/css; charset=utf-8"
        elif (
            len(parts) >= 2
            and parts[0] == "js"
            and parts[-1].endswith(".js")
            and all(part not in {"", ".", ".."} for part in parts[1:])
        ):
            content_type = "application/javascript; charset=utf-8"
        elif (
            len(parts) == 3
            and parts[0] == "icons"
            and parts[1] == "material-icon-theme"
            and parts[2].endswith(".svg")
        ):
            content_type = "image/svg+xml; charset=utf-8"
        else:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")

        path = ASSET_DIR.joinpath(*parts)
        try:
            path.resolve().relative_to(ASSET_DIR.resolve())
        except ValueError:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")
        try:
            st = path.stat()
        except OSError:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")
        if not path.is_file():
            raise BrowserError(HTTPStatus.NOT_FOUND, "Not found.")
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        if_none_match = (self.headers.get("If-None-Match") or "").strip() if getattr(self, "headers", None) is not None else ""
        if if_none_match and (
            if_none_match == "*"
            or any(tag.strip() == etag for tag in if_none_match.split(","))
        ):
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self._send_html_asset_cache_headers()
            self.end_headers()
            return
        body = path.read_bytes()
        compressible = content_type.startswith(("text/", "application/javascript", "image/svg+xml"))
        compressed = False
        if compressible:
            body, compressed = self._maybe_gzip_body(body)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("ETag", etag)
        self._send_html_asset_cache_headers()
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if head_only:
            return
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError):
            pass

    def handle_local_file(self) -> None:
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query, keep_blank_values=True)
        write_gate_ok = params.get("enable_write_dropbox", [""])[0] == "1"
        if not write_gate_ok and params.get("enable_to_local", [""])[0] == "1":
            write_gate_ok = True
        if not write_gate_ok and params.get("enable_write_local", [""])[0] == "1":
            write_gate_ok = True
        if not write_gate_ok:
            for backend in self.app.backend_registry.backends:
                if backend.capabilities.writable and params.get(f"enable_write_{backend.backend_id}", [""])[0] == "1":
                    write_gate_ok = True
                    break
        if not write_gate_ok:
            raise BrowserError(HTTPStatus.FORBIDDEN, "Enable a write gate before writing a local file.")
        if self.app.local_root is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local comparison is not configured.")
        rel_path = http_path_param(params, remote=self.app.remote)
        if not rel_path:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "A file path is required.")
        destination = safe_join_local(self.app.local_root, rel_path)
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Content-Length is required.")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length.") from exc
        if length < 0 or length > LOCAL_FILE_MAX_BODY_BYTES:
            raise BrowserError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Local file request is too large.")
        data = self.rfile.read(length)
        self._request_body_consumed = True
        if len(data) != length:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local file request ended before Content-Length.")
        try:
            _write_bytes_atomic(destination, data)
        except OSError as exc:
            raise BrowserError(HTTPStatus.INTERNAL_SERVER_ERROR, "Could not write the local file.") from exc
        identity_store = getattr(self.app, "artifact_identity", None)
        local_adapter = getattr(self.app.backend_registry, "local_backend", None)
        if identity_store is not None and local_adapter is not None:
            identity_store.invalidate_path(local_adapter.backend_id, rel_path)
        body = _json.dumps({"bytes": length, "path": rel_path}).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _single_form_value(params: dict[str, list[str]], key: str, *, json_error: bool = False) -> str:
        values = params.get(key)
        if not values:
            return ""
        if len(values) > 1:
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                f"Repeated {key!r} parameter is not allowed.",
                {"json_error": json_error, "code": "repeated_param"} if json_error else None,
            )
        return values[0]

    @staticmethod
    def _is_generalized_sync_request(params: dict[str, list[str]]) -> bool:
        return bool(
            params.get("source_backend")
            or params.get("dest_backend")
            or params.get("dest_backends")
            or params.get("confirm_token")
            or (params.get("action") and params["action"][0] == "copy_all")
        )

    def _parse_generalized_sync_request(
        self,
        params: dict[str, list[str]],
        query_params: dict[str, list[str]] | None = None,
    ) -> tuple[str, tuple[str, ...]]:
        if params.get("direction") or params.get("backend") or (query_params and query_params.get("backend")):
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "Cannot mix legacy direction/backend parameters with generalized source_backend/dest_backend.",
                {"json_error": True, "code": "mixed_sync_params"},
            )
        source_id = self._single_form_value(params, "source_backend", json_error=True).strip()
        if not source_id:
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "source_backend is required.",
                {"json_error": True, "code": "missing_source_backend"},
            )
        dest_ids: list[str] = []
        for raw in params.get("dest_backend", []):
            item = raw.strip()
            if item:
                dest_ids.append(item)
        for raw_csv in params.get("dest_backends", []):
            for part in raw_csv.split(","):
                item = part.strip()
                if item:
                    dest_ids.append(item)
        if not dest_ids:
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "At least one destination backend is required.",
                {"json_error": True, "code": "missing_dest_backend"},
            )
        try:
            source_adapter, dest_adapters = self.app.generalized_sync.validate_endpoints(source_id, dest_ids)
        except BrowserError as exc:
            details = dict(exc.details) if isinstance(exc.details, dict) else {}
            details["json_error"] = True
            raise BrowserError(exc.status, exc.message, details) from exc

        registry = self.app.backend_registry
        for dest in dest_adapters:
            gate_key = f"enable_write_{dest.backend_id}"
            enabled = params.get(gate_key, [""])[0] == "1"
            if not enabled and dest.is_local and dest.backend_id == registry.local_backend_id:
                enabled = params.get("enable_to_local", [""])[0] == "1"
            if not enabled and dest.backend_id == "dropbox":
                enabled = params.get("enable_write_dropbox", [""])[0] == "1"
            if not enabled:
                raise BrowserError(
                    HTTPStatus.FORBIDDEN,
                    f"Enable write to {dest.label} before starting a copy.",
                    {"json_error": True, "code": "write_gate_disabled", "backend": dest.backend_id},
                )
        return source_adapter.backend_id, tuple(d.backend_id for d in dest_adapters)

    def _send_json_response(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = _json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_sync(self, query_params: dict[str, list[str]] | None = None) -> None:
        params = self._read_form(skip_backend_guard=True)
        if self._is_generalized_sync_request(params):
            source_id, dest_ids = self._parse_generalized_sync_request(params, query_params)
            kind = self._single_form_value(params, "kind", json_error=True) or "file"
            if kind != "file":
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    "Single sync endpoint only supports files.",
                    {"json_error": True, "code": "invalid_kind"},
                )
            try:
                rel_path = http_path_param(params, remote=None)
                confirm_token = self._single_form_value(params, "confirm_token", json_error=True).strip()
                if confirm_token:
                    snapshot = self.app.generalized_sync.consume_plan(
                        confirm_token,
                        rel_path=rel_path,
                        action="copy_file",
                        recursive=False,
                        source_backend_id=source_id,
                        dest_backend_ids=dest_ids,
                    )
                    operations = self.app.generalized_sync.revalidate_plan(snapshot)
                else:
                    force_overwrite = self._single_form_value(params, "force_overwrite", json_error=True) == "1"
                    snapshot = self.app.generalized_sync.build_single_file_plan(
                        rel_path,
                        source_id,
                        dest_ids,
                        force_overwrite=force_overwrite,
                    )
                    if snapshot.overwrite_count > 0:
                        token = self.app.generalized_sync.store_plan(snapshot)
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            "Overwrite confirmation required before replacing existing file(s).",
                            {
                                "json_error": True,
                                "code": "overwrite_confirmation_required",
                                "confirm_token": token,
                                "plan": snapshot.to_public_dict(self.app.backend_registry),
                            },
                        )
                    operations = [(op.kind, op.to_dict()) for op in snapshot.operations]
            except BrowserError as exc:
                details = dict(exc.details) if isinstance(exc.details, dict) else {}
                details["json_error"] = True
                raise BrowserError(exc.status, exc.message, details) from exc

            label = f"copy {source_id} -> {', '.join(dest_ids)}: {rel_path or '/'}"
            op_id = self.sync_jobs.submit(
                label,
                operations,
                batch=False,
                success_message="Sync complete",
            )
            self._send_json_response(
                HTTPStatus.ACCEPTED,
                {
                    "id": op_id,
                    "total": len(operations),
                    "skipped_matches": snapshot.skipped_matches,
                },
            )
            return

        if query_params:
            self._enforce_legacy_route_backend_access(query_params, operation="/sync")
        self._enforce_legacy_route_backend_access(params, operation="/sync")
        rel_path = http_path_param(params, remote=self.app.remote)
        direction = params.get("direction", [""])[0]
        kind = params.get("kind", [""])[0]
        if kind != "file":
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Sync is only supported for files.")
        if direction == "local_to_dropbox":
            self._enforce_sync_direction_capabilities(to_remote=True)
            if params.get("enable_write_dropbox", [""])[0] != "1":
                raise BrowserError(HTTPStatus.FORBIDDEN, "Enable write to Dropbox before starting a copy.")
        elif direction == "dropbox_to_local":
            self._enforce_sync_direction_capabilities(to_remote=False)
            if params.get("enable_to_local", [""])[0] != "1":
                raise BrowserError(HTTPStatus.FORBIDDEN, "Enable to local before starting a copy.")
        else:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported sync direction.")
        label = f"{direction.replace('_', ' ')}: {rel_path or '/'}"
        op_id = self.sync_jobs.submit(
            label,
            [self.app.single_sync_operation(rel_path, direction)],
            batch=False,
            success_message="Sync complete",
        )
        self._send_json_response(HTTPStatus.ACCEPTED, {"id": op_id})

    def _read_form(
        self,
        *,
        allow_local_default: bool = False,
        allow_any_readable_backend: bool = False,
        skip_backend_guard: bool = False,
    ) -> dict[str, list[str]]:
        length = int(self.headers.get("Content-Length") or "0")
        if length < 0 or length > 1024 * 1024:
            raise BrowserError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Form request body is too large.")
        raw = self.rfile.read(length) if length > 0 else b""
        self._request_body_consumed = True
        params = parse_qs(raw.decode("utf-8") if raw else "", keep_blank_values=True)
        if skip_backend_guard:
            return params
        op = urlparse(self.path).path
        if allow_any_readable_backend:
            self._resolve_browse_backend_access(params, operation=op)
        elif allow_local_default:
            self._reject_unsupported_nondefault_backend(params, operation=op)
        else:
            self._enforce_legacy_route_backend_access(params, operation=op)
        return params

    def _validate_batch_gate(self, action: str, params: dict[str, list[str]]) -> None:
        if action == "local_to_dropbox_all":
            self._enforce_sync_direction_capabilities(to_remote=True)
            if params.get("enable_write_dropbox", [""])[0] != "1":
                raise BrowserError(HTTPStatus.FORBIDDEN, "Enable sync to Dropbox before starting a batch copy.")
        elif action == "dropbox_only_to_local_all":
            self._enforce_sync_direction_capabilities(to_remote=False)
            if params.get("enable_to_local", [""])[0] != "1":
                raise BrowserError(HTTPStatus.FORBIDDEN, "Enable sync to local before starting a batch copy.")
        else:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported batch sync action.")

    def handle_sync_batch_plan(self, query_params: dict[str, list[str]] | None = None) -> None:
        params = self._read_form(skip_backend_guard=True)
        if self._is_generalized_sync_request(params):
            source_id, dest_ids = self._parse_generalized_sync_request(params, query_params)
            action = self._single_form_value(params, "action", json_error=True) or "copy_all"
            if action != "copy_all":
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    "Unsupported generalized batch sync action.",
                    {"json_error": True, "code": "invalid_action"},
                )
            kind = self._single_form_value(params, "kind", json_error=True) or "folder"
            recursive = self._single_form_value(params, "recursive", json_error=True) == "1"
            try:
                rel_path = http_path_param(params, remote=None)
                op_id = self.app.start_generalized_batch_plan(
                    rel_path,
                    source_id,
                    dest_ids,
                    recursive=recursive,
                    kind=kind,
                )
            except BrowserError as exc:
                details = dict(exc.details) if isinstance(exc.details, dict) else {}
                details["json_error"] = True
                raise BrowserError(exc.status, exc.message, details) from exc
            self._send_json_response(HTTPStatus.ACCEPTED, {"id": op_id})
            return

        if query_params:
            self._enforce_legacy_route_backend_access(query_params, operation="/sync-batch-plan")
        self._enforce_legacy_route_backend_access(params, operation="/sync-batch-plan")
        rel_path = http_path_param(params, remote=self.app.remote)
        action = params.get("action", [""])[0]
        recursive = params.get("recursive", [""])[0] == "1"
        self._validate_batch_gate(action, params)
        op_id = self.app.start_batch_plan(rel_path, action, recursive)
        self._send_json_response(HTTPStatus.ACCEPTED, {"id": op_id})

    def handle_sync_batch(self, query_params: dict[str, list[str]] | None = None) -> None:
        params = self._read_form(skip_backend_guard=True)
        if self._is_generalized_sync_request(params):
            source_id, dest_ids = self._parse_generalized_sync_request(params, query_params)
            action = self._single_form_value(params, "action", json_error=True) or "copy_all"
            if action != "copy_all":
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    "Unsupported generalized batch sync action.",
                    {"json_error": True, "code": "invalid_action"},
                )
            kind = self._single_form_value(params, "kind", json_error=True) or "folder"
            if kind not in {"folder", "file"}:
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    "Unsupported generalized batch sync kind.",
                    {"json_error": True, "code": "invalid_kind"},
                )
            recursive = self._single_form_value(params, "recursive", json_error=True) == "1"
            plan_token = self._single_form_value(params, "plan_token", json_error=True).strip()
            if not plan_token:
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    "Batch plan token is required.",
                    {"json_error": True, "code": "missing_plan_token"},
                )
            expected_action = "copy_file" if kind == "file" else action
            try:
                rel_path = http_path_param(params, remote=None)
                snapshot = self.app.generalized_sync.consume_plan(
                    plan_token,
                    rel_path=rel_path,
                    action=expected_action,
                    recursive=recursive,
                    source_backend_id=source_id,
                    dest_backend_ids=dest_ids,
                )
                operations = self.app.generalized_sync.revalidate_plan(snapshot)
            except BrowserError as exc:
                details = dict(exc.details) if isinstance(exc.details, dict) else {}
                details["json_error"] = True
                raise BrowserError(exc.status, exc.message, details) from exc
            label = f"copy {source_id} -> {', '.join(dest_ids)}: {rel_path or '/'}"
            op_id = self.sync_jobs.submit(
                label,
                operations,
                batch=(snapshot.kind != "file"),
                success_message="Batch sync complete" if snapshot.kind != "file" else "Sync complete",
            )
            self._send_json_response(HTTPStatus.ACCEPTED, {"id": op_id, "total": snapshot.total})
            return

        if query_params:
            self._enforce_legacy_route_backend_access(query_params, operation="/sync-batch")
        self._enforce_legacy_route_backend_access(params, operation="/sync-batch")
        rel_path = http_path_param(params, remote=self.app.remote)
        action = params.get("action", [""])[0]
        recursive = params.get("recursive", [""])[0] == "1"
        plan_token = params.get("plan_token", [""])[0]
        self._validate_batch_gate(action, params)
        if not plan_token:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Batch plan token is required.")
        snapshot = self.app.consume_batch_plan_snapshot(plan_token, rel_path, action, recursive)
        operations = self.app.batch_sync_operations(snapshot)
        label = f"{action.replace('_', ' ')}: {rel_path or '/'}"
        op_id = self.sync_jobs.submit(
            label,
            operations,
            batch=True,
            success_message="Batch sync complete",
        )
        self._send_json_response(HTTPStatus.ACCEPTED, {"id": op_id, "total": snapshot.total})

    def handle_sync_cancel(self) -> None:
        params = self._read_form(skip_backend_guard=True)
        op_id = self._single_form_value(params, "id", json_error=True).strip()
        if not op_id:
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "Sync operation id is required.",
                {"json_error": True, "code": "missing_op_id"},
            )
        cancelled = bool(self.sync_jobs.cancel(op_id))
        self._send_json_response(HTTPStatus.OK, {"id": op_id, "cancelled": cancelled})

    def handle_local_only_delete_bat(self) -> None:
        params = self._read_form()
        rel_path = http_path_param(params, remote=self.app.remote)
        recursive = params.get("recursive", [""])[0] == "1"
        if params.get("enable_to_local", [""])[0] != "1":
            raise BrowserError(HTTPStatus.FORBIDDEN, "Enable sync to local before downloading delete commands.")
        script, total = self.app.local_only_delete_batch(rel_path, recursive)
        body = script.encode("utf-8-sig")
        safe_name = canonical_basename(rel_path) or "root"
        safe_name = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in safe_name)
        filename = f"delete-local-only-{safe_name}.bat"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/x-msdos-program")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("X-Local-Only-File-Count", str(total))
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_refresh_cache(self) -> None:
        parsed_query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        params = self._read_form(allow_any_readable_backend=True)
        merged_backend_params: dict[str, list[str]] = {}
        if "backend" in parsed_query and "backend" in params:
            merged_backend_params["backend"] = [*parsed_query["backend"], *params["backend"]]
        elif "backend" in params:
            merged_backend_params["backend"] = params["backend"]
        elif "backend" in parsed_query:
            merged_backend_params["backend"] = parsed_query["backend"]
        backend_id, active_adapter = self._resolve_browse_backend_access(
            merged_backend_params,
            operation="/refresh-cache",
        )
        path_remote = active_adapter.root if not active_adapter.is_local else None
        rel_path = http_path_param(params, remote=path_remote)
        recursive = params.get("recursive", [""])[0] == "1"
        all_backends = params.get("all_backends", [""])[0] == "1"
        defer_reload = params.get("defer_reload", [""])[0] == "1"
        client_id, nav_seq = self._browse_client_context(params)
        full_target = (
            remote_target(active_adapter.root, rel_path)
            if not active_adapter.is_local
            else f"{active_adapter.backend_id}:{rel_path}"
        )
        if all_backends:
            invalidated = []
            for adapter in self.app.backend_registry.backends:
                if not adapter.capabilities.readable:
                    continue
                invalidated.extend(
                    self.app.invalidate_backend_cache(
                        adapter.backend_id,
                        rel_path,
                        recursive=recursive,
                        include_ancestors=True,
                        invalidate_ancestor_listings=False,
                    )
                )
        else:
            invalidated = self.app.invalidate_backend_cache(
                active_adapter.backend_id,
                rel_path,
                recursive=recursive,
                include_ancestors=bool(backend_id is not None),
                invalidate_ancestor_listings=False,
            )
        cache = self.app.folder_cache
        page_time = time.time()
        if cache:
            try:
                cache.notify_page_load(
                    page_time,
                    page_key=rel_path,
                    force=True,
                    client_id=client_id,
                    nav_seq=nav_seq,
                    backend_id=active_adapter.backend_id if backend_id is not None else None,
                )
            except TypeError:
                cache.notify_page_load(page_time, page_key=rel_path, force=True)
            if not recursive and not defer_reload:
                refresh_consumer = None
                if client_id and hasattr(cache, "browse_consumer"):
                    try:
                        refresh_consumer = cache.browse_consumer(
                            rel_path,
                            client_id,
                            backend_id=active_adapter.backend_id if backend_id is not None else None,
                        )
                    except TypeError:
                        refresh_consumer = cache.browse_consumer(rel_path, client_id)
                if backend_id is not None or active_adapter.is_local:
                    if hasattr(cache, "request_for_backend"):
                        cache.request_for_backend(
                            active_adapter.backend_id,
                            rel_path,
                            page_time,
                            priority_tier=0,
                            consumer=refresh_consumer,
                            client_id=client_id,
                            nav_seq=nav_seq,
                        )
                else:
                    if refresh_consumer is not None:
                        try:
                            cache.request(full_target, page_time, consumer=refresh_consumer)
                        except TypeError:
                            cache.request(full_target, page_time)
                    else:
                        cache.request(full_target, page_time)
        body = _json.dumps({
            "status": "refreshing",
            "backend": active_adapter.backend_id,
            "path": rel_path,
            "recursive": recursive,
            "invalidated": sorted(set(invalidated), key=str.casefold),
        }).encode("utf-8")
        self.send_response(HTTPStatus.ACCEPTED)
        self.send_header("Content-Type", "application/json")
        self._send_no_store_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, status: HTTPStatus, body: str, head_only: bool = False) -> None:
        encoded, compressed = self._maybe_gzip_body(body.encode("utf-8"))
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._send_html_asset_cache_headers()
        self.send_header("Vary", "Accept-Encoding")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        if head_only:
            return
        try:
            self.wfile.write(encoded)
        except (ConnectionAbortedError, BrokenPipeError):
            pass  # client navigated away; response not needed

    def render_error(self, status: HTTPStatus, message: str, head_only: bool = False) -> None:
        try:
            self.send_html(status, error_html(status, message), head_only=head_only)
        except (ConnectionAbortedError, BrokenPipeError):
            pass

    def log_error(self, fmt: str, *args: object) -> None:  # type: ignore[override]
        """Suppress connection-abort tracebacks; log other errors normally."""
        msg = fmt % args
        if "ConnectionAbortedError" in msg or "BrokenPipeError" in msg or "10053" in msg:
            logoutput.log_plain(time.strftime("%H:%M:%S"), "client disconnected before response sent")
            return
        super().log_error(fmt, *args)  # type: ignore[misc]

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # Don't log polling endpoints to avoid noise.
        if self.path.startswith("/logs") or self.path.startswith("/folder-info") or self.path.startswith("/sync-status"):
            return
        super().log_request(code, size)

    def log_message(self, fmt: str, *args: object) -> None:
        msg = fmt % args
        ts = time.strftime("%H:%M:%S")
        logstore.append("request", msg)
        if getattr(self.server, "log_requests", True):
            logoutput.log_plain(ts, msg)
