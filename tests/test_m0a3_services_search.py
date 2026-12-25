from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import urlopen

from dropbox_browser import browse_service, search_service, sync_service
from dropbox_browser.errors import BrowserError
from dropbox_browser.services import CachedSearchSession, DropboxBrowser, diff_label
from tests.app_test_support import AppTestCase
from tests.support import (
    SimulatedLsjsonResponse,
    SimulatedRclone,
    TestServer,
    remote_dir_item,
    wait_until,
)


def _file(name: str, size: int = 4, mod_time: str = "2024-01-01T12:00:00Z") -> dict:
    return {
        "Name": name,
        "Path": name,
        "IsDir": False,
        "Size": size,
        "ModTime": mod_time,
    }


def _http_json(url: str) -> dict:
    with urlopen(url, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


class PureBoundaryTests(unittest.TestCase):
    def test_browse_service_pure_helpers_merge_sort_and_status(self) -> None:
        with self.subTest("diff_label"):
            self.assertEqual(diff_label("synced"), "Synced")
            self.assertEqual(diff_label("has_diffs"), "Has Diffs")
            self.assertEqual(diff_label(None), "Loading")

        remote_items = [
            remote_dir_item("FolderA"),
            _file("beta.txt", size=12, mod_time="2025-01-02T00:00:00Z"),
            _file("alpha.txt", size=5, mod_time="2025-01-01T00:00:00Z"),
        ]
        rows = browse_service.entries_from_remote_items(remote_items, local_folder=None)
        sorted_rows = browse_service.sort_entries(rows, "name", "asc")
        self.assertEqual([r["name"] for r in sorted_rows], ["FolderA", "alpha.txt", "beta.txt"])
        self.assertEqual(
            browse_service.status_label_for_entry(sorted_rows[0], has_local_root=False),
            "Dropbox Only",
        )
        self.assertEqual(
            browse_service.file_statuses_for_entries(sorted_rows, has_local_root=False),
            {},
        )

    def test_search_service_pure_tokenization_and_candidate_matching(self) -> None:
        self.assertEqual(search_service.normalize_search_text("Alpha_Beta-01.txt"), "alpha beta 01 txt")
        self.assertEqual(search_service.tokenize_search_text("Alpha_Beta-01.txt"), ["alpha", "beta", "01", "txt"])
        self.assertEqual(search_service.root_relative_path("alpha", "alpha/nested/deep.txt"), "nested/deep.txt")
        self.assertEqual(search_service.root_relative_path("", "alpha/nested/deep.txt"), "alpha/nested/deep.txt")

        remote_items = [
            _file("deep_match.txt", size=4),
            _file("other.txt", size=4),
        ]
        cand_remote, cand_local = search_service.search_candidate_names(
            "alpha/nested",
            remote_items,
            local_folder=None,
            query_tokens=["nested", "deep"],
            search_root_path="alpha",
        )
        self.assertEqual(cand_remote, {"deep_match.txt"})
        self.assertEqual(cand_local, set())

    def test_sync_service_pure_helpers_and_facade_state_ownership(self) -> None:
        sample = Path(r"C:\tmp\100% file.txt")
        expected = '"\\\\?\\C:\\tmp\\100%% file.txt"' if os.name == "nt" else '"\\\\?\\' + str(sample.resolve()).replace("%", "%%") + '"'
        self.assertEqual(sync_service.batch_literal(sample), expected)
        progress = sync_service.BatchPlanProgress()
        progress.dispatch(3)
        progress.start()
        progress.finish()
        snap = progress.snapshot()
        self.assertEqual(snap["current"], 1)
        self.assertEqual(snap["total"], 3)
        self.assertEqual(snap["remaining"], 2)

        rclone = SimulatedRclone({})
        app = DropboxBrowser(rclone, "dropbox", local_root=None)
        self.assertIs(app._batch_plans, app._sync._batch_plans)
        self.assertIs(app._batch_plan_lock, app._sync._batch_plan_lock)


class ProgressiveSearchSessionTests(AppTestCase):
    def test_http_progressive_search_delivers_late_child_without_restart_or_duplicates(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:alpha": [
                remote_dir_item("nested"),
                _file("early_deep.txt", size=5),
            ],
            "dropbox:alpha/nested": [SimulatedLsjsonResponse(
                items=[_file("deep.txt", size=4)],
                wait_event=release,
                started_event=started,
            )],
            "dropbox:beta": [_file("other.txt", size=3)],
        })
        app = self._build_app(rclone, local_root=None, workers=2)
        assert app.listing_cache is not None and app.folder_cache is not None
        app.listing_cache.set(
            "dropbox:alpha",
            [remote_dir_item("nested"), _file("early_deep.txt", size=5)],
        )
        cache = app.folder_cache
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:alpha/nested", 10.0, consumer="browse:alpha")
        wait_until(started.is_set, description="nested listing to start")

        try:
            with TestServer(app) as server:
                start_url = (
                    f"{server.base_url}/browse/endpoints/search?"
                    + urlencode({"path": "alpha", "query": "deep", "recursive": "1", "session": "1"})
                )
                first = _http_json(start_url)
                session_id = first["session_id"]
                self.assertTrue(session_id)

                collected: list[str] = [row["path"] for row in first["results"]]
                wait_until(
                    lambda: f"search:{session_id}" in cache.demand_holders("dropbox:alpha/nested"),
                    description="search session demand on delayed child",
                )

                # Poll while child is still held: early result arrives, scan stays open.
                poll_url = (
                    f"{server.base_url}/browse/endpoints/search?"
                    + urlencode({"session": "1", "session_id": session_id})
                )
                mid = _http_json(poll_url)
                collected.extend(row["path"] for row in mid["results"])
                self.assertFalse(mid["status"]["search_scan_complete"])
                self.assertFalse(mid["status"]["complete"])

                # Navigate browse away while search is waiting on alpha/nested.
                cache.notify_page_load(11.0, page_key="beta")

                # Release the delayed child listing.
                release.set()

                def poll_until_done() -> dict | None:
                    payload = _http_json(poll_url)
                    collected.extend(row["path"] for row in payload["results"])
                    if payload["status"]["search_scan_complete"] and not payload["status"]["has_more_results"]:
                        return payload
                    return None

                final = wait_until(poll_until_done, description="progressive search completion")
                self.assertEqual(final["session_id"], session_id)
                self.assertTrue(final["status"]["complete"])
                self.assertFalse(final["status"]["pending"])
                self.assertEqual(final["status"]["missing_listing_count"], 0)
                # Both early and late results delivered, zero duplicates, exact folder scan count (alpha + nested).
                self.assertEqual(sorted(collected), ["alpha/early_deep.txt", "alpha/nested/deep.txt"])
                self.assertEqual(len(collected), len(set(collected)))
                self.assertEqual(final["status"]["scanned_folder_count"], 2)
                self.assertEqual(
                    sum(1 for call in rclone.calls if call.get("target") == "dropbox:alpha/nested"),
                    1,
                )
                wait_until(
                    lambda: f"search:{session_id}" not in cache.demand_holders("dropbox:alpha/nested"),
                    description="search demand released on completion",
                )
        finally:
            release.set()

    def test_progressive_search_pagination_across_initial_and_late_results(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:alpha": [
                remote_dir_item("nested"),
                _file("early_deep.txt", size=5),
            ],
            "dropbox:alpha/nested": [SimulatedLsjsonResponse(
                items=[
                    _file("deep_a.txt", size=4),
                    _file("deep_b.txt", size=4),
                ],
                wait_event=release,
                started_event=started,
            )],
        })
        app = self._build_app(rclone, local_root=None, workers=2)
        assert app.listing_cache is not None and app.folder_cache is not None
        app.listing_cache.set(
            "dropbox:alpha",
            [remote_dir_item("nested"), _file("early_deep.txt", size=5)],
        )
        cache = app.folder_cache
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:alpha/nested", 10.0, consumer="browse:alpha")
        wait_until(started.is_set, description="nested listing to start")

        try:
            first = app.start_cached_search_session("alpha", "deep", recursive=True, limit=1)
            session_id = first["session_id"]
            collected = [row["path"] for row in first["results"]]
            wait_until(
                lambda: f"search:{session_id}" in cache.demand_holders("dropbox:alpha/nested"),
                description="search demand on delayed child",
            )
            release.set()

            batches = 0
            def drain_one() -> dict | None:
                nonlocal batches
                payload = app.poll_cached_search_session(session_id, limit=1)
                self.assertLessEqual(len(payload["results"]), 1)
                if payload["results"]:
                    batches += 1
                    collected.extend(row["path"] for row in payload["results"])
                if payload["status"]["search_scan_complete"] and not payload["status"]["has_more_results"]:
                    return payload
                return None

            final = wait_until(drain_one, description="paginated progressive search completion")
            self.assertTrue(final["status"]["complete"])
            self.assertEqual(
                sorted(collected),
                ["alpha/early_deep.txt", "alpha/nested/deep_a.txt", "alpha/nested/deep_b.txt"],
            )
            self.assertEqual(len(collected), 3)
            self.assertGreaterEqual(batches, 2)
        finally:
            release.set()

    def test_progressive_search_terminates_cleanly_on_worker_failure(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:alpha": [remote_dir_item("broken")],
            "dropbox:alpha/broken": [SimulatedLsjsonResponse(
                exception=BrowserError(502, "simulated transient upstream error"),
                wait_event=release,
                started_event=started,
            )],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        assert app.listing_cache is not None and app.folder_cache is not None
        app.listing_cache.set("dropbox:alpha", [remote_dir_item("broken")])
        cache = app.folder_cache
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:alpha/broken", 10.0, consumer="browse:alpha")
        wait_until(started.is_set, description="broken child listing to start")

        try:
            first = app.start_cached_search_session("alpha", "deep", recursive=True)
            session_id = first["session_id"]
            wait_until(
                lambda: f"search:{session_id}" in cache.demand_holders("dropbox:alpha/broken"),
                description="search demand on broken child",
            )
            release.set()

            def poll_done() -> dict | None:
                payload = app.poll_cached_search_session(session_id)
                if payload["status"]["search_scan_complete"]:
                    return payload
                return None

            final = wait_until(poll_done, description="search termination on worker failure")
            self.assertFalse(final["status"]["complete"])
            self.assertFalse(final["status"]["pending"])
            self.assertEqual(final["status"]["missing_listing_count"], 1)
            wait_until(
                lambda: f"search:{session_id}" not in cache.demand_holders("dropbox:alpha/broken"),
                description="search demand released after worker failure",
            )
        finally:
            release.set()

    def test_progressive_search_handles_missing_directory_as_empty(self) -> None:
        rclone = SimulatedRclone({
            "dropbox:alpha": [remote_dir_item("gone")],
            "dropbox:alpha/gone": [SimulatedLsjsonResponse(
                returncode=3,
                stderr=b"2024/01/01 00:00:00 ERROR : directory not found\n",
            )],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        assert app.listing_cache is not None and app.folder_cache is not None
        app.listing_cache.set("dropbox:alpha", [remote_dir_item("gone")])

        first = app.start_cached_search_session("alpha", "deep", recursive=True)
        session_id = first["session_id"]

        def poll_done() -> dict | None:
            payload = app.poll_cached_search_session(session_id)
            if payload["status"]["search_scan_complete"]:
                return payload
            return None

        final = wait_until(poll_done, description="search completion with missing directory")
        self.assertTrue(final["status"]["complete"])
        self.assertEqual(final["status"]["missing_listing_count"], 0)

    def test_progressive_search_respects_bounded_wait_timeout(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:alpha": [remote_dir_item("stalled")],
            "dropbox:alpha/stalled": [SimulatedLsjsonResponse(
                items=[_file("deep.txt", size=4)],
                wait_event=release,
                started_event=started,
            )],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        assert app.listing_cache is not None and app.folder_cache is not None
        app.listing_cache.set("dropbox:alpha", [remote_dir_item("stalled")])
        cache = app.folder_cache
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:alpha/stalled", 10.0, consumer="browse:alpha")
        wait_until(started.is_set, description="stalled child to start")

        try:
            with (
                patch.object(CachedSearchSession, "MAX_WAIT_SECONDS", 0.12),
                patch.object(CachedSearchSession, "WAIT_POLL_INTERVAL_SECONDS", 0.02),
            ):
                first = app.start_cached_search_session("alpha", "deep", recursive=True)
                session_id = first["session_id"]

                def poll_done() -> dict | None:
                    payload = app.poll_cached_search_session(session_id)
                    if payload["status"]["search_scan_complete"]:
                        return payload
                    return None

                final = wait_until(poll_done, timeout=3.0, description="bounded timeout termination")
                self.assertFalse(final["status"]["complete"])
                self.assertEqual(final["status"]["missing_listing_count"], 1)
                wait_until(
                    lambda: f"search:{session_id}" not in cache.demand_holders("dropbox:alpha/stalled"),
                    description="search demand released after timeout",
                )
        finally:
            release.set()

    def test_progressive_search_cancel_wakes_and_releases_demand(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:alpha": [remote_dir_item("slow")],
            "dropbox:alpha/slow": [SimulatedLsjsonResponse(
                items=[_file("deep.txt", size=4)],
                wait_event=release,
                started_event=started,
            )],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        assert app.listing_cache is not None and app.folder_cache is not None
        app.listing_cache.set("dropbox:alpha", [remote_dir_item("slow")])
        cache = app.folder_cache
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:alpha/slow", 10.0, consumer="browse:alpha")
        wait_until(started.is_set, description="slow child to start")

        try:
            with TestServer(app) as server:
                first = _http_json(
                    f"{server.base_url}/browse/endpoints/search?"
                    + urlencode({"path": "alpha", "query": "deep", "recursive": "1", "session": "1"})
                )
                session_id = first["session_id"]
                wait_until(
                    lambda: f"search:{session_id}" in cache.demand_holders("dropbox:alpha/slow"),
                    description="search demand registered before cancel",
                )
                cancelled = _http_json(
                    f"{server.base_url}/browse/endpoints/search?"
                    + urlencode({"session": "1", "session_id": session_id, "cancel": "1"})
                )
                self.assertTrue(cancelled["status"]["search_scan_complete"])
                self.assertFalse(cancelled["status"]["complete"])
                wait_until(
                    lambda: f"search:{session_id}" not in cache.demand_holders("dropbox:alpha/slow"),
                    description="search demand released on cancel",
                )
        finally:
            release.set()

    def test_concurrent_independent_search_sessions_do_not_interfere(self) -> None:
        started_a = threading.Event()
        release_a = threading.Event()
        started_b = threading.Event()
        release_b = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:alpha": [remote_dir_item("child_a")],
            "dropbox:alpha/child_a": [SimulatedLsjsonResponse(
                items=[_file("deep_a.txt", size=4)],
                wait_event=release_a,
                started_event=started_a,
            )],
            "dropbox:gamma": [remote_dir_item("child_b")],
            "dropbox:gamma/child_b": [SimulatedLsjsonResponse(
                items=[_file("deep_b.txt", size=4)],
                wait_event=release_b,
                started_event=started_b,
            )],
        })
        app = self._build_app(rclone, local_root=None, workers=2)
        assert app.listing_cache is not None and app.folder_cache is not None
        app.listing_cache.set("dropbox:alpha", [remote_dir_item("child_a")])
        app.listing_cache.set("dropbox:gamma", [remote_dir_item("child_b")])
        cache = app.folder_cache

        try:
            sess_a = app.start_cached_search_session("alpha", "deep", recursive=True)
            sess_b = app.start_cached_search_session("gamma", "deep", recursive=True)
            id_a = sess_a["session_id"]
            id_b = sess_b["session_id"]
            wait_until(started_a.is_set, description="child_a to start")
            wait_until(started_b.is_set, description="child_b to start")

            # Cancel session A; session B must remain alive and deliver deep_b.txt.
            app.cancel_cached_search_session(id_a)
            wait_until(
                lambda: f"search:{id_a}" not in cache.demand_holders("dropbox:alpha/child_a"),
                description="session A demand released",
            )
            self.assertIn(f"search:{id_b}", cache.demand_holders("dropbox:gamma/child_b"))

            release_b.set()
            rows_b = [row["path"] for row in sess_b["results"]]

            def poll_b_done() -> dict | None:
                payload = app.poll_cached_search_session(id_b)
                rows_b.extend(row["path"] for row in payload["results"])
                if payload["status"]["search_scan_complete"] and not payload["status"]["has_more_results"]:
                    return payload
                return None

            final_b = wait_until(poll_b_done, description="session B completion")
            self.assertTrue(final_b["status"]["complete"])
            self.assertEqual(rows_b, ["gamma/child_b/deep_b.txt"])
        finally:
            release_a.set()
            release_b.set()

    def test_warm_cached_search_reuses_snapshot_cache_with_zero_rclone_calls(self) -> None:
        rclone = SimulatedRclone({
            "dropbox:alpha": [SimulatedLsjsonResponse(items=[remote_dir_item("nested"), _file("root_match.txt", size=2)])],
            "dropbox:alpha/nested": [SimulatedLsjsonResponse(items=[_file("nested_match.txt", size=3)])],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        assert app.folder_cache is not None
        cache = app.folder_cache
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:alpha", 10.0, consumer="browse:alpha")
        cache.request("dropbox:alpha/nested", 10.0, consumer="browse:alpha")
        wait_until(
            lambda: (cache.get("dropbox:alpha") or {}).get("complete")
            and (cache.get("dropbox:alpha/nested") or {}).get("complete"),
            description="alpha subtree cached",
        )
        calls_before = len(rclone.calls)

        first = app.build_cached_recursive_search("alpha", "match", recursive=True)
        second = app.build_cached_recursive_search("alpha", "match", recursive=True)

        self.assertEqual(len(rclone.calls), calls_before)
        self.assertTrue(first.complete)
        self.assertFalse(first.snapshot_cache_hit)
        self.assertTrue(second.complete)
        self.assertTrue(second.snapshot_cache_hit)
        self.assertEqual(
            [row["path"] for row in first.entries],
            [row["path"] for row in second.entries],
        )

    def test_identity_read_ignores_older_folder_cache_after_listing_cache_expiry(self) -> None:
        local_root = self.temp_dir / "local_identity"
        local_root.mkdir(parents=True, exist_ok=True)
        (local_root / "README.md").write_text("exact-upper", encoding="utf-8")

        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[_file("readme.md", size=11)]),
                SimulatedLsjsonResponse(items=[_file("readme.md", size=11), _file("README.md", size=11)]),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)
        assert app.listing_cache is not None and app.folder_cache is not None
        app.folder_cache.request("dropbox:", 10.0, consumer="browse:")
        wait_until(
            lambda: (app.folder_cache.get("dropbox:") or {}).get("complete"),
            description="stale folder cache primed with only readme.md",
        )
        # Expire listing_cache while folder_cache still holds the older 14-day record.
        app.listing_cache.invalidate("dropbox:")

        source = app.resolve_local_for_read("readme.md")
        self.assertEqual(source.status.value, "missing")
        self.assertNotEqual(source.physical_path.name if source.physical_path else None, "README.md")
        self.assertEqual(sum(1 for call in rclone.calls if call.get("target") == "dropbox:"), 2)

    def test_concurrent_cache_mutation_during_scan_does_not_poison_snapshot_cache(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:alpha": [SimulatedLsjsonResponse(items=[
                remote_dir_item("nested"),
                _file("old_target.txt", size=4),
            ])],
            "dropbox:alpha/nested": [SimulatedLsjsonResponse(
                items=[_file("child_target.txt", size=4)],
                wait_event=release,
                started_event=started,
            )],
        })
        app = self._build_app(rclone, local_root=None, workers=2)
        assert app.listing_cache is not None and app.folder_cache is not None
        cache = app.folder_cache
        cache.prime_direct_listing(
            "dropbox:alpha",
            [remote_dir_item("nested"), _file("old_target.txt", size=4)],
            10.0,
        )
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:alpha/nested", 10.0, consumer="browse:alpha")
        wait_until(started.is_set, description="nested child started")

        try:
            first = app.start_cached_search_session("alpha", "target", recursive=True)
            session_id = first["session_id"]
            wait_until(
                lambda: f"search:{session_id}" in cache.demand_holders("dropbox:alpha/nested"),
                description="search demand registered on nested child",
            )
            # Mutate already-scanned parent folder_cache record while child is still held.
            cache.prime_direct_listing(
                "dropbox:alpha",
                [remote_dir_item("nested"), _file("new_target.txt", size=4)],
                11.0,
            )
            release.set()

            def poll_done() -> dict | None:
                payload = app.poll_cached_search_session(session_id)
                if payload["status"]["search_scan_complete"] and not payload["status"]["has_more_results"]:
                    return payload
                return None

            wait_until(poll_done, description="in-flight session completed")

            # A subsequent search must NOT receive a poisoned snapshot cache hit with old_target.txt.
            fresh = app.build_cached_recursive_search("alpha", "target", recursive=True)
            self.assertFalse(fresh.snapshot_cache_hit)
            self.assertEqual(
                sorted(row["path"] for row in fresh.entries),
                ["alpha/nested/child_target.txt", "alpha/new_target.txt"],
            )
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
