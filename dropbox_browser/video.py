"""Video player endpoint helpers."""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from . import config as config_module
from .backends import RcloneBackendAdapter, rclone_flags_for_adapter
from .rclone import _kill_process_tree
from .config import TEMP_DIR
from .artifact_identity import BackendVersionRef
from .errors import BrowserError
from .namekeys import filename_compare_key
from .paths import PATH_SCHEMA_CANONICAL, clean_rel_path, remote_target
from .streaming import StallGuardedReader, copy_exact
from .videocache import DiskCacheStore, get_cached_disk_store


VIDEO_ENDPOINT_PREFIX = "/video/endpoints/"
SUPPORTED_VIDEO_EXTENSIONS = (".mkv", ".mp4", ".m4v", ".webm", ".mov", ".avi", ".ts", ".m2ts", ".wmv")
COMPATIBILITY_EXPECTED_EXTENSIONS = (".mkv", ".avi", ".ts", ".m2ts", ".wmv")
SUBTITLE_CACHE_DIR = TEMP_DIR / "subtitle_cache"
HEADER_CACHE_SUBDIR = "video_header_cache"
PROBE_CACHE_SUBDIR = "probe_cache"
SUBTITLE_CACHE_VERSION = "webvtt-v2-ass-cleanup"
SUBTITLE_WINDOW_CACHE_VERSION = "webvtt-window-v2-ass-cleanup"
SUBTITLE_WINDOW_MANIFEST_VERSION = "webvtt-window-manifest-v2-ass-cleanup"
PROBE_CACHE_VERSION = "ffprobe-v4"
HEADER_CACHE_VERSION = "header-v1"
DEFAULT_PROBE_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60.0
DEFAULT_PROBE_CACHE_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_SUBTITLE_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60.0
DEFAULT_SUBTITLE_CACHE_MAX_BYTES = 200 * 1024 * 1024
DEFAULT_HEADER_CACHE_TTL_SECONDS = 24 * 60 * 60.0
DEFAULT_HEADER_CACHE_MAX_BYTES = 500 * 1024 * 1024
DEFAULT_HEADER_CACHE_BYTES = 8 * 1024 * 1024
DEFAULT_PROBE_PROBE_SIZE_BYTES = 2 * 1024 * 1024
DEFAULT_PROBE_ANALYZE_DURATION_US = 3_000_000
HLS_PLAYLIST_NAME = "stream.m3u8"
HLS_SEGMENT_PATTERN = "segment_%05d.m4s"
HLS_VOD_SEGMENT_PATTERN = "segment_%05d.ts"
HLS_SEGMENT_DURATION_SECONDS = 3.0
HLS_INIT_SEGMENT_NAME = "init.mp4"
HLS_VOD_WAIT_AHEAD_SEGMENTS = 4
_VOD_SEGMENT_NAME_RE = re.compile(r"^segment_(\d{5})\.ts$")
HLS_SESSION_TTL_SECONDS = 15 * 60
HLS_MIN_READY_SEGMENTS = 2
HLS_READY_TIMEOUT_SECONDS = 20.0
HLS_ASSET_READY_TIMEOUT_SECONDS = 30.0
HLS_ASSET_READY_TIMEOUT_PROCESS_ALIVE_SECONDS = 120.0
HLS_READY_TIMEOUT_BURN_IN_SECONDS = 30.0
VIDEO_BACKPRESSURE_STEADY_SLEEP_SECONDS = 0.05
VIDEO_BACKPRESSURE_SLOW_SLEEP_SECONDS = 0.15
VIDEO_BACKPRESSURE_HEAVY_SLEEP_SECONDS = 0.75
VIDEO_BACKPRESSURE_PAUSE_SLEEP_SECONDS = 2.0
SUBTITLE_WINDOW_DURATION_SECONDS = 300.0
SUBTITLE_WINDOW_SEEK_LEAD_SECONDS = 15.0
SUBTITLE_WINDOW_SEEK_LAG_SECONDS = SUBTITLE_WINDOW_DURATION_SECONDS - SUBTITLE_WINDOW_SEEK_LEAD_SECONDS
SUBTITLE_WINDOW_OVERLAP_SECONDS = 1.0
SUBTITLE_WINDOW_GAP_ACTION = "pause-until-ready"
SUBTITLE_BURNIN_CACHE_VERSION = "burnin-srt-v1"
VIDEO_BURNIN_TWO_PHASE_MIN_BYTES = 64 * 1024 * 1024
VIDEO_BURNIN_PHASE1_WINDOW_SECONDS = 60.0
VIDEO_BURNIN_ROLLING_WINDOW_SECONDS = 120.0
VIDEO_BURNIN_WINDOW_LEAD_SECONDS = 5.0
VIDEO_BURNIN_WINDOW_TAIL_SECONDS = 10.0
VIDEO_DEBUG_LOG_PATH = TEMP_DIR / "video_debug.jsonl"
_VIDEO_DEBUG_LOG_LOCK = threading.Lock()
_THREAD_LOCK_TYPE = type(threading.Lock())
_THREAD_EVENT_TYPE = type(threading.Event())
_ORIG_SUBPROCESS_RUN = subprocess.run


def _video_session_dir() -> Path:
    return _active_temp_dir() / "video_sessions"


def ffmpeg_popen_kwargs_for_priority(priority: str) -> dict[str, int]:
    normalized = str(priority or "").strip().lower().replace("-", "_")
    if os.name != "nt" or normalized == "normal":
        return {}
    if normalized == "idle":
        creation_flags = getattr(subprocess, "IDLE_PRIORITY_CLASS", None)
    elif normalized == "below_normal":
        creation_flags = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", None)
    else:
        creation_flags = None
    if creation_flags is None:
        return {}
    return {"creationflags": int(creation_flags)}


def _subtitle_window_inflight_guard(app: Any) -> threading.Lock:
    guard = getattr(app, "_subtitle_window_inflight_guard", None)
    if isinstance(guard, _THREAD_LOCK_TYPE):
        return guard
    guard = threading.Lock()
    setattr(app, "_subtitle_window_inflight_guard", guard)
    return guard


def _subtitle_window_inflight_map(app: Any) -> dict[str, dict[str, object]]:
    inflight = getattr(app, "_subtitle_window_inflight", None)
    if isinstance(inflight, dict):
        return inflight
    inflight = {}
    setattr(app, "_subtitle_window_inflight", inflight)
    return inflight


def _acquire_subtitle_window_inflight(app: Any, cache_key: str) -> tuple[bool, dict[str, object]]:
    with _subtitle_window_inflight_guard(app):
        inflight = _subtitle_window_inflight_map(app)
        entry = inflight.get(cache_key)
        if entry is None:
            entry = {"event": threading.Event(), "error": None}
            inflight[cache_key] = entry
            return True, entry
        return False, entry


def _release_subtitle_window_inflight(app: Any, cache_key: str, entry: dict[str, object]) -> None:
    event = entry.get("event")
    if isinstance(event, _THREAD_EVENT_TYPE):
        event.set()
    with _subtitle_window_inflight_guard(app):
        inflight = _subtitle_window_inflight_map(app)
        current = inflight.get(cache_key)
        if current is entry:
            inflight.pop(cache_key, None)


def _peek_subtitle_window_inflight(app: Any, cache_key: str) -> dict[str, object] | None:
    with _subtitle_window_inflight_guard(app):
        inflight = _subtitle_window_inflight_map(app)
        entry = inflight.get(cache_key)
        return entry if isinstance(entry, dict) else None


def _subtitle_backfill_guard(app: Any) -> threading.Lock:
    guard = getattr(app, "_subtitle_backfill_guard", None)
    if isinstance(guard, _THREAD_LOCK_TYPE):
        return guard
    guard = threading.Lock()
    setattr(app, "_subtitle_backfill_guard", guard)
    return guard


def _subtitle_backfill_jobs(app: Any) -> dict[str, threading.Thread]:
    jobs = getattr(app, "_subtitle_backfill_jobs", None)
    if isinstance(jobs, dict):
        return jobs
    jobs = {}
    setattr(app, "_subtitle_backfill_jobs", jobs)
    return jobs


def _subtitle_backfill_context_guard(app: Any) -> threading.Lock:
    guard = getattr(app, "_subtitle_backfill_context_guard", None)
    if isinstance(guard, _THREAD_LOCK_TYPE):
        return guard
    guard = threading.Lock()
    setattr(app, "_subtitle_backfill_context_guard", guard)
    return guard


def _subtitle_backfill_context(app: Any) -> dict[str, object] | None:
    context = getattr(app, "_subtitle_backfill_context", None)
    return context if isinstance(context, dict) else None


def _register_subtitle_backfill_context(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    playback_sync_token: int | None,
    backend_scope: str | None = None,
) -> None:
    with _subtitle_backfill_context_guard(app):
        setattr(app, "_subtitle_backfill_context", {
            "rel_path": clean_rel_path(rel_path),
            "subtitle_stream_index": int(subtitle_stream_index),
            "playback_sync_token": playback_sync_token,
            "backend_scope": backend_scope,
        })


def _subtitle_backfill_cancel_events(app: Any) -> dict[str, threading.Event]:
    events = getattr(app, "_subtitle_backfill_cancel_events", None)
    if isinstance(events, dict):
        return events
    events = {}
    setattr(app, "_subtitle_backfill_cancel_events", events)
    return events


def _subtitle_backfill_procs(app: Any) -> dict[str, subprocess.Popen[bytes]]:
    procs = getattr(app, "_subtitle_backfill_procs", None)
    if isinstance(procs, dict):
        return procs
    procs = {}
    setattr(app, "_subtitle_backfill_procs", procs)
    return procs


def _cancel_subtitle_window_backfill(app: Any, *, rel_path: str | None = None) -> None:
    target_path = clean_rel_path(rel_path) if rel_path else None
    with _subtitle_backfill_context_guard(app):
        ctx = _subtitle_backfill_context(app)
        if target_path is None or (isinstance(ctx, dict) and ctx.get("rel_path") == target_path):
            setattr(app, "_subtitle_backfill_context", {"cancelled": True})
    procs_to_kill: list[subprocess.Popen[bytes]] = []
    with _subtitle_backfill_guard(app):
        events = _subtitle_backfill_cancel_events(app)
        procs = _subtitle_backfill_procs(app)
        for key, ev in list(events.items()):
            if target_path is None or f'"{target_path}"' in key:
                ev.set()
                proc = procs.get(key)
                if proc is not None and proc.poll() is None:
                    procs_to_kill.append(proc)
    for proc in procs_to_kill:
        _kill_process_tree(proc)


def _subtitle_backfill_request_is_current(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    playback_sync_token: int | None,
    backend_scope: str | None = None,
) -> bool:
    with _subtitle_backfill_context_guard(app):
        context = _subtitle_backfill_context(app)
        if context is None:
            return True
        if context.get("cancelled"):
            return False
        return (
            context.get("rel_path") == clean_rel_path(rel_path)
            and int(context.get("subtitle_stream_index") or -1) == int(subtitle_stream_index)
            and context.get("playback_sync_token") == playback_sync_token
            and context.get("backend_scope") == backend_scope
        )


def _video_backend_scope(
    *,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    backend_fingerprint: str | None = None,
    pinned_version: str | None = None,
    source_version: str | None = None,
    preserve_legacy_key: bool = False,
    content_id: str | None = None,
    app: Any = None,
    rel_path: str | None = None,
) -> str | None:
    if preserve_legacy_key:
        return None
    if content_id:
        return f"cid:{content_id}"
    effective_backend = pinned_backend_id or backend_id or ""
    effective_version = pinned_version or source_version or ""
    identity_store = getattr(app, "artifact_identity", None) if app is not None else None
    if (
        identity_store is not None
        and effective_backend
        and backend_fingerprint
        and effective_version
        and rel_path
    ):
        resolved_cid = identity_store.resolve_content_id(
            BackendVersionRef(
                backend_id=effective_backend,
                backend_fingerprint=backend_fingerprint,
                rel_path=rel_path,
                source_version=effective_version,
            )
        )
        if resolved_cid:
            return f"cid:{resolved_cid}"
    if effective_backend or effective_version:
        return f"{effective_backend}:{backend_fingerprint or ''}:{effective_version}"
    return None


def _extract_content_id(backend_scope: str | None, content_id: str | None = None) -> str | None:
    if content_id:
        return str(content_id)
    if isinstance(backend_scope, str) and backend_scope.startswith("cid:"):
        cid = backend_scope[4:].strip()
        return cid or None
    return None


def _local_file_input_url(local_path: Path) -> str:
    return f"file:{local_path}"


def _local_protocol_args(input_url: str) -> list[str]:
    if str(input_url or "").startswith("file:"):
        return ["-protocol_whitelist", "file"]
    return []


def _local_stat_signature(local_path: Path | None) -> tuple[int, int] | None:
    if local_path is None:
        return None
    try:
        st = local_path.stat()
        return (int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return None


def log_video_debug(app: Any, event: str, **fields: object) -> None:
    if not bool(getattr(app, "video_debug_logs", False)):
        return
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "event": event,
        **fields,
    }
    try:
        VIDEO_DEBUG_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(row, ensure_ascii=False, sort_keys=True)
        with _VIDEO_DEBUG_LOG_LOCK:
            with VIDEO_DEBUG_LOG_PATH.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
    except OSError:
        return


def _log_subtitle_conversion_debug(
    app: Any | None,
    *,
    event: str,
    rel_path: str,
    subtitle_stream_index: int | None,
    codec_name: object,
    subtitle_path: Path | None = None,
    conversion_mode: str = "",
    start_time_seconds: float = 0.0,
    duration_seconds: float | None = None,
    raw_subtitle_text: str | None = None,
    converted_webvtt_text: str | None = None,
    reason: str = "",
) -> None:
    if app is None:
        return
    log_video_debug(
        app,
        event,
        rel_path=clean_rel_path(rel_path),
        subtitle_stream_index=(
            int(subtitle_stream_index)
            if subtitle_stream_index is not None
            else None
        ),
        codec_name=(None if codec_name is None else str(codec_name)),
        subtitle_path=(str(subtitle_path) if subtitle_path is not None else ""),
        conversion_mode=str(conversion_mode or ""),
        start_time_seconds=float(start_time_seconds),
        duration_seconds=(
            None
            if duration_seconds is None
            else float(duration_seconds)
        ),
        raw_subtitle_text=("" if raw_subtitle_text is None else str(raw_subtitle_text)),
        converted_webvtt_text=("" if converted_webvtt_text is None else str(converted_webvtt_text)),
        reason=str(reason or ""),
    )


def _stream_title(tags: dict[str, object]) -> str | None:
    title = tags.get("title")
    return title if isinstance(title, str) and title.strip() else None


def _stream_language(tags: dict[str, object]) -> str | None:
    language = tags.get("language")
    return language if isinstance(language, str) and language.strip() else None


def _stream_disposition(stream_data: dict[str, object]) -> dict[str, int]:
    disposition = stream_data.get("disposition")
    if not isinstance(disposition, dict):
        return {"default": 0, "forced": 0}
    return {
        "default": int(disposition.get("default") or 0),
        "forced": int(disposition.get("forced") or 0),
    }


def _base_stream(stream_data: dict[str, object]) -> dict[str, object]:
    tags = stream_data.get("tags")
    tag_map = tags if isinstance(tags, dict) else {}
    disposition = _stream_disposition(stream_data)
    return {
        "index": int(stream_data.get("index") or 0),
        "codec_name": stream_data.get("codec_name"),
        "codec_long_name": stream_data.get("codec_long_name"),
        "language": _stream_language(tag_map),
        "title": _stream_title(tag_map),
        "default": bool(disposition["default"]),
        "forced": bool(disposition["forced"]),
    }


def _video_stream(stream_data: dict[str, object]) -> dict[str, object]:
    result = _base_stream(stream_data)
    result.update({
        "width": stream_data.get("width"),
        "height": stream_data.get("height"),
        "pix_fmt": stream_data.get("pix_fmt"),
    })
    copy_compatible, copy_reason = video_stream_supports_h264_copy(result)
    result.update({
        "hls_video_copy_compatible": copy_compatible,
        "hls_video_copy_reason": copy_reason,
    })
    return result


def _audio_stream(stream_data: dict[str, object]) -> dict[str, object]:
    result = _base_stream(stream_data)
    result.update({
        "channels": stream_data.get("channels"),
        "channel_layout": stream_data.get("channel_layout"),
        "sample_rate": stream_data.get("sample_rate"),
    })
    copy_compatible, copy_reason = audio_stream_supports_aac_copy(result)
    result.update({
        "hls_audio_copy_compatible": copy_compatible,
        "hls_audio_copy_reason": copy_reason,
    })
    return result


_WEBVTT_INCOMPATIBLE_SUBTITLE_CODECS = frozenset({
    "dvd_subtitle",
    "dvb_subtitle",
    "hdmv_pgs_subtitle",
    "pgssub",
    "vobsub",
    "xsub",
})

_COPYABLE_TEXT_SUBTITLE_SUFFIXES = {
    "ass": ".ass",
    "ssa": ".ass",
    "subrip": ".srt",
    "srt": ".srt",
    "webvtt": ".vtt",
}

_H264_COPY_SAFE_PIXEL_FORMATS = frozenset({
    "nv12",
    "yuv420p",
    "yuvj420p",
})
_AAC_COPY_SAFE_EXTENSIONS = frozenset({
    ".m4v",
    ".mp4",
    ".mkv",
    ".mka",
})
_AAC_COPY_STEREO_ONLY_EXTENSIONS = frozenset({
    ".mkv",
    ".mka",
})
_ASS_SUBTITLE_CODECS = frozenset({
    "ass",
    "ssa",
})
_ASS_EVENT_TYPES = frozenset({
    "dialogue",
})
_ASS_DRAWING_OVERRIDE_PATTERN = re.compile(r"\\p\s*[1-9]\d*", re.IGNORECASE)
_ASS_DRAWING_MODE_OVERRIDE_RE = re.compile(r"\\p\s*(-?\d+)", re.IGNORECASE)
_ASS_OVERRIDE_BLOCK_RE = re.compile(r"\{[^}]*\}")
_ASS_DRAWING_TEXT_ONLY_RE = re.compile(r"^[mnlbspc\s0-9\.\-]+$", re.IGNORECASE)
_ASS_SIMPLE_STYLE_TAGS = ("b", "i", "u")
_ASS_SIMPLE_STYLE_OVERRIDE_RE = re.compile(r"\\([biur])(?:\s*([^\s\\{}]+))?", re.IGNORECASE)


def video_stream_supports_h264_copy(stream_data: dict[str, object]) -> tuple[bool, str]:
    codec_name = str(stream_data.get("codec_name") or "").strip().casefold()
    if codec_name != "h264":
        return False, "video_codec_not_h264"
    pix_fmt = str(stream_data.get("pix_fmt") or "").strip().casefold()
    if not pix_fmt:
        return False, "video_pix_fmt_unknown"
    if pix_fmt not in _H264_COPY_SAFE_PIXEL_FORMATS:
        return False, "video_pix_fmt_not_copy_safe"
    return True, "selected_h264_stream_copy_safe"


def audio_stream_supports_aac_copy(stream_data: dict[str, object]) -> tuple[bool, str]:
    codec_name = str(stream_data.get("codec_name") or "").strip().casefold()
    if codec_name != "aac":
        return False, "audio_codec_not_aac"
    return True, "selected_aac_stream_copy_safe"


