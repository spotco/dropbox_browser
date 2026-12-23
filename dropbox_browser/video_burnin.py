"""Forced subtitle burn-in support for HLS compatibility sessions.

When the video player's "Force Subtitle Burn-in" switch is enabled, a selected
WebVTT-compatible (text) subtitle stream is rendered into the HLS output by
ffmpeg's libass video filter instead of being mounted as a sidecar WebVTT
overlay. Bitmap (PGS) burn-in uses the bitmap overlay graph in
:mod:`dropbox_browser.video`.

This module owns the pure text-subtitle burn-in helpers, clean ``.ass``
conversion, windowed/cancellable extraction, and multi-phase HLS playlist
stitching so ``video.py`` and ``handlers.py`` stay focused on session lifecycle.
"""

from __future__ import annotations

import math
import re
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import urlencode


def forced_burnin_requested(force_flag: object, subtitle_stream_index: object) -> bool:
    """Return True only when the client explicitly asked for forced burn-in
    and a subtitle stream index was actually provided."""
    if force_flag is None or force_flag is False:
        return False
    if isinstance(force_flag, str):
        if force_flag.strip() != "1":
            return False
    elif not force_flag:
        return False
    return subtitle_stream_index is not None


def _escape_subtitles_filter_path(path_text: str) -> str:
    """Escape a path for use inside ffmpeg's ``subtitles`` / ``ass`` filter argument.

    The path is expected to be relative with forward slashes (the caller passes
    a name inside the ffmpeg working directory). Filter option parsing treats
    ``:`` and ``'`` specially, and the value is wrapped in single quotes by the
    caller, so escape those characters.
    """
    escaped = str(path_text).replace("\\", "/")
    escaped = escaped.replace("'", r"\'")
    escaped = escaped.replace(":", r"\:")
    return escaped


# Headerless SRT files get an implicit libass script with PlayResY=288, so a
# Fontsize value is expressed in 288ths of the video frame height. The WebVTT
# overlay's CSS font size is expressed in CSS pixels of the displayed video
# box. Converting between the two:
#   Fontsize = css_font_size_px * SUBTITLE_BURNIN_PLAYRES_Y / display_height_px
SUBTITLE_BURNIN_PLAYRES_Y = 288
SUBTITLE_BURNIN_DEFAULT_FONT_SIZE = 16
SUBTITLE_BURNIN_FONT_NAME = "Liberation Sans"
SUBTITLE_BURNIN_FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"


def burnin_fonts_dir() -> Path | None:
    """Return the packaged subtitle font directory when bundled fonts exist on disk."""
    try:
        if SUBTITLE_BURNIN_FONTS_DIR.is_dir() and any(
            entry.is_file() and entry.suffix.lower() in {".ttf", ".otf"}
            for entry in SUBTITLE_BURNIN_FONTS_DIR.iterdir()
        ):
            return SUBTITLE_BURNIN_FONTS_DIR
    except OSError:
        return None
    return None


def scale_burnin_font_size(
    font_size_px: int | None,
    display_height_px: int | None,
    video_height_px: int | None,
) -> int | None:
    """Convert the overlay CSS font size into libass Fontsize units.

    ``display_height_px`` is the client's rendered video box height in CSS
    pixels. When it is unknown, fall back to the video's own pixel height so
    the burned-in text occupies the same fraction of the frame as
    ``font_size_px`` pixels would of a video shown at native resolution.
    """
    if font_size_px is None or int(font_size_px) <= 0:
        return None
    reference_height = display_height_px or video_height_px
    if not reference_height or int(reference_height) <= 0:
        return int(font_size_px)
    scaled = (
        float(font_size_px)
        * SUBTITLE_BURNIN_PLAYRES_Y
        / float(reference_height)
    )
    return max(1, int(round(scaled)))


def scale_burnin_offset_px(
    offset_px: int | None,
    display_height_px: int | None,
    video_height_px: int | None,
) -> int | None:
    """Scale an overlay CSS pixel offset into burned-in frame pixels.

    MarginV is expressed in PlayResY (288) units like Fontsize, so the same
    conversion applies. Returns the offset clamped to >= 0; None passes
    through so no MarginV is emitted.
    """
    if offset_px is None:
        return None
    scaled = float(offset_px) * SUBTITLE_BURNIN_PLAYRES_Y / float(
        display_height_px or video_height_px or SUBTITLE_BURNIN_PLAYRES_Y
    )
    return max(0, int(round(scaled)))


