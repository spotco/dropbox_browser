"""HTTP, sync, and pinned-rclone regressions for canonical paths."""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from http import HTTPStatus
from pathlib import Path
from urllib.parse import quote, urlencode

from dropbox_browser.paths import canonical_path, logical_segments, remote_target
from dropbox_browser.windows_names import RCLONE_LITERAL_ESCAPE

try:
    from tests.app_test_support import AppTestCase
    from tests.support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, wait_until
except ImportError:
    from app_test_support import AppTestCase
    from support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, wait_until


REPO_ROOT = Path(__file__).resolve().parents[1]
PINNED_RCLONE = REPO_ROOT / ".tools" / "windows-x64" / "rclone.exe"
DELETE_VERBS = {"delete", "purge", "deletefile", "moveto"}


def _file_item(name: str, size: int) -> dict:
    return {
        "Name": name,
        "Path": name,
        "IsDir": False,
        "Size": size,
        "ModTime": "2024-01-01T12:00:00Z",
    }


def _dir_item(name: str) -> dict:
    return {
        "Name": name,
        "Path": name,
        "IsDir": True,
        "Size": 0,
        "ModTime": "2024-01-01T12:00:00Z",
    }


def _catalog(files: dict[str, bytes], directories: list[str] | None = None):
    folders: set[str] = set(directories or [])
    children: dict[str, list[dict]] = {}
    cat: dict[str, bytes] = {}
    for rel_path, data in files.items():
        cat["dropbox:" + rel_path] = data
        parent, _, name = rel_path.rpartition("/")
        children.setdefault(parent, []).append(_file_item(name, len(data)))
        while parent:
            folders.add(parent)
            parent = parent.rpartition("/")[0]
    for folder in folders:
        parent, _, name = folder.rpartition("/")
        children.setdefault(parent, []).append(_dir_item(name))
        children.setdefault(folder, [])
    children.setdefault("", [])
    responses = {}
    for folder, items in children.items():
        target = "dropbox:" if not folder else "dropbox:" + folder
        responses[target] = [SimulatedLsjsonResponse(items=items)]
    return cat, responses


