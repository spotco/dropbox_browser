from __future__ import annotations

from pathlib import Path
import re
import subprocess
import threading
import unittest
from http import HTTPStatus
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen
from unittest.mock import patch

import dropbox_browser.config as config_module
import dropbox_browser.thumbnails as thumbnails_module
from dropbox_browser.config import PROJECT_ROOT, ThumbnailConfig
from dropbox_browser.thumbnails import (
    THUMBNAILABLE_IMAGE_EXTENSIONS,
    ThumbnailService,
    build_thumbnail_cache_key,
    is_thumbnailable_image,
    thumbnail_cache_path,
    thumbnail_descriptor_for_row,
    thumbnail_source_for_row,
    thumbnailable_image_extension,
)

try:
    from tests.app_test_support import AppTestCase
    from tests.support import IsolatedPathsTestCase, SimulatedLsjsonResponse, SimulatedRclone
    from tests.support import TestServer
except ImportError:
    from app_test_support import AppTestCase
    from support import IsolatedPathsTestCase, SimulatedLsjsonResponse, SimulatedRclone
    from support import TestServer


def _js_previewable_extensions() -> set[str]:
    js_path = PROJECT_ROOT / "dropbox_browser" / "assets" / "js" / "browse" / "image-hover-preview.js"
    text = js_path.read_text(encoding="utf-8")
    return {
        match.group(1)
        for match in re.finditer(r'^\s*"(\.[^"]+)"\s*,?\s*$', text, flags=re.MULTILINE)
    }


class ThumbnailRulesTests(unittest.TestCase):
    def test_thumbnailable_extension_is_casefolded(self) -> None:
        self.assertEqual(thumbnailable_image_extension("Photos/Cover.JPG"), ".jpg")

    def test_is_thumbnailable_image_accepts_supported_extensions(self) -> None:
        self.assertTrue(is_thumbnailable_image("Camera Uploads/shot.png", is_dir=False))
        self.assertTrue(is_thumbnailable_image("illustration.SVG", is_dir=False))
        self.assertTrue(is_thumbnailable_image("album art.WEBP", is_dir=False))

    def test_is_thumbnailable_image_rejects_folders(self) -> None:
        self.assertFalse(is_thumbnailable_image("folder.png", is_dir=True))
        self.assertFalse(is_thumbnailable_image("gallery.svg", is_dir=True))

    def test_is_thumbnailable_image_rejects_unsupported_extensions(self) -> None:
        self.assertFalse(is_thumbnailable_image("song.mp3", is_dir=False))
        self.assertFalse(is_thumbnailable_image("README", is_dir=False))
        self.assertFalse(is_thumbnailable_image("archive.tar.gz", is_dir=False))

    def test_python_thumbnail_extensions_match_hover_preview_js(self) -> None:
        self.assertEqual(set(THUMBNAILABLE_IMAGE_EXTENSIONS), _js_previewable_extensions())


class ThumbnailCacheKeyTests(unittest.TestCase):
    def test_changed_size_produces_new_cache_key(self) -> None:
        key_one = build_thumbnail_cache_key(
            source="remote",
            rel_path="Photos/cover.jpg",
            size_bytes=100,
            modified_time=1710000000.0,
            thumbnail_size=64,
        )
        key_two = build_thumbnail_cache_key(
            source="remote",
            rel_path="Photos/cover.jpg",
            size_bytes=101,
            modified_time=1710000000.0,
            thumbnail_size=64,
        )

        self.assertNotEqual(key_one, key_two)

    def test_changed_modified_time_produces_new_cache_key(self) -> None:
        key_one = build_thumbnail_cache_key(
            source="remote",
            rel_path="Photos/cover.jpg",
            size_bytes=100,
            modified_time=1710000000.0,
            thumbnail_size=64,
        )
        key_two = build_thumbnail_cache_key(
            source="remote",
            rel_path="Photos/cover.jpg",
            size_bytes=100,
            modified_time=1710000001.0,
            thumbnail_size=64,
        )

        self.assertNotEqual(key_one, key_two)

    def test_source_changes_cache_key(self) -> None:
        remote_key = build_thumbnail_cache_key(
            source="remote",
            rel_path="Photos/cover.jpg",
            size_bytes=100,
            modified_time=1710000000.0,
            thumbnail_size=64,
        )
        local_key = build_thumbnail_cache_key(
            source="local",
            rel_path="Photos/cover.jpg",
            size_bytes=100,
            modified_time=1710000000.0,
            thumbnail_size=64,
        )

        self.assertNotEqual(remote_key, local_key)

    def test_thumbnail_cache_path_uses_sharded_hash_layout(self) -> None:
        cache_root = Path("X:/ThumbnailCache")
        cache_key = "abcdef0123456789" * 4

        path = thumbnail_cache_path(cache_key, cache_dir=cache_root)

        self.assertEqual(path, cache_root / "ab" / "cd" / f"{cache_key}.png")


class ThumbnailDescriptorTests(unittest.TestCase):
    def test_thumbnail_source_prefers_local_for_has_diffs(self) -> None:
        source = thumbnail_source_for_row({
            "is_dir": False,
            "remote": True,
            "local": True,
            "status_label": "Has Diffs",
        })

        self.assertEqual(source, "local")

    def test_thumbnail_source_defaults_to_remote_when_both_exist_without_diffs(self) -> None:
        source = thumbnail_source_for_row({
            "is_dir": False,
            "remote": True,
            "local": True,
            "status_label": "Synced",
        })

        self.assertEqual(source, "remote")

    def test_thumbnail_descriptor_uses_actual_windows_resolved_local_path(self) -> None:
        cache_root = Path("X:/ThumbnailCache")
        actual_local_path = Path(r"E:\music\＊NSYNC - Bye Bye Bye.jpg")
        descriptor = thumbnail_descriptor_for_row(
            "music",
            {
                "name": "*NSYNC - Bye Bye Bye.jpg",
                "is_dir": False,
                "remote": True,
                "local": True,
                "status_label": "Has Diffs",
                "local_path": str(actual_local_path),
                "local_size": 222,
                "remote_size": 111,
                "local_mtime": 1710000002.0,
                "remote_mtime": 1710000001.0,
            },
            thumbnail_size=64,
            cache_dir=cache_root,
        )

        self.assertIsNotNone(descriptor)
        assert descriptor is not None
        self.assertEqual(descriptor.source, "local")
        self.assertEqual(descriptor.local_path, actual_local_path)
        self.assertEqual(descriptor.rel_path, "music/*NSYNC - Bye Bye Bye.jpg")
        self.assertEqual(descriptor.size_bytes, 222)
        self.assertEqual(descriptor.modified_time, 1710000002.0)
        self.assertEqual(
            descriptor.cache_path,
            cache_root / descriptor.cache_key[:2] / descriptor.cache_key[2:4] / f"{descriptor.cache_key}.png",
        )

    def test_thumbnail_descriptor_ignores_non_image_rows(self) -> None:
        descriptor = thumbnail_descriptor_for_row(
            "",
            {
                "name": "track.mp3",
                "is_dir": False,
                "remote": True,
                "local": False,
                "remote_size": 10,
                "remote_mtime": 1710000000.0,
            },
            thumbnail_size=64,
        )

        self.assertIsNone(descriptor)

    def test_thumbnail_cache_dir_defaults_to_configured_root(self) -> None:
        cache_root = Path("X:/ThumbnailCache")
        with patch.object(thumbnails_module, "THUMBNAIL_CACHE_DIR", cache_root):
            descriptor = thumbnails_module.thumbnail_descriptor_for_row(
                "",
                {
                    "name": "cover.png",
                    "is_dir": False,
                    "remote": True,
                    "local": False,
                    "remote_size": 10,
                    "remote_mtime": 1710000000.0,
                },
                thumbnail_size=64,
            )

        self.assertIsNotNone(descriptor)
        assert descriptor is not None
        self.assertEqual(descriptor.cache_path.parent.parent.parent, cache_root)