def build_force_style_arg(
    *,
    stroke_enabled: bool = True,
    shadow_enabled: bool = True,
    font_size_px: int | None = None,
    offset_px: int | None = None,
    background_enabled: bool = False,
    font_name: str | None = None,
) -> str:
    """Map the shared subtitle style options onto an ASS ``force_style`` string.

    Mirrors the WebVTT overlay semantics:
    - stroke enabled renders a plain glyph outline (``BorderStyle=1`` with
      ``Outline=2``, or ``Outline=0`` when disabled) approximating the
      overlay's text-shadow stroke,
    - background enabled takes precedence and renders an opaque box
      (``BorderStyle=3`` + opaque ``BackColour``),
    - shadow enabled adds the drop shadow component,
    - positive ``offset_px`` moves subtitles up like the overlay does.
    """
    parts: list[str] = []
    normalized_font_name = str(font_name or "").strip()
    if normalized_font_name:
        parts.append(f"Fontname={normalized_font_name}")
    if background_enabled:
        parts.extend([
            "BorderStyle=3",
            "Outline=1",
            "BackColour=&H00000000",
        ])
    elif stroke_enabled:
        parts.extend([
            "BorderStyle=1",
            "Outline=2",
        ])
    else:
        parts.extend([
            "BorderStyle=1",
            "Outline=0",
        ])
    if shadow_enabled:
        parts.append("Shadow=2")
    else:
        parts.append("Shadow=0")
    if font_size_px is not None and int(font_size_px) > 0:
        parts.append(f"Fontsize={int(font_size_px)}")
    if offset_px is not None and int(offset_px) != 0:
        parts.append(f"MarginV={max(0, int(offset_px))}")
    return ",".join(parts)


def build_text_subtitle_burnin_filter(
    subtitle_path: Path | str,
    *,
    stroke_enabled: bool = True,
    shadow_enabled: bool = True,
    font_size_px: int | None = None,
    offset_px: int | None = None,
    background_enabled: bool = False,
    font_name: str | None = None,
    fonts_dir: Path | str | None = None,
) -> str:
    """Build the ``subtitles`` filter fragment for burned-in text subtitles."""
    if isinstance(subtitle_path, Path):
        path_text = PurePosixPath(subtitle_path.as_posix()).as_posix()
    else:
        path_text = str(subtitle_path)
    force_style = build_force_style_arg(
        stroke_enabled=stroke_enabled,
        shadow_enabled=shadow_enabled,
        font_size_px=font_size_px,
        offset_px=offset_px,
        background_enabled=background_enabled,
        font_name=font_name,
    )
    escaped = _escape_subtitles_filter_path(path_text)
    fragment = f"subtitles=filename='{escaped}'"
    if fonts_dir is not None and str(fonts_dir).strip():
        fonts_text = fonts_dir.as_posix() if isinstance(fonts_dir, Path) else str(fonts_dir)
        fragment += f":fontsdir='{_escape_subtitles_filter_path(fonts_text)}'"
    return f"{fragment}:force_style='{force_style}'"


def build_ass_burnin_filter(
    ass_path: Path | str,
    *,
    fonts_dir: Path | str | None = None,
) -> str:
    """Build the fast ``format=yuv420p,ass=filename=...`` filter fragment.

    Using a pre-styled ``.ass`` file with ``ass=`` avoids ffmpeg's SRT demuxer
    overhead and fontconfig misses from inline ``<font>`` tags (~20% faster than
    clean SRT and ~3.5x faster than unsanitized SRT on 10-bit anime).
    """
    if isinstance(ass_path, Path):
        path_text = PurePosixPath(ass_path.as_posix()).as_posix()
    else:
        path_text = str(ass_path)
    escaped = _escape_subtitles_filter_path(path_text)
    fragment = f"format=yuv420p,ass=filename='{escaped}'"
    if fonts_dir is not None and str(fonts_dir).strip():
        fonts_text = fonts_dir.as_posix() if isinstance(fonts_dir, Path) else str(fonts_dir)
        fragment += f":fontsdir='{_escape_subtitles_filter_path(fonts_text)}'"
    return fragment


