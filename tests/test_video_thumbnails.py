from __future__ import annotations

from pathlib import Path
import subprocess
from http import HTTPStatus
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from dropbox_browser.config import VideoToolsConfig
from dropbox_browser.config import ThumbnailConfig
from dropbox_browser import video_thumbnails as video_thumbnails_module
from dropbox_browser.video_thumbnails import (
    VideoThumbnailService,
    build_video_thumbnail_cache_key,
    is_video_thumbnailable,
)

try:
    from tests.app_test_support import AppTestCase
    from tests.support import IsolatedPathsTestCase, SimulatedLsjsonResponse, SimulatedRclone
    from tests.support import TestServer
except ImportError:
    from app_test_support import AppTestCase
    from support import IsolatedPathsTestCase, SimulatedLsjsonResponse, SimulatedRclone
    from support import TestServer


class VideoThumbnailServiceTests(IsolatedPathsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.temp_patcher = patch.object(video_thumbnails_module, "TEMP_DIR", self.temp_dir)
        self.temp_patcher.start()
        self.addCleanup(self.temp_patcher.stop)

    def _config(self, *, max_input: int = 2 * 1024 * 1024 * 1024) -> VideoToolsConfig:
        return VideoToolsConfig(
            ffmpeg_exe=Path("ffmpeg.exe"),
            ffprobe_exe=Path("ffprobe.exe"),
            video_thumbnail_max_input_bytes=max_input,
            video_thumbnail_timeout_seconds=2,
        )

    def test_supported_extensions_are_video_only(self) -> None:
        self.assertTrue(is_video_thumbnailable("Camera Uploads/clip.MOV"))
        self.assertTrue(is_video_thumbnailable("clip.m4v"))
        self.assertFalse(is_video_thumbnailable("cover.jpg"))
        self.assertFalse(is_video_thumbnailable("folder.mov", is_dir=True))

    def test_cache_key_includes_frame_policy_and_size(self) -> None:
        first = build_video_thumbnail_cache_key(
            source="remote",
            rel_path="clip.mov",
            size_bytes=100,
            modified_time=10,
            thumbnail_size=128,
        )
        second = build_video_thumbnail_cache_key(
            source="remote",
            rel_path="clip.mov",
            size_bytes=100,
            modified_time=10,
            thumbnail_size=256,
        )
        self.assertNotEqual(first, second)

    def test_local_thumbnail_generation_uses_ffmpeg_and_preserves_cache(self) -> None:
        local_root = self.create_local_root({"Camera Uploads/clip.mov": b"movie"})
        service = VideoThumbnailService(
            SimulatedRclone(),
            "dropbox:",
            local_root,
            self._config(),
            cache_dir=self.root / "ThumbnailCache",
        )
        descriptor = service.descriptor_for_path("Camera Uploads/clip.mov", "local")
        self.assertIsNotNone(descriptor)
        calls = []

        def fake_run(command, stdout=None, stderr=None, check=None, timeout=None):
            calls.append(command)
            Path(command[-1]).write_bytes(b"jpeg-thumb")
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with patch("dropbox_browser.video_thumbnails.subprocess.run", side_effect=fake_run):
            result = service.ensure_thumbnail(descriptor)
            cached = service.ensure_thumbnail(descriptor)

        self.assertEqual(result.status, "generated")
        self.assertEqual(cached.status, "ready")
        self.assertEqual(cached.path, result.path)
        self.assertEqual(len(calls), 1)
        self.assertIn("-ss", calls[0])
        self.assertIn("-pix_fmt", calls[0])
        self.assertIn("yuvj420p", calls[0])
        self.assertIn("file:" + str(local_root / "Camera Uploads" / "clip.mov"), calls[0])
        self.assertEqual(result.path.read_bytes(), b"jpeg-thumb")

    def test_short_video_retries_near_end_when_one_second_seek_has_no_frame(self) -> None:
        local_root = self.create_local_root({"Camera Uploads/short.mov": b"movie"})
        service = VideoThumbnailService(
            SimulatedRclone(),
            "dropbox:",
            local_root,
            self._config(),
            cache_dir=self.root / "ThumbnailCache",
        )
        descriptor = service.descriptor_for_path("Camera Uploads/short.mov", "local")
        self.assertIsNotNone(descriptor)
        calls = []

        def fake_run(command, **_kwargs):
            calls.append(command)
            if "-sseof" in command:
                Path(command[-1]).write_bytes(b"jpeg-thumb")
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with patch("dropbox_browser.video_thumbnails.subprocess.run", side_effect=fake_run):
            result = service.ensure_thumbnail(descriptor)

        self.assertEqual(result.status, "generated")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("-ss") + 1], "1.0")
        self.assertEqual(calls[1][calls[1].index("-sseof") + 1], "-0.05")
        self.assertEqual(result.path.read_bytes(), b"jpeg-thumb")

    def test_remote_thumbnail_uses_range_stream_input_url(self) -> None:
        remote = SimulatedRclone({
            "dropbox:Camera Uploads/clip.mov": [SimulatedLsjsonResponse(items=[{
                "Name": "clip.mov",
                "Path": "Camera Uploads/clip.mov",
                "IsDir": False,
                "Size": 71 * 1024 * 1024,
                "ModTime": "2025-01-01T00:00:00Z",
            }])],
        })
        service = VideoThumbnailService(
            remote,
            "dropbox:",
            None,
            self._config(),
            cache_dir=self.root / "ThumbnailCache",
        )
        descriptor = service.descriptor_for_path("Camera Uploads/clip.mov", "remote")
        self.assertIsNotNone(descriptor)
        with patch("dropbox_browser.video_thumbnails.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
            output = Path(self.root / "fake.jpg")
            output.write_bytes(b"jpeg-thumb")
            def fake_run(command, **_kwargs):
                Path(command[-1]).write_bytes(b"jpeg-thumb")
                return subprocess.CompletedProcess(command, 0, b"", b"")
            run.side_effect = fake_run
            result = service.ensure_thumbnail(
                descriptor,
                remote_input_url="http://127.0.0.1:8000/file?path=Camera%20Uploads%2Fclip.mov&source=remote",
            )

        self.assertEqual(result.status, "generated")
        self.assertEqual(run.call_args.args[0][8], "http://127.0.0.1:8000/file?path=Camera%20Uploads%2Fclip.mov&source=remote")
        self.assertFalse(any(call["args"][0] == "copyto" for call in remote.calls))

    def test_oversized_input_is_rejected_without_ffmpeg(self) -> None:
        local_root = self.create_local_root({"clip.mov": b"movie"})
        service = VideoThumbnailService(
            SimulatedRclone(),
            "dropbox:",
            local_root,
            self._config(max_input=1),
            cache_dir=self.root / "ThumbnailCache",
        )
        descriptor = service.descriptor_for_path("clip.mov", "local")
        with patch("dropbox_browser.video_thumbnails.subprocess.run", side_effect=AssertionError("ffmpeg should not run")):
            result = service.ensure_thumbnail(descriptor)
        self.assertEqual(result.status, "oversized")


class VideoThumbnailHttpTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.temp_patcher = patch.object(video_thumbnails_module, "TEMP_DIR", self.temp_dir)
        self.temp_patcher.start()
        self.addCleanup(self.temp_patcher.stop)

    def _video_config(self) -> VideoToolsConfig:
        return VideoToolsConfig(
            ffmpeg_exe=Path("ffmpeg.exe"),
            ffprobe_exe=Path("ffprobe.exe"),
            video_thumbnail_timeout_seconds=2,
        )

    def _thumbnail_config(self) -> ThumbnailConfig:
        return ThumbnailConfig(
            enabled=False,
            configured_enabled=False,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=None,
            size=64,
            max_input_bytes=1024 * 1024,
            timeout_seconds=1,
        )

    def test_video_thumbnail_route_serves_generated_jpeg_and_head(self) -> None:
        local_root = self.create_local_root({"Camera Uploads/clip.mov": b"movie"})
        app = self._build_app(
            SimulatedRclone(),
            local_root=local_root,
            workers=1,
            thumbnail_config=self._thumbnail_config(),
            video_tools_config=self._video_config(),
        )

        def fake_run(command, **_kwargs):
            Path(command[-1]).write_bytes(b"jpeg-thumb")
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with patch.object(video_thumbnails_module.subprocess, "run", side_effect=fake_run):
            with TestServer(app) as server:
                with urlopen(
                    server.base_url + "/video/endpoints/thumbnail?path=Camera%20Uploads%2Fclip.mov&source=local",
                    timeout=5,
                ) as response:
                    self.assertEqual(response.status, HTTPStatus.OK)
                    self.assertEqual(response.headers["Content-Type"], "image/jpeg")
                    self.assertEqual(response.read(), b"jpeg-thumb")
                status, headers, body = server.head(
                    "/video/endpoints/thumbnail?path=Camera%20Uploads%2Fclip.mov&source=local",
                    timeout=5,
                )

        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(body, b"")
        self.assertEqual(headers["content-type"], "image/jpeg")
        self.assertEqual(headers["cache-control"], "no-store, no-cache, must-revalidate")

        # Remote video thumbnail: ffmpeg makes multiple ranged loopback reads against
        # the pinned /file URL; the ephemeral read-pin MUST avoid re-running live rclone
        # lsjson on every single ffmpeg range request.
        remote_video_bytes = b"0123456789ABCDEF" * 64
        rclone = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(
                        items=[
                            {
                                "Name": "remote_clip.mov",
                                "Path": "remote_clip.mov",
                                "IsDir": False,
                                "Size": len(remote_video_bytes),
                                "ModTime": "2025-01-01T00:00:00Z",
                            }
                        ]
                    )
                ]
            },
            cat_data={"dropbox:remote_clip.mov": remote_video_bytes},
        )
        remote_app = self._build_app(
            rclone,
            local_root=None,
            workers=1,
            thumbnail_config=self._thumbnail_config(),
            video_tools_config=self._video_config(),
        )
        lsjson_during_ffmpeg: list[int] = []
        captured_input_url: list[str] = []

        def fake_remote_ffmpeg(command, **_kwargs):
            input_url = command[8]
            captured_input_url.append(input_url)
            before = sum(1 for c in rclone.calls if c["args"] and c["args"][0] == "lsjson")
            for start, end in ((0, 15), (16, 31), (32, 47)):
                req = Request(input_url, headers={"Range": f"bytes={start}-{end}"})
                with urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, HTTPStatus.PARTIAL_CONTENT)
                    self.assertEqual(resp.read(), remote_video_bytes[start : end + 1])
            after = sum(1 for c in rclone.calls if c["args"] and c["args"][0] == "lsjson")
            lsjson_during_ffmpeg.append(after - before)
            Path(command[-1]).write_bytes(b"remote-jpeg-thumb")
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with patch.object(video_thumbnails_module.subprocess, "run", side_effect=fake_remote_ffmpeg):
            with TestServer(remote_app) as server:
                with urlopen(
                    server.base_url + "/video/endpoints/thumbnail?path=remote_clip.mov&source=remote",
                    timeout=5,
                ) as response:
                    self.assertEqual(response.status, HTTPStatus.OK)
                    self.assertEqual(response.read(), b"remote-jpeg-thumb")
        self.assertEqual(lsjson_during_ffmpeg, [0], "ffmpeg loopback ranges must not trigger extra rclone lsjson calls")

    def test_video_thumbnail_route_rejects_unsupported_extension(self) -> None:
        app = self._build_app(
            SimulatedRclone(),
            local_root=self.create_local_root({"cover.jpg": b"image"}),
            workers=1,
            thumbnail_config=self._thumbnail_config(),
            video_tools_config=self._video_config(),
        )
        with TestServer(app) as server:
            with self.assertRaises(HTTPError) as raised:
                urlopen(server.base_url + "/video/endpoints/thumbnail?path=cover.jpg&source=local", timeout=5)
        self.assertEqual(raised.exception.code, HTTPStatus.NOT_FOUND)
        raised.exception.close()

    def test_video_thumbnail_service_caps_concurrent_generations_and_skips_cancelled_waiters(self) -> None:
        import threading
        import time

        local_root = self.create_local_root({
            "a.mov": b"vid-a",
            "b.mov": b"vid-b",
            "c.mov": b"vid-c",
        })
        service = VideoThumbnailService(
            SimulatedRclone(),
            "dropbox:",
            local_root,
            self._video_config(),
            cache_dir=self.root / "ThumbnailCache",
            max_concurrent_generations=1,
        )
        descs = [service.descriptor_for_path(f"{name}.mov", "local") for name in ("a", "b", "c")]
        assert all(d is not None for d in descs)

        active = 0
        max_active = 0
        generated_paths: list[str] = []
        guard = threading.Lock()
        first_started = threading.Event()
        release = threading.Event()

        def fake_generate(descriptor, **_kwargs):
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
                generated_paths.append(descriptor.rel_path)
                first_started.set()
            try:
                release.wait(timeout=5.0)
                descriptor.cache_path.parent.mkdir(parents=True, exist_ok=True)
                descriptor.cache_path.write_bytes(b"jpg-bytes")
                return video_thumbnails_module.VideoThumbnailResult(
                    "generated", descriptor, descriptor.cache_path, False
                )
            finally:
                with guard:
                    active -= 1

        cancelled_c = threading.Event()
        results: dict[str, video_thumbnails_module.VideoThumbnailResult] = {}

        def run_one(name: str, desc, cancel_ev: threading.Event | None = None) -> None:
            results[name] = service.ensure_thumbnail(
                desc,
                is_cancelled=(cancel_ev.is_set if cancel_ev is not None else None),
            )

        with patch.object(service, "_generate", side_effect=fake_generate):
            ta = threading.Thread(target=run_one, args=("a", descs[0]))
            tb = threading.Thread(target=run_one, args=("b", descs[1]))
            tc = threading.Thread(target=run_one, args=("c", descs[2], cancelled_c))
            ta.start()
            self.assertTrue(first_started.wait(timeout=2.0))
            tb.start()
            tc.start()
            time.sleep(0.08)
            cancelled_c.set()
            tc.join(timeout=2.0)
            self.assertFalse(tc.is_alive())
            self.assertEqual(results["c"].status, "cancelled")

            release.set()
            ta.join(timeout=5.0)
            tb.join(timeout=5.0)

        self.assertEqual(max_active, 1)
        self.assertEqual(results["a"].status, "generated")
        self.assertEqual(results["b"].status, "generated")
        self.assertNotIn("c.mov", generated_paths)


class CloudVideoThumbnailTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.temp_patcher = patch.object(video_thumbnails_module, "TEMP_DIR", self.temp_dir)
        self.temp_patcher.start()
        self.addCleanup(self.temp_patcher.stop)

    def _thumbnail_config(self) -> ThumbnailConfig:
        return ThumbnailConfig(
            enabled=False,
            configured_enabled=False,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=None,
            size=64,
            max_input_bytes=1024 * 1024,
            timeout_seconds=1,
        )

    def _fake_rclone_client(self, fixture: dict) -> tuple[object, dict[str, str]]:
        import json
        import sys
        from dropbox_browser.rclone import RcloneClient

        fake_rclone_cmd = Path(__file__).resolve().parent / ("fake_rclone.cmd" if sys.platform == "win32" else "fake_rclone.py")
        fixture_path = self.root / f"video-fixture-{id(fixture)}.json"
        state_path = self.root / f"video-state-{id(fixture)}.json"
        call_log_path = self.root / f"video-calls-{id(fixture)}.jsonl"
        fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
        env = {
            "DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE": str(fixture_path),
            "DROPBOX_BROWSER_FAKE_RCLONE_STATE": str(state_path),
            "DROPBOX_BROWSER_FAKE_RCLONE_CALL_LOG": str(call_log_path),
        }
        client = RcloneClient(str(fake_rclone_cmd), None, log_commands=False)
        client._test_call_log = call_log_path  # type: ignore[attr-defined]
        return client, env

    def _read_calls(self, client: object) -> list[list[str]]:
        import json

        call_log: Path = getattr(client, "_test_call_log")
        if not call_log.exists():
            return []
        return [json.loads(line)["args"] for line in call_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_dropbox_and_gdrive_cloud_video_thumbnails_skip_ffmpeg(self) -> None:
        import os
        from dropbox_browser.backends import build_backend_registry_from_config

        client, env = self._fake_rclone_client({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Camera Uploads/clip.mov", "type": "file", "content": "mov-bytes", "id": "id:vid-db-1"},
                    ],
                    "backend_thumbnails": {"enabled": True},
                },
                "gdrive:": {
                    "entries": [
                        {"path": "Videos/movie.mp4", "type": "file", "content": "mp4-bytes", "id": "gd-vid-42"},
                    ],
                    "backend_thumbnails": {"enabled": True},
                },
            }
        })
        # Even with ffmpeg_exe=None, cloud video thumbnails succeed when video_thumbnail_enabled=True!
        vcfg = VideoToolsConfig(
            ffmpeg_exe=None,
            ffprobe_exe=None,
            video_thumbnail_enabled=True,
            video_thumbnail_size=256,
            video_thumbnail_timeout_seconds=5,
        )
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "dropbox": {"Type": "rclone", "Root": "dropbox:"},
                    "gdrive": {"Type": "rclone", "Root": "gdrive:"},
                },
            },
            rclone=client,
        )
        from dropbox_browser.services import DropboxBrowser
        from dropbox_browser.listingcache import ListingCacheManager

        listing_cache = ListingCacheManager(ttl_seconds=1800)
        app = DropboxBrowser(
            client,
            "dropbox:",
            None,
            folder_cache=None,
            listing_cache=listing_cache,
            client_render=True,
            thumbnail_config=self._thumbnail_config(),
            video_tools_config=vcfg,
            backend_registry=registry,
        )
        self.addCleanup(app.shutdown)

        with patch.dict(os.environ, env, clear=False):
            with patch.object(
                VideoThumbnailService,
                "_run_ffmpeg",
                side_effect=AssertionError("ffmpeg should not run on cloud video thumbnail hit"),
            ):
                with TestServer(app) as server:
                    with urlopen(
                        server.base_url + "/video/endpoints/thumbnail?backend=dropbox&path=Camera%20Uploads%2Fclip.mov&path_schema=2",
                        timeout=5,
                    ) as resp_db:
                        self.assertEqual(resp_db.status, HTTPStatus.OK)
                        self.assertEqual(resp_db.headers["Content-Type"], "image/jpeg")
                        self.assertTrue(resp_db.read().startswith(b"\xff\xd8\xff"))

                    with urlopen(
                        server.base_url + "/video/endpoints/thumbnail?backend=gdrive&path=Videos%2Fmovie.mp4&path_schema=2",
                        timeout=5,
                    ) as resp_gd:
                        self.assertEqual(resp_gd.status, HTTPStatus.OK)
                        self.assertEqual(resp_gd.headers["Content-Type"], "image/jpeg")
                        self.assertTrue(resp_gd.read().startswith(b"\xff\xd8\xff"))

        calls = self._read_calls(client)
        thumb_calls = [c for c in calls if c[:2] == ["backend", "thumbnail"]]
        self.assertEqual(len(thumb_calls), 2)
        self.assertIn("id=id:vid-db-1", thumb_calls[0])
        self.assertIn("id=gd-vid-42", thumb_calls[1])
        self.assertFalse(any(c[0] == "cat" for c in calls))
        self.assertFalse(any(self.temp_dir.glob("video-thumbnail-cloud-*")))

    def test_cloud_video_thumbnail_falls_back_to_ffmpeg_on_ok_false_and_stock_rclone(self) -> None:
        import os

        client, env = self._fake_rclone_client({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "clip_unavail.mov", "type": "file", "content": "mov-bytes"},
                        {"path": "clip_unsup.mkv", "type": "file", "content": "mkv-bytes"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "paths": {
                            "clip_unavail.mov": {"ok": False, "reason": "unavailable", "detail": "conversion_error"},
                            "clip_unsup.mkv": {"ok": False, "reason": "unsupported", "detail": "unsupported_extension"},
                        },
                    },
                },
                "gdrive:": {
                    "entries": [
                        {"path": "stock_vid.mp4", "type": "file", "content": "mp4-bytes"},
                    ],
                    "backend_thumbnails": {"mode": "stock"},
                },
            }
        })
        vcfg = VideoToolsConfig(
            ffmpeg_exe=Path("ffmpeg.exe"),
            ffprobe_exe=Path("ffprobe.exe"),
            video_thumbnail_timeout_seconds=5,
        )
        service = VideoThumbnailService(
            client,
            "dropbox:",
            None,
            vcfg,
            cache_dir=self.root / "ThumbnailCache",
        )
        ffmpeg_calls = 0

        def fake_ffmpeg(command, **_kwargs):
            nonlocal ffmpeg_calls
            ffmpeg_calls += 1
            Path(command[-1]).write_bytes(b"\xff\xd8\xff\xe0ffmpeg-fallback")
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with patch.dict(os.environ, env, clear=False):
            with patch.object(service, "_run_ffmpeg", side_effect=fake_ffmpeg):
                d_unavail = service.descriptor_for_path("clip_unavail.mov", "remote")
                d_unsup = service.descriptor_for_path("clip_unsup.mkv", "remote")
                d_stock = service._descriptor(
                    "remote",
                    "stock_vid.mp4",
                    None,
                    9,
                    1710000000.0,
                    backend_id="gdrive",
                    rclone_target="gdrive:stock_vid.mp4",
                    remote_root="gdrive:",
                    provider_kind="gdrive",
                )
                r1 = service.ensure_thumbnail(d_unavail, remote_input_url="http://127.0.0.1:8000/file?path=clip_unavail.mov")
                r2 = service.ensure_thumbnail(d_unsup, remote_input_url="http://127.0.0.1:8000/file?path=clip_unsup.mkv")
                r3 = service.ensure_thumbnail(d_stock, remote_input_url="http://127.0.0.1:8000/file?path=stock_vid.mp4")

        self.assertTrue(r1.ok)
        self.assertTrue(r2.ok)
        self.assertTrue(r3.ok)
        self.assertEqual(ffmpeg_calls, 3)
        self.assertIs(client.supports_backend_command("gdrive:", "thumbnail"), False)
        self.assertFalse(any(self.temp_dir.glob("video-thumbnail-cloud-*")))

    def test_cloud_video_thumbnail_cancellation_stops_without_ffmpeg_fallback(self) -> None:
        import os
        import threading
        import time

        client, env = self._fake_rclone_client({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "slow_clip.mov", "type": "file", "content": "mov-bytes"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "delay_ms": 5000,
                    },
                },
            }
        })
        vcfg = VideoToolsConfig(
            ffmpeg_exe=Path("ffmpeg.exe"),
            ffprobe_exe=Path("ffprobe.exe"),
            video_thumbnail_timeout_seconds=5,
        )
        service = VideoThumbnailService(
            client,
            "dropbox:",
            None,
            vcfg,
            cache_dir=self.root / "ThumbnailCache",
        )
        cancelled = threading.Event()
        holder: dict[str, video_thumbnails_module.VideoThumbnailResult] = {}

        with patch.dict(os.environ, env, clear=False):
            desc = service.descriptor_for_path("slow_clip.mov", "remote")
            assert desc is not None

            def run_req() -> None:
                holder["result"] = service.ensure_thumbnail(
                    desc,
                    remote_input_url="http://127.0.0.1:8000/file?path=slow_clip.mov",
                    is_cancelled=cancelled.is_set,
                )

            with patch.object(
                service,
                "_run_ffmpeg",
                side_effect=AssertionError("must not fall back to ffmpeg after cancellation"),
            ):
                t = threading.Thread(target=run_req)
                t.start()
                time.sleep(0.15)
                cancelled.set()
                t.join(timeout=4.0)

        self.assertFalse(t.is_alive())
        self.assertEqual(holder["result"].status, "cancelled")
        self.assertFalse(desc.cache_path.exists())
        self.assertFalse(any(self.temp_dir.glob("video-thumbnail-cloud-*")))

    def test_cloud_video_thumbnail_runs_before_local_max_input_bytes_and_enforces_limit_on_fallback(self) -> None:
        import os

        client, env = self._fake_rclone_client({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "huge_video.mp4", "type": "file", "content": "mp4", "id": "id:vid-huge-1"},
                        {"path": "huge_video_unavail.mp4", "type": "file", "content": "mp4", "id": "id:vid-huge-2"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "paths": {
                            "id:vid-huge-2": {"ok": False, "reason": "unavailable", "detail": "conversion_error"},
                        },
                    },
                },
            }
        })
        vcfg = VideoToolsConfig(
            ffmpeg_exe=Path("ffmpeg.exe"),
            ffprobe_exe=Path("ffprobe.exe"),
            video_thumbnail_max_input_bytes=1024,
            video_thumbnail_timeout_seconds=5,
        )
        service = VideoThumbnailService(
            client,
            "dropbox:",
            None,
            vcfg,
            cache_dir=self.root / "ThumbnailCache",
        )

        with patch.dict(os.environ, env, clear=False):
            with patch.object(service, "_run_ffmpeg", side_effect=AssertionError("ffmpeg should not run")):
                d_hit = service._descriptor(
                    "remote",
                    "huge_video.mp4",
                    None,
                    3 * 1024 * 1024 * 1024,
                    1710000000.0,
                    backend_id="dropbox",
                    rclone_target="dropbox:huge_video.mp4",
                    remote_root="dropbox:",
                    remote_id="id:vid-huge-1",
                    provider_kind="dropbox",
                )
                d_fallback = service._descriptor(
                    "remote",
                    "huge_video_unavail.mp4",
                    None,
                    3 * 1024 * 1024 * 1024,
                    1710000000.0,
                    backend_id="dropbox",
                    rclone_target="dropbox:huge_video_unavail.mp4",
                    remote_root="dropbox:",
                    remote_id="id:vid-huge-2",
                    provider_kind="dropbox",
                )
                r_hit = service.ensure_thumbnail(d_hit, remote_input_url="http://127.0.0.1:8000/file?path=huge_video.mp4")
                r_fallback = service.ensure_thumbnail(d_fallback, remote_input_url="http://127.0.0.1:8000/file?path=huge_video_unavail.mp4")

        self.assertTrue(r_hit.ok)
        self.assertEqual(r_fallback.status, "oversized")
        self.assertIsNone(r_fallback.path)
