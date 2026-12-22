"""Focused regression tests reproducing Camera Uploads initial-load and thumbnail bottlenecks."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from dropbox_browser.artifact_identity import ArtifactIdentityStore, BackendVersionRef
from dropbox_browser.backends import build_backend_registry_from_config
from dropbox_browser.config import ThumbnailConfig
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.index_db import IndexDB
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.services import DropboxBrowser
from dropbox_browser.thumbnails import ThumbnailService
from dropbox_browser.windowed_browse import build_window_view_key
from tests.support import IsolatedPathsTestCase, SimulatedLsjsonResponse, SimulatedRclone, TestServer


def _make_multicloud_entry(idx: int) -> dict[str, object]:
    name = f"2026-12-21 20.{idx // 60:02d}.{idx % 60:02d}.jpg"
    size = 300_000 + idx
    mtime = 1797900000.0 + idx
    digest = f"{idx:064x}"
    return {
        "name": name,
        "remote_name": name,
        "local_name": None,
        "local_path": None,
        "is_dir": False,
        "remote": True,
        "local": False,
        "ambiguous": False,
        "type_conflict": False,
        "remote_size": size,
        "local_size": None,
        "remote_mtime": mtime,
        "local_mtime": None,
        "cached_size": None,
        "cached_mtime": None,
        "display_size": size,
        "display_mtime": mtime,
        "status_label": "Has Diffs",
        "replicas": {
            "local": {
                "backend_id": "local",
                "label": "Local",
                "short_label": "L",
                "state": "missing",
                "is_dir": None,
                "exact_name": None,
                "size": None,
                "mtime": None,
                "provider_id": None,
                "hashes": {},
                "equality_group": None,
                "complete": True,
                "partial": False,
                "error": None,
                "reason": None,
                "cached_at": None,
                "file_count": None,
                "recursive_size": None,
            },
            "dropbox": {
                "backend_id": "dropbox",
                "label": "Dropbox",
                "short_label": "D",
                "state": "present",
                "is_dir": False,
                "exact_name": name,
                "size": size,
                "mtime": mtime,
                "provider_id": f"id:photo-{idx}",
                "hashes": {"dropbox": digest},
                "equality_group": "A",
                "complete": True,
                "partial": False,
                "error": None,
                "reason": None,
                "cached_at": 1797918479.0,
                "file_count": None,
                "recursive_size": None,
            },
            "gdrive": {
                "backend_id": "gdrive",
                "label": "GDrive",
                "short_label": "G",
                "state": "missing",
                "is_dir": None,
                "exact_name": None,
                "size": None,
                "mtime": None,
                "provider_id": None,
                "hashes": {},
                "equality_group": None,
                "complete": True,
                "partial": False,
                "error": None,
                "reason": None,
                "cached_at": 1797918479.4,
                "file_count": None,
                "recursive_size": None,
            },
        },
        "comparison": {
            "policy": "name_type_size",
            "content_identity": False,
            "summary_state": "diff",
            "complete": True,
            "pending_backends": [],
            "equality_groups": {"A": ["dropbox"]},
            "present_backends": ["dropbox"],
            "missing_backends": ["local", "gdrive"],
        },
        "metadata_source": "dropbox",
        "readable_in_active_view": True,
        "read_source": "dropbox",
        "active_backend_id": "dropbox",
    }


class _BatchThumbnailRclone(SimulatedRclone):
    def __init__(self, responses, *, payload_bytes: bytes = b"\xff\xd8\xff\xe0FAKEJPEG") -> None:
        super().__init__(responses)
        self._payload_bytes = payload_bytes
        self.batch_calls: list[list[str]] = []

    def supports_backend_command(self, remote: str, command: str) -> bool | None:
        if command in {"thumbnail", "thumbnails-batch"}:
            return True
        return None

    def backend_thumbnails_batch(
        self,
        remote: str,
        rel_paths,
        *,
        out_dir,
        size=64,
        format="jpeg",
        mode=None,
        cancel_token=None,
        timeout_seconds=None,
        extra_args=(),
    ):
        from dropbox_browser.rclone import BackendThumbnailBatchItem, BackendThumbnailBatchResult

        targets = [str(p) for p in rel_paths]
        self.batch_calls.append(targets)
        out_root = Path(out_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        items = []
        for idx, rel in enumerate(targets):
            out_file = out_root / f"thumb_{idx}.jpg"
            out_file.write_bytes(self._payload_bytes)
            items.append(
                BackendThumbnailBatchItem(
                    target=rel,
                    ok=True,
                    out_path=str(out_file),
                    content_type="image/jpeg",
                    bytes_written=len(self._payload_bytes),
                    version="v1",
                )
            )
        return BackendThumbnailBatchResult(ok=True, backend="dropbox", count=len(items), items=tuple(items))


class CameraUploadsPerfRegressionTests(IsolatedPathsTestCase):
    def _make_prefetch_server(self, file_count: int = 20):
        items = [
            {
                "Name": f"IMG_{i:04d}.jpg",
                "Path": f"IMG_{i:04d}.jpg",
                "IsDir": False,
                "Size": 500_000 + i,
                "ModTime": f"2026-12-21T10:00:{i:02d}Z",
                "ID": f"id:dbx-{i}",
                "Hashes": {"dropbox": f"{i + 1:064x}"},
            }
            for i in range(file_count)
        ]
        rclone = _BatchThumbnailRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[{"Name": "Camera Uploads", "Path": "Camera Uploads", "IsDir": True}])],
            "dropbox:Camera Uploads": [SimulatedLsjsonResponse(items=items)],
        })
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "dropbox": {
                        "Type": "rclone",
                        "Root": "dropbox:",
                        "Label": "Dropbox",
                        "ShortLabel": "D",
                        "Capabilities": {"Readable": True, "Writable": False},
                    }
                },
            },
            rclone=rclone,
        )
        identity_path = self.root / "Cache" / "artifact_identity_v1.json"
        identity_store = ArtifactIdentityStore(persist_path=identity_path)
        thumb_cache_dir = self.root / "ThumbnailCache"
        thumb_patcher = patch("dropbox_browser.thumbnails.THUMBNAIL_CACHE_DIR", thumb_cache_dir)
        thumb_patcher.start()
        self.addCleanup(thumb_patcher.stop)
        thumb_cfg = ThumbnailConfig(
            configured_enabled=True,
            enabled=True,
            magick_exe=None,
            cache_dir=thumb_cache_dir,
            size=64,
            max_input_bytes=20 * 1024 * 1024,
            timeout_seconds=15.0,
        )
        thumb_service = ThumbnailService(rclone, "dropbox:", None, thumb_cfg)
        listing_cache = ListingCacheManager(1800.0)
        index_db = IndexDB(self.root / "Cache" / "index_v1.sqlite3")
        self.addCleanup(index_db.close)
        folder_cache = FolderCacheManager(
            rclone,
            2,
            3600.0,
            listing_cache=listing_cache,
            local_root=None,
            remote="dropbox:",
            backend_registry=registry,
            index_db=index_db,
        )
        self.addCleanup(folder_cache.shutdown)
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            None,
            listing_cache=listing_cache,
            folder_cache=folder_cache,
            thumbnail_config=thumb_cfg,
            backend_registry=registry,
            artifact_identity=identity_store,
            index_db=index_db,
        )
        server = TestServer(app)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return server, app, rclone, identity_store

    def test_thumbnails_prefetch_does_not_flush_artifact_identity_store_per_item(self) -> None:
        server, app, _rclone, identity_store = self._make_prefetch_server(file_count=20)
        # Pre-seed existing aliases so each flush would serialize real state.
        for i in range(50):
            identity_store.resolve_content_id(
                BackendVersionRef("dropbox", "fp", f"Old/file_{i}.jpg", f"v{i}"),
                hashes={"dropbox": f"{i + 1000:064x}"},
                persist=False,
            )
        identity_store.flush()

        payload = {
            "items": [
                {"path": f"Camera Uploads/IMG_{i:04d}.jpg", "backend": "dropbox", "path_schema": "2"}
                for i in range(20)
            ]
        }
        with patch("dropbox_browser.artifact_identity.write_json_atomic", wraps=__import__("dropbox_browser.artifact_identity", fromlist=["write_json_atomic"]).write_json_atomic) as write_spy:
            req = Request(
                f"{server.base_url}/thumbnails/prefetch",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=15) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(body["generated"], 20)
            # Must NOT synchronously rewrite artifact_identity_v1.json 20 times in a loop!
            self.assertLessEqual(
                write_spy.call_count,
                1,
                f"Expected <=1 coalesced identity disk flush for 20-item prefetch, got {write_spy.call_count}",
            )

    def test_thumbnails_prefetch_include_data_returns_inline_base64_thumbnails(self) -> None:
        server, _app, _rclone, _identity_store = self._make_prefetch_server(file_count=6)
        payload = {
            "include_data": True,
            "items": [
                {"path": f"Camera Uploads/IMG_{i:04d}.jpg", "backend": "dropbox", "path_schema": "2"}
                for i in range(6)
            ],
        }
        req = Request(
            f"{server.base_url}/thumbnails/prefetch",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(body["generated"], 6)
        thumbs = body.get("thumbnails")
        self.assertIsInstance(thumbs, dict, "Expected inline 'thumbnails' map when include_data=True")
        assert isinstance(thumbs, dict)
        self.assertEqual(len(thumbs), 6)
        sample = thumbs["Camera Uploads/IMG_0000.jpg"]
        self.assertEqual(sample["content_type"], "image/jpeg")
        self.assertEqual(base64.b64decode(sample["data"]), b"\xff\xd8\xff\xe0FAKEJPEG")

    def test_materialize_window_view_stores_compact_row_json_and_hydrates_losslessly(self) -> None:
        db = IndexDB(self.root / "Cache" / "compact_window.sqlite3")
        self.addCleanup(db.close)
        entries = [_make_multicloud_entry(i) for i in range(100)]
        vk = build_window_view_key("Camera Uploads", "dropbox", False)
        db.materialize_window_view(
            vk,
            rel_path="Camera Uploads",
            active_backend_id="dropbox",
            active_only=False,
            source_sig="sig-compact",
            entries=entries,
        )
        conn = db._reader_conn()
        avg_len = conn.execute(
            "SELECT AVG(length(row_json)) FROM browse_window_rows WHERE view_key = ?",
            (vk,),
        ).fetchone()[0]
        self.assertLess(
            avg_len,
            750.0,
            f"Expected compact browse_window_rows.row_json (<750 bytes avg), got {avg_len:.1f} bytes",
        )
        qres = db.query_window(vk, offset=0, limit=10, sort_key="name", direction="asc")
        self.assertIsNotNone(qres)
        assert qres is not None
        self.assertEqual(len(qres["entries"]), 10)
        self.assertEqual(qres["entries"][0], entries[0])

    def test_windowed_browse_cold_load_returns_first_page_without_blocking_on_materialize(self) -> None:
        total_files = 80
        items = [
            {
                "Name": f"IMG_{i:04d}.jpg",
                "Path": f"IMG_{i:04d}.jpg",
                "IsDir": False,
                "Size": 1000 + i,
                "ModTime": f"2026-12-21T10:{i // 60:02d}:{i % 60:02d}Z",
                "ID": f"id:f-{i}",
            }
            for i in range(total_files)
        ]
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[{"Name": "Camera Uploads", "Path": "Camera Uploads", "IsDir": True}])],
            "dropbox:Camera Uploads": [SimulatedLsjsonResponse(items=items)],
        })
        listing_cache = ListingCacheManager(1800.0)
        index_db = IndexDB(self.root / "Cache" / "window_async.sqlite3")
        self.addCleanup(index_db.close)
        folder_cache = FolderCacheManager(
            rclone,
            2,
            3600.0,
            listing_cache=listing_cache,
            local_root=None,
            remote="dropbox:",
            index_db=index_db,
        )
        self.addCleanup(folder_cache.shutdown)
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            None,
            listing_cache=listing_cache,
            folder_cache=folder_cache,
            index_db=index_db,
        )
        app.windowed_browse_threshold = 20
        server = TestServer(app)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)

        orig_materialize = index_db.materialize_window_view
        materialize_finished = threading.Event()

        def slow_materialize(*args, **kwargs):
            time.sleep(0.75)
            try:
                return orig_materialize(*args, **kwargs)
            finally:
                materialize_finished.set()

        with patch.object(index_db, "materialize_window_view", side_effect=slow_materialize):
            t0 = time.perf_counter()
            with urlopen(
                f"{server.base_url}/browse/endpoints/listing?path=Camera+Uploads&sort=date&dir=desc&path_schema=2&offset=0&limit=25",
                timeout=15,
            ) as resp:
                self.assertEqual(resp.status, 200)
                p1 = json.loads(resp.read().decode("utf-8"))
            first_page_s = time.perf_counter() - t0
            self.assertTrue(p1["windowed"])
            self.assertEqual(len(p1["rows"]), 25)
            self.assertEqual(p1["window"]["total_count"], total_files)
            self.assertLess(
                first_page_s,
                0.45,
                f"Initial windowed page blocked on SQLite materialize ({first_page_s:.2f}s >= 0.45s)",
            )

            # Page 2 requested while SQLite materialization is still in flight must also succeed fast with same revision!
            t1 = time.perf_counter()
            with urlopen(
                f"{server.base_url}/browse/endpoints/listing?path=Camera+Uploads&sort=date&dir=desc&path_schema=2&offset=25&limit=25",
                timeout=15,
            ) as resp:
                self.assertEqual(resp.status, 200)
                p2 = json.loads(resp.read().decode("utf-8"))
            second_page_s = time.perf_counter() - t1
            self.assertEqual(len(p2["rows"]), 25)
            self.assertEqual(p2["window"]["window_revision"], p1["window"]["window_revision"])
            self.assertLess(second_page_s, 0.35)

            # Background materialization completes and persists the exact same window_revision in SQLite.
            self.assertTrue(materialize_finished.wait(timeout=5.0), "Background materialization did not finish")
            vk = build_window_view_key("Camera Uploads", app.backend_registry.default_backend_id, False)
            persisted = index_db.get_window_view(vk)
            self.assertIsNotNone(persisted)
            assert persisted is not None
            self.assertEqual(persisted["window_revision"], p1["window"]["window_revision"])

    def test_index_db_list_children_unordered_avoids_temp_btree_sort(self) -> None:
        db = IndexDB(self.root / "Cache" / "list_unordered.sqlite3")
        self.addCleanup(db.close)
        db.replace_directory_entries(
            "dropbox",
            "fp1",
            "Camera Uploads",
            [
                {"Name": f"IMG_{i:04d}.jpg", "Path": f"IMG_{i:04d}.jpg", "IsDir": False, "Size": 100 + i, "ModTime": "2026-12-21T10:00:00Z"}
                for i in range(30)
            ],
            case_sensitive=False,
            backend_kind="dropbox",
        )
        items = db.list_children("dropbox", "fp1", "Camera Uploads", case_sensitive=False, backend_kind="dropbox", ordered=False)
        self.assertEqual(len(items), 30)
        # Verify pre-parsed float timestamp is preserved on returned items to avoid re-parsing ISO strings.
        self.assertIsInstance(items[0].get("_mod_time_ts"), float)

    def test_index_db_startup_skips_full_db_quick_check(self) -> None:
        db_path = self.root / "Cache" / "fast_open.sqlite3"
        db = IndexDB(db_path)
        db.set_cursor("dropbox", "fp1", "root", "", cursor="c1", status="ready")
        db.close()

        executed_sql: list[str] = []
        orig_open = IndexDB._open_connection

        class _TracingConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def execute(self, sql: str, *args, **kwargs):
                executed_sql.append(str(sql))
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        def _wrapped_open(self_db, *, read_only: bool = False):
            conn = orig_open(self_db, read_only=read_only)
            return _TracingConn(conn) if not read_only else conn

        with patch.object(IndexDB, "_open_connection", _wrapped_open):
            db2 = IndexDB(db_path)
            self.addCleanup(db2.close)
            self.assertEqual((db2.get_cursor("dropbox", "fp1", "root", "") or {}).get("cursor"), "c1")

        self.assertFalse(
            any("quick_check" in s.lower() for s in executed_sql),
            f"Normal IndexDB reopen should not scan the entire DB with PRAGMA quick_check: {executed_sql}",
        )


if __name__ == "__main__":
    unittest.main()
