from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Iterator

from .backends import _infer_provider_kind
from .cacheio import copy_file_atomic, replace_file_atomic
from .config import TEMP_DIR, THUMBNAIL_CACHE_DIR, ThumbnailConfig
from .errors import BrowserError
from .formatting import parse_rclone_time
from .paths import (
    CanonicalPathError,
    PhysicalSource,
    canonical_basename,
    child_remote_path,
    clean_rel_path,
    logical_segments,
    remote_target,
)
from .rclone import RcloneCancelToken, RcloneCancelled, RcloneClient, RcloneTimeoutError
from .windows_names import ResolutionStatus, resolve_local_source
from . import workertrace


# Keep this extension set aligned with
# dropbox_browser/assets/js/browse/image-hover-preview.js.
THUMBNAILABLE_IMAGE_EXTENSIONS = frozenset({
    ".apng",
    ".avif",
    ".bmp",
    ".gif",
    ".ico",
    ".jpeg",
    ".jpg",
    ".png",
    ".svg",
    ".webp",
})

THUMBNAIL_OUTPUT_FORMAT = "png"
THUMBNAILER_VERSION = "imagick-v1"
DEFAULT_MAX_CONCURRENT_THUMBNAIL_GENERATIONS = 6
PREVIEW_THUMBNAIL_SIZE_BUCKETS = (64, 128, 256, 512, 640, 1024)
THUMBNAIL_MODE_SQUARE = "square"
THUMBNAIL_MODE_PREVIEW = "preview"


def normalize_thumbnail_request_size(raw_size: str | int | None, *, default_size: int) -> int:
    """Normalize an optional HTTP `size` parameter to a bounded discrete bucket."""
    if raw_size is None:
        return int(default_size)
    text = str(raw_size).strip()
    if not text:
        return int(default_size)
    try:
        requested = int(text)
    except ValueError:
        return int(default_size)
    if requested <= 0:
        return int(default_size)
    for bucket in PREVIEW_THUMBNAIL_SIZE_BUCKETS:
        if requested <= bucket:
            return bucket
    return PREVIEW_THUMBNAIL_SIZE_BUCKETS[-1]


def normalize_thumbnail_mode(raw_mode: str | None) -> str:
    mode = str(raw_mode or "").strip().lower()
    if mode == THUMBNAIL_MODE_PREVIEW:
        return THUMBNAIL_MODE_PREVIEW
    return THUMBNAIL_MODE_SQUARE
_IMAGE_MAGICK_INPUT_PREFIX = "thumbnail-src-"
_IMAGE_MAGICK_OUTPUT_PREFIX = "thumbnail-out-"
_IMAGE_MAGICK_OUTPUT_SUFFIX = ".png"
_CLOUD_THUMBNAIL_PROVIDER_KINDS = frozenset({"dropbox", "gdrive"})
_ALPHA_IMAGE_EXTENSIONS = frozenset({".apng", ".avif", ".gif", ".ico", ".png", ".svg", ".webp"})
_DROPBOX_CLOUD_THUMBNAIL_MAX_BYTES = 20 * 1024 * 1024


def sniff_image_content_type(header: bytes, *, default: str) -> str:
    """Detect image MIME type from magic header bytes, falling back to ``default``."""
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return default


def infer_cloud_thumbnail_provider_kind(
    *,
    provider_kind: str | None = None,
    backend_id: str | None = None,
    remote_root: str | None = None,
    rclone_target: str | None = None,
    fallback_remote: str = "",
) -> str | None:
    if provider_kind in _CLOUD_THUMBNAIL_PROVIDER_KINDS:
        return provider_kind
    if provider_kind is not None:
        return None
    root_hint = remote_root or rclone_target or fallback_remote or ""
    inferred = _infer_provider_kind(str(backend_id or ""), str(root_hint))
    return inferred if inferred in _CLOUD_THUMBNAIL_PROVIDER_KINDS else None


def cloud_thumbnail_file_id(provider_kind: str | None, remote_id: str | None) -> str | None:
    clean = str(remote_id or "").strip()
    if not clean:
        return None
    if provider_kind == "dropbox":
        return clean if clean.startswith(("id:", "rev:")) else None
    if provider_kind == "gdrive":
        return clean
    return None


def resolve_cloud_thumbnail_target(
    rel_path: str,
    *,
    remote_root: str | None = None,
    rclone_target: str | None = None,
    fallback_remote: str = "",
) -> tuple[str, str] | None:
    """Resolve ``(remote_root, decoded_rel_path)`` suitable for ``rclone backend thumbnail``."""
    try:
        segments = logical_segments(rel_path)
    except CanonicalPathError:
        return None
    if not segments:
        return None
    if any("/" in segment or "\\" in segment for segment in segments):
        return None
    decoded_rel = "/".join(segments)

    effective_remote = str(remote_root or "")
    if not effective_remote:
        target_text = str(rclone_target or "")
        fb_text = str(fallback_remote or "")
        if target_text and ":" in target_text:
            fb_norm = fb_text.rstrip("/")
            if fb_norm and (
                (fb_norm.endswith(":") and target_text.startswith(fb_norm))
                or (not fb_norm.endswith(":") and target_text.startswith(fb_norm + "/"))
            ):
                effective_remote = fb_text
            else:
                effective_remote = target_text.split(":", 1)[0] + ":"
        elif fb_text:
            effective_remote = fb_text
    if not effective_remote or ":" not in effective_remote:
        return None
    return effective_remote, decoded_rel


@contextmanager
def cancel_token_for_callback(
    is_cancelled: Callable[[], bool] | None,
    *,
    poll_interval: float = 0.05,
) -> Iterator[RcloneCancelToken | None]:
    """Bridge a polling disconnect callback to an ``RcloneCancelToken`` for subprocess cancellation."""
    if not callable(is_cancelled):
        yield None
        return
    token = RcloneCancelToken()
    stop_event = threading.Event()

    def _safe_is_cancelled() -> bool:
        try:
            return bool(is_cancelled())
        except Exception:
            return False

    if _safe_is_cancelled():
        token.cancel()
        yield token
        return

    def _watch() -> None:
        while not stop_event.wait(poll_interval):
            if _safe_is_cancelled():
                token.cancel()
                return

    watcher = threading.Thread(target=_watch, daemon=True, name="thumbnail-cancel-watch")
    watcher.start()
    try:
        yield token
    finally:
        stop_event.set()
        watcher.join(timeout=0.2)


