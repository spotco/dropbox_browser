from __future__ import annotations

import json
from http import HTTPStatus
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from dropbox_browser.errors import BrowserError
from dropbox_browser.photo_map_cache import (
    MAX_BATCH_ENTRIES,
    PhotoMapCache,
    photo_map_cache_key,
)

try:
    from tests.app_test_support import AppTestCase
    from tests.support import SimulatedRclone, TestServer
except ImportError:
    from app_test_support import AppTestCase
    from support import SimulatedRclone, TestServer


def cache_record(
    path: str = "Camera Uploads/IMG_0001.JPG",
    *,
    size: int = 100,
    modified_time: float | None = 1_700_000_000.0,
    status: str = "located",
    latitude: float | None = 40.5,
    longitude: float | None = -74.0,
) -> dict:
    return {
        "path": path,
        "source_path": path,
        "size": size,
        "modified_time": modified_time,
        "status": status,
        "media_kind": "photo",
        "latitude": latitude,
        "longitude": longitude,
        "capture_date": "2024:01:01 12:00:00" if status == "located" else None,
        "capture_date_ms": 1_704_110_400_000.0 if status == "located" else None,
        "listing_date_ms": 1_700_000_000_000.0,
        "reason": None,
    }


def post_json(server: TestServer, path: str, payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    request = Request(
        server.base_url + path,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
    )
    with urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


class PhotoMapCacheTests(AppTestCase):
    def test_cache_key_includes_normalized_path_and_listing_identity(self) -> None:
        first = photo_map_cache_key("Camera Uploads/IMG.JPG", 100, 1_700_000_000.0)
        changed_size = photo_map_cache_key("Camera Uploads/IMG.JPG", 101, 1_700_000_000.0)
        changed_time = photo_map_cache_key("Camera Uploads/IMG.JPG", 100, 1_700_000_001.0)
        encoded_percent = photo_map_cache_key("Camera Uploads/100%25.JPG", 100, 1_700_000_000.0)

        self.assertNotEqual(first, changed_size)
        self.assertNotEqual(first, changed_time)
        self.assertNotEqual(first, encoded_percent)
        with self.assertRaises(BrowserError):
            photo_map_cache_key("Camera%20Uploads/IMG.JPG", 100, 1_700_000_000.0)

    def test_batch_write_replaces_stale_identity_for_same_path(self) -> None:
        cache = PhotoMapCache()
        cache.write_batch("Camera Uploads", [cache_record()])
        self.assertEqual(cache.read("Camera Uploads")[0]["size"], 100)

        replacement = cache_record(size=200, modified_time=1_700_000_001.0)
        cache.write_batch("Camera Uploads", [replacement])
        entries = cache.read("Camera Uploads")

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["size"], 200)
        self.assertEqual(entries[0]["modified_time"], 1_700_000_001.0)

    def test_cache_rejects_invalid_coordinates_and_traversal(self) -> None:
        cache = PhotoMapCache()
        invalid = cache_record(latitude=91.0)
        with self.assertRaises(Exception):
            cache.write_batch("Camera Uploads", [invalid])
        with self.assertRaises(Exception):
            cache.write_batch("Camera Uploads", [cache_record(path="../outside.jpg")])

    def test_cache_endpoints_read_and_batch_write_json_records(self) -> None:
        app = self._build_app(SimulatedRclone(), local_root=None, workers=1)
        record = cache_record()

        with TestServer(app) as server:
            written = post_json(server, "/photo-map/endpoints/cache", {
                "path": "Camera Uploads",
                "entries": [record],
            })
            payload = server.get_json("/photo-map/endpoints/cache?path=" + quote("Camera Uploads"))

        self.assertEqual(written, {"status": "ok", "path": "Camera Uploads", "written": 1})
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["path"], "Camera Uploads")
        self.assertEqual(payload["entries"][0]["path"], record["path"])
        self.assertEqual(payload["entries"][0]["latitude"], 40.5)

        # Shared content-addressed cache must enforce bounded LRU eviction.
        import time as _time
        from unittest.mock import patch as _patch
        from dropbox_browser import photo_map_cache as pm_mod

        cache = PhotoMapCache()
        with _patch.object(pm_mod, "MAX_CONTENT_CACHE_ENTRIES", 3):
            for idx in range(1, 5):
                cache.write_by_content_id(f"cid-{idx}", {"status": "located", "latitude": float(idx), "longitude": 1.0})
                _time.sleep(0.02)
            # Touch cid-2 so it becomes most recently used before writing cid-5.
            self.assertIsNotNone(cache.read_by_content_id("cid-2"))
            _time.sleep(0.02)
            cache.write_by_content_id("cid-5", {"status": "located", "latitude": 5.0, "longitude": 1.0})
            remaining = list((pm_mod.CACHE_DIR / "by_content").rglob("*.json"))
            self.assertLessEqual(len(remaining), 3)
            self.assertIsNotNone(cache.read_by_content_id("cid-2"))
            self.assertIsNotNone(cache.read_by_content_id("cid-5"))
            self.assertIsNone(cache.read_by_content_id("cid-1"))

    def test_cache_preserves_video_parser_version_for_non_destructive_migration(self) -> None:
        cache = PhotoMapCache()
        record = cache_record(path="Camera Uploads/video.mov")
        record["media_kind"] = "video"
        record["quicktime_parser_version"] = "quicktime-iso6709-v3"

        cache.write_batch("Camera Uploads", [record])
        stored = cache.read("Camera Uploads")

        self.assertEqual(stored[0]["quicktime_parser_version"], "quicktime-iso6709-v3")

    def test_cache_endpoint_rejects_traversal_and_oversized_batches(self) -> None:
        app = self._build_app(SimulatedRclone(), local_root=None, workers=1)
        with TestServer(app) as server:
            with self.assertRaises(HTTPError) as traversal:
                server.get_text("/photo-map/endpoints/cache?path=" + quote("../outside"))
            with self.assertRaises(HTTPError) as oversized:
                post_json(server, "/photo-map/endpoints/cache", {
                    "path": "Camera Uploads",
                    "entries": [cache_record() for _ in range(MAX_BATCH_ENTRIES + 1)],
                })

        self.assertEqual(traversal.exception.code, HTTPStatus.BAD_REQUEST)
        self.assertEqual(oversized.exception.code, HTTPStatus.BAD_REQUEST)

    def test_remote_content_id_resolution_respects_target_paths_and_uses_index_db_when_listing_cache_cold(self) -> None:
        from unittest.mock import patch as _patch
        from dropbox_browser.backends import build_backend_registry_from_config
        from dropbox_browser.index_db import IndexDB
        from dropbox_browser.listingcache import ListingCacheManager
        from dropbox_browser.services import DropboxBrowser

        rclone = SimulatedRclone({})
        config = {
            "DefaultBackend": "dropbox",
            "Backends": {
                "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:"},
            },
        }
        registry = build_backend_registry_from_config(config, rclone=rclone)
        db = IndexDB()
        listing_cache = ListingCacheManager(ttl_seconds=1800.0)
        app = DropboxBrowser(rclone, "dropbox:", None, backend_registry=registry, index_db=db, listing_cache=listing_cache)
        self.addCleanup(app.shutdown)

        # 1. Warm listing_cache with 20 files; POSTing 1 entry must resolve ONLY that 1 file.
        warm_items = [
            {
                "Name": f"img_{i:02d}.jpg",
                "Path": f"img_{i:02d}.jpg",
                "IsDir": False,
                "Size": 100 + i,
                "ModTime": "2024-01-01T12:00:00Z",
                "ID": f"id-{i:02d}",
                "Hashes": {"md5": f"{i:032x}"},
            }
            for i in range(20)
        ]
        app.listing_cache.set(
            registry.get("gdrive").target("Camera Uploads"),
            warm_items,
            namespace=registry.get("gdrive").cache_namespace,
        )
        orig_resolve = app.artifact_identity.resolve_content_id
        resolved_paths: list[str] = []

        def _tracking_resolve(ref, *args, **kwargs):
            resolved_paths.append(ref.rel_path)
            return orig_resolve(ref, *args, **kwargs)

        with TestServer(app) as server, _patch.object(
            app.artifact_identity, "resolve_content_id", side_effect=_tracking_resolve
        ):
            post_json(server, "/photo-map/endpoints/cache", {
                "backend": "gdrive",
                "path": "Camera Uploads",
                "path_schema": 2,
                "entries": [cache_record("Camera Uploads/img_03.jpg", size=103, modified_time=1_704_110_400.0)],
            })
        self.assertEqual(resolved_paths, ["Camera Uploads/img_03.jpg"])

        # 2. Clear listing_cache & folder_cache (cold sqlite_window scenario).
        #    Populate IndexDB with a matching-MD5 file on gdrive; POST must still populate by_content/,
        #    and GET on a second gdrive folder with the same MD5 must reuse it!
        app.listing_cache.invalidate(registry.get("gdrive").target("Camera Uploads"), namespace=registry.get("gdrive").cache_namespace)
        db.apply_changes_batch(
            "gdrive",
            registry.get("gdrive").fingerprint,
            backend_kind="drive",
            scope="root",
            root_id="gd-root",
            entries=[
                {"op": "upsert", "id": "d-cam", "parent_id": "gd-root", "path": "Camera Uploads", "name": "Camera Uploads", "is_dir": True, "size": 0},
                {"op": "upsert", "id": "f-src", "parent_id": "d-cam", "path": "Camera Uploads/cold_a.jpg", "name": "cold_a.jpg", "is_dir": False, "size": 555, "mod_time": "2024-01-01T12:00:00Z", "hashes": {"md5": "a" * 32}},
                {"op": "upsert", "id": "d-dup", "parent_id": "gd-root", "path": "Copies", "name": "Copies", "is_dir": True, "size": 0},
                {"op": "upsert", "id": "f-dst", "parent_id": "d-dup", "path": "Copies/cold_b.jpg", "name": "cold_b.jpg", "is_dir": False, "size": 555, "mod_time": "2024-01-02T12:00:00Z", "hashes": {"md5": "a" * 32}},
            ],
            cursor="c-1",
            status="ready",
        )
        with TestServer(app) as server:
            post_json(server, "/photo-map/endpoints/cache", {
                "backend": "gdrive",
                "path": "Camera Uploads",
                "path_schema": 2,
                "entries": [cache_record("Camera Uploads/cold_a.jpg", size=555, modified_time=1_704_110_400.0, latitude=37.77, longitude=-122.42)],
            })
            shared_payload = server.get_json("/photo-map/endpoints/cache?backend=gdrive&path=" + quote("Copies") + "&path_schema=2")

        self.assertEqual(len(shared_payload["entries"]), 1, shared_payload)
        self.assertEqual(shared_payload["entries"][0]["path"], "Copies/cold_b.jpg")
        self.assertEqual(shared_payload["entries"][0]["latitude"], 37.77)

    def test_content_cache_skips_redundant_prune_rglob_when_under_limit(self) -> None:
        from unittest.mock import patch as _patch
        from dropbox_browser import photo_map_cache as pm_mod

        cache = PhotoMapCache()
        with _patch.object(pm_mod, "MAX_CONTENT_CACHE_ENTRIES", 50):
            # First write may initialize count; subsequent writes strictly under limit must NOT rglob.
            cache.write_by_content_id("cid-fast-1", {"status": "located", "latitude": 1.0, "longitude": 1.0})
            with _patch.object(type(pm_mod.CACHE_DIR), "rglob", side_effect=AssertionError("unexpected rglob scan")):
                cache.write_by_content_id("cid-fast-2", {"status": "located", "latitude": 2.0, "longitude": 2.0})
                cache.write_by_content_id("cid-fast-3", {"status": "located", "latitude": 3.0, "longitude": 3.0})
                # Overwriting an existing cid and calling prune_content_cache() after prune=False must also skip rglob.
                cache.write_by_content_id("cid-fast-2", {"status": "located", "latitude": 2.5, "longitude": 2.5}, prune=False)
                cache.prune_content_cache()
            # Explicit force=True must scan disk to resync against external writes.
            rglob_calls = 0
            orig_rglob = type(pm_mod.CACHE_DIR).rglob

            def _counting_rglob(self_path, pattern):
                nonlocal rglob_calls
                rglob_calls += 1
                return orig_rglob(self_path, pattern)

            with _patch.object(type(pm_mod.CACHE_DIR), "rglob", _counting_rglob):
                cache.prune_content_cache(force=True)
            self.assertEqual(rglob_calls, 1)

    def test_photo_map_content_id_resolution_debounces_identity_flush(self) -> None:
        from unittest.mock import patch as _patch
        from dropbox_browser.artifact_identity import ArtifactIdentityStore
        from dropbox_browser.backends import build_backend_registry_from_config
        from dropbox_browser.index_db import IndexDB
        from dropbox_browser.listingcache import ListingCacheManager
        from dropbox_browser.services import DropboxBrowser

        rclone = SimulatedRclone({})
        config = {
            "DefaultBackend": "dropbox",
            "Backends": {
                "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:"},
            },
        }
        registry = build_backend_registry_from_config(config, rclone=rclone)
        identity_store = ArtifactIdentityStore(
            persist_path=self.root / "Cache" / "artifact_identity_v1.json",
            flush_delay_seconds=60.0,
        )
        self.addCleanup(identity_store.close)
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            None,
            backend_registry=registry,
            index_db=IndexDB(),
            listing_cache=ListingCacheManager(ttl_seconds=1800.0),
            artifact_identity=identity_store,
        )
        self.addCleanup(app.shutdown)
        warm_items = [
            {
                "Name": f"flush_{i}.jpg",
                "Path": f"flush_{i}.jpg",
                "IsDir": False,
                "Size": 200 + i,
                "ModTime": "2024-01-01T12:00:00Z",
                "ID": f"fid-{i}",
                "Hashes": {"md5": f"{i + 1:032x}"},
            }
            for i in range(3)
        ]
        app.listing_cache.set(
            registry.get("gdrive").target("Camera Uploads"),
            warm_items,
            namespace=registry.get("gdrive").cache_namespace,
        )

        sync_flush_calls = 0
        orig_flush = identity_store.flush

        def _count_flush() -> None:
            nonlocal sync_flush_calls
            sync_flush_calls += 1
            return orig_flush()

        with TestServer(app) as server, _patch.object(identity_store, "flush", side_effect=_count_flush):
            for i in range(3):
                post_json(server, "/photo-map/endpoints/cache", {
                    "backend": "gdrive",
                    "path": "Camera Uploads",
                    "path_schema": 2,
                    "entries": [cache_record(f"Camera Uploads/flush_{i}.jpg", size=200 + i, modified_time=1_704_110_400.0)],
                })
            self.assertEqual(sync_flush_calls, 0, f"expected debounced flush, got {sync_flush_calls} synchronous flushes")
            self.assertTrue(identity_store._dirty)
            self.assertGreaterEqual(identity_store.entry_count(), 3)

        identity_store.flush()
        self.assertTrue((self.root / "Cache" / "artifact_identity_v1.json").is_file())

    def test_artifact_identity_load_disk_enforces_max_entries(self) -> None:
        from dropbox_browser.artifact_identity import ARTIFACT_IDENTITY_SCHEMA_VERSION, ArtifactIdentityStore

        persist_path = self.root / "Cache" / "oversized_identity.json"
        persist_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": ARTIFACT_IDENTITY_SCHEMA_VERSION,
            "aliases": {
                f"gdrive\x00fp\x00Camera Uploads/p_{i}.jpg\x00v{i}": {
                    "content_id": f"hash:md5:{i:032x}",
                    "backend_id": "gdrive",
                    "rel_path": f"Camera Uploads/p_{i}.jpg",
                    "hashes": {"md5": f"{i:032x}"},
                }
                for i in range(40)
            },
            "hash_to_content_id": {
                f"hash:md5:{i:032x}": f"hash:md5:{i:032x}"
                for i in range(90)
            },
        }
        persist_path.write_text(json.dumps(payload), encoding="utf-8")
        store = ArtifactIdentityStore(persist_path=persist_path, max_entries=16)
        self.addCleanup(store.close)
        self.assertLessEqual(len(store._aliases), 16)
        self.assertLessEqual(len(store._hash_to_content_id), 32)

    def test_photo_map_cache_write_cleans_up_temp_file_on_error(self) -> None:
        from unittest.mock import patch as _patch
        from dropbox_browser import photo_map_cache as pm_mod

        cache = PhotoMapCache()
        with _patch.object(pm_mod, "replace_file_atomic", side_effect=OSError("simulated replace failure")):
            with self.assertRaises(OSError):
                cache.write_batch("Camera Uploads", [cache_record("Camera Uploads/tmp_fail.jpg")])
        leftovers = list(pm_mod.CACHE_DIR.rglob("photo-map-*.json"))
        self.assertEqual(leftovers, [])

    def test_get_photo_map_cache_respects_empty_listing_cache_and_fails_closed_on_drive_duplicates(self) -> None:
        from dropbox_browser.backends import build_backend_registry_from_config
        from dropbox_browser.index_db import IndexDB
        from dropbox_browser.listingcache import ListingCacheManager
        from dropbox_browser.services import DropboxBrowser

        rclone = SimulatedRclone({})
        config = {
            "DefaultBackend": "dropbox",
            "Backends": {
                "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:"},
            },
        }
        registry = build_backend_registry_from_config(config, rclone=rclone)
        db = IndexDB()
        listing_cache = ListingCacheManager(ttl_seconds=1800.0)
        cache = PhotoMapCache()
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            None,
            backend_registry=registry,
            index_db=db,
            listing_cache=listing_cache,
            photo_map_cache=cache,
        )
        self.addCleanup(app.shutdown)

        fp = registry.get("gdrive").fingerprint
        db.apply_changes_batch(
            "gdrive",
            fp,
            backend_kind="drive",
            scope="root",
            root_id="gd-root",
            entries=[
                {"op": "upsert", "id": "d-empty", "parent_id": "gd-root", "path": "EmptyNow", "name": "EmptyNow", "is_dir": True, "size": 0},
                {"op": "upsert", "id": "f-stale", "parent_id": "d-empty", "path": "EmptyNow/deleted.jpg", "name": "deleted.jpg", "is_dir": False, "size": 100, "mod_time": "2024-01-01T12:00:00Z", "hashes": {"md5": "b" * 32}},
                {"op": "upsert", "id": "d-dup", "parent_id": "gd-root", "path": "DupDir", "name": "DupDir", "is_dir": True, "size": 0},
                {"op": "upsert", "id": "f-dup-1", "parent_id": "d-dup", "path": "DupDir/same.jpg", "name": "same.jpg", "is_dir": False, "size": 100, "mod_time": "2024-01-01T12:00:00Z", "hashes": {"md5": "c" * 32}},
                {"op": "upsert", "id": "f-dup-2", "parent_id": "d-dup", "path": "DupDir/same.jpg", "name": "same.jpg", "is_dir": False, "size": 100, "mod_time": "2024-01-02T12:00:00Z", "hashes": {"md5": "d" * 32}},
                {"op": "upsert", "id": "f-unique", "parent_id": "d-dup", "path": "DupDir/unique.jpg", "name": "unique.jpg", "is_dir": False, "size": 100, "mod_time": "2024-01-01T12:00:00Z", "hashes": {"md5": "e" * 32}},
            ],
            cursor="c-dup",
            status="ready",
        )
        cache.write_by_content_id("hash:md5:" + ("b" * 32), {"status": "located", "latitude": 1.0, "longitude": 1.0})
        cache.write_by_content_id("hash:md5:" + ("c" * 32), {"status": "located", "latitude": 2.0, "longitude": 2.0})
        cache.write_by_content_id("hash:md5:" + ("d" * 32), {"status": "located", "latitude": 3.0, "longitude": 3.0})
        cache.write_by_content_id("hash:md5:" + ("e" * 32), {"status": "located", "latitude": 4.0, "longitude": 4.0})

        # Authoritative empty listing_cache must NOT fall through to stale IndexDB rows.
        listing_cache.set(registry.get("gdrive").target("EmptyNow"), [], namespace=registry.get("gdrive").cache_namespace)

        with TestServer(app) as server:
            empty_payload = server.get_json("/photo-map/endpoints/cache?backend=gdrive&path=" + quote("EmptyNow") + "&path_schema=2")
            dup_payload = server.get_json("/photo-map/endpoints/cache?backend=gdrive&path=" + quote("DupDir") + "&path_schema=2")

        self.assertEqual(empty_payload["entries"], [])
        self.assertEqual([e["path"] for e in dup_payload["entries"]], ["DupDir/unique.jpg"])
