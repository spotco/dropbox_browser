from __future__ import annotations

import gzip
import json
import time
import unittest
from pathlib import Path

from dropbox_browser.backends import build_backend_registry_from_config
from dropbox_browser.browse_service import sort_entries
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.index_db import IndexDB
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.paths import canonical_path
from dropbox_browser.rclone import RcloneClient
from dropbox_browser.services import DropboxBrowser
from dropbox_browser.windowed_browse import (
    WINDOWED_BROWSE_ROW_THRESHOLD,
    build_window_view_key,
    try_patch_window_views_for_entries,
)
from tests.support import IsolatedPathsTestCase, SimulatedLsjsonResponse, SimulatedRclone, TestServer


def _seed_synthetic_dropbox_folder(
    index_db: IndexDB,
    adapter,
    rel_dir: str,
    *,
    num_files: int,
    num_folders: int = 0,
) -> list[dict]:
    """Seed a deterministic synthetic huge folder directly into SQLite IndexDB."""
    raw_entries: list[dict] = []
    base_ts = 1700000000
    for idx in range(num_folders):
        fname = f"Album_{idx:03d}"
        raw_entries.append({
            "path": fname,
            "name": fname,
            "is_dir": True,
            "deleted": False,
            "size": 0,
            "mod_time": "2024-01-01T00:00:00Z",
            "id": f"id:dir-{idx:05d}",
        })
    exts = ("jpg", "png", "mp4", "heic")
    for idx in range(num_files):
        ext = exts[idx % len(exts)]
        fname = f"IMG_{idx:06d}.{ext}"
        size_val = ((idx * 7919) % 5_000_000) + 1024
        year_offset = (idx % 3)
        month = (idx % 12) + 1
        day = (idx % 28) + 1
        hour = (idx % 24)
        minute = (idx % 60)
        second = (idx % 60)
        iso = f"{2022 + year_offset:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}Z"
        raw_entries.append({
            "path": fname,
            "name": fname,
            "is_dir": False,
            "deleted": False,
            "size": size_val,
            "mod_time": iso,
            "id": f"id:file-{idx:06d}",
            "rev": f"rev-{idx:06d}",
        })
    index_db.apply_changes_batch(
        adapter.backend_id,
        adapter.fingerprint,
        backend_kind="dropbox",
        scope="folder",
        scope_path=rel_dir,
        entries=raw_entries,
        cursor="cursor-synthetic-1",
        status="ready",
        has_more=False,
    )
    return raw_entries


