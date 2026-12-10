"""M0a.2 identity reuse, reserved local reads, and last-consumer cancellation."""
from __future__ import annotations

import threading
import time
from http import HTTPStatus
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    from tests.app_test_support import AppTestCase
    from tests.support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, remote_dir_item, remote_file_item, wait_until
except ImportError:
    from app_test_support import AppTestCase
    from support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, remote_dir_item, remote_file_item, wait_until


def _file(name: str, size: int = 10) -> dict:
    return {
        "Name": name,
        "Path": name,
        "IsDir": False,
        "Size": size,
        "ModTime": "2024-01-01T12:00:00Z",
    }


class IdentityListingReuseTests(AppTestCase):
    def test_repeated_nested_range_does_not_relist_ancestors(self) -> None:
        clip = _file("clip.mp4")
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[remote_dir_item("Albums")])],
            "dropbox:Albums": [SimulatedLsjsonResponse(items=[remote_dir_item("Live Set")])],
            "dropbox:Albums/Live Set": [SimulatedLsjsonResponse(items=[clip])],
        }, cat_data={"dropbox:Albums/Live Set/clip.mp4": b"0123456789"})
        app = self._build_app(rclone, local_root=None, workers=1)
        latencies: list[float] = []

        with TestServer(app) as server:
            for start in (0, 4):
                before = len(rclone.calls)
                started = time.perf_counter()
                request = Request(
                    server.base_url + "/file?path=Albums%2FLive%20Set%2Fclip.mp4",
                    headers={"Range": f"bytes={start}-{start + 3}"},
                )
                with urlopen(request, timeout=5) as response:
                    response.read()
                latencies.append((time.perf_counter() - started) * 1000)
                added = rclone.calls[before:]
                listings = [call for call in added if call["args"][:2] == ("lsjson", "--")]
                if start == 0:
                    self.assertEqual(
                        [call["target"] for call in listings],
                        ["dropbox:", "dropbox:Albums", "dropbox:Albums/Live Set"],
                    )
                else:
                    self.assertEqual(listings, [])
        self.assertEqual(app.live_identity_listings, 3)
        self.assertGreaterEqual(app.cached_identity_listings, 3)
        self.assertFalse(any("--stat" in call["args"] for call in rclone.calls))
        self.assertGreater(latencies[0], 0)
        self.assertGreater(latencies[1], 0)


class ReservedLocalReadTests(AppTestCase):
    def test_exact_sibling_reservation_blocks_nested_compatibility_bytes(self) -> None:
        local_root = self.create_local_root({
            "Music/Album_ Live/track.txt": b"RESERVED",
        })
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[remote_dir_item("Music")])],
            "dropbox:Music": [SimulatedLsjsonResponse(items=[
                remote_dir_item("Album: Live"),
                remote_dir_item("Album_ Live"),
            ])],
            "dropbox:Music/Album: Live": [SimulatedLsjsonResponse(items=[_file("other.txt", 4)])],
            "dropbox:Music/Album_ Live": [SimulatedLsjsonResponse(items=[_file("track.txt", 8)])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)
        requested = "Music/Album: Live/track.txt"
        with TestServer(app) as server:
            with self.assertRaises(HTTPError) as raised:
                urlopen(server.base_url + "/file?" + urlencode({"path": requested, "source": "local"}), timeout=5)
            self.assertIn(raised.exception.code, {HTTPStatus.NOT_FOUND, HTTPStatus.BAD_REQUEST})
            self.assertNotIn(b"RESERVED", raised.exception.read())
            listing = self._browse_listing(server, path="Music/Album: Live")
        names = {row["display_name"] for row in listing["rows"]}
        self.assertIn("other.txt", names)
        self.assertNotIn("secret.txt", names)
        self.assertNotIn("track.txt", names)
        self.assertTrue(all(not row.get("local") for row in listing["rows"]))

    def test_unreserved_compatibility_match_still_serves_its_own_bytes(self) -> None:
        local_root = self.create_local_root({
            "Album_ Live/track.txt": b"MINE",
        })
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[remote_dir_item("Album: Live")])],
            "dropbox:Album: Live": [SimulatedLsjsonResponse(items=[_file("track.txt", 4)])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)
        with TestServer(app) as server:
            with urlopen(
                server.base_url + "/file?" + urlencode({"path": "Album: Live/track.txt", "source": "local"}),
                timeout=5,
            ) as response:
                body = response.read()
        self.assertEqual(body, b"MINE")