def _subtitle_stream_supports_text_burnin(
    probe_payload: dict[str, object] | None,
    subtitle_stream_index: int | None,
) -> bool:
    """True when the selected subtitle stream is a text codec that the
    ``subtitles`` filter can rasterize (i.e. WebVTT-capable).

    Bitmap codecs (PGS/DVD/DVB) cannot be extracted to SRT, so forced burn-in
    falls through to the legacy bitmap overlay graph for those streams. When
    the probe payload does not identify the stream's codec, assume text so the
    forced path keeps its previous behavior.
    """
    if subtitle_stream_index is None:
        return False
    if not isinstance(probe_payload, dict):
        return True
    subtitle_streams = probe_payload.get("subtitle_streams")
    if not isinstance(subtitle_streams, list):
        return True
    for stream in subtitle_streams:
        if not isinstance(stream, dict):
            continue
        try:
            stream_index = int(stream.get("index"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if stream_index != int(subtitle_stream_index):
            continue
        codec_name = stream.get("codec_name")
        if not isinstance(codec_name, str) or not codec_name.strip():
            return True
        return subtitle_codec_supports_webvtt(codec_name)
    return True


def _srt_file_has_cues(path) -> bool:
    """True when the SRT file exists and is non-empty."""
    try:
        return path.exists() and path.stat().st_size > 0
    except OSError:
        return False


def _probe_video_height(probe_payload: dict[str, object] | None) -> int | None:
    """Best-effort video frame height from probe metadata."""
    if not isinstance(probe_payload, dict):
        return None
    video_streams = probe_payload.get("video_streams")
    if not isinstance(video_streams, list) or not video_streams:
        return None
    first = video_streams[0]
    if not isinstance(first, dict):
        return None
    try:
        height = int(first.get("height") or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return height or None


def compatibility_video_mode_for_probe(
    probe_payload: dict[str, object] | None,
    *,
    subtitle_stream_index: int | None,
    force_video_transcode: bool = False,
) -> tuple[str, str]:
    if force_video_transcode:
        return "video_transcode", "forced_video_transcode"
    if subtitle_stream_index is not None:
        return "video_transcode", "subtitle_burn_in_requires_filter"
    if not isinstance(probe_payload, dict):
        return "video_transcode", "probe_payload_missing"
    video_streams = probe_payload.get("video_streams")
    if not isinstance(video_streams, list) or not video_streams:
        return "video_transcode", "video_stream_missing"
    first_stream = video_streams[0]
    if not isinstance(first_stream, dict):
        return "video_transcode", "video_stream_missing"
    copy_compatible = bool(first_stream.get("hls_video_copy_compatible"))
    copy_reason = str(first_stream.get("hls_video_copy_reason") or "")
    if copy_compatible:
        return "video_copy", copy_reason or "selected_h264_stream_copy_safe"
    return "video_transcode", copy_reason or "video_copy_not_supported"


def compatibility_audio_mode_for_probe(
    probe_payload: dict[str, object] | None,
    *,
    rel_path: str = "",
    audio_stream_index: int | None,
    force_audio_transcode: bool = False,
) -> tuple[str, str]:
    if force_audio_transcode:
        return "audio_transcode", "forced_audio_transcode"
    if not isinstance(probe_payload, dict):
        return "audio_transcode", "probe_payload_missing"
    audio_streams = probe_payload.get("audio_streams")
    if not isinstance(audio_streams, list) or not audio_streams:
        return "audio_transcode", "audio_stream_missing"
    selected_index = audio_stream_index
    if selected_index is None:
        default_audio_stream_index = probe_payload.get("default_audio_stream_index")
        if default_audio_stream_index is not None:
            try:
                selected_index = int(default_audio_stream_index)
            except (TypeError, ValueError):
                selected_index = None
    selected_stream: dict[str, object] | None = None
    for stream in audio_streams:
        if not isinstance(stream, dict):
            continue
        if selected_index is None or int(stream.get("index") or -1) == selected_index:
            selected_stream = stream
            if selected_index is not None:
                break
    if not isinstance(selected_stream, dict):
        return "audio_transcode", "audio_stream_missing"
    copy_compatible = bool(selected_stream.get("hls_audio_copy_compatible"))
    copy_reason = str(selected_stream.get("hls_audio_copy_reason") or "")
    path_extension = Path(str(rel_path or "")).suffix.casefold()
    if copy_compatible and path_extension not in _AAC_COPY_SAFE_EXTENSIONS:
        return "audio_transcode", "audio_container_not_copy_safe"
    if copy_compatible and path_extension in _AAC_COPY_STEREO_ONLY_EXTENSIONS:
        raw_channels = selected_stream.get("channels")
        try:
            channels = int(raw_channels) if raw_channels is not None else None
        except (TypeError, ValueError):
            channels = None
        if channels is not None and channels > 2:
            return "audio_transcode", "audio_channels_require_downmix"
    if copy_compatible:
        return "audio_copy", copy_reason or "selected_aac_stream_copy_safe"
    return "audio_transcode", copy_reason or "audio_copy_not_supported"


def subtitle_codec_supports_webvtt(codec_name: object) -> bool:
    if not isinstance(codec_name, str) or not codec_name.strip():
        return True
    return codec_name.casefold() not in _WEBVTT_INCOMPATIBLE_SUBTITLE_CODECS


def _stream_index_value(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ass_split_fields(payload: str, field_count: int) -> list[str]:
    if field_count <= 1:
        return [payload]
    values = payload.split(",", field_count - 1)
    if len(values) < field_count:
        values.extend([""] * (field_count - len(values)))
    return [value.strip() for value in values[:field_count]]


def _ass_parse_section_fields(line: str) -> list[str]:
    _, _, raw_fields = line.partition(":")
    return [field.strip().casefold() for field in raw_fields.split(",") if field.strip()]


def _ass_parse_row(line: str, field_names: list[str]) -> dict[str, str] | None:
    _, _, raw_values = line.partition(":")
    if not field_names:
        return None
    values = _ass_split_fields(raw_values.lstrip(), len(field_names))
    if len(values) != len(field_names):
        return None
    return dict(zip(field_names, values))


def _ass_event_time_seconds(raw_value: str) -> float | None:
    parts = str(raw_value or "").strip().split(":")
    if len(parts) != 3:
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = float(parts[2])
    except (TypeError, ValueError):
        return None
    return (hours * 3600.0) + (minutes * 60.0) + seconds


def _ass_simple_style_state() -> dict[str, bool]:
    return {tag_name: False for tag_name in _ASS_SIMPLE_STYLE_TAGS}


def _ass_normalize_text_segment(text: str) -> str:
    normalized = str(text or "").replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    normalized = normalized.replace("\r", "")
    normalized_lines = [
        re.sub(r"[ \t]+", " ", line).strip()
        for line in normalized.split("\n")
    ]
    return "\n".join(line for line in normalized_lines if line)


def _append_ass_style_transitions(parts: list[str], current_state: dict[str, bool], next_state: dict[str, bool]) -> None:
    for tag_name in reversed(_ASS_SIMPLE_STYLE_TAGS):
        if current_state[tag_name] and not next_state[tag_name]:
            parts.append(f"</{tag_name}>")
    for tag_name in _ASS_SIMPLE_STYLE_TAGS:
        if next_state[tag_name] and not current_state[tag_name]:
            parts.append(f"<{tag_name}>")


def _parse_ass_override_block(content: str, current_state: dict[str, bool], drawing_mode: int) -> tuple[dict[str, bool], int]:
    next_state = dict(current_state)
    for match in _ASS_SIMPLE_STYLE_OVERRIDE_RE.finditer(content):
        tag_name = str(match.group(1) or "").lower()
        raw_value = str(match.group(2) or "").strip()
        if tag_name == "r":
            next_state = _ass_simple_style_state()
            continue
        if tag_name not in next_state:
            continue
        if not raw_value:
            next_state[tag_name] = True
            continue
        try:
            next_state[tag_name] = int(raw_value) != 0
        except ValueError:
            next_state[tag_name] = False
    for match in _ASS_DRAWING_MODE_OVERRIDE_RE.finditer(content):
        raw_value = str(match.group(1) or "").strip()
        try:
            drawing_mode = max(0, int(raw_value))
        except ValueError:
            continue
    return next_state, drawing_mode


def _clean_ass_dialogue_text(raw_text: str) -> str:
    text = str(raw_text or "")
    parts: list[str] = []
    current_state = _ass_simple_style_state()
    drawing_mode = 0
    cursor = 0
    for match in _ASS_OVERRIDE_BLOCK_RE.finditer(text):
        if match.start() > cursor and drawing_mode <= 0:
            segment = _ass_normalize_text_segment(text[cursor:match.start()])
            if segment:
                parts.append(segment)
        override_content = match.group(0)[1:-1]
        next_state, drawing_mode = _parse_ass_override_block(override_content, current_state, drawing_mode)
        _append_ass_style_transitions(parts, current_state, next_state)
        current_state = next_state
        cursor = match.end()
    if cursor < len(text) and drawing_mode <= 0:
        segment = _ass_normalize_text_segment(text[cursor:])
        if segment:
            parts.append(segment)
    _append_ass_style_transitions(parts, current_state, _ass_simple_style_state())
    cleaned = "".join(parts).strip()
    cleaned_lines = [line for line in cleaned.split("\n") if line.strip()]
    return "\n".join(cleaned_lines).strip()


def _ass_text_is_drawing_only(raw_text: str, cleaned_text: str) -> bool:
    if not _ASS_DRAWING_OVERRIDE_PATTERN.search(str(raw_text or "")):
        return False
    candidate = " ".join(str(cleaned_text or "").split()).strip()
    if not candidate:
        return True
    return bool(_ASS_DRAWING_TEXT_ONLY_RE.fullmatch(candidate))


def convert_ass_text_to_webvtt(ass_text: str) -> bytes:
    text = str(ass_text or "").lstrip("\ufeff")
    if not text.strip():
        return b"WEBVTT\n\n"

    section_name = ""
    event_fields: list[str] = []
    cues: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section_name = line.casefold()
            continue
        if section_name != "[events]":
            continue
        lower_line = line.casefold()
        if lower_line.startswith("format:"):
            event_fields = _ass_parse_section_fields(line)
            continue

        event_type, separator, _ = line.partition(":")
        if not separator or event_type.strip().casefold() not in _ASS_EVENT_TYPES:
            continue
        event_row = _ass_parse_row(line, event_fields)
        if event_row is None:
            continue

        start_seconds = _ass_event_time_seconds(str(event_row.get("start") or ""))
        end_seconds = _ass_event_time_seconds(str(event_row.get("end") or ""))
        if start_seconds is None or end_seconds is None or end_seconds <= start_seconds:
            continue

        raw_body = str(event_row.get("text") or "")
        cleaned_body = _clean_ass_dialogue_text(raw_body)
        if not cleaned_body:
            continue
        if _ass_text_is_drawing_only(raw_body, cleaned_body):
            continue

        cues.append(
            f"{_format_vtt_timestamp(start_seconds)} --> {_format_vtt_timestamp(end_seconds)}\n{cleaned_body}"
        )

    if not cues:
        return b"WEBVTT\n\n"
    return ("WEBVTT\n\n" + "\n\n".join(cues) + "\n").encode("utf-8")


def _subtitle_stream(stream_data: dict[str, object]) -> dict[str, object]:
    result = _base_stream(stream_data)
    result.update({
        "codec_tag_string": stream_data.get("codec_tag_string"),
        "webvtt_compatible": subtitle_codec_supports_webvtt(stream_data.get("codec_name")),
    })
    return result


def _recommended_audio_index(audio_streams: list[dict[str, object]]) -> int | None:
    for stream in audio_streams:
        if stream.get("default"):
            return int(stream["index"])
    if audio_streams:
        return int(audio_streams[0]["index"])
    return None


def _recommended_subtitle_index(subtitle_streams: list[dict[str, object]]) -> int | None:
    for stream in subtitle_streams:
        if stream.get("default") and stream.get("webvtt_compatible", True):
            return int(stream["index"])
    return None


def _duration_seconds(format_data: dict[str, object]) -> float | None:
    raw = format_data.get("duration")
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _format_ffmpeg_seconds(seconds: float) -> str:
    return f"{max(0.0, seconds):.3f}".rstrip("0").rstrip(".")


def _parse_non_negative_seconds(raw: object, *, label: str, required: bool = False) -> float:
    text = str(raw or "").strip()
    if not text:
        if required:
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"{label} are required.")
        return 0.0
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise BrowserError(HTTPStatus.BAD_REQUEST, f"{label} must be a number of seconds.") from exc
    if not math.isfinite(value):
        raise BrowserError(HTTPStatus.BAD_REQUEST, f"{label} must be finite.")
    if value < 0:
        raise BrowserError(HTTPStatus.BAD_REQUEST, f"{label} must not be negative.")
    return value


def _parse_non_negative_int(raw: object, *, label: str) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        value = int(text)
    except (TypeError, ValueError) as exc:
        raise BrowserError(HTTPStatus.BAD_REQUEST, f"{label} must be an integer.") from exc
    if value < 0:
        raise BrowserError(HTTPStatus.BAD_REQUEST, f"{label} must not be negative.")
    return value


def parse_video_start_seconds(raw: str) -> float:
    return _parse_non_negative_seconds(raw, label="Start time")


def parse_playback_sync_token(raw: object) -> int | None:
    return _parse_non_negative_int(raw, label="Playback sync token")


def parse_video_transition_token(raw: object) -> int | None:
    return _parse_non_negative_int(raw, label="Video transition token")


def parse_video_playback_seconds(raw: object) -> float:
    return _parse_non_negative_seconds(raw, label="Playback seconds", required=True)


def parse_optional_video_playback_seconds(raw: object) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    return parse_video_playback_seconds(text)


def parse_video_playback_state(raw: object) -> str:
    normalized = str(raw or "").strip().casefold()
    if not normalized:
        return "unknown"
    if normalized in {"playing", "paused", "unknown"}:
        return normalized
    raise BrowserError(HTTPStatus.BAD_REQUEST, "Playback state must be one of: playing, paused, unknown.")


def _require_finite_non_negative_seconds(value: float, field_name: str) -> float:
    try:
        normalized = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be numeric.") from exc
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be finite.")
    if normalized < 0:
        raise ValueError(f"{field_name} must not be negative.")
    return normalized


def subtitle_window_end_seconds(window_start_seconds: float, window_duration_seconds: float) -> float:
    start = _require_finite_non_negative_seconds(window_start_seconds, "window_start_seconds")
    duration = _require_finite_non_negative_seconds(window_duration_seconds, "window_duration_seconds")
    return start + duration


def clamp_subtitle_window(
    window_start_seconds: float,
    window_duration_seconds: float,
    *,
    media_duration_seconds: float | None = None,
) -> dict[str, float]:
    start = _require_finite_non_negative_seconds(window_start_seconds, "window_start_seconds")
    duration = _require_finite_non_negative_seconds(window_duration_seconds, "window_duration_seconds")
    end = start + duration
    if media_duration_seconds is None:
        return {
            "window_start_seconds": start,
            "window_duration_seconds": duration,
            "window_end_seconds": end,
        }
    media_duration = _require_finite_non_negative_seconds(media_duration_seconds, "media_duration_seconds")
    if start > media_duration:
        start = media_duration
    end = min(end, media_duration)
    return {
        "window_start_seconds": start,
        "window_duration_seconds": max(0.0, end - start),
        "window_end_seconds": end,
    }


def expand_subtitle_window_for_extraction(
    window_start_seconds: float,
    window_duration_seconds: float,
    *,
    overlap_seconds: float = SUBTITLE_WINDOW_OVERLAP_SECONDS,
    media_duration_seconds: float | None = None,
) -> dict[str, float]:
    requested = clamp_subtitle_window(
        window_start_seconds,
        window_duration_seconds,
        media_duration_seconds=media_duration_seconds,
    )
    overlap = _require_finite_non_negative_seconds(overlap_seconds, "overlap_seconds")
    expanded_start = max(0.0, requested["window_start_seconds"] - overlap)
    expanded_end = requested["window_end_seconds"] + overlap
    if media_duration_seconds is not None:
        expanded_end = min(expanded_end, _require_finite_non_negative_seconds(media_duration_seconds, "media_duration_seconds"))
    return {
        "window_start_seconds": expanded_start,
        "window_duration_seconds": max(0.0, expanded_end - expanded_start),
        "window_end_seconds": expanded_end,
    }


def build_subtitle_window_request(
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None,
    window_start_seconds: float,
    window_duration_seconds: float,
    window_status: str,
    playback_sync_token: int | None = None,
    media_duration_seconds: float | None = None,
) -> dict[str, object]:
    window = clamp_subtitle_window(
        window_start_seconds,
        window_duration_seconds,
        media_duration_seconds=media_duration_seconds,
    )
    return {
        "path": clean_rel_path(rel_path),
        "track": int(subtitle_stream_index),
        "file_size": None if file_size is None else int(file_size),
        "window_start_seconds": window["window_start_seconds"],
        "window_duration_seconds": window["window_duration_seconds"],
        "window_end_seconds": window["window_end_seconds"],
        "window_status": str(window_status or "requested"),
        **({"playback_sync_token": int(playback_sync_token)} if playback_sync_token is not None else {}),
    }


def build_startup_subtitle_window_request(
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None,
    playback_sync_token: int | None = None,
    media_duration_seconds: float | None = None,
) -> dict[str, object]:
    return build_subtitle_window_request(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        window_start_seconds=0.0,
        window_duration_seconds=SUBTITLE_WINDOW_DURATION_SECONDS,
        window_status="startup",
        playback_sync_token=playback_sync_token,
        media_duration_seconds=media_duration_seconds,
    )


def build_seek_subtitle_window_request(
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None,
    seek_target_seconds: float,
    playback_sync_token: int | None = None,
    media_duration_seconds: float | None = None,
) -> dict[str, object]:
    seek_target = _require_finite_non_negative_seconds(seek_target_seconds, "seek_target_seconds")
    return build_subtitle_window_request(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        window_start_seconds=max(0.0, seek_target - SUBTITLE_WINDOW_SEEK_LEAD_SECONDS),
        window_duration_seconds=SUBTITLE_WINDOW_DURATION_SECONDS,
        window_status="seek",
        playback_sync_token=playback_sync_token,
        media_duration_seconds=media_duration_seconds,
    )


def build_subtitle_window_response(
    *,
    track: int,
    window_start_seconds: float,
    window_duration_seconds: float,
    vtt: str,
    coverage_complete: bool,
    loaded_ranges: list[dict[str, float]] | None = None,
    status: str = "ok",
    window_status: str = "ready",
    media_duration_seconds: float | None = None,
) -> dict[str, object]:
    window = clamp_subtitle_window(
        window_start_seconds,
        window_duration_seconds,
        media_duration_seconds=media_duration_seconds,
    )
    normalized_ranges: list[dict[str, float]] = []
    for item in loaded_ranges or []:
        if not isinstance(item, dict):
            continue
        start = item.get("start_seconds")
        end = item.get("end_seconds")
        if start is None or end is None:
            continue
        clamped = clamp_subtitle_window(
            float(start),
            max(0.0, float(end) - float(start)),
            media_duration_seconds=media_duration_seconds,
        )
        normalized_ranges.append({
            "start_seconds": clamped["window_start_seconds"],
            "end_seconds": clamped["window_end_seconds"],
        })
    return {
        "status": str(status or "ok"),
        "track": int(track),
        "window_status": str(window_status or "ready"),
        "window_start_seconds": window["window_start_seconds"],
        "window_end_seconds": window["window_end_seconds"],
        "coverage_complete": bool(coverage_complete),
        "loaded_ranges": normalized_ranges,
        "gap_action": SUBTITLE_WINDOW_GAP_ACTION,
        "vtt": str(vtt or ""),
    }


def _subtitle_window_payload(
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None,
    language: str,
    window_request: Mapping[str, object],
    media_duration_seconds: float | None,
    coverage_ranges: object,
    vtt_text: str,
    cache_hit: bool,
) -> dict[str, object]:
    normalized_coverage_ranges = coverage_ranges if isinstance(coverage_ranges, list) else []
    response_payload = build_subtitle_window_response(
        track=subtitle_stream_index,
        window_start_seconds=float(window_request["window_start_seconds"]),
        window_duration_seconds=float(window_request["window_duration_seconds"]),
        coverage_complete=subtitle_window_is_covered(
            normalized_coverage_ranges,
            window_start_seconds=float(window_request["window_start_seconds"]),
            window_end_seconds=float(window_request["window_end_seconds"]),
        ),
        loaded_ranges=normalized_coverage_ranges,
        vtt=vtt_text,
        window_status="ready",
        media_duration_seconds=media_duration_seconds,
    )
    if language:
        response_payload["language"] = language
    response_payload["cache_hit"] = bool(cache_hit)
    response_payload["path"] = clean_rel_path(rel_path)
    response_payload["file_size"] = None if file_size is None else int(file_size)
    return response_payload


def _log_subtitle_window_request(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    requested_window_status: str,
    window_request: Mapping[str, object],
    cache_hit: bool,
    inflight_waited: bool,
    request_started_at: float,
    response_payload: Mapping[str, object],
    background_backfill_scheduled: bool,
) -> None:
    loaded_ranges = response_payload.get("loaded_ranges")
    log_video_debug(
        app,
        "subtitle_window_request",
        rel_path=clean_rel_path(rel_path),
        subtitle_stream_index=int(subtitle_stream_index),
        window_status=str(requested_window_status or ""),
        request_window_start_seconds=float(window_request["window_start_seconds"]),
        request_window_end_seconds=float(window_request["window_end_seconds"]),
        cache_hit=bool(cache_hit),
        inflight_waited=bool(inflight_waited),
        extraction_duration_ms=round((time.perf_counter() - request_started_at) * 1000, 3),
        loaded_range_count=len(loaded_ranges) if isinstance(loaded_ranges, list) else 0,
        coverage_complete=bool(response_payload.get("coverage_complete")),
        background_backfill_scheduled=bool(background_backfill_scheduled),
    )


def build_ffprobe_command(
    ffprobe_exe: Path,
    input_url: str,
    *,
    probe_size_bytes: int = DEFAULT_PROBE_PROBE_SIZE_BYTES,
    analyze_duration_us: int = DEFAULT_PROBE_ANALYZE_DURATION_US,
) -> list[str]:
    return [
        str(ffprobe_exe),
        "-v",
        "error",
        *_local_protocol_args(input_url),
        "-probesize",
        str(max(32, int(probe_size_bytes))),
        "-analyzeduration",
        str(max(0, int(analyze_duration_us))),
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        input_url,
    ]


_VTT_TIMING_LINE_RE = re.compile(
    r"(?P<start>\d{1,2}:\d{2}(?::\d{2})?\.\d{1,3})"
    r"\s*-->\s*"
    r"(?P<end>\d{1,2}:\d{2}(?::\d{2})?\.\d{1,3})"
    r"(?P<suffix>[^\n]*)",
)


def _parse_vtt_timestamp(raw: str) -> float:
    text = raw.strip()
    if not text:
        raise ValueError("empty VTT timestamp")
    chunks = text.split(":")
    if len(chunks) == 3:
        hours = int(chunks[0])
        minutes = int(chunks[1])
        seconds = float(chunks[2])
        return hours * 3600 + minutes * 60 + seconds
    if len(chunks) == 2:
        minutes = int(chunks[0])
        seconds = float(chunks[1])
        return minutes * 60 + seconds
    return float(text)


def _format_vtt_timestamp(seconds: float) -> str:
    clamped = max(0.0, seconds)
    whole = int(clamped)
    millis = int(round((clamped - whole) * 1000))
    if millis == 1000:
        whole += 1
        millis = 0
    hours = whole // 3600
    minutes = (whole % 3600) // 60
    remainder = whole % 60
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{remainder:02d}.{millis:03d}"
    return f"{minutes:02d}:{remainder:02d}.{millis:03d}"


def _webvtt_cue_start_times(body: str) -> list[float]:
    starts: list[float] = []
    for match in _VTT_TIMING_LINE_RE.finditer(body):
        try:
            starts.append(_parse_vtt_timestamp(match.group("start")))
        except ValueError:
            continue
    return starts


def _webvtt_needs_rebase(cue_starts: list[float], start_time_seconds: float) -> bool:
    if start_time_seconds <= 0 or not cue_starts:
        return False
    min_start = min(cue_starts)
    if min_start < 1.0:
        return False
    return min_start >= max(2.0, start_time_seconds - 5.0)


def _shift_vtt_timing_match(match: re.Match[str], shift_seconds: float) -> str | None:
    start = _parse_vtt_timestamp(match.group("start"))
    end = _parse_vtt_timestamp(match.group("end"))
    shifted_start = start - shift_seconds
    shifted_end = end - shift_seconds
    if shifted_end <= 0:
        return None
    if shifted_start < 0:
        shifted_start = 0.0
    suffix = match.group("suffix") or ""
    return (
        f"{_format_vtt_timestamp(shifted_start)} --> {_format_vtt_timestamp(shifted_end)}"
        f"{suffix}"
    )


def _webvtt_interval_overlaps_window(
    cue_start_seconds: float,
    cue_end_seconds: float,
    window_start_seconds: float,
    window_end_seconds: float,
) -> bool:
    return cue_end_seconds > window_start_seconds and cue_start_seconds < window_end_seconds


def slice_webvtt_text_to_window(
    body: str,
    *,
    window_start_seconds: float,
    window_end_seconds: float,
) -> str:
    start = _require_finite_non_negative_seconds(window_start_seconds, "window_start_seconds")
    end = _require_finite_non_negative_seconds(window_end_seconds, "window_end_seconds")
    if end < start:
        raise ValueError("window_end_seconds must be greater than or equal to window_start_seconds.")
    normalized = str(body or "").replace("\r\n", "\n")
    blocks = re.split(r"\n\n+", normalized.strip())
    out_blocks: list[str] = []
    for block in blocks:
        trimmed = block.strip()
        if not trimmed:
            continue
        if trimmed.startswith("WEBVTT"):
            out_blocks.append(trimmed)
            continue
        lines = trimmed.split("\n")
        timing_idx = 0
        if len(lines) > 1 and "-->" not in lines[0] and "-->" in lines[1]:
            timing_idx = 1
        timing_match = _VTT_TIMING_LINE_RE.match(lines[timing_idx].strip())
        if timing_match is None:
            if lines[0].startswith(("STYLE", "REGION")):
                out_blocks.append(trimmed)
            continue
        cue_start = _parse_vtt_timestamp(timing_match.group("start"))
        cue_end = _parse_vtt_timestamp(timing_match.group("end"))
        if not _webvtt_interval_overlaps_window(cue_start, cue_end, start, end):
            continue
        out_blocks.append(trimmed)
    if not out_blocks:
        return "WEBVTT\n\n"
    return "\n\n".join(out_blocks) + "\n"


def build_subtitle_cache_key(
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None = None,
    window_start_seconds: float | None = None,
    window_duration_seconds: float | None = None,
    cache_version: str = SUBTITLE_CACHE_VERSION,
    backend_scope: str | None = None,
    content_id: str | None = None,
) -> str:
    effective_cid = _extract_content_id(backend_scope, content_id)
    if effective_cid:
        shared_payload: dict[str, Any] = {
            "cache_version": str(cache_version),
            "content_id": effective_cid,
            "subtitle_stream_index": int(subtitle_stream_index),
            "window_duration_seconds": (
                None
                if window_duration_seconds is None
                else _require_finite_non_negative_seconds(window_duration_seconds, "window_duration_seconds")
            ),
            "window_start_seconds": (
                None
                if window_start_seconds is None
                else _require_finite_non_negative_seconds(window_start_seconds, "window_start_seconds")
            ),
        }
        encoded = json.dumps(shared_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
    payload: dict[str, Any] = {
        "cache_version": str(cache_version),
        "file_size": None if file_size is None else int(file_size),
        "rel_path": clean_rel_path(rel_path),
        "subtitle_stream_index": int(subtitle_stream_index),
        "window_duration_seconds": (
            None
            if window_duration_seconds is None
            else _require_finite_non_negative_seconds(window_duration_seconds, "window_duration_seconds")
        ),
        "window_start_seconds": (
            None
            if window_start_seconds is None
            else _require_finite_non_negative_seconds(window_start_seconds, "window_start_seconds")
        ),
    }
    if backend_scope:
        payload["backend_scope"] = str(backend_scope)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_subtitle_window_manifest_key(
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None = None,
    cache_version: str = SUBTITLE_WINDOW_MANIFEST_VERSION,
    backend_scope: str | None = None,
) -> str:
    return build_subtitle_cache_key(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        cache_version=cache_version,
        backend_scope=backend_scope,
    )


def subtitle_cache_path(
    cache_key: str,
    *,
    cache_dir: Path | None = None,
) -> Path:
    cache_root = SUBTITLE_CACHE_DIR if cache_dir is None else cache_dir
    return cache_root / "files" / f"{cache_key}.vtt"


def _subtitle_cache_store(app: Any, *, cache_dir: Path | None = None) -> DiskCacheStore:
    cache_root = (_active_temp_dir() / "subtitle_cache") if cache_dir is None else cache_dir
    return get_cached_disk_store(
        cache_root,
        ttl_seconds=_subtitle_cache_ttl_seconds(app),
        max_bytes=_subtitle_cache_max_bytes(app),
    )


def _read_subtitle_cache(app: Any, cache_key: str, *, cache_dir: Path | None = None) -> bytes | None:
    return _subtitle_cache_store(app, cache_dir=cache_dir).read_bytes(cache_key, suffix=".vtt")


def _write_subtitle_cache(app: Any, cache_key: str, body: bytes, *, cache_dir: Path | None = None) -> None:
    _subtitle_cache_store(app, cache_dir=cache_dir).write_bytes(cache_key, body, suffix=".vtt")


def _read_subtitle_cache_json(app: Any, cache_key: str, *, cache_dir: Path | None = None) -> Any | None:
    return _subtitle_cache_store(app, cache_dir=cache_dir).read_json(cache_key, suffix=".json")


def _write_subtitle_cache_json(app: Any, cache_key: str, payload: Any, *, cache_dir: Path | None = None) -> None:
    _subtitle_cache_store(app, cache_dir=cache_dir).write_json(cache_key, payload, suffix=".json")


def merge_subtitle_coverage_ranges(
    ranges: list[dict[str, float]] | None,
    *,
    overlap_seconds: float = SUBTITLE_WINDOW_OVERLAP_SECONDS,
) -> list[dict[str, float]]:
    normalized_overlap = _require_finite_non_negative_seconds(overlap_seconds, "overlap_seconds")
    normalized: list[tuple[float, float]] = []
    for item in ranges or []:
        if not isinstance(item, dict):
            continue
        start = item.get("start_seconds")
        end = item.get("end_seconds")
        if start is None or end is None:
            continue
        start_value = _require_finite_non_negative_seconds(float(start), "start_seconds")
        end_value = _require_finite_non_negative_seconds(float(end), "end_seconds")
        if end_value < start_value:
            continue
        normalized.append((start_value, end_value))
    if not normalized:
        return []
    normalized.sort(key=lambda item: (item[0], item[1]))
    merged: list[dict[str, float]] = []
    current_start, current_end = normalized[0]
    for start_value, end_value in normalized[1:]:
        if start_value <= current_end + normalized_overlap:
            current_end = max(current_end, end_value)
            continue
        merged.append({
            "start_seconds": current_start,
            "end_seconds": current_end,
        })
        current_start, current_end = start_value, end_value
    merged.append({
        "start_seconds": current_start,
        "end_seconds": current_end,
    })
    return merged


def subtitle_window_is_covered(
    coverage_ranges: list[dict[str, float]] | None,
    *,
    window_start_seconds: float,
    window_end_seconds: float,
    overlap_seconds: float = SUBTITLE_WINDOW_OVERLAP_SECONDS,
) -> bool:
    start = _require_finite_non_negative_seconds(window_start_seconds, "window_start_seconds")
    end = _require_finite_non_negative_seconds(window_end_seconds, "window_end_seconds")
    if end < start:
        return False
    for item in merge_subtitle_coverage_ranges(coverage_ranges, overlap_seconds=overlap_seconds):
        range_start = float(item["start_seconds"])
        range_end = float(item["end_seconds"])
        if start >= range_start and end <= range_end + overlap_seconds:
            return True
    return False


def _normalize_subtitle_window_manifest(
    payload: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None,
) -> dict[str, object]:
    windows_raw = payload.get("windows") if isinstance(payload, dict) else None
    windows: list[dict[str, object]] = []
    for item in windows_raw if isinstance(windows_raw, list) else []:
        if not isinstance(item, dict):
            continue
        cache_key = item.get("cache_key")
        start = item.get("start_seconds")
        end = item.get("end_seconds")
        if not isinstance(cache_key, str) or start is None or end is None:
            continue
        start_value = _require_finite_non_negative_seconds(float(start), "start_seconds")
        end_value = _require_finite_non_negative_seconds(float(end), "end_seconds")
        if end_value < start_value:
            continue
        windows.append({
            "cache_key": cache_key,
            "start_seconds": start_value,
            "end_seconds": end_value,
        })
    merged_ranges = merge_subtitle_coverage_ranges([
        {
            "start_seconds": float(item["start_seconds"]),
            "end_seconds": float(item["end_seconds"]),
        }
        for item in windows
    ])
    return {
        "cache_version": SUBTITLE_WINDOW_MANIFEST_VERSION,
        "file_size": None if file_size is None else int(file_size),
        "path": clean_rel_path(rel_path),
        "track": int(subtitle_stream_index),
        "coverage_ranges": merged_ranges,
        "windows": windows,
    }


def read_subtitle_window_manifest(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None = None,
    cache_dir: Path | None = None,
    backend_scope: str | None = None,
) -> dict[str, object]:
    manifest_key = build_subtitle_window_manifest_key(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        backend_scope=backend_scope,
    )
    cached_payload = _read_subtitle_cache_json(app, manifest_key, cache_dir=cache_dir)
    return _normalize_subtitle_window_manifest(
        cached_payload,
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
    )


def write_subtitle_window_manifest(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None = None,
    windows: list[dict[str, object]] | None = None,
    cache_dir: Path | None = None,
    backend_scope: str | None = None,
) -> dict[str, object]:
    manifest = _normalize_subtitle_window_manifest(
        {"windows": windows or []},
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
    )
    manifest_key = build_subtitle_window_manifest_key(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        backend_scope=backend_scope,
    )
    _write_subtitle_cache_json(app, manifest_key, manifest, cache_dir=cache_dir)
    return manifest


def store_subtitle_window_cache_entry(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None,
    window_start_seconds: float,
    window_duration_seconds: float,
    body: bytes,
    cache_dir: Path | None = None,
    backend_scope: str | None = None,
) -> tuple[str, dict[str, object]]:
    window = clamp_subtitle_window(window_start_seconds, window_duration_seconds)
    cache_key = build_subtitle_cache_key(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        window_start_seconds=window["window_start_seconds"],
        window_duration_seconds=window["window_duration_seconds"],
        cache_version=SUBTITLE_WINDOW_CACHE_VERSION,
        backend_scope=backend_scope,
    )
    _write_subtitle_cache(app, cache_key, body, cache_dir=cache_dir)
    manifest = read_subtitle_window_manifest(
        app,
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        cache_dir=cache_dir,
        backend_scope=backend_scope,
    )
    windows = [
        item for item in manifest.get("windows", [])
        if isinstance(item, dict) and item.get("cache_key") != cache_key
    ]
    windows.append({
        "cache_key": cache_key,
        "start_seconds": window["window_start_seconds"],
        "end_seconds": window["window_end_seconds"],
    })
    updated_manifest = write_subtitle_window_manifest(
        app,
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        windows=windows,
        cache_dir=cache_dir,
        backend_scope=backend_scope,
    )
    return cache_key, updated_manifest


def rebase_webvtt_text(body: str, start_time_seconds: float) -> str:
    if start_time_seconds <= 0:
        return body
    cue_starts = _webvtt_cue_start_times(body)
    if not _webvtt_needs_rebase(cue_starts, start_time_seconds):
        return body

    blocks = re.split(r"\n\n+", body.strip())
    out_blocks: list[str] = []
    for block in blocks:
        trimmed = block.strip()
        if not trimmed:
            continue
        if trimmed.startswith("WEBVTT"):
            out_blocks.append(trimmed)
            continue
        lines = trimmed.split("\n")
        timing_idx = 0
        if len(lines) > 1 and "-->" not in lines[0] and "-->" in lines[1]:
            timing_idx = 1
        timing_match = _VTT_TIMING_LINE_RE.match(lines[timing_idx].strip())
        if timing_match is None:
            out_blocks.append(trimmed)
            continue
        shifted_timing = _shift_vtt_timing_match(timing_match, start_time_seconds)
        if shifted_timing is None:
            continue
        lines[timing_idx] = shifted_timing
        out_blocks.append("\n".join(lines))
    if not out_blocks:
        return "WEBVTT\n\n"
    return "\n\n".join(out_blocks) + "\n"


def offset_webvtt_text(body: str, offset_seconds: float) -> str:
    if offset_seconds == 0:
        return body
    normalized = str(body or "").replace("\r\n", "\n")
    blocks = re.split(r"\n\n+", normalized.strip())
    out_blocks: list[str] = []
    for block in blocks:
        trimmed = block.strip()
        if not trimmed:
            continue
        if trimmed.startswith("WEBVTT"):
            out_blocks.append(trimmed)
            continue
        lines = trimmed.split("\n")
        timing_idx = 0
        if len(lines) > 1 and "-->" not in lines[0] and "-->" in lines[1]:
            timing_idx = 1
        timing_match = _VTT_TIMING_LINE_RE.match(lines[timing_idx].strip())
        if timing_match is None:
            out_blocks.append(trimmed)
            continue
        shifted_timing = _shift_vtt_timing_match(timing_match, -offset_seconds)
        if shifted_timing is None:
            continue
        lines[timing_idx] = shifted_timing
        out_blocks.append("\n".join(lines))
    if not out_blocks:
        return "WEBVTT\n\n"
    return "\n\n".join(out_blocks) + "\n"


def extracted_webvtt_needs_absolute_offset(
    body: str,
    *,
    start_time_seconds: float,
    window_duration_seconds: float | None = None,
) -> bool:
    if start_time_seconds <= 0:
        return False
    cue_starts = _webvtt_cue_start_times(body)
    if not cue_starts:
        return False
    min_start = min(cue_starts)
    max_start = max(cue_starts)
    if min_start >= max(2.0, start_time_seconds - 5.0):
        return False
    if window_duration_seconds is None:
        return min_start < 5.0
    window_duration = _require_finite_non_negative_seconds(window_duration_seconds, "window_duration_seconds")
    return min_start < 5.0 and max_start <= window_duration + 5.0


def _append_ffmpeg_time_bounds(
    command: list[str],
    *,
    start_time_seconds: float = 0.0,
    duration_seconds: float | None = None,
) -> None:
    if start_time_seconds > 0:
        command.extend(["-ss", _format_ffmpeg_seconds(start_time_seconds)])
    if duration_seconds is not None and duration_seconds > 0:
        command.extend(["-t", _format_ffmpeg_seconds(duration_seconds)])


def build_ffmpeg_webvtt_command(
    ffmpeg_exe: Path,
    input_url: str,
    subtitle_stream_index: int,
    *,
    start_time_seconds: float = 0.0,
    duration_seconds: float | None = None,
) -> list[str]:
    command = [
        str(ffmpeg_exe),
        "-v",
        "error",
        *_local_protocol_args(input_url),
    ]
    _append_ffmpeg_time_bounds(
        command,
        start_time_seconds=start_time_seconds,
        duration_seconds=duration_seconds,
    )
    command.extend([
        "-i",
        input_url,
        "-map",
        f"0:{subtitle_stream_index}",
        "-f",
        "webvtt",
        "-",
    ])
    return command


def parse_subtitle_window_duration_seconds(raw: str) -> float:
    text = str(raw or "").strip()
    if not text:
        return SUBTITLE_WINDOW_DURATION_SECONDS
    try:
        value = float(text)
    except ValueError as exc:
        raise BrowserError(HTTPStatus.BAD_REQUEST, "Subtitle window duration must be a number of seconds.") from exc
    if not math.isfinite(value):
        raise BrowserError(HTTPStatus.BAD_REQUEST, "Subtitle window duration must be finite.")
    if value <= 0:
        raise BrowserError(HTTPStatus.BAD_REQUEST, "Subtitle window duration must be greater than zero.")
    return value


def subtitle_codec_copy_suffix(codec_name: object) -> str | None:
    if not isinstance(codec_name, str):
        return None
    return _COPYABLE_TEXT_SUBTITLE_SUFFIXES.get(codec_name.casefold())


def build_ffmpeg_subtitle_copy_command(
    ffmpeg_exe: Path,
    input_url: str,
    subtitle_stream_index: int,
    output_path: Path,
    *,
    start_time_seconds: float = 0.0,
    duration_seconds: float | None = None,
) -> list[str]:
    command = [
        str(ffmpeg_exe),
        "-v",
        "error",
        *_local_protocol_args(input_url),
    ]
    _append_ffmpeg_time_bounds(
        command,
        start_time_seconds=start_time_seconds,
        duration_seconds=duration_seconds,
    )
    command.extend([
        "-i",
        input_url,
        "-map",
        f"0:{subtitle_stream_index}",
        "-vn",
        "-an",
        "-dn",
        "-c:s",
        "copy",
        str(output_path),
    ])
    return command


def build_ffmpeg_batch_subtitle_copy_command(
    ffmpeg_exe: Path,
    input_url: str,
    subtitle_stream_indices: list[int],
    output_paths: list[Path],
) -> list[str]:
    if len(subtitle_stream_indices) != len(output_paths):
        raise ValueError("subtitle stream indices and output paths must match.")
    command = [
        str(ffmpeg_exe),
        "-v",
        "error",
        *_local_protocol_args(input_url),
        "-i",
        input_url,
    ]
    for subtitle_stream_index, output_path in zip(subtitle_stream_indices, output_paths):
        command.extend([
            "-map",
            f"0:{subtitle_stream_index}",
            "-vn",
            "-an",
            "-dn",
            "-c:s",
            "copy",
            str(output_path),
        ])
    return command


def build_ffmpeg_batch_webvtt_command(
    ffmpeg_exe: Path,
    input_url: str,
    subtitle_stream_indices: list[int],
    output_paths: list[Path],
) -> list[str]:
    if len(subtitle_stream_indices) != len(output_paths):
        raise ValueError("subtitle stream indices and output paths must match.")
    command = [
        str(ffmpeg_exe),
        "-v",
        "error",
        *_local_protocol_args(input_url),
        "-i",
        input_url,
    ]
    for subtitle_stream_index, output_path in zip(subtitle_stream_indices, output_paths):
        command.extend([
            "-map",
            f"0:{subtitle_stream_index}",
            "-f",
            "webvtt",
            str(output_path),
        ])
    return command


def compute_virtual_vod_segment_durations(
    duration_seconds: float,
    segment_duration: float = HLS_SEGMENT_DURATION_SECONDS,
) -> list[float]:
    total = max(0.0, float(duration_seconds or 0.0))
    seg_dur = max(0.5, float(segment_duration or HLS_SEGMENT_DURATION_SECONDS))
    if total <= 0.0:
        return []
    full_count = int(total // seg_dur)
    remainder = round(total - (full_count * seg_dur), 6)
    durations: list[float] = [seg_dur] * full_count
    if remainder >= 0.25 or not durations:
        durations.append(round(remainder if remainder > 0.0 else total, 6))
    elif remainder > 0.0:
        durations[-1] = round(durations[-1] + remainder, 6)
    return durations


def build_virtual_vod_playlist(
    session_id: str,
    duration_seconds: float,
    *,
    segment_duration: float = HLS_SEGMENT_DURATION_SECONDS,
) -> bytes:
    durations = compute_virtual_vod_segment_durations(duration_seconds, segment_duration)
    if not durations:
        durations = [max(0.5, float(segment_duration or HLS_SEGMENT_DURATION_SECONDS))]
    target_duration = max(1, int(math.ceil(max(durations))))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target_duration}",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-INDEPENDENT-SEGMENTS",
    ]
    for index, dur in enumerate(durations):
        seg_name = HLS_VOD_SEGMENT_PATTERN % index
        seg_url = "/video/endpoints/session/file?" + urlencode({"id": session_id, "name": seg_name})
        lines.append(f"#EXTINF:{dur:.6f},")
        lines.append(seg_url)
    lines.append("#EXT-X-ENDLIST")
    return ("\n".join(lines) + "\n").encode("utf-8")


def parse_virtual_vod_segment_index(name: str) -> int | None:
    match = _VOD_SEGMENT_NAME_RE.match(str(name or "").strip())
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def build_ffmpeg_hls_command(
    ffmpeg_exe: Path,
    input_url: str,
    playlist_path: Path,
    *,
    segment_base_url: str,
    audio_stream_index: int | None = None,
    subtitle_stream_index: int | None = None,
    subtitle_stroke_enabled: bool = True,
    subtitle_shadow_enabled: bool = True,
    start_time_seconds: float = 0.0,
    duration_limit_seconds: float | None = None,
    init_segment_name: str = HLS_INIT_SEGMENT_NAME,
    segment_filename_pattern: str | None = None,
    segment_type: str = "fmp4",
    start_number: int | None = None,
    output_ts_offset_seconds: float | None = None,
    read_rate: float = 0.0,
    read_rate_initial_burst_seconds: float = 0.0,
    read_rate_catchup: float = 0.0,
    threads: int = 0,
    filter_threads: int = 0,
    copy_video: bool = False,
    copy_audio: bool = False,
    extra_video_filter: str | None = None,
    burn_in_subtitles: bool = True,
    video_preset: str = "superfast",
    video_crf: int = 23,
    video_max_bitrate_kbps: int = 6000,
) -> list[str]:
    normalized_segment_type = str(segment_type or "fmp4").strip().lower()
    if normalized_segment_type not in {"fmp4", "mpegts"}:
        normalized_segment_type = "fmp4"
    default_pattern = HLS_VOD_SEGMENT_PATTERN if normalized_segment_type == "mpegts" else HLS_SEGMENT_PATTERN
    segment_pattern = segment_filename_pattern or default_pattern
    command = [
        str(ffmpeg_exe),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *_local_protocol_args(input_url),
    ]
    if str(input_url or "").strip().lower().startswith(("http://", "https://")):
        command.extend([
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_on_network_error",
            "1",
            "-reconnect_delay_max",
            "5",
        ])
    if start_time_seconds > 0:
        command.extend(["-ss", _format_ffmpeg_seconds(start_time_seconds)])
    if read_rate > 0:
        command.extend(["-readrate", _format_ffmpeg_seconds(read_rate)])
        if read_rate_initial_burst_seconds > 0:
            command.extend([
                "-readrate_initial_burst",
                _format_ffmpeg_seconds(read_rate_initial_burst_seconds),
            ])
        if read_rate_catchup > 0:
            command.extend(["-readrate_catchup", _format_ffmpeg_seconds(read_rate_catchup)])
    command.extend([
        "-i",
        input_url,
    ])
    # When fast input seek (-ss before -i) is combined with transcoded video and
    # stream-copied audio (-c:a copy), demuxers like Matroska seek to the
    # preceding keyframe cluster (often 3-10s before start_time_seconds).
    # Video decoding trims frames prior to start_time_seconds, whereas -c:a copy
    # otherwise retains pre-seek audio packets from that earlier cluster,
    # pushing segment_00000 video PTS ahead of #EXTINF cumulative durations by
    # up to a full GOP and causing hls.js in-session seeks to stall in a buffer
    # hole. Adding output "-ss 0" trims copied audio packets before the seek
    # target while preserving zero-CPU audio stream copy and A/V sync.
    if start_time_seconds > 0 and copy_audio and not (copy_video and subtitle_stream_index is None):
        command.extend(["-ss", "0"])
    if duration_limit_seconds is not None and float(duration_limit_seconds) > 0:
        command.extend(["-t", _format_ffmpeg_seconds(float(duration_limit_seconds))])
    if filter_threads > 0:
        filter_thread_count = str(int(filter_threads))
        command.extend([
            "-filter_threads",
            filter_thread_count,
            "-filter_complex_threads",
            filter_thread_count,
        ])
    if extra_video_filter:
        # Forced text-subtitle burn-in: the caller already composed the
        # subtitles-filter graph (see dropbox_browser/video_burnin.py).
        command.extend([
            "-filter_complex",
            f"[0:v:0]{extra_video_filter}[vout]",
            "-map",
            "[vout]",
        ])
    elif subtitle_stream_index is None or not burn_in_subtitles:
        # burn_in_subtitles=False: forced text burn-in dropped its cues (e.g.
        # seek past the last subtitle), so skip the legacy bitmap overlay and
        # let the session succeed without burned-in text (the unconditional
        # -sn below drops subtitle streams).
        command.extend([
            "-map",
            "0:v:0",
        ])
    else:
        # Native bitmap (PGS/DVD/DVB) burn-in: use a single fast overlay pass
        # with eof_action=pass:repeatlast=0 so delayed first cues never stall
        # ffmpeg's framesync and 1080p streams stay well above realtime.
        # Synthetic multi-pass stroke/shadow overlays are intentionally disabled
        # for bitmap subtitles (Blu-ray PGS bitmaps already include outlines).
        subtitle_filter = (
            f"[0:v:0][0:{subtitle_stream_index}]overlay=eof_action=pass:repeatlast=0[vout]"
        )
        command.extend([
            "-filter_complex",
            subtitle_filter,
            "-map",
            "[vout]",
        ])
    if audio_stream_index is None:
        command.extend(["-map", "0:a:0?"])
    else:
        command.extend(["-map", f"0:{audio_stream_index}?"])
    if threads > 0:
        command.extend(["-threads", str(int(threads))])
    command.extend(["-sn"])
    if copy_video and subtitle_stream_index is None:
        command.extend([
            "-c:v",
            "copy",
        ])
    else:
        seg_dur_text = _format_ffmpeg_seconds(HLS_SEGMENT_DURATION_SECONDS)
        enc_preset = str(video_preset or "superfast").strip().lower() or "superfast"
        enc_crf = max(14, min(35, int(video_crf or 23)))
        command.extend([
            "-c:v",
            "libx264",
            "-preset",
            enc_preset,
            "-crf",
            str(enc_crf),
        ])
        max_kbps = int(video_max_bitrate_kbps or 0)
        if max_kbps > 0:
            command.extend([
                "-maxrate",
                f"{max_kbps}k",
                "-bufsize",
                f"{max_kbps * 2}k",
            ])
        command.extend([
            "-pix_fmt",
            "yuv420p",
            "-force_key_frames",
            f"expr:gte(t,n_forced*{seg_dur_text})",
        ])
    if copy_audio:
        command.extend([
            "-c:a",
            "copy",
        ])
    else:
        command.extend([
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-ar",
            "48000",
        ])
    if output_ts_offset_seconds is not None and float(output_ts_offset_seconds) > 0:
        command.extend([
            "-output_ts_offset",
            _format_ffmpeg_seconds(float(output_ts_offset_seconds)),
        ])
    command.extend([
        "-f",
        "hls",
        "-hls_time",
        _format_ffmpeg_seconds(HLS_SEGMENT_DURATION_SECONDS),
        "-hls_list_size",
        "0",
        "-hls_playlist_type",
        "event",
        "-hls_flags",
        "independent_segments+temp_file",
        "-hls_segment_type",
        normalized_segment_type,
    ])
    if normalized_segment_type == "fmp4":
        command.extend([
            "-hls_fmp4_init_filename",
            str(init_segment_name or HLS_INIT_SEGMENT_NAME),
        ])
    if start_number is not None and int(start_number) >= 0:
        command.extend([
            "-start_number",
            str(int(start_number)),
        ])
    command.extend([
        "-hls_base_url",
        segment_base_url,
        "-hls_segment_filename",
        segment_pattern,
        str(playlist_path),
    ])
    return command


_MEDIA_ERROR_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "premature_eof",
        (
            "file ended prematurely",
            "unexpected eof",
        ),
    ),
    (
        "corrupt_container_data",
        (
            "invalid as first byte of an ebml number",
            "ebml header parsing failed",
            "invalid data found when processing input",
            "moov atom not found",
            "read error",
        ),
    ),
    (
        "corrupt_decode_error",
        (
            "error constructing the frame rps",
            "could not find ref with poc",
            "error while decoding",
            "cabac_max_bin",
            "invalid nal unit size",
            "missing picture in access unit",
            "corrupt",
        ),
    ),
)


def classify_ffmpeg_media_error(line: str) -> str | None:
    """Return a normalized media-error reason when an ffmpeg stderr line signals corruption or premature EOF."""
    lowered = str(line or "").strip().casefold()
    if not lowered:
        return None
    for reason, needles in _MEDIA_ERROR_PATTERNS:
        for needle in needles:
            if needle in lowered:
                return reason
    return None


def _probe_media_packets(
    ffprobe_exe: Path,
    input_url: str,
    read_interval: str,
    *,
    timeout_seconds: float = 12.0,
) -> tuple[list[float], list[float], str, int]:
    command = [
        str(ffprobe_exe),
        "-hide_banner",
        "-v",
        "error",
        *_local_protocol_args(input_url),
        "-read_intervals",
        read_interval,
        "-show_entries",
        "packet=codec_type,pts_time,dts_time,flags",
        "-of",
        "json",
        input_url,
    ]
    try:
        proc = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return [], [], "", -1
    stdout_text = proc.stdout.decode("utf-8", "replace")
    stderr_text = proc.stderr.decode("utf-8", "replace").strip()
    packets: list[dict[str, Any]] = []
    if stdout_text.lstrip().startswith("{"):
        try:
            parsed = json.loads(stdout_text)
            raw_packets = parsed.get("packets")
            if isinstance(raw_packets, list):
                packets = [p for p in raw_packets if isinstance(p, dict)]
        except ValueError:
            packets = []
    v_pts: list[float] = []
    a_pts: list[float] = []
    for pkt in packets:
        pts_val: float | None = None
        for key in ("pts_time", "dts_time"):
            raw_pts = pkt.get(key)
            if raw_pts is None:
                continue
            try:
                candidate = float(raw_pts)
            except (TypeError, ValueError):
                continue
            if math.isfinite(candidate):
                pts_val = candidate
                break
        if pts_val is None:
            continue
        ctype = str(pkt.get("codec_type") or "").casefold()
        if ctype == "video":
            v_pts.append(pts_val)
        elif ctype == "audio":
            a_pts.append(pts_val)
    v_pts.sort()
    a_pts.sort()
    return v_pts, a_pts, stderr_text, int(proc.returncode)


def _parse_compact_packet_line(line: str) -> tuple[str, float | None, str]:
    """Parse one `ffprobe -of compact=p=0` packet/frame line (`codec_type=...|pts_time=...|dts_time=...|best_effort_timestamp_time=...|flags=...`)."""
    ctype = ""
    pts_val: float | None = None
    best_effort_val: float | None = None
    dts_val: float | None = None
    flags = ""
    for part in line.strip().split("|"):
        key, sep, val = part.partition("=")
        if not sep:
            continue
        if key == "codec_type":
            ctype = val.strip().casefold()
        elif key == "pts_time":
            try:
                parsed = float(val.strip())
                if math.isfinite(parsed):
                    pts_val = parsed
            except (TypeError, ValueError):
                pts_val = None
        elif key == "best_effort_timestamp_time":
            try:
                parsed = float(val.strip())
                if math.isfinite(parsed):
                    best_effort_val = parsed
            except (TypeError, ValueError):
                best_effort_val = None
        elif key == "dts_time":
            try:
                parsed = float(val.strip())
                if math.isfinite(parsed):
                    dts_val = parsed
            except (TypeError, ValueError):
                dts_val = None
        elif key == "flags":
            flags = val.strip()
    effective_ts = pts_val if pts_val is not None else (best_effort_val if best_effort_val is not None else dts_val)
    return ctype, effective_ts, flags


def find_next_playable_timestamp(
    ffprobe_exe: Path,
    input_url: str,
    *,
    after_seconds: float,
    duration_seconds: float | None = None,
    has_audio: bool = True,
    max_search_ahead_seconds: float = 0.0,
    timeout_seconds: float = 45.0,
    min_playable_run_seconds: float = 4.0,
    on_process: Any | None = None,
) -> dict[str, object]:
    """Locate the exact error boundary and next sustained playable timestamp using a single streaming ffprobe."""
    after = max(0.0, float(after_seconds))
    min_run = max(1.0, float(min_playable_run_seconds))
    dur: float | None = None
    if duration_seconds is not None and math.isfinite(float(duration_seconds)) and float(duration_seconds) > 0:
        dur = float(duration_seconds)
    search_limit = after + max(0.0, float(max_search_ahead_seconds or 0.0))
    if dur is not None:
        search_limit = min(search_limit, dur)
    stop_clean_after = max(after + 35.0, search_limit + 5.0)
    if dur is not None:
        stop_clean_after = min(stop_clean_after, max(after + 10.0, dur - 1.0))

    scan_start = max(0.0, after - 4.0)
    # Always pass an explicit interval span after `%` instead of open-ended `START%`.
    # FFmpeg 8.x `ffprobe -read_intervals START%` intermittently exits 0 with 0 packets
    # (~5-10% of runs) when the end field is omitted.
    scan_span = max(86400.0, ((dur - scan_start) + 60.0) if dur is not None else 86400.0)
    command = [
        str(ffprobe_exe),
        "-hide_banner",
        "-v",
        "error",
        *_local_protocol_args(input_url),
        "-read_intervals",
        f"{scan_start:.3f}%+{scan_span:.1f}",
        "-show_entries",
        "packet=codec_type,pts_time,dts_time,flags",
        "-of",
        "compact=p=0",
        input_url,
    ]

    stderr_lines: list[str] = []
    stderr_lock = threading.Lock()
    stderr_first_reason: list[str | None] = [None]
    stderr_first_message: list[str] = [""]

    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
        )
    except OSError as exc:
        return {
            "error_at_seconds": round(after, 3),
            "resume_at_seconds": None,
            "premature_eof": True,
            "reason": "probe_launch_failed",
            "message": str(exc),
        }

    if callable(on_process):
        try:
            on_process(proc)
        except Exception:
            pass

    def _drain_stderr() -> None:
        err_stream = proc.stderr
        if err_stream is None:
            return
        try:
            for raw in err_stream:
                text = raw.decode("utf-8", "replace").strip()
                if not text:
                    continue
                reason = classify_ffmpeg_media_error(text)
                with stderr_lock:
                    if len(stderr_lines) < 40:
                        stderr_lines.append(text)
                    if reason is not None and stderr_first_reason[0] is None:
                        stderr_first_reason[0] = reason
                        stderr_first_message[0] = text
        except Exception:
            return

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        _kill_process_tree(proc)

    timer = threading.Timer(max(5.0, float(timeout_seconds)), _on_timeout)
    timer.daemon = True
    timer.start()

    max_v_pts: float | None = None
    saw_audio_before_gap = False
    gap_error_at: float | None = None
    gap_resume_at: float | None = None
    gap_resume_is_keyframe = False
    post_gap_max_v_pts: float | None = None
    post_gap_video_count = 0
    post_gap_audio_near = False
    candidate_confirmed = False
    stopped_clean_early = False
    killed_by_us = False

    max_keyframe_wait_seconds = 15.0

    def _candidate_ready() -> bool:
        if gap_resume_at is None or post_gap_max_v_pts is None:
            return False
        if not gap_resume_is_keyframe and (post_gap_max_v_pts - gap_resume_at) < max_keyframe_wait_seconds:
            return False
        if (post_gap_max_v_pts - gap_resume_at) < min_run:
            return False
        if post_gap_video_count < 5:
            return False
        expect_audio = bool(has_audio and (saw_audio_before_gap or max_v_pts is None))
        return (not expect_audio) or post_gap_audio_near

    try:
        out_stream = proc.stdout
        if out_stream is not None:
            for raw_line in out_stream:
                line = raw_line.decode("utf-8", "replace")
                ctype, pts, flags = _parse_compact_packet_line(line)
                if pts is None:
                    continue
                if ctype == "video":
                    if gap_resume_at is None:
                        if max_v_pts is not None:
                            gap = pts - max_v_pts
                            # Only accept a gap whose resume target strictly advances past `after`
                            # (prevents matching an already-passed gap when seeking back to `scan_start`).
                            if (
                                gap > 1.5
                                and pts > (after + 0.5)
                                and max_v_pts >= max(0.0, after - 10.0)
                            ):
                                gap_error_at = max_v_pts if max_v_pts >= (after - 4.0) else after
                                gap_resume_at = pts
                                gap_resume_is_keyframe = "K" in flags
                                post_gap_max_v_pts = pts
                                post_gap_video_count = 1
                                post_gap_audio_near = False
                            else:
                                if pts > max_v_pts:
                                    max_v_pts = pts
                                if max_v_pts >= stop_clean_after:
                                    stopped_clean_early = True
                                    killed_by_us = True
                                    break
                        else:
                            if pts > (after + 2.0) and pts > (scan_start + 5.0):
                                gap_error_at = after
                                gap_resume_at = pts
                                gap_resume_is_keyframe = "K" in flags
                                post_gap_max_v_pts = pts
                                post_gap_video_count = 1
                                post_gap_audio_near = False
                            else:
                                max_v_pts = pts
                    else:
                        if (
                            post_gap_max_v_pts is not None
                            and (pts - post_gap_max_v_pts) > 1.5
                        ):
                            # Another corrupt hole appeared before accumulating a sustained playable run:
                            # discard this shattered island and advance to the next post-gap keyframe,
                            # preserving the original `gap_error_at` for user reporting.
                            gap_resume_at = pts
                            gap_resume_is_keyframe = "K" in flags
                            post_gap_max_v_pts = pts
                            post_gap_video_count = 1
                            post_gap_audio_near = False
                        else:
                            if (
                                not gap_resume_is_keyframe
                                and "K" in flags
                                and pts <= gap_resume_at + max_keyframe_wait_seconds
                            ):
                                gap_resume_at = pts
                                gap_resume_is_keyframe = True
                                post_gap_max_v_pts = pts
                                post_gap_video_count = 1
                                post_gap_audio_near = False
                            else:
                                post_gap_video_count += 1
                                if post_gap_max_v_pts is None or pts > post_gap_max_v_pts:
                                    post_gap_max_v_pts = pts
                        if _candidate_ready():
                            candidate_confirmed = True
                            killed_by_us = True
                            break
                elif ctype == "audio":
                    if gap_resume_at is None:
                        saw_audio_before_gap = True
                    else:
                        if (
                            gap_resume_at is not None
                            and pts >= (gap_resume_at - 1.0)
                            and pts <= ((post_gap_max_v_pts or gap_resume_at) + 2.5)
                        ):
                            post_gap_audio_near = True
                            if _candidate_ready():
                                candidate_confirmed = True
                                killed_by_us = True
                                break
    finally:
        timer.cancel()
        if proc.poll() is None:
            _kill_process_tree(proc)
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except Exception:
            _kill_process_tree(proc)
        stderr_thread.join(timeout=1.0)
        try:
            if proc.stderr is not None:
                proc.stderr.close()
        except OSError:
            pass
        if callable(on_process):
            try:
                on_process(None)
            except Exception:
                pass

    with stderr_lock:
        stderr_reason = stderr_first_reason[0]
        stderr_message = stderr_first_message[0] or (stderr_lines[0] if stderr_lines else "")

    tail_run_ok = (
        not killed_by_us
        and gap_resume_at is not None
        and post_gap_max_v_pts is not None
        and (post_gap_max_v_pts - gap_resume_at) >= 1.5
        and stderr_reason != "premature_eof"
    )
    if (
        gap_resume_at is not None
        and gap_error_at is not None
        and gap_resume_at > (after + 0.5)
        and (candidate_confirmed or tail_run_ok)
    ):
        return {
            "error_at_seconds": round(gap_error_at, 3),
            "resume_at_seconds": round(gap_resume_at, 3),
            "premature_eof": False,
            "reason": stderr_reason or "corrupt_media_section",
            "message": stderr_message,
        }

    clean_end_floor = (
        max(min(after + 1.0, max(0.0, dur - 0.5)), dur - 3.0)
        if dur is not None
        else None
    )
    reached_clean_end = (
        not killed_by_us
        and not timed_out.is_set()
        and stderr_reason != "premature_eof"
        and dur is not None
        and clean_end_floor is not None
        and max_v_pts is not None
        and max_v_pts >= clean_end_floor
    )
    if stopped_clean_early or reached_clean_end:
        return {
            "error_at_seconds": round(after, 3),
            "resume_at_seconds": None,
            "premature_eof": False,
            "reason": "no_media_error_found",
            "message": "",
        }

    error_at = after
    if max_v_pts is not None and max_v_pts >= max(0.0, after - 19.0):
        error_at = max_v_pts

    if stderr_reason == "premature_eof" or timed_out.is_set():
        return {
            "error_at_seconds": round(error_at, 3),
            "resume_at_seconds": None,
            "premature_eof": True,
            "reason": "premature_eof" if stderr_reason == "premature_eof" else "probe_timeout",
            "message": stderr_message or "File ended prematurely",
        }

    # If the streaming pass exited non-zero without reading any packets and without
    # a media-corruption/EOF stderr signal (e.g. transient HTTP 5xx or transport drop),
    # do NOT fall into the 25%/50%/75% container fallback and fabricate a false skip.
    if (
        not killed_by_us
        and max_v_pts is None
        and not saw_audio_before_gap
        and stderr_reason is None
        and (proc.returncode is None or proc.returncode != 0)
    ):
        return {
            "error_at_seconds": round(after, 3),
            "resume_at_seconds": None,
            "premature_eof": False,
            "reason": "probe_error",
            "message": stderr_message or f"ffprobe exited with code {proc.returncode}",
        }

    # If the streaming pass exited before EOF on a container that does not auto-resync
    # (e.g. a non-MKV container with mid-file corruption), run a small bounded seek fallback.
    min_forward = max(error_at, after) + 0.75
    if (
        not killed_by_us
        and dur is not None
        and min_forward < (dur - 5.0)
    ):
        expect_audio = bool(has_audio and saw_audio_before_gap)
        remaining = max(0.0, dur - min_forward)
        for frac in (0.25, 0.5, 0.75):
            probe_t = min_forward + max(4.0, remaining * frac)
            if probe_t >= dur - 1.0:
                continue
            v2, a2, s2, _ = _probe_media_packets(
                ffprobe_exe,
                input_url,
                f"{probe_t:.3f}%+{min_run + 2.0:.1f}",
                timeout_seconds=10.0,
            )
            after_v = [pt for pt in v2 if pt > min_forward]
            if after_v:
                # Verify this fallback window actually contains a continuous gap-free run >= min_run
                # so it never lands on a tiny shattered island.
                run_start = after_v[0]
                run_max = run_start
                sustained_cand: float | None = None
                for pt in after_v[1:]:
                    if (pt - run_max) > 1.5:
                        run_start = pt
                        run_max = pt
                    else:
                        if pt > run_max:
                            run_max = pt
                        if (run_max - run_start) >= min_run:
                            sustained_cand = run_start
                            break
                if sustained_cand is not None:
                    if (not expect_audio) or any(abs(ap - sustained_cand) < 2.5 for ap in a2):
                        return {
                            "error_at_seconds": round(error_at, 3),
                            "resume_at_seconds": round(sustained_cand, 3),
                            "premature_eof": False,
                            "reason": stderr_reason or classify_ffmpeg_media_error(s2) or "corrupt_media_section",
                            "message": stderr_message or (s2.splitlines()[0] if s2 else ""),
                        }

    return {
        "error_at_seconds": round(error_at, 3),
        "resume_at_seconds": None,
        "premature_eof": True,
        "reason": stderr_reason or "premature_eof",
        "message": stderr_message or "No playable video remaining.",
    }


