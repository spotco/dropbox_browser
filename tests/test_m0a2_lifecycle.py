"""M0a.2 architectural lifecycle, concurrency, generation-safety, and write-revalidation tests."""
from __future__ import annotations

import json
import threading
import time
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

import dropbox_browser.foldercache as foldercache_module
from dropbox_browser.errors import BrowserError
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.paths import AmbiguousPathError
from dropbox_browser.rclone import RcloneClient

try:
    from tests.app_test_support import AppTestCase
    from tests.support import (
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        remote_dir_item,
        remote_file_item,
        wait_until,
    )
except ImportError:
    from app_test_support import AppTestCase
    from support import (
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        remote_dir_item,
        remote_file_item,
        wait_until,
    )


def _file(name: str, size: int = 4) -> dict:
    return {
        "Name": name,
        "Path": name,
        "IsDir": False,
        "Size": size,
        "ModTime": "2024-01-01T12:00:00Z",
    }


def _lsjson_count(rclone: SimulatedRclone, target: str | None = None) -> int:
    return sum(
        1
        for call in rclone.calls
        if call["args"] and call["args"][0] == "lsjson" and (target is None or call["target"] == target)
    )


class IndependentClientDemandTests(AppTestCase):
    def test_two_independent_browser_clients_do_not_cancel_each_other(self) -> None:
        blocker_started = threading.Event()
        blocker_release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:blocker": [SimulatedLsjsonResponse(items=[_file("b.txt")], wait_event=blocker_release, started_event=blocker_started)],
            "dropbox:alpha": [SimulatedLsjsonResponse(items=[remote_dir_item("child")])],
            "dropbox:alpha/child": [SimulatedLsjsonResponse(items=[_file("a.txt", 7)])],
            "dropbox:beta": [SimulatedLsjsonResponse(items=[_file("beta.txt", 3)])],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None

        # Hold the single worker so client A's folder stays queued.
        cache.request("dropbox:blocker", 1.0, consumer="scheduler")
        wait_until(blocker_started.is_set, description="blocker start")

        cache.notify_page_load(10.0, page_key="alpha", client_id="tab-A", nav_seq=1)
        cache.request("dropbox:alpha", 10.0, consumer=cache.browse_consumer("alpha", "tab-A"))

        # Client B navigates to beta and then gamma; Client A's queued work must survive.
        cache.notify_page_load(20.0, page_key="beta", client_id="tab-B", nav_seq=1)
        cache.request("dropbox:beta", 20.0, consumer=cache.browse_consumer("beta", "tab-B"))
        cache.notify_page_load(30.0, page_key="gamma", client_id="tab-B", nav_seq=2)

        blocker_release.set()

        alpha_data = wait_until(
            lambda: cache.get("dropbox:alpha") if (cache.get("dropbox:alpha") or {}).get("complete") else None,
            description="client A subtree completion despite client B navigation",
        )
        self.assertEqual(alpha_data["size"], 7)
        self.assertEqual(alpha_data["file_count"], 1)
        # Client B left beta while it was still queued, so beta was abandoned.
        self.assertIsNone(cache.get("dropbox:beta"))
        self.assertEqual(_lsjson_count(rclone, "dropbox:beta"), 0)
        # Completed paths clear their demand entries to prevent unbounded retention.
        self.assertEqual(cache.demand_holders("dropbox:alpha"), frozenset())
        self.assertEqual(cache.demand_holders("dropbox:alpha/child"), frozenset())

    def test_overlapping_ownership_and_late_stale_poll_do_not_leak_demand(self) -> None:
        blocker_started = threading.Event()
        blocker_release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:blocker": [SimulatedLsjsonResponse(items=[_file("b.txt")], wait_event=blocker_release, started_event=blocker_started)],
            "dropbox:shared": [SimulatedLsjsonResponse(items=[_file("s.txt", 5)])],
            "dropbox:other": [SimulatedLsjsonResponse(items=[_file("o.txt", 2)])],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None

        cache.request("dropbox:blocker", 1.0, consumer="scheduler")
        wait_until(blocker_started.is_set, description="blocker start")

        cache.notify_page_load(10.0, page_key="shared", client_id="tab-A", nav_seq=1)
        cache.request("dropbox:shared", 10.0, consumer=cache.browse_consumer("shared", "tab-A"))
        cache.notify_page_load(11.0, page_key="shared", client_id="tab-B", nav_seq=1)
        cache.request("dropbox:shared", 11.0, consumer=cache.browse_consumer("shared", "tab-B"))

        # Client A navigates away (nav_seq=2); Client B still owns shared.
        cache.notify_page_load(12.0, page_key="other", client_id="tab-A", nav_seq=2)
        self.assertEqual(cache.demand_holders("dropbox:shared"), frozenset({"browse:tab-B:shared"}))

        # A delayed HTTP poll from Client A's old nav_seq=1 must NOT re-retain shared.
        with TestServer(app) as server:
            server.get_json("/folder-info?paths=shared&current=shared&client_id=tab-A&nav_seq=1")
            self.assertEqual(cache.demand_holders("dropbox:shared"), frozenset({"browse:tab-B:shared"}))

            # Release worker: shared completes for Client B.
            blocker_release.set()
            data = wait_until(
                lambda: cache.get("dropbox:shared") if (cache.get("dropbox:shared") or {}).get("complete") else None,
                description="shared folder completes for remaining owner",
            )
            self.assertEqual(data["size"], 5)
            self.assertEqual(cache.demand_holders("dropbox:shared"), frozenset())

    def test_new_owner_acquires_unfinished_descendants_and_resumes_after_child_failure(self) -> None:
        child_started = threading.Event()
        child_release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:parent": [SimulatedLsjsonResponse(items=[remote_dir_item("child")])],
            "dropbox:parent/child": [
                SimulatedLsjsonResponse(returncode=1, stderr=b"transient error", wait_event=child_release, started_event=child_started),
                SimulatedLsjsonResponse(items=[_file("recovered.txt", 9)]),
            ],
        })
        app = self._build_app(
            rclone,
            local_root=None,
            workers=1,
            listing_retry_delays=(),
            listing_failure_cooldown_seconds=0.0,
        )
        cache = app.folder_cache
        assert cache is not None

        cache.notify_page_load(10.0, page_key="parent", client_id="tab-A", nav_seq=1)
        cache.request("dropbox:parent", 10.0, consumer=cache.browse_consumer("parent", "tab-A"))
        wait_until(child_started.is_set, description="child listing start")

        # Client B also requests already-direct-done parent; it must inherit demand on child.
        cache.notify_page_load(11.0, page_key="parent", client_id="tab-B", nav_seq=1)
        cache.request("dropbox:parent", 11.0, consumer=cache.browse_consumer("parent", "tab-B"))
        self.assertIn("browse:tab-B:parent", cache.demand_holders("dropbox:parent/child"))

        # Client A leaves; child fails on first attempt.
        cache.notify_page_load(12.0, page_key="other", client_id="tab-A", nav_seq=2)
        child_release.set()
        wait_until(
            lambda: any(
                ev["event"] == "folder_listing_failed" and ev.get("remote_path") == "dropbox:parent/child"
                for ev in self.read_trace_events()
            ),
            description="child listing failure",
        )
        # Parent must remain partial (not complete with zero metadata).
        self.assertFalse((cache.get("dropbox:parent") or {}).get("complete"))

        # Client B polls/requests parent again after cooldown (0s): resumes failed child cleanly.
        cache.request("dropbox:parent", 13.0, consumer=cache.browse_consumer("parent", "tab-B"))
        parent_data = wait_until(
            lambda: cache.get("dropbox:parent") if (cache.get("dropbox:parent") or {}).get("complete") else None,
            description="parent completion after child recovery",
        )
        self.assertEqual(parent_data["size"], 9)
        self.assertEqual(parent_data["file_count"], 1)