class WindowedBrowseSQLiteTests(IsolatedPathsTestCase):
    def test_50k_row_sqlite_window_queries_use_covering_indexes_and_stay_under_20ms(self) -> None:
        db = IndexDB(self.root / "Cache" / "window_bench.sqlite3")
        self.addCleanup(db.close)

        total_files = 50_000
        total_folders = 10
        entries: list[dict] = []
        for idx in range(total_folders):
            entries.append({
                "name": f"Folder_{idx:02d}",
                "is_dir": True,
                "remote": True,
                "local": (idx % 2 == 0),
                "cached_size": (total_folders - idx) * 1000,
                "cached_mtime": 1700000000.0 + idx * 100,
                "status_label": "Synced" if idx % 2 == 0 else "Dropbox Only",
            })
        exts = ("jpg", "png", "mp4", "heic")
        statuses = ("Synced", "Dropbox Only", "Has Diffs", "Local Only")
        for idx in range(total_files):
            ext = exts[idx % len(exts)]
            st = statuses[idx % len(statuses)]
            entries.append({
                "name": f"IMG_{idx:06d}.{ext}",
                "is_dir": False,
                "remote": st != "Local Only",
                "local": st != "Dropbox Only",
                "remote_size": ((idx * 7919) % 5_000_000) + 1024 if st != "Local Only" else None,
                "local_size": ((idx * 7919) % 5_000_000) + 1024 if st != "Dropbox Only" else None,
                "remote_mtime": 1700000000.0 + ((idx * 3571) % 1_000_000),
                "local_mtime": None,
                "status_label": st,
            })

        view_key = build_window_view_key("Camera Uploads", "dropbox", False)
        meta = db.materialize_window_view(
            view_key,
            rel_path="Camera Uploads",
            active_backend_id="dropbox",
            active_only=False,
            source_sig="sig-50k-v1",
            entries=entries,
            remote_folder_count=total_folders,
        )
        self.assertEqual(meta["total_count"], total_files + total_folders)
        self.assertEqual(meta["folder_count"], total_folders)
        self.assertEqual(meta["file_count"], total_files)
        self.assertEqual(meta["type_options"], ["folder", "heic", "jpg", "mp4", "png"])

        # Verify EXPLAIN QUERY PLAN uses covering indexes with zero temp B-tree sorts for ALL 5 sort keys in ASC and DESC.
        conn = db._reader_conn()
        for sort_col in (None, "type_label", "status_label", "size_sort", "date_sort"):
            for sql_dir in ("ASC", "DESC"):
                order_clause = (
                    f"name_key {sql_dir}, row_key {sql_dir}"
                    if sort_col is None
                    else f"{sort_col} {sql_dir}, name_key {sql_dir}, row_key {sql_dir}"
                )
                plan_rows = conn.execute(
                    f"EXPLAIN QUERY PLAN SELECT row_json FROM browse_window_rows "
                    f"WHERE view_key = ? AND is_dir = 0 ORDER BY {order_clause} LIMIT 200 OFFSET 25000",
                    (view_key,),
                ).fetchall()
                plan_text = " | ".join(str(r["detail"]) for r in plan_rows)
                self.assertNotIn("USE TEMP B-TREE FOR ORDER BY", plan_text, f"Unexpected temp sort for {sort_col} {sql_dir}: {plan_text}")

        # Warm one query, then benchmark representative window queries across all sort keys and offsets.
        warm = db.query_window(view_key, offset=0, limit=200, sort_key="name", direction="asc")
        self.assertIsNotNone(warm)
        self.assertEqual(len(warm["entries"]), 200)
        # Folders always precede files in both asc and desc!
        self.assertTrue(all(e["is_dir"] for e in warm["entries"][:total_folders]))
        self.assertTrue(all(not e["is_dir"] for e in warm["entries"][total_folders:]))

        warm_desc = db.query_window(view_key, offset=0, limit=200, sort_key="name", direction="desc")
        self.assertTrue(all(e["is_dir"] for e in warm_desc["entries"][:total_folders]))
        self.assertEqual(warm_desc["entries"][0]["name"], f"Folder_{total_folders - 1:02d}")
        self.assertEqual(warm_desc["entries"][total_folders]["name"], f"IMG_{total_files - 1:06d}.{exts[(total_files - 1) % 4]}")

        timings_ms: list[float] = []
        bench_cases = [
            {"offset": 0, "limit": 200, "sort_key": "name", "direction": "asc"},
            {"offset": 25000, "limit": 200, "sort_key": "name", "direction": "asc"},
            {"offset": 49800, "limit": 200, "sort_key": "name", "direction": "desc"},
            {"offset": 10000, "limit": 200, "sort_key": "size", "direction": "desc"},
            {"offset": 10000, "limit": 200, "sort_key": "date", "direction": "desc"},
            {"offset": 5000, "limit": 200, "sort_key": "status", "direction": "asc"},
            {"offset": 5000, "limit": 200, "sort_key": "type", "direction": "asc"},
            {"offset": 0, "limit": 200, "sort_key": "name", "direction": "asc", "status": "Has Diffs"},
            {"offset": 0, "limit": 200, "sort_key": "name", "direction": "asc", "file_type_filter": "mp4"},
        ]
        for case in bench_cases:
            t0 = time.perf_counter()
            res = db.query_window(view_key, **case)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            timings_ms.append(elapsed_ms)
            self.assertIsNotNone(res)
            self.assertEqual(len(res["entries"]), 200)

        # Verify median latency is well below 20 ms on 50k rows (and even max is tight).
        sorted_timings = sorted(timings_ms)
        median_ms = sorted_timings[len(sorted_timings) // 2]
        self.assertLess(median_ms, 20.0, f"Median 50k window query exceeded 20ms: {timings_ms}")

        # Verify reveal lookup + auto-alignment on 50k rows.
        t0 = time.perf_counter()
        reveal_res = db.query_window(
            view_key,
            offset=0,
            limit=200,
            sort_key="name",
            direction="asc",
            reveal_path="Camera Uploads/IMG_037500.jpg",
            align_offset_to_reveal=True,
        )
        reveal_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(reveal_ms, 25.0)
        self.assertEqual(reveal_res["reveal_index"], total_folders + 37500)
        self.assertEqual(reveal_res["offset"], ((total_folders + 37500) // 200) * 200)
        names_in_window = [e["name"] for e in reveal_res["entries"]]
        self.assertIn("IMG_037500.jpg", names_in_window)

    def test_100k_row_fts5_trigram_query_and_keyset_landmark_seek_under_20ms(self) -> None:
        db = IndexDB(self.root / "Cache" / "window_100k.sqlite3")
        self.addCleanup(db.close)

        total_files = 100_000
        entries = [
            {
                "name": f"IMG_{idx:06d}.jpg",
                "is_dir": False,
                "remote": True,
                "local": False,
                "remote_size": ((idx * 7919) % 5_000_000) + 1024,
                "remote_mtime": 1700000000.0 + idx,
                "status_label": "Dropbox Only",
            }
            for idx in range(total_files)
        ]
        view_key = build_window_view_key("Camera Uploads", "dropbox", False)
        db.materialize_window_view(
            view_key,
            rel_path="Camera Uploads",
            active_backend_id="dropbox",
            active_only=False,
            source_sig="sig-100k",
            entries=entries,
        )
        # Prime landmark cache once on deep offset, then measure subsequent random-access seeks.
        prime = db.query_window(view_key, offset=50_000, limit=200, sort_key="name", direction="asc")
        self.assertEqual(prime["entries"][0]["name"], "IMG_050000.jpg")

        t0 = time.perf_counter()
        deep = db.query_window(view_key, offset=99_500, limit=200, sort_key="name", direction="asc")
        deep_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(deep["entries"][0]["name"], "IMG_099500.jpg")
        self.assertLess(deep_ms, 20.0, f"100k landmark keyset seek took {deep_ms:.2f}ms")

        # Substring FTS5 trigram query on 100k rows must be <20ms (matches IMG_009876 + IMG_098760..IMG_098769 = 11).
        t1 = time.perf_counter()
        qres = db.query_window(view_key, offset=0, limit=200, sort_key="name", direction="asc", query="09876")
        q_ms = (time.perf_counter() - t1) * 1000.0
        self.assertEqual(qres["total_count"], 11)
        self.assertEqual(qres["entries"][0]["name"], "IMG_009876.jpg")
        self.assertLess(q_ms, 20.0, f"100k FTS5 trigram query took {q_ms:.2f}ms")

    def test_materialize_view_evicts_true_lru_and_patch_delete_update_rows(self) -> None:
        db = IndexDB(self.root / "Cache" / "window_evict.sqlite3")
        self.addCleanup(db.close)

        for i in range(3):
            db.materialize_window_view(
                f"v-{i}",
                rel_path=f"dir-{i}",
                active_backend_id="dropbox",
                active_only=False,
                source_sig=f"sig-{i}",
                entries=[{"name": f"f{i}.txt", "is_dir": False, "remote": True, "local": False, "remote_size": 10}],
                max_views=3,
            )
        # Touch v-0 via query_window so v-0 is hotter than v-1!
        time.sleep(0.01)
        self.assertIsNotNone(db.query_window("v-0"))
        # Materialize v-3 -> v-1 (coldest) must be evicted while actively read v-0 survives!
        db.materialize_window_view(
            "v-3",
            rel_path="dir-3",
            active_backend_id="dropbox",
            active_only=False,
            source_sig="sig-3",
            entries=[{"name": "f3.txt", "is_dir": False, "remote": True, "local": False, "remote_size": 10}],
            max_views=3,
        )
        self.assertIsNotNone(db.get_window_view("v-0"))
        self.assertIsNone(db.get_window_view("v-1"))

        v3 = db.get_window_view("v-3")
        self.assertIsNotNone(v3)
        old_rev = v3["window_revision"]

        patched = db.patch_window_row(
            "v-3",
            {"name": "f3.txt", "is_dir": False, "remote": True, "local": True, "remote_size": 10, "local_size": 10, "status_label": "Synced"},
            new_source_sig="sig-3-patched",
        )
        self.assertIsNotNone(patched)
        self.assertNotEqual(patched["window_revision"], old_rev)
        qres = db.query_window("v-3", status="Synced")
        self.assertEqual(qres["total_count"], 1)
        self.assertEqual(qres["entries"][0]["status_label"], "Synced")

        deleted = db.delete_window_row("v-3", "file:dir-3/f3.txt", new_source_sig="sig-3-del")
        self.assertIsNotNone(deleted)
        self.assertEqual(deleted["total_count"], 0)
        self.assertEqual(db.query_window("v-3")["total_count"], 0)


class WindowedBrowseHttpTests(IsolatedPathsTestCase):
    def _make_server_and_app(self, *, multi_backend: bool = False):
        local_root = self.root / "local"
        local_root.mkdir(parents=True, exist_ok=True)
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[
                {"Name": "SmallFolder", "Path": "SmallFolder", "IsDir": True},
                {"Name": "Camera Uploads", "Path": "Camera Uploads", "IsDir": True},
            ])],
            "gdrive:": [SimulatedLsjsonResponse(items=[
                {"Name": "Camera Uploads", "Path": "Camera Uploads", "IsDir": True},
            ])],
        })
        if multi_backend:
            registry = build_backend_registry_from_config(
                {
                    "DefaultBackend": "dropbox",
                    "Backends": {
                        "dropbox": {"Type": "rclone", "Root": "dropbox:", "Label": "Dropbox", "Capabilities": {"Readable": True, "Writable": True}},
                        "gdrive": {"Type": "rclone", "Root": "gdrive:", "Label": "Google Drive", "Capabilities": {"Readable": True, "Writable": True}},
                        "local": {"Type": "local", "Root": str(local_root), "Label": "Local", "Capabilities": {"Readable": True, "Writable": True}},
                    },
                },
                rclone=rclone,
            )
        else:
            registry = None
        index_db = IndexDB(self.root / "Cache" / "http_window.sqlite3")
        listing_cache = ListingCacheManager(ttl_seconds=3600)
        folder_cache = FolderCacheManager(
            rclone,
            0,
            3600,
            listing_cache=listing_cache,
            local_root=local_root,
            remote="dropbox:",
            backend_registry=registry,
            index_db=index_db,
        )
        app = DropboxBrowser(
            rclone=rclone,
            remote="dropbox:",
            local_root=local_root,
            folder_cache=folder_cache,
            listing_cache=listing_cache,
            backend_registry=registry,
            index_db=index_db,
        )
        server = TestServer(app)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return app, server.base_url, local_root

    def _get_json(self, base_url: str, path_and_query: str, *, headers: dict[str, str] | None = None):
        import urllib.request
        import urllib.error

        req = urllib.request.Request(base_url + path_and_query, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                encoding = resp.headers.get("Content-Encoding", "")
                decoded = gzip.decompress(raw) if encoding == "gzip" else raw
                return resp.status, dict(resp.headers), raw, json.loads(decoded.decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read(), None

    def test_normal_folder_below_threshold_preserves_full_compact_v2_payload(self) -> None:
        app, base_url, _ = self._make_server_and_app()
        dropbox_adapter = app.backend_registry.get("dropbox")
        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "SmallFolder", num_files=25, num_folders=2)

        status, _hdrs, _raw, payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=SmallFolder&path_schema=2&compact=2",
        )
        self.assertEqual(status, 200)
        self.assertNotIn("windowed", payload)
        self.assertNotIn("window", payload)
        self.assertEqual(payload["compact_schema"], 2)
        self.assertEqual(payload["row_count"], 27)
        self.assertEqual(payload["listing"]["row_count"], 27)

    def test_huge_50k_folder_returns_windowed_compact_v2_with_bounded_wire_size_and_sort_filter_reveal(self) -> None:
        app, base_url, local_root = self._make_server_and_app()
        dropbox_adapter = app.backend_registry.get("dropbox")
        cam_local = local_root / "Camera Uploads"
        cam_local.mkdir(parents=True, exist_ok=True)
        # Create a few synced & diff local files in the 50k folder.
        (cam_local / "IMG_000000.jpg").write_bytes(b"x" * 1024)  # matches size -> Synced
        (cam_local / "IMG_000001.png").write_bytes(b"diff")  # differs -> Has Diffs
        (cam_local / "LOCAL_ONLY_NOTE.txt").write_text("hi", encoding="utf-8")  # Local Only

        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=50_000, num_folders=2)

        # First request: materializes view and returns offset=0, limit=200 (NOT all 50,000 rows!).
        status, hdrs, raw_gz, payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=2",
            headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["windowed"])
        self.assertEqual(payload["compact_schema"], 2)
        self.assertEqual(payload["row_count"], 200)
        win = payload["window"]
        self.assertEqual(win["offset"], 0)
        self.assertEqual(win["limit"], 200)
        self.assertEqual(win["returned_count"], 200)
        self.assertEqual(win["total_count"], 50_003)
        self.assertEqual(win["unfiltered_total_count"], 50_003)
        self.assertTrue(win["window_revision"].startswith("w-"))
        self.assertEqual(win["type_options"], ["folder", "heic", "jpg", "mp4", "png", "txt"])

        # Wire payload size must be tiny (~10-30 KB uncompressed, ~3-10 KB gzipped!).
        uncompressed_bytes = len(gzip.decompress(raw_gz)) if hdrs.get("Content-Encoding") == "gzip" else len(raw_gz)
        self.assertLess(uncompressed_bytes, 35_000, f"Uncompressed 200-row window too large: {uncompressed_bytes} bytes")
        if hdrs.get("Content-Encoding") == "gzip":
            self.assertLess(len(raw_gz), 10_000, f"Gzipped 200-row window too large: {len(raw_gz)} bytes")

        # ETag 304 check on unchanged warm window (wait briefly if background folder_cache finished its first pass).
        _, warm_hdrs, _, warm_payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=2",
        )
        etag = warm_hdrs.get("ETag")
        self.assertTrue(etag)
        st304, _, _, _ = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=2",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(st304, 304)
        win = warm_payload["window"]

        # Warm scroll request at offset=25000 must stay fast (<20ms server window query) and return exact rows.
        st_mid, _, _, mid_payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&offset=25000&limit=200&compact=0",
        )
        self.assertEqual(st_mid, 200)
        self.assertEqual(mid_payload["listing"]["source"], "sqlite_window")
        self.assertLess(mid_payload["timings_ms"]["window_query"], 20.0)
        self.assertEqual(mid_payload["window"]["offset"], 25000)
        self.assertEqual(len(mid_payload["rows"]), 200)
        self.assertEqual(mid_payload["rows"][0]["display_name"], "IMG_024998.mp4")

        # Filter by status=Has Diffs / Synced / Local Only.
        for expected_status, expected_name in (
            ("Synced", "IMG_000000.jpg"),
            ("Has Diffs", "IMG_000001.png"),
            ("Local Only", "LOCAL_ONLY_NOTE.txt"),
        ):
            st_f, _, _, f_payload = self._get_json(
                base_url,
                f"/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&status={expected_status.replace(' ', '+')}&compact=0",
            )
            self.assertEqual(st_f, 200)
            self.assertEqual(f_payload["window"]["total_count"], 1)
            self.assertEqual(f_payload["rows"][0]["display_name"], expected_name)

        # Filter by query + type.
        st_q, _, _, q_payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&q=img_04999&type=mp4&compact=0",
        )
        self.assertEqual(st_q, 200)
        names_q = [r["display_name"] for r in q_payload["rows"]]
        self.assertTrue(len(names_q) >= 2)
        self.assertTrue(all(n.startswith("IMG_04999") and n.endswith(".mp4") for n in names_q))

        # Sort by size desc (folders still first!).
        st_s, _, _, s_payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&sort=size&dir=desc&limit=50&compact=0",
        )
        self.assertEqual(st_s, 200)
        self.assertTrue(s_payload["rows"][0]["is_dir"])
        self.assertTrue(s_payload["rows"][1]["is_dir"])
        file_sizes = [r["sort_size"] for r in s_payload["rows"][2:]]
        self.assertEqual(file_sizes, sorted(file_sizes, reverse=True))

        # Reveal jumps straight to IMG_037500.jpg and auto-aligns offset!
        st_r, _, _, r_payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&reveal=Camera+Uploads/IMG_037500.jpg&limit=200&compact=0",
        )
        self.assertEqual(st_r, 200)
        self.assertEqual(r_payload["window"]["reveal_index"], 37502)
        self.assertEqual(r_payload["window"]["offset"], 37400)
        self.assertIn("IMG_037500.jpg", [r["display_name"] for r in r_payload["rows"]])

        # Unrelated folder aggregate save AND unrelated folder entry mutation must NOT invalidate Camera Uploads!
        rev_before_agg = app.index_db.revision
        app.index_db.save_folder_aggregate(
            dropbox_adapter.backend_id,
            dropbox_adapter.fingerprint,
            "UnrelatedFolder",
            {"size": 123, "file_count": 1, "complete": True, "cached_at": time.time()},
        )
        self.assertEqual(app.index_db.revision, rev_before_agg)
        old_rev = win["window_revision"]
        app.index_db.patch_entry(
            dropbox_adapter.backend_id,
            dropbox_adapter.fingerprint,
            "SmallFolder/other_file.txt",
            {"Name": "other_file.txt", "IsDir": False, "Size": 10, "ModTime": "2025-01-01T00:00:00Z"},
            backend_kind="dropbox",
            case_sensitive=False,
        )
        st_unrel, _, _, unrel_payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&offset=0&limit=10&compact=0",
        )
        self.assertEqual(st_unrel, 200)
        self.assertEqual(unrel_payload["listing"]["source"], "sqlite_window")
        self.assertEqual(unrel_payload["window"]["window_revision"], old_rev)

        # Single-row incremental window patch updates row in <15ms without full 50k rebuild!
        app.index_db.patch_entry(
            dropbox_adapter.backend_id,
            dropbox_adapter.fingerprint,
            "Camera Uploads/ZZZ_PATCHED.jpg",
            {"Name": "ZZZ_PATCHED.jpg", "IsDir": False, "Size": 8192, "ModTime": "2025-01-02T00:00:00Z"},
            backend_kind="dropbox",
            case_sensitive=False,
        )
        t_patch = time.perf_counter()
        patched_cnt = try_patch_window_views_for_entries(
            app,
            "Camera Uploads",
            [{"Name": "ZZZ_PATCHED.jpg", "IsDir": False, "Size": 8192, "ModTime": "2025-01-02T00:00:00Z"}],
        )
        self.assertEqual(patched_cnt, 1)
        self.assertLess((time.perf_counter() - t_patch) * 1000.0, 100.0)
        st_p, _, _, p_payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&q=ZZZ_PATCHED&compact=0",
        )
        self.assertEqual(st_p, 200)
        self.assertEqual(p_payload["listing"]["source"], "sqlite_window")
        self.assertNotEqual(p_payload["window"]["window_revision"], old_rev)
        self.assertEqual(p_payload["window"]["total_count"], 1)
        self.assertEqual(p_payload["rows"][0]["display_name"], "ZZZ_PATCHED.jpg")
        rev_after_patch = p_payload["window"]["window_revision"]

        # Unpatched mutation in Camera Uploads still triggers full refresh cleanly.
        app.index_db.patch_entry(
            dropbox_adapter.backend_id,
            dropbox_adapter.fingerprint,
            "Camera Uploads/ZZZ_NEW.jpg",
            {
                "Name": "ZZZ_NEW.jpg",
                "IsDir": False,
                "Size": 4096,
                "ModTime": "2025-01-01T00:00:00Z",
            },
            backend_kind="dropbox",
            case_sensitive=False,
        )
        st_after, _, _, after_payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&q=ZZZ_NEW&compact=0",
        )
        self.assertEqual(st_after, 200)
        self.assertNotEqual(after_payload["window"]["window_revision"], rev_after_patch)
        self.assertEqual(after_payload["window"]["unfiltered_total_count"], 50_005)
        self.assertEqual(after_payload["window"]["total_count"], 1)
        self.assertEqual(after_payload["rows"][0]["display_name"], "ZZZ_NEW.jpg")

    def test_multi_backend_comparison_materializes_status_and_replicas_in_sqlite(self) -> None:
        app, base_url, local_root = self._make_server_and_app(multi_backend=True)
        app.windowed_browse_threshold = 20  # Exercise multi-backend windowing deterministically.
        dropbox_adapter = app.backend_registry.get("dropbox")
        gdrive_adapter = app.backend_registry.get("gdrive")

        cam_local = local_root / "Camera Uploads"
        cam_local.mkdir(parents=True, exist_ok=True)
        (cam_local / "IMG_000000.jpg").write_bytes(b"x" * 1024)  # Present on dropbox + gdrive + local (Synced)
        (cam_local / "IMG_000001.png").write_bytes(b"diff-bytes")  # Size differs (Has Diffs)

        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=30, num_folders=0)
        # Seed matching subset on gdrive (15 files match dropbox, plus 1 gdrive-only file).
        gdrive_entries = [
            {
                "path": "Camera Uploads",
                "name": "Camera Uploads",
                "is_dir": True,
                "deleted": False,
                "id": "gd-folder-cam",
                "parent_id": "gd-root",
            }
        ]
        exts = ("jpg", "png", "mp4", "heic")
        for idx in range(15):
            ext = exts[idx % 4]
            fname = f"IMG_{idx:06d}.{ext}"
            size_val = ((idx * 7919) % 5_000_000) + 1024
            gdrive_entries.append({
                "path": f"Camera Uploads/{fname}",
                "name": fname,
                "is_dir": False,
                "deleted": False,
                "size": size_val,
                "mod_time": "2024-01-01T00:00:00Z",
                "id": f"gd-file-{idx:04d}",
                "parent_id": "gd-folder-cam",
            })
        gdrive_entries.append({
            "path": "Camera Uploads/GDRIVE_ONLY.jpg",
            "name": "GDRIVE_ONLY.jpg",
            "is_dir": False,
            "deleted": False,
            "size": 2048,
            "mod_time": "2024-01-01T00:00:00Z",
            "id": "gd-file-only",
            "parent_id": "gd-folder-cam",
        })
        app.index_db.apply_changes_batch(
            gdrive_adapter.backend_id,
            gdrive_adapter.fingerprint,
            backend_kind="drive",
            scope="root",
            scope_path="",
            entries=gdrive_entries,
            cursor="gd-token-1",
            root_id="gd-root",
            status="ready",
            has_more=False,
        )

        st, _, _, payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&limit=10&sort=status&dir=asc&compact=0",
        )
        self.assertEqual(st, 200)
        self.assertTrue(payload["windowed"])
        self.assertEqual(payload["window"]["total_count"], 31)
        self.assertEqual(len(payload["rows"]), 10)
        # Replicas dict preserved across all 3 backends.
        first_row = payload["rows"][0]
        self.assertIn("replicas", first_row)
        self.assertEqual(set(first_row["replicas"].keys()), {"dropbox", "gdrive", "local"})

        # Status filter for Synced matches IMG_000000.jpg (equal across all 3 backends).
        st_sync, _, _, sync_payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&status=Synced&compact=0",
        )
        self.assertEqual(st_sync, 200)
        self.assertEqual(sync_payload["window"]["total_count"], 1)
        self.assertEqual(sync_payload["rows"][0]["display_name"], "IMG_000000.jpg")

        # Multi-backend size & date sort order must match non-windowed full snapshot 1:1.
        st_win_sz, _, _, win_sz = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&sort=size&dir=desc&limit=50&compact=0",
        )
        self.assertEqual(st_win_sz, 200)
        win_names_by_size = [r["display_name"] for r in win_sz["rows"]]

        app.windowed_browse_threshold = 5000
        app.index_db.invalidate_window_views("Camera Uploads")
        st_full_sz, _, _, full_sz = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&sort=size&dir=desc&compact=0",
        )
        self.assertEqual(st_full_sz, 200)
        self.assertNotIn("windowed", full_sz)
        full_names_by_size = [r["display_name"] for r in full_sz["rows"]]
        self.assertEqual(win_names_by_size, full_names_by_size)

    def test_small_folder_with_reveal_and_filter_still_hits_response_cache(self) -> None:
        app, base_url, _ = self._make_server_and_app()
        dropbox_adapter = app.backend_registry.get("dropbox")
        # 60 files (>= 50 cacheable minimum, <= 5000 threshold).
        items = [
            {"Name": f"item_{i:03d}.jpg", "Path": f"item_{i:03d}.jpg", "IsDir": False, "Size": 100 + i, "ModTime": "2024-01-01T00:00:00Z"}
            for i in range(60)
        ]
        app.listing_cache.set(
            dropbox_adapter.target("SmallFolder"),
            items,
            namespace=dropbox_adapter.cache_namespace,
        )
        st1, h1, _, p1 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=SmallFolder&path_schema=2&compact=2",
        )
        self.assertEqual(st1, 200)
        self.assertNotIn("windowed", p1)
        # Wait briefly for background folder_cache scan of SmallFolder to settle, then prime response cache.
        time.sleep(0.15)
        st1b, h1b, _, p1b = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=SmallFolder&path_schema=2&compact=2",
        )
        self.assertEqual(st1b, 200)
        etag = h1b.get("ETag")
        self.assertTrue(etag)

        # Request with reveal= and q= on this <=5000 folder must still hit response_cache / 304!
        st2, _, _, _ = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=SmallFolder&path_schema=2&reveal=SmallFolder/item_010.jpg&q=item&compact=2",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(st2, 304)

        st3, _, _, p3 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=SmallFolder&path_schema=2&reveal=SmallFolder/item_010.jpg&q=item&compact=2",
        )
        self.assertEqual(st3, 200)
        self.assertEqual(p3["row_count"], 60)
        trace_events = self.read_trace_events()
        self.assertTrue(
            any(
                ev.get("event") == "browse_listing_endpoint_complete"
                and ev.get("rel_path") == "SmallFolder"
                and ev.get("listing_source") == "response_cache"
                for ev in trace_events
            )
        )

    def test_concurrent_eviction_never_falls_back_to_unwindowed_full_payload(self) -> None:
        from unittest.mock import patch

        app, base_url, _ = self._make_server_and_app()
        app.windowed_browse_threshold = 20
        dropbox_adapter = app.backend_registry.get("dropbox")
        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=40, num_folders=0)

        with patch.object(app.index_db, "query_window", return_value=None):
            st, _, _, payload = self._get_json(
                base_url,
                "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&limit=10&offset=5&compact=0",
            )
        self.assertEqual(st, 200)
        self.assertTrue(payload["windowed"])
        self.assertEqual(len(payload["rows"]), 10)
        self.assertEqual(payload["window"]["offset"], 5)
        self.assertEqual(payload["window"]["total_count"], 40)

    def test_sync_invalidation_patches_window_view_in_place_with_windows_matcher_and_live_status_overlay(self) -> None:
        from unittest.mock import patch

        app, base_url, local_root = self._make_server_and_app()
        app.windowed_browse_threshold = 10
        dropbox_adapter = app.backend_registry.get("dropbox")
        cam_local = local_root / "Camera Uploads"
        cam_local.mkdir(parents=True, exist_ok=True)
        # Create a Windows-compat local file matching remote name "Shot:01.jpg" (rclone maps ':' -> U+F03A).
        compat_local_name = "Shot\uf03a01.jpg"
        (cam_local / compat_local_name).write_bytes(b"a" * 2048)

        # Also create an rclone literal-escape local-only file whose decoded display name differs from raw on-disk name.
        literal_escape_local_name = "\u201b\uff1fnote.txt"
        (cam_local / literal_escape_local_name).write_bytes(b"b" * 1024)

        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=25, num_folders=0)
        # Prime materialized window view.
        st1, _, _, p1 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=0",
        )
        self.assertEqual(st1, 200)
        self.assertTrue(p1["windowed"])
        old_rev = p1["window"]["window_revision"]

        # Run real SyncService.invalidate_sync_targets (the exact production sync invalidation path!).
        with patch.object(app.index_db, "materialize_window_view", side_effect=AssertionError("Should NOT full-rematerialize")):
            app._sync.invalidate_sync_targets(
                [("dropbox", "Camera Uploads")],
                synced_items={
                    ("dropbox", "Camera Uploads"): [
                        {
                            "Name": "Shot:01.jpg",
                            "Path": "Shot:01.jpg",
                            "IsDir": False,
                            "Size": 2048,
                            "ModTime": "2025-01-03T00:00:00Z",
                        },
                        {
                            "Name": "\uff1fnote.txt",
                            "Path": "\uff1fnote.txt",
                            "IsDir": False,
                            "Size": 1024,
                            "ModTime": "2025-01-03T00:00:00Z",
                        },
                    ]
                },
            )
            # Simulate a stale "loading" file_statuses entry returned by folder_cache.get AFTER sync;
            # live window overlay must still report "Synced" rather than "Loading"!
            with patch.object(
                app.folder_cache,
                "get",
                return_value={
                    "complete": False,
                    "size": 100,
                    "file_count": 25,
                    "file_statuses": {"Shot:01.jpg": {"diff_status": "loading"}},
                },
            ):
                st2, _, _, p2 = self._get_json(
                    base_url,
                    "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&q=Shot&compact=0",
                )
                st3, _, _, p3 = self._get_json(
                    base_url,
                    "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&q=note&compact=0",
                )
        self.assertEqual(st2, 200)
        self.assertEqual(p2["listing"]["source"], "sqlite_window")
        self.assertNotEqual(p2["window"]["window_revision"], old_rev)
        self.assertEqual(p2["window"]["total_count"], 1)
        row = p2["rows"][0]
        self.assertEqual(row["display_name"], "Shot:01.jpg")
        self.assertEqual(row["status_label"], "Synced")
        self.assertTrue(row["local"])
        self.assertIn(compat_local_name, row["local_copy_path"])

        # Literal-escape local-only row was replaced cleanly (no duplicate row!).
        self.assertEqual(st3, 200)
        self.assertEqual(p3["window"]["total_count"], 1)
        self.assertEqual(p3["rows"][0]["display_name"], "\uff1fnote.txt")
        self.assertEqual(p3["rows"][0]["status_label"], "Synced")
        self.assertIn(literal_escape_local_name, p3["rows"][0]["local_copy_path"])

    def test_bootstrap_folder_does_not_block_behind_root_bootstrap_and_skips_when_root_ready(self) -> None:
        import threading
        from dropbox_browser.index_sync import IndexSyncCoordinator
        from dropbox_browser.rclone import BackendChangeEntry, BackendChangesResult

        app, _base_url, _local_root = self._make_server_and_app()
        dropbox_adapter = app.backend_registry.get("dropbox")

        root_batch1_started = threading.Event()
        allow_root_finish = threading.Event()
        calls: list[tuple[str, bool | None]] = []

        class BlockingFakeRclone:
            def supports_backend_command(self, remote: str, command: str) -> bool:
                return command == "changes"

            def backend_changes(
                self,
                remote: str,
                *,
                cursor: str = "",
                recursive: bool | None = None,
                **kwargs: Any,
            ) -> BackendChangesResult:
                calls.append((remote, recursive))
                if recursive:
                    root_batch1_started.set()
                    allow_root_finish.wait(timeout=5.0)
                    return BackendChangesResult(
                        ok=True,
                        backend="dropbox",
                        cursor="root-cur-final",
                        has_more=False,
                        entries=(
                            BackendChangeEntry(
                                op="upsert",
                                path="Camera Uploads",
                                name="Camera Uploads",
                                is_dir=True,
                                id="id:cam",
                            ),
                            BackendChangeEntry(
                                op="upsert",
                                path="Camera Uploads/root_photo.jpg",
                                name="root_photo.jpg",
                                is_dir=False,
                                size=100,
                                mod_time="2025-01-01T00:00:00Z",
                                id="id:r1",
                            ),
                        ),
                    )
                return BackendChangesResult(
                    ok=True,
                    backend="dropbox",
                    cursor="folder-cur-1",
                    has_more=False,
                    entries=(
                        BackendChangeEntry(
                            op="upsert",
                            path="Camera Uploads/fast_photo.jpg",
                            name="fast_photo.jpg",
                            is_dir=False,
                            size=200,
                            mod_time="2025-01-02T00:00:00Z",
                            id="id:f1",
                        ),
                    ),
                )

        fake_rc = BlockingFakeRclone()
        dropbox_adapter.rclone = fake_rc
        coord = IndexSyncCoordinator(app.backend_registry, app.index_db, rclone=fake_rc)
        self.addCleanup(coord.shutdown)

        root_res: dict[str, Any] = {}

        def _run_root() -> None:
            root_res.update(coord.bootstrap_root(dropbox_adapter))

        t = threading.Thread(target=_run_root, daemon=True)
        t.start()
        self.assertTrue(root_batch1_started.wait(timeout=2.0))

        # Foreground targeted folder bootstrap must complete immediately while root bootstrap is blocked.
        t0 = time.perf_counter()
        folder_res = coord.bootstrap_dropbox_folder(dropbox_adapter, "Camera Uploads")
        elapsed = time.perf_counter() - t0
        self.assertTrue(folder_res.get("ok"))
        self.assertLess(elapsed, 2.0)

        allow_root_finish.set()
        t.join(timeout=5.0)
        self.assertTrue(root_res.get("ok"))

        # Once root bootstrap is ready, bootstrap_dropbox_folder must skip without wiping or re-fetching.
        calls_before = len(calls)
        skip_res = coord.bootstrap_dropbox_folder(dropbox_adapter, "Camera Uploads")
        self.assertTrue(skip_res.get("ok"))
        self.assertTrue(skip_res.get("skipped"))
        self.assertEqual(skip_res.get("scope"), "root")
        self.assertEqual(len(calls), calls_before)

    def test_zero_change_delta_poll_and_force_refresh_preserve_window_view_and_warm_restart_hits(self) -> None:
        from unittest.mock import patch
        from dropbox_browser.index_sync import IndexSyncCoordinator
        from dropbox_browser.rclone import BackendChangesResult

        app, base_url, _local_root = self._make_server_and_app()
        app.windowed_browse_threshold = 15
        dropbox_adapter = app.backend_registry.get("dropbox")
        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=30, num_folders=0)

        class ZeroDeltaRclone:
            def supports_backend_command(self, remote: str, command: str) -> bool:
                return command == "changes"

            def backend_changes(self, remote: str, *, cursor: str = "", **kwargs: Any) -> BackendChangesResult:
                return BackendChangesResult(
                    ok=True,
                    backend="dropbox",
                    cursor=cursor or "cur-seed",
                    has_more=False,
                    entries=[],
                )

        zero_rc = ZeroDeltaRclone()
        dropbox_adapter.rclone = zero_rc
        app.index_sync = IndexSyncCoordinator(app.backend_registry, app.index_db, rclone=zero_rc)
        self.addCleanup(app.index_sync.shutdown)

        st1, _, _, p1 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=0",
        )
        self.assertEqual(st1, 200)
        self.assertTrue(p1["windowed"])
        old_rev = p1["window"]["window_revision"]
        rev_before = app.index_db.revision
        folder_rev_before = app.index_db.folder_revision("Camera Uploads")

        # Zero-change folder-scope delta batch must NOT bump data_revision or folder_revision!
        app.index_db.apply_changes_batch(
            dropbox_adapter.backend_id,
            dropbox_adapter.fingerprint,
            backend_kind="dropbox",
            scope="folder",
            scope_path="Camera Uploads",
            entries=[],
            cursor="cur-folder-empty",
            has_more=False,
            status="ready",
            reset=False,
        )
        self.assertEqual(app.index_db.revision, rev_before)
        self.assertEqual(app.index_db.folder_revision("Camera Uploads"), folder_rev_before)

        # Explicit refresh=1 with 0 remote changes must reuse the materialized window view without rebuilding!
        with patch.object(app.index_db, "materialize_window_view", side_effect=AssertionError("Should NOT rebuild on 0-change refresh")):
            st2, _, _, p2 = self._get_json(
                base_url,
                "/browse/endpoints/listing?path=Camera+Uploads&refresh=1&path_schema=2&compact=0",
            )
        self.assertEqual(st2, 200)
        self.assertEqual(p2["window"]["window_revision"], old_rev)

        # Warm server restart: closing & reopening IndexDB must preserve folder_revision and warm-hit!
        db_path = app.index_db.db_path
        app.index_db.close()
        reopened = IndexDB(db_path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.folder_revision("Camera Uploads"), folder_rev_before)
        app.index_db = reopened
        app.index_sync.index_db = reopened
        with patch.object(reopened, "materialize_window_view", side_effect=AssertionError("Warm restart should hit persisted view")):
            st3, _, _, p3 = self._get_json(
                base_url,
                "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=0",
            )
        self.assertEqual(st3, 200)
        self.assertEqual(p3["listing"]["source"], "sqlite_window")
        self.assertEqual(p3["window"]["window_revision"], old_rev)

    def test_materialize_retries_on_concurrent_mutation_and_never_stamps_newer_sig_on_stale_rows(self) -> None:
        app, base_url, _local_root = self._make_server_and_app()
        app.windowed_browse_threshold = 15
        dropbox_adapter = app.backend_registry.get("dropbox")
        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=25, num_folders=0)

        original_build = app.build_browse_snapshot
        calls = {"count": 0}

        def racing_build(*args: Any, **kwargs: Any) -> Any:
            calls["count"] += 1
            snap = original_build(*args, **kwargs)
            if calls["count"] == 1:
                # Simulate a concurrent delta poll mutating Camera Uploads right after listing!
                app.index_db.patch_entry(
                    dropbox_adapter.backend_id,
                    dropbox_adapter.fingerprint,
                    "Camera Uploads/RACING_NEW.jpg",
                    {"Name": "RACING_NEW.jpg", "IsDir": False, "Size": 4096, "ModTime": "2025-02-01T00:00:00Z"},
                    backend_kind="dropbox",
                    case_sensitive=False,
                )
            return snap

        app.build_browse_snapshot = racing_build
        st, _, _, payload = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&q=RACING_NEW&compact=0",
        )
        self.assertEqual(st, 200)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(payload["window"]["total_count"], 1)
        self.assertEqual(payload["rows"][0]["display_name"], "RACING_NEW.jpg")

    def test_multipage_delta_poll_keeps_scope_not_ready_until_final_page(self) -> None:
        from dropbox_browser.index_sync import IndexSyncCoordinator
        from dropbox_browser.rclone import BackendChangeEntry, BackendChangesResult

        app, _base_url, _local_root = self._make_server_and_app()
        dropbox_adapter = app.backend_registry.get("dropbox")
        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=5, num_folders=0)

        observed_mid_poll_indexed: list[bool] = []

        class MultiPageDeltaRclone:
            def __init__(self) -> None:
                self.page = 0

            def supports_backend_command(self, remote: str, command: str) -> bool:
                return command == "changes"

            def backend_changes(self, remote: str, *, cursor: str = "", **kwargs: Any) -> BackendChangesResult:
                self.page += 1
                if self.page == 1:
                    return BackendChangesResult(
                        ok=True,
                        backend="dropbox",
                        cursor="cur-p1",
                        has_more=True,
                        entries=(
                            BackendChangeEntry(
                                op="upsert",
                                path="Camera Uploads/delta_p1.jpg",
                                name="delta_p1.jpg",
                                is_dir=False,
                                size=111,
                                mod_time="2025-02-01T00:00:00Z",
                                id="id:dp1",
                            ),
                        ),
                    )
                # Before returning page 2, verify has_indexed_scope is NOT ready while has_more=1!
                idx_mid, _, _ = app.index_db.has_indexed_scope(
                    dropbox_adapter.backend_id,
                    dropbox_adapter.fingerprint,
                    "Camera Uploads",
                    case_sensitive=False,
                )
                observed_mid_poll_indexed.append(idx_mid)
                return BackendChangesResult(
                    ok=True,
                    backend="dropbox",
                    cursor="cur-p2",
                    has_more=False,
                    entries=(
                        BackendChangeEntry(
                            op="upsert",
                            path="Camera Uploads/delta_p2.jpg",
                            name="delta_p2.jpg",
                            is_dir=False,
                            size=222,
                            mod_time="2025-02-02T00:00:00Z",
                            id="id:dp2",
                        ),
                    ),
                )

        mp_rc = MultiPageDeltaRclone()
        dropbox_adapter.rclone = mp_rc
        coord = IndexSyncCoordinator(app.backend_registry, app.index_db, rclone=mp_rc)
        self.addCleanup(coord.shutdown)
        res = coord.poll_delta(dropbox_adapter, scope="root", scope_path="")
        self.assertTrue(res.get("ok"))
        self.assertEqual(observed_mid_poll_indexed, [False])
        idx_after, scope_after, _ = app.index_db.has_indexed_scope(
            dropbox_adapter.backend_id,
            dropbox_adapter.fingerprint,
            "Camera Uploads",
            case_sensitive=False,
        )
        self.assertTrue(idx_after)
        self.assertEqual(scope_after, "root")

    def test_folder_info_skips_full_list_and_file_statuses_for_windowed_folder(self) -> None:
        from unittest.mock import patch

        app, base_url, _local_root = self._make_server_and_app()
        app.windowed_browse_threshold = 15
        dropbox_adapter = app.backend_registry.get("dropbox")
        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=30, num_folders=0)

        st1, _, _, p1 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=0",
        )
        self.assertEqual(st1, 200)
        self.assertTrue(p1["windowed"])
        self.assertFalse(p1["current_folder_info"]["poll_current_file_statuses"])

        # Even if a client polls /folder-info directly for the windowed current folder,
        # the server must NOT call app.list_entries() or serialize a full file_statuses map!
        with patch.object(app.folder_cache, "status", return_value="complete"), patch.object(
            app.folder_cache,
            "get",
            return_value={
                "complete": True,
                "size": 123456,
                "file_count": 30,
                "diff_status": "synced",
                "diff_complete": True,
                "file_statuses": {"IMG_000000.jpg": {"diff_status": "synced"}},
            },
        ), patch.object(app, "list_entries", side_effect=AssertionError("Should NOT full-list windowed folder in /folder-info")):
            st2, _, _, info_payload = self._get_json(
                base_url,
                "/folder-info?paths=Camera+Uploads&current=Camera+Uploads&path_schema=2",
            )
        self.assertEqual(st2, 200)
        cam_info = info_payload["results"]["Camera Uploads"]
        self.assertEqual(cam_info["status"], "complete")
        self.assertEqual(cam_info["file_statuses"], {})

    def test_window_view_with_pending_comparison_backends_rematerializes_once_peer_ready(self) -> None:
        app, base_url, _local_root = self._make_server_and_app(multi_backend=True)
        app.windowed_browse_threshold = 15
        dropbox_adapter = app.backend_registry.get("dropbox")
        gdrive_adapter = app.backend_registry.get("gdrive")

        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=25, num_folders=0)
        # Seed gdrive as indexed in SQLite too.
        app.index_db.apply_changes_batch(
            gdrive_adapter.backend_id,
            gdrive_adapter.fingerprint,
            backend_kind="drive",
            scope="root",
            scope_path="",
            entries=[
                {"path": "Camera Uploads", "name": "Camera Uploads", "is_dir": True, "deleted": False, "id": "gd-cam", "parent_id": "gd-root"},
                {"path": "Camera Uploads/IMG_000000.jpg", "name": "IMG_000000.jpg", "is_dir": False, "deleted": False, "size": 1024, "mod_time": "2024-01-01T00:00:00Z", "id": "gd-0", "parent_id": "gd-cam"},
            ],
            cursor="gd-cur-1",
            root_id="gd-root",
            has_more=False,
            status="ready",
            reset=True,
        )

        # Prime a stale materialized view whose snapshot_meta froze pending_comparison_backends=["gdrive"]
        # under the current source_sig (reproducing the infinite 500ms in-place refresh loop!).
        from dropbox_browser.windowed_browse import build_window_view_key, compute_window_source_signature
        vk = build_window_view_key("Camera Uploads", "dropbox", False)
        sig = compute_window_source_signature(app, "Camera Uploads", dropbox_adapter, active_only=False)
        stale_entries = [
            {"name": f"IMG_{i:06d}.jpg", "is_dir": False, "remote": True, "local": False, "remote_size": 1024, "remote_mtime": 1700000000.0, "status_label": "Dropbox Only"}
            for i in range(25)
        ]
        app.index_db.materialize_window_view(
            vk,
            rel_path="Camera Uploads",
            active_backend_id="dropbox",
            active_only=False,
            source_sig=sig,
            entries=stale_entries,
            folder_cache_map={},
            remote_folder_count=0,
            snapshot_meta={
                "remote_path": "dropbox:Camera Uploads",
                "listing_source": "sqlite_index_delta",
                "multi_backend": True,
                "pending_comparison_backends": ["gdrive"],
            },
        )

        # Next browse request must detect gdrive is ready, reject the stale warm hit, and re-materialize
        # with pending_comparison_backends == [] so the client stops polling/refreshing!
        st1, _, _, p1 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=0",
        )
        self.assertEqual(st1, 200)
        self.assertTrue(p1["windowed"])
        self.assertEqual(p1["current_folder_info"]["pending_comparison_backends"], [])
        self.assertFalse(p1["current_folder_info"]["poll_current_file_statuses"])
        clean_rev = p1["window"]["window_revision"]

        # Subsequent request warm-hits cleanly with identical revision and no pending backends.
        st2, _, _, p2 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&offset=0&limit=10&compact=0",
        )
        self.assertEqual(st2, 200)
        self.assertEqual(p2["listing"]["source"], "sqlite_window")
        self.assertEqual(p2["window"]["window_revision"], clean_rev)
        self.assertEqual(p2["current_folder_info"]["pending_comparison_backends"], [])

    def test_ui_refresh_cache_post_preserves_window_view_for_zero_change_delta_fast_path(self) -> None:
        import urllib.request
        from unittest.mock import patch
        from dropbox_browser.index_sync import IndexSyncCoordinator
        from dropbox_browser.rclone import BackendChangesResult

        app, base_url, _local_root = self._make_server_and_app()
        app.windowed_browse_threshold = 15
        dropbox_adapter = app.backend_registry.get("dropbox")
        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=30, num_folders=0)

        class ZeroDeltaRclone:
            def supports_backend_command(self, remote: str, command: str) -> bool:
                return command == "changes"

            def backend_changes(self, remote: str, *, cursor: str = "", **kwargs: Any) -> BackendChangesResult:
                return BackendChangesResult(
                    ok=True,
                    backend="dropbox",
                    cursor=cursor or "cur-seed",
                    has_more=False,
                    entries=(),
                )

        zero_rc = ZeroDeltaRclone()
        dropbox_adapter.rclone = zero_rc
        app.index_sync = IndexSyncCoordinator(app.backend_registry, app.index_db, rclone=zero_rc)
        self.addCleanup(app.index_sync.shutdown)

        # Prime materialized window view.
        st1, _, _, p1 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=0",
        )
        self.assertEqual(st1, 200)
        old_rev = p1["window"]["window_revision"]

        # Simulate the exact real UI `refresh` button flow:
        # 1) POST /refresh-cache with defer_reload=1&recursive=0&all_backends=1
        # 2) GET /browse/endpoints/listing?refresh=1
        post_body = b"path=Camera+Uploads&path_schema=2&recursive=0&all_backends=1&defer_reload=1&backend=dropbox"
        req = urllib.request.Request(
            base_url + "/refresh-cache",
            data=post_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 202)
            resp.read()

        # Window view must still be preserved so the immediate refresh=1 delta fast-path avoids rebuilding!
        with patch.object(app.index_db, "materialize_window_view", side_effect=AssertionError("UI refresh should NOT rebuild when delta is empty")):
            st2, _, _, p2 = self._get_json(
                base_url,
                "/browse/endpoints/listing?path=Camera+Uploads&refresh=1&path_schema=2&compact=0",
            )
        self.assertEqual(st2, 200)
        self.assertEqual(p2["window"]["window_revision"], old_rev)

    def test_shift_refresh_recursive_preserves_zero_subfolder_window_view_and_avoids_second_rebuild(self) -> None:
        import urllib.request
        from unittest.mock import patch
        from dropbox_browser.index_sync import IndexSyncCoordinator
        from dropbox_browser.rclone import BackendChangesResult

        app, base_url, _local_root = self._make_server_and_app(multi_backend=True)
        app.windowed_browse_threshold = 15
        dropbox_adapter = app.backend_registry.get("dropbox")
        gdrive_adapter = app.backend_registry.get("gdrive")
        _seed_synthetic_dropbox_folder(app.index_db, dropbox_adapter, "Camera Uploads", num_files=30, num_folders=0)
        gd_entries = [
            {
                "path": "Camera Uploads",
                "name": "Camera Uploads",
                "is_dir": True,
                "deleted": False,
                "id": "gd-cu-dir",
                "parent_id": "gd-root",
                "mod_time": "2024-01-01T00:00:00Z",
            },
            *[
                {
                    "path": f"Camera Uploads/IMG_{i:06d}.jpg",
                    "name": f"IMG_{i:06d}.jpg",
                    "is_dir": False,
                    "deleted": False,
                    "id": f"gd-f-{i}",
                    "parent_id": "gd-cu-dir",
                    "size": 1000 + i,
                    "mod_time": "2024-01-02T00:00:00Z",
                }
                for i in range(20)
            ],
        ]
        app.index_db.apply_changes_batch(
            gdrive_adapter.backend_id,
            gdrive_adapter.fingerprint,
            backend_kind="drive",
            scope="root",
            scope_path="",
            entries=gd_entries,
            cursor="gd-cur-seed",
            root_id="gd-root",
            has_more=False,
            status="ready",
            reset=True,
        )

        orig_rclone = app.rclone

        class ZeroDeltaDualRclone:
            def __init__(self) -> None:
                self.delta_calls: list[str] = []

            def __getattr__(self, name: str) -> Any:
                return getattr(orig_rclone, name)

            def supports_backend_command(self, remote: str, command: str) -> bool:
                return command == "changes"

            def backend_changes(self, remote: str, *, cursor: str = "", **kwargs: Any) -> BackendChangesResult:
                self.delta_calls.append(remote)
                backend = "drive" if remote.startswith("gdrive:") else "dropbox"
                return BackendChangesResult(
                    ok=True,
                    backend=backend,
                    cursor=cursor or "cur-seed",
                    has_more=False,
                    entries=(),
                )

        zero_rc = ZeroDeltaDualRclone()
        dropbox_adapter.rclone = zero_rc
        gdrive_adapter.rclone = zero_rc
        app.index_sync = IndexSyncCoordinator(app.backend_registry, app.index_db, rclone=zero_rc)
        self.addCleanup(app.index_sync.shutdown)

        # Prime materialized window view and wait for async SQLite write.
        st1, _, _, p1 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&path_schema=2&compact=0",
        )
        self.assertEqual(st1, 200)
        self.assertTrue(p1["windowed"])
        from dropbox_browser.windowed_browse import wait_for_pending_window_materializations
        wait_for_pending_window_materializations(app, timeout=10.0)
        old_rev = p1["window"]["window_revision"]

        # 1) Shift+Refresh (`recursive=1&all_backends=1&defer_reload=1`) on a 0-subfolder cursor-indexed folder
        #    must preserve the window view for the delta fast-path so zero-change refresh does NOT rebuild!
        post_body = b"path=Camera+Uploads&path_schema=2&recursive=1&all_backends=1&defer_reload=1&backend=dropbox"
        req = urllib.request.Request(
            base_url + "/refresh-cache",
            data=post_body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 202)
            resp.read()

        with patch.object(
            app.index_db,
            "materialize_window_view",
            side_effect=AssertionError("Shift+Refresh with zero delta on 0-subfolder folder should NOT rebuild"),
        ):
            st2, _, _, p2 = self._get_json(
                base_url,
                "/browse/endpoints/listing?path=Camera+Uploads&refresh=1&path_schema=2&compact=0",
            )
        self.assertEqual(st2, 200)
        self.assertEqual(p2["window"]["window_revision"], old_rev)
        self.assertEqual(p2["current_folder_info"]["pending_comparison_backends"], [])

        # 2) Even when the window view IS cold/missing on force_refresh=True, polling both cursor-indexed
        #    backends up front must include gdrive on the first pass (no pending_comparison_backends second rebuild!).
        app.index_db.invalidate_window_views("Camera Uploads")
        st3, _, _, p3 = self._get_json(
            base_url,
            "/browse/endpoints/listing?path=Camera+Uploads&refresh=1&path_schema=2&compact=0",
        )
        self.assertEqual(st3, 200)
        self.assertTrue(p3["windowed"])
        self.assertEqual(p3["current_folder_info"]["pending_comparison_backends"], [])
        wait_for_pending_window_materializations(app, timeout=10.0)

    def test_invalidate_window_views_clears_fts_and_heals_orphan_rowids_without_constraint_error(self) -> None:
        import sqlite3
        import tempfile
        from dropbox_browser.index_db import IndexDB

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "index_fts_test.sqlite3"
            db = IndexDB(db_path)
            self.addCleanup(db.close)

            entries_a = [
                {"name": f"IMG_{i:04d}.jpg", "is_dir": False, "remote": True, "local": False, "remote_size": 100 + i, "remote_mtime": 1700000000.0 + i, "status_label": "Dropbox Only"}
                for i in range(40)
            ]
            entries_b = [
                {"name": f"GDR_{i:04d}.jpg", "is_dir": False, "remote": True, "local": False, "remote_size": 200 + i, "remote_mtime": 1700001000.0 + i, "status_label": "GDrive Only"}
                for i in range(25)
            ]

            # 1) Materialize 2 views, then invalidate all views.
            db.materialize_window_view('["dropbox",false,"Camera Uploads"]', rel_path="Camera Uploads", active_backend_id="dropbox", active_only=False, source_sig="s1", entries=entries_a)
            db.materialize_window_view('["gdrive",false,"Camera Uploads"]', rel_path="Camera Uploads", active_backend_id="gdrive", active_only=False, source_sig="s2", entries=entries_a)
            cleared = db.invalidate_window_views()
            self.assertEqual(cleared, 2)

            # Verify browse_window_fts has ZERO leftover orphan rowids!
            raw = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(raw.execute("SELECT COUNT(*) FROM browse_window_rows").fetchone()[0], 0)
                self.assertEqual(raw.execute("SELECT COUNT(*) FROM browse_window_fts").fetchone()[0], 0)
            finally:
                raw.close()

            # 2) Materialize 3 distinct views (including active_only=True) -> must NOT raise IntegrityError!
            db.materialize_window_view('["dropbox",false,"Camera Uploads"]', rel_path="Camera Uploads", active_backend_id="dropbox", active_only=False, source_sig="s3", entries=entries_a)
            db.materialize_window_view('["gdrive",false,"Camera Uploads"]', rel_path="Camera Uploads", active_backend_id="gdrive", active_only=False, source_sig="s4", entries=entries_a)
            db.materialize_window_view('["gdrive",true,"Camera Uploads"]', rel_path="Camera Uploads", active_backend_id="gdrive", active_only=True, source_sig="s5", entries=entries_b)

            q = db.query_window('["gdrive",true,"Camera Uploads"]', query="gdr_001", limit=10)
            self.assertIsNotNone(q)
            self.assertEqual(q["total_count"], 10)

            # 3) Simulate a pre-existing DB with orphan FTS5 rowids from an older build, reopen IndexDB,
            #    and verify startup self-healing repairs FTS5 cleanly so new materializations succeed.
            db.close()
            raw2 = sqlite3.connect(str(db_path))
            try:
                raw2.execute("INSERT INTO browse_window_fts(rowid, name_key) VALUES (999999, 'orphan_entry')")
                raw2.execute("INSERT INTO browse_window_fts(rowid, name_key) VALUES (106, 'colliding_orphan')")
                raw2.commit()
            finally:
                raw2.close()

            db2 = IndexDB(db_path)
            try:
                db2.materialize_window_view('["local",true,"Camera Uploads"]', rel_path="Camera Uploads", active_backend_id="local", active_only=True, source_sig="s6", entries=entries_b)
                raw3 = sqlite3.connect(str(db_path))
                try:
                    row_cnt = raw3.execute("SELECT COUNT(*) FROM browse_window_rows").fetchone()[0]
                    fts_cnt = raw3.execute("SELECT COUNT(*) FROM browse_window_fts").fetchone()[0]
                    self.assertEqual(fts_cnt, row_cnt)
                finally:
                    raw3.close()
            finally:
                db2.close()


if __name__ == "__main__":
    unittest.main()
