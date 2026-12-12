"""Phase 5A backend-aware media, search, thumbnail, video, and Photo Map parity tests."""
from __future__ import annotations

from http import HTTPStatus
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dropbox_browser.backends import build_backend_registry_from_config
from dropbox_browser.config import ThumbnailConfig, VideoToolsConfig
from dropbox_browser.errors import BrowserError
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.photo_map_cache import PhotoMapCache
from dropbox_browser.read_resolver import ReadRequestContext
from dropbox_browser.services import DropboxBrowser
from dropbox_browser.thumbnails import ThumbnailService
from dropbox_browser.video import (
    _subtitle_backfill_job_key,
    probe_remote_media,
)
from tests.app_test_support import (
    AppTestCase,
    SimulatedLsjsonResponse,
    SimulatedRclone,
)
from tests.support import TestServer


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except HTTPError as exc:
        body = exc.read()
        hdrs = {k.lower(): v for k, v in exc.headers.items()}
        exc.close()
        return exc.code, hdrs, body


def _file(
    name: str,
    size: int,
    *,
    mod_time: str = "2025-01-01T00:00:00Z",
    item_id: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "Path": name,
        "Name": name,
        "Size": size,
        "IsDir": False,
        "ModTime": mod_time,
    }
    if item_id is not None:
        row["ID"] = item_id
    return row


def _folder(name: str, *, mod_time: str = "2025-01-01T00:00:00Z") -> dict[str, object]:
    return {
        "Path": name,
        "Name": name,
        "Size": -1,
        "IsDir": True,
        "ModTime": mod_time,
    }


