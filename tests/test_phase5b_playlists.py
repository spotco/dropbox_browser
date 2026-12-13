"""Phase 5B tests: PlaylistSyncBackend, /local-file gates, force_overwrite single-file sync."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from dropbox_browser.backends import build_backend_registry_from_config
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.services import DropboxBrowser
from dropbox_browser.syncjobs import SyncJobManager
from tests.support import IsolatedPathsTestCase, TestServer, wait_until
from tests.test_phase4_generalized_sync import StatefulMultiRemoteRclone


class Phase5BPlaylistTests(IsolatedPathsTestCase):

    def _start_multicloud_server(self, *, playlist_sync_backend: str = "") -> tuple[TestServer, Path, StatefulMultiRemoteRclone]:
        local_root = self.root / f"local_{playlist_sync_backend or 'default'}"
        local_root.mkdir(parents=True, exist_ok=True)
        (local_root / "Playlists").mkdir(parents=True, exist_ok=True)
        local_bytes = b'{"version":2,"playlists":[{"name":"Mix","songs":["Music/a.mp3","Music/b.mp3"]}]}'
        remote_bytes = b'{"version":2,"playlists":[{"name":"Mix","songs":["Music/b.mp3","Music/a.mp3"]}]}'
        (local_root / "Playlists" / "sample.json").write_bytes(local_bytes)

        rclone = StatefulMultiRemoteRclone(
            {
                "dropbox:": {
                    "Playlists": {"type": "dir"},
                    "Playlists/sample.json": {"type": "file", "content": remote_bytes},
                },
                "gdrive:": {
                    "Playlists": {"type": "dir"},
                    "Playlists/sample.json": {"type": "file", "content": remote_bytes},
                },
            }
        )
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "PlaylistSyncBackend": playlist_sync_backend,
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
                },
            },
            rclone=rclone,
        )
        cache_dir = self.root / f"cache_{playlist_sync_backend or 'default'}"
        cache_dir.mkdir(parents=True, exist_ok=True)
        listing_cache = ListingCacheManager(ttl_seconds=1800.0)
        folder_cache = FolderCacheManager(
            rclone,  # type: ignore[arg-type]
            workers=2,
            ttl_seconds=float(14 * 24 * 60 * 60),
            listing_cache=listing_cache,
            local_root=local_root,
            remote="dropbox:",
            backend_registry=registry,
        )
        app = DropboxBrowser(
            remote="dropbox:",
            local_root=local_root,
            rclone=rclone,
            listing_cache=listing_cache,
            folder_cache=folder_cache,
            backend_registry=registry,
        )
        server = TestServer(app)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.addCleanup(folder_cache.shutdown)
        return server, local_root, rclone

    def _post_raw(self, url: str, body: bytes) -> tuple[int, dict]:
        req = Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(body)),
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            raw = err.read().decode("utf-8", "replace")
            try:
                return err.code, json.loads(raw)
            except Exception:
                return err.code, {"error": raw}

    def _post_form(self, url: str, fields: dict[str, str]) -> tuple[int, dict]:
        encoded = urlencode(fields).encode("utf-8")
        req = Request(
            url,
            data=encoded,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            raw = err.read().decode("utf-8", "replace")
            try:
                return err.code, json.loads(raw)
            except Exception:
                return err.code, {"error": raw}

    def _get_text(self, url: str) -> tuple[int, str]:
        try:
            with urlopen(url, timeout=15) as resp:
                return resp.status, resp.read().decode("utf-8")
        except HTTPError as err:
            return err.code, err.read().decode("utf-8", "replace")

    def _wait_sync(self, base_url: str, op_id: str) -> dict:
        result: dict = {}

        def _done() -> bool:
            nonlocal result
            status, text = self._get_text(f"{base_url}/sync-status?id={op_id}")
            if status != 200:
                return False
            data = json.loads(text)
            if data.get("status") in {"complete", "error", "cancelled"}:
                result = data
                return True
            return False

        self.assertTrue(wait_until(_done, timeout=15.0))
        return result

    def test_playlist_sync_backend_defaults_to_dropbox_and_is_configurable(self) -> None:
        srv_default, _, _ = self._start_multicloud_server(playlist_sync_backend="")
        meta = srv_default.app.public_backend_metadata()
        self.assertEqual(meta["playlist_sync_backend"], "dropbox")

        srv_gdrive, _, _ = self._start_multicloud_server(playlist_sync_backend="gdrive")
        meta_g = srv_gdrive.app.public_backend_metadata()
        self.assertEqual(meta_g["playlist_sync_backend"], "gdrive")

    def test_local_file_write_gates_and_path_confinement(self) -> None:
        srv, local_root, _ = self._start_multicloud_server()
        base = srv.base_url

        # Missing write gate -> 403
        code, _ = self._post_raw(f"{base}/local-file?path=Playlists/new.json&path_schema=2", b"{}")
        self.assertEqual(code, 403)

        # Parent traversal -> 400
        code, _ = self._post_raw(f"{base}/local-file?path=../escape.json&enable_to_local=1&path_schema=2", b"{}")
        self.assertEqual(code, 400)

        # enable_to_local=1 allowed (offline local-only save)
        body = b'{"version":2,"playlists":[]}'
        code, payload = self._post_raw(f"{base}/local-file?path=Playlists/offline.json&enable_to_local=1&path_schema=2", body)
        self.assertEqual(code, 200)
        self.assertEqual(payload["bytes"], len(body))
        self.assertEqual((local_root / "Playlists" / "offline.json").read_bytes(), body)

        # enable_write_gdrive=1 allowed for GDrive playlist sync backend
        code, _ = self._post_raw(f"{base}/local-file?path=Playlists/gdrive_pl.json&enable_write_gdrive=1&path_schema=2", body)
        self.assertEqual(code, 200)
        self.assertTrue((local_root / "Playlists" / "gdrive_pl.json").is_file())

    def test_force_overwrite_syncs_same_size_reordered_playlist_to_dropbox_and_gdrive(self) -> None:
        srv, _, rclone = self._start_multicloud_server()
        base = srv.base_url

        # Local has [a, b], Dropbox and GDrive both have [b, a] — exact same byte length!
        # Without force_overwrite, generalized sync skips same-size match.
        code, skipped = self._post_form(f"{base}/sync", {
            "source_backend": "local",
            "dest_backend": "gdrive",
            "enable_write_gdrive": "1",
            "kind": "file",
            "path": "Playlists/sample.json",
            "path_schema": "2",
        })
        self.assertEqual(code, 202)
        self.assertEqual(skipped["total"], 0)
        self.assertEqual(skipped["skipped_matches"], 1)

        # With force_overwrite=1, it requires confirm_token (409) and then overwrites exact bytes!
        for dest in ("dropbox", "gdrive"):
            code, conflict = self._post_form(f"{base}/sync", {
                "source_backend": "local",
                "dest_backend": dest,
                f"enable_write_{dest}": "1",
                "kind": "file",
                "path": "Playlists/sample.json",
                "path_schema": "2",
                "force_overwrite": "1",
            })
            self.assertEqual(code, 409)
            self.assertEqual(conflict["code"], "overwrite_confirmation_required")
            token = conflict["confirm_token"]

            code2, accepted = self._post_form(f"{base}/sync", {
                "source_backend": "local",
                "dest_backend": dest,
                f"enable_write_{dest}": "1",
                "kind": "file",
                "path": "Playlists/sample.json",
                "path_schema": "2",
                "confirm_token": token,
            })
            self.assertEqual(code2, 202)
            done = self._wait_sync(base, accepted["id"])
            self.assertEqual(done["status"], "complete")
            self.assertEqual(done.get("errors", []), [])

            remote_bytes = rclone.remotes[f"{dest}:"]["Playlists/sample.json"]["content"]
            self.assertIn(b'["Music/a.mp3","Music/b.mp3"]', remote_bytes)

    def test_sync_into_new_remote_folder_invalidates_parent_listing_cache(self) -> None:
        """Creating a new remote subfolder via sync mkdir must invalidate the parent's
        listing_cache so a subsequent /file read resolves the newly created folder."""
        srv, _, rclone = self._start_multicloud_server()
        base = srv.base_url

        # Warm dropbox: root listing cache BEFORE BrandNewDir exists on Dropbox.
        with urlopen(f"{base}/browse/endpoints/listing?path=&backend=dropbox&path_schema=2", timeout=10) as resp:
            self.assertEqual(resp.status, 200)

        new_path = "BrandNewDir/fresh.json"
        body = b'{"version":2,"playlists":[]}'
        code_local, _ = self._post_raw(f"{base}/local-file?path={quote(new_path)}&enable_write_dropbox=1&path_schema=2", body)
        self.assertEqual(code_local, 200)

        code_sync, accepted = self._post_form(f"{base}/sync", {
            "source_backend": "local",
            "dest_backend": "dropbox",
            "enable_write_dropbox": "1",
            "kind": "file",
            "path": new_path,
            "path_schema": "2",
        })
        self.assertEqual(code_sync, 202)
        done = self._wait_sync(base, accepted["id"])
        self.assertEqual(done["status"], "complete")
        self.assertEqual(done.get("errors", []), [])
        self.assertEqual(rclone.remotes["dropbox:"][new_path]["content"], body)

        # Immediately resolving /file on dropbox MUST succeed (200), not 404 from stale dropbox: listing_cache.
        req = Request(f"{base}/file?path={quote(new_path)}&backend=dropbox&strict=1&path_schema=2", method="HEAD")
        with urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(int(resp.headers["Content-Length"]), len(body))


if __name__ == "__main__":
    unittest.main()
