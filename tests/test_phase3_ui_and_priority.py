from __future__ import annotations

from http import HTTPStatus
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dropbox_browser.backends import build_backend_registry_from_config
from dropbox_browser.foldercache import (
    FolderCacheManager,
    PRIORITY_TIER_ACTIVE_DIRECT,
    PRIORITY_TIER_ACTIVE_RECURSIVE,
    PRIORITY_TIER_COMPARISON,
)
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.rclone import RcloneCancelled
from dropbox_browser.services import DropboxBrowser
from tests.support import IsolatedPathsTestCase, SimulatedLsjsonResponse, SimulatedRclone, TestServer


def _http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urlopen(req, timeout=15) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, resp.read()
    except HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()}
        return exc.code, headers, exc.read()


class _PreemptableSimulatedRclone(SimulatedRclone):
    """Simulated rclone whose held comparison target respects cancel_token preemption."""

    def __init__(self, *, hold_target: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.hold_target = hold_target
        self.hold_entered = threading.Event()
        self.release_hold = threading.Event()
        self.preempt_count = 0
        self.hold_attempts = 0
        self._state_lock = threading.Lock()

    def run(self, *args: str, cancel_token=None, **kwargs):
        if args and args[0] == "lsjson":
            target = args[-1]
            if target == self.hold_target:
                with self._state_lock:
                    self.hold_attempts += 1
                    attempt = self.hold_attempts
                if attempt == 1:
                    self.hold_entered.set()
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if cancel_token is not None and cancel_token.cancelled:
                            with self._state_lock:
                                self.preempt_count += 1
                            raise RcloneCancelled()
                        if self.release_hold.wait(timeout=0.01):
                            break
        return super().run(*args, cancel_token=cancel_token, **kwargs)


class Phase3EntryChecksAndShellTests(IsolatedPathsTestCase):
    def _build_multi_backend_app(
        self,
        tmp: Path,
        *,
        rclone: SimulatedRclone,
        workers: int = 2,
        default_backend_id: str = "dropbox",
        with_listing_cache: bool = True,
    ) -> DropboxBrowser:
        local_root = tmp / "local_root"
        local_root.mkdir(parents=True, exist_ok=True)
        (local_root / "local-only.txt").write_bytes(b"local-bytes")
        (local_root / "shared.txt").write_bytes(b"same-size-local")

        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": default_backend_id,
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
                    "locked": {
                        "Type": "rclone",
                        "Label": "Locked Cloud",
                        "ShortLabel": "K",
                        "Root": "locked:",
                        "Capabilities": {"Readable": False, "Writable": False},
                    },
                },
            },
            rclone=rclone,
        )
        listing_cache = (
            ListingCacheManager(ttl_seconds=1800.0)
            if with_listing_cache
            else None
        )
        app = DropboxBrowser(
            rclone=rclone,
            remote="dropbox:",
            local_root=local_root,
            listing_cache=listing_cache,
            client_render=True,
            backend_registry=registry,
        )
        app.folder_cache = FolderCacheManager(
            rclone=rclone,
            workers=workers,
            ttl_seconds=14 * 24 * 60 * 60,
            listing_cache=app.listing_cache,
            local_root=local_root,
            remote="dropbox:",
            backend_registry=registry,
        )
        return app

    def test_concurrent_http_navigation_preempts_occupied_comparison_slot_and_resumes_cleanly(self) -> None:
        """Entry check: with workers=1 and comparison occupying the sole slot on a backend,
        same-backend active HTTP preempts and comparison resumes cleanly."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = _PreemptableSimulatedRclone(
                hold_target="dropbox:slowdir",
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "active.txt", "Size": 10, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "target", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "slowdir", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:target": [SimulatedLsjsonResponse(items=[
                        {"Name": "fast.txt", "Size": 5, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:slowdir": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "done.txt", "Size": 42, "IsDir": False, "ModTime": "2026-01-02T00:00:00Z"},
                        ]),
                    ],
                    "gdrive:": [SimulatedLsjsonResponse(items=[])],
                },
                cat_data={},
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=1)
            try:
                # Saturate dropbox's sole I/O worker slot with a tier-2 background comparison job.
                consumer = app.folder_cache.browse_consumer("", "c1", backend_id="gdrive")
                app.folder_cache.request_for_backend(
                    "dropbox",
                    "slowdir",
                    time.time(),
                    priority_tier=PRIORITY_TIER_COMPARISON,
                    consumer=consumer,
                )
                self.assertTrue(
                    rclone.hold_entered.wait(timeout=3.0),
                    f"Comparison job did not enter held I/O slot; calls={rclone.calls!r}",
                )

                with TestServer(app) as server:
                    started = time.perf_counter()
                    st, _, body = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?path=target&backend=dropbox&path_schema=2&client_id=c2&nav_seq=1"
                    )
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    self.assertEqual(st, HTTPStatus.OK)
                    payload = json.loads(body.decode("utf-8"))
                    self.assertEqual([r["display_name"] for r in payload["rows"]], ["fast.txt"])
                    # Active HTTP navigation must not wait for the 5-second hold!
                    self.assertLess(elapsed_ms, 1500.0)
                    self.assertGreaterEqual(rclone.preempt_count, 1)
                    self.assertLessEqual(app.folder_cache.peak_in_flight_io_count_for_backend("dropbox"), 1)

                # Release and confirm the preempted comparison job cleanly resumed and completed (not failed/abandoned).
                rclone.release_hold.set()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if app.folder_cache.status_for_backend("dropbox", "slowdir") == "complete":
                        break
                    time.sleep(0.05)
                self.assertEqual(app.folder_cache.status_for_backend("dropbox", "slowdir"), "complete")
                rec = app.folder_cache.get_for_backend("dropbox", "slowdir")
                self.assertIsNotNone(rec)
                self.assertEqual(rec["size"], 42)
                self.assertEqual(rec["file_count"], 1)
            finally:
                rclone.release_hold.set()
                app.folder_cache.shutdown()

    def test_concurrent_http_navigation_preempts_occupied_tier1_recursive_slot_and_resumes_cleanly(self) -> None:
        """With workers=1 and a tier-1 recursive folder-size job occupying dropbox's sole slot:
        1. Foreground navigation to gdrive completes immediately on gdrive's isolated pool without starving or preempting dropbox.
        2. Foreground navigation to dropbox preempts the tier-1 dropbox job immediately and lets it resume cleanly."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = _PreemptableSimulatedRclone(
                hold_target="dropbox:slow_backup",
                lsjson_responses={
                    "dropbox:": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "dropbox-root.txt", "Size": 10, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        ]),
                    ],
                    "dropbox:slow_backup": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "backup.dat", "Size": 99, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        ]),
                    ],
                    "gdrive:": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "gdrive-root.txt", "Size": 12, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        ]),
                    ],
                },
                cat_data={},
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=1)
            try:
                # Saturate dropbox's sole I/O worker slot with a tier-1 recursive background job.
                consumer = app.folder_cache.browse_consumer("", "tab-dropbox", backend_id="dropbox")
                app.folder_cache.request_for_backend(
                    "dropbox",
                    "slow_backup",
                    time.time(),
                    priority_tier=PRIORITY_TIER_ACTIVE_RECURSIVE,
                    consumer=consumer,
                )
                self.assertTrue(
                    rclone.hold_entered.wait(timeout=3.0),
                    f"Tier-1 recursive job did not enter held I/O slot; calls={rclone.calls!r}",
                )

                with TestServer(app) as server:
                    # 1. Cross-backend navigation to gdrive must succeed immediately without touching dropbox's pool.
                    started = time.perf_counter()
                    st, _, body = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path_schema=2&client_id=tab-gdrive&nav_seq=1"
                    )
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    self.assertEqual(st, HTTPStatus.OK)
                    payload = json.loads(body.decode("utf-8"))
                    row_names = {r["display_name"] for r in payload["rows"]}
                    self.assertIn("gdrive-root.txt", row_names)
                    self.assertLess(elapsed_ms, 1500.0)
                    self.assertEqual(rclone.preempt_count, 0)

                    # 2. Same-backend navigation to dropbox MUST preempt the held dropbox job immediately!
                    started_db = time.perf_counter()
                    st_db, _, body_db = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path_schema=2&client_id=tab-db2&nav_seq=1"
                    )
                    elapsed_db_ms = (time.perf_counter() - started_db) * 1000.0
                    self.assertEqual(st_db, HTTPStatus.OK)
                    payload_db = json.loads(body_db.decode("utf-8"))
                    self.assertIn("dropbox-root.txt", {r["display_name"] for r in payload_db["rows"]})
                    self.assertLess(elapsed_db_ms, 1500.0)
                    self.assertGreaterEqual(rclone.preempt_count, 1)
                    self.assertLessEqual(app.folder_cache.peak_in_flight_io_count_for_backend("dropbox"), 1)

                # Release and confirm the preempted tier-1 job cleanly resumed and completed.
                rclone.release_hold.set()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if app.folder_cache.status_for_backend("dropbox", "slow_backup") == "complete":
                        break
                    time.sleep(0.05)
                self.assertEqual(app.folder_cache.status_for_backend("dropbox", "slow_backup"), "complete")
            finally:
                rclone.release_hold.set()
                app.folder_cache.shutdown()

    def test_hung_dropbox_and_gdrive_worker_pools_never_starve_each_other(self) -> None:
        """Per-backend worker pools isolate hung remotes bidirectionally:
        - A completely hung Dropbox worker pool must never starve GDrive background workers.
        - A completely hung GDrive worker pool must never starve Dropbox background workers."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            db_hung_started = threading.Event()
            db_hung_release = threading.Event()
            gd_hung_started = threading.Event()
            gd_hung_release = threading.Event()
            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:hung": [SimulatedLsjsonResponse(items=[], started_event=db_hung_started, wait_event=db_hung_release)],
                    "dropbox:healthy": [SimulatedLsjsonResponse(items=[
                        {"Name": "db-ok.txt", "Size": 7, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:hung": [SimulatedLsjsonResponse(items=[], started_event=gd_hung_started, wait_event=gd_hung_release)],
                    "gdrive:healthy": [SimulatedLsjsonResponse(items=[
                        {"Name": "gd-ok.txt", "Size": 11, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                },
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=1)
            assert app.folder_cache is not None
            try:
                # 1. Hang Dropbox's entire worker pool (workers=1).
                app.folder_cache.request_for_backend("dropbox", "hung", 10.0)
                self.assertTrue(db_hung_started.wait(timeout=3.0), "dropbox:hung did not start")

                # GDrive background worker MUST complete independently while Dropbox is completely hung.
                app.folder_cache.request_for_backend("gdrive", "healthy", 11.0)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if app.folder_cache.status_for_backend("gdrive", "healthy") == "complete":
                        break
                    time.sleep(0.02)
                self.assertEqual(app.folder_cache.status_for_backend("gdrive", "healthy"), "complete")
                self.assertEqual((app.folder_cache.get_for_backend("gdrive", "healthy") or {}).get("size"), 11)

                # Release Dropbox hang and verify reverse direction: hang GDrive's entire worker pool.
                db_hung_release.set()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if app.folder_cache.status_for_backend("dropbox", "hung") == "complete":
                        break
                    time.sleep(0.02)

                app.folder_cache.request_for_backend("gdrive", "hung", 20.0)
                self.assertTrue(gd_hung_started.wait(timeout=3.0), "gdrive:hung did not start")

                # Dropbox background worker MUST complete independently while GDrive is completely hung.
                app.folder_cache.request_for_backend("dropbox", "healthy", 21.0)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if app.folder_cache.status_for_backend("dropbox", "healthy") == "complete":
                        break
                    time.sleep(0.02)
                self.assertEqual(app.folder_cache.status_for_backend("dropbox", "healthy"), "complete")
                self.assertEqual((app.folder_cache.get_for_backend("dropbox", "healthy") or {}).get("size"), 7)
            finally:
                db_hung_release.set()
                gd_hung_release.set()
                app.folder_cache.shutdown()

    def test_page_shell_backend_selection_overflow_gates_and_route_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "shared.txt", "Size": 15, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "only-dropbox.jpg", "Size": 200, "IsDir": False, "ModTime": "2026-01-03T00:00:00Z"},
                        {"Name": "Sub", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:": [SimulatedLsjsonResponse(items=[
                        {"Name": "gdrive-pic.jpg", "Size": 300, "IsDir": False, "ModTime": "2026-01-04T00:00:00Z"},
                        {"Name": "Sub", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                },
                cat_data={},
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=2)
            try:
                with TestServer(app) as server:
                    # Shell render for non-default backend succeeds with zero rclone I/O.
                    st, _, html_bytes = _http_request(f"{server.base_url}/?backend=gdrive")
                    self.assertEqual(st, HTTPStatus.OK)
                    html_text = html_bytes.decode("utf-8")
                    self.assertIn('data-active-backend="gdrive"', html_text)
                    self.assertIn('id="browse-backend-select"', html_text)
                    self.assertIn('id="browse-active-only"', html_text)
                    self.assertIn('id="enable-to-local"', html_text)
                    self.assertIn('id="enable-write-dropbox"', html_text)
                    self.assertIn('id="sync-gates-overflow-toggle"', html_text)
                    self.assertIn('id="enable-write-backend-gdrive"', html_text)
                    self.assertEqual(rclone.calls, [])

                    # Unreadable backend returns 403; unknown returns 400.
                    st_403, _, _ = _http_request(f"{server.base_url}/?backend=locked")
                    self.assertEqual(st_403, HTTPStatus.FORBIDDEN)
                    st_400, _, _ = _http_request(f"{server.base_url}/?backend=nope")
                    self.assertEqual(st_400, HTTPStatus.BAD_REQUEST)

                    # Listing on gdrive preserves backend in folder_href/breadcrumbs/refresh_href
                    # and provides backend-scoped thumbnail_href on readable non-default rows (Phase 5A).
                    st_l, _, list_bytes = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2"
                    )
                    self.assertEqual(st_l, HTTPStatus.OK)
                    payload = json.loads(list_bytes.decode("utf-8"))
                    self.assertIn("(gdrive:", payload["page"]["title"])
                    self.assertNotIn("(dropbox:", payload["page"]["title"])
                    self.assertIn("backend=gdrive", payload["page"]["refresh_href"])
                    self.assertIn("backend=gdrive", payload["breadcrumbs"][0]["href"])
                    rows_by_name = {row["display_name"]: row for row in payload["rows"]}
                    self.assertIn("backend=gdrive", rows_by_name["Sub"]["folder_href"])
                    self.assertIsNotNone(rows_by_name["gdrive-pic.jpg"]["thumbnail_href"])
                    self.assertIn("backend=gdrive", rows_by_name["gdrive-pic.jpg"]["thumbnail_href"])
                    self.assertTrue(rows_by_name["gdrive-pic.jpg"]["readable_in_active_view"])
                    self.assertEqual(rows_by_name["gdrive-pic.jpg"]["read_source"], "gdrive")
                    # Wait for background dropbox comparison so inactive-cloud-only row appears.
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        _, _, lb2 = _http_request(
                            f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2"
                        )
                        p2 = json.loads(lb2.decode("utf-8"))
                        by_name = {r["display_name"]: r for r in p2["rows"]}
                        if "only-dropbox.jpg" in by_name:
                            inactive = by_name["only-dropbox.jpg"]
                            self.assertFalse(inactive["readable_in_active_view"])
                            self.assertIsNone(inactive["preview_href"])
                            self.assertIsNone(inactive["download_href"])
                            self.assertIsNone(inactive["thumbnail_href"])
                            self.assertEqual(inactive["metadata_source"], "dropbox")
                            self.assertEqual(inactive["size_display"], "200 B")
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("Expected inactive-cloud-only row only-dropbox.jpg to appear after comparison")
            finally:
                app.folder_cache.shutdown()

    def test_nested_folder_cached_missing_on_inactive_cloud_does_not_loop_pending_comparison(self) -> None:
        """Direct navigation to a nested path whose ancestor is uncached on an inactive cloud
        must honor a cached missing folder-cache record instead of looping pending_comparison_backends."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "music", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:music": [SimulatedLsjsonResponse(items=[
                        {"Name": "misc_10_8_2026", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:music/misc_10_8_2026": [SimulatedLsjsonResponse(items=[
                        {"Name": "track.mp3", "Size": 5, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    # gdrive does NOT have music/misc_10_8_2026 (and its parent 'music' is never listed/cached)
                    "gdrive:music/misc_10_8_2026": [
                        SimulatedLsjsonResponse(returncode=3, stderr=b"directory not found"),
                    ],
                },
                cat_data={},
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=2)
            assert app.folder_cache is not None
            try:
                with TestServer(app) as server:
                    # 1st listing enqueues background comparison for gdrive:music/misc_10_8_2026
                    st1, _, body1 = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?path=music%2Fmisc_10_8_2026&path_schema=2"
                    )
                    self.assertEqual(st1, HTTPStatus.OK)
                    p1 = json.loads(body1.decode("utf-8"))
                    self.assertIn("gdrive", p1["selection"].get("pending_comparison_backends", []))

                    # Wait until background worker caches gdrive:music/misc_10_8_2026 as missing
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        rec = app.folder_cache.get_for_backend("gdrive", "music/misc_10_8_2026")
                        if rec is not None and rec.get("presence") == "missing":
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("Expected background worker to cache gdrive:music/misc_10_8_2026 as missing")

                    # Ancestor 'gdrive:music' is uncached in ListingCache (e.g. direct deep URL or
                    # ListingCache 30m TTL expired while FolderCache 14d TTL still holds 'missing').
                    if app.listing_cache is not None:
                        gdrive_adapter = app.backend_registry.get("gdrive")
                        app.listing_cache.invalidate(gdrive_adapter.target(""), namespace=gdrive_adapter.cache_namespace)

                    st2, _, body2 = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?path=music%2Fmisc_10_8_2026&path_schema=2"
                    )
                    self.assertEqual(st2, HTTPStatus.OK)
                    p2 = json.loads(body2.decode("utf-8"))
                    pending = p2["selection"].get("pending_comparison_backends", [])
                    gdrive_state = p2["selection"]["backend_states"]["gdrive"]
                    self.assertEqual(pending, [])
                    self.assertEqual(p2["current_folder_info"]["pending_comparison_backends"], [])
                    self.assertEqual(gdrive_state["presence"], "missing")
                    self.assertEqual(gdrive_state["listing_source"], "folder_cache_missing")

                    # Confirm /folder-info agrees (gdrive is missing and NOT in direct_pending_backends)
                    st3, _, body3 = _http_request(
                        f"{server.base_url}/folder-info?paths=music%2Fmisc_10_8_2026&current=music%2Fmisc_10_8_2026&path_schema=2"
                    )
                    self.assertEqual(st3, HTTPStatus.OK)
                    p3 = json.loads(body3.decode("utf-8"))
                    info_entry = p3["results"]["music/misc_10_8_2026"]
                    self.assertNotIn("gdrive", info_entry["comparison"]["direct_pending_backends"])
                    self.assertIn("gdrive", info_entry["comparison"]["missing_backends"])
            finally:
                app.folder_cache.shutdown()

    def test_nested_folder_cached_present_and_error_on_inactive_cloud_with_uncached_ancestors(self) -> None:
        """With real ListingCache + FolderCache, deep navigation where inactive cloud's ancestors
        are uncached must also honor cached 'present' and cooldown 'error' records without looping."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "music", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:music": [SimulatedLsjsonResponse(items=[
                        {"Name": "shared_album", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "broken_album", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:music/shared_album": [SimulatedLsjsonResponse(items=[
                        {"Name": "track.mp3", "Size": 5, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:music/broken_album": [SimulatedLsjsonResponse(items=[
                        {"Name": "song.mp3", "Size": 7, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    # gdrive has music/shared_album (with an extra file) and errors on music/broken_album;
                    # its ancestor gdrive:music is never cached in ListingCache.
                    "gdrive:music/shared_album": [SimulatedLsjsonResponse(items=[
                        {"Name": "track.mp3", "Size": 5, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "gdrive-bonus.mp3", "Size": 9, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:music/broken_album": [
                        SimulatedLsjsonResponse(returncode=1, stderr=b"gdrive rate limit"),
                    ],
                },
                cat_data={},
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=2)
            assert app.folder_cache is not None
            assert app.listing_cache is not None
            try:
                with TestServer(app) as server:
                    # --- Case 1: cached present on inactive cloud with uncached ancestors ---
                    st1, _, body1 = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?path=music%2Fshared_album&path_schema=2"
                    )
                    self.assertEqual(st1, HTTPStatus.OK)
                    p1 = json.loads(body1.decode("utf-8"))
                    self.assertIn("gdrive", p1["selection"].get("pending_comparison_backends", []))

                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        rec = app.folder_cache.get_for_backend("gdrive", "music/shared_album")
                        if rec is not None and rec.get("presence") == "present":
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("Expected background worker to cache gdrive:music/shared_album as present")

                    # Clear gdrive ListingCache entries (simulating 30m TTL expiry while FolderCache holds record)
                    gdrive_adapter = app.backend_registry.get("gdrive")
                    app.listing_cache.invalidate(gdrive_adapter.target(""), namespace=gdrive_adapter.cache_namespace)
                    app.listing_cache.invalidate(gdrive_adapter.target("music"), namespace=gdrive_adapter.cache_namespace)

                    st2, _, body2 = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?path=music%2Fshared_album&path_schema=2"
                    )
                    self.assertEqual(st2, HTTPStatus.OK)
                    p2 = json.loads(body2.decode("utf-8"))
                    self.assertEqual(p2["selection"].get("pending_comparison_backends", []), [])
                    gdrive_state = p2["selection"]["backend_states"]["gdrive"]
                    self.assertEqual(gdrive_state["presence"], "present")
                    self.assertEqual(gdrive_state["listing_source"], "listing_cache_direct")
                    row_names = {r["display_name"] for r in p2["rows"]}
                    self.assertIn("gdrive-bonus.mp3", row_names)

                    # Also expire the leaf ListingCache entry: FolderCache direct_items must still satisfy browse.
                    app.listing_cache.invalidate(
                        gdrive_adapter.target("music/shared_album"),
                        namespace=gdrive_adapter.cache_namespace,
                    )
                    st2b, _, body2b = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?path=music%2Fshared_album&path_schema=2"
                    )
                    self.assertEqual(st2b, HTTPStatus.OK)
                    p2b = json.loads(body2b.decode("utf-8"))
                    self.assertEqual(p2b["selection"]["backend_states"]["gdrive"]["presence"], "present")
                    self.assertEqual(p2b["selection"]["backend_states"]["gdrive"]["listing_source"], "folder_cache_direct")
                    self.assertIn("gdrive-bonus.mp3", {r["display_name"] for r in p2b["rows"]})

                    # --- Case 2: cached error in cooldown on inactive cloud with uncached ancestors ---
                    st3, _, body3 = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?path=music%2Fbroken_album&path_schema=2"
                    )
                    self.assertEqual(st3, HTTPStatus.OK)
                    p3 = json.loads(body3.decode("utf-8"))
                    self.assertIn("gdrive", p3["selection"].get("pending_comparison_backends", []))

                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        pres, _, in_cd = app.folder_cache.record_presence_for_backend("gdrive", "music/broken_album")
                        if pres == "error" and in_cd:
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("Expected background worker to record gdrive:music/broken_album error cooldown")

                    st4, _, body4 = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?path=music%2Fbroken_album&path_schema=2"
                    )
                    self.assertEqual(st4, HTTPStatus.OK)
                    p4 = json.loads(body4.decode("utf-8"))
                    self.assertEqual(p4["selection"].get("pending_comparison_backends", []), [])
                    gdrive_err_state = p4["selection"]["backend_states"]["gdrive"]
                    self.assertEqual(gdrive_err_state["presence"], "error")
                    self.assertEqual(gdrive_err_state["listing_source"], "remote_error")
            finally:
                app.folder_cache.shutdown()

    def test_remote_web_link_supports_dropbox_and_gdrive_folder_id(self) -> None:
        """Go to Dropbox switches to Go to GDrive using Google Drive's folder ID from cached parent lsjson."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "music", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:music": [SimulatedLsjsonResponse(items=[
                        {"Name": "misc_10_8_2026", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:music/misc_10_8_2026": [SimulatedLsjsonResponse(items=[])],
                    "gdrive:": [SimulatedLsjsonResponse(items=[
                        {"Name": "music", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z", "ID": "1ROOTMUSIC"},
                    ])],
                    "gdrive:music": [SimulatedLsjsonResponse(items=[
                        {"Name": "misc_10_8_2026", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z", "ID": "1S7XQQ7Sb_wzs_uc_88UpwK7lzu2zPx0o"},
                    ])],
                    "gdrive:music/misc_10_8_2026": [SimulatedLsjsonResponse(items=[])],
                },
                cat_data={},
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=2)
            assert app.folder_cache is not None
            try:
                with TestServer(app) as server:
                    # 1. Dropbox nested folder -> dropbox.com/home/...
                    st_d, _, body_d = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=music%2Fmisc_10_8_2026&path_schema=2"
                    )
                    self.assertEqual(st_d, HTTPStatus.OK)
                    pd = json.loads(body_d.decode("utf-8"))
                    self.assertEqual(pd["page"]["remote_web_label"], "Go to Dropbox")
                    self.assertEqual(pd["page"]["remote_web_url"], "https://www.dropbox.com/home/music/misc_10_8_2026")

                    # 2. GDrive root -> drive.google.com/drive/my-drive
                    st_gr, _, body_gr = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2"
                    )
                    self.assertEqual(st_gr, HTTPStatus.OK)
                    pgr = json.loads(body_gr.decode("utf-8"))
                    self.assertEqual(pgr["page"]["remote_web_label"], "Go to GDrive")
                    self.assertEqual(pgr["page"]["remote_web_url"], "https://drive.google.com/drive/my-drive")

                    # 3. GDrive nested folder -> drive.google.com/drive/folders/<ID>
                    st_gn, _, body_gn = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=music%2Fmisc_10_8_2026&path_schema=2"
                    )
                    self.assertEqual(st_gn, HTTPStatus.OK)
                    pgn = json.loads(body_gn.decode("utf-8"))
                    self.assertEqual(pgn["page"]["remote_web_label"], "Go to GDrive")
                    self.assertEqual(
                        pgn["page"]["remote_web_url"],
                        "https://drive.google.com/drive/folders/1S7XQQ7Sb_wzs_uc_88UpwK7lzu2zPx0o",
                    )

                    # 4. Initial SSR page shell for ?backend=gdrive also renders Go to GDrive
                    st_html, _, html_bytes = _http_request(
                        f"{server.base_url}/?backend=gdrive&path=music%2Fmisc_10_8_2026&path_schema=2"
                    )
                    self.assertEqual(st_html, HTTPStatus.OK)
                    html_text = html_bytes.decode("utf-8")
                    self.assertIn("Go to GDrive", html_text)
                    self.assertIn("https://drive.google.com/drive/folders/1S7XQQ7Sb_wzs_uc_88UpwK7lzu2zPx0o", html_text)
            finally:
                app.folder_cache.shutdown()

    def test_thumbnail_generation_immediately_preempts_and_pauses_background_workers_then_resumes(self) -> None:
        """Cache-miss thumbnail generation must immediately preempt running background jobs and pause
        new background I/O until thumbnails finish, then cleanly resume; cache hits must not preempt."""
        from dropbox_browser.thumbnails import ThumbnailDescriptor, ThumbnailResult

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = _PreemptableSimulatedRclone(
                hold_target="dropbox:slow_bg_crawl",
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "photo.jpg", "Size": 100, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "slow_bg_crawl", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:slow_bg_crawl": [SimulatedLsjsonResponse(items=[
                        {"Name": "file.bin", "Size": 50, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                },
                cat_data={},
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=1)
            assert app.folder_cache is not None

            thumb_cache_file = tmp / "thumb_cache" / "photo.png"
            thumb_cache_file.parent.mkdir(parents=True, exist_ok=True)
            thumb_entered = threading.Event()
            release_thumb = threading.Event()
            fake_png = b"\x89PNG\r\n\x1a\nfake-png"

            class _FakeThumbnailService:
                def descriptor_for_resolved_source(self, resolved, *, preserve_legacy_key: bool = False):
                    return ThumbnailDescriptor(
                        source="remote",
                        rel_path=resolved.canonical_path,
                        local_path=None,
                        size_bytes=resolved.size,
                        modified_time=None,
                        thumbnail_size=64,
                        output_format="png",
                        thumbnailer_version="v1",
                        cache_key="test-photo-key",
                        cache_path=thumb_cache_file,
                        rclone_target=str(resolved.physical_path),
                        backend_id=resolved.resolved_backend_id,
                    )

                def ensure_thumbnail(self, descriptor, *, rclone_client=None):
                    if descriptor.cache_path.exists():
                        return ThumbnailResult("ready", descriptor, descriptor.cache_path, cache_hit=True)
                    thumb_entered.set()
                    release_thumb.wait(timeout=3.0)
                    descriptor.cache_path.write_bytes(fake_png)
                    return ThumbnailResult("ready", descriptor, descriptor.cache_path, cache_hit=False)

            app.thumbnail_config = object()  # type: ignore[assignment]
            app._thumbnail_service = _FakeThumbnailService()  # type: ignore[assignment]
            try:
                # 1. Start a held background folder-cache job on dropbox:slow_bg_crawl.
                consumer = app.folder_cache.browse_consumer("", "tab-bg", backend_id="dropbox")
                app.folder_cache.request_for_backend(
                    "dropbox",
                    "slow_bg_crawl",
                    time.time(),
                    priority_tier=PRIORITY_TIER_ACTIVE_RECURSIVE,
                    consumer=consumer,
                )
                self.assertTrue(rclone.hold_entered.wait(timeout=3.0), "Background job did not start")

                with TestServer(app) as server:
                    # 2. Request a cache-miss thumbnail in a background thread so we can inspect preemption while active.
                    resp_holder: list[tuple[int, bytes]] = []

                    def _fetch_thumb() -> None:
                        st, _, body = _http_request(
                            f"{server.base_url}/thumbnail?backend=dropbox&path=photo.jpg&path_schema=2"
                        )
                        resp_holder.append((st, body))

                    t = threading.Thread(target=_fetch_thumb)
                    t.start()
                    self.assertTrue(thumb_entered.wait(timeout=3.0), "Thumbnail generation did not enter")

                    # Background job MUST have been immediately preempted!
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and rclone.preempt_count < 1:
                        time.sleep(0.02)
                    self.assertGreaterEqual(rclone.preempt_count, 1)

                    # While thumbnail generation is still running, background job must stay paused (not complete!).
                    rclone.release_hold.set()
                    time.sleep(0.15)
                    self.assertNotEqual(app.folder_cache.status_for_backend("dropbox", "slow_bg_crawl"), "complete")

                    # Finish thumbnail generation -> response succeeds AND background job resumes & completes!
                    release_thumb.set()
                    t.join(timeout=5.0)
                    self.assertEqual(len(resp_holder), 1)
                    self.assertEqual(resp_holder[0][0], HTTPStatus.OK)
                    self.assertEqual(resp_holder[0][1], fake_png)

                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if app.folder_cache.status_for_backend("dropbox", "slow_bg_crawl") == "complete":
                            break
                        time.sleep(0.05)
                    self.assertEqual(app.folder_cache.status_for_backend("dropbox", "slow_bg_crawl"), "complete")

                    # 3. Cache-hit thumbnail request returns 200 OK without pausing/preempting anything.
                    st_hit, _, body_hit = _http_request(
                        f"{server.base_url}/thumbnail?backend=dropbox&path=photo.jpg&path_schema=2"
                    )
                    self.assertEqual(st_hit, HTTPStatus.OK)
                    self.assertEqual(body_hit, fake_png)
            finally:
                release_thumb.set()
                rclone.release_hold.set()
                app.folder_cache.shutdown()

    def test_remote_file_stream_immediately_preempts_and_pauses_background_workers_then_resumes(self) -> None:
        """Remote GET /file (full images, video loads, file gets, Photo Map GPS reads) must immediately
        preempt running background folder-cache workers, keep them paused while streaming, and resume."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            stream_entered = threading.Event()
            release_stream = threading.Event()
            file_bytes = b"full-image-or-video-payload-bytes"

            class _HeldCatRclone(_PreemptableSimulatedRclone):
                def open_cat(self, target: str, *, offset: int | None = None, count: int | None = None):
                    stream_entered.set()
                    release_stream.wait(timeout=3.0)
                    return super().open_cat(target, offset=offset, count=count)

            rclone = _HeldCatRclone(
                hold_target="dropbox:slow_bg_crawl",
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "full_photo.jpg", "Size": len(file_bytes), "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "slow_bg_crawl", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:slow_bg_crawl": [SimulatedLsjsonResponse(items=[
                        {"Name": "file.bin", "Size": 50, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                },
                cat_data={"dropbox:full_photo.jpg": file_bytes},
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=1)
            assert app.folder_cache is not None
            try:
                consumer = app.folder_cache.browse_consumer("", "tab-bg", backend_id="dropbox")
                app.folder_cache.request_for_backend(
                    "dropbox",
                    "slow_bg_crawl",
                    time.time(),
                    priority_tier=PRIORITY_TIER_ACTIVE_RECURSIVE,
                    consumer=consumer,
                )
                self.assertTrue(rclone.hold_entered.wait(timeout=3.0), "Background job did not start")

                with TestServer(app) as server:
                    resp_holder: list[tuple[int, bytes]] = []

                    def _fetch_file() -> None:
                        st, _, body = _http_request(
                            f"{server.base_url}/file?backend=dropbox&path=full_photo.jpg&path_schema=2"
                        )
                        resp_holder.append((st, body))

                    t = threading.Thread(target=_fetch_file)
                    t.start()
                    self.assertTrue(stream_entered.wait(timeout=3.0), "Remote /file stream did not start")

                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and rclone.preempt_count < 1:
                        time.sleep(0.02)
                    self.assertGreaterEqual(rclone.preempt_count, 1)

                    rclone.release_hold.set()
                    time.sleep(0.15)
                    self.assertNotEqual(app.folder_cache.status_for_backend("dropbox", "slow_bg_crawl"), "complete")

                    release_stream.set()
                    t.join(timeout=5.0)
                    self.assertEqual(len(resp_holder), 1)
                    self.assertEqual(resp_holder[0][0], HTTPStatus.OK)
                    self.assertEqual(resp_holder[0][1], file_bytes)

                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if app.folder_cache.status_for_backend("dropbox", "slow_bg_crawl") == "complete":
                            break
                        time.sleep(0.05)
                    self.assertEqual(app.folder_cache.status_for_backend("dropbox", "slow_bg_crawl"), "complete")
            finally:
                release_stream.set()
                rclone.release_hold.set()
                app.folder_cache.shutdown()

    def test_inactive_only_folder_shows_no_info_and_never_hangs_in_either_direction(self) -> None:
        """A folder missing on the active backend must show '—' (no info) for size/date
        with no infinite spinner or polling loop, symmetrically for both:
        - active=dropbox with gdrive-only folders (including ambiguous gdrive subtrees)
        - active=gdrive with dropbox-only folders (not yet in cache)."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "dropbox_only_dir", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                        ])
                    ],
                    "dropbox:dropbox_only_dir": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "track.mp3", "Size": 100, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        ])
                    ],
                    "dropbox:gdrive_only_ambig": [
                        SimulatedLsjsonResponse(returncode=3, stderr=b"directory not found"),
                    ],
                    "dropbox:gdrive_only_normal": [
                        SimulatedLsjsonResponse(returncode=3, stderr=b"directory not found"),
                    ],
                    "gdrive:": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "gdrive_only_ambig", "Size": 0, "IsDir": True, "ModTime": "2026-01-02T00:00:00Z"},
                            {"Name": "gdrive_only_normal", "Size": 0, "IsDir": True, "ModTime": "2026-01-02T00:00:00Z"},
                        ])
                    ],
                    "gdrive:dropbox_only_dir": [
                        SimulatedLsjsonResponse(returncode=3, stderr=b"directory not found"),
                    ],
                    "gdrive:gdrive_only_ambig": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "dup.txt", "Size": 10, "IsDir": False, "ModTime": "2026-01-02T00:00:00Z"},
                            {"Name": "dup.txt", "Size": 12, "IsDir": False, "ModTime": "2026-01-02T00:00:00Z"},
                        ])
                    ],
                    "gdrive:gdrive_only_normal": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "note.txt", "Size": 50, "IsDir": False, "ModTime": "2026-01-02T00:00:00Z"},
                        ])
                    ],
                },
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=2)
            try:
                with TestServer(app) as server:
                    # Direction 1: Active = dropbox, gdrive-only folders (both normal & internally ambiguous)
                    deadline = time.monotonic() + 5.0
                    rows_db = {}
                    while time.monotonic() < deadline:
                        st, _, body = _http_request(f"{server.base_url}/browse/endpoints/listing?path=&path_schema=2")
                        self.assertEqual(st, HTTPStatus.OK)
                        payload = json.loads(body.decode("utf-8"))
                        rows_db = {r["display_name"]: r for r in payload["rows"]}
                        if "gdrive_only_ambig" in rows_db and "gdrive_only_normal" in rows_db:
                            break
                        time.sleep(0.05)
                    self.assertIn("gdrive_only_ambig", rows_db)
                    self.assertIn("gdrive_only_normal", rows_db)

                    for fname in ("gdrive_only_ambig", "gdrive_only_normal"):
                        row = rows_db[fname]
                        self.assertEqual(row["size_display"], "—")
                        self.assertEqual(row["count_display"], "")
                        self.assertEqual(row["date_display"], "—")
                        self.assertTrue(row["metadata_complete"], f"{fname} should not show active size/date spinner")

                    # Poll /folder-info until pending_backends settles to [] for both (including ambiguous!)
                    deadline = time.monotonic() + 5.0
                    settled_db = None
                    while time.monotonic() < deadline:
                        st, _, body = _http_request(
                            f"{server.base_url}/folder-info?paths=gdrive_only_ambig&paths=gdrive_only_normal&current=&path_schema=2"
                        )
                        self.assertEqual(st, HTTPStatus.OK)
                        info = json.loads(body.decode("utf-8"))["results"]
                        amb = info["gdrive_only_ambig"]
                        norm = info["gdrive_only_normal"]
                        if (
                            amb["comparison"]["pending_backends"] == []
                            and norm["comparison"]["pending_backends"] == []
                        ):
                            settled_db = info
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(settled_db, "gdrive-only folders never settled pending_backends to []")
                    for fname in ("gdrive_only_ambig", "gdrive_only_normal"):
                        entry = settled_db[fname]
                        self.assertEqual(entry["size_display"], "—")
                        self.assertEqual(entry["count_display"], "")
                        self.assertEqual(entry["date_display"], "—")
                        self.assertTrue(entry["active_metadata_complete"])
                        self.assertEqual(entry["comparison"]["pending_backends"], [])
                    # Ambiguous subtree must still keep comparison.complete False (Phase 2 invariant)
                    self.assertFalse(settled_db["gdrive_only_ambig"]["comparison"]["complete"])
                    self.assertIn("gdrive", settled_db["gdrive_only_ambig"]["comparison"]["ambiguous_backends"])

                    # Subsequent listing must NOT re-queue settled terminal folders in pending_metadata_paths
                    st, _, body = _http_request(f"{server.base_url}/browse/endpoints/listing?path=&path_schema=2")
                    self.assertEqual(st, HTTPStatus.OK)
                    payload_after = json.loads(body.decode("utf-8"))
                    self.assertNotIn("gdrive_only_ambig", payload_after["pending_metadata_paths"])
                    self.assertNotIn("gdrive_only_normal", payload_after["pending_metadata_paths"])

                    # Direction 2 (Inverse): Active = gdrive, dropbox-only folder (clear cache first)
                    app.folder_cache.invalidate_for_backend("dropbox", "dropbox_only_dir")
                    deadline = time.monotonic() + 5.0
                    rows_gd = {}
                    while time.monotonic() < deadline:
                        st, _, body = _http_request(
                            f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2"
                        )
                        self.assertEqual(st, HTTPStatus.OK)
                        payload_gd = json.loads(body.decode("utf-8"))
                        rows_gd = {r["display_name"]: r for r in payload_gd["rows"]}
                        if "dropbox_only_dir" in rows_gd:
                            break
                        time.sleep(0.05)
                    self.assertIn("dropbox_only_dir", rows_gd)
                    db_row = rows_gd["dropbox_only_dir"]
                    self.assertEqual(db_row["size_display"], "—")
                    self.assertEqual(db_row["count_display"], "")
                    self.assertEqual(db_row["date_display"], "—")
                    self.assertTrue(db_row["metadata_complete"])

                    # Poll /folder-info for backend=gdrive on dropbox_only_dir -> must show '—' and settle
                    deadline = time.monotonic() + 5.0
                    settled_gd = None
                    while time.monotonic() < deadline:
                        st, _, body = _http_request(
                            f"{server.base_url}/folder-info?backend=gdrive&paths=dropbox_only_dir&current=&path_schema=2"
                        )
                        self.assertEqual(st, HTTPStatus.OK)
                        entry = json.loads(body.decode("utf-8"))["results"]["dropbox_only_dir"]
                        self.assertEqual(entry["size_display"], "—")
                        self.assertEqual(entry["count_display"], "")
                        self.assertEqual(entry["date_display"], "—")
                        self.assertTrue(entry["active_metadata_complete"])
                        if entry["comparison"]["pending_backends"] == []:
                            settled_gd = entry
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(settled_gd, "dropbox-only folder never settled pending_backends to [] under gdrive")
            finally:
                app.folder_cache.shutdown()

    def test_inactive_parent_listing_runs_before_active_child_crawls_and_skips_missing_gdrive_children(self) -> None:
        """Opening a folder with many active-backend subfolders (e.g. /music) must list the
        current folder on inactive backends (gdrive:music) BEFORE crawling all active child
        subfolders, and must NOT fan out blind gdrive lsjson calls for missing children."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            db_music_items = [
                {"Name": f"sub_{i}", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"}
                for i in range(6)
            ] + [
                {"Name": "misc_10_8_2026", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
            ]
            lsjson_map = {
                "dropbox:": [SimulatedLsjsonResponse(items=[
                    {"Name": "music", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                ])],
                "dropbox:music": [SimulatedLsjsonResponse(items=db_music_items)],
                "dropbox:music/misc_10_8_2026": [SimulatedLsjsonResponse(items=[
                    {"Name": "song.mp3", "Size": 1234, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                ])],
                "gdrive:": [SimulatedLsjsonResponse(items=[
                    {"Name": "music", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                ])],
                "gdrive:music": [SimulatedLsjsonResponse(items=[
                    {"Name": "misc_10_8_2026", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                ])],
                "gdrive:music/misc_10_8_2026": [SimulatedLsjsonResponse(items=[
                    {"Name": "song.mp3", "Size": 1234, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                ])],
            }
            for i in range(6):
                lsjson_map[f"dropbox:music/sub_{i}"] = [SimulatedLsjsonResponse(items=[
                    {"Name": f"f{i}.mp3", "Size": 100, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                ])]
            rclone = SimulatedRclone(lsjson_responses=lsjson_map)
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=1)
            try:
                with TestServer(app) as server:
                    st, _, body = _http_request(f"{server.base_url}/browse/endpoints/listing?path=music&path_schema=2")
                    self.assertEqual(st, HTTPStatus.OK)
                    payload = json.loads(body.decode("utf-8"))
                    # Poll /folder-info for all 7 child subfolders + current=music
                    qs = "&".join(f"paths=music%2Fsub_{i}" for i in range(6)) + "&paths=music%2Fmisc_10_8_2026&current=music&path_schema=2"
                    deadline = time.monotonic() + 5.0
                    settled = None
                    while time.monotonic() < deadline:
                        st_fi, _, fi_body = _http_request(f"{server.base_url}/folder-info?{qs}")
                        self.assertEqual(st_fi, HTTPStatus.OK)
                        res = json.loads(fi_body.decode("utf-8"))["results"]
                        misc_g = res["music/misc_10_8_2026"]["replicas"]["gdrive"]
                        sub0_g = res["music/sub_0"]["replicas"]["gdrive"]
                        if misc_g["state"] == "present" and misc_g["complete"] and sub0_g["state"] == "missing":
                            settled = res
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(settled, "gdrive:music and music/misc_10_8_2026 did not resolve cleanly")
                    for i in range(6):
                        self.assertEqual(settled[f"music/sub_{i}"]["replicas"]["gdrive"]["state"], "missing")
                    # Zero blind gdrive lsjson calls for non-existent sub_0..sub_5!
                    blind_gdrive_calls = [
                        c for c in rclone.calls
                        if "gdrive:music/sub_" in str(c)
                    ]
                    self.assertEqual(blind_gdrive_calls, [], f"Should not fan out gdrive lsjson for missing children: {blind_gdrive_calls}")
            finally:
                app.folder_cache.shutdown()

    def test_hung_tier0_background_rclone_is_preempted_and_paused_during_thumbnails(self) -> None:
        """A hung background job (even at priority_tier=0) must be immediately preempted
        and stay paused while pause_background_for_thumbnails() is active."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            hung_entered = threading.Event()
            call_count = 0
            call_lock = threading.Lock()
            allow_complete = threading.Event()

            class HungRclone(SimulatedRclone):
                def run(self, *args, cancel_token=None, **kwargs):
                    nonlocal call_count
                    target = args[-1] if args else ""
                    if target == "dropbox:hung_dir":
                        with call_lock:
                            call_count += 1
                            attempt = call_count
                        hung_entered.set()
                        if attempt == 1:
                            # Hang indefinitely until cancelled!
                            while True:
                                if cancel_token is not None and cancel_token.cancelled:
                                    raise RcloneCancelled()
                                if allow_complete.is_set():
                                    break
                                time.sleep(0.01)
                    return super().run(*args, cancel_token=cancel_token, **kwargs)

            rclone = HungRclone(
                lsjson_responses={
                    "dropbox:hung_dir": [SimulatedLsjsonResponse(items=[
                        {"Name": "a.jpg", "Size": 100, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                },
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=1)
            assert app.folder_cache is not None
            try:
                consumer = app.folder_cache.browse_consumer("hung_dir", "tab-hung", backend_id="dropbox")
                app.folder_cache.request_for_backend(
                    "dropbox",
                    "hung_dir",
                    time.time(),
                    priority_tier=PRIORITY_TIER_ACTIVE_DIRECT,
                    consumer=consumer,
                )
                self.assertTrue(hung_entered.wait(timeout=3.0), "Hung background job did not start")

                # High-priority thumbnail enters: must preempt the hung tier-0 job immediately
                # and prevent its rescheduled retry from starting while thumbnail is active.
                t0 = time.monotonic()
                with app.folder_cache.pause_background_for_thumbnails(grace_seconds=0.05):
                    elapsed_enter = time.monotonic() - t0
                    self.assertLess(elapsed_enter, 1.0, "pause_background_for_thumbnails blocked on hung job")
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and app.folder_cache.in_flight_io_count > 0:
                        time.sleep(0.01)
                    self.assertEqual(app.folder_cache.in_flight_io_count, 0)
                    time.sleep(0.15)
                    with call_lock:
                        calls_during_thumb = call_count
                    self.assertEqual(
                        calls_during_thumb,
                        1,
                        "Preempted tier-0 background job restarted during active thumbnail pause!",
                    )

                # Once thumbnail finishes, the rescheduled background job completes cleanly.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if app.folder_cache.status_for_backend("dropbox", "hung_dir") == "complete":
                        break
                    time.sleep(0.05)
                self.assertEqual(app.folder_cache.status_for_backend("dropbox", "hung_dir"), "complete")
            finally:
                allow_complete.set()
                app.folder_cache.shutdown()

    def test_hung_background_rclone_does_not_block_foreground_navigation_track_io(self) -> None:
        """When all _io_limit slots are held by hung background jobs, foreground
        track_io(priority=0, allow_preempt=True) must preempt one and proceed immediately."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            hung_entered = threading.Event()
            allow_complete = threading.Event()

            class HungRclone(SimulatedRclone):
                def run(self, *args, cancel_token=None, **kwargs):
                    target = args[-1] if args else ""
                    if target == "dropbox:hung_nav":
                        hung_entered.set()
                        while not allow_complete.is_set():
                            if cancel_token is not None and cancel_token.cancelled:
                                raise RcloneCancelled()
                            time.sleep(0.01)
                    return super().run(*args, cancel_token=cancel_token, **kwargs)

            rclone = HungRclone(
                lsjson_responses={
                    "dropbox:hung_nav": [SimulatedLsjsonResponse(items=[])],
                },
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=1)
            assert app.folder_cache is not None
            app.folder_cache._io_limit = 1
            try:
                consumer = app.folder_cache.browse_consumer("hung_nav", "tab-nav", backend_id="dropbox")
                app.folder_cache.request_for_backend(
                    "dropbox",
                    "hung_nav",
                    time.time(),
                    priority_tier=PRIORITY_TIER_ACTIVE_RECURSIVE,
                    consumer=consumer,
                )
                self.assertTrue(hung_entered.wait(timeout=3.0), "Hung background job did not start")

                t0 = time.monotonic()
                with app.folder_cache.track_io(priority=PRIORITY_TIER_ACTIVE_DIRECT, allow_preempt=True):
                    elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5, "Foreground track_io blocked on hung background job")
            finally:
                allow_complete.set()
                app.folder_cache.shutdown()

    def test_non_recursive_refresh_with_all_backends_invalidates_inactive_status(self) -> None:
        """POST /refresh-cache with recursive=0&all_backends=1 invalidates both active
        and inactive backends for the current folder so status icons re-fetch."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "music", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:music": [SimulatedLsjsonResponse(items=[
                        {"Name": "song.mp3", "Size": 100, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:": [SimulatedLsjsonResponse(items=[
                        {"Name": "music", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:music": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "song.mp3", "Size": 100, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        ]),
                        SimulatedLsjsonResponse(items=[
                            {"Name": "song.mp3", "Size": 250, "IsDir": False, "ModTime": "2026-01-02T00:00:00Z"},
                        ]),
                    ],
                },
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=2)
            try:
                with TestServer(app) as server:
                    st, _, _ = _http_request(f"{server.base_url}/browse/endpoints/listing?path=music&path_schema=2")
                    self.assertEqual(st, HTTPStatus.OK)
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        rec = app.folder_cache.get_for_backend("gdrive", "music")
                        if rec and rec.get("complete") and rec.get("size") == 100:
                            break
                        time.sleep(0.05)
                    self.assertEqual((app.folder_cache.get_for_backend("gdrive", "music") or {}).get("size"), 100)

                    # Normal UI refresh sends recursive=0&all_backends=1&backend=dropbox
                    st_ref, _, _ = _http_request(
                        f"{server.base_url}/refresh-cache",
                        method="POST",
                        data=b"path=music&backend=dropbox&recursive=0&all_backends=1&path_schema=2",
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(st_ref, HTTPStatus.ACCEPTED)
                    # GDrive cache for music must be invalidated (not stale size 100)
                    self.assertIsNone(app.folder_cache.get_for_backend("gdrive", "music"))

                    # Reloading listing + polling folder-info picks up fresh GDrive size 250!
                    st2, _, body2 = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?path=music&refresh=1&path_schema=2"
                    )
                    self.assertEqual(st2, HTTPStatus.OK)
                    payload2 = json.loads(body2.decode("utf-8"))
                    song_row = payload2["rows"][0]
                    # Immediately after refresh, GDrive status is unknown (loading) until background lsjson completes
                    self.assertIn(song_row["replicas"]["gdrive"]["state"], ("unknown", "present"))

                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        _http_request(f"{server.base_url}/folder-info?current=music&path_schema=2")
                        rec = app.folder_cache.get_for_backend("gdrive", "music")
                        if rec and rec.get("complete") and rec.get("size") == 250:
                            break
                        time.sleep(0.05)
                    self.assertEqual((app.folder_cache.get_for_backend("gdrive", "music") or {}).get("size"), 250)
            finally:
                app.folder_cache.shutdown()

    def test_lsjson_timeout_raises_rclone_timeout_error_not_type_error(self) -> None:
        """Hung rclone lsjson hitting LSJSON_TIMEOUT_SECONDS must raise RcloneTimeoutError
        (both with and without cancel_token), never TypeError."""
        import sys
        from dropbox_browser.rclone import RcloneCancelToken, RcloneClient, RcloneTimeoutError

        client = RcloneClient(sys.executable, None, log_commands=False)
        client.LSJSON_TIMEOUT_SECONDS = 0.2
        # Override command() to run a tiny python sleeper that mimics a hung lsjson
        client.command = lambda *args: [sys.executable, "-c", "import time; time.sleep(10)"]  # type: ignore[method-assign]

        with self.assertRaises(RcloneTimeoutError) as ctx1:
            client.run("lsjson", "--", "dropbox:hung", cancel_token=None, bypass_singleflight=True)
        self.assertEqual(ctx1.exception.attempts, 1)

        with self.assertRaises(RcloneTimeoutError) as ctx2:
            client.run("lsjson", "--", "dropbox:hung", cancel_token=RcloneCancelToken(), bypass_singleflight=True)
        self.assertEqual(ctx2.exception.attempts, 1)

    def test_client_render_root_shell_skips_rclone_io_on_default_backend(self) -> None:
        """With client_render=True, GET / and HEAD / render the client shell directly
        with zero rclone I/O even on the default backend (avoiding duplicate full-folder
        snapshot builds on large folders)."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:huge": [SimulatedLsjsonResponse(items=[
                        {"Name": f"img_{i:04d}.jpg", "Size": 1000 + i, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"}
                        for i in range(50)
                    ])],
                },
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=2)
            self.assertTrue(app.client_render)
            try:
                with TestServer(app) as server:
                    st, _, body = _http_request(f"{server.base_url}/?path=huge&path_schema=2")
                    self.assertEqual(st, HTTPStatus.OK)
                    self.assertIn(b'data-client-render="1"', body)
                    self.assertEqual(rclone.calls, [], "GET / in client_render mode must not invoke rclone")

                    st_head, _, head_body = _http_request(
                        f"{server.base_url}/?path=huge&path_schema=2",
                        method="HEAD",
                    )
                    self.assertEqual(st_head, HTTPStatus.OK)
                    self.assertEqual(head_body, b"")
                    self.assertEqual(rclone.calls, [], "HEAD / in client_render mode must not invoke rclone")
            finally:
                app.folder_cache.shutdown()

    def test_http_gzip_compression_for_listing_html_and_assets(self) -> None:
        """Responses >= 1024 bytes compress with gzip when Accept-Encoding allows it,
        set Vary: Accept-Encoding, and respect gzip;q=0 / omitted header."""
        import gzip

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "large", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:": [SimulatedLsjsonResponse(items=[
                        {"Name": "large", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:large": [SimulatedLsjsonResponse(items=[
                        {"Name": f"IMG_{i:05d}.jpg", "Size": 4096 + i, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"}
                        for i in range(40)
                    ])],
                    "gdrive:large": [SimulatedLsjsonResponse(items=[
                        {"Name": f"IMG_{i:05d}.jpg", "Size": 4096 + i, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"}
                        for i in range(40)
                    ])],
                },
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=2)
            try:
                with TestServer(app) as server:
                    listing_url = f"{server.base_url}/browse/endpoints/listing?path=large&path_schema=2"

                    # 1. Uncompressed when Accept-Encoding omitted
                    st_plain, hdr_plain, body_plain = _http_request(listing_url)
                    self.assertEqual(st_plain, HTTPStatus.OK)
                    self.assertNotIn("content-encoding", hdr_plain)
                    self.assertEqual(hdr_plain.get("vary"), "Accept-Encoding")
                    parsed_plain = json.loads(body_plain.decode("utf-8"))
                    self.assertEqual(len(parsed_plain["rows"]), 40)

                    # 2. Gzipped when Accept-Encoding includes gzip
                    st_gz, hdr_gz, body_gz = _http_request(
                        listing_url,
                        headers={"Accept-Encoding": "gzip, deflate, br"},
                    )
                    self.assertEqual(st_gz, HTTPStatus.OK)
                    self.assertEqual(hdr_gz.get("content-encoding"), "gzip")
                    self.assertEqual(hdr_gz.get("vary"), "Accept-Encoding")
                    self.assertLess(len(body_gz), len(body_plain) // 4)
                    decompressed = gzip.decompress(body_gz)
                    parsed_gz = json.loads(decompressed.decode("utf-8"))
                    self.assertEqual(len(parsed_gz["rows"]), 40)
                    self.assertEqual(
                        [r["path"] for r in parsed_gz["rows"]],
                        [r["path"] for r in parsed_plain["rows"]],
                    )

                    # 3. Respects gzip;q=0
                    st_q0, hdr_q0, body_q0 = _http_request(
                        listing_url,
                        headers={"Accept-Encoding": "gzip;q=0, identity;q=1"},
                    )
                    self.assertEqual(st_q0, HTTPStatus.OK)
                    self.assertNotIn("content-encoding", hdr_q0)
                    self.assertEqual(len(json.loads(body_q0.decode("utf-8"))["rows"]), 40)

                    # 4. HTML shell and CSS asset compress cleanly, and HEAD matches compressed length
                    st_html, hdr_html, body_html = _http_request(
                        f"{server.base_url}/?path=large&path_schema=2",
                        headers={"Accept-Encoding": "gzip"},
                    )
                    self.assertEqual(st_html, HTTPStatus.OK)
                    self.assertEqual(hdr_html.get("content-encoding"), "gzip")
                    self.assertEqual(hdr_html.get("vary"), "Accept-Encoding")
                    self.assertIn(b"<!doctype html>", gzip.decompress(body_html).lower())

                    st_css, hdr_css, body_css = _http_request(
                        f"{server.base_url}/assets/app.css",
                        headers={"Accept-Encoding": "gzip"},
                    )
                    self.assertEqual(st_css, HTTPStatus.OK)
                    self.assertEqual(hdr_css.get("content-encoding"), "gzip")
                    self.assertEqual(hdr_css.get("vary"), "Accept-Encoding")
                    self.assertGreater(len(gzip.decompress(body_css)), len(body_css))

                    st_head, hdr_head, body_head = _http_request(
                        f"{server.base_url}/assets/app.css",
                        method="HEAD",
                        headers={"Accept-Encoding": "gzip"},
                    )
                    self.assertEqual(st_head, HTTPStatus.OK)
                    self.assertEqual(hdr_head.get("content-encoding"), "gzip")
                    self.assertEqual(body_head, b"")
                    self.assertEqual(int(hdr_head["content-length"]), len(body_css))
            finally:
                app.folder_cache.shutdown()

    def test_compact_listing_endpoint_roundtrip_matches_full_payload_via_node(self) -> None:
        """X-Browse-Compact: 1 (and ?compact=1) shrinks the listing payload and
        hydrates via browse/compact.js to exact field-for-field parity with the full payload."""
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            local_root = tmp / "local_root"
            (local_root / "mix" / "Sub Folder").mkdir(parents=True, exist_ok=True)
            (local_root / "mix" / "photo! (1).jpg").write_bytes(b"a" * 2048)
            (local_root / "mix" / "clip.mp4").write_bytes(b"b" * 4096)
            (local_root / "mix" / "local_only.txt").write_bytes(b"local")
            (local_root / "mix" / "카페_100%.jpg").write_bytes(b"u" * 100)

            rclone = SimulatedRclone(
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "mix", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:": [SimulatedLsjsonResponse(items=[
                        {"Name": "mix", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:mix": [SimulatedLsjsonResponse(items=[
                        {"Name": "photo! (1).jpg", "Size": 2048, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "clip.mp4", "Size": 4096, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "cloud_only.pdf", "Size": 512, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "카페_100%.jpg", "Size": 100, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "Sub Folder", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:mix": [SimulatedLsjsonResponse(items=[
                        {"Name": "photo! (1).jpg", "Size": 2048, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "clip.mp4", "Size": 9999, "IsDir": False, "ModTime": "2026-01-02T00:00:00Z"},
                        {"Name": "dup.txt", "Size": 10, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "dup.txt", "Size": 12, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "Sub Folder", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                },
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=2)
            try:
                with TestServer(app) as server:
                    # Wait until gdrive:mix cache is populated so both requests compare the same state
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        _http_request(f"{server.base_url}/browse/endpoints/listing?path=mix&path_schema=2")
                        rec = app.folder_cache.get_for_backend("gdrive", "mix")
                        if rec is not None:
                            break
                        time.sleep(0.05)

                    url = f"{server.base_url}/browse/endpoints/listing?path=mix&path_schema=2"
                    st_full, _, body_full = _http_request(url)
                    st_cmp, _, body_cmp = _http_request(url, headers={"X-Browse-Compact": "1"})
                    st_qp, _, body_qp = _http_request(url + "&compact=1")
                    self.assertEqual(st_full, HTTPStatus.OK)
                    self.assertEqual(st_cmp, HTTPStatus.OK)
                    self.assertEqual(st_qp, HTTPStatus.OK)

                    full_payload = json.loads(body_full.decode("utf-8"))
                    cmp_payload = json.loads(body_cmp.decode("utf-8"))
                    qp_payload = json.loads(body_qp.decode("utf-8"))
                    self.assertEqual(cmp_payload.get("compact_schema"), 1)
                    self.assertEqual(qp_payload.get("compact_schema"), 1)
                    self.assertNotIn("compact_schema", full_payload)
                    self.assertLess(len(body_cmp), len(body_full))

                    compact_js = Path(__file__).resolve().parents[1] / "dropbox_browser" / "assets" / "js" / "browse" / "compact.js"
                    script = (
                        "const fs = require('fs');"
                        "const { pathToFileURL } = require('url');"
                        "(async () => {"
                        "  const { hydrateBrowseListingPayload, materializeBrowseRow } = await import(pathToFileURL(process.argv[1]).href);"
                        "  const data = JSON.parse(fs.readFileSync(0, 'utf8'));"
                        "  hydrateBrowseListingPayload(data);"
                        "  process.stdout.write(JSON.stringify(data.rows.map(materializeBrowseRow)));"
                        "})();"
                    )
                    proc = subprocess.run(
                        [node, "-e", script, str(compact_js)],
                        input=body_cmp,
                        capture_output=True,
                        check=True,
                        timeout=15,
                    )
                    hydrated_rows = json.loads(proc.stdout.decode("utf-8"))
                    # Normalize live local snapshot cached_at timestamps between the two HTTP requests
                    def _strip_live_cached_at(rows_list):
                        cleaned = []
                        for r in rows_list:
                            rc = dict(r)
                            if isinstance(rc.get("replicas"), dict):
                                rc["replicas"] = {
                                    bid: {k: (None if k == "cached_at" else v) for k, v in rep.items()}
                                    for bid, rep in rc["replicas"].items()
                                }
                            cleaned.append(rc)
                        return cleaned

                    self.assertEqual(_strip_live_cached_at(hydrated_rows), _strip_live_cached_at(full_payload["rows"]))
            finally:
                app.folder_cache.shutdown()


if __name__ == "__main__":
    unittest.main()