class ThumbnailServiceTests(IsolatedPathsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.thumbnail_cache_dir = self.root / "ThumbnailCache"
        self.magick_exe = self.root / "ImageMagick" / "magick.exe"
        self.magick_exe.parent.mkdir(parents=True, exist_ok=True)
        self.magick_exe.write_bytes(b"")
        self.config_patcher = patch.object(thumbnails_module, "THUMBNAIL_CACHE_DIR", self.thumbnail_cache_dir)
        self.config_patcher.start()
        self.addCleanup(self.config_patcher.stop)
        self.temp_patcher = patch.object(thumbnails_module, "TEMP_DIR", self.temp_dir)
        self.temp_patcher.start()
        self.addCleanup(self.temp_patcher.stop)

    def _thumbnail_config(self, *, enabled: bool = True, max_input_bytes: int = 1024 * 1024) -> ThumbnailConfig:
        return ThumbnailConfig(
            enabled=enabled,
            configured_enabled=enabled,
            cache_dir=self.thumbnail_cache_dir,
            magick_exe=self.magick_exe if enabled else None,
            size=64,
            max_input_bytes=max_input_bytes,
            timeout_seconds=1.5,
        )

    def test_descriptor_for_local_path_uses_windows_resolved_local_name(self) -> None:
        local_root = self.create_local_root({"music/＊NSYNC - Bye Bye Bye.jpg": b"jpg"})
        service = ThumbnailService(SimulatedRclone(), "dropbox:", local_root, self._thumbnail_config())

        descriptor = service.descriptor_for_path("music/*NSYNC - Bye Bye Bye.jpg", "local")

        self.assertIsNotNone(descriptor)
        assert descriptor is not None
        self.assertEqual(descriptor.local_path, local_root / "music" / "＊NSYNC - Bye Bye Bye.jpg")
        self.assertEqual(descriptor.source, "local")

    def test_descriptor_for_remote_path_uses_rclone_stat_and_remote_source(self) -> None:
        local_file = self.root / "cover.jpg"
        local_file.write_bytes(b"abcdef")
        rclone = SimulatedRclone({
            "dropbox:photos/cover.jpg": [SimulatedLsjsonResponse(items=[{
                "Name": "cover.jpg",
                "Path": "photos/cover.jpg",
                "IsDir": False,
                "Size": 6,
                "ModTime": "2024-01-01T12:00:00Z",
            }])],
        })
        service = ThumbnailService(rclone, "dropbox:", None, self._thumbnail_config())

        descriptor = service.descriptor_for_path("photos/cover.jpg", "remote")

        self.assertIsNotNone(descriptor)
        assert descriptor is not None
        self.assertEqual(descriptor.source, "remote")
        self.assertEqual(descriptor.size_bytes, 6)
        self.assertIsNone(descriptor.local_path)

    def test_descriptor_for_remote_path_treats_empty_modtime_as_missing(self) -> None:
        rclone = SimulatedRclone({
            "dropbox:photos/cover.jpg": [SimulatedLsjsonResponse(items=[{
                "Name": "cover.jpg",
                "Path": "photos/cover.jpg",
                "IsDir": False,
                "Size": 6,
                "ModTime": "",
            }])],
        })
        service = ThumbnailService(rclone, "dropbox:", None, self._thumbnail_config())

        descriptor = service.descriptor_for_path("photos/cover.jpg", "remote")

        self.assertIsNotNone(descriptor)
        assert descriptor is not None
        self.assertIsNone(descriptor.modified_time)

    def test_ensure_thumbnail_generates_from_local_file_and_writes_cache_atomically(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"image-bytes"})
        service = ThumbnailService(SimulatedRclone(), "dropbox:", local_root, self._thumbnail_config())
        descriptor = service.descriptor_for_path("photos/cover.png", "local")
        generated_bytes = b"png-thumb"

        def fake_run(cmd, stdout=None, stderr=None, check=None, timeout=None):
            output_path = Path(str(cmd[-1]).split("png:", 1)[1])
            output_path.write_bytes(generated_bytes)
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=fake_run) as run_mock:
            result = service.ensure_thumbnail(descriptor)

        self.assertTrue(result.ok)
        assert result.path is not None
        self.assertEqual(result.status, "generated")
        self.assertEqual(result.path.read_bytes(), generated_bytes)
        self.assertTrue(result.path.is_file())
        self.assertEqual(run_mock.call_count, 1)
        self.assertFalse(any(self.temp_dir.glob("thumbnail-out-*")))
        events = self.read_trace_events()
        self.assertEqual([event["event"] for event in events], [
            "thumbnail_cache_miss",
            "thumbnail_generation_success",
        ])
        self.assertEqual(events[0]["rel_path"], "photos/cover.png")
        self.assertEqual(events[0]["source"], "local")
        self.assertEqual(events[1]["output_size_bytes"], len(generated_bytes))
        self.assertIn("elapsed_ms", events[1])
        self.assertNotIn("local_path", events[0])
        self.assertNotIn("local_path", events[1])

    def test_ensure_thumbnail_downloads_remote_source_to_temp_before_thumbnailing(self) -> None:
        remote_bytes = b"remote-image"
        rclone = SimulatedRclone(
            {
                "dropbox:photos/cover.jpg": [SimulatedLsjsonResponse(items=[{
                    "Name": "cover.jpg",
                    "Path": "photos/cover.jpg",
                    "IsDir": False,
                    "Size": len(remote_bytes),
                    "ModTime": "2024-01-01T12:00:00Z",
                }])],
            },
            cat_data={"dropbox:photos/cover.jpg": remote_bytes},
        )
        service = ThumbnailService(rclone, "dropbox:", None, self._thumbnail_config())
        descriptor = service.descriptor_for_path("photos/cover.jpg", "remote")

        def fake_run(cmd, stdout=None, stderr=None, check=None, timeout=None):
            self.assertIn("-define", cmd)
            self.assertIn("jpeg:size=128x128", cmd)
            input_arg = next(str(arg) for arg in cmd[1:] if str(arg).endswith("[0]"))
            input_path = Path(input_arg.rsplit("[0]", 1)[0])
            output_path = Path(str(cmd[-1]).split("png:", 1)[1])
            self.assertEqual(input_path.read_bytes(), remote_bytes)
            output_path.write_bytes(b"png-thumb")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=fake_run):
            result = service.ensure_thumbnail(descriptor)

        self.assertTrue(result.ok)
        self.assertEqual(
            [call for call in rclone.calls if call["args"][0] == "copyto"],
            [call for call in rclone.calls if call["args"][0] == "copyto"],
        )
        self.assertEqual(len([call for call in rclone.calls if call["args"][0] == "copyto"]), 1)
        self.assertFalse(any(self.temp_dir.glob("thumbnail-src-*")))

    def test_ensure_thumbnail_rejects_oversized_input_before_subprocess(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"x" * 11})
        service = ThumbnailService(
            SimulatedRclone(),
            "dropbox:",
            local_root,
            self._thumbnail_config(max_input_bytes=10),
        )
        descriptor = service.descriptor_for_path("photos/cover.png", "local")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=AssertionError("should not run")):
            result = service.ensure_thumbnail(descriptor)

        self.assertEqual(result.status, "oversized")
        self.assertIsNone(result.path)
        events = self.read_trace_events()
        self.assertEqual([event["event"] for event in events], ["thumbnail_oversized_input"])
        self.assertEqual(events[0]["input_size_bytes"], 11)

    def test_ensure_thumbnail_returns_timeout_and_cleans_temp_files(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"image-bytes"})
        service = ThumbnailService(SimulatedRclone(), "dropbox:", local_root, self._thumbnail_config())
        descriptor = service.descriptor_for_path("photos/cover.png", "local")

        def fake_run(cmd, stdout=None, stderr=None, check=None, timeout=None):
            raise subprocess.TimeoutExpired(cmd, timeout)

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=fake_run):
            result = service.ensure_thumbnail(descriptor)

        self.assertEqual(result.status, "timeout")
        self.assertFalse(any(self.temp_dir.glob("thumbnail-out-*")))
        self.assertFalse(any(self.thumbnail_cache_dir.rglob("*.png")))
        events = self.read_trace_events()
        self.assertEqual([event["event"] for event in events], [
            "thumbnail_cache_miss",
            "thumbnail_generation_timeout",
        ])
        self.assertIn("elapsed_ms", events[1])

    def test_ensure_thumbnail_coalesces_same_cache_key_requests(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"image-bytes"})
        service = ThumbnailService(SimulatedRclone(), "dropbox:", local_root, self._thumbnail_config())
        descriptor = service.descriptor_for_path("photos/cover.png", "local")
        started = threading.Event()
        release = threading.Event()
        call_count = 0
        call_guard = threading.Lock()

        def fake_generate(inner_descriptor):
            nonlocal call_count
            with call_guard:
                call_count += 1
            started.set()
            release.wait(5)
            assert inner_descriptor is not None
            inner_descriptor.cache_path.parent.mkdir(parents=True, exist_ok=True)
            inner_descriptor.cache_path.write_bytes(b"png-thumb")
            return thumbnails_module.ThumbnailResult(
                status="generated",
                descriptor=inner_descriptor,
                path=inner_descriptor.cache_path,
                cache_hit=False,
            )

        results: list[object] = [None, None]

        def run_request(index: int) -> None:
            results[index] = service.ensure_thumbnail(descriptor)

        with patch.object(service, "_generate_thumbnail", side_effect=fake_generate):
            first = threading.Thread(target=run_request, args=(0,))
            second = threading.Thread(target=run_request, args=(1,))
            first.start()
            self.assertTrue(started.wait(1))
            second.start()
            release.set()
            first.join(timeout=5)
            second.join(timeout=5)

        self.assertEqual(call_count, 1)
        self.assertEqual(results[0].status, "generated")
        self.assertIn(results[1].status, {"generated", "ready"})
        self.assertEqual(results[0].path, results[1].path)

    def test_ensure_thumbnail_logs_cache_hit_without_generation(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"image-bytes"})
        service = ThumbnailService(SimulatedRclone(), "dropbox:", local_root, self._thumbnail_config())
        descriptor = service.descriptor_for_path("photos/cover.png", "local")
        assert descriptor is not None
        descriptor.cache_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor.cache_path.write_bytes(b"cached-thumb")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=AssertionError("should not run")):
            result = service.ensure_thumbnail(descriptor)

        self.assertEqual(result.status, "ready")
        self.assertTrue(result.cache_hit)
        events = self.read_trace_events()
        self.assertEqual([event["event"] for event in events], ["thumbnail_cache_hit"])
        self.assertEqual(events[0]["cache_key"], descriptor.cache_key)

    def test_ensure_thumbnail_logs_magick_missing_when_disabled(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"image-bytes"})
        service = ThumbnailService(SimulatedRclone(), "dropbox:", local_root, self._thumbnail_config(enabled=False))
        descriptor = service.descriptor_for_path("photos/cover.png", "local")

        result = service.ensure_thumbnail(descriptor)

        self.assertEqual(result.status, "disabled")
        events = self.read_trace_events()
        self.assertEqual([event["event"] for event in events], ["thumbnail_magick_missing"])

    def test_ensure_thumbnail_logs_generation_failure(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"image-bytes"})
        service = ThumbnailService(SimulatedRclone(), "dropbox:", local_root, self._thumbnail_config())
        descriptor = service.descriptor_for_path("photos/cover.png", "local")

        def fake_run(cmd, stdout=None, stderr=None, check=None, timeout=None):
            return subprocess.CompletedProcess(cmd, 1, b"", b"magick failed")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=fake_run):
            result = service.ensure_thumbnail(descriptor)

        self.assertEqual(result.status, "failed")
        events = self.read_trace_events()
        self.assertEqual([event["event"] for event in events], [
            "thumbnail_cache_miss",
            "thumbnail_generation_failure",
        ])
        self.assertEqual(events[1]["error_message"], "magick failed")

    def test_descriptor_for_path_logs_unsupported_format(self) -> None:
        local_root = self.create_local_root({"photos/track.mp3": b"audio"})
        service = ThumbnailService(SimulatedRclone(), "dropbox:", local_root, self._thumbnail_config())

        descriptor = service.descriptor_for_path("photos/track.mp3", "local")

        self.assertIsNone(descriptor)
        events = self.read_trace_events()
        self.assertEqual([event["event"] for event in events], ["thumbnail_unsupported_format"])
        self.assertEqual(events[0]["rel_path"], "photos/track.mp3")