def _format_srt_timestamp(total_seconds: float) -> str:
    total_ms = max(0, int(round(total_seconds * 1000)))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _format_ass_timestamp(total_seconds: float) -> str:
    total_cs = max(0, int(round(total_seconds * 100)))
    hours, remainder = divmod(total_cs, 360_000)
    minutes, remainder = divmod(remainder, 6_000)
    seconds, centis = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centis:02d}"


_SRT_TIMING_RE = re.compile(
    r"^(\d{2,}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2,}):(\d{2}):(\d{2})[,.](\d{3})\s*$"
)


def _parse_srt_timing_line(line: str) -> tuple[float, float] | None:
    match = _SRT_TIMING_RE.match(line.strip())
    if match is None:
        return None
    parts = [int(group) for group in match.groups()]
    start = parts[0] * 3600 + parts[1] * 60 + parts[2] + parts[3] / 1000.0
    end = parts[4] * 3600 + parts[5] * 60 + parts[6] + parts[7] / 1000.0
    return start, end


def _shift_srt_timing_line(line: str, delta_seconds: float) -> str | None:
    parsed = _parse_srt_timing_line(line)
    if parsed is None:
        return None
    start, end = parsed
    shifted_start = start + delta_seconds
    shifted_end = end + delta_seconds
    if shifted_end <= 0:
        return None
    return (
        f"{_format_srt_timestamp(shifted_start)} --> {_format_srt_timestamp(shifted_end)}"
    )


def rebase_srt_text(text: str, start_time_seconds: float) -> str:
    """Shift extracted SRT cues so they align with a seek-started HLS session.

    The HLS encode starts at ``start_time_seconds``, so cues must be shifted
    back by that amount; cues that end before the seek point are dropped.
    """
    normalized = str(text or "").replace("\r\n", "\n")
    if start_time_seconds <= 0:
        return normalized
    out_blocks: list[str] = []
    for block in re.split(r"\n\n+", normalized.strip()):
        trimmed = block.strip()
        if not trimmed:
            continue
        lines = trimmed.split("\n")
        timing_idx = 0
        if len(lines) > 1 and "-->" not in lines[0] and "-->" in lines[1]:
            timing_idx = 1
        shifted = _shift_srt_timing_line(lines[timing_idx], -start_time_seconds)
        if shifted is None:
            continue
        lines[timing_idx] = shifted
        out_blocks.append("\n".join(lines))
    return "\n\n".join(out_blocks) + ("\n" if out_blocks else "")


def rebase_srt_file(path: Path, start_time_seconds: float) -> bool:
    """Rebase an extracted SRT in place for a seek-started session.

    Returns True when any cue changed or was dropped.
    """
    if start_time_seconds <= 0:
        return False
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    rebased = rebase_srt_text(raw, start_time_seconds)
    if rebased == raw:
        return False
    path.write_text(rebased, encoding="utf-8", newline="")
    return True


_FONT_TAG_PATTERN = re.compile(r"</?font\b[^>]*>", re.IGNORECASE)
_OTHER_TAG_PATTERN = re.compile(r"</?(?![biu]>)[a-zA-Z][a-zA-Z0-9]*\b[^>]*>", re.IGNORECASE)
_ASS_OVERRIDE_BLOCK_PATTERN = re.compile(r"\{[^}]*\}")
_SIMPLE_ASS_TAG_PATTERN = re.compile(r"\\([biu])([01])\b", re.IGNORECASE)
_HTML_BOLD_OPEN = re.compile(r"<b>", re.IGNORECASE)
_HTML_BOLD_CLOSE = re.compile(r"</b>", re.IGNORECASE)
_HTML_ITALIC_OPEN = re.compile(r"<i>", re.IGNORECASE)
_HTML_ITALIC_CLOSE = re.compile(r"</i>", re.IGNORECASE)
_HTML_UNDERLINE_OPEN = re.compile(r"<u>", re.IGNORECASE)
_HTML_UNDERLINE_CLOSE = re.compile(r"</u>", re.IGNORECASE)


def _strip_ass_override_block(match: re.Match[str]) -> str:
    body = match.group(0)[1:-1]
    kept = [f"\\{m.group(1).lower()}{m.group(2)}" for m in _SIMPLE_ASS_TAG_PATTERN.finditer(body)]
    return "{" + "".join(kept) + "}" if kept else ""


