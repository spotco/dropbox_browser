"""Focused regression tests for architectural hardening:
- Per-backend foreground pause isolation (default-backend requests never pause other backends)
- Smart post-sync in-place cache patching (0 lsjson calls on warm parent, ancestors preserved)
- FolderCache partial TTL & ListingCacheTTLSeconds boundary enforcement on direct_items fallback
- RcloneClient.finish_cat never deadlocking on a hung cat process & bounded thumbnail downloads
- Video header cache explicit backend_id flags with cid: scope + singleflight coalescing
"""
from __future__ import annotations

import io
import subprocess
import threading
import time
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

from dropbox_browser.backends import build_backend_registry_from_config
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.foldercache_records import build_cache_record, validate_cache_record
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.rclone import RcloneClient
from dropbox_browser.services import DropboxBrowser
from dropbox_browser.syncjobs import SyncJobManager
from dropbox_browser.thumbnails import ThumbnailDescriptor, ThumbnailService
from dropbox_browser.config import ThumbnailConfig
from dropbox_browser import video as video_module

try:
    from tests.support import (
        IsolatedPathsTestCase,
        REALISTIC_FOLDER_CACHE_TTL_SECONDS,
        REALISTIC_LISTING_CACHE_TTL_SECONDS,
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        expire_listing_cache_keep_folder_cache,
        wait_until,
    )
except ImportError:
    from support import (
        IsolatedPathsTestCase,
        REALISTIC_FOLDER_CACHE_TTL_SECONDS,
        REALISTIC_LISTING_CACHE_TTL_SECONDS,
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        expire_listing_cache_keep_folder_cache,
        wait_until,
    )