class CanonicalPathRuntimeTests(AppTestCase):
    def _http(self, server: TestServer, path: str, *, method: str = "GET", data: bytes | None = None, headers: dict[str, str] | None = None):
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        request = Request(server.base_url + path, data=data, method=method, headers=headers or {})
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, {key.lower(): value for key, value in response.headers.items()}, response.read()
        except HTTPError as exc:
            body = exc.read()
            response_headers = {key.lower(): value for key, value in exc.headers.items()}
            code = exc.code
            exc.close()
            return code, response_headers, body

    def _file_url(self, canonical: str, source: str) -> str:
        return "/file?" + urlencode({"path": canonical, "source": source, "path_schema": 2})

    def _download_url(self, canonical: str, source: str) -> str:
        return "/download?" + urlencode({"path": canonical, "source": source, "path_schema": 2})

    def _snapshot(self, root: Path) -> list[tuple[str, object]]:
        found: list[tuple[str, object]] = []

        def walk(directory: Path) -> None:
            for child in directory.iterdir():
                rel_path = child.relative_to(root).as_posix()
                if child.is_symlink():
                    found.append((rel_path, "symlink"))
                    continue
                if child.is_dir():
                    found.append((rel_path, "dir"))
                    walk(child)
                    continue
                found.append((rel_path, child.read_bytes()))

        if root.exists():
            walk(root)
        return sorted(found, key=lambda item: item[0].casefold())

    def _assert_no_delete_calls(self, rclone: SimulatedRclone) -> None:
        verbs = {call["args"][0] for call in rclone.calls if call.get("args")}
        self.assertTrue(verbs.isdisjoint(DELETE_VERBS), verbs)

    def _wait_op(self, server: TestServer, op_id: str) -> dict:
        def ready():
            payload = server.get_json("/sync-status?id=" + op_id)
            if payload.get("status") == "running":
                return None
            return payload

        return wait_until(ready, timeout=10, description=f"sync {op_id}")

    def _post_sync(self, server: TestServer, path: str, direction: str) -> tuple[int, dict[str, str], bytes]:
        flag = "enable_write_dropbox" if direction == "local_to_dropbox" else "enable_to_local"
        return self._http(
            server, "/sync", method="POST",
            data=urlencode({"path": path, "path_schema": 2, "kind": "file", "direction": direction, flag: "1"}).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    def _assert_disposition(self, header: str, logical_name: str) -> None:
        self.assertIn("filename*=UTF-8''" + quote(logical_name), header)
        if logical_name.isascii() and '"' not in logical_name and "\\" not in logical_name:
            self.assertIn(f'filename="{logical_name}"', header)

    def _assert_stream(self, server: TestServer, canonical: str, source: str, payload: bytes, logical_name: str) -> None:
        url = self._file_url(canonical, source)
        status, headers, body = self._http(server, url)
        self.assertEqual(status, HTTPStatus.OK, body)
        self.assertEqual(body, payload)
        self.assertEqual(headers["content-length"], str(len(payload)))
        self.assertEqual(headers["accept-ranges"], "bytes")
        self._assert_disposition(headers["content-disposition"], logical_name)

        head_status, head_headers, head_body = self._http(server, url, method="HEAD")
        self.assertEqual(head_status, HTTPStatus.OK)
        self.assertEqual(head_body, b"")
        self.assertEqual(head_headers["content-length"], headers["content-length"])
        self.assertEqual(head_headers["content-disposition"], headers["content-disposition"])
        self.assertEqual(head_headers["accept-ranges"], "bytes")

        if len(payload) >= 4:
            range_header = {"Range": "bytes=1-3"}
            partial, partial_headers, partial_body = self._http(server, url, headers=range_header)
            self.assertEqual(partial, HTTPStatus.PARTIAL_CONTENT)
            self.assertEqual(partial_body, payload[1:4])
            self.assertEqual(partial_headers["content-range"], f"bytes 1-3/{len(payload)}")
            self.assertEqual(partial_headers["content-length"], "3")
            head_partial, head_partial_headers, head_partial_body = self._http(server, url, method="HEAD", headers=range_header)
            self.assertEqual(head_partial, HTTPStatus.PARTIAL_CONTENT)
            self.assertEqual(head_partial_body, b"")
            self.assertEqual(head_partial_headers["content-range"], partial_headers["content-range"])
            self.assertEqual(head_partial_headers["content-length"], "3")

        missing, missing_headers, missing_body = self._http(server, url, headers={"Range": "bytes=99999-"})
        self.assertEqual(missing, HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
        self.assertEqual(missing_headers["content-range"], f"bytes */{len(payload)}")
        self.assertNotIn(payload, missing_body)

    def test_remote_and_local_streams_keep_complex_names_distinct(self) -> None:
        files = {
            "Music/100%.txt": b"BYTES-100-PERCENT",
            "Music/100%25.txt": b"BYTES-100-PERCENT-25",
            "Music/%41.txt": b"BYTES-PERCENT-41",
            "caf\u00e9.txt": b"BYTES-NFC",
            "cafe\u0301.txt": b"BYTES-NFD",
            "\u97f3\u697d.txt": b"BYTES-CJK",
            "\U0001f3b5.txt": b"BYTES-EMOJI",
            "\uff11.txt": b"BYTES-FULLWIDTH-DIGIT",
            "note\u201b.txt": b"BYTES-MARKER",
            "track: live.txt": b"BYTES-COLON",
        }
        cat, responses = _catalog(files)
        local_files = {
            "Music/100%.txt": files["Music/100%.txt"],
            "Music/100%25.txt": files["Music/100%25.txt"],
            "Music/%41.txt": files["Music/%41.txt"],
            "caf\u00e9.txt": files["caf\u00e9.txt"],
            "\u97f3\u697d.txt": files["\u97f3\u697d.txt"],
            "\U0001f3b5.txt": files["\U0001f3b5.txt"],
            "\uff11.txt": files["\uff11.txt"],
            "note\u201b.txt": files["note\u201b.txt"],
            "a\uff1fb.txt": b"BYTES-FULLWIDTH-QUESTION",
        }
        local_root = self.create_local_root(local_files)
        nfd_path = local_root / "cafe\u0301.txt"
        nfc_path = local_root / "caf\u00e9.txt"
        nfd_path.write_bytes(files["cafe\u0301.txt"])
        nfd_distinct = (
            nfd_path.exists()
            and nfd_path.name == "cafe\u0301.txt"
            and nfc_path.exists()
            and nfc_path.name == "caf\u00e9.txt"
            and nfc_path.read_bytes() == files["caf\u00e9.txt"]
        )
        if not nfd_distinct and nfc_path.exists():
            nfc_path.write_bytes(files["caf\u00e9.txt"])
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)

        cases = [
            ("Music/100%25.txt", "remote", files["Music/100%.txt"], "100%.txt"),
            ("Music/100%2525.txt", "remote", files["Music/100%25.txt"], "100%25.txt"),
            ("Music/%2541.txt", "remote", files["Music/%41.txt"], "%41.txt"),
            ("caf\u00e9.txt", "remote", files["caf\u00e9.txt"], "caf\u00e9.txt"),
            ("cafe\u0301.txt", "remote", files["cafe\u0301.txt"], "cafe\u0301.txt"),
            ("\u97f3\u697d.txt", "remote", files["\u97f3\u697d.txt"], "\u97f3\u697d.txt"),
            ("\U0001f3b5.txt", "remote", files["\U0001f3b5.txt"], "\U0001f3b5.txt"),
            ("\uff11.txt", "remote", files["\uff11.txt"], "\uff11.txt"),
            ("note\u201b.txt", "remote", files["note\u201b.txt"], "note\u201b.txt"),
            ("track: live.txt", "remote", files["track: live.txt"], "track: live.txt"),
            ("Music/100%25.txt", "local", files["Music/100%.txt"], "100%.txt"),
            ("Music/100%2525.txt", "local", files["Music/100%25.txt"], "100%25.txt"),
            ("Music/%2541.txt", "local", files["Music/%41.txt"], "%41.txt"),
            ("caf\u00e9.txt", "local", files["caf\u00e9.txt"], "caf\u00e9.txt"),
            ("\u97f3\u697d.txt", "local", files["\u97f3\u697d.txt"], "\u97f3\u697d.txt"),
            ("\U0001f3b5.txt", "local", files["\U0001f3b5.txt"], "\U0001f3b5.txt"),
            ("\uff11.txt", "local", files["\uff11.txt"], "\uff11.txt"),
            ("note\u201b.txt", "local", files["note\u201b.txt"], "note\u201b.txt"),
            ("a?b.txt", "local", b"BYTES-FULLWIDTH-QUESTION", "a?b.txt"),
        ]
        if nfd_distinct:
            cases.append(("cafe\u0301.txt", "local", files["cafe\u0301.txt"], "cafe\u0301.txt"))

        with TestServer(app) as server:
            for canonical, source, payload, logical_name in cases:
                with self.subTest(canonical=canonical, source=source):
                    self._assert_stream(server, canonical, source, payload, logical_name)
            percent_status, _, percent_body = self._http(server, "/file?path=Music%2F100%2525.txt&source=remote&path_schema=2")
            literal_status, _, literal_body = self._http(server, "/file?path=Music%2F100%252525.txt&source=remote&path_schema=2")
            alias_status, _, alias_body = self._http(server, "/file?path=Music%2f100%2525.txt&source=remote&path_schema=2")
            self.assertEqual(percent_status, HTTPStatus.OK)
            self.assertEqual(percent_body, b"BYTES-100-PERCENT")
            self.assertEqual(literal_status, HTTPStatus.OK)
            self.assertEqual(literal_body, b"BYTES-100-PERCENT-25")
            self.assertEqual(alias_status, HTTPStatus.OK)
            self.assertEqual(alias_body, b"BYTES-100-PERCENT")
            self.assertNotEqual(percent_body, literal_body)

        self.assertFalse((local_root / "a?b.txt").exists())
        self.assertEqual((local_root / "a\uff1fb.txt").read_bytes(), b"BYTES-FULLWIDTH-QUESTION")

    def test_http_path_schema_keeps_literal_percent_bytes_distinct(self) -> None:
        files = {"Music/100%": b"PERCENT", "Music/%41": b"PERCENT-41", "Music/A": b"LETTER-A"}
        cat, responses = _catalog(files)
        app = self._build_app(SimulatedRclone(responses, cat_data=cat), workers=1)
        with TestServer(app) as server:
            for schema, path, expected in (
                (2, "Music/100%25", b"PERCENT"),
                (2, "Music/%2541", b"PERCENT-41"),
                (1, "Music/100%", b"PERCENT"),
                (1, "Music\\%41", b"PERCENT-41"),
                (None, "Music/A", b"LETTER-A"),
            ):
                with self.subTest(schema=schema, path=path):
                    fields = {"path": path}
                    if schema is not None:
                        fields["path_schema"] = schema
                    status, _, body = self._http(server, "/file?" + urlencode(fields))
                    self.assertEqual((status, body), (HTTPStatus.OK, expected))

            for path in ("Music/100%", "Music/%41", "Music/%2541", "Music\\A"):
                with self.subTest(unversioned=path):
                    status, _, body = self._http(server, "/file?" + urlencode({"path": path}))
                    self.assertEqual(status, HTTPStatus.BAD_REQUEST)
                    self.assertIn(b"path_schema=1", body)
                    self.assertIn(b"path_schema=2", body)

            for query in ("path=Music%2F%2541&path_schema=2", "path=Music%2FA&path_schema=3",
                          "path=Music%2FA&path_schema=", "path=Music%2FA&path_schema=1&path_schema=2",
                          "path=Music%2FA&path=Music%2FB&path_schema=2"):
                with self.subTest(query=query):
                    status, _, _ = self._http(server, "/file?" + query)
                    self.assertEqual(status, HTTPStatus.BAD_REQUEST)

    def test_duplicate_remote_siblings_block_reads_and_sync(self) -> None:
        files = {"album/dup.jpg": b"REMOTE-DUPLICATE", "album/other.jpg": b"REMOTE-OTHER"}
        cat, responses = _catalog(files)
        responses["dropbox:album"][0].items.append(_file_item("dup.jpg", 123))
        local = self.create_local_root({"album/dup.jpg": b"LOCAL-DUPLICATE"})
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local, workers=1)
        with TestServer(app) as server:
            listing = self._browse_listing(server, path="album")
            duplicate = next(row for row in listing["rows"] if row["remote"] and row["display_name"] == "dup.jpg")
            self.assertTrue(duplicate["ambiguous"])
            self.assertEqual(duplicate["status_label"], "Ambiguous")
            self.assertFalse(duplicate["sync"]["allowed"])
            query = "?path=album%2Fdup.jpg&path_schema=2"
            for endpoint, method in (("/file", "GET"), ("/download", "HEAD"), ("/video/endpoints/probe", "GET")):
                with self.subTest(endpoint=endpoint, method=method):
                    status, _, body = self._http(server, endpoint + query, method=method)
                    self.assertEqual(status, HTTPStatus.CONFLICT, body)
                    self.assertNotIn(files["album/dup.jpg"], body)
            self.assertFalse(any(call["args"][0] == "cat" for call in rclone.calls))
            self.assertFalse(any("--stat" in call["args"] for call in rclone.calls))
            self._assert_stream(server, "album/other.jpg", "remote", files["album/other.jpg"], "other.jpg")

            for direction in ("dropbox_to_local", "local_to_dropbox"):
                status, _, body = self._post_sync(server, "album/dup.jpg", direction)
                self.assertEqual(status, HTTPStatus.CONFLICT, body)
            for action, flag in (("local_to_dropbox_all", "enable_write_dropbox"),
                                 ("dropbox_only_to_local_all", "enable_to_local")):
                plan = server.post_json("/sync-batch-plan", {"path": "album", "path_schema": 2, "action": action, flag: 1})
                result = self._wait_op(server, plan["id"])
                self.assertEqual(result["status"], "error", result)
                self.assertIn("ambiguous", result["message"].casefold())
                self.assertNotIn("plan_token", result)

        self.assertEqual(rclone.cat_data, cat)
        self.assertEqual(self._snapshot(local), [("album", "dir"), ("album/dup.jpg", b"LOCAL-DUPLICATE")])
        self.assertFalse(any(call["args"][0] in {"rcat", "copyto", "mkdir"} for call in rclone.calls))

    def test_malformed_and_unsupported_queries_return_400_without_bytes(self) -> None:
        files = {"Music/100%.txt": b"BYTES-100-PERCENT", "Music/%41.txt": b"BYTES-PERCENT-41"}
        cat, responses = _catalog(files)
        local_root = self.create_local_root({"Music/100%.txt": files["Music/100%.txt"], "keep.txt": b"KEEP"})
        before = self._snapshot(local_root)
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)
        queries = [
            "/file?path=a\\b&source=remote",
            "/file?path=a\\b&source=local",
            "/file?path=%2541&source=remote",
            "/file?path=%2541&source=local",
            "/file?path=100%25&source=remote",
            "/file?path=100%25&source=local",
            "/file?path=a%252Fb&source=remote",
            "/file?path=a%252Fb&source=local",
            "/file?path=a%252fb&source=remote",
            "/file?path=a%252fb&source=local",
            "/file?path=a%255Cb&source=local",
            "/file?path=..&source=remote",
            "/file?path=%2e%2e&source=local",
            "/file?path=C:/Windows&source=local",
            "/file?" + urlencode({"path": "track: live.txt", "source": "local"}),
            "/file?" + urlencode({"path": "CON", "source": "local"}),
            "/file?" + urlencode({"path": "notes.", "source": "local"}),
            "/file?" + urlencode({"path": "notes ", "source": "local"}),
            "/file?" + urlencode({"path": "foo:ads", "source": "local"}),
        ]
        with TestServer(app) as server:
            for query in queries:
                with self.subTest(query=query):
                    status, _, body = self._http(server, query)
                    self.assertEqual(status, HTTPStatus.BAD_REQUEST, body)
                    self.assertNotIn(b"BYTES-100-PERCENT", body)
                    self.assertNotIn(b"BYTES-PERCENT-41", body)
                    self.assertNotIn(b"KEEP", body)
        self.assertEqual(self._snapshot(local_root), before)
        self._assert_no_delete_calls(rclone)

    def test_ambiguous_local_collision_returns_409_and_does_not_leak_bytes(self) -> None:
        local_root = self.create_local_root({})
        nfc_name = "Caf\u00e9.txt"
        nfd_name = "cafe\u0301.txt"
        (local_root / nfc_name).write_bytes(b"SECRET-CAFE-NFC")
        (local_root / nfd_name).write_bytes(b"SECRET-CAFE-NFD")
        on_disk = {child.name: child.read_bytes() for child in local_root.iterdir() if child.is_file()}
        if nfc_name not in on_disk or nfd_name not in on_disk:
            self.skipTest(f"filesystem collapsed normalization variants: {sorted(on_disk)!r}")
        before = self._snapshot(local_root)
        cat, responses = _catalog({"caf\u00e9.txt": b"REMOTE-CAFE"})
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)
        with TestServer(app) as server:
            status, _, body = self._http(server, self._file_url("caf\u00e9.txt", "local"))
            self.assertEqual(status, HTTPStatus.CONFLICT, body)
            self.assertNotIn(b"SECRET-CAFE-NFC", body)
            self.assertNotIn(b"SECRET-CAFE-NFD", body)
            exact_status, _, exact_body = self._http(server, self._file_url(nfc_name, "local"))
            nfd_status, _, nfd_body = self._http(server, self._file_url(nfd_name, "local"))
            self.assertEqual(exact_status, HTTPStatus.OK)
            self.assertEqual(exact_body, b"SECRET-CAFE-NFC")
            self.assertEqual(nfd_status, HTTPStatus.OK)
            self.assertEqual(nfd_body, b"SECRET-CAFE-NFD")
            for direction, flag in (("local_to_dropbox", "enable_write_dropbox"), ("dropbox_to_local", "enable_to_local")):
                with self.subTest(direction=direction):
                    sync_status, _, sync_body = self._http(
                        server,
                        "/sync",
                        method="POST",
                        data=urlencode({
                            "path": "caf\u00e9.txt",
                            "kind": "file",
                            "direction": direction,
                            flag: "1",
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(sync_status, HTTPStatus.CONFLICT, sync_body)
                    self.assertNotIn(b"SECRET-CAFE-NFC", sync_body)
                    self.assertNotIn(b"SECRET-CAFE-NFD", sync_body)
        self.assertEqual(self._snapshot(local_root), before)
        self.assertEqual(rclone.cat_data, cat)
        self._assert_no_delete_calls(rclone)

    def test_symlink_escape_does_not_read_or_write_outside_local_root(self) -> None:
        local_root = self.create_local_root({"keep.txt": b"KEEP"})
        outside = self.root / "outside-secret.txt"
        outside.write_bytes(b"OUTSIDE-SECRET-BYTES")
        outside_dir = self.root / "outside-dir"
        outside_dir.mkdir()
        outside_nested = outside_dir / "secret.txt"
        outside_nested.write_bytes(b"OUTSIDE-DIR-SECRET")
        try:
            os.symlink(outside, local_root / "escape-link")
            os.symlink(outside_dir, local_root / "escape-dir", target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        before = self._snapshot(local_root)
        rclone = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[])]})
        app = self._build_app(rclone, local_root=local_root, workers=1)
        with TestServer(app) as server:
            for query in (
                self._file_url("escape-link", "local"),
                self._file_url("escape-dir/secret.txt", "local"),
            ):
                status, _, body = self._http(server, query)
                self.assertEqual(status, HTTPStatus.BAD_REQUEST, body)
                self.assertNotIn(b"OUTSIDE-SECRET-BYTES", body)
                self.assertNotIn(b"OUTSIDE-DIR-SECRET", body)
            for canonical in ("escape-link", "escape-dir/secret.txt"):
                status, _, body = self._http(
                    server,
                    "/local-file?" + urlencode({"path": canonical, "enable_write_dropbox": "1"}),
                    method="POST",
                    data=b"SHOULD-NOT-LAND",
                    headers={"Content-Length": "16"},
                )
                self.assertEqual(status, HTTPStatus.BAD_REQUEST, body)
                self.assertNotIn(b"OUTSIDE-SECRET-BYTES", body)
                self.assertNotIn(b"OUTSIDE-DIR-SECRET", body)
        self.assertEqual(outside.read_bytes(), b"OUTSIDE-SECRET-BYTES")
        self.assertEqual(outside_nested.read_bytes(), b"OUTSIDE-DIR-SECRET")
        self.assertEqual(self._snapshot(local_root), before)

    def test_listing_hrefs_open_complex_names_and_unsupported_folders(self) -> None:
        files = {
            "100%.txt": b"LIST-PERCENT",
            "%41.txt": b"LIST-41",
            "caf\u00e9.txt": b"LIST-CAFE",
            "track: live.txt": b"LIST-COLON",
            "a?b.txt": b"LIST-REMOTE-QUESTION",
        }
        cat, responses = _catalog(files, ["CON", "track: live"])
        local_root = self.create_local_root({
            "100%.txt": b"LIST-PERCENT",
            "caf\u00e9.txt": b"LIST-CAFE",
            "a\uff1fb.txt": b"LIST-LOCAL-QUESTION",
        })
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)
        with TestServer(app) as server:
            payload = server.get_json("/browse/endpoints/listing?" + urlencode({"path": ""}))
            rows = {row["display_name"]: row for row in payload["rows"]}
            expectations = {
                "100%.txt": ("100%25.txt", "LIST-PERCENT"),
                "%41.txt": ("%2541.txt", "LIST-41"),
                "caf\u00e9.txt": ("caf\u00e9.txt", "LIST-CAFE"),
                "track: live.txt": ("track: live.txt", "LIST-COLON"),
                "a?b.txt": ("a?b.txt", "LIST-REMOTE-QUESTION"),
            }
            for display_name, (canonical, text) in expectations.items():
                with self.subTest(display_name=display_name):
                    row = rows[display_name]
                    self.assertEqual(row["path"], canonical)
                    self.assertIn(urlencode({"path": canonical}), row["preview_href"])
                    self.assertIn(urlencode({"path": canonical}), row["download_href"])
                    status, headers, body = self._http(server, row["preview_href"])
                    self.assertEqual(status, HTTPStatus.OK, body)
                    self.assertEqual(body, text.encode("ascii"))
                    self._assert_disposition(headers["content-disposition"], display_name)
                    download_status, download_headers, download_body = self._http(server, row["download_href"])
                    self.assertEqual(download_status, HTTPStatus.OK)
                    self.assertEqual(download_body, text.encode("ascii"))
                    self.assertIn("attachment", download_headers["content-disposition"])
            self.assertEqual(rows["CON"]["path"], "CON")
            self.assertEqual(rows["CON"]["kind"], "folder")
            self.assertIn(urlencode({"path": "CON"}), rows["CON"]["folder_href"])
            self.assertEqual(rows["track: live"]["path"], "track: live")
            self.assertIsNone(rows["a?b.txt"].get("ambiguous"))
            for folder in ("CON", "track: live"):
                opened = server.get_json("/browse/endpoints/listing?" + urlencode({"path": folder}))
                self.assertEqual(opened["page"]["path"], folder)
                self.assertIsNone(opened["page"]["current_local_folder"])
                self.assertEqual(opened["rows"], [])

    def test_single_and_batch_sync_copy_complex_names_without_deletes(self) -> None:
        local_root = self.create_local_root({
            "100%.txt": b"SYNC-PERCENT",
            "%41.txt": b"SYNC-41",
            "caf\u00e9.txt": b"SYNC-CAFE",
            "a\uff1fb.txt": b"SYNC-WIDE",
        })
        cat, responses = _catalog({})
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)
        before = self._snapshot(local_root)
        with TestServer(app) as server:
            for canonical, remote_key, payload in (
                ("100%25.txt", "dropbox:100%.txt", b"SYNC-PERCENT"),
                ("%2541.txt", "dropbox:%41.txt", b"SYNC-41"),
                ("caf\u00e9.txt", "dropbox:caf\u00e9.txt", b"SYNC-CAFE"),
                ("a?b.txt", "dropbox:a?b.txt", b"SYNC-WIDE"),
            ):
                with self.subTest(direction="local_to_dropbox", canonical=canonical):
                    posted = server.post_json("/sync", {
                        "path": canonical,
                        "path_schema": 2,
                        "kind": "file",
                        "direction": "local_to_dropbox",
                        "enable_write_dropbox": "1",
                    })
                    result = self._wait_op(server, posted["id"])
                    self.assertEqual(result["status"], "complete", result)
                    self.assertEqual(rclone.cat_data[remote_key], payload)
            self.assertEqual(self._snapshot(local_root), before)
            self._assert_no_delete_calls(rclone)

            replacements = {
                "dropbox:100%.txt": b"NEW-PERCENT!",
                "dropbox:%41.txt": b"NEW-41-BYTES",
                "dropbox:caf\u00e9.txt": b"NEW-CAFE-BYTE",
                "dropbox:a?b.txt": b"NEW-WIDE-BYTE",
            }
            rclone.cat_data.update(replacements)
            responses["dropbox:"][0].items[:] = [
                _file_item(target.removeprefix("dropbox:"), len(data))
                for target, data in replacements.items()
            ]
            for canonical, local_name, payload in (
                ("100%25.txt", "100%.txt", b"NEW-PERCENT!"),
                ("%2541.txt", "%41.txt", b"NEW-41-BYTES"),
                ("caf\u00e9.txt", "caf\u00e9.txt", b"NEW-CAFE-BYTE"),
                ("a?b.txt", "a\uff1fb.txt", b"NEW-WIDE-BYTE"),
            ):
                with self.subTest(direction="dropbox_to_local", canonical=canonical):
                    posted = server.post_json("/sync", {
                        "path": canonical,
                        "path_schema": 2,
                        "kind": "file",
                        "direction": "dropbox_to_local",
                        "enable_to_local": "1",
                    })
                    result = self._wait_op(server, posted["id"])
                    self.assertEqual(result["status"], "complete", result)
                    self.assertEqual((local_root / local_name).read_bytes(), payload)
            self.assertFalse((local_root / "a?b.txt").exists())
            self._assert_no_delete_calls(rclone)

            for item in responses["dropbox:"][0].items:
                rclone.cat_data["dropbox:" + item["Name"]] = b"OLD"
                item["Size"] = 3
            plan_post = server.post_json("/sync-batch-plan", {
                "path": "",
                "action": "local_to_dropbox_all",
                "recursive": "0",
                "enable_write_dropbox": "1",
            })
            plan_status = self._wait_op(server, plan_post["id"])
            self.assertEqual(plan_status["status"], "complete", plan_status)
            planned = {item["remote_path"]: item for item in plan_status["plan"]["groups"]["local_to_dropbox"]}
            self.assertIn("dropbox:100%.txt", planned)
            self.assertIn("dropbox:%41.txt", planned)
            self.assertIn("dropbox:caf\u00e9.txt", planned)
            run_post = server.post_json("/sync-batch", {
                "path": "",
                "action": "local_to_dropbox_all",
                "recursive": "0",
                "enable_write_dropbox": "1",
                "plan_token": plan_status["plan_token"],
            })
            run_status = self._wait_op(server, run_post["id"])
            self.assertEqual(run_status["status"], "complete", run_status)
            self.assertEqual(rclone.cat_data["dropbox:100%.txt"], b"NEW-PERCENT!")
            self.assertEqual(rclone.cat_data["dropbox:%41.txt"], b"NEW-41-BYTES")
            self.assertEqual(rclone.cat_data["dropbox:caf\u00e9.txt"], b"NEW-CAFE-BYTE")
            self._assert_no_delete_calls(rclone)

    def test_direct_sync_reserves_exact_file_and_parent_siblings(self) -> None:
        for exact, other in (("café.txt", "ｃａｆé.txt"), ("café/file.txt", "ｃａｆé/file.txt")):
            with self.subTest(other=other):
                local_root = self.create_local_root({exact: b"local exact"})
                cat, responses = _catalog({exact: b"remote exact", other: b"remote other"})
                rclone = SimulatedRclone(responses, cat_data=cat)
                app = self._build_app(rclone, local_root=local_root, workers=1)
                with TestServer(app) as server:
                    status, _, body = self._post_sync(server, other, "local_to_dropbox")
                    self.assertEqual(status, HTTPStatus.NOT_FOUND, body)
                    self.assertEqual(rclone.cat_data, cat)

                    status, _, body = self._post_sync(server, exact, "local_to_dropbox")
                    self.assertEqual(status, HTTPStatus.ACCEPTED, body)
                    self.assertEqual(self._wait_op(server, json.loads(body)["id"])["status"], "complete")
                    self.assertEqual(rclone.cat_data, {**cat, "dropbox:" + exact: b"local exact"})

                    status, _, body = self._post_sync(server, other, "dropbox_to_local")
                    self.assertEqual(status, HTTPStatus.ACCEPTED, body)
                    self.assertEqual(self._wait_op(server, json.loads(body)["id"])["status"], "complete")
                    self.assertEqual((local_root / exact).read_bytes(), b"local exact")
                    self.assertEqual((local_root / other).read_bytes(), b"remote other")

    def test_batch_sync_preserves_exact_file_and_parent_siblings(self) -> None:
        local_root = self.create_local_root({
            "café.txt": b"matched",
            "café/file.txt": b"local exact",
        })
        remote_files = {
            "café.txt": b"matched",
            "ｃａｆé.txt": b"remote wide file",
            "café/file.txt": b"old exact",
            "ｃａｆé/file.txt": b"remote wide folder payload",
        }
        cat, responses = _catalog(remote_files)
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)
        with TestServer(app) as server:
            for action, flag in (
                ("local_to_dropbox_all", "enable_write_dropbox"),
                ("dropbox_only_to_local_all", "enable_to_local"),
            ):
                fields = {"path": "", "action": action, "recursive": "1", flag: "1"}
                posted = server.post_json("/sync-batch-plan", fields)
                planned = self._wait_op(server, posted["id"])
                self.assertEqual(planned["status"], "complete", planned)
                run = server.post_json("/sync-batch", {**fields, "plan_token": planned["plan_token"]})
                finished = self._wait_op(server, run["id"])
                self.assertEqual(finished["status"], "complete", finished)
                self.assertFalse(finished["errors"], finished)

                self.assertEqual(rclone.cat_data, {**cat, "dropbox:café/file.txt": b"local exact"})
                self.assertEqual((local_root / "café.txt").read_bytes(), b"matched")
                self.assertEqual((local_root / "café/file.txt").read_bytes(), b"local exact")
        for path in ("ｃａｆé.txt", "ｃａｆé/file.txt"):
            self.assertEqual((local_root / path).read_bytes(), remote_files[path])

    def test_upload_rejects_unpaired_destinations_with_colliding_remote_siblings(self) -> None:
        local_root = self.create_local_root({
            "café.txt": b"local exact",
            "café/file.txt": b"local in exact folder",
            "ｃａｆé.txt": b"local wide",
            "ｃａｆé/file.txt": b"local in wide folder",
        })
        cat, responses = _catalog({"café.txt": b"remote exact", "café/file.txt": b"remote in exact folder"})
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)
        before = self._snapshot(local_root)
        with TestServer(app) as server:
            for path in ("ｃａｆé.txt", "ｃａｆé/file.txt"):
                status, _, body = self._post_sync(server, path, "local_to_dropbox")
                self.assertEqual(status, HTTPStatus.CONFLICT, body)
            for path in ("", "ｃａｆé"):
                posted = server.post_json("/sync-batch-plan", {
                    "path": path, "action": "local_to_dropbox_all", "recursive": "1", "enable_write_dropbox": "1",
                })
                planned = self._wait_op(server, posted["id"])
                self.assertEqual(planned["status"], "error", planned)
                self.assertIn("ambiguous", planned["message"].casefold())

        self.assertEqual(self._snapshot(local_root), before)
        self.assertEqual(rclone.cat_data, cat)
        self.assertFalse(any(call["args"][0] in {"copyto", "rcat", "mkdir"} for call in rclone.calls))

    def test_sync_keeps_compatibility_matched_parent_spelling(self) -> None:
        local_root = self.create_local_root({"＊NSYNC/local.txt": b"local payload"})
        cat, responses = _catalog({"*NSYNC/remote.txt": b"remote payload"})
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)
        with TestServer(app) as server:
            status, _, body = self._post_sync(server, "＊NSYNC/local.txt", "local_to_dropbox")
            self.assertEqual(status, HTTPStatus.ACCEPTED, body)
            self.assertEqual(self._wait_op(server, json.loads(body)["id"])["status"], "complete")
            status, _, body = self._post_sync(server, "*NSYNC/remote.txt", "dropbox_to_local")
            self.assertEqual(status, HTTPStatus.ACCEPTED, body)
            self.assertEqual(self._wait_op(server, json.loads(body)["id"])["status"], "complete")

        self.assertEqual(rclone.cat_data, {**cat, "dropbox:*NSYNC/local.txt": b"local payload"})
        self.assertEqual((local_root / "＊NSYNC/remote.txt").read_bytes(), b"remote payload")

    def test_unsupported_writes_fail_closed_and_unrelated_names_do_not_crash(self) -> None:
        local_root = self.create_local_root({
            "keep.txt": b"KEEP",
            "100%.txt": b"PERCENT-LOCAL",
            "caf\u00e9.txt": b"CAFE-LOCAL",
        })
        cat, responses = _catalog({
            "CON": b"CON-BYTES",
            "CON.txt": b"CON-TXT",
            "notes.": b"DOT-BYTES",
            "notes ": b"SPACE-BYTES",
            "C:foo": b"DRIVE-BYTES",
            "foo:ads": b"ADS-BYTES",
            "track: live.txt": b"COLON-BYTES",
        })
        rclone = SimulatedRclone(responses, cat_data=dict(cat))
        app = self._build_app(rclone, local_root=local_root, workers=1)
        blocked = [
            "CON",
            "CON.txt",
            "notes.",
            "notes ",
            "C:foo",
            "foo:ads",
            "a%2Fb",
            "a%5Cb",
            "track: live.txt",
        ]
        before = self._snapshot(local_root)
        with TestServer(app) as server:
            for canonical in blocked:
                with self.subTest(kind="sync", canonical=canonical):
                    status, _, body = self._http(
                        server,
                        "/sync",
                        method="POST",
                        data=urlencode({
                            "path": canonical,
                            "kind": "file",
                            "direction": "dropbox_to_local",
                            "enable_to_local": "1",
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    self.assertEqual(status, HTTPStatus.BAD_REQUEST, body)
                    self.assertNotIn(b"TRUNCATED", body)
                with self.subTest(kind="local-file", canonical=canonical):
                    status, _, body = self._http(
                        server,
                        "/local-file?" + urlencode({"path": canonical, "enable_write_dropbox": "1"}),
                        method="POST",
                        data=b"",
                        headers={"Content-Length": "0"},
                    )
                    self.assertEqual(status, HTTPStatus.BAD_REQUEST, body)
            self.assertEqual(self._snapshot(local_root), before)
            self.assertFalse((local_root / "notes").exists())
            self.assertFalse((local_root / "foo").exists())
            self.assertFalse((local_root / "CON").exists())
            self.assertFalse(any(call["args"][0] == "copyto" for call in rclone.calls))

            failed = server.post_json("/sync-batch-plan", {
                "path": "",
                "action": "dropbox_only_to_local_all",
                "recursive": "0",
                "enable_to_local": "1",
            })
            failed_status = self._wait_op(server, failed["id"])
            self.assertEqual(failed_status["status"], "error", failed_status)
            self.assertIn("local file name", failed_status["message"].casefold())
            self.assertEqual(self._snapshot(local_root), before)
            self.assertFalse(any(call["args"][0] == "copyto" for call in rclone.calls))

            planned = server.post_json("/sync-batch-plan", {
                "path": "",
                "action": "local_to_dropbox_all",
                "recursive": "0",
                "enable_write_dropbox": "1",
            })
            planned_status = self._wait_op(server, planned["id"])
            self.assertEqual(planned_status["status"], "complete", planned_status)
            remote_paths = {item["remote_path"] for item in planned_status["plan"]["groups"]["local_to_dropbox"]}
            self.assertIn("dropbox:100%.txt", remote_paths)
            self.assertIn("dropbox:caf\u00e9.txt", remote_paths)
            self.assertIn("dropbox:keep.txt", remote_paths)
            self.assertNotIn("dropbox:CON", remote_paths)
            started = server.post_json("/sync-batch", {
                "path": "",
                "action": "local_to_dropbox_all",
                "recursive": "0",
                "enable_write_dropbox": "1",
                "plan_token": planned_status["plan_token"],
            })
            finished = self._wait_op(server, started["id"])
            self.assertEqual(finished["status"], "complete", finished)
            self.assertEqual(rclone.cat_data["dropbox:100%.txt"], b"PERCENT-LOCAL")
            self.assertEqual(rclone.cat_data["dropbox:keep.txt"], b"KEEP")
            self.assertEqual(self._snapshot(local_root), before)
            self._assert_no_delete_calls(rclone)

            delete_status, delete_headers, delete_body = self._http(
                server,
                "/local-only-delete-bat",
                method="POST",
                data=urlencode({"path": "", "recursive": "0", "enable_to_local": "1"}).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(delete_status, HTTPStatus.OK, delete_body)
            self.assertIn(b"keep.txt", delete_body)
            self.assertEqual(self._snapshot(local_root), before)
            self.assertEqual(delete_headers.get("x-local-only-file-count"), "3")
            self._assert_no_delete_calls(rclone)

    def test_batch_rows_decode_local_rclone_markers_before_the_remote_target(self) -> None:
        marker = RCLONE_LITERAL_ESCAPE + "\uff1f"
        local_root = self.create_local_root({f"{marker}/{marker}.txt": b"marked"})
        cat, responses = _catalog({})
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)
        fields = {"path": "", "action": "local_to_dropbox_all", "recursive": "1", "enable_write_dropbox": "1"}
        with TestServer(app) as server:
            posted = server.post_json("/sync-batch-plan", fields)
            planned = self._wait_op(server, posted["id"])
            self.assertEqual(planned["status"], "complete", planned)
            run = server.post_json("/sync-batch", {**fields, "plan_token": planned["plan_token"]})
            finished = self._wait_op(server, run["id"])
            self.assertEqual(finished["status"], "complete", finished)
            self.assertFalse(finished["errors"], finished)

        self.assertEqual(rclone.cat_data, {"dropbox:\uff1f/\uff1f.txt": b"marked"})
        self.assertEqual([call["target"] for call in rclone.calls if call["args"][0] == "mkdir"], ["dropbox:\uff1f"])

    def test_ambiguous_batch_plan_fails_without_writes(self) -> None:
        local_root = self.create_local_root({})
        nfc_name = "Caf\u00e9.txt"
        nfd_name = "cafe\u0301.txt"
        (local_root / nfc_name).write_bytes(b"BATCH-NFC")
        (local_root / nfd_name).write_bytes(b"BATCH-NFD")
        on_disk = {child.name for child in local_root.iterdir()}
        if nfc_name not in on_disk or nfd_name not in on_disk:
            self.skipTest(f"filesystem collapsed normalization variants: {sorted(on_disk)!r}")
        cat, responses = _catalog({"caf\u00e9.txt": b"REMOTE-CAFE"})
        rclone = SimulatedRclone(responses, cat_data=cat)
        app = self._build_app(rclone, local_root=local_root, workers=1)
        before = self._snapshot(local_root)
        with TestServer(app) as server:
            for action, flag in (
                ("local_to_dropbox_all", "enable_write_dropbox"),
                ("dropbox_only_to_local_all", "enable_to_local"),
            ):
                with self.subTest(action=action):
                    posted = server.post_json("/sync-batch-plan", {
                        "path": "",
                        "action": action,
                        "recursive": "0",
                        flag: "1",
                    })
                    status = self._wait_op(server, posted["id"])
                    self.assertEqual(status["status"], "error", status)
                    self.assertIn("ambiguous", status["message"].casefold())
        self.assertEqual(self._snapshot(local_root), before)
        self.assertEqual(rclone.cat_data["dropbox:caf\u00e9.txt"], b"REMOTE-CAFE")
        self.assertFalse(any(call["args"][0] == "copyto" for call in rclone.calls))
        self._assert_no_delete_calls(rclone)


class PinnedRcloneCanonicalTests(unittest.TestCase):
    def test_pinned_lsjson_keeps_percent_names_distinct(self) -> None:
        if not PINNED_RCLONE.is_file():
            self.skipTest(f"pinned rclone.exe is absent: {PINNED_RCLONE}")
        with self._temp_dir() as root:
            (root / "100%.txt").write_bytes(b"percent")
            (root / "100%25.txt").write_bytes(b"literal-percent-digits")
            completed = subprocess.run(
                [str(PINNED_RCLONE), "lsjson", "--", str(root)],
                capture_output=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", "replace"))
            items = json.loads(completed.stdout.decode("utf-8"))
            names = {item["Name"] for item in items}
            self.assertEqual(names, {"100%.txt", "100%25.txt"})
            for name in names:
                canonical = canonical_path([name])
                self.assertEqual(logical_segments(canonical), [name])
                self.assertEqual(remote_target("dropbox:", canonical), "dropbox:" + name)
            self.assertEqual(canonical_path(["100%"]), "100%25")
            self.assertEqual(canonical_path(["100%25"]), "100%2525")
            self.assertNotEqual(canonical_path(["100%"]), canonical_path(["100%25"]))

    def _temp_dir(self):
        import tempfile
        from contextlib import contextmanager

        @contextmanager
        def _open():
            with tempfile.TemporaryDirectory() as name:
                yield Path(name)

        return _open()