def _find_next_decodable_keyframe_timestamp(
    ffprobe_exe: Path,
    input_url: str,
    *,
    after_seconds: float,
    duration_seconds: float | None = None,
    timeout_seconds: float = 35.0,
    max_normal_keyframe_gap_seconds: float = 13.0,
    on_process: Any | None = None,
) -> dict[str, object]:
    """Scan decoded keyframes (`-skip_frame nokey`) to skip zeroed-mdat MP4/AVI bitstream holes."""
    after = max(0.0, float(after_seconds))
    dur: float | None = None
    if duration_seconds is not None and math.isfinite(float(duration_seconds)) and float(duration_seconds) > 0:
        dur = float(duration_seconds)
    stop_clean_after = after + 35.0
    if dur is not None:
        stop_clean_after = min(stop_clean_after, max(after + 10.0, dur - 1.0))

    gap_threshold = max(4.0, float(max_normal_keyframe_gap_seconds))
    scan_start = max(0.0, after - 4.0)
    if dur is not None and after >= max(0.0, dur - gap_threshold):
        scan_start = max(0.0, min(scan_start, dur - gap_threshold - 2.0))
    scan_span = max(86400.0, ((dur - scan_start) + 60.0) if dur is not None else 86400.0)
    command = [
        str(ffprobe_exe),
        "-hide_banner",
        "-v",
        "error",
        *_local_protocol_args(input_url),
        "-skip_frame",
        "nokey",
        "-select_streams",
        "v:0",
        "-read_intervals",
        f"{scan_start:.3f}%+{scan_span:.1f}",
        "-show_entries",
        "frame=pts_time,best_effort_timestamp_time",
        "-of",
        "compact=p=0",
        input_url,
    ]
    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
        )
    except OSError as exc:
        return {
            "error_at_seconds": round(after, 3),
            "resume_at_seconds": None,
            "premature_eof": False,
            "reason": "no_media_error_found",
            "message": str(exc),
        }

    if callable(on_process):
        try:
            on_process(proc)
        except Exception:
            pass

    timed_out = threading.Event()
    stderr_has_error = threading.Event()

    def _drain_stderr() -> None:
        err_stream = getattr(proc, "stderr", None)
        if err_stream is None:
            return
        try:
            for raw_err in err_stream:
                text = raw_err.decode("utf-8", "replace").strip()
                if text:
                    stderr_has_error.set()
        except Exception:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    def _on_timeout() -> None:
        timed_out.set()
        _kill_process_tree(proc)

    timer = threading.Timer(max(5.0, float(timeout_seconds)), _on_timeout)
    timer.daemon = True
    timer.start()

    last_kf: float | None = None
    gap_error_at: float | None = None
    gap_resume_at: float | None = None
    post_gap_last_kf: float | None = None
    post_gap_count = 0
    confirmed = False
    stopped_clean_early = False
    killed_by_us = False

    try:
        out_stream = proc.stdout
        if out_stream is not None:
            for raw_line in out_stream:
                line = raw_line.decode("utf-8", "replace")
                _ct, pts, _fl = _parse_compact_packet_line(line)
                if pts is None:
                    continue
                if gap_resume_at is None:
                    if last_kf is None:
                        if pts > (after + 4.0):
                            gap_error_at = after
                            gap_resume_at = pts
                            post_gap_last_kf = pts
                            post_gap_count = 1
                        else:
                            last_kf = pts
                    else:
                        if (pts - last_kf) > gap_threshold and pts > (after + 0.5):
                            gap_error_at = last_kf if last_kf >= (after - 4.0) else after
                            gap_resume_at = pts
                            post_gap_last_kf = pts
                            post_gap_count = 1
                        else:
                            if pts > last_kf:
                                last_kf = pts
                            if last_kf >= stop_clean_after:
                                stopped_clean_early = True
                                killed_by_us = True
                                break
                else:
                    if post_gap_last_kf is not None and (pts - post_gap_last_kf) > gap_threshold:
                        gap_resume_at = pts
                        post_gap_last_kf = pts
                        post_gap_count = 1
                    else:
                        post_gap_count += 1
                        if post_gap_last_kf is None or pts > post_gap_last_kf:
                            post_gap_last_kf = pts
                        if post_gap_count >= 2:
                            confirmed = True
                            killed_by_us = True
                            break
    finally:
        timer.cancel()
        if proc.poll() is None:
            _kill_process_tree(proc)
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except Exception:
            _kill_process_tree(proc)
        stderr_thread.join(timeout=1.0)
        try:
            if getattr(proc, "stderr", None) is not None:
                proc.stderr.close()
        except OSError:
            pass
        if callable(on_process):
            try:
                on_process(None)
            except Exception:
                pass

    if gap_resume_at is not None and gap_error_at is not None and gap_resume_at > (after + 0.5) and (confirmed or not killed_by_us):
        # Guard against clean files with unusually long GOPs (13s-20s still scenes)
        # where ffprobe decoded every keyframe without emitting a single stderr error.
        gap_len = gap_resume_at - gap_error_at
        if stderr_has_error.is_set() or gap_len > 20.0:
            return {
                "error_at_seconds": round(gap_error_at, 3),
                "resume_at_seconds": round(gap_resume_at, 3),
                "premature_eof": False,
                "reason": "corrupt_decode_error",
                "message": "Skipped undecodable bitstream section.",
            }
        return {
            "error_at_seconds": round(after, 3),
            "resume_at_seconds": None,
            "premature_eof": False,
            "reason": "no_media_error_found",
            "message": "",
        }
    if stopped_clean_early or (not timed_out.is_set() and last_kf is not None and dur is not None and last_kf >= (dur - gap_threshold)):
        return {
            "error_at_seconds": round(after, 3),
            "resume_at_seconds": None,
            "premature_eof": False,
            "reason": "no_media_error_found",
            "message": "",
        }
    if not timed_out.is_set() and not killed_by_us and (last_kf is None or (dur is not None and last_kf < (dur - gap_threshold))):
        return {
            "error_at_seconds": round(last_kf if last_kf is not None and last_kf >= max(0.0, after - 10.0) else after, 3),
            "resume_at_seconds": None,
            "premature_eof": True,
            "reason": "premature_eof",
            "message": "No decodable video remaining.",
        }
    return {
        "error_at_seconds": round(after, 3),
        "resume_at_seconds": None,
        "premature_eof": False,
        "reason": "no_media_error_found",
        "message": "",
    }


def probe_next_playable_remote_media(
    app: Any,
    *,
    rel_path: str,
    base_url: str,
    after_seconds: float,
    duration_seconds: float | None = None,
    file_size: int | None = None,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    source_version: str | None = None,
    backend_fingerprint: str | None = None,
    local_path: Path | None = None,
    fallback_used: bool = False,
    rclone_client: Any = None,
    rclone_target: str | None = None,
    preserve_legacy_key: bool = False,
    loopback_pin: str | None = None,
) -> dict[str, object]:
    video_config = getattr(app, "video_tools_config", None)
    ffprobe_exe = getattr(video_config, "ffprobe_exe", None)
    if ffprobe_exe is None:
        raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, "ffprobe is not available.")
    resolved_duration = duration_seconds
    has_audio = True
    if resolved_duration is None:
        try:
            probe_payload = probe_remote_media(
                app,
                rel_path=rel_path,
                base_url=base_url,
                file_size=file_size,
                backend_id=backend_id,
                pinned_backend_id=pinned_backend_id,
                pinned_version=pinned_version,
                source_version=source_version,
                backend_fingerprint=backend_fingerprint,
                local_path=local_path,
                fallback_used=fallback_used,
                rclone_client=rclone_client,
                rclone_target=rclone_target,
                preserve_legacy_key=preserve_legacy_key,
            )
            if isinstance(probe_payload, dict):
                raw_dur = probe_payload.get("duration_seconds")
                if raw_dur is not None:
                    resolved_duration = float(raw_dur)
                audio_streams = probe_payload.get("audio_streams")
                if isinstance(audio_streams, list):
                    has_audio = len(audio_streams) > 0
        except Exception:
            resolved_duration = None
    input_url = _media_input_url(
        base_url,
        rel_path,
        local_path=local_path,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
        loopback_pin=loopback_pin,
    )
    result = find_next_playable_timestamp(
        ffprobe_exe,
        input_url,
        after_seconds=after_seconds,
        duration_seconds=resolved_duration,
        has_audio=has_audio,
    )
    if (
        result.get("reason") == "no_media_error_found"
        and Path(rel_path).suffix.casefold() in {".mp4", ".m4v", ".mov", ".avi"}
    ):
        kf_result = _find_next_decodable_keyframe_timestamp(
            ffprobe_exe,
            input_url,
            after_seconds=after_seconds,
            duration_seconds=resolved_duration,
        )
        if kf_result.get("resume_at_seconds") is not None or kf_result.get("premature_eof"):
            result = kf_result
    return {
        "status": "ok",
        "path": clean_rel_path(rel_path),
        "after_seconds": round(max(0.0, float(after_seconds)), 3),
        **result,
    }


