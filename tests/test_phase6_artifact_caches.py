"""Phase 6 tests: shared strong content identity, backend version aliases, and derived artifact caches."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen

from dropbox_browser.artifact_identity import (
    ArtifactIdentityStore,
    BackendVersionRef,
    hashes_agree_or_disjoint,
    normalize_typed_hashes,
    strong_hash_content_id,
)
from dropbox_browser.backends import build_backend_registry_from_config
from dropbox_browser.config import ThumbnailConfig, VideoToolsConfig
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.photo_map_cache import PhotoMapCache
from dropbox_browser.read_resolver import ReadRequestContext, ResolvedReadSource, resolve_read_source
from dropbox_browser.services import DropboxBrowser
from dropbox_browser.thumbnails import ThumbnailService, build_thumbnail_cache_key
from dropbox_browser.video import (
    _video_backend_scope,
    build_header_cache_key,
    build_probe_cache_key,
    build_subtitle_cache_key,
    build_subtitle_window_manifest_key,
)
from dropbox_browser.video_thumbnails import VideoThumbnailService, build_video_thumbnail_cache_key
from tests.support import IsolatedPathsTestCase, TestServer
from tests.test_phase4_generalized_sync import StatefulMultiRemoteRclone


class ArtifactIdentityStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="phase6_identity_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_typed_hash_normalization_and_unlike_algorithm_isolation(self) -> None:
        same_hex = "a" * 64
        # Unlike algorithms with identical hex NEVER match
        cid_dropbox = strong_hash_content_id({"dropbox": same_hex})
        cid_sha256 = strong_hash_content_id({"sha256": same_hex})
        cid_md5 = strong_hash_content_id({"md5": "b" * 32})
        self.assertEqual(cid_dropbox, f"hash:dropbox:{same_hex}")
        self.assertEqual(cid_sha256, f"hash:sha256:{same_hex}")
        self.assertNotEqual(cid_dropbox, cid_sha256)
        self.assertNotEqual(cid_sha256, cid_md5)

        # Disjoint algorithms are compatible but do not establish equality
        compat, shared = hashes_agree_or_disjoint({"dropbox": same_hex}, {"md5": "b" * 32})
        self.assertTrue(compat)
        self.assertIsNone(shared)

        # Common algorithm with matching digest establishes equality
        compat2, shared2 = hashes_agree_or_disjoint({"sha256": same_hex}, {"SHA-256": same_hex.upper()})
        self.assertTrue(compat2)
        self.assertEqual(shared2, f"hash:sha256:{same_hex}")

        # Common algorithm with differing digest fails closed (conflict)
        compat3, shared3 = hashes_agree_or_disjoint({"sha256": "a" * 64}, {"sha256": "c" * 64})
        self.assertFalse(compat3)
        self.assertIsNone(shared3)

        # Malformed hashes are ignored
        self.assertEqual(normalize_typed_hashes({"sha256": "not-hex!", "": "a" * 64}), ())

    def test_unknown_identity_never_shares_by_size_or_date_alone(self) -> None:
        store = ArtifactIdentityStore(persist_path=self.root / "id.json")
        ref_dbx = BackendVersionRef("dropbox", "fp_dbx", "Photos/img.jpg", "v1")
        ref_gd = BackendVersionRef("gdrive", "fp_gd", "Photos/img.jpg", "v1")

        self.assertIsNone(store.resolve_content_id(ref_dbx))
        self.assertIsNone(store.resolve_content_id(ref_gd))
        self.assertNotEqual(store.artifact_scope(ref_dbx), store.artifact_scope(ref_gd))

    def test_verified_copy_provenance_shares_and_invalidates_on_overwrite(self) -> None:
        store = ArtifactIdentityStore(persist_path=self.root / "id.json")
        src_ref = BackendVersionRef("dropbox", "fp_dbx", "Media/song.mp3", "ver_src_1")
        dst_ref = BackendVersionRef("local", "fp_loc", "Media/song.mp3", "ver_dst_1")
        dst_ref_mutated = BackendVersionRef("local", "fp_loc", "Media/song.mp3", "ver_dst_2")

        cid = store.record_verified_copy(src_ref, dst_ref)
        self.assertIsNotNone(cid)
        assert cid is not None
        self.assertTrue(cid.startswith("prov:"))
        self.assertEqual(store.resolve_content_id(src_ref), cid)
        self.assertEqual(store.resolve_content_id(dst_ref), cid)
        self.assertEqual(store.artifact_scope(src_ref), store.artifact_scope(dst_ref))

        # Version change on local automatically misses
        self.assertIsNone(store.resolve_content_id(dst_ref_mutated))

        # Explicit path invalidation purges destination alias without touching source
        removed = store.invalidate_path("local", "Media/song.mp3")
        self.assertEqual(removed, 1)
        self.assertIsNone(store.resolve_content_id(dst_ref))
        self.assertEqual(store.resolve_content_id(src_ref), cid)

        # Persists cleanly across reload
        reloaded = ArtifactIdentityStore(persist_path=self.root / "id.json")
        self.assertEqual(reloaded.resolve_content_id(src_ref), cid)
        self.assertIsNone(reloaded.resolve_content_id(dst_ref))

    def test_concurrency_and_lru_bounds(self) -> None:
        store = ArtifactIdentityStore(persist_path=None, max_entries=32)
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for step in range(25):
                    ref = BackendVersionRef("dropbox", "fp", f"dir/file_{idx}_{step}.jpg", f"v{step}")
                    store.resolve_content_id(ref, hashes={"sha256": f"{idx:032x}{step:032x}"})
                    if step % 5 == 0:
                        store.invalidate_path("dropbox", f"dir/file_{idx}_{step}.jpg")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertLessEqual(store.entry_count(), 32)


class Phase6MultiCloudArtifactCacheTests(IsolatedPathsTestCase):

    def _build_multicloud_app(self) -> tuple[DropboxBrowser, Path, StatefulMultiRemoteRclone]:
        local_root = self.root / "local"
        local_root.mkdir(parents=True, exist_ok=True)
        (local_root / "Media").mkdir(parents=True, exist_ok=True)
        (local_root / "Media" / "same_size_diff.jpg").write_bytes(b"LOCAL_BYTES_1234")

        shared_sha = "1" * 64
        rclone = StatefulMultiRemoteRclone(
            {
                "dropbox:": {
                    "Media": {"type": "dir"},
                    "Media/shared.jpg": {
                        "type": "file",
                        "content": b"SHARED_IMAGE_BYTES",
                        "hashes": {"sha256": shared_sha},
                    },
                    "Media/same_size_diff.jpg": {
                        "type": "file",
                        "content": b"DBOX__BYTES_1234",
                    },
                    "Media/clip.mp4": {
                        "type": "file",
                        "content": b"SHARED_VIDEO_BYTES",
                        "hashes": {"sha256": "2" * 64},
                    },
                },
                "gdrive:": {
                    "Media": {"type": "dir"},
                    "Media/shared.jpg": {
                        "type": "file",
                        "content": b"SHARED_IMAGE_BYTES",
                        "hashes": {"sha256": shared_sha},
                    },
                    "Media/same_size_diff.jpg": {
                        "type": "file",
                        "content": b"GDRV__BYTES_1234",
                    },
                    "Media/clip.mp4": {
                        "type": "file",
                        "content": b"SHARED_VIDEO_BYTES",
                        "hashes": {"sha256": "2" * 64},
                    },
                },
            }
        )
        # Patch StatefulMultiRemoteRclone.lsjson to forward optional "hashes" -> "Hashes"
        orig_lsjson = rclone.lsjson

        def lsjson_with_hashes(target: str, **kwargs):
            items = orig_lsjson(target, **kwargs)
            prefix, _, sub = target.partition(":")
            rem = rclone.remotes.get(f"{prefix}:", {})
            for item in items:
                rel = f"{sub.strip('/')}/{item['Name']}".lstrip("/") if sub.strip("/") else item["Name"]
                meta = rem.get(rel)
                if isinstance(meta, dict) and meta.get("hashes"):
                    item["Hashes"] = dict(meta["hashes"])
            return items

        rclone.lsjson = lsjson_with_hashes  # type: ignore[method-assign]

        def stat_with_hashes(target: str):
            prefix, _, sub = target.partition(":")
            rel = sub.strip("/")
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            leaf = rel.rsplit("/", 1)[-1]
            parent_target = f"{prefix}:{parent}" if parent else f"{prefix}:"
            for item in lsjson_with_hashes(parent_target):
                if item.get("Name") == leaf:
                    return item
            raise RuntimeError("not found")

        rclone.stat = stat_with_hashes  # type: ignore[attr-defined]

        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {
                        "Type": "local",
                        "Label": "Local",
                        "ShortLabel": "L",
                        "Root": str(local_root),
                        "Capabilities": {"Readable": True, "Writable": True},
                    },
                    "dropbox": {
                        "Type": "rclone",
                        "Label": "Dropbox",
                        "ShortLabel": "D",
                        "Root": "dropbox:",
                        "Capabilities": {"Readable": True, "Writable": True},
                    },
                    "gdrive": {
                        "Type": "rclone",
                        "Label": "GDrive",
                        "ShortLabel": "G",
                        "Root": "gdrive:",
                        "Capabilities": {"Readable": True, "Writable": True},
                    },
                },
            },
            rclone=rclone,
        )
        listing_cache = ListingCacheManager(ttl_seconds=1800.0)
        folder_cache = FolderCacheManager(
            rclone,  # type: ignore[arg-type]
            workers=1,
            ttl_seconds=float(14 * 24 * 60 * 60),
            listing_cache=listing_cache,
            local_root=local_root,
            remote="dropbox:",
            backend_registry=registry,
        )
        identity_store = ArtifactIdentityStore(persist_path=self.root / "artifact_identity.json")
        app = DropboxBrowser(
            remote="dropbox:",
            local_root=local_root,
            rclone=rclone,
            listing_cache=listing_cache,
            folder_cache=folder_cache,
            backend_registry=registry,
            artifact_identity=identity_store,
        )
        self.addCleanup(folder_cache.shutdown)
        return app, local_root, rclone

    def test_thumbnails_video_caches_and_photo_map_share_verified_content_and_isolate_same_size_diffs(self) -> None:
        app, _, _ = self._build_multicloud_app()

        # 1. Verified matching sha256 across Dropbox & GDrive -> SAME content_id
        dbx_shared = resolve_read_source(app, ReadRequestContext(rel_path="Media/shared.jpg", requested_backend_id="dropbox", strict_source=True))
        gd_shared = resolve_read_source(app, ReadRequestContext(rel_path="Media/shared.jpg", requested_backend_id="gdrive", strict_source=True))
        self.assertEqual(dbx_shared.content_id, f"hash:sha256:{'1' * 64}")
        self.assertEqual(gd_shared.content_id, dbx_shared.content_id)

        # Same-size differing bytes without hashes -> NO content_id, strictly isolated!
        dbx_diff = resolve_read_source(app, ReadRequestContext(rel_path="Media/same_size_diff.jpg", requested_backend_id="dropbox", strict_source=True))
        gd_diff = resolve_read_source(app, ReadRequestContext(rel_path="Media/same_size_diff.jpg", requested_backend_id="gdrive", strict_source=True))
        loc_diff = resolve_read_source(app, ReadRequestContext(rel_path="Media/same_size_diff.jpg", requested_backend_id="local", strict_source=True))
        self.assertIsNone(dbx_diff.content_id)
        self.assertIsNone(gd_diff.content_id)
        self.assertIsNone(loc_diff.content_id)

        # Image thumbnail cache keys
        thumb_svc = ThumbnailService(
            app.rclone,
            app.remote,
            app.local_root,
            ThumbnailConfig(
                enabled=True,
                configured_enabled=True,
                cache_dir=self.root / "thumbs",
                magick_exe=None,
                size=64,
                max_input_bytes=64 * 1024 * 1024,
                timeout_seconds=15.0,
            ),
        )
        t_dbx_shared = thumb_svc.descriptor_for_resolved_source(dbx_shared)
        t_gd_shared = thumb_svc.descriptor_for_resolved_source(gd_shared)
        self.assertIsNotNone(t_dbx_shared)
        self.assertIsNotNone(t_gd_shared)
        assert t_dbx_shared is not None and t_gd_shared is not None
        self.assertEqual(t_dbx_shared.cache_key, t_gd_shared.cache_key)

        t_dbx_diff = thumb_svc.descriptor_for_resolved_source(dbx_diff)
        t_gd_diff = thumb_svc.descriptor_for_resolved_source(gd_diff)
        t_loc_diff = thumb_svc.descriptor_for_resolved_source(loc_diff)
        assert t_dbx_diff is not None and t_gd_diff is not None and t_loc_diff is not None
        self.assertEqual(len({t_dbx_diff.cache_key, t_gd_diff.cache_key, t_loc_diff.cache_key}), 3)

        # Video thumbnail + probe + subtitle + header cache keys
        dbx_vid = resolve_read_source(app, ReadRequestContext(rel_path="Media/clip.mp4", requested_backend_id="dropbox", strict_source=True))
        gd_vid = resolve_read_source(app, ReadRequestContext(rel_path="Media/clip.mp4", requested_backend_id="gdrive", strict_source=True))
        self.assertEqual(dbx_vid.content_id, gd_vid.content_id)

        vthumb_svc = VideoThumbnailService(
            app.rclone,
            app.remote,
            app.local_root,
            VideoToolsConfig(ffmpeg_exe=None, ffprobe_exe=None),
            cache_dir=self.root / "vthumbs",
        )
        vt_dbx = vthumb_svc.descriptor_for_resolved_source(dbx_vid)
        vt_gd = vthumb_svc.descriptor_for_resolved_source(gd_vid)
        assert vt_dbx is not None and vt_gd is not None
        self.assertEqual(vt_dbx.cache_key, vt_gd.cache_key)

        scope_dbx = _video_backend_scope(
            backend_id=dbx_vid.resolved_backend_id,
            backend_fingerprint=dbx_vid.backend_fingerprint,
            source_version=dbx_vid.source_version,
            app=app,
            rel_path=dbx_vid.canonical_path,
        )
        scope_gd = _video_backend_scope(
            backend_id=gd_vid.resolved_backend_id,
            backend_fingerprint=gd_vid.backend_fingerprint,
            source_version=gd_vid.source_version,
            app=app,
            rel_path=gd_vid.canonical_path,
        )
        self.assertEqual(scope_dbx, f"cid:{dbx_vid.content_id}")
        self.assertEqual(scope_dbx, scope_gd)
        self.assertEqual(
            build_probe_cache_key("Media/clip.mp4", file_size=dbx_vid.size, backend_scope=scope_dbx),
            build_probe_cache_key("Other/clip.mp4", file_size=gd_vid.size, backend_scope=scope_gd),
        )
        self.assertEqual(
            build_subtitle_cache_key(rel_path="Media/clip.mp4", subtitle_stream_index=0, backend_scope=scope_dbx),
            build_subtitle_cache_key(rel_path="Other/clip.mp4", subtitle_stream_index=0, backend_scope=scope_gd),
        )
        self.assertEqual(
            build_subtitle_window_manifest_key(rel_path="Media/clip.mp4", subtitle_stream_index=0, backend_scope=scope_dbx),
            build_subtitle_window_manifest_key(rel_path="Other/clip.mp4", subtitle_stream_index=0, backend_scope=scope_gd),
        )
        self.assertEqual(
            build_header_cache_key("Media/clip.mp4", dbx_vid.size, backend_scope=scope_dbx),
            build_header_cache_key("Other/clip.mp4", gd_vid.size, backend_scope=scope_gd),
        )

        # Photo Map shared content-addressed metadata (using exact "located" status vocabulary)
        pm_cache = PhotoMapCache()
        assert dbx_shared.content_id is not None
        self.assertTrue(pm_cache.write_by_content_id(dbx_shared.content_id, {
            "status": "located",
            "media_kind": "photo",
            "latitude": 35.6762,
            "longitude": 139.6503,
            "capture_date": "2026:12:11 10:00:00",
            "capture_date_ms": 1796983200000,
        }))
        loaded = pm_cache.read_by_content_id(dbx_shared.content_id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["status"], "located")
        self.assertAlmostEqual(loaded["latitude"], 35.6762)
        self.assertAlmostEqual(loaded["longitude"], 139.6503)

        # Verify RcloneClient.stat supports include_modtime=True and extra_args (real-rclone copy provenance fix)
        from dropbox_browser.rclone import RcloneClient

        captured_args: list[tuple[str, ...]] = []
        client = RcloneClient("rclone", None)

        def _fake_run(*args: str, **kwargs):
            captured_args.append(args)
            class _Proc:
                returncode = 0
                stdout = b'{"Name":"a.png","Size":10,"ModTime":"2026-12-11T10:00:00Z","ID":"id1"}'
                stderr = b""
            return _Proc()

        client.run = _fake_run  # type: ignore[method-assign]
        client.stat("gdrive:a.png", include_modtime=True, include_hash=True, extra_args=("--drive-skip-gdocs",))
        self.assertEqual(len(captured_args), 1)
        self.assertNotIn("--no-modtime", captured_args[0])
        self.assertIn("--hash", captured_args[0])
        self.assertIn("--drive-skip-gdocs", captured_args[0])

        # Verify /file on a remote item with Size == -1 (e.g., native cloud doc) returns 422 instead of 500
        app.rclone.remotes["gdrive:"]["Media/native.docx"] = {
            "type": "file",
            "content": b"",
            "size": -1,
        }
        app.invalidate_backend_cache("gdrive", "Media", recursive=False)
        with TestServer(app) as srv_unsized:
            import urllib.error
            try:
                urlopen(
                    Request(
                        f"{srv_unsized.base_url}/file?backend=gdrive&path=Media/native.docx&path_schema=2",
                        headers={"Range": "bytes=0-10"},
                    ),
                    timeout=5,
                )
                self.fail("Expected 422 on Size=-1 native doc")
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, 422)
        import json as _json
        # Windows-escaped local Photo Map file (e.g. "photo?.jpg" stored locally as "photo\uf03f.jpg")
        # must resolve its canonical path so by_content/ metadata shares with Dropbox/GDrive!
        win_local = app.local_root / "Media" / "photo\uf03f.jpg"
        win_local.write_bytes(b"WIN_ESCAPED_PHOTO_BYTES")
        app.rclone.remotes["dropbox:"]["Media/photo?.jpg"] = {
            "type": "file",
            "content": b"WIN_ESCAPED_PHOTO_BYTES",
        }
        app.invalidate_backend_cache("dropbox", "Media", recursive=False)
        # Prime Dropbox Media listing so local matcher knows canonical name "photo?.jpg"
        win_dbx_src = resolve_read_source(app, ReadRequestContext("Media/photo?.jpg", requested_backend_id="dropbox"))
        win_loc_src = resolve_read_source(
            app,
            ReadRequestContext("Media/photo?.jpg", requested_backend_id="dropbox", pinned_backend_id="local"),
        )
        from dropbox_browser.artifact_identity import ref_from_resolved_source
        app.artifact_identity.record_verified_copy(
            ref_from_resolved_source(win_loc_src),
            ref_from_resolved_source(win_dbx_src),
        )
        with TestServer(app) as srv_win:
            post_win = _json.dumps({
                "path": "Media",
                "backend": "local",
                "path_schema": 2,
                "entries": [{
                    "path": "Media/photo?.jpg",
                    "source_path": "Media/photo?.jpg",
                    "size": len(b"WIN_ESCAPED_PHOTO_BYTES"),
                    "modified_time": win_loc_src.modified_time,
                    "status": "located",
                    "media_kind": "photo",
                    "latitude": 37.7749,
                    "longitude": -122.4194,
                }],
            }).encode("utf-8")
            req_w = Request(
                f"{srv_win.base_url}/photo-map/endpoints/cache",
                data=post_win,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req_w, timeout=5) as resp_w:
                self.assertEqual(resp_w.status, 200)
            with urlopen(
                f"{srv_win.base_url}/photo-map/endpoints/cache?path=Media&backend=dropbox&path_schema=2",
                timeout=5,
            ) as resp_r:
                got_w = _json.loads(resp_r.read().decode("utf-8"))
            win_matches = [e for e in got_w.get("entries", []) if e.get("path") == "Media/photo?.jpg"]
            self.assertEqual(len(win_matches), 1, f"Expected Windows-escaped local photo to share Photo Map cache with Dropbox: {got_w}")
            self.assertAlmostEqual(win_matches[0]["latitude"], 37.7749)

        with TestServer(app) as srv:
            post_body = _json.dumps({
                "path": "Media",
                "path_schema": 2,
                "backend": "dropbox",
                "entries": [{
                    "path": "Media/shared.jpg",
                    "source_path": "Media/shared.jpg",
                    "size": dbx_shared.size,
                    "modified_time": dbx_shared.modified_time,
                    "status": "located",
                    "media_kind": "photo",
                    "latitude": 48.8566,
                    "longitude": 2.3522,
                    "capture_date": "2026:12:11 12:00:00",
                    "capture_date_ms": 1796990400000,
                }],
            }).encode("utf-8")
            req_post = Request(
                f"{srv.base_url}/photo-map/endpoints/cache",
                data=post_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req_post, timeout=10) as resp_p:
                self.assertEqual(resp_p.status, 200)
            with urlopen(f"{srv.base_url}/photo-map/endpoints/cache?path=Media&path_schema=2&backend=gdrive", timeout=10) as resp_g:
                self.assertEqual(resp_g.status, 200)
                gd_pm = _json.loads(resp_g.read().decode("utf-8"))
                matched = [e for e in gd_pm["entries"] if e.get("path") == "Media/shared.jpg"]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["status"], "located")
                self.assertAlmostEqual(matched[0]["latitude"], 48.8566)

    def test_head_file_emits_x_content_identity_only_when_verified(self) -> None:
        app, _, _ = self._build_multicloud_app()
        with TestServer(app) as srv:
            req_verified = Request(
                f"{srv.base_url}/file?path=Media/shared.jpg&backend=dropbox&strict=1&path_schema=2",
                method="HEAD",
            )
            with urlopen(req_verified, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("X-Content-Identity"), f"hash:sha256:{'1' * 64}")

            req_unknown = Request(
                f"{srv.base_url}/file?path=Media/same_size_diff.jpg&backend=dropbox&strict=1&path_schema=2",
                method="HEAD",
            )
            with urlopen(req_unknown, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIsNone(resp.headers.get("X-Content-Identity"))

            # Pinned read must also resolve content_id and emit X-Content-Identity
            resolved_dbx = resolve_read_source(
                app,
                ReadRequestContext(rel_path="Media/shared.jpg", requested_backend_id="dropbox", strict_source=True),
            )
            pinned_res = resolve_read_source(
                app,
                ReadRequestContext(
                    rel_path="Media/shared.jpg",
                    requested_backend_id="dropbox",
                    pinned_backend_id="dropbox",
                    pinned_version=resolved_dbx.source_version,
                    strict_source=True,
                ),
            )
            self.assertEqual(pinned_res.content_id, f"hash:sha256:{'1' * 64}")

            # Non-recursive folder refresh invalidates direct children in artifact_identity
            app.invalidate_backend_cache("dropbox", "Media", recursive=False)
            self.assertEqual(
                app.artifact_identity.resolve_content_id(
                    BackendVersionRef("dropbox", resolved_dbx.backend_fingerprint, "Media/shared.jpg", resolved_dbx.source_version)
                ),
                None,
            )

    def test_generalized_sync_local_to_remote_and_remote_to_local_copy_provenance(self) -> None:
        app, local_root, _ = self._build_multicloud_app()
        # Write a unique local file and copy Local -> GDrive (single-file)
        (local_root / "Media" / "fresh.jpg").write_bytes(b"FRESH_LOCAL_CONTENT_999")
        plan = app.generalized_sync.build_single_file_plan("Media/fresh.jpg", "local", ["gdrive"])
        self.assertEqual(len(plan.operations), 1)
        op = plan.operations[0]
        app.generalized_sync.execute_operation(op.kind, op.to_dict())

        loc_res = resolve_read_source(app, ReadRequestContext(rel_path="Media/fresh.jpg", requested_backend_id="local", strict_source=True))
        gd_res = resolve_read_source(app, ReadRequestContext(rel_path="Media/fresh.jpg", requested_backend_id="gdrive", strict_source=True))
        self.assertIsNotNone(loc_res.content_id)
        self.assertEqual(loc_res.content_id, gd_res.content_id)

        # invalidate_sync_targets on the parent folder must NOT wipe freshly recorded provenance
        app.invalidate_sync_targets([("gdrive", "Media")])
        gd_res_after = resolve_read_source(app, ReadRequestContext(rel_path="Media/fresh.jpg", requested_backend_id="gdrive", strict_source=True))
        self.assertEqual(gd_res_after.content_id, loc_res.content_id)

        # Also verify Dropbox -> Local copy provenance survives invalidate_sync_targets
        plan_d2l = app.generalized_sync.build_single_file_plan("Media/same_size_diff.jpg", "dropbox", ["local"], force_overwrite=True)
        self.assertEqual(len(plan_d2l.operations), 1)
        app.generalized_sync.execute_operation(plan_d2l.operations[0].kind, plan_d2l.operations[0].to_dict())
        app.invalidate_sync_targets([("local", "Media")])
        dbx_res2 = resolve_read_source(app, ReadRequestContext(rel_path="Media/same_size_diff.jpg", requested_backend_id="dropbox", strict_source=True))
        loc_res2 = resolve_read_source(app, ReadRequestContext(rel_path="Media/same_size_diff.jpg", requested_backend_id="local", strict_source=True))
        self.assertIsNotNone(dbx_res2.content_id)
        self.assertEqual(dbx_res2.content_id, loc_res2.content_id)


if __name__ == "__main__":
    unittest.main()
