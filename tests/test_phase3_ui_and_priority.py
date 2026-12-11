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
    PRIORITY_TIER_ACTIVE_RECURSIVE,
    PRIORITY_TIER_COMPARISON,
)
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.rclone import RcloneCancelled
from dropbox_browser.services import DropboxBrowser
from tests.support import IsolatedPathsTestCase, SimulatedLsjsonResponse, SimulatedRclone, TestServer


def _http_request(url: str, *, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    req = Request(url, method=method)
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
            ttl_seconds=300.0,
            listing_cache=app.listing_cache,
            local_root=local_root,
            remote="dropbox:",
            backend_registry=registry,
        )
        return app

    def test_concurrent_http_navigation_preempts_occupied_comparison_slot_and_resumes_cleanly(self) -> None:
        """Entry check: with workers=1 and comparison occupying the sole slot, active HTTP preempts and comparison resumes."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = _PreemptableSimulatedRclone(
                hold_target="gdrive:slowdir",
                lsjson_responses={
                    "dropbox:": [SimulatedLsjsonResponse(items=[
                        {"Name": "active.txt", "Size": 10, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                        {"Name": "target", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "dropbox:target": [SimulatedLsjsonResponse(items=[
                        {"Name": "fast.txt", "Size": 5, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:": [SimulatedLsjsonResponse(items=[
                        {"Name": "slowdir", "Size": 0, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
                    ])],
                    "gdrive:slowdir": [
                        SimulatedLsjsonResponse(items=[
                            {"Name": "done.txt", "Size": 42, "IsDir": False, "ModTime": "2026-01-02T00:00:00Z"},
                        ]),
                    ],
                },
                cat_data={},
            )
            app = self._build_multi_backend_app(tmp, rclone=rclone, workers=1)
            try:
                # Saturate the sole I/O worker slot with a tier-2 background comparison job.
                consumer = app.folder_cache.browse_consumer("", "c1", backend_id="dropbox")
                app.folder_cache.request_for_backend(
                    "gdrive",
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
                    self.assertLessEqual(app.folder_cache.peak_in_flight_io_count, 1)

                # Release and confirm the preempted comparison job cleanly resumed and completed (not failed/abandoned).
                rclone.release_hold.set()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if app.folder_cache.status_for_backend("gdrive", "slowdir") == "complete":
                        break
                    time.sleep(0.05)
                self.assertEqual(app.folder_cache.status_for_backend("gdrive", "slowdir"), "complete")
                rec = app.folder_cache.get_for_backend("gdrive", "slowdir")
                self.assertIsNotNone(rec)
                self.assertEqual(rec["size"], 42)
                self.assertEqual(rec["file_count"], 1)
            finally:
                rclone.release_hold.set()
                app.folder_cache.shutdown()

    def test_concurrent_http_navigation_preempts_occupied_tier1_recursive_slot_and_resumes_cleanly(self) -> None:
        """With workers=1 and a tier-1 recursive folder-size job occupying the sole slot (e.g. slow Dropbox crawl),
        foreground HTTP navigation to another backend (gdrive) must preempt it and never hang."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            rclone = _PreemptableSimulatedRclone(
                hold_target="dropbox:slow_backup",
                lsjson_responses={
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
                # Saturate the sole I/O worker slot with a tier-1 recursive background job on dropbox.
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
                    started = time.perf_counter()
                    st, _, body = _http_request(
                        f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path_schema=2&client_id=tab-gdrive&nav_seq=1"
                    )
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    self.assertEqual(st, HTTPStatus.OK)
                    payload = json.loads(body.decode("utf-8"))
                    row_names = {r["display_name"] for r in payload["rows"]}
                    self.assertIn("gdrive-root.txt", row_names)
                    # Foreground gdrive navigation must NOT wait for the 5-second hung dropbox job!
                    self.assertLess(elapsed_ms, 1500.0)
                    self.assertGreaterEqual(rclone.preempt_count, 1)
                    self.assertLessEqual(app.folder_cache.peak_in_flight_io_count, 1)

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
                    self.assertEqual(gdrive_state["listing_source"], "folder_cache_direct")
                    row_names = {r["display_name"] for r in p2["rows"]}
                    self.assertIn("gdrive-bonus.mp3", row_names)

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


if __name__ == "__main__":
    unittest.main()
