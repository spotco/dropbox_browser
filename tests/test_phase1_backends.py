"""Phase 1 tests: backend registry, config validation, multi-root read transport, pinning, isolation, and safety."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

from dropbox_browser.backends import (
    BackendConfigError,
    UnknownBackendError,
    build_backend_registry_from_config,
    build_legacy_backend_registry,
    validate_backend_id,
    validate_rclone_root,
)
from dropbox_browser.config import _merge_app_config_layers
from dropbox_browser.errors import BrowserError
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.rclone import RcloneClient
from dropbox_browser.read_resolver import ReadRequestContext
from dropbox_browser.services import DropboxBrowser
from dropbox_browser.thumbnails import build_thumbnail_cache_key
from dropbox_browser.video import (
    build_header_cache_key,
    build_internal_file_url,
    build_probe_cache_key,
    build_subtitle_cache_key,
)
from dropbox_browser.video_thumbnails import build_video_thumbnail_cache_key

try:
    from tests.app_test_support import AppTestCase
    from tests.support import (
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        remote_dir_item,
    )
except ImportError:
    from app_test_support import AppTestCase
    from support import (
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        remote_dir_item,
    )


def _file(name: str, size: int, *, mod_time: str = "2024-01-01T12:00:00Z", item_id: str = "") -> dict[str, object]:
    row: dict[str, object] = {
        "Name": name,
        "Path": name,
        "IsDir": False,
        "Size": size,
        "ModTime": mod_time,
    }
    if item_id:
        row["ID"] = item_id
    return row


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except HTTPError as err:
        with err:
            return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()


class Phase1BackendRegistryTests(AppTestCase):
    def test_legacy_config_adapts_to_default_dropbox_and_optional_local(self) -> None:
        local_root = self.create_local_root({"hello.txt": b"hi"})
        registry = build_backend_registry_from_config(
            {"DropboxFolder": str(local_root), "RCloneConfig": "C:/secret/rclone.conf"},
            cli_remote="dropbox:",
            cli_local_root=local_root,
        )
        self.assertEqual(registry.default_backend_id, "dropbox")
        self.assertEqual(registry.local_backend_id, "local")
        self.assertEqual(registry.playlist_sync_backend_id, "dropbox")
        self.assertEqual(registry.backend_ids, ("local", "dropbox"))

        public = registry.public_metadata()
        serialized = json.dumps(public)
        self.assertNotIn("rclone.conf", serialized)
        self.assertNotIn(str(local_root), serialized)
        self.assertNotIn("dropbox:", serialized)
        self.assertEqual(public["default_backend"], "dropbox")
        self.assertEqual([b["id"] for b in public["backends"]], ["local", "dropbox"])

    def test_multi_backend_config_supports_four_instances_and_layer_merge(self) -> None:
        local_root = self.create_local_root({})
        base = {
            "DefaultBackend": "dropbox",
            "Backends": {
                "local": {"Type": "local", "Label": "Local", "Root": str(local_root)},
                "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
            },
        }
        override = {
            "Backends": {
                "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:Media"},
                "archive": {
                    "Type": "rclone",
                    "Label": "Cold Archive",
                    "ShortLabel": "A",
                    "Root": "archive:vault",
                    "Capabilities": {"Writable": False, "HashAlgorithms": ["sha256"]},
                },
            },
        }
        merged = _merge_app_config_layers(base, override)
        registry = build_backend_registry_from_config(merged)
        self.assertEqual(registry.backend_ids, ("local", "dropbox", "gdrive", "archive"))
        self.assertEqual(registry.default_backend_id, "dropbox")
        self.assertEqual(registry.get("gdrive").root, "gdrive:Media")
        self.assertEqual(registry.get("archive").short_label, "A")
        self.assertFalse(registry.get("archive").capabilities.writable)
        self.assertEqual(registry.get("archive").capabilities.hash_algorithms, ("sha256",))
        self.assertTrue(registry.get("gdrive").capabilities.allows_duplicate_names)
        self.assertTrue(registry.get("gdrive").capabilities.skip_native_docs)
        self.assertTrue(registry.get("gdrive").capabilities.skip_shortcuts)

        public_json = json.dumps(registry.public_metadata())
        self.assertNotIn(str(local_root), public_json)
        self.assertNotIn("gdrive:Media", public_json)
        self.assertNotIn("archive:vault", public_json)

    def test_registry_validation_rejects_malformed_unknown_arbitrary_and_duplicate_inputs(self) -> None:
        for bad_id in ("", "Dropbox", "bad id", "gdrive:", "a/b", "../x", "a:b", "bad%20"):
            with self.assertRaises(BackendConfigError):
                validate_backend_id(bad_id)
        for bad_root in ("", "no_colon", "bad/name:", "gdrive:a/../b", "gdrive:a\\b"):
            with self.assertRaises(BackendConfigError):
                validate_rclone_root(bad_root)

        with self.assertRaises(BackendConfigError):
            build_backend_registry_from_config({
                "Backends": {"gdrive": {"Type": "s3", "Root": "s3:bucket"}},
            })
        with self.assertRaises(BackendConfigError):
            build_backend_registry_from_config({
                "DefaultBackend": "missing",
                "Backends": {"dropbox": {"Type": "rclone", "Root": "dropbox:"}},
            })
        with self.assertRaises(BackendConfigError):
            build_backend_registry_from_config({
                "Backends": {
                    "local": {"Type": "local", "Root": "./a"},
                    "local2": {"Type": "local", "Root": "./b"},
                },
            })

        reg = build_legacy_backend_registry(remote="dropbox:", local_root=None)
        with self.assertRaises(UnknownBackendError):
            reg.get("gdrive")
        with self.assertRaises(BackendConfigError):
            reg.get("gdrive:secret")


class Phase1MultiBackendReadTransportTests(AppTestCase):
    def _build_four_backend_app(
        self,
        *,
        local_files: dict[str, bytes] | None = None,
        rclone_responses: dict[str, list[SimulatedLsjsonResponse]],
        cat_data: dict[str, bytes],
    ) -> tuple[DropboxBrowser, SimulatedRclone, Path]:
        local_root = self.create_local_root(local_files or {})
        rclone = SimulatedRclone(rclone_responses, cat_data=cat_data)
        listing_cache = ListingCacheManager(ttl_seconds=1800)
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Label": "Local", "Root": str(local_root)},
                    "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                    "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:"},
                    "archive": {"Type": "rclone", "Label": "Archive", "Root": "archive:vault"},
                },
            },
            rclone=rclone,
        )
        app = DropboxBrowser(
            rclone,
            "dropbox:",
            local_root,
            listing_cache=listing_cache,
            backend_registry=registry,
        )
        return app, rclone, local_root

    def test_http_reads_head_range_download_and_distinct_same_size_bytes_across_four_backends(self) -> None:
        # Identical logical path + identical 16-byte size, distinct content on every backend!
        b_local = b"LOCAL___01234567"
        b_dropbox = b"DROPBOX_ABCDEFGH"
        b_gdrive = b"GDRIVE__ZYXWVUTS"
        b_archive = b"ARCHIVE_98765432"
        self.assertEqual({len(b_local), len(b_dropbox), len(b_gdrive), len(b_archive)}, {16})

        app, _, local_root = self._build_four_backend_app(
            local_files={"shared/report.txt": b_local},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[remote_dir_item("shared")])],
                "dropbox:shared": [SimulatedLsjsonResponse(items=[_file("report.txt", 16, item_id="dbx-1")])],
                "gdrive:": [SimulatedLsjsonResponse(items=[remote_dir_item("shared")])],
                "gdrive:shared": [SimulatedLsjsonResponse(items=[_file("report.txt", 16, item_id="gd-1")])],
                "archive:vault": [SimulatedLsjsonResponse(items=[remote_dir_item("shared")])],
                "archive:vault/shared": [SimulatedLsjsonResponse(items=[_file("report.txt", 16, item_id="arc-1")])],
            },
            cat_data={
                "dropbox:shared/report.txt": b_dropbox,
                "gdrive:shared/report.txt": b_gdrive,
                "archive:vault/shared/report.txt": b_archive,
            },
        )
        with TestServer(app) as server:
            # Public metadata endpoint leaks no local_root or raw remote targets.
            meta_status, _, meta_body = _http_request(f"{server.base_url}/browse/endpoints/backends")
            self.assertEqual(meta_status, HTTPStatus.OK)
            meta = json.loads(meta_body.decode("utf-8"))
            self.assertEqual([b["id"] for b in meta["backends"]], ["local", "dropbox", "gdrive", "archive"])
            self.assertNotIn(str(local_root), meta_body.decode("utf-8"))
            self.assertNotIn("archive:vault", meta_body.decode("utf-8"))

            versions: dict[str, str] = {}
            for backend_id, expected_bytes in (
                ("local", b_local),
                ("dropbox", b_dropbox),
                ("gdrive", b_gdrive),
                ("archive", b_archive),
            ):
                # GET /file
                status, headers, body = _http_request(
                    f"{server.base_url}/file?backend={backend_id}&path=shared/report.txt&path_schema=2"
                )
                self.assertEqual(status, HTTPStatus.OK)
                self.assertEqual(body, expected_bytes)
                self.assertEqual(headers["x-requested-backend"], backend_id)
                self.assertEqual(headers["x-resolved-backend"], backend_id)
                self.assertNotIn("x-source-fallback", headers)
                versions[backend_id] = headers["x-source-version"]

                # HEAD /file
                h_status, h_headers, h_body = _http_request(
                    f"{server.base_url}/file?backend={backend_id}&path=shared/report.txt&path_schema=2",
                    method="HEAD",
                )
                self.assertEqual(h_status, HTTPStatus.OK)
                self.assertEqual(h_body, b"")
                self.assertEqual(h_headers["content-length"], "16")
                self.assertEqual(h_headers["accept-ranges"], "bytes")
                self.assertEqual(h_headers["x-resolved-backend"], backend_id)

                # Byte range 206
                r_status, r_headers, r_body = _http_request(
                    f"{server.base_url}/file?backend={backend_id}&path=shared/report.txt&path_schema=2",
                    headers={"Range": "bytes=4-11"},
                )
                self.assertEqual(r_status, HTTPStatus.PARTIAL_CONTENT)
                self.assertEqual(r_body, expected_bytes[4:12])
                self.assertEqual(r_headers["content-range"], "bytes 4-11/16")

                # Unsatisfiable range 416
                bad_r_status, bad_r_headers, _ = _http_request(
                    f"{server.base_url}/file?backend={backend_id}&path=shared/report.txt&path_schema=2",
                    headers={"Range": "bytes=99-120"},
                )
                self.assertEqual(bad_r_status, HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.assertEqual(bad_r_headers["content-range"], "bytes */16")

                # Download disposition
                d_status, d_headers, d_body = _http_request(
                    f"{server.base_url}/download?backend={backend_id}&path=shared/report.txt&path_schema=2"
                )
                self.assertEqual(d_status, HTTPStatus.OK)
                self.assertEqual(d_body, expected_bytes)
                self.assertIn("attachment", d_headers["content-disposition"])

            # Distinct version fingerprints across all 4 backends despite identical path & size!
            self.assertEqual(len(set(versions.values())), 4)

    def test_local_only_fallback_no_cross_cloud_fallback_strict_and_error_distinction(self) -> None:
        app, _, _ = self._build_four_backend_app(
            local_files={
                "local-fallback.txt": b"from-local",
                "errored-with-local.txt": b"local-rescue",
            },
            rclone_responses={
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[_file("dropbox-only.txt", 7)]),
                ],
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[]),  # missing local-fallback.txt & dropbox-only.txt
                ],
                "archive:vault": [
                    SimulatedLsjsonResponse(returncode=1, stderr=b"archive offline"),
                ],
            },
            cat_data={
                "dropbox:dropbox-only.txt": b"dbxonly",
            },
        )
        with TestServer(app) as server:
            # 1. Missing on gdrive + present locally -> local fallback (non-strict)
            st, hdrs, body = _http_request(
                f"{server.base_url}/file?backend=gdrive&path=local-fallback.txt&path_schema=2"
            )
            self.assertEqual(st, HTTPStatus.OK)
            self.assertEqual(body, b"from-local")
            self.assertEqual(hdrs["x-requested-backend"], "gdrive")
            self.assertEqual(hdrs["x-resolved-backend"], "local")
            self.assertEqual(hdrs["x-source-fallback"], "1")

            # 2. Strict mode NEVER falls back to local
            st_strict, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&strict=1&path=local-fallback.txt&path_schema=2"
            )
            self.assertEqual(st_strict, HTTPStatus.NOT_FOUND)

            # 3. NO cross-cloud fallback: file exists only on dropbox, requested on gdrive -> 404
            st_cross, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&path=dropbox-only.txt&path_schema=2"
            )
            self.assertEqual(st_cross, HTTPStatus.NOT_FOUND)

            # 4. Primary errored (502) + local present (non-strict) -> local fallback
            st_err_fb, hdrs_fb, body_fb = _http_request(
                f"{server.base_url}/file?backend=archive&path=errored-with-local.txt&path_schema=2"
            )
            self.assertEqual(st_err_fb, HTTPStatus.OK)
            self.assertEqual(body_fb, b"local-rescue")
            self.assertEqual(hdrs_fb["x-resolved-backend"], "local")
            self.assertEqual(hdrs_fb["x-source-fallback"], "1")

            # 5. Primary errored (502) + NO local copy -> 502 (NEVER disguised as 404!)
            st_err_no_local, _, _ = _http_request(
                f"{server.base_url}/file?backend=archive&path=no-local-copy.txt&path_schema=2"
            )
            self.assertEqual(st_err_no_local, HTTPStatus.BAD_GATEWAY)

            # 6. Primary errored + strict=1 -> 502 even when local copy exists
            st_err_strict, _, _ = _http_request(
                f"{server.base_url}/file?backend=archive&strict=1&path=errored-with-local.txt&path_schema=2"
            )
            self.assertEqual(st_err_strict, HTTPStatus.BAD_GATEWAY)

    def test_ambiguous_duplicate_names_fail_closed_without_local_fallback(self) -> None:
        app, _, _ = self._build_four_backend_app(
            local_files={"dup.txt": b"local-dup"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[])],
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[
                        _file("dup.txt", 5, item_id="id-1"),
                        _file("dup.txt", 5, item_id="id-2"),
                    ]),
                ],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
            cat_data={},
        )
        with TestServer(app) as server:
            st, _, _ = _http_request(f"{server.base_url}/file?backend=gdrive&path=dup.txt&path_schema=2")
            self.assertEqual(st, HTTPStatus.CONFLICT)

    def test_pinned_reads_reject_version_drift_and_preview_and_loopback_urls_carry_pins(self) -> None:
        import html as _html
        import re as _re

        app, rclone, _ = self._build_four_backend_app(
            local_files={"pic.jpg": b"local-jpg-bytes", "local-fallback.jpg": b"LOCALJPEG!"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[])],
                "gdrive:": [
                    # 1st lsjson: /preview warms cache with g1
                    SimulatedLsjsonResponse(items=[_file("pic.jpg", 10, mod_time="2024-01-01T00:00:00Z", item_id="g1")]),
                    # 2nd lsjson: fetching actual preview download URL (pinned) revalidates live -> g1 matches
                    SimulatedLsjsonResponse(items=[_file("pic.jpg", 10, mod_time="2024-01-01T00:00:00Z", item_id="g1")]),
                    # 3rd lsjson: Phase 5A fetching preview poster URL (pinned) revalidates live -> g1 matches
                    SimulatedLsjsonResponse(items=[_file("pic.jpg", 10, mod_time="2024-01-01T00:00:00Z", item_id="g1")]),
                    # 4th lsjson: pinned range read revalidates live -> g1 matches
                    SimulatedLsjsonResponse(items=[_file("pic.jpg", 10, mod_time="2024-01-01T00:00:00Z", item_id="g1")]),
                    # 5th lsjson: remote mutated externally to g2 while listing cache is STILL warm -> 409 Conflict!
                    SimulatedLsjsonResponse(items=[_file("pic.jpg", 10, mod_time="2024-01-02T00:00:00Z", item_id="g2")]),
                ],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
            cat_data={"gdrive:pic.jpg": b"0123456789"},
        )
        with TestServer(app) as server:
            # Preview resolves & pins exact backend + version into HTML attributes and actual download/poster URLs
            p_st, _, p_body = _http_request(f"{server.base_url}/preview?backend=gdrive&path=pic.jpg&path_schema=2")
            self.assertEqual(p_st, HTTPStatus.OK)
            html_text = p_body.decode("utf-8")
            self.assertIn('data-preview-backend="gdrive"', html_text)
            self.assertIn('data-preview-pinned-backend="gdrive"', html_text)
            self.assertIn('data-preview-pinned-version="', html_text)

            dl_match = _re.search(r'<a[^>]+class="photo-map-preview-download"[^>]+href="([^"]+)"', html_text)
            poster_match = _re.search(r'<img[^>]+id="photo-map-preview-poster"[^>]+src="([^"]+)"', html_text)
            self.assertIsNotNone(dl_match)
            self.assertIsNotNone(poster_match)
            assert dl_match is not None and poster_match is not None
            dl_href = _html.unescape(dl_match.group(1))
            poster_src = _html.unescape(poster_match.group(1))
            self.assertIn("backend=gdrive", dl_href)
            self.assertIn("pinned_backend=gdrive", dl_href)
            self.assertIn("pinned_version=", dl_href)
            self.assertIn("strict=1", dl_href)

            # Actually fetch the generated download URL over HTTP -> returns exact gdrive bytes
            dl_st, dl_hdrs, dl_body = _http_request(f"{server.base_url}{dl_href}")
            self.assertEqual(dl_st, HTTPStatus.OK)
            self.assertEqual(dl_body, b"0123456789")
            self.assertEqual(dl_hdrs.get("x-resolved-backend"), "gdrive")

            # Phase 5A: generated gdrive poster URL resolves against gdrive (404 when thumbnailer disabled, never 501/dropbox)
            poster_st, _, _ = _http_request(f"{server.base_url}{poster_src}")
            self.assertEqual(poster_st, HTTPStatus.NOT_FOUND)

            # Read initial pinned version from warm cache (unpinned read does NOT trigger a new lsjson)
            lsjson_before_unpinned = len([c for c in rclone.calls if c["args"][0] == "lsjson" and c["target"] == "gdrive:"])
            st1, hdrs1, _ = _http_request(f"{server.base_url}/file?backend=gdrive&path=pic.jpg&path_schema=2")
            self.assertEqual(st1, HTTPStatus.OK)
            self.assertEqual(
                len([c for c in rclone.calls if c["args"][0] == "lsjson" and c["target"] == "gdrive:"]),
                lsjson_before_unpinned,
            )
            pinned_ver = hdrs1["x-source-version"]

            # Pinned range read with matching live version succeeds (206)
            st2, _, body2 = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=gdrive&pinned_version={pinned_ver}&path=pic.jpg&path_schema=2",
                headers={"Range": "bytes=0-3"},
            )
            self.assertEqual(st2, HTTPStatus.PARTIAL_CONTENT)
            self.assertEqual(body2, b"0123")

            # External mutation to g2 while listing cache is STILL warm (NO manual listing_cache.invalidate()!)
            # Live revalidation detects drift and returns 409 Conflict BEFORE opening rclone cat!
            cat_count_before_drift = len([c for c in rclone.calls if c["args"][0] == "cat"])
            st3, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=gdrive&pinned_version={pinned_ver}&path=pic.jpg&path_schema=2",
                headers={"Range": "bytes=4-9"},
            )
            self.assertEqual(st3, HTTPStatus.CONFLICT)
            self.assertEqual(len([c for c in rclone.calls if c["args"][0] == "cat"]), cat_count_before_drift)

            # Preview on local-fallback file pins pinned_backend=local and its actual download URL serves local bytes
            p_fb_st, _, p_fb_body = _http_request(
                f"{server.base_url}/preview?backend=gdrive&path=local-fallback.jpg&path_schema=2"
            )
            self.assertEqual(p_fb_st, HTTPStatus.OK)
            fb_html = p_fb_body.decode("utf-8")
            self.assertIn('data-preview-backend="gdrive"', fb_html)
            self.assertIn('data-preview-pinned-backend="local"', fb_html)
            fb_dl_match = _re.search(r'<a[^>]+class="photo-map-preview-download"[^>]+href="([^"]+)"', fb_html)
            self.assertIsNotNone(fb_dl_match)
            assert fb_dl_match is not None
            fb_dl_st, fb_dl_hdrs, fb_dl_body = _http_request(f"{server.base_url}{_html.unescape(fb_dl_match.group(1))}")
            self.assertEqual(fb_dl_st, HTTPStatus.OK)
            self.assertEqual(fb_dl_body, b"LOCALJPEG!")
            self.assertEqual(fb_dl_hdrs.get("x-resolved-backend"), "local")

            # Internal FFmpeg loopback URL builder carries pins
            loopback = build_internal_file_url(
                server.base_url,
                "pic.jpg",
                backend_id="gdrive",
                pinned_backend_id="gdrive",
                pinned_version=pinned_ver,
                video_session_id="sess123",
            )
            q = parse_qs(urlparse(loopback).query)
            self.assertEqual(q["backend"], ["gdrive"])
            self.assertEqual(q["pinned_backend"], ["gdrive"])
            self.assertEqual(q["pinned_version"], [pinned_ver])
            self.assertEqual(q["strict"], ["1"])
            self.assertEqual(q["video_session_id"], ["sess123"])

    def test_concurrent_clients_reading_identical_paths_on_different_backends_stay_isolated(self) -> None:
        payloads = {
            "local": b"L" * 2048,
            "dropbox": b"D" * 2048,
            "gdrive": b"G" * 2048,
            "archive": b"A" * 2048,
        }
        app, _, _ = self._build_four_backend_app(
            local_files={"same.bin": payloads["local"]},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[_file("same.bin", 2048, item_id="d1")])],
                "gdrive:": [SimulatedLsjsonResponse(items=[_file("same.bin", 2048, item_id="g1")])],
                "archive:vault": [SimulatedLsjsonResponse(items=[_file("same.bin", 2048, item_id="a1")])],
            },
            cat_data={
                "dropbox:same.bin": payloads["dropbox"],
                "gdrive:same.bin": payloads["gdrive"],
                "archive:vault/same.bin": payloads["archive"],
            },
        )
        with TestServer(app) as server:
            def _fetch(backend_id: str) -> tuple[str, int, str, bytes]:
                st, hdrs, body = _http_request(
                    f"{server.base_url}/file?backend={backend_id}&path=same.bin&path_schema=2"
                )
                return backend_id, st, hdrs.get("x-resolved-backend", ""), body

            tasks = ["local", "dropbox", "gdrive", "archive"] * 6
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(_fetch, tasks))
            for backend_id, st, resolved_id, body in results:
                self.assertEqual(st, HTTPStatus.OK)
                self.assertEqual(resolved_id, backend_id)
                self.assertEqual(body, payloads[backend_id])

    def test_cache_keys_isolate_identical_path_and_size_across_backends(self) -> None:
        scope_dbx = "dropbox:fp1111"
        scope_gd = "gdrive:fp2222"
        self.assertNotEqual(
            build_probe_cache_key("v.mp4", file_size=100, backend_scope=scope_dbx),
            build_probe_cache_key("v.mp4", file_size=100, backend_scope=scope_gd),
        )
        self.assertNotEqual(
            build_header_cache_key("v.mp4", 100, backend_scope=scope_dbx),
            build_header_cache_key("v.mp4", 100, backend_scope=scope_gd),
        )
        self.assertNotEqual(
            build_subtitle_cache_key(rel_path="v.mp4", subtitle_stream_index=2, file_size=100, backend_scope=scope_dbx),
            build_subtitle_cache_key(rel_path="v.mp4", subtitle_stream_index=2, file_size=100, backend_scope=scope_gd),
        )
        self.assertNotEqual(
            build_thumbnail_cache_key(
                source="remote", rel_path="p.jpg", size_bytes=100, modified_time=1.0, thumbnail_size=64, backend_scope=scope_dbx
            ),
            build_thumbnail_cache_key(
                source="remote", rel_path="p.jpg", size_bytes=100, modified_time=1.0, thumbnail_size=64, backend_scope=scope_gd
            ),
        )
        self.assertNotEqual(
            build_video_thumbnail_cache_key(
                source="remote", rel_path="v.mp4", size_bytes=100, modified_time=1.0, thumbnail_size=256, backend_scope=scope_dbx
            ),
            build_video_thumbnail_cache_key(
                source="remote", rel_path="v.mp4", size_bytes=100, modified_time=1.0, thumbnail_size=256, backend_scope=scope_gd
            ),
        )

    def test_unsupported_nondefault_operations_fail_explicitly_and_never_target_default(self) -> None:
        app, rclone, _ = self._build_four_backend_app(
            local_files={"a.txt": b"aaa"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[])],
                "gdrive:": [SimulatedLsjsonResponse(items=[])],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
            cat_data={},
        )
        with TestServer(app) as server:
            # Phase 3 unlocked GET /?backend=<id> client shell (zero rclone I/O on shell render)
            st_page, _, page_body = _http_request(f"{server.base_url}/?backend=gdrive")
            self.assertEqual(st_page, HTTPStatus.OK)
            self.assertIn('data-active-backend="gdrive"', page_body.decode("utf-8"))

            # Phase 5A unlocked search and thumbnails on non-default backends (never targeting dropbox)
            st_search, _, _ = _http_request(f"{server.base_url}/browse/endpoints/search?backend=gdrive&q=a")
            self.assertEqual(st_search, HTTPStatus.OK)
            st_thumb, _, _ = _http_request(f"{server.base_url}/thumbnail?backend=gdrive&path=a.jpg")
            self.assertEqual(st_thumb, HTTPStatus.NOT_FOUND)

            # POST /sync and /sync-batch-plan with non-default backend fail explicitly (501), zero writes!
            for post_path, body in (
                ("/sync", b"backend=gdrive&path=a.txt&direction=local_to_dropbox&enable_write_dropbox=1"),
                ("/sync-batch-plan", b"backend=gdrive&path=&action=local_to_dropbox_all&recursive=0&enable_write_dropbox=1"),
            ):
                st, _, _ = _http_request(
                    f"{server.base_url}{post_path}",
                    method="POST",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    data=body,
                )
                self.assertEqual(st, HTTPStatus.NOT_IMPLEMENTED, post_path)

            # Unknown backend ID or raw remote target fails with 400 everywhere
            for bad_path in (
                "/file?backend=unknown&path=a.txt",
                "/file?backend=gdrive:secret&path=a.txt",
                "/browse/endpoints/listing?backend=unknown",
                "/file?backend=gdrive&path=../secret.txt",
            ):
                st, _, _ = _http_request(f"{server.base_url}{bad_path}")
                self.assertEqual(st, HTTPStatus.BAD_REQUEST, bad_path)

        # Zero rclone write or read calls leaked to default dropbox!
        self.assertEqual([c for c in rclone.calls if c["target"].startswith("dropbox:")], [])

    def test_multi_root_fake_rclone_subprocess_reads_from_both_cloud_roots(self) -> None:
        fixture_dir = Path(self.temp_dir.name) / "multi-fake"
        fixture_dir.mkdir(parents=True, exist_ok=True)
        fixture_path = fixture_dir / "fixture.json"
        state_path = fixture_dir / "state.json"
        fixture_path.write_text(
            json.dumps({
                "remotes": {
                    "dropbox:": {
                        "entries": [
                            {"path": "notes/same.txt", "type": "file", "content": "FROM-DROPBOX"},
                        ],
                    },
                    "gdrive:": {
                        "entries": [
                            {"path": "notes/same.txt", "type": "file", "content": "FROM-GDRIVE!"},
                        ],
                    },
                },
            }),
            encoding="utf-8",
        )
        fake_rclone_cmd = Path(__file__).resolve().parent / ("fake_rclone.cmd" if sys.platform == "win32" else "fake_rclone.py")
        old_env = {
            k: os.environ.get(k)
            for k in ("DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE", "DROPBOX_BROWSER_FAKE_RCLONE_STATE")
        }
        os.environ["DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE"] = str(fixture_path)
        os.environ["DROPBOX_BROWSER_FAKE_RCLONE_STATE"] = str(state_path)
        try:
            rclone = RcloneClient(str(fake_rclone_cmd), None, log_commands=False)
            registry = build_backend_registry_from_config(
                {
                    "DefaultBackend": "dropbox",
                    "Backends": {
                        "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                        "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:"},
                    },
                },
                rclone=rclone,
            )
            app = DropboxBrowser(rclone, "dropbox:", None, listing_cache=ListingCacheManager(60), backend_registry=registry)
            with TestServer(app) as server:
                st_d, hdrs_d, body_d = _http_request(
                    f"{server.base_url}/file?backend=dropbox&path=notes/same.txt&path_schema=2"
                )
                st_g, hdrs_g, body_g = _http_request(
                    f"{server.base_url}/file?backend=gdrive&path=notes/same.txt&path_schema=2"
                )
                self.assertEqual(st_d, HTTPStatus.OK)
                self.assertEqual(body_d, b"FROM-DROPBOX")
                self.assertEqual(hdrs_d["x-resolved-backend"], "dropbox")
                self.assertEqual(st_g, HTTPStatus.OK)
                self.assertEqual(body_g, b"FROM-GDRIVE!")
                self.assertEqual(hdrs_g["x-resolved-backend"], "gdrive")
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_unreadable_capability_cross_cloud_pin_conflicts_repeated_params_and_photo_map_json_backend(self) -> None:
        local_root = self.create_local_root({"a.txt": b"local-a"})
        rclone = SimulatedRclone(
            {
                "dropbox:": [SimulatedLsjsonResponse(items=[_file("a.txt", 7)])],
                "gdrive:": [SimulatedLsjsonResponse(items=[_file("a.txt", 7)])],
                "locked:": [SimulatedLsjsonResponse(items=[_file("a.txt", 7)])],
            },
            cat_data={"dropbox:a.txt": b"dbx-aaa", "gdrive:a.txt": b"gd-aaaa", "locked:a.txt": b"lck-aaa"},
        )
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root)},
                    "dropbox": {"Type": "rclone", "Root": "dropbox:"},
                    "gdrive": {"Type": "rclone", "Root": "gdrive:"},
                    "locked": {"Type": "rclone", "Root": "locked:", "Capabilities": {"Readable": False}},
                },
            },
            rclone=rclone,
        )
        app = DropboxBrowser(rclone, "dropbox:", local_root, listing_cache=ListingCacheManager(60), backend_registry=registry)
        with TestServer(app) as server:
            # Readable: false -> 403 both directly and with pinned_backend
            st1, _, _ = _http_request(f"{server.base_url}/file?backend=locked&path=a.txt&path_schema=2")
            self.assertEqual(st1, HTTPStatus.FORBIDDEN)
            st2, _, _ = _http_request(f"{server.base_url}/file?pinned_backend=locked&path=a.txt&path_schema=2")
            self.assertEqual(st2, HTTPStatus.FORBIDDEN)

            # Cross-cloud pin backend=gdrive&pinned_backend=dropbox -> 400
            st3, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=dropbox&path=a.txt&path_schema=2"
            )
            self.assertEqual(st3, HTTPStatus.BAD_REQUEST)

            # source=remote + backend=local -> 400 (both /file and /preview)
            st4, _, _ = _http_request(f"{server.base_url}/file?backend=local&source=remote&path=a.txt&path_schema=2")
            self.assertEqual(st4, HTTPStatus.BAD_REQUEST)
            st5, _, _ = _http_request(f"{server.base_url}/preview?backend=unknown&path=pic.jpg")
            self.assertEqual(st5, HTTPStatus.BAD_REQUEST)
            st6, _, _ = _http_request(f"{server.base_url}/preview?backend=local&source=remote&path=pic.jpg&path_schema=2")
            self.assertEqual(st6, HTTPStatus.BAD_REQUEST)

            # Repeated pinned_backend / pinned_version / strict -> 400
            for bad in (
                "/file?pinned_backend=gdrive&pinned_backend=dropbox&path=a.txt&path_schema=2",
                "/file?backend=gdrive&pinned_version=1&pinned_version=2&path=a.txt&path_schema=2",
                "/file?backend=gdrive&strict=1&strict=0&path=a.txt&path_schema=2",
            ):
                st, _, _ = _http_request(f"{server.base_url}{bad}")
                self.assertEqual(st, HTTPStatus.BAD_REQUEST, bad)

            # POST /photo-map/endpoints/cache validates JSON "backend" (400 unknown, 501 non-default)
            pm_400, _, _ = _http_request(
                f"{server.base_url}/photo-map/endpoints/cache",
                method="POST",
                headers={"Content-Type": "application/json"},
                data=json.dumps({"backend": "bogus", "path": "", "entries": []}).encode("utf-8"),
            )
            self.assertEqual(pm_400, HTTPStatus.BAD_REQUEST)
            # Phase 5A: POST /photo-map/endpoints/cache accepts gdrive backend and validates non-empty entries (400)
            pm_400_empty, _, _ = _http_request(
                f"{server.base_url}/photo-map/endpoints/cache",
                method="POST",
                headers={"Content-Type": "application/json"},
                data=json.dumps({"backend": "gdrive", "path": "", "entries": []}).encode("utf-8"),
            )
            self.assertEqual(pm_400_empty, HTTPStatus.BAD_REQUEST)

    def test_distinct_adapter_rclone_client_receives_finish_cat_and_cli_preserves_configured_local_root(self) -> None:
        local_root = self.create_local_root({"x.txt": b"local"})
        other_local = Path(self.temp_dir.name) / "cli-default-local"
        other_local.mkdir(parents=True, exist_ok=True)
        # When cli_local_root_explicit=False, configured Backends["local"]["Root"] MUST win over DropboxFolder!
        reg_cfg = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root)},
                    "dropbox": {"Type": "rclone", "Root": "dropbox:"},
                },
            },
            cli_local_root=other_local,
            cli_local_root_explicit=False,
        )
        assert reg_cfg.local_backend is not None
        self.assertEqual(reg_cfg.local_backend.root_path, local_root.resolve())

        # Per-adapter distinct RcloneClient gets finish_cat called on its own client.
        default_rc = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[])]})
        gdrive_rc = SimulatedRclone(
            {"gdrive:": [SimulatedLsjsonResponse(items=[_file("g.txt", 4)])]},
            cat_data={"gdrive:g.txt": b"GDRV"},
        )
        finish_calls: list[str] = []
        orig_finish = gdrive_rc.finish_cat

        def _track_finish(proc, stream_error=None):
            finish_calls.append("gdrive")
            return orig_finish(proc, stream_error)

        gdrive_rc.finish_cat = _track_finish  # type: ignore[method-assign]
        from dropbox_browser.backends import BackendConfig, BackendCapabilities, BackendRegistry, RcloneBackendAdapter

        reg = BackendRegistry(
            (
                RcloneBackendAdapter(
                    BackendConfig("dropbox", "rclone", "Dropbox", "D", "dropbox:", BackendCapabilities(), "fp-d"),
                    rclone=default_rc,
                ),
                RcloneBackendAdapter(
                    BackendConfig("gdrive", "rclone", "GDrive", "G", "gdrive:", BackendCapabilities(), "fp-g"),
                    rclone=gdrive_rc,
                ),
            ),
            default_backend_id="dropbox",
        )
        app = DropboxBrowser(default_rc, "dropbox:", None, listing_cache=ListingCacheManager(60), backend_registry=reg)
        with TestServer(app) as server:
            st, _, body = _http_request(f"{server.base_url}/file?backend=gdrive&path=g.txt&path_schema=2")
            self.assertEqual(st, HTTPStatus.OK)
            self.assertEqual(body, b"GDRV")
        self.assertEqual(finish_calls, ["gdrive"])

    def test_cloud_to_local_fallback_preserves_exact_sibling_reservation(self) -> None:
        # Remote gdrive has BOTH "Album: Live" (empty dir) and "Album_ Live" (dir).
        # Local has only "Album_ Live/track.txt". Requesting "Album: Live/track.txt" on gdrive
        # must NOT fall back to "Album_ Live/track.txt" because "Album_ Live" is reserved by its exact remote sibling!
        local_root = self.create_local_root({"Album_ Live/track.txt": b"wrong-album"})
        app, _, _ = self._build_four_backend_app(
            local_files={"Album_ Live/track.txt": b"wrong-album"},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[])],
                "gdrive:": [SimulatedLsjsonResponse(items=[remote_dir_item("Album: Live"), remote_dir_item("Album_ Live")])],
                "gdrive:Album: Live": [SimulatedLsjsonResponse(items=[])],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
            cat_data={},
        )
        with TestServer(app) as server:
            st, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&path=Album:%20Live/track.txt&path_schema=2"
            )
            self.assertEqual(st, HTTPStatus.NOT_FOUND)

    def test_boolean_capability_string_and_single_letter_remote_rejected(self) -> None:
        with self.assertRaises(BackendConfigError):
            validate_rclone_root("c:")
        with self.assertRaises(BackendConfigError):
            build_backend_registry_from_config({
                "Backends": {
                    "dropbox": {
                        "Type": "rclone",
                        "Root": "dropbox:",
                        "Capabilities": {"Writable": "false"},
                    },
                },
            })

    def test_pinned_live_revalidation_preserves_warm_cache_and_rejects_drift_without_invalidation(self) -> None:
        app, rclone, _ = self._build_four_backend_app(
            local_files={},
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[])],
                "gdrive:": [
                    SimulatedLsjsonResponse(items=[_file("doc.bin", 8, mod_time="2024-01-01T00:00:00Z", item_id="v1")]),
                    SimulatedLsjsonResponse(items=[_file("doc.bin", 8, mod_time="2024-01-02T00:00:00Z", item_id="v2")]),
                ],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
            cat_data={"gdrive:doc.bin": b"12345678"},
        )
        with TestServer(app) as server:
            # 1st unpinned read warms listing cache (1 lsjson)
            st1, h1, b1 = _http_request(f"{server.base_url}/file?backend=gdrive&path=doc.bin&path_schema=2")
            self.assertEqual(st1, HTTPStatus.OK)
            self.assertEqual(b1, b"12345678")
            v1 = h1["x-source-version"]
            self.assertEqual(len([c for c in rclone.calls if c["args"][0] == "lsjson" and c["target"] == "gdrive:"]), 1)

            # 2nd unpinned read hits warm listing cache (still 1 lsjson)
            st2, _, _ = _http_request(f"{server.base_url}/file?backend=gdrive&path=doc.bin&path_schema=2")
            self.assertEqual(st2, HTTPStatus.OK)
            self.assertEqual(len([c for c in rclone.calls if c["args"][0] == "lsjson" and c["target"] == "gdrive:"]), 1)

            # Pinned read bypasses warm cache (publish_cache=False), detects external v2 mutation -> 409 before cat
            cats_before = len([c for c in rclone.calls if c["args"][0] == "cat"])
            st3, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=gdrive&pinned_version={v1}&path=doc.bin&path_schema=2"
            )
            self.assertEqual(st3, HTTPStatus.CONFLICT)
            self.assertEqual(len([c for c in rclone.calls if c["args"][0] == "cat"]), cats_before)
            self.assertEqual(len([c for c in rclone.calls if c["args"][0] == "lsjson" and c["target"] == "gdrive:"]), 2)

            # Subsequent unpinned read still hits warm cache without a 3rd lsjson
            st4, _, _ = _http_request(f"{server.base_url}/file?backend=gdrive&path=doc.bin&path_schema=2")
            self.assertEqual(st4, HTTPStatus.OK)
            self.assertEqual(len([c for c in rclone.calls if c["args"][0] == "lsjson" and c["target"] == "gdrive:"]), 2)

    def test_explicit_backend_source_remote_strictness_nested_fallback_pin_and_missing_local_root(self) -> None:
        app, _, _ = self._build_four_backend_app(
            local_files={
                "local-only.txt": b"LOCAL-ONLY",
                "nested/Album_ Live/track.txt": b"WRONG-NESTED-ALBUM",
                "nested/SafeDir/ok.txt": b"SAFE-LOCAL-OK",
            },
            rclone_responses={
                "dropbox:": [SimulatedLsjsonResponse(items=[])],
                "gdrive:": [SimulatedLsjsonResponse(items=[remote_dir_item("nested")])],
                "gdrive:nested": [
                    SimulatedLsjsonResponse(
                        items=[remote_dir_item("Album: Live"), remote_dir_item("Album_ Live"), remote_dir_item("SafeDir")]
                    )
                ],
                "gdrive:nested/Album: Live": [SimulatedLsjsonResponse(items=[])],
                "gdrive:nested/SafeDir": [SimulatedLsjsonResponse(items=[])],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
            cat_data={},
        )
        with TestServer(app) as server:
            # Explicit backend + source=remote must NEVER fall back to local
            st_strict, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&source=remote&path=local-only.txt&path_schema=2"
            )
            self.assertEqual(st_strict, HTTPStatus.NOT_FOUND)

            # Conflicting source=local or source=remote on fallback pin -> 400
            st_bad_local, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=local&source=local&path=local-only.txt&path_schema=2"
            )
            self.assertEqual(st_bad_local, HTTPStatus.BAD_REQUEST)
            st_bad_remote, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=local&source=remote&path=local-only.txt&path_schema=2"
            )
            self.assertEqual(st_bad_remote, HTTPStatus.BAD_REQUEST)

            # Fallback pin on nested path enforces exact-first sibling reservation (rejects Album_ Live collision)
            st_nested_reserved, _, _ = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=local&path=nested/Album:%20Live/track.txt&path_schema=2"
            )
            self.assertEqual(st_nested_reserved, HTTPStatus.BAD_REQUEST)

            # Fallback pin on non-reserved nested local file succeeds
            st_nested_ok, hdrs_ok, body_ok = _http_request(
                f"{server.base_url}/file?backend=gdrive&pinned_backend=local&path=nested/SafeDir/ok.txt&path_schema=2"
            )
            self.assertEqual(st_nested_ok, HTTPStatus.OK)
            self.assertEqual(body_ok, b"SAFE-LOCAL-OK")
            self.assertEqual(hdrs_ok.get("x-resolved-backend"), "local")

        # Legacy ?source=local when local_root is None fails closed (400), never silently falls through to remote
        rc_only = SimulatedRclone(
            {"dropbox:": [SimulatedLsjsonResponse(items=[_file("a.txt", 3)])]},
            cat_data={"dropbox:a.txt": b"REM"},
        )
        app_no_local = DropboxBrowser(rc_only, "dropbox:", None, listing_cache=ListingCacheManager(60))
        with TestServer(app_no_local) as server:
            st_no_local, _, _ = _http_request(f"{server.base_url}/file?path=a.txt&source=local&path_schema=2")
            self.assertEqual(st_no_local, HTTPStatus.BAD_REQUEST)
            self.assertEqual(rc_only.calls, [])

    def test_local_default_backend_blocks_legacy_remote_routes_with_zero_rclone_io(self) -> None:
        local_root = self.create_local_root({"local.txt": b"ONLY-LOCAL", "pic.jpg": b"LOCALJPG"})
        rclone = SimulatedRclone({})
        registry = build_backend_registry_from_config(
            {
                "DefaultBackend": "local",
                "Backends": {
                    "local": {
                        "Type": "local",
                        "Root": str(local_root),
                        "DisplayName": "Local Only",
                    },
                },
            },
            rclone=rclone,
        )
        self.assertTrue(registry.default_backend.is_local)
        app = DropboxBrowser(
            rclone,
            "",
            local_root,
            listing_cache=ListingCacheManager(60),
            backend_registry=registry,
        )
        with TestServer(app) as server:
            # Allowed local/utility routes work
            st_file, hdrs_file, body_file = _http_request(f"{server.base_url}/file?path=local.txt&path_schema=2")
            self.assertEqual(st_file, HTTPStatus.OK)
            self.assertEqual(body_file, b"ONLY-LOCAL")
            self.assertEqual(hdrs_file.get("x-resolved-backend"), "local")

            st_prev, _, prev_body = _http_request(f"{server.base_url}/preview?path=pic.jpg&path_schema=2")
            self.assertEqual(st_prev, HTTPStatus.OK)
            self.assertIn('data-preview-pinned-backend="local"', prev_body.decode("utf-8"))

            st_meta, _, _ = _http_request(f"{server.base_url}/browse/endpoints/backends")
            self.assertEqual(st_meta, HTTPStatus.OK)

            st_logs, _, _ = _http_request(f"{server.base_url}/logs")
            self.assertEqual(st_logs, HTTPStatus.OK)

            st_clog, _, _ = _http_request(
                f"{server.base_url}/client-log",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=b"subsystem=browse&message=ping",
            )
            self.assertEqual(st_clog, HTTPStatus.OK)

            # Phase 2 unlocked local-default browse listing, folder-info, and refresh-cache with zero rclone I/O
            st_list, _, list_body = _http_request(f"{server.base_url}/browse/endpoints/listing?path=&path_schema=2")
            self.assertEqual(st_list, HTTPStatus.OK)
            list_payload = json.loads(list_body.decode("utf-8"))
            self.assertEqual(list_payload["selection"]["active_backend"], "local")
            st_fi, _, _ = _http_request(f"{server.base_url}/folder-info?paths=&path_schema=2")
            self.assertEqual(st_fi, HTTPStatus.OK)
            st_ref, _, _ = _http_request(
                f"{server.base_url}/refresh-cache",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=b"path=&path_schema=2",
            )
            self.assertEqual(st_ref, HTTPStatus.ACCEPTED)

            # Phase 3 unlocked local-default GET / and HEAD / client shell with ZERO rclone calls
            st_root_get, _, root_body = _http_request(f"{server.base_url}/")
            self.assertEqual(st_root_get, HTTPStatus.OK)
            self.assertIn('data-active-backend="local"', root_body.decode("utf-8"))
            st_root_head, _, _ = _http_request(f"{server.base_url}/", method="HEAD")
            self.assertEqual(st_root_head, HTTPStatus.OK)

            # Phase 5A: local default supports search, Photo Map cache, thumbnails, and video sessions with ZERO rclone calls
            st_search_local, _, _ = _http_request(f"{server.base_url}/browse/endpoints/search?q=local&path=&path_schema=2")
            self.assertEqual(st_search_local, HTTPStatus.OK)
            st_pm_local, _, _ = _http_request(f"{server.base_url}/photo-map/endpoints/cache?path=&path_schema=2")
            self.assertEqual(st_pm_local, HTTPStatus.OK)

            # Legacy remote-only sync routes still return 501 under local default with ZERO rclone calls
            for method, url, data, hdrs in [
                (
                    "POST",
                    "/sync",
                    b"path=local.txt&path_schema=2&kind=file&direction=local_to_dropbox&enable_write_dropbox=1",
                    {"Content-Type": "application/x-www-form-urlencoded"},
                ),
                (
                    "POST",
                    "/sync-batch-plan",
                    b"path=&path_schema=2&action=local_to_dropbox_all&enable_write_dropbox=1",
                    {"Content-Type": "application/x-www-form-urlencoded"},
                ),
            ]:
                st, _, _ = _http_request(f"{server.base_url}{url}", method=method, data=data, headers=hdrs)
                self.assertEqual(st, HTTPStatus.NOT_IMPLEMENTED, f"{method} {url} should return 501 under local default")

        self.assertEqual(rclone.calls, [])

    def test_locked_default_backend_enforces_readable_and_writable_capabilities_on_legacy_routes(self) -> None:
        local_root = self.create_local_root({"a.txt": b"LOCAL-A", "pic.jpg": b"LOCALJPG"})

        # Case A: Default dropbox Readable=False -> all legacy GET/HEAD/POST return 403 with zero rclone I/O
        rclone_a = SimulatedRclone(
            {"dropbox:": [SimulatedLsjsonResponse(items=[_file("a.txt", 5), _file("pic.jpg", 5)])]},
            cat_data={"dropbox:a.txt": b"CLOUD"},
        )
        reg_a = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root)},
                    "dropbox": {
                        "Type": "rclone",
                        "Root": "dropbox:",
                        "Capabilities": {"Readable": False, "Writable": True},
                    },
                },
            },
            rclone=rclone_a,
        )
        app_a = DropboxBrowser(rclone_a, "dropbox:", local_root, listing_cache=ListingCacheManager(60), backend_registry=reg_a)
        with TestServer(app_a) as server:
            for method, url, data, hdrs in [
                ("GET", "/", None, None),
                ("HEAD", "/", None, None),
                ("GET", "/browse/endpoints/listing?path=&path_schema=2", None, None),
                ("GET", "/browse/endpoints/search?q=a&path=&path_schema=2", None, None),
                ("GET", "/folder-info?paths=&path_schema=2", None, None),
                ("GET", "/thumbnail?path=pic.jpg&path_schema=2", None, None),
                ("HEAD", "/thumbnail?path=pic.jpg&path_schema=2", None, None),
                ("GET", "/preview?path=pic.jpg&path_schema=2", None, None),
                ("GET", "/file?path=a.txt&path_schema=2", None, None),
                ("HEAD", "/file?path=a.txt&path_schema=2", None, None),
                ("GET", "/photo-map/endpoints/cache?path=&path_schema=2", None, None),
                (
                    "POST",
                    "/photo-map/endpoints/cache",
                    json.dumps({"path": "", "entries": []}).encode("utf-8"),
                    {"Content-Type": "application/json"},
                ),
                (
                    "POST",
                    "/sync",
                    b"path=a.txt&path_schema=2&kind=file&direction=dropbox_to_local&enable_to_local=1",
                    {"Content-Type": "application/x-www-form-urlencoded"},
                ),
                (
                    "POST",
                    "/sync-batch-plan",
                    b"path=&path_schema=2&action=dropbox_only_to_local_all&enable_to_local=1",
                    {"Content-Type": "application/x-www-form-urlencoded"},
                ),
            ]:
                st, _, _ = _http_request(f"{server.base_url}{url}", method=method, data=data, headers=hdrs)
                self.assertEqual(st, HTTPStatus.FORBIDDEN, f"{method} {url} should return 403 when default is unreadable")
        self.assertEqual(rclone_a.calls, [])

        # Case B: Default dropbox Readable=True, Writable=False -> local_to_dropbox sync & batch-plan return 403
        rclone_b = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[_file("a.txt", 5)])]})
        reg_b = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root)},
                    "dropbox": {
                        "Type": "rclone",
                        "Root": "dropbox:",
                        "Capabilities": {"Readable": True, "Writable": False},
                    },
                },
            },
            rclone=rclone_b,
        )
        app_b = DropboxBrowser(rclone_b, "dropbox:", local_root, listing_cache=ListingCacheManager(60), backend_registry=reg_b)
        with TestServer(app_b) as server:
            st_sync_w, _, _ = _http_request(
                f"{server.base_url}/sync",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=b"path=a.txt&path_schema=2&kind=file&direction=local_to_dropbox&enable_write_dropbox=1",
            )
            self.assertEqual(st_sync_w, HTTPStatus.FORBIDDEN)
            st_plan_w, _, _ = _http_request(
                f"{server.base_url}/sync-batch-plan",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=b"path=&path_schema=2&action=local_to_dropbox_all&enable_write_dropbox=1",
            )
            self.assertEqual(st_plan_w, HTTPStatus.FORBIDDEN)

        # Case C: Local Writable=False -> POST /local-file and dropbox_to_local sync/batch-plan return 403
        rclone_c = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[_file("a.txt", 5)])]})
        reg_c = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {
                        "Type": "local",
                        "Root": str(local_root),
                        "Capabilities": {"Readable": True, "Writable": False},
                    },
                    "dropbox": {
                        "Type": "rclone",
                        "Root": "dropbox:",
                        "Capabilities": {"Readable": True, "Writable": True},
                    },
                },
            },
            rclone=rclone_c,
        )
        app_c = DropboxBrowser(rclone_c, "dropbox:", local_root, listing_cache=ListingCacheManager(60), backend_registry=reg_c)
        with TestServer(app_c) as server:
            st_lf, _, _ = _http_request(
                f"{server.base_url}/local-file?path=blocked.txt&path_schema=2&enable_write_dropbox=1",
                method="POST",
                data=b"SHOULD-NOT-WRITE",
            )
            self.assertEqual(st_lf, HTTPStatus.FORBIDDEN)
            self.assertFalse((local_root / "blocked.txt").exists())

            st_dl_sync, _, _ = _http_request(
                f"{server.base_url}/sync",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=b"path=a.txt&path_schema=2&kind=file&direction=dropbox_to_local&enable_to_local=1",
            )
            self.assertEqual(st_dl_sync, HTTPStatus.FORBIDDEN)

            st_dl_plan, _, _ = _http_request(
                f"{server.base_url}/sync-batch-plan",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=b"path=&path_schema=2&action=dropbox_only_to_local_all&enable_to_local=1",
            )
            self.assertEqual(st_dl_plan, HTTPStatus.FORBIDDEN)

    def test_preview_poster_and_video_session_enforce_pinned_identity(self) -> None:
        import html as _html
        import re as _re

        app, _, _ = self._build_four_backend_app(
            local_files={"clip.mp4": b"LOCALMP4"},
            rclone_responses={
                "dropbox:": [
                    # 1st lsjson: /preview warms cache with d1
                    SimulatedLsjsonResponse(items=[_file("clip.mp4", 10, mod_time="2024-01-01T00:00:00Z", item_id="d1")]),
                    # 2nd lsjson: remote mutated to d2 -> pinned video session and poster MUST reject with 409!
                    SimulatedLsjsonResponse(items=[_file("clip.mp4", 10, mod_time="2024-01-02T00:00:00Z", item_id="d2")]),
                    SimulatedLsjsonResponse(items=[_file("clip.mp4", 10, mod_time="2024-01-02T00:00:00Z", item_id="d2")]),
                ],
                "gdrive:": [SimulatedLsjsonResponse(items=[])],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
            cat_data={"dropbox:clip.mp4": b"0123456789"},
        )
        with TestServer(app) as server:
            # Video preview poster URL carries backend, pinned_backend, pinned_version, and strict=1
            p_st, _, p_body = _http_request(f"{server.base_url}/preview?backend=dropbox&path=clip.mp4&path_schema=2")
            self.assertEqual(p_st, HTTPStatus.OK)
            html_text = p_body.decode("utf-8")
            poster_match = _re.search(r'<img[^>]+id="photo-map-preview-poster"[^>]+src="([^"]+)"', html_text)
            self.assertIsNotNone(poster_match)
            assert poster_match is not None
            poster_src = _html.unescape(poster_match.group(1))
            pq = parse_qs(urlparse(poster_src).query)
            self.assertEqual(pq.get("backend"), ["dropbox"])
            self.assertEqual(pq.get("pinned_backend"), ["dropbox"])
            self.assertEqual(pq.get("strict"), ["1"])
            self.assertTrue(pq.get("pinned_version"))
            stale_ver = pq["pinned_version"][0]

            # Phase 5A: conflicting source=remote + pinned_backend=local rejects with 400 (never silently serves default remote)
            st_local_pin, _, _ = _http_request(
                f"{server.base_url}/video/endpoints/session",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=f"path=clip.mp4&path_schema=2&source=remote&backend=dropbox&pinned_backend=local&pinned_version={stale_ver}".encode("utf-8"),
            )
            self.assertEqual(st_local_pin, HTTPStatus.BAD_REQUEST)

            # POST /video/endpoints/session with drifted pinned_version on default dropbox -> 409 Conflict
            st_drift_sess, _, _ = _http_request(
                f"{server.base_url}/video/endpoints/session",
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=f"path=clip.mp4&path_schema=2&source=remote&backend=dropbox&pinned_backend=dropbox&pinned_version={stale_ver}".encode("utf-8"),
            )
            self.assertEqual(st_drift_sess, HTTPStatus.CONFLICT)

            # Fetching the generated video poster URL after remote drift -> 409 Conflict
            st_drift_poster, _, _ = _http_request(f"{server.base_url}{poster_src}")
            self.assertEqual(st_drift_poster, HTTPStatus.CONFLICT)

            # Conflicting backend=dropbox&source=local on thumbnail routes -> 400 Bad Request
            st_thumb_conflict, _, _ = _http_request(
                f"{server.base_url}/thumbnail?backend=dropbox&source=local&path=clip.mp4&path_schema=2"
            )
            self.assertEqual(st_thumb_conflict, HTTPStatus.BAD_REQUEST)
            st_vthumb_conflict, _, _ = _http_request(
                f"{server.base_url}/video/endpoints/thumbnail?backend=dropbox&source=local&path=clip.mp4&path_schema=2"
            )
            self.assertEqual(st_vthumb_conflict, HTTPStatus.BAD_REQUEST)

    def test_pinned_hls_session_propagates_pin_into_ffmpeg_input_and_rejects_drift_with_warm_cache(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch
        from dropbox_browser.video import HLS_INIT_SEGMENT_NAME, HLS_PLAYLIST_NAME, video_session_manager

        app, rclone, _ = self._build_four_backend_app(
            local_files={},
            rclone_responses={
                "dropbox:": [
                    # 1st lsjson: initial unpinned read warms ListingCache with d1
                    SimulatedLsjsonResponse(items=[_file("clip.mp4", 10, mod_time="2024-01-01T00:00:00Z", item_id="d1")]),
                    # 2nd lsjson: POST /video/endpoints/session live-revalidates d1
                    SimulatedLsjsonResponse(items=[_file("clip.mp4", 10, mod_time="2024-01-01T00:00:00Z", item_id="d1")]),
                    # 3rd lsjson: non-tagged pinned read after external mutation d1 -> d2 while ListingCache is STILL warm -> 409 before cat!
                    SimulatedLsjsonResponse(items=[_file("clip.mp4", 10, mod_time="2024-01-02T00:00:00Z", item_id="d2")]),
                ],
                "gdrive:": [SimulatedLsjsonResponse(items=[])],
                "archive:vault": [SimulatedLsjsonResponse(items=[])],
            },
            cat_data={"dropbox:clip.mp4": b"0123456789"},
        )
        fake_ffmpeg = Path(self.temp_dir.name) / "fake_ffmpeg.exe"
        fake_ffmpeg.write_bytes(b"")
        app.video_tools_config = SimpleNamespace(
            ffmpeg_exe=fake_ffmpeg,
            ffprobe_exe=None,
            max_concurrent_sessions=4,
            ffmpeg_read_rate=0.0,
            ffmpeg_initial_burst_seconds=0.0,
            ffmpeg_catchup_read_rate=0.0,
            ffmpeg_threads=0,
            ffmpeg_filter_threads=0,
            ffmpeg_process_priority="below_normal",
        )
        captured_commands: list[list[str]] = []

        class _FakeProc:
            pid = 42424

            def poll(self):
                return None

            def terminate(self):
                return None

            def kill(self):
                return None

            def wait(self, timeout=None):
                return 0

            stderr = None

        def _fake_popen(command, *args, **kwargs):
            captured_commands.append(list(command))
            cwd = Path(kwargs["cwd"])
            (cwd / HLS_INIT_SEGMENT_NAME).write_bytes(b"INITMP4")
            for idx in range(3):
                (cwd / f"seg{idx}.m4s").write_bytes(f"SEG{idx}".encode("ascii"))
            (cwd / HLS_PLAYLIST_NAME).write_text(
                f'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-MAP:URI="{HLS_INIT_SEGMENT_NAME}"\n'
                "#EXTINF:2.0,\nseg0.m4s\n#EXTINF:2.0,\nseg1.m4s\n#EXTINF:2.0,\nseg2.m4s\n",
                encoding="utf-8",
            )
            return _FakeProc()

        with TestServer(app) as server:
            # Warm cache with unpinned read and obtain pinned version d1
            st0, h0, _ = _http_request(f"{server.base_url}/file?backend=dropbox&path=clip.mp4&path_schema=2")
            self.assertEqual(st0, HTTPStatus.OK)
            v1 = h0["x-source-version"]

            with patch("dropbox_browser.video.subprocess.Popen", side_effect=_fake_popen):
                st_s, _, body_s = _http_request(
                    f"{server.base_url}/video/endpoints/session",
                    method="POST",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    data=f"path=clip.mp4&path_schema=2&source=remote&backend=dropbox&pinned_backend=dropbox&pinned_version={v1}".encode("utf-8"),
                )
            self.assertEqual(st_s, HTTPStatus.OK, body_s)
            sess_payload = json.loads(body_s.decode("utf-8"))
            session_id = sess_payload["session_id"]
            self.assertEqual(sess_payload.get("backend"), "dropbox")
            self.assertEqual(sess_payload.get("pinned_backend"), "dropbox")
            self.assertEqual(sess_payload.get("pinned_version"), v1)

            # Captured FFmpeg command carries the exact pinned internal /file input URL
            self.assertEqual(len(captured_commands), 1)
            cmd = captured_commands[0]
            self.assertIn("-i", cmd)
            ffmpeg_input_url = cmd[cmd.index("-i") + 1]
            fq = parse_qs(urlparse(ffmpeg_input_url).query)
            self.assertEqual(fq.get("backend"), ["dropbox"])
            self.assertEqual(fq.get("pinned_backend"), ["dropbox"])
            self.assertEqual(fq.get("pinned_version"), [v1])
            self.assertEqual(fq.get("strict"), ["1"])
            self.assertEqual(fq.get("video_session_id"), [session_id])

            # Phase 5A C1: Pinned session uses the validated tagged fast path (no per-range lsjson)
            # while verifying expected_pinned_version matches the live-revalidated session pin.
            mgr = video_session_manager(app)
            meta, reason = mgr.tagged_input_file_metadata(
                session_id,
                "clip.mp4",
                expected_pinned_version=v1,
            )
            self.assertIsNotNone(meta)
            self.assertEqual(reason, "matched")
            bad_meta, bad_reason = mgr.tagged_input_file_metadata(
                session_id,
                "clip.mp4",
                expected_pinned_version="stale-version",
            )
            self.assertIsNone(bad_meta)
            self.assertEqual(bad_reason, "pinned_version_mismatch")

            # Range read on the exact captured FFmpeg input URL succeeds (206) with ZERO extra lsjson calls
            lsjson_before_range = len([c for c in rclone.calls if c["args"][0] == "lsjson"])
            st_r1, _, body_r1 = _http_request(ffmpeg_input_url, headers={"Range": "bytes=0-3"})
            self.assertEqual(st_r1, HTTPStatus.PARTIAL_CONTENT)
            self.assertEqual(body_r1, b"0123")
            self.assertEqual(len([c for c in rclone.calls if c["args"][0] == "lsjson"]), lsjson_before_range)

            # Non-tagged pinned read AFTER external mutation (warm cache, NO manual invalidation)
            # live-revalidates and rejects with 409 Conflict BEFORE opening rclone cat!
            cats_before = len([c for c in rclone.calls if c["args"][0] == "cat"])
            st_r2, _, _ = _http_request(
                f"{server.base_url}/file?backend=dropbox&pinned_backend=dropbox&pinned_version={v1}&strict=1&path=clip.mp4&path_schema=2",
                headers={"Range": "bytes=4-9"},
            )
            self.assertEqual(st_r2, HTTPStatus.CONFLICT)
            self.assertEqual(len([c for c in rclone.calls if c["args"][0] == "cat"]), cats_before)
            mgr.shutdown()

    def test_legacy_local_and_remote_reads_under_local_default_and_locked_cloud_avoid_forbidden_rclone_io(self) -> None:
        local_root = self.create_local_root({"local.txt": b"ONLY-LOCAL", "a.txt": b"LOCAL-A"})

        # 1. Local-default config (matching cli.py effective_remote="" when default_backend.is_local)
        rc_local_def = SimulatedRclone({})
        reg_local_def = build_backend_registry_from_config(
            {
                "DefaultBackend": "local",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root), "DisplayName": "Local Only"},
                },
            },
            rclone=rc_local_def,
        )
        effective_remote = "" if reg_local_def.default_backend.is_local else "dropbox:"
        app_local_def = DropboxBrowser(
            rc_local_def,
            effective_remote,
            local_root,
            listing_cache=ListingCacheManager(60),
            backend_registry=reg_local_def,
        )
        with TestServer(app_local_def) as server:
            # Legacy source=local GET & HEAD succeed with local bytes and ZERO rclone calls
            st_g, h_g, b_g = _http_request(f"{server.base_url}/file?path=local.txt&source=local&path_schema=2")
            self.assertEqual(st_g, HTTPStatus.OK)
            self.assertEqual(b_g, b"ONLY-LOCAL")
            self.assertEqual(h_g.get("x-resolved-backend"), "local")

            st_h, h_h, b_h = _http_request(
                f"{server.base_url}/file?path=local.txt&source=local&path_schema=2",
                method="HEAD",
            )
            self.assertEqual(st_h, HTTPStatus.OK)
            self.assertEqual(b_h, b"")
            self.assertEqual(h_h.get("x-resolved-backend"), "local")

            # Legacy source=remote GET & HEAD MUST reject (501), never return local bytes!
            st_rg, _, b_rg = _http_request(f"{server.base_url}/file?path=local.txt&source=remote&path_schema=2")
            self.assertEqual(st_rg, HTTPStatus.NOT_IMPLEMENTED)
            self.assertNotIn(b"ONLY-LOCAL", b_rg)

            st_rh, _, _ = _http_request(
                f"{server.base_url}/file?path=local.txt&source=remote&path_schema=2",
                method="HEAD",
            )
            self.assertEqual(st_rh, HTTPStatus.NOT_IMPLEMENTED)
        self.assertEqual(rc_local_def.calls, [])

        # 2. Locked cloud default (dropbox Readable=False) with readable local backend
        rc_locked = SimulatedRclone(
            {"dropbox:": [SimulatedLsjsonResponse(items=[_file("a.txt", 5)])]},
            cat_data={"dropbox:a.txt": b"CLOUD"},
        )
        reg_locked = build_backend_registry_from_config(
            {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Root": str(local_root), "Capabilities": {"Readable": True}},
                    "dropbox": {"Type": "rclone", "Root": "dropbox:", "Capabilities": {"Readable": False}},
                },
            },
            rclone=rc_locked,
        )
        app_locked = DropboxBrowser(
            rc_locked,
            "dropbox:",
            local_root,
            listing_cache=ListingCacheManager(60),
            backend_registry=reg_locked,
        )
        with TestServer(app_locked) as server:
            # Legacy source=local GET & HEAD succeed with local bytes and ZERO forbidden rclone calls!
            st_lg, h_lg, b_lg = _http_request(f"{server.base_url}/file?path=a.txt&source=local&path_schema=2")
            self.assertEqual(st_lg, HTTPStatus.OK)
            self.assertEqual(b_lg, b"LOCAL-A")
            self.assertEqual(h_lg.get("x-resolved-backend"), "local")

            st_lh, _, _ = _http_request(
                f"{server.base_url}/file?path=a.txt&source=local&path_schema=2",
                method="HEAD",
            )
            self.assertEqual(st_lh, HTTPStatus.OK)

            # Legacy source=remote GET & HEAD reject with 403 Forbidden and ZERO rclone calls!
            st_rrg, _, _ = _http_request(f"{server.base_url}/file?path=a.txt&source=remote&path_schema=2")
            self.assertEqual(st_rrg, HTTPStatus.FORBIDDEN)
            st_rrh, _, _ = _http_request(
                f"{server.base_url}/file?path=a.txt&source=remote&path_schema=2",
                method="HEAD",
            )
            self.assertEqual(st_rrh, HTTPStatus.FORBIDDEN)
        self.assertEqual(rc_locked.calls, [])
