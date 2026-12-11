"""Phase 7 engineering readiness: fourth-backend extensibility, access control, traversal, and normal Local+Dropbox+GDrive multi-cloud topology."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dropbox_browser.artifact_identity import ArtifactIdentityStore
from dropbox_browser.backends import build_backend_registry_from_config
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.read_resolver import ReadRequestContext, resolve_read_source
from dropbox_browser.services import DropboxBrowser
from tests.support import TestServer
from tests.test_phase4_generalized_sync import StatefulMultiRemoteRclone


class Phase7EngineeringReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="phase7_readiness_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_four_backend_server(self) -> tuple[TestServer, DropboxBrowser, Path, StatefulMultiRemoteRclone]:
        local_root = self.root / "local"
        local_root.mkdir(parents=True, exist_ok=True)
        (local_root / "shared.txt").write_bytes(b"local-v1")
        (local_root / "local-only.txt").write_bytes(b"only-local")

        rclone = StatefulMultiRemoteRclone(
            {
                "dropbox:": {
                    "shared.txt": {"type": "file", "content": b"dropbox-v1-longer"},
                    "dropbox-only.txt": {"type": "file", "content": b"only-dropbox"},
                },
                "gdrive:": {
                    "shared.txt": {"type": "file", "content": b"gdrive-v1-medium"},
                    "gdrive-only.txt": {"type": "file", "content": b"only-gdrive"},
                },
                "s3archive:": {
                    "shared.txt": {"type": "file", "content": b"s3archive-v1-bytes"},
                    "archive-only.txt": {"type": "file", "content": b"only-s3archive"},
                },
            }
        )
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "PlaylistSyncBackend": "s3archive",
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
                    "s3archive": {
                        "Type": "rclone",
                        "Label": "S3 Archive",
                        "ShortLabel": "S",
                        "Root": "s3archive:",
                        "Capabilities": {"Readable": True, "Writable": True},
                    },
                },
            },
            rclone=rclone,
        )
        listing_cache = ListingCacheManager(ttl_seconds=60.0)
        folder_cache = FolderCacheManager(
            rclone,  # type: ignore[arg-type]
            workers=1,
            ttl_seconds=60.0,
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
            artifact_identity=ArtifactIdentityStore(persist_path=self.root / "id.json"),
        )
        server = TestServer(app)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.addCleanup(folder_cache.shutdown)
        return server, app, local_root, rclone

    def _get(self, url: str) -> tuple[int, bytes]:
        try:
            with urlopen(url, timeout=10) as resp:
                return resp.status, resp.read()
        except HTTPError as err:
            return err.code, err.read()

    def _post_form(self, url: str, fields: dict[str, str]) -> tuple[int, bytes]:
        req = Request(
            url,
            data=urlencode(fields).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, resp.read()
        except HTTPError as err:
            return err.code, err.read()

    def test_fourth_fictional_backend_extensibility_without_provider_branches(self) -> None:
        srv, app, _, rclone = self._build_four_backend_server()
        meta = app.public_backend_metadata()
        ids = [b["id"] for b in meta["backends"]]
        self.assertEqual(ids, ["local", "dropbox", "gdrive", "s3archive"])
        self.assertEqual(meta["playlist_sync_backend"], "s3archive")

        # Browse listing works on the fictional 4th backend
        status, body = self._get(f"{srv.base_url}/browse/endpoints/listing?backend=s3archive&path_schema=2")
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        names = {row.get("display_name") or row.get("rel_path") or row.get("path") for row in payload["rows"]}
        self.assertIn("archive-only.txt", names)
        self.assertIn("shared.txt", names)

        # Generalized sync works from s3archive -> gdrive with write gate
        plan = app.generalized_sync.build_single_file_plan("archive-only.txt", "s3archive", ["gdrive"])
        self.assertEqual(len(plan.operations), 1)
        app.generalized_sync.execute_operation(plan.operations[0].kind, plan.operations[0].to_dict())
        self.assertEqual(rclone.remotes["gdrive:"]["archive-only.txt"]["content"], b"only-s3archive")

        # Pinned read works on s3archive and detects version drift with 409
        res = resolve_read_source(app, ReadRequestContext(rel_path="archive-only.txt", requested_backend_id="s3archive", strict_source=True))
        self.assertEqual(res.resolved_backend_id, "s3archive")
        status_drift, _ = self._get(
            f"{srv.base_url}/file?path=archive-only.txt&backend=s3archive&pinned_backend=s3archive&pinned_version=wrong_ver&strict=1&path_schema=2"
        )
        self.assertEqual(status_drift, 409)

    def test_access_control_no_upload_no_server_delete_and_traversal_rejection(self) -> None:
        srv, _, local_root, _ = self._build_four_backend_server()
        base = srv.base_url

        # No /upload route
        st_up, _ = self._post_form(f"{base}/upload", {"path": "x.txt"})
        self.assertIn(st_up, (404, 405))

        # Unknown backend IDs fail closed with 400
        for route in (
            "/file?path=shared.txt&backend=evil&path_schema=2",
            "/browse/endpoints/listing?backend=evil&path_schema=2",
            "/photo-map/endpoints/cache?path=&backend=evil&path_schema=2",
        ):
            st, _ = self._get(f"{base}{route}")
            self.assertEqual(st, 400, f"Expected 400 for {route}, got {st}")

        # Path traversal & drive prefixes fail closed with 400 across read/write/browse routes
        for bad_path in ("../secret.txt", "a/../../secret.txt", "C:/Windows/win.ini", "..\\secret.txt"):
            q = urlencode({"path": bad_path, "backend": "local", "path_schema": "2"})
            st_f, _ = self._get(f"{base}/file?{q}")
            self.assertEqual(st_f, 400, f"Expected 400 on /file for {bad_path!r}, got {st_f}")
            st_l, _ = self._post_form(f"{base}/local-file?{q}&enable_to_local=1", {})
            self.assertEqual(st_l, 400, f"Expected 400 on /local-file for {bad_path!r}, got {st_l}")

        # /local-only-delete-bat only downloads a reviewable script; never deletes local files!
        st_bat, bat_bytes = self._get(f"{base}/local-only-delete-bat?path=&path_schema=2")
        self.assertIn(st_bat, (200, 400, 404))
        self.assertTrue((local_root / "local-only.txt").is_file())


if __name__ == "__main__":
    unittest.main()