@dataclass
class VideoHlsSession:
    session_id: str
    rel_path: str
    file_size: int | None
    session_dir: Path
    playlist_path: Path
    process: subprocess.Popen[bytes]
    command: list[str]
    created_at: float
    create_started_at: float
    last_accessed_at: float
    client_id: str
    audio_stream_index: int | None
    subtitle_stream_index: int | None
    start_time_seconds: float
    video_mode: str
    video_mode_reason: str
    audio_mode: str
    audio_mode_reason: str
    reported_playback_seconds: float | None = None
    reported_media_seconds: float | None = None
    reported_playback_state: str = "unknown"
    reported_playback_updated_at: float | None = None
    reported_playback_sync_token: int | None = None
    backend_id: str | None = None
    pinned_backend_id: str | None = None
    pinned_version: str | None = None
    source_version: str | None = None
    backend_fingerprint: str | None = None
    fallback_used: bool = False
    is_local: bool = False
    rclone_target: str | None = None
    duration_seconds: float | None = None
    has_audio: bool = True
    tagged_input_url: str = ""
    untagged_input_url: str = ""
    media_error_detected: bool = False
    media_error_resolved: bool = False
    media_error_reason: str = ""
    media_error_message: str = ""
    media_error_at_seconds: float | None = None
    media_error_resume_seconds: float | None = None
    media_error_premature_eof: bool = False
    _stderr_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _stderr_lines: list[str] = field(default_factory=list, repr=False)
    _media_error_probe_started: bool = field(default=False, repr=False)
    _recovery_probe_proc: subprocess.Popen[bytes] | None = field(default=None, repr=False)
    multi_phase: bool = False
    phase_playlist_paths: list[Path] = field(default_factory=list)
    phase_processes: list[subprocess.Popen[bytes]] = field(default_factory=list)
    all_phases_complete: bool = False
    init_segment_name: str = HLS_INIT_SEGMENT_NAME
    burnin_cache_key: str | None = None
    virtual_vod: bool = False
    vod_segment_count: int = 0
    vod_segment_duration: float = HLS_SEGMENT_DURATION_SECONDS
    vod_encoder_start_segment: int = 0
    vod_generation: int = 0
    vod_current_playlist_path: Path | None = None
    vod_encode_params: dict[str, Any] = field(default_factory=dict, repr=False)
    _vod_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    stop_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _phase_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _cleanup_callbacks: list[Any] = field(default_factory=list, repr=False)

    def touch(self) -> None:
        self.last_accessed_at = time.time()

    def append_stderr_line(self, line: str) -> None:
        cleaned = str(line or "").rstrip("\r\n")
        if not cleaned:
            return
        with self._stderr_lock:
            self._stderr_lines.append(cleaned)
            if len(self._stderr_lines) > 120:
                self._stderr_lines = self._stderr_lines[-120:]

    def stderr_tail_text(self) -> str:
        with self._stderr_lock:
            return "\n".join(self._stderr_lines)

    def media_error_payload(self) -> dict[str, object] | None:
        with self._stderr_lock:
            if not self.media_error_detected:
                return None
            return {
                "detected": True,
                "resolved": bool(self.media_error_resolved),
                "reason": self.media_error_reason,
                "message": self.media_error_message,
                "error_at_seconds": self.media_error_at_seconds,
                "resume_at_seconds": self.media_error_resume_seconds,
                "premature_eof": bool(self.media_error_premature_eof),
            }


@dataclass(frozen=True)
class VideoInputThrottleDecision:
    cancel: bool = False
    sleep_seconds: float = 0.0
    throttle_mode: str = "unthrottled"
    ahead_seconds: float | None = None


@dataclass(frozen=True)
class TaggedInputFileMetadata:
    session_id: str
    rel_path: str
    file_size: int
    session: VideoHlsSession


class VideoSessionManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.root_dir = _video_session_dir()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._sessions: dict[str, VideoHlsSession] = {}
        self._active_session_id: str | None = None
        self._session_lifecycle: dict[str, dict[str, object]] = {}
        self._pending_session_creations = 0
        self._deferred_session_stops: list[VideoHlsSession] = []
        self._client_stop_generations: dict[str, int] = {}
        self._client_transition_tokens: dict[str, int] = {}
        self._client_stop_tokens: dict[str, int] = {}
        self._burnin_extract_lock = threading.Lock()
        self._burnin_extract_jobs: dict[str, dict[str, Any]] = {}

    def shutdown(self) -> None:
        _cancel_subtitle_window_backfill(self.app)
        with self._burnin_extract_lock:
            jobs = list(self._burnin_extract_jobs.values())
            self._burnin_extract_jobs.clear()
        for job in jobs:
            job["cancel_event"].set()
            proc = job.get("proc")
            if proc is not None and proc.poll() is None:
                _kill_process_tree(proc)
        with self._lock:
            for session_id in list(self._sessions):
                self._remove_session_locked(session_id)
        self._drain_deferred_session_stops()
        if self.root_dir.exists():
            shutil.rmtree(self.root_dir, ignore_errors=True)

    def _start_burnin_full_extract(
        self,
        *,
        session_id: str,
        cache_key: str,
        ffmpeg_exe: Path,
        extraction_url: str,
        subtitle_stream_index: int,
        local_path: Path | None,
        local_stat_before: tuple[int, int] | None,
        cleanup_callback: Any | None = None,
    ) -> dict[str, Any]:
        from .video_burnin import extract_subtitle_stream_to_srt, sanitize_srt_text

        with self._burnin_extract_lock:
            existing = self._burnin_extract_jobs.get(cache_key)
            if existing is not None and not existing["done_event"].is_set():
                existing["sessions"].add(session_id)
                if callable(cleanup_callback):
                    existing["cleanup_callbacks"].append(cleanup_callback)
                return existing
            cancel_event = threading.Event()
            done_event = threading.Event()
            job: dict[str, Any] = {
                "cache_key": cache_key,
                "cancel_event": cancel_event,
                "done_event": done_event,
                "proc": None,
                "sessions": {session_id},
                "error": None,
                "cleanup_callbacks": [cleanup_callback] if callable(cleanup_callback) else [],
            }
            self._burnin_extract_jobs[cache_key] = job

        def _set_proc(proc: subprocess.Popen[bytes] | None) -> None:
            with self._burnin_extract_lock:
                job["proc"] = proc

        def _worker() -> None:
            extract_dir = self.root_dir / "_burnin_extract"
            extract_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = extract_dir / f"{cache_key[:24]}_{uuid.uuid4().hex[:8]}.srt"
            try:
                ok = extract_subtitle_stream_to_srt(
                    ffmpeg_exe,
                    extraction_url,
                    tmp_path,
                    subtitle_stream_index=int(subtitle_stream_index),
                    timeout_seconds=300.0,
                    cancel_event=cancel_event,
                    on_process=_set_proc,
                )
                if ok and not cancel_event.is_set():
                    raw_text = tmp_path.read_text(encoding="utf-8", errors="replace")
                    sanitized = sanitize_srt_text(raw_text)
                    if local_path is None or _local_stat_signature(local_path) == local_stat_before:
                        _subtitle_cache_store(self.app).write_bytes(
                            cache_key,
                            sanitized.encode("utf-8"),
                            suffix=".srt",
                        )
            except Exception as exc:
                job["error"] = str(exc)
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                done_event.set()
                with self._burnin_extract_lock:
                    if self._burnin_extract_jobs.get(cache_key) is job:
                        self._burnin_extract_jobs.pop(cache_key, None)
                    callbacks = list(job.get("cleanup_callbacks") or ())
                    job["cleanup_callbacks"] = []
                for cb in callbacks:
                    try:
                        cb()
                    except Exception:
                        pass

        thread = threading.Thread(
            target=_worker,
            daemon=True,
            name=f"burnin-extract-{cache_key[:8]}",
        )
        job["thread"] = thread
        thread.start()
        return job

    def _release_burnin_extract_for_session(self, session_id: str, cache_key: str | None) -> None:
        if not cache_key:
            return
        proc_to_kill: subprocess.Popen[bytes] | None = None
        with self._burnin_extract_lock:
            job = self._burnin_extract_jobs.get(cache_key)
            if job is None:
                return
            job["sessions"].discard(session_id)
            if not job["sessions"] and not job["done_event"].is_set():
                job["cancel_event"].set()
                proc_to_kill = job.get("proc")
        if proc_to_kill is not None and proc_to_kill.poll() is None:
            _kill_process_tree(proc_to_kill)

    def _materialize_burnin_filter(
        self,
        raw_srt_text: str,
        *,
        session_dir: Path,
        target_stem: str,
        start_time_seconds: float,
        stroke_enabled: bool,
        shadow_enabled: bool,
        scaled_font_size: int | None,
        scaled_offset_px: int | None,
        background_enabled: bool,
    ) -> tuple[str | None, str | None, str | None]:
        from .video_burnin import (
            SUBTITLE_BURNIN_FONT_NAME,
            build_ass_burnin_filter,
            build_text_subtitle_burnin_filter,
            burnin_fonts_dir,
            rebase_srt_text,
            sanitize_srt_text,
            srt_to_burnin_ass_text,
        )

        sanitized = sanitize_srt_text(raw_srt_text)
        rebased = rebase_srt_text(sanitized, start_time_seconds)
        if not rebased.strip():
            return None, None, None
        fonts_dir = burnin_fonts_dir()
        ass_text = srt_to_burnin_ass_text(
            rebased,
            stroke_enabled=stroke_enabled,
            shadow_enabled=shadow_enabled,
            font_size_px=scaled_font_size,
            offset_px=scaled_offset_px,
            background_enabled=background_enabled,
        )
        if ass_text is not None:
            ass_path = session_dir / f"{target_stem}.ass"
            ass_path.write_text(ass_text, encoding="utf-8", newline="")
            return build_ass_burnin_filter(ass_path.name, fonts_dir=fonts_dir), "text_ass_filter", ass_path.name
        srt_path = session_dir / f"{target_stem}.srt"
        srt_path.write_text(rebased, encoding="utf-8", newline="")
        return (
            build_text_subtitle_burnin_filter(
                srt_path.name,
                stroke_enabled=stroke_enabled,
                shadow_enabled=shadow_enabled,
                font_size_px=scaled_font_size,
                offset_px=scaled_offset_px,
                background_enabled=background_enabled,
                font_name=SUBTITLE_BURNIN_FONT_NAME,
                fonts_dir=fonts_dir,
            ),
            "text_subtitles_filter",
            srt_path.name,
        )

    def _start_multi_phase_controller(
        self,
        session: VideoHlsSession,
        *,
        ffmpeg_exe: Path,
        input_url: str,
        extraction_url: str,
        segment_base_url: str,
        burnin_cache_key: str,
        subtitle_stream_index: int,
        subtitle_stroke_enabled: bool,
        subtitle_shadow_enabled: bool,
        scaled_font_size: int | None,
        scaled_offset_px: int | None,
        subtitle_background_enabled: bool,
        audio_stream_index: int | None,
        copy_audio: bool,
        read_rate: float,
        read_rate_initial_burst_seconds: float,
        read_rate_catchup: float,
        threads: int,
        filter_threads: int,
        video_preset: str,
        video_crf: int,
        video_max_bitrate_kbps: int,
        priority_popen_kwargs: dict[str, int],
    ) -> None:
        from .video_burnin import extract_subtitle_window_to_srt, parse_hls_phase_playlist

        def _controller() -> None:
            phase_index = 0
            current_phase_start = float(session.start_time_seconds)
            current_proc = session.process
            current_playlist = session.phase_playlist_paths[0]
            try:
                while not session.stop_event.is_set():
                    while not session.stop_event.is_set() and current_proc.poll() is None:
                        time.sleep(0.1)
                    if session.stop_event.is_set():
                        return
                    rc = current_proc.poll()
                    if rc != 0 or session.media_error_detected:
                        with session._phase_lock:
                            session.all_phases_complete = True
                        return
                    try:
                        parsed = parse_hls_phase_playlist(current_playlist.read_text(encoding="utf-8"))
                    except OSError:
                        parsed = {"total_duration": 0.0, "segments": []}
                    phase_dur = float(parsed.get("total_duration") or 0.0)
                    if phase_dur <= 0.05:
                        with session._phase_lock:
                            session.all_phases_complete = True
                        return
                    next_start = current_phase_start + phase_dur
                    if session.duration_seconds is not None and next_start >= (session.duration_seconds - 0.5):
                        with session._phase_lock:
                            session.all_phases_complete = True
                        return

                    phase_index += 1
                    cached_bytes = _subtitle_cache_store(self.app).read_bytes(burnin_cache_key, suffix=".srt")
                    next_duration_limit: float | None = None
                    raw_srt_for_phase = ""
                    if cached_bytes is not None:
                        raw_srt_for_phase = cached_bytes.decode("utf-8", errors="replace")
                        next_duration_limit = None  # Run to EOF using cached full subtitle track!
                    else:
                        # Full extraction still running (e.g., multi-GB movie): extract next rolling window.
                        next_duration_limit = VIDEO_BURNIN_ROLLING_WINDOW_SECONDS
                        if session.duration_seconds is not None and (session.duration_seconds - next_start) <= (
                            VIDEO_BURNIN_ROLLING_WINDOW_SECONDS + 15.0
                        ):
                            next_duration_limit = None
                        win_start = max(0.0, next_start - VIDEO_BURNIN_WINDOW_LEAD_SECONDS)
                        win_end = (
                            (session.duration_seconds + 5.0)
                            if (next_duration_limit is None and session.duration_seconds is not None)
                            else (next_start + (next_duration_limit or VIDEO_BURNIN_ROLLING_WINDOW_SECONDS) + VIDEO_BURNIN_WINDOW_TAIL_SECONDS)
                        )
                        win_srt_path = session.session_dir / f"burnin_p{phase_index}_raw.srt"
                        try:
                            ok = extract_subtitle_window_to_srt(
                                ffmpeg_exe,
                                extraction_url,
                                win_srt_path,
                                subtitle_stream_index=int(subtitle_stream_index),
                                start_time_seconds=win_start,
                                end_time_seconds=win_end,
                                timeout_seconds=90.0,
                                cancel_event=session.stop_event,
                            )
                            if ok:
                                raw_srt_for_phase = win_srt_path.read_text(encoding="utf-8", errors="replace")
                        except RuntimeError:
                            if session.stop_event.is_set():
                                return
                            # If rolling window extraction failed, retry once from cache if available.
                            cached_retry = _subtitle_cache_store(self.app).read_bytes(burnin_cache_key, suffix=".srt")
                            if cached_retry is not None:
                                raw_srt_for_phase = cached_retry.decode("utf-8", errors="replace")
                                next_duration_limit = None
                        finally:
                            try:
                                win_srt_path.unlink(missing_ok=True)
                            except OSError:
                                pass

                    if session.stop_event.is_set():
                        return

                    extra_filter, _bmode, _bname = (
                        self._materialize_burnin_filter(
                            raw_srt_for_phase,
                            session_dir=session.session_dir,
                            target_stem=f"burnin_p{phase_index}",
                            start_time_seconds=next_start,
                            stroke_enabled=subtitle_stroke_enabled,
                            shadow_enabled=subtitle_shadow_enabled,
                            scaled_font_size=scaled_font_size,
                            scaled_offset_px=scaled_offset_px,
                            background_enabled=subtitle_background_enabled,
                        )
                        if raw_srt_for_phase.strip()
                        else (None, None, None)
                    )
                    next_playlist = session.session_dir / f"phase_{phase_index}.m3u8"
                    next_init_name = f"init_{phase_index}.mp4"
                    next_seg_pattern = f"seg_{phase_index}_%05d.m4s"
                    next_cmd = build_ffmpeg_hls_command(
                        ffmpeg_exe,
                        input_url,
                        next_playlist,
                        segment_base_url=segment_base_url,
                        audio_stream_index=audio_stream_index,
                        subtitle_stream_index=subtitle_stream_index,
                        subtitle_stroke_enabled=subtitle_stroke_enabled,
                        subtitle_shadow_enabled=subtitle_shadow_enabled,
                        start_time_seconds=next_start,
                        duration_limit_seconds=next_duration_limit,
                        init_segment_name=next_init_name,
                        segment_filename_pattern=next_seg_pattern,
                        read_rate=read_rate,
                        read_rate_initial_burst_seconds=read_rate_initial_burst_seconds,
                        read_rate_catchup=read_rate_catchup,
                        threads=threads,
                        filter_threads=filter_threads,
                        copy_video=False,
                        copy_audio=copy_audio,
                        extra_video_filter=extra_filter,
                        burn_in_subtitles=extra_filter is not None,
                        video_preset=video_preset,
                        video_crf=video_crf,
                        video_max_bitrate_kbps=video_max_bitrate_kbps,
                    )
                    try:
                        next_proc: subprocess.Popen[bytes] = subprocess.Popen(  # type: ignore[type-var]
                            next_cmd,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE,
                            cwd=session.session_dir,
                            **priority_popen_kwargs,
                        )
                    except OSError:
                        with session._phase_lock:
                            session.all_phases_complete = True
                        return

                    with session._phase_lock:
                        if session.stop_event.is_set():
                            _kill_process_tree(next_proc)
                            return
                        session.phase_playlist_paths.append(next_playlist)
                        session.phase_processes.append(next_proc)
                        session.process = next_proc
                    self._start_session_stderr_monitor(session, process=next_proc)
                    log_video_debug(
                        self.app,
                        "session_phase_started",
                        session_id=session.session_id,
                        phase_index=phase_index,
                        start_time_seconds=round(next_start, 3),
                        duration_limit_seconds=next_duration_limit,
                        used_full_cache=(cached_bytes is not None),
                    )
                    current_phase_start = next_start
                    current_proc = next_proc
                    current_playlist = next_playlist
                    if next_duration_limit is None:
                        # Final phase runs to EOF; wait for it and mark complete.
                        while not session.stop_event.is_set() and current_proc.poll() is None:
                            time.sleep(0.1)
                        with session._phase_lock:
                            session.all_phases_complete = True
                        return
            except Exception as exc:
                log_video_debug(
                    self.app,
                    "session_phase_controller_error",
                    session_id=session.session_id,
                    error=str(exc),
                )
                with session._phase_lock:
                    session.all_phases_complete = True

        threading.Thread(
            target=_controller,
            daemon=True,
            name=f"video-phase-{session.session_id[:8]}",
        ).start()

    def session_playlist_bytes(self, session_id: str) -> bytes | None:
        """Return synthetic VOD or dynamically stitched playlist bytes, or None for standard single-phase."""
        from .video_burnin import parse_hls_phase_playlist, stitch_hls_phase_playlists

        with self._lock:
            self._cleanup_expired_locked()
            session = self._get_session_locked(session_id)
            if session is None or (not session.multi_phase and not session.virtual_vod):
                return None
            session.touch()
            self._active_session_id = session.session_id
        if session.virtual_vod:
            duration = float(session.duration_seconds or 0.0)
            if duration <= 0.0:
                duration = float(max(1, session.vod_segment_count)) * float(session.vod_segment_duration)
            return build_virtual_vod_playlist(
                session.session_id,
                duration,
                segment_duration=session.vod_segment_duration,
            )
        with session._phase_lock:
            phase_paths = list(session.phase_playlist_paths)
            all_complete = bool(session.all_phases_complete)
        parsed_phases: list[dict[str, Any]] = []
        for path in phase_paths:
            try:
                text = read_hls_asset_bytes(path, timeout_seconds=0.3).decode("utf-8", "replace")
            except (OSError, BrowserError):
                continue
            parsed_phases.append(parse_hls_phase_playlist(text))
        return stitch_hls_phase_playlists(
            session.session_id,
            parsed_phases,
            all_complete=all_complete,
            default_target_duration=max(1, int(round(HLS_SEGMENT_DURATION_SECONDS))),
        )

    def create_session(
        self,
        *,
        rel_path: str,
        base_url: str,
        file_size: int | None = None,
        client_id: str = "",
        audio_stream_index: int | None = None,
        subtitle_stream_index: int | None = None,
        subtitle_stroke_enabled: bool = True,
        subtitle_shadow_enabled: bool = True,
        subtitle_font_size_px: int | None = None,
        subtitle_offset_px: int | None = None,
        subtitle_display_height_px: int | None = None,
        subtitle_background_enabled: bool = False,
        force_subtitle_burn_in: bool = False,
        start_time_seconds: float = 0.0,
        force_video_transcode: bool = False,
        force_audio_transcode: bool = False,
        virtual_vod: bool = False,
        transition_token: int | None = None,
        backend_id: str | None = None,
        pinned_backend_id: str | None = None,
        pinned_version: str | None = None,
        source_version: str | None = None,
        backend_fingerprint: str | None = None,
        local_path: Path | None = None,
        fallback_used: bool = False,
        rclone_client: Any = None,
        rclone_target: str | None = None,
        preserve_legacy_key: bool = False,
        loopback_pin: str | None = None,
        release_loopback_pin: Any | None = None,
    ) -> dict[str, object]:
        video_config = getattr(self.app, "video_tools_config", None)
        ffmpeg_exe = getattr(video_config, "ffmpeg_exe", None)
        if ffmpeg_exe is None:
            raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, "ffmpeg is not available.")
        max_session_count = int(getattr(video_config, "max_concurrent_sessions", 8) or 8)
        if max_session_count <= 0:
            max_session_count = 1
        evicted_session_id: str | None = None
        normalized_client_id = str(client_id or "")
        with self._lock:
            self._cleanup_expired_locked()
            client_stop_generation = self._client_stop_generations.get(normalized_client_id, 0)
            if normalized_client_id and transition_token is not None:
                current_transition_token = self._client_transition_tokens.get(normalized_client_id, -1)
                if transition_token > current_transition_token:
                    self._client_transition_tokens[normalized_client_id] = transition_token
            active_count = len(self._sessions)
            pending_count = self._pending_session_creations
            if (active_count + pending_count) >= max_session_count:
                evictable_session = self._oldest_idle_session_locked()
                if evictable_session is not None:
                    evicted_session_id = evictable_session.session_id
                    self._remove_session_locked(evictable_session.session_id, reason="evicted")
                    active_count = len(self._sessions)
                if (active_count + pending_count) >= max_session_count:
                    log_video_debug(
                        self.app,
                        "session_cap_reached",
                        path=rel_path,
                        active_session_count=active_count,
                        pending_session_count=pending_count,
                        max_session_count=max_session_count,
                        rejection_reason="all_sessions_active",
                    )
                    raise BrowserError(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        f"Video session limit reached ({max_session_count} max concurrent sessions; all session slots are currently active).",
                        details={
                            "error_code": "session_cap_reached",
                            "session_error_reason": "all_sessions_active",
                            "max_session_count": max_session_count,
                            "active_session_count": active_count,
                            "pending_session_count": pending_count,
                        },
                    )
            self._pending_session_creations += 1
        self._drain_deferred_session_stops()
        reservation_active = True

        try:
            probe_payload: dict[str, object] | None = None
            try:
                probe_kwargs: dict[str, Any] = {
                    "rel_path": rel_path,
                    "base_url": base_url,
                    "file_size": file_size,
                    "backend_id": backend_id,
                    "pinned_backend_id": pinned_backend_id,
                    "pinned_version": pinned_version,
                    "source_version": source_version,
                    "backend_fingerprint": backend_fingerprint,
                    "local_path": local_path,
                    "fallback_used": fallback_used,
                    "rclone_client": rclone_client,
                    "rclone_target": rclone_target,
                    "preserve_legacy_key": preserve_legacy_key,
                }
                if loopback_pin:
                    probe_kwargs["loopback_pin"] = loopback_pin
                probe_payload = probe_remote_media(self.app, **probe_kwargs)
            except Exception:
                probe_payload = None
            probe_duration_seconds: float | None = None
            probe_has_audio = True
            if isinstance(probe_payload, dict):
                raw_dur = probe_payload.get("duration_seconds")
                if raw_dur is not None:
                    try:
                        probe_duration_seconds = float(raw_dur)
                    except (TypeError, ValueError):
                        probe_duration_seconds = None
                audio_streams = probe_payload.get("audio_streams")
                if isinstance(audio_streams, list):
                    probe_has_audio = len(audio_streams) > 0
            virtual_vod_active = (
                bool(virtual_vod)
                and probe_duration_seconds is not None
                and float(probe_duration_seconds) >= HLS_SEGMENT_DURATION_SECONDS
            )
            vod_segment_durations: list[float] = (
                compute_virtual_vod_segment_durations(float(probe_duration_seconds), HLS_SEGMENT_DURATION_SECONDS)
                if virtual_vod_active and probe_duration_seconds is not None
                else []
            )
            vod_segment_count = len(vod_segment_durations)
            if virtual_vod_active and vod_segment_count <= 0:
                virtual_vod_active = False
            vod_start_segment = 0
            effective_start_seconds = max(0.0, float(start_time_seconds or 0.0))
            if virtual_vod_active:
                vod_start_segment = max(
                    0,
                    min(vod_segment_count - 1, int(effective_start_seconds // HLS_SEGMENT_DURATION_SECONDS)),
                )
                effective_start_seconds = round(vod_start_segment * HLS_SEGMENT_DURATION_SECONDS, 6)
                force_video_transcode = True
                force_audio_transcode = True
            video_mode, video_mode_reason = compatibility_video_mode_for_probe(
                probe_payload,
                subtitle_stream_index=subtitle_stream_index,
                force_video_transcode=force_video_transcode,
            )
            if virtual_vod_active:
                video_mode = "video_transcode"
                video_mode_reason = "virtual_vod"
            audio_mode, audio_mode_reason = compatibility_audio_mode_for_probe(
                probe_payload,
                rel_path=rel_path,
                audio_stream_index=audio_stream_index,
                force_audio_transcode=force_audio_transcode,
            )
            if virtual_vod_active:
                audio_mode = "audio_transcode"
                audio_mode_reason = "virtual_vod"
            session_id = uuid.uuid4().hex
            input_url = _media_input_url(
                base_url,
                rel_path,
                local_path=local_path,
                backend_id=backend_id,
                pinned_backend_id=pinned_backend_id,
                pinned_version=pinned_version,
                video_session_id=session_id,
            )
            create_started_at = time.monotonic()
            session_dir = self.root_dir / session_id
            session_dir.mkdir(parents=True, exist_ok=True)
            playlist_path = session_dir / HLS_PLAYLIST_NAME
            segment_base_url = "/video/endpoints/session/file?" + urlencode({"id": session_id, "name": ""})
            extra_video_filter: str | None = None
            burnin_mode: str | None = None
            burnin_srt_name: str | None = None
            text_burnin_dropped = False
            multi_phase = False
            vod_needs_bg_extract = False
            phase0_duration_limit: float | None = None
            phase0_playlist_path = (session_dir / "vod_gen_0.m3u8") if virtual_vod_active else playlist_path
            phase0_init_name = HLS_INIT_SEGMENT_NAME
            phase0_segment_pattern: str | None = HLS_VOD_SEGMENT_PATTERN if virtual_vod_active else None
            phase0_segment_type = "mpegts" if virtual_vod_active else "fmp4"
            phase0_start_number: int | None = vod_start_segment if virtual_vod_active else None
            phase0_output_ts_offset: float | None = (
                effective_start_seconds if (virtual_vod_active and effective_start_seconds > 0) else None
            )
            burnin_cache_key: str | None = None
            burnin_extraction_url: str = ""
            scaled_font_size: int | None = None
            scaled_offset_px: int | None = None
            local_stat_before = _local_stat_signature(local_path)
            from .video_burnin import (
                extract_subtitle_stream_to_srt,
                extract_subtitle_window_to_srt,
                forced_burnin_requested,
                log_fields_for_session,
                sanitize_srt_text,
                scale_burnin_font_size,
                scale_burnin_offset_px,
            )
            force_burnin_requested = forced_burnin_requested(
                True if force_subtitle_burn_in else False,
                subtitle_stream_index,
            ) and _subtitle_stream_supports_text_burnin(
                probe_payload, subtitle_stream_index
            )
            vod_force_burnin_capable = bool(force_burnin_requested)
            if force_burnin_requested:
                try:
                    backend_scope = _video_backend_scope(
                        backend_id=backend_id,
                        pinned_backend_id=pinned_backend_id,
                        backend_fingerprint=backend_fingerprint,
                        pinned_version=pinned_version,
                        source_version=source_version,
                        preserve_legacy_key=preserve_legacy_key,
                        app=self.app,
                        rel_path=rel_path,
                    )
                    burnin_cache_key = build_subtitle_cache_key(
                        rel_path=rel_path,
                        subtitle_stream_index=int(subtitle_stream_index),
                        file_size=file_size,
                        cache_version=SUBTITLE_BURNIN_CACHE_VERSION,
                        backend_scope=backend_scope,
                    )
                    # The extraction runs before this session is registered, so
                    # it must NOT use the tagged input URL. Use loopback_pin
                    # when available so internal reads skip redundant remote stats.
                    burnin_extraction_url = _media_input_url(
                        base_url,
                        rel_path,
                        local_path=local_path,
                        backend_id=backend_id,
                        pinned_backend_id=pinned_backend_id,
                        pinned_version=pinned_version,
                        loopback_pin=loopback_pin,
                    )
                    video_height = _probe_video_height(probe_payload)
                    scaled_font_size = scale_burnin_font_size(
                        subtitle_font_size_px,
                        subtitle_display_height_px,
                        video_height,
                    )
                    scaled_offset_px = scale_burnin_offset_px(
                        subtitle_offset_px,
                        subtitle_display_height_px,
                        video_height,
                    )
                    cached_srt_bytes = _subtitle_cache_store(self.app).read_bytes(
                        burnin_cache_key,
                        suffix=".srt",
                    )
                    if cached_srt_bytes is not None:
                        raw_srt_text = cached_srt_bytes.decode("utf-8", errors="replace")
                        extra_video_filter, burnin_mode, burnin_srt_name = self._materialize_burnin_filter(
                            raw_srt_text,
                            session_dir=session_dir,
                            target_stem="burnin_g0" if virtual_vod_active else "burnin",
                            start_time_seconds=effective_start_seconds,
                            stroke_enabled=subtitle_stroke_enabled,
                            shadow_enabled=subtitle_shadow_enabled,
                            scaled_font_size=scaled_font_size,
                            scaled_offset_px=scaled_offset_px,
                            background_enabled=subtitle_background_enabled,
                        )
                        if extra_video_filter is None:
                            text_burnin_dropped = True
                            force_burnin_requested = False
                    else:
                        use_two_phase = (
                            local_path is None
                            and file_size is not None
                            and int(file_size) > VIDEO_BURNIN_TWO_PHASE_MIN_BYTES
                            and (
                                probe_duration_seconds is None
                                or (probe_duration_seconds - effective_start_seconds)
                                > (VIDEO_BURNIN_PHASE1_WINDOW_SECONDS + 15.0)
                            )
                        )
                        if use_two_phase:
                            if virtual_vod_active:
                                vod_needs_bg_extract = True
                                phase0_duration_limit = VIDEO_BURNIN_PHASE1_WINDOW_SECONDS
                            else:
                                multi_phase = True
                                phase0_duration_limit = VIDEO_BURNIN_PHASE1_WINDOW_SECONDS
                                phase0_playlist_path = session_dir / "phase_0.m3u8"
                                phase0_init_name = "init_0.mp4"
                                phase0_segment_pattern = "seg_0_%05d.m4s"
                            win_start = max(0.0, effective_start_seconds - VIDEO_BURNIN_WINDOW_LEAD_SECONDS)
                            win_end = (
                                effective_start_seconds
                                + VIDEO_BURNIN_PHASE1_WINDOW_SECONDS
                                + VIDEO_BURNIN_WINDOW_TAIL_SECONDS
                            )
                            win_srt_path = session_dir / "burnin_p0_raw.srt"
                            extracted_ok = extract_subtitle_window_to_srt(
                                ffmpeg_exe,
                                burnin_extraction_url,
                                win_srt_path,
                                subtitle_stream_index=int(subtitle_stream_index),
                                start_time_seconds=win_start,
                                end_time_seconds=win_end,
                            )
                            if extracted_ok:
                                raw_win_text = win_srt_path.read_text(encoding="utf-8", errors="replace")
                                extra_video_filter, burnin_mode, burnin_srt_name = self._materialize_burnin_filter(
                                    raw_win_text,
                                    session_dir=session_dir,
                                    target_stem="burnin_g0" if virtual_vod_active else "burnin_p0",
                                    start_time_seconds=effective_start_seconds,
                                    stroke_enabled=subtitle_stroke_enabled,
                                    shadow_enabled=subtitle_shadow_enabled,
                                    scaled_font_size=scaled_font_size,
                                    scaled_offset_px=scaled_offset_px,
                                    background_enabled=subtitle_background_enabled,
                                )
                            try:
                                win_srt_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                            if extra_video_filter is None:
                                # Silent intro window: Phase 0 renders cleanly without filter,
                                # while subsequent windows/phases burn in dialogue.
                                text_burnin_dropped = True
                        else:
                            raw_srt_path = session_dir / "burnin_raw.srt"
                            extracted_ok = extract_subtitle_stream_to_srt(
                                ffmpeg_exe,
                                burnin_extraction_url,
                                raw_srt_path,
                                subtitle_stream_index=int(subtitle_stream_index),
                            )
                            if not extracted_ok:
                                raise RuntimeError(
                                    "Subtitle burn-in extraction produced no cues."
                                )
                            raw_srt_text = raw_srt_path.read_text(encoding="utf-8", errors="replace")
                            try:
                                raw_srt_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                            sanitized_full = sanitize_srt_text(raw_srt_text)
                            if local_path is None or _local_stat_signature(local_path) == local_stat_before:
                                _subtitle_cache_store(self.app).write_bytes(
                                    burnin_cache_key,
                                    sanitized_full.encode("utf-8"),
                                    suffix=".srt",
                                )
                            extra_video_filter, burnin_mode, burnin_srt_name = self._materialize_burnin_filter(
                                sanitized_full,
                                session_dir=session_dir,
                                target_stem="burnin_g0" if virtual_vod_active else "burnin",
                                start_time_seconds=effective_start_seconds,
                                stroke_enabled=subtitle_stroke_enabled,
                                shadow_enabled=subtitle_shadow_enabled,
                                scaled_font_size=scaled_font_size,
                                scaled_offset_px=scaled_offset_px,
                                background_enabled=subtitle_background_enabled,
                            )
                            if extra_video_filter is None:
                                text_burnin_dropped = True
                                force_burnin_requested = False
                                log_video_debug(
                                    self.app,
                                    "session_create_burnin_no_cues_after_rebase",
                                    path=rel_path,
                                    start_time_seconds=effective_start_seconds,
                                    subtitle_stream_index=subtitle_stream_index,
                                )
                except RuntimeError:
                    shutil.rmtree(session_dir, ignore_errors=True)
                    raise BrowserError(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        "Forced subtitle burn-in extraction failed.",
                    )
            keep_loopback_pin = multi_phase or vod_needs_bg_extract
            if not keep_loopback_pin and callable(release_loopback_pin):
                # Single-phase extraction is already complete; release the ephemeral pin now.
                try:
                    release_loopback_pin()
                except Exception:
                    pass
                release_loopback_pin = None
            read_rate_val = float(getattr(video_config, "ffmpeg_read_rate", 0.0) or 0.0)
            burst_val = float(getattr(video_config, "ffmpeg_initial_burst_seconds", 0.0) or 0.0)
            catchup_val = float(getattr(video_config, "ffmpeg_catchup_read_rate", 0.0) or 0.0)
            threads_val = int(getattr(video_config, "ffmpeg_threads", 0) or 0)
            filter_threads_val = int(getattr(video_config, "ffmpeg_filter_threads", 0) or 0)
            video_preset_val = str(getattr(video_config, "ffmpeg_preset", "superfast") or "superfast")
            video_crf_val = int(getattr(video_config, "ffmpeg_crf", 23) or 23)
            video_max_bitrate_val = int(getattr(video_config, "ffmpeg_max_bitrate_kbps", 6000) or 0)
            command = build_ffmpeg_hls_command(
                ffmpeg_exe,
                input_url,
                phase0_playlist_path,
                segment_base_url=segment_base_url,
                audio_stream_index=audio_stream_index,
                subtitle_stream_index=subtitle_stream_index,
                subtitle_stroke_enabled=subtitle_stroke_enabled,
                subtitle_shadow_enabled=subtitle_shadow_enabled,
                start_time_seconds=effective_start_seconds,
                duration_limit_seconds=phase0_duration_limit,
                init_segment_name=phase0_init_name,
                segment_filename_pattern=phase0_segment_pattern,
                segment_type=phase0_segment_type,
                start_number=phase0_start_number,
                output_ts_offset_seconds=phase0_output_ts_offset,
                read_rate=read_rate_val,
                read_rate_initial_burst_seconds=burst_val,
                read_rate_catchup=catchup_val,
                threads=threads_val,
                filter_threads=filter_threads_val,
                copy_video=video_mode == "video_copy",
                copy_audio=audio_mode == "audio_copy",
                extra_video_filter=extra_video_filter,
                burn_in_subtitles=not text_burnin_dropped,
                video_preset=video_preset_val,
                video_crf=video_crf_val,
                video_max_bitrate_kbps=video_max_bitrate_val,
            )
            process_priority = str(getattr(video_config, "ffmpeg_process_priority", "below_normal") or "below_normal")
            priority_popen_kwargs = ffmpeg_popen_kwargs_for_priority(process_priority)
            log_video_debug(
                self.app,
                "session_create_start",
                session_id=session_id,
                path=rel_path,
                audio_stream_index=audio_stream_index,
                subtitle_stream_index=subtitle_stream_index,
                subtitle_stroke_enabled=subtitle_stroke_enabled,
                subtitle_shadow_enabled=subtitle_shadow_enabled,
                start_time_seconds=start_time_seconds,
                force_video_transcode=force_video_transcode,
                force_audio_transcode=force_audio_transcode,
                video_mode=video_mode,
                video_mode_reason=video_mode_reason,
                audio_mode=audio_mode,
                audio_mode_reason=audio_mode_reason,
                evicted_session_id=evicted_session_id,
                playlist=str(phase0_playlist_path),
                multi_phase=multi_phase,
                command=command,
                ffmpeg_process_priority=process_priority,
                **log_fields_for_session(
                    force_subtitle_burn_in=bool(
                        force_subtitle_burn_in and (extra_video_filter is not None or multi_phase)
                    ),
                    burnin_mode=burnin_mode,
                    srt_name=burnin_srt_name,
                ),
            )
            try:
                process: subprocess.Popen[bytes] = subprocess.Popen(  # type: ignore[type-var]
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    cwd=session_dir,
                    **priority_popen_kwargs,
                )
            except FileNotFoundError as exc:
                shutil.rmtree(session_dir, ignore_errors=True)
                raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, f"ffmpeg was not found: {exc}") from exc

            untagged_input_url = _media_input_url(
                base_url,
                rel_path,
                local_path=local_path,
                backend_id=backend_id,
                pinned_backend_id=pinned_backend_id,
                pinned_version=pinned_version,
            )
            pin_ref_lock = threading.Lock()
            pin_refs = [0]

            def _make_pin_release_ref() -> Any | None:
                if not callable(release_loopback_pin):
                    return None
                with pin_ref_lock:
                    pin_refs[0] += 1
                released = [False]

                def _release() -> None:
                    should_call = False
                    with pin_ref_lock:
                        if released[0]:
                            return
                        released[0] = True
                        pin_refs[0] -= 1
                        should_call = pin_refs[0] <= 0
                    if should_call:
                        try:
                            release_loopback_pin()
                        except Exception:
                            pass

                return _release

            session_cleanup_callbacks: list[Any] = []
            session_pin_ref = _make_pin_release_ref()
            if session_pin_ref is not None:
                session_cleanup_callbacks.append(session_pin_ref)

            vod_encode_params: dict[str, Any] = {}
            if virtual_vod_active:
                vod_encode_params = {
                    "ffmpeg_exe": ffmpeg_exe,
                    "input_url": input_url,
                    "segment_base_url": segment_base_url,
                    "audio_stream_index": audio_stream_index,
                    "subtitle_stream_index": subtitle_stream_index,
                    "subtitle_stroke_enabled": subtitle_stroke_enabled,
                    "subtitle_shadow_enabled": subtitle_shadow_enabled,
                    "subtitle_background_enabled": subtitle_background_enabled,
                    "scaled_font_size": scaled_font_size,
                    "scaled_offset_px": scaled_offset_px,
                    "force_burnin_capable": vod_force_burnin_capable,
                    "burnin_cache_key": burnin_cache_key,
                    "burnin_extraction_url": burnin_extraction_url,
                    "copy_audio": (audio_mode == "audio_copy"),
                    "read_rate": read_rate_val,
                    "read_rate_initial_burst_seconds": burst_val,
                    "read_rate_catchup": catchup_val,
                    "threads": threads_val,
                    "filter_threads": filter_threads_val,
                    "video_preset": video_preset_val,
                    "video_crf": video_crf_val,
                    "video_max_bitrate_kbps": video_max_bitrate_val,
                    "priority_popen_kwargs": priority_popen_kwargs,
                }

            session = VideoHlsSession(
                session_id=session_id,
                rel_path=rel_path,
                file_size=(None if file_size is None else int(file_size)),
                session_dir=session_dir,
                playlist_path=playlist_path,
                process=process,
                command=command,
                created_at=time.time(),
                create_started_at=create_started_at,
                last_accessed_at=time.time(),
                client_id=str(client_id or ""),
                audio_stream_index=audio_stream_index,
                subtitle_stream_index=subtitle_stream_index,
                start_time_seconds=(effective_start_seconds if virtual_vod_active else start_time_seconds),
                video_mode=video_mode,
                video_mode_reason=video_mode_reason,
                audio_mode=audio_mode,
                audio_mode_reason=audio_mode_reason,
                backend_id=backend_id,
                pinned_backend_id=pinned_backend_id,
                pinned_version=pinned_version,
                source_version=(source_version or pinned_version),
                backend_fingerprint=backend_fingerprint,
                fallback_used=bool(fallback_used),
                is_local=(local_path is not None),
                rclone_target=rclone_target,
                duration_seconds=probe_duration_seconds,
                has_audio=probe_has_audio,
                tagged_input_url=input_url,
                untagged_input_url=untagged_input_url,
                multi_phase=multi_phase,
                phase_playlist_paths=([phase0_playlist_path] if multi_phase else []),
                phase_processes=([process] if (multi_phase or virtual_vod_active) else []),
                all_phases_complete=(not multi_phase),
                init_segment_name=phase0_init_name,
                burnin_cache_key=(burnin_cache_key if (multi_phase or vod_needs_bg_extract) else None),
                virtual_vod=virtual_vod_active,
                vod_segment_count=vod_segment_count,
                vod_segment_duration=HLS_SEGMENT_DURATION_SECONDS,
                vod_encoder_start_segment=vod_start_segment,
                vod_generation=0,
                vod_current_playlist_path=(phase0_playlist_path if virtual_vod_active else None),
                vod_encode_params=vod_encode_params,
                _cleanup_callbacks=session_cleanup_callbacks,
            )
            self._start_session_stderr_monitor(session)
            with self._lock:
                self._cleanup_expired_locked()
                self._pending_session_creations = max(0, self._pending_session_creations - 1)
                reservation_active = False
                client_stop_cancelled = (
                    bool(normalized_client_id)
                    and self._client_stop_generations.get(normalized_client_id, 0) != client_stop_generation
                )
                if normalized_client_id and transition_token is not None:
                    current_transition_token = self._client_transition_tokens.get(normalized_client_id, -1)
                    last_stop_token = self._client_stop_tokens.get(normalized_client_id, -1)
                    client_stop_cancelled = client_stop_cancelled or transition_token < current_transition_token
                    client_stop_cancelled = client_stop_cancelled or transition_token < last_stop_token
                if not client_stop_cancelled:
                    self._sessions[session_id] = session
                    self._active_session_id = session_id
            self._drain_deferred_session_stops()
            if client_stop_cancelled:
                self._stop_session_resources(session)
                raise BrowserError(HTTPStatus.CONFLICT, "Video session was stopped before it became ready.")
            if (multi_phase or vod_needs_bg_extract) and burnin_cache_key is not None and subtitle_stream_index is not None:
                self._start_burnin_full_extract(
                    session_id=session_id,
                    cache_key=burnin_cache_key,
                    ffmpeg_exe=ffmpeg_exe,
                    extraction_url=burnin_extraction_url,
                    subtitle_stream_index=int(subtitle_stream_index),
                    local_path=local_path,
                    local_stat_before=local_stat_before,
                    cleanup_callback=_make_pin_release_ref(),
                )
            if multi_phase and burnin_cache_key is not None and subtitle_stream_index is not None:
                self._start_multi_phase_controller(
                    session,
                    ffmpeg_exe=ffmpeg_exe,
                    input_url=input_url,
                    extraction_url=burnin_extraction_url,
                    segment_base_url=segment_base_url,
                    burnin_cache_key=burnin_cache_key,
                    subtitle_stream_index=int(subtitle_stream_index),
                    subtitle_stroke_enabled=subtitle_stroke_enabled,
                    subtitle_shadow_enabled=subtitle_shadow_enabled,
                    scaled_font_size=scaled_font_size,
                    scaled_offset_px=scaled_offset_px,
                    subtitle_background_enabled=subtitle_background_enabled,
                    audio_stream_index=audio_stream_index,
                    copy_audio=(audio_mode == "audio_copy"),
                    read_rate=read_rate_val,
                    read_rate_initial_burst_seconds=burst_val,
                    read_rate_catchup=catchup_val,
                    threads=threads_val,
                    filter_threads=filter_threads_val,
                    video_preset=video_preset_val,
                    video_crf=video_crf_val,
                    video_max_bitrate_kbps=video_max_bitrate_val,
                    priority_popen_kwargs=priority_popen_kwargs,
                )
            ready_timeout_seconds = (
                HLS_READY_TIMEOUT_BURN_IN_SECONDS
                if subtitle_stream_index is not None
                else HLS_READY_TIMEOUT_SECONDS
            )
            try:
                playlist_ready = self._wait_for_playlist(session, timeout_seconds=ready_timeout_seconds)
            except BrowserError:
                with self._lock:
                    self._remove_session_locked(session_id, reason="create_failed")
                self._drain_deferred_session_stops()
                raise
            if not playlist_ready:
                with self._lock:
                    self._remove_session_locked(session_id, reason="create_timeout")
                self._drain_deferred_session_stops()
                log_video_debug(self.app, "session_create_timeout", session_id=session_id, path=rel_path)
                raise BrowserError(HTTPStatus.BAD_GATEWAY, "ffmpeg did not produce an HLS playlist in time.")
            ready_elapsed_ms = round((time.monotonic() - session.create_started_at) * 1000, 3)
            log_video_debug(
                self.app,
                "session_create_ready",
                session_id=session_id,
                path=rel_path,
                playlist_bytes=session.playlist_path.stat().st_size if session.playlist_path.exists() else 0,
                elapsed_ms=ready_elapsed_ms,
            )
            return self._session_payload(session, ready_elapsed_ms=ready_elapsed_ms)
        finally:
            if reservation_active:
                with self._lock:
                    self._pending_session_creations = max(0, self._pending_session_creations - 1)
            self._drain_deferred_session_stops()

    def stop_session(
        self,
        session_id: str | None = None,
        *,
        client_id: str = "",
        transition_token: int | None = None,
    ) -> dict[str, object]:
        with self._lock:
            self._cleanup_expired_locked()
            normalized_client_id = str(client_id or "")
            current_transition_token = self._client_transition_tokens.get(normalized_client_id, -1)
            stale_transition = (
                bool(normalized_client_id)
                and transition_token is not None
                and transition_token < current_transition_token
            )
            if normalized_client_id and not stale_transition:
                if transition_token is not None:
                    self._client_transition_tokens[normalized_client_id] = max(
                        current_transition_token,
                        transition_token,
                    )
                    self._client_stop_tokens[normalized_client_id] = max(
                        self._client_stop_tokens.get(normalized_client_id, -1),
                        transition_token,
                    )
                # An exact-session cleanup must not invalidate an unrelated
                # create that is already in flight. A stale response from an
                # older transition can arrive after the newer create starts;
                # its session id is safe to remove, but its missing token must
                # not become a client-wide cancellation generation. Stops
                # carrying the current transition token still cancel pending
                # work for that transition (for example pagehide cleanup).
                if not session_id or transition_token is not None:
                    self._client_stop_generations[normalized_client_id] = (
                        self._client_stop_generations.get(normalized_client_id, 0) + 1
                    )
            if session_id:
                session = self._get_session_locked(session_id)
                sessions = [session] if session is not None else []
            elif normalized_client_id and not stale_transition:
                sessions = [
                    session
                    for session in self._sessions.values()
                    if session.client_id == normalized_client_id
                ]
            else:
                sessions = []
            if not sessions:
                result = {"status": "ok", "stopped": False}
            else:
                for session in sessions:
                    self._remove_session_locked(session.session_id, reason="stopped")
                result = {"status": "ok", "stopped": True}
        self._drain_deferred_session_stops()
        return result

    def session_asset(self, session_id: str, name: str) -> tuple[Path, str]:
        asset_error: BrowserError | None = None
        with self._lock:
            self._cleanup_expired_locked()
            session = self._get_session_locked(session_id)
            if session is None:
                missing_payload = self._session_missing_payload_locked(session_id)
                log_video_debug(
                    self.app,
                    "asset_missing_session",
                    session_id=session_id,
                    name=name,
                    session_state=missing_payload["session_state"],
                    session_state_message=missing_payload["session_state_message"],
                )
                asset_error = BrowserError(
                    HTTPStatus.NOT_FOUND,
                    str(missing_payload["session_state_message"]),
                    details={
                        "error_code": "session_missing",
                        **missing_payload,
                    },
                )
            asset_name = _safe_session_asset_name(name)
            asset_path = (
                (session.session_dir / asset_name).resolve()
                if session is not None
                else Path()
            )
            try:
                if session is not None:
                    asset_path.relative_to(session.session_dir.resolve())
            except ValueError:
                log_video_debug(self.app, "asset_bad_path", session_id=session_id, name=name)
                asset_error = BrowserError(HTTPStatus.NOT_FOUND, "Video session asset not found.")
        self._drain_deferred_session_stops()
        if asset_error is not None:
            raise asset_error
        assert session is not None
        existed_initially = asset_path.is_file()
        wait_started = time.monotonic()
        if session.virtual_vod:
            vod_seg_idx = parse_virtual_vod_segment_index(asset_path.name)
            if vod_seg_idx is None:
                raise BrowserError(HTTPStatus.NOT_FOUND, "Video session asset not found.")
            if vod_seg_idx < 0 or vod_seg_idx >= session.vod_segment_count:
                raise BrowserError(HTTPStatus.NOT_FOUND, "Video session segment out of range.")
            if not self._ensure_virtual_vod_segment(session, vod_seg_idx, asset_path):
                wait_ms = round((time.monotonic() - wait_started) * 1000, 3)
                log_video_debug(
                    self.app,
                    "vod_asset_missing_after_wait",
                    session_id=session_id,
                    name=asset_path.name,
                    seg_idx=vod_seg_idx,
                    existed_initially=existed_initially,
                    wait_ms=wait_ms,
                    process_returncode=session.process.poll(),
                )
                raise BrowserError(HTTPStatus.NOT_FOUND, "Video session asset not found.")
        elif not self._wait_for_asset(session, asset_path):
            wait_ms = round((time.monotonic() - wait_started) * 1000, 3)
            log_video_debug(
                self.app,
                "asset_missing_after_wait",
                session_id=session_id,
                name=asset_path.name,
                existed_initially=existed_initially,
                wait_ms=wait_ms,
                process_returncode=session.process.poll(),
            )
            raise BrowserError(HTTPStatus.NOT_FOUND, "Video session asset not found.")
        wait_ms = round((time.monotonic() - wait_started) * 1000, 3)
        with self._lock:
            if self._get_session_locked(session.session_id) is not session:
                missing_payload = self._session_missing_payload_locked(session_id)
                log_video_debug(
                    self.app,
                    "asset_session_replaced",
                    session_id=session_id,
                    name=asset_path.name,
                    session_state=missing_payload["session_state"],
                    session_state_message=missing_payload["session_state_message"],
                )
                raise BrowserError(
                    HTTPStatus.NOT_FOUND,
                    str(missing_payload["session_state_message"]),
                    details={
                        "error_code": "session_missing",
                        **missing_payload,
                    },
                )
            session.touch()
            self._active_session_id = session.session_id
        content_type = _session_asset_content_type(asset_path.name)
        if asset_path.suffix.casefold() == ".m3u8" or not existed_initially or wait_ms >= 1:
            playlist_info = _playlist_info(asset_path) if asset_path.suffix.casefold() == ".m3u8" else {}
            try:
                asset_bytes = asset_path.stat().st_size
            except OSError:
                asset_bytes = None
            log_video_debug(
                self.app,
                "asset_served",
                session_id=session_id,
                name=asset_path.name,
                bytes=asset_bytes,
                content_type=content_type,
                existed_initially=existed_initially,
                wait_ms=wait_ms,
                source_start_seconds=session.start_time_seconds,
                **playlist_info,
            )
        return asset_path, content_type

    def session_status_payload(self, session_id: str | None = None) -> dict[str, object]:
        with self._lock:
            self._cleanup_expired_locked()
            active_session = self._active_session_locked()
            active_sessions = self._session_summaries_locked(session_id)
            if session_id:
                active_session_payload = active_sessions[0] if active_sessions else None
            else:
                active_session_payload = (
                    self._session_summary_payload(active_session)
                    if active_session is not None
                    else None
                )
            payload = {
                "active_session": active_session_payload,
                "active_sessions": active_sessions,
                "session_count": len(active_sessions),
            }
        self._drain_deferred_session_stops()
        return payload

    def tagged_input_session(self, session_id: str | None, rel_path: str) -> VideoHlsSession | None:
        matched_session, _reason = self.tagged_input_session_status(session_id, rel_path)
        return matched_session

    def tagged_input_file_metadata(
        self,
        session_id: str | None,
        rel_path: str,
        *,
        expected_pinned_version: str | None = None,
    ) -> tuple[TaggedInputFileMetadata | None, str]:
        normalized_session_id = str(session_id or "").strip()
        if not normalized_session_id:
            return None, "untagged"
        normalized_rel_path = clean_rel_path(rel_path)
        with self._lock:
            self._cleanup_expired_locked()
            session = self._get_session_locked(normalized_session_id)
            if session is None:
                log_video_debug(
                    self.app,
                    "tagged_input_session_miss",
                    session_id=normalized_session_id,
                    rel_path=normalized_rel_path,
                    reason="session_missing",
                )
                metadata = None
                reason = "session_missing"
            elif clean_rel_path(session.rel_path) != normalized_rel_path:
                log_video_debug(
                    self.app,
                    "tagged_input_session_miss",
                    session_id=normalized_session_id,
                    rel_path=normalized_rel_path,
                    active_rel_path=clean_rel_path(session.rel_path),
                    reason="path_mismatch",
                )
                metadata = None
                reason = "path_mismatch"
            elif (
                expected_pinned_version is not None
                and session.pinned_version is not None
                and expected_pinned_version != session.pinned_version
            ):
                log_video_debug(
                    self.app,
                    "tagged_input_session_miss",
                    session_id=normalized_session_id,
                    rel_path=normalized_rel_path,
                    reason="pinned_version_mismatch",
                )
                metadata = None
                reason = "pinned_version_mismatch"
            elif session.file_size is None:
                log_video_debug(
                    self.app,
                    "tagged_input_session_miss",
                    session_id=normalized_session_id,
                    rel_path=normalized_rel_path,
                    reason="metadata_missing",
                )
                metadata = None
                reason = "metadata_missing"
            else:
                session.touch()
                self._active_session_id = session.session_id
                canonical_rel_path = clean_rel_path(session.rel_path)
                log_video_debug(
                    self.app,
                    "tagged_input_session_match",
                    session_id=normalized_session_id,
                    rel_path=canonical_rel_path,
                )
                metadata = TaggedInputFileMetadata(
                    session_id=session.session_id,
                    rel_path=canonical_rel_path,
                    file_size=int(session.file_size),
                    session=session,
                )
                reason = "matched"
        self._drain_deferred_session_stops()
        return metadata, reason

    def tagged_input_session_status(self, session_id: str | None, rel_path: str) -> tuple[VideoHlsSession | None, str]:
        metadata, reason = self.tagged_input_file_metadata(session_id, rel_path)
        return (None if metadata is None else metadata.session), reason

    def tagged_input_throttle_decision(self, session_id: str | None, rel_path: str) -> VideoInputThrottleDecision:
        normalized_session_id = str(session_id or "").strip()
        if not normalized_session_id:
            return VideoInputThrottleDecision(cancel=False, throttle_mode="untagged")
        normalized_rel_path = clean_rel_path(rel_path)
        with self._lock:
            self._cleanup_expired_locked()
            session = self._get_session_locked(normalized_session_id)
            if session is None:
                decision = VideoInputThrottleDecision(cancel=True, throttle_mode="session_missing")
            elif clean_rel_path(session.rel_path) != normalized_rel_path:
                decision = VideoInputThrottleDecision(cancel=True, throttle_mode="path_mismatch")
            else:
                reported_playback_seconds = session.reported_playback_seconds
                ahead_seconds = None
                if reported_playback_seconds is not None:
                    if session.virtual_vod:
                        encoder_start_sec = float(session.vod_encoder_start_segment) * float(session.vod_segment_duration)
                        if float(reported_playback_seconds) < (encoder_start_sec - 15.0):
                            ahead_seconds = 0.0
                        else:
                            ahead_seconds = max(
                                0.0,
                                self._encoded_media_end_seconds(session) - float(reported_playback_seconds),
                            )
                    else:
                        ahead_seconds = max(
                            0.0,
                            session.start_time_seconds
                            + self._encoded_media_end_seconds(session)
                            - float(reported_playback_seconds),
                        )
                decision = self._backpressure_decision_for_session(session, ahead_seconds=ahead_seconds)
        self._drain_deferred_session_stops()
        return decision

    def update_session_progress(
        self,
        *,
        session_id: str,
        playback_seconds: float,
        media_seconds: float | None = None,
        playback_state: str,
        playback_sync_token: int | None = None,
        client_id: str = "",
    ) -> dict[str, object]:
        updated_at = time.time()
        with self._lock:
            self._cleanup_expired_locked()
            session = self._get_session_locked(session_id)
            if session is None:
                active_session = self._active_session_locked()
                missing_payload = self._session_missing_payload_locked(session_id)
                payload = {
                    "status": "ok",
                    "updated": False,
                    "stale": True,
                    "session_id": session_id,
                    "session_state": missing_payload["session_state"],
                    "session_state_message": missing_payload["session_state_message"],
                    "stale_reason": missing_payload["session_state"],
                    "active_session_id": active_session.session_id if active_session is not None else None,
                }
            else:
                session.reported_playback_seconds = float(playback_seconds)
                session.reported_media_seconds = None if media_seconds is None else float(media_seconds)
                session.reported_playback_state = str(playback_state or "unknown")
                session.reported_playback_updated_at = updated_at
                session.reported_playback_sync_token = playback_sync_token
                session.touch()
                self._active_session_id = session.session_id
                playback_payload = self._session_playback_payload(session)
                payload = {
                    "status": "ok",
                    "updated": True,
                    "stale": False,
                    "session_id": session_id,
                    "client_playback": playback_payload,
                }
        self._drain_deferred_session_stops()
        if not payload.get("updated"):
            return payload
        log_video_debug(
            self.app,
            "session_progress_update",
            session_id=session_id,
            client_id=str(client_id or ""),
            playback_seconds=float(playback_seconds),
            media_seconds=media_seconds,
            playback_state=str(playback_state or "unknown"),
            playback_sync_token=playback_sync_token,
        )
        return payload

    def _vod_current_head_segment(self, session: VideoHlsSession) -> int:
        playlist = session.vod_current_playlist_path
        if playlist is not None and playlist.is_file():
            names = _playlist_segment_names(playlist)
            for name in reversed(names):
                idx = parse_virtual_vod_segment_index(name)
                if idx is not None:
                    return idx
        # Fallback: scan contiguously from vod_encoder_start_segment
        head = session.vod_encoder_start_segment - 1
        idx = session.vod_encoder_start_segment
        while idx < session.vod_segment_count:
            if (session.session_dir / (HLS_VOD_SEGMENT_PATTERN % idx)).is_file():
                head = idx
                idx += 1
            else:
                break
        return head

    def _ensure_virtual_vod_segment(
        self,
        session: VideoHlsSession,
        seg_idx: int,
        asset_path: Path,
    ) -> bool:
        if asset_path.is_file():
            return True
        if session.stop_event.is_set():
            return False

        expected_gen = 0
        with session._vod_lock:
            if asset_path.is_file():
                return True
            if session.stop_event.is_set():
                return False
            proc_alive = session.process.poll() is None
            head_seg = self._vod_current_head_segment(session)
            max_wait_seg = max(session.vod_encoder_start_segment, head_seg) + HLS_VOD_WAIT_AHEAD_SEGMENTS
            if proc_alive and session.vod_encoder_start_segment <= seg_idx <= max_wait_seg:
                expected_gen = session.vod_generation
            else:
                # Restart FFmpeg on-demand at seg_idx with exact MPEG-TS timestamp alignment.
                old_proc = session.process
                if old_proc is not None and old_proc.poll() is None:
                    _kill_process_tree(old_proc)
                    try:
                        old_proc.wait(timeout=2)
                    except Exception:
                        pass
                if old_proc is not None and old_proc.stderr is not None:
                    try:
                        old_proc.stderr.close()
                    except OSError:
                        pass
                session.vod_generation += 1
                gen = session.vod_generation
                session.vod_encoder_start_segment = seg_idx
                seek_time = round(float(seg_idx) * float(session.vod_segment_duration), 6)
                gen_playlist = session.session_dir / f"vod_gen_{gen}.m3u8"
                params = session.vod_encode_params
                extra_video_filter: str | None = None
                text_burnin_dropped = False
                duration_limit_seconds: float | None = None
                if params.get("force_burnin_capable") and params.get("burnin_cache_key"):
                    from .video_burnin import extract_subtitle_window_to_srt

                    cached_bytes = _subtitle_cache_store(self.app).read_bytes(
                        str(params["burnin_cache_key"]),
                        suffix=".srt",
                    )
                    if cached_bytes is not None:
                        raw_srt = cached_bytes.decode("utf-8", errors="replace")
                        extra_video_filter, _, _ = self._materialize_burnin_filter(
                            raw_srt,
                            session_dir=session.session_dir,
                            target_stem=f"burnin_g{gen}",
                            start_time_seconds=seek_time,
                            stroke_enabled=bool(params.get("subtitle_stroke_enabled", True)),
                            shadow_enabled=bool(params.get("subtitle_shadow_enabled", True)),
                            scaled_font_size=params.get("scaled_font_size"),
                            scaled_offset_px=params.get("scaled_offset_px"),
                            background_enabled=bool(params.get("subtitle_background_enabled", False)),
                        )
                        if extra_video_filter is None:
                            text_burnin_dropped = True
                    else:
                        duration_limit_seconds = VIDEO_BURNIN_PHASE1_WINDOW_SECONDS
                        win_start = max(0.0, seek_time - VIDEO_BURNIN_WINDOW_LEAD_SECONDS)
                        win_end = seek_time + VIDEO_BURNIN_PHASE1_WINDOW_SECONDS + VIDEO_BURNIN_WINDOW_TAIL_SECONDS
                        win_srt_path = session.session_dir / f"burnin_g{gen}_raw.srt"
                        extracted_ok = extract_subtitle_window_to_srt(
                            params["ffmpeg_exe"],
                            str(params.get("burnin_extraction_url") or ""),
                            win_srt_path,
                            subtitle_stream_index=int(params["subtitle_stream_index"]),
                            start_time_seconds=win_start,
                            end_time_seconds=win_end,
                        )
                        if extracted_ok:
                            raw_win = win_srt_path.read_text(encoding="utf-8", errors="replace")
                            extra_video_filter, _, _ = self._materialize_burnin_filter(
                                raw_win,
                                session_dir=session.session_dir,
                                target_stem=f"burnin_g{gen}",
                                start_time_seconds=seek_time,
                                stroke_enabled=bool(params.get("subtitle_stroke_enabled", True)),
                                shadow_enabled=bool(params.get("subtitle_shadow_enabled", True)),
                                scaled_font_size=params.get("scaled_font_size"),
                                scaled_offset_px=params.get("scaled_offset_px"),
                                background_enabled=bool(params.get("subtitle_background_enabled", False)),
                            )
                        try:
                            win_srt_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        if extra_video_filter is None:
                            text_burnin_dropped = True

                new_cmd = build_ffmpeg_hls_command(
                    params["ffmpeg_exe"],
                    str(params["input_url"]),
                    gen_playlist,
                    segment_base_url=str(params["segment_base_url"]),
                    audio_stream_index=params.get("audio_stream_index"),
                    subtitle_stream_index=params.get("subtitle_stream_index"),
                    subtitle_stroke_enabled=bool(params.get("subtitle_stroke_enabled", True)),
                    subtitle_shadow_enabled=bool(params.get("subtitle_shadow_enabled", True)),
                    start_time_seconds=seek_time,
                    duration_limit_seconds=duration_limit_seconds,
                    segment_filename_pattern=HLS_VOD_SEGMENT_PATTERN,
                    segment_type="mpegts",
                    start_number=seg_idx,
                    output_ts_offset_seconds=(seek_time if seek_time > 0 else None),
                    read_rate=float(params.get("read_rate") or 0.0),
                    read_rate_initial_burst_seconds=float(params.get("read_rate_initial_burst_seconds") or 0.0),
                    read_rate_catchup=float(params.get("read_rate_catchup") or 0.0),
                    threads=int(params.get("threads") or 0),
                    filter_threads=int(params.get("filter_threads") or 0),
                    copy_video=False,
                    copy_audio=bool(params.get("copy_audio", False)),
                    extra_video_filter=extra_video_filter,
                    burn_in_subtitles=not text_burnin_dropped,
                    video_preset=str(params.get("video_preset") or "superfast"),
                    video_crf=int(params.get("video_crf") or 23),
                    video_max_bitrate_kbps=int(params.get("video_max_bitrate_kbps") or 0),
                )
                new_proc: subprocess.Popen[bytes] = subprocess.Popen(  # type: ignore[type-var]
                    new_cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    cwd=session.session_dir,
                    **(params.get("priority_popen_kwargs") or {}),
                )
                session.process = new_proc
                session.command = new_cmd
                session.vod_current_playlist_path = gen_playlist
                with session._phase_lock:
                    session.phase_processes.append(new_proc)
                self._start_session_stderr_monitor(session, process=new_proc)
                expected_gen = gen
                log_video_debug(
                    self.app,
                    "vod_encoder_restarted",
                    session_id=session.session_id,
                    seg_idx=seg_idx,
                    seek_time_seconds=seek_time,
                    vod_generation=gen,
                    duration_limit_seconds=duration_limit_seconds,
                )

        deadline = time.monotonic() + HLS_ASSET_READY_TIMEOUT_PROCESS_ALIVE_SECONDS
        while time.monotonic() < deadline:
            if asset_path.is_file():
                return True
            if session.stop_event.is_set() or session.vod_generation != expected_gen:
                return asset_path.is_file()
            with self._lock:
                if self._get_session_locked(session.session_id) is not session:
                    return False
            if session.process.poll() is not None and not _hls_asset_temp_path(asset_path).is_file():
                return asset_path.is_file()
            time.sleep(0.05)
        return asset_path.is_file()

    def _vod_encoded_ranges(self, session: VideoHlsSession) -> list[dict[str, float]]:
        indices: list[int] = []
        try:
            for entry in session.session_dir.iterdir():
                if not entry.is_file():
                    continue
                idx = parse_virtual_vod_segment_index(entry.name)
                if idx is not None and 0 <= idx < session.vod_segment_count:
                    indices.append(idx)
        except OSError:
            return []
        if not indices:
            return []
        indices.sort()
        seg_dur = float(session.vod_segment_duration or HLS_SEGMENT_DURATION_SECONDS)
        max_dur = float(session.duration_seconds) if session.duration_seconds is not None and float(session.duration_seconds) > 0 else None
        ranges: list[dict[str, float]] = []
        run_start = indices[0]
        run_end = indices[0]
        for idx in indices[1:]:
            if idx == run_end + 1:
                run_end = idx
            else:
                start_sec = round(run_start * seg_dur, 3)
                end_sec = round((run_end + 1) * seg_dur, 3)
                if max_dur is not None:
                    end_sec = round(min(max_dur, end_sec), 3)
                ranges.append({"start": start_sec, "end": end_sec})
                run_start = idx
                run_end = idx
        start_sec = round(run_start * seg_dur, 3)
        end_sec = round((run_end + 1) * seg_dur, 3)
        if max_dur is not None:
            end_sec = round(min(max_dur, end_sec), 3)
        ranges.append({"start": start_sec, "end": end_sec})
        return ranges

    def _vod_active_encoded_range(self, session: VideoHlsSession) -> tuple[float, float]:
        seg_dur = float(session.vod_segment_duration or HLS_SEGMENT_DURATION_SECONDS)
        start_idx = max(0, int(session.vod_encoder_start_segment))
        start_sec = round(start_idx * seg_dur, 3)
        head_seg = self._vod_current_head_segment(session)
        if head_seg < start_idx:
            return start_sec, start_sec
        end_sec = round((head_seg + 1) * seg_dur, 3)
        if session.duration_seconds is not None and float(session.duration_seconds) > 0:
            end_sec = round(min(float(session.duration_seconds), end_sec), 3)
        return start_sec, max(start_sec, end_sec)

    def _encoded_media_end_seconds(self, session: VideoHlsSession) -> float:
        if session.virtual_vod:
            _active_start, active_end = self._vod_active_encoded_range(session)
            return active_end
        if session.multi_phase:
            from .video_burnin import parse_hls_phase_playlist

            with session._phase_lock:
                phase_paths = list(session.phase_playlist_paths)
            total = 0.0
            for path in phase_paths:
                try:
                    parsed = parse_hls_phase_playlist(path.read_text(encoding="utf-8"))
                    total += float(parsed.get("total_duration") or 0.0)
                except OSError:
                    continue
            return round(total, 3)
        if not session.playlist_path.is_file():
            return 0.0
        pinfo = _playlist_info(session.playlist_path)
        edge = float(pinfo.get("playlist_edge_seconds") or 0.0)
        if edge > 0.0:
            return edge
        segment_count = len(_playlist_segment_names(session.playlist_path))
        if segment_count <= 0:
            return 0.0
        return segment_count * HLS_SEGMENT_DURATION_SECONDS

    def _backpressure_thresholds(self) -> tuple[float, float, float, float]:
        video_config = getattr(self.app, "video_tools_config", None)
        low = float(getattr(video_config, "backpressure_low_water_seconds", 45.0) or 0.0)
        medium = float(getattr(video_config, "backpressure_medium_water_seconds", 120.0) or 0.0)
        high = float(getattr(video_config, "backpressure_high_water_seconds", 300.0) or 0.0)
        maximum = float(getattr(video_config, "backpressure_max_water_seconds", 600.0) or 0.0)
        low = max(0.0, low)
        medium = max(low, medium)
        high = max(medium, high)
        maximum = max(high, maximum)
        return low, medium, high, maximum

    def _backpressure_decision_for_session(
        self,
        session: VideoHlsSession,
        *,
        ahead_seconds: float | None,
    ) -> VideoInputThrottleDecision:
        if session.media_error_detected:
            return VideoInputThrottleDecision(cancel=False, throttle_mode="unthrottled", ahead_seconds=ahead_seconds)
        if ahead_seconds is None:
            return VideoInputThrottleDecision(cancel=False, throttle_mode="unthrottled", ahead_seconds=None)
        low, medium, high, maximum = self._backpressure_thresholds()
        playback_state = str(session.reported_playback_state or "unknown").strip().casefold()
        paused = playback_state == "paused"
        if ahead_seconds < low:
            return VideoInputThrottleDecision(cancel=False, throttle_mode="unthrottled", ahead_seconds=ahead_seconds)
        if ahead_seconds >= maximum:
            return VideoInputThrottleDecision(
                cancel=False,
                sleep_seconds=VIDEO_BACKPRESSURE_PAUSE_SLEEP_SECONDS,
                throttle_mode="pause_input",
                ahead_seconds=ahead_seconds,
            )
        if ahead_seconds >= high:
            if paused:
                return VideoInputThrottleDecision(
                    cancel=False,
                    sleep_seconds=VIDEO_BACKPRESSURE_PAUSE_SLEEP_SECONDS,
                    throttle_mode="pause_input",
                    ahead_seconds=ahead_seconds,
                )
            return VideoInputThrottleDecision(
                cancel=False,
                sleep_seconds=VIDEO_BACKPRESSURE_HEAVY_SLEEP_SECONDS,
                throttle_mode="heavy_throttle",
                ahead_seconds=ahead_seconds,
            )
        if ahead_seconds >= medium:
            if paused:
                return VideoInputThrottleDecision(
                    cancel=False,
                    sleep_seconds=VIDEO_BACKPRESSURE_HEAVY_SLEEP_SECONDS,
                    throttle_mode="heavy_throttle",
                    ahead_seconds=ahead_seconds,
                )
            return VideoInputThrottleDecision(
                cancel=False,
                sleep_seconds=VIDEO_BACKPRESSURE_SLOW_SLEEP_SECONDS,
                throttle_mode="slow_background",
                ahead_seconds=ahead_seconds,
            )
        if paused:
            return VideoInputThrottleDecision(
                cancel=False,
                sleep_seconds=VIDEO_BACKPRESSURE_SLOW_SLEEP_SECONDS,
                throttle_mode="slow_background",
                ahead_seconds=ahead_seconds,
            )
        return VideoInputThrottleDecision(
            cancel=False,
            sleep_seconds=VIDEO_BACKPRESSURE_STEADY_SLEEP_SECONDS,
            throttle_mode="steady_background",
            ahead_seconds=ahead_seconds,
        )

    def _session_payload(
        self,
        session: VideoHlsSession,
        *,
        ready_elapsed_ms: float | None = None,
    ) -> dict[str, object]:
        if ready_elapsed_ms is None:
            ready_elapsed_ms = round((time.monotonic() - session.create_started_at) * 1000, 3)
        payload: dict[str, object] = {
            "status": "ok",
            "session_id": session.session_id,
            "path": session.rel_path,
            "client_id": session.client_id,
            "playlist_name": session.playlist_path.name,
            "playlist_url": "/video/endpoints/session/file?"
            + urlencode({"id": session.session_id, "name": session.playlist_path.name}),
            "asset_root": "/video/endpoints/session/file?id=" + session.session_id + "&name=",
            "audio_stream_index": session.audio_stream_index,
            "subtitle_stream_index": session.subtitle_stream_index,
            "start_time_seconds": session.start_time_seconds,
            "video_mode": session.video_mode,
            "video_mode_reason": session.video_mode_reason,
            "audio_mode": session.audio_mode,
            "audio_mode_reason": session.audio_mode_reason,
            "encoded_media_end_seconds": self._encoded_media_end_seconds(session),
            "hls_segment_duration_seconds": HLS_SEGMENT_DURATION_SECONDS,
            "session_create_elapsed_ms": ready_elapsed_ms,
            "ffmpeg_pid": getattr(session.process, "pid", None),
            "client_playback": self._session_playback_payload(session),
        }
        if session.backend_id:
            payload["backend"] = session.backend_id
        if session.pinned_backend_id:
            payload["pinned_backend"] = session.pinned_backend_id
            payload["resolved_backend_id"] = session.pinned_backend_id
        elif session.backend_id:
            payload["resolved_backend_id"] = session.backend_id
        if session.pinned_version:
            payload["pinned_version"] = session.pinned_version
            payload["source_version"] = session.pinned_version
        payload["source"] = "local" if session.is_local else "remote"
        payload["fallback_used"] = bool(session.fallback_used)
        if session.virtual_vod:
            active_start, active_end = self._vod_active_encoded_range(session)
            payload["virtual_vod"] = True
            payload["vod_segment_count"] = session.vod_segment_count
            payload["vod_segment_duration_seconds"] = session.vod_segment_duration
            payload["encoded_media_start_seconds"] = active_start
            payload["encoded_media_end_seconds"] = active_end
            payload["encoded_ranges"] = self._vod_encoded_ranges(session)
            if session.duration_seconds is not None:
                payload["duration_seconds"] = session.duration_seconds
        media_error = session.media_error_payload()
        if media_error is not None:
            payload["media_error"] = media_error
        return payload

    def _session_summary_payload(self, session: VideoHlsSession) -> dict[str, object]:
        payload = self._session_payload(session)
        payload["created_at"] = _format_video_timestamp(session.created_at)
        payload["created_at_unix_ms"] = int(round(session.created_at * 1000))
        payload["last_accessed_at"] = _format_video_timestamp(session.last_accessed_at)
        payload["last_accessed_at_unix_ms"] = int(round(session.last_accessed_at * 1000))
        payload["state"] = "active" if session.process.poll() is None else "stopped"
        return payload

    def _session_playback_payload(self, session: VideoHlsSession) -> dict[str, object]:
        updated_at = session.reported_playback_updated_at
        return {
            "reported_seconds": session.reported_playback_seconds,
            "media_seconds": session.reported_media_seconds,
            "state": session.reported_playback_state,
            "reported_at": _format_video_timestamp(updated_at),
            "reported_at_unix_ms": int(round(updated_at * 1000)) if updated_at is not None else None,
            "playback_sync_token": session.reported_playback_sync_token,
            "client_id": session.client_id,
        }

    def _start_session_stderr_monitor(
        self,
        session: VideoHlsSession,
        *,
        process: subprocess.Popen[bytes] | None = None,
    ) -> None:
        target_proc = process if process is not None else session.process
        stderr_stream = getattr(target_proc, "stderr", None)
        if stderr_stream is None:
            return

        def _monitor() -> None:
            try:
                while True:
                    raw = stderr_stream.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
                    cleaned = line.strip()
                    if not cleaned:
                        continue
                    session.append_stderr_line(cleaned)
                    reason = classify_ffmpeg_media_error(cleaned)
                    if reason is not None:
                        should_probe = False
                        with session._stderr_lock:
                            if not session.media_error_detected:
                                session.media_error_detected = True
                                session.media_error_reason = reason
                                session.media_error_message = cleaned
                                session.media_error_premature_eof = (reason == "premature_eof")
                            if not session._media_error_probe_started:
                                session._media_error_probe_started = True
                                should_probe = True
                        if should_probe:
                            encoded_edge_at_error = session.start_time_seconds + self._encoded_media_end_seconds(session)
                            self._start_media_error_recovery_probe(
                                session,
                                encoded_edge_hint=encoded_edge_at_error,
                            )
            except Exception:
                return

        thread = threading.Thread(
            target=_monitor,
            daemon=True,
            name=f"video-stderr-{session.session_id[:8]}",
        )
        thread.start()

    def _start_media_error_recovery_probe(
        self,
        session: VideoHlsSession,
        *,
        encoded_edge_hint: float | None = None,
    ) -> None:
        video_config = getattr(self.app, "video_tools_config", None)
        ffprobe_exe = getattr(video_config, "ffprobe_exe", None)
        probe_input_url = session.tagged_input_url or session.untagged_input_url
        if ffprobe_exe is None or not probe_input_url:
            with session._stderr_lock:
                session.media_error_at_seconds = round(
                    session.start_time_seconds + self._encoded_media_end_seconds(session),
                    3,
                )
                session.media_error_resolved = True
            return

        def _set_probe_proc(proc: subprocess.Popen[bytes] | None) -> None:
            with session._stderr_lock:
                session._recovery_probe_proc = proc

        def _probe_worker() -> None:
            try:
                if (
                    session.reported_playback_seconds is not None
                    and session.reported_playback_seconds >= session.start_time_seconds
                ):
                    hint_seconds = float(session.reported_playback_seconds)
                else:
                    hint_seconds = float(session.start_time_seconds)
                current_encoded_edge = session.start_time_seconds + self._encoded_media_end_seconds(session)
                encoded_edge_global = (
                    float(encoded_edge_hint)
                    if (encoded_edge_hint is not None and encoded_edge_hint > session.start_time_seconds)
                    else current_encoded_edge
                )

                def _run_probe(after_sec: float, search_ahead_sec: float) -> dict[str, object]:
                    res = find_next_playable_timestamp(
                        ffprobe_exe,
                        probe_input_url,
                        after_seconds=after_sec,
                        duration_seconds=session.duration_seconds,
                        has_audio=session.has_audio,
                        max_search_ahead_seconds=search_ahead_sec,
                        on_process=_set_probe_proc,
                    )
                    if res.get("reason") == "probe_error" and not session.stop_event.is_set():
                        # One brief retry on transient transport/HTTP failure.
                        time.sleep(0.2)
                        res = find_next_playable_timestamp(
                            ffprobe_exe,
                            probe_input_url,
                            after_seconds=after_sec,
                            duration_seconds=session.duration_seconds,
                            has_audio=session.has_audio,
                            max_search_ahead_seconds=search_ahead_sec,
                            on_process=_set_probe_proc,
                        )
                    return res

                # When stream-copy/fast encoding hit a corrupt cluster far ahead of
                # playback, probe near the encoded edge first so we avoid streaming
                # tens of minutes of clean media over the remote link.
                result: dict[str, object] | None = None
                if encoded_edge_global > (hint_seconds + 35.0):
                    edge_start = max(hint_seconds, encoded_edge_global - 35.0)
                    edge_result = _run_probe(edge_start, 75.0)
                    if edge_result.get("reason") != "no_media_error_found":
                        result = edge_result
                if result is None:
                    search_ahead = max(45.0, (max(encoded_edge_global, current_encoded_edge) - hint_seconds) + 30.0)
                    result = _run_probe(hint_seconds, search_ahead)
                if (
                    result.get("reason") == "no_media_error_found"
                    and not result.get("premature_eof")
                    and result.get("resume_at_seconds") is None
                    and session.media_error_reason == "corrupt_decode_error"
                ):
                    kf_after = (
                        max(hint_seconds, encoded_edge_global - 35.0)
                        if encoded_edge_global > (hint_seconds + 35.0)
                        else hint_seconds
                    )
                    kf_result = _find_next_decodable_keyframe_timestamp(
                        ffprobe_exe,
                        probe_input_url,
                        after_seconds=kf_after,
                        duration_seconds=session.duration_seconds,
                        on_process=_set_probe_proc,
                    )
                    if kf_result.get("resume_at_seconds") is not None or kf_result.get("premature_eof"):
                        result = kf_result
                if (
                    result.get("reason") in {"no_media_error_found", "probe_error"}
                    and not result.get("premature_eof")
                    and result.get("resume_at_seconds") is None
                ):
                    with session._stderr_lock:
                        session.media_error_detected = False
                        session.media_error_resolved = False
                        session.media_error_reason = ""
                        session.media_error_message = ""
                        session.media_error_at_seconds = None
                        session.media_error_resume_seconds = None
                        session.media_error_premature_eof = False
                        session._media_error_probe_started = False
                    log_video_debug(
                        self.app,
                        "session_media_error_non_fatal_cleared",
                        session_id=session.session_id,
                        path=session.rel_path,
                        after_seconds=hint_seconds,
                        probe_reason=str(result.get("reason") or ""),
                    )
                    return
                with session._stderr_lock:
                    session.media_error_at_seconds = (
                        float(result["error_at_seconds"])
                        if result.get("error_at_seconds") is not None
                        else round(hint_seconds, 3)
                    )
                    resume_val = result.get("resume_at_seconds")
                    session.media_error_resume_seconds = (
                        float(resume_val) if resume_val is not None else None
                    )
                    session.media_error_premature_eof = bool(result.get("premature_eof"))
                    if result.get("reason"):
                        session.media_error_reason = str(result["reason"])
                    session.media_error_resolved = True
                log_video_debug(
                    self.app,
                    "session_media_error_resolved",
                    session_id=session.session_id,
                    path=session.rel_path,
                    error_at_seconds=session.media_error_at_seconds,
                    resume_at_seconds=session.media_error_resume_seconds,
                    premature_eof=session.media_error_premature_eof,
                    reason=session.media_error_reason,
                )
            except Exception as exc:
                with session._stderr_lock:
                    if session.media_error_at_seconds is None:
                        session.media_error_at_seconds = round(
                            session.start_time_seconds + self._encoded_media_end_seconds(session),
                            3,
                        )
                    session.media_error_resolved = True
                log_video_debug(
                    self.app,
                    "session_media_error_probe_failed",
                    session_id=session.session_id,
                    path=session.rel_path,
                    error=str(exc),
                )

        threading.Thread(
            target=_probe_worker,
            daemon=True,
            name=f"video-errprobe-{session.session_id[:8]}",
        ).start()

    def _raise_if_session_media_error_resolved(self, session: VideoHlsSession) -> None:
        media_error = session.media_error_payload()
        if not isinstance(media_error, dict) or not media_error.get("resolved"):
            return
        if media_error.get("resume_at_seconds") is None and not media_error.get("premature_eof"):
            return
        reason = str(media_error.get("reason") or "corrupt_container_data")
        message = str(media_error.get("message") or "Corrupted media section encountered.")
        raise BrowserError(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            message,
            details={
                "error_code": reason,
                "media_error": media_error,
                "error_at_seconds": media_error.get("error_at_seconds"),
                "resume_at_seconds": media_error.get("resume_at_seconds"),
                "premature_eof": bool(media_error.get("premature_eof")),
            },
        )

    def _wait_for_playlist(self, session: VideoHlsSession, timeout_seconds: float = HLS_READY_TIMEOUT_SECONDS) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if _playlist_ready_for_playback(session):
                if session.virtual_vod:
                    return True
                check_playlist = (
                    session.phase_playlist_paths[0]
                    if (session.multi_phase and session.phase_playlist_paths)
                    else session.playlist_path
                )
                pinfo = _playlist_info(check_playlist)
                if (
                    pinfo.get("playlist_has_endlist")
                    and float(pinfo.get("playlist_edge_seconds") or 0.0) <= 0.05
                    and session.process.poll() is not None
                ):
                    message = session.stderr_tail_text() or "Video ended prematurely before the requested position."
                    raise BrowserError(
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        message,
                        details={
                            "error_code": "premature_eof",
                            "premature_eof": True,
                            "error_at_seconds": session.start_time_seconds,
                        },
                    )
                return True
            self._raise_if_session_media_error_resolved(session)
            return_code = session.process.poll()
            if return_code is not None:
                # Give stderr monitor thread a brief moment to flush final lines.
                time.sleep(0.05)
                if session.media_error_detected:
                    probe_deadline = min(deadline, time.monotonic() + 10.0)
                    while time.monotonic() < probe_deadline:
                        self._raise_if_session_media_error_resolved(session)
                        if not session.media_error_detected:
                            break
                        time.sleep(0.05)
                message = session.stderr_tail_text().strip()
                if not message and session.process.stderr is not None:
                    try:
                        stderr = session.process.stderr.read()
                        message = stderr.decode("utf-8", "replace").strip() if isinstance(stderr, (bytes, bytearray)) else str(stderr or "").strip()
                    except Exception:
                        message = ""
                message = message or "ffmpeg exited before HLS output was ready."
                log_video_debug(
                    self.app,
                    "session_create_ffmpeg_exit",
                    session_id=session.session_id,
                    returncode=return_code,
                    stderr=message[-4000:],
                )
                reason = classify_ffmpeg_media_error(message)
                if reason is not None:
                    raise BrowserError(
                        HTTPStatus.UNPROCESSABLE_ENTITY,
                        message,
                        details={
                            "error_code": reason,
                            "premature_eof": (reason == "premature_eof"),
                            "error_at_seconds": session.start_time_seconds,
                        },
                    )
                raise BrowserError(HTTPStatus.BAD_GATEWAY, message)
            time.sleep(0.05)
        if session.media_error_detected:
            extra_deadline = time.monotonic() + 6.0
            while time.monotonic() < extra_deadline:
                if _playlist_ready_for_playback(session):
                    return True
                self._raise_if_session_media_error_resolved(session)
                if not session.media_error_detected:
                    break
                time.sleep(0.05)
            if session.media_error_detected:
                raise BrowserError(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    session.media_error_message or "Corrupted media section encountered before playback could start.",
                    details={
                        "error_code": session.media_error_reason or "corrupt_container_data",
                        "error_at_seconds": session.start_time_seconds,
                        "premature_eof": bool(session.media_error_premature_eof),
                    },
                )
        return False

    def _asset_wait_timeout_seconds(self, session: VideoHlsSession) -> float:
        if session.process.poll() is None:
            return HLS_ASSET_READY_TIMEOUT_PROCESS_ALIVE_SECONDS
        return HLS_ASSET_READY_TIMEOUT_SECONDS

    def _wait_for_asset(
        self,
        session: VideoHlsSession,
        asset_path: Path,
        timeout_seconds: float | None = None,
    ) -> bool:
        wait_timeout_seconds = (
            self._asset_wait_timeout_seconds(session)
            if timeout_seconds is None
            else timeout_seconds
        )
        deadline = time.monotonic() + wait_timeout_seconds
        while time.monotonic() < deadline:
            with self._lock:
                if self._get_session_locked(session.session_id) is not session:
                    return False
            if asset_path.is_file():
                return True
            if session.process.poll() is None or _hls_asset_temp_path(asset_path).is_file():
                time.sleep(0.05)
                continue
            log_video_debug(
                self.app,
                "asset_wait_process_exited",
                session_id=session.session_id,
                name=asset_path.name,
                returncode=session.process.poll(),
            )
            return asset_path.is_file()
        return asset_path.is_file()

    def _cleanup_expired_locked(self) -> None:
        session_idle_ttl_seconds = self._session_idle_ttl_seconds()
        expired_ids = [
            session_id
            for session_id, session in self._sessions.items()
            if (time.time() - self._session_activity_at_locked(session)) > session_idle_ttl_seconds
        ]
        for session_id in expired_ids:
            self._remove_session_locked(session_id, reason="expired")

    def _session_idle_ttl_seconds(self) -> float:
        return float(
            getattr(getattr(self.app, "video_tools_config", None), "session_idle_ttl_seconds", HLS_SESSION_TTL_SECONDS)
            or HLS_SESSION_TTL_SECONDS
        )

    def _session_activity_at_locked(self, session: VideoHlsSession) -> float:
        activity_at = float(session.last_accessed_at or 0.0)
        playback_state = str(session.reported_playback_state or "unknown").strip().casefold()
        if playback_state in {"playing", "paused"} and session.reported_playback_updated_at is not None:
            activity_at = max(activity_at, float(session.reported_playback_updated_at))
        return activity_at

    def _session_is_recently_active_locked(self, session: VideoHlsSession, now: float | None = None) -> bool:
        # A finite HLS input can exit after producing its playlist while the
        # session remains registered until its idle cleanup/eviction pass. Its
        # last client progress must not keep an exited process counted as
        # active against the concurrent-session limit.
        if session.process.poll() is not None:
            return False
        playback_state = str(session.reported_playback_state or "unknown").strip().casefold()
        if playback_state not in {"playing", "paused"}:
            return False
        updated_at = session.reported_playback_updated_at
        if updated_at is None:
            return False
        if now is None:
            now = time.time()
        return (float(now) - float(updated_at)) <= self._session_idle_ttl_seconds()

    def _oldest_idle_session_locked(self) -> VideoHlsSession | None:
        if not self._sessions:
            return None
        now = time.time()
        idle_sessions = [
            session
            for session in self._sessions.values()
            if not self._session_is_recently_active_locked(session, now=now)
        ]
        if not idle_sessions:
            return None
        return min(
            idle_sessions,
            key=lambda item: (self._session_activity_at_locked(item), item.created_at),
        )

    def _active_session_locked(self) -> VideoHlsSession | None:
        if not self._sessions:
            self._active_session_id = None
            return None
        session = max(
            self._sessions.values(),
            key=lambda item: (self._session_activity_at_locked(item), item.created_at),
        )
        self._active_session_id = session.session_id
        return session

    def _get_session_locked(self, session_id: str | None) -> VideoHlsSession | None:
        normalized_session_id = str(session_id or "").strip()
        if not normalized_session_id:
            return None
        return self._sessions.get(normalized_session_id)

    def _remove_session_locked(self, session_id: str, reason: str = "removed") -> None:
        session = self._sessions.pop(session_id, None)
        if self._active_session_id == session_id:
            self._active_session_id = None
        if session is None:
            return
        self._session_lifecycle[session_id] = {
            "reason": reason,
            "removed_at": time.time(),
            "path": session.rel_path,
        }
        log_video_debug(self.app, "session_removed", session_id=session_id, reason=reason, path=session.rel_path)
        self._deferred_session_stops.append(session)

    def _drain_deferred_session_stops(self) -> None:
        with self._lock:
            sessions = self._deferred_session_stops
            self._deferred_session_stops = []
        for session in sessions:
            self._stop_session_resources(session)

    def _stop_session_resources(self, session: VideoHlsSession) -> None:
        session.stop_event.set()
        self._release_burnin_extract_for_session(session.session_id, session.burnin_cache_key)
        _cancel_subtitle_window_backfill(self.app, rel_path=session.rel_path)
        with session._stderr_lock:
            probe_proc = session._recovery_probe_proc
            session._recovery_probe_proc = None
        if probe_proc is not None and probe_proc.poll() is None:
            _kill_process_tree(probe_proc)
        with session._phase_lock:
            procs = list(session.phase_processes)
        if session.process not in procs:
            procs.append(session.process)
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
        callbacks = list(session._cleanup_callbacks)
        session._cleanup_callbacks.clear()
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass
        shutil.rmtree(session.session_dir, ignore_errors=True)

    def _session_summaries_locked(self, session_id: str | None = None) -> list[dict[str, object]]:
        if session_id is not None:
            session = self._get_session_locked(session_id)
            if session is None:
                return []
            return [self._session_summary_payload(session)]
        sessions = sorted(
            self._sessions.values(),
            key=lambda item: (self._session_activity_at_locked(item), item.created_at),
            reverse=True,
        )
        return [self._session_summary_payload(session) for session in sessions]

    def _session_state_for_missing_locked(self, session_id: str) -> str:
        lifecycle = self._session_lifecycle.get(session_id)
        if lifecycle is None:
            return "missing"
        reason = str(lifecycle.get("reason") or "missing").strip().casefold()
        if reason in {"stopped", "expired", "evicted"}:
            return reason
        return "missing"

    def _session_missing_payload_locked(self, session_id: str) -> dict[str, object]:
        session_state = self._session_state_for_missing_locked(session_id)
        return {
            "session_state": session_state,
            "session_state_message": self._session_state_message(session_state),
        }

    def _session_state_message(self, session_state: str) -> str:
        normalized_state = str(session_state or "missing").strip().casefold()
        if normalized_state == "stopped":
            return "Video session was stopped."
        if normalized_state == "expired":
            return "Video session expired after being idle."
        if normalized_state == "evicted":
            return "Video session was evicted to free server capacity."
        return "Video session was not found."


def _format_video_timestamp(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(timestamp))


def _safe_session_asset_name(name: str) -> str:
    if not name or "/" in name or "\\" in name:
        raise BrowserError(HTTPStatus.NOT_FOUND, "Video session asset not found.")
    parts = Path(name).parts
    if len(parts) != 1 or parts[0] in {"", ".", ".."}:
        raise BrowserError(HTTPStatus.NOT_FOUND, "Video session asset not found.")
    if Path(name).suffix.casefold() not in {".m3u8", ".ts", ".m4s", ".mp4"}:
        raise BrowserError(HTTPStatus.NOT_FOUND, "Video session asset not found.")
    return name


def _session_asset_content_type(name: str) -> str:
    suffix = Path(name).suffix.casefold()
    if suffix == ".m3u8":
        return "application/vnd.apple.mpegurl"
    if suffix == ".ts":
        return "video/mp2t"
    if suffix in {".m4s", ".mp4"}:
        return "video/mp4"
    raise BrowserError(HTTPStatus.NOT_FOUND, "Video session asset not found.")


def _hls_asset_temp_path(asset_path: Path) -> Path:
    return asset_path.with_name(asset_path.name + ".tmp")


def read_hls_asset_bytes(
    asset_path: Path,
    *,
    timeout_seconds: float = 1.5,
    retry_interval_seconds: float = 0.02,
) -> bytes:
    """Read an HLS playlist or segment with brief retries for Windows atomic-replace contention."""
    deadline = time.monotonic() + max(0.05, float(timeout_seconds))
    is_playlist = asset_path.suffix.casefold() == ".m3u8"
    last_error: OSError | None = None
    while True:
        try:
            data = asset_path.read_bytes()
            if data or not is_playlist or time.monotonic() >= deadline:
                return data
        except FileNotFoundError as exc:
            last_error = exc
        except PermissionError as exc:
            last_error = exc
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror not in {5, 32, 33}:
                raise
            last_error = exc
        if time.monotonic() >= deadline:
            break
        time.sleep(min(float(retry_interval_seconds), max(0.005, deadline - time.monotonic())))
    if isinstance(last_error, FileNotFoundError):
        raise BrowserError(HTTPStatus.NOT_FOUND, "Video session asset not found.") from last_error
    if last_error is not None:
        raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, "Video session asset is temporarily busy.") from last_error
    return b""


