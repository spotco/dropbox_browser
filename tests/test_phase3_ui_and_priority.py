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
from dropbox_browser.foldercache import FolderCacheManager, PRIORITY_TIER_COMPARISON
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
        app = DropboxBrowser(
            rclone=rclone,
            remote="dropbox:",
            local_root=local_root,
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


if __name__ == "__main__":
    unittest.main()