class DemandCancellationTests(AppTestCase):
    def test_browse_page_change_keeps_a_running_listing(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:held": [SimulatedLsjsonResponse(items=[_file("kept.txt", 1)], wait_event=release, started_event=started)],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:held", 10.0, consumer="browse:alpha")
        wait_until(started.is_set, description="held listing to start")
        cache.notify_page_load(11.0, page_key="beta")
        release.set()
        data = wait_until(
            lambda: cache.get("dropbox:held") if (cache.get("dropbox:held") or {}).get("complete") else None,
            description="held listing to finish after the page change",
        )
        self.assertEqual(sum(1 for call in rclone.calls if call["target"] == "dropbox:held"), 1)
        self.assertEqual([item["Name"] for item in data["direct_items"]], ["kept.txt"])
        self.assertFalse(any(event["event"] == "job_canceled_running" for event in self.read_trace_events()))
        self.assertTrue(cache._workers[0].is_alive())

    def test_last_browse_consumer_abandons_a_queued_listing(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:blocker": [SimulatedLsjsonResponse(items=[_file("busy.txt", 1)], wait_event=release, started_event=started)],
            "dropbox:queued": [SimulatedLsjsonResponse(items=[_file("later.txt", 1)])],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:blocker", 10.0, consumer="browse:alpha")
        wait_until(started.is_set, description="blocker listing to start")
        cache.request("dropbox:queued", 10.0, consumer="browse:alpha")
        cache.notify_page_load(11.0, page_key="beta")
        release.set()
        wait_until(
            lambda: any(
                event["event"] == "job_canceled" and event.get("remote_path") == "dropbox:queued"
                for event in self.read_trace_events()
            ),
            description="queued listing to be abandoned",
        )
        self.assertFalse(any(call["target"] == "dropbox:queued" for call in rclone.calls))
        self.assertIsNone(cache.get("dropbox:queued"))

    def test_search_consumer_keeps_the_listing_after_browse_leaves(self) -> None:
        started = threading.Event()
        release = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:alpha/nested": [SimulatedLsjsonResponse(
                items=[_file("deep.txt", 4)],
                wait_event=release,
                started_event=started,
            )],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        assert app.listing_cache is not None and app.folder_cache is not None
        app.listing_cache.set("dropbox:alpha", [remote_dir_item("nested")])
        cache = app.folder_cache
        cache.notify_page_load(10.0, page_key="alpha")
        cache.request("dropbox:alpha/nested", 10.0, consumer="browse:alpha")
        wait_until(started.is_set, description="nested listing to start")
        first = app.start_cached_search_session("alpha", "deep", recursive=True)
        session_id = first["session_id"]
        rows = list(first["results"])
        wait_until(
            lambda: f"search:{session_id}" in cache.demand_holders("dropbox:alpha/nested"),
            description="search demand on the held child",
        )
        cache.notify_page_load(11.0, page_key="beta")
        release.set()
        data = wait_until(
            lambda: cache.get("dropbox:alpha/nested") if (cache.get("dropbox:alpha/nested") or {}).get("complete") else None,
            description="nested listing to finish for the search consumer",
        )
        self.assertEqual([item["Name"] for item in data["direct_items"]], ["deep.txt"])
        self.assertFalse(any(
            event["event"] == "job_canceled_running" and event.get("remote_path") == "dropbox:alpha/nested"
            for event in self.read_trace_events()
        ))

        def finished_scan() -> dict | None:
            payload = app.poll_cached_search_session(session_id)
            rows.extend(payload["results"])
            if payload["status"]["search_scan_complete"]:
                return payload
            return None

        final = wait_until(finished_scan, description="search scan to finish")
        self.assertTrue(final["status"]["complete"])
        self.assertEqual(final["status"]["missing_listing_count"], 0)
        deep_matches = [str(row.get("path", "")) for row in rows if str(row.get("path", "")).endswith("deep.txt")]
        self.assertEqual(deep_matches, ["alpha/nested/deep.txt"])
        wait_until(
            lambda: f"search:{session_id}" not in cache.demand_holders("dropbox:alpha/nested"),
            description="search demand released after completion",
        )