class ArchitectureHardeningTests(IsolatedPathsTestCase):
    def _build_dual_cloud_app(
        self,
        *,
        local_files: dict[str, bytes] | None = None,
        rclone_responses: dict[str, list[SimulatedLsjsonResponse]] | None = None,
        cat_data: dict[str, bytes] | None = None,
        workers: int = 1,
        listing_ttl: float = REALISTIC_LISTING_CACHE_TTL_SECONDS,
        folder_ttl: float = REALISTIC_FOLDER_CACHE_TTL_SECONDS,
    ) -> tuple[DropboxBrowser, SimulatedRclone, Path]:
        local_root = self.create_local_root(local_files or {})
        rclone = SimulatedRclone(rclone_responses or {}, cat_data=cat_data or {})
        reg = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root), "Label": "Local", "ShortLabel": "L"},
                    "dropbox": {"Type": "rclone", "Root": "dropbox:", "Label": "Dropbox", "ShortLabel": "D"},
                    "gdrive": {
                        "Type": "rclone",
                        "Root": "gdrive:",
                        "Label": "GDrive",
                        "ShortLabel": "G",
                        "Capabilities": {"SkipNativeDocs": True},
                    },
                },
            },
            rclone=rclone,
        )
        lc = ListingCacheManager(ttl_seconds=listing_ttl)
        fc = FolderCacheManager(
            rclone,
            workers=workers,
            ttl_seconds=folder_ttl,
            listing_cache=lc,
            local_root=local_root,
            remote="dropbox:",
            backend_registry=reg,
        )
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            local_root,
            folder_cache=fc,
            listing_cache=lc,
            backend_registry=reg,
        )
        app.sync_jobs = SyncJobManager(app, workers=1)
        self.addCleanup(app.shutdown)
        return app, rclone, local_root

    def test_smart_post_sync_patches_warm_listing_cache_without_lsjson_and_preserves_ancestors(self) -> None:
        app, rclone, _ = self._build_dual_cloud_app(
            local_files={"a/b/new.txt": b"hello world"},
            rclone_responses={
                "gdrive:": [SimulatedLsjsonResponse(items=[{"Name": "a", "Path": "a", "IsDir": True, "Size": 0}])],
                "gdrive:a": [SimulatedLsjsonResponse(items=[{"Name": "b", "Path": "b", "IsDir": True, "Size": 0}])],
                "gdrive:a/b": [SimulatedLsjsonResponse(items=[{"Name": "existing.txt", "Path": "existing.txt", "IsDir": False, "Size": 3}])],
            },
        )
        g_adapter = app.backend_registry.get("gdrive")
        assert app.listing_cache is not None
        assert app.folder_cache is not None

        # Warm ancestor + leaf listings in ListingCache.
        app.listing_cache.set(g_adapter.target(""), [{"Name": "a", "Path": "a", "IsDir": True, "Size": 0}], namespace=g_adapter.cache_namespace)
        app.listing_cache.set(g_adapter.target("a"), [{"Name": "b", "Path": "b", "IsDir": True, "Size": 0}], namespace=g_adapter.cache_namespace)
        app.listing_cache.set(g_adapter.target("a/b"), [{"Name": "existing.txt", "Path": "existing.txt", "IsDir": False, "Size": 3}], namespace=g_adapter.cache_namespace)
        calls_before = len(rclone.calls)

        # Simulate post-sync cache update for writing a/b/new.txt (11 bytes) on gdrive.
        app.invalidate_sync_targets(
            {("gdrive", "a/b")},
            synced_items={
                ("gdrive", "a/b"): [
                    {"Name": "new.txt", "Path": "new.txt", "IsDir": False, "Size": 11, "ModTime": "2026-01-01T00:00:00Z"}
                ]
            },
        )

        # 0 rclone lsjson calls needed!
        self.assertEqual(len(rclone.calls), calls_before)
        # Ancestor listings remain intact!
        self.assertIsNotNone(app.listing_cache.get(g_adapter.target(""), namespace=g_adapter.cache_namespace))
        self.assertIsNotNone(app.listing_cache.get(g_adapter.target("a"), namespace=g_adapter.cache_namespace))
        # Leaf listing is patched in place with both existing.txt and new.txt!
        leaf_items = app.listing_cache.get(g_adapter.target("a/b"), namespace=g_adapter.cache_namespace)
        self.assertIsNotNone(leaf_items)
        by_name = {i["Name"]: i for i in leaf_items or []}
        self.assertEqual(set(by_name.keys()), {"existing.txt", "new.txt"})
        self.assertEqual(by_name["new.txt"]["Size"], 11)
        # FolderCache direct_items was primed immediately too!
        fc_direct = app.folder_cache.get_direct_listing_for_backend("gdrive", "a/b")
        self.assertIsNotNone(fc_direct)
        self.assertIn("new.txt", {i["Name"] for i in fc_direct or []})

    def test_partial_folder_cache_ttl_and_listing_ttl_boundary_enforced(self) -> None:
        # 1. Partial FolderCache records must expire on TTL just like complete records.
        now = time.time()
        partial_rec = build_cache_record(
            "dropbox:old",
            {"size": 10, "count": 1, "direct_items": [{"Name": "a.txt", "IsDir": False, "Size": 10}]},
            complete=False,
            local_root=None,
            now=now - 1000.0,
            backend_id="dropbox",
            backend_fingerprint="fp",
            rel_path="old",
        )
        self.assertIsNone(
            validate_cache_record(
                partial_rec,
                expected_local_root=None,
                ttl_seconds=60.0,
                now=now,
                expected_backend_id="dropbox",
                expected_backend_fingerprint="fp",
                expected_rel_path="old",
                expected_remote_path="dropbox:old",
            )
        )

        # 2. When ListingCache TTL (10s) expires, browse must NOT serve an older (120s) FolderCache
        #    direct_items snapshot as a fresh listing.
        app, rclone, _ = self._build_dual_cloud_app(
            rclone_responses={
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[{"Name": "fresh.txt", "Path": "fresh.txt", "IsDir": False, "Size": 9}]),
                ],
                "gdrive:": [SimulatedLsjsonResponse(items=[])],
            },
            listing_ttl=10.0,
            folder_ttl=86400.0,
        )
        assert app.folder_cache is not None
        # Seed a 120-second-old FolderCache record directly (within 14d FolderCache TTL, outside 10s ListingCache TTL).
        app.folder_cache.prime_direct_listing_for_backend(
            "dropbox",
            "",
            [{"Name": "stale_old.txt", "Path": "stale_old.txt", "IsDir": False, "Size": 1}],
        )
        key, _, _ = app.folder_cache._key_for_backend("dropbox", "")
        with app.folder_cache._lock:
            app.folder_cache._records[key].cached_at = time.time() - 120.0

        snap = app.build_browse_snapshot("", "name", "asc", backend_id="dropbox", active_only=True)
        row_names = {e["name"] for e in snap.entries}
        self.assertEqual(row_names, {"fresh.txt"})
        self.assertEqual(snap.listing_source, "rclone")

    def test_finish_cat_kills_hung_process_and_never_deadlocks_on_stderr(self) -> None:
        client = RcloneClient("rclone", None, log_commands=False)

        class _HungStderr:
            def __init__(self, killed_event: threading.Event) -> None:
                self._killed = killed_event

            def read(self) -> bytes:
                # Would block forever if finish_cat didn't kill proc first!
                if not self._killed.is_set():
                    time.sleep(30.0)
                return b"terminated"

        class _HungCatProc:
            def __init__(self) -> None:
                self.killed_event = threading.Event()
                self.returncode: int | None = None
                self.stderr = _HungStderr(self.killed_event)

            def poll(self) -> int | None:
                return self.returncode

            def kill(self) -> None:
                self.killed_event.set()
                self.returncode = -9

            def wait(self, timeout: float | None = None) -> int:
                self.killed_event.wait(timeout=timeout)
                return self.returncode or -9

        proc = _HungCatProc()
        with client._stream_log_guard:
            client._stream_logs[id(proc)] = (["rclone", "cat"], 0, 0, time.monotonic(), None)
        t0 = time.monotonic()
        client.finish_cat(proc, TimeoutError("stalled"))  # type: ignore[arg-type]
        elapsed = time.monotonic() - t0
        self.assertTrue(proc.killed_event.is_set())
        self.assertLess(elapsed, 2.0)

    def test_thumbnail_materialize_uses_bounded_download_instead_of_write_retry_policy(self) -> None:
        calls: list[dict] = []

        class _BoundedClient(SimulatedRclone):
            def download_file_bounded(self, source, destination, *, size_bytes=None, timeout_seconds=15.0, max_attempts=2, cancel_token=None, extra_args=()):
                calls.append({
                    "source": str(source),
                    "timeout_seconds": timeout_seconds,
                    "max_attempts": max_attempts,
                    "extra_args": tuple(extra_args),
                })
                Path(destination).write_bytes(b"img-bytes")

            def copy_file_overwrite(self, *args, **kwargs):
                raise AssertionError("Thumbnail download must not use 25-attempt copy_file_overwrite!")

        cfg = ThumbnailConfig(
            enabled=True,
            configured_enabled=True,
            size=128,
            max_input_bytes=1024 * 1024,
            timeout_seconds=7.0,
            cache_dir=self.temp_dir / "thumbs",
            magick_exe=Path("magick.exe"),
        )
        svc = ThumbnailService(_BoundedClient(), "dropbox:", None, cfg)
        desc = ThumbnailDescriptor(
            source="remote",
            rel_path="pic.jpg",
            local_path=None,
            size_bytes=9,
            modified_time=1700000000.0,
            thumbnail_size=128,
            output_format="png",
            thumbnailer_version="imagick-v1",
            cache_key="test-key",
            cache_path=self.temp_dir / "thumbs" / "test.png",
            rclone_target="gdrive:pic.jpg",
            backend_id="gdrive",
        )
        assert desc is not None
        path, cleanup = svc._materialize_source(desc, extra_args=("--drive-skip-gdocs",))
        try:
            self.assertEqual(path.read_bytes(), b"img-bytes")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["timeout_seconds"], 7.0)
            self.assertEqual(calls[0]["max_attempts"], 2)
            self.assertEqual(calls[0]["extra_args"], ("--drive-skip-gdocs",))
        finally:
            if cleanup is not None:
                cleanup.unlink(missing_ok=True)

    def test_foreground_pause_on_default_dropbox_never_pauses_gdrive_workers(self) -> None:
        gd_started = threading.Event()
        app, _, _ = self._build_dual_cloud_app(
            rclone_responses={
                "dropbox:a": [SimulatedLsjsonResponse(items=[])],
                "gdrive:b": [SimulatedLsjsonResponse(items=[{"Name": "ok.txt", "IsDir": False, "Size": 4}], started_event=gd_started)],
            },
            workers=1,
        )
        assert app.folder_cache is not None
        # Pause ONLY dropbox (e.g. during a Dropbox thumbnail or stream).
        with app.folder_cache.pause_background_for_foreground_io(reason="thumbnail", backend_id="dropbox", grace_seconds=0.0):
            app.folder_cache.request_for_backend("gdrive", "b", time.time())
            # GDrive worker must run and finish immediately while Dropbox is paused!
            wait_until(
                lambda: app.folder_cache.status_for_backend("gdrive", "b") == "complete",
                description="gdrive completed while dropbox paused",
            )
            self.assertTrue(gd_started.is_set())

    def test_video_header_cache_uses_explicit_backend_flags_even_with_cid_scope(self) -> None:
        open_cat_calls: list[tuple[str, tuple[str, ...]]] = []

        class _FlagCapturingRclone(SimulatedRclone):
            def open_cat(self, target: str, offset: int | None = None, count: int | None = None, *, extra_args=()):
                open_cat_calls.append((target, tuple(extra_args)))
                return super().open_cat(target, offset=offset, count=count)

        payload = b"0123456789abcdef" * 4
        local_root = self.create_local_root({})
        rclone = _FlagCapturingRclone({}, cat_data={"gdrive:clip.mp4": payload})
        reg = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "dropbox": {"Type": "rclone", "Root": "dropbox:", "Label": "Dropbox", "ShortLabel": "D"},
                    "gdrive": {
                        "Type": "rclone",
                        "Root": "gdrive:",
                        "Label": "GDrive",
                        "ShortLabel": "G",
                        "Capabilities": {"SkipNativeDocs": True},
                    },
                },
            },
            rclone=rclone,
        )
        app = DropboxBrowser(rclone, "dropbox:", local_root, backend_registry=reg)
        self.addCleanup(app.shutdown)
        header_path = video_module.ensure_remote_header_cache(
            app,
            rel_path="clip.mp4",
            file_size=len(payload),
            backend_id="gdrive",
            backend_scope="cid:sha256:abcdef123456",
            rclone_client=rclone,
            rclone_target="gdrive:clip.mp4",
        )
        self.assertIsNotNone(header_path)
        self.assertEqual(len(open_cat_calls), 1)
        self.assertEqual(open_cat_calls[0][0], "gdrive:clip.mp4")
        self.assertIn("--drive-skip-gdocs", open_cat_calls[0][1])

    def test_patch_items_replaces_overwritten_entry_outright_without_retaining_stale_id_or_hashes(self) -> None:
        lc = ListingCacheManager(ttl_seconds=1800)
        target = "dropbox:photos"
        ns = "dropbox:fp1"
        lc.set(
            target,
            [
                {
                    "Name": "a.jpg",
                    "Path": "a.jpg",
                    "Size": 1000,
                    "IsDir": False,
                    "ModTime": "2024-01-01T00:00:00Z",
                    "ID": "id:OLD",
                    "Hashes": {"dropbox": "OLD_HASH"},
                },
                {
                    "Name": "keep.jpg",
                    "Path": "keep.jpg",
                    "Size": 500,
                    "IsDir": False,
                    "ID": "id:KEEP",
                },
            ],
            namespace=ns,
        )

        # Synthetic batch overwrite entry (no ID / no Hashes) must NOT inherit stale ID or Hashes!
        patched = lc.patch_items(
            target,
            [
                {
                    "Name": "a.jpg",
                    "Path": "a.jpg",
                    "Size": 2000,
                    "IsDir": False,
                    "ModTime": "2026-01-01T00:00:00Z",
                }
            ],
            namespace=ns,
            case_sensitive=False,
        )
        self.assertIsNotNone(patched)
        items = lc.get(target, namespace=ns) or []
        by_name = {i["Name"]: i for i in items}
        self.assertEqual(by_name["a.jpg"]["Size"], 2000)
        self.assertNotIn("ID", by_name["a.jpg"])
        self.assertNotIn("Hashes", by_name["a.jpg"])
        self.assertEqual(by_name["keep.jpg"]["ID"], "id:KEEP")

    def test_patch_items_advances_generation_so_pre_sync_lsjson_cannot_overwrite(self) -> None:
        lc = ListingCacheManager(ttl_seconds=1800)
        target = "gdrive:docs"
        ns = "gdrive:fp1"
        lc.set(
            target,
            [{"Name": "old.txt", "Path": "old.txt", "Size": 10, "IsDir": False}],
            namespace=ns,
        )
        # Concurrent background lsjson captures generation BEFORE sync completes.
        pre_sync_gen = lc.generation(target, namespace=ns)

        # Sync patches the listing in place.
        patched = lc.patch_items(
            target,
            [{"Name": "new.txt", "Path": "new.txt", "Size": 25, "IsDir": False}],
            namespace=ns,
            case_sensitive=True,
        )
        self.assertIsNotNone(patched)
        self.assertGreater(lc.generation(target, namespace=ns), pre_sync_gen)

        # Stale pre-sync lsjson tries to write with old expected_generation -> MUST be rejected!
        stored = lc.set(
            target,
            [{"Name": "old.txt", "Path": "old.txt", "Size": 10, "IsDir": False}],
            expected_generation=pre_sync_gen,
            namespace=ns,
        )
        self.assertFalse(stored)
        final_names = {i["Name"] for i in (lc.get(target, namespace=ns) or [])}
        self.assertEqual(final_names, {"old.txt", "new.txt"})

    def test_invalidate_sync_targets_updates_and_invalidates_legacy_namespace_for_default_dropbox(self) -> None:
        app, _, _ = self._build_dual_cloud_app(
            rclone_responses={
                "dropbox:docs": [SimulatedLsjsonResponse(items=[{"Name": "a.txt", "IsDir": False, "Size": 1}])],
            },
        )
        db_adapter = app.backend_registry.get("dropbox")
        assert app.listing_cache is not None
        target = db_adapter.target("docs")

        # Seed both scoped and legacy namespaces for unmodified default Dropbox.
        app.listing_cache.set(target, [{"Name": "a.txt", "Path": "a.txt", "Size": 1, "IsDir": False}], namespace=db_adapter.cache_namespace)
        app.listing_cache.set(target, [{"Name": "a.txt", "Path": "a.txt", "Size": 1, "IsDir": False}], namespace="legacy")

        # 1. Patch path: both scoped AND legacy namespaces must get b.txt.
        app.invalidate_sync_targets(
            {("dropbox", "docs")},
            synced_items={
                ("dropbox", "docs"): [
                    {"Name": "b.txt", "Path": "b.txt", "Size": 22, "IsDir": False, "ModTime": "2026-01-01T00:00:00Z"}
                ]
            },
        )
        scoped_names = {i["Name"] for i in (app.listing_cache.get(target, namespace=db_adapter.cache_namespace) or [])}
        legacy_names = {i["Name"] for i in (app.listing_cache.get(target, namespace="legacy") or [])}
        self.assertEqual(scoped_names, {"a.txt", "b.txt"})
        self.assertEqual(legacy_names, {"a.txt", "b.txt"})

        # 2. Invalidation path (no synced_items): legacy namespace must also be invalidated.
        app.invalidate_sync_targets({("dropbox", "docs")}, synced_items=None)
        self.assertIsNone(app.listing_cache.get(target, namespace="legacy"))

    def test_inactive_comparison_backend_uses_folder_cache_when_listing_cache_expired(self) -> None:
        """Regression test for the gdrive status flashing loop:

        When ListingCacheTTL (e.g. 30m) has expired while FolderCacheTTL (14d) is
        still complete, an inactive comparison backend (cache_only=True) must
        reuse FolderCache.direct_items instead of reporting unknown/pending_background
        (which contradicts FolderCacheManager's request_skipped_cached and /folder-info).
        Active backend browsing (cache_only=False) must still enforce ListingCacheTTL.
        """
        app, rclone, _ = self._build_dual_cloud_app(
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[{"Name": "music", "IsDir": True, "Size": 0}])],
                "dropbox:music": [SimulatedLsjsonResponse(items=[{"Name": "track.mp3", "IsDir": False, "Size": 100}])],
                "gdrive:": [SimulatedLsjsonResponse(items=[{"Name": "music", "IsDir": True, "Size": 0}])],
                "gdrive:music": [SimulatedLsjsonResponse(items=[{"Name": "track.mp3", "IsDir": False, "Size": 100}])],
            },
        )
        assert app.folder_cache is not None
        assert app.listing_cache is not None

        # Seed FolderCache with complete records older than ListingCacheTTL (30m)
        # but well within FolderCacheTTL (14d), and clear ListingCache to simulate expiry.
        stale_listing_ts = time.time() - 7200.0  # 2 hours ago (> 30m, < 14d)
        for backend_id in ("gdrive", "dropbox"):
            for rel_path, direct_items in (
                ("", [{"Name": "music", "Path": "music", "IsDir": True, "Size": 0}]),
                ("music", [{"Name": "track.mp3", "Path": "track.mp3", "IsDir": False, "Size": 100}]),
            ):
                app.folder_cache.prime_direct_listing_for_backend(
                    backend_id,
                    rel_path,
                    direct_items,
                )
                key, _, _ = app.folder_cache._key_for_backend(backend_id, rel_path)
                with app.folder_cache._lock:
                    app.folder_cache._records[key].cached_at = stale_listing_ts

        # Browse Dropbox music folder with GDrive as inactive comparison backend.
        snapshot = app.build_browse_snapshot("music", "name", "asc", backend_id="dropbox")

        # 1. Inactive comparison backend (gdrive) MUST resolve as present from FolderCache
        #    and MUST NOT be marked pending_comparison_backends or trigger live gdrive rclone I/O.
        self.assertEqual(snapshot.backend_states["gdrive"]["presence"], "present")
        self.assertEqual(snapshot.backend_states["gdrive"]["listing_source"], "folder_cache_direct")
        self.assertNotIn("gdrive", snapshot.pending_comparison_backends)
        self.assertEqual([e["name"] for e in snapshot.entries], ["track.mp3"])
        self.assertEqual(snapshot.entries[0]["replicas"]["gdrive"]["state"], "present")

        # 2. Active backend (dropbox) MUST still enforce ListingCacheTTL and refresh live via rclone.
        gdrive_calls = [c["target"] for c in rclone.calls if c["target"].startswith("gdrive:")]
        dropbox_calls = [c["target"] for c in rclone.calls if c["target"].startswith("dropbox:")]
        self.assertEqual(gdrive_calls, [])
        self.assertIn("dropbox:music", dropbox_calls)

    def test_asymmetric_ttl_bidirectional_missing_folder_and_post_sync_stability(self) -> None:
        """Full steady-state asymmetric-TTL scenario (ListingCache 30m expired, FolderCache 14d warm):
        1. Dropbox viewing GDrive with a GDrive-missing folder keeps presence=missing (never unknown).
        2. GDrive viewing Dropbox resolves Dropbox from FolderCache (never unknown).
        3. Syncing a new file into GDrive while ListingCache is expired updates status cleanly.
        """
        from dropbox_browser.errors import BrowserError

        app, rclone, _ = self._build_dual_cloud_app(
            rclone_responses={
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[
                        {"Name": "music", "Path": "music", "IsDir": True, "Size": 0, "ModTime": "2000-01-01T00:00:00Z"},
                        {"Name": "dropbox_only", "Path": "dropbox_only", "IsDir": True, "Size": 0, "ModTime": "2000-01-01T00:00:00Z"},
                    ]),
                ],
                "dropbox:music": [
                    SimulatedLsjsonResponse(items=[
                        {"Name": "track.mp3", "Path": "track.mp3", "IsDir": False, "Size": 100, "ModTime": "2025-01-01T00:00:00Z"},
                    ]),
                ],
                "dropbox:dropbox_only": [
                    SimulatedLsjsonResponse(items=[
                        {"Name": "only.txt", "Path": "only.txt", "IsDir": False, "Size": 5, "ModTime": "2025-01-01T00:00:00Z"},
                    ]),
                ],
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[
                        {"Name": "music", "Path": "music", "IsDir": True, "Size": 0, "ID": "gd-music"},
                    ]),
                ],
                "gdrive:music": [
                    SimulatedLsjsonResponse(items=[
                        {"Name": "track.mp3", "Path": "track.mp3", "IsDir": False, "Size": 100, "ID": "gd-track"},
                    ]),
                ],
                "gdrive:dropbox_only": [
                    SimulatedLsjsonResponse(exception=BrowserError(502, "ERROR : : error listing: directory not found")),
                ],
            },
            workers=2,
        )
        assert app.folder_cache is not None
        # Warm both backends via real browse + background completion (root first, like a real user).
        app.build_browse_snapshot("", "name", "asc", backend_id="dropbox")
        wait_until(
            lambda: (app.folder_cache.get_for_backend("gdrive", "") or {}).get("complete"),
            description="gdrive root complete",
        )
        app.build_browse_snapshot("music", "name", "asc", backend_id="dropbox")
        wait_until(
            lambda: (app.folder_cache.get_for_backend("gdrive", "music") or {}).get("complete"),
            description="gdrive:music complete",
        )
        wait_until(
            lambda: (app.folder_cache.get_for_backend("dropbox", "music") or {}).get("complete"),
            description="dropbox:music complete",
        )
        snap_init_missing = app.build_browse_snapshot("dropbox_only", "name", "asc", backend_id="dropbox")
        self.assertEqual(snap_init_missing.backend_states["gdrive"]["presence"], "missing")

        # Simulate 2 hours elapsed: ListingCache (30m) expired, FolderCache (14d) still valid.
        expire_listing_cache_keep_folder_cache(app, age_seconds=7200.0)
        calls_before = len(rclone.calls)

        # 1. Dropbox viewing dropbox_only -> gdrive MUST stay missing (not unknown/pending_background).
        snap_missing = app.build_browse_snapshot("dropbox_only", "name", "asc", backend_id="dropbox")
        self.assertEqual(snap_missing.backend_states["gdrive"]["presence"], "missing")
        self.assertNotIn("gdrive", snap_missing.pending_comparison_backends)

        # 2. GDrive viewing music -> dropbox MUST stay present from FolderCache (not unknown/pending_background).
        snap_gd = app.build_browse_snapshot("music", "name", "asc", backend_id="gdrive")
        self.assertEqual(snap_gd.backend_states["dropbox"]["presence"], "present")
        self.assertNotIn("dropbox", snap_gd.pending_comparison_backends)
        self.assertEqual(snap_gd.entries[0]["replicas"]["dropbox"]["state"], "present")

        # 3. Post-sync cache update on gdrive:music while ListingCache was expired updates FolderCache cleanly.
        app.invalidate_sync_targets(
            {("gdrive", "music")},
            synced_items={
                ("gdrive", "music"): [
                    {"Name": "added.mp3", "Path": "added.mp3", "IsDir": False, "Size": 250, "ModTime": "2026-01-01T00:00:00Z"}
                ]
            },
        )
        snap_after_sync = app.build_browse_snapshot("music", "name", "asc", backend_id="dropbox")
        self.assertEqual(snap_after_sync.backend_states["gdrive"]["presence"], "present")
        self.assertNotIn("gdrive", snap_after_sync.pending_comparison_backends)
        by_name = {e["name"]: e for e in snap_after_sync.entries}
        self.assertIn("added.mp3", by_name)
        self.assertEqual(by_name["added.mp3"]["replicas"]["gdrive"]["state"], "present")
        self.assertGreater(len(rclone.calls), calls_before)

    def test_recursive_sync_plan_and_revalidate_use_bulk_lsjson_r_on_large_realistic_music_tree(self) -> None:
        """Simulate a large realistic Dropbox -> GDrive recursive music sync (120+ folders,
        multi-disc albums, empty dirs, ignored files, shared/diff/missing albums, realistic
        Dropbox placeholder dir mtimes and GDrive IDs). Verify:
        1. Planning uses O(1) `lsjson -R` calls (not 120+ per-folder calls) and produces
           exact dir_copy, create, overwrite, and skipped_matches counts.
        2. Revalidation also uses O(1) `lsjson -R` calls (not 120+ sequential calls).
        3. External mutation deep in the tree between plan and revalidate still fails
           closed with 409 Conflict.
        4. If `-R` fails on a remote, planning falls back cleanly and yields the exact same plan.
        """
        from dropbox_browser.errors import BrowserError
        from dropbox_browser.sync_generalized import GeneralizedSyncEngine
        from tests.fake_rclone import FakeRemoteState

        dropbox_entries: list[dict[str, object]] = [
            {"path": "music", "type": "dir"},
            {"path": "music/.DS_Store", "type": "file", "content": "ignored"},
        ]
        gdrive_entries: list[dict[str, object]] = [
            {"path": "music", "type": "dir"},
        ]

        # Build 40 multi-disc albums (each with Disc 1, Disc 2, Scans => 120+ folders total):
        # - Albums 0..4: already on GDrive with identical files (skipped_matches)
        # - Albums 5..9: on GDrive with 1 differing-size file (overwrite) + 1 missing file (create)
        # - Albums 10..39: completely missing on GDrive (dir_copy + file_copy create)
        # - Plus 1 empty folder on Dropbox (dir_copy)
        expected_skipped = 0
        expected_overwrites = 0
        expected_creates = 0
        expected_dirs = 0

        for idx in range(40):
            album = f"music/Album_{idx:03d}"
            dropbox_entries.append({"path": album, "type": "dir"})
            if idx < 10:
                gdrive_entries.append({"path": album, "type": "dir"})
            else:
                expected_dirs += 1
            for sub in ("Disc 1", "Disc 2", "Scans"):
                sub_path = f"{album}/{sub}"
                dropbox_entries.append({"path": sub_path, "type": "dir"})
                if idx < 10:
                    gdrive_entries.append({"path": sub_path, "type": "dir"})
                else:
                    expected_dirs += 1
                f1 = f"{sub_path}/track_01.mp3"
                f2 = f"{sub_path}/track_02.mp3"
                dropbox_entries.append({"path": f1, "type": "file", "content": f"src-1-{idx}-{sub}"})
                dropbox_entries.append({"path": f2, "type": "file", "content": f"src-2-{idx}-{sub}"})
                if idx < 5:
                    gdrive_entries.append({"path": f1, "type": "file", "content": f"src-1-{idx}-{sub}"})
                    gdrive_entries.append({"path": f2, "type": "file", "content": f"src-2-{idx}-{sub}"})
                    expected_skipped += 2
                elif idx < 10:
                    # f1 differs in size -> overwrite; f2 missing -> create
                    gdrive_entries.append({"path": f1, "type": "file", "content": "short"})
                    expected_overwrites += 1
                    expected_creates += 1
                else:
                    expected_creates += 2

        dropbox_entries.append({"path": "music/EmptyAlbum", "type": "dir"})
        expected_dirs += 1

        fixture = {
            "remotes": {
                "dropbox:": {"entries": dropbox_entries},
                "gdrive:": {"entries": gdrive_entries},
            }
        }
        fake_state = FakeRemoteState(fixture)

        class _RealisticTreeRclone:
            supports_recursive_lsjson = True

            def __init__(self, state: FakeRemoteState, *, fail_recursive: bool = False) -> None:
                self.state = state
                self.fail_recursive = fail_recursive
                self.lsjson_calls: list[tuple[str, bool]] = []
                self._lock = threading.Lock()

            def lsjson(
                self,
                target: str,
                *,
                bypass_singleflight: bool = False,
                extra_args: tuple[str, ...] | list[str] = (),
                recursive: bool = False,
                include_hash: bool = False,
            ) -> list[dict[str, object]]:
                is_rec = bool(recursive) or ("-R" in extra_args) or ("--recursive" in extra_args)
                with self._lock:
                    self.lsjson_calls.append((target, is_rec))
                if is_rec and self.fail_recursive:
                    raise BrowserError(HTTPStatus.BAD_GATEWAY, "recursive flag unsupported")
                try:
                    return self.state.list_dir(
                        target,
                        include_hash=include_hash or ("--hash" in extra_args),
                        skip_gdocs=("--drive-skip-gdocs" in extra_args),
                        recursive=is_rec,
                    )
                except FileNotFoundError as exc:
                    raise BrowserError(HTTPStatus.BAD_GATEWAY, str(exc)) from exc

        local_root = self.create_local_root({})
        rclone = _RealisticTreeRclone(fake_state)
        reg = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root), "Label": "Local", "ShortLabel": "L"},
                    "dropbox": {"Type": "rclone", "Root": "dropbox:", "Label": "Dropbox", "ShortLabel": "D"},
                    "gdrive": {
                        "Type": "rclone",
                        "Root": "gdrive:",
                        "Label": "GDrive",
                        "ShortLabel": "G",
                        "Capabilities": {"SkipNativeDocs": True, "CaseSensitive": True},
                    },
                },
            },
            rclone=rclone,
        )
        app = DropboxBrowser(rclone, "dropbox:", local_root, backend_registry=reg)  # type: ignore[arg-type]
        self.addCleanup(app.shutdown)
        engine = GeneralizedSyncEngine(app)

        # 1. Recursive planning over 160+ folders must use O(1) lsjson calls!
        plan = engine.build_batch_plan_snapshot("music", "dropbox", ["gdrive"], recursive=True)
        plan_calls = list(rclone.lsjson_calls)
        self.assertLessEqual(len(plan_calls), 4, f"Expected O(1) lsjson calls for planning, got {len(plan_calls)}: {plan_calls[:10]}")
        self.assertIn(("dropbox:music", True), plan_calls)
        self.assertIn(("gdrive:music", True), plan_calls)
        self.assertEqual(plan.dir_count, expected_dirs)
        self.assertEqual(plan.create_count, expected_creates)
        self.assertEqual(plan.overwrite_count, expected_overwrites)
        self.assertEqual(plan.skipped_matches, expected_skipped)

        # 2. Revalidation of the 300+ operations must ALSO use O(1) lsjson calls!
        rclone.lsjson_calls.clear()
        revalidated = engine.revalidate_plan(plan)
        reval_calls = list(rclone.lsjson_calls)
        self.assertEqual(len(revalidated), plan.total)
        self.assertLessEqual(len(reval_calls), 4, f"Expected O(1) lsjson calls for revalidation, got {len(reval_calls)}: {reval_calls[:10]}")
        self.assertIn(("dropbox:music", True), reval_calls)
        self.assertIn(("gdrive:music", True), reval_calls)

        # 3. External mutation deep in the tree between plan and revalidate MUST still fail with 409 Conflict!
        fake_state.remotes["dropbox:"]["music/Album_015/Disc 2/track_01.mp3"]["content"] = b"mutated-content-different-size!!"
        with self.assertRaises(BrowserError) as ctx:
            engine.revalidate_plan(plan)
        self.assertEqual(ctx.exception.status, HTTPStatus.CONFLICT)

        # 4. Graceful fallback when `-R` fails produces the exact same plan counts!
        fake_state_fb = FakeRemoteState(fixture)
        rclone_fb = _RealisticTreeRclone(fake_state_fb, fail_recursive=True)
        reg_fb = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root), "Label": "Local", "ShortLabel": "L"},
                    "dropbox": {"Type": "rclone", "Root": "dropbox:", "Label": "Dropbox", "ShortLabel": "D"},
                    "gdrive": {
                        "Type": "rclone",
                        "Root": "gdrive:",
                        "Label": "GDrive",
                        "ShortLabel": "G",
                        "Capabilities": {"SkipNativeDocs": True, "CaseSensitive": True},
                    },
                },
            },
            rclone=rclone_fb,
        )
        app_fb = DropboxBrowser(rclone_fb, "dropbox:", local_root, backend_registry=reg_fb)  # type: ignore[arg-type]
        self.addCleanup(app_fb.shutdown)
        plan_fb = GeneralizedSyncEngine(app_fb).build_batch_plan_snapshot("music", "dropbox", ["gdrive"], recursive=True)
        self.assertEqual(plan_fb.dir_count, expected_dirs)
        self.assertEqual(plan_fb.create_count, expected_creates)
        self.assertEqual(plan_fb.overwrite_count, expected_overwrites)
        self.assertEqual(plan_fb.skipped_matches, expected_skipped)

    def test_open_local_folder_and_combined_backend_links_dropdown(self) -> None:
        """Verify POST /open-local-folder launches native explorer safely confined to local_root,
        and /browse/endpoints/listing returns backend_links for Local, Dropbox, and GDrive."""
        app, _, local_root = self._build_dual_cloud_app(
            local_files={"music/Album1/song.mp3": b"abc"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[{"Name": "music", "Path": "music", "IsDir": True, "Size": 0}])],
                "dropbox:music": [SimulatedLsjsonResponse(items=[{"Name": "Album1", "Path": "Album1", "IsDir": True, "Size": 0}])],
                "gdrive:": [SimulatedLsjsonResponse(items=[{"Name": "music", "Path": "music", "IsDir": True, "Size": 0, "ID": "gd-music-id"}])],
                "gdrive:music": [SimulatedLsjsonResponse(items=[{"Name": "Album1", "Path": "Album1", "IsDir": True, "Size": 0, "ID": "gd-album-id"}])],
            },
        )
        launched: list[list[str]] = []
        with TestServer(app) as server:
            # 1. Listing payload includes backend_links for local (copy + open), dropbox, and gdrive.
            listing = server.get_json("/browse/endpoints/listing?path=music&path_schema=2")
            links = listing["page"]["backend_links"]
            kinds_by_backend = [(item["backend_id"], item["kind"]) for item in links]
            self.assertIn(("local", "copy_local"), kinds_by_backend)
            self.assertIn(("local", "open_local"), kinds_by_backend)
            self.assertIn(("dropbox", "remote_web"), kinds_by_backend)
            self.assertIn(("gdrive", "remote_web"), kinds_by_backend)

            # 2. HTML shell places #batch-recursive inside #gen-batch-sync-menu and renders #folder-open-menu.
            html = server.get_text("/?path=music&path_schema=2")
            self.assertIn('id="folder-open-toggle"', html)
            self.assertIn('id="folder-open-menu"', html)
            menu_start = html.index('id="gen-batch-sync-menu"')
            menu_end = html.index('id="gen-batch-sync-plan-btn"')
            self.assertIn('id="batch-recursive"', html[menu_start:menu_end])

            # 3. POST /open-local-folder launches explorer for existing local folder and falls back
            #    to nearest existing ancestor when subfolder doesn't exist locally yet.
            with patch("dropbox_browser.handlers.subprocess.Popen", side_effect=lambda cmd: launched.append(list(cmd))):
                res = server.post_json("/open-local-folder", {"path": "music/Album1", "path_schema": "2"})
                self.assertTrue(res["ok"])
                self.assertEqual(Path(res["path"]).resolve(), (local_root / "music" / "Album1").resolve())
                self.assertEqual(len(launched), 1)
                self.assertEqual(Path(launched[0][-1]).resolve(), (local_root / "music" / "Album1").resolve())

                res_missing = server.post_json("/open-local-folder", {"path": "music/NotYetLocal/Deep", "path_schema": "2"})
                self.assertTrue(res_missing["ok"])
                self.assertEqual(Path(res_missing["path"]).resolve(), (local_root / "music").resolve())

            # 4. GET /open-remote resolves uncached Google Drive folder ID live via rclone.stat and redirects.
            app.rclone.stat = lambda target, **kwargs: {"Name": "music", "IsDir": True, "ID": "live-gd-music-123"}  # type: ignore[attr-defined]
            from urllib.request import HTTPRedirectHandler, build_opener

            class _NoRedirect(HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            opener = build_opener(_NoRedirect)
            try:
                opener.open(f"{server.base_url}/open-remote?backend=gdrive&path=music&path_schema=2")
                self.fail("Expected 302 redirect")
            except Exception as exc:
                self.assertEqual(getattr(exc, "code", None), 302)
                self.assertEqual(exc.headers.get("Location"), "https://drive.google.com/drive/folders/live-gd-music-123")


if __name__ == "__main__":
    unittest.main()
