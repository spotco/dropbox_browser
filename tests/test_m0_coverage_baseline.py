"""Phase 0 coverage for folder-cache lifetime, batch confirmation, and path safety.

These tests characterize the current Dropbox/local runtime. They do not define
the future canonical-path or multi-backend contracts. One expected failure
records a confirmed stale listing-cache refill for a later repair.
"""
from __future__ import annotations

import json
import os
import threading
import time
import tracemalloc
import unittest
import unicodedata
from http import HTTPStatus
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from dropbox_browser.errors import BrowserError
from dropbox_browser.paths import clean_rel_path, safe_join_local
from dropbox_browser.windows_names import filename_compare_key

try:
    from tests.app_test_support import AppTestCase
    from tests.support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, wait_until
except ImportError:
    from app_test_support import AppTestCase
    from support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, wait_until


def _file(name: str, size: int = 4) -> dict:
    return {
        "Name": name,
        "Path": name,
        "IsDir": False,
        "Size": size,
        "ModTime": "2024-01-01T12:00:00Z",
    }


def _dir(name: str) -> dict:
    return {
        "Name": name,
        "Path": name,
        "IsDir": True,
        "Size": 0,
        "ModTime": "2024-01-01T12:00:00Z",
    }


def _lsjson_count(rclone: SimulatedRclone, target: str | None = None) -> int:
    return sum(
        1
        for call in rclone.calls
        if call["args"] and call["args"][0] == "lsjson" and (target is None or call["target"] == target)
    )


