"""Phase 2 tests: multi-backend hierarchy, pure comparison, demand scheduling, and HTTP contract."""
from __future__ import annotations

from http import HTTPStatus
import json
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from dropbox_browser.backends import (
    BackendConfig,
    BackendCapabilities,
    build_backend_registry_from_config,
)
from dropbox_browser.comparison import (
    BackendDirectorySnapshot,
    COMPARISON_POLICY,
    compare_folder_replicas,
)
from dropbox_browser.foldercache import (
    FolderCacheManager,
    PRIORITY_TIER_ACTIVE_DIRECT,
    PRIORITY_TIER_COMPARISON,
)
from dropbox_browser.foldercache_compute import (
    PRESENCE_AMBIGUOUS,
    PRESENCE_ERROR,
    PRESENCE_MISSING,
    PRESENCE_PRESENT,
    PRESENCE_STALE,
    PRESENCE_UNKNOWN,
    PRESENCE_UNSUPPORTED,
    enumerate_local_directory,
)
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.services import DropboxBrowser

from tests.support import (
    IsolatedPathsTestCase,
    SimulatedLsjsonResponse,
    SimulatedRclone,
    TestServer,
    wait_until,
)


def _file(
    name: str,
    size: int = 5,
    *,
    mod_time: str = "2026-01-01T00:00:00Z",
    item_id: str | None = None,
    hashes: dict[str, str] | None = None,
) -> dict:
    item: dict = {"Path": name, "Name": name, "Size": size, "IsDir": False, "ModTime": mod_time}
    if item_id is not None:
        item["ID"] = item_id
    if hashes is not None:
        item["Hashes"] = hashes
    return item


def _dir(name: str, *, mod_time: str = "2026-01-01T00:00:00Z", item_id: str | None = None) -> dict:
    item: dict = {"Path": name, "Name": name, "Size": -1, "IsDir": True, "ModTime": mod_time}
    if item_id is not None:
        item["ID"] = item_id
    return item