def sanitize_srt_text(text: str) -> str:
    """Strip ASS-to-SRT markup tags that override burn-in styling.

    ffmpeg's ASS/SRT conversion emits tags like ``<font face="Cabin" size="75">``
    or inline ``{\\fn...}`` overrides; libass honors them and would trigger
    expensive fontconfig lookups and override ``force_style`` sizing. Inner
    text and italic/bold/underline markers are preserved.
    """
    cleaned = _FONT_TAG_PATTERN.sub("", text)
    cleaned = _OTHER_TAG_PATTERN.sub("", cleaned)
    cleaned = _ASS_OVERRIDE_BLOCK_PATTERN.sub(_strip_ass_override_block, cleaned)
    return cleaned


def sanitize_srt_file(path: Path) -> bool:
    """Rewrite an extracted SRT in place without font/size markup.

    Returns True when any line changed.
    """
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    out = []
    changed = False
    for line in raw.splitlines(keepends=True):
        cleaned = sanitize_srt_text(line)
        if cleaned != line:
            changed = True
        out.append(cleaned)
    if changed:
        path.write_text("".join(out), encoding="utf-8", newline="")
    return changed


def _srt_cue_lines_to_ass_text(lines: list[str]) -> str:
    text = "\\N".join(line.strip() for line in lines if line is not None)
    text = _HTML_BOLD_OPEN.sub(r"{\\b1}", text)
    text = _HTML_BOLD_CLOSE.sub(r"{\\b0}", text)
    text = _HTML_ITALIC_OPEN.sub(r"{\\i1}", text)
    text = _HTML_ITALIC_CLOSE.sub(r"{\\i0}", text)
    text = _HTML_UNDERLINE_OPEN.sub(r"{\\u1}", text)
    text = _HTML_UNDERLINE_CLOSE.sub(r"{\\u0}", text)
    return text


def srt_to_burnin_ass_text(
    srt_text: str,
    *,
    stroke_enabled: bool = True,
    shadow_enabled: bool = True,
    font_size_px: int | None = None,
    offset_px: int | None = None,
    background_enabled: bool = False,
    font_name: str = SUBTITLE_BURNIN_FONT_NAME,
) -> str | None:
    """Convert sanitized, rebased SRT text into a clean pre-styled ASS script.

    Returns ``None`` if ``srt_text`` contains no parseable SRT timing blocks.
    """
    normalized = str(srt_text or "").replace("\r\n", "\n").lstrip("\ufeff").strip()
    if not normalized:
        return None
    dialogues: list[str] = []
    for block in re.split(r"\n\n+", normalized):
        trimmed = block.strip()
        if not trimmed:
            continue
        lines = trimmed.split("\n")
        timing_idx = 0
        if len(lines) > 1 and "-->" not in lines[0] and "-->" in lines[1]:
            timing_idx = 1
        parsed = _parse_srt_timing_line(lines[timing_idx])
        if parsed is None:
            continue
        start_s, end_s = parsed
        if end_s <= 0:
            continue
        body_lines = lines[timing_idx + 1 :]
        ass_body = _srt_cue_lines_to_ass_text(body_lines).strip()
        if not ass_body:
            continue
        dialogues.append(
            f"Dialogue: 0,{_format_ass_timestamp(start_s)},{_format_ass_timestamp(end_s)},Default,,0,0,0,,{ass_body}"
        )
    if not dialogues:
        return None

    if background_enabled:
        border_style = 3
        outline = 1
        back_colour = "&H00000000"
    elif stroke_enabled:
        border_style = 1
        outline = 2
        back_colour = "&H00000000"
    else:
        border_style = 1
        outline = 0
        back_colour = "&H00000000"
    shadow = 2 if shadow_enabled else 0
    fontsize = int(font_size_px) if (font_size_px is not None and int(font_size_px) > 0) else SUBTITLE_BURNIN_DEFAULT_FONT_SIZE
    margin_v = max(0, int(offset_px)) if (offset_px is not None and int(offset_px) != 0) else 10

    resolved_font_name = str(font_name or SUBTITLE_BURNIN_FONT_NAME).strip() or SUBTITLE_BURNIN_FONT_NAME
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResY: {SUBTITLE_BURNIN_PLAYRES_Y}\n"
        "ScaledBorderAndShadow: yes\n"
        "WrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{resolved_font_name},{fontsize},&H00FFFFFF,&H000000FF,&H00000000,{back_colour},"
        f"0,0,0,0,100,100,0,0,{border_style},{outline},{shadow},2,10,10,{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    return header + "\n".join(dialogues) + "\n"


