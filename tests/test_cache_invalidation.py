from __future__ import annotations

import json
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from unittest import mock

from dropbox_browser import foldercache as foldercache_module
from dropbox_browser.errors import BrowserError
from dropbox_browser.foldercache import DIFF_CACHE_SCHEMA_VERSION
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.services import DropboxBrowser

try:
    from tests.app_test_support import AppTestCase, PreloadedFolderCache, RecordingFolderCache
    from tests.support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, remote_dir_item, remote_file_item, wait_until
except ImportError:
    from app_test_support import AppTestCase, PreloadedFolderCache, RecordingFolderCache
    from support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, remote_dir_item, remote_file_item, wait_until



class CacheInvalidationTests(AppTestCase):
    def test_browse_listing_endpoint_trace_includes_cache_counts_and_client_render_flag(self) -> None:
        class TracedFolderCache:
            def __init__(self) -> None:
                self.notified: list[tuple[str | None, bool]] = []

            def notify_page_load(self, _page_time: float, *, page_key: str | None = None, force: bool = False) -> None:
                self.notified.append((page_key, force))

            def invalidate(self, _remote_path: str) -> None:
                return None

            def request(self, _remote_path: str, *_args, **_kwargs) -> None:
                return None

            def get(self, remote_path: str) -> dict | None:
                if remote_path == "dropbox:folder":
                    return {
                        "complete": True,
                        "size": 10,
                        "file_count": 1,
                        "newest_mtime": 1704110400.0,
                    }
                return None

            def get_direct_listing(self, _remote_path: str) -> list[dict]:
                return [
                    {"Name": "folder", "Path": "folder", "IsDir": True, "Size": 0, "ModTime": "2024-01-01T12:00:00Z"},
                    {"Name": "file.txt", "Path": "file.txt", "IsDir": False, "Size": 6, "ModTime": "2024-01-01T12:01:00Z"},
                ]

        rclone = SimulatedRclone()
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            None,
            folder_cache=TracedFolderCache(),
            listing_cache=ListingCacheManager(ttl_seconds=1800),
            client_render=True,
        )

        with TestServer(app) as server:
            server.get_json("/browse/endpoints/listing")

        events = [event for event in self.read_trace_events() if event.get("event") == "browse_listing_endpoint"]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["rel_path"], "")
        self.assertEqual(event["remote_path"], "dropbox:")
        self.assertEqual(event["listing_source"], "folder_cache_direct")
        self.assertEqual(event["row_count"], 2)
        self.assertEqual(event["remote_folder_count"], 1)
        self.assertEqual(event["folder_cache_hits"], 1)
        self.assertEqual(event["folder_cache_missing"], 0)
        self.assertEqual(event["folder_cache_requests"], 0)
        self.assertEqual(event["client_render"], True)
        self.assertIsInstance(event["notify_elapsed_ms"], float)
        self.assertIsInstance(event["list_elapsed_ms"], float)
        self.assertIsInstance(event["current_cache_elapsed_ms"], float)
        self.assertIsInstance(event["folder_map_elapsed_ms"], float)
        self.assertIsInstance(event["status_elapsed_ms"], float)
        self.assertIsInstance(event["sort_elapsed_ms"], float)
        self.assertIsInstance(event["total_elapsed_ms"], float)
        self.assertEqual(rclone.calls, [])

    def test_browse_search_endpoint_trace_includes_cache_status_and_counts(self) -> None:
        class RecursiveSearchFolderCache:
            def __init__(self, records: dict[str, dict]) -> None:
                self.records = records

            def get(self, remote_path: str) -> dict | None:
                return self.records.get(remote_path)

            def status(self, remote_path: str) -> str:
                data = self.records.get(remote_path)
                if data is None:
                    return "pending"
                return "complete" if data.get("complete") else "partial"

            def page_epoch_for(self, _page_key: str) -> float:
                return 1234.5

            def ensure_known_subtree(self, _remote_path: str, page_epoch: float) -> dict[str, int | float]:
                return {
                    "page_epoch": page_epoch,
                    "queued_folder_count": 1,
                    "pending_folder_count": 1,
                    "missing_folder_count": 1,
                }

        rclone = SimulatedRclone()
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            None,
            folder_cache=RecursiveSearchFolderCache({
                "dropbox:Music": {
                    "complete": True,
                    "direct_items": [
                        {"Name": "Known", "Path": "Known", "IsDir": True, "Size": 0, "ModTime": "2024-01-01T12:00:00Z"},
                    ],
                    "direct_files": [],
                    "direct_folders": [
                        {"name": "Known", "path": "Known", "remote_path": "dropbox:Music/Known", "mtime": 1704110400.0},
                    ],
                },
            }),
            listing_cache=ListingCacheManager(ttl_seconds=1800),
            client_render=True,
        )

        with TestServer(app) as server:
            server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=known")

        events = [event for event in self.read_trace_events() if event.get("event") == "browse_search_endpoint"]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["rel_path"], "Music")
        self.assertEqual(event["remote_path"], "dropbox:Music")
        self.assertEqual(event["recursive"], True)
        self.assertEqual(event["query"], "known")
        self.assertEqual(event["cache_status"], "partial")
        self.assertEqual(event["complete"], False)
        self.assertEqual(event["pending"], True)
        self.assertEqual(event["result_count"], 1)
        self.assertEqual(event["scanned_folder_count"], 1)
        self.assertEqual(event["queued_folder_count"], 1)
        self.assertEqual(event["pending_folder_count"], 1)
        self.assertEqual(event["missing_folder_count"], 1)
        self.assertEqual(event["missing_listing_count"], 1)
        self.assertEqual(event["client_render"], True)
        self.assertIsInstance(event["total_elapsed_ms"], float)
        self.assertEqual(rclone.calls, [])

    def test_browse_search_endpoint_uses_cached_recursive_subtree_without_rclone_calls(self) -> None:
        class RecursiveSearchFolderCache:
            def __init__(self, records: dict[str, dict]) -> None:
                self.records = records
                self.page_epoch_calls: list[str] = []
                self.ensure_calls: list[tuple[str, float]] = []

            def get(self, remote_path: str) -> dict | None:
                return self.records.get(remote_path)

            def status(self, remote_path: str) -> str:
                data = self.records.get(remote_path)
                if data is None:
                    return "pending"
                return "complete" if data.get("complete") else "partial"

            def page_epoch_for(self, page_key: str) -> float:
                self.page_epoch_calls.append(page_key)
                return 1234.5

            def ensure_known_subtree(self, remote_path: str, page_epoch: float) -> dict[str, int | float]:
                self.ensure_calls.append((remote_path, page_epoch))
                return {
                    "page_epoch": page_epoch,
                    "queued_folder_count": 0,
                    "pending_folder_count": 0,
                    "missing_folder_count": 0,
                }

        rclone = SimulatedRclone()
        folder_cache = RecursiveSearchFolderCache({
            "dropbox:Music": {
                "complete": True,
                "direct_items": [
                    {"Name": "Album", "Path": "Album", "IsDir": True, "Size": 0, "ModTime": "2024-01-01T12:00:00Z"},
                    {"Name": "Loose.MP3", "Path": "Loose.MP3", "IsDir": False, "Size": 10, "ModTime": "2024-01-01T12:01:00Z"},
                ],
                "direct_files": [
                    {"name": "Loose.MP3", "path": "Loose.MP3", "remote_path": "dropbox:Music/Loose.MP3", "size": 10, "mtime": 1704110460.0},
                ],
                "direct_folders": [
                    {"name": "Album", "path": "Album", "remote_path": "dropbox:Music/Album", "mtime": 1704110400.0},
                ],
            },
            "dropbox:Music/Album": {
                "complete": True,
                "direct_items": [
                    {"Name": "Track.m4a", "Path": "Track.m4a", "IsDir": False, "Size": 11, "ModTime": "2024-01-01T12:02:00Z"},
                ],
                "direct_files": [
                    {"name": "Track.m4a", "path": "Track.m4a", "remote_path": "dropbox:Music/Album/Track.m4a", "size": 11, "mtime": 1704110520.0},
                ],
                "direct_folders": [],
            },
        })
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=ListingCacheManager(ttl_seconds=1800))

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=track")

        self.assertEqual(payload["root"], {
            "remote_path": "dropbox:Music",
            "path": "Music",
            "display_name": "Music",
        })
        self.assertEqual(payload["search"]["query"], "track")
        self.assertEqual(payload["search"]["result_count"], 1)
        self.assertEqual(payload["search"]["scanned_folder_count"], 2)
        self.assertEqual(payload["search"]["scanned_direct_item_count"], 3)
        self.assertEqual(payload["search"]["hydrated_row_count"], 1)
        self.assertGreaterEqual(payload["status"]["folder_cache_record_read_count"], 2)
        self.assertIsInstance(payload["status"]["planning_elapsed_ms"], float)
        self.assertIsInstance(payload["status"]["candidate_scan_elapsed_ms"], float)
        self.assertIsInstance(payload["status"]["row_hydration_elapsed_ms"], float)
        self.assertEqual(payload["status"]["cache_status"], "complete")
        self.assertTrue(payload["status"]["complete"])
        self.assertFalse(payload["status"]["pending"])
        self.assertEqual(folder_cache.page_epoch_calls, ["Music"])
        self.assertEqual(folder_cache.ensure_calls, [("dropbox:Music", 1234.5)])
        self.assertEqual(payload["results"][0]["display_name"], "Track.m4a")
        self.assertEqual(payload["results"][0]["path"], "Music/Album/Track.m4a")
        self.assertEqual(payload["results"][0]["relative_path"], "Album/Track.m4a")
        self.assertEqual(payload["results"][0]["preview_href"], "/file?path=Music%2FAlbum%2FTrack.m4a&source=remote&path_schema=2")
        self.assertEqual(rclone.calls, [])

    def test_browse_search_endpoint_matches_multi_token_queries_against_cached_names_and_paths(self) -> None:
        class RecursiveSearchFolderCache:
            def __init__(self, records: dict[str, dict]) -> None:
                self.records = records

            def get(self, remote_path: str) -> dict | None:
                return self.records.get(remote_path)

            def status(self, remote_path: str) -> str:
                data = self.records.get(remote_path)
                if data is None:
                    return "pending"
                return "complete" if data.get("complete") else "partial"

            def page_epoch_for(self, _page_key: str) -> float:
                return 1234.5

            def ensure_known_subtree(self, _remote_path: str, page_epoch: float) -> dict[str, int | float]:
                return {
                    "page_epoch": page_epoch,
                    "queued_folder_count": 0,
                    "pending_folder_count": 0,
                    "missing_folder_count": 0,
                }

        rclone = SimulatedRclone()
        folder_cache = RecursiveSearchFolderCache({
            "dropbox:Music": {
                "complete": True,
                "direct_items": [
                    {"Name": "Final_Fantasy", "Path": "Final_Fantasy", "IsDir": True, "Size": 0, "ModTime": "2024-01-01T12:00:00Z"},
                ],
                "direct_files": [],
                "direct_folders": [
                    {"name": "Final_Fantasy", "path": "Final_Fantasy", "remote_path": "dropbox:Music/Final_Fantasy", "mtime": 1704110400.0},
                ],
            },
            "dropbox:Music/Final_Fantasy": {
                "complete": True,
                "direct_items": [
                    {"Name": "Prelude.mp3", "Path": "Prelude.mp3", "IsDir": False, "Size": 11, "ModTime": "2024-01-01T12:02:00Z"},
                ],
                "direct_files": [
                    {"name": "Prelude.mp3", "path": "Prelude.mp3", "remote_path": "dropbox:Music/Final_Fantasy/Prelude.mp3", "size": 11, "mtime": 1704110520.0},
                ],
                "direct_folders": [],
            },
        })
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=ListingCacheManager(ttl_seconds=1800))

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=final+fantasy")

        self.assertEqual(payload["search"]["query"], "final fantasy")
        self.assertEqual(payload["search"]["result_count"], 2)
        self.assertEqual(
            [row["path"] for row in payload["results"]],
            ["Music/Final_Fantasy", "Music/Final_Fantasy/Prelude.mp3"],
        )
        self.assertEqual(rclone.calls, [])

    def test_browse_search_endpoint_uses_listing_cache_without_rclone_calls(self) -> None:
        class EmptyFolderCache:
            def __init__(self) -> None:
                self.page_epoch_calls: list[str] = []
                self.ensure_calls: list[tuple[str, float]] = []

            def get(self, _remote_path: str) -> dict | None:
                return None

            def status(self, _remote_path: str) -> str:
                return "unavailable"

            def page_epoch_for(self, page_key: str) -> float:
                self.page_epoch_calls.append(page_key)
                return 999.0

            def ensure_known_subtree(self, remote_path: str, page_epoch: float) -> dict[str, int | float]:
                self.ensure_calls.append((remote_path, page_epoch))
                return {
                    "page_epoch": page_epoch,
                    "queued_folder_count": 0,
                    "pending_folder_count": 0,
                    "missing_folder_count": 0,
                }

        rclone = SimulatedRclone()
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        listing_cache.set("dropbox:Music", [
            {"Name": "Album", "Path": "Album", "IsDir": True, "Size": 0, "ModTime": "2024-01-01T12:00:00Z"},
        ])
        listing_cache.set("dropbox:Music/Album", [
            {"Name": "Track.m4a", "Path": "Track.m4a", "IsDir": False, "Size": 11, "ModTime": "2024-01-01T12:02:00Z"},
        ])
        folder_cache = EmptyFolderCache()
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=listing_cache)

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=track")

        self.assertEqual(payload["status"]["cache_status"], "complete")
        self.assertTrue(payload["status"]["complete"])
        self.assertEqual(payload["search"]["scanned_folder_count"], 2)
        self.assertEqual([row["path"] for row in payload["results"]], ["Music/Album/Track.m4a"])
        self.assertEqual(folder_cache.page_epoch_calls, ["Music"])
        self.assertEqual(folder_cache.ensure_calls, [("dropbox:Music", 999.0)])
        self.assertEqual(rclone.calls, [])

    def test_browse_search_endpoint_reports_partial_status_for_missing_cached_child_listing(self) -> None:
        class PartialFolderCache:
            def __init__(self, records: dict[str, dict]) -> None:
                self.records = records

            def get(self, remote_path: str) -> dict | None:
                return self.records.get(remote_path)

            def status(self, remote_path: str) -> str:
                data = self.records.get(remote_path)
                if data is None:
                    return "pending"
                return "complete" if data.get("complete") else "partial"

            def page_epoch_for(self, _page_key: str) -> float:
                return 555.0

            def ensure_known_subtree(self, _remote_path: str, page_epoch: float) -> dict[str, int | float]:
                return {
                    "page_epoch": page_epoch,
                    "queued_folder_count": 1,
                    "pending_folder_count": 1,
                    "missing_folder_count": 1,
                }

        rclone = SimulatedRclone()
        folder_cache = PartialFolderCache({
            "dropbox:Music": {
                "complete": True,
                "direct_items": [
                    {"Name": "Known", "Path": "Known", "IsDir": True, "Size": 0, "ModTime": "2024-01-01T12:00:00Z"},
                ],
                "direct_files": [],
                "direct_folders": [
                    {"name": "Known", "path": "Known", "remote_path": "dropbox:Music/Known", "mtime": 1704110400.0},
                ],
            },
        })
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=ListingCacheManager(ttl_seconds=1800))

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=known")

        self.assertEqual(payload["status"]["cache_status"], "partial")
        self.assertFalse(payload["status"]["complete"])
        self.assertTrue(payload["status"]["pending"])
        self.assertEqual(payload["status"]["pending_folder_count"], 1)
        self.assertEqual(payload["status"]["queued_folder_count"], 1)
        self.assertEqual(payload["status"]["missing_folder_count"], 1)
        self.assertEqual(payload["status"]["missing_listing_count"], 1)
        self.assertEqual(payload["results"][0]["display_name"], "Known")
        self.assertEqual(payload["results"][0]["path"], "Music/Known")
        self.assertEqual(payload["results"][0]["relative_path"], "Known")
        self.assertEqual(rclone.calls, [])

    def test_browse_search_endpoint_rejects_parent_segments(self) -> None:
        rclone = SimulatedRclone()
        app = self._build_app(rclone, local_root=None, workers=1)

        with TestServer(app) as server:
            with self.assertRaises(HTTPError) as ctx:
                server.get_text("/browse/endpoints/search?path=..&recursive=1&query=test")

        self.assertEqual(ctx.exception.code, HTTPStatus.BAD_REQUEST)
        self.assertEqual(rclone.calls, [])

    def test_browse_search_session_returns_batches_and_completes_without_rclone(self) -> None:
        class SearchFolderCache:
            supports_record_lookup = True

            def __init__(self) -> None:
                self.records = {
                    "dropbox:Music": {
                        "complete": True,
                        "direct_items": [
                            {"Name": "Album", "Path": "Album", "IsDir": True, "Size": 0},
                        ],
                        "direct_folders": [
                            {"name": "Album", "path": "Album", "remote_path": "dropbox:Music/Album"},
                        ],
                    },
                    "dropbox:Music/Album": {
                        "complete": True,
                        "direct_items": [
                            {"Name": "Track-one.mp3", "Path": "Track-one.mp3", "IsDir": False, "Size": 1},
                            {"Name": "Track-two.mp3", "Path": "Track-two.mp3", "IsDir": False, "Size": 2},
                        ],
                        "direct_folders": [],
                    },
                }
                self.reads: list[str] = []

            def get(self, remote_path: str) -> dict | None:
                self.reads.append(remote_path)
                return self.records.get(remote_path)

            def status(self, remote_path: str) -> str:
                return "complete" if remote_path in self.records else "pending"

            def page_epoch_for(self, _page_key: str) -> float:
                return 123.0

            def ensure_known_subtree(self, _remote_path: str, page_epoch: float, *, record_lookup=None, trace_dedup=True) -> dict[str, int | float]:
                return {
                    "page_epoch": page_epoch,
                    "queued_folder_count": 0,
                    "pending_folder_count": 0,
                    "missing_folder_count": 0,
                }

        rclone = SimulatedRclone()
        folder_cache = SearchFolderCache()
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            None,
            folder_cache=folder_cache,
            listing_cache=ListingCacheManager(ttl_seconds=1800),
        )
        self.addCleanup(app.shutdown)

        with TestServer(app) as server:
            first = server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=track&session=1&limit=1")
            self.assertIsInstance(first.get("session_id"), str)
            session_id = first["session_id"]
            rows = list(first["results"])
            payloads = [first]
            deadline = time.time() + 5.0
            while time.time() < deadline and not payloads[-1]["status"].get("complete"):
                payload = server.get_json(
                    "/browse/endpoints/search?path=Music&recursive=1&query=track&session_id="
                    + quote(session_id)
                    + "&limit=1"
                )
                payloads.append(payload)
                rows.extend(payload["results"])
                if payload["status"].get("complete"):
                    break
                time.sleep(0.01)

        self.assertEqual([row["path"] for row in rows], ["Music/Album/Track-one.mp3", "Music/Album/Track-two.mp3"])
        self.assertTrue(payloads[-1]["status"]["search_scan_complete"])
        self.assertEqual(payloads[-1]["search"]["result_count"], 2)
        self.assertEqual(rclone.calls, [])
        self.assertTrue(folder_cache.reads)

    def test_browse_search_session_rejects_unknown_ids_and_supports_cancel(self) -> None:
        app = self._build_app(SimulatedRclone(), local_root=None, workers=1)
        self.addCleanup(app.shutdown)

        with TestServer(app) as server:
            with self.assertRaises(HTTPError) as unknown:
                server.get_json("/browse/endpoints/search?path=Music&recursive=1&session_id=missing&limit=1")
            self.assertEqual(unknown.exception.code, HTTPStatus.NOT_FOUND)

            first = server.get_json("/browse/endpoints/search?path=Music&recursive=1&session=1&query=track&limit=1")
            cancelled = server.get_json(
                "/browse/endpoints/search?path=Music&recursive=1&session_id="
                + quote(first["session_id"])
                + "&cancel=1&limit=1"
            )
            self.assertFalse(cancelled["status"]["complete"])
            self.assertTrue(cancelled["status"]["search_scan_complete"])
            self.assertIn("cancelled", cancelled["status"]["message"].lower())

    def test_browse_search_session_returns_partial_before_blocked_descendant(self) -> None:
        class BlockingFolderCache:
            supports_record_lookup = True

            def __init__(self) -> None:
                self.child_started = threading.Event()
                self.release_child = threading.Event()
                self.records = {
                    "dropbox:Music": {
                        "complete": True,
                        "direct_items": [
                            {"Name": "Anime-root.mp3", "Path": "Anime-root.mp3", "IsDir": False, "Size": 1},
                            {"Name": "Deep", "Path": "Deep", "IsDir": True, "Size": 0},
                        ],
                        "direct_folders": [
                            {"name": "Deep", "path": "Deep", "remote_path": "dropbox:Music/Deep"},
                        ],
                    },
                    "dropbox:Music/Deep": {
                        "complete": True,
                        "direct_items": [
                            {"Name": "Anime-deep.mp3", "Path": "Anime-deep.mp3", "IsDir": False, "Size": 2},
                        ],
                        "direct_folders": [],
                    },
                }

            def get(self, remote_path: str) -> dict | None:
                if remote_path == "dropbox:Music/Deep":
                    self.child_started.set()
                    self.release_child.wait(timeout=5.0)
                return self.records.get(remote_path)

            def status(self, remote_path: str) -> str:
                return "complete" if remote_path in self.records else "pending"

            def page_epoch_for(self, _page_key: str) -> float:
                return 123.0

            def ensure_known_subtree(self, *_args, **_kwargs) -> dict[str, int | float]:
                raise AssertionError("incremental search must not run the full subtree preflight")

        folder_cache = BlockingFolderCache()
        app = DropboxBrowser(
            SimulatedRclone(),
            "dropbox:",
            None,
            folder_cache=folder_cache,
            listing_cache=ListingCacheManager(ttl_seconds=1800),
        )
        self.addCleanup(app.shutdown)

        with TestServer(app) as server:
            started = time.perf_counter()
            first = server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=anime&session=1&limit=10")
            initial_elapsed = time.perf_counter() - started
            self.assertLess(initial_elapsed, 2.0)
            session_id = first["session_id"]
            self.assertFalse(first["status"]["search_scan_complete"])
            self.assertTrue(folder_cache.child_started.wait(timeout=2.0))

            partial = server.get_json(
                "/browse/endpoints/search?path=Music&recursive=1&query=anime&session_id="
                + quote(session_id)
                + "&limit=10"
            )
            self.assertFalse(partial["status"]["search_scan_complete"])
            partial_rows = list(first["results"]) + list(partial["results"])
            self.assertEqual([row["path"] for row in partial_rows], ["Music/Anime-root.mp3"])

            folder_cache.release_child.set()
            deadline = time.time() + 5.0
            final = partial
            while time.time() < deadline and not final["status"].get("complete"):
                time.sleep(0.01)
                final = server.get_json(
                    "/browse/endpoints/search?path=Music&recursive=1&query=anime&session_id="
                    + quote(session_id)
                    + "&limit=10"
                )

        self.assertTrue(final["status"]["complete"])

    def test_browse_search_candidate_pass_keeps_local_only_rows(self) -> None:
        local_root = self.create_local_root({"Music/local-only.txt": b"local"})

        class SearchFolderCache:
            def get(self, remote_path: str) -> dict | None:
                if remote_path == "dropbox:Music":
                    return {"complete": True, "direct_items": [], "direct_folders": []}
                return None

            def status(self, _remote_path: str) -> str:
                return "complete"

            def page_epoch_for(self, _page_key: str) -> float:
                return 123.0

            def ensure_known_subtree(self, _remote_path: str, page_epoch: float) -> dict[str, int | float]:
                return {"page_epoch": page_epoch, "queued_folder_count": 0, "pending_folder_count": 0, "missing_folder_count": 0}

        app = DropboxBrowser(
            SimulatedRclone(),
            "dropbox:",
            local_root,
            folder_cache=SearchFolderCache(),
            listing_cache=ListingCacheManager(ttl_seconds=1800),
        )
        self.addCleanup(app.shutdown)
        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=local+only")
        self.assertEqual([row["path"] for row in payload["results"]], ["Music/local-only.txt"])
        self.assertEqual(payload["results"][0]["status_label"], "Local Only")

    def test_browse_search_exact_repeat_uses_revision_keyed_snapshot_cache(self) -> None:
        class SearchFolderCache:
            revision = 7

            def __init__(self) -> None:
                self.read_count = 0

            def get(self, remote_path: str) -> dict | None:
                self.read_count += 1
                if remote_path == "dropbox:Music":
                    return {
                        "complete": True,
                        "direct_items": [{"Name": "Track.mp3", "Path": "Track.mp3", "IsDir": False, "Size": 1}],
                        "direct_folders": [],
                    }
                return None

            def status(self, _remote_path: str) -> str:
                return "complete"

            def page_epoch_for(self, _page_key: str) -> float:
                return 123.0

            def ensure_known_subtree(self, _remote_path: str, page_epoch: float) -> dict[str, int | float]:
                return {"page_epoch": page_epoch, "queued_folder_count": 0, "pending_folder_count": 0, "missing_folder_count": 0}

        folder_cache = SearchFolderCache()
        app = DropboxBrowser(
            SimulatedRclone(),
            "dropbox:",
            None,
            folder_cache=folder_cache,
            listing_cache=ListingCacheManager(ttl_seconds=1800),
        )
        self.addCleanup(app.shutdown)
        with TestServer(app) as server:
            first = server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=track")
            reads_after_first = folder_cache.read_count
            second = server.get_json("/browse/endpoints/search?path=Music&recursive=1&query=track")
        self.assertFalse(first["status"]["snapshot_cache_hit"])
        self.assertTrue(second["status"]["snapshot_cache_hit"])
        self.assertEqual(folder_cache.read_count, reads_after_first)
        self.assertEqual([row["path"] for row in second["results"]], ["Music/Track.mp3"])

    def test_browse_listing_endpoint_reuses_listing_cache_without_rclone_call(self) -> None:
        rclone = SimulatedRclone()
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        listing_cache.set("dropbox:", [
            {
                "Name": "cached.txt",
                "Path": "cached.txt",
                "IsDir": False,
                "Size": 6,
                "ModTime": "2024-01-01T12:00:00Z",
            },
        ])
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=None, listing_cache=listing_cache)

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/listing")

        self.assertEqual(payload["listing"]["source"], "listing_cache")
        self.assertEqual([row["display_name"] for row in payload["rows"]], ["cached.txt"])
        self.assertEqual(rclone.calls, [])

    def test_browse_listing_endpoint_reuses_folder_cache_direct_listing_without_rclone_call(self) -> None:
        class DirectListingFolderCache:
            def __init__(self) -> None:
                self.notified: list[tuple[str | None, bool]] = []
                self.requests: list[str] = []

            def notify_page_load(self, _page_time: float, *, page_key: str | None = None, force: bool = False) -> None:
                self.notified.append((page_key, force))

            def invalidate(self, _remote_path: str) -> None:
                return None

            def get(self, _remote_path: str) -> dict | None:
                return None

            def request(self, remote_path: str, *_args, **_kwargs) -> None:
                self.requests.append(remote_path)

            def get_direct_listing(self, remote_path: str) -> list[dict]:
                self.requests.append(f"direct:{remote_path}")
                return [
                    {
                        "Name": "cached.txt",
                        "Path": "cached.txt",
                        "IsDir": False,
                        "Size": 6,
                        "ModTime": "2024-01-01T12:00:00Z",
                    },
                ]

        rclone = SimulatedRclone()
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        folder_cache = DirectListingFolderCache()
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=listing_cache)

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/listing")

        self.assertEqual(payload["listing"]["source"], "folder_cache_direct")
        self.assertEqual(payload["rows"][0]["display_name"], "cached.txt")
        self.assertEqual(folder_cache.notified, [("", False)])
        self.assertEqual(folder_cache.requests, ["direct:dropbox:"])
        self.assertEqual(rclone.calls, [])

    def test_browse_listing_endpoint_refresh_invalidates_same_caches_as_server_render(self) -> None:
        class TrackingFolderCache:
            def __init__(self) -> None:
                self.invalidated: list[str] = []
                self.notified: list[tuple[str | None, bool]] = []

            def notify_page_load(self, _page_time: float, *, page_key: str | None = None, force: bool = False) -> None:
                self.notified.append((page_key, force))

            def invalidate(self, remote_path: str) -> None:
                self.invalidated.append(remote_path)

            def get(self, _remote_path: str) -> dict | None:
                return None

            def request(self, *_args, **_kwargs) -> None:
                return None

        rclone = SimulatedRclone({
            "dropbox:music": [SimulatedLsjsonResponse(items=[remote_dir_item("album")])],
        })
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        listing_cache.set("dropbox:music", [{"Name": "stale.txt"}])
        folder_cache = TrackingFolderCache()
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=listing_cache)

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/listing?path=music&refresh=1")

        self.assertEqual(payload["listing"]["source"], "rclone")
        self.assertEqual(payload["pending_metadata_paths"], ["music/album"])
        self.assertEqual(
            listing_cache.get("dropbox:music"),
            [{"Name": "album", "Path": "album", "IsDir": True, "Size": 0, "ModTime": "2024-01-01T12:00:00Z"}],
        )
        self.assertEqual(folder_cache.notified, [("music", True)])
        self.assertEqual(folder_cache.invalidated, ["dropbox:music", "dropbox:music/album"])

    def test_browse_listing_endpoint_uses_resolved_local_path_for_windows_renamed_match(self) -> None:
        local_root = self.create_local_root({
            "contains？question.txt": b"local",
        })
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[{
                "Name": "contains?question.txt",
                "Path": "contains?question.txt",
                "IsDir": False,
                "Size": 5,
                "ModTime": "2024-01-01T12:00:00Z",
            }])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/listing")

        row = payload["rows"][0]
        self.assertEqual(row["display_name"], "contains?question.txt")
        self.assertEqual(row["local_copy_path"], str(local_root / "contains？question.txt"))

    def test_browse_listing_endpoint_rejects_parent_segments(self) -> None:
        rclone = SimulatedRclone()
        app = self._build_app(rclone, local_root=None, workers=1)

        with TestServer(app) as server:
            with self.assertRaises(HTTPError) as ctx:
                server.get_text("/browse/endpoints/listing?path=..")

        self.assertEqual(ctx.exception.code, HTTPStatus.BAD_REQUEST)
        self.assertEqual(rclone.calls, [])

    def test_browse_listing_endpoint_row_fields_match_representative_html_rows(self) -> None:
        local_root = self.create_local_root({
            "folder/inside.txt": b"inside",
            "both.txt": b"both",
            "local-only.txt": b"local",
        })
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[
                remote_dir_item("folder"),
                remote_file_item("both.txt", local_root / "both.txt"),
                {
                    "Name": "remote-only.txt",
                    "Path": "remote-only.txt",
                    "IsDir": False,
                    "Size": 10,
                    "ModTime": "2024-01-02T12:00:00Z",
                },
            ])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/listing")

        local_root_prefix = str(local_root.parent)
        if local_root_prefix and local_root_prefix != "." and not local_root_prefix.endswith(("\\", "/")):
            local_root_prefix += "\\"
        self.assertEqual(payload["page"]["title"], "SDB: Dropbox (dropbox:)")
        self.assertEqual(payload["page"]["current_local_folder"], str(local_root))
        self.assertEqual(payload["page"]["local_root_prefix"], local_root_prefix)
        self.assertEqual(payload["page"]["local_root_name"], local_root.name)
        self.assertEqual(payload["page"]["dropbox_home_url"], "https://www.dropbox.com/home")
        self.assertEqual(payload["breadcrumbs"], [{"name": "Dropbox", "path": "", "href": "/"}])
        self.assertEqual(payload["sort"]["current_key"], "name")
        self.assertEqual(payload["sort"]["current_direction"], "asc")
        self.assertTrue(payload["current_folder_info"]["poll_current_file_statuses"])

        folder_row = next(row for row in payload["rows"] if row["display_name"] == "folder")
        self.assertEqual(folder_row["id"], "folder:folder")
        self.assertEqual(folder_row["kind"], "folder")
        self.assertTrue(folder_row["is_dir"])
        self.assertEqual(folder_row["type_label"], "folder")
        self.assertEqual(folder_row["icon_name"], "folder-base.svg")
        self.assertEqual(folder_row["icon_href"], "/assets/icons/material-icon-theme/folder-base.svg")
        self.assertEqual(folder_row["status_label"], "Loading")
        self.assertEqual(folder_row["status_class"], "loading")
        self.assertEqual(folder_row["size_display"], "—")
        self.assertEqual(folder_row["date_display"], "")
        self.assertEqual(folder_row["sort_name"], "folder")
        self.assertEqual(folder_row["sort_type"], "folder")
        self.assertEqual(folder_row["sort_status"], "Loading")
        self.assertEqual(folder_row["sort_size"], 0)
        self.assertIsInstance(folder_row["sort_date"], float)
        self.assertEqual(folder_row["local_copy_path"], str(local_root / "folder"))
        self.assertEqual(folder_row["folder_href"], "/?path=folder&path_schema=2")
        self.assertEqual(folder_row["sync"], {"allowed": False, "directions": []})
        both_row = next(row for row in payload["rows"] if row["display_name"] == "both.txt")
        self.assertEqual(both_row["icon_name"], "document.svg")
        self.assertEqual(both_row["status_label"], "Synced")
        self.assertEqual(both_row["status_class"], "both")
        self.assertEqual(both_row["source"], "remote")
        self.assertEqual(both_row["size_display"], "4 B")
        self.assertEqual(both_row["preview_href"], "/file?path=both.txt&source=remote&path_schema=2")
        self.assertEqual(both_row["download_href"], "/download?path=both.txt&source=remote&path_schema=2")
        self.assertEqual(both_row["local_copy_path"], str(local_root / "both.txt"))
        self.assertEqual(both_row["sync"], {"allowed": False, "directions": []})
        remote_only_row = next(row for row in payload["rows"] if row["display_name"] == "remote-only.txt")
        self.assertEqual(remote_only_row["status_label"], "Dropbox Only")
        self.assertEqual(remote_only_row["sync"], {"allowed": True, "directions": ["dropbox_to_local"]})
        local_only_row = next(row for row in payload["rows"] if row["display_name"] == "local-only.txt")
        self.assertEqual(local_only_row["source"], "local")
        self.assertEqual(local_only_row["status_label"], "Local Only")
        self.assertEqual(local_only_row["preview_href"], "/file?path=local-only.txt&source=local&path_schema=2")
        self.assertEqual(local_only_row["download_href"], "/download?path=local-only.txt&source=local&path_schema=2")
        self.assertEqual(local_only_row["sync"], {"allowed": True, "directions": ["local_to_dropbox"]})

    def test_browse_listing_endpoint_exposes_thumbnail_fields_for_images_only(self) -> None:
        local_root = self.create_local_root({
            "cover.png": b"local-cover-different-size",
            "notes.txt": b"notes",
        })
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[
                {
                    "Name": "cover.png",
                    "Path": "cover.png",
                    "IsDir": False,
                    "Size": 5,
                    "ModTime": "2024-01-02T12:00:00Z",
                },
                {
                    "Name": "notes.txt",
                    "Path": "notes.txt",
                    "IsDir": False,
                    "Size": 5,
                    "ModTime": "2024-01-02T12:01:00Z",
                },
            ])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/listing")

        image_row = next(row for row in payload["rows"] if row["display_name"] == "cover.png")
        self.assertTrue(image_row["thumbnailable"])
        self.assertEqual(image_row["thumbnail_source"], "local")
        self.assertEqual(image_row["thumbnail_href"], "/thumbnail?path=cover.png&source=local&path_schema=2")
        self.assertEqual(image_row["icon_href"], "/assets/icons/material-icon-theme/image.svg")
        self.assertEqual(image_row["preview_href"], "/file?path=cover.png&source=remote&path_schema=2")
        self.assertEqual(image_row["download_href"], "/download?path=cover.png&source=remote&path_schema=2")
        self.assertEqual(image_row["status_label"], "Has Diffs")

        text_row = next(row for row in payload["rows"] if row["display_name"] == "notes.txt")
        self.assertFalse(text_row["thumbnailable"])
        self.assertIsNone(text_row["thumbnail_source"])
        self.assertIsNone(text_row["thumbnail_href"])
        self.assertEqual(text_row["icon_href"], "/assets/icons/material-icon-theme/document.svg")

    def test_browse_listing_endpoint_exposes_video_thumbnail_fields_for_mov(self) -> None:
        local_root = self.create_local_root({"clip.mov": b"local-movie-bytes"})
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[
                {
                    "Name": "clip.mov",
                    "Path": "clip.mov",
                    "IsDir": False,
                    "Size": 5,
                    "ModTime": "2024-01-02T12:00:00Z",
                },
                {
                    "Name": "remote-only.mov",
                    "Path": "remote-only.mov",
                    "IsDir": False,
                    "Size": 7,
                    "ModTime": "2024-01-02T12:01:00Z",
                },
            ])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/listing")

        row = next(row for row in payload["rows"] if row["display_name"] == "clip.mov")
        self.assertTrue(row["video_thumbnailable"])
        self.assertEqual(row["media_kind"], "video")
        self.assertEqual(row["video_thumbnail_source"], "local")
        self.assertEqual(row["video_thumbnail_href"], "/video/endpoints/thumbnail?path=clip.mov&source=local&path_schema=2")
        self.assertEqual(row["preview_href"], "/preview?path=clip.mov&source=remote&path_schema=2")
        self.assertEqual(row["original_file_href"], "/file?path=clip.mov&source=remote&path_schema=2")
        self.assertFalse(row["thumbnailable"])
        self.assertIsNone(row["thumbnail_href"])

        remote_row = next(row for row in payload["rows"] if row["display_name"] == "remote-only.mov")
        self.assertEqual(remote_row["preview_href"], "/preview?path=remote-only.mov&source=remote&path_schema=2")
        self.assertEqual(remote_row["original_file_href"], "/file?path=remote-only.mov&source=remote&path_schema=2")

    def test_browse_search_endpoint_exposes_thumbnail_fields_for_image_results_only(self) -> None:
        class SearchFolderCache:
            def __init__(self, records: dict[str, dict]) -> None:
                self.records = records

            def get(self, remote_path: str) -> dict | None:
                return self.records.get(remote_path)

            def status(self, remote_path: str) -> str:
                data = self.records.get(remote_path)
                if data is None:
                    return "pending"
                return "complete" if data.get("complete") else "partial"

            def page_epoch_for(self, _page_key: str) -> float:
                return 1234.5

            def ensure_known_subtree(self, _remote_path: str, page_epoch: float) -> dict[str, int | float]:
                return {
                    "page_epoch": page_epoch,
                    "queued_folder_count": 0,
                    "pending_folder_count": 0,
                    "missing_folder_count": 0,
                }

        local_root = self.create_local_root({
            "Photos/cover.png": b"local-cover-different-size",
        })
        folder_cache = SearchFolderCache({
            "dropbox:Photos": {
                "complete": True,
                "direct_items": [
                    {"Name": "cover.png", "Path": "cover.png", "IsDir": False, "Size": 5, "ModTime": "2024-01-02T12:00:00Z"},
                    {"Name": "notes.txt", "Path": "notes.txt", "IsDir": False, "Size": 5, "ModTime": "2024-01-02T12:01:00Z"},
                ],
                "direct_files": [
                    {"name": "cover.png", "path": "cover.png", "remote_path": "dropbox:Photos/cover.png", "size": 5, "mtime": 1704196800.0},
                    {"name": "notes.txt", "path": "notes.txt", "remote_path": "dropbox:Photos/notes.txt", "size": 5, "mtime": 1704196860.0},
                ],
                "direct_folders": [],
            },
        })
        app = DropboxBrowser(
            SimulatedRclone(),
            "dropbox:",
            local_root,
            folder_cache=folder_cache,
            listing_cache=ListingCacheManager(ttl_seconds=1800),
        )

        with TestServer(app) as server:
            image_payload = server.get_json("/browse/endpoints/search?path=Photos&recursive=1&query=cover")
            text_payload = server.get_json("/browse/endpoints/search?path=Photos&recursive=1&query=notes")

        image_row = image_payload["results"][0]
        self.assertTrue(image_row["thumbnailable"])
        self.assertEqual(image_row["thumbnail_source"], "local")
        self.assertEqual(image_row["thumbnail_href"], "/thumbnail?path=Photos%2Fcover.png&source=local&path_schema=2")
        self.assertEqual(image_row["icon_href"], "/assets/icons/material-icon-theme/image.svg")
        self.assertEqual(image_row["preview_href"], "/file?path=Photos%2Fcover.png&source=remote&path_schema=2")
        self.assertEqual(image_row["status_label"], "Has Diffs")

        text_row = text_payload["results"][0]
        self.assertFalse(text_row["thumbnailable"])
        self.assertIsNone(text_row["thumbnail_source"])
        self.assertIsNone(text_row["thumbnail_href"])
        self.assertEqual(text_row["icon_href"], "/assets/icons/material-icon-theme/document.svg")

    def test_browse_listing_endpoint_serializes_local_only_folder_metadata_as_final_values(self) -> None:
        local_root = self.create_local_root({
            "albums-local/track.txt": b"track",
        })
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)

        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/listing")

        folder_row = next(row for row in payload["rows"] if row["display_name"] == "albums-local")
        self.assertEqual(folder_row["status_label"], "Local Only")
        self.assertEqual(folder_row["size_display"], "—")
        self.assertEqual(folder_row["count_display"], "")
        self.assertTrue(folder_row["date_display"])
        self.assertTrue(folder_row["metadata_complete"])
        self.assertEqual(folder_row["sort_date"], (local_root / "albums-local").stat().st_mtime)
        self.assertEqual(payload["pending_metadata_paths"], [])

    def test_browse_listing_endpoint_keeps_partial_folder_rows_pending_and_serializes_in_progress_values(self) -> None:
        local_root = self.create_local_root({
            "music/Album/track.mp3": b"track",
            "music/Album/Disc 1/song.mp3": b"song!!",
        })
        rclone = SimulatedRclone({
            "dropbox:music": [SimulatedLsjsonResponse(items=[remote_dir_item("Album")])],
            "dropbox:music/Album": [SimulatedLsjsonResponse(items=[
                remote_file_item("track.mp3", local_root / "music" / "Album" / "track.mp3", mod_time="2024-01-02T12:00:00Z"),
                remote_dir_item("Disc 1", mod_time="2024-01-01T12:00:00Z"),
            ])],
            "dropbox:music/Album/Disc 1": [SimulatedLsjsonResponse(
                items=[remote_file_item("song.mp3", local_root / "music" / "Album" / "Disc 1" / "song.mp3", mod_time="2024-01-03T12:00:00Z")],
                delay=0.25,
            )],
        })
        app = self._build_app(rclone, local_root=local_root, workers=2)
        assert app.folder_cache is not None

        with TestServer(app) as server:
            server.get_json("/browse/endpoints/listing?path=music")
            wait_until(
                lambda: (
                    app.folder_cache.get("dropbox:music/Album")
                    if (app.folder_cache.get("dropbox:music/Album") or {}).get("complete") is False
                    else None
                ),
                description="partial album folder cache",
            )
            payload = server.get_json("/browse/endpoints/listing?path=music")

        album_row = next(row for row in payload["rows"] if row["display_name"] == "Album")
        self.assertEqual(album_row["size_display"], "5 B")
        self.assertEqual(album_row["count_display"], "1 files")
        self.assertEqual(album_row["date_display"], "2024-01-02 07:00")
        self.assertFalse(album_row["metadata_complete"])
        self.assertEqual(payload["pending_metadata_paths"], ["music/Album"])

    def test_build_browse_snapshot_reuses_folder_cache_direct_listing_and_sorts_rows(self) -> None:
        class DirectListingFolderCache:
            def __init__(self) -> None:
                self.notified: list[tuple[str | None, bool]] = []
                self.requests: list[str] = []

            def notify_page_load(self, _page_time: float, *, page_key: str | None = None, force: bool = False) -> None:
                self.notified.append((page_key, force))

            def invalidate(self, _remote_path: str) -> None:
                return None

            def get(self, _remote_path: str) -> dict | None:
                return None

            def request(self, remote_path: str, *_args, **_kwargs) -> None:
                self.requests.append(remote_path)

            def get_direct_listing(self, remote_path: str) -> list[dict]:
                self.requests.append(f"direct:{remote_path}")
                return [
                    {
                        "Name": "b.txt",
                        "Path": "b.txt",
                        "IsDir": False,
                        "Size": 2,
                        "ModTime": "2024-01-02T12:00:00Z",
                    },
                    {
                        "Name": "a.txt",
                        "Path": "a.txt",
                        "IsDir": False,
                        "Size": 1,
                        "ModTime": "2024-01-01T12:00:00Z",
                    },
                ]

        rclone = SimulatedRclone()
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        folder_cache = DirectListingFolderCache()
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=listing_cache)

        snapshot = app.build_browse_snapshot("", "name", "asc", page_time=1234.5)

        self.assertEqual(snapshot.listing_source, "folder_cache_direct")
        self.assertEqual([entry["name"] for entry in snapshot.entries], ["a.txt", "b.txt"])
        self.assertEqual(snapshot.sort_key, "name")
        self.assertEqual(snapshot.direction, "asc")
        self.assertEqual(snapshot.remote_path, "dropbox:")
        self.assertEqual(folder_cache.notified, [("", False)])
        self.assertEqual(folder_cache.requests, ["direct:dropbox:"])
        self.assertEqual(rclone.calls, [])

    def test_build_browse_snapshot_force_refresh_invalidates_current_and_child_folder_metadata(self) -> None:
        class TrackingFolderCache:
            def __init__(self) -> None:
                self.invalidated: list[str] = []
                self.notified: list[tuple[str | None, bool]] = []

            def notify_page_load(self, _page_time: float, *, page_key: str | None = None, force: bool = False) -> None:
                self.notified.append((page_key, force))

            def invalidate(self, remote_path: str) -> None:
                self.invalidated.append(remote_path)

            def get(self, _remote_path: str) -> dict | None:
                return None

            def request(self, *_args, **_kwargs) -> None:
                return None

        rclone = SimulatedRclone({
            "dropbox:music": [SimulatedLsjsonResponse(items=[remote_dir_item("album")])],
        })
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        folder_cache = TrackingFolderCache()
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=listing_cache)

        snapshot = app.build_browse_snapshot("music", "name", "asc", force_refresh=True, page_time=1234.5)

        self.assertEqual(snapshot.remote_folder_count, 1)
        self.assertEqual(snapshot.folder_cache_missing, 1)
        self.assertEqual(snapshot.folder_cache_map, {"album": None})
        self.assertEqual(folder_cache.notified, [("music", True)])
        self.assertEqual(folder_cache.invalidated, ["dropbox:music", "dropbox:music/album"])

    def test_build_browse_snapshot_uses_resolved_local_path_for_windows_renamed_match(self) -> None:
        local_root = self.create_local_root({
            "contains？question.txt": b"local",
        })
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[
                {
                    "Name": "contains?question.txt",
                    "Path": "contains?question.txt",
                    "IsDir": False,
                    "Size": 5,
                    "ModTime": "2024-01-01T12:00:00Z",
                },
            ])],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)

        snapshot = app.build_browse_snapshot("", "name", "asc")

        self.assertEqual(len(snapshot.entries), 1)
        self.assertEqual(snapshot.entries[0]["name"], "contains?question.txt")
        self.assertEqual(snapshot.entries[0]["local_path"], str(local_root / "contains？question.txt"))

    def test_list_entries_uses_folder_cache_direct_listing_when_listing_cache_misses(self) -> None:
        class DirectListingFolderCache:
            def __init__(self) -> None:
                self.requests: list[str] = []

            def get_direct_listing(self, remote_path: str) -> list[dict]:
                self.requests.append(remote_path)
                return [
                    {
                        "Name": "cached.txt",
                        "Path": "cached.txt",
                        "IsDir": False,
                        "Size": 6,
                        "ModTime": "2024-01-01T12:00:00Z",
                    },
                ]

        rclone = SimulatedRclone()
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        folder_cache = DirectListingFolderCache()
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=listing_cache)

        entries = app.list_entries("")

        self.assertEqual([entry["name"] for entry in entries], ["cached.txt"])
        self.assertEqual(entries[0]["remote_size"], 6)
        self.assertEqual(folder_cache.requests, ["dropbox:"])
        self.assertEqual(rclone.calls, [])

    def test_list_entries_force_refresh_bypasses_folder_cache_direct_listing(self) -> None:
        class DirectListingFolderCache:
            def __init__(self) -> None:
                self.requests: list[str] = []

            def get_direct_listing(self, remote_path: str) -> list[dict]:
                self.requests.append(remote_path)
                return [
                    {
                        "Name": "cached.txt",
                        "Path": "cached.txt",
                        "IsDir": False,
                        "Size": 6,
                        "ModTime": "2024-01-01T12:00:00Z",
                    },
                ]

        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(items=[
                    {
                        "Name": "fresh.txt",
                        "Path": "fresh.txt",
                        "IsDir": False,
                        "Size": 9,
                        "ModTime": "2024-01-02T12:00:00Z",
                    },
                ]),
            ],
        })
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        listing_cache.set("dropbox:", [
            {
                "Name": "listing-cache.txt",
                "Path": "listing-cache.txt",
                "IsDir": False,
                "Size": 1,
                "ModTime": "2024-01-01T12:00:00Z",
            },
        ])
        folder_cache = DirectListingFolderCache()
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=listing_cache)

        entries = app.list_entries("", force_refresh=True)

        self.assertEqual([entry["name"] for entry in entries], ["fresh.txt"])
        self.assertEqual(folder_cache.requests, [])
        self.assertEqual([call["target"] for call in rclone.calls], ["dropbox:"])

    def test_refresh_cache_post_invalidates_current_folder_only(self) -> None:
        rclone = SimulatedRclone()
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        folder_cache = RecordingFolderCache()
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=listing_cache)
        listing_cache.set("dropbox:music", [{"Name": "old.txt"}])
        listing_cache.set("dropbox:music/child", [{"Name": "child.txt"}])

        with TestServer(app) as server:
            payload = server.post_json("/refresh-cache", {"path": "music", "recursive": "0"})

        self.assertEqual(payload["status"], "refreshing")
        self.assertFalse(payload["recursive"])
        self.assertIn("dropbox:music", payload["invalidated"])
        self.assertIsNone(listing_cache.get("dropbox:music"))
        self.assertIsNotNone(listing_cache.get("dropbox:music/child"))
        self.assertEqual(folder_cache.invalidated, ["dropbox:music"])
        self.assertEqual(folder_cache.invalidated_trees, [])
        self.assertEqual(folder_cache.requests, ["dropbox:music"])
        self.assertEqual(folder_cache.notified[0][1:], ("music", True))

    def test_refresh_cache_post_with_shift_invalidates_known_children(self) -> None:
        rclone = SimulatedRclone()
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        folder_cache = RecordingFolderCache()
        app = DropboxBrowser(rclone, "dropbox:", None, folder_cache=folder_cache, listing_cache=listing_cache)
        listing_cache.set("dropbox:music", [{"Name": "old.txt"}])
        listing_cache.set("dropbox:music/child", [{"Name": "child.txt"}])
        listing_cache.set("dropbox:other", [{"Name": "other.txt"}])

        with TestServer(app) as server:
            payload = server.post_json("/refresh-cache", {"path": "music", "recursive": "1"})

        self.assertTrue(payload["recursive"])
        self.assertEqual(folder_cache.invalidated, [])
        self.assertEqual(folder_cache.invalidated_trees, ["dropbox:music"])
        self.assertIsNone(listing_cache.get("dropbox:music"))
        self.assertIsNone(listing_cache.get("dropbox:music/child"))
        self.assertIsNotNone(listing_cache.get("dropbox:other"))
        self.assertEqual(folder_cache.requests, [])

    def test_recursive_refresh_does_not_enqueue_recursive_folder_rebuild(self) -> None:
        started = threading.Event()
        wait_event = threading.Event()
        rclone = SimulatedRclone({
            "dropbox:music": [
                SimulatedLsjsonResponse(
                    items=[remote_dir_item("child")],
                    started_event=started,
                    wait_event=wait_event,
                ),
            ],
        })
        app = self._build_app(rclone, local_root=None, workers=1)
        assert app.folder_cache is not None

        with TestServer(app) as server:
            server.post_json("/refresh-cache", {"path": "music", "recursive": "1"})

            cache = app.folder_cache
            self.assertNotIn(cache.record_state("dropbox:music"), {"queued", "running"})

            self.assertFalse(started.wait(0.05))
            self.assertEqual(rclone.calls, [])

        wait_event.set()

    def test_refresh_reload_primes_current_folder_direct_listing_for_music(self) -> None:
        for recursive in ("0", "1"):
            with self.subTest(recursive=recursive):
                rclone = SimulatedRclone({
                    "dropbox:music": [
                        SimulatedLsjsonResponse(items=[remote_dir_item("album")]),
                    ],
                })
                app = self._build_app(rclone, local_root=None, workers=1)
                cache = app.folder_cache
                assert cache is not None

                with TestServer(app) as server:
                    server.post_json("/refresh-cache", {"path": "music", "recursive": recursive})
                    server.get_json("/browse/endpoints/listing?path=music")

                data = cache.get("dropbox:music") or {}
                self.assertEqual(
                    [(folder["name"], folder["remote_path"]) for folder in data.get("direct_folders", [])],
                    [("album", "dropbox:music/album")],
                )

    def test_listing_cache_invalidate_tree_marks_descendants_stale_without_scanning(self) -> None:
        cache = ListingCacheManager(ttl_seconds=1800)
        cache.set("dropbox:music", [{"Name": "old.txt"}])
        cache.set("dropbox:music/child", [{"Name": "child.txt"}])
        cache.set("dropbox:other", [{"Name": "other.txt"}])

        invalidated = cache.invalidate_tree("dropbox:music")

        self.assertEqual(invalidated, ["dropbox:music"])
        self.assertIsNone(cache.get("dropbox:music"))
        self.assertIsNone(cache.get("dropbox:music/child"))
        self.assertIsNotNone(cache.get("dropbox:other"))

        cache.set("dropbox:music/child", [{"Name": "fresh.txt"}])
        self.assertEqual(cache.get("dropbox:music/child"), [{"Name": "fresh.txt"}])

    def test_listing_cache_invalidate_tree_handles_remote_root_descendants(self) -> None:
        cache = ListingCacheManager(ttl_seconds=1800)
        cache.set("dropbox:", [{"Name": "old-root.txt"}])
        cache.set("dropbox:music", [{"Name": "old-child.txt"}])

        invalidated = cache.invalidate_tree("dropbox:")

        self.assertEqual(invalidated, ["dropbox:"])
        self.assertIsNone(cache.get("dropbox:"))
        self.assertIsNone(cache.get("dropbox:music"))

    def test_folder_cache_invalidate_tree_removes_current_and_known_child_files(self) -> None:
        rclone = SimulatedRclone()
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        for remote_path in ("dropbox:music", "dropbox:music/child", "dropbox:other"):
            cache_file = cache._cache_path(remote_path)
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps({
                "remote_path": remote_path,
                "schema_version": DIFF_CACHE_SCHEMA_VERSION,
                "local_root": None,
                "cached_at": time.time(),
                "complete": True,
                "diff_complete": True,
                "lightweight": True,
                "direct_folders": [],
            }), encoding="utf-8")
        with cache._lock:
            live_rec = cache._get_or_create_record_locked("dropbox:music/live")
            live_rec.has_data = True
            live_rec.direct_done = True

        invalidated = cache.invalidate_tree("dropbox:music")

        self.assertEqual(invalidated, ["dropbox:music", "dropbox:music/live"])
        self.assertFalse(cache._cache_path("dropbox:music").exists())
        self.assertIsNone(cache.get("dropbox:music/child"))
        self.assertTrue(cache._cache_path("dropbox:other").exists())
        self.assertIsNone(cache.get("dropbox:music/live"))

        with cache._lock:
            child_rec = cache._get_or_create_record_locked("dropbox:music/child")
            child_rec.has_data = True
            child_rec.direct_done = True
            child_rec.diff_status = "unavailable"
            child_rec.diff_complete = True
            cache._write_cache("dropbox:music/child", complete=True)
        self.assertIsNotNone(cache.get("dropbox:music/child"))

    def test_manual_refresh_invalidates_current_folder_metadata_cache(self) -> None:
        local_root = self.create_local_root({
            "dropbox_browser_test/audio_urls.txt": b"old urls",
        })
        changed_remote = {
            "Name": "audio_urls.txt",
            "Path": "audio_urls.txt",
            "IsDir": False,
            "Size": len(b"changed remote urls"),
            "ModTime": "2024-01-01T12:00:00Z",
        }
        rclone = SimulatedRclone({
            "dropbox:dropbox_browser_test": [
                SimulatedLsjsonResponse(items=[
                    remote_file_item("audio_urls.txt", local_root / "dropbox_browser_test" / "audio_urls.txt"),
                ]),
                SimulatedLsjsonResponse(items=[changed_remote]),
            ],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)
        cache = app.folder_cache
        assert cache is not None

        with TestServer(app) as server:
            server.get_json("/browse/endpoints/listing?path=dropbox_browser_test")
            self._wait_folder_info(
                server,
                current="dropbox_browser_test",
                predicate=lambda data: data.get("dropbox_browser_test", {}).get("diff_status") == "synced",
            )

            refreshed = server.get_json("/browse/endpoints/listing?path=dropbox_browser_test&refresh=1")
            data = wait_until(
                lambda: cache.get("dropbox:dropbox_browser_test")
                if (cache.get("dropbox:dropbox_browser_test") or {}).get("diff_status") == "has_diffs"
                else None,
                description="refreshed folder diff recompute",
            )

        audio_row = next(row for row in refreshed["rows"] if row["display_name"] == "audio_urls.txt")
        self.assertEqual(audio_row["status_label"], "Has Diffs")
        self.assertEqual(data["file_statuses"]["audio_urls.txt"]["diff_status"], "has_diffs")
        self.assertGreaterEqual(
            sum(1 for call in rclone.calls if call["target"] == "dropbox:dropbox_browser_test"),
            2,
        )

    def test_folder_cache_disk_read_lru_reuses_parsed_record_and_invalidates_on_rewrite(self) -> None:
        rclone = SimulatedRclone()
        app = self._build_app(rclone, local_root=None, workers=1)
        cache = app.folder_cache
        assert cache is not None
        key, remote_path, _ = cache._key_for_backend("dropbox", "huge")
        cache_file = cache._cache_path_for_key(key)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        record_v1 = {
            "remote_path": remote_path,
            "backend_id": key[0],
            "backend_fingerprint": key[1],
            "rel_path": key[2],
            "schema_version": DIFF_CACHE_SCHEMA_VERSION,
            "local_root": None,
            "cached_at": time.time(),
            "complete": True,
            "diff_complete": True,
            "size": 100,
            "file_count": 1,
            "direct_items": [],
            "direct_files": [],
            "direct_folders": [],
            "normalized_entries": [],
        }
        cache_file.write_text(json.dumps(record_v1), encoding="utf-8")

        real_loads = json.loads
        load_calls = 0

        def counting_loads(text, *args, **kwargs):
            nonlocal load_calls
            load_calls += 1
            return real_loads(text, *args, **kwargs)

        from unittest.mock import patch

        with patch("dropbox_browser.foldercache.json.loads", side_effect=counting_loads):
            first = cache.get_for_backend("dropbox", "huge")
            second = cache.get_for_backend("dropbox", "huge")
            third = cache.get_for_backend("dropbox", "huge")
            self.assertIsNotNone(first)
            self.assertEqual(first["size"], 100)
            self.assertEqual(second["size"], 100)
            self.assertEqual(third["size"], 100)
            self.assertEqual(load_calls, 1, "Repeated reads of unchanged disk cache must hit stat-validated LRU")

            # External rewrite with new content/size invalidates the cached parse
            record_v2 = dict(record_v1, size=250000, cached_at=time.time() + 1)
            cache_file.write_text(json.dumps(record_v2), encoding="utf-8")
            fourth = cache.get_for_backend("dropbox", "huge")
            self.assertIsNotNone(fourth)
            self.assertEqual(fourth["size"], 250000)
            self.assertEqual(load_calls, 2)

            # Explicit invalidation removes disk file and LRU entry
            cache.invalidate_for_backend("dropbox", "huge")
            self.assertIsNone(cache.get_for_backend("dropbox", "huge"))

    def test_parse_direct_listing_entries_matches_parse_direct_listing(self) -> None:
        from dropbox_browser.foldercache_compute import parse_direct_listing, parse_direct_listing_entries

        items = [
            {"Name": "photo.jpg", "Size": 1024, "IsDir": False, "ModTime": "2026-01-01T12:00:00Z", "ID": "id-1", "Hashes": {"sha1": "ABC"}},
            {"Name": "100% real.png", "Size": 50, "IsDir": False, "ModTime": "2026-01-02T12:00:00Z"},
            {"Name": "sub", "Size": 0, "IsDir": True, "ModTime": "2026-01-03T12:00:00Z"},
            {"Name": "dup.txt", "Size": 10, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"},
            {"Name": "dup.txt", "Size": 20, "IsDir": True, "ModTime": "2026-01-01T00:00:00Z"},
            {"Name": "doc.gdoc", "Size": 0, "IsDir": False, "Unsupported": True, "UnsupportedReason": "gdoc"},
            {"Name": ".DS_Store", "Size": 12, "IsDir": False},
        ]
        full = parse_direct_listing(items, "dropbox:Camera Uploads", rel_path="Camera Uploads")
        fast = parse_direct_listing_entries(items, rel_path="Camera Uploads")
        self.assertEqual(fast, full.normalized_entries)

    def test_listing_cache_siblings_map_is_cached_and_invalidated(self) -> None:
        cache = ListingCacheManager(ttl_seconds=1800)
        items = [
            {"Name": "a.jpg", "Path": "a.jpg", "IsDir": False, "Size": 100},
            {"Name": "b.jpg", "Path": "b.jpg", "IsDir": False, "Size": 200},
        ]
        cache.set("dropbox:cam", items, namespace="ns1")
        sibs1 = cache.get_siblings_map("dropbox:cam", namespace="ns1")
        sibs2 = cache.get_siblings_map("dropbox:cam", namespace="ns1")
        self.assertIsNotNone(sibs1)
        self.assertIs(sibs1, sibs2)
        self.assertEqual(sibs1["a.jpg"][0]["Size"], 100)

        cache.invalidate("dropbox:cam", namespace="ns1")
        self.assertIsNone(cache.get_siblings_map("dropbox:cam", namespace="ns1"))

    def test_browse_listing_response_cache_serves_warm_payload_and_busts_on_local_edit(self) -> None:
        local_files = {f"big/img_{i:03d}.jpg": b"data" for i in range(60)}
        local_root = self.create_local_root(local_files)
        remote_items = [
            remote_file_item(f"img_{i:03d}.jpg", local_root / "big" / f"img_{i:03d}.jpg")
            for i in range(60)
        ]
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[remote_dir_item("big")])],
            "dropbox:big": [SimulatedLsjsonResponse(items=remote_items)],
        })
        app = self._build_app(rclone, local_root=local_root, workers=1)
        with TestServer(app) as server:
            first = server.get_json("/browse/endpoints/listing?path=big&path_schema=2")
            self.assertEqual(len(first["rows"]), 60)
            second = server.get_json("/browse/endpoints/listing?path=big&path_schema=2")
            self.assertEqual(len(second["rows"]), 60)

            # Mutating one local file's content in place MUST bust the response cache immediately!
            (local_root / "big" / "img_000.jpg").write_bytes(b"mutated-longer-content!!")
            third = server.get_json("/browse/endpoints/listing?path=big&path_schema=2")
            row0 = next(r for r in third["rows"] if r["display_name"] == "img_000.jpg")
            self.assertEqual(row0["status_label"], "Has Diffs")


