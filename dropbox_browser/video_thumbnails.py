from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable

from .cacheio import copy_file_atomic
from .config import TEMP_DIR, VideoToolsConfig
from .errors import BrowserError
from .formatting import parse_rclone_time
from .paths import CanonicalPathError, PhysicalSource, canonical_basename, clean_rel_path, remote_target
from .rclone import RcloneClient
from .thumbnails import build_thumbnail_cache_key, thumbnail_source_for_row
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

    def ensure_thumbnail(
        self,
        descriptor: VideoThumbnailDescriptor | None,
        *,
        remote_input_url: str | None = None,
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
        if not self.video_tools_config.video_thumbnail_enabled or self.video_tools_config.ffmpeg_exe is None:
            return VideoThumbnailResult("disabled", descriptor, None, False, "ffmpeg video thumbnails are unavailable.")
        max_input = int(self.video_tools_config.video_thumbnail_max_input_bytes or 0)
        if max_input > 0 and descriptor.size_bytes is not None and descriptor.size_bytes > max_input:
            self._trace("video_thumbnail_oversized_input", descriptor)
            return VideoThumbnailResult("oversized", descriptor, None, False, "Input exceeds video thumbnail size limit.")
        with self._inflight_guard:
            state = self._inflight.get(descriptor.cache_key)
            if state is None:
                state = {"event": threading.Event(), "result": None}
                self._inflight[descriptor.cache_key] = state
                owner = True
            else:
                owner = False
        if not owner:
            wait_timeout = max(
                5.0,
                float(getattr(self.video_tools_config, "video_thumbnail_timeout_seconds", 20.0)) * 3.0 + 10.0,
            )
            deadline = time.monotonic() + wait_timeout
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
            return result if isinstance(result, VideoThumbnailResult) else VideoThumbnailResult(
                "failed", descriptor, None, False, "Video thumbnail generation failed."
            )
        acquired = False
        try:
            while not acquired:
                if callable(is_cancelled) and is_cancelled():
                    return VideoThumbnailResult(
                        "cancelled",
                        descriptor,
                        None,
                        False,
                        "Client disconnected before video thumbnail generation started.",
                    )
                acquired = self._gen_semaphore.acquire(timeout=0.05)
            if callable(is_cancelled) and is_cancelled():
                return VideoThumbnailResult(
                    "cancelled",
                    descriptor,
                    None,
                    False,
                    "Client disconnected before video thumbnail generation started.",
                )
            if descriptor.cache_path.exists():
                self._trace("video_thumbnail_cache_hit", descriptor)
                result = VideoThumbnailResult("ready", descriptor, descriptor.cache_path, True)
                state["result"] = result
                return result
            result = self._generate(descriptor, remote_input_url=remote_input_url)
            state["result"] = result
            return result
        finally:
            if acquired:
                self._gen_semaphore.release()
            state["event"].set()
            with self._inflight_guard:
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
        stat = self.rclone.stat(remote_target(self.remote, rel_path))
        if bool(stat.get("IsDir")):
            return None
        name = str(stat.get("Name") or stat.get("Path") or rel_path)
        if not is_video_thumbnailable(name):
            return None
        return self._descriptor("remote", rel_path, None, stat.get("Size"), parse_rclone_time(stat.get("ModTime")))

    def descriptor_for_resolved_source(
        self,
        resolved: Any,
        *,
        preserve_legacy_key: bool = False,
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
        resolved_content_id = None if preserve_legacy_key else getattr(resolved, "content_id", None)
        backend_scope = (
            None
            if preserve_legacy_key
            else f"{resolved.resolved_backend_id}:{resolved.backend_fingerprint}:{resolved.source_version}"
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
        )

    def _generate(self, descriptor: VideoThumbnailDescriptor, *, remote_input_url: str | None) -> VideoThumbnailResult:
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
            proc = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=timeout,
            )
            if not has_output(proc):
                initial_error = proc.stderr.decode("utf-8", "replace").strip()
                fallback_command = build_command(["-sseof", f"-{VIDEO_THUMBNAIL_END_SEEK_SECONDS:g}"])
                fallback_proc = subprocess.run(
                    fallback_command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=timeout,
                )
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

    def _trace(self, event: str, descriptor: VideoThumbnailDescriptor, **fields: Any) -> None:
        workertrace.append(event, rel_path=descriptor.rel_path, source=descriptor.source, cache_key=descriptor.cache_key, **fields)
