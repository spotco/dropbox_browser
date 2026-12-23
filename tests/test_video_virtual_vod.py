from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from http import HTTPStatus
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dropbox_browser.config import VideoToolsConfig
from dropbox_browser.video import (
    HLS_SEGMENT_DURATION_SECONDS,
    build_ffmpeg_hls_command,
    build_virtual_vod_playlist,
    parse_virtual_vod_segment_index,
    video_session_manager,
)

try:
    from tests.app_test_support import AppTestCase
    from tests.e2e.support.media_tools import resolve_ffmpeg, resolve_ffprobe
    from tests.support import SimulatedLsjsonResponse, SimulatedRclone, TestServer
except ImportError:
    from app_test_support import AppTestCase
    from e2e.support.media_tools import resolve_ffmpeg, resolve_ffprobe
    from support import SimulatedLsjsonResponse, SimulatedRclone, TestServer


REPO_ROOT = Path(__file__).resolve().parents[1]


def _resolve_media_tools() -> tuple[Path | None, Path | None]:
    try:
        return resolve_ffmpeg(REPO_ROOT), resolve_ffprobe(REPO_ROOT)
    except FileNotFoundError:
        return None, None


def _generate_synthetic_mkv_with_ass(ffmpeg_exe: Path, out_path: Path, *, duration_seconds: int = 15) -> None:
    ass_path = out_path.with_suffix(".ass")
    ass_lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 640",
        "PlayResY: 360",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,Arial,24,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for sec in range(0, duration_seconds, 3):
        end_sec = min(duration_seconds, sec + 2)
        ass_lines.append(
            f"Dialogue: 0,0:00:{sec:02d}.00,0:00:{end_sec:02d}.50,Default,,0,0,0,,Line at {sec}s"
        )
    ass_path.write_text("\n".join(ass_lines) + "\n", encoding="utf-8")
    subprocess.run(
        [
            str(ffmpeg_exe),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={duration_seconds}:size=320x240:rate=24",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration_seconds}",
            "-i",
            str(ass_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-map",
            "2:s:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-c:s",
            "ass",
            str(out_path),
        ],
        check=True,
    )


def _ffprobe_ts_start_time(ffprobe_exe: Path, ts_bytes: bytes) -> float:
    with tempfile.NamedTemporaryFile(suffix=".ts", delete=True) as tmp:
        tmp.write(ts_bytes)
        tmp.flush()
        out = subprocess.check_output(
            [
                str(ffprobe_exe),
                "-v",
                "error",
                "-show_entries",
                "format=start_time,duration",
                "-of",
                "json",
                tmp.name,
            ]
        )
    fmt = json.loads(out.decode("utf-8"))["format"]
    return float(fmt["start_time"])


class VideoVirtualVodUnitTests(unittest.TestCase):
    def test_build_virtual_vod_playlist_generates_complete_vod_mpegts_manifest(self) -> None:
        raw = build_virtual_vod_playlist(
            "sess-vod-1",
            duration_seconds=14.5,
            segment_duration=3.0,
        )
        text = raw.decode("utf-8")
        self.assertIn("#EXTM3U", text)
        self.assertIn("#EXT-X-VERSION:3", text)
        self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD", text)
        self.assertIn("#EXT-X-INDEPENDENT-SEGMENTS", text)
        self.assertIn("#EXT-X-ENDLIST", text)
        self.assertNotIn("#EXT-X-MAP:", text)
        self.assertIn("segment_00000.ts", text)
        self.assertIn("segment_00004.ts", text)
        self.assertNotIn("segment_00005.ts", text)
        # Check sum of EXTINF durations equals 14.5s
        durs = [
            float(line.split(":", 1)[1].rstrip(","))
            for line in text.splitlines()
            if line.startswith("#EXTINF:")
        ]
        self.assertEqual(len(durs), 5)
        self.assertAlmostEqual(sum(durs), 14.5, places=3)

    def test_build_virtual_vod_playlist_folds_tiny_trailing_remainder(self) -> None:
        raw = build_virtual_vod_playlist(
            "sess-vod-2",
            duration_seconds=12.1,
            segment_duration=3.0,
        )
        text = raw.decode("utf-8")
        durs = [
            float(line.split(":", 1)[1].rstrip(","))
            for line in text.splitlines()
            if line.startswith("#EXTINF:")
        ]
        self.assertEqual(len(durs), 4)
        self.assertAlmostEqual(sum(durs), 12.1, places=3)
        self.assertIn("#EXT-X-TARGETDURATION:4", text)

    def test_parse_virtual_vod_segment_index(self) -> None:
        self.assertEqual(parse_virtual_vod_segment_index("segment_00000.ts"), 0)
        self.assertEqual(parse_virtual_vod_segment_index("segment_00240.ts"), 240)
        self.assertIsNone(parse_virtual_vod_segment_index("segment_00000.m4s"))
        self.assertIsNone(parse_virtual_vod_segment_index("stream.m3u8"))
        self.assertIsNone(parse_virtual_vod_segment_index("init.mp4"))

    def test_build_ffmpeg_hls_command_virtual_vod_mpegts_uses_start_number_and_output_ts_offset(self) -> None:
        cmd = build_ffmpeg_hls_command(
            Path("ffmpeg"),
            "http://127.0.0.1:8000/file?path=movie.mkv",
            Path("/tmp/vod_gen_1.m3u8"),
            segment_base_url="/video/endpoints/session/file?id=abc&name=",
            start_time_seconds=720.0,
            segment_type="mpegts",
            segment_filename_pattern="segment_%05d.ts",
            start_number=240,
            output_ts_offset_seconds=720.0,
        )
        self.assertIn("mpegts", cmd)
        self.assertIn("-start_number", cmd)
        self.assertEqual(cmd[cmd.index("-start_number") + 1], "240")
        self.assertIn("-output_ts_offset", cmd)
        self.assertEqual(cmd[cmd.index("-output_ts_offset") + 1], "720")
        self.assertNotIn("-hls_fmp4_init_filename", cmd)


class VideoVirtualVodIntegrationTests(AppTestCase):
    def _build_vod_app(self, mkv_bytes: bytes, *, rel_path: str = "anime/ep01.mkv"):
        ffmpeg_exe, ffprobe_exe = _resolve_media_tools()
        if ffmpeg_exe is None or ffprobe_exe is None:
            self.skipTest("vendored ffmpeg/ffprobe unavailable")
        name = Path(rel_path).name
        parent = str(Path(rel_path).parent).replace("\\", "/")
        rclone = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(
                        items=[{"Name": parent, "Path": parent, "IsDir": True, "Size": 0, "ModTime": "2026-01-01T00:00:00Z"}]
                    )
                ],
                f"dropbox:{parent}": [
                    SimulatedLsjsonResponse(
                        items=[{"Name": name, "Path": name, "IsDir": False, "Size": len(mkv_bytes), "ModTime": "2026-01-01T00:00:00Z"}]
                    )
                ],
                f"dropbox:{rel_path}": [
                    SimulatedLsjsonResponse(
                        items=[{"Name": name, "Path": name, "IsDir": False, "Size": len(mkv_bytes), "ModTime": "2026-01-01T00:00:00Z"}]
                    )
                ],
            },
            cat_data={f"dropbox:{rel_path}": mkv_bytes},
        )
        video_cfg = VideoToolsConfig(
            ffmpeg_exe=ffmpeg_exe,
            ffprobe_exe=ffprobe_exe,
            ffmpeg_preset="ultrafast",
            ffmpeg_read_rate=0.0,
        )
        return self._build_app(rclone, local_root=None, workers=1, video_tools_config=video_cfg), ffmpeg_exe, ffprobe_exe

    def test_virtual_vod_real_ffmpeg_full_playlist_seek_and_cleanup(self) -> None:
        ffmpeg_exe, ffprobe_exe = _resolve_media_tools()
        if ffmpeg_exe is None or ffprobe_exe is None:
            self.skipTest("vendored ffmpeg/ffprobe unavailable")
        with tempfile.TemporaryDirectory() as td:
            mkv_path = Path(td) / "ep01.mkv"
            _generate_synthetic_mkv_with_ass(ffmpeg_exe, mkv_path, duration_seconds=18)
            mkv_bytes = mkv_path.read_bytes()

        app, _, _ = self._build_vod_app(mkv_bytes)
        with TestServer(app) as server:
            # 1. Start Virtual VOD session at start_time_seconds=9 (segment 3 of 6) with forced ASS burn-in
            form = urlencode({
                "path": "anime/ep01.mkv",
                "source": "remote",
                "client_id": "ios-vod-test-1",
                "start_time_seconds": "9",
                "subtitle_stream_index": "2",
                "force_subtitle_burn_in": "1",
                "virtual_vod": "1",
            }).encode("utf-8")
            req = Request(
                server.base_url + "/video/endpoints/session",
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urlopen(req, timeout=30) as resp:
                self.assertEqual(resp.status, HTTPStatus.OK)
                payload = json.loads(resp.read().decode("utf-8"))

            self.assertTrue(payload.get("virtual_vod"))
            self.assertEqual(payload.get("vod_segment_count"), 6)
            self.assertAlmostEqual(float(payload.get("vod_segment_duration_seconds") or 0), HLS_SEGMENT_DURATION_SECONDS, places=2)
            self.assertEqual(float(payload.get("encoded_media_start_seconds")), 9.0)
            self.assertGreaterEqual(float(payload.get("encoded_media_end_seconds") or 0), 12.0)
            self.assertTrue(isinstance(payload.get("encoded_ranges"), list) and len(payload["encoded_ranges"]) >= 1)
            sid = str(payload["session_id"])

            # 2. Fetch VOD stream.m3u8: must contain full 6 segments + VOD + ENDLIST
            with urlopen(server.base_url + payload["playlist_url"], timeout=10) as resp:
                m3u8 = resp.read().decode("utf-8")
            self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD", m3u8)
            self.assertIn("#EXT-X-ENDLIST", m3u8)
            for idx in range(6):
                self.assertIn(f"segment_{idx:05d}.ts", m3u8)

            # 3. Fetch segment_00003.ts (start segment = 9s) -> must be valid MPEG-TS with start_time >= 9.0s
            seg3_url = f"{server.base_url}/video/endpoints/session/file?id={sid}&name=segment_00003.ts"
            with urlopen(seg3_url, timeout=20) as resp:
                self.assertEqual(resp.status, HTTPStatus.OK)
                self.assertEqual(resp.headers.get("Content-Type"), "video/mp2t")
                seg3_bytes = resp.read()
            self.assertGreater(len(seg3_bytes), 1000)
            seg3_start = _ffprobe_ts_start_time(ffprobe_exe, seg3_bytes)
            self.assertGreaterEqual(seg3_start, 9.0)

            mgr = video_session_manager(app)
            gen_before_back_seek = mgr._sessions[sid].vod_generation

            # 4. Backward seek to unencoded segment_00000.ts (0s) -> server transparently restarts FFmpeg at 0s
            seg0_url = f"{server.base_url}/video/endpoints/session/file?id={sid}&name=segment_00000.ts"
            with urlopen(seg0_url, timeout=30) as resp:
                self.assertEqual(resp.status, HTTPStatus.OK)
                seg0_bytes = resp.read()
            self.assertGreater(len(seg0_bytes), 1000)
            seg0_start = _ffprobe_ts_start_time(ffprobe_exe, seg0_bytes)
            self.assertLess(seg0_start, 3.0)
            gen_after_back_seek = mgr._sessions[sid].vod_generation
            self.assertGreater(gen_after_back_seek, gen_before_back_seek)

            # Status endpoint reports updated Virtual VOD encoded_media_start_seconds + encoded_ranges
            with urlopen(f"{server.base_url}/video/endpoints/status?id={sid}", timeout=10) as resp:
                status_payload = json.loads(resp.read().decode("utf-8"))
            active_sess = status_payload["active_sessions"][0]
            self.assertTrue(active_sess.get("virtual_vod"))
            self.assertEqual(float(active_sess.get("encoded_media_start_seconds")), 0.0)
            self.assertGreaterEqual(float(active_sess.get("encoded_media_end_seconds") or 0), 3.0)
            self.assertTrue(any(float(r["start"]) <= 0.01 and float(r["end"]) >= 3.0 for r in active_sess.get("encoded_ranges") or []))

            # 5. Re-requesting already-encoded segment_00003.ts serves from disk without restarting FFmpeg
            with urlopen(seg3_url, timeout=10) as resp:
                self.assertEqual(resp.status, HTTPStatus.OK)
                self.assertEqual(len(resp.read()), len(seg3_bytes))
            self.assertEqual(mgr._sessions[sid].vod_generation, gen_after_back_seek)

            # 6. Out-of-bounds segment index returns 404
            with self.assertRaises(HTTPError) as oob_err:
                urlopen(f"{server.base_url}/video/endpoints/session/file?id={sid}&name=segment_00099.ts", timeout=5)
            self.assertEqual(oob_err.exception.code, HTTPStatus.NOT_FOUND)

            # 7. Stop session cleanly removes session and terminates all FFmpeg processes
            stop_req = Request(
                server.base_url + "/video/endpoints/session/stop",
                data=urlencode({"id": sid, "client_id": "ios-vod-test-1"}).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urlopen(stop_req, timeout=10) as resp:
                self.assertEqual(resp.status, HTTPStatus.OK)
            self.assertEqual(len(mgr._sessions), 0)

    def test_virtual_vod_forward_jump_restarts_encoder_with_aligned_timestamps(self) -> None:
        ffmpeg_exe, ffprobe_exe = _resolve_media_tools()
        if ffmpeg_exe is None or ffprobe_exe is None:
            self.skipTest("vendored ffmpeg/ffprobe unavailable")
        with tempfile.TemporaryDirectory() as td:
            mkv_path = Path(td) / "long.mkv"
            _generate_synthetic_mkv_with_ass(ffmpeg_exe, mkv_path, duration_seconds=24)
            mkv_bytes = mkv_path.read_bytes()

        app, _, _ = self._build_vod_app(mkv_bytes, rel_path="anime/long.mkv")
        with TestServer(app) as server:
            form = urlencode({
                "path": "anime/long.mkv",
                "source": "remote",
                "client_id": "ios-vod-test-2",
                "start_time_seconds": "0",
                "subtitle_stream_index": "2",
                "force_subtitle_burn_in": "1",
                "virtual_vod": "1",
            }).encode("utf-8")
            req = Request(
                server.base_url + "/video/endpoints/session",
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            sid = str(payload["session_id"])
            mgr = video_session_manager(app)
            session = mgr._sessions[sid]

            # Remove any already-produced segment_00007.ts and halt the initial encoder so
            # requesting segment_00007.ts (21s) is guaranteed to exercise on-demand forward seek restart.
            with session._vod_lock:
                if session.process.poll() is None:
                    session.process.kill()
                    session.process.wait(timeout=2)
                seg7_path = session.session_dir / "segment_00007.ts"
                if seg7_path.exists():
                    seg7_path.unlink()
                gen_before = session.vod_generation

            seg7_url = f"{server.base_url}/video/endpoints/session/file?id={sid}&name=segment_00007.ts"
            with urlopen(seg7_url, timeout=30) as resp:
                self.assertEqual(resp.status, HTTPStatus.OK)
                seg7_bytes = resp.read()
            self.assertGreater(len(seg7_bytes), 1000)
            seg7_start = _ffprobe_ts_start_time(ffprobe_exe, seg7_bytes)
            self.assertGreaterEqual(seg7_start, 21.0)
            self.assertGreater(session.vod_generation, gen_before)

    def test_seek_with_audio_copy_and_transcoded_video_aligns_fmp4_segment_start_times(self) -> None:
        ffmpeg_exe, ffprobe_exe = _resolve_media_tools()
        if ffmpeg_exe is None or ffprobe_exe is None:
            self.skipTest("vendored ffmpeg/ffprobe unavailable")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            mkv_path = td_path / "long_gop.mkv"
            # Fixed 10-second GOP (240 frames @ 24fps) so seeking to 14.5s lands
            # 4.5s past the 10.0s keyframe cluster — matching real anime MKVs.
            subprocess.run(
                [
                    str(ffmpeg_exe),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=duration=26:size=320x240:rate=24",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000:duration=26",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-g",
                    "240",
                    "-keyint_min",
                    "240",
                    "-sc_threshold",
                    "0",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-ac",
                    "2",
                    "-ar",
                    "48000",
                    str(mkv_path),
                ],
                check=True,
            )
            out_dir = td_path / "hls"
            out_dir.mkdir()
            playlist_path = out_dir / "stream.m3u8"
            cmd = build_ffmpeg_hls_command(
                ffmpeg_exe,
                str(mkv_path),
                playlist_path,
                segment_base_url="/video/endpoints/session/file?id=test&name=",
                start_time_seconds=14.5,
                copy_video=False,
                copy_audio=True,
                video_preset="ultrafast",
            )
            subprocess.run(cmd, cwd=out_dir, check=True)

            init_bytes = (out_dir / "init.mp4").read_bytes()

            def _probe_segment_streams(seg_name: str) -> dict[str, float]:
                combined = td_path / f"probe_{seg_name}.mp4"
                combined.write_bytes(init_bytes + (out_dir / seg_name).read_bytes())
                raw = subprocess.check_output(
                    [
                        str(ffprobe_exe),
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=codec_type,start_time",
                        "-of",
                        "json",
                        str(combined),
                    ]
                )
                return {
                    str(stream["codec_type"]): float(stream["start_time"])
                    for stream in json.loads(raw.decode("utf-8"))["streams"]
                }

            seg0 = _probe_segment_streams("segment_00000.m4s")
            self.assertIn("video", seg0)
            self.assertIn("audio", seg0)
            # Without output "-ss 0", video start_time was ~4.5s while audio was 0.0s.
            self.assertLess(seg0["video"], 0.25)
            self.assertLess(seg0["audio"], 0.25)
            self.assertLess(abs(seg0["video"] - seg0["audio"]), 0.25)

            playlist_text = playlist_path.read_text(encoding="utf-8")
            extinfs = [
                float(line.split(":", 1)[1].rstrip(","))
                for line in playlist_text.splitlines()
                if line.startswith("#EXTINF:")
            ]
            self.assertGreaterEqual(len(extinfs), 3)
            seg2 = _probe_segment_streams("segment_00002.m4s")
            expected_seg2_start = extinfs[0] + extinfs[1]
            # Segment tfdt must stay aligned with cumulative #EXTINF times so
            # hls.js in-session seeks never land in a multi-second buffer hole.
            self.assertLess(abs(seg2["video"] - expected_seg2_start), 0.35)


if __name__ == "__main__":
    unittest.main()
