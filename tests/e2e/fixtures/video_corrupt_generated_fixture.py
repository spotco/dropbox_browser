from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
from tests.e2e.support.media_tools import resolve_ffmpeg  # noqa: E402


def _generate_clean_mkv(ffmpeg_exe: Path, output_path: Path, *, duration_seconds: int = 24) -> None:
    proc = subprocess.run(
        [
            str(ffmpeg_exe),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size=320x180:rate=15:duration={duration_seconds}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={duration_seconds}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "30",
            "-keyint_min",
            "30",
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "libopus",
            "-b:a",
            "64k",
            str(output_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(REPO_ROOT),
        env=dict(os.environ),
    )
    if proc.returncode != 0 or not output_path.is_file():
        raise SystemExit(proc.stderr.strip() or "Failed to generate synthetic clean MKV")


def _generate_clean_mpeg4_bframe_avi(
    ffmpeg_exe: Path,
    output_path: Path,
    *,
    duration_seconds: int = 18,
    tone_hz: int = 440,
) -> None:
    """Generate a clean MPEG-4 B-frame AVI whose keyframes have pts_time=N/A (like Conan SDTV AVI)."""
    proc = subprocess.run(
        [
            str(ffmpeg_exe),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size=320x240:rate=15:duration={duration_seconds}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={tone_hz}:sample_rate=48000:duration={duration_seconds}",
            "-c:v",
            "mpeg4",
            "-bf",
            "2",
            "-g",
            "30",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "mp2",
            "-b:a",
            "64k",
            str(output_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(REPO_ROOT),
        env=dict(os.environ),
    )
    if proc.returncode != 0 or not output_path.is_file():
        raise SystemExit(proc.stderr.strip() or "Failed to generate synthetic MPEG-4 AVI")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    ffmpeg_exe = resolve_ffmpeg(REPO_ROOT)
    output_dir = Path(args.output_dir).resolve()
    videos_dir = output_dir / "Videos"
    videos_dir.mkdir(parents=True, exist_ok=True)

    clean_path = output_dir / "_clean_source.mkv"
    _generate_clean_mkv(ffmpeg_exe, clean_path, duration_seconds=24)
    raw = clean_path.read_bytes()

    # Mid-file zeroed hole (~30% to ~62% of file -> ~7s..15s zeroed)
    hole_bytes = bytearray(raw)
    start = int(len(hole_bytes) * 0.30)
    end = int(len(hole_bytes) * 0.62)
    hole_bytes[start:end] = b"\x00" * (end - start)
    hole_path = videos_dir / "corrupt-hole.mkv"
    hole_path.write_bytes(bytes(hole_bytes))

    # Truncated file (~60% of file)
    trunc_path = videos_dir / "corrupt-truncated.mkv"
    trunc_path.write_bytes(raw[: int(len(raw) * 0.60)])

    # Two clean MPEG-4 B-frame AVI episodes for playlist autoplay transition regression tests
    avi_ep1_path = videos_dir / "avi-ep1.avi"
    avi_ep2_path = videos_dir / "avi-ep2.avi"
    _generate_clean_mpeg4_bframe_avi(ffmpeg_exe, avi_ep1_path, duration_seconds=18, tone_hz=440)
    _generate_clean_mpeg4_bframe_avi(ffmpeg_exe, avi_ep2_path, duration_seconds=12, tone_hz=550)

    fixture = {
        "scenario": "video-corrupt-recovery-generated-media",
        "entries": [
            {
                "path": "Videos",
                "type": "dir",
                "mod_time": "2026-12-20T12:00:00Z",
            },
            {
                "path": "Videos/corrupt-hole.mkv",
                "type": "file",
                "file_path": str(hole_path.resolve()),
                "mod_time": "2026-12-20T12:00:01Z",
            },
            {
                "path": "Videos/corrupt-truncated.mkv",
                "type": "file",
                "file_path": str(trunc_path.resolve()),
                "mod_time": "2026-12-20T12:00:02Z",
            },
            {
                "path": "Videos/avi-ep1.avi",
                "type": "file",
                "file_path": str(avi_ep1_path.resolve()),
                "mod_time": "2026-12-20T12:00:03Z",
            },
            {
                "path": "Videos/avi-ep2.avi",
                "type": "file",
                "file_path": str(avi_ep2_path.resolve()),
                "mod_time": "2026-12-20T12:00:04Z",
            },
        ],
        "video": {
            "use_real_media": True,
        },
    }
    sys.stdout.write(json.dumps(fixture))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