class Phase5AMediaSearchParityTests(AppTestCase):
    def _build_multi_app(
        self,
        *,
        local_files: dict[str, bytes] | None = None,
        rclone_responses: dict[str, list[SimulatedLsjsonResponse]] | None = None,
        cat_data: dict[str, bytes] | None = None,
        default_backend: str = "dropbox",
        with_folder_cache: bool = False,
        thumbnail_config: ThumbnailConfig | None = None,
        video_tools_config: VideoToolsConfig | None = None,
    ) -> tuple[DropboxBrowser, SimulatedRclone, Path]:
        local_root = self.create_local_root(local_files or {})
        rclone = SimulatedRclone(rclone_responses or {}, cat_data=cat_data or {})
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": default_backend,
                "Backends": {
                    "local": {
                        "Type": "local",
                        "Label": "Local",
                        "Root": str(local_root),
                        "Readable": True,
                        "Writable": True,
                    },
                    "dropbox": {
                        "Type": "rclone",
                        "Label": "Dropbox",
                        "Root": "dropbox:",
                        "Readable": True,
                        "Writable": True,
                    },
                    "gdrive": {
                        "Type": "rclone",
                        "Label": "Google Drive",
                        "Root": "gdrive:",
                        "Readable": True,
                        "Writable": True,
                    },
                },
            },
            rclone=rclone,
        )
        folder_cache = None
        if with_folder_cache:
            folder_cache = FolderCacheManager(
                rclone=rclone,
                remote="dropbox:" if default_backend != "local" else "",
                local_root=local_root,
                ttl_seconds=float(14 * 24 * 60 * 60),
                workers=1,
                backend_registry=registry,
            )
            self.addCleanup(folder_cache.shutdown)
        app = DropboxBrowser(
            rclone=rclone,
            remote="dropbox:" if default_backend != "local" else "",
            local_root=local_root,
            listing_cache=ListingCacheManager(ttl_seconds=1800.0),
            folder_cache=folder_cache,
            backend_registry=registry,
            thumbnail_config=thumbnail_config,
            video_tools_config=video_tools_config,
            client_render=True,
        )
        return app, rclone, local_root

    def test_pinned_nested_range_reads_use_leaf_only_live_revalidation(self) -> None:
        """C1: pinned range reads on a/b/c.bin re-list only the leaf parent live (not all 3 ancestors)."""
        app, rclone, _ = self._build_multi_app(
            rclone_responses={
                "gdrive:": [SimulatedLsjsonResponse(items=[_folder("a")])],
                "gdrive:a": [SimulatedLsjsonResponse(items=[_folder("b")])],
                "gdrive:a/b": [
                    SimulatedLsjsonResponse(items=[_file("c.bin", 16, item_id="v1")]),
                    SimulatedLsjsonResponse(items=[_file("c.bin", 16, item_id="v1")]),
                    SimulatedLsjsonResponse(items=[_file("c.bin", 16, item_id="v1")]),
                    SimulatedLsjsonResponse(items=[_file("c.bin", 16, item_id="v2")]),
                ],
            },
            cat_data={"gdrive:a/b/c.bin": b"0123456789ABCDEF"},
        )
        with TestServer(app) as server:
            st0, hdrs0, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&path=a/b/c.bin&path_schema=2",
                method="HEAD",
            )
            self.assertEqual(st0, HTTPStatus.OK)
            ver = hdrs0["x-source-version"]
            self.assertEqual(hdrs0["x-resolved-backend"], "gdrive")

            lsjson_before = len([c for c in rclone.calls if c["args"][0] == "lsjson"])
            pinned_url = (
                f"{server.base_url}/file?backend=gdrive&pinned_backend=gdrive"
                f"&pinned_version={ver}&strict=1&path=a/b/c.bin&path_schema=2"
            )
            st1, _, body1 = _http_request(pinned_url, headers={"Range": "bytes=0-3"})
            self.assertEqual(st1, HTTPStatus.PARTIAL_CONTENT)
            self.assertEqual(body1, b"0123")
            lsjson_after_1 = len([c for c in rclone.calls if c["args"][0] == "lsjson"])
            # Only 1 live lsjson (leaf parent gdrive:a/b), NOT 3 (ancestors stay cached)!
            self.assertEqual(lsjson_after_1 - lsjson_before, 1)

            st2, _, body2 = _http_request(pinned_url, headers={"Range": "bytes=4-7"})
            self.assertEqual(st2, HTTPStatus.PARTIAL_CONTENT)
            self.assertEqual(body2, b"4567")
            lsjson_after_2 = len([c for c in rclone.calls if c["args"][0] == "lsjson"])
            self.assertEqual(lsjson_after_2 - lsjson_after_1, 1)

            # Leaf mutation still caught immediately with 409 Conflict!
            st3, _, _ = _http_request(pinned_url, headers={"Range": "bytes=8-11"})
            self.assertEqual(st3, HTTPStatus.CONFLICT)

    def test_backend_local_and_cloud_local_fallback_without_source_conflict(self) -> None:
        """H1: backend=local without source must not 400; backend=dropbox on Local Only falls back."""
        app, rclone, _ = self._build_multi_app(
            local_files={"only-local.mp3": b"LOCAL-MP3-DATA"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[])],
                "gdrive:": [SimulatedLsjsonResponse(items=[])],
            },
        )
        with TestServer(app) as server:
            st_local, hdrs_local, body_local = _http_request(
                f"{server.base_url}/file?backend=local&path=only-local.mp3&path_schema=2"
            )
            self.assertEqual(st_local, HTTPStatus.OK)
            self.assertEqual(body_local, b"LOCAL-MP3-DATA")
            self.assertEqual(hdrs_local["x-resolved-backend"], "local")
            # Zero rclone calls for backend=local!
            self.assertEqual(rclone.calls, [])

            # backend=dropbox on Local Only file falls back unambiguously to local
            st_fb, hdrs_fb, body_fb = _http_request(
                f"{server.base_url}/file?backend=dropbox&path=only-local.mp3&path_schema=2"
            )
            self.assertEqual(st_fb, HTTPStatus.OK)
            self.assertEqual(body_fb, b"LOCAL-MP3-DATA")
            self.assertEqual(hdrs_fb["x-resolved-backend"], "local")
            self.assertEqual(hdrs_fb.get("x-source-fallback"), "1")

    def test_music_video_libraries_and_search_across_local_and_gdrive_with_zero_inactive_cloud_reads(self) -> None:
        """H2/H3/M4: Local and GDrive libraries & search return neutral stream_paths with zero Dropbox reads."""
        app, rclone, _ = self._build_multi_app(
            local_files={
                "Music/local-track.mp3": b"ID3-local",
                "Videos/local-clip.mp4": b"ftyp-local",
            },
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[_folder("Music")])],
                "dropbox:Music": [SimulatedLsjsonResponse(items=[_file("dropbox-only.mp3", 100)])],
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[_folder("Music"), _folder("Videos")]),
                ],
                "gdrive:Music": [
                    SimulatedLsjsonResponse(items=[_file("gdrive-song.mp3", 200)]),
                ],
                "gdrive:Videos": [
                    SimulatedLsjsonResponse(items=[_file("gdrive-movie.mkv", 300)]),
                ],
            },
            with_folder_cache=True,
        )
        assert app.folder_cache is not None
        # Populate folder cache for local and gdrive (NOT dropbox!)
        app.folder_cache.request_for_backend("local", "", time.time())
        app.folder_cache.request_for_backend("local", "Music", time.time())
        app.folder_cache.request_for_backend("local", "Videos", time.time())
        app.folder_cache.request_for_backend("gdrive", "", time.time())
        app.folder_cache.request_for_backend("gdrive", "Music", time.time())
        app.folder_cache.request_for_backend("gdrive", "Videos", time.time())
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if (
                app.folder_cache.get_for_backend("local", "Music")
                and app.folder_cache.get_for_backend("local", "Videos")
                and app.folder_cache.get_for_backend("gdrive", "Music")
                and app.folder_cache.get_for_backend("gdrive", "Videos")
            ):
                break
            time.sleep(0.02)

        with TestServer(app) as server:
            # 1. Local music library
            st_lm, _, body_lm = _http_request(
                f"{server.base_url}/music/endpoints/library?backend=local&path=Music&path_schema=2"
            )
            self.assertEqual(st_lm, HTTPStatus.OK)
            lm = json.loads(body_lm.decode("utf-8"))
            self.assertEqual(lm["root"]["backend_id"], "local")
            self.assertEqual([s["stream_path"] for s in lm["songs"]], ["Music/local-track.mp3"])
            self.assertEqual(lm["songs"][0]["source"], "local")

            # 2. GDrive music library merges GDrive + unambiguous Local fallback (and excludes dropbox!)
            st_gm, _, body_gm = _http_request(
                f"{server.base_url}/music/endpoints/library?backend=gdrive&path=Music&path_schema=2"
            )
            self.assertEqual(st_gm, HTTPStatus.OK)
            gm = json.loads(body_gm.decode("utf-8"))
            self.assertEqual(gm["root"]["backend_id"], "gdrive")
            gm_paths = sorted(s["stream_path"] for s in gm["songs"])
            self.assertEqual(gm_paths, ["Music/gdrive-song.mp3", "Music/local-track.mp3"])

            # 3. GDrive music library with active_only=1 excludes local fallback
            st_gma, _, body_gma = _http_request(
                f"{server.base_url}/music/endpoints/library?backend=gdrive&active_only=1&path=Music&path_schema=2"
            )
            self.assertEqual(st_gma, HTTPStatus.OK)
            gma = json.loads(body_gma.decode("utf-8"))
            self.assertEqual([s["stream_path"] for s in gma["songs"]], ["Music/gdrive-song.mp3"])

            # 4. GDrive video library emits backend=gdrive preview_url (never source=remote alongside backend!)
            st_gv, _, body_gv = _http_request(
                f"{server.base_url}/video/endpoints/library?backend=gdrive&path=Videos&path_schema=2"
            )
            self.assertEqual(st_gv, HTTPStatus.OK)
            gv = json.loads(body_gv.decode("utf-8"))
            by_path = {item["stream_path"]: item for item in gv["items"]}
            self.assertIn("Videos/gdrive-movie.mkv", by_path)
            self.assertIn("backend=gdrive", by_path["Videos/gdrive-movie.mkv"]["preview_url"])
            self.assertNotIn("source=remote", by_path["Videos/gdrive-movie.mkv"]["preview_url"])

            # 5. Search on local & gdrive + session backend mismatch returns 409
            st_ls, _, body_ls = _http_request(
                f"{server.base_url}/browse/endpoints/search?backend=local&path=&query=local-track&path_schema=2"
            )
            self.assertEqual(st_ls, HTTPStatus.OK)
            ls_payload = json.loads(body_ls.decode("utf-8"))
            self.assertEqual([r["path"] for r in ls_payload["results"]], ["Music/local-track.mp3"])
            self.assertIn("backend=local", ls_payload["results"][0]["original_file_href"])

            st_sess, _, body_sess = _http_request(
                f"{server.base_url}/browse/endpoints/search?backend=gdrive&session=1&path=&query=gdrive&path_schema=2"
            )
            self.assertEqual(st_sess, HTTPStatus.OK)
            sid = json.loads(body_sess.decode("utf-8"))["session_id"]
            st_mismatch, _, _ = _http_request(
                f"{server.base_url}/browse/endpoints/search?backend=local&session_id={sid}&path_schema=2"
            )
            self.assertEqual(st_mismatch, HTTPStatus.CONFLICT)

        # ZERO Dropbox rclone calls occurred!
        self.assertEqual([c for c in rclone.calls if c["target"].startswith("dropbox:")], [])

    def test_same_size_local_edit_changes_thumbnail_and_probe_cache_keys_and_redacts_probe_url(self) -> None:
        """H4/M6: same-size local edit produces a new thumbnail & probe key, and probe_url is redacted."""
        app, _rclone, local_root = self._build_multi_app(
            local_files={"clip.mp4": b"0123456789", "photo.png": b"PNGDATA123"},
            video_tools_config=VideoToolsConfig(
                ffmpeg_exe=Path("fake-ffmpeg"),
                ffprobe_exe=Path("fake-ffprobe"),
            ),
        )
        thumb_svc = ThumbnailService(
            app.rclone,
            app.remote,
            local_root,
            ThumbnailConfig(
                enabled=True,
                configured_enabled=True,
                cache_dir=self.root / "thumbs",
                size=128,
                max_input_bytes=10_000_000,
                timeout_seconds=10.0,
                magick_exe=Path("fake-magick"),
            ),
        )

        # First resolution
        res1 = app.resolve_read_source(ReadRequestContext(rel_path="photo.png", requested_backend_id="local"))
        desc1 = thumb_svc.descriptor_for_resolved_source(res1, preserve_legacy_key=False)
        assert desc1 is not None

        # Same-size edit with bumped mtime_ns
        photo_path = local_root / "photo.png"
        photo_path.write_bytes(b"PNGDATA999")
        st_old = photo_path.stat()
        os.utime(photo_path, ns=(st_old.st_atime_ns, st_old.st_mtime_ns + 5_000_000_000))

        res2 = app.resolve_read_source(ReadRequestContext(rel_path="photo.png", requested_backend_id="local"))
        desc2 = thumb_svc.descriptor_for_resolved_source(res2, preserve_legacy_key=False)
        assert desc2 is not None
        self.assertNotEqual(res1.source_version, res2.source_version)
        self.assertNotEqual(desc1.cache_key, desc2.cache_key)

        # Probe local video: direct file: input, redacted probe_url, new cache key after same-size edit
        ffprobe_calls: list[str] = []

        def _fake_ffprobe(_exe, input_url, **_kw):
            ffprobe_calls.append(input_url)
            return {
                "format": {"duration": "12.5"},
                "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264"}],
            }

        with patch("dropbox_browser.video._run_ffprobe_json", side_effect=_fake_ffprobe):
            vres1 = app.resolve_read_source(ReadRequestContext(rel_path="clip.mp4", requested_backend_id="local"))
            p1 = probe_remote_media(
                app,
                rel_path=vres1.canonical_path,
                base_url="http://127.0.0.1:9999",
                file_size=vres1.size,
                backend_id="local",
                pinned_backend_id="local",
                pinned_version=vres1.source_version,
                backend_fingerprint=vres1.backend_fingerprint,
                local_path=vres1.physical_path,  # type: ignore[arg-type]
            )
            self.assertEqual(p1["source"], "local")
            self.assertEqual(p1["resolved_backend_id"], "local")
            self.assertEqual(p1["source_version"], vres1.source_version)
            self.assertEqual(p1["probe_url"], "")
            self.assertTrue(ffprobe_calls[-1].startswith("file:"))

            # Same-size local video edit -> cache miss -> second ffprobe call!
            clip_path = local_root / "clip.mp4"
            clip_path.write_bytes(b"9876543210")
            st_clip = clip_path.stat()
            os.utime(clip_path, ns=(st_clip.st_atime_ns, st_clip.st_mtime_ns + 5_000_000_000))

            vres2 = app.resolve_read_source(ReadRequestContext(rel_path="clip.mp4", requested_backend_id="local"))
            self.assertNotEqual(vres1.source_version, vres2.source_version)
            probe_remote_media(
                app,
                rel_path=vres2.canonical_path,
                base_url="http://127.0.0.1:9999",
                file_size=vres2.size,
                backend_id="local",
                pinned_backend_id="local",
                pinned_version=vres2.source_version,
                backend_fingerprint=vres2.backend_fingerprint,
                local_path=vres2.physical_path,  # type: ignore[arg-type]
            )
            self.assertEqual(len(ffprobe_calls), 2)

    def test_subtitle_backfill_keys_isolate_backends_for_same_path(self) -> None:
        """H4: two backends with the same path produce distinct subtitle backfill job keys."""
        key_dropbox = _subtitle_backfill_job_key(
            rel_path="Videos/ep1.mkv",
            subtitle_stream_index=2,
            file_size=1024,
            playback_sync_token=1,
            backend_scope="dropbox:fp1:v1",
        )
        key_gdrive = _subtitle_backfill_job_key(
            rel_path="Videos/ep1.mkv",
            subtitle_stream_index=2,
            file_size=1024,
            playback_sync_token=1,
            backend_scope="gdrive:fp2:v1",
        )
        self.assertNotEqual(key_dropbox, key_gdrive)

    def test_local_fallback_succeeds_for_windows_renamed_file_when_cloud_offline(self) -> None:
        """H5: when cloud backend is offline (502), local fallback resolves Windows-renamed file cleanly."""
        # Windows-renamed local folder 'Album_ Live' corresponds to logical 'Album: Live'
        app, rclone, _ = self._build_multi_app(
            local_files={"Album_ Live/clip.mp4": b"LOCAL-FALLBACK-VIDEO"},
            rclone_responses={
                "gdrive:": [SimulatedLsjsonResponse(exception=BrowserError(HTTPStatus.BAD_GATEWAY, "502 remote offline"))],
            },
        )
        resolved = app.resolve_read_source(
            ReadRequestContext(rel_path="Album: Live/clip.mp4", requested_backend_id="gdrive")
        )
        self.assertTrue(resolved.is_local)
        self.assertTrue(resolved.fallback_used)
        self.assertEqual(resolved.primary_status, "error")
        self.assertEqual(resolved.resolved_backend_id, "local")
        self.assertEqual(resolved.size, len(b"LOCAL-FALLBACK-VIDEO"))

    def test_head_thumbnail_on_gdrive_returns_200_when_cached(self) -> None:
        """M1: HEAD /thumbnail?backend=gdrive returns 200 without hitting Dropbox."""
        app, rclone, _ = self._build_multi_app(
            rclone_responses={
                "gdrive:": [SimulatedLsjsonResponse(items=[_file("pic.png", 10, item_id="g1")])],
            },
            thumbnail_config=ThumbnailConfig(
                enabled=True,
                configured_enabled=True,
                cache_dir=self.root / "thumbs-gd",
                size=128,
                max_input_bytes=10_000_000,
                timeout_seconds=10.0,
                magick_exe=Path("fake-magick"),
            ),
        )
        assert app.thumbnail_service is not None
        res = app.resolve_read_source(ReadRequestContext(rel_path="pic.png", requested_backend_id="gdrive"))
        desc = app.thumbnail_service.descriptor_for_resolved_source(res, preserve_legacy_key=False)
        assert desc is not None
        desc.cache_path.parent.mkdir(parents=True, exist_ok=True)
        desc.cache_path.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")

        with TestServer(app) as server:
            st, hdrs, body = _http_request(
                f"{server.base_url}/thumbnail?backend=gdrive&path=pic.png&path_schema=2",
                method="HEAD",
            )
            self.assertEqual(st, HTTPStatus.OK)
            self.assertEqual(hdrs.get("content-type"), "image/png")
            self.assertEqual(body, b"")

    def test_photo_map_cache_isolated_across_backends_and_default_backend_change(self) -> None:
        """M2: changing DefaultBackend from dropbox to gdrive never leaks Dropbox Photo Map entries."""
        pm_dir = self.root / "photo-map-cache"
        with patch("dropbox_browser.photo_map_cache.CACHE_DIR", pm_dir):
            app_db, _, _ = self._build_multi_app(default_backend="dropbox")
            record = {
                "path": "trip.jpg",
                "source_path": "trip.jpg",
                "size": 1234,
                "modified_time": 1700000000.0,
                "status": "located",
                "media_kind": "photo",
                "latitude": 37.7749,
                "longitude": -122.4194,
                "capture_date": "2024-05-01T12:00:00Z",
                "capture_date_ms": 1714564800000.0,
                "listing_date_ms": 1700000000000.0,
                "reason": None,
            }
            with TestServer(app_db) as server:
                st_w, _, _ = _http_request(
                    f"{server.base_url}/photo-map/endpoints/cache",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                    data=json.dumps({"backend": "dropbox", "path": "", "path_schema": 2, "entries": [record]}).encode("utf-8"),
                )
                self.assertEqual(st_w, HTTPStatus.OK)

                # GDrive and Local caches are completely empty (no Dropbox leakage!)
                st_g, _, body_g = _http_request(
                    f"{server.base_url}/photo-map/endpoints/cache?backend=gdrive&path=&path_schema=2"
                )
                self.assertEqual(st_g, HTTPStatus.OK)
                self.assertEqual(json.loads(body_g.decode("utf-8"))["entries"], [])

                st_l, _, body_l = _http_request(
                    f"{server.base_url}/photo-map/endpoints/cache?backend=local&path=&path_schema=2"
                )
                self.assertEqual(st_l, HTTPStatus.OK)
                self.assertEqual(json.loads(body_l.decode("utf-8"))["entries"], [])

            # Now switch DefaultBackend to gdrive -> default cache read MUST NOT inherit Dropbox entries!
            app_gd, _, _ = self._build_multi_app(default_backend="gdrive")
            with TestServer(app_gd) as server2:
                st_gd_def, _, body_gd_def = _http_request(
                    f"{server2.base_url}/photo-map/endpoints/cache?path=&path_schema=2"
                )
                self.assertEqual(st_gd_def, HTTPStatus.OK)
                self.assertEqual(json.loads(body_gd_def.decode("utf-8"))["entries"], [])

    def test_video_session_post_gdrive_uses_pinned_loopback_and_zero_per_range_lsjson(self) -> None:
        """N1 + C1: POST /video/endpoints/session with backend=gdrive succeeds and tagged range reads incur 0 lsjson."""
        from types import SimpleNamespace
        from urllib.parse import parse_qs, urlparse
        from dropbox_browser.video import HLS_INIT_SEGMENT_NAME, HLS_PLAYLIST_NAME, video_session_manager

        app, rclone, _ = self._build_multi_app(
            rclone_responses={
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[_file("movie.mp4", 16, mod_time="2024-03-01T00:00:00Z", item_id="gd-1")]),
                    SimulatedLsjsonResponse(items=[_file("movie.mp4", 16, mod_time="2024-03-01T00:00:00Z", item_id="gd-1")]),
                ],
                "dropbox:": [],
            },
            cat_data={"gdrive:movie.mp4": b"0123456789ABCDEF"},
        )
        fake_ffmpeg = self.root / "fake_ffmpeg.exe"
        fake_ffmpeg.write_bytes(b"")
        app.video_tools_config = SimpleNamespace(
            ffmpeg_exe=fake_ffmpeg,
            ffprobe_exe=None,
            max_concurrent_sessions=4,
            ffmpeg_read_rate=0.0,
            ffmpeg_initial_burst_seconds=0.0,
            ffmpeg_catchup_read_rate=0.0,
            ffmpeg_threads=0,
            ffmpeg_filter_threads=0,
            ffmpeg_process_priority="below_normal",
        )
        captured_commands: list[list[str]] = []

        class _FakeProc:
            pid = 51515
            stderr = None
            def poll(self): return None
            def terminate(self): return None
            def kill(self): return None
            def wait(self, timeout=None): return 0

        def _fake_popen(command, *args, **kwargs):
            captured_commands.append(list(command))
            cwd = Path(kwargs["cwd"])
            (cwd / HLS_INIT_SEGMENT_NAME).write_bytes(b"INITMP4")
            for idx in range(3):
                (cwd / f"seg{idx}.m4s").write_bytes(f"SEG{idx}".encode("ascii"))
            (cwd / HLS_PLAYLIST_NAME).write_text(
                f'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-MAP:URI="{HLS_INIT_SEGMENT_NAME}"\n'
                "#EXTINF:2.0,\nseg0.m4s\n#EXTINF:2.0,\nseg1.m4s\n#EXTINF:2.0,\nseg2.m4s\n",
                encoding="utf-8",
            )
            return _FakeProc()

        with TestServer(app) as server:
            st0, h0, _ = _http_request(f"{server.base_url}/file?backend=gdrive&path=movie.mp4&path_schema=2", method="HEAD")
            self.assertEqual(st0, HTTPStatus.OK)
            v1 = h0["x-source-version"]

            with patch("dropbox_browser.video.subprocess.Popen", side_effect=_fake_popen):
                st_s, _, body_s = _http_request(
                    f"{server.base_url}/video/endpoints/session",
                    method="POST",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    data=f"path=movie.mp4&path_schema=2&backend=gdrive&pinned_backend=gdrive&pinned_version={v1}".encode("utf-8"),
                )
            self.assertEqual(st_s, HTTPStatus.OK, body_s)
            sess_payload = json.loads(body_s.decode("utf-8"))
            self.assertEqual(sess_payload.get("backend"), "gdrive")
            self.assertEqual(sess_payload.get("pinned_backend"), "gdrive")
            self.assertEqual(sess_payload.get("pinned_version"), v1)

            self.assertEqual(len(captured_commands), 1)
            cmd = captured_commands[0]
            ffmpeg_input_url = cmd[cmd.index("-i") + 1]
            fq = parse_qs(urlparse(ffmpeg_input_url).query)
            self.assertEqual(fq.get("backend"), ["gdrive"])
            self.assertEqual(fq.get("pinned_backend"), ["gdrive"])
            self.assertEqual(fq.get("pinned_version"), [v1])

            # Tagged FFmpeg range reads must incur ZERO extra lsjson calls and ZERO dropbox calls!
            lsjson_before = len([c for c in rclone.calls if c["args"][0] == "lsjson"])
            for byte_range, expected in [("bytes=0-3", b"0123"), ("bytes=4-7", b"4567"), ("bytes=8-11", b"89AB")]:
                st_r, _, body_r = _http_request(ffmpeg_input_url, headers={"Range": byte_range})
                self.assertEqual(st_r, HTTPStatus.PARTIAL_CONTENT)
                self.assertEqual(body_r, expected)
            self.assertEqual(len([c for c in rclone.calls if c["args"][0] == "lsjson"]), lsjson_before)
            self.assertFalse(any("dropbox:" in " ".join(c["args"]) for c in rclone.calls))
            video_session_manager(app).shutdown()

    def test_video_session_post_local_uses_direct_file_protocol_and_zero_rclone_calls(self) -> None:
        """N1 + H5: POST /video/endpoints/session with backend=local uses file:<path> + -protocol_whitelist file and 0 rclone calls."""
        from types import SimpleNamespace
        from dropbox_browser.video import HLS_INIT_SEGMENT_NAME, HLS_PLAYLIST_NAME, video_session_manager

        app, rclone, local_root = self._build_multi_app(
            local_files={"clip.mp4": b"LOCAL-VIDEO-BYTES"},
        )
        fake_ffmpeg = self.root / "fake_ffmpeg_local.exe"
        fake_ffmpeg.write_bytes(b"")
        app.video_tools_config = SimpleNamespace(
            ffmpeg_exe=fake_ffmpeg,
            ffprobe_exe=None,
            max_concurrent_sessions=4,
            ffmpeg_read_rate=0.0,
            ffmpeg_initial_burst_seconds=0.0,
            ffmpeg_catchup_read_rate=0.0,
            ffmpeg_threads=0,
            ffmpeg_filter_threads=0,
            ffmpeg_process_priority="below_normal",
        )
        captured_commands: list[list[str]] = []

        class _FakeProc:
            pid = 52525
            stderr = None
            def poll(self): return None
            def terminate(self): return None
            def kill(self): return None
            def wait(self, timeout=None): return 0

        def _fake_popen(command, *args, **kwargs):
            captured_commands.append(list(command))
            cwd = Path(kwargs["cwd"])
            (cwd / HLS_INIT_SEGMENT_NAME).write_bytes(b"INITMP4")
            for idx in range(3):
                (cwd / f"seg{idx}.m4s").write_bytes(f"SEG{idx}".encode("ascii"))
            (cwd / HLS_PLAYLIST_NAME).write_text(
                f'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-MAP:URI="{HLS_INIT_SEGMENT_NAME}"\n'
                "#EXTINF:2.0,\nseg0.m4s\n#EXTINF:2.0,\nseg1.m4s\n#EXTINF:2.0,\nseg2.m4s\n",
                encoding="utf-8",
            )
            return _FakeProc()

        with TestServer(app) as server:
            with patch("dropbox_browser.video.subprocess.Popen", side_effect=_fake_popen):
                st_s, _, body_s = _http_request(
                    f"{server.base_url}/video/endpoints/session",
                    method="POST",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    data=b"path=clip.mp4&path_schema=2&backend=local",
                )
            self.assertEqual(st_s, HTTPStatus.OK, body_s)
            sess_payload = json.loads(body_s.decode("utf-8"))
            self.assertEqual(sess_payload.get("resolved_backend_id"), "local")
            self.assertEqual(len(captured_commands), 1)
            cmd = captured_commands[0]
            self.assertIn("-protocol_whitelist", cmd)
            self.assertEqual(cmd[cmd.index("-protocol_whitelist") + 1], "file")
            self.assertEqual(cmd[cmd.index("-i") + 1], f"file:{local_root / 'clip.mp4'}")
            self.assertEqual(rclone.calls, [])
            video_session_manager(app).shutdown()

    def test_unpinned_cloud_video_probe_cache_invalidates_on_same_size_version_change(self) -> None:
        """H4: unpinned cloud probe includes source_version in cache key so same-size edits trigger a fresh probe."""
        from types import SimpleNamespace

        app, rclone, _ = self._build_multi_app(
            rclone_responses={
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[_file("same_size.mp4", 1024, mod_time="2024-04-01T00:00:00Z", item_id="gd-v1")]),
                    SimulatedLsjsonResponse(items=[_file("same_size.mp4", 1024, mod_time="2024-04-02T00:00:00Z", item_id="gd-v2")]),
                ],
                "dropbox:": [],
            },
            cat_data={"gdrive:same_size.mp4": b"\x00" * 1024},
        )
        fake_ffprobe = self.root / "fake_ffprobe.exe"
        fake_ffprobe.write_bytes(b"")
        app.video_tools_config = SimpleNamespace(
            ffmpeg_exe=None,
            ffprobe_exe=fake_ffprobe,
            max_concurrent_sessions=4,
            ffmpeg_read_rate=0.0,
            ffmpeg_initial_burst_seconds=0.0,
            ffmpeg_catchup_read_rate=0.0,
            ffmpeg_threads=0,
            ffmpeg_filter_threads=0,
            ffmpeg_process_priority="below_normal",
        )
        probe_calls: list[str] = []

        def _fake_ffprobe(_exe, input_url, **_kwargs):
            probe_calls.append(str(input_url))
            return {
                "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": f"{10 + len(probe_calls)}.0", "size": "1024"},
                "streams": [
                    {"index": 0, "codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720},
                ],
            }

        vtmp = self.root / "video-cache-h4"
        with TestServer(app) as server:
            with patch("dropbox_browser.video._active_temp_dir", return_value=vtmp), patch(
                "dropbox_browser.video._run_ffprobe_json", side_effect=_fake_ffprobe
            ):
                st1, _, body1 = _http_request(f"{server.base_url}/video/endpoints/probe?backend=gdrive&path=same_size.mp4&path_schema=2")
                self.assertEqual(st1, HTTPStatus.OK, body1)
                p1 = json.loads(body1.decode("utf-8"))
                self.assertEqual(len(probe_calls), 1, p1)
                self.assertEqual(p1["duration_seconds"], 11.0)

                # Invalidate listing cache so the second request sees the same-size v2 edit on gdrive
                gd_adapter = app.backend_registry.get("gdrive")
                app.listing_cache.invalidate(gd_adapter.target(""), namespace=gd_adapter.cache_namespace)

                st2, _, body2 = _http_request(f"{server.base_url}/video/endpoints/probe?backend=gdrive&path=same_size.mp4&path_schema=2")
                self.assertEqual(st2, HTTPStatus.OK, body2)
                p2 = json.loads(body2.decode("utf-8"))
                self.assertEqual(len(probe_calls), 2)
                self.assertEqual(p2["duration_seconds"], 12.0)
                self.assertNotEqual(p1.get("source_version"), p2.get("source_version"))

    def test_pinned_409_refreshes_listing_cache_for_music_head_and_video_session_recovery(self) -> None:
        """R1: pinned 409 live leaf check publishes fresh listing so subsequent HEAD/probe sees new version without waiting for TTL."""
        from types import SimpleNamespace
        from dropbox_browser.video import HLS_INIT_SEGMENT_NAME, HLS_PLAYLIST_NAME, video_session_manager

        app, rclone, _ = self._build_multi_app(
            rclone_responses={
                "gdrive:": [
                    # 1st lsjson: warms listing cache with v1 (same size 16)
                    SimulatedLsjsonResponse(items=[
                        _file("track.mp3", 16, mod_time="2024-05-01T00:00:00Z", item_id="t-v1"),
                        _file("movie.mp4", 16, mod_time="2024-05-01T00:00:00Z", item_id="m-v1"),
                    ]),
                    # 2nd lsjson: pinned GET for track.mp3 bypasses cache, sees t-v2 & m-v2, publishes to listing cache!
                    SimulatedLsjsonResponse(items=[
                        _file("track.mp3", 16, mod_time="2024-05-02T00:00:00Z", item_id="t-v2"),
                        _file("movie.mp4", 16, mod_time="2024-05-02T00:00:00Z", item_id="m-v2"),
                    ]),
                    # 3rd lsjson: pinned GET for track.mp3 with t-v2 revalidates live -> t-v2 -> 206
                    SimulatedLsjsonResponse(items=[
                        _file("track.mp3", 16, mod_time="2024-05-02T00:00:00Z", item_id="t-v2"),
                        _file("movie.mp4", 16, mod_time="2024-05-02T00:00:00Z", item_id="m-v2"),
                    ]),
                    # 4th lsjson: video session POST with stale m-v1 bypasses cache, sees m-v3, publishes to listing cache -> 409
                    SimulatedLsjsonResponse(items=[
                        _file("track.mp3", 16, mod_time="2024-05-02T00:00:00Z", item_id="t-v2"),
                        _file("movie.mp4", 16, mod_time="2024-05-03T00:00:00Z", item_id="m-v3"),
                    ]),
                    # 5th lsjson: video session POST with fresh m-v3 revalidates live -> m-v3 -> 200
                    SimulatedLsjsonResponse(items=[
                        _file("track.mp3", 16, mod_time="2024-05-02T00:00:00Z", item_id="t-v2"),
                        _file("movie.mp4", 16, mod_time="2024-05-03T00:00:00Z", item_id="m-v3"),
                    ]),
                ],
                "dropbox:": [],
            },
            cat_data={
                "gdrive:track.mp3": b"0123456789ABCDEF",
                "gdrive:movie.mp4": b"FEDCBA9876543210",
            },
        )
        fake_ffmpeg = self.root / "fake_ffmpeg_r1.exe"
        fake_ffprobe = self.root / "fake_ffprobe_r1.exe"
        fake_ffmpeg.write_bytes(b"")
        fake_ffprobe.write_bytes(b"")
        app.video_tools_config = SimpleNamespace(
            ffmpeg_exe=fake_ffmpeg,
            ffprobe_exe=fake_ffprobe,
            max_concurrent_sessions=4,
            ffmpeg_read_rate=0.0,
            ffmpeg_initial_burst_seconds=0.0,
            ffmpeg_catchup_read_rate=0.0,
            ffmpeg_threads=0,
            ffmpeg_filter_threads=0,
            ffmpeg_process_priority="below_normal",
        )

        class _FakeProc:
            pid = 61616
            stderr = None
            def poll(self): return None
            def terminate(self): return None
            def kill(self): return None
            def wait(self, timeout=None): return 0

        def _fake_popen(command, *args, **kwargs):
            cwd = Path(kwargs["cwd"])
            (cwd / HLS_INIT_SEGMENT_NAME).write_bytes(b"INITMP4")
            for idx in range(3):
                (cwd / f"seg{idx}.m4s").write_bytes(f"SEG{idx}".encode("ascii"))
            (cwd / HLS_PLAYLIST_NAME).write_text(
                f'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-MAP:URI="{HLS_INIT_SEGMENT_NAME}"\n'
                "#EXTINF:2.0,\nseg0.m4s\n#EXTINF:2.0,\nseg1.m4s\n#EXTINF:2.0,\nseg2.m4s\n",
                encoding="utf-8",
            )
            return _FakeProc()

        def _fake_ffprobe(_exe, _input_url, **_kwargs):
            return {
                "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "20.0", "size": "16"},
                "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264", "width": 640, "height": 360}],
            }

        vtmp = self.root / "video-cache-r1"
        with TestServer(app) as server:
            # --- Music H6 recovery ---
            # 1. Unpinned HEAD warms listing cache with t-v1
            st_h1, hdrs_h1, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&path=track.mp3&path_schema=2",
                method="HEAD",
            )
            self.assertEqual(st_h1, HTTPStatus.OK)
            v1 = hdrs_h1["x-source-version"]

            # 2. Pinned GET sees live t-v2 -> 409 Conflict, and publishes t-v2 to listing cache
            st_409, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=gdrive&pinned_version={v1}&strict=1&path=track.mp3&path_schema=2",
                headers={"Range": "bytes=0-3"},
            )
            self.assertEqual(st_409, HTTPStatus.CONFLICT)

            # 3. Re-resolve HEAD immediately returns fresh t-v2 (NOT stale v1!) without waiting for 1800s TTL
            st_h2, hdrs_h2, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&path=track.mp3&path_schema=2",
                method="HEAD",
            )
            self.assertEqual(st_h2, HTTPStatus.OK)
            v2 = hdrs_h2["x-source-version"]
            self.assertNotEqual(v2, v1)

            # 4. Retried pinned GET with v2 succeeds (206)
            st_206, _, body_206 = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=gdrive&pinned_version={v2}&strict=1&path=track.mp3&path_schema=2",
                headers={"Range": "bytes=0-3"},
            )
            self.assertEqual(st_206, HTTPStatus.PARTIAL_CONTENT)
            self.assertEqual(body_206, b"0123")

            # --- Video probe -> session recovery ---
            with patch("dropbox_browser.video._active_temp_dir", return_value=vtmp), patch(
                "dropbox_browser.video._run_ffprobe_json", side_effect=_fake_ffprobe
            ), patch("dropbox_browser.video.subprocess.Popen", side_effect=_fake_popen):
                # Probe reads m-v2 from warm listing cache
                st_p1, _, body_p1 = _http_request(
                    f"{server.base_url}/video/endpoints/probe?backend=gdrive&path=movie.mp4&path_schema=2"
                )
                self.assertEqual(st_p1, HTTPStatus.OK)
                mv2 = json.loads(body_p1.decode("utf-8"))["source_version"]

                # Session POST with stale mv2 sees live m-v3 -> 409, publishing m-v3 to listing cache
                st_s409, _, _ = _http_request(
                    f"{server.base_url}/video/endpoints/session",
                    method="POST",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    data=f"path=movie.mp4&path_schema=2&backend=gdrive&pinned_backend=gdrive&pinned_version={mv2}".encode("utf-8"),
                )
                self.assertEqual(st_s409, HTTPStatus.CONFLICT)

                # Re-probe immediately returns fresh m-v3 (NOT stale mv2!)
                st_p2, _, body_p2 = _http_request(
                    f"{server.base_url}/video/endpoints/probe?backend=gdrive&path=movie.mp4&path_schema=2"
                )
                self.assertEqual(st_p2, HTTPStatus.OK)
                mv3 = json.loads(body_p2.decode("utf-8"))["source_version"]
                self.assertNotEqual(mv3, mv2)

                # Session POST with fresh mv3 succeeds (200)
                st_s200, _, body_s200 = _http_request(
                    f"{server.base_url}/video/endpoints/session",
                    method="POST",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    data=f"path=movie.mp4&path_schema=2&backend=gdrive&pinned_backend=gdrive&pinned_version={mv3}".encode("utf-8"),
                )
                self.assertEqual(st_s200, HTTPStatus.OK, body_s200)
                video_session_manager(app).shutdown()


if __name__ == "__main__":
    unittest.main()