def build_srt_extraction_command(
    ffmpeg_exe: Path | str,
    input_url: str,
    output_path: Path | str,
    *,
    subtitle_stream_index: int,
    start_time_seconds: float | None = None,
    duration_seconds: float | None = None,
) -> list[str]:
    """Build the ffmpeg command that extracts one text subtitle stream to SRT.

    When ``start_time_seconds`` or ``duration_seconds`` is omitted, the full
    stream is extracted (no ``-ss``); seek alignment is handled by
    :func:`rebase_srt_file`. When a window is requested, ``-ss`` / ``-t`` /
    ``-copyts`` precede ``-i`` so ffmpeg seeks directly to the window clusters
    while preserving original file timestamps for consistent rebasing.
    """
    protocol_args = ["-protocol_whitelist", "file"] if str(input_url).startswith("file:") else []
    window_args: list[str] = []
    if start_time_seconds is not None and float(start_time_seconds) > 0:
        window_args.extend(["-ss", f"{float(start_time_seconds):.3f}".rstrip("0").rstrip(".")])
    if duration_seconds is not None and float(duration_seconds) > 0:
        window_args.extend(["-t", f"{float(duration_seconds):.3f}".rstrip("0").rstrip(".")])
    if window_args:
        window_args.append("-copyts")
    command = [
        str(ffmpeg_exe),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *protocol_args,
        *window_args,
        "-i",
        str(input_url),
        "-vn",
        "-an",
        "-dn",
        "-map",
        f"0:{int(subtitle_stream_index)}",
        "-f",
        "srt",
        str(output_path),
    ]
    return command


def extract_subtitle_stream_to_srt(
    ffmpeg_exe: Path | str,
    input_url: str,
    output_path: Path,
    *,
    subtitle_stream_index: int,
    timeout_seconds: float = 120.0,
    start_time_seconds: float | None = None,
    duration_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
    on_process: Callable[[subprocess.Popen[bytes] | None], None] | None = None,
) -> bool:
    """Extract one text subtitle stream (full or windowed) to ``output_path``.

    Returns True when the SRT file exists afterwards and is non-empty.
    Raises :class:`RuntimeError` when ffmpeg fails outright so the caller can
    surface a session-create error instead of silently dropping subtitles.
    """
    command = build_srt_extraction_command(
        ffmpeg_exe,
        input_url,
        output_path,
        subtitle_stream_index=subtitle_stream_index,
        start_time_seconds=start_time_seconds,
        duration_seconds=duration_seconds,
    )
    if cancel_event is None and on_process is None:
        try:
            completed = subprocess.run(  # noqa: S603 - fixed argv list
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=timeout_seconds,
                check=False,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"ffmpeg was not found: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Subtitle burn-in extraction timed out.") from exc
        if completed.returncode != 0:
            detail = ""
            if completed.stderr:
                detail = completed.stderr.decode("utf-8", "replace").strip()[:400]
            raise RuntimeError(f"Subtitle burn-in extraction failed: {detail}")
        return output_path.exists() and output_path.stat().st_size > 0

    from .rclone import _kill_process_tree

    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv list
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"ffmpeg was not found: {exc}") from exc
    if callable(on_process):
        try:
            on_process(proc)
        except Exception:
            pass
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    cancelled = False
    timed_out = False
    stderr_bytes = b""
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _kill_process_tree(proc)
                break
            rc = proc.poll()
            if rc is not None:
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process_tree(proc)
                break
            time.sleep(0.05)
        try:
            _, stderr_bytes = proc.communicate(timeout=3.0)
        except Exception:
            _kill_process_tree(proc)
            stderr_bytes = b""
    finally:
        if callable(on_process):
            try:
                on_process(None)
            except Exception:
                pass

    if cancelled:
        raise RuntimeError("Subtitle burn-in extraction cancelled.")
    if timed_out:
        raise RuntimeError("Subtitle burn-in extraction timed out.")
    if proc.returncode != 0:
        detail = stderr_bytes.decode("utf-8", "replace").strip()[:400] if stderr_bytes else ""
        raise RuntimeError(f"Subtitle burn-in extraction failed: {detail}")
    return output_path.exists() and output_path.stat().st_size > 0


