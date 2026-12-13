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


if __name__ == "__main__":
    unittest.main()