class _MonotonicClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FolderCacheLifetimeTests(AppTestCase):
    def test_shutdown_cancels_an_in_flight_listing_without_storing_it(self) -> None:
        started = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:held": [SimulatedLsjsonResponse(items=[_file("kept.txt")], wait_event=threading.Event(), started_event=started)],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        cache.request("dropbox:held", 10.0)
        wait_until(started.is_set, description="held listing to start")

        started_at = time.perf_counter()
        cache.shutdown(timeout=5)
        cancel_ms = (time.perf_counter() - started_at) * 1000

        self.assertIsNone(cache.get("dropbox:held"))
        self.assertEqual(cache.status("dropbox:held"), "pending")
        events = [event["event"] for event in self.read_trace_events() if event.get("remote_path") == "dropbox:held"]
        self.assertIn("job_canceled_running", events)
        self.assertNotIn("job_finished", events)
        self.assertLess(cancel_ms, 2000)
        print("M0_BASELINE_CANCEL " + json.dumps({"shutdown_cancel_ms": round(cancel_ms, 3), "lsjson_calls": _lsjson_count(rclone)}), flush=True)

    def test_re_request_during_cancel_resumes_one_replacement_listing(self) -> None:
        holder: dict = {}

        def cancel_and_rerequest() -> None:
            cache = holder["cache"]
            with cache._lock:
                cache._active_jobs["dropbox:again"].cancel_token.cancel()
            cache.request("dropbox:again", 20.0)

        rclone = SimulatedRclone({
            "dropbox:again": [
                SimulatedLsjsonResponse(items=[_file("old.txt")], wait_event=threading.Event(), on_started=cancel_and_rerequest),
                SimulatedLsjsonResponse(items=[_file("new.txt", 9)]),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        holder["cache"] = cache
        cache.request("dropbox:again", 10.0)
        data = wait_until(
            lambda: cache.get("dropbox:again") if (cache.get("dropbox:again") or {}).get("complete") else None,
            description="replacement listing completion",
        )

        self.assertEqual([item["Name"] for item in data["direct_items"]], ["new.txt"])
        self.assertEqual(_lsjson_count(rclone, "dropbox:again"), 2)
        events = [event["event"] for event in self.read_trace_events() if event.get("remote_path") == "dropbox:again"]
        self.assertIn("request_rescheduled", events)
        self.assertIn("job_canceled_running", events)
        self.assertIn("job_rescheduled", events)
        self.assertEqual(events.count("job_finished"), 1)

    def test_invalidate_during_listing_discards_that_folder_generation(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:race": [
                SimulatedLsjsonResponse(items=[_file("stale.txt", 1)], wait_event=release, started_event=started),
                SimulatedLsjsonResponse(items=[_file("fresh.txt", 8)]),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None and app.listing_cache is not None
        cache.request("dropbox:race", 10.0)
        wait_until(started.is_set, description="in-flight listing to start")
        cache.invalidate("dropbox:race")
        release.set()
        wait_until(
            lambda: any(
                event["event"] == "job_aborted" and event.get("remote_path") == "dropbox:race"
                for event in self.read_trace_events()
            ),
            description="aborted stale generation",
        )

        self.assertIsNone(cache.get("dropbox:race"))
        app.listing_cache.invalidate("dropbox:race")
        cache.request("dropbox:race", 30.0)
        data = wait_until(
            lambda: cache.get("dropbox:race") if (cache.get("dropbox:race") or {}).get("complete") else None,
            description="fresh generation completion",
        )
        self.assertEqual([item["Name"] for item in data["direct_items"]], ["fresh.txt"])
        self.assertEqual(_lsjson_count(rclone, "dropbox:race"), 2)

    def test_listing_failure_cooldown_defers_then_resumes_from_retained_work(self) -> None:
        clock = _MonotonicClock(1_000.0)
        rclone = SimulatedRclone({
            "dropbox:flaky": [
                SimulatedLsjsonResponse(returncode=1, stderr=b"temporary listing failure"),
                SimulatedLsjsonResponse(items=[_file("recovered.txt", 6)]),
            ],
        })
        app = self._build_app(
            rclone,
            local_root=None,
            workers=1,
            listing_retry_delays=(),
            listing_failure_cooldown_seconds=30.0,
        )
        cache = app.folder_cache
        assert cache is not None
        with patch("dropbox_browser.foldercache.time.monotonic", clock):
            cache.request("dropbox:flaky", 10.0)
            wait_until(
                lambda: any(
                    event["event"] == "folder_listing_failed" and event.get("remote_path") == "dropbox:flaky"
                    for event in self.read_trace_events()
                ),
                description="listing failure cooldown",
            )
            self.assertIsNone(cache.get("dropbox:flaky"))
            clock.now = 1_010.0
            cache.request("dropbox:flaky", 11.0)
            time.sleep(0.05)
            self.assertEqual(_lsjson_count(rclone, "dropbox:flaky"), 1)
            self.assertIn(
                "request_deferred_listing_failure",
                [event["event"] for event in self.read_trace_events() if event.get("remote_path") == "dropbox:flaky"],
            )
            clock.now = 1_040.0
            cache.request("dropbox:flaky", 12.0)
            data = wait_until(
                lambda: cache.get("dropbox:flaky") if (cache.get("dropbox:flaky") or {}).get("complete") else None,
                description="resume after cooldown",
            )

        self.assertEqual([item["Name"] for item in data["direct_items"]], ["recovered.txt"])
        self.assertEqual(_lsjson_count(rclone, "dropbox:flaky"), 2)
        self.assertNotEqual(data.get("first_diff_path"), "Background folder job failed")

    def test_worker_bound_holds_a_third_folder_until_one_listing_finishes(self) -> None:
        started = [threading.Event() for _ in range(3)]
        release = [threading.Event() for _ in range(3)]
        rclone = SimulatedRclone({
            f"dropbox:slot-{index}": [SimulatedLsjsonResponse(items=[_file(f"{index}.txt")], wait_event=release[index], started_event=started[index])]
            for index in range(3)
        })
        app = self._build_app(rclone, local_root=None, workers=2)
        cache = app.folder_cache
        assert cache is not None
        for index in range(3):
            cache.request(f"dropbox:slot-{index}", 10.0)
        wait_until(lambda: sum(event.is_set() for event in started) >= 2, description="two workers to start")
        self.assertEqual(sum(event.is_set() for event in started), 2)
        release[0].set()
        release[1].set()
        wait_until(started[2].is_set, description="third folder to start after a worker frees")
        release[2].set()
        for index in range(3):
            wait_until(
                lambda index=index: (cache.get(f"dropbox:slot-{index}") or {}).get("complete"),
                description=f"slot {index} completion",
            )
        self.assertEqual(len(cache._workers), 2)
        self.assertEqual(_lsjson_count(rclone), 3)

    def test_repeatable_fake_rclone_scan_metrics(self) -> None:
        responses: dict[str, list[SimulatedLsjsonResponse]] = {}

        def add_directory(rel_path: str, remaining: int) -> None:
            remote = "dropbox:" if not rel_path else f"dropbox:{rel_path}"
            if remaining == 0:
                responses[remote] = [SimulatedLsjsonResponse(items=[_file("leaf.txt", 3)])]
                return
            responses[remote] = [SimulatedLsjsonResponse(items=[_dir("d0"), _dir("d1"), _dir("d2")])]
            for name in ("d0", "d1", "d2"):
                child = name if not rel_path else f"{rel_path}/{name}"
                add_directory(child, remaining - 1)

        add_directory("", 2)
        wide_items = [_file(f"file-{index}.txt", index + 1) for index in range(12)]
        rclone = SimulatedRclone(responses | {"dropbox:wide": [SimulatedLsjsonResponse(items=wide_items)]})
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        expected_calls = len(responses) + 1

        tracemalloc.start()
        cold_started = time.perf_counter()
        first_root: dict[str, float] = {}
        cache.request("dropbox:", 10.0)
        cache.request("dropbox:wide", 10.0)

        def cold_ready() -> bool:
            events = self.read_trace_events()
            if "ms" not in first_root and any(
                event["event"] == "job_finished" and event.get("remote_path") == "dropbox:"
                for event in events
            ):
                first_root["ms"] = (time.perf_counter() - cold_started) * 1000
            return (
                sum(1 for event in events if event["event"] == "job_finished") >= expected_calls
                and _lsjson_count(rclone) >= expected_calls
            )

        # Poll the trace log rather than cache files. Reading a record while
        # the worker replaces it can make Windows deny the atomic rename and
        # kill the worker from its flush path.
        wait_until(cold_ready, description="cold deep and wide scan")
        cold_ms = (time.perf_counter() - cold_started) * 1000
        _traced, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        cold_calls = _lsjson_count(rclone)

        warm_started = time.perf_counter()
        cache.request("dropbox:", 11.0)
        cache.request("dropbox:wide", 11.0)
        warm_ms = (time.perf_counter() - warm_started) * 1000
        warm_calls = _lsjson_count(rclone)

        self.assertTrue((cache.get("dropbox:") or {}).get("complete"))
        self.assertEqual((cache.get("dropbox:wide") or {}).get("file_count"), 12)
        self.assertEqual(warm_calls, cold_calls)

        def stored_cache_bytes() -> int | None:
            files = list(self.folder_cache_dir.glob("*.json"))
            if len(files) < expected_calls:
                return None
            total = 0
            for path in files:
                try:
                    total += path.stat().st_size
                except OSError:
                    return None
            return total

        cache_bytes = wait_until(stored_cache_bytes, description="cache files to settle")
        metrics = {
            "fixture": "fake-rclone",
            "workers": 1,
            "deep_depth": 2,
            "deep_width": 3,
            "wide_files": 12,
            "cold_lsjson_calls": cold_calls,
            "warm_extra_lsjson_calls": warm_calls - cold_calls,
            "first_root_rows_ms": round(first_root.get("ms", cold_ms), 3),
            "cold_elapsed_ms": round(cold_ms, 3),
            "warm_elapsed_ms": round(warm_ms, 3),
            "folders_completed": sum(1 for event in self.read_trace_events() if event["event"] == "job_finished"),
            "cache_bytes": cache_bytes,
            "tracemalloc_peak_bytes": peak_bytes,
        }
        print("M0_BASELINE_SCAN " + json.dumps(metrics), flush=True)


class BatchConfirmationTests(AppTestCase):
    def _wait_plan(self, server: TestServer, fields: dict[str, str]) -> dict:
        payload = server.post_json("/sync-batch-plan", fields)
        return wait_until(
            lambda: server.get_json("/sync-status?id=" + payload["id"])
            if server.get_json("/sync-status?id=" + payload["id"]).get("status") != "running"
            else None,
            description="batch plan completion",
        )

    def test_consumed_plan_token_cannot_confirm_a_second_copy(self) -> None:
        local_root = self.create_local_root({"keep.txt": b"keep"})
        rclone = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[])]})
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        fields = {
            "action": "local_to_dropbox_all",
            "recursive": "0",
            "enable_write_dropbox": "1",
        }
        with TestServer(app) as server:
            plan_started = time.perf_counter()
            plan_status = self._wait_plan(server, fields)
            plan_ms = (time.perf_counter() - plan_started) * 1000
            run_fields = dict(fields)
            run_fields["plan_token"] = plan_status["plan_token"]
            confirm_started = time.perf_counter()
            first = server.post_json("/sync-batch", run_fields)
            request = Request(
                server.base_url + "/sync-batch",
                data="&".join(f"{key}={value}" for key, value in run_fields.items()).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(request, timeout=5)
            result = wait_until(
                lambda: server.get_json("/sync-status?id=" + first["id"])
                if server.get_json("/sync-status?id=" + first["id"]).get("status") != "running"
                else None,
                description="single confirmation completion",
            )

        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["message"], "Batch sync complete")
        self.assertEqual(rclone.cat_data["dropbox:keep.txt"], b"keep")
        self.assertEqual(sum(1 for call in rclone.calls if call["args"][0] in {"copyto", "rcat"}), 1)
        print(
            "M0_BASELINE_BATCH "
            + json.dumps({
                "plan_ms": round(plan_ms, 3),
                "confirm_to_complete_ms": round((time.perf_counter() - confirm_started) * 1000, 3),
                "copies": 1,
            }),
            flush=True,
        )

    def test_source_removed_after_planning_is_reported_and_does_not_copy(self) -> None:
        local_root = self.create_local_root({
            "kept.txt": b"kept",
            "gone.txt": b"gone",
        })
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[_file("remote-only.txt", 3)])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        fields = {
            "action": "local_to_dropbox_all",
            "recursive": "0",
            "enable_write_dropbox": "1",
        }
        with TestServer(app) as server:
            plan_status = self._wait_plan(server, fields)
            planned = [item["path"] for item in plan_status["plan"]["groups"]["local_to_dropbox"]]
            self.assertEqual(planned, ["gone.txt", "kept.txt"])
            self.assertEqual(plan_status["plan"]["groups"]["dropbox_to_local"], [])
            (local_root / "gone.txt").unlink()
            run_fields = dict(fields)
            run_fields["plan_token"] = plan_status["plan_token"]
            payload = server.post_json("/sync-batch", run_fields)
            result = wait_until(
                lambda: server.get_json("/sync-status?id=" + payload["id"])
                if server.get_json("/sync-status?id=" + payload["id"]).get("status") != "running"
                else None,
                description="mutated source confirmation",
            )

        self.assertEqual(result["status"], "complete")
        self.assertIn("1 error", result["message"])
        self.assertTrue(any("gone.txt" in error for error in result["errors"]))
        self.assertEqual(rclone.cat_data["dropbox:kept.txt"], b"kept")
        self.assertNotIn("dropbox:gone.txt", rclone.cat_data)
        self.assertFalse(any(call["args"][0] in {"delete", "purge", "deletefile"} for call in rclone.calls))