class FolderCacheFlushInvalidationRaceTests(AppTestCase):
    """Deterministic regression tests for the background-flush race:
    `_flush_dirty_cache_writes` snapshots a record and writes it to a
    private temp file outside the lock. If `invalidate()` runs while
    that temp write is in flight, the staged flush must not recreate
    the invalidated record when it reaches the final-path replace.

    Each test gates the temp-file write on threading events (no sleeps
    or probabilistic scheduling): the flush is provably paused after
    its snapshot, invalidation happens on the main thread, and only
    then is the flush released.
    """

    def _seed_dirty_record(self, cache, remote_path: str, size: int) -> None:
        with cache._lock:
            rec = cache._get_or_create_record_locked(remote_path)
            rec.has_data = True
            rec.direct_done = True
            rec.size = size
            rec.count = 1
            rec.mtime = 1700000000.0
            rec.diff_status = "unavailable"
            rec.diff_complete = True
            cache._mark_cache_dirty_locked(remote_path, True)

    def _run_gated_flush(self, cache):
        """Start a flush thread whose temp-file write blocks until released.

        Returns (flush_thread, release). The caller must set `release`
        (in a finally block) so the flush thread can always finish.
        """
        original_write = foldercache_module.write_json_atomic
        temp_write_started = threading.Event()
        release = threading.Event()

        def gated_write(path, payload):
            if str(path).endswith(".tmp"):
                temp_write_started.set()
                if not release.wait(timeout=30):
                    raise TimeoutError("gated cache flush was never released")
            return original_write(path, payload)

        patcher = mock.patch.object(foldercache_module, "write_json_atomic", gated_write)
        patcher.start()
        self.addCleanup(patcher.stop)
        flush_thread = threading.Thread(target=cache._flush_dirty_cache_writes, daemon=True)
        flush_thread.start()
        self.assertTrue(
            temp_write_started.wait(timeout=10),
            "background flush never reached its temp-file write",
        )
        return flush_thread, release

    def test_invalidate_during_staged_flush_does_not_resurrect_record(self) -> None:
        app = self._build_app(SimulatedRclone(), local_root=None, workers=1)
        cache = app.folder_cache
        remote_path = "dropbox:folder"
        self._seed_dirty_record(cache, remote_path, size=111)

        flush_thread, release = self._run_gated_flush(cache)
        try:
            # Invalidation must not wait for the in-flight temp-file I/O:
            # the gate above would hold it for up to 30s if it did.
            started_at = time.perf_counter()
            cache.invalidate(remote_path)
            self.assertLess(time.perf_counter() - started_at, 5.0)
        finally:
            release.set()
        flush_thread.join(timeout=10)
        self.assertFalse(flush_thread.is_alive())

        self.assertFalse(
            cache._cache_path(remote_path).exists(),
            "stale staged flush resurrected an invalidated cache record",
        )
        self.assertIsNone(cache.get(remote_path))
        with cache._lock:
            self.assertNotIn(remote_path, cache._dirty_paths)

    def test_staged_flush_does_not_overwrite_fresh_record_after_invalidate(self) -> None:
        app = self._build_app(SimulatedRclone(), local_root=None, workers=1)
        cache = app.folder_cache
        remote_path = "dropbox:folder"
        self._seed_dirty_record(cache, remote_path, size=111)

        flush_thread, release = self._run_gated_flush(cache)
        try:
            cache.invalidate(remote_path)
            # A fresh valid record B is written synchronously while the
            # stale flush of record A is still staged. Seed B's in-memory
            # state directly, without _mark_cache_dirty_locked: the
            # synchronous _write_cache seam itself must supersede the
            # staged flush's epoch, not an incidental dirty mark.
            with cache._lock:
                rec = cache._get_or_create_record_locked(remote_path)
                rec.has_data = True
                rec.direct_done = True
                rec.size = 222
                rec.count = 1
                rec.mtime = 1700000000.0
                rec.diff_status = "unavailable"
                rec.diff_complete = True
            cache._write_cache(remote_path, True)
        finally:
            release.set()
        flush_thread.join(timeout=10)
        self.assertFalse(flush_thread.is_alive())

        record = cache.get(remote_path)
        self.assertIsNotNone(record)
        self.assertEqual(record["size"], 222)
        on_disk = json.loads(cache._cache_path(remote_path).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["size"], 222)

    def test_invalidate_tree_during_staged_flush_does_not_resurrect_descendant(self) -> None:
        app = self._build_app(SimulatedRclone(), local_root=None, workers=1)
        cache = app.folder_cache
        child_path = "dropbox:parent/child"
        self._seed_dirty_record(cache, child_path, size=111)

        flush_thread, release = self._run_gated_flush(cache)
        try:
            cache.invalidate_tree("dropbox:parent")
        finally:
            release.set()
        flush_thread.join(timeout=10)
        self.assertFalse(flush_thread.is_alive())

        self.assertFalse(
            cache._cache_path(child_path).exists(),
            "stale staged flush resurrected a tree-invalidated cache record",
        )
        self.assertIsNone(cache.get(child_path))

    def test_invalidate_tree_avoids_full_disk_scan_and_persists_cutoff_across_restart(self) -> None:
        from unittest.mock import patch

        rclone = SimulatedRclone()
        app = self._build_app(rclone, local_root=None, workers=1)
        fcache = app.folder_cache
        lcache = app.listing_cache
        assert fcache is not None and lcache is not None

        # Seed a descendant cache file plus an unrelated cache file in both FolderInfo and ListingCache.
        lcache.set("dropbox:Camera Uploads", [{"Name": "a.jpg"}])
        lcache.set("dropbox:Camera Uploads/sub", [{"Name": "b.jpg"}])
        lcache.set("dropbox:OtherFolder", [{"Name": "c.jpg"}])
        other_listing_file = lcache._cache_path("dropbox:OtherFolder")
        sub_listing_file = lcache._cache_path("dropbox:Camera Uploads/sub")

        for rel in ("Camera Uploads", "Camera Uploads/sub", "OtherFolder"):
            key, remote_path, _ = fcache._key_for_backend("dropbox", rel)
            fp = fcache._cache_path_for_key(key)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(json.dumps({
                "remote_path": remote_path,
                "backend_id": key[0],
                "backend_fingerprint": key[1],
                "rel_path": key[2],
                "schema_version": DIFF_CACHE_SCHEMA_VERSION,
                "local_root": None,
                "cached_at": time.time(),
                "complete": True,
                "diff_complete": True,
                "lightweight": True,
                "direct_folders": [],
            }), encoding="utf-8")
        other_folder_file = fcache._cache_path_for_key(fcache._key_for_backend("dropbox", "OtherFolder")[0])
        sub_folder_file = fcache._cache_path_for_key(fcache._key_for_backend("dropbox", "Camera Uploads/sub")[0])

        # Patch glob on Path so any full-directory *.json scan inside invalidate_tree fails immediately!
        orig_glob = Path.glob
        scanned_dirs: list[Path] = []

        def _guarded_glob(self_path: Path, pattern: str):
            if pattern == "*.json":
                scanned_dirs.append(self_path)
            return orig_glob(self_path, pattern)

        with patch.object(Path, "glob", _guarded_glob):
            lcache.invalidate_tree("dropbox:Camera Uploads")
            fcache.invalidate_tree_for_backend("dropbox", "Camera Uploads")
            time.sleep(0.1)

        self.assertEqual(
            scanned_dirs,
            [],
            f"invalidate_tree must not eagerly glob-scan *.json directories (scanned: {scanned_dirs})",
        )
        self.assertTrue(other_listing_file.exists())
        self.assertTrue(other_folder_file.exists())

        # Simulate a server restart with fresh cache managers pointing at the same isolated Cache/ dir.
        lcache_restarted = ListingCacheManager(ttl_seconds=1800)
        self.assertIsNone(lcache_restarted.get("dropbox:Camera Uploads/sub"))
        self.assertFalse(sub_listing_file.exists(), "stale listing descendant should be unlinked lazily on read")
        self.assertEqual(lcache_restarted.get("dropbox:OtherFolder"), [{"Name": "c.jpg"}])

        app_restarted = self._build_app(rclone, local_root=None, workers=1)
        fcache_restarted = app_restarted.folder_cache
        assert fcache_restarted is not None
        self.assertIsNone(fcache_restarted.get_for_backend("dropbox", "Camera Uploads/sub"))
        self.assertFalse(sub_folder_file.exists(), "stale folder-cache descendant should be unlinked lazily on read")
        self.assertIsNotNone(fcache_restarted.get_for_backend("dropbox", "OtherFolder"))
