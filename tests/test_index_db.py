from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
from http import HTTPStatus
from unittest.mock import patch

from dropbox_browser.backends import BackendRegistry, build_backend_registry_from_config
from dropbox_browser.errors import BrowserError
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.index_db import INDEX_SCHEMA_VERSION, IndexDB
from dropbox_browser.index_sync import IndexSyncCoordinator
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.paths import AmbiguousPathError
from dropbox_browser.rclone import RcloneClient
from dropbox_browser.read_resolver import ReadRequestContext, resolve_read_source
from dropbox_browser.services import DropboxBrowser

try:
    from tests.support import IsolatedPathsTestCase, wait_until
except ImportError:
    from support import IsolatedPathsTestCase, wait_until


def _make_fake_rclone_wrapper(tmp_root: Path, fixture: dict) -> tuple[str, Path, Path]:
    """Create an executable fake-rclone launcher script backed by ``tests/fake_rclone.py``."""
    fixture_path = tmp_root / "fake_fixture.json"
    state_path = tmp_root / "fake_state.json"
    call_log_path = tmp_root / "fake_calls.jsonl"
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")

    fake_script = Path(__file__).resolve().parent / "fake_rclone.py"
    python_exe = sys.executable

    if sys.platform == "win32":
        wrapper = tmp_root / "fake_rclone_cmd.bat"
        wrapper.write_text(
            "@echo off\r\n"
            f'set "DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE={fixture_path}"\r\n'
            f'set "DROPBOX_BROWSER_FAKE_RCLONE_STATE={state_path}"\r\n'
            f'set "DROPBOX_BROWSER_FAKE_RCLONE_CALL_LOG={call_log_path}"\r\n'
            f'"{python_exe}" "{fake_script}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper = tmp_root / "fake_rclone_cmd.sh"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'export DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE="{fixture_path}"\n'
            f'export DROPBOX_BROWSER_FAKE_RCLONE_STATE="{state_path}"\n'
            f'export DROPBOX_BROWSER_FAKE_RCLONE_CALL_LOG="{call_log_path}"\n'
            f'exec "{python_exe}" "{fake_script}" "$@"\n',
            encoding="utf-8",
        )
        os.chmod(wrapper, 0o755)
    return str(wrapper), state_path, call_log_path


