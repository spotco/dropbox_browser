from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Callable

from .cacheio import copy_file_atomic
from .config import TEMP_DIR, VideoToolsConfig
from .errors import BrowserError
from .formatting import parse_rclone_time
from .paths import CanonicalPathError, PhysicalSource, canonical_basename, clean_rel_path, remote_target
from .rclone import RcloneCancelToken, RcloneCancelled, RcloneClient, RcloneTimeoutError
from .thumbnails import (
    _CLOUD_THUMBNAIL_PROVIDER_KINDS,
    build_thumbnail_cache_key,
    cancel_token_for_callback,
    cloud_thumbnail_file_id,
    infer_cloud_thumbnail_provider_kind,
    resolve_cloud_thumbnail_target,
    thumbnail_source_for_row,
)
from .windows_names import ResolutionStatus, resolve_local_source
from . import workertrace


VIDEO_THUMBNAIL_EXTENSIONS = frozenset({
    ".avi", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".ts", ".webm", ".wmv",
})
VIDEO_THUMBNAIL_OUTPUT_FORMAT = "jpeg"
VIDEO_THUMBNAILER_VERSION = "ffmpeg-v3-jpeg-pixfmt-end-fallback"
VIDEO_THUMBNAIL_FRAME_SECONDS = 1.0
# A frame a small distance before EOF is available even for sub-second media.
# This is used only after the ordinary one-second seek produces no frame.
VIDEO_THUMBNAIL_END_SEEK_SECONDS = 0.05


@dataclass(frozen=True)
class VideoThumbnailDescriptor:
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
    backend_id: str | None = None
    backend_scope: str | None = None
    rclone_target: str | None = None
    remote_root: str | None = None
    remote_id: str | None = None
    provider_kind: str | None = None


@dataclass(frozen=True)
class VideoThumbnailResult:
    status: str
    descriptor: VideoThumbnailDescriptor | None
    path: Path | None
    cache_hit: bool
    error_message: str | None = None

    @property
    def ok(self) -> bool:
        return self.path is not None and self.status in {"ready", "generated"}


def is_video_thumbnailable(path: str, is_dir: bool = False) -> bool:
    if is_dir:
        return False
    name = path or ""
    if "/" in name or "\\" in name or "%" in name:
        try:
            decoded = canonical_basename(name)
            if decoded:
                name = decoded
        except CanonicalPathError:
            name = PurePosixPath(name).name
    idx = name.rfind(".")
    if idx <= 0 or idx == len(name) - 1 or name[:idx].lstrip(".") == "":
        return False
    return name[idx:].casefold() in VIDEO_THUMBNAIL_EXTENSIONS


video_thumbnail_source_for_row = thumbnail_source_for_row


def build_video_thumbnail_cache_key(
    *,
    source: str,
    rel_path: str,
    size_bytes: int | None,
    modified_time: float | None,
    thumbnail_size: int,
    output_format: str = VIDEO_THUMBNAIL_OUTPUT_FORMAT,
    thumbnailer_version: str = VIDEO_THUMBNAILER_VERSION,
    backend_scope: str | None = None,
    content_id: str | None = None,
) -> str:
    return build_thumbnail_cache_key(
        source=source,
        rel_path=rel_path,
        size_bytes=size_bytes,
        modified_time=modified_time,
        thumbnail_size=thumbnail_size,
        output_format=output_format,
        thumbnailer_version=thumbnailer_version,
        backend_scope=backend_scope,
        content_id=content_id,
        extra_fields={"frame_seconds": VIDEO_THUMBNAIL_FRAME_SECONDS},
    )