def _http_json(url: str, *, method: str = "GET", data: bytes | None = None, headers: dict[str, str] | None = None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8")) if raw else None
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        finally:
            exc.close()
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            payload = raw.decode("utf-8", "replace")
        return exc.code, payload


class Phase2PureComparisonTests(unittest.TestCase):
    def _four_configs(self) -> tuple[BackendConfig, ...]:
        return (
            BackendConfig("local", "local", "Local", "L", "C:/local", BackendCapabilities(), "fp-local"),
            BackendConfig("dropbox", "rclone", "Dropbox", "D", "dropbox:", BackendCapabilities(), "fp-dropbox"),
            BackendConfig("gdrive", "rclone", "GDrive", "G", "gdrive:", BackendCapabilities(allows_duplicate_names=True), "fp-gdrive"),
            BackendConfig("archive", "rclone", "Archive", "A", "archive:vault", BackendCapabilities(), "fp-archive"),
        )

    def test_canonical_union_and_equality_groups_are_independent_of_active_selection(self) -> None:
        backends = self._four_configs()
        states = {
            "local": BackendDirectorySnapshot(
                "local",
                PRESENCE_PRESENT,
                (
                    {"name": "same.txt", "exact_name": "same.txt", "canonical_name": "same.txt", "rel_path": "same.txt", "is_dir": False, "size": 10, "mtime": 100.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                    {"name": "diff.txt", "exact_name": "diff.txt", "canonical_name": "diff.txt", "rel_path": "diff.txt", "is_dir": False, "size": 10, "mtime": 100.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                ),
            ),
            "dropbox": BackendDirectorySnapshot(
                "dropbox",
                PRESENCE_PRESENT,
                (
                    {"name": "same.txt", "exact_name": "same.txt", "canonical_name": "same.txt", "rel_path": "same.txt", "is_dir": False, "size": 10, "mtime": 200.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                    {"name": "diff.txt", "exact_name": "diff.txt", "canonical_name": "diff.txt", "rel_path": "diff.txt", "is_dir": False, "size": 10, "mtime": 200.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                ),
            ),
            "gdrive": BackendDirectorySnapshot(
                "gdrive",
                PRESENCE_PRESENT,
                (
                    {"name": "same.txt", "exact_name": "same.txt", "canonical_name": "same.txt", "rel_path": "same.txt", "is_dir": False, "size": 10, "mtime": 300.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                    {"name": "diff.txt", "exact_name": "diff.txt", "canonical_name": "diff.txt", "rel_path": "diff.txt", "is_dir": False, "size": 99, "mtime": 300.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                    {"name": "gdrive-only.txt", "exact_name": "gdrive-only.txt", "canonical_name": "gdrive-only.txt", "rel_path": "gdrive-only.txt", "is_dir": False, "size": 7, "mtime": 300.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                ),
            ),
            "archive": BackendDirectorySnapshot(
                "archive",
                PRESENCE_PRESENT,
                (
                    {"name": "same.txt", "exact_name": "same.txt", "canonical_name": "same.txt", "rel_path": "same.txt", "is_dir": False, "size": 10, "mtime": 400.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                ),
            ),
        }

        snapshots_by_active = {}
        for active_id in ("local", "dropbox", "gdrive", "archive"):
            rows = compare_folder_replicas(
                backends=backends,
                rel_path="",
                active_backend_id=active_id,
                local_backend_id="local",
                directory_states=states,
            )
            snapshots_by_active[active_id] = rows

        # Canonical names and equality groups must be identical regardless of active selection.
        base_names = [r["name"] for r in snapshots_by_active["dropbox"]]
        base_groups = {r["name"]: r["comparison"]["equality_groups"] for r in snapshots_by_active["dropbox"]}
        for active_id, rows in snapshots_by_active.items():
            self.assertEqual([r["name"] for r in rows], base_names, active_id)
            self.assertEqual({r["name"]: r["comparison"]["equality_groups"] for r in rows}, base_groups, active_id)

        by_name_dropbox = {r["name"]: r for r in snapshots_by_active["dropbox"]}
        self.assertEqual(by_name_dropbox["same.txt"]["comparison"]["equality_groups"], {"A": ["local", "dropbox", "gdrive", "archive"]})
        self.assertTrue(by_name_dropbox["same.txt"]["comparison"]["all_equal"])
        self.assertEqual(by_name_dropbox["same.txt"]["comparison"]["policy"], COMPARISON_POLICY)
        self.assertFalse(by_name_dropbox["same.txt"]["comparison"]["content_identity"])

        self.assertEqual(by_name_dropbox["diff.txt"]["comparison"]["equality_groups"], {"A": ["local", "dropbox"], "B": ["gdrive"]})
        self.assertEqual(by_name_dropbox["diff.txt"]["replicas"]["archive"]["state"], PRESENCE_MISSING)
        self.assertTrue(by_name_dropbox["diff.txt"]["comparison"]["known_diff"])

        # Inactive-cloud-only row is visible for comparison with attributed metadata, NOT readable in active view.
        gd_only = by_name_dropbox["gdrive-only.txt"]
        self.assertEqual(gd_only["metadata_source"], "gdrive")
        self.assertFalse(gd_only["readable_in_active_view"])
        self.assertIsNone(gd_only["read_source"])

        # active_only strictly filters to confirmed presence on selected backend (not local fallback).
        active_only_dropbox = compare_folder_replicas(
            backends=backends,
            rel_path="",
            active_backend_id="dropbox",
            local_backend_id="local",
            directory_states=states,
            active_only=True,
        )
        self.assertEqual([r["name"] for r in active_only_dropbox], ["diff.txt", "same.txt"])

    def test_duplicate_case_unicode_and_type_conflicts_never_collapse_and_states_stay_distinct(self) -> None:
        backends = (
            BackendConfig("local", "local", "Local", "L", "C:/local", BackendCapabilities(), "fp-l"),
            BackendConfig("dropbox", "rclone", "Dropbox", "D", "dropbox:", BackendCapabilities(), "fp-d"),
            BackendConfig("gdrive", "rclone", "GDrive", "G", "gdrive:", BackendCapabilities(allows_duplicate_names=True), "fp-g"),
            BackendConfig("locked", "rclone", "Locked", "X", "locked:", BackendCapabilities(readable=False), "fp-x"),
        )
        states = {
            "local": BackendDirectorySnapshot("local", PRESENCE_ERROR, (), error="permission denied"),
            "dropbox": BackendDirectorySnapshot(
                "dropbox",
                PRESENCE_PRESENT,
                (
                    {"name": "clash", "exact_name": "clash", "canonical_name": "clash", "rel_path": "clash", "is_dir": False, "size": 5, "mtime": 1.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                    {"name": "dup.txt", "exact_name": "dup.txt", "canonical_name": "dup.txt", "rel_path": "dup.txt", "is_dir": False, "size": 5, "mtime": 1.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                ),
            ),
            "gdrive": BackendDirectorySnapshot(
                "gdrive",
                PRESENCE_PRESENT,
                (
                    {"name": "clash", "exact_name": "clash", "canonical_name": "clash", "rel_path": "clash", "is_dir": True, "size": None, "mtime": 2.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                    {"name": "dup.txt", "exact_name": "dup.txt", "canonical_name": "dup.txt", "rel_path": "dup.txt", "is_dir": False, "size": None, "mtime": None, "readable": True, "unsupported": False, "duplicate_count": 2},
                    {"name": "Case.txt", "exact_name": "Case.txt", "canonical_name": "Case.txt", "rel_path": "Case.txt", "is_dir": False, "size": 4, "mtime": 2.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                    {"name": "case.txt", "exact_name": "case.txt", "canonical_name": "case.txt", "rel_path": "case.txt", "is_dir": False, "size": 4, "mtime": 2.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                ),
            ),
            "locked": BackendDirectorySnapshot("locked", PRESENCE_UNSUPPORTED, (), error="backend_not_readable"),
        }
        rows = compare_folder_replicas(
            backends=backends,
            rel_path="",
            active_backend_id="dropbox",
            local_backend_id="local",
            directory_states=states,
        )
        by_name = {r["name"]: r for r in rows}

        # Case-distinct siblings on Drive never collapse into one row.
        self.assertIn("Case.txt", by_name)
        self.assertIn("case.txt", by_name)

        # Duplicate exact sibling on Drive stays ambiguous and gets no equality group.
        dup = by_name["dup.txt"]
        self.assertEqual(dup["replicas"]["gdrive"]["state"], PRESENCE_AMBIGUOUS)
        self.assertIsNone(dup["replicas"]["gdrive"]["equality_group"])
        self.assertEqual(dup["replicas"]["local"]["state"], PRESENCE_ERROR)
        self.assertEqual(dup["replicas"]["locked"]["state"], PRESENCE_UNSUPPORTED)
        self.assertTrue(dup["ambiguous"])

        # File vs folder collision stays flagged as type_conflict.
        clash = by_name["clash"]
        self.assertTrue(clash["type_conflict"])
        self.assertTrue(clash["comparison"]["known_diff"])
        self.assertFalse(clash["comparison"]["all_equal"])

    def test_recursive_folder_equality_requires_complete_evidence(self) -> None:
        backends = self._four_configs()[:3]
        states = {
            b.backend_id: BackendDirectorySnapshot(
                b.backend_id,
                PRESENCE_PRESENT,
                ({"name": "docs", "exact_name": "docs", "canonical_name": "docs", "rel_path": "docs", "is_dir": True, "size": None, "mtime": 10.0, "readable": True, "unsupported": False, "duplicate_count": 1},),
            )
            for b in backends
        }
        # Partial evidence: gdrive is still incomplete -> cannot claim complete equality.
        partial_records = {
            "local": {"docs": {"complete": True, "presence": PRESENCE_PRESENT, "subtree_digest": "digest-1", "size": 100, "file_count": 2}},
            "dropbox": {"docs": {"complete": True, "presence": PRESENCE_PRESENT, "subtree_digest": "digest-1", "size": 100, "file_count": 2}},
            "gdrive": {"docs": {"complete": False, "presence": PRESENCE_PRESENT, "subtree_digest": None, "size": 40, "file_count": 1}},
        }
        rows_partial = compare_folder_replicas(
            backends=backends,
            rel_path="",
            active_backend_id="dropbox",
            local_backend_id="local",
            directory_states=states,
            child_folder_records=partial_records,
        )
        comp_partial = rows_partial[0]["comparison"]
        self.assertFalse(comp_partial["complete"])
        self.assertTrue(comp_partial["partial"])
        self.assertFalse(comp_partial["all_equal"])
        self.assertEqual(comp_partial["pending_backends"], ["gdrive"])
        self.assertEqual(comp_partial["equality_groups"], {"A": ["local", "dropbox"]})

        # Complete evidence across all 3 -> full equality established.
        complete_records = dict(partial_records)
        complete_records["gdrive"] = {"docs": {"complete": True, "presence": PRESENCE_PRESENT, "subtree_digest": "digest-1", "size": 100, "file_count": 2}}
        rows_complete = compare_folder_replicas(
            backends=backends,
            rel_path="",
            active_backend_id="dropbox",
            local_backend_id="local",
            directory_states=states,
            child_folder_records=complete_records,
        )
        comp_complete = rows_complete[0]["comparison"]
        self.assertTrue(comp_complete["complete"])
        self.assertTrue(comp_complete["all_equal"])
        self.assertEqual(comp_complete["equality_groups"], {"A": ["local", "dropbox", "gdrive"]})

    def test_compare_folder_replicas_strips_internal_private_keys(self) -> None:
        backends = self._four_configs()[:3]
        states = {
            b.backend_id: BackendDirectorySnapshot(
                b.backend_id,
                PRESENCE_PRESENT,
                (
                    {"name": "photo.jpg", "exact_name": "photo.jpg", "canonical_name": "photo.jpg", "rel_path": "cam/photo.jpg", "is_dir": False, "size": 1234, "mtime": 10.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                    {"name": "sub", "exact_name": "sub", "canonical_name": "sub", "rel_path": "cam/sub", "is_dir": True, "size": None, "mtime": 10.0, "readable": True, "unsupported": False, "duplicate_count": 1},
                ),
            )
            for b in backends
        }
        records = {
            b.backend_id: {"sub": {"complete": True, "presence": PRESENCE_PRESENT, "subtree_digest": "d1", "size": 50, "file_count": 1}}
            for b in backends
        }
        rows = compare_folder_replicas(
            backends=backends,
            rel_path="cam",
            active_backend_id="dropbox",
            local_backend_id="local",
            directory_states=states,
            child_folder_records=records,
        )
        self.assertEqual(len(rows), 2)
        for row in rows:
            for bid, rep in row["replicas"].items():
                leaked = [k for k in rep if k.startswith("_")]
                self.assertEqual(leaked, [], f"Leaked private keys on {row['name']} replica {bid}: {leaked}")


class Phase2MultiBackendRuntimeTests(IsolatedPathsTestCase):
    def _build_four_backend_app(
        self,
        *,
        local_files: dict[str, bytes],
        rclone_responses: dict[str, list[SimulatedLsjsonResponse]],
        workers: int = 2,
        archive_readable: bool = True,
        extra_config: dict | None = None,
    ) -> tuple[DropboxBrowser, SimulatedRclone, Path]:
        local_root = self.create_local_root(local_files)
        rclone = SimulatedRclone(rclone_responses)
        cfg = {
            "DefaultBackend": "dropbox",
            "Backends": {
                "local": {"Type": "local", "Root": str(local_root), "Label": "Local", "ShortLabel": "L"},
                "dropbox": {"Type": "rclone", "Root": "dropbox:", "Label": "Dropbox", "ShortLabel": "D"},
                "gdrive": {"Type": "rclone", "Root": "gdrive:", "Label": "GDrive", "ShortLabel": "G"},
                "archive": {
                    "Type": "rclone",
                    "Root": "archive:vault",
                    "Label": "Archive",
                    "ShortLabel": "A",
                    "Capabilities": {"Readable": archive_readable},
                },
            },
        }
        if extra_config:
            cfg.update(extra_config)
        registry = build_backend_registry_from_config(cfg, rclone=rclone)
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        folder_cache = FolderCacheManager(
            rclone,
            workers=workers,
            ttl_seconds=14 * 24 * 60 * 60,
            listing_cache=listing_cache,
            local_root=local_root,
            remote="dropbox:",
            backend_registry=registry,
        )
        self.addCleanup(folder_cache.shutdown)
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            local_root,
            folder_cache=folder_cache,
            listing_cache=listing_cache,
            backend_registry=registry,
        )
        return app, rclone, local_root

    def test_four_backend_http_browse_poll_active_only_and_no_startup_crawl(self) -> None:
        app, rclone, _ = self._build_four_backend_app(
            local_files={
                "shared.txt": b"12345",
                "sub/a.txt": b"hello",
            },
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[_file("shared.txt", 5, item_id="db-1"), _dir("sub")])],
                "dropbox:sub": [SimulatedLsjsonResponse(items=[_file("a.txt", 5)])],
                "gdrive:": [SimulatedLsjsonResponse(items=[_file("shared.txt", 9, item_id="gd-1"), _file("gd-only.txt", 3), _dir("sub")])],
                "gdrive:sub": [SimulatedLsjsonResponse(items=[_file("a.txt", 5)])],
                "archive:vault": [SimulatedLsjsonResponse(items=[_file("shared.txt", 5, item_id="ar-1"), _dir("sub")])],
                "archive:vault/sub": [SimulatedLsjsonResponse(items=[_file("a.txt", 8)])],
            },
            workers=2,
        )
        # Invariant: ZERO startup/idle crawl before any client request!
        time.sleep(0.05)
        self.assertEqual(rclone.calls, [])

        with TestServer(app) as server:
            st, payload = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2&client_id=tab1&nav_seq=1")
            self.assertEqual(st, HTTPStatus.OK)
            self.assertEqual(payload["selection"]["active_backend"], "gdrive")
            self.assertEqual(payload["selection"]["comparison_policy"], COMPARISON_POLICY)
            self.assertFalse(payload["selection"]["content_identity"])

            # Wait for progressive background comparison of inactive clouds to converge.
            for bid in ("dropbox", "archive"):
                wait_until(
                    lambda b=bid: (app.folder_cache.get_for_backend(b, "") or {}).get("complete"),
                    description=f"progressive comparison {bid} root complete",
                )
            st_warm, payload_warm = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2&client_id=tab1&nav_seq=1")
            self.assertEqual(st_warm, HTTPStatus.OK)

            rows_by_name = {r["display_name"]: r for r in payload_warm["rows"]}
            self.assertEqual(set(rows_by_name.keys()), {"shared.txt", "gd-only.txt", "sub"})
            shared = rows_by_name["shared.txt"]
            self.assertEqual(shared["comparison"]["equality_groups"], {"A": ["local", "dropbox", "archive"], "B": ["gdrive"]})
            self.assertEqual(shared["metadata_source"], "gdrive")
            self.assertTrue(shared["readable_in_active_view"])
            self.assertIn("backend=gdrive", shared["download_href"])

            # Switching to dropbox with active_only=1 hides gd-only.txt; without active_only it shows as unreadable.
            st_db, payload_db = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&path_schema=2&client_id=tab2&nav_seq=1")
            self.assertEqual(st_db, HTTPStatus.OK)
            db_rows = {r["display_name"]: r for r in payload_db["rows"]}
            self.assertFalse(db_rows["gd-only.txt"]["readable_in_active_view"])
            self.assertIsNone(db_rows["gd-only.txt"]["download_href"])
            self.assertIsNone(db_rows["gd-only.txt"]["preview_href"])

            st_ao, payload_ao = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&active_only=1&path_schema=2")
            self.assertEqual(st_ao, HTTPStatus.OK)
            self.assertTrue(payload_ao["selection"]["active_only"])
            self.assertNotIn("gd-only.txt", {r["display_name"] for r in payload_ao["rows"]})

            # Poll /folder-info for sub until all 4 backends complete recursively.
            def _sub_complete():
                code, body = _http_json(f"{server.base_url}/folder-info?backend=gdrive&paths=sub&current=&path_schema=2&client_id=tab1&nav_seq=1")
                self.assertEqual(code, HTTPStatus.OK)
                info = body["results"]["sub"]
                return info if info.get("complete") else None

            sub_info = wait_until(_sub_complete, description="4-backend recursive folder-info completion")
            self.assertEqual(
                sub_info["comparison"]["equality_groups"],
                {"A": ["local", "dropbox", "gdrive"], "B": ["archive"]},
            )
            for bid in ("local", "dropbox", "gdrive", "archive"):
                self.assertLessEqual(app.folder_cache.peak_active_jobs_for_backend(bid), 2)

    def test_unreadable_backend_returns_403_and_is_unsupported_in_comparison_with_zero_io(self) -> None:
        app, rclone, _ = self._build_four_backend_app(
            local_files={"a.txt": b"12345"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[_file("a.txt", 5)])],
                "gdrive:": [SimulatedLsjsonResponse(items=[_file("a.txt", 5)])],
                "archive:vault": [SimulatedLsjsonResponse(items=[_file("secret.txt", 5)])],
            },
            archive_readable=False,
        )
        with TestServer(app) as server:
            st_403, _ = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=archive&path=&path_schema=2")
            self.assertEqual(st_403, HTTPStatus.FORBIDDEN)
            st_fi_403, _ = _http_json(f"{server.base_url}/folder-info?backend=archive&paths=&path_schema=2")
            self.assertEqual(st_fi_403, HTTPStatus.FORBIDDEN)
            st_ref_403, _ = _http_json(
                f"{server.base_url}/refresh-cache",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=b"backend=archive&path=&path_schema=2",
            )
            self.assertEqual(st_ref_403, HTTPStatus.FORBIDDEN)
            self.assertEqual(rclone.calls, [])

            # Browsing dropbox marks archive as unsupported with zero archive rclone I/O.
            st_ok, payload = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&path_schema=2")
            self.assertEqual(st_ok, HTTPStatus.OK)
            row = payload["rows"][0]
            self.assertEqual(row["replicas"]["archive"]["state"], PRESENCE_UNSUPPORTED)
            self.assertFalse(any(call["target"].startswith("archive:") for call in rclone.calls))

    def test_globally_bounded_concurrency_and_overlapping_clients_cancel_resume(self) -> None:
        started_a = threading.Event()
        release_a = threading.Event()
        started_b = threading.Event()
        release_b = threading.Event()
        responses = {
            "dropbox:dirA": [
                SimulatedLsjsonResponse(items=[_file("a.txt", 4)], started_event=started_a, wait_event=release_a),
                SimulatedLsjsonResponse(items=[_file("a.txt", 4)]),
            ],
            "gdrive:dirA": [
                SimulatedLsjsonResponse(items=[_file("a.txt", 4)], started_event=started_b, wait_event=release_b),
                SimulatedLsjsonResponse(items=[_file("a.txt", 4)]),
            ],
            "dropbox:dirB": [SimulatedLsjsonResponse(items=[_file("b.txt", 6)])],
            "gdrive:dirB": [SimulatedLsjsonResponse(items=[_file("b.txt", 6)])],
        }
        app, _, _ = self._build_four_backend_app(
            local_files={"dirA/a.txt": b"1234", "dirB/b.txt": b"123456"},
            rclone_responses=responses,
            workers=2,
        )
        cache = app.folder_cache
        assert cache is not None

        # Client 1 & independent search consumer both hold dropbox:dirA; Client 1 also holds gdrive:dirA.
        cache.request_for_backend("dropbox", "dirA", 10.0, consumer="browse:c1:dropbox:dirA")
        cache.request_for_backend("dropbox", "dirA", 10.0, consumer="search:s1:dropbox:dirA")
        cache.request_for_backend("gdrive", "dirA", 10.0, consumer="browse:c1:gdrive:dirA")
        wait_until(started_a.is_set, description="dropbox:dirA started")
        wait_until(started_b.is_set, description="gdrive:dirA started")
        self.assertLessEqual(cache.peak_active_jobs, 2)

        # Client 1 releases BOTH consumers with cancel_running=True:
        # - dropbox:dirA MUST NOT cancel because search:s1 still holds it!
        # - gdrive:dirA HAS zero remaining holders -> MUST cancel atomically!
        cache.release_consumer("browse:c1:dropbox:dirA", cancel_running=True)
        cache.release_consumer("browse:c1:gdrive:dirA", cancel_running=True)
        self.assertEqual(cache.demand_holders_for_backend("dropbox", "dirA"), frozenset({"search:s1:dropbox:dirA"}))
        self.assertEqual(cache.demand_holders_for_backend("gdrive", "dirA"), frozenset())

        release_a.set()
        release_b.set()

        # dropbox:dirA completes for search:s1; gdrive:dirA was cancelled and did not publish complete.
        wait_until(
            lambda: (cache.get_for_backend("dropbox", "dirA") or {}).get("complete"),
            description="dropbox:dirA completion kept for search consumer",
        )
        wait_until(
            lambda: cache.record_state_for_backend("gdrive", "dirA") != "running",
            description="gdrive:dirA cancelled worker exited",
        )
        self.assertIsNone(cache.get_for_backend("gdrive", "dirA"))

        # Revisit gdrive:dirA -> cleanly resumes and completes under new generation!
        cache.request_for_backend("gdrive", "dirA", 20.0, consumer="browse:c1:gdrive:dirA")
        resumed = wait_until(
            lambda: cache.get_for_backend("gdrive", "dirA") if (cache.get_for_backend("gdrive", "dirA") or {}).get("complete") else None,
            description="gdrive:dirA resumed completion",
        )
        self.assertEqual(resumed["size"], 4)
        self.assertLessEqual(cache.peak_active_jobs, 2)

    def test_root_config_encoding_namespace_isolation_and_windows_persistence(self) -> None:
        local_root = self.create_local_root({"doc.txt": b"12345"})
        rclone1 = SimulatedRclone({"gdrive:": [SimulatedLsjsonResponse(items=[_file("doc.txt", 11)])]})
        rclone2 = SimulatedRclone({"gdrive:": [SimulatedLsjsonResponse(items=[_file("doc.txt", 22)])]})

        reg1 = build_backend_registry_from_config(
            {
                "DefaultBackend": "gdrive",
                "Backends": {
                    "gdrive": {"Type": "rclone", "Root": "gdrive:", "Capabilities": {"SkipNativeDocs": True}},
                },
            },
            rclone=rclone1,
        )
        reg2 = build_backend_registry_from_config(
            {
                "DefaultBackend": "gdrive",
                "Backends": {
                    "gdrive": {"Type": "rclone", "Root": "gdrive:", "Capabilities": {"SkipNativeDocs": False}},
                },
            },
            rclone=rclone2,
        )
        self.assertNotEqual(reg1.default_backend.fingerprint, reg2.default_backend.fingerprint)

        lc = ListingCacheManager(ttl_seconds=1800)
        fc1 = FolderCacheManager(rclone1, workers=1, ttl_seconds=14 * 24 * 60 * 60, listing_cache=lc, backend_registry=reg1)
        self.addCleanup(fc1.shutdown)
        fc1.request_for_backend("gdrive", "", 10.0)
        rec1 = wait_until(
            lambda: fc1.get_for_backend("gdrive", "") if (fc1.get_for_backend("gdrive", "") or {}).get("complete") else None,
            description="fc1 gdrive root persisted",
        )
        self.assertEqual(rec1["size"], 11)
        fc1.shutdown()

        # New manager with SAME config reloads persisted Windows JSON record with zero rclone I/O.
        rclone_reloaded = SimulatedRclone({})
        reg1_reload = build_backend_registry_from_config(
            {
                "DefaultBackend": "gdrive",
                "Backends": {
                    "gdrive": {"Type": "rclone", "Root": "gdrive:", "Capabilities": {"SkipNativeDocs": True}},
                },
            },
            rclone=rclone_reloaded,
        )
        fc_reload = FolderCacheManager(rclone_reloaded, workers=1, ttl_seconds=14 * 24 * 60 * 60, listing_cache=lc, backend_registry=reg1_reload)
        self.addCleanup(fc_reload.shutdown)
        reloaded = fc_reload.get_for_backend("gdrive", "")
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded["size"], 11)
        self.assertEqual(rclone_reloaded.calls, [])

        # New manager with DIFFERENT SkipNativeDocs config misses the old namespace cleanly!
        fc2 = FolderCacheManager(rclone2, workers=1, ttl_seconds=14 * 24 * 60 * 60, listing_cache=lc, backend_registry=reg2)
        self.addCleanup(fc2.shutdown)
        self.assertIsNone(fc2.get_for_backend("gdrive", ""))
        fc2.request_for_backend("gdrive", "", 20.0)
        rec2 = wait_until(
            lambda: fc2.get_for_backend("gdrive", "") if (fc2.get_for_backend("gdrive", "") or {}).get("complete") else None,
            description="fc2 gdrive root isolated",
        )
        self.assertEqual(rec2["size"], 22)

    def test_local_permission_error_becomes_error_not_empty_directory(self) -> None:
        local_root = self.create_local_root({"restricted/file.txt": b"secret"})
        with patch.object(Path, "iterdir", side_effect=PermissionError("Access denied")):
            enum = enumerate_local_directory(local_root, "restricted")
        self.assertEqual(enum.presence, PRESENCE_ERROR)
        self.assertIsNone(enum.listing)
        self.assertIn("Access denied", enum.error or "")

    def test_refresh_cache_for_one_backend_does_not_invalidate_other_backends(self) -> None:
        app, rclone, _ = self._build_four_backend_app(
            local_files={"a.txt": b"12345"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[_file("a.txt", 5)])],
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[_file("a.txt", 5)]),
                    SimulatedLsjsonResponse(items=[_file("a.txt", 9)]),
                ],
                "archive:vault": [SimulatedLsjsonResponse(items=[_file("a.txt", 5)])],
            },
        )
        with TestServer(app) as server:
            st1, _ = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2")
            self.assertEqual(st1, HTTPStatus.OK)
            for bid in ("dropbox", "gdrive", "archive"):
                wait_until(
                    lambda b=bid: (app.folder_cache.get_for_backend(b, "") or {}).get("complete"),
                    description=f"{bid} initial root complete",
                )
            db_calls_before = sum(1 for c in rclone.calls if c["target"].startswith("dropbox:"))
            ar_calls_before = sum(1 for c in rclone.calls if c["target"].startswith("archive:"))

            # Refresh ONLY gdrive!
            st_ref, ref_body = _http_json(
                f"{server.base_url}/refresh-cache",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=b"backend=gdrive&path=&path_schema=2",
            )
            self.assertEqual(st_ref, HTTPStatus.ACCEPTED)
            self.assertEqual(ref_body["backend"], "gdrive")

            # Re-browse: gdrive relists and picks up size 9; dropbox and archive stay cached (0 new rclone calls)!
            wait_until(
                lambda: (app.folder_cache.get_for_backend("gdrive", "") or {}).get("size") == 9,
                description="gdrive refreshed to size 9",
            )
            st2, payload2 = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2")
            self.assertEqual(st2, HTTPStatus.OK)
            self.assertEqual(payload2["rows"][0]["replicas"]["gdrive"]["size"], 9)
            self.assertEqual(sum(1 for c in rclone.calls if c["target"].startswith("dropbox:")), db_calls_before)
            self.assertEqual(sum(1 for c in rclone.calls if c["target"].startswith("archive:")), ar_calls_before)

        # Nested refresh with a stale FolderInfo root ancestor that omitted "music":
        # refresh=1 must clear stale ancestor FolderInfo records so subsequent normal
        # browse requests (even after ListingCache expires) do not fall back to ancestor_missing.
        app_nested, _, _ = self._build_four_backend_app(
            local_files={"music/misc/added/song.mp3": b"12345"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[_dir("music")])],
                "dropbox:music": [SimulatedLsjsonResponse(items=[_dir("misc")])],
                "dropbox:music/misc": [SimulatedLsjsonResponse(items=[_dir("added")])],
                "dropbox:music/misc/added": [SimulatedLsjsonResponse(items=[_file("song.mp3", 5)])],
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[_dir("Media")]),
                    SimulatedLsjsonResponse(items=[_dir("music")]),
                ],
                "gdrive:Media": [SimulatedLsjsonResponse(items=[])],
                "gdrive:music": [SimulatedLsjsonResponse(items=[_dir("misc")])],
                "gdrive:music/misc": [SimulatedLsjsonResponse(items=[_dir("added")])],
                "gdrive:music/misc/added": [SimulatedLsjsonResponse(items=[_file("song.mp3", 5)])],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
        )
        with TestServer(app_nested) as server:
            # Clear prior phase's temp cache entries for gdrive before priming stale root.
            app_nested.invalidate_backend_cache("gdrive", "", recursive=True)
            # Prime gdrive root in FolderInfo with stale ["Media"] (missing "music").
            st_root, _ = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2")
            self.assertEqual(st_root, HTTPStatus.OK)
            wait_until(
                lambda: (app_nested.folder_cache.get_for_backend("gdrive", "") or {}).get("complete"),
                description="gdrive stale root cached in FolderInfo",
            )
            # Browsing nested path hits ancestor_missing before refresh.
            st_miss, pay_miss = _http_json(
                f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=music/misc/added&path_schema=2"
            )
            self.assertEqual(st_miss, HTTPStatus.OK)
            self.assertEqual(pay_miss["selection"]["backend_states"]["gdrive"]["presence"], "missing")
            self.assertEqual(pay_miss["selection"]["backend_states"]["gdrive"]["listing_source"], "ancestor_missing")

            # Refreshing the nested path via refresh=1 recovers gdrive and must invalidate stale ancestor FolderInfo.
            st_ref, pay_ref = _http_json(
                f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=music/misc/added&refresh=1&path_schema=2"
            )
            self.assertEqual(st_ref, HTTPStatus.OK)
            self.assertEqual(pay_ref["selection"]["backend_states"]["gdrive"]["presence"], "present")
            self.assertEqual(pay_ref["rows"][0]["replicas"]["gdrive"]["state"], "present")

            # Simulate ListingCache TTL expiry: stale FolderInfo root ["Media"] must NOT resurrect ancestor_missing.
            g_adapter = app_nested.backend_registry.get("gdrive")
            app_nested.listing_cache.invalidate(g_adapter.target(""), namespace=g_adapter.cache_namespace)
            st_after, pay_after = _http_json(
                f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=music/misc/added&path_schema=2"
            )
            self.assertEqual(st_after, HTTPStatus.OK)
            self.assertEqual(pay_after["selection"]["backend_states"]["gdrive"]["presence"], "present")
            self.assertEqual(pay_after["rows"][0]["replicas"]["gdrive"]["state"], "present")

    def test_offline_and_stale_backends_stay_distinct_and_never_become_empty(self) -> None:
        app, _, _ = self._build_four_backend_app(
            local_files={"keep.txt": b"12345"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[_file("keep.txt", 5)])],
                "gdrive:": [
                    SimulatedLsjsonResponse(returncode=1, stderr=b"network unreachable"),
                    SimulatedLsjsonResponse(returncode=1, stderr=b"network unreachable"),
                ],
                "archive:vault": [
                    SimulatedLsjsonResponse(items=[_file("keep.txt", 5)]),
                    SimulatedLsjsonResponse(returncode=1, stderr=b"temporary timeout"),
                    SimulatedLsjsonResponse(returncode=1, stderr=b"temporary timeout"),
                ],
            },
        )
        app.listing_retry_delay_seconds = 0.0
        assert app.folder_cache is not None
        app.folder_cache.listing_retry_delays = ()
        with TestServer(app) as server:
            # First cold browse triggers progressive background comparison for inactive gdrive + archive.
            st1, _ = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&path_schema=2")
            self.assertEqual(st1, HTTPStatus.OK)
            wait_until(
                lambda: app.folder_cache.record_presence_for_backend("gdrive", "")[0] == PRESENCE_ERROR,
                description="gdrive background error recorded",
            )
            wait_until(
                lambda: (app.folder_cache.get_for_backend("archive", "") or {}).get("complete"),
                description="archive initial complete",
            )
            st1b, payload1 = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&path_schema=2")
            self.assertEqual(st1b, HTTPStatus.OK)
            row1 = payload1["rows"][0]
            self.assertEqual(row1["replicas"]["gdrive"]["state"], PRESENCE_ERROR)
            self.assertIsNone(row1["replicas"]["gdrive"]["equality_group"])
            self.assertEqual(row1["replicas"]["archive"]["state"], PRESENCE_PRESENT)

            # Force refresh: archive now fails -> falls back to last-good marked STALE (never present/empty!).
            st2, _ = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&refresh=1&path_schema=2")
            self.assertEqual(st2, HTTPStatus.OK)
            wait_until(
                lambda: app.folder_cache.record_presence_for_backend("archive", "")[0] == PRESENCE_ERROR,
                description="archive background refresh error recorded",
            )
            st2b, payload2 = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&path_schema=2")
            self.assertEqual(st2b, HTTPStatus.OK)
            row2 = payload2["rows"][0]
            self.assertEqual(row2["replicas"]["gdrive"]["state"], PRESENCE_ERROR)
            self.assertEqual(row2["replicas"]["archive"]["state"], PRESENCE_STALE)
            self.assertIsNone(row2["replicas"]["archive"]["equality_group"])
            self.assertFalse(row2["comparison"]["complete"])
            self.assertEqual(row2["comparison"]["equality_groups"], {"A": ["local", "dropbox"]})

    def test_active_navigation_priority_preempts_background_comparison_in_shared_queue(self) -> None:
        blocker_started = threading.Event()
        blocker_release = threading.Event()
        completion_order: list[str] = []

        def _record(label: str):
            return lambda: completion_order.append(label)

        app, _, _ = self._build_four_backend_app(
            local_files={},
            rclone_responses={
                "dropbox:blocker": [SimulatedLsjsonResponse(items=[], started_event=blocker_started, wait_event=blocker_release)],
                "dropbox:bg": [SimulatedLsjsonResponse(items=[_file("bg.txt", 2)], on_started=_record("comparison"))],
                "dropbox:active": [SimulatedLsjsonResponse(items=[_file("act.txt", 2)], on_started=_record("active"))],
            },
            workers=1,
        )
        cache = app.folder_cache
        assert cache is not None
        cache.request_for_backend("dropbox", "blocker", 10.0, priority_tier=PRIORITY_TIER_ACTIVE_DIRECT)
        wait_until(blocker_started.is_set, description="blocker started")

        # Enqueue comparison FIRST with newer page_time, then active direct SECOND on the same backend -> active MUST win!
        cache.request_for_backend("dropbox", "bg", 30.0, priority_tier=PRIORITY_TIER_COMPARISON)
        cache.request_for_backend("dropbox", "active", 20.0, priority_tier=PRIORITY_TIER_ACTIVE_DIRECT)
        blocker_release.set()

        wait_until(lambda: len(completion_order) == 2, description="both queued jobs finished")
        self.assertEqual(completion_order, ["active", "comparison"])

        # Regression: even when all worker slots are occupied by a stuck tier-0 background
        # worker job, foreground HTTP navigation MUST preempt it and never starve/hang.
        stuck_started = threading.Event()
        stuck_never_finishes = threading.Event()
        app2, _, _ = self._build_four_backend_app(
            local_files={"quick.txt": b"ok"},
            rclone_responses={
                "dropbox:stuck": [
                    SimulatedLsjsonResponse(
                        items=[],
                        started_event=stuck_started,
                        wait_event=stuck_never_finishes,
                    )
                ],
                "dropbox:": [SimulatedLsjsonResponse(items=[])],
                "gdrive:": [SimulatedLsjsonResponse(items=[])],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
            workers=1,
        )
        assert app2.folder_cache is not None
        app2.folder_cache.request_for_backend("dropbox", "stuck", 50.0, priority_tier=PRIORITY_TIER_ACTIVE_DIRECT)
        wait_until(stuck_started.is_set, description="stuck tier-0 background job started")
        with TestServer(app2) as server:
            t0 = time.monotonic()
            st_fg, pay_fg = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=local&path=&path_schema=2")
            elapsed = time.monotonic() - t0
            self.assertEqual(st_fg, HTTPStatus.OK)
            self.assertLess(elapsed, 3.0)
            self.assertTrue(any(r["display_name"] == "quick.txt" for r in pay_fg["rows"]))
        stuck_never_finishes.set()

    def test_phase2_benchmark_2_3_4_backends(self) -> None:
        """Repeatable benchmark: 2/3/4-backend cold/warm listing counts, peak concurrency, cancel/resume, comparison cost."""
        metrics: dict[str, dict] = {}
        local_files = {
            f"folder_{i}/file_{j}.txt": f"data-{i}-{j}".encode("utf-8")
            for i in range(4)
            for j in range(3)
        }
        local_root = self.create_local_root(local_files)

        def _make_remote_tree(prefix: str, size_offset: int = 0) -> dict[str, list[SimulatedLsjsonResponse]]:
            resp: dict[str, list[SimulatedLsjsonResponse]] = {
                prefix: [SimulatedLsjsonResponse(items=[_dir(f"folder_{i}") for i in range(4)])]
            }
            for i in range(4):
                target = f"{prefix}folder_{i}" if prefix.endswith(":") else f"{prefix}/folder_{i}"
                resp[target] = [
                    SimulatedLsjsonResponse(
                        items=[_file(f"file_{j}.txt", len(f"data-{i}-{j}") + size_offset) for j in range(3)]
                    )
                ]
            return resp

        all_backends = {
            "local": {"Type": "local", "Root": str(local_root), "Label": "Local", "ShortLabel": "L"},
            "dropbox": {"Type": "rclone", "Root": "dropbox:", "Label": "Dropbox", "ShortLabel": "D"},
            "gdrive": {"Type": "rclone", "Root": "gdrive:", "Label": "GDrive", "ShortLabel": "G"},
            "archive": {"Type": "rclone", "Root": "archive:vault", "Label": "Archive", "ShortLabel": "A"},
        }
        import dropbox_browser.foldercache as fc_mod
        import dropbox_browser.listingcache as lc_mod
        for count, ids in ((2, ("local", "dropbox")), (3, ("local", "dropbox", "gdrive")), (4, ("local", "dropbox", "gdrive", "archive"))):
            # Start each N-backend benchmark with clean cold disposable caches.
            for cpath in (fc_mod.CACHE_DIR, lc_mod.CACHE_DIR):
                if cpath.exists():
                    for f in cpath.glob("*.json"):
                        f.unlink(missing_ok=True)
            responses: dict[str, list[SimulatedLsjsonResponse]] = {}
            if "dropbox" in ids:
                responses.update(_make_remote_tree("dropbox:", 0))
            if "gdrive" in ids:
                responses.update(_make_remote_tree("gdrive:", 1))
            if "archive" in ids:
                responses.update(_make_remote_tree("archive:vault", 0))
            rclone = SimulatedRclone(responses)
            reg = build_backend_registry_from_config(
                {"DefaultBackend": "dropbox", "Backends": {k: all_backends[k] for k in ids}},
                rclone=rclone,
            )
            lc = ListingCacheManager(ttl_seconds=1800)
            fc = FolderCacheManager(rclone, workers=2, ttl_seconds=14 * 24 * 60 * 60, listing_cache=lc, local_root=local_root, remote="dropbox:", backend_registry=reg)
            app = DropboxBrowser(rclone, "dropbox:", local_root, folder_cache=fc, listing_cache=lc, backend_registry=reg)
            try:
                t0 = time.perf_counter()
                app.build_browse_snapshot("", "name", "asc", backend_id="dropbox")
                for bid in ids:
                    wait_until(lambda b=bid: (fc.get_for_backend(b, "") or {}).get("complete"), description=f"{count}-backend {bid} cold complete")
                cold_ms = round((time.perf_counter() - t0) * 1000, 3)
                cold_calls = len(rclone.calls)

                t1 = time.perf_counter()
                warm_snap = app.build_browse_snapshot("", "name", "asc", backend_id="dropbox")
                warm_ms = round((time.perf_counter() - t1) * 1000, 3)
                warm_extra_calls = len(rclone.calls) - cold_calls

                metrics[f"{count}_backends"] = {
                    "cold_ms": cold_ms,
                    "cold_rclone_calls": cold_calls,
                    "warm_ms": warm_ms,
                    "warm_extra_rclone_calls": warm_extra_calls,
                    "peak_global_concurrency": fc.peak_active_jobs,
                    "worker_limit": fc.worker_limit,
                    "comparison_ms": warm_snap.timings_ms["status"],
                }
                self.assertEqual(warm_extra_calls, 0)
                for bid in ids:
                    self.assertLessEqual(fc.peak_active_jobs_for_backend(bid), 2)
            finally:
                fc.shutdown()

        print("PHASE2_BENCHMARK " + json.dumps(metrics), flush=True)

    def test_recursive_subtree_digest_preserves_exact_case_and_unicode_across_clouds(self) -> None:
        app, _, _ = self._build_four_backend_app(
            local_files={},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[_dir("sub")])],
                "dropbox:sub": [SimulatedLsjsonResponse(items=[_file("Foo.txt", 5)])],
                "gdrive:": [SimulatedLsjsonResponse(items=[_dir("sub")])],
                "gdrive:sub": [SimulatedLsjsonResponse(items=[_file("foo.txt", 5)])],
                "archive:vault": [SimulatedLsjsonResponse(items=[_dir("sub")])],
                "archive:vault/sub": [SimulatedLsjsonResponse(items=[_file("Foo.txt", 5)])],
            },
            workers=2,
        )
        fc = app.folder_cache
        assert fc is not None
        for bid in ("dropbox", "gdrive", "archive"):
            fc.request_for_backend(bid, "sub", 10.0)
        for bid in ("dropbox", "gdrive", "archive"):
            wait_until(
                lambda b=bid: (fc.get_for_backend(b, "sub") or {}).get("complete"),
                description=f"{bid}:sub complete",
            )
        db_rec = fc.get_for_backend("dropbox", "sub")
        gd_rec = fc.get_for_backend("gdrive", "sub")
        ar_rec = fc.get_for_backend("archive", "sub")
        assert db_rec and gd_rec and ar_rec
        self.assertEqual(db_rec["subtree_digest"], ar_rec["subtree_digest"])
        self.assertNotEqual(db_rec["subtree_digest"], gd_rec["subtree_digest"])

        with TestServer(app) as server:
            code, body = _http_json(f"{server.base_url}/folder-info?backend=dropbox&paths=sub&path_schema=2")
            self.assertEqual(code, HTTPStatus.OK)
            groups = body["results"]["sub"]["comparison"]["equality_groups"]
            self.assertEqual(groups, {"A": ["dropbox", "archive"], "B": ["gdrive"]})

    def test_unscoped_legacy_listing_cache_never_bypasses_changed_config_or_nondefault_namespace(self) -> None:
        rclone = SimulatedRclone({
            "gdrive:": [SimulatedLsjsonResponse(items=[_file("fresh-gdrive.txt", 7)])],
        })
        reg = build_backend_registry_from_config(
            {
                "DefaultBackend": "gdrive",
                "Backends": {
                    "gdrive": {"Type": "rclone", "Root": "gdrive:", "Capabilities": {"SkipNativeDocs": False}},
                },
            },
            rclone=rclone,
        )
        lc = ListingCacheManager(ttl_seconds=1800)
        # Seed an unscoped legacy listing for the exact same remote target.
        lc.set("gdrive:", [_file("stale-legacy.txt", 1)])
        fc = FolderCacheManager(rclone, workers=1, ttl_seconds=14 * 24 * 60 * 60, listing_cache=lc, backend_registry=reg)
        self.addCleanup(fc.shutdown)
        app = DropboxBrowser(rclone, "gdrive:", None, folder_cache=fc, listing_cache=lc, backend_registry=reg)

        snap = app.build_browse_snapshot("", "name", "asc", backend_id="gdrive")
        self.assertEqual([e["name"] for e in snap.entries], ["fresh-gdrive.txt"])
        self.assertEqual(len(rclone.calls), 1)

    def test_browse_file_range_refresh_file_unified_namespace_and_same_root_isolation(self) -> None:
        """Browse -> /file (range) -> /refresh-cache -> /file shares one namespace and isolates same-root configs."""
        local_root = self.create_local_root({"local.txt": b"loc"})
        rclone = SimulatedRclone(
            {
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[_file("doc.txt", 5, item_id="id-v1")]),
                    SimulatedLsjsonResponse(items=[_file("doc.txt", 5, item_id="id-v1")]),
                    SimulatedLsjsonResponse(items=[_file("doc.txt", 11, item_id="id-v2")]),
                    SimulatedLsjsonResponse(items=[_file("doc.txt", 11, item_id="id-v2")]),
                ],
                "dropbox:": [SimulatedLsjsonResponse(items=[_file("doc.txt", 5)])],
            },
            cat_data={"gdrive:doc.txt": b"12345"},
        )
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root)},
                    "dropbox": {"Type": "rclone", "Root": "dropbox:"},
                    "gdrive_a": {"Type": "rclone", "Root": "gdrive:", "Capabilities": {"SkipNativeDocs": True}},
                    "gdrive_b": {"Type": "rclone", "Root": "gdrive:", "Capabilities": {"SkipNativeDocs": False}},
                },
            },
            rclone=rclone,
        )
        lc = ListingCacheManager(ttl_seconds=1800)
        fc = FolderCacheManager(rclone, workers=2, ttl_seconds=14 * 24 * 60 * 60, listing_cache=lc, local_root=local_root, remote="dropbox:", backend_registry=registry)
        self.addCleanup(fc.shutdown)
        app = DropboxBrowser(rclone, "dropbox:", local_root, folder_cache=fc, listing_cache=lc, backend_registry=registry)

        with TestServer(app) as server:
            # 1. Cold browse on gdrive_a populates unified namespaced ListingCache.
            st_b, _ = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=gdrive_a&path=&path_schema=2")
            self.assertEqual(st_b, HTTPStatus.OK)
            wait_until(lambda: (fc.get_for_backend("gdrive_b", "") or {}).get("complete"), description="gdrive_b complete")
            gd_lsjson_before_read = sum(1 for c in rclone.calls if c["target"] == "gdrive:" and c.get("op", "lsjson") == "lsjson")

            # 2. Warm /file + Range on gdrive_a MUST reuse browse's namespaced ListingCache (0 extra lsjson!).
            req = urllib.request.Request(
                f"{server.base_url}/file?backend=gdrive_a&path=doc.txt&path_schema=2",
                headers={"Range": "bytes=1-3"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                self.assertEqual(resp.status, HTTPStatus.PARTIAL_CONTENT)
                self.assertEqual(resp.read(), b"234")
                v1 = resp.headers.get("X-Source-Version")
                self.assertTrue(v1)
            self.assertEqual(
                sum(1 for c in rclone.calls if c["target"] == "gdrive:" and c.get("op", "lsjson") == "lsjson"),
                gd_lsjson_before_read,
            )

            # 3. Provider mutates doc.txt on gdrive: (5 -> 11 bytes). Refresh ONLY gdrive_a!
            rclone.cat_data["gdrive:doc.txt"] = b"UPDATED-123"
            st_ref, _ = _http_json(
                f"{server.base_url}/refresh-cache",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=b"backend=gdrive_a&path=&path_schema=2",
            )
            self.assertEqual(st_ref, HTTPStatus.ACCEPTED)
            wait_until(
                lambda: (fc.get_for_backend("gdrive_a", "") or {}).get("size") == 11,
                description="gdrive_a refreshed to size 11",
            )

            # 4. /file on gdrive_a immediately serves updated 11-byte content (no stale read identity!).
            with urllib.request.urlopen(f"{server.base_url}/file?backend=gdrive_a&path=doc.txt&path_schema=2", timeout=15) as resp2:
                self.assertEqual(resp2.status, HTTPStatus.OK)
                self.assertEqual(resp2.read(), b"UPDATED-123")
                self.assertNotEqual(resp2.headers.get("X-Source-Version"), v1)

            # 5. Same-root differently configured gdrive_b was NOT invalidated by gdrive_a refresh!
            self.assertEqual((fc.get_for_backend("gdrive_b", "") or {}).get("size"), 11 if False else 5)

            # 6. Phase 1 live pinned revalidation STILL rejects old v1 with 409!
            st_pin, _ = _http_json(
                f"{server.base_url}/file?backend=gdrive_a&path=doc.txt&pinned_backend=gdrive_a&pinned_version={v1}&path_schema=2"
            )
            self.assertEqual(st_pin, HTTPStatus.CONFLICT)

    def test_nested_canonical_binding_duplicate_parents_translated_local_and_poll_browse_parity(self) -> None:
        """Duplicate parents fail closed as ambiguous; translated local dirs respect reservations; poll == browse."""
        local_root = self.create_local_root({
            "colon_dir/note.txt": b"12345",
            "res_dir/exact.txt": b"99",
        })
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[_dir("colon:dir"), _dir("res:dir"), _dir("res_dir")]),
            ],
            "dropbox:colon:dir": [SimulatedLsjsonResponse(items=[_file("note.txt", 5)])],
            "dropbox:res:dir": [SimulatedLsjsonResponse(items=[_file("other.txt", 7)])],
            "dropbox:res_dir": [SimulatedLsjsonResponse(items=[_file("exact.txt", 2)])],
            "gdrive:": [
                SimulatedLsjsonResponse(items=[_dir("dup_dir", item_id="d1"), _dir("dup_dir", item_id="d2"), _dir("colon:dir")]),
            ],
            "gdrive:colon:dir": [SimulatedLsjsonResponse(items=[_file("note.txt", 5)])],
            "archive:vault": [SimulatedLsjsonResponse(items=[_dir("colon:dir")])],
            "archive:vault/colon:dir": [SimulatedLsjsonResponse(items=[_file("note.txt", 5)])],
        })
        app, _, _ = self._build_four_backend_app(
            local_files={
                "colon_dir/note.txt": b"12345",
                "res_dir/exact.txt": b"99",
            },
            rclone_responses=rclone._responses if hasattr(rclone, "_responses") else {
                "dropbox:": [SimulatedLsjsonResponse(items=[_dir("colon:dir"), _dir("res:dir"), _dir("res_dir")])],
                "dropbox:colon:dir": [SimulatedLsjsonResponse(items=[_file("note.txt", 5)])],
                "dropbox:res:dir": [SimulatedLsjsonResponse(items=[_file("other.txt", 7)])],
                "dropbox:res_dir": [SimulatedLsjsonResponse(items=[_file("exact.txt", 2)])],
                "gdrive:": [SimulatedLsjsonResponse(items=[_dir("dup_dir", item_id="d1"), _dir("dup_dir", item_id="d2"), _dir("colon:dir")])],
                "gdrive:colon:dir": [SimulatedLsjsonResponse(items=[_file("note.txt", 5)])],
                "archive:vault": [SimulatedLsjsonResponse(items=[_dir("colon:dir")])],
                "archive:vault/colon:dir": [SimulatedLsjsonResponse(items=[_file("note.txt", 5)])],
            },
            workers=2,
        )
        fc = app.folder_cache
        assert fc is not None

        with TestServer(app) as server:
            # 1. Duplicate parent on gdrive fails closed as ambiguous (never blindly lists gdrive:dup_dir/child).
            st_dup, body_dup = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=dup_dir/child&path_schema=2")
            self.assertEqual(st_dup, HTTPStatus.OK)
            self.assertEqual(body_dup["selection"]["backend_states"]["gdrive"]["presence"], PRESENCE_AMBIGUOUS)

            # 2. Populate root so cloud siblings (res:dir + res_dir) are cached for exact-first local reservation.
            st_root, _ = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&path_schema=2")
            self.assertEqual(st_root, HTTPStatus.OK)
            for bid in ("local", "dropbox", "gdrive", "archive"):
                wait_until(lambda b=bid: (fc.get_for_backend(b, "") or {}).get("complete"), description=f"{bid} root complete")

            # 3. Exact-first reservation: browsing res:dir MUST NOT steal local res_dir!
            st_res, body_res = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=res:dir&path_schema=2")
            self.assertEqual(st_res, HTTPStatus.OK)
            self.assertIn(
                body_res["selection"]["backend_states"]["local"]["presence"],
                {PRESENCE_MISSING, PRESENCE_UNSUPPORTED},
            )

            # 4. Translated nested local dir (colon:dir <-> colon_dir): poll & browse AGREE on equality across all 4!
            fc.request_for_backend("local", "colon:dir", 10.0)
            for bid in ("local", "dropbox", "gdrive", "archive"):
                wait_until(lambda b=bid: (fc.get_for_backend(b, "colon:dir") or {}).get("complete"), description=f"{bid} colon:dir complete")
            st_poll, poll_body = _http_json(f"{server.base_url}/folder-info?backend=dropbox&paths=colon:dir&path_schema=2")
            self.assertEqual(st_poll, HTTPStatus.OK)
            poll_groups = poll_body["results"]["colon:dir"]["comparison"]["equality_groups"]
            st_browse_root, root_body = _http_json(f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&path_schema=2")
            self.assertEqual(st_browse_root, HTTPStatus.OK)
            colon_row = next(r for r in root_body["rows"] if r["display_name"] == "colon:dir")
            self.assertEqual(poll_groups, {"A": ["local", "dropbox", "gdrive", "archive"]})
            self.assertEqual(colon_row["comparison"]["equality_groups"], poll_groups)

    def test_delayed_inactive_backend_does_not_stall_active_browse_and_global_io_stays_bounded(self) -> None:
        """Held inactive cloud must not stall active HTTP browse; total in-flight I/O (fg+bg) <= workers."""
        archive_started = threading.Event()
        archive_release = threading.Event()
        app, _, _ = self._build_four_backend_app(
            local_files={"fast.txt": b"12345"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[_file("fast.txt", 5)])],
                "gdrive:": [SimulatedLsjsonResponse(items=[_file("fast.txt", 5)])],
                "archive:vault": [
                    SimulatedLsjsonResponse(
                        items=[_file("fast.txt", 5)],
                        started_event=archive_started,
                        wait_event=archive_release,
                    )
                ],
            },
            workers=2,
        )
        fc = app.folder_cache
        assert fc is not None

        with TestServer(app) as server:
            t0 = time.perf_counter()
            st, payload = _http_json(
                f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=&path_schema=2&client_id=c1&nav_seq=1"
            )
            first_active_ms = round((time.perf_counter() - t0) * 1000, 3)
            self.assertEqual(st, HTTPStatus.OK)
            self.assertEqual(payload["selection"]["active_backend"], "dropbox")
            self.assertIn("archive", payload["selection"].get("pending_comparison_backends", []))
            self.assertFalse(archive_release.is_set())
            self.assertLess(first_active_ms, 2000.0)

            # Release held inactive archive and verify total foreground+background I/O never exceeded worker_limit!
            wait_until(archive_started.is_set, description="background archive comparison started")
            archive_release.set()
            wait_until(lambda: (fc.get_for_backend("archive", "") or {}).get("complete"), description="archive converged")
            self.assertLessEqual(fc.peak_in_flight_io_count, 2)
            print(
                "PHASE2_DELAYED_INACTIVE_BENCHMARK "
                + json.dumps({
                    "first_active_response_ms": first_active_ms,
                    "peak_in_flight_io_count": fc.peak_in_flight_io_count,
                    "worker_limit": fc.worker_limit,
                }),
                flush=True,
            )


if __name__ == "__main__":
    unittest.main()