class ThumbnailHttpTests(AppTestCase):
    def _thumbnail_config(self, magick_exe: Path | None) -> ThumbnailConfig:
        return ThumbnailConfig(
            enabled=magick_exe is not None,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=magick_exe,
            size=64,
            max_input_bytes=1024 * 1024,
            timeout_seconds=1.5,
        )

    def test_thumbnail_route_serves_generated_local_png(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"local-image"})
        magick_exe = self.root / "ImageMagick" / "magick.exe"
        magick_exe.parent.mkdir(parents=True, exist_ok=True)
        magick_exe.write_bytes(b"")
        app = self._build_app(
            SimulatedRclone({}),
            local_root=local_root,
            workers=1,
            thumbnail_config=self._thumbnail_config(magick_exe),
        )

        def fake_run(cmd, stdout=None, stderr=None, check=None, timeout=None):
            output_path = Path(str(cmd[-1]).split("png:", 1)[1])
            output_path.write_bytes(b"png-thumb")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=fake_run):
            with TestServer(app) as server:
                with urlopen(server.base_url + "/thumbnail?path=photos%2Fcover.png&source=local", timeout=5) as response:
                    body = response.read()
                    headers = response.headers
                    status = response.status

        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(body, b"png-thumb")
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(headers["Cache-Control"], "no-store, no-cache, must-revalidate")
        self.assertEqual(headers["Pragma"], "no-cache")
        self.assertEqual(headers["Expires"], "0")
        self.assertNotIn("ETag", headers)

    def test_thumbnail_route_serves_generated_remote_png(self) -> None:
        remote_bytes = b"remote-image"
        magick_exe = self.root / "ImageMagick" / "magick.exe"
        magick_exe.parent.mkdir(parents=True, exist_ok=True)
        magick_exe.write_bytes(b"")
        rclone = SimulatedRclone(
            {
                "dropbox:": [SimulatedLsjsonResponse(items=[{
                    "Name": "photos",
                    "Path": "photos",
                    "IsDir": True,
                }])],
                "dropbox:photos": [SimulatedLsjsonResponse(items=[{
                    "Name": "cover.jpg",
                    "Path": "cover.jpg",
                    "IsDir": False,
                    "Size": len(remote_bytes),
                    "ModTime": "2024-01-01T12:00:00Z",
                }])],
                "dropbox:photos/cover.jpg": [SimulatedLsjsonResponse(items=[{
                    "Name": "cover.jpg",
                    "Path": "photos/cover.jpg",
                    "IsDir": False,
                    "Size": len(remote_bytes),
                    "ModTime": "2024-01-01T12:00:00Z",
                }])],
            },
            cat_data={"dropbox:photos/cover.jpg": remote_bytes},
        )
        app = self._build_app(
            rclone,
            local_root=None,
            workers=1,
            thumbnail_config=self._thumbnail_config(magick_exe),
        )

        def fake_run(cmd, stdout=None, stderr=None, check=None, timeout=None):
            self.assertIn("-define", cmd)
            self.assertIn("jpeg:size=128x128", cmd)
            input_arg = next(str(arg) for arg in cmd[1:] if str(arg).endswith("[0]"))
            input_path = Path(input_arg.rsplit("[0]", 1)[0])
            output_path = Path(str(cmd[-1]).split("png:", 1)[1])
            self.assertEqual(input_path.read_bytes(), remote_bytes)
            output_path.write_bytes(b"png-thumb")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=fake_run):
            with TestServer(app) as server:
                with urlopen(server.base_url + "/thumbnail?path=photos%2Fcover.jpg&source=remote&path_schema=2", timeout=5) as response:
                    body = response.read()
                    headers = response.headers
                    status = response.status

        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(body, b"png-thumb")
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertTrue(any(call["args"][0] == "lsjson" for call in rclone.calls))

    def test_thumbnail_head_returns_headers_without_body(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"local-image"})
        magick_exe = self.root / "ImageMagick" / "magick.exe"
        magick_exe.parent.mkdir(parents=True, exist_ok=True)
        magick_exe.write_bytes(b"")
        app = self._build_app(
            SimulatedRclone({}),
            local_root=local_root,
            workers=1,
            thumbnail_config=self._thumbnail_config(magick_exe),
        )

        def fake_run(cmd, stdout=None, stderr=None, check=None, timeout=None):
            output_path = Path(str(cmd[-1]).split("png:", 1)[1])
            output_path.write_bytes(b"png-thumb")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=fake_run):
            with TestServer(app) as server:
                status, headers, body = server.head(
                    "/thumbnail?path=photos%2Fcover.png&source=local",
                    timeout=30,
                )

        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(body, b"")
        self.assertEqual(headers["content-type"], "image/png")
        self.assertEqual(headers["cache-control"], "no-store, no-cache, must-revalidate")
        self.assertEqual(headers["pragma"], "no-cache")
        self.assertEqual(headers["expires"], "0")
        self.assertGreater(int(headers["content-length"]), 0)

    def test_thumbnail_route_rejects_unsupported_extension(self) -> None:
        local_root = self.create_local_root({"photos/track.mp3": b"audio"})
        app = self._build_app(
            SimulatedRclone({}),
            local_root=local_root,
            workers=1,
            thumbnail_config=self._thumbnail_config(None),
        )

        with TestServer(app) as server:
            with self.assertRaises(HTTPError) as raised:
                urlopen(server.base_url + "/thumbnail?path=photos%2Ftrack.mp3&source=local", timeout=5)

        self.assertEqual(raised.exception.code, HTTPStatus.NOT_FOUND)
        raised.exception.close()

    def test_thumbnail_route_rejects_path_traversal(self) -> None:
        app = self._build_app(
            SimulatedRclone({}),
            local_root=self.create_local_root({}),
            workers=1,
            thumbnail_config=self._thumbnail_config(None),
        )

        with TestServer(app) as server:
            with self.assertRaises(HTTPError) as raised:
                urlopen(server.base_url + "/thumbnail?path=..%2Fsecret.png&source=local", timeout=5)

        self.assertEqual(raised.exception.code, HTTPStatus.BAD_REQUEST)
        raised.exception.close()

    def test_thumbnail_route_serves_cached_hit_without_regeneration(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"local-image"})
        magick_exe = self.root / "ImageMagick" / "magick.exe"
        magick_exe.parent.mkdir(parents=True, exist_ok=True)
        magick_exe.write_bytes(b"")
        app = self._build_app(
            SimulatedRclone({}),
            local_root=local_root,
            workers=1,
            thumbnail_config=self._thumbnail_config(magick_exe),
        )
        descriptor = app.thumbnail_service.descriptor_for_path("photos/cover.png", "local")
        assert descriptor is not None
        descriptor.cache_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor.cache_path.write_bytes(b"cached-thumb")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=AssertionError("should not run")):
            with TestServer(app) as server:
                with urlopen(server.base_url + "/thumbnail?path=" + quote("photos/cover.png") + "&source=local", timeout=5) as response:
                    body = response.read()
                    headers = response.headers

        self.assertEqual(body, b"cached-thumb")
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(headers["Cache-Control"], "no-store, no-cache, must-revalidate")
        self.assertEqual(headers["Pragma"], "no-cache")
        self.assertEqual(headers["Expires"], "0")

    def test_thumbnail_route_returns_not_found_when_generation_fails(self) -> None:
        local_root = self.create_local_root({"photos/cover.png": b"local-image"})
        magick_exe = self.root / "ImageMagick" / "magick.exe"
        magick_exe.parent.mkdir(parents=True, exist_ok=True)
        magick_exe.write_bytes(b"")
        app = self._build_app(
            SimulatedRclone({}),
            local_root=local_root,
            workers=1,
            thumbnail_config=self._thumbnail_config(magick_exe),
        )

        def fake_run(cmd, stdout=None, stderr=None, check=None, timeout=None):
            return subprocess.CompletedProcess(cmd, 1, b"", b"magick failed")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=fake_run):
            with TestServer(app) as server:
                with self.assertRaises(HTTPError) as raised:
                    urlopen(server.base_url + "/thumbnail?path=photos%2Fcover.png&source=local", timeout=5)

        self.assertEqual(raised.exception.code, HTTPStatus.NOT_FOUND)
        raised.exception.close()

    def test_thumbnail_service_caps_concurrent_generations_and_skips_cancelled_waiters(self) -> None:
        import time

        local_root = self.create_local_root({
            "photos/a.png": b"img-a",
            "photos/b.png": b"img-b",
            "photos/c.png": b"img-c",
            "photos/d.png": b"img-d",
        })
        magick_exe = self.root / "ImageMagick" / "magick.exe"
        magick_exe.parent.mkdir(parents=True, exist_ok=True)
        magick_exe.write_bytes(b"")
        service = ThumbnailService(
            SimulatedRclone({}),
            "dropbox:",
            local_root,
            self._thumbnail_config(magick_exe),
            max_concurrent_generations=2,
        )
        descs = [service.descriptor_for_path(f"photos/{name}.png", "local") for name in ("a", "b", "c", "d")]
        assert all(d is not None for d in descs)

        active = 0
        max_active = 0
        generated_paths: list[str] = []
        guard = threading.Lock()
        two_started = threading.Event()
        release = threading.Event()

        def fake_generate(descriptor, **_kwargs):
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
                generated_paths.append(descriptor.rel_path)
                if active >= 2:
                    two_started.set()
            try:
                release.wait(timeout=5.0)
                descriptor.cache_path.parent.mkdir(parents=True, exist_ok=True)
                descriptor.cache_path.write_bytes(b"png-bytes")
                return thumbnails_module.ThumbnailResult(
                    status="generated",
                    descriptor=descriptor,
                    path=descriptor.cache_path,
                    cache_hit=False,
                )
            finally:
                with guard:
                    active -= 1

        cancelled_d = threading.Event()
        results: dict[str, thumbnails_module.ThumbnailResult] = {}

        def run_one(name: str, desc, cancel_ev: threading.Event | None = None) -> None:
            results[name] = service.ensure_thumbnail(
                desc,
                is_cancelled=(cancel_ev.is_set if cancel_ev is not None else None),
            )

        with patch.object(service, "_generate_thumbnail", side_effect=fake_generate):
            ta = threading.Thread(target=run_one, args=("a", descs[0]))
            tb = threading.Thread(target=run_one, args=("b", descs[1]))
            tc = threading.Thread(target=run_one, args=("c", descs[2]))
            td = threading.Thread(target=run_one, args=("d", descs[3], cancelled_d))
            ta.start()
            tb.start()
            self.assertTrue(two_started.wait(timeout=2.0))
            tc.start()
            td.start()
            time.sleep(0.08)
            # Cancel d while it is queued waiting on the semaphore.
            cancelled_d.set()
            td.join(timeout=2.0)
            self.assertFalse(td.is_alive())
            self.assertEqual(results["d"].status, "cancelled")

            release.set()
            ta.join(timeout=5.0)
            tb.join(timeout=5.0)
            tc.join(timeout=5.0)

        self.assertEqual(max_active, 2)
        self.assertEqual(results["a"].status, "generated")
        self.assertEqual(results["b"].status, "generated")
        self.assertEqual(results["c"].status, "generated")
        self.assertNotIn("photos/d.png", generated_paths)


