"""Unit tests for BrowseListingResponseCache singleflight, ListingCache lock-free staging,
large-folder stale-while-revalidate, and versioned/ETag static asset delivery."""
from __future__ import annotations

from http import HTTPStatus
import json
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dropbox_browser import listingcache as listingcache_module
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.listing_response_cache import BrowseListingResponseCache
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.services import DropboxBrowser
from dropbox_browser.views import asset_version_token, versioned_asset_base_url

try:
    from tests.support import (
        IsolatedPathsTestCase,
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        wait_until,
    )
except ImportError:
    from support import (
        IsolatedPathsTestCase,
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        wait_until,
    )


def _make_items(count: int, *, prefix: str = "img") -> list[dict]:
    return [
        {
            "Name": f"{prefix}_{idx:04d}.jpg",
            "Path": f"{prefix}_{idx:04d}.jpg",
            "IsDir": False,
            "Size": 1000 + idx,
            "ModTime": "2026-11-01T12:00:00Z",
        }
        for idx in range(count)
    ]


class ListingResponseCacheAndSwrTests(IsolatedPathsTestCase):
    def _build_app(
        self,
        rclone: SimulatedRclone,
        *,
        listing_ttl: float = 1800.0,
        folder_ttl: float = 86400.0,
        swr_min_items: int = 500,
    ) -> DropboxBrowser:
        lc = ListingCacheManager(ttl_seconds=listing_ttl)
        fc = FolderCacheManager(
            rclone,
            workers=1,
            ttl_seconds=folder_ttl,
            listing_cache=lc,
            local_root=None,
            remote="dropbox:",
        )
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            None,
            folder_cache=fc,
            listing_cache=lc,
        )
        app.stale_while_revalidate_min_items = swr_min_items
        self.addCleanup(app.shutdown)
        return app

    def test_singleflight_coalesces_concurrent_producers_and_propagates_errors(self) -> None:
        cache = BrowseListingResponseCache()
        entered = threading.Event()
        release = threading.Event()
        calls = 0

        def producer() -> tuple[bytes, bytes | None, int]:
            nonlocal calls
            calls += 1
            entered.set()
            release.wait(timeout=5.0)
            return (b'{"ok":1}', None, 10)

        results: list[tuple[tuple[bytes, bytes | None, int], bool]] = []
        lock = threading.Lock()

        def worker() -> None:
            res = cache.run_singleflight(("Camera Uploads", "dropbox", True), producer)
            with lock:
                results.append(res)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        threads[0].start()
        self.assertTrue(entered.wait(timeout=2.0))
        for t in threads[1:]:
            t.start()
        time.sleep(0.05)
        release.set()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 4)
        self.assertEqual(sum(1 for _, coalesced in results if not coalesced), 1)
        self.assertEqual(sum(1 for _, coalesced in results if coalesced), 3)
        for payload, _ in results:
            self.assertEqual(payload, (b'{"ok":1}', None, 10))

        # Errors propagate and clean up in-flight state for future callers.
        def failing() -> tuple[bytes, bytes | None, int]:
            raise RuntimeError("boom")

        with self.assertRaisesRegex(RuntimeError, "boom"):
            cache.run_singleflight(("err",), failing)
        ok_val, coalesced = cache.run_singleflight(("err",), lambda: (b"{}", None, 0))
        self.assertFalse(coalesced)
        self.assertEqual(ok_val, (b"{}", None, 0))

    def test_http_browse_listing_coalesces_four_concurrent_requests(self) -> None:
        items = _make_items(60)
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=items)],
        })
        app = self._build_app(rclone)
        build_calls = 0
        build_entered = threading.Event()
        build_release = threading.Event()
        original_build = app.build_browse_snapshot

        def slow_build(*args, **kwargs):
            nonlocal build_calls
            build_calls += 1
            build_entered.set()
            build_release.wait(timeout=5.0)
            return original_build(*args, **kwargs)

        app.build_browse_snapshot = slow_build  # type: ignore[method-assign]

        with TestServer(app) as server:
            responses: list[dict] = []
            errors: list[BaseException] = []
            res_lock = threading.Lock()

            def fetch(idx: int) -> None:
                try:
                    req = Request(
                        f"{server.base_url}/browse/endpoints/listing?path=&sort=name&dir=asc&compact=1&client_id=c{idx}&nav_seq=1",
                        headers={"X-Browse-Compact": "1"},
                    )
                    with urlopen(req, timeout=10) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
                    with res_lock:
                        responses.append(body)
                except BaseException as exc:
                    with res_lock:
                        errors.append(exc)

            threads = [threading.Thread(target=fetch, args=(i,)) for i in range(4)]
            threads[0].start()
            self.assertTrue(build_entered.wait(timeout=3.0))
            for t in threads[1:]:
                t.start()
            time.sleep(0.08)
            build_release.set()
            for t in threads:
                t.join(timeout=10.0)

        self.assertEqual(errors, [])
        self.assertEqual(build_calls, 1)
        self.assertEqual(len(responses), 4)
        for body in responses:
            self.assertEqual(body["compact_schema"], 1)
            self.assertEqual(len(body["rows"]), 60)

    def test_listing_cache_set_stages_outside_global_lock_and_checks_generation(self) -> None:
        lc = ListingCacheManager(ttl_seconds=1800.0)
        lc.set("dropbox:", [{"Name": "root.txt", "IsDir": False, "Size": 1}], namespace="dropbox:ns")

        staging_started = threading.Event()
        release_staging = threading.Event()
        original_stage = listingcache_module.stage_json_temp_file

        def gated_stage(path, data):
            if data.get("remote_path") == "dropbox:Big":
                staging_started.set()
                release_staging.wait(timeout=5.0)
            return original_stage(path, data)

        gen = lc.generation("dropbox:Big", namespace="dropbox:ns")
        set_result: list[bool] = []

        def writer() -> None:
            with patch.object(listingcache_module, "stage_json_temp_file", side_effect=gated_stage):
                set_result.append(
                    lc.set(
                        "dropbox:Big",
                        _make_items(20),
                        expected_generation=gen,
                        namespace="dropbox:ns",
                    )
                )

        t = threading.Thread(target=writer)
        t.start()
        self.assertTrue(staging_started.wait(timeout=2.0))

        # Reading another folder while Big is staging must NOT block on self._lock.
        read_started = time.perf_counter()
        root_items = lc.get("dropbox:", namespace="dropbox:ns")
        read_elapsed = time.perf_counter() - read_started
        self.assertIsNotNone(root_items)
        self.assertLess(read_elapsed, 0.5)

        # Invalidating Big while staging is in progress must reject the stale write cleanly.
        lc.invalidate("dropbox:Big", namespace="dropbox:ns")
        release_staging.set()
        t.join(timeout=5.0)

        self.assertEqual(set_result, [False])
        self.assertIsNone(lc.get("dropbox:Big", namespace="dropbox:ns"))

    def test_stale_while_revalidate_serves_large_expired_folder_immediately_and_refreshes_async(self) -> None:
        old_items = _make_items(10, prefix="old")
        new_items = _make_items(12, prefix="fresh")
        refresh_started = threading.Event()
        allow_refresh_finish = threading.Event()

        class BlockingLsjsonRclone(SimulatedRclone):
            def lsjson(self, remote_path: str, *args, **kwargs):
                if remote_path == "dropbox:BigFolder":
                    refresh_started.set()
                    allow_refresh_finish.wait(timeout=5.0)
                return super().lsjson(remote_path, *args, **kwargs)

        rclone = BlockingLsjsonRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(
                    items=[{"Name": "BigFolder", "Path": "BigFolder", "IsDir": True, "Size": 0}]
                )
            ],
            "dropbox:BigFolder": [SimulatedLsjsonResponse(items=new_items)],
        })
        app = self._build_app(rclone, listing_ttl=10.0, folder_ttl=86400.0, swr_min_items=10)
        adapter = app.backend_registry.get("dropbox")
        assert app.listing_cache is not None and app.folder_cache is not None

        # Seed fresh root + expired (120s old) BigFolder in FolderCache.
        app.listing_cache.set(
            adapter.target(""),
            [{"Name": "BigFolder", "Path": "BigFolder", "IsDir": True, "Size": 0}],
            namespace=adapter.cache_namespace,
        )
        app.folder_cache.prime_direct_listing_for_backend("dropbox", "BigFolder", old_items)
        key, _, _ = app.folder_cache._key_for_backend("dropbox", "BigFolder")
        with app.folder_cache._lock:
            app.folder_cache._records[key].cached_at = time.time() - 120.0

        # Request returns immediately WITHOUT waiting on allow_refresh_finish!
        t0 = time.perf_counter()
        snap = app.build_browse_snapshot("BigFolder", "name", "asc", backend_id="dropbox", active_only=True)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 1.0)
        self.assertEqual(snap.listing_source, "stale_while_revalidate")
        self.assertFalse(snap.listing_stale)
        self.assertEqual(len(snap.entries), 10)
        self.assertTrue(refresh_started.wait(timeout=2.0))

        # Let background refresh complete, then verify ListingCache has the fresh 12 items.
        allow_refresh_finish.set()
        self.assertTrue(
            wait_until(
                lambda: len(
                    app.listing_cache.get(adapter.target("BigFolder"), namespace=adapter.cache_namespace) or []
                ) == 12,
                timeout=5.0,
            )
        )
        snap2 = app.build_browse_snapshot("BigFolder", "name", "asc", backend_id="dropbox", active_only=True)
        self.assertEqual(snap2.listing_source, "listing_cache")
        self.assertEqual(len(snap2.entries), 12)

    def test_stale_while_revalidate_respects_explicit_invalidation_and_force_refresh(self) -> None:
        old_items = _make_items(10, prefix="old")
        new_items = _make_items(11, prefix="live")
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(
                    items=[{"Name": "BigFolder", "Path": "BigFolder", "IsDir": True, "Size": 0}]
                )
            ],
            "dropbox:BigFolder": [
                SimulatedLsjsonResponse(items=new_items),
                SimulatedLsjsonResponse(items=new_items),
            ],
        })
        app = self._build_app(rclone, listing_ttl=10.0, folder_ttl=86400.0, swr_min_items=10)
        adapter = app.backend_registry.get("dropbox")
        assert app.listing_cache is not None and app.folder_cache is not None

        app.listing_cache.set(
            adapter.target(""),
            [{"Name": "BigFolder", "Path": "BigFolder", "IsDir": True, "Size": 0}],
            namespace=adapter.cache_namespace,
        )
        app.folder_cache.prime_direct_listing_for_backend("dropbox", "BigFolder", old_items)
        key, _, _ = app.folder_cache._key_for_backend("dropbox", "BigFolder")
        with app.folder_cache._lock:
            app.folder_cache._records[key].cached_at = time.time() - 120.0

        # Explicit invalidation must force live rclone lsjson (never SWR).
        app.listing_cache.invalidate(adapter.target("BigFolder"), namespace=adapter.cache_namespace)
        snap = app.build_browse_snapshot("BigFolder", "name", "asc", backend_id="dropbox", active_only=True)
        self.assertEqual(snap.listing_source, "rclone")
        self.assertEqual(len(snap.entries), 11)

        # Explicit force_refresh must also bypass SWR and hit rclone live.
        with app.folder_cache._lock:
            app.folder_cache._records[key].cached_at = time.time() - 120.0
        snap_force = app.build_browse_snapshot(
            "BigFolder", "name", "asc", force_refresh=True, backend_id="dropbox", active_only=True
        )
        self.assertEqual(snap_force.listing_source, "rclone")

    def test_versioned_assets_and_etag_304_handling(self) -> None:
        rclone = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[])]})
        app = self._build_app(rclone)
        token = asset_version_token()
        self.assertRegex(token, r"^[0-9a-f]{12}$")
        base = versioned_asset_base_url()
        self.assertEqual(base, f"/assets/v/{token}/")

        with TestServer(app) as server:
            with urlopen(f"{server.base_url}{base}app.css", timeout=5) as resp:
                self.assertEqual(resp.status, HTTPStatus.OK)
                etag = resp.headers.get("ETag")
                self.assertTrue(etag)
                self.assertEqual(resp.headers.get("Cache-Control"), "public, max-age=3600")
                css_body = resp.read()
                self.assertIn(b".browse-touch-scrollbar", css_body)

            # Matching If-None-Match returns 304 Not Modified.
            req_304 = Request(f"{server.base_url}{base}app.css", headers={"If-None-Match": etag})
            with self.assertRaises(HTTPError) as ctx_304:
                urlopen(req_304, timeout=5)
            self.assertEqual(ctx_304.exception.code, HTTPStatus.NOT_MODIFIED)
            self.assertEqual(ctx_304.exception.headers.get("ETag"), etag)

            # Versioned ES module path works (transitive relative imports stay under /assets/v/<token>/).
            with urlopen(f"{server.base_url}{base}js/browse/touch-scrollbar.js", timeout=5) as resp:
                self.assertEqual(resp.status, HTTPStatus.OK)
                self.assertIn(b"createTouchScrollbarController", resp.read())

            # Invalid version token is rejected with 404.
            with self.assertRaises(HTTPError) as ctx_bad:
                urlopen(f"{server.base_url}/assets/v/not-a-valid-token/app.css", timeout=5)
            self.assertEqual(ctx_bad.exception.code, HTTPStatus.NOT_FOUND)

    def test_unrelated_background_crawl_does_not_bust_leaf_response_cache_or_thrash_ancestor_flushes(self) -> None:
        from collections import Counter
        from dropbox_browser import workertrace

        local_root = self.create_local_root({})
        responses: dict[str, list[SimulatedLsjsonResponse]] = {
            "dropbox:": [
                SimulatedLsjsonResponse(
                    items=[
                        {"Name": "Camera Uploads", "Path": "Camera Uploads", "IsDir": True, "Size": 0},
                        {"Name": "backups", "Path": "backups", "IsDir": True, "Size": 0},
                    ]
                )
            ],
            "dropbox:Camera Uploads": [SimulatedLsjsonResponse(items=_make_items(80))],
            "dropbox:backups": [
                SimulatedLsjsonResponse(
                    items=[{"Name": f"b{i}", "Path": f"b{i}", "IsDir": True, "Size": 0} for i in range(4)]
                )
            ],
        }
        for i in range(4):
            responses[f"dropbox:backups/b{i}"] = [
                SimulatedLsjsonResponse(
                    items=[{"Name": f"sub{j}", "Path": f"sub{j}", "IsDir": True, "Size": 0} for j in range(4)]
                )
            ]
            for j in range(4):
                responses[f"dropbox:backups/b{i}/sub{j}"] = [
                    SimulatedLsjsonResponse(
                        items=[{"Name": f"f{k}.txt", "Path": f"f{k}.txt", "IsDir": False, "Size": 50 + k} for k in range(2)],
                        delay=0.015,
                    )
                ]

        rclone = SimulatedRclone(responses)
        lc = ListingCacheManager(ttl_seconds=1800.0)
        fc = FolderCacheManager(
            rclone,
            workers=4,
            ttl_seconds=86400.0,
            listing_cache=lc,
            local_root=local_root,
            remote="dropbox:",
        )
        app = DropboxBrowser(rclone, "dropbox:", local_root, folder_cache=fc, listing_cache=lc)
        self.addCleanup(app.shutdown)

        events: list[str] = []
        orig_trace = workertrace.append

        def rec_trace(event: str, **fields):
            events.append(event)
            return orig_trace(event, **fields)

        disk_writes_by_path: dict[str, int] = {}
        orig_write = fc._write_cache_record

        def counting_write(remote_path: str, data: dict, target_path):
            disk_writes_by_path[remote_path] = disk_writes_by_path.get(remote_path, 0) + 1
            time.sleep(0.01)
            return orig_write(remote_path, data, target_path)

        cu_builds = 0
        orig_build = app.build_browse_snapshot

        def counting_build(rel_path: str, *args, **kwargs):
            nonlocal cu_builds
            if rel_path == "Camera Uploads":
                cu_builds += 1
            return orig_build(rel_path, *args, **kwargs)

        app.build_browse_snapshot = counting_build  # type: ignore[method-assign]
        fc._write_cache_record = counting_write  # type: ignore[method-assign]

        with patch.object(workertrace, "append", side_effect=rec_trace):
            with TestServer(app) as server:
                def fetch_cu(nav: int) -> dict:
                    req = Request(
                        f"{server.base_url}/browse/endpoints/listing?path=Camera+Uploads&sort=date&dir=desc&path_schema=2&client_id=t1&nav_seq={nav}",
                        headers={"X-Browse-Compact": "1"},
                    )
                    with urlopen(req, timeout=10) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                # Warm Camera Uploads and let its own FolderCache record finish.
                body1 = fetch_cu(1)
                self.assertEqual(len(body1["rows"]), 80)
                self.assertTrue(
                    wait_until(
                        lambda: (fc.get_for_backend("dropbox", "Camera Uploads") or {}).get("complete") is True,
                        timeout=5.0,
                    )
                )
                fetch_cu(2)
                builds_after_warm = cu_builds

                # Visit root / to trigger a multi-worker recursive crawl of unrelated backups/.
                with urlopen(
                    f"{server.base_url}/browse/endpoints/listing?path=&sort=name&dir=asc&path_schema=2&client_id=t2&nav_seq=1",
                    timeout=10,
                ) as resp:
                    resp.read()
                self.assertTrue(
                    wait_until(
                        lambda: (fc.get_for_backend("dropbox", "") or {}).get("complete") is True,
                        timeout=10.0,
                    )
                )
                root_disk_path = fc._cache_path_for_key(fc._key_for_backend("dropbox", "")[0])
                backups_disk_path = fc._cache_path_for_key(fc._key_for_backend("dropbox", "backups")[0])
                self.assertTrue(
                    wait_until(
                        lambda: root_disk_path.exists()
                        and backups_disk_path.exists()
                        and json.loads(root_disk_path.read_text(encoding="utf-8")).get("complete") is True
                        and json.loads(backups_disk_path.read_text(encoding="utf-8")).get("complete") is True,
                        timeout=5.0,
                    )
                )

                # Revisiting Camera Uploads MUST hit BrowseListingResponseCache (0 extra rebuilds!).
                fetch_cu(3)
                self.assertEqual(cu_builds, builds_after_warm)

                # Local modification inside Camera Uploads MUST still bust its cache cleanly.
                (local_root / "Camera Uploads").mkdir(parents=True, exist_ok=True)
                (local_root / "Camera Uploads" / "local_new.jpg").write_bytes(b"123")
                body4 = fetch_cu(4)
                self.assertEqual(cu_builds, builds_after_warm + 1)
                self.assertEqual(len(body4["rows"]), 81)

        ev_counts = Counter(events)
        # Ancestor propagation must not thrash stale temp writes or duplicate diff logs.
        self.assertLessEqual(ev_counts["cache_write_skipped_stale"], 2)
        self.assertLessEqual(disk_writes_by_path.get("dropbox:", 0), 3)
        self.assertLessEqual(disk_writes_by_path.get("dropbox:backups", 0), 3)
        self.assertLessEqual(ev_counts["subtree_diff_marked"], 23)

    def test_compact_v2_etag_304_and_http11_keep_alive(self) -> None:
        import gzip
        import http.client
        from urllib.parse import urlparse

        local_root = self.create_local_root({})
        items = _make_items(80)
        rclone = SimulatedRclone({
            "dropbox:": [SimulatedLsjsonResponse(items=[{"Name": "Camera", "Path": "Camera", "IsDir": True, "Size": 0}])],
            "dropbox:Camera": [SimulatedLsjsonResponse(items=items)],
        })
        lc = ListingCacheManager(ttl_seconds=1800.0)
        fc = FolderCacheManager(
            rclone,
            workers=1,
            ttl_seconds=86400.0,
            listing_cache=lc,
            local_root=local_root,
            remote="dropbox:",
        )
        app = DropboxBrowser(rclone, "dropbox:", local_root, folder_cache=fc, listing_cache=lc)
        self.addCleanup(app.shutdown)

        with TestServer(app) as server:
            parsed = urlparse(server.base_url)
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
            self.addCleanup(conn.close)

            # 1. Request compact v1 and compact v2 over the SAME HTTP/1.1 keep-alive connection.
            url = "/browse/endpoints/listing?path=Camera&sort=date&dir=desc&path_schema=2"
            conn.request("GET", url, headers={"Accept-Encoding": "gzip", "X-Browse-Compact": "1"})
            r1 = conn.getresponse()
            raw_v1_gz = r1.read()
            self.assertEqual(r1.version, 11)
            self.assertEqual(r1.status, HTTPStatus.OK)
            sock_after_1 = conn.sock

            conn.request("GET", url, headers={"Accept-Encoding": "gzip", "X-Browse-Compact": "2"})
            r2 = conn.getresponse()
            raw_v2_gz = r2.read()
            self.assertEqual(r2.status, HTTPStatus.OK)
            # Same TCP socket reused via HTTP/1.1 keep-alive!
            self.assertIs(conn.sock, sock_after_1)
            etag_v2 = r2.getheader("ETag")
            self.assertTrue(etag_v2)

            v2_payload = json.loads(gzip.decompress(raw_v2_gz).decode("utf-8"))
            self.assertEqual(v2_payload["compact_schema"], 2)
            self.assertEqual(v2_payload["row_count"], 80)
            self.assertEqual(len(v2_payload["compact_columns"]), 20)
            self.assertLess(len(raw_v2_gz), len(raw_v1_gz))

            # 2. Revisit with If-None-Match returns 304 Not Modified with 0 bytes over the same socket!
            conn.request(
                "GET",
                url,
                headers={"Accept-Encoding": "gzip", "X-Browse-Compact": "2", "If-None-Match": etag_v2},
            )
            r3 = conn.getresponse()
            body_304 = r3.read()
            self.assertEqual(r3.status, HTTPStatus.NOT_MODIFIED)
            self.assertEqual(body_304, b"")
            self.assertEqual(r3.getheader("ETag"), etag_v2)
            self.assertIs(conn.sock, sock_after_1)

            # 3. Local edit busts ETag -> server returns 200 with a fresh ETag and 81 rows.
            (local_root / "Camera").mkdir(parents=True, exist_ok=True)
            (local_root / "Camera" / "added.jpg").write_bytes(b"hello")
            conn.request(
                "GET",
                url,
                headers={"Accept-Encoding": "gzip", "X-Browse-Compact": "2", "If-None-Match": etag_v2},
            )
            r4 = conn.getresponse()
            raw_v4_gz = r4.read()
            self.assertEqual(r4.status, HTTPStatus.OK)
            etag_v4 = r4.getheader("ETag")
            self.assertTrue(etag_v4)
            self.assertNotEqual(etag_v4, etag_v2)
            v4_payload = json.loads(gzip.decompress(raw_v4_gz).decode("utf-8"))
            self.assertEqual(v4_payload["row_count"], 81)

            # 4. Client sending Connection: close MUST receive Connection: close
            # in the HTTP/1.1 response (RFC 9112 §9.6; required for ffmpeg HTTP seeks).
            conn.request(
                "GET",
                url,
                headers={"Accept-Encoding": "gzip", "X-Browse-Compact": "2", "Connection": "close"},
            )
            r5 = conn.getresponse()
            r5.read()
            self.assertEqual(r5.status, HTTPStatus.OK)
            self.assertEqual((r5.getheader("Connection") or "").lower(), "close")
            self.assertTrue(r5.will_close)

    def test_swr_camera_uploads_thumbnails_do_not_block_on_slow_lsjson_or_stall_other_folders(self) -> None:
        from dropbox_browser.config import ThumbnailConfig
        from dropbox_browser.thumbnails import ThumbnailDescriptor, ThumbnailResult

        old_items = _make_items(50, prefix="cu_old")
        new_items = _make_items(52, prefix="cu_fresh")
        music_items = _make_items(10, prefix="track")
        refresh_started = threading.Event()
        allow_refresh_finish = threading.Event()

        class BlockingLsjsonRclone(SimulatedRclone):
            def lsjson(self, remote_path: str, *args, **kwargs):
                if remote_path == "dropbox:Camera Uploads":
                    refresh_started.set()
                    allow_refresh_finish.wait(timeout=10.0)
                return super().lsjson(remote_path, *args, **kwargs)

            def run(self, *args, **kwargs):
                if args and args[0] == "lsjson" and args[-1] == "dropbox:Camera Uploads":
                    allow_refresh_finish.wait(timeout=10.0)
                return super().run(*args, **kwargs)

        rclone = BlockingLsjsonRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(
                    items=[
                        {"Name": "Camera Uploads", "Path": "Camera Uploads", "IsDir": True, "Size": 0},
                        {"Name": "music", "Path": "music", "IsDir": True, "Size": 0},
                    ]
                )
            ],
            "dropbox:Camera Uploads": [SimulatedLsjsonResponse(items=new_items)],
            "dropbox:music": [SimulatedLsjsonResponse(items=music_items)],
        })
        app = self._build_app(rclone, listing_ttl=10.0, folder_ttl=86400.0, swr_min_items=10)
        adapter = app.backend_registry.get("dropbox")
        assert app.listing_cache is not None

        # Pre-create a fake PNG file returned by a stub thumbnail service so the test
        # isolates thumbnail path resolution + ListingCache behavior without ImageMagick.
        fake_png = self.root / "fake_thumb.png"
        fake_png.write_bytes(b"\x89PNG\r\n\x1a\nstub")

        class StubThumbnailService:
            def descriptor_for_resolved_source(self, resolved, *, preserve_legacy_key: bool = False):
                return ThumbnailDescriptor(
                    source="remote",
                    rel_path=resolved.canonical_path,
                    local_path=None,
                    size_bytes=resolved.size,
                    modified_time=resolved.modified_time,
                    thumbnail_size=64,
                    output_format="png",
                    thumbnailer_version="stub-v1",
                    cache_key="stub-key",
                    cache_path=fake_png,
                    rclone_target=str(resolved.physical_path),
                    backend_id=resolved.resolved_backend_id,
                )

            def ensure_thumbnail(self, descriptor, *, rclone_client=None, extra_args=()):
                return ThumbnailResult(
                    status="ready",
                    descriptor=descriptor,
                    path=fake_png,
                    cache_hit=True,
                )

        app.thumbnail_config = ThumbnailConfig(
            enabled=True,
            configured_enabled=True,
            cache_dir=self.root / "ThumbnailCache",
            magick_exe=None,
            size=64,
            max_input_bytes=10 * 1024 * 1024,
            timeout_seconds=10.0,
        )
        app._thumbnail_service = StubThumbnailService()  # type: ignore[assignment]

        # Seed fresh root + music, plus a TTL-expired (120s old, NOT invalidated) Camera Uploads.
        app.listing_cache.set(
            adapter.target(""),
            [
                {"Name": "Camera Uploads", "Path": "Camera Uploads", "IsDir": True, "Size": 0},
                {"Name": "music", "Path": "music", "IsDir": True, "Size": 0},
            ],
            namespace=adapter.cache_namespace,
        )
        app.listing_cache.set(adapter.target("music"), music_items, namespace=adapter.cache_namespace)
        app.listing_cache.set(adapter.target("Camera Uploads"), old_items, namespace=adapter.cache_namespace)
        # Age the on-disk and in-memory Camera Uploads ListingCache entry past TTL without invalidating.
        cu_path = app.listing_cache._cache_path(adapter.target("Camera Uploads"), namespace=adapter.cache_namespace)
        disk_payload = json.loads(cu_path.read_text(encoding="utf-8"))
        disk_payload["cached_at"] = time.time() - 120.0
        cu_path.write_text(json.dumps(disk_payload), encoding="utf-8")
        app.listing_cache._evict_mem_cache(adapter.target("Camera Uploads"), namespace=adapter.cache_namespace)

        stage_calls = 0
        orig_stage = listingcache_module.stage_json_temp_file

        def counting_stage(path, data):
            nonlocal stage_calls
            if data.get("remote_path") == "dropbox:Camera Uploads":
                stage_calls += 1
            return orig_stage(path, data)

        try:
            with patch.object(listingcache_module, "stage_json_temp_file", side_effect=counting_stage):
                with TestServer(app) as server:
                    # 1. Load Camera Uploads -> must return immediately via SWR and start background lsjson.
                    with urlopen(
                        f"{server.base_url}/browse/endpoints/listing?backend=dropbox&path=Camera+Uploads&sort=date&dir=desc&path_schema=2",
                        timeout=5,
                    ) as resp:
                        cu_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(cu_body["rows"]), 50)
                    self.assertTrue(refresh_started.wait(timeout=2.0))

                    # 2. While background SWR lsjson is STILL blocked, fire 10 concurrent /thumbnail
                    # requests for Camera Uploads AND navigate to music. None of them may block on lsjson!
                    thumb_statuses: list[int] = []
                    thumb_errors: list[BaseException] = []
                    res_lock = threading.Lock()

                    def fetch_thumb(idx: int) -> None:
                        try:
                            url = (
                                f"{server.base_url}/thumbnail?backend=dropbox"
                                f"&path=Camera+Uploads%2Fcu_old_{idx:04d}.jpg&path_schema=2"
                            )
                            with urlopen(url, timeout=2.5) as resp:
                                body = resp.read()
                                with res_lock:
                                    thumb_statuses.append(resp.status)
                                    self.assertTrue(body.startswith(b"\x89PNG"))
                        except BaseException as exc:
                            with res_lock:
                                thumb_errors.append(exc)

                    t0 = time.perf_counter()
                    threads = [threading.Thread(target=fetch_thumb, args=(i,)) for i in range(10)]
                    for t in threads:
                        t.start()
                    with urlopen(
                        f"{server.base_url}/browse/endpoints/listing?path=music&sort=name&dir=asc&path_schema=2",
                        timeout=2.5,
                    ) as resp:
                        music_body = json.loads(resp.read().decode("utf-8"))
                    for t in threads:
                        t.join(timeout=3.0)
                    elapsed = time.perf_counter() - t0

                    self.assertEqual(len(music_body["rows"]), 10)
                    self.assertEqual(thumb_errors, [], f"Thumbnails blocked or failed during SWR: {thumb_errors}")
                    self.assertEqual(len(thumb_statuses), 10)
                    self.assertTrue(all(code == HTTPStatus.OK for code in thumb_statuses))
                    self.assertLess(elapsed, 2.0)

                    # 3. Release background SWR refresh and verify ListingCache updates cleanly with 1 stage write.
                    allow_refresh_finish.set()
                    self.assertTrue(
                        wait_until(
                            lambda: len(
                                app.listing_cache.get(
                                    adapter.target("Camera Uploads"),
                                    namespace=adapter.cache_namespace,
                                ) or []
                            ) == 52,
                            timeout=5.0,
                        )
                    )
                    self.assertEqual(stage_calls, 1)
        finally:
            allow_refresh_finish.set()

    def test_cold_singleflight_herd_parses_json_once_and_stages_cache_once_per_namespace(self) -> None:
        import subprocess
        from dropbox_browser import rclone as rclone_module
        from dropbox_browser.rclone import RcloneClient

        items = _make_items(60, prefix="herd")
        raw_stdout = json.dumps(items).encode("utf-8")
        rclone_started = threading.Event()
        release_rclone = threading.Event()
        rclone_exec_count = 0
        rclone_exec_lock = threading.Lock()

        client = RcloneClient("fake-rclone", "fake.conf", log_commands=False)

        def fake_run_cancelable(cmd, input_file, cancel_token, timeout=None):
            nonlocal rclone_exec_count
            with rclone_exec_lock:
                rclone_exec_count += 1
            rclone_started.set()
            release_rclone.wait(timeout=10.0)
            return subprocess.CompletedProcess(cmd, 0, stdout=raw_stdout, stderr=b"")

        lc = ListingCacheManager(ttl_seconds=1800.0)
        app = DropboxBrowser(client, "dropbox:", None, folder_cache=None, listing_cache=lc)
        self.addCleanup(app.shutdown)

        parse_count = 0
        parse_lock = threading.Lock()
        orig_json_loads = rclone_module.json.loads

        def counting_loads(s, *args, **kwargs):
            nonlocal parse_count
            with parse_lock:
                parse_count += 1
            return orig_json_loads(s, *args, **kwargs)

        stage_count = 0
        active_stages = 0
        max_concurrent_stages = 0
        stage_lock = threading.Lock()
        orig_stage = listingcache_module.stage_json_temp_file

        def counting_stage(path, data):
            nonlocal stage_count, active_stages, max_concurrent_stages
            if data.get("remote_path") == "dropbox:Camera Uploads":
                with stage_lock:
                    stage_count += 1
                    active_stages += 1
                    max_concurrent_stages = max(max_concurrent_stages, active_stages)
                try:
                    time.sleep(0.03)
                    return orig_stage(path, data)
                finally:
                    with stage_lock:
                        active_stages -= 1
            return orig_stage(path, data)

        results: list[list[dict]] = []
        errors: list[BaseException] = []
        res_lock = threading.Lock()

        def worker() -> None:
            try:
                res = app.fresh_directory_listing("Camera Uploads")
                with res_lock:
                    results.append(res)
            except BaseException as exc:
                with res_lock:
                    errors.append(exc)

        try:
            with (
                patch.object(client, "_run_cancelable", side_effect=fake_run_cancelable),
                patch.object(rclone_module.json, "loads", side_effect=counting_loads),
                patch.object(listingcache_module, "stage_json_temp_file", side_effect=counting_stage),
            ):
                threads = [threading.Thread(target=worker) for _ in range(10)]
                threads[0].start()
                self.assertTrue(rclone_started.wait(timeout=3.0))
                for t in threads[1:]:
                    t.start()
                time.sleep(0.08)
                release_rclone.set()
                for t in threads:
                    t.join(timeout=10.0)
        finally:
            release_rclone.set()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 10)
        self.assertTrue(all(len(r) == 60 for r in results))
        self.assertEqual(rclone_exec_count, 1)
        # Singleflight must parse the 5MB JSON payload ONCE, not once per waiting thread.
        self.assertEqual(parse_count, 1)
        # Singleflight must publish to ListingCache at most once per namespace (default_ns + legacy = 2),
        # never 10x or 20x concurrently!
        self.assertLessEqual(stage_count, 2)
        self.assertEqual(max_concurrent_stages, 1)

    def test_stale_siblings_lookup_respects_invalidation_does_not_poison_fresh_get_and_falls_back_on_miss(self) -> None:
        from dropbox_browser.read_resolver import ReadRequestContext

        old_items = _make_items(5, prefix="old")
        new_items = old_items + [
            {
                "Name": "brand_new.jpg",
                "Path": "brand_new.jpg",
                "IsDir": False,
                "Size": 4321,
                "ModTime": "2026-12-18T12:00:00Z",
            }
        ]
        rclone = SimulatedRclone({
            "dropbox:": [
                SimulatedLsjsonResponse(
                    items=[{"Name": "Camera Uploads", "Path": "Camera Uploads", "IsDir": True, "Size": 0}]
                )
            ],
            "dropbox:Camera Uploads": [SimulatedLsjsonResponse(items=new_items)],
        })
        app = self._build_app(rclone, listing_ttl=10.0)
        adapter = app.backend_registry.get("dropbox")
        assert app.listing_cache is not None

        app.listing_cache.set(
            adapter.target(""),
            [{"Name": "Camera Uploads", "Path": "Camera Uploads", "IsDir": True, "Size": 0}],
            namespace=adapter.cache_namespace,
        )
        app.listing_cache.set(
            adapter.target("Camera Uploads"),
            old_items,
            namespace=adapter.cache_namespace,
        )
        # Age Camera Uploads past TTL without invalidating.
        cu_path = app.listing_cache._cache_path(adapter.target("Camera Uploads"), namespace=adapter.cache_namespace)
        payload = json.loads(cu_path.read_text(encoding="utf-8"))
        payload["cached_at"] = time.time() - 120.0
        cu_path.write_text(json.dumps(payload), encoding="utf-8")
        app.listing_cache._evict_mem_cache(adapter.target("Camera Uploads"), namespace=adapter.cache_namespace)

        # 1. allow_stale=True hits the expired entry, while fresh get() and allow_stale=False still miss!
        stale_sibs = app.listing_cache.get_siblings_map(
            adapter.target("Camera Uploads"),
            namespace=adapter.cache_namespace,
            allow_stale=True,
        )
        self.assertIsNotNone(stale_sibs)
        self.assertIn("old_0000.jpg", stale_sibs)
        self.assertIsNone(app.listing_cache.get(adapter.target("Camera Uploads"), namespace=adapter.cache_namespace))
        self.assertIsNone(
            app.listing_cache.get_siblings_map(
                adapter.target("Camera Uploads"),
                namespace=adapter.cache_namespace,
                allow_stale=False,
            )
        )
        self.assertIsNone(
            app.listing_cache.get_cache_signature(adapter.target("Camera Uploads"), namespace=adapter.cache_namespace)
        )

        # 2. A newly added file missing from the stale snapshot falls back to live lsjson instead of 404.
        resolved_new = app.resolve_read_source(
            ReadRequestContext(
                rel_path="Camera Uploads/brand_new.jpg",
                requested_backend_id="dropbox",
                allow_stale_listing=True,
            )
        )
        self.assertEqual(resolved_new.canonical_path, "Camera Uploads/brand_new.jpg")
        self.assertEqual(resolved_new.size, 4321)

        # 3. Explicit invalidation MUST cause allow_stale=True to return None.
        app.listing_cache.invalidate(adapter.target("Camera Uploads"), namespace=adapter.cache_namespace)
        self.assertIsNone(
            app.listing_cache.get_siblings_map(
                adapter.target("Camera Uploads"),
                namespace=adapter.cache_namespace,
                allow_stale=True,
            )
        )

    def test_rclone_lsjson_singleflight_parses_once_isolates_copies_and_propagates_errors(self) -> None:
        import subprocess
        from dropbox_browser import rclone as rclone_module
        from dropbox_browser.errors import BrowserError
        from dropbox_browser.rclone import RcloneClient

        client = RcloneClient("fake-rclone", "fake.conf", log_commands=False)
        raw_stdout = json.dumps(_make_items(20, prefix="sf")).encode("utf-8")
        started = threading.Event()
        release = threading.Event()
        parse_count = 0
        parse_lock = threading.Lock()
        orig_loads = rclone_module.json.loads

        def counting_loads(s, *args, **kwargs):
            nonlocal parse_count
            with parse_lock:
                parse_count += 1
            return orig_loads(s, *args, **kwargs)

        def fake_ok(cmd, input_file, cancel_token, timeout=None):
            started.set()
            release.wait(timeout=5.0)
            return subprocess.CompletedProcess(cmd, 0, stdout=raw_stdout, stderr=b"")

        results: list[list[dict]] = []
        res_lock = threading.Lock()

        def worker() -> None:
            out = client.lsjson("dropbox:Big", flight_key=("fp", 1))
            with res_lock:
                results.append(out)

        try:
            with (
                patch.object(client, "_run_cancelable", side_effect=fake_ok),
                patch.object(rclone_module.json, "loads", side_effect=counting_loads),
            ):
                threads = [threading.Thread(target=worker) for _ in range(6)]
                threads[0].start()
                self.assertTrue(started.wait(timeout=2.0))
                for t in threads[1:]:
                    t.start()
                time.sleep(0.05)
                release.set()
                for t in threads:
                    t.join(timeout=5.0)
        finally:
            release.set()

        self.assertEqual(parse_count, 1)
        self.assertEqual(len(results), 6)
        # Mutating one caller's returned dict must not leak to another caller.
        results[0][0]["Name"] = "mutated.jpg"
        self.assertNotEqual(results[1][0]["Name"], "mutated.jpg")

        # Errors propagate and clean up singleflight state so subsequent calls succeed.
        def fake_err(cmd, input_file, cancel_token, timeout=None):
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"transient failure")

        with patch.object(client, "_run_cancelable", side_effect=fake_err):
            with self.assertRaises(BrowserError):
                client.lsjson("dropbox:Big", flight_key=("fp", 2))

        with patch.object(client, "_run_cancelable", side_effect=fake_ok):
            release.set()
            recovered = client.lsjson("dropbox:Big", flight_key=("fp", 2))
        self.assertEqual(len(recovered), 20)

    def test_listing_cache_set_serializes_same_key_staging_without_blocking_other_folders(self) -> None:
        lc = ListingCacheManager(ttl_seconds=1800.0)
        lc.set("dropbox:Other", [{"Name": "ok.txt", "IsDir": False, "Size": 1}], namespace="dropbox:ns")

        active = 0
        max_active = 0
        guard = threading.Lock()
        first_entered = threading.Event()
        release_first = threading.Event()
        orig_stage = listingcache_module.stage_json_temp_file

        def tracked_stage(path, data):
            nonlocal active, max_active
            if data.get("remote_path") == "dropbox:Same":
                with guard:
                    active += 1
                    max_active = max(max_active, active)
                    is_first = not first_entered.is_set()
                    first_entered.set()
                try:
                    if is_first:
                        release_first.wait(timeout=5.0)
                    else:
                        time.sleep(0.02)
                    return orig_stage(path, data)
                finally:
                    with guard:
                        active -= 1
            return orig_stage(path, data)

        try:
            with patch.object(listingcache_module, "stage_json_temp_file", side_effect=tracked_stage):
                t1 = threading.Thread(
                    target=lc.set,
                    args=("dropbox:Same", _make_items(10, prefix="a")),
                    kwargs={"namespace": "dropbox:ns"},
                )
                t2 = threading.Thread(
                    target=lc.set,
                    args=("dropbox:Same", _make_items(12, prefix="b")),
                    kwargs={"namespace": "dropbox:ns"},
                )
                t1.start()
                self.assertTrue(first_entered.wait(timeout=2.0))
                t2.start()
                time.sleep(0.05)

                # While Same is staging, reading Other must not block.
                t0 = time.perf_counter()
                self.assertIsNotNone(lc.get("dropbox:Other", namespace="dropbox:ns"))
                self.assertLess(time.perf_counter() - t0, 0.5)

                release_first.set()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
        finally:
            release_first.set()

        self.assertEqual(max_active, 1)

    def test_client_disconnect_mid_response_does_not_log_spurious_500(self) -> None:
        from dropbox_browser.handlers import RequestHandler

        for disconnect_exc in (BrokenPipeError("client gone"), ConnectionResetError("reset by peer")):
            handler = object.__new__(RequestHandler)
            handler.path = "/thumbnail?path=photo.jpg"
            handler.headers = {}
            handler.close_connection = False
            render_error_calls: list[tuple[object, str]] = []

            handler._enforce_localhost_only_access = lambda: None  # type: ignore[method-assign]
            handler._resolve_browse_backend_access = lambda params, operation="": ("dropbox", None)  # type: ignore[method-assign]

            def failing_thumbnail(_query: str, _exc: BaseException = disconnect_exc) -> None:
                raise _exc

            handler.serve_thumbnail = failing_thumbnail  # type: ignore[method-assign]
            handler.render_error = (  # type: ignore[method-assign]
                lambda status, message, head_only=False: render_error_calls.append((status, message))
            )

            handler.do_GET()

            self.assertEqual(
                render_error_calls,
                [],
                f"Expected no render_error(500) on {type(disconnect_exc).__name__}, got {render_error_calls}",
            )
            self.assertTrue(handler.close_connection)

    def test_rclone_lsjson_passes_io_and_connect_timeouts(self) -> None:
        import subprocess
        from dropbox_browser.rclone import RcloneClient

        client = RcloneClient("fake-rclone", "fake.conf", log_commands=False)
        captured_cmds: list[list[str]] = []

        def fake_run_cancelable(cmd, input_file, cancel_token, timeout=None):
            captured_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=b"[]", stderr=b"")

        with patch.object(client, "_run_cancelable", side_effect=fake_run_cancelable):
            client.lsjson("dropbox:Camera Uploads", bypass_singleflight=True)
            client.lsjson(
                "dropbox:Camera Uploads",
                extra_args=("--timeout", "60s", "--contimeout", "20s"),
                bypass_singleflight=True,
            )

        self.assertEqual(len(captured_cmds), 2)
        self.assertIn("--timeout", captured_cmds[0])
        self.assertIn("--contimeout", captured_cmds[0])
        self.assertEqual(captured_cmds[0].count("--timeout"), 1)
        self.assertEqual(captured_cmds[0].count("--contimeout"), 1)
        # Explicit caller flags must not be duplicated.
        self.assertEqual(captured_cmds[1].count("--timeout"), 1)
        self.assertEqual(captured_cmds[1].count("--contimeout"), 1)
        self.assertEqual(captured_cmds[1][captured_cmds[1].index("--timeout") + 1], "60s")

    def test_adaptive_and_escalating_lsjson_timeouts(self) -> None:
        from dropbox_browser.browse_service import adaptive_lsjson_timeout_seconds, live_lsjson_with_retry
        from dropbox_browser.rclone import RcloneTimeoutError

        self.assertEqual(adaptive_lsjson_timeout_seconds(None), 45.0)
        self.assertEqual(adaptive_lsjson_timeout_seconds(100), 45.0)
        self.assertEqual(adaptive_lsjson_timeout_seconds(100, background=True), 60.0)
        self.assertAlmostEqual(adaptive_lsjson_timeout_seconds(27500), 112.5, places=1)
        self.assertEqual(adaptive_lsjson_timeout_seconds(200000), 300.0)

        lc = ListingCacheManager(ttl_seconds=10.0)
        lc.set("dropbox:Camera Uploads", _make_items(25), namespace="dropbox:ns")
        self.assertEqual(lc.known_item_count("dropbox:Camera Uploads", namespace="dropbox:ns"), 25)
        self.assertIsNone(lc.known_item_count("dropbox:Unknown", namespace="dropbox:ns"))

        seen_timeouts: list[float | None] = []

        class RecordingRclone:
            def lsjson(
                self,
                remote: str,
                *,
                flight_key=None,
                bypass_singleflight=False,
                extra_args=(),
                timeout_seconds=None,
            ):
                seen_timeouts.append(timeout_seconds)
                if len(seen_timeouts) == 1:
                    raise RcloneTimeoutError("attempt 1 timed out", attempts=1)
                return [{"Name": "ok.jpg", "Path": "ok.jpg", "IsDir": False, "Size": 10}]

        items = live_lsjson_with_retry(
            RecordingRclone(),
            "dropbox:Camera Uploads",
            "Camera Uploads",
            retry_delay_seconds=0.0,
            known_item_count=20000,
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(seen_timeouts, [90.0, 180.0])


if __name__ == "__main__":
    unittest.main()