@dataclass(frozen=True)
class ThumbnailDescriptor:
    source: str
    rel_path: str
    local_path: Path | None
    size_bytes: int | None
    modified_time: float | None
    thumbnail_size: int
    output_format: str
    thumbnailer_version: str
    cache_key: str
    cache_path: Path
    rclone_target: str | None = None
    backend_id: str | None = None
    backend_scope: str | None = None
    remote_root: str | None = None
    remote_id: str | None = None
    provider_kind: str | None = None
    mode: str = THUMBNAIL_MODE_SQUARE


@dataclass(frozen=True)
class ThumbnailResult:
    status: str
    descriptor: ThumbnailDescriptor | None
    path: Path | None
    cache_hit: bool
    error_message: str | None = None

    @property
    def ok(self) -> bool:
        return self.path is not None and self.status in {"ready", "generated"}


def _suffix_lower(name: str) -> str:
    idx = name.rfind(".")
    if idx <= 0 or idx == len(name) - 1:
        return ""
    if name[:idx].lstrip(".") == "":
        return ""
    return name[idx:].lower()


def thumbnailable_image_extension(path: str) -> str:
    name = path or ""
    if "/" in name or "\\" in name or "%" in name:
        try:
            decoded = canonical_basename(name)
            if decoded:
                name = decoded
        except CanonicalPathError:
            name = PurePosixPath(name).name
    return _suffix_lower(name)


def is_thumbnailable_image(path: str, is_dir: bool) -> bool:
    if is_dir:
        return False
    return thumbnailable_image_extension(path) in THUMBNAILABLE_IMAGE_EXTENSIONS


def thumbnail_source_for_row(row: dict[str, Any], status_label: str | None = None) -> str | None:
    if bool(row.get("is_dir")):
        return None
    status = status_label or str(row.get("status_label") or "")
    has_remote = bool(row.get("remote"))
    has_local = bool(row.get("local"))
    if has_remote and has_local and status == "Has Diffs":
        return "local"
    if has_remote:
        return "remote"
    if has_local:
        return "local"
    return None