def build_srt_window_extraction_command(
    ffmpeg_exe: Path | str,
    input_url: str,
    *,
    subtitle_stream_index: int,
    start_time_seconds: float = 0.0,
) -> list[str]:
    """Build a streaming ffmpeg command that copies video timestamps to stderr
    (``mkvtimestamp_v2``) and flushes SRT cues to stdout so the caller can stop
    reading HTTP bytes at an exact media timestamp even on sparse subtitle tracks.
    """
    protocol_args = ["-protocol_whitelist", "file"] if str(input_url).startswith("file:") else []
    seek_args: list[str] = []
    if float(start_time_seconds) > 0:
        seek_args = ["-ss", f"{float(start_time_seconds):.3f}".rstrip("0").rstrip(".")]
    return [
        str(ffmpeg_exe),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        *protocol_args,
        *seek_args,
        "-copyts",
        "-i",
        str(input_url),
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        "-flush_packets",
        "1",
        "-f",
        "mkvtimestamp_v2",
        "pipe:2",
        "-map",
        f"0:{int(subtitle_stream_index)}",
        "-flush_packets",
        "1",
        "-f",
        "srt",
        "pipe:1",
    ]


def extract_subtitle_window_to_srt(
    ffmpeg_exe: Path | str,
    input_url: str,
    output_path: Path,
    *,
    subtitle_stream_index: int,
    start_time_seconds: float = 0.0,
    end_time_seconds: float,
    timeout_seconds: float = 90.0,
    cancel_event: threading.Event | None = None,
) -> bool:
    """Extract subtitle cues in ``[start_time_seconds, end_time_seconds]`` and
    stop ffmpeg as soon as the video stream passes ``end_time_seconds``.

    Unlike ``-t`` on a sparse subtitle stream (which causes ffmpeg to read 100%
    of a multi-GB MKV waiting for the next subtitle packet), watching the copied
    video stream's ``mkvtimestamp_v2`` timestamps stops HTTP reads right at the
    window boundary (~1-2% of a 6.5 GB Blu-ray movie).
    """
    from .rclone import _kill_process_tree

    command = build_srt_window_extraction_command(
        ffmpeg_exe,
        input_url,
        subtitle_stream_index=subtitle_stream_index,
        start_time_seconds=start_time_seconds,
    )
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv list
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"ffmpeg was not found: {exc}") from exc

    stdout_chunks: list[bytes] = []

    def _drain_stdout() -> None:
        pipe = proc.stdout
        if pipe is None:
            return
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                stdout_chunks.append(chunk)
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    out_thread = threading.Thread(target=_drain_stdout, daemon=True, name="burnin-win-stdout")
    out_thread.start()

    target_end_ms = max(0, int(round(float(end_time_seconds) * 1000.0)))
    reached_window_end = False
    cancelled = False
    timed_out = False
    error_lines: list[str] = []

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        _kill_process_tree(proc)

    timer = threading.Timer(max(5.0, float(timeout_seconds)), _on_timeout)
    timer.daemon = True
    timer.start()

    try:
        err_pipe = proc.stderr
        if err_pipe is not None:
            for raw_line in err_pipe:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    _kill_process_tree(proc)
                    break
                text = raw_line.decode("utf-8", "replace").strip()
                if not text or text.startswith("#"):
                    continue
                if text.lstrip("-").isdigit():
                    if int(text) >= target_end_ms:
                        reached_window_end = True
                        try:
                            proc.terminate()
                        except OSError:
                            _kill_process_tree(proc)
                        break
                elif len(error_lines) < 20:
                    error_lines.append(text)
    finally:
        timer.cancel()
        if proc.poll() is None:
            try:
                proc.wait(timeout=1.5)
            except Exception:
                _kill_process_tree(proc)
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass
        out_thread.join(timeout=2.0)

    if cancelled:
        raise RuntimeError("Subtitle burn-in extraction cancelled.")
    if timed_out and not reached_window_end:
        raise RuntimeError("Subtitle burn-in extraction timed out.")
    if not reached_window_end and proc.returncode not in (0, None):
        detail = " | ".join(error_lines)[:400]
        raise RuntimeError(f"Subtitle burn-in extraction failed: {detail}")

    srt_bytes = b"".join(stdout_chunks)
    if not srt_bytes.strip():
        return False
    output_path.write_bytes(srt_bytes)
    return True