class GenerationSafeListingTests(AppTestCase):
    def test_foreground_listing_invalidated_in_flight_does_not_refill_or_prime_stale_data(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:race": [
                SimulatedLsjsonResponse(items=[_file("stale.txt", 1)], wait_event=release, started_event=started),
                SimulatedLsjsonResponse(items=[_file("fresh.txt", 8)]),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        assert app.listing_cache is not None and app.folder_cache is not None

        result_holder: dict = {}

        def run_foreground() -> None:
            result_holder["entries"] = app.list_entries("race")

        t = threading.Thread(target=run_foreground, daemon=True)
        t.start()
        wait_until(started.is_set, description="foreground lsjson to start")

        # Invalidate both caches while foreground lsjson is in flight.
        app.listing_cache.invalidate("dropbox:race")
        app.folder_cache.invalidate("dropbox:race")
        release.set()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())

        # Neither ListingCache nor FolderCache may hold the stale pre-invalidation listing.
        self.assertIsNone(app.listing_cache.get("dropbox:race"))
        self.assertIsNone(app.folder_cache.get("dropbox:race"))

        # Subsequent request fetches the fresh listing.
        fresh_entries = app.list_entries("race")
        self.assertEqual([e["name"] for e in fresh_entries], ["fresh.txt"])

    def test_failed_unlink_on_invalidate_still_hides_stale_disk_records(self) -> None:
        rclone = SimulatedRclone({
            "dropbox:locked": [SimulatedLsjsonResponse(items=[_file("old.txt", 3)])],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        assert app.listing_cache is not None and app.folder_cache is not None

        app.listing_cache.set("dropbox:locked", [_file("old.txt", 3)])
        app.folder_cache.request("dropbox:locked", 10.0)
        wait_until(
            lambda: (app.folder_cache.get("dropbox:locked") or {}).get("complete"),
            description="initial completion before failed unlink",
        )
        self.assertTrue(app.listing_cache._cache_path("dropbox:locked").exists())
        self.assertTrue(app.folder_cache._cache_path("dropbox:locked").exists())

        def deny_unlink(self_path: Path, *args, **kwargs):
            if self_path.suffix == ".json":
                err = PermissionError(13, "Access is denied")
                err.winerror = 5
                raise err
            return original_unlink(self_path, *args, **kwargs)

        original_unlink = Path.unlink
        with patch.object(Path, "unlink", deny_unlink):
            app.listing_cache.invalidate("dropbox:locked")
            app.folder_cache.invalidate("dropbox:locked")

        # Disk files remain due to simulated Windows lock, yet both caches treat them as invalid.
        self.assertTrue(app.listing_cache._cache_path("dropbox:locked").exists())
        self.assertTrue(app.folder_cache._cache_path("dropbox:locked").exists())
        self.assertIsNone(app.listing_cache.get("dropbox:locked"))
        self.assertIsNone(app.folder_cache.get("dropbox:locked"))

    def test_rclone_singleflight_isolates_different_flight_keys_and_bypass(self) -> None:
        client = RcloneClient("rclone", None, log_commands=False)
        first_started = threading.Event()
        first_release = threading.Event()
        calls: list[int] = []
        calls_lock = threading.Lock()

        def fake_subprocess_run(cmd, **kwargs):
            with calls_lock:
                calls.append(len(calls) + 1)
                call_num = len(calls)
            if call_num == 1:
                first_started.set()
                first_release.wait(timeout=5)
                stdout = b'[{"Name":"v1.txt","Path":"v1.txt","IsDir":false,"Size":1}]'
            else:
                stdout = b'[{"Name":"v2.txt","Path":"v2.txt","IsDir":false,"Size":2}]'
            from subprocess import CompletedProcess
            return CompletedProcess(cmd, 0, stdout, b"")

        with patch("dropbox_browser.rclone.subprocess.run", side_effect=fake_subprocess_run):
            res1: dict = {}
            t1 = threading.Thread(
                target=lambda: res1.setdefault("items", client.lsjson("dropbox:x", flight_key=1)),
                daemon=True,
            )
            t1.start()
            wait_until(first_started.is_set, description="flight 1 start")

            # Different flight_key (generation 2) must NOT join flight 1!
            items2 = client.lsjson("dropbox:x", flight_key=2)
            # bypass_singleflight=True must also NOT join flight 1!
            items3 = client.lsjson("dropbox:x", bypass_singleflight=True)

            first_release.set()
            t1.join(timeout=5)

        self.assertEqual([i["Name"] for i in res1["items"]], ["v1.txt"])
        self.assertEqual([i["Name"] for i in items2], ["v2.txt"])
        self.assertEqual([i["Name"] for i in items3], ["v2.txt"])
        self.assertEqual(len(calls), 3)


class BatchConfirmationLiveRevalidationTests(AppTestCase):
    def test_batch_confirmation_bypasses_listing_cache_and_rejects_type_change_or_duplicate(self) -> None:
        local_root = self.create_local_root({"doc.txt": b"local"})
        # First lsjson (planning) sees no remote doc.txt; second lsjson (confirmation)
        # sees a remote FOLDER named doc.txt even though listing_cache still has [].
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[]),
                SimulatedLsjsonResponse(items=[remote_dir_item("doc.txt")]),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        assert app.listing_cache is not None
        app.listing_cache.set("dropbox:", [])

        plan = app.plan_batch_sync("", "local_to_dropbox_all", recursive=False)
        self.assertEqual(len(plan["groups"]["local_to_dropbox"]), 1)

        # Confirmation must bypass listing_cache and reject the file->dir conflict!
        with self.assertRaises(AmbiguousPathError):
            app.batch_sync_operations(plan)
        self.assertEqual(_lsjson_count(rclone, "dropbox:"), 2)


class AtomicWindowsReplaceRecoveryTests(AppTestCase):
    def test_denied_replace_never_truncates_target_and_recovers_via_deferred_flush(self) -> None:
        rclone = SimulatedRclone({
            "dropbox:atomic": [SimulatedLsjsonResponse(items=[_file("good.txt", 12)])],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None

        target_path = cache._cache_path("dropbox:atomic")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        sentinel = json.dumps({"remote_path": "dropbox:atomic", "sentinel": "intact", "complete": False})
        target_path.write_text(sentinel, encoding="utf-8")

        deny_flag = {"deny": True}
        original_replace = Path.replace

        def flaky_replace(self_path: Path, dst: Path):
            if deny_flag["deny"] and self_path.suffix == ".tmp" and dst == target_path:
                err = PermissionError(13, "Access is denied")
                err.winerror = 5
                raise err
            return original_replace(self_path, dst)

        with patch.object(Path, "replace", flaky_replace):
            with patch.object(Path, "write_bytes", side_effect=AssertionError("non-atomic write_bytes must not be used")):
                cache.request("dropbox:atomic", 10.0)
                wait_until(
                    lambda: any(
                        ev["event"] == "cache_write_replace_deferred" and ev.get("remote_path") == "dropbox:atomic"
                        for ev in self.read_trace_events()
                    ),
                    description="deferred atomic replace trace event",
                )
                # Worker stays alive, in-memory record is authoritative, and disk was NOT truncated!
                self.assertTrue(cache._workers[0].is_alive())
                self.assertEqual((cache.get("dropbox:atomic") or {}).get("size"), 12)
                self.assertEqual(json.loads(target_path.read_text(encoding="utf-8"))["sentinel"], "intact")

                # Once the lock clears, the deferred flush timer writes the complete record atomically.
                deny_flag["deny"] = False
                on_disk = wait_until(
                    lambda: (
                        json.loads(target_path.read_text(encoding="utf-8"))
                        if json.loads(target_path.read_text(encoding="utf-8")).get("complete")
                        else None
                    ),
                    description="deferred flush completes on disk after lock clears",
                )
        self.assertEqual(on_disk["size"], 12)
        self.assertTrue(on_disk["complete"])

    def test_native_windows_os_exclusive_lock_defers_and_recovers_without_truncation(self) -> None:
        """Observed Windows OS behavior: an exclusively-held target cache file causes real PermissionError."""
        import sys
        if sys.platform != "win32":
            self.skipTest("Windows-only native OS file-lock test")
        import ctypes

        rclone = SimulatedRclone({
            "dropbox:winlock": [SimulatedLsjsonResponse(items=[_file("native.txt", 17)])],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None

        target_path = cache._cache_path("dropbox:winlock")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        sentinel = json.dumps({"remote_path": "dropbox:winlock", "sentinel": "os-intact", "complete": False})
        target_path.write_text(sentinel, encoding="utf-8")

        GENERIC_READ = 0x80000000
        OPEN_EXISTING = 3
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateFileW.restype = ctypes.c_void_p
        handle = kernel32.CreateFileW(str(target_path), GENERIC_READ, 0, None, OPEN_EXISTING, 0, None)
        self.assertNotEqual(handle, INVALID_HANDLE_VALUE, "CreateFileW exclusive handle failed")
        try:
            cache.request("dropbox:winlock", 10.0)
            wait_until(
                lambda: any(
                    ev["event"] == "cache_write_replace_deferred" and ev.get("remote_path") == "dropbox:winlock"
                    for ev in self.read_trace_events()
                ),
                description="observed Windows OS replace deferral",
            )
            self.assertTrue(cache._workers[0].is_alive())
            self.assertEqual((cache.get("dropbox:winlock") or {}).get("size"), 17)
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))

        def _read_complete_record() -> dict[str, Any] | None:
            try:
                raw = target_path.read_text(encoding="utf-8")
            except PermissionError:
                return None
            payload = json.loads(raw)
            return payload if payload.get("complete") else None

        on_disk = wait_until(
            _read_complete_record,
            description="native Windows deferred flush completes after handle closed",
        )
        self.assertEqual(on_disk["size"], 17)
        self.assertTrue(on_disk["complete"])


class ParentCompletionBarrierTests(AppTestCase):
    def test_parent_waits_for_all_siblings_even_when_first_child_is_already_complete(self) -> None:
        c2_started = threading.Event()
        c2_release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:root": [SimulatedLsjsonResponse(items=[remote_dir_item("c1"), remote_dir_item("c2")])],
            "dropbox:root/c1": [SimulatedLsjsonResponse(items=[_file("one.txt", 10)])],
            "dropbox:root/c2": [SimulatedLsjsonResponse(items=[_file("two.txt", 20)], wait_event=c2_release, started_event=c2_started)],
        })
        app = self._build_app(rclone, local_root=None, workers=2)
        cache = app.folder_cache
        assert cache is not None

        # Complete c1 independently first.
        cache.request("dropbox:root/c1", 5.0)
        wait_until(lambda: (cache.get("dropbox:root/c1") or {}).get("complete"), description="c1 pre-completion")

        # Now request root with a browse consumer. c1 is complete, c2 is gated.
        cache.notify_page_load(10.0, page_key="root", client_id="tab-1", nav_seq=1)
        cache.request("dropbox:root", 10.0, consumer=cache.browse_consumer("root", "tab-1"))
        wait_until(c2_started.is_set, description="c2 started")

        # Parent must NOT have completed prematurely and must still hold demand on c2!
        self.assertFalse((cache.get("dropbox:root") or {}).get("complete"))
        self.assertIn("browse:tab-1:root", cache.demand_holders("dropbox:root/c2"))

        c2_release.set()
        root_data = wait_until(
            lambda: cache.get("dropbox:root") if (cache.get("dropbox:root") or {}).get("complete") else None,
            description="root completes after c2 finishes",
        )
        self.assertEqual(root_data["size"], 30)
        self.assertEqual(root_data["file_count"], 2)


class CodexReviewBlockerRegressionTests(AppTestCase):
    def test_overlapping_stale_navigation_cannot_restore_released_demand(self) -> None:
        nav1_started = threading.Event()
        nav1_release = threading.Event()
        local_root = self.create_local_root({"alpha/a.txt": b"a", "beta/b.txt": b"b"})
        rclone = SimulatedRclone({
            "dropbox:alpha": [SimulatedLsjsonResponse(
                items=[remote_file_item("a.txt", local_root / "alpha" / "a.txt")],
                wait_event=nav1_release,
                started_event=nav1_started,
            )],
            "dropbox:beta": [SimulatedLsjsonResponse(
                items=[remote_file_item("b.txt", local_root / "beta" / "b.txt")],
            )],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)
        cache = app.folder_cache
        assert cache is not None

        t1 = threading.Thread(
            target=lambda: app.build_browse_snapshot("alpha", "name", "asc", client_id="tab-X", nav_seq=1),
            daemon=True,
        )
        t1.start()
        wait_until(nav1_started.is_set, description="nav1 listing to start")

        # Navigation 2 selects beta while nav 1 is still blocked on lsjson.
        app.build_browse_snapshot("beta", "name", "asc", client_id="tab-X", nav_seq=2)
        nav1_release.set()
        t1.join(timeout=5)
        self.assertFalse(t1.is_alive())

        # Stale nav 1 must NOT have re-retained browse:tab-X:alpha.
        self.assertNotIn("browse:tab-X:alpha", cache.demand_holders("dropbox:alpha"))

    def test_invalidate_during_running_job_reschedules_replacement_request(self) -> None:
        first_started = threading.Event()
        first_release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:live": [
                SimulatedLsjsonResponse(items=[_file("old.txt", 1)], wait_event=first_release, started_event=first_started),
                SimulatedLsjsonResponse(items=[_file("new.txt", 9)]),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None

        cache.request("dropbox:live", 10.0)
        wait_until(first_started.is_set, description="initial running listing")

        # Invalidate while running, then immediately request replacement before worker exits.
        cache.invalidate("dropbox:live")
        cache.request("dropbox:live", 20.0)
        first_release.set()

        data = wait_until(
            lambda: cache.get("dropbox:live") if (cache.get("dropbox:live") or {}).get("complete") else None,
            description="replacement listing completes after superseded worker exits",
        )
        self.assertEqual([item["Name"] for item in data["direct_items"]], ["new.txt"])
        self.assertEqual(_lsjson_count(rclone, "dropbox:live"), 2)

    def test_resuming_parent_restores_invalidated_child_parent_link(self) -> None:
        child_started = threading.Event()
        child_release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:p": [SimulatedLsjsonResponse(items=[remote_dir_item("c")])],
            "dropbox:p/c": [
                SimulatedLsjsonResponse(items=[_file("old.txt", 1)], wait_event=child_release, started_event=child_started),
                SimulatedLsjsonResponse(items=[_file("fresh.txt", 11)]),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None

        cache.request("dropbox:p", 10.0)
        wait_until(child_started.is_set, description="child listing started")

        # Invalidate child while it is running (clears child.parent), cancelling the old run immediately.
        cache.invalidate("dropbox:p/c")
        child_release.set()
        wait_until(
            lambda: any(
                ev["event"] in {"job_aborted", "job_canceled_running"} and ev.get("remote_path") == "dropbox:p/c"
                for ev in self.read_trace_events()
            ),
            description="invalidated child aborted/cancelled",
        )

        # Resume parent once: child must reattach its parent link and complete parent automatically.
        cache.request("dropbox:p", 20.0)
        parent_data = wait_until(
            lambda: cache.get("dropbox:p") if (cache.get("dropbox:p") or {}).get("complete") else None,
            description="parent completes automatically when resumed child finishes",
        )
        self.assertEqual(parent_data["size"], 11)
        self.assertEqual(parent_data["file_count"], 1)

    def test_expired_completed_record_refreshes_on_request(self) -> None:
        rclone = SimulatedRclone({
            "dropbox:ttl": [
                SimulatedLsjsonResponse(items=[_file("v1.txt", 4)]),
                SimulatedLsjsonResponse(items=[_file("v2.txt", 8)]),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        cache.ttl_seconds = 1.0

        cache.request("dropbox:ttl", 10.0)
        first = wait_until(
            lambda: cache.get("dropbox:ttl") if (cache.get("dropbox:ttl") or {}).get("complete") else None,
            description="initial completion",
        )
        self.assertEqual(first["size"], 4)

        # Backdate cached_at past TTL so the in-memory and disk records are expired.
        with cache._lock:
            rec = cache._records["dropbox:ttl"]
            rec.cached_at = time.time() - 10.0
        disk_path = cache._cache_path("dropbox:ttl")
        if disk_path.exists():
            payload = json.loads(disk_path.read_text(encoding="utf-8"))
            payload["cached_at"] = time.time() - 10.0
            disk_path.write_text(json.dumps(payload), encoding="utf-8")

        if app.listing_cache is not None:
            app.listing_cache.invalidate("dropbox:ttl")
        self.assertIsNone(cache.get("dropbox:ttl"))
        cache.request("dropbox:ttl", 20.0)
        refreshed = wait_until(
            lambda: cache.get("dropbox:ttl") if (cache.get("dropbox:ttl") or {}).get("complete") else None,
            description="expired completed record refreshed",
        )
        self.assertEqual(refreshed["size"], 8)
        self.assertEqual(_lsjson_count(rclone, "dropbox:ttl"), 2)

    def test_deferred_replace_continues_retrying_beyond_five_cycles(self) -> None:
        rclone = SimulatedRclone({
            "dropbox:backoff": [SimulatedLsjsonResponse(items=[_file("ok.txt", 6)])],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None

        target_path = cache._cache_path("dropbox:backoff")
        attempts = {"count": 0}
        original_replace = Path.replace

        def deny_many_times(self_path: Path, dst: Path):
            if self_path.suffix == ".tmp" and dst == target_path:
                attempts["count"] += 1
                if attempts["count"] <= 25:  # > 6 full flush cycles (4 attempts each)
                    err = PermissionError(13, "Access is denied")
                    err.winerror = 5
                    raise err
            return original_replace(self_path, dst)

        with (
            patch.object(foldercache_module, "_DEFERRED_FLUSH_BASE_DELAY_SECONDS", 0.01),
            patch.object(foldercache_module, "_DEFERRED_FLUSH_MAX_DELAY_SECONDS", 0.02),
            patch.object(foldercache_module, "_FLUSH_REPLACE_BACKOFFS", (0.0, 0.0, 0.0)),
            patch.object(Path, "replace", deny_many_times),
        ):
            cache.request("dropbox:backoff", 10.0)
            on_disk = wait_until(
                lambda: (
                    json.loads(target_path.read_text(encoding="utf-8"))
                    if target_path.exists() and json.loads(target_path.read_text(encoding="utf-8")).get("complete")
                    else None
                ),
                description="deferred flush succeeds after >5 retry cycles",
            )
        self.assertEqual(on_disk["size"], 6)
        self.assertGreater(attempts["count"], 25)

    def test_failed_scheduler_releases_demand_and_record_eviction_avoids_aba(self) -> None:
        rclone = SimulatedRclone({
            "dropbox:fail": [SimulatedLsjsonResponse(returncode=1, stderr=b"boom")],
        })
        app = self._build_app(
            rclone,
            local_root=None,
            workers=1,
            listing_retry_delays=(),
            listing_failure_cooldown_seconds=10.0,
        )
        cache = app.folder_cache
        assert cache is not None

        cache.request("dropbox:fail", 10.0)
        wait_until(
            lambda: any(ev["event"] == "job_aborted" and ev.get("remote_path") == "dropbox:fail" for ev in self.read_trace_events()),
            description="failed scheduler job aborted and demand released",
        )
        self.assertEqual(cache.demand_holders("dropbox:fail"), frozenset())

        # Evicting an invalidated record must not reuse any prior generation number (no ABA),
        # generation(unknown) matches _generation_floor, and creating a new record when all
        # existing records are pinned must never evict the newly created record.
        with patch.object(foldercache_module, "_MAX_RECORDS", 2):
            with cache._lock:
                self.assertEqual(cache.generation("dropbox:never-seen"), cache._generation_floor)
                cache._get_or_create_record_locked("dropbox:evict-1")
                cache.invalidate("dropbox:evict-1")
                cache.invalidate("dropbox:evict-1")
                gen1 = cache._records["dropbox:evict-1"].generation
                cache._get_or_create_record_locked("dropbox:evict-2")
                cache._get_or_create_record_locked("dropbox:evict-3")
                self.assertEqual(cache.generation("dropbox:never-seen-2"), cache._generation_floor)
                r1_again = cache._get_or_create_record_locked("dropbox:evict-1")
                self.assertGreater(r1_again.generation, gen1)
                self.assertIn("dropbox:evict-1", cache._records)

                # Pin all existing records; creating a new record must still keep it in _records.
                for p in list(cache._records):
                    cache._retain_locked(p, "browse:pin:p")
                created = cache._get_or_create_record_locked("dropbox:pinned-new")
                self.assertIs(cache._records.get("dropbox:pinned-new"), created)

        # Progress epochs remain bounded on both dispatch and completion.
        with cache._lock:
            for idx in range(100):
                cache._record_dispatched(float(1000 + idx))
            self.assertLessEqual(len(cache._progress_by_epoch), foldercache_module._MAX_PROGRESS_EPOCHS)
            for idx in range(100):
                cache._record_completed(float(2000 + idx))
            self.assertLessEqual(len(cache._progress_by_epoch), foldercache_module._MAX_PROGRESS_EPOCHS)

    def test_overlapping_flushes_keep_record_protected_until_all_flushes_complete(self) -> None:
        rclone = SimulatedRclone()
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None

        remote_path = "dropbox:overlap-flush"
        with cache._lock:
            rec = cache._get_or_create_record_locked(remote_path)
            rec.has_data = True
            rec.direct_done = True
            rec.size = 1
            rec.count = 1
            rec.diff_status = "unavailable"
            rec.diff_complete = True
            cache._mark_cache_dirty_locked(remote_path, complete=True)

        a_writing = threading.Event()
        release_a = threading.Event()
        b_writing = threading.Event()
        release_b = threading.Event()
        orig_write = cache._write_cache_record

        def gated_write(path: str, data: dict, target_path: Path | None = None) -> None:
            if path == remote_path and data.get("size") == 1:
                a_writing.set()
                release_a.wait(timeout=5)
            elif path == remote_path and data.get("size") == 2:
                b_writing.set()
                release_b.wait(timeout=5)
            orig_write(path, data, target_path)

        with patch.object(cache, "_write_cache_record", side_effect=gated_write):
            t_a = threading.Thread(target=cache._flush_dirty_cache_writes, daemon=True)
            t_a.start()
            self.assertTrue(a_writing.wait(timeout=5))

            with cache._lock:
                rec.size = 2
                cache._mark_cache_dirty_locked(remote_path, complete=True)
            t_b = threading.Thread(target=cache._flush_dirty_cache_writes, daemon=True)
            t_b.start()
            self.assertTrue(b_writing.wait(timeout=5))

            # Let flush A finish first; flush B is still writing so ref-count must stay 1.
            release_a.set()
            t_a.join(timeout=5)
            self.assertFalse(t_a.is_alive())
            with patch.object(foldercache_module, "_MAX_RECORDS", 1):
                with cache._lock:
                    self.assertEqual(cache._flushing_counts.get(remote_path), 1)
                    cache._get_or_create_record_locked("dropbox:other-evictor")
                    self.assertIn(remote_path, cache._records)

            release_b.set()
            t_b.join(timeout=5)
            self.assertFalse(t_b.is_alive())

        on_disk = json.loads(cache._cache_path(remote_path).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["size"], 2)
        self.assertNotIn(remote_path, cache._flushing_counts)

    def test_superseded_job_failure_does_not_cancel_replacement_request(self) -> None:
        first_started = threading.Event()
        first_release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:sup-fail": [
                SimulatedLsjsonResponse(returncode=1, stderr=b"old error", wait_event=first_release, started_event=first_started),
                SimulatedLsjsonResponse(items=[_file("ok.txt", 13)]),
            ],
        })
        app = self._build_app(
            rclone,
            local_root=None,
            workers=1,
            listing_retry_delays=(),
            listing_failure_cooldown_seconds=10.0,
        )
        cache = app.folder_cache
        assert cache is not None

        cache.request("dropbox:sup-fail", 10.0)
        wait_until(first_started.is_set, description="old job start")
        cache.invalidate("dropbox:sup-fail")
        cache.request("dropbox:sup-fail", 20.0)
        first_release.set()

        data = wait_until(
            lambda: cache.get("dropbox:sup-fail") if (cache.get("dropbox:sup-fail") or {}).get("complete") else None,
            description="replacement completes despite superseded job failing",
        )
        self.assertEqual(data["size"], 13)

    def test_parent_resumption_reschedules_running_invalidated_child(self) -> None:
        child_started = threading.Event()
        child_release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:p2": [SimulatedLsjsonResponse(items=[remote_dir_item("c2")])],
            "dropbox:p2/c2": [
                SimulatedLsjsonResponse(items=[_file("old.txt", 1)], wait_event=child_release, started_event=child_started),
                SimulatedLsjsonResponse(items=[_file("fresh.txt", 15)]),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None

        cache.request("dropbox:p2", 10.0)
        wait_until(child_started.is_set, description="child running")

        # Invalidate child AND resume parent while old child listing is STILL running.
        cache.invalidate("dropbox:p2/c2")
        cache.request("dropbox:p2", 20.0)
        child_release.set()

        parent_data = wait_until(
            lambda: cache.get("dropbox:p2") if (cache.get("dropbox:p2") or {}).get("complete") else None,
            description="parent completes after running invalidated child reschedules",
        )
        self.assertEqual(parent_data["size"], 15)

    def test_refreshing_parent_recomputes_expired_completed_child(self) -> None:
        rclone = SimulatedRclone({
            "dropbox:exp-p": [
                SimulatedLsjsonResponse(items=[remote_dir_item("c")]),
                SimulatedLsjsonResponse(items=[remote_dir_item("c")]),
            ],
            "dropbox:exp-p/c": [
                SimulatedLsjsonResponse(items=[_file("v1.txt", 3)]),
                SimulatedLsjsonResponse(items=[_file("v2.txt", 19)]),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        cache.ttl_seconds = 1.0

        cache.request("dropbox:exp-p", 10.0)
        first = wait_until(
            lambda: cache.get("dropbox:exp-p") if (cache.get("dropbox:exp-p") or {}).get("complete") else None,
            description="initial parent completion",
        )
        self.assertEqual(first["size"], 3)

        # Expire child in memory & disk, and invalidate parent so parent recomputes.
        with cache._lock:
            cache._records["dropbox:exp-p/c"].cached_at = time.time() - 10.0
        child_disk = cache._cache_path("dropbox:exp-p/c")
        if child_disk.exists():
            payload = json.loads(child_disk.read_text(encoding="utf-8"))
            payload["cached_at"] = time.time() - 10.0
            child_disk.write_text(json.dumps(payload), encoding="utf-8")
        if app.listing_cache is not None:
            app.listing_cache.invalidate("dropbox:exp-p/c")
        cache.invalidate("dropbox:exp-p")

        cache.request("dropbox:exp-p", 20.0)
        refreshed = wait_until(
            lambda: cache.get("dropbox:exp-p") if (cache.get("dropbox:exp-p") or {}).get("complete") else None,
            description="parent completes after recomputing expired child",
        )
        self.assertEqual(refreshed["size"], 19)