def build_thumbnail_cache_key(
    *,
    source: str,
    rel_path: str,
    size_bytes: int | None,
    modified_time: float | None,
    thumbnail_size: int,
    output_format: str = THUMBNAIL_OUTPUT_FORMAT,
    thumbnailer_version: str = THUMBNAILER_VERSION,
    backend_scope: str | None = None,
    content_id: str | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> str:
    if content_id:
        payload: dict[str, Any] = {
            "content_id": str(content_id),
            "output_format": str(output_format).casefold(),
            "thumbnail_size": int(thumbnail_size),
            "thumbnailer_version": str(thumbnailer_version),
        }
    else:
        payload = {
            "modified_time": None if modified_time is None else round(float(modified_time), 6),
            "output_format": str(output_format).casefold(),
            "rel_path": clean_rel_path(rel_path),
            "size_bytes": None if size_bytes is None else int(size_bytes),
            "source": str(source),
            "thumbnail_size": int(thumbnail_size),
            "thumbnailer_version": str(thumbnailer_version),
        }
        if backend_scope:
            payload["backend_scope"] = str(backend_scope)
    if extra_fields:
        payload.update(extra_fields)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def thumbnail_cache_path(
    cache_key: str,
    *,
    output_format: str = THUMBNAIL_OUTPUT_FORMAT,
    cache_dir: Path | None = None,
) -> Path:
    normalized_format = str(output_format).lower().lstrip(".") or THUMBNAIL_OUTPUT_FORMAT
    cache_root = THUMBNAIL_CACHE_DIR if cache_dir is None else cache_dir
    return cache_root / cache_key[:2] / cache_key[2:4] / f"{cache_key}.{normalized_format}"


def _descriptor_from_parts(
    *,
    source: str,
    rel_path: str,
    local_path: Path | None,
    size_bytes: int | None,
    modified_time: float | None,
    thumbnail_size: int,
    output_format: str = THUMBNAIL_OUTPUT_FORMAT,
    thumbnailer_version: str = THUMBNAILER_VERSION,
    cache_dir: Path | None = None,
    backend_scope: str | None = None,
    content_id: str | None = None,
    rclone_target: str | None = None,
    backend_id: str | None = None,
    remote_root: str | None = None,
    remote_id: str | None = None,
    provider_kind: str | None = None,
    mode: str = THUMBNAIL_MODE_SQUARE,
) -> ThumbnailDescriptor:
    norm_mode = normalize_thumbnail_mode(mode)
    extra_key_fields = {"mode": norm_mode} if norm_mode != THUMBNAIL_MODE_SQUARE else None
    cache_key = build_thumbnail_cache_key(
        source=source,
        rel_path=rel_path,
        size_bytes=None if size_bytes is None else int(size_bytes),
        modified_time=None if modified_time is None else float(modified_time),
        thumbnail_size=thumbnail_size,
        output_format=output_format,
        thumbnailer_version=thumbnailer_version,
        backend_scope=backend_scope,
        content_id=content_id,
        extra_fields=extra_key_fields,
    )
    return ThumbnailDescriptor(
        source=source,
        rel_path=clean_rel_path(rel_path),
        local_path=local_path,
        size_bytes=None if size_bytes is None else int(size_bytes),
        modified_time=None if modified_time is None else float(modified_time),
        thumbnail_size=int(thumbnail_size),
        output_format=str(output_format).lower(),
        thumbnailer_version=str(thumbnailer_version),
        cache_key=cache_key,
        cache_path=thumbnail_cache_path(cache_key, output_format=output_format, cache_dir=cache_dir),
        rclone_target=rclone_target,
        backend_id=backend_id,
        backend_scope=backend_scope,
        remote_root=remote_root,
        remote_id=remote_id,
        provider_kind=provider_kind,
        mode=norm_mode,
    )


def thumbnail_descriptor_for_row(
    parent_rel_path: str,
    row: dict[str, Any],
    *,
    status_label: str | None = None,
    thumbnail_size: int,
    output_format: str = THUMBNAIL_OUTPUT_FORMAT,
    thumbnailer_version: str = THUMBNAILER_VERSION,
    cache_dir: Path | None = None,
) -> ThumbnailDescriptor | None:
    name = str(row.get("name") or "")
    if not is_thumbnailable_image(name, bool(row.get("is_dir"))):
        return None
    source = thumbnail_source_for_row(row, status_label=status_label)
    if source is None:
        return None
    rel_path = clean_rel_path(child_remote_path(parent_rel_path, name))
    local_path = Path(row["local_path"]) if source == "local" and row.get("local_path") else None
    size_bytes = row.get("local_size") if source == "local" else row.get("remote_size")
    modified_time = row.get("local_mtime") if source == "local" else row.get("remote_mtime")
    return _descriptor_from_parts(
        source=source,
        rel_path=rel_path,
        local_path=local_path,
        size_bytes=size_bytes,
        modified_time=modified_time,
        thumbnail_size=thumbnail_size,
        output_format=output_format,
        thumbnailer_version=thumbnailer_version,
        cache_dir=cache_dir,
    )


def _write_file_atomic(path: Path, source_path: Path, *, move: bool = False) -> None:
    if move:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            replace_file_atomic(source_path, path)
            return
        except OSError:
            pass
    copy_file_atomic(path, source_path, prefix="thumbnail-cache-")


class ThumbnailService:
    def __init__(
        self,
        rclone: RcloneClient,
        remote: str,
        local_root: Path | None,
        thumbnail_config: ThumbnailConfig,
        local_resolver: Callable[[str], PhysicalSource] | None = None,
        *,
        max_concurrent_generations: int = DEFAULT_MAX_CONCURRENT_THUMBNAIL_GENERATIONS,
    ) -> None:
        self.rclone = rclone
        self.remote = remote
        self.local_root = local_root.resolve() if local_root else None
        self.thumbnail_config = thumbnail_config
        self.local_resolver = local_resolver
        self._inflight_guard = threading.Lock()
        self._inflight: dict[str, dict[str, Any]] = {}
        self._gen_semaphore = threading.Semaphore(max(1, int(max_concurrent_generations)))

    def descriptor_for_path(self, rel_path: str, source: str) -> ThumbnailDescriptor | None:
        normalized_rel_path = clean_rel_path(rel_path)
        if not is_thumbnailable_image(normalized_rel_path, False):
            workertrace.append(
                "thumbnail_unsupported_format",
                rel_path=normalized_rel_path,
                source=source,
            )
            return None
        if source == "local":
            return self._local_descriptor(normalized_rel_path)
        if source == "remote":
            return self._remote_descriptor(normalized_rel_path)
        raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported thumbnail source.")

    def descriptor_for_resolved_source(
        self,
        resolved: Any,
        *,
        preserve_legacy_key: bool = False,
        remote_root: str | None = None,
        provider_kind: str | None = None,
        thumbnail_size: int | None = None,
        mode: str = THUMBNAIL_MODE_SQUARE,
    ) -> ThumbnailDescriptor | None:
        normalized_rel_path = clean_rel_path(resolved.canonical_path)
        if not is_thumbnailable_image(normalized_rel_path, False):
            workertrace.append(
                "thumbnail_unsupported_format",
                rel_path=normalized_rel_path,
                source="local" if resolved.is_local else "remote",
                backend_id=resolved.resolved_backend_id,
            )
            return None
        source = "local" if resolved.is_local else "remote"
        local_path = resolved.physical_path if resolved.is_local and isinstance(resolved.physical_path, Path) else None
        rclone_target = None if resolved.is_local else str(resolved.physical_path)
        resolved_content_id = None if preserve_legacy_key else getattr(resolved, "content_id", None)
        backend_scope = (
            None
            if preserve_legacy_key
            else f"{resolved.resolved_backend_id}:{resolved.backend_fingerprint}:{resolved.source_version}"
        )
        resolved_remote_id = None if resolved.is_local else (getattr(resolved, "remote_id", None) or None)
        effective_provider = None if resolved.is_local else infer_cloud_thumbnail_provider_kind(
            provider_kind=provider_kind,
            backend_id=resolved.resolved_backend_id,
            remote_root=remote_root,
            rclone_target=rclone_target,
            fallback_remote=self.remote,
        )
        effective_size = (
            int(thumbnail_size)
            if thumbnail_size is not None and int(thumbnail_size) > 0
            else self.thumbnail_config.size
        )
        return _descriptor_from_parts(
            source=source,
            rel_path=normalized_rel_path,
            local_path=local_path,
            size_bytes=resolved.size,
            modified_time=resolved.modified_time,
            thumbnail_size=effective_size,
            backend_scope=backend_scope,
            content_id=resolved_content_id,
            rclone_target=rclone_target,
            backend_id=resolved.resolved_backend_id,
            remote_root=None if resolved.is_local else remote_root,
            remote_id=resolved_remote_id,
            provider_kind=effective_provider,
            mode=mode,
        )

    def _can_try_cloud_thumbnail(
        self,
        descriptor: ThumbnailDescriptor,
        *,
        rclone_client: RcloneClient | None = None,
    ) -> bool:
        if descriptor.source != "remote":
            return False
        client = rclone_client or self.rclone
        if not callable(getattr(client, "backend_thumbnail", None)):
            return False
        provider_kind = infer_cloud_thumbnail_provider_kind(
            provider_kind=descriptor.provider_kind,
            backend_id=descriptor.backend_id,
            remote_root=descriptor.remote_root,
            rclone_target=descriptor.rclone_target,
            fallback_remote=self.remote,
        )
        if provider_kind not in _CLOUD_THUMBNAIL_PROVIDER_KINDS:
            return False
        target_info = resolve_cloud_thumbnail_target(
            descriptor.rel_path,
            remote_root=descriptor.remote_root,
            rclone_target=descriptor.rclone_target,
            fallback_remote=self.remote,
        )
        if target_info is None:
            return False
        supports_fn = getattr(client, "supports_backend_command", None)
        if callable(supports_fn) and supports_fn(target_info[0], "thumbnail") is False:
            return False
        return True

    def ensure_thumbnail(
        self,
        descriptor: ThumbnailDescriptor | None,
        *,
        rclone_client: RcloneClient | None = None,
        extra_args: tuple[str, ...] = (),
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ThumbnailResult:
        if descriptor is None:
            return ThumbnailResult(status="unsupported", descriptor=None, path=None, cache_hit=False)
        if descriptor.cache_path.exists():
            self._trace_event("thumbnail_cache_hit", descriptor)
            return ThumbnailResult(status="ready", descriptor=descriptor, path=descriptor.cache_path, cache_hit=True)
        if callable(is_cancelled) and is_cancelled():
            return ThumbnailResult(
                status="cancelled",
                descriptor=descriptor,
                path=None,
                cache_hit=False,
                error_message="Client disconnected before thumbnail generation started.",
            )
        can_try_cloud = self._can_try_cloud_thumbnail(descriptor, rclone_client=rclone_client)
        if not self.thumbnail_config.configured_enabled:
            self._trace_event("thumbnail_magick_missing", descriptor)
            return ThumbnailResult(
                status="disabled",
                descriptor=descriptor,
                path=None,
                cache_hit=False,
                error_message="Vendored ImageMagick is not available.",
            )
        if (not self.thumbnail_config.enabled or self.thumbnail_config.magick_exe is None) and not can_try_cloud:
            self._trace_event("thumbnail_magick_missing", descriptor)
            return ThumbnailResult(
                status="disabled",
                descriptor=descriptor,
                path=None,
                cache_hit=False,
                error_message="Vendored ImageMagick is not available.",
            )
        if (
            not can_try_cloud
            and descriptor.size_bytes is not None
            and descriptor.size_bytes > int(self.thumbnail_config.max_input_bytes)
        ):
            self._trace_event("thumbnail_oversized_input", descriptor)
            return ThumbnailResult(
                status="oversized",
                descriptor=descriptor,
                path=None,
                cache_hit=False,
                error_message="Input exceeds thumbnail size limit.",
            )
        waiter_check_token = object()
        inflight: dict[str, Any] | None = None
        while True:
            if descriptor.cache_path.exists():
                self._trace_event("thumbnail_cache_hit", descriptor)
                return ThumbnailResult(status="ready", descriptor=descriptor, path=descriptor.cache_path, cache_hit=True)
            if callable(is_cancelled) and is_cancelled():
                return ThumbnailResult(
                    status="cancelled",
                    descriptor=descriptor,
                    path=None,
                    cache_hit=False,
                    error_message="Client disconnected before thumbnail generation started.",
                )
            with self._inflight_guard:
                existing = self._inflight.get(descriptor.cache_key)
                if existing is None:
                    inflight = {
                        "event": threading.Event(),
                        "result": None,
                        "cancel_checks": {waiter_check_token: is_cancelled},
                        "is_batch": False,
                    }
                    self._inflight[descriptor.cache_key] = inflight
                    owner = True
                else:
                    inflight = existing
                    inflight["cancel_checks"][waiter_check_token] = is_cancelled
                    owner = False
            if owner:
                break
            wait_timeout = max(5.0, float(self.thumbnail_config.timeout_seconds) * 3.0 + 10.0)
            deadline = time.monotonic() + wait_timeout
            try:
                while not inflight["event"].wait(timeout=0.05):
                    if callable(is_cancelled) and is_cancelled():
                        return ThumbnailResult(
                            status="cancelled",
                            descriptor=descriptor,
                            path=None,
                            cache_hit=False,
                            error_message="Client disconnected while waiting for thumbnail generation.",
                        )
                    if time.monotonic() >= deadline:
                        return ThumbnailResult(
                            status="timeout",
                            descriptor=descriptor,
                            path=None,
                            cache_hit=False,
                            error_message="Timed out waiting for in-flight thumbnail generation.",
                        )
                result = inflight.get("result")
                if isinstance(result, ThumbnailResult):
                    if result.ok or not inflight.get("is_batch"):
                        return result
                elif not inflight.get("is_batch"):
                    if callable(is_cancelled) and is_cancelled():
                        return ThumbnailResult(
                            status="cancelled",
                            descriptor=descriptor,
                            path=None,
                            cache_hit=False,
                            error_message="Client disconnected while waiting for thumbnail generation.",
                        )
                    return ThumbnailResult(
                        status="failed",
                        descriptor=descriptor,
                        path=None,
                        cache_hit=False,
                        error_message="Thumbnail generation failed.",
                    )
                # Batch inflight finished without populating this cache key (e.g. unsupported item,
                # stock rclone fallback, or batch caller cancelled while this waiter stayed active):
                # loop back and fall through to normal single-item generation.
            finally:
                with self._inflight_guard:
                    inflight["cancel_checks"].pop(waiter_check_token, None)
        assert inflight is not None

        def _all_callers_cancelled() -> bool:
            with self._inflight_guard:
                checks = list(inflight["cancel_checks"].values())
            if not checks:
                return False
            for check in checks:
                if not callable(check):
                    return False
                try:
                    if not check():
                        return False
                except Exception:
                    return False
            return True

        acquired = False
        try:
            while not acquired:
                if _all_callers_cancelled():
                    cancelled_result = ThumbnailResult(
                        status="cancelled",
                        descriptor=descriptor,
                        path=None,
                        cache_hit=False,
                        error_message="Client disconnected before thumbnail generation started.",
                    )
                    inflight["result"] = cancelled_result
                    return cancelled_result
                acquired = self._gen_semaphore.acquire(timeout=0.05)
            if _all_callers_cancelled():
                cancelled_result = ThumbnailResult(
                    status="cancelled",
                    descriptor=descriptor,
                    path=None,
                    cache_hit=False,
                    error_message="Client disconnected before thumbnail generation started.",
                )
                inflight["result"] = cancelled_result
                return cancelled_result
            if descriptor.cache_path.exists():
                self._trace_event("thumbnail_cache_hit", descriptor)
                result = ThumbnailResult(status="ready", descriptor=descriptor, path=descriptor.cache_path, cache_hit=True)
                inflight["result"] = result
                return result
            self._trace_event("thumbnail_cache_miss", descriptor)
            gen_kwargs: dict[str, Any] = {}
            if rclone_client is not None and rclone_client is not self.rclone:
                gen_kwargs["rclone_client"] = rclone_client
            if extra_args:
                gen_kwargs["extra_args"] = extra_args
            if is_cancelled is not None:
                gen_kwargs["is_cancelled"] = _all_callers_cancelled
            result = self._generate_thumbnail(descriptor, **gen_kwargs)
            inflight["result"] = result
            return result
        finally:
            if acquired:
                self._gen_semaphore.release()
            with self._inflight_guard:
                inflight["cancel_checks"].pop(waiter_check_token, None)
                if self._inflight.get(descriptor.cache_key) is inflight:
                    self._inflight.pop(descriptor.cache_key, None)
            inflight["event"].set()

    def _local_descriptor(self, rel_path: str) -> ThumbnailDescriptor | None:
        if self.local_root is None:
            return None
        if self.local_resolver is not None:
            source = self.local_resolver(rel_path)
        else:
            source = resolve_local_source(self.local_root, rel_path)
        local_path = source.physical_path if isinstance(source.physical_path, Path) else None
        if source.status in {ResolutionStatus.MISSING, ResolutionStatus.UNSUPPORTED} or local_path is None:
            return None
        if not local_path.is_file():
            return None
        stat = local_path.stat()
        return _descriptor_from_parts(
            source="local",
            rel_path=rel_path,
            local_path=local_path,
            size_bytes=stat.st_size,
            modified_time=stat.st_mtime,
            thumbnail_size=self.thumbnail_config.size,
        )

    def _remote_descriptor(self, rel_path: str) -> ThumbnailDescriptor | None:
        remote_path = remote_target(self.remote, rel_path)
        try:
            stat = self.rclone.stat(remote_path)
        except BrowserError as exc:
            if exc.status == HTTPStatus.NOT_FOUND:
                return None
            raise
        if bool(stat.get("IsDir")):
            return None
        name = str(stat.get("Name") or stat.get("Path") or rel_path)
        if not is_thumbnailable_image(name, False):
            return None
        return _descriptor_from_parts(
            source="remote",
            rel_path=rel_path,
            local_path=None,
            size_bytes=stat.get("Size"),
            modified_time=parse_rclone_time(stat.get("ModTime")),
            thumbnail_size=self.thumbnail_config.size,
            rclone_target=remote_path,
            remote_root=self.remote,
            remote_id=str(stat.get("ID") or "") or None,
            provider_kind=infer_cloud_thumbnail_provider_kind(
                remote_root=self.remote,
                rclone_target=remote_path,
                fallback_remote=self.remote,
            ),
        )

    def _try_cloud_thumbnail(
        self,
        descriptor: ThumbnailDescriptor,
        *,
        rclone_client: RcloneClient | None = None,
        extra_args: tuple[str, ...] = (),
        cancel_token: RcloneCancelToken | None = None,
        started: float,
    ) -> ThumbnailResult | None:
        if not self._can_try_cloud_thumbnail(descriptor, rclone_client=rclone_client):
            return None
        provider_kind = infer_cloud_thumbnail_provider_kind(
            provider_kind=descriptor.provider_kind,
            backend_id=descriptor.backend_id,
            remote_root=descriptor.remote_root,
            rclone_target=descriptor.rclone_target,
            fallback_remote=self.remote,
        )
        target_info = resolve_cloud_thumbnail_target(
            descriptor.rel_path,
            remote_root=descriptor.remote_root,
            rclone_target=descriptor.rclone_target,
            fallback_remote=self.remote,
        )
        if target_info is None:
            return None
        remote_root, decoded_rel = target_info
        client = rclone_client or self.rclone
        ext = thumbnailable_image_extension(descriptor.rel_path)
        requested_format = "png" if ext in _ALPHA_IMAGE_EXTENSIONS else "jpeg"
        file_id = cloud_thumbnail_file_id(provider_kind, descriptor.remote_id)
        file_size = descriptor.size_bytes if provider_kind == "dropbox" else None

        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        temp_cloud_path = TEMP_DIR / f"thumbnail-cloud-{uuid.uuid4().hex}.tmp"
        try:
            cloud_resp = client.backend_thumbnail(
                remote_root,
                "" if file_id else decoded_rel,
                out_path=temp_cloud_path,
                size=int(descriptor.thumbnail_size),
                format=requested_format,
                file_id=file_id,
                file_size=file_size,
                cancel_token=cancel_token,
                timeout_seconds=float(self.thumbnail_config.timeout_seconds),
                extra_args=extra_args,
            )
            if cloud_resp.ok and temp_cloud_path.exists() and temp_cloud_path.stat().st_size > 0:
                output_size_bytes = temp_cloud_path.stat().st_size
                _write_file_atomic(descriptor.cache_path, temp_cloud_path, move=True)
                self._trace_event(
                    "thumbnail_generation_success",
                    descriptor,
                    elapsed_ms=self._elapsed_ms_since(started),
                    output_size_bytes=output_size_bytes,
                    backend_source="cloud",
                    cloud_backend=cloud_resp.backend or provider_kind,
                    content_type=cloud_resp.content_type or None,
                )
                return ThumbnailResult(
                    status="generated",
                    descriptor=descriptor,
                    path=descriptor.cache_path,
                    cache_hit=False,
                )
            self._trace_event(
                "thumbnail_cloud_fallback",
                descriptor,
                elapsed_ms=self._elapsed_ms_since(started),
                cloud_backend=cloud_resp.backend or provider_kind,
                reason=cloud_resp.reason or ("empty_output" if cloud_resp.ok else "unavailable"),
                detail=cloud_resp.detail or None,
            )
            return None
        finally:
            try:
                temp_cloud_path.unlink(missing_ok=True)
            except OSError:
                pass

    def supports_cloud_batch(
        self,
        remote_root: str | None = None,
        *,
        rclone_client: RcloneClient | None = None,
    ) -> bool | None:
        if not self.thumbnail_config.configured_enabled:
            return False
        client = rclone_client or self.rclone
        if not callable(getattr(client, "backend_thumbnails_batch", None)):
            return False
        effective_remote = str(remote_root or self.remote or "")
        if not effective_remote or ":" not in effective_remote:
            return False
        supports_fn = getattr(client, "supports_backend_command", None)
        if callable(supports_fn):
            return supports_fn(effective_remote, "thumbnails-batch")
        return None

    def prefetch_cloud_batch(
        self,
        descriptors: list[ThumbnailDescriptor] | tuple[ThumbnailDescriptor, ...],
        *,
        rclone_client: RcloneClient | None = None,
        extra_args: tuple[str, ...] = (),
        cancel_token: RcloneCancelToken | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        stats: dict[str, Any] | None = None,
    ) -> dict[str, ThumbnailResult]:
        """Prefetch a batch of Dropbox image thumbnails via ``rclone backend thumbnails-batch``."""
        results: dict[str, ThumbnailResult] = {}
        if stats is not None:
            stats.setdefault("cache_hits", 0)
            stats.setdefault("generated", 0)
            stats.setdefault("supported", True)
            stats.setdefault("cancelled", False)
            stats.setdefault("prefetched_paths", [])
        if not self.thumbnail_config.configured_enabled:
            if stats is not None:
                stats["supported"] = False
            return results
        client = rclone_client or self.rclone
        batch_fn = getattr(client, "backend_thumbnails_batch", None)
        if not callable(batch_fn):
            if stats is not None:
                stats["supported"] = False
            return results
        supports_fn = getattr(client, "supports_backend_command", None)

        def _safe_is_cancelled() -> bool:
            if not callable(is_cancelled):
                return False
            try:
                return bool(is_cancelled())
            except Exception:
                return False

        def _check_cancelled(active_token: RcloneCancelToken | None) -> bool:
            return (active_token is not None and active_token.cancelled) or _safe_is_cancelled()

        grouped: dict[tuple[str, int, str], list[tuple[ThumbnailDescriptor, str]]] = {}
        seen_keys: set[str] = set()
        any_unsupported = False
        any_supported = False
        for descriptor in descriptors:
            if descriptor is None or descriptor.source != "remote":
                continue
            if descriptor.cache_key in seen_keys:
                continue
            seen_keys.add(descriptor.cache_key)
            if descriptor.cache_path.exists():
                results[descriptor.cache_key] = ThumbnailResult(
                    status="ready",
                    descriptor=descriptor,
                    path=descriptor.cache_path,
                    cache_hit=True,
                )
                if stats is not None:
                    stats["cache_hits"] += 1
                    stats["prefetched_paths"].append(descriptor.rel_path)
                continue
            provider_kind = infer_cloud_thumbnail_provider_kind(
                provider_kind=descriptor.provider_kind,
                backend_id=descriptor.backend_id,
                remote_root=descriptor.remote_root,
                rclone_target=descriptor.rclone_target,
                fallback_remote=self.remote,
            )
            if provider_kind != "dropbox":
                continue
            if (
                descriptor.size_bytes is not None
                and descriptor.size_bytes > _DROPBOX_CLOUD_THUMBNAIL_MAX_BYTES
            ):
                continue
            target_info = resolve_cloud_thumbnail_target(
                descriptor.rel_path,
                remote_root=descriptor.remote_root,
                rclone_target=descriptor.rclone_target,
                fallback_remote=self.remote,
            )
            if target_info is None:
                continue
            remote_root, decoded_rel = target_info
            if callable(supports_fn) and supports_fn(remote_root, "thumbnails-batch") is False:
                any_unsupported = True
                continue
            ext = thumbnailable_image_extension(descriptor.rel_path)
            req_format = "png" if ext in _ALPHA_IMAGE_EXTENSIONS else "jpeg"
            grouped.setdefault((remote_root, int(descriptor.thumbnail_size), req_format), []).append(
                (descriptor, decoded_rel)
            )

        max_batch = int(getattr(client, "BACKEND_THUMBNAIL_BATCH_MAX", 25))
        was_cancelled = False
        batch_state_guard = threading.Lock()
        token_ctx = (
            cancel_token_for_callback(is_cancelled)
            if cancel_token is None and callable(is_cancelled)
            else None
        )

        def _run_one_group(
            group_key: tuple[str, int, str],
            group_items: list[tuple[ThumbnailDescriptor, str]],
            active_token: RcloneCancelToken | None,
        ) -> None:
            nonlocal any_unsupported, any_supported, was_cancelled
            remote_root, size_px, req_format = group_key
            if _check_cancelled(active_token):
                with batch_state_guard:
                    was_cancelled = True
                return
            if callable(supports_fn) and supports_fn(remote_root, "thumbnails-batch") is False:
                with batch_state_guard:
                    any_unsupported = True
                return
            for offset in range(0, len(group_items), max_batch):
                if _check_cancelled(active_token):
                    with batch_state_guard:
                        was_cancelled = True
                    return
                chunk = group_items[offset:offset + max_batch]
                batch_token = object()
                claimed_chunk: list[tuple[ThumbnailDescriptor, str, dict[str, Any]]] = []
                with self._inflight_guard:
                    for desc, decoded_rel in chunk:
                        if desc.cache_path.exists():
                            with batch_state_guard:
                                results[desc.cache_key] = ThumbnailResult(
                                    status="ready",
                                    descriptor=desc,
                                    path=desc.cache_path,
                                    cache_hit=True,
                                )
                                if stats is not None:
                                    stats["cache_hits"] += 1
                                    stats["prefetched_paths"].append(desc.rel_path)
                            continue
                        if desc.cache_key in self._inflight:
                            continue
                        entry: dict[str, Any] = {
                            "event": threading.Event(),
                            "result": None,
                            "cancel_checks": {batch_token: is_cancelled},
                            "is_batch": True,
                        }
                        self._inflight[desc.cache_key] = entry
                        claimed_chunk.append((desc, decoded_rel, entry))
                if not claimed_chunk:
                    continue
                acquired = False
                started = time.perf_counter()
                try:
                    while not acquired:
                        if _check_cancelled(active_token):
                            with batch_state_guard:
                                was_cancelled = True
                            return
                        acquired = self._gen_semaphore.acquire(timeout=0.05)
                    if _check_cancelled(active_token):
                        with batch_state_guard:
                            was_cancelled = True
                        return
                    TEMP_DIR.mkdir(parents=True, exist_ok=True)
                    temp_dir = Path(tempfile.mkdtemp(prefix="thumbnail-batch-", dir=TEMP_DIR))
                    try:
                        batch_resp = batch_fn(
                            remote_root,
                            [rel for _, rel, _ in claimed_chunk],
                            out_dir=temp_dir,
                            size=size_px,
                            format=req_format,
                            cancel_token=active_token,
                            timeout_seconds=max(float(self.thumbnail_config.timeout_seconds), 30.0),
                            extra_args=extra_args,
                        )
                        if not batch_resp.ok:
                            if batch_resp.reason == "command_unsupported":
                                with batch_state_guard:
                                    any_unsupported = True
                            workertrace.append(
                                "thumbnail_batch_prefetch_failed",
                                remote_root=remote_root,
                                format=req_format,
                                requested=len(claimed_chunk),
                                reason=batch_resp.reason or "error",
                                detail=batch_resp.detail or None,
                                elapsed_ms=self._elapsed_ms_since(started),
                            )
                            break
                        with batch_state_guard:
                            any_supported = True
                        by_target = {rel: (desc, entry) for desc, rel, entry in claimed_chunk}
                        chunk_generated = 0
                        for idx, item in enumerate(batch_resp.items):
                            desc_entry: tuple[ThumbnailDescriptor, dict[str, Any]] | None = None
                            if idx < len(claimed_chunk) and (
                                not item.target or item.target == claimed_chunk[idx][1]
                            ):
                                desc_entry = (claimed_chunk[idx][0], claimed_chunk[idx][2])
                            elif item.target and item.target in by_target:
                                desc_entry = by_target[item.target]
                            if desc_entry is None:
                                continue
                            desc, entry = desc_entry
                            if not item.ok or not item.out_path:
                                continue
                            out_file = Path(item.out_path)
                            if out_file.exists() and out_file.stat().st_size > 0:
                                _write_file_atomic(desc.cache_path, out_file, move=True)
                                thumb_res = ThumbnailResult(
                                    status="generated",
                                    descriptor=desc,
                                    path=desc.cache_path,
                                    cache_hit=False,
                                )
                                entry["result"] = thumb_res
                                chunk_generated += 1
                                with batch_state_guard:
                                    results[desc.cache_key] = thumb_res
                                    if stats is not None:
                                        stats["generated"] += 1
                                        stats["prefetched_paths"].append(desc.rel_path)
                        workertrace.append(
                            "thumbnail_batch_prefetch_success",
                            remote_root=remote_root,
                            format=req_format,
                            requested=len(claimed_chunk),
                            generated=chunk_generated,
                            elapsed_ms=self._elapsed_ms_since(started),
                        )
                    except RcloneCancelled:
                        with batch_state_guard:
                            was_cancelled = True
                        workertrace.append(
                            "thumbnail_batch_prefetch_cancelled",
                            remote_root=remote_root,
                            format=req_format,
                            requested=len(claimed_chunk),
                            elapsed_ms=self._elapsed_ms_since(started),
                        )
                        return
                    except (subprocess.TimeoutExpired, RcloneTimeoutError):
                        workertrace.append(
                            "thumbnail_batch_prefetch_timeout",
                            remote_root=remote_root,
                            format=req_format,
                            requested=len(claimed_chunk),
                            elapsed_ms=self._elapsed_ms_since(started),
                        )
                        break
                    finally:
                        shutil.rmtree(temp_dir, ignore_errors=True)
                finally:
                    if acquired:
                        self._gen_semaphore.release()
                    with self._inflight_guard:
                        for desc, _, entry in claimed_chunk:
                            entry["cancel_checks"].pop(batch_token, None)
                            if self._inflight.get(desc.cache_key) is entry:
                                self._inflight.pop(desc.cache_key, None)
                    for _, _, entry in claimed_chunk:
                        entry["event"].set()

        def _run_groups(active_token: RcloneCancelToken | None) -> None:
            if not grouped:
                return
            items_list = list(grouped.items())
            if len(items_list) == 1:
                _run_one_group(items_list[0][0], items_list[0][1], active_token)
                return
            max_workers = min(2, len(items_list))
            with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="thumb-batch") as pool:
                futures = [
                    pool.submit(_run_one_group, gkey, gitems, active_token)
                    for gkey, gitems in items_list
                ]
                for fut in futures:
                    fut.result()

        if token_ctx is not None:
            with token_ctx as bridged_token:
                _run_groups(bridged_token)
        else:
            _run_groups(cancel_token)

        if stats is not None:
            stats["cancelled"] = was_cancelled
            if any_unsupported and not any_supported:
                stats["supported"] = False
        return results

    def _generate_thumbnail(
        self,
        descriptor: ThumbnailDescriptor,
        *,
        rclone_client: RcloneClient | None = None,
        extra_args: tuple[str, ...] = (),
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ThumbnailResult:
        if descriptor.cache_path.exists():
            self._trace_event("thumbnail_cache_hit", descriptor)
            return ThumbnailResult(status="ready", descriptor=descriptor, path=descriptor.cache_path, cache_hit=True)
        source_path: Path | None = None
        temp_input_path: Path | None = None
        temp_output_path: Path | None = None
        started = time.perf_counter()
        local_stat_before: tuple[int, int] | None = None
        try:
            with cancel_token_for_callback(is_cancelled) as cancel_token:
                cloud_result = self._try_cloud_thumbnail(
                    descriptor,
                    rclone_client=rclone_client,
                    extra_args=extra_args,
                    cancel_token=cancel_token,
                    started=started,
                )
                if cloud_result is not None:
                    return cloud_result
                if cancel_token is not None and cancel_token.cancelled:
                    return ThumbnailResult(
                        status="cancelled",
                        descriptor=descriptor,
                        path=None,
                        cache_hit=False,
                        error_message="Client disconnected during thumbnail generation.",
                    )
                if not self.thumbnail_config.enabled or self.thumbnail_config.magick_exe is None:
                    self._trace_event("thumbnail_magick_missing", descriptor)
                    return ThumbnailResult(
                        status="disabled",
                        descriptor=descriptor,
                        path=None,
                        cache_hit=False,
                        error_message="Vendored ImageMagick is not available.",
                    )
                if (
                    descriptor.size_bytes is not None
                    and descriptor.size_bytes > int(self.thumbnail_config.max_input_bytes)
                ):
                    self._trace_event("thumbnail_oversized_input", descriptor)
                    return ThumbnailResult(
                        status="oversized",
                        descriptor=descriptor,
                        path=None,
                        cache_hit=False,
                        error_message="Input exceeds thumbnail size limit.",
                    )
                source_path, temp_input_path = self._materialize_source(
                    descriptor,
                    rclone_client=rclone_client,
                    extra_args=extra_args,
                    cancel_token=cancel_token,
                )
            if descriptor.source == "local" and source_path is not None:
                try:
                    st_before = source_path.stat()
                    local_stat_before = (int(st_before.st_size), int(st_before.st_mtime_ns))
                except OSError:
                    local_stat_before = None
            temp_output_path = self._thumbnail_output_temp_path()
            if descriptor.mode != THUMBNAIL_MODE_SQUARE:
                proc = self._run_magick(
                    source_path,
                    temp_output_path,
                    descriptor.thumbnail_size,
                    mode=descriptor.mode,
                )
            else:
                proc = self._run_magick(source_path, temp_output_path, descriptor.thumbnail_size)
            if proc.returncode != 0:
                stderr = proc.stderr.decode("utf-8", "replace").strip()
                self._trace_event(
                    "thumbnail_generation_failure",
                    descriptor,
                    elapsed_ms=self._elapsed_ms_since(started),
                    error_message=stderr or "Thumbnail generation failed.",
                )
                return ThumbnailResult(
                    status="failed",
                    descriptor=descriptor,
                    path=None,
                    cache_hit=False,
                    error_message=stderr or "Thumbnail generation failed.",
                )
            if not temp_output_path.exists() or temp_output_path.stat().st_size <= 0:
                self._trace_event(
                    "thumbnail_generation_failure",
                    descriptor,
                    elapsed_ms=self._elapsed_ms_since(started),
                    error_message="Thumbnail generation produced no output.",
                )
                return ThumbnailResult(
                    status="failed",
                    descriptor=descriptor,
                    path=None,
                    cache_hit=False,
                    error_message="Thumbnail generation produced no output.",
                )
            if local_stat_before is not None and source_path is not None:
                try:
                    st_after = source_path.stat()
                    if (int(st_after.st_size), int(st_after.st_mtime_ns)) != local_stat_before:
                        return ThumbnailResult(
                            status="failed",
                            descriptor=descriptor,
                            path=None,
                            cache_hit=False,
                            error_message="Local source changed during thumbnail generation.",
                        )
                except OSError:
                    return ThumbnailResult(
                        status="failed",
                        descriptor=descriptor,
                        path=None,
                        cache_hit=False,
                        error_message="Local source became unavailable during thumbnail generation.",
                    )
            output_size_bytes = temp_output_path.stat().st_size
            _write_file_atomic(descriptor.cache_path, temp_output_path, move=True)
            self._trace_event(
                "thumbnail_generation_success",
                descriptor,
                elapsed_ms=self._elapsed_ms_since(started),
                output_size_bytes=output_size_bytes,
            )
            return ThumbnailResult(
                status="generated",
                descriptor=descriptor,
                path=descriptor.cache_path,
                cache_hit=False,
            )
        except RcloneCancelled:
            return ThumbnailResult(
                status="cancelled",
                descriptor=descriptor,
                path=None,
                cache_hit=False,
                error_message="Client disconnected during thumbnail generation.",
            )
        except (subprocess.TimeoutExpired, RcloneTimeoutError):
            self._trace_event(
                "thumbnail_generation_timeout",
                descriptor,
                elapsed_ms=self._elapsed_ms_since(started),
            )
            return ThumbnailResult(
                status="timeout",
                descriptor=descriptor,
                path=None,
                cache_hit=False,
                error_message="Thumbnail generation timed out.",
            )
        except BrowserError as exc:
            self._trace_event(
                "thumbnail_generation_failure",
                descriptor,
                elapsed_ms=self._elapsed_ms_since(started),
                error_message=exc.message,
            )
            return ThumbnailResult(
                status="failed",
                descriptor=descriptor,
                path=None,
                cache_hit=False,
                error_message=exc.message,
            )
        except FileNotFoundError as exc:
            self._trace_event(
                "thumbnail_magick_missing",
                descriptor,
                elapsed_ms=self._elapsed_ms_since(started),
                error_message=str(exc),
            )
            return ThumbnailResult(
                status="disabled",
                descriptor=descriptor,
                path=None,
                cache_hit=False,
                error_message=str(exc),
            )
        finally:
            if temp_input_path is not None:
                try:
                    temp_input_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if temp_output_path is not None:
                try:
                    temp_output_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _materialize_source(
        self,
        descriptor: ThumbnailDescriptor,
        *,
        rclone_client: RcloneClient | None = None,
        extra_args: tuple[str, ...] = (),
        cancel_token: RcloneCancelToken | None = None,
    ) -> tuple[Path, Path | None]:
        if descriptor.source == "local":
            if descriptor.local_path is None:
                raise BrowserError(HTTPStatus.NOT_FOUND, "Local thumbnail source is unavailable.")
            if not descriptor.local_path.exists() or not descriptor.local_path.is_file():
                raise BrowserError(HTTPStatus.NOT_FOUND, "Local thumbnail source was not found.")
            return descriptor.local_path, None
        if descriptor.source != "remote":
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported thumbnail source.")
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        suffix = thumbnailable_image_extension(descriptor.rel_path) or ".bin"
        with tempfile.NamedTemporaryFile(
            dir=TEMP_DIR,
            prefix=_IMAGE_MAGICK_INPUT_PREFIX,
            suffix=suffix,
            delete=False,
        ) as handle:
            temp_input_path = Path(handle.name)
        target = descriptor.rclone_target or remote_target(self.remote, descriptor.rel_path)
        client = rclone_client or self.rclone
        download_fn = getattr(client, "download_file_bounded", None)
        if callable(download_fn):
            download_fn(
                target,
                temp_input_path,
                size_bytes=descriptor.size_bytes,
                timeout_seconds=float(self.thumbnail_config.timeout_seconds),
                max_attempts=2,
                cancel_token=cancel_token,
                extra_args=extra_args,
            )
        else:
            client.copy_file_overwrite(
                target,
                temp_input_path,
                size_bytes=descriptor.size_bytes,
                cancel_token=cancel_token,
            )
        if descriptor.size_bytes is not None:
            try:
                copied_size = temp_input_path.stat().st_size
            except OSError:
                copied_size = -1
            if copied_size != int(descriptor.size_bytes):
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    "Remote thumbnail source changed size during download.",
                )
        return temp_input_path, temp_input_path

    def _thumbnail_output_temp_path(self) -> Path:
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=TEMP_DIR,
            prefix=_IMAGE_MAGICK_OUTPUT_PREFIX,
            suffix=_IMAGE_MAGICK_OUTPUT_SUFFIX,
            delete=False,
        ) as handle:
            return Path(handle.name)

    def _run_magick(
        self,
        input_path: Path,
        output_path: Path,
        thumbnail_size: int,
        *,
        mode: str = THUMBNAIL_MODE_SQUARE,
    ) -> subprocess.CompletedProcess[bytes]:
        assert self.thumbnail_config.magick_exe is not None
        size_px = int(thumbnail_size)
        geometry = f"{size_px}x{size_px}>"
        extent = f"{size_px}x{size_px}"
        command = [str(self.thumbnail_config.magick_exe)]
        if input_path.suffix.lower() in {".jpg", ".jpeg"}:
            # Libjpeg DCT shrink-on-decode avoids full-resolution decode for large camera photos.
            hint_px = max(128, size_px * 2)
            command.extend(["-define", f"jpeg:size={hint_px}x{hint_px}"])
        command.extend([
            f"{input_path}[0]",
            "-auto-orient",
            "-thumbnail",
            geometry,
        ])
        if normalize_thumbnail_mode(mode) != THUMBNAIL_MODE_PREVIEW:
            command.extend([
                "-background",
                "none",
                "-gravity",
                "center",
                "-extent",
                extent,
            ])
        command.append(f"png:{output_path}")
        return subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=float(self.thumbnail_config.timeout_seconds),
        )

    def _trace_event(self, event: str, descriptor: ThumbnailDescriptor, **fields: Any) -> None:
        workertrace.append(
            event,
            rel_path=descriptor.rel_path,
            source=descriptor.source,
            cache_key=descriptor.cache_key,
            thumbnail_size=descriptor.thumbnail_size,
            input_size_bytes=descriptor.size_bytes,
            **fields,
        )

    @staticmethod
    def _elapsed_ms_since(started: float) -> float:
        return round((time.perf_counter() - started) * 1000, 3)