_EXTINF_RE = re.compile(r"^#EXTINF:([0-9]+(?:\.[0-9]+)?)\s*,")
_TARGETDURATION_RE = re.compile(r"^#EXT-X-TARGETDURATION:(\d+)")
_MAP_URI_RE = re.compile(r'^#EXT-X-MAP:URI="([^"]+)"')


def parse_hls_phase_playlist(playlist_text: str) -> dict[str, Any]:
    """Parse one FFmpeg phase ``.m3u8`` playlist into structured segments."""
    target_duration = 0
    init_uri = ""
    segments: list[tuple[float, str]] = []
    has_endlist = False
    pending_extinf: float | None = None
    for raw_line in str(playlist_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "#EXT-X-ENDLIST":
            has_endlist = True
            continue
        td_match = _TARGETDURATION_RE.match(line)
        if td_match is not None:
            target_duration = max(target_duration, int(td_match.group(1)))
            continue
        map_match = _MAP_URI_RE.match(line)
        if map_match is not None:
            init_uri = map_match.group(1)
            continue
        extinf_match = _EXTINF_RE.match(line)
        if extinf_match is not None:
            pending_extinf = float(extinf_match.group(1))
            continue
        if line.startswith("#"):
            continue
        if pending_extinf is not None:
            segments.append((pending_extinf, line))
            pending_extinf = None
    total_duration = sum(dur for dur, _uri in segments)
    return {
        "target_duration": target_duration,
        "init_uri": init_uri,
        "segments": segments,
        "has_endlist": has_endlist,
        "total_duration": total_duration,
    }


def _rewrite_session_asset_uri(session_id: str, uri: str) -> str:
    text = str(uri or "").strip()
    if not text:
        return text
    if text.startswith("/video/endpoints/session/file?"):
        return text
    return "/video/endpoints/session/file?" + urlencode({"id": session_id, "name": text})


def stitch_hls_phase_playlists(
    session_id: str,
    phase_playlists: list[dict[str, Any]],
    *,
    all_complete: bool,
    default_target_duration: int = 3,
) -> bytes:
    """Compose a single spec-compliant HLS v7 fMP4 playlist across phases.

    Inserts ``#EXT-X-DISCONTINUITY`` and each phase's ``#EXT-X-MAP`` between
    adjacent non-empty phases, and emits ``#EXT-X-ENDLIST`` only when
    ``all_complete`` is True.
    """
    non_empty = [p for p in phase_playlists if p.get("segments")]
    max_td = max(
        [int(default_target_duration)]
        + [int(p.get("target_duration") or 0) for p in non_empty]
        + [int(math.ceil(dur)) for p in non_empty for dur, _ in p["segments"]]
    )
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        f"#EXT-X-TARGETDURATION:{max(1, max_td)}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:EVENT",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        "#EXT-X-START:TIME-OFFSET=0,PRECISE=YES",
    ]
    for idx, phase in enumerate(non_empty):
        if idx > 0:
            lines.append("#EXT-X-DISCONTINUITY")
        init_uri = _rewrite_session_asset_uri(session_id, str(phase.get("init_uri") or ""))
        if init_uri:
            lines.append(f'#EXT-X-MAP:URI="{init_uri}"')
        for dur, seg_uri in phase["segments"]:
            lines.append(f"#EXTINF:{dur:.6f},")
            lines.append(_rewrite_session_asset_uri(session_id, seg_uri))
    if all_complete:
        lines.append("#EXT-X-ENDLIST")
    return ("\n".join(lines) + "\n").encode("utf-8")


def log_fields_for_session(
    *,
    force_subtitle_burn_in: bool,
    burnin_mode: str | None,
    srt_name: str | None,
) -> dict[str, Any]:
    """Structured debug fields for ``session_create_start`` logging."""
    fields: dict[str, Any] = {
        "force_subtitle_burn_in": bool(force_subtitle_burn_in),
    }
    if burnin_mode is not None:
        fields["burnin_mode"] = str(burnin_mode)
    if srt_name is not None:
        fields["burnin_subtitle_file"] = str(srt_name)
    return fields