class CloudImageThumbnailTests(IsolatedPathsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.thumbnail_cache_dir = self.root / "ThumbnailCache"
        self.magick_exe = self.root / "ImageMagick" / "magick.exe"
        self.magick_exe.parent.mkdir(parents=True, exist_ok=True)
        self.magick_exe.write_bytes(b"")
        self.config_patcher = patch.object(thumbnails_module, "THUMBNAIL_CACHE_DIR", self.thumbnail_cache_dir)
        self.config_patcher.start()
        self.addCleanup(self.config_patcher.stop)
        self.temp_patcher = patch.object(thumbnails_module, "TEMP_DIR", self.temp_dir)
        self.temp_patcher.start()
        self.addCleanup(self.temp_patcher.stop)

    def _thumbnail_config(
        self,
        *,
        magick_exe: Path | None = None,
        configured_enabled: bool = True,
        max_input_bytes: int = 64 * 1024 * 1024,
    ) -> ThumbnailConfig:
        exe = self.magick_exe if magick_exe is None and configured_enabled else magick_exe
        return ThumbnailConfig(
            enabled=bool(configured_enabled and exe is not None),
            configured_enabled=configured_enabled,
            cache_dir=self.thumbnail_cache_dir,
            magick_exe=exe,
            size=64,
            max_input_bytes=max_input_bytes,
            timeout_seconds=2.0,
        )

    def _fake_rclone_client(self, fixture: dict) -> tuple[object, dict[str, str]]:
        import json
        import sys
        from dropbox_browser.rclone import RcloneClient

        fake_rclone_cmd = Path(__file__).resolve().parent / ("fake_rclone.cmd" if sys.platform == "win32" else "fake_rclone.py")
        fixture_path = self.root / f"fixture-{id(fixture)}.json"
        state_path = self.root / f"state-{id(fixture)}.json"
        call_log_path = self.root / f"calls-{id(fixture)}.jsonl"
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

    def test_dropbox_and_gdrive_cloud_thumbnail_hits_skip_copyto_and_magick(self) -> None:
        import base64
        import os

        jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
        webp_bytes = b"RIFF\x10\x00\x00\x00WEBPfakewebp"
        client, env = self._fake_rclone_client({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Photos/by_id.jpg", "type": "file", "content": "full-jpg", "id": "id:db-123"},
                        {"path": "Photos/by_path.jpg", "type": "file", "content": "full-jpg-2"},
                    ],
                    "backend_thumbnails": {"enabled": True},
                },
                "gdrive:": {
                    "entries": [
                        {"path": "Album/pic.webp", "type": "file", "content": "full-webp", "id": "gd-id-99"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "paths": {
                            "gd-id-99": {
                                "ok": True,
                                "base64": base64.b64encode(webp_bytes).decode("ascii"),
                                "content_type": "image/webp",
                            }
                        },
                    },
                },
            }
        })
        # Even without ImageMagick, cloud thumbnails succeed when configured_enabled=True.
        cfg = ThumbnailConfig(
            enabled=False,
            configured_enabled=True,
            cache_dir=self.thumbnail_cache_dir,
            magick_exe=None,
            size=64,
            max_input_bytes=64 * 1024 * 1024,
            timeout_seconds=5.0,
        )
        service = ThumbnailService(client, "dropbox:", None, cfg)

        with patch.dict(os.environ, env, clear=False):
            with patch.object(service, "_run_magick", side_effect=AssertionError("magick should not run")):
                desc_db_id = service.descriptor_for_path("Photos/by_id.jpg", "remote")
                desc_db_path = service.descriptor_for_path("Photos/by_path.jpg", "remote")
                res_db_id = service.ensure_thumbnail(desc_db_id)
                res_db_path = service.ensure_thumbnail(desc_db_path)

                desc_gd = thumbnails_module._descriptor_from_parts(
                    source="remote",
                    rel_path="Album/pic.webp",
                    local_path=None,
                    size_bytes=9,
                    modified_time=1710000000.0,
                    thumbnail_size=64,
                    cache_dir=self.thumbnail_cache_dir,
                    rclone_target="gdrive:Album/pic.webp",
                    backend_id="gdrive",
                    remote_root="gdrive:",
                    remote_id="gd-id-99",
                    provider_kind="gdrive",
                )
                res_gd = service.ensure_thumbnail(desc_gd)

        self.assertTrue(res_db_id.ok)
        self.assertTrue(res_db_path.ok)
        self.assertTrue(res_gd.ok)
        assert res_db_id.path is not None and res_gd.path is not None
        self.assertEqual(res_db_id.path.read_bytes(), jpeg_bytes)
        self.assertEqual(res_gd.path.read_bytes(), webp_bytes)
        calls = self._read_calls(client)
        self.assertFalse(any(c[0] == "copyto" for c in calls))
        thumb_calls = [c for c in calls if c[:2] == ["backend", "thumbnail"]]
        self.assertEqual(len(thumb_calls), 3)
        self.assertIn("id=id:db-123", thumb_calls[0])
        self.assertIn("Photos/by_path.jpg", thumb_calls[1])
        self.assertIn("id=gd-id-99", thumb_calls[2])
        self.assertFalse(any(self.temp_dir.glob("thumbnail-cloud-*")))

    def test_cloud_thumbnail_falls_back_on_unsupported_too_large_unavailable_and_stock_rclone(self) -> None:
        import os

        client, env = self._fake_rclone_client({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Photos/unsupported.svg", "type": "file", "content": "<svg/>"},
                        {"path": "Photos/too_large.jpg", "type": "file", "content": "big"},
                        {"path": "Photos/unavailable.jpg", "type": "file", "content": "unavail"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "paths": {
                            "Photos/unsupported.svg": {"ok": False, "reason": "unsupported", "detail": "unsupported_extension"},
                            "Photos/unavailable.jpg": {"ok": False, "reason": "unavailable", "detail": "conversion_error"},
                        },
                    },
                },
                "gdrive:": {
                    "entries": [
                        {"path": "stock1.jpg", "type": "file", "content": "gd1"},
                        {"path": "stock2.jpg", "type": "file", "content": "gd2"},
                    ],
                    "backend_thumbnails": {"mode": "stock"},
                },
                "s3:": {
                    "entries": [
                        {"path": "other.jpg", "type": "file", "content": "s3-img"},
                    ],
                },
            }
        })
        service = ThumbnailService(client, "dropbox:", None, self._thumbnail_config())
        magick_runs = 0

        def fake_magick(input_path, output_path, thumbnail_size):
            nonlocal magick_runs
            magick_runs += 1
            output_path.write_bytes(b"\x89PNG\r\n\x1a\nfallback")
            return subprocess.CompletedProcess(["magick", str(input_path), str(output_path)], 0, b"", b"")

        with patch.dict(os.environ, env, clear=False):
            with patch.object(service, "_run_magick", side_effect=fake_magick):
                d_unsup = service.descriptor_for_path("Photos/unsupported.svg", "remote")
                r_unsup = service.ensure_thumbnail(d_unsup)

                d_large = thumbnails_module._descriptor_from_parts(
                    source="remote",
                    rel_path="Photos/too_large.jpg",
                    local_path=None,
                    size_bytes=21 * 1024 * 1024,
                    modified_time=1710000000.0,
                    thumbnail_size=64,
                    cache_dir=self.thumbnail_cache_dir,
                    rclone_target="dropbox:Photos/too_large.jpg",
                    remote_root="dropbox:",
                    provider_kind="dropbox",
                )
                fake_in = self.root / "fake_in.jpg"
                fake_in.write_bytes(b"big")
                with patch.object(service, "_materialize_source", return_value=(fake_in, None)):
                    r_large = service.ensure_thumbnail(d_large)

                d_unavail = service.descriptor_for_path("Photos/unavailable.jpg", "remote")
                r_unavail = service.ensure_thumbnail(d_unavail)

                d_gd1 = thumbnails_module._descriptor_from_parts(
                    source="remote",
                    rel_path="stock1.jpg",
                    local_path=None,
                    size_bytes=3,
                    modified_time=1710000000.0,
                    thumbnail_size=64,
                    cache_dir=self.thumbnail_cache_dir,
                    rclone_target="gdrive:stock1.jpg",
                    backend_id="gdrive",
                    remote_root="gdrive:",
                    provider_kind="gdrive",
                )
                d_gd2 = thumbnails_module._descriptor_from_parts(
                    source="remote",
                    rel_path="stock2.jpg",
                    local_path=None,
                    size_bytes=3,
                    modified_time=1710000000.0,
                    thumbnail_size=64,
                    cache_dir=self.thumbnail_cache_dir,
                    rclone_target="gdrive:stock2.jpg",
                    backend_id="gdrive",
                    remote_root="gdrive:",
                    provider_kind="gdrive",
                )
                r_gd1 = service.ensure_thumbnail(d_gd1)
                r_gd2 = service.ensure_thumbnail(d_gd2)

                d_s3 = thumbnails_module._descriptor_from_parts(
                    source="remote",
                    rel_path="other.jpg",
                    local_path=None,
                    size_bytes=6,
                    modified_time=1710000000.0,
                    thumbnail_size=64,
                    cache_dir=self.thumbnail_cache_dir,
                    rclone_target="s3:other.jpg",
                    backend_id="s3",
                    remote_root="s3:",
                    provider_kind=None,
                )
                r_s3 = service.ensure_thumbnail(d_s3)

        self.assertTrue(r_unsup.ok)
        self.assertTrue(r_large.ok)
        self.assertTrue(r_unavail.ok)
        self.assertTrue(r_gd1.ok)
        self.assertTrue(r_gd2.ok)
        self.assertTrue(r_s3.ok)
        self.assertEqual(magick_runs, 6)
        calls = self._read_calls(client)
        gd_thumb_calls = [c for c in calls if c[:2] == ["backend", "thumbnail"] and "gdrive:" in c]
        s3_thumb_calls = [c for c in calls if c[:2] == ["backend", "thumbnail"] and "s3:" in c]
        self.assertEqual(len(gd_thumb_calls), 1, "stock rclone unsupported result must be cached after first probe")
        self.assertEqual(len(s3_thumb_calls), 0, "non-Dropbox/GDrive remotes must skip backend thumbnail")
        self.assertFalse(any(self.temp_dir.glob("thumbnail-cloud-*")))

    def test_cloud_thumbnail_cancellation_aborts_subprocess_and_cleans_temp(self) -> None:
        import os
        import time

        client, env = self._fake_rclone_client({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Photos/slow.jpg", "type": "file", "content": "slow"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "delay_ms": 5000,
                    },
                },
            }
        })
        service = ThumbnailService(client, "dropbox:", None, self._thumbnail_config())
        cancelled = threading.Event()
        holder: dict[str, thumbnails_module.ThumbnailResult] = {}

        with patch.dict(os.environ, env, clear=False):
            desc = service.descriptor_for_path("Photos/slow.jpg", "remote")
            assert desc is not None

            def run_req() -> None:
                holder["result"] = service.ensure_thumbnail(desc, is_cancelled=cancelled.is_set)

            with patch.object(service, "_run_magick", side_effect=AssertionError("must not fall back after cancel")):
                t = threading.Thread(target=run_req)
                t.start()
                time.sleep(0.15)
                cancelled.set()
                t.join(timeout=4.0)

        self.assertFalse(t.is_alive())
        self.assertEqual(holder["result"].status, "cancelled")
        self.assertFalse(desc.cache_path.exists())
        self.assertFalse(any(self.temp_dir.glob("thumbnail-cloud-*")))

    def test_prefetch_cloud_batch_populates_cache_and_cleans_temp_dir(self) -> None:
        import os

        client, env = self._fake_rclone_client({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Photos/p1.jpg", "type": "file", "content": "a"},
                        {"path": "Photos/p2.jpg", "type": "file", "content": "b"},
                        {"path": "Photos/p3.jpg", "type": "file", "content": "c"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "paths": {
                            "Photos/p3.jpg": {"ok": False, "reason": "unsupported", "detail": "unsupported_image"},
                        },
                    },
                },
            }
        })
        service = ThumbnailService(client, "dropbox:", None, self._thumbnail_config())

        with patch.dict(os.environ, env, clear=False):
            d1 = service.descriptor_for_path("Photos/p1.jpg", "remote")
            d2 = service.descriptor_for_path("Photos/p2.jpg", "remote")
            d3 = service.descriptor_for_path("Photos/p3.jpg", "remote")
            assert d1 is not None and d2 is not None and d3 is not None
            batch_results = service.prefetch_cloud_batch([d1, d2, d3])

        self.assertIn(d1.cache_key, batch_results)
        self.assertIn(d2.cache_key, batch_results)
        self.assertNotIn(d3.cache_key, batch_results)
        self.assertTrue(d1.cache_path.is_file())
        self.assertTrue(d2.cache_path.is_file())
        self.assertFalse(d3.cache_path.exists())
        self.assertFalse(any(self.temp_dir.glob("thumbnail-batch-*")))

    def test_cloud_thumbnail_runs_before_local_max_input_bytes_and_enforces_limit_on_fallback(self) -> None:
        import os

        client, env = self._fake_rclone_client({
            "remotes": {
                "gdrive:": {
                    "entries": [
                        {"path": "huge.jpg", "type": "file", "content": "big", "id": "gd-huge-1"},
                        {"path": "huge_unavail.jpg", "type": "file", "content": "big", "id": "gd-huge-2"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "paths": {
                            "gd-huge-2": {"ok": False, "reason": "unavailable", "detail": "no_thumbnail_link"},
                        },
                    },
                },
            }
        })
        service = ThumbnailService(client, "dropbox:", None, self._thumbnail_config(max_input_bytes=1024))

        with patch.dict(os.environ, env, clear=False):
            with patch.object(service, "_run_magick", side_effect=AssertionError("magick should not run")):
                d_hit = thumbnails_module._descriptor_from_parts(
                    source="remote",
                    rel_path="huge.jpg",
                    local_path=None,
                    size_bytes=80 * 1024 * 1024,
                    modified_time=1710000000.0,
                    thumbnail_size=64,
                    cache_dir=self.thumbnail_cache_dir,
                    rclone_target="gdrive:huge.jpg",
                    backend_id="gdrive",
                    remote_root="gdrive:",
                    remote_id="gd-huge-1",
                    provider_kind="gdrive",
                )
                d_fallback = thumbnails_module._descriptor_from_parts(
                    source="remote",
                    rel_path="huge_unavail.jpg",
                    local_path=None,
                    size_bytes=80 * 1024 * 1024,
                    modified_time=1710000000.0,
                    thumbnail_size=64,
                    cache_dir=self.thumbnail_cache_dir,
                    rclone_target="gdrive:huge_unavail.jpg",
                    backend_id="gdrive",
                    remote_root="gdrive:",
                    remote_id="gd-huge-2",
                    provider_kind="gdrive",
                )
                r_hit = service.ensure_thumbnail(d_hit)
                r_fallback = service.ensure_thumbnail(d_fallback)

        self.assertTrue(r_hit.ok)
        self.assertEqual(r_fallback.status, "oversized")
        self.assertIsNone(r_fallback.path)
        calls = self._read_calls(client)
        self.assertFalse(any(c[0] == "copyto" for c in calls))


class CloudThumbnailHttpContentTypeTests(AppTestCase):
    def test_thumbnail_http_get_and_head_sniff_cloud_jpeg_content_type(self) -> None:
        import json
        import os
        import sys
        from dropbox_browser.rclone import RcloneClient

        fake_rclone_cmd = Path(__file__).resolve().parent / ("fake_rclone.cmd" if sys.platform == "win32" else "fake_rclone.py")
        fixture_path = self.root / "http-cloud-fixture.json"
        state_path = self.root / "http-cloud-state.json"
        fixture_path.write_text(
            json.dumps({
                "remotes": {
                    "dropbox:": {
                        "entries": [
                            {"path": "Camera Uploads/IMG_0001.JPG", "type": "file", "content": "raw-jpg", "id": "id:img1"},
                        ],
                        "backend_thumbnails": {"enabled": True},
                    }
                }
            }),
            encoding="utf-8",
        )
        env = {
            "DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE": str(fixture_path),
            "DROPBOX_BROWSER_FAKE_RCLONE_STATE": str(state_path),
        }
        thumb_cfg = ThumbnailConfig(
            enabled=False,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=None,
            size=64,
            max_input_bytes=64 * 1024 * 1024,
            timeout_seconds=5.0,
        )
        with patch.dict(os.environ, env, clear=False):
            client = RcloneClient(str(fake_rclone_cmd), None, log_commands=False)
            app = self._build_app(client, local_root=None, workers=1, thumbnail_config=thumb_cfg)
            with TestServer(app) as server:
                with urlopen(
                    server.base_url + "/thumbnail?path=Camera%20Uploads%2FIMG_0001.JPG&source=remote&path_schema=2",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, HTTPStatus.OK)
                    self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
                    body = resp.read()
                    self.assertTrue(body.startswith(b"\xff\xd8\xff"))
                st_head, hdrs_head, body_head = server.head(
                    "/thumbnail?path=Camera%20Uploads%2FIMG_0001.JPG&source=remote&path_schema=2",
                    timeout=5,
                )
                self.assertEqual(st_head, HTTPStatus.OK)
                self.assertEqual(hdrs_head["content-type"], "image/jpeg")
                self.assertEqual(body_head, b"")

    def test_thumbnail_http_preview_size_and_mode_pass_bucket_size_and_isolate_cache_key(self) -> None:
        import json
        import os
        import sys
        from dropbox_browser.rclone import RcloneClient

        fake_rclone_cmd = Path(__file__).resolve().parent / ("fake_rclone.cmd" if sys.platform == "win32" else "fake_rclone.py")
        fixture_path = self.root / "http-preview-fixture.json"
        state_path = self.root / "http-preview-state.json"
        call_log_path = self.root / "http-preview-calls.jsonl"
        fixture_path.write_text(
            json.dumps({
                "remotes": {
                    "dropbox:": {
                        "entries": [
                            {"path": "Camera Uploads/IMG_0002.JPG", "type": "file", "content": "raw-jpg", "id": "id:img2"},
                        ],
                        "backend_thumbnails": {"enabled": True},
                    }
                }
            }),
            encoding="utf-8",
        )
        env = {
            "DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE": str(fixture_path),
            "DROPBOX_BROWSER_FAKE_RCLONE_STATE": str(state_path),
            "DROPBOX_BROWSER_FAKE_RCLONE_CALL_LOG": str(call_log_path),
        }
        thumb_cfg = ThumbnailConfig(
            enabled=False,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=None,
            size=64,
            max_input_bytes=64 * 1024 * 1024,
            timeout_seconds=5.0,
        )
        with patch.dict(os.environ, env, clear=False), patch.object(
            thumbnails_module, "THUMBNAIL_CACHE_DIR", thumb_cfg.cache_dir
        ), patch.object(
            thumbnails_module, "TEMP_DIR", self.temp_dir
        ):
            client = RcloneClient(str(fake_rclone_cmd), None, log_commands=False)
            app = self._build_app(client, local_root=None, workers=1, thumbnail_config=thumb_cfg)
            with TestServer(app) as server:
                # 1) Default 64px thumbnail
                with urlopen(
                    server.base_url + "/thumbnail?path=Camera%20Uploads%2FIMG_0002.JPG&source=remote&path_schema=2",
                    timeout=5,
                ) as resp_small:
                    self.assertEqual(resp_small.status, HTTPStatus.OK)
                    resp_small.read()
                # 2) Hover-preview 1024px thumbnail
                with urlopen(
                    server.base_url + "/thumbnail?path=Camera%20Uploads%2FIMG_0002.JPG&source=remote&path_schema=2&size=1024&mode=preview",
                    timeout=5,
                ) as resp_preview:
                    self.assertEqual(resp_preview.status, HTTPStatus.OK)
                    self.assertEqual(resp_preview.headers["Content-Type"], "image/jpeg")
                    body = resp_preview.read()
                    self.assertTrue(body.startswith(b"\xff\xd8\xff"))
                # 3) Arbitrary oversized request clamps to 1024 bucket (cache hit, no extra rclone RPC!)
                with urlopen(
                    server.base_url + "/thumbnail?path=Camera%20Uploads%2FIMG_0002.JPG&source=remote&path_schema=2&size=9999&mode=preview",
                    timeout=5,
                ) as resp_clamped:
                    self.assertEqual(resp_clamped.status, HTTPStatus.OK)
                    resp_clamped.read()

        calls = [json.loads(line)["args"] for line in call_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        thumb_calls = [c for c in calls if c[:2] == ["backend", "thumbnail"]]
        sizes = [arg.split("=", 1)[1] for c in thumb_calls for arg in c if arg.startswith("size=")]
        self.assertEqual(sizes, ["64", "1024"])

    def test_imagemagick_preview_mode_omits_square_extent_padding(self) -> None:
        cfg = ThumbnailConfig(
            enabled=True,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=Path("/usr/bin/magick"),
            size=64,
            max_input_bytes=64 * 1024 * 1024,
            timeout_seconds=5.0,
        )
        service = ThumbnailService(SimulatedRclone(), "dropbox:", None, cfg)
        seen_cmds: list[list[str]] = []

        def _fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with patch("dropbox_browser.thumbnails.subprocess.run", side_effect=_fake_run):
            service._run_magick(Path("/tmp/in.jpg"), Path("/tmp/out.png"), 64, mode="square")
            service._run_magick(Path("/tmp/in.jpg"), Path("/tmp/out.png"), 1024, mode="preview")

        self.assertIn("-extent", seen_cmds[0])
        self.assertNotIn("-extent", seen_cmds[1])
        self.assertIn("1024x1024>", seen_cmds[1])


class CloudThumbnailBatchPrefetchTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.thumbnail_cache_dir = self.root / "ThumbnailCache"
        self.config_patcher = patch.object(thumbnails_module, "THUMBNAIL_CACHE_DIR", self.thumbnail_cache_dir)
        self.config_patcher.start()
        self.addCleanup(self.config_patcher.stop)
        self.temp_patcher = patch.object(thumbnails_module, "TEMP_DIR", self.temp_dir)
        self.temp_patcher.start()
        self.addCleanup(self.temp_patcher.stop)

    def _fake_rclone_env(self, fixture: dict, prefix: str = "batch") -> tuple[object, dict[str, str], Path]:
        import json
        import sys
        from dropbox_browser.rclone import RcloneClient

        fake_rclone_cmd = Path(__file__).resolve().parent / ("fake_rclone.cmd" if sys.platform == "win32" else "fake_rclone.py")
        fixture_path = self.root / f"{prefix}-fixture-{id(fixture)}.json"
        state_path = self.root / f"{prefix}-state-{id(fixture)}.json"
        call_log_path = self.root / f"{prefix}-calls-{id(fixture)}.jsonl"
        fixture_path.write_text(json.dumps(fixture), encoding="utf-8")
        env = {
            "DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE": str(fixture_path),
            "DROPBOX_BROWSER_FAKE_RCLONE_STATE": str(state_path),
            "DROPBOX_BROWSER_FAKE_RCLONE_CALL_LOG": str(call_log_path),
        }
        client = RcloneClient(str(fake_rclone_cmd), None, log_commands=False)
        return client, env, call_log_path

    def _read_calls(self, call_log_path: Path) -> list[list[str]]:
        import json

        if not call_log_path.exists():
            return []
        return [json.loads(line)["args"] for line in call_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _post_json(self, url: str, payload: dict) -> tuple[int, dict]:
        import json
        from urllib.request import Request

        data = json.dumps(payload).encode("utf-8")
        req = Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=10) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            code = int(exc.code)
            exc.close()
            return code, json.loads(body)

    def test_prefetch_batch_singleflight_dedupes_concurrent_ensure_thumbnail(self) -> None:
        import os
        import time

        client, env, call_log = self._fake_rclone_env({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Photos/a.jpg", "type": "file", "content": "img-a", "id": "id:a"},
                        {"path": "Photos/b.jpg", "type": "file", "content": "img-b", "id": "id:b"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "delay_ms": 250,
                    },
                }
            }
        }, prefix="sf-hit")
        cfg = ThumbnailConfig(
            enabled=False,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=None,
            size=64,
            max_input_bytes=64 * 1024 * 1024,
            timeout_seconds=5.0,
        )
        service = ThumbnailService(client, "dropbox:", None, cfg)
        with patch.dict(os.environ, env, clear=False):
            da = service.descriptor_for_path("Photos/a.jpg", "remote")
            db = service.descriptor_for_path("Photos/b.jpg", "remote")
            assert da is not None and db is not None
            batch_holder: dict[str, object] = {}
            get_holder: dict[str, object] = {}

            def run_batch() -> None:
                stats: dict[str, object] = {}
                batch_holder["res"] = service.prefetch_cloud_batch([da, db], stats=stats)
                batch_holder["stats"] = stats

            def run_get() -> None:
                get_holder["res"] = service.ensure_thumbnail(da)

            tb = threading.Thread(target=run_batch)
            tb.start()
            # Wait until batch has claimed the cache key in _inflight.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with service._inflight_guard:
                    if da.cache_key in service._inflight:
                        break
                time.sleep(0.01)
            tg = threading.Thread(target=run_get)
            tg.start()
            tb.join(timeout=5.0)
            tg.join(timeout=5.0)

        get_res = get_holder["res"]
        assert isinstance(get_res, thumbnails_module.ThumbnailResult)
        self.assertTrue(get_res.ok)
        self.assertEqual(get_res.path, da.cache_path)
        calls = self._read_calls(call_log)
        batch_calls = [c for c in calls if c[:2] == ["backend", "thumbnails-batch"]]
        single_calls = [c for c in calls if c[:2] == ["backend", "thumbnail"]]
        self.assertEqual(len(batch_calls), 1)
        self.assertEqual(len(single_calls), 0, "concurrent ensure_thumbnail must wait on active batch, not spawn single RPC")

    def test_prefetch_batch_item_miss_lets_concurrent_waiter_fall_back_cleanly(self) -> None:
        import os
        import time

        client, env, _call_log = self._fake_rclone_env({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Photos/vector.svg", "type": "file", "content": "<svg/>"},
                        {"path": "Photos/ok.jpg", "type": "file", "content": "ok"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "delay_ms": 150,
                        "paths": {
                            "Photos/vector.svg": {"ok": False, "reason": "unsupported", "detail": "unsupported_ext"},
                        },
                    },
                }
            }
        }, prefix="sf-fallback")
        magick_exe = self.root / "ImageMagick" / "magick.exe"
        magick_exe.parent.mkdir(parents=True, exist_ok=True)
        magick_exe.write_bytes(b"")
        cfg = ThumbnailConfig(
            enabled=True,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=magick_exe,
            size=64,
            max_input_bytes=64 * 1024 * 1024,
            timeout_seconds=5.0,
        )
        service = ThumbnailService(client, "dropbox:", None, cfg)

        def fake_magick(input_path, output_path, thumbnail_size):
            output_path.write_bytes(b"\x89PNG\r\n\x1a\nsvg-fallback")
            return subprocess.CompletedProcess(["magick", str(input_path), str(output_path)], 0, b"", b"")

        with patch.dict(os.environ, env, clear=False):
            d_svg = service.descriptor_for_path("Photos/vector.svg", "remote")
            d_ok = service.descriptor_for_path("Photos/ok.jpg", "remote")
            assert d_svg is not None and d_ok is not None
            get_holder: dict[str, object] = {}

            with patch.object(service, "_run_magick", side_effect=fake_magick):
                tb = threading.Thread(target=lambda: service.prefetch_cloud_batch([d_svg, d_ok]))
                tb.start()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    with service._inflight_guard:
                        if d_svg.cache_key in service._inflight:
                            break
                    time.sleep(0.01)
                tg = threading.Thread(target=lambda: get_holder.__setitem__("res", service.ensure_thumbnail(d_svg)))
                tg.start()
                tb.join(timeout=5.0)
                tg.join(timeout=5.0)

        get_res = get_holder["res"]
        assert isinstance(get_res, thumbnails_module.ThumbnailResult)
        self.assertTrue(get_res.ok)
        assert get_res.path is not None
        self.assertEqual(get_res.path.read_bytes(), b"\x89PNG\r\n\x1a\nsvg-fallback")

    def test_prefetch_batch_cancellation_aborts_subprocess_and_cleans_temp_dir(self) -> None:
        import os
        import time

        client, env, _call_log = self._fake_rclone_env({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Photos/slow1.jpg", "type": "file", "content": "a"},
                        {"path": "Photos/slow2.jpg", "type": "file", "content": "b"},
                    ],
                    "backend_thumbnails": {
                        "enabled": True,
                        "delay_ms": 5000,
                    },
                }
            }
        }, prefix="sf-cancel")
        cfg = ThumbnailConfig(
            enabled=False,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=None,
            size=64,
            max_input_bytes=64 * 1024 * 1024,
            timeout_seconds=5.0,
        )
        service = ThumbnailService(client, "dropbox:", None, cfg)
        cancelled = threading.Event()
        stats: dict[str, object] = {}

        with patch.dict(os.environ, env, clear=False):
            d1 = service.descriptor_for_path("Photos/slow1.jpg", "remote")
            d2 = service.descriptor_for_path("Photos/slow2.jpg", "remote")
            assert d1 is not None and d2 is not None
            t = threading.Thread(
                target=lambda: service.prefetch_cloud_batch([d1, d2], is_cancelled=cancelled.is_set, stats=stats)
            )
            t.start()
            time.sleep(0.15)
            cancelled.set()
            t.join(timeout=4.0)

        self.assertFalse(t.is_alive())
        self.assertTrue(stats.get("cancelled"))
        self.assertEqual(stats.get("generated"), 0)
        self.assertFalse(d1.cache_path.exists())
        self.assertFalse(d2.cache_path.exists())
        self.assertFalse(any(self.temp_dir.glob("thumbnail-batch-*")))

    def test_http_thumbnails_prefetch_mixed_formats_cache_hits_and_sqlite_zero_lsjson(self) -> None:
        import os

        entries = [
            {"path": f"Camera Uploads/IMG_{i:02d}.jpg", "type": "file", "content": f"jpg-{i}", "id": f"id:j{i}"}
            for i in range(1, 5)
        ] + [
            {"path": f"Camera Uploads/SHOT_{i:02d}.png", "type": "file", "content": f"png-{i}", "id": f"id:p{i}"}
            for i in range(1, 3)
        ]
        client, env, call_log = self._fake_rclone_env({
            "remotes": {
                "dropbox:": {
                    "entries": entries,
                    "backend_thumbnails": {"enabled": True},
                }
            }
        }, prefix="http-mixed")
        thumb_cfg = ThumbnailConfig(
            enabled=False,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=None,
            size=64,
            max_input_bytes=64 * 1024 * 1024,
            timeout_seconds=5.0,
        )
        with patch.dict(os.environ, env, clear=False):
            app = self._build_app(client, local_root=None, workers=1, thumbnail_config=thumb_cfg)
            # Pre-seed SQLite index so prefetch resolves descriptors with zero rclone lsjson calls.
            adapter = app.backend_registry.get("dropbox")
            assert app.index_db is not None
            seed_entries = [
                {
                    "path": f"IMG_{i:02d}.jpg",
                    "name": f"IMG_{i:02d}.jpg",
                    "is_dir": False,
                    "deleted": False,
                    "size": len(f"jpg-{i}"),
                    "mod_time": "2024-05-01T12:00:00Z",
                    "id": f"id:j{i}",
                }
                for i in range(1, 5)
            ] + [
                {
                    "path": f"SHOT_{i:02d}.png",
                    "name": f"SHOT_{i:02d}.png",
                    "is_dir": False,
                    "deleted": False,
                    "size": len(f"png-{i}"),
                    "mod_time": "2024-05-01T12:00:00Z",
                    "id": f"id:p{i}",
                }
                for i in range(1, 3)
            ]
            app.index_db.apply_changes_batch(
                adapter.backend_id,
                adapter.fingerprint,
                backend_kind="dropbox",
                scope="folder",
                scope_path="Camera Uploads",
                entries=seed_entries,
                cursor="c-1",
                status="ready",
                has_more=False,
            )
            items = [
                {"path": e["path"], "path_schema": "2", "backend": "dropbox"}
                for e in entries
            ]
            with TestServer(app) as server:
                status, body = self._post_json(server.base_url + "/thumbnails/prefetch", {"items": items})
                self.assertEqual(status, HTTPStatus.OK)
                self.assertTrue(body["supported"])
                self.assertEqual(body["cache_hits"], 0)
                self.assertEqual(body["generated"], 6)
                self.assertEqual(len(body["prefetched"]), 6)

                calls_after_first = self._read_calls(call_log)
                lsjson_calls = [c for c in calls_after_first if c[0] == "lsjson"]
                batch_calls = [c for c in calls_after_first if c[:2] == ["backend", "thumbnails-batch"]]
                single_calls = [c for c in calls_after_first if c[:2] == ["backend", "thumbnail"]]
                self.assertEqual(len(lsjson_calls), 0, "indexed folder prefetch must not run rclone lsjson")
                self.assertEqual(len(batch_calls), 2, "4 JPEGs + 2 PNGs must group into 2 batch RPCs")
                self.assertEqual(len(single_calls), 0)

                # Subsequent GET /thumbnail hits disk cache with zero additional rclone calls.
                with urlopen(
                    server.base_url + "/thumbnail?backend=dropbox&path=Camera%20Uploads%2FIMG_01.jpg&path_schema=2",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, HTTPStatus.OK)
                    self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
                    self.assertTrue(resp.read().startswith(b"\xff\xd8\xff"))
                with urlopen(
                    server.base_url + "/thumbnail?backend=dropbox&path=Camera%20Uploads%2FSHOT_01.png&path_schema=2",
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.status, HTTPStatus.OK)
                    self.assertEqual(resp.headers["Content-Type"], "image/png")
                    self.assertTrue(resp.read().startswith(b"\x89PNG\r\n\x1a\n"))

                # Second POST /thumbnails/prefetch reports all 6 as cache_hits with zero new rclone calls.
                status2, body2 = self._post_json(server.base_url + "/thumbnails/prefetch", {"items": items})
                self.assertEqual(status2, HTTPStatus.OK)
                self.assertTrue(body2["supported"])
                self.assertEqual(body2["cache_hits"], 6)
                self.assertEqual(body2["generated"], 0)
                self.assertEqual(len(self._read_calls(call_log)), len(calls_after_first))

    def test_http_thumbnails_prefetch_stock_rclone_validation_and_disconnect_cancel(self) -> None:
        import json
        import os
        import socket
        import time

        client, env, call_log = self._fake_rclone_env({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Photos/p1.jpg", "type": "file", "content": "a"},
                        {"path": "Photos/p2.jpg", "type": "file", "content": "b"},
                    ],
                    "backend_thumbnails": {"mode": "stock"},
                }
            }
        }, prefix="http-stock")
        thumb_cfg = ThumbnailConfig(
            enabled=False,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=None,
            size=64,
            max_input_bytes=64 * 1024 * 1024,
            timeout_seconds=5.0,
        )
        with patch.dict(os.environ, env, clear=False):
            app = self._build_app(client, local_root=None, workers=1, thumbnail_config=thumb_cfg)
            with TestServer(app) as server:
                # Reject > 25 items.
                status_over, _ = self._post_json(
                    server.base_url + "/thumbnails/prefetch",
                    {"items": [{"path": f"Photos/p{i}.jpg", "path_schema": "2"} for i in range(26)]},
                )
                self.assertEqual(status_over, HTTPStatus.BAD_REQUEST)

                # Reject path traversal.
                status_trav, _ = self._post_json(
                    server.base_url + "/thumbnails/prefetch",
                    {"items": [{"path": "../secret.jpg", "path_schema": "2"}]},
                )
                self.assertEqual(status_trav, HTTPStatus.BAD_REQUEST)

                # Stock rclone returns supported=False and caches unsupported state.
                req_items = [
                    {"path": "Photos/p1.jpg", "path_schema": "2", "source": "remote"},
                    {"path": "Photos/p2.jpg", "path_schema": "2", "source": "remote"},
                ]
                status1, body1 = self._post_json(server.base_url + "/thumbnails/prefetch", {"items": req_items})
                self.assertEqual(status1, HTTPStatus.OK)
                self.assertFalse(body1["supported"])
                self.assertEqual(body1["generated"], 0)
                batch_after_1 = [c for c in self._read_calls(call_log) if c[:2] == ["backend", "thumbnails-batch"]]
                self.assertEqual(len(batch_after_1), 1)

                status2, body2 = self._post_json(server.base_url + "/thumbnails/prefetch", {"items": req_items})
                self.assertEqual(status2, HTTPStatus.OK)
                self.assertFalse(body2["supported"])
                batch_after_2 = [c for c in self._read_calls(call_log) if c[:2] == ["backend", "thumbnails-batch"]]
                self.assertEqual(len(batch_after_2), 1, "cached unsupported state must skip second probe")

        # HTTP client disconnect mid-POST cancels in-flight slow thumbnails-batch cleanly.
        slow_client, slow_env, _ = self._fake_rclone_env({
            "remotes": {
                "dropbox:": {
                    "entries": [
                        {"path": "Photos/s1.jpg", "type": "file", "content": "a"},
                        {"path": "Photos/s2.jpg", "type": "file", "content": "b"},
                    ],
                    "backend_thumbnails": {"enabled": True, "delay_ms": 5000},
                }
            }
        }, prefix="http-cancel")
        with patch.dict(os.environ, slow_env, clear=False):
            slow_app = self._build_app(slow_client, local_root=None, workers=1, thumbnail_config=thumb_cfg)
            with TestServer(slow_app) as server:
                host, port = server.server.server_address
                raw_body = json.dumps({
                    "items": [
                        {"path": "Photos/s1.jpg", "path_schema": "2", "source": "remote"},
                        {"path": "Photos/s2.jpg", "path_schema": "2", "source": "remote"},
                    ]
                }).encode("utf-8")
                sock = socket.create_connection((host, port), timeout=5)
                try:
                    req = (
                        f"POST /thumbnails/prefetch HTTP/1.1\r\n"
                        f"Host: {host}:{port}\r\n"
                        f"Content-Type: application/json\r\n"
                        f"Content-Length: {len(raw_body)}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii") + raw_body
                    sock.sendall(req)
                    time.sleep(0.25)
                finally:
                    sock.close()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and any(self.temp_dir.glob("thumbnail-batch-*")):
                    time.sleep(0.05)
                self.assertFalse(any(self.temp_dir.glob("thumbnail-batch-*")))


if __name__ == "__main__":
    unittest.main()