def _playlist_segment_names(playlist_path: Path) -> list[str]:
    try:
        text = playlist_path.read_text(encoding="utf-8")
    except OSError:
        return []
    names: list[str] = []
    for line in text.splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        asset_name = _playlist_segment_asset_name(value)
        if asset_name is not None:
            names.append(asset_name)
    return names


def _playlist_ready_for_playback(
    session: VideoHlsSession,
    *,
    min_segments: int = HLS_MIN_READY_SEGMENTS,
) -> bool:
    if min_segments <= 0:
        return False
    if session.virtual_vod:
        start_idx = max(0, int(session.vod_encoder_start_segment))
        first_seg = session.session_dir / (HLS_VOD_SEGMENT_PATTERN % start_idx)
        if not first_seg.is_file():
            return False
        second_idx = start_idx + 1
        if second_idx < session.vod_segment_count:
            second_seg = session.session_dir / (HLS_VOD_SEGMENT_PATTERN % second_idx)
            if second_seg.is_file():
                return True
            if session.process.poll() is not None:
                return True
            return False
        return True
    init_name = session.init_segment_name or HLS_INIT_SEGMENT_NAME
    if not (session.session_dir / init_name).is_file():
        return False
    playlist_to_check = (
        session.phase_playlist_paths[0]
        if (session.multi_phase and session.phase_playlist_paths)
        else session.playlist_path
    )
    segment_names = _playlist_segment_names(playlist_to_check)
    effective_min = min_segments
    if len(segment_names) < effective_min and len(segment_names) >= 1:
        # Short clips (< 6s) may finish completely in a single segment with #EXT-X-ENDLIST.
        try:
            if "#EXT-X-ENDLIST" in playlist_to_check.read_text(encoding="utf-8"):
                effective_min = 1
        except OSError:
            pass
    if len(segment_names) < effective_min:
        return False
    return all((session.session_dir / name).is_file() for name in segment_names[:effective_min])