def _read_call_log(call_log_path: Path) -> list[list[str]]:
    if not call_log_path.exists():
        return []
    return [
        json.loads(line)["args"]
        for line in call_log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class IndexDBUnitTests(IsolatedPathsTestCase):
    def test_wal_mode_schema_version_mismatch_and_corruption_recovery(self) -> None:
        db_path = self.root / "Cache" / "custom_index.sqlite3"
        db = IndexDB(db_path)
        db.set_cursor("dropbox", "fp1", "root", "", cursor="c1", status="ready")

        conn = sqlite3.connect(str(db_path))
        try:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            schema_ver = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
            self.assertEqual(str(journal_mode).lower(), "wal")
            self.assertEqual(schema_ver, str(INDEX_SCHEMA_VERSION))
        finally:
            conn.close()
        db.close()

        # Simulate schema version mismatch -> clean recreate on reopen.
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
            conn.commit()
        finally:
            conn.close()

        reopened = IndexDB(db_path)
        self.assertIsNone(reopened.get_cursor("dropbox", "fp1", "root", ""))
        reopened.set_cursor("dropbox", "fp1", "root", "", cursor="c2", status="ready")
        self.assertEqual((reopened.get_cursor("dropbox", "fp1", "root", "") or {}).get("cursor"), "c2")
        reopened.close()

        # Simulate corrupted database bytes -> clean recreate.
        db_path.write_bytes(b"not a valid sqlite database file at all!!")
        recovered = IndexDB(db_path)
        self.assertIsNone(recovered.get_cursor("dropbox", "fp1", "root", ""))
        recovered.set_cursor("dropbox", "fp1", "root", "", cursor="c3", status="ready")
        self.assertEqual((recovered.get_cursor("dropbox", "fp1", "root", "") or {}).get("cursor"), "c3")
        recovered.close()

    def test_dropbox_upserts_and_case_insensitive_prefix_delete_cascade(self) -> None:
        db = IndexDB()
        db.apply_changes_batch(
            "dropbox",
            "fp-dbx",
            backend_kind="dropbox",
            scope="root",
            entries=[
                {"op": "upsert", "path": "Camera Uploads", "name": "Camera Uploads", "is_dir": True, "size": 0},
                {"op": "upsert", "path": "Camera Uploads/IMG_0001.JPG", "name": "IMG_0001.JPG", "is_dir": False, "size": 100, "id": "id:img1", "mod_time": "2025-01-01T00:00:00Z"},
                {"op": "upsert", "path": "Camera Uploads/Nested", "name": "Nested", "is_dir": True, "size": 0},
                {"op": "upsert", "path": "Camera Uploads/Nested/deep.mov", "name": "deep.mov", "is_dir": False, "size": 500, "id": "id:mov1"},
                {"op": "upsert", "path": "Keep.txt", "name": "Keep.txt", "is_dir": False, "size": 10, "id": "id:keep"},
            ],
            cursor="dbx-c:1",
            status="ready",
        )
        self.assertEqual(db.count_entries("dropbox", "fp-dbx"), 5)
        status, item = db.lookup_entry("dropbox", "fp-dbx", "camera uploads/img_0001.jpg", case_sensitive=False, backend_kind="dropbox")
        self.assertEqual(status, "ok")
        assert item is not None
        self.assertEqual(item["ID"], "id:img1")
        self.assertEqual(item["Size"], 100)

        # Dropbox DeletedMetadata omits id and is_dir; deleting folder cascades to all descendants case-insensitively.
        db.apply_changes_batch(
            "dropbox",
            "fp-dbx",
            backend_kind="dropbox",
            scope="root",
            entries=[{"op": "delete", "path": "camera uploads", "name": "camera uploads"}],
            cursor="dbx-c:2",
            status="ready",
        )
        self.assertEqual(db.count_entries("dropbox", "fp-dbx"), 1)
        self.assertEqual(db.lookup_entry("dropbox", "fp-dbx", "Camera Uploads/Nested/deep.mov")[0], "missing")
        self.assertEqual(db.lookup_entry("dropbox", "fp-dbx", "Keep.txt")[0], "ok")

    def test_drive_out_of_order_parent_resolution_move_delete_cascade_duplicates_and_gdocs(self) -> None:
        db = IndexDB()
        # Out-of-order batch: deep child arrives BEFORE parent folder; orphan arrives with unknown parent;
        # duplicate same-parent files coexist; native Google Doc preserves size=-1.
        db.apply_changes_batch(
            "gdrive",
            "fp-gd",
            backend_kind="drive",
            scope="root",
            root_id="gd-root",
            entries=[
                {"op": "upsert", "id": "f-deep", "parent_id": "d-sub", "path": "", "name": "pic.jpg", "is_dir": False, "size": 2048},
                {"op": "upsert", "id": "d-sub", "parent_id": "d-top", "path": "", "name": "Sub", "is_dir": True, "size": 0},
                {"op": "upsert", "id": "d-top", "parent_id": "gd-root", "path": "", "name": "Photos", "is_dir": True, "size": 0},
                {"op": "upsert", "id": "f-dup1", "parent_id": "gd-root", "path": "", "name": "dup.txt", "is_dir": False, "size": 10},
                {"op": "upsert", "id": "f-dup2", "parent_id": "gd-root", "path": "", "name": "dup.txt", "is_dir": False, "size": 20},
                {"op": "upsert", "id": "f-doc", "parent_id": "gd-root", "path": "", "name": "Notes", "is_dir": False, "size": -1, "mime_type": "application/vnd.google-apps.document"},
                {"op": "upsert", "id": "f-orphan", "parent_id": "unknown-parent-outside-root", "path": "", "name": "orphan.txt", "is_dir": False, "size": 99},
            ],
            cursor="gd-c:1",
            status="ready",
        )

        # Orphan must NOT pollute root listing.
        root_names = [it["Name"] for it in db.list_children("gdrive", "fp-gd", "", case_sensitive=True, backend_kind="drive")]
        self.assertNotIn("orphan.txt", root_names)
        self.assertEqual(root_names.count("dup.txt"), 2)

        # Out-of-order nested file resolved cleanly.
        status, pic = db.lookup_entry("gdrive", "fp-gd", "Photos/Sub/pic.jpg", case_sensitive=True, backend_kind="drive")
        self.assertEqual(status, "ok")
        assert pic is not None
        self.assertEqual(pic["ID"], "f-deep")
        self.assertEqual(pic["Size"], 2048)

        # Duplicate name fails closed as ambiguous.
        dup_status, dup_item = db.lookup_entry("gdrive", "fp-gd", "dup.txt", case_sensitive=True, backend_kind="drive")
        self.assertEqual(dup_status, "ambiguous")
        self.assertIsNone(dup_item)

        # Native Google Doc preserves size=-1.
        doc_status, doc_item = db.lookup_entry("gdrive", "fp-gd", "Notes", case_sensitive=True, backend_kind="drive")
        self.assertEqual(doc_status, "ok")
        assert doc_item is not None
        self.assertEqual(doc_item["Size"], -1)

        # Rename top folder Photos -> Archive: cascades to Sub and pic.jpg!
        db.apply_changes_batch(
            "gdrive",
            "fp-gd",
            backend_kind="drive",
            scope="root",
            root_id="gd-root",
            entries=[
                {"op": "upsert", "id": "d-top", "parent_id": "gd-root", "path": "", "name": "Archive", "is_dir": True, "size": 0},
            ],
            cursor="gd-c:2",
            status="ready",
        )
        self.assertEqual(db.lookup_entry("gdrive", "fp-gd", "Photos/Sub/pic.jpg", case_sensitive=True)[0], "missing")
        st2, moved_pic = db.lookup_entry("gdrive", "fp-gd", "Archive/Sub/pic.jpg", case_sensitive=True, backend_kind="drive")
        self.assertEqual(st2, "ok")
        assert moved_pic is not None
        self.assertEqual(moved_pic["ID"], "f-deep")

        # Trash/delete top folder: cascades delete to Sub and pic.jpg!
        db.apply_changes_batch(
            "gdrive",
            "fp-gd",
            backend_kind="drive",
            scope="root",
            root_id="gd-root",
            entries=[{"op": "delete", "id": "d-top", "trashed": True}],
            cursor="gd-c:3",
            status="ready",
        )
        self.assertEqual(db.lookup_entry("gdrive", "fp-gd", "Archive/Sub/pic.jpg", case_sensitive=True)[0], "missing")
        self.assertIsNone(db.lookup_by_remote_id("gdrive", "fp-gd", "f-deep"))

    def test_drive_parent_cycle_guard_does_not_infinite_loop(self) -> None:
        db = IndexDB()
        db.apply_changes_batch(
            "gdrive",
            "fp-cyc",
            backend_kind="drive",
            scope="root",
            root_id="gd-root",
            entries=[
                {"op": "upsert", "id": "d-a", "parent_id": "d-b", "path": "", "name": "A", "is_dir": True, "size": 0},
                {"op": "upsert", "id": "d-b", "parent_id": "d-a", "path": "", "name": "B", "is_dir": True, "size": 0},
            ],
            cursor="gd-c:1",
            status="ready",
        )
        self.assertEqual(db.list_children("gdrive", "fp-cyc", "", case_sensitive=True), [])

    def test_concurrent_readers_and_serialized_writers_in_wal_mode(self) -> None:
        db = IndexDB()
        db.set_cursor("dropbox", "fp-conc", "root", "", cursor="c0", status="ready")
        errors: list[BaseException] = []
        stop = threading.Event()

        def writer() -> None:
            try:
                for idx in range(40):
                    db.patch_entry(
                        "dropbox",
                        "fp-conc",
                        f"Folder/item_{idx}.jpg",
                        {"Name": f"item_{idx}.jpg", "IsDir": False, "Size": idx + 1, "ID": f"id:{idx}"},
                    )
            except BaseException as exc:
                errors.append(exc)
            finally:
                stop.set()

        def reader() -> None:
            try:
                while not stop.is_set():
                    db.list_children("dropbox", "fp-conc", "Folder")
                    db.lookup_entry("dropbox", "fp-conc", "Folder/item_0.jpg")
            except BaseException as exc:
                errors.append(exc)

        readers = [threading.Thread(target=reader) for _ in range(4)]
        for t in readers:
            t.start()
        wt = threading.Thread(target=writer)
        wt.start()
        wt.join(timeout=10)
        for t in readers:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(db.count_entries("dropbox", "fp-conc", parent_path="Folder"), 40)


class RcloneBackendChangesAndSyncIntegrationTests(IsolatedPathsTestCase):
    def test_rclone_backend_changes_dropbox_and_drive_pagination_reset_and_stock_fallback(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {
                        "enabled": True,
                        "page_size": 1,
                        "reset_cursors": ["bad-dbx-cursor"],
                    },
                    "entries": [
                        {"path": "Camera Uploads/IMG_0001.JPG", "type": "file", "content": "jpg1", "id": "id:dbx1"},
                        {"path": "Camera Uploads/IMG_0002.JPG", "type": "file", "content": "jpg22", "id": "id:dbx2"},
                        {"path": "Notes.txt", "type": "file", "content": "hello", "id": "id:dbx3"},
                    ],
                },
                "gdrive:": {
                    "backend_changes": {
                        "enabled": True,
                        "page_size": 2,
                        "cold_dircache": True,
                        "out_of_order": True,
                        "reset_cursors": ["bad-gd-cursor"],
                    },
                    "entries": [
                        {"path": "Photos", "type": "dir", "id": "gd-photos"},
                        {"path": "Photos/beach.jpg", "type": "file", "content": "beachdata", "id": "gd-beach"},
                        {"path": "Sheet", "type": "file", "content": "", "id": "gd-sheet", "gdoc": True},
                        {"path": "dup.txt", "type": "file", "content": "v1", "id": "gd-dup1"},
                        {"path": "dup.txt", "type": "file", "content": "v22", "id": "gd-dup2"},
                    ],
                },
                "stock:": {
                    "backend_changes": {"enabled": False},
                    "entries": [{"path": "a.txt", "type": "file", "content": "a"}],
                },
            }
        }
        wrapper, state_path, call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)

        # Validation of mutually exclusive flags
        with self.assertRaises(ValueError):
            client.backend_changes("dropbox:", cursor="c1", cursor_only=True)
        with self.assertRaises(ValueError):
            client.backend_changes("gdrive:", cursor="c1", list_page_token="pt:1")

        # cursor_only check
        co = client.backend_changes("dropbox:", cursor_only=True)
        self.assertTrue(co.ok)
        self.assertTrue(co.cursor.startswith("dbx-c:"))
        self.assertEqual(co.entries, ())

        # Stock fallback caches unsupported after first probe
        s1 = client.backend_changes("stock:")
        self.assertFalse(s1.ok)
        self.assertEqual(s1.reason, "command_unsupported")
        calls_after_first = len(_read_call_log(call_log))
        s2 = client.backend_changes("stock:")
        self.assertFalse(s2.ok)
        self.assertEqual(s2.reason, "command_unsupported")
        self.assertEqual(len(_read_call_log(call_log)), calls_after_first)

        # Reset signal parsing
        reset_res = client.backend_changes("dropbox:", cursor="bad-dbx-cursor")
        self.assertTrue(reset_res.ok)
        self.assertTrue(reset_res.reset)
        self.assertEqual(reset_res.cursor, "")

        # Drive rejects subpath
        gd_sub = client.backend_changes("gdrive:Photos")
        self.assertFalse(gd_sub.ok)

        # Coordinator checkpointed bootstrap for both Dropbox and Google Drive
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:", "Provider": "dropbox"},
                    "gdrive": {"Type": "rclone", "Label": "Google Drive", "Root": "gdrive:", "Capabilities": {"SkipNativeDocs": False}},
                },
            },
            rclone=client,
        )
        dbx_adapter = registry.get("dropbox")
        gd_adapter = registry.get("gdrive")
        db = IndexDB()
        coord = IndexSyncCoordinator(registry, db, rclone=client, bootstrap_max_pages=1)

        dbx_boot = coord.bootstrap_root(dbx_adapter)
        self.assertTrue(dbx_boot["ok"])
        self.assertGreaterEqual(dbx_boot["batches"], 2)

        gd_boot = coord.bootstrap_root(gd_adapter)
        self.assertTrue(gd_boot["ok"])
        self.assertGreaterEqual(gd_boot["batches"], 2)

        # Verify Drive cold dirCache + out-of-order parent_id resolved to Photos/beach.jpg
        st, beach = db.lookup_entry("gdrive", gd_adapter.fingerprint, "Photos/beach.jpg", case_sensitive=True, backend_kind="drive")
        self.assertEqual(st, "ok")
        assert beach is not None
        self.assertEqual(beach["ID"], "gd-beach")
        self.assertEqual(beach["Size"], len(b"beachdata"))

        # Verify native gdoc preserved size=-1 and duplicate files fail closed
        st_doc, doc = db.lookup_entry("gdrive", gd_adapter.fingerprint, "Sheet", case_sensitive=True, backend_kind="drive")
        self.assertEqual(st_doc, "ok")
        assert doc is not None
        self.assertEqual(doc["Size"], -1)
        self.assertEqual(db.lookup_entry("gdrive", gd_adapter.fingerprint, "dup.txt", case_sensitive=True)[0], "ambiguous")

        # Restart persistence: new IndexDB + new Coordinator reuses saved cursor (delta poll, not re-bootstrap)
        saved_cursor = (db.get_cursor("dropbox", dbx_adapter.fingerprint, "root", "") or {}).get("cursor")
        db.close()

        # Mutate Dropbox externally via rcat (fake_rclone appends to change_log!)
        with (self.root / "fake_fixture.json").open("rb") as fh:
            client.run("rcat", "--", "dropbox:Camera Uploads/IMG_0003.JPG", input_file=fh)

        db2 = IndexDB()
        coord2 = IndexSyncCoordinator(registry, db2, rclone=client, bootstrap_max_pages=1)
        cur_after_restart = db2.get_cursor("dropbox", dbx_adapter.fingerprint, "root", "")
        self.assertIsNotNone(cur_after_restart)
        self.assertEqual(cur_after_restart["cursor"], saved_cursor)

        delta_res = coord2.poll_delta(dbx_adapter)
        self.assertTrue(delta_res["ok"])
        self.assertEqual(delta_res["upserts"], 1)
        st3, new_img = db2.lookup_entry("dropbox", dbx_adapter.fingerprint, "Camera Uploads/IMG_0003.JPG")
        self.assertEqual(st3, "ok")
        assert new_img is not None

        # Simulate expired cursor -> reset: true -> clean wipe & re-seed!
        db2.set_cursor("dropbox", dbx_adapter.fingerprint, "root", "", cursor="bad-dbx-cursor", status="ready")
        db2.patch_entry("dropbox", dbx_adapter.fingerprint, "StaleGhost.txt", {"Name": "StaleGhost.txt", "IsDir": False, "Size": 1})
        self.assertEqual(db2.lookup_entry("dropbox", dbx_adapter.fingerprint, "StaleGhost.txt")[0], "ok")

        reset_recover = coord2.poll_delta(dbx_adapter)
        self.assertTrue(reset_recover["ok"])
        self.assertTrue(reset_recover.get("reset_recovered"))
        self.assertEqual(db2.lookup_entry("dropbox", dbx_adapter.fingerprint, "StaleGhost.txt")[0], "missing")
        self.assertEqual(db2.lookup_entry("dropbox", dbx_adapter.fingerprint, "Camera Uploads/IMG_0001.JPG")[0], "ok")

        # Cleanup
        coord2.shutdown()
        db2.close()

    def test_dropbox_folder_scoped_bootstrap_browse_search_read_resolver_and_single_row_sync(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {"enabled": True, "page_size": 10},
                    "entries": [
                        {"path": "Camera Uploads/IMG_1001.JPG", "type": "file", "content": "abcde", "id": "id:cam1"},
                        {"path": "Camera Uploads/IMG_1002.JPG", "type": "file", "content": "fghijk", "id": "id:cam2"},
                        {"path": "Camera Uploads/Sub/deep.jpg", "type": "file", "content": "deep", "id": "id:deep"},
                        {"path": "Other/readme.txt", "type": "file", "content": "readme", "id": "id:other"},
                    ],
                },
            }
        }
        wrapper, _state_path, call_log = _make_fake_rclone_wrapper(self.root, fixture)
        local_root = self.create_local_root({"Camera Uploads/IMG_1003.JPG": b"new-photo-bytes"})
        client = RcloneClient(wrapper, None, log_commands=False)
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        db = IndexDB()
        app = DropboxBrowser(
            client,
            "dropbox:",
            local_root,
            folder_cache=None,
            listing_cache=listing_cache,
            index_db=db,
        )
        self.addCleanup(app.shutdown)
        dbx_adapter = app.backend_registry.get("dropbox")

        # 1. Cold-miss O(1) lsjson --stat fallback on single-file read BEFORE indexing (no parent lsjson!)
        calls_before_stat = len(_read_call_log(call_log))
        resolved_cold = resolve_read_source(
            app,
            ReadRequestContext(rel_path="Camera Uploads/IMG_1001.JPG", requested_backend_id="dropbox"),
        )
        self.assertEqual(resolved_cold.size, 5)
        self.assertEqual(resolved_cold.remote_id, "id:cam1")
        new_calls = _read_call_log(call_log)[calls_before_stat:]
        self.assertEqual(len(new_calls), 1)
        self.assertEqual(new_calls[0][0], "lsjson")
        self.assertIn("--stat", new_calls[0])

        # 2. Targeted Dropbox folder-scoped bootstrap (non-recursive) for Camera Uploads
        folder_boot = app.index_sync.bootstrap_dropbox_folder(dbx_adapter, "Camera Uploads")
        self.assertTrue(folder_boot["ok"])
        self.assertEqual(folder_boot["scope"], "folder")

        # Browse Camera Uploads -> served from sqlite_index with zero lsjson calls!
        calls_before_browse = len(_read_call_log(call_log))
        snap = app.build_browse_snapshot("Camera Uploads", "name", "asc")
        self.assertEqual(snap.listing_source, "sqlite_index")
        row_names = {e["name"] for e in snap.entries}
        self.assertIn("IMG_1001.JPG", row_names)
        self.assertIn("IMG_1002.JPG", row_names)
        self.assertIn("IMG_1003.JPG", row_names)
        lsjson_after_browse = [c for c in _read_call_log(call_log)[calls_before_browse:] if c[0] == "lsjson"]
        self.assertEqual(lsjson_after_browse, [])

        # O(1) indexed single-file resolution returns remote_id with ZERO rclone calls!
        calls_before_idx_read = len(_read_call_log(call_log))
        resolved_idx = resolve_read_source(
            app,
            ReadRequestContext(rel_path="Camera Uploads/IMG_1002.JPG", requested_backend_id="dropbox"),
        )
        self.assertEqual(resolved_idx.size, 6)
        self.assertEqual(resolved_idx.remote_id, "id:cam2")
        self.assertEqual(_read_call_log(call_log)[calls_before_idx_read:], [])

        # 3. Single-file sync patches ONE row in SQLite without wiping sibling rows!
        app._sync.sync_item("Camera Uploads/IMG_1003.JPG", "local_to_dropbox")
        st_new, patched = db.lookup_entry("dropbox", dbx_adapter.fingerprint, "Camera Uploads/IMG_1003.JPG")
        self.assertEqual(st_new, "ok")
        assert patched is not None
        self.assertEqual(patched["Size"], len(b"new-photo-bytes"))
        # Existing siblings remain intact in SQLite!
        self.assertEqual(db.lookup_entry("dropbox", dbx_adapter.fingerprint, "Camera Uploads/IMG_1001.JPG")[0], "ok")
        self.assertEqual(db.lookup_entry("dropbox", dbx_adapter.fingerprint, "Camera Uploads/IMG_1002.JPG")[0], "ok")

        # 4. Full root bootstrap + SQLite File Search (zero FolderInfo reads, zero rclone calls!)
        root_boot = app.index_sync.bootstrap_root(dbx_adapter)
        self.assertTrue(root_boot["ok"])
        calls_before_search = len(_read_call_log(call_log))
        search_snap = app.build_cached_recursive_search("", "deep", active_only=True, recursive=True)
        self.assertTrue(search_snap.complete)
        self.assertEqual(search_snap.folder_cache_record_read_count, 0)
        self.assertEqual([e["path"] for e in search_snap.entries], ["Camera Uploads/Sub/deep.jpg"])
        self.assertEqual(_read_call_log(call_log)[calls_before_search:], [])

        # 5. force_refresh on indexed folder runs fast poll_delta (sqlite_index_delta) instead of lsjson!
        calls_before_refresh = len(_read_call_log(call_log))
        refreshed_snap = app.build_browse_snapshot("Camera Uploads", "name", "asc", force_refresh=True)
        self.assertEqual(refreshed_snap.listing_source, "sqlite_index_delta")
        refresh_calls = _read_call_log(call_log)[calls_before_refresh:]
        self.assertTrue(any(c[0] == "backend" and c[1] == "changes" for c in refresh_calls))
        self.assertFalse(any(c[0] == "lsjson" for c in refresh_calls))

    def test_drive_duplicate_fails_closed_409_in_read_resolver_via_sqlite(self) -> None:
        fixture = {
            "remotes": {
                "gdrive:": {
                    "backend_changes": {"enabled": True},
                    "entries": [
                        {"path": "dup.jpg", "type": "file", "content": "one", "id": "gd-1"},
                        {"path": "dup.jpg", "type": "file", "content": "two", "id": "gd-2"},
                    ],
                }
            }
        }
        wrapper, _state_path, _call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "gdrive",
                "Backends": {
                    "gdrive": {"Type": "rclone", "Label": "Google Drive", "Root": "gdrive:", "Capabilities": {"SkipNativeDocs": False}},
                },
            },
            rclone=client,
        )
        gd_adapter = registry.get("gdrive")
        db = IndexDB()
        app = DropboxBrowser(client, "gdrive:", None, backend_registry=registry, index_db=db)
        self.addCleanup(app.shutdown)
        self.assertTrue(app.index_sync.bootstrap_root(gd_adapter)["ok"])

        with self.assertRaises(AmbiguousPathError) as ctx:
            resolve_read_source(app, ReadRequestContext(rel_path="dup.jpg", requested_backend_id="gdrive"))
        self.assertEqual(ctx.exception.status, HTTPStatus.CONFLICT)

    def test_lightweight_folder_info_disk_json_omits_3x_arrays_and_evicts_large_memory_arrays(self) -> None:
        fixture = {"remotes": {"dropbox:": {"entries": []}}}
        wrapper, _state_path, _call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        db = IndexDB()
        fc = FolderCacheManager(
            client,
            workers=1,
            ttl_seconds=3600,
            listing_cache=ListingCacheManager(ttl_seconds=1800),
            local_root=None,
            remote="dropbox:",
            index_db=db,
        )
        self.addCleanup(fc.shutdown)

        # Prime a large folder exceeding LARGE_FOLDER_ARRAY_EVICT_THRESHOLD
        large_count = fc.LARGE_FOLDER_ARRAY_EVICT_THRESHOLD + 50
        items = [
            {
                "Name": f"IMG_{i:05d}.JPG",
                "Path": f"IMG_{i:05d}.JPG",
                "IsDir": False,
                "Size": 1000 + i,
                "ModTime": "2025-01-01T00:00:00Z",
            }
            for i in range(large_count)
        ]
        fc.prime_direct_listing("dropbox:Camera Uploads", items)

        # 1. On-disk FolderInfo JSON must be lightweight (NO direct_items / direct_files / normalized_entries!)
        disk_path = fc._cache_path("dropbox:Camera Uploads")
        self.assertTrue(disk_path.exists())
        disk_data = json.loads(disk_path.read_text(encoding="utf-8"))
        self.assertTrue(disk_data.get("lightweight"))
        self.assertNotIn("direct_items", disk_data)
        self.assertNotIn("direct_files", disk_data)
        self.assertNotIn("normalized_entries", disk_data)
        self.assertEqual(disk_data["file_count"], large_count)
        self.assertLess(disk_path.stat().st_size, 4096)

        # 2. In-memory DirectoryRecord evicted the 3x arrays for the huge folder
        key, _, _ = fc._resolve_legacy_remote_path("dropbox:Camera Uploads")
        with fc._lock:
            rec = fc._records[key]
            self.assertEqual(rec.direct_items, [])
            self.assertEqual(rec.direct_files, [])
            self.assertEqual(rec.normalized_entries, [])

        # 3. Direct listing is still cleanly retrievable via SQLite IndexDB!
        direct_listing = fc.get_direct_listing("dropbox:Camera Uploads")
        self.assertIsNotNone(direct_listing)
        assert direct_listing is not None
        self.assertEqual(len(direct_listing), large_count)

        # 4. Lightweight aggregate is persisted in SQLite folder_aggregates too!
        agg = db.get_folder_aggregate(
            key[0],
            key[1],
            key[2],
            local_root=None,
            remote_path="dropbox:Camera Uploads",
        )
        self.assertIsNotNone(agg)
        assert agg is not None
        self.assertEqual(agg["file_count"], large_count)
        self.assertNotIn("direct_items", agg)

    def test_backend_changes_serializes_concurrent_polls_per_remote(self) -> None:
        client = RcloneClient("rclone", None, log_commands=False)
        active = 0
        max_active = 0
        guard = threading.Lock()

        def slow_run(*args, **kwargs):
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.08)
            with guard:
                active -= 1
            payload = {
                "schema": 1,
                "backend": "dropbox",
                "scope": "root",
                "recursive": True,
                "cursor": "c-next",
                "has_more": False,
                "reset": False,
                "entries": [],
            }
            return unittest.mock.MagicMock(
                returncode=0,
                stdout=json.dumps(payload).encode("utf-8"),
                stderr=b"",
            )

        with patch.object(client, "run", side_effect=slow_run):
            # Prime capability first so we test _serialize_changes_poll, not just probe gate.
            self.assertTrue(client.backend_changes("dropbox:", cursor="c0").ok)
            results: list[bool] = []
            threads = [
                threading.Thread(target=lambda: results.append(client.backend_changes("dropbox:", cursor="c0").ok))
                for _ in range(3)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
        self.assertEqual(results, [True, True, True])
        self.assertEqual(max_active, 1)

    def test_grok_finding1_canonical_percent_names_in_dropbox_changes(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {"enabled": True},
                    "entries": [
                        {"path": "Camera Uploads/100%.jpg", "type": "file", "content": "pct-bytes", "id": "id:pct1"},
                    ],
                }
            }
        }
        wrapper, _state_path, _call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        db = IndexDB()
        app = DropboxBrowser(client, "dropbox:", None, index_db=db)
        self.addCleanup(app.shutdown)
        dbx_adapter = app.backend_registry.get("dropbox")

        self.assertTrue(app.index_sync.bootstrap_root(dbx_adapter)["ok"])
        # File must remain under Camera Uploads (never dropped to root) with canonical %25 path.
        cam_items = db.list_children("dropbox", dbx_adapter.fingerprint, "Camera Uploads", backend_kind="dropbox")
        self.assertEqual([it["Name"] for it in cam_items], ["100%.jpg"])
        self.assertEqual(cam_items[0]["_rel_path"], "Camera Uploads/100%25.jpg")

        resolved = resolve_read_source(
            app,
            ReadRequestContext(rel_path="Camera Uploads/100%25.jpg", requested_backend_id="dropbox"),
        )
        self.assertEqual(resolved.size, len(b"pct-bytes"))
        self.assertEqual(resolved.remote_id, "id:pct1")

    def test_grok_finding2_indexed_miss_revalidates_live_before_404(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {"enabled": True},
                    "entries": [
                        {"path": "Camera Uploads/old.jpg", "type": "file", "content": "old", "id": "id:old"},
                    ],
                }
            }
        }
        wrapper, _state_path, call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        db = IndexDB()
        app = DropboxBrowser(client, "dropbox:", None, index_db=db)
        self.addCleanup(app.shutdown)
        dbx_adapter = app.backend_registry.get("dropbox")
        self.assertTrue(app.index_sync.bootstrap_root(dbx_adapter)["ok"])

        # Simulate a brand-new phone upload on Dropbox before the next delta poll runs.
        new_src = self.root / "new_upload.jpg"
        new_src.write_bytes(b"fresh-photo-data")
        client.copy_file_overwrite(new_src, "dropbox:Camera Uploads/new_upload.jpg")

        # Must NOT return 404 from stale index; revalidates live via O(1) lsjson --stat and succeeds!
        calls_before = len(_read_call_log(call_log))
        resolved = resolve_read_source(
            app,
            ReadRequestContext(rel_path="Camera Uploads/new_upload.jpg", requested_backend_id="dropbox"),
        )
        self.assertEqual(resolved.size, len(b"fresh-photo-data"))
        new_calls = _read_call_log(call_log)[calls_before:]
        self.assertTrue(any(c[0] == "lsjson" and "--stat" in c for c in new_calls))

        # Genuinely absent file still returns 404 after live check.
        with self.assertRaises(BrowserError) as ctx:
            resolve_read_source(
                app,
                ReadRequestContext(rel_path="Camera Uploads/really_missing.jpg", requested_backend_id="dropbox"),
            )
        self.assertEqual(ctx.exception.status, HTTPStatus.NOT_FOUND)

    def test_grok_finding3_missing_folder_does_not_return_empty_present_folder(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {"enabled": True},
                    "entries": [
                        {"path": "Existing/a.txt", "type": "file", "content": "ok"},
                    ],
                }
            }
        }
        wrapper, _state_path, _call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        db = IndexDB()
        app = DropboxBrowser(client, "dropbox:", None, index_db=db)
        self.addCleanup(app.shutdown)
        dbx_adapter = app.backend_registry.get("dropbox")
        self.assertTrue(app.index_sync.bootstrap_root(dbx_adapter)["ok"])

        # Browsing a missing folder after root index is ready must fail (not return empty 200).
        with self.assertRaises(BrowserError):
            app.build_browse_snapshot("DoesNotExist", "name", "asc")

    def test_grok_finding4_patch_preserves_identity_and_mkdir_patches_sqlite(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {"enabled": True},
                    "entries": [
                        {"path": "Camera Uploads/pic.jpg", "type": "file", "content": "12345", "id": "id:keep-me"},
                    ],
                }
            }
        }
        wrapper, _state_path, _call_log = _make_fake_rclone_wrapper(self.root, fixture)
        local_root = self.create_local_root({"NewDir": None})
        client = RcloneClient(wrapper, None, log_commands=False)
        db = IndexDB()
        app = DropboxBrowser(client, "dropbox:", local_root, index_db=db)
        self.addCleanup(app.shutdown)
        dbx_adapter = app.backend_registry.get("dropbox")
        self.assertTrue(app.index_sync.bootstrap_root(dbx_adapter)["ok"])

        # Same-size patch without ID/hash preserves remote_id and hash.
        db.patch_entry(
            "dropbox",
            dbx_adapter.fingerprint,
            "Camera Uploads/pic.jpg",
            {"Name": "pic.jpg", "IsDir": False, "Size": 5, "ModTime": "2026-01-01T00:00:00Z"},
            backend_kind="dropbox",
        )
        st, row = db.lookup_entry("dropbox", dbx_adapter.fingerprint, "Camera Uploads/pic.jpg", backend_kind="dropbox")
        self.assertEqual(st, "ok")
        assert row is not None
        self.assertEqual(row.get("ID"), "id:keep-me")
        self.assertTrue(bool(row.get("Hashes")))

        # Size-changing patch without new hash preserves ID but clears stale hash.
        db.patch_entry(
            "dropbox",
            dbx_adapter.fingerprint,
            "Camera Uploads/pic.jpg",
            {"Name": "pic.jpg", "IsDir": False, "Size": 999},
            backend_kind="dropbox",
        )
        st2, row2 = db.lookup_entry("dropbox", dbx_adapter.fingerprint, "Camera Uploads/pic.jpg", backend_kind="dropbox")
        self.assertEqual(st2, "ok")
        assert row2 is not None
        self.assertEqual(row2.get("ID"), "id:keep-me")
        self.assertEqual(row2.get("Size"), 999)
        self.assertIsNone(row2.get("Hashes"))

        # local_dir_to_dropbox (mkdir) patches new folder into SQLite immediately.
        app.execute_sync_operation(
            "local_dir_to_dropbox",
            {"path": "NewDir", "local_path": str(local_root / "NewDir"), "remote_path": "dropbox:NewDir"},
        )
        self.assertEqual(db.verify_directory_exists("dropbox", dbx_adapter.fingerprint, "NewDir"), "present")
        snap = app.build_browse_snapshot("", "name", "asc")
        self.assertIn("NewDir", {e["name"] for e in snap.entries if e["remote"]})

    def test_grok_finding5_default_search_with_local_root_uses_sqlite(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {"enabled": True},
                    "entries": [
                        {"path": "Camera Uploads/sunset_remote.jpg", "type": "file", "content": "rem"},
                        {"path": "Camera Uploads/sunset_both.jpg", "type": "file", "content": "same"},
                    ],
                }
            }
        }
        wrapper, _state_path, _call_log = _make_fake_rclone_wrapper(self.root, fixture)
        local_root = self.create_local_root({
            "Camera Uploads/sunset_both.jpg": b"same",
            "Camera Uploads/sunset_local.jpg": b"loc",
        })
        client = RcloneClient(wrapper, None, log_commands=False)
        db = IndexDB()
        app = DropboxBrowser(client, "dropbox:", local_root, index_db=db)
        self.addCleanup(app.shutdown)
        dbx_adapter = app.backend_registry.get("dropbox")
        self.assertTrue(app.index_sync.bootstrap_root(dbx_adapter)["ok"])

        # Default search (active_only=False with local_root configured) must use SQLite!
        snap = app.build_cached_recursive_search("", "sunset", active_only=False, recursive=True)
        self.assertTrue(snap.complete)
        self.assertEqual(snap.folder_cache_record_read_count, 0)
        by_path = {e["path"]: e["status_label"] for e in snap.entries}
        self.assertEqual(by_path.get("Camera Uploads/sunset_remote.jpg"), "Dropbox Only")
        self.assertEqual(by_path.get("Camera Uploads/sunset_both.jpg"), "Synced")
        self.assertEqual(by_path.get("Camera Uploads/sunset_local.jpg"), "Local Only")

    def test_grok_finding6_large_folder_eviction_handles_zero_file_subfolders_and_preserves_digest(self) -> None:
        fixture = {"remotes": {"dropbox:": {"entries": []}}}
        wrapper, _state_path, _call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        db = IndexDB()
        fc = FolderCacheManager(
            client,
            workers=1,
            ttl_seconds=3600,
            listing_cache=ListingCacheManager(ttl_seconds=1800),
            local_root=None,
            remote="dropbox:",
            index_db=db,
        )
        self.addCleanup(fc.shutdown)

        # Case A: >2000 subfolders and 0 files (count == 0) must still mark arrays_evicted=True
        # and NOT return direct_items=[] as a real empty listing!
        sub_count = fc.LARGE_FOLDER_ARRAY_EVICT_THRESHOLD + 10
        dir_items = [
            {"Name": f"dir_{i:04d}", "Path": f"dir_{i:04d}", "IsDir": True, "Size": 0, "ModTime": "2025-01-01T00:00:00Z"}
            for i in range(sub_count)
        ]
        fc.prime_direct_listing("dropbox:ManyDirs", dir_items)
        rec_view = fc.get("dropbox:ManyDirs")
        self.assertIsNotNone(rec_view)
        assert rec_view is not None
        self.assertTrue(rec_view.get("lightweight"))
        self.assertNotIn("direct_items", rec_view)
        self.assertEqual(len(fc.get_direct_listing("dropbox:ManyDirs") or []), sub_count)

        # Case B: Two distinct large leaf folders compute distinct non-empty subtree_digests!
        from dropbox_browser.foldercache_compute import compute_subtree_digest, parse_direct_listing

        items_a = [{"Name": f"a_{i}.jpg", "Path": f"a_{i}.jpg", "IsDir": False, "Size": 100 + i} for i in range(sub_count)]
        items_b = [{"Name": f"b_{i}.jpg", "Path": f"b_{i}.jpg", "IsDir": False, "Size": 200 + i} for i in range(sub_count)]
        digest_a = compute_subtree_digest(parse_direct_listing(items_a, "dropbox:A").normalized_entries, {}, presence="present", has_internal_ambiguity=False)
        digest_b = compute_subtree_digest(parse_direct_listing(items_b, "dropbox:B").normalized_entries, {}, presence="present", has_internal_ambiguity=False)
        self.assertIsNotNone(digest_a)
        self.assertNotEqual(digest_a, digest_b)

        # Verify DirectoryRecord.recompute_subtree_digest preserves precomputed digest when arrays_evicted=True
        from dropbox_browser.foldercache_state import DirectoryRecord
        dr = DirectoryRecord(remote_path="dropbox:A")
        dr.direct_done = True
        dr.presence = "present"
        dr.arrays_evicted = True
        dr.normalized_entries = []
        dr.precomputed_subtree_digest = digest_a
        self.assertEqual(dr.recompute_subtree_digest(), digest_a)

    def test_grok_finding7_transient_lock_error_does_not_delete_sqlite_index(self) -> None:
        db_path = self.root / "Cache" / "lock_safe.sqlite3"
        db = IndexDB(db_path)
        db.set_cursor("dropbox", "fp1", "root", "", cursor="keep-this-cursor", status="ready")

        def locked_read(_conn):
            raise sqlite3.OperationalError("database is locked")

        with self.assertRaises(sqlite3.OperationalError):
            db._run_read(locked_read)

        # Database and cursor MUST still exist intact!
        self.assertTrue(db_path.exists())
        self.assertEqual((db.get_cursor("dropbox", "fp1", "root", "") or {}).get("cursor"), "keep-this-cursor")
        db.close()

    def test_grok_finding8_cold_folder_bootstrap_and_capped_reset_retries(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {"enabled": True, "page_size": 10},
                    "entries": [
                        {"path": "Camera Uploads/p1.jpg", "type": "file", "content": "one", "id": "id:p1"},
                        {"path": "Camera Uploads/p2.jpg", "type": "file", "content": "two", "id": "id:p2"},
                    ],
                }
            }
        }
        wrapper, _state_path, call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        # Prime capability detection (as startup root sync probe does) without completing root index.
        self.assertTrue(client.backend_changes("dropbox:", cursor_only=True).ok)
        db = IndexDB()
        app = DropboxBrowser(client, "dropbox:", None, index_db=db)
        self.addCleanup(app.shutdown)

        # Cold browse of Camera Uploads before root bootstrap finishes uses folder bootstrap (zero lsjson!).
        calls_before = len(_read_call_log(call_log))
        snap = app.build_browse_snapshot("Camera Uploads", "name", "asc")
        self.assertEqual(snap.listing_source, "sqlite_index")
        self.assertEqual({e["name"] for e in snap.entries}, {"p1.jpg", "p2.jpg"})
        new_calls = _read_call_log(call_log)[calls_before:]
        self.assertTrue(any(c[0] == "backend" and c[1] == "changes" for c in new_calls))
        self.assertFalse(any(c[0] == "lsjson" for c in new_calls))

        # Capped reset retries on bootstrap_dropbox_folder (never infinite loop).
        from dropbox_browser.rclone import BackendChangesResult
        dbx_adapter = app.backend_registry.get("dropbox")
        db.clear_scope("dropbox", dbx_adapter.fingerprint, "folder", "Camera Uploads")
        with patch.object(
            client,
            "backend_changes",
            return_value=BackendChangesResult(ok=True, backend="dropbox", scope="folder", reset=True),
        ):
            res = app.index_sync.bootstrap_dropbox_folder(dbx_adapter, "Camera Uploads")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "reset_loop")

    def test_grok_pass2_finding1_drive_indexed_miss_revalidates_live_for_strict_file_reads(self) -> None:
        fixture = {
            "remotes": {
                "gdrive:": {
                    "backend_changes": {"enabled": True},
                    "entries": [
                        {"path": "Docs/old.txt", "type": "file", "content": "old", "id": "gd-old"},
                    ],
                }
            }
        }
        wrapper, _state_path, call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "gdrive",
                "Backends": {
                    "gdrive": {"Type": "rclone", "Label": "Google Drive", "Root": "gdrive:"},
                },
            },
            rclone=client,
        )
        gd_adapter = registry.get("gdrive")
        db = IndexDB()
        app = DropboxBrowser(client, "gdrive:", None, backend_registry=registry, index_db=db)
        self.addCleanup(app.shutdown)
        self.assertTrue(app.index_sync.bootstrap_root(gd_adapter)["ok"])

        # Upload a brand-new file to Drive AFTER root bootstrap without running a delta poll.
        new_src = self.root / "fresh_drive.txt"
        new_src.write_bytes(b"fresh-drive-bytes")
        client.copy_file_overwrite(new_src, "gdrive:Docs/fresh_drive.txt")

        # Strict /file read (allow_stale_listing=False) must NOT 404 from stale SQLite!
        calls_before = len(_read_call_log(call_log))
        resolved = resolve_read_source(
            app,
            ReadRequestContext(rel_path="Docs/fresh_drive.txt", requested_backend_id="gdrive", allow_stale_listing=False),
        )
        self.assertEqual(resolved.size, len(b"fresh-drive-bytes"))
        new_calls = _read_call_log(call_log)[calls_before:]
        self.assertTrue(any(c[0] == "lsjson" and "--stat" not in c for c in new_calls))

        # Genuinely absent Drive file still returns 404 after live verification.
        with self.assertRaises(BrowserError) as ctx:
            resolve_read_source(
                app,
                ReadRequestContext(rel_path="Docs/truly_absent.txt", requested_backend_id="gdrive", allow_stale_listing=False),
            )
        self.assertEqual(ctx.exception.status, HTTPStatus.NOT_FOUND)

    def test_grok_pass2_finding2_folder_bootstrap_preserves_nested_descendants_from_root_bootstrap(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {"enabled": True, "page_size": 10},
                    "entries": [
                        {"path": "Camera Uploads/p1.jpg", "type": "file", "content": "one", "id": "id:p1"},
                        {"path": "Camera Uploads/Sub/deep.jpg", "type": "file", "content": "deep", "id": "id:deep"},
                    ],
                }
            }
        }
        wrapper, _state_path, _call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        db = IndexDB()
        app = DropboxBrowser(client, "dropbox:", None, index_db=db)
        self.addCleanup(app.shutdown)
        dbx_adapter = app.backend_registry.get("dropbox")

        # Simulate an in-progress root bootstrap that already wrote a nested descendant under Camera Uploads/Sub.
        db.apply_changes_batch(
            "dropbox",
            dbx_adapter.fingerprint,
            backend_kind="dropbox",
            scope="root",
            entries=[
                {"op": "upsert", "path": "Camera Uploads", "name": "Camera Uploads", "is_dir": True, "size": 0},
                {"op": "upsert", "path": "Camera Uploads/Sub", "name": "Sub", "is_dir": True, "size": 0},
                {"op": "upsert", "path": "Camera Uploads/Sub/deep.jpg", "name": "deep.jpg", "is_dir": False, "size": 4, "id": "id:deep"},
            ],
            cursor="dbx-boot:1:0",
            has_more=True,
            status="bootstrapping",
        )

        # Now cold browse runs non-recursive folder bootstrap on Camera Uploads.
        res = app.index_sync.bootstrap_dropbox_folder(dbx_adapter, "Camera Uploads")
        self.assertTrue(res["ok"])

        # Direct children are indexed AND the nested descendant written by root bootstrap MUST still be intact!
        self.assertEqual(db.lookup_entry("dropbox", dbx_adapter.fingerprint, "Camera Uploads/p1.jpg")[0], "ok")
        self.assertEqual(db.lookup_entry("dropbox", dbx_adapter.fingerprint, "Camera Uploads/Sub/deep.jpg")[0], "ok")

    def test_grok_pass2_finding3_multi_backend_nested_browse_retries_stale_sqlite_ancestor(self) -> None:
        fixture = {
            "remotes": {
                "dropbox:": {
                    "backend_changes": {"enabled": True},
                    "entries": [
                        {"path": "Existing/a.txt", "type": "file", "content": "a"},
                    ],
                },
                "gdrive:": {
                    "backend_changes": {"enabled": True},
                    "entries": [
                        {"path": "Existing/a.txt", "type": "file", "content": "a"},
                    ],
                },
            }
        }
        wrapper, _state_path, _call_log = _make_fake_rclone_wrapper(self.root, fixture)
        client = RcloneClient(wrapper, None, log_commands=False)
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                    "gdrive": {"Type": "rclone", "Label": "Google Drive", "Root": "gdrive:"},
                },
            },
            rclone=client,
        )
        db = IndexDB()
        app = DropboxBrowser(client, "dropbox:", None, backend_registry=registry, index_db=db)
        self.addCleanup(app.shutdown)
        self.assertTrue(app.index_sync.bootstrap_root(registry.get("dropbox"))["ok"])
        self.assertTrue(app.index_sync.bootstrap_root(registry.get("gdrive"))["ok"])

        # Create a brand-new nested folder & file on Dropbox AFTER root index is ready (without polling delta).
        new_file = self.root / "nested_new.txt"
        new_file.write_bytes(b"nested-ok")
        client.copy_file_overwrite(new_file, "dropbox:BrandNew/SubDir/nested_new.txt")

        # Multi-backend browse (no force_refresh) must find BrandNew/SubDir via live ancestor retry, not ancestor_missing!
        snap = app.build_browse_snapshot("BrandNew/SubDir", "name", "asc", backend_id="dropbox", force_refresh=False)
        self.assertIn("nested_new.txt", {e["name"] for e in snap.entries})
        self.assertEqual((snap.backend_states or {}).get("dropbox", {}).get("presence"), "present")

    def test_drive_delta_and_patch_reconcile_synthetic_exact_placeholder(self) -> None:
        """Post-sync patch_entry without remote_id inserts exact:<rel_path>.
        When the Drive delta poll (or a subsequent patch_entry with remote_id)
        delivers the authoritative id:<remote_id> row, the empty-remote_id
        placeholder must be removed so the file is not treated as ambiguous."""
        db = IndexDB()
        bid = "gdrive"
        fp = "fp-gd"
        db.apply_changes_batch(
            bid,
            fp,
            backend_kind="drive",
            scope="root",
            root_id="root-1",
            entries=[
                {"op": "upsert", "id": "dir-1", "parent_id": "root-1", "path": "", "name": "Camera Uploads", "is_dir": True, "size": 0},
            ],
            cursor="1",
            status="ready",
        )
        # 1. Batch sync writes synthetic placeholder (no remote_id) for two files.
        for fname in ("photo_a.jpg", "photo_b.jpg"):
            db.patch_entry(
                bid,
                fp,
                f"Camera Uploads/{fname}",
                {"Name": fname, "Path": fname, "IsDir": False, "Size": 100},
                case_sensitive=True,
                backend_kind="drive",
            )
        # 2. Drive delta arrives out-of-order (parent_id only, resolved in _resolve_drive_paths_in_tx)
        #    for photo_a.jpg, and with explicit path for photo_b.jpg.
        db.apply_changes_batch(
            bid,
            fp,
            backend_kind="drive",
            scope="root",
            root_id="root-1",
            entries=[
                {
                    "op": "upsert",
                    "id": "file-a",
                    "parent_id": "dir-1",
                    "path": "",
                    "name": "photo_a.jpg",
                    "is_dir": False,
                    "size": 100,
                },
                {
                    "op": "upsert",
                    "id": "file-b",
                    "parent_id": "dir-1",
                    "path": "Camera Uploads/photo_b.jpg",
                    "name": "photo_b.jpg",
                    "is_dir": False,
                    "size": 100,
                },
            ],
            cursor="2",
            status="ready",
        )
        # 3. Also test patch_entry with remote_id replacing an existing exact: placeholder.
        db.patch_entry(
            bid,
            fp,
            "Camera Uploads/photo_c.jpg",
            {"Name": "photo_c.jpg", "Path": "photo_c.jpg", "IsDir": False, "Size": 200},
            case_sensitive=True,
            backend_kind="drive",
        )
        db.patch_entry(
            bid,
            fp,
            "Camera Uploads/photo_c.jpg",
            {"ID": "file-c", "Name": "photo_c.jpg", "Path": "photo_c.jpg", "IsDir": False, "Size": 200},
            case_sensitive=True,
            backend_kind="drive",
        )
        # 4. Real duplicate (two distinct non-empty remote_ids) must STILL be preserved!
        db.apply_changes_batch(
            bid,
            fp,
            backend_kind="drive",
            scope="root",
            root_id="root-1",
            entries=[
                {"op": "upsert", "id": "dup-1", "parent_id": "dir-1", "path": "", "name": "real_dup.jpg", "is_dir": False, "size": 50},
                {"op": "upsert", "id": "dup-2", "parent_id": "dir-1", "path": "", "name": "real_dup.jpg", "is_dir": False, "size": 50},
            ],
            cursor="3",
            status="ready",
        )

        items = db.list_children(bid, fp, "Camera Uploads", case_sensitive=True, backend_kind="drive")
        by_name: dict[str, list[dict[str, object]]] = {}
        for it in items:
            by_name.setdefault(str(it["Name"]), []).append(it)
        self.assertEqual(len(by_name["photo_a.jpg"]), 1, by_name["photo_a.jpg"])
        self.assertEqual(by_name["photo_a.jpg"][0]["ID"], "file-a")
        self.assertEqual(len(by_name["photo_b.jpg"]), 1, by_name["photo_b.jpg"])
        self.assertEqual(by_name["photo_b.jpg"][0]["ID"], "file-b")
        self.assertEqual(len(by_name["photo_c.jpg"]), 1, by_name["photo_c.jpg"])
        self.assertEqual(by_name["photo_c.jpg"][0]["ID"], "file-c")
        self.assertEqual(len(by_name["real_dup.jpg"]), 2, by_name["real_dup.jpg"])

    def test_reader_connections_do_not_leak_across_exited_threads(self) -> None:
        db_path = self.root / "Cache" / "fd_leak_test.sqlite3"
        db = IndexDB(db_path)
        self.addCleanup(db.close)
        db.set_cursor("dropbox", "fp1", "root", "", cursor="c1", status="ready")

        errors: list[BaseException] = []

        def _read_once() -> None:
            try:
                res = db.get_cursor("dropbox", "fp1", "root", "")
                if (res or {}).get("cursor") != "c1":
                    raise AssertionError(f"unexpected cursor payload: {res!r}")
            except BaseException as exc:
                errors.append(exc)

        for _ in range(40):
            t = threading.Thread(target=_read_once)
            t.start()
            t.join(timeout=5)
            self.assertFalse(t.is_alive())

        self.assertEqual(errors, [])
        # Today _connections retains every exited thread's reader (41 total).
        # With bounded idle pooling it must stay well below the thread count.
        self.assertLessEqual(len(db._connections), 17, f"leaked sqlite connections: {len(db._connections)}")

        # Concurrent reads after recovery / close must not return stale closed connections.
        db._recover_corrupt_db()
        db.set_cursor("dropbox", "fp1", "root", "", cursor="c2", status="ready")
        barrier = threading.Barrier(8)
        concurrent_errors: list[BaseException] = []

        def _concurrent_reads() -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(10):
                    row = db.get_cursor("dropbox", "fp1", "root", "")
                    if (row or {}).get("cursor") != "c2":
                        raise AssertionError(f"unexpected cursor after recovery: {row!r}")
            except BaseException as exc:
                concurrent_errors.append(exc)

        threads = [threading.Thread(target=_concurrent_reads) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            self.assertFalse(t.is_alive())

        self.assertEqual(concurrent_errors, [])
        self.assertLessEqual(len(db._connections), 17)
        db.close()
        self.assertEqual(len(db._connections), 0)


if __name__ == "__main__":
    unittest.main()
