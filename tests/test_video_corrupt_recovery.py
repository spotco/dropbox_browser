from __future__ import annotations

import json
import subprocess
import time
import unittest
from http import HTTPStatus
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dropbox_browser.config import load_app_config, load_video_tools_config
from dropbox_browser.read_resolver import ReadRequestContext
from dropbox_browser.video import find_next_playable_timestamp

try:
    from tests.app_test_support import AppTestCase
    from tests.support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, wait_until
except ImportError:
    from app_test_support import AppTestCase
    from support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, wait_until


class LatencyCountingRclone(SimulatedRclone):
    """SimulatedRclone with realistic per-call remote latency and operation counters."""

    def __init__(
        self,
        *args: object,
        lsjson_delay: float = 0.0,
        cat_delay: float = 0.0,
        **kwargs: object,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.lsjson_delay = float(lsjson_delay)
        self.cat_delay = float(cat_delay)
        self.lsjson_count = 0
        self.cat_count = 0

    def reset_counts(self) -> None:
        with self._lock:
            self.lsjson_count = 0
            self.cat_count = 0

    def lsjson(self, *args: object, **kwargs: object) -> list[dict[str, object]]:
        with self._lock:
            self.lsjson_count += 1
        if self.lsjson_delay > 0:
            time.sleep(self.lsjson_delay)
        return super().lsjson(*args, **kwargs)

    def stat(self, *args: object, **kwargs: object) -> dict[str, object]:
        with self._lock:
            self.lsjson_count += 1
        if self.lsjson_delay > 0:
            time.sleep(self.lsjson_delay)
        return super().stat(*args, **kwargs)

    def open_cat(
        self,
        target: str,
        offset: int | None = None,
        count: int | None = None,
        extra_args: object = (),
    ):
        del extra_args
        with self._lock:
            self.cat_count += 1
        if self.cat_delay > 0:
            time.sleep(self.cat_delay)
        return super().open_cat(target, offset=offset, count=count)


def _generate_synthetic_clean_mkv(ffmpeg_exe: Path, output_path: Path, *, duration_seconds: int = 24) -> None:
    """Generate a compact synthetic MKV with keyframes every 2s and audio."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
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
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0 or not output_path.is_file():
        raise RuntimeError(f"Failed to generate synthetic MKV: {proc.stderr}")


def _zero_byte_range(source_path: Path, dest_path: Path, *, start_frac: float, end_frac: float) -> tuple[int, int]:
    raw = bytearray(source_path.read_bytes())
    size = len(raw)
    start = max(0, min(size, int(size * start_frac)))
    end = max(start, min(size, int(size * end_frac)))
    raw[start:end] = b"\x00" * (end - start)
    dest_path.write_bytes(bytes(raw))
    return start, end


class VideoCorruptRecoveryTests(AppTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        tools = load_video_tools_config(load_app_config())
        if tools.ffmpeg_exe is None or tools.ffprobe_exe is None:
            raise unittest.SkipTest("ffmpeg/ffprobe unavailable")
        cls.ffmpeg_exe = tools.ffmpeg_exe
        cls.ffprobe_exe = tools.ffprobe_exe

    def _make_server(
        self,
        files_by_name: dict[str, Path],
        *,
        lsjson_delay: float = 0.0,
        cat_delay: float = 0.0,
    ) -> tuple[TestServer, object, LatencyCountingRclone, dict[str, str]]:
        rclone_files: dict[str, bytes] = {}
        listing_items: list[dict[str, object]] = []
        lsjson_responses: dict[str, list[SimulatedLsjsonResponse]] = {}
        versions_by_name: dict[str, str] = {}
        for name, path in files_by_name.items():
            data = path.read_bytes()
            rclone_files[f"dropbox:{name}"] = data
            item = {
                "Path": name,
                "Name": name,
                "Size": len(data),
                "IsDir": False,
                "MimeType": "video/x-matroska",
                "ModTime": "2026-12-20T00:00:00Z",
                "ID": f"id:{name}",
            }
            listing_items.append(item)
            lsjson_responses[f"dropbox:{name}"] = [SimulatedLsjsonResponse(items=[item])]
        lsjson_responses["dropbox:"] = [SimulatedLsjsonResponse(items=listing_items)]
        rclone = LatencyCountingRclone(
            lsjson_responses=lsjson_responses,
            cat_data=rclone_files,
            lsjson_delay=lsjson_delay,
            cat_delay=cat_delay,
        )
        tools = load_video_tools_config(load_app_config())
        # Keep production readrate pacing enabled to reproduce the real stall bug.
        app = self._build_app(rclone, local_root=None, video_tools_config=tools)
        for name in files_by_name:
            resolved = app.resolve_read_source(
                ReadRequestContext(rel_path=name, requested_backend_id="dropbox")
            )
            versions_by_name[name] = resolved.source_version
        rclone.reset_counts()
        server = TestServer(app)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return server, app, rclone, versions_by_name

    def _http_json(self, url: str, *, data: bytes | None = None) -> tuple[int, dict[str, object]]:
        req = Request(url, data=data, method="POST" if data is not None else "GET")
        if data is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
        try:
            with urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(body)
            except Exception:
                return exc.code, {"raw": body}

    def test_corrupt_mid_file_hole_exposes_media_error_and_next_playable_skip(self) -> None:
        clean_path = self.temp_dir / "clean.mkv"
        hole_path = self.temp_dir / "synthetic_corrupt_hole.mkv"
        _generate_synthetic_clean_mkv(self.ffmpeg_exe, clean_path, duration_seconds=24)
        # Zero out a middle section (~30% to ~62% of the file -> ~7s to ~15s)
        _zero_byte_range(clean_path, hole_path, start_frac=0.30, end_frac=0.62)

        server, _app, _rclone, _versions = self._make_server({"synthetic_corrupt_hole.mkv": hole_path})
        base = server.base_url

        # 1. Start HLS session from 0s; ffmpeg should hit the zeroed hole and
        #    report media_error with error_at_seconds and resume_at_seconds on /status.
        body = urlencode(
            {
                "path": "synthetic_corrupt_hole.mkv",
                "path_schema": "2",
                "source": "remote",
                "start_time_seconds": "0",
            }
        ).encode("utf-8")
        status, created = self._http_json(f"{base}/video/endpoints/session", data=body)
        self.assertEqual(status, HTTPStatus.OK, created)
        session_id = str(created["session_id"])

        observed_error: dict[str, object] = {}

        def _has_resolved_media_error() -> bool:
            st, payload = self._http_json(
                f"{base}/video/endpoints/status?id={session_id}"
            )
            if st != HTTPStatus.OK:
                return False
            sessions = payload.get("active_sessions") or []
            if not sessions:
                return False
            media_error = sessions[0].get("media_error")
            if isinstance(media_error, dict) and media_error.get("detected") and media_error.get("resolved"):
                observed_error.clear()
                observed_error.update(media_error)
                return True
            return False

        self.assertTrue(
            wait_until(_has_resolved_media_error, timeout=15.0, interval=0.2),
            "Expected /video/endpoints/status to report resolved media_error for corrupt MKV hole",
        )
        error_at = observed_error.get("error_at_seconds")
        resume_at = observed_error.get("resume_at_seconds")
        self.assertIsInstance(error_at, (int, float))
        self.assertIsInstance(resume_at, (int, float))
        self.assertGreater(float(error_at), 2.0)
        self.assertLess(float(error_at), 13.0)
        self.assertGreater(float(resume_at), float(error_at) + 2.0)
        self.assertLess(float(resume_at), 23.0)
        self.assertFalse(bool(observed_error.get("premature_eof")))

        # 2. Direct /video/endpoints/next-playable endpoint should agree and locate
        #    the next playable section after the hole.
        q = urlencode(
            {
                "path": "synthetic_corrupt_hole.mkv",
                "path_schema": "2",
                "source": "remote",
                "after_seconds": f"{float(error_at):.3f}",
            }
        )
        np_status, np_payload = self._http_json(f"{base}/video/endpoints/next-playable?{q}")
        self.assertEqual(np_status, HTTPStatus.OK, np_payload)
        self.assertIsNotNone(np_payload.get("resume_at_seconds"))
        self.assertGreater(float(np_payload["resume_at_seconds"]), float(error_at) + 2.0)
        self.assertFalse(bool(np_payload.get("premature_eof")))

        # 3. Starting a resumed HLS session at resume_at_seconds must produce a valid
        #    playable segment cleanly without stalling.
        resume_body = urlencode(
            {
                "path": "synthetic_corrupt_hole.mkv",
                "path_schema": "2",
                "source": "remote",
                "start_time_seconds": f"{float(resume_at):.3f}",
            }
        ).encode("utf-8")
        r_status, r_created = self._http_json(f"{base}/video/endpoints/session", data=resume_body)
        self.assertEqual(r_status, HTTPStatus.OK, r_created)
        self.assertGreater(float(r_created.get("encoded_media_end_seconds") or 0), 0.0)

    def test_corrupt_truncated_file_reports_premature_eof_without_resume_target(self) -> None:
        clean_path = self.temp_dir / "clean_trunc.mkv"
        trunc_path = self.temp_dir / "synthetic_truncated.mkv"
        _generate_synthetic_clean_mkv(self.ffmpeg_exe, clean_path, duration_seconds=24)
        raw = clean_path.read_bytes()
        trunc_path.write_bytes(raw[: int(len(raw) * 0.60)])

        server, _app, _rclone, _versions = self._make_server({"synthetic_truncated.mkv": trunc_path})
        base = server.base_url

        q = urlencode(
            {
                "path": "synthetic_truncated.mkv",
                "path_schema": "2",
                "source": "remote",
                "after_seconds": "13.0",
            }
        )
        status, payload = self._http_json(f"{base}/video/endpoints/next-playable?{q}")
        self.assertEqual(status, HTTPStatus.OK, payload)
        self.assertTrue(bool(payload.get("premature_eof")), payload)
        self.assertIsNone(payload.get("resume_at_seconds"))

    def test_pinned_remote_long_hole_avoids_lsjson_and_ffprobe_storm(self) -> None:
        """Repro for live Dropbox hang: pinned remote MKV with >40s hole + realistic remote latency.

        Previously:
        1. Session recovery probe used untagged pinned_version URL -> live rclone lsjson on every range read.
        2. find_next_playable_timestamp spawned 15-20 separate ffprobe processes for holes > 35s.
        With realistic remote latency, that caused 60-120s+ hangs.
        """
        clean_path = self.temp_dir / "clean_long.mkv"
        hole_path = self.temp_dir / "synthetic_long_hole.mkv"
        _generate_synthetic_clean_mkv(self.ffmpeg_exe, clean_path, duration_seconds=70)
        # Zero out ~15%..82% (~10s..57s, a ~47s hole wider than any 35s fixed window).
        _zero_byte_range(clean_path, hole_path, start_frac=0.15, end_frac=0.82)

        server, _app, rclone, versions = self._make_server(
            {"synthetic_long_hole.mkv": hole_path},
            lsjson_delay=0.12,
            cat_delay=0.12,
        )
        base = server.base_url
        pinned_version = versions["synthetic_long_hole.mkv"]

        # Part A: Active pinned remote HLS session hitting the >40s hole.
        body = urlencode(
            {
                "path": "synthetic_long_hole.mkv",
                "path_schema": "2",
                "backend": "dropbox",
                "pinned_backend": "dropbox",
                "pinned_version": pinned_version,
                "start_time_seconds": "0",
            }
        ).encode("utf-8")
        status, created = self._http_json(f"{base}/video/endpoints/session", data=body)
        self.assertEqual(status, HTTPStatus.OK, created)
        session_id = str(created["session_id"])

        # Measure rclone calls AFTER session creation while recovery resolves.
        rclone.reset_counts()
        started = time.monotonic()
        observed_error: dict[str, object] = {}

        def _has_resolved_media_error() -> bool:
            st, payload = self._http_json(f"{base}/video/endpoints/status?id={session_id}")
            if st != HTTPStatus.OK:
                return False
            sessions = payload.get("active_sessions") or []
            if not sessions:
                return False
            media_error = sessions[0].get("media_error")
            if isinstance(media_error, dict) and media_error.get("detected") and media_error.get("resolved"):
                observed_error.clear()
                observed_error.update(media_error)
                return True
            return False

        self.assertTrue(
            wait_until(_has_resolved_media_error, timeout=8.0, interval=0.15),
            f"Pinned remote long-hole recovery timed out (lsjson={rclone.lsjson_count}, cat={rclone.cat_count})",
        )
        elapsed_session = time.monotonic() - started
        self.assertEqual(
            rclone.lsjson_count,
            0,
            f"Session recovery probe must not trigger per-range live rclone lsjson (got {rclone.lsjson_count})",
        )
        self.assertLessEqual(
            rclone.cat_count,
            8,
            f"Session recovery probe spawned too many rclone cat requests (got {rclone.cat_count})",
        )
        self.assertLess(elapsed_session, 8.0)
        error_at = float(observed_error["error_at_seconds"])
        resume_at = float(observed_error["resume_at_seconds"])
        self.assertGreater(error_at, 5.0)
        self.assertLess(error_at, 18.0)
        self.assertGreater(resume_at, error_at + 35.0)
        self.assertLess(resume_at, 69.0)
        self.assertFalse(bool(observed_error.get("premature_eof")))

        # Stop session cleanly before Part B.
        self._http_json(
            f"{base}/video/endpoints/session/stop",
            data=urlencode({"id": session_id}).encode("utf-8"),
        )

        # Part B: Direct pinned /video/endpoints/next-playable on the same >40s hole.
        rclone.reset_counts()
        np_started = time.monotonic()
        q = urlencode(
            {
                "path": "synthetic_long_hole.mkv",
                "path_schema": "2",
                "backend": "dropbox",
                "pinned_backend": "dropbox",
                "pinned_version": pinned_version,
                "after_seconds": f"{error_at:.3f}",
                "duration_seconds": "70",
            }
        )
        np_status, np_payload = self._http_json(f"{base}/video/endpoints/next-playable?{q}")
        np_elapsed = time.monotonic() - np_started
        self.assertEqual(np_status, HTTPStatus.OK, np_payload)
        self.assertIsNotNone(np_payload.get("resume_at_seconds"), np_payload)
        self.assertGreater(float(np_payload["resume_at_seconds"]), error_at + 35.0)
        self.assertFalse(bool(np_payload.get("premature_eof")))
        self.assertLessEqual(
            rclone.lsjson_count,
            1,
            f"/video/endpoints/next-playable must revalidate pinned_version once, not per range (got {rclone.lsjson_count})",
        )
        self.assertLessEqual(
            rclone.cat_count,
            5,
            f"/video/endpoints/next-playable spawned too many rclone cat requests (got {rclone.cat_count})",
        )
        self.assertLess(np_elapsed, 6.0)

    def test_clustered_micro_holes_skips_shattered_islands_and_never_loops(self) -> None:
        """Repro for S03E14 489.705s loop: closely spaced holes leave tiny <2s shattered islands.

        1. Recovery from the first hole must skip past shattered <4s islands and land directly
           on the first sustained playable run.
        2. Probing with after_seconds equal to a post-gap island timestamp must strictly advance
           forward and NEVER return resume_at_seconds <= after_seconds (no infinite loop).
        """
        clean_path = self.temp_dir / "clean_cluster.mkv"
        cluster_path = self.temp_dir / "synthetic_clustered_holes.mkv"
        _generate_synthetic_clean_mkv(self.ffmpeg_exe, clean_path, duration_seconds=44)
        raw = bytearray(clean_path.read_bytes())
        size = len(raw)
        # Create three consecutive holes separated by tiny ~1.2s intact islands:
        #   Hole 1: ~16%..30% (~7s..13s)
        #   Tiny island 1: ~30%..34% (~13s..15s, <2s)
        #   Hole 2: ~34%..48% (~15s..21s)
        #   Tiny island 2: ~48%..51% (~21s..22.5s, <2s)
        #   Hole 3: ~51%..64% (~22.5s..28s)
        #   Clean sustained video: ~64%..100% (~28s..44s, ~16s continuous)
        for s_frac, e_frac in ((0.16, 0.30), (0.34, 0.48), (0.51, 0.64)):
            s_idx = int(size * s_frac)
            e_idx = int(size * e_frac)
            raw[s_idx:e_idx] = b"\x00" * (e_idx - s_idx)
        cluster_path.write_bytes(bytes(raw))

        # 1. Probing from the first hole (~7s) must skip all tiny islands and land on the
        #    sustained clean section (~28s+), not stop on the tiny 13s or 21s islands.
        res1 = find_next_playable_timestamp(
            self.ffprobe_exe,
            f"file:{cluster_path}",
            after_seconds=7.0,
            duration_seconds=44.0,
        )
        self.assertFalse(bool(res1.get("premature_eof")), res1)
        self.assertIsNotNone(res1.get("resume_at_seconds"), res1)
        self.assertGreater(
            float(res1["resume_at_seconds"]),
            25.0,
            f"Expected recovery to skip shattered <4s islands and reach sustained clean video (~28s+), got {res1}",
        )

        # 2. Probing right at a post-gap island timestamp (e.g. ~22.0s, right after hole 2)
        #    must NEVER return resume_at_seconds <= after_seconds (which caused the 489.705s loop).
        for after_t in (14.0, 22.0):
            res_island = find_next_playable_timestamp(
                self.ffprobe_exe,
                f"file:{cluster_path}",
                after_seconds=after_t,
                duration_seconds=44.0,
            )
            resume_t = res_island.get("resume_at_seconds")
            self.assertIsNotNone(resume_t, res_island)
            self.assertGreater(
                float(resume_t),
                after_t + 0.5,
                f"Recovery at after_seconds={after_t} looped/failed to advance forward: {res_island}",
            )
            self.assertGreater(
                float(resume_t),
                25.0,
                f"Recovery from shattered island {after_t}s should reach sustained clean video (~28s+): {res_island}",
            )

        # 3. Probing inside the clean sustained tail right after resume_at_seconds must NOT
        #    misreport premature_eof even though earlier parts of the file had corrupt EBML holes.
        clean_after = float(res1["resume_at_seconds"]) + 1.0
        res_clean = find_next_playable_timestamp(
            self.ffprobe_exe,
            f"file:{cluster_path}",
            after_seconds=clean_after,
            duration_seconds=44.0,
        )
        self.assertFalse(bool(res_clean.get("premature_eof")), res_clean)
        self.assertEqual(res_clean.get("reason"), "no_media_error_found", res_clean)
        self.assertIsNone(res_clean.get("resume_at_seconds"), res_clean)

    def test_seek_into_corrupt_hole_returns_fast_422_with_resolved_resume_target(self) -> None:
        """Repro for S03E14 162.1s 502 retry loop: seeking right into/before a hole emits 0 segments.

        Previously: _wait_for_playlist ignored session.media_error_detected, waited the full 20s,
        and raised generic HTTP 502 -> client retried start_time_seconds over and over for 80s+.
        Expected: fail fast with HTTP 422 + resolved media_error/resume_at_seconds.
        """
        clean_path = self.temp_dir / "clean_seek_hole.mkv"
        hole_path = self.temp_dir / "synthetic_seek_hole.mkv"
        _generate_synthetic_clean_mkv(self.ffmpeg_exe, clean_path, duration_seconds=70)
        # Zero ~15%..82% (~10s..57s): seeking to 12.0s lands directly inside the hole (0 segments).
        _zero_byte_range(clean_path, hole_path, start_frac=0.15, end_frac=0.82)

        server, _app, _rclone, versions = self._make_server({"synthetic_seek_hole.mkv": hole_path})
        base = server.base_url
        pinned_version = versions["synthetic_seek_hole.mkv"]

        started = time.monotonic()
        body = urlencode(
            {
                "path": "synthetic_seek_hole.mkv",
                "path_schema": "2",
                "backend": "dropbox",
                "pinned_backend": "dropbox",
                "pinned_version": pinned_version,
                "start_time_seconds": "10.0",
                "force_video_transcode": "1",
            }
        ).encode("utf-8")
        status, payload = self._http_json(f"{base}/video/endpoints/session", data=body)
        elapsed = time.monotonic() - started

        self.assertEqual(
            status,
            HTTPStatus.UNPROCESSABLE_ENTITY,
            f"Expected fast HTTP 422 with media_error instead of generic 502 timeout (got {status} in {elapsed:.2f}s): {payload}",
        )
        self.assertLess(elapsed, 12.0, f"Session create waited too long before returning 422 ({elapsed:.2f}s)")
        self.assertIn(
            payload.get("error_code"),
            ("corrupt_container_data", "corrupt_decode_error", "corrupt_media_section"),
            payload,
        )
        resume_at = payload.get("resume_at_seconds")
        self.assertIsNotNone(resume_at, f"Expected resolved resume_at_seconds in 422 payload: {payload}")
        self.assertGreater(float(resume_at), 50.0, payload)
        self.assertFalse(bool(payload.get("premature_eof")), payload)

    def test_corrupt_mp4_zeroed_mdat_skips_via_keyframe_decode_probe(self) -> None:
        """Repro for S12E11 MP4 at 664s: intact moov index with zeroed mdat H.264 bitstream.

        Packet-level ffprobe sees intact moov PTS (no PTS gap), while ffmpeg hits
        'Invalid NAL unit size' / 'missing picture in access unit'. Recovery must
        detect the decode error and locate the next decodable keyframe past the zeroed mdat.
        """
        clean_mp4 = self.temp_dir / "clean_mdat.mp4"
        corrupt_mp4 = self.temp_dir / "synthetic_corrupt_mdat.mp4"
        clean_mp4.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(self.ffmpeg_exe),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=15:duration=45",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=45",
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
            "aac",
            "-b:a",
            "64k",
            "-movflags",
            "+faststart",
            str(clean_mp4),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # Zero ~25%..68% of the MP4 (inside mdat, keeping leading faststart moov intact -> ~11s..30s).
        _zero_byte_range(clean_mp4, corrupt_mp4, start_frac=0.25, end_frac=0.68)

        server, _app, _rclone, versions = self._make_server({"synthetic_corrupt_mdat.mp4": corrupt_mp4})
        base = server.base_url
        pinned_version = versions["synthetic_corrupt_mdat.mp4"]

        body = urlencode(
            {
                "path": "synthetic_corrupt_mdat.mp4",
                "path_schema": "2",
                "backend": "dropbox",
                "pinned_backend": "dropbox",
                "pinned_version": pinned_version,
                "start_time_seconds": "14.0",
                "force_video_transcode": "1",
            }
        ).encode("utf-8")
        started = time.monotonic()
        status, payload = self._http_json(f"{base}/video/endpoints/session", data=body)
        elapsed = time.monotonic() - started

        # Must either fail fast with 422+resume_at or start and resolve media_error promptly (never 502 timeout!).
        self.assertNotEqual(status, HTTPStatus.BAD_GATEWAY, f"Got 502 timeout in {elapsed:.2f}s: {payload}")
        if status == HTTPStatus.UNPROCESSABLE_ENTITY:
            resume_at = payload.get("resume_at_seconds")
        else:
            self.assertEqual(status, HTTPStatus.OK, payload)
            sid = str(payload["session_id"])
            observed: dict[str, object] = {}

            def _resolved() -> bool:
                st, p = self._http_json(f"{base}/video/endpoints/status?id={sid}")
                ss = p.get("active_sessions") or []
                me = ss[0].get("media_error") if ss else None
                if isinstance(me, dict) and me.get("detected") and me.get("resolved"):
                    observed.clear()
                    observed.update(me)
                    return True
                return False

            self.assertTrue(wait_until(_resolved, timeout=10.0, interval=0.15), "Expected media_error resolution for corrupt MP4 mdat")
            resume_at = observed.get("resume_at_seconds")
        self.assertIsNotNone(resume_at, f"Expected decodable keyframe resume_at past zeroed mdat: {payload}")
        self.assertGreater(float(resume_at), 26.0, f"Expected resume_at past ~30s zeroed mdat, got {resume_at}")
        self.assertLess(float(resume_at), 44.0)

    def test_healthy_mpeg4_bframe_avi_next_playable_never_reports_false_premature_eof(self) -> None:
        """Repro for Conan S07E29/S07E30 SDTV AVI: MPEG-4 packed B-frames emit pts_time=N/A on keyframes.

        Previously:
        1. _find_next_decodable_keyframe_timestamp read only frame=pts_time -> last_kf stayed None -> premature_eof=True.
        2. find_next_playable_timestamp near EOF required max_v_pts >= after + 1.0 even when after > dur - 1.0.
        Both caused any stall watchdog probe on a healthy AVI to pause playback and block playlist autoplay.
        """
        avi_path = self.temp_dir / "healthy_bframe.avi"
        avi_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(self.ffmpeg_exe),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x240:rate=15:duration=18",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=18",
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
            str(avi_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        server, _app, _rclone, _versions = self._make_server({"healthy_bframe.avi": avi_path})
        base = server.base_url

        for after_sec in (6.0, 14.0, 17.5):
            q = urlencode(
                {
                    "path": "healthy_bframe.avi",
                    "path_schema": "2",
                    "source": "remote",
                    "after_seconds": f"{after_sec:.3f}",
                    "duration_seconds": "18.0",
                }
            )
            st, payload = self._http_json(f"{base}/video/endpoints/next-playable?{q}")
            self.assertEqual(st, HTTPStatus.OK, payload)
            self.assertFalse(
                bool(payload.get("premature_eof")),
                f"Healthy MPEG-4 B-frame AVI at after_seconds={after_sec} falsely reported premature_eof: {payload}",
            )
            self.assertIsNone(payload.get("resume_at_seconds"), payload)
            self.assertEqual(payload.get("reason"), "no_media_error_found", payload)

    def test_near_eof_clean_mkv_does_not_report_false_premature_eof(self) -> None:
        """Stalling in the final <1s of a healthy video must not falsely report premature_eof."""
        clean_path = self.temp_dir / "clean_near_eof.mkv"
        _generate_synthetic_clean_mkv(self.ffmpeg_exe, clean_path, duration_seconds=18)
        res = find_next_playable_timestamp(
            self.ffprobe_exe,
            f"file:{clean_path}",
            after_seconds=17.5,
            duration_seconds=18.0,
        )
        self.assertFalse(bool(res.get("premature_eof")), res)
        self.assertEqual(res.get("reason"), "no_media_error_found", res)
        self.assertIsNone(res.get("resume_at_seconds"), res)

    def test_session_file_retries_transient_permission_error_on_m3u8_read(self) -> None:
        """Repro for Windows PermissionError -> HTTP 500 when ffmpeg replaces stream.m3u8.

        During fast stream-copy HLS, ffmpeg atomically replaces stream.m3u8 via
        -hls_flags temp_file. On Windows, concurrent Path.read_bytes() can raise
        PermissionError (Errno 13) or transient FileNotFoundError during rename,
        which previously bubbled up as HTTP 500 and triggered fatal manifestLoadError.
        """
        from unittest.mock import patch

        clean_path = self.temp_dir / "clean_perm.mkv"
        _generate_synthetic_clean_mkv(self.ffmpeg_exe, clean_path, duration_seconds=12)
        server, _app, _rclone, _versions = self._make_server({"clean_perm.mkv": clean_path})
        base = server.base_url

        body = urlencode(
            {
                "path": "clean_perm.mkv",
                "path_schema": "2",
                "source": "remote",
                "start_time_seconds": "0",
            }
        ).encode("utf-8")
        status, created = self._http_json(f"{base}/video/endpoints/session", data=body)
        self.assertEqual(status, HTTPStatus.OK, created)
        playlist_url = f"{base}{created['playlist_url']}"

        orig_read_bytes = Path.read_bytes
        perm_attempts = {"count": 0}

        def flaky_read_bytes(self_path: Path) -> bytes:
            if self_path.name == "stream.m3u8" and perm_attempts["count"] < 2:
                perm_attempts["count"] += 1
                raise PermissionError(13, "Permission denied", str(self_path))
            return orig_read_bytes(self_path)

        with patch.object(Path, "read_bytes", flaky_read_bytes):
            with urlopen(playlist_url, timeout=10) as resp:
                self.assertEqual(resp.status, HTTPStatus.OK)
                text = resp.read().decode("utf-8")
                self.assertIn("#EXTM3U", text)
        self.assertEqual(perm_attempts["count"], 2)

        def always_missing_read_bytes(self_path: Path) -> bytes:
            if self_path.name == "stream.m3u8":
                raise FileNotFoundError(2, "No such file", str(self_path))
            return orig_read_bytes(self_path)

        with patch.object(Path, "read_bytes", always_missing_read_bytes):
            with self.assertRaises(HTTPError) as ctx_err:
                urlopen(playlist_url, timeout=10)
            self.assertEqual(ctx_err.exception.code, HTTPStatus.NOT_FOUND)
            ctx_err.exception.close()

    def test_find_next_playable_does_not_skip_25_percent_on_transient_ffprobe_failure(self) -> None:
        """Repro for Conan S09E18 false skip from 90.551s to 432.599s.

        When the streaming ffprobe pass exits non-zero with 0 packets and a
        non-media-error stderr (e.g. transient HTTP 5xx / transport drop),
        find_next_playable_timestamp must NOT fall into the 25%/50%/75%
        container-fallback loop and fabricate a corrupt section at `after_seconds`.
        """
        import io
        from unittest.mock import patch

        class _FailingTransportPopen:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                self.stdout = io.BytesIO(b"")
                self.stderr = io.BytesIO(b"http://127.0.0.1:8000/file: Server returned 5XX Server Error reply\n")
                self.returncode = 1

            def poll(self) -> int:
                return 1

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                return 1

        fallback_calls: list[str] = []

        def _fake_fallback_probe(*_args: object, **_kwargs: object):
            fallback_calls.append("called")
            return ([432.599, 433.0, 434.0, 435.0, 436.0, 437.5], [432.6, 434.0], "", 0)

        with (
            patch("dropbox_browser.video.subprocess.Popen", _FailingTransportPopen),
            patch("dropbox_browser.video._probe_media_packets", side_effect=_fake_fallback_probe),
        ):
            res = find_next_playable_timestamp(
                self.ffprobe_exe,
                "http://127.0.0.1:8000/file?path=conan.mkv",
                after_seconds=90.551,
                duration_seconds=1482.282,
                has_audio=True,
                max_search_ahead_seconds=1300.0,
            )

        self.assertIsNone(
            res.get("resume_at_seconds"),
            f"Transient ffprobe failure must NOT fabricate a 25% skip: {res}",
        )
        self.assertFalse(bool(res.get("premature_eof")), res)
        self.assertEqual(res.get("reason"), "probe_error", res)
        self.assertEqual(fallback_calls, [], "Fallback 25%/50%/75% probe must not run on transport failure")

    def test_ffprobe_read_intervals_always_includes_explicit_end_bound(self) -> None:
        """Guard against FFmpeg 8.x silent 0-packet exits when `-read_intervals START%` omits end."""
        import io
        from unittest.mock import patch
        from dropbox_browser.video import _find_next_decodable_keyframe_timestamp

        seen_intervals: list[str] = []

        class _RecordingPopen:
            def __init__(self, cmd: list[str], *_args: object, **_kwargs: object) -> None:
                if "-read_intervals" in cmd:
                    seen_intervals.append(str(cmd[cmd.index("-read_intervals") + 1]))
                self.stdout = io.BytesIO(
                    b"codec_type=video|pts_time=90.500000|dts_time=90.500000|flags=K__\n"
                    b"codec_type=video|pts_time=91.500000|dts_time=91.500000|flags=K__\n"
                )
                self.stderr = io.BytesIO(b"")
                self.returncode = 0

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                return 0

        with patch("dropbox_browser.video.subprocess.Popen", _RecordingPopen):
            find_next_playable_timestamp(
                self.ffprobe_exe,
                "file:/tmp/sample.mkv",
                after_seconds=90.551,
                duration_seconds=92.0,
            )
            _find_next_decodable_keyframe_timestamp(
                self.ffprobe_exe,
                "file:/tmp/sample.mkv",
                after_seconds=90.551,
                duration_seconds=92.0,
            )

        self.assertEqual(len(seen_intervals), 2)
        for interval in seen_intervals:
            self.assertIn("%", interval)
            _start, _sep, end_part = interval.partition("%")
            self.assertTrue(
                bool(end_part.strip()),
                f"Expected explicit end bound after '%' in -read_intervals, got {interval!r}",
            )

    def test_late_corrupt_hole_far_ahead_of_playback_resolves_actual_hole(self) -> None:
        """Corrupt hole near the end of an MKV while playback is near 0s resolves the real hole timestamp."""
        clean_path = self.temp_dir / "clean_late_hole.mkv"
        hole_path = self.temp_dir / "late_hole.mkv"
        _generate_synthetic_clean_mkv(self.ffmpeg_exe, clean_path, duration_seconds=60)
        # Clean for first ~40s, zeroed hole at ~40s..52s, clean tail at ~52s..60s.
        _zero_byte_range(clean_path, hole_path, start_frac=0.67, end_frac=0.87)

        server, _app, _rclone, _versions = self._make_server({"late_hole.mkv": hole_path})
        base = server.base_url

        body = urlencode(
            {
                "path": "late_hole.mkv",
                "path_schema": "2",
                "source": "remote",
                "start_time_seconds": "0",
            }
        ).encode("utf-8")
        status, created = self._http_json(f"{base}/video/endpoints/session", data=body)
        self.assertEqual(status, HTTPStatus.OK, created)
        session_id = str(created["session_id"])

        # Report user playback near the start (2.0s) while stream-copy ffmpeg reads ahead to ~40s.
        self._http_json(
            f"{base}/video/endpoints/session/progress",
            data=urlencode(
                {
                    "id": session_id,
                    "playback_seconds": "2.0",
                    "playback_media_seconds": "2.0",
                    "playback_state": "playing",
                }
            ).encode("utf-8"),
        )

        observed_error: dict[str, object] = {}

        def _has_resolved_media_error() -> bool:
            st, payload = self._http_json(f"{base}/video/endpoints/status?id={session_id}")
            if st != HTTPStatus.OK:
                return False
            sessions = payload.get("active_sessions") or []
            if not sessions:
                return False
            me = sessions[0].get("media_error")
            if isinstance(me, dict) and me.get("detected") and me.get("resolved"):
                observed_error.clear()
                observed_error.update(me)
                return True
            return False

        self.assertTrue(
            wait_until(_has_resolved_media_error, timeout=15.0, interval=0.2),
            "Expected resolved media_error for late corrupt MKV hole",
        )
        error_at = float(observed_error["error_at_seconds"])
        resume_at = float(observed_error["resume_at_seconds"])
        self.assertGreater(error_at, 30.0, f"Expected real hole near ~40s, not playback pos: {observed_error}")
        self.assertLess(error_at, 46.0, observed_error)
        self.assertGreater(resume_at, 47.0, observed_error)
        self.assertLess(resume_at, 59.0, observed_error)
        self.assertFalse(bool(observed_error.get("premature_eof")), observed_error)

    def test_find_next_playable_waits_for_first_post_gap_keyframe_beyond_two_seconds(self) -> None:
        """Repro for Conan S09E18 1401.108s non-keyframe skip: post-gap resume must advance to the first IDR keyframe."""
        import io
        from unittest.mock import patch

        lines = [
            "codec_type=video|pts_time=1330.000|dts_time=1330.000|flags=K__",
            "codec_type=audio|pts_time=1330.100|dts_time=1330.100|flags=K__",
            "codec_type=video|pts_time=1331.163|dts_time=1331.163|flags=___",
        ]
        # Corrupt hole 1331.163 -> 1401.108, then 7s of non-keyframe video packets before first keyframe at 1408.157.
        t = 1401.108
        while t < 1408.1:
            lines.append(f"codec_type=video|pts_time={t:.3f}|dts_time={t:.3f}|flags=___")
            lines.append(f"codec_type=audio|pts_time={t + 0.05:.3f}|dts_time={t + 0.05:.3f}|flags=K__")
            t += 0.5
        # First clean keyframe at 1408.157 followed by >4s sustained run + audio.
        lines.append("codec_type=video|pts_time=1408.157|dts_time=1408.157|flags=K__")
        t = 1408.657
        while t <= 1414.5:
            lines.append(f"codec_type=video|pts_time={t:.3f}|dts_time={t:.3f}|flags=___")
            lines.append(f"codec_type=audio|pts_time={t + 0.02:.3f}|dts_time={t + 0.02:.3f}|flags=K__")
            t += 0.5
        stdout_bytes = ("\n".join(lines) + "\n").encode("utf-8")

        class _KeyframeGapPopen:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                self.stdout = io.BytesIO(stdout_bytes)
                self.stderr = io.BytesIO(b"[matroska,webm] 0x00 at pos 167033220 invalid as first byte of an EBML number\n")
                self.returncode = 0

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                return 0

        with patch("dropbox_browser.video.subprocess.Popen", _KeyframeGapPopen):
            res = find_next_playable_timestamp(
                self.ffprobe_exe,
                "file:/tmp/conan_s09e18.mkv",
                after_seconds=1329.7,
                duration_seconds=1482.282,
                has_audio=True,
            )

        self.assertFalse(bool(res.get("premature_eof")), res)
        self.assertAlmostEqual(float(res["error_at_seconds"]), 1331.163, places=2)
        self.assertAlmostEqual(float(res["resume_at_seconds"]), 1408.157, places=2)

    def test_keyframe_probe_ignores_standard_250_frame_23976fps_gop_without_decode_errors(self) -> None:
        """Repro for Conan S12E30 false error at 629.212s->639.639s: 250-frame x264 GOP at 23.976fps is 10.427s."""
        from dropbox_browser.video import _find_next_decodable_keyframe_timestamp

        clean_mp4 = self.temp_dir / "clean_250gop.mp4"
        clean_mp4.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(self.ffmpeg_exe),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=24000/1001:duration=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=25",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "250",
            "-keyint_min",
            "250",
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-movflags",
            "+faststart",
            str(clean_mp4),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        res = _find_next_decodable_keyframe_timestamp(
            self.ffprobe_exe,
            f"file:{clean_mp4}",
            after_seconds=1.0,
            duration_seconds=25.0,
        )
        self.assertEqual(res.get("reason"), "no_media_error_found", res)
        self.assertIsNone(res.get("resume_at_seconds"), res)
        self.assertFalse(bool(res.get("premature_eof")), res)

    def test_media_error_recovery_probe_targets_encoded_edge_for_keyframe_fallback(self) -> None:
        """When ffmpeg hits a decode error far ahead of playback, keyframe fallback must scan near encoded_edge."""
        from unittest.mock import patch
        from dropbox_browser.video import VideoHlsSession, VideoSessionManager, video_session_manager

        clean_path = self.temp_dir / "clean_edge_probe.mkv"
        _generate_synthetic_clean_mkv(self.ffmpeg_exe, clean_path, duration_seconds=6)
        server, app, _rclone, _versions = self._make_server({"clean_edge_probe.mkv": clean_path})
        del server

        manager = video_session_manager(app)
        assert isinstance(manager, VideoSessionManager)
        session = VideoHlsSession(
            session_id="edge-probe-test",
            rel_path="clean_edge_probe.mkv",
            file_size=1000,
            session_dir=self.temp_dir / "edge_session",
            playlist_path=self.temp_dir / "edge_session" / "stream.m3u8",
            process=None,  # type: ignore[arg-type]
            command=[],
            created_at=time.monotonic(),
            create_started_at=time.monotonic(),
            last_accessed_at=time.monotonic(),
            client_id="c1",
            audio_stream_index=1,
            subtitle_stream_index=None,
            video_mode="video_copy",
            video_mode_reason="selected_h264_stream_copy_safe",
            audio_mode="audio_copy",
            audio_mode_reason="selected_aac_stream_copy_safe",
            start_time_seconds=0.0,
            duration_seconds=7000.0,
            tagged_input_url="http://127.0.0.1:8000/file?path=clean_edge_probe.mkv",
            reported_playback_seconds=621.0,
            media_error_detected=True,
            media_error_reason="corrupt_decode_error",
            media_error_message="[h264] Invalid NAL unit size (27955 > 19982).",
            _media_error_probe_started=True,
        )

        kf_after_calls: list[float] = []

        def _fake_find_next_playable(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {
                "error_at_seconds": 621.0,
                "resume_at_seconds": None,
                "premature_eof": False,
                "reason": "no_media_error_found",
                "message": "",
            }

        def _fake_kf_probe(*_args: object, **kwargs: object) -> dict[str, object]:
            kf_after_calls.append(float(kwargs["after_seconds"]))
            return {
                "error_at_seconds": float(kwargs["after_seconds"]),
                "resume_at_seconds": None,
                "premature_eof": False,
                "reason": "no_media_error_found",
                "message": "",
            }

        with (
            patch("dropbox_browser.video.find_next_playable_timestamp", side_effect=_fake_find_next_playable),
            patch("dropbox_browser.video._find_next_decodable_keyframe_timestamp", side_effect=_fake_kf_probe),
        ):
            manager._start_media_error_recovery_probe(session, encoded_edge_hint=5348.3)
            self.assertTrue(
                wait_until(lambda: bool(kf_after_calls) and not session.media_error_detected, timeout=5.0, interval=0.05),
                f"Expected keyframe probe near encoded edge and non-fatal clear; calls={kf_after_calls}",
            )

        self.assertGreater(
            kf_after_calls[0],
            5000.0,
            f"Expected keyframe probe near encoded_edge (5348.3 - 35), got {kf_after_calls[0]}",
        )

    def test_premature_remote_stream_drop_resumes_cleanly_without_truncating_hls_session(self) -> None:
        """Repro for Conan S12E30 truncated segment_01064.m4s: a mid-stream remote drop must resume seamlessly."""
        from dropbox_browser.video import build_ffmpeg_hls_command, video_session_manager

        clean_mp4 = self.temp_dir / "synthetic_s12e30_clean.mp4"
        clean_mp4.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(self.ffmpeg_exe),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=24000/1001:duration=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=25",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "250",
            "-keyint_min",
            "250",
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-movflags",
            "+faststart",
            str(clean_mp4),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        mp4_bytes = clean_mp4.read_bytes()
        drop_at_bytes = int(len(mp4_bytes) * 0.55)

        class _MidStreamDropRclone(LatencyCountingRclone):
            def __init__(self, *args: object, **kwargs: object) -> None:
                super().__init__(*args, **kwargs)
                self.armed = False
                self.dropped_once = False

            def open_cat(
                self,
                target: str,
                offset: int | None = None,
                count: int | None = None,
                extra_args: object = (),
            ):
                # Drop the first full-file HLS body stream mid-way (simulating a dropped Dropbox/rclone read).
                if (
                    self.armed
                    and target == "dropbox:synthetic_s12e30_clean.mp4"
                    and (offset is None or offset == 0)
                    and (count is None or count > drop_at_bytes)
                    and not self.dropped_once
                ):
                    self.dropped_once = True
                    return super().open_cat(target, offset=0, count=drop_at_bytes, extra_args=extra_args)
                return super().open_cat(target, offset=offset, count=count, extra_args=extra_args)

        item = {
            "Path": "synthetic_s12e30_clean.mp4",
            "Name": "synthetic_s12e30_clean.mp4",
            "Size": len(mp4_bytes),
            "IsDir": False,
            "MimeType": "video/mp4",
            "ModTime": "2026-12-20T00:00:00Z",
            "ID": "id:synthetic_s12e30_clean.mp4",
        }
        rclone = _MidStreamDropRclone(
            lsjson_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[item])],
                "dropbox:synthetic_s12e30_clean.mp4": [SimulatedLsjsonResponse(items=[item])],
            },
            cat_data={"dropbox:synthetic_s12e30_clean.mp4": mp4_bytes},
        )
        tools = load_video_tools_config(load_app_config())
        app = self._build_app(rclone, local_root=None, video_tools_config=tools)
        server = TestServer(app)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        base = server.base_url

        # Prime probe cache first, then clear range_cache so HLS ffmpeg performs a real remote stream read
        # that gets dropped mid-packet at 55% of the MP4.
        probe_st, _probe_payload = self._http_json(
            f"{base}/video/endpoints/probe?path=synthetic_s12e30_clean.mp4&path_schema=2&source=remote"
        )
        self.assertEqual(probe_st, HTTPStatus.OK)
        if getattr(app, "range_cache", None) is not None:
            app.range_cache.clear()
        rclone.armed = True

        status, created = self._http_json(
            f"{base}/video/endpoints/session",
            data=urlencode(
                {
                    "path": "synthetic_s12e30_clean.mp4",
                    "path_schema": "2",
                    "source": "remote",
                    "start_time_seconds": "0",
                }
            ).encode("utf-8"),
        )
        self.assertEqual(status, HTTPStatus.OK, created)
        session_id = str(created["session_id"])

        final_session: dict[str, object] = {}

        def _finished_full_encode() -> bool:
            st, payload = self._http_json(f"{base}/video/endpoints/status?id={session_id}")
            if st != HTTPStatus.OK:
                return False
            sessions = payload.get("active_sessions") or []
            if not sessions:
                return False
            final_session.clear()
            final_session.update(sessions[0])
            return str(final_session.get("state") or "") == "stopped"

        self.assertTrue(
            wait_until(_finished_full_encode, timeout=20.0, interval=0.15),
            f"Expected HLS session to complete after mid-stream drop; last={final_session}",
        )
        self.assertTrue(rclone.dropped_once, "Expected synthetic mid-stream drop to trigger")
        self.assertGreaterEqual(
            float(final_session.get("encoded_media_end_seconds") or 0.0),
            22.0,
            f"Session truncated early instead of resuming after drop: {final_session}",
        )
        self.assertIsNone(
            final_session.get("media_error"),
            f"Clean file with transient stream drop must not report media_error: {final_session}",
        )

        # Decode init.mp4 + every generated segment to confirm zero truncated NAL units.
        session_dir = Path(video_session_manager(app)._sessions[session_id].session_dir)
        init_bytes = (session_dir / "init.mp4").read_bytes()
        segments = sorted(session_dir.glob("segment_*.m4s"))
        self.assertTrue(segments, "Expected generated HLS segments")
        for seg_path in segments:
            dec = subprocess.run(
                [str(self.ffmpeg_exe), "-v", "error", "-i", "pipe:0", "-f", "null", "-"],
                input=init_bytes + seg_path.read_bytes(),
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(dec.returncode, 0, f"{seg_path.name} failed decode: {dec.stderr.decode('utf-8', 'replace')}")
            self.assertEqual(
                dec.stderr.decode("utf-8", "replace").strip(),
                "",
                f"{seg_path.name} had decode errors (truncated packet): {dec.stderr.decode('utf-8', 'replace')}",
            )

        # Verify HTTP reconnect flags are emitted for HTTP inputs and omitted for file: inputs.
        http_cmd = build_ffmpeg_hls_command(
            self.ffmpeg_exe,
            "http://127.0.0.1:8000/file?path=synthetic_s12e30_clean.mp4&source=remote",
            self.temp_dir / "dummy.m3u8",
            segment_base_url="/video/endpoints/session/file?id=x&name=",
        )
        self.assertIn("-reconnect", http_cmd)
        self.assertLess(http_cmd.index("-reconnect"), http_cmd.index("-i"))
        local_cmd = build_ffmpeg_hls_command(
            self.ffmpeg_exe,
            f"file:{clean_mp4}",
            self.temp_dir / "dummy2.m3u8",
            segment_base_url="/video/endpoints/session/file?id=x&name=",
        )
        self.assertNotIn("-reconnect", local_cmd)


if __name__ == "__main__":
    unittest.main()