def _playlist_info(playlist_path: Path) -> dict[str, object]:
    try:
        text = playlist_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    segment_count = 0
    edge_seconds = 0.0
    pending_duration: float | None = None
    for raw_line in text.splitlines():
        value = raw_line.strip()
        if value.startswith("#EXTINF:"):
            duration_text = value.removeprefix("#EXTINF:").split(",", 1)[0]
            try:
                pending_duration = float(duration_text)
            except ValueError:
                pending_duration = None
            continue
        if not value or value.startswith("#"):
            continue
        if _playlist_segment_asset_name(value) is not None:
            segment_count += 1
            if pending_duration is not None:
                edge_seconds += pending_duration
            pending_duration = None
    return {
        "playlist_segment_count": segment_count,
        "playlist_edge_seconds": round(edge_seconds, 3),
        "playlist_has_endlist": "#EXT-X-ENDLIST" in text,
    }


def _playlist_segment_asset_name(value: str) -> str | None:
    try:
        if "/" not in value and "\\" not in value:
            return _safe_session_asset_name(value) if Path(value).suffix.casefold() in {".ts", ".m4s"} else None
        parsed = urlparse(value)
        name = parse_qs(parsed.query, keep_blank_values=True).get("name", [""])[0]
        return _safe_session_asset_name(name) if Path(name).suffix.casefold() in {".ts", ".m4s"} else None
    except BrowserError:
        return None


def video_session_manager(app: Any) -> VideoSessionManager:
    manager = getattr(app, "_video_session_manager", None)
    if manager is None:
        manager = VideoSessionManager(app)
        setattr(app, "_video_session_manager", manager)
    return manager


def video_library_payload(
    app: Any,
    *,
    rel_path: str,
    backend_id: str | None = None,
    active_only: bool = False,
) -> dict[str, object]:
    """Recursive folder-cache library for the shared media-library client.

    Emits music-compatible ``folders`` / ``songs`` / ``items`` (items aliases
    songs) so video.js can host the shared library UI.
    """
    from .media_library import build_recursive_library_payload, video_file_enricher

    return build_recursive_library_payload(
        app,
        rel_path=rel_path,
        backend_id=backend_id,
        active_only=active_only,
        supported_extensions=SUPPORTED_VIDEO_EXTENSIONS,
        # Shared client treats media rows as song:* ids (music-compatible).
        id_prefix="song",
        include_songs_key=True,
        include_items_key=True,
        enrich_file=video_file_enricher(
            compatibility_expected_extensions=COMPATIBILITY_EXPECTED_EXTENSIONS,
        ),
        enrichment_mode="video",
    )


def build_probe_cache_key(
    rel_path: str,
    *,
    file_size: int | None = None,
    probe_size_bytes: int = DEFAULT_PROBE_PROBE_SIZE_BYTES,
    analyze_duration_us: int = DEFAULT_PROBE_ANALYZE_DURATION_US,
    backend_scope: str | None = None,
    content_id: str | None = None,
) -> str:
    effective_cid = _extract_content_id(backend_scope, content_id)
    if effective_cid:
        shared_payload: dict[str, Any] = {
            "version": PROBE_CACHE_VERSION,
            "content_id": effective_cid,
            "probe_size_bytes": int(probe_size_bytes),
            "analyze_duration_us": int(analyze_duration_us),
        }
        return hashlib.sha256(json.dumps(shared_payload, sort_keys=True).encode("utf-8")).hexdigest()
    payload: dict[str, Any] = {
        "version": PROBE_CACHE_VERSION,
        "path": clean_rel_path(rel_path),
        "file_size": None if file_size is None else int(file_size),
        "probe_size_bytes": int(probe_size_bytes),
        "analyze_duration_us": int(analyze_duration_us),
    }
    if backend_scope:
        payload["backend_scope"] = str(backend_scope)
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def build_header_cache_key(
    rel_path: str,
    file_size: int,
    *,
    header_bytes: int = DEFAULT_HEADER_CACHE_BYTES,
    backend_scope: str | None = None,
    content_id: str | None = None,
) -> str:
    effective_cid = _extract_content_id(backend_scope, content_id)
    if effective_cid:
        shared_payload: dict[str, Any] = {
            "version": HEADER_CACHE_VERSION,
            "content_id": effective_cid,
            "header_bytes": int(header_bytes),
        }
        return hashlib.sha256(json.dumps(shared_payload, sort_keys=True).encode("utf-8")).hexdigest()
    payload: dict[str, Any] = {
        "version": HEADER_CACHE_VERSION,
        "path": clean_rel_path(rel_path),
        "file_size": int(file_size),
        "header_bytes": int(header_bytes),
    }
    if backend_scope:
        payload["backend_scope"] = str(backend_scope)
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _probe_limits(app: Any) -> tuple[int, int]:
    probe_size_bytes = getattr(app, "video_probe_probe_size_bytes", DEFAULT_PROBE_PROBE_SIZE_BYTES)
    analyze_duration_us = getattr(app, "video_probe_analyze_duration_us", DEFAULT_PROBE_ANALYZE_DURATION_US)
    try:
        probe_size_bytes = int(probe_size_bytes)
    except (TypeError, ValueError):
        probe_size_bytes = DEFAULT_PROBE_PROBE_SIZE_BYTES
    try:
        analyze_duration_us = int(analyze_duration_us)
    except (TypeError, ValueError):
        analyze_duration_us = DEFAULT_PROBE_ANALYZE_DURATION_US
    return max(32, probe_size_bytes), max(0, analyze_duration_us)


def _active_temp_dir() -> Path:
    return config_module.TEMP_DIR


def probe_cache_path(cache_key: str) -> Path:
    return _active_temp_dir() / PROBE_CACHE_SUBDIR / "files" / f"{cache_key}.json"


def _app_number(app: Any, attr: str, default: float | int, *, cast: type = int) -> Any:
    configured = getattr(app, attr, default)
    try:
        value = cast(configured)
    except (TypeError, ValueError):
        value = cast(default)
    return max(cast(0), value)


def _probe_cache_ttl_seconds(app: Any) -> float:
    return _app_number(app, "video_probe_cache_ttl_seconds", DEFAULT_PROBE_CACHE_TTL_SECONDS, cast=float)


def _probe_cache_max_bytes(app: Any) -> int:
    return _app_number(app, "video_probe_cache_max_bytes", DEFAULT_PROBE_CACHE_MAX_BYTES, cast=int)


def _subtitle_cache_ttl_seconds(app: Any) -> float:
    return _app_number(app, "video_subtitle_cache_ttl_seconds", DEFAULT_SUBTITLE_CACHE_TTL_SECONDS, cast=float)


def _subtitle_cache_max_bytes(app: Any) -> int:
    return _app_number(app, "video_subtitle_cache_max_bytes", DEFAULT_SUBTITLE_CACHE_MAX_BYTES, cast=int)


def _header_cache_ttl_seconds(app: Any) -> float:
    return _app_number(app, "video_header_cache_ttl_seconds", DEFAULT_HEADER_CACHE_TTL_SECONDS, cast=float)


def _header_cache_max_bytes(app: Any) -> int:
    return _app_number(app, "video_header_cache_max_bytes", DEFAULT_HEADER_CACHE_MAX_BYTES, cast=int)


def _header_cache_bytes(app: Any) -> int:
    return _app_number(app, "video_header_cache_bytes", DEFAULT_HEADER_CACHE_BYTES, cast=int)


def _probe_cache_store(app: Any) -> DiskCacheStore:
    return get_cached_disk_store(
        _active_temp_dir() / PROBE_CACHE_SUBDIR,
        ttl_seconds=_probe_cache_ttl_seconds(app),
        max_bytes=_probe_cache_max_bytes(app),
    )


def _header_cache_store(app: Any) -> DiskCacheStore:
    return get_cached_disk_store(
        _active_temp_dir() / HEADER_CACHE_SUBDIR,
        ttl_seconds=_header_cache_ttl_seconds(app),
        max_bytes=_header_cache_max_bytes(app),
    )


def probe_payload_is_incomplete(payload: dict[str, object]) -> bool:
    duration = payload.get("duration_seconds")
    if duration in (None, ""):
        return False
    try:
        duration_seconds = float(duration)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(duration_seconds) or duration_seconds <= 0:
        return False
    stream_groups = (
        payload.get("video_streams"),
        payload.get("audio_streams"),
        payload.get("subtitle_streams"),
    )
    for streams in stream_groups:
        if isinstance(streams, list) and streams:
            return False
    return True


def header_probe_duration_unreliable(
    raw_payload: dict[str, object],
    *,
    file_size: int | None,
    header_bytes: int,
) -> bool:
    """Return True when a header-cache ffprobe duration looks stub-sized.

    AVI and similar formats often report a positive duration from a truncated
    prefix that is really size/bitrate of the stub, not the full remote file.
    """
    if file_size is None or file_size <= 0 or header_bytes <= 0:
        return False
    if file_size <= header_bytes:
        # Header cache already covers the whole object.
        return False
    format_data = raw_payload.get("format")
    if not isinstance(format_data, dict):
        return False
    duration = _duration_seconds(format_data)
    if duration is None or duration <= 0:
        return False
    streams = raw_payload.get("streams")
    if not isinstance(streams, list) or not streams:
        # Incomplete (no streams) is handled separately.
        return False

    stub_size_limit = max(float(header_bytes) * 1.25, 1.0)
    file_size_threshold = float(file_size) * 0.9

    reported_size: float | None = None
    raw_size = format_data.get("size")
    if raw_size not in (None, ""):
        try:
            reported_size = float(raw_size)
        except (TypeError, ValueError):
            reported_size = None
    if (
        reported_size is not None
        and reported_size > 0
        and reported_size <= stub_size_limit
        and reported_size < file_size_threshold
    ):
        return True

    bit_rate: float | None = None
    raw_bit_rate = format_data.get("bit_rate")
    if raw_bit_rate not in (None, ""):
        try:
            bit_rate = float(raw_bit_rate)
        except (TypeError, ValueError):
            bit_rate = None
    if bit_rate is not None and bit_rate > 0:
        implied_size = duration * bit_rate / 8.0
        if implied_size <= stub_size_limit and implied_size < file_size_threshold:
            return True
    return False


def _read_probe_cache(app: Any, cache_key: str) -> dict[str, object] | None:
    payload = _probe_cache_store(app).read_json(cache_key, suffix=".json")
    if not isinstance(payload, dict):
        return None
    if probe_payload_is_incomplete(payload):
        _probe_cache_store(app).remove(cache_key)
        return None
    return payload


def _write_probe_cache(app: Any, cache_key: str, payload: dict[str, object]) -> None:
    if _probe_cache_ttl_seconds(app) <= 0 or probe_payload_is_incomplete(payload):
        return
    _probe_cache_store(app).write_json(cache_key, payload, suffix=".json")


def clear_video_disk_caches(app: Any) -> dict[str, bool]:
    _probe_cache_store(app).clear()
    _header_cache_store(app).clear()
    _subtitle_cache_store(app).clear()
    return {
        "probe_cache": True,
        "header_cache": True,
        "subtitle_cache": True,
    }


_HEADER_CACHE_INFLIGHT_GUARD = threading.Lock()
_HEADER_CACHE_INFLIGHT: dict[str, dict[str, Any]] = {}


def ensure_remote_header_cache(
    app: Any,
    *,
    rel_path: str,
    file_size: int,
    backend_id: str | None = None,
    backend_scope: str | None = None,
    rclone_client: Any = None,
    rclone_target: str | None = None,
) -> Path | None:
    header_bytes = _header_cache_bytes(app)
    if header_bytes <= 0 or file_size <= 0:
        return None
    fetch_count = min(file_size, header_bytes)
    cache_key = build_header_cache_key(
        rel_path,
        file_size,
        header_bytes=header_bytes,
        backend_scope=backend_scope,
    )
    store = _header_cache_store(app)
    cached_path = store.get_path(cache_key, suffix=".bin")
    if cached_path is not None:
        return cached_path

    # Singleflight per header cache key so concurrent /probe + /session do not download twice.
    with _HEADER_CACHE_INFLIGHT_GUARD:
        inflight = _HEADER_CACHE_INFLIGHT.get(cache_key)
        if inflight is None:
            inflight = {"event": threading.Event(), "path": None}
            _HEADER_CACHE_INFLIGHT[cache_key] = inflight
            owner = True
        else:
            owner = False
    if not owner:
        inflight["event"].wait(timeout=35.0)
        rechecked = store.get_path(cache_key, suffix=".bin")
        if rechecked is not None:
            return rechecked
        return inflight.get("path")

    try:
        cached_path = store.get_path(cache_key, suffix=".bin")
        if cached_path is not None:
            inflight["path"] = cached_path
            return cached_path
        target = rclone_target or remote_target(app.remote, rel_path)
        client = rclone_client or app.rclone
        cat_flags: tuple[str, ...] = ()
        registry = getattr(app, "backend_registry", None)
        if registry is not None:
            candidate_adapter = None
            if backend_id and registry.has(backend_id):
                candidate_adapter = registry.get(backend_id)
            elif backend_scope and not str(backend_scope).startswith("cid:"):
                bid = str(backend_scope).split(":", 1)[0]
                if registry.has(bid):
                    candidate_adapter = registry.get(bid)
            if candidate_adapter is None and not registry.default_backend.is_local:
                candidate_adapter = registry.default_backend
            if isinstance(candidate_adapter, RcloneBackendAdapter):
                cat_flags = rclone_flags_for_adapter(candidate_adapter)
        try:
            proc = client.open_cat(target, offset=0, count=fetch_count, extra_args=cat_flags)
        except TypeError:
            proc = client.open_cat(target, offset=0, count=fetch_count)
        assert proc.stdout is not None
        buffer = io.BytesIO()
        stream_error: Exception | None = None
        idle_timeout = float(getattr(client, "STREAM_IDLE_TIMEOUT_SECONDS", 30.0))
        guarded_stdout = StallGuardedReader(
            proc.stdout,
            idle_timeout=idle_timeout,
            on_stall=lambda: _kill_process_tree(proc),
        )
        try:
            copy_exact(guarded_stdout, buffer, fetch_count)
        except Exception as exc:
            stream_error = exc
            _kill_process_tree(proc)
            raise
        finally:
            try:
                guarded_stdout.close()
            except Exception:
                pass
            if getattr(proc, "poll", lambda: 0)() is None:
                _kill_process_tree(proc)
            try:
                client.finish_cat(proc, stream_error)
            except TypeError:
                client.finish_cat(proc)
        data = buffer.getvalue()
        if not data:
            return None
        written = store.write_bytes(cache_key, data, suffix=".bin")
        inflight["path"] = written
        return written
    finally:
        inflight["event"].set()
        with _HEADER_CACHE_INFLIGHT_GUARD:
            if _HEADER_CACHE_INFLIGHT.get(cache_key) is inflight:
                _HEADER_CACHE_INFLIGHT.pop(cache_key, None)


def build_internal_file_url(
    base_url: str,
    rel_path: str,
    *,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    video_session_id: str | None = None,
    loopback_pin: str | None = None,
) -> str:
    """Build an internal loopback ``/file`` URL pinned to one exact backend/version."""
    params: dict[str, Any] = {"path": rel_path}
    if backend_id or pinned_backend_id:
        params["path_schema"] = PATH_SCHEMA_CANONICAL
        if backend_id:
            params["backend"] = backend_id
        if pinned_backend_id:
            params["pinned_backend"] = pinned_backend_id
            params["strict"] = "1"
        if pinned_version:
            params["pinned_version"] = pinned_version
    else:
        params["source"] = "remote"
        params["path_schema"] = PATH_SCHEMA_CANONICAL
    if video_session_id:
        params["video_session_id"] = video_session_id
    if loopback_pin:
        params["loopback_pin"] = loopback_pin
    return base_url + "/file?" + urlencode(params)


def _media_input_url(
    base_url: str,
    rel_path: str,
    *,
    local_path: Path | None = None,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    video_session_id: str | None = None,
    loopback_pin: str | None = None,
) -> str:
    if local_path is not None:
        return _local_file_input_url(local_path)
    return build_internal_file_url(
        base_url,
        rel_path,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
        video_session_id=video_session_id,
        loopback_pin=loopback_pin,
    )


def resolve_probe_input_url(
    app: Any,
    *,
    rel_path: str,
    base_url: str,
    file_size: int | None,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    backend_scope: str | None = None,
    rclone_client: Any = None,
    rclone_target: str | None = None,
    local_path: Path | None = None,
) -> str:
    if local_path is not None:
        return _local_file_input_url(local_path)
    if file_size is not None and file_size > 0 and (
        not (backend_id or pinned_backend_id or pinned_version)
        or (rclone_client is not None and rclone_target is not None)
    ):
        header_path = ensure_remote_header_cache(
            app,
            rel_path=rel_path,
            file_size=file_size,
            backend_id=pinned_backend_id or backend_id,
            backend_scope=backend_scope,
            rclone_client=rclone_client,
            rclone_target=rclone_target,
        )
        if header_path is not None and header_path.is_file():
            return str(header_path.resolve())
    return build_internal_file_url(
        base_url,
        rel_path,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
    )


def _run_ffprobe_json(
    ffprobe_exe: Path,
    input_url: str,
    *,
    probe_size_bytes: int,
    analyze_duration_us: int,
) -> dict[str, object]:
    cmd = build_ffprobe_command(
        ffprobe_exe,
        input_url,
        probe_size_bytes=probe_size_bytes,
        analyze_duration_us=analyze_duration_us,
    )
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, f"ffprobe was not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BrowserError(HTTPStatus.BAD_GATEWAY, "ffprobe timed out while probing the remote file.") from exc
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", "replace").strip() or "ffprobe failed to inspect the remote file."
        raise BrowserError(HTTPStatus.BAD_GATEWAY, message)
    try:
        raw_payload = json.loads(proc.stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise BrowserError(HTTPStatus.BAD_GATEWAY, "ffprobe returned invalid JSON.") from exc
    if not isinstance(raw_payload, dict):
        raise BrowserError(HTTPStatus.BAD_GATEWAY, "ffprobe returned invalid JSON.")
    return raw_payload


def _probe_payload_from_ffprobe_output(
    rel_path: str,
    *,
    input_url: str,
    raw_payload: dict[str, object],
    source_kind: str = "remote",
    resolved_backend_id: str | None = None,
    source_version: str | None = None,
    fallback_used: bool = False,
    redact_probe_url: bool = False,
) -> dict[str, object]:
    streams = raw_payload.get("streams")
    if not isinstance(streams, list):
        streams = []
    format_data = raw_payload.get("format")
    format_map = format_data if isinstance(format_data, dict) else {}
    video_streams: list[dict[str, object]] = []
    audio_streams: list[dict[str, object]] = []
    subtitle_streams: list[dict[str, object]] = []
    for item in streams:
        if not isinstance(item, dict):
            continue
        codec_type = item.get("codec_type")
        if codec_type == "video":
            video_streams.append(_video_stream(item))
        elif codec_type == "audio":
            audio_streams.append(_audio_stream(item))
        elif codec_type == "subtitle":
            subtitle_streams.append(_subtitle_stream(item))
    should_redact_url = bool(redact_probe_url or not str(input_url or "").startswith(("http://", "https://")))
    payload: dict[str, object] = {
        "status": "ok",
        "source": source_kind,
        "path": rel_path,
        "stream_path": rel_path,
        "probe_url": "" if should_redact_url else input_url,
        "duration_seconds": _duration_seconds(format_map),
        "video_streams": video_streams,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
        "default_audio_stream_index": _recommended_audio_index(audio_streams),
        "default_subtitle_stream_index": _recommended_subtitle_index(subtitle_streams),
        "subtitle_off_default": _recommended_subtitle_index(subtitle_streams) is None,
        "fallback_used": bool(fallback_used),
    }
    if resolved_backend_id:
        payload["resolved_backend_id"] = resolved_backend_id
    if source_version:
        payload["source_version"] = source_version
    return payload


def probe_remote_media(
    app: Any,
    *,
    rel_path: str,
    base_url: str,
    file_size: int | None = None,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    source_version: str | None = None,
    backend_fingerprint: str | None = None,
    local_path: Path | None = None,
    fallback_used: bool = False,
    rclone_client: Any = None,
    rclone_target: str | None = None,
    preserve_legacy_key: bool = False,
    loopback_pin: str | None = None,
) -> dict[str, object]:
    video_config = getattr(app, "video_tools_config", None)
    ffprobe_exe = getattr(video_config, "ffprobe_exe", None)
    if ffprobe_exe is None:
        raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, "ffprobe is not available.")
    probe_size_bytes, analyze_duration_us = _probe_limits(app)
    effective_version = pinned_version or source_version
    backend_scope = _video_backend_scope(
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        backend_fingerprint=backend_fingerprint,
        pinned_version=pinned_version,
        source_version=source_version,
        preserve_legacy_key=preserve_legacy_key,
        app=app,
        rel_path=rel_path,
    )
    source_kind = "local" if local_path is not None else "remote"
    resolved_backend_id = pinned_backend_id or backend_id
    cache_key = build_probe_cache_key(
        rel_path,
        file_size=file_size,
        probe_size_bytes=probe_size_bytes,
        analyze_duration_us=analyze_duration_us,
        backend_scope=backend_scope,
    )
    cached_payload = _read_probe_cache(app, cache_key)
    if cached_payload is not None:
        result = dict(cached_payload)
        result["source"] = source_kind
        result["fallback_used"] = bool(fallback_used)
        if resolved_backend_id:
            result["resolved_backend_id"] = resolved_backend_id
        if effective_version:
            result["source_version"] = effective_version
        if local_path is not None or not str(result.get("probe_url") or "").startswith(("http://", "https://")):
            result["probe_url"] = ""
        return result
    local_stat_before = _local_stat_signature(local_path)
    file_input_url = _media_input_url(
        base_url,
        rel_path,
        local_path=local_path,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
        loopback_pin=loopback_pin,
    )
    use_direct_range_probe = False
    if local_path is None and rclone_client is not None and rclone_target:
        ensure_http_fn = getattr(rclone_client, "ensure_http_serve_ready", None)
        if callable(ensure_http_fn):
            try:
                use_direct_range_probe = bool(ensure_http_fn(rclone_target))
            except Exception:
                use_direct_range_probe = False
    if use_direct_range_probe:
        header_input_url = file_input_url
    else:
        header_input_url = resolve_probe_input_url(
            app,
            rel_path=rel_path,
            base_url=base_url,
            file_size=file_size,
            backend_id=backend_id,
            pinned_backend_id=pinned_backend_id,
            pinned_version=pinned_version,
            backend_scope=backend_scope,
            rclone_client=rclone_client,
            rclone_target=rclone_target,
            local_path=local_path,
        )
    header_bytes = _header_cache_bytes(app)
    used_header_input = local_path is None and header_input_url != file_input_url

    def _probe_once(url: str) -> tuple[dict[str, object], dict[str, object]]:
        raw = _run_ffprobe_json(
            ffprobe_exe,
            url,
            probe_size_bytes=probe_size_bytes,
            analyze_duration_us=analyze_duration_us,
        )
        return raw, _probe_payload_from_ffprobe_output(
            rel_path,
            input_url=url,
            raw_payload=raw,
            source_kind=source_kind,
            resolved_backend_id=resolved_backend_id,
            source_version=effective_version,
            fallback_used=fallback_used,
            redact_probe_url=(local_path is not None),
        )

    try:
        raw_payload, response_payload = _probe_once(header_input_url)
    except BrowserError:
        if not used_header_input:
            raise
        raw_payload, response_payload = _probe_once(file_input_url)
        used_header_input = False
    needs_full_file_probe = used_header_input and (
        probe_payload_is_incomplete(response_payload)
        or header_probe_duration_unreliable(
            raw_payload,
            file_size=file_size,
            header_bytes=header_bytes,
        )
    )
    if needs_full_file_probe:
        raw_payload, response_payload = _probe_once(file_input_url)
    if local_path is None or _local_stat_signature(local_path) == local_stat_before:
        _write_probe_cache(app, cache_key, response_payload)
    return response_payload


def _subtitle_input_url(
    base_url: str,
    rel_path: str,
    *,
    local_path: Path | None = None,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
) -> str:
    return _media_input_url(
        base_url,
        rel_path,
        local_path=local_path,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
    )


def _prepare_subtitle_extraction(
    app: Any,
    *,
    rel_path: str,
    base_url: str,
    file_size: int | None,
    backend_id: str | None,
    pinned_backend_id: str | None,
    pinned_version: str | None,
    source_version: str | None,
    backend_fingerprint: str | None,
    local_path: Path | None,
    fallback_used: bool,
    rclone_client: Any,
    rclone_target: str | None,
    preserve_legacy_key: bool,
    subtitle_stream_index: int | None = None,
) -> tuple[Path, str, dict[str, object], list[dict[str, object]], dict[str, object] | None]:
    video_config = getattr(app, "video_tools_config", None)
    ffmpeg_exe = getattr(video_config, "ffmpeg_exe", None)
    ffprobe_exe = getattr(video_config, "ffprobe_exe", None)
    if ffmpeg_exe is None:
        raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, "ffmpeg is not available.")
    if ffprobe_exe is None:
        raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, "ffprobe is not available.")
    backend_scope = _video_backend_scope(
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        backend_fingerprint=backend_fingerprint,
        pinned_version=pinned_version,
        source_version=source_version,
        preserve_legacy_key=preserve_legacy_key,
        app=app,
        rel_path=rel_path,
    )
    probe_payload = probe_remote_media(
        app,
        rel_path=rel_path,
        base_url=base_url,
        file_size=file_size,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
        source_version=source_version,
        backend_fingerprint=backend_fingerprint,
        local_path=local_path,
        fallback_used=fallback_used,
        rclone_client=rclone_client,
        rclone_target=rclone_target,
        preserve_legacy_key=preserve_legacy_key,
    )
    subtitle_streams = probe_payload.get("subtitle_streams") if isinstance(probe_payload, dict) else None
    track_rows = [row for row in (subtitle_streams if isinstance(subtitle_streams, list) else []) if isinstance(row, dict)]
    track_info: dict[str, object] | None = None
    if subtitle_stream_index is not None:
        track_info = next(
            (row for row in track_rows if _stream_index_value(row.get("index")) == subtitle_stream_index),
            None,
        )
        if track_info is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Subtitle track was not found in probe metadata.")
        if not subtitle_codec_supports_webvtt(track_info.get("codec_name")):
            _log_subtitle_conversion_debug(
                app,
                event="subtitle_track_rejected_for_webvtt",
                rel_path=rel_path,
                subtitle_stream_index=subtitle_stream_index,
                codec_name=track_info.get("codec_name"),
                reason="subtitle_track_cannot_be_converted_to_webvtt",
            )
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Subtitle track cannot be converted to WebVTT.")
    return ffmpeg_exe, backend_scope, probe_payload, track_rows, track_info


def extract_remote_subtitles_to_webvtt(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    base_url: str,
    file_size: int | None = None,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    source_version: str | None = None,
    backend_fingerprint: str | None = None,
    local_path: Path | None = None,
    fallback_used: bool = False,
    rclone_client: Any = None,
    rclone_target: str | None = None,
    preserve_legacy_key: bool = False,
) -> tuple[bytes, str]:
    ffmpeg_exe, backend_scope, _probe_payload, _track_rows, track_info = _prepare_subtitle_extraction(
        app,
        rel_path=rel_path,
        base_url=base_url,
        file_size=file_size,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
        source_version=source_version,
        backend_fingerprint=backend_fingerprint,
        local_path=local_path,
        fallback_used=fallback_used,
        rclone_client=rclone_client,
        rclone_target=rclone_target,
        preserve_legacy_key=preserve_legacy_key,
        subtitle_stream_index=subtitle_stream_index,
    )
    assert track_info is not None
    cache_key = build_subtitle_cache_key(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        backend_scope=backend_scope,
    )
    cached_body = _read_subtitle_cache(app, cache_key)
    if cached_body is not None:
        return cached_body, str(track_info.get("language") or "")
    local_stat_before = _local_stat_signature(local_path)
    input_url = _subtitle_input_url(
        base_url,
        rel_path,
        local_path=local_path,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
    )
    body = _run_ffmpeg_single_webvtt(
        ffmpeg_exe,
        input_url,
        subtitle_stream_index,
        app=app,
        rel_path=rel_path,
        codec_name=track_info.get("codec_name"),
    )
    if body is None:
        raise BrowserError(HTTPStatus.BAD_GATEWAY, "ffmpeg failed to convert subtitles to WebVTT.")
    if local_path is None or _local_stat_signature(local_path) == local_stat_before:
        _write_subtitle_cache(app, cache_key, body)
    return body, str(track_info.get("language") or "")