class PathSafetyTests(AppTestCase):
    def test_clean_rel_path_rejects_parent_backslash_and_encoded_traversal(self) -> None:
        for raw in ("..", "foo/../bar", "foo\\..\\bar", "%2e%2e", "a/%2e%2e/b", "%2E%2E/%2e%2e/windows"):
            with self.subTest(raw=raw):
                with self.assertRaises(BrowserError) as ctx:
                    clean_rel_path(raw)
                self.assertEqual(ctx.exception.status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(clean_rel_path("%2e/%2e"), "")
        self.assertEqual(clean_rel_path("100%25"), "100%")
        self.assertEqual(clean_rel_path("CON"), "CON")

    def test_safe_join_local_rejects_parent_escape_and_symlink_escape(self) -> None:
        local_root = self.create_local_root({"nested/file.txt": b"inside"})
        inside = safe_join_local(local_root, "nested/file.txt")
        self.assertEqual(inside, local_root / "nested" / "file.txt")
        with self.assertRaises(BrowserError) as ctx:
            safe_join_local(local_root, "../outside.txt")
        self.assertEqual(ctx.exception.status, HTTPStatus.BAD_REQUEST)

    def test_safe_join_local_rejects_a_symlink_that_leaves_the_root(self) -> None:
        local_root = self.create_local_root({})
        outside = self.root / "outside-target"
        outside.mkdir()
        link = local_root / "escape"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        with self.assertRaises(BrowserError):
            safe_join_local(local_root, "escape/secret.txt")

    def test_filename_compare_key_covers_representative_unicode_and_windows_shapes(self) -> None:
        composed = "caf\u00e9"
        decomposed = "cafe\u0301"
        self.assertEqual(filename_compare_key(composed), filename_compare_key(decomposed))
        self.assertEqual(filename_compare_key("\uff11"), filename_compare_key("1"))
        self.assertEqual(filename_compare_key("CON"), filename_compare_key("con"))
        self.assertNotEqual(filename_compare_key("notes "), filename_compare_key("notes"))
        self.assertNotEqual(filename_compare_key("notes."), filename_compare_key("notes"))
        self.assertNotEqual(filename_compare_key("notes\u201b"), filename_compare_key("notes"))
        self.assertEqual(unicodedata.normalize("NFKC", "\uff11"), "1")

    def test_http_listing_and_folder_info_reject_parent_segments(self) -> None:
        rclone = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[])]})
        app = self._build_app(rclone, local_root=None, workers=1)
        targets = (
            "/browse/endpoints/listing?path=..",
            "/browse/endpoints/listing?path=%2e%2e",
            "/folder-info?paths=..",
            "/folder-info?current=%2e%2e",
        )
        with TestServer(app) as server:
            for path in targets:
                with self.subTest(path=path):
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(server.base_url + path, timeout=5)
                    self.assertEqual(ctx.exception.code, 400)
                    ctx.exception.close()