class VideoThumbnailService:
    DEFAULT_MAX_CONCURRENT_GENERATIONS = 2

    def __init__(
        self,
        rclone: RcloneClient,
        remote: str,
        local_root: Path | None,
        video_tools_config: VideoToolsConfig,
        *,
        cache_dir: Path,
        local_resolver: Callable[[str], PhysicalSource] | None = None,
        max_concurrent_generations: int = DEFAULT_MAX_CONCURRENT_GENERATIONS,
    ) -> None:
        self.rclone = rclone
        self.remote = remote
        self.local_root = local_root.resolve() if local_root else None
        self.video_tools_config = video_tools_config
        self.cache_dir = cache_dir
        self.local_resolver = local_resolver
        self._inflight_guard = threading.Lock()
        self._inflight: dict[str, dict[str, Any]] = {}
        self._gen_semaphore = threading.Semaphore(max(1, int(max_concurrent_generations)))

    def descriptor_for_path(self, rel_path: str, source: str) -> VideoThumbnailDescriptor | None:
        normalized = clean_rel_path(rel_path)
        if not is_video_thumbnailable(normalized):
            workertrace.append("video_thumbnail_unsupported_format", rel_path=normalized, source=source)
            return None
        if source == "local":
            return self._local_descriptor(normalized)
        if source == "remote":
            return self._remote_descriptor(normalized)
        raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported video thumbnail source.")

    def _can_try_cloud_thumbnail(
        self,
        descriptor: VideoThumbnailDescriptor,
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
        descriptor: VideoThumbnailDescriptor | None,
        *,
        remote_input_url: str | None = None,
        rclone_client: RcloneClient | None = None,
        extra_args: tuple[str, ...] = (),
        is_cancelled: Callable[[], bool] | None = None,
    ) -> VideoThumbnailResult:
        if descriptor is None:
            return VideoThumbnailResult("unsupported", None, None, False)
        if descriptor.cache_path.exists():
            self._trace("video_thumbnail_cache_hit", descriptor)
            return VideoThumbnailResult("ready", descriptor, descriptor.cache_path, True)
        if callable(is_cancelled) and is_cancelled():
            return VideoThumbnailResult(
                "cancelled",
                descriptor,
                None,
                False,
                "Client disconnected before video thumbnail generation started.",
            )
        can_try_cloud = self._can_try_cloud_thumbnail(descriptor, rclone_client=rclone_client)
        if not self.video_tools_config.video_thumbnail_enabled:
            return VideoThumbnailResult("disabled", descriptor, None, False, "ffmpeg video thumbnails are unavailable.")
        if self.video_tools_config.ffmpeg_exe is None and not can_try_cloud:
            return VideoThumbnailResult("disabled", descriptor, None, False, "ffmpeg video thumbnails are unavailable.")
        max_input = int(self.video_tools_config.video_thumbnail_max_input_bytes or 0)
        if not can_try_cloud and max_input > 0 and descriptor.size_bytes is not None and descriptor.size_bytes > max_input:
            self._trace("video_thumbnail_oversized_input", descriptor)
            return VideoThumbnailResult("oversized", descriptor, None, False, "Input exceeds video thumbnail size limit.")
        waiter_check_token = object()
        with self._inflight_guard:
            state = self._inflight.get(descriptor.cache_key)
            if state is None:
                state = {
                    "event": threading.Event(),
                    "result": None,
                    "cancel_checks": {waiter_check_token: is_cancelled},
                }
                self._inflight[descriptor.cache_key] = state
                owner = True
            else:
                state["cancel_checks"][waiter_check_token] = is_cancelled
                owner = False
        if not owner:
            wait_timeout = max(
                5.0,
                float(getattr(self.video_tools_config, "video_thumbnail_timeout_seconds", 20.0)) * 3.0 + 10.0,
            )
            deadline = time.monotonic() + wait_timeout
            try:
                while not state["event"].wait(timeout=0.05):
                    if callable(is_cancelled) and is_cancelled():
                        return VideoThumbnailResult(
                            "cancelled",
                            descriptor,
                            None,
                            False,
                            "Client disconnected while waiting for video thumbnail generation.",
                        )
                    if time.monotonic() >= deadline:
                        return VideoThumbnailResult(
                            "timeout", descriptor, None, False, "Timed out waiting for in-flight video thumbnail generation."
                        )
                result = state.get("result")
                if isinstance(result, VideoThumbnailResult):
                    return result
                if callable(is_cancelled) and is_cancelled():
                    return VideoThumbnailResult(
                        "cancelled",
                        descriptor,
                        None,
                        False,
                        "Client disconnected while waiting for video thumbnail generation.",
                    )
                return VideoThumbnailResult(
                    "failed", descriptor, None, False, "Video thumbnail generation failed."
                )
            finally:
                with self._inflight_guard:
                    state["cancel_checks"].pop(waiter_check_token, None)

        def _all_callers_cancelled() -> bool:
            with self._inflight_guard:
                checks = list(state["cancel_checks"].values())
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
                    cancelled_result = VideoThumbnailResult(
                        "cancelled",
                        descriptor,
                        None,
                        False,
                        "Client disconnected before video thumbnail generation started.",
                    )
                    state["result"] = cancelled_result
                    return cancelled_result
                acquired = self._gen_semaphore.acquire(timeout=0.05)
            if _all_callers_cancelled():
                cancelled_result = VideoThumbnailResult(
                    "cancelled",
                    descriptor,
                    None,
                    False,
                    "Client disconnected before video thumbnail generation started.",
                )
                state["result"] = cancelled_result
                return cancelled_result
            if descriptor.cache_path.exists():
                self._trace("video_thumbnail_cache_hit", descriptor)
                result = VideoThumbnailResult("ready", descriptor, descriptor.cache_path, True)
                state["result"] = result
                return result
            gen_kwargs: dict[str, Any] = {"remote_input_url": remote_input_url}
            if rclone_client is not None and rclone_client is not self.rclone:
                gen_kwargs["rclone_client"] = rclone_client
            if extra_args:
                gen_kwargs["extra_args"] = extra_args
            if is_cancelled is not None:
                gen_kwargs["is_cancelled"] = _all_callers_cancelled
            result = self._generate(descriptor, **gen_kwargs)
            state["result"] = result
            return result
        finally:
            if acquired:
                self._gen_semaphore.release()
            state["event"].set()
            with self._inflight_guard:
                state["cancel_checks"].pop(waiter_check_token, None)
                self._inflight.pop(descriptor.cache_key, None)

    def _local_descriptor(self, rel_path: str) -> VideoThumbnailDescriptor | None:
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
        return self._descriptor("local", rel_path, local_path, stat.st_size, stat.st_mtime)

    def _remote_descriptor(self, rel_path: str) -> VideoThumbnailDescriptor | None:
        remote_path = remote_target(self.remote, rel_path)
        stat = self.rclone.stat(remote_path)
        if bool(stat.get("IsDir")):
            return None
        name = str(stat.get("Name") or stat.get("Path") or rel_path)
        if not is_video_thumbnailable(name):
            return None
        return self._descriptor(
            "remote",
            rel_path,
            None,
            stat.get("Size"),
            parse_rclone_time(stat.get("ModTime")),
            rclone_target=remote_path,
            remote_root=self.remote,
            remote_id=str(stat.get("ID") or "") or None,
            provider_kind=infer_cloud_thumbnail_provider_kind(
                remote_root=self.remote,
                rclone_target=remote_path,
                fallback_remote=self.remote,
            ),
        )

    def descriptor_for_resolved_source(
        self,
        resolved: Any,
        *,
        preserve_legacy_key: bool = False,
        remote_root: str | None = None,
        provider_kind: str | None = None,
    ) -> VideoThumbnailDescriptor | None:
        normalized = clean_rel_path(resolved.canonical_path)
        if not is_video_thumbnailable(normalized):
            workertrace.append(
                "video_thumbnail_unsupported_format",
                rel_path=normalized,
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
        return self._descriptor(
            source,
            normalized,
            local_path,
            resolved.size,
            resolved.modified_time,
            backend_id=resolved.resolved_backend_id,
            backend_scope=backend_scope,
            content_id=resolved_content_id,
            rclone_target=rclone_target,
            remote_root=None if resolved.is_local else remote_root,
            remote_id=resolved_remote_id,
            provider_kind=effective_provider,
        )

    def _descriptor(
        self,
        source: str,
        rel_path: str,
        local_path: Path | None,
        size_bytes: int | None,
        modified_time: float | None,
        *,
        backend_id: str | None = None,
        backend_scope: str | None = None,
        content_id: str | None = None,
        rclone_target: str | None = None,
        remote_root: str | None = None,
        remote_id: str | None = None,
        provider_kind: str | None = None,
    ) -> VideoThumbnailDescriptor:
        size = max(16, int(self.video_tools_config.video_thumbnail_size or 256))
        key = build_video_thumbnail_cache_key(
            source=source,
            rel_path=rel_path,
            size_bytes=size_bytes,
            modified_time=modified_time,
            thumbnail_size=size,
            backend_scope=backend_scope,
            content_id=content_id,
        )
        return VideoThumbnailDescriptor(
            source=source,
            rel_path=clean_rel_path(rel_path),
            local_path=local_path,
            size_bytes=None if size_bytes is None else int(size_bytes),
            modified_time=modified_time,
            thumbnail_size=size,
            output_format=VIDEO_THUMBNAIL_OUTPUT_FORMAT,
            thumbnailer_version=VIDEO_THUMBNAILER_VERSION,
            cache_key=key,
            cache_path=self.cache_dir / "video" / key[:2] / key[2:4] / f"{key}.jpg",
            backend_id=backend_id,
            backend_scope=backend_scope,
            rclone_target=rclone_target,
            remote_root=remote_root,
            remote_id=remote_id,
            provider_kind=provider_kind,
        )

    def _try_cloud_thumbnail(
        self,
        descriptor: VideoThumbnailDescriptor,
        *,
        rclone_client: RcloneClient | None = None,
        extra_args: tuple[str, ...] = (),
        cancel_token: RcloneCancelToken | None = None,
    ) -> VideoThumbnailResult | None:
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
        file_id = cloud_thumbnail_file_id(provider_kind, descriptor.remote_id)

        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        temp_cloud_path = TEMP_DIR / f"video-thumbnail-cloud-{uuid.uuid4().hex}.tmp"
        try:
            cloud_resp = client.backend_thumbnail(
                remote_root,
                "" if file_id else decoded_rel,
                out_path=temp_cloud_path,
                size=int(descriptor.thumbnail_size),
                format=VIDEO_THUMBNAIL_OUTPUT_FORMAT,
                file_id=file_id,
                cancel_token=cancel_token,
                timeout_seconds=float(self.video_tools_config.video_thumbnail_timeout_seconds),
                extra_args=extra_args,
            )
            if cloud_resp.ok and temp_cloud_path.exists() and temp_cloud_path.stat().st_size > 0:
                copy_file_atomic(
                    descriptor.cache_path,
                    temp_cloud_path,
                    prefix="video-thumbnail-cache-",
                )
                self._trace(
                    "video_thumbnail_generation_success",
                    descriptor,
                    backend_source="cloud",
                    cloud_backend=cloud_resp.backend or provider_kind,
                    content_type=cloud_resp.content_type or None,
                )
                return VideoThumbnailResult("generated", descriptor, descriptor.cache_path, False)
            self._trace(
                "video_thumbnail_cloud_fallback",
                descriptor,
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

    def _generate(
        self,
        descriptor: VideoThumbnailDescriptor,
        *,
        remote_input_url: str | None,
        rclone_client: RcloneClient | None = None,
        extra_args: tuple[str, ...] = (),
        is_cancelled: Callable[[], bool] | None = None,
    ) -> VideoThumbnailResult:
        if descriptor.source == "remote":
            try:
                with cancel_token_for_callback(is_cancelled) as cancel_token:
                    cloud_result = self._try_cloud_thumbnail(
                        descriptor,
                        rclone_client=rclone_client,
                        extra_args=extra_args,
                        cancel_token=cancel_token,
                    )
                    if cloud_result is not None:
                        return cloud_result
                    if cancel_token is not None and cancel_token.cancelled:
                        return VideoThumbnailResult(
                            "cancelled",
                            descriptor,
                            None,
                            False,
                            "Client disconnected during video thumbnail generation.",
                        )
            except RcloneCancelled:
                return VideoThumbnailResult(
                    "cancelled",
                    descriptor,
                    None,
                    False,
                    "Client disconnected during video thumbnail generation.",
                )
            except RcloneTimeoutError:
                self._trace("video_thumbnail_generation_timeout", descriptor)
                return VideoThumbnailResult("timeout", descriptor, None, False, "Video thumbnail generation timed out.")
        if self.video_tools_config.ffmpeg_exe is None:
            return VideoThumbnailResult("disabled", descriptor, None, False, "ffmpeg video thumbnails are unavailable.")
        max_input = int(self.video_tools_config.video_thumbnail_max_input_bytes or 0)
        if max_input > 0 and descriptor.size_bytes is not None and descriptor.size_bytes > max_input:
            self._trace("video_thumbnail_oversized_input", descriptor)
            return VideoThumbnailResult("oversized", descriptor, None, False, "Input exceeds video thumbnail size limit.")
        local_stat_before: tuple[int, int] | None = None
        extra_input_args: list[str] = []
        if descriptor.source == "local":
            if not descriptor.local_path or not descriptor.local_path.is_file():
                return VideoThumbnailResult("failed", descriptor, None, False, "Local video thumbnail input is unavailable.")
            try:
                st_before = descriptor.local_path.stat()
                local_stat_before = (int(st_before.st_size), int(st_before.st_mtime_ns))
            except OSError:
                return VideoThumbnailResult("failed", descriptor, None, False, "Local video thumbnail input is unavailable.")
            input_path = f"file:{descriptor.local_path}"
            extra_input_args = ["-protocol_whitelist", "file"]
        else:
            input_path = str(remote_input_url or "")
        if not input_path:
            return VideoThumbnailResult("failed", descriptor, None, False, "Video thumbnail input is unavailable.")
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        output_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=TEMP_DIR, prefix="video-thumbnail-out-", suffix=".jpg", delete=False) as handle:
                output_path = Path(handle.name)
            scale = int(descriptor.thumbnail_size)
            vf = f"scale={scale}:{scale}:force_original_aspect_ratio=decrease,pad={scale}:{scale}:(ow-iw)/2:(oh-ih)/2:color=black"
            def build_command(seek_args: list[str]) -> list[str]:
                return [
                    str(self.video_tools_config.ffmpeg_exe),
                    "-hide_banner", "-loglevel", "error", "-y",
                    *extra_input_args,
                    *seek_args,
                    "-i", input_path,
                    "-map", "0:v:0",
                    "-frames:v", "1",
                    "-vf", vf,
                    "-an", "-c:v", "mjpeg", "-pix_fmt", "yuvj420p", "-q:v", "4",
                    str(output_path),
                ]

            def has_output(process: subprocess.CompletedProcess[bytes]) -> bool:
                return process.returncode == 0 and output_path is not None and output_path.exists() and output_path.stat().st_size > 0

            timeout = float(self.video_tools_config.video_thumbnail_timeout_seconds)
            command = build_command(["-ss", str(VIDEO_THUMBNAIL_FRAME_SECONDS)])
            proc = self._run_ffmpeg(command, timeout=timeout)
            if not has_output(proc):
                initial_error = proc.stderr.decode("utf-8", "replace").strip()
                fallback_command = build_command(["-sseof", f"-{VIDEO_THUMBNAIL_END_SEEK_SECONDS:g}"])
                fallback_proc = self._run_ffmpeg(fallback_command, timeout=timeout)
                if has_output(fallback_proc):
                    self._trace(
                        "video_thumbnail_end_fallback",
                        descriptor,
                        seek_seconds=VIDEO_THUMBNAIL_END_SEEK_SECONDS,
                    )
                    proc = fallback_proc
                else:
                    error = (
                        fallback_proc.stderr.decode("utf-8", "replace").strip()
                        or initial_error
                        or "FFmpeg did not produce a video thumbnail."
                    )
                    self._trace("video_thumbnail_generation_failure", descriptor, error_message=error)
                    return VideoThumbnailResult("failed", descriptor, None, False, error)
            if local_stat_before is not None and descriptor.local_path is not None:
                try:
                    st_after = descriptor.local_path.stat()
                    if (int(st_after.st_size), int(st_after.st_mtime_ns)) != local_stat_before:
                        return VideoThumbnailResult("failed", descriptor, None, False, "Local video source changed during thumbnail generation.")
                except OSError:
                    return VideoThumbnailResult("failed", descriptor, None, False, "Local video source became unavailable during thumbnail generation.")
            copy_file_atomic(
                descriptor.cache_path,
                output_path,
                prefix="video-thumbnail-cache-",
            )
            self._trace("video_thumbnail_generation_success", descriptor)
            return VideoThumbnailResult("generated", descriptor, descriptor.cache_path, False)
        except subprocess.TimeoutExpired:
            self._trace("video_thumbnail_generation_timeout", descriptor)
            return VideoThumbnailResult("timeout", descriptor, None, False, "Video thumbnail generation timed out.")
        except FileNotFoundError as exc:
            return VideoThumbnailResult("disabled", descriptor, None, False, str(exc))
        finally:
            if output_path is not None:
                try:
                    output_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _run_ffmpeg(self, command: list[str], *, timeout: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
        )

    def _trace(self, event: str, descriptor: VideoThumbnailDescriptor, **fields: Any) -> None:
        workertrace.append(event, rel_path=descriptor.rel_path, source=descriptor.source, cache_key=descriptor.cache_key, **fields)