def extract_remote_subtitle_window_to_webvtt(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    base_url: str,
    file_size: int | None = None,
    window_start_seconds: float = 0.0,
    window_duration_seconds: float = SUBTITLE_WINDOW_DURATION_SECONDS,
    window_status: str = "requested",
    playback_sync_token: int | None = None,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    source_version: str | None = None,
    backend_fingerprint: str | None = None,
    local_path: Path | None = None,
    fallback_used: bool = False,
    rclone_client: Any = None,
    rclone_target: str | None = None,
    preserve_legacy_key: bool = False,
    cancel_event: threading.Event | None = None,
    on_process: Any | None = None,
) -> dict[str, object]:
    request_started_at = time.perf_counter()
    requested_window_status = str(window_status or "requested")
    ffmpeg_exe, backend_scope, probe_payload, _track_rows, track_info = _prepare_subtitle_extraction(
        app,
        rel_path=rel_path,
        base_url=base_url,
        file_size=file_size,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
        source_version=source_version,
        backend_fingerprint=backend_fingerprint,
        local_path=local_path,
        fallback_used=fallback_used,
        rclone_client=rclone_client,
        rclone_target=rclone_target,
        preserve_legacy_key=preserve_legacy_key,
        subtitle_stream_index=subtitle_stream_index,
    )
    assert track_info is not None
    media_duration_seconds = (
        float(probe_payload.get("duration_seconds"))
        if isinstance(probe_payload, dict) and probe_payload.get("duration_seconds") is not None
        else None
    )
    language = str(track_info.get("language") or "")
    window_request = build_subtitle_window_request(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        window_start_seconds=window_start_seconds,
        window_duration_seconds=window_duration_seconds,
        window_status=window_status,
        playback_sync_token=playback_sync_token,
        media_duration_seconds=media_duration_seconds,
    )
    if str(window_request.get("window_status") or "").strip().casefold() != "backfill":
        _register_subtitle_backfill_context(
            app,
            rel_path=rel_path,
            subtitle_stream_index=subtitle_stream_index,
            playback_sync_token=(
                int(window_request["playback_sync_token"])
                if window_request.get("playback_sync_token") is not None
                else None
            ),
            backend_scope=backend_scope,
        )
    extraction_window = expand_subtitle_window_for_extraction(
        float(window_request["window_start_seconds"]),
        float(window_request["window_duration_seconds"]),
        media_duration_seconds=media_duration_seconds,
    )
    cached_window_key = build_subtitle_cache_key(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        window_start_seconds=float(window_request["window_start_seconds"]),
        window_duration_seconds=float(window_request["window_duration_seconds"]),
        cache_version=SUBTITLE_WINDOW_CACHE_VERSION,
        backend_scope=backend_scope,
    )
    cached_window_body = _read_subtitle_cache(app, cached_window_key)
    manifest = read_subtitle_window_manifest(
        app,
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        backend_scope=backend_scope,
    )
    clean_path = clean_rel_path(rel_path)

    def _finalize_window(
        vtt_text: str,
        coverage_ranges: list[dict[str, float]],
        *,
        cache_hit: bool,
        inflight_waited: bool,
    ) -> dict[str, object]:
        payload = _subtitle_window_payload(
            rel_path=clean_path,
            subtitle_stream_index=subtitle_stream_index,
            file_size=file_size,
            language=language,
            window_request=window_request,
            media_duration_seconds=media_duration_seconds,
            coverage_ranges=coverage_ranges,
            vtt_text=vtt_text,
            cache_hit=cache_hit,
        )
        backfill_scheduled = _maybe_schedule_subtitle_window_backfill(
            app,
            rel_path=rel_path,
            subtitle_stream_index=subtitle_stream_index,
            base_url=base_url,
            file_size=file_size,
            media_duration_seconds=media_duration_seconds,
            window_request=window_request,
            response_payload=payload,
            window_status=str(window_request.get("window_status") or ""),
            backend_id=backend_id,
            pinned_backend_id=pinned_backend_id,
            pinned_version=pinned_version,
            source_version=source_version,
            backend_fingerprint=backend_fingerprint,
            local_path=local_path,
            fallback_used=fallback_used,
            rclone_client=rclone_client,
            rclone_target=rclone_target,
            preserve_legacy_key=preserve_legacy_key,
            backend_scope=backend_scope,
        )
        _log_subtitle_window_request(
            app,
            rel_path=clean_path,
            subtitle_stream_index=subtitle_stream_index,
            requested_window_status=requested_window_status,
            window_request=window_request,
            cache_hit=cache_hit,
            inflight_waited=inflight_waited,
            request_started_at=request_started_at,
            response_payload=payload,
            background_backfill_scheduled=backfill_scheduled,
        )
        return payload

    if cached_window_body is not None:
        return _finalize_window(
            cached_window_body.decode("utf-8", "replace"),
            manifest.get("coverage_ranges", []),
            cache_hit=True,
            inflight_waited=False,
        )
    owner, inflight_entry = _acquire_subtitle_window_inflight(app, cached_window_key)
    if not owner:
        event = inflight_entry.get("event")
        if isinstance(event, _THREAD_EVENT_TYPE):
            event.wait()
    cached_window_body = _read_subtitle_cache(app, cached_window_key)
    manifest = read_subtitle_window_manifest(
        app,
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        backend_scope=backend_scope,
    )
    if cached_window_body is not None:
        # A concurrent request can observe the cached VTT body before the owner
        # has finished writing the updated coverage manifest. If the window is
        # not yet covered and an inflight extraction still exists, wait for it
        # to finish so cache-hit callers see the finalized manifest.
        coverage_ranges = manifest.get("coverage_ranges", [])
        if not subtitle_window_is_covered(
            coverage_ranges,
            window_start_seconds=float(window_request["window_start_seconds"]),
            window_end_seconds=float(window_request["window_end_seconds"]),
        ):
            inflight_entry = _peek_subtitle_window_inflight(app, cached_window_key)
            event = inflight_entry.get("event") if isinstance(inflight_entry, dict) else None
            if isinstance(event, _THREAD_EVENT_TYPE):
                event.wait()
                cached_window_body = _read_subtitle_cache(app, cached_window_key)
                manifest = read_subtitle_window_manifest(
                    app,
                    rel_path=rel_path,
                    subtitle_stream_index=subtitle_stream_index,
                    file_size=file_size,
                    backend_scope=backend_scope,
                )
        return _finalize_window(
            cached_window_body.decode("utf-8", "replace"),
            manifest.get("coverage_ranges", []),
            cache_hit=True,
            inflight_waited=True,
        )
    local_stat_before = _local_stat_signature(local_path)
    input_url = _subtitle_input_url(
        base_url,
        rel_path,
        local_path=local_path,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
    )
    try:
        extracted_body = _run_ffmpeg_single_webvtt(
            ffmpeg_exe,
            input_url,
            subtitle_stream_index,
            app=app,
            rel_path=rel_path,
            codec_name=track_info.get("codec_name"),
            start_time_seconds=float(extraction_window["window_start_seconds"]),
            duration_seconds=float(extraction_window["window_duration_seconds"]),
            cancel_event=cancel_event,
            on_process=on_process,
        )
        if extracted_body is None:
            raise BrowserError(HTTPStatus.BAD_GATEWAY, "ffmpeg failed to convert subtitles to WebVTT.")
        extracted_text = extracted_body.decode("utf-8", "replace")
        if extracted_webvtt_needs_absolute_offset(
            extracted_text,
            start_time_seconds=float(extraction_window["window_start_seconds"]),
            window_duration_seconds=float(extraction_window["window_duration_seconds"]),
        ):
            extracted_text = offset_webvtt_text(
                extracted_text,
                float(extraction_window["window_start_seconds"]),
            )
        windowed_text = slice_webvtt_text_to_window(
            extracted_text,
            window_start_seconds=float(window_request["window_start_seconds"]),
            window_end_seconds=float(window_request["window_end_seconds"]),
        )
        if local_path is None or _local_stat_signature(local_path) == local_stat_before:
            _, manifest = store_subtitle_window_cache_entry(
                app,
                rel_path=rel_path,
                subtitle_stream_index=subtitle_stream_index,
                file_size=file_size,
                window_start_seconds=float(window_request["window_start_seconds"]),
                window_duration_seconds=float(window_request["window_duration_seconds"]),
                body=windowed_text.encode("utf-8"),
                backend_scope=backend_scope,
            )
        return _finalize_window(
            windowed_text,
            manifest.get("coverage_ranges", []),
            cache_hit=False,
            inflight_waited=False,
        )
    except BaseException as exc:
        inflight_entry["error"] = exc
        raise
    finally:
        _release_subtitle_window_inflight(app, cached_window_key, inflight_entry)


def _store_extracted_subtitle_track(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None,
    row: dict[str, object],
    body: bytes,
    backend_scope: str | None = None,
    write_cache: bool = True,
) -> dict[str, str]:
    if write_cache:
        cache_key = build_subtitle_cache_key(
            rel_path=rel_path,
            subtitle_stream_index=subtitle_stream_index,
            file_size=file_size,
            backend_scope=backend_scope,
        )
        _write_subtitle_cache(app, cache_key, body)
    return {
        "vtt": body.decode("utf-8", "replace"),
        "language": str(row.get("language") or ""),
    }


def _subtitle_backfill_job_key(
    *,
    rel_path: str,
    subtitle_stream_index: int,
    file_size: int | None,
    playback_sync_token: int | None = None,
    backend_scope: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "rel_path": clean_rel_path(rel_path),
        "subtitle_stream_index": int(subtitle_stream_index),
        "file_size": None if file_size is None else int(file_size),
        "playback_sync_token": playback_sync_token,
    }
    if backend_scope:
        payload["backend_scope"] = str(backend_scope)
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _run_subtitle_window_backfill(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    base_url: str,
    file_size: int | None,
    next_window_start_seconds: float,
    window_duration_seconds: float,
    media_duration_seconds: float | None,
    playback_sync_token: int | None,
    job_key: str,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    source_version: str | None = None,
    backend_fingerprint: str | None = None,
    local_path: Path | None = None,
    fallback_used: bool = False,
    rclone_client: Any = None,
    rclone_target: str | None = None,
    preserve_legacy_key: bool = False,
    backend_scope: str | None = None,
) -> None:
    try:
        with _subtitle_backfill_guard(app):
            cancel_event = _subtitle_backfill_cancel_events(app).get(job_key)
        def _set_backfill_proc(proc: subprocess.Popen[bytes] | None) -> None:
            with _subtitle_backfill_guard(app):
                procs = _subtitle_backfill_procs(app)
                if proc is None:
                    procs.pop(job_key, None)
                else:
                    procs[job_key] = proc

        cursor = max(0.0, float(next_window_start_seconds))
        while media_duration_seconds is None or cursor < media_duration_seconds:
            if cancel_event is not None and cancel_event.is_set():
                break
            if not _subtitle_backfill_request_is_current(
                app,
                rel_path=rel_path,
                subtitle_stream_index=subtitle_stream_index,
                playback_sync_token=playback_sync_token,
                backend_scope=backend_scope,
            ):
                break
            payload = extract_remote_subtitle_window_to_webvtt(
                app,
                rel_path=rel_path,
                subtitle_stream_index=subtitle_stream_index,
                base_url=base_url,
                file_size=file_size,
                window_start_seconds=cursor,
                window_duration_seconds=window_duration_seconds,
                window_status="backfill",
                playback_sync_token=playback_sync_token,
                backend_id=backend_id,
                pinned_backend_id=pinned_backend_id,
                pinned_version=pinned_version,
                source_version=source_version,
                backend_fingerprint=backend_fingerprint,
                local_path=local_path,
                fallback_used=fallback_used,
                rclone_client=rclone_client,
                rclone_target=rclone_target,
                preserve_legacy_key=preserve_legacy_key,
                cancel_event=cancel_event,
                on_process=_set_backfill_proc,
            )
            window_end_seconds = float(payload.get("window_end_seconds") or cursor)
            if window_end_seconds <= cursor:
                break
            cursor = window_end_seconds
            if media_duration_seconds is not None and cursor >= media_duration_seconds:
                break
    except Exception as exc:
        log_video_debug(
            app,
            "subtitle_window_backfill_failed",
            rel_path=clean_rel_path(rel_path),
            subtitle_stream_index=int(subtitle_stream_index),
            error=str(exc),
        )
    finally:
        with _subtitle_backfill_guard(app):
            jobs = _subtitle_backfill_jobs(app)
            current = jobs.get(job_key)
            if current is threading.current_thread():
                jobs.pop(job_key, None)
                _subtitle_backfill_cancel_events(app).pop(job_key, None)
                _subtitle_backfill_procs(app).pop(job_key, None)


def _maybe_schedule_subtitle_window_backfill(
    app: Any,
    *,
    rel_path: str,
    subtitle_stream_index: int,
    base_url: str,
    file_size: int | None,
    media_duration_seconds: float | None,
    window_request: dict[str, object],
    response_payload: dict[str, object],
    window_status: str,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    source_version: str | None = None,
    backend_fingerprint: str | None = None,
    local_path: Path | None = None,
    fallback_used: bool = False,
    rclone_client: Any = None,
    rclone_target: str | None = None,
    preserve_legacy_key: bool = False,
    backend_scope: str | None = None,
) -> bool:
    if str(window_status or "").strip().casefold() != "startup":
        return False
    next_window_start_seconds = float(response_payload.get("window_end_seconds") or 0.0)
    if media_duration_seconds is not None and next_window_start_seconds >= media_duration_seconds:
        return False
    coverage_ranges = response_payload.get("loaded_ranges")
    if (
        isinstance(coverage_ranges, list)
        and subtitle_window_is_covered(
            coverage_ranges,
            window_start_seconds=next_window_start_seconds,
            window_end_seconds=next_window_start_seconds + float(window_request["window_duration_seconds"]),
        )
    ):
        return False
    job_key = _subtitle_backfill_job_key(
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        file_size=file_size,
        playback_sync_token=(
            int(window_request["playback_sync_token"])
            if window_request.get("playback_sync_token") is not None
            else None
        ),
        backend_scope=backend_scope,
    )
    with _subtitle_backfill_guard(app):
        jobs = _subtitle_backfill_jobs(app)
        existing = jobs.get(job_key)
        if existing is not None and existing.is_alive():
            return False
        thread = threading.Thread(
            target=_run_subtitle_window_backfill,
            kwargs={
                "app": app,
                "rel_path": rel_path,
                "subtitle_stream_index": subtitle_stream_index,
                "base_url": base_url,
                "file_size": file_size,
                "next_window_start_seconds": next_window_start_seconds,
                "window_duration_seconds": float(window_request["window_duration_seconds"]),
                "media_duration_seconds": media_duration_seconds,
                "playback_sync_token": (
                    int(window_request["playback_sync_token"])
                    if window_request.get("playback_sync_token") is not None
                    else None
                ),
                "job_key": job_key,
                "backend_id": backend_id,
                "pinned_backend_id": pinned_backend_id,
                "pinned_version": pinned_version,
                "source_version": source_version,
                "backend_fingerprint": backend_fingerprint,
                "local_path": local_path,
                "fallback_used": fallback_used,
                "rclone_client": rclone_client,
                "rclone_target": rclone_target,
                "preserve_legacy_key": preserve_legacy_key,
                "backend_scope": backend_scope,
            },
            daemon=True,
            name=f"subtitle-window-backfill-{subtitle_stream_index}",
        )
        jobs[job_key] = thread
        _subtitle_backfill_cancel_events(app)[job_key] = threading.Event()
    log_video_debug(
        app,
        "subtitle_window_backfill_scheduled",
        rel_path=clean_rel_path(rel_path),
        subtitle_stream_index=int(subtitle_stream_index),
        next_window_start_seconds=next_window_start_seconds,
        window_duration_seconds=float(window_request["window_duration_seconds"]),
        playback_sync_token=(
            int(window_request["playback_sync_token"])
            if window_request.get("playback_sync_token") is not None
            else None
        ),
    )
    thread.start()
    return True


def _run_subprocess_capture(
    command: list[str],
    *,
    not_found_message: str,
    failure_message: str,
    cancel_event: threading.Event | None = None,
    on_process: Any | None = None,
) -> bytes:
    if (cancel_event is None and on_process is None) or (subprocess.run is not _ORIG_SUBPROCESS_RUN):
        if cancel_event is not None and cancel_event.is_set():
            raise BrowserError(HTTPStatus.BAD_GATEWAY, "Subtitle extraction cancelled.")
        try:
            proc = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        except FileNotFoundError as exc:
            raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, f"{not_found_message}: {exc}") from exc
        if proc.returncode != 0:
            message = proc.stderr.decode("utf-8", "replace").strip() or failure_message
            raise BrowserError(HTTPStatus.BAD_GATEWAY, message)
        return proc.stdout

    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, f"{not_found_message}: {exc}") from exc
    if callable(on_process):
        try:
            on_process(proc)
        except Exception:
            pass
    cancelled = False
    stdout_bytes = b""
    stderr_bytes = b""
    try:
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _kill_process_tree(proc)
                break
            time.sleep(0.05)
        try:
            stdout_bytes, stderr_bytes = proc.communicate(timeout=3.0)
        except Exception:
            _kill_process_tree(proc)
            stdout_bytes, stderr_bytes = b"", b""
    finally:
        if callable(on_process):
            try:
                on_process(None)
            except Exception:
                pass
    if cancelled:
        raise BrowserError(HTTPStatus.BAD_GATEWAY, "Subtitle extraction cancelled.")
    if proc.returncode != 0:
        message = stderr_bytes.decode("utf-8", "replace").strip() or failure_message
        raise BrowserError(HTTPStatus.BAD_GATEWAY, message)
    return stdout_bytes


def _convert_subtitle_file_to_webvtt(
    ffmpeg_exe: Path,
    subtitle_path: Path,
    *,
    app: Any | None = None,
    rel_path: str = "",
    subtitle_stream_index: int | None = None,
    codec_name: object = None,
    start_time_seconds: float = 0.0,
    duration_seconds: float | None = None,
) -> bytes:
    suffix = subtitle_path.suffix.casefold()
    raw_body = subtitle_path.read_bytes()
    raw_text: str | None = None
    if raw_body.lstrip().startswith(b"WEBVTT"):
        conversion_mode = "webvtt_passthrough"
        converted = raw_body
    elif suffix == ".vtt":
        conversion_mode = "vtt_suffix_passthrough"
        converted = raw_body
    elif suffix in {".ass", ".ssa"}:
        conversion_mode = "ass_parser"
        raw_text = raw_body.decode("utf-8", "replace")
        converted = convert_ass_text_to_webvtt(raw_text)
    else:
        conversion_mode = "ffmpeg_text_to_webvtt"
        command = [
            str(ffmpeg_exe),
            "-v",
            "error",
            "-i",
            str(subtitle_path),
            "-f",
            "webvtt",
            "-",
        ]
        converted = _run_subprocess_capture(
            command,
            not_found_message="ffmpeg was not found",
            failure_message="ffmpeg failed to convert subtitles to WebVTT.",
        )
    if getattr(app, "video_debug_logs", False):
        if raw_text is None:
            raw_text = raw_body.decode("utf-8", "replace")
        converted_text = raw_text if converted is raw_body else converted.decode("utf-8", "replace")
        _log_subtitle_conversion_debug(
            app,
            event="subtitle_conversion_debug",
            rel_path=rel_path,
            subtitle_stream_index=subtitle_stream_index,
            codec_name=codec_name,
            subtitle_path=subtitle_path,
            conversion_mode=conversion_mode,
            start_time_seconds=start_time_seconds,
            duration_seconds=duration_seconds,
            raw_subtitle_text=raw_text,
            converted_webvtt_text=converted_text,
        )
    return converted


def _extract_subtitle_via_copy_then_convert(
    ffmpeg_exe: Path,
    input_url: str,
    subtitle_stream_index: int,
    codec_name: object,
    *,
    app: Any | None = None,
    rel_path: str = "",
    start_time_seconds: float = 0.0,
    duration_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
    on_process: Any | None = None,
) -> bytes | None:
    suffix = subtitle_codec_copy_suffix(codec_name)
    if suffix is None:
        return None
    temp_path = SUBTITLE_CACHE_DIR / f"copy_{uuid.uuid4().hex}_{subtitle_stream_index}{suffix}"
    temp_path.parent.mkdir(parents=True, exist_ok=True)
    command = build_ffmpeg_subtitle_copy_command(
        ffmpeg_exe,
        input_url,
        subtitle_stream_index,
        temp_path,
        start_time_seconds=start_time_seconds,
        duration_seconds=duration_seconds,
    )
    try:
        _run_subprocess_capture(
            command,
            not_found_message="ffmpeg was not found",
            failure_message="ffmpeg failed to copy subtitle track.",
            cancel_event=cancel_event,
            on_process=on_process,
        )
        return _convert_subtitle_file_to_webvtt(
            ffmpeg_exe,
            temp_path,
            app=app,
            rel_path=rel_path,
            subtitle_stream_index=subtitle_stream_index,
            codec_name=codec_name,
            start_time_seconds=start_time_seconds,
            duration_seconds=duration_seconds,
        )
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _run_ffmpeg_single_webvtt(
    ffmpeg_exe: Path,
    input_url: str,
    subtitle_stream_index: int,
    *,
    app: Any | None = None,
    rel_path: str = "",
    codec_name: object = None,
    start_time_seconds: float = 0.0,
    duration_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
    on_process: Any | None = None,
) -> bytes | None:
    copied_body = _extract_subtitle_via_copy_then_convert(
        ffmpeg_exe,
        input_url,
        subtitle_stream_index,
        codec_name,
        app=app,
        rel_path=rel_path,
        start_time_seconds=start_time_seconds,
        duration_seconds=duration_seconds,
        cancel_event=cancel_event,
        on_process=on_process,
    )
    if copied_body is not None:
        return copied_body
    command = build_ffmpeg_webvtt_command(
        ffmpeg_exe,
        input_url,
        subtitle_stream_index,
        start_time_seconds=start_time_seconds,
        duration_seconds=duration_seconds,
    )
    if cancel_event is not None or on_process is not None:
        try:
            stdout_bytes = _run_subprocess_capture(
                command,
                not_found_message="ffmpeg was not found",
                failure_message="ffmpeg failed to convert subtitles to WebVTT.",
                cancel_event=cancel_event,
                on_process=on_process,
            )
        except BrowserError:
            return None
        _log_subtitle_conversion_debug(
            app,
            event="subtitle_conversion_debug",
            rel_path=rel_path,
            subtitle_stream_index=subtitle_stream_index,
            codec_name=codec_name,
            subtitle_path=None,
            conversion_mode="ffmpeg_direct_webvtt",
            start_time_seconds=start_time_seconds,
            duration_seconds=duration_seconds,
            raw_subtitle_text=None,
            converted_webvtt_text=stdout_bytes.decode("utf-8", "replace"),
        )
        return stdout_bytes
    try:
        proc = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except FileNotFoundError:
        return None
    if proc.returncode != 0:
        return None
    _log_subtitle_conversion_debug(
        app,
        event="subtitle_conversion_debug",
        rel_path=rel_path,
        subtitle_stream_index=subtitle_stream_index,
        codec_name=codec_name,
        conversion_mode="ffmpeg_direct_webvtt",
        start_time_seconds=start_time_seconds,
        duration_seconds=duration_seconds,
        converted_webvtt_text=proc.stdout.decode("utf-8", "replace"),
    )
    return proc.stdout


def _run_ffmpeg_batch_webvtt(
    ffmpeg_exe: Path,
    input_url: str,
    missing_rows: list[dict[str, object]],
    *,
    app: Any | None = None,
    rel_path: str = "",
) -> dict[int, bytes] | None:
    if not missing_rows:
        return {}
    temp_paths: list[Path] = []
    missing_indices: list[int] = []
    copyable_rows: list[dict[str, object]] = []
    try:
        for row in missing_rows:
            subtitle_stream_index = _stream_index_value(row.get("index"))
            if subtitle_stream_index is None:
                return None
            suffix = subtitle_codec_copy_suffix(row.get("codec_name"))
            if suffix is None:
                return None
            temp_path = SUBTITLE_CACHE_DIR / f"batch_{uuid.uuid4().hex}_{subtitle_stream_index}{suffix}"
            temp_path.parent.mkdir(parents=True, exist_ok=True)
            temp_paths.append(temp_path)
            missing_indices.append(subtitle_stream_index)
            copyable_rows.append(row)
        command = build_ffmpeg_batch_subtitle_copy_command(
            ffmpeg_exe,
            input_url,
            missing_indices,
            temp_paths,
        )
        try:
            proc = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        except FileNotFoundError:
            return None
        if proc.returncode != 0:
            return None
        results: dict[int, bytes] = {}
        for row, temp_path in zip(copyable_rows, temp_paths):
            subtitle_stream_index = _stream_index_value(row.get("index"))
            if subtitle_stream_index is None:
                return None
            try:
                body = _convert_subtitle_file_to_webvtt(
                    ffmpeg_exe,
                    temp_path,
                    app=app,
                    rel_path=rel_path,
                    subtitle_stream_index=subtitle_stream_index,
                    codec_name=row.get("codec_name"),
                )
            except (BrowserError, OSError):
                return None
            if body:
                results[subtitle_stream_index] = body
        return results
    finally:
        for temp_path in temp_paths:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def extract_all_remote_subtitles_to_webvtt(
    app: Any,
    *,
    rel_path: str,
    base_url: str,
    file_size: int | None = None,
    backend_id: str | None = None,
    pinned_backend_id: str | None = None,
    pinned_version: str | None = None,
    source_version: str | None = None,
    backend_fingerprint: str | None = None,
    local_path: Path | None = None,
    fallback_used: bool = False,
    rclone_client: Any = None,
    rclone_target: str | None = None,
    preserve_legacy_key: bool = False,
    cancel_event: threading.Event | None = None,
    on_process: Any | None = None,
) -> dict[str, object]:
    ffmpeg_exe, backend_scope, _probe_payload, track_rows, _track_info = _prepare_subtitle_extraction(
        app,
        rel_path=rel_path,
        base_url=base_url,
        file_size=file_size,
        backend_id=backend_id,
        pinned_backend_id=pinned_backend_id,
        pinned_version=pinned_version,
        source_version=source_version,
        backend_fingerprint=backend_fingerprint,
        local_path=local_path,
        fallback_used=fallback_used,
        rclone_client=rclone_client,
        rclone_target=rclone_target,
        preserve_legacy_key=preserve_legacy_key,
    )
    compatible_rows = [
        row for row in track_rows
        if subtitle_codec_supports_webvtt(row.get("codec_name"))
    ]
    tracks: dict[str, dict[str, str]] = {}
    if not compatible_rows:
        return {"status": "ok", "tracks": tracks}

    missing_rows: list[dict[str, object]] = []
    for row in compatible_rows:
        subtitle_stream_index = _stream_index_value(row.get("index"))
        if subtitle_stream_index is None or subtitle_stream_index < 0:
            continue
        cache_key = build_subtitle_cache_key(
            rel_path=rel_path,
            subtitle_stream_index=subtitle_stream_index,
            file_size=file_size,
            backend_scope=backend_scope,
        )
        cached_body = _read_subtitle_cache(app, cache_key)
        if cached_body is not None:
            tracks[str(subtitle_stream_index)] = {
                "vtt": cached_body.decode("utf-8", "replace"),
                "language": str(row.get("language") or ""),
            }
            continue
        missing_rows.append(row)

    if missing_rows:
        local_stat_before = _local_stat_signature(local_path)
        input_url = _subtitle_input_url(
            base_url,
            rel_path,
            local_path=local_path,
            backend_id=backend_id,
            pinned_backend_id=pinned_backend_id,
            pinned_version=pinned_version,
        )
        batch_results = _run_ffmpeg_batch_webvtt(
            ffmpeg_exe,
            input_url,
            missing_rows,
            app=app,
            rel_path=rel_path,
        )
        if batch_results is None:
            log_video_debug(
                app,
                "subtitle_batch_extract_failed",
                rel_path=rel_path,
                track_count=len(missing_rows),
            )
            for row in missing_rows:
                subtitle_stream_index = _stream_index_value(row.get("index"))
                if subtitle_stream_index is None:
                    continue
                body = _run_ffmpeg_single_webvtt(
                    ffmpeg_exe,
                    input_url,
                    subtitle_stream_index,
                    app=app,
                    rel_path=rel_path,
                    codec_name=row.get("codec_name"),
                )
                if body is None:
                    log_video_debug(
                        app,
                        "subtitle_track_extract_failed",
                        rel_path=rel_path,
                        subtitle_stream_index=subtitle_stream_index,
                    )
                    continue
                tracks[str(subtitle_stream_index)] = _store_extracted_subtitle_track(
                    app,
                    rel_path=rel_path,
                    subtitle_stream_index=subtitle_stream_index,
                    file_size=file_size,
                    row=row,
                    body=body,
                    backend_scope=backend_scope,
                    write_cache=(local_path is None or _local_stat_signature(local_path) == local_stat_before),
                )
        else:
            can_cache = local_path is None or _local_stat_signature(local_path) == local_stat_before
            for row in missing_rows:
                subtitle_stream_index = _stream_index_value(row.get("index"))
                if subtitle_stream_index is None:
                    continue
                body = batch_results.get(subtitle_stream_index)
                if body is None:
                    continue
                tracks[str(subtitle_stream_index)] = _store_extracted_subtitle_track(
                    app,
                    rel_path=rel_path,
                    subtitle_stream_index=subtitle_stream_index,
                    file_size=file_size,
                    row=row,
                    body=body,
                    backend_scope=backend_scope,
                    write_cache=can_cache,
                )

    return {"status": "ok", "tracks": tracks}


def handle_video_get(app: Any, path: str, query: str) -> tuple[HTTPStatus, dict]:
    endpoint = path.removeprefix(VIDEO_ENDPOINT_PREFIX)
    params = parse_qs(query, keep_blank_values=True)

    if endpoint == "library":
        from .media_library import parse_library_query

        rel_path, backend_id, active_only = parse_library_query(app, params)
        return HTTPStatus.OK, video_library_payload(
            app,
            rel_path=rel_path,
            backend_id=backend_id,
            active_only=active_only,
        )

    if endpoint == "status":
        video_config = getattr(app, "video_tools_config", None)
        ffmpeg_exe = getattr(video_config, "ffmpeg_exe", None)
        ffprobe_exe = getattr(video_config, "ffprobe_exe", None)
        compatibility_available = bool(
            getattr(video_config, "compatibility_available", False)
            if video_config is not None
            else False
        )
        status_session_id = params.get("id", [""])[0]
        session_status = video_session_manager(app).session_status_payload(status_session_id or None)
        return HTTPStatus.OK, {
            "status": "ok",
            "ffmpeg_available": ffmpeg_exe is not None,
            "ffprobe_available": ffprobe_exe is not None,
            "compatibility_available": compatibility_available,
            "native_only": not compatibility_available,
            "ffmpeg_path": str(ffmpeg_exe) if ffmpeg_exe is not None else None,
            "ffprobe_path": str(ffprobe_exe) if ffprobe_exe is not None else None,
            "endpoint_root": VIDEO_ENDPOINT_PREFIX.rstrip("/"),
            "query_keys": sorted(params),
            "backpressure_thresholds": {
                "low_water_seconds": float(getattr(video_config, "backpressure_low_water_seconds", 45.0) or 0.0),
                "medium_water_seconds": float(getattr(video_config, "backpressure_medium_water_seconds", 120.0) or 0.0),
                "high_water_seconds": float(getattr(video_config, "backpressure_high_water_seconds", 300.0) or 0.0),
                "max_water_seconds": float(getattr(video_config, "backpressure_max_water_seconds", 600.0) or 0.0),
            },
            "max_session_count": int(getattr(video_config, "max_concurrent_sessions", 8) or 8),
            "active_session": session_status["active_session"],
            "active_sessions": session_status["active_sessions"],
            "session_count": session_status["session_count"],
        }

    raise BrowserError(HTTPStatus.NOT_FOUND, "Video endpoint not found.")