class ListingCacheRefillTests(AppTestCase):
    """The expected failure is only the stale ListingCache assertion.

    Setup, the abort trace, and the discarded folder generation fail as normal
    errors. Repair remains Phase 0a.2.
    """

    def setUp(self) -> None:
        super().setUp()
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:stale-cache": [
                SimulatedLsjsonResponse(items=[_file("stale.txt", 1)], wait_event=release, started_event=started),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None and app.listing_cache is not None
        cache.request("dropbox:stale-cache", 10.0)
        wait_until(started.is_set, description="stale listing to start")
        cache.invalidate("dropbox:stale-cache")
        app.listing_cache.invalidate("dropbox:stale-cache")
        release.set()
        wait_until(
            lambda: any(
                event["event"] == "job_aborted" and event.get("remote_path") == "dropbox:stale-cache"
                for event in self.read_trace_events()
            ),
            description="stale generation abort",
        )
        self.assertIsNone(cache.get("dropbox:stale-cache"))
        self.listing_after_invalidate = app.listing_cache.get("dropbox:stale-cache")

    @unittest.expectedFailure
    def test_in_flight_listing_does_not_refill_listing_cache_after_invalidate(self) -> None:
        self.assertIsNone(self.listing_after_invalidate)


class CacheReplaceFailureTests(AppTestCase):
    """WinError 5 from the cache rename currently escapes the worker finally.

    The intended contract is that the worker stays alive and can finish another
    folder. This expected failure is the Phase 0a.2 repair, not current behavior.
    """

    def setUp(self) -> None:
        super().setUp()
        original = Path.replace

        def deny_cache_replace(source: Path, target: Path):
            if source.suffix == ".tmp" and target.suffix == ".json":
                error = PermissionError(13, "Access is denied")
                error.winerror = 5
                raise error
            return original(source, target)

        patcher = patch.object(Path, "replace", deny_cache_replace)
        patcher.start()
        self.addCleanup(patcher.stop)
        rclone = SimulatedRclone({
            "dropbox:replace-a": [SimulatedLsjsonResponse(items=[_file("a.txt", 1)])],
            "dropbox:replace-b": [SimulatedLsjsonResponse(items=[_file("b.txt", 1)])],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        self.cache = cache
        self.worker = cache._workers[0]
        cache.request("dropbox:replace-a", 10.0)
        wait_until(
            lambda: any(
                event["event"] == "job_finished" and event.get("remote_path") == "dropbox:replace-a"
                for event in self.read_trace_events()
            ),
            description="first folder to finish before the rename",
        )

    @unittest.expectedFailure
    def test_cache_replace_access_denied_keeps_the_worker_alive(self) -> None:
        self.assertTrue(self.worker.is_alive())
        self.cache.request("dropbox:replace-b", 11.0)
        data = wait_until(
            lambda: self.cache.get("dropbox:replace-b") if (self.cache.get("dropbox:replace-b") or {}).get("complete") else None,
            description="second folder after a denied cache rename",
        )
        self.assertEqual([item["Name"] for item in data["direct_items"]], ["b.txt"])
