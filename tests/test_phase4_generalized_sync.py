"""Phase 4 generalized any-to-any sync unit and HTTP integration tests."""
from __future__ import annotations

import json
from http import HTTPStatus
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dropbox_browser.backends import (
    BackendCapabilities,
    BackendRegistry,
    build_backend_registry_from_config,
)
from dropbox_browser.errors import BrowserError
from dropbox_browser.foldercache import FolderCacheManager
from dropbox_browser.listingcache import ListingCacheManager
from dropbox_browser.rclone import (
    RcloneCancelToken,
    RcloneClient,
    is_retryable_provider_throttle_error,
)
from dropbox_browser.services import DropboxBrowser
from dropbox_browser.syncjobs import SyncJobManager
from tests.support import TestServer, wait_until


class StatefulMultiRemoteRclone:
    """In-memory multi-remote rclone test double with exact byte storage and fault injection."""

    def __init__(self, initial: dict[str, dict[str, Any]] | None = None) -> None:
        self._lock = threading.Lock()
        # remotes[remote_prefix][rel_path] = {"type": "file"|"dir", "content": bytes, "mime": str, "size": int}
        self.remotes: dict[str, dict[str, dict[str, Any]]] = {}
        self.duplicates: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.errors: dict[str, str] = {}
        self.write_errors: dict[str, list[str]] = {}
        self.calls: list[dict[str, Any]] = []
        self.copy_gate: threading.Event | None = None
        self.copy_started: threading.Event | None = None
        for prefix, spec in (initial or {}).items():
            key = prefix if prefix.endswith(":") else prefix + ":"
            self.remotes[key] = {}
            self.duplicates[key] = {}
            for path, entry in spec.items():
                self._put_entry(key, path, entry)

    def _split(self, target: str) -> tuple[str, str]:
        prefix, rest = target.split(":", 1)
        rel = "/".join(p for p in rest.replace("\\", "/").split("/") if p)
        return prefix + ":", rel

    def _ensure_parents(self, remote_key: str, rel: str) -> None:
        bucket = self.remotes.setdefault(remote_key, {})
        parts = rel.split("/") if rel else []
        for idx in range(1, len(parts)):
            parent = "/".join(parts[:idx])
            bucket.setdefault(parent, {"type": "dir"})

    def _put_entry(self, remote_key: str, rel: str, entry: dict[str, Any]) -> None:
        bucket = self.remotes.setdefault(remote_key, {})
        if rel in bucket:
            self.duplicates.setdefault(remote_key, {}).setdefault(rel, [bucket[rel]]).append(dict(entry))
        else:
            bucket[rel] = dict(entry)
        self._ensure_parents(remote_key, rel)

    def set_file(self, target: str, content: bytes) -> None:
        with self._lock:
            rk, rel = self._split(target)
            self._ensure_parents(rk, rel)
            self.remotes.setdefault(rk, {})[rel] = {"type": "file", "content": content}

    def get_file(self, target: str) -> bytes | None:
        with self._lock:
            rk, rel = self._split(target)
            entry = self.remotes.get(rk, {}).get(rel)
            if entry and entry.get("type") == "file":
                return entry["content"]
            return None

    def has_dir(self, target: str) -> bool:
        with self._lock:
            rk, rel = self._split(target)
            entry = self.remotes.get(rk, {}).get(rel)
            return bool(entry and entry.get("type") == "dir")

    def lsjson(self, target: str, *, flight_key: Any = None, bypass_singleflight: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            self.calls.append({"cmd": "lsjson", "target": target})
            rk, rel_dir = self._split(target)
            if rk in self.errors:
                raise BrowserError(HTTPStatus.BAD_GATEWAY, self.errors[rk])
            bucket = self.remotes.get(rk)
            if bucket is None:
                raise BrowserError(HTTPStatus.BAD_GATEWAY, f"unknown remote {rk}")
            if rel_dir and rel_dir not in bucket:
                raise BrowserError(HTTPStatus.BAD_GATEWAY, "directory not found")
            dups = self.duplicates.get(rk, {})
            prefix = rel_dir + "/" if rel_dir else ""
            children: dict[str, list[dict[str, Any]]] = {}
            for path in bucket:
                if rel_dir:
                    if path == rel_dir or not path.startswith(prefix):
                        continue
                    rem = path[len(prefix):]
                else:
                    rem = path
                if not rem:
                    continue
                child = rem.split("/", 1)[0]
                child_rel = child if not rel_dir else prefix + child
                if child in children:
                    continue
                recs = dups.get(child_rel, [bucket.get(child_rel) or {"type": "dir"}])
                rows: list[dict[str, Any]] = []
                for rec in recs:
                    is_dir = rec.get("type") == "dir"
                    size = 0 if is_dir else rec.get("size", len(rec.get("content", b"")))
                    row: dict[str, Any] = {
                        "Name": child,
                        "Path": child,
                        "IsDir": is_dir,
                        "Size": size,
                        "ModTime": "2024-01-01T12:00:00Z",
                    }
                    if rec.get("mime"):
                        row["MimeType"] = rec["mime"]
                    rows.append(row)
                children[child] = rows
            out: list[dict[str, Any]] = []
            for name in sorted(children, key=str.casefold):
                out.extend(children[name])
            return out

    def mkdir(self, target: str, *, cancel_token: RcloneCancelToken | None = None) -> None:
        if cancel_token is not None and cancel_token.cancelled:
            from dropbox_browser.rclone import RcloneCancelled
            raise RcloneCancelled()
        with self._lock:
            self.calls.append({"cmd": "mkdir", "target": target})
            rk, rel = self._split(target)
            if rk in self.errors:
                raise BrowserError(HTTPStatus.BAD_GATEWAY, self.errors[rk])
            queued_errs = self.write_errors.get(rk)
            if queued_errs:
                raise BrowserError(HTTPStatus.BAD_GATEWAY, queued_errs.pop(0))
            if rel:
                self._ensure_parents(rk, rel)
                self.remotes.setdefault(rk, {})[rel] = {"type": "dir"}

    def copy_file_overwrite(
        self,
        source: str | Path,
        destination: str | Path,
        size_bytes: int | None = None,
        *,
        before_attempt: Any = None,
        ignore_times: bool = False,
        cancel_token: RcloneCancelToken | None = None,
    ) -> None:
        if callable(before_attempt):
            before_attempt()
        if self.copy_started is not None:
            self.copy_started.set()
        if self.copy_gate is not None:
            while not self.copy_gate.wait(0.02):
                if cancel_token is not None and cancel_token.cancelled:
                    from dropbox_browser.rclone import RcloneCancelled
                    raise RcloneCancelled()
        if cancel_token is not None and cancel_token.cancelled:
            from dropbox_browser.rclone import RcloneCancelled
            raise RcloneCancelled()

        src_str = str(source)
        dst_str = str(destination)
        src_remote = ":" in src_str and not (len(src_str) > 1 and src_str[1] == ":" and src_str[0].isalpha())
        dst_remote = ":" in dst_str and not (len(dst_str) > 1 and dst_str[1] == ":" and dst_str[0].isalpha())

        with self._lock:
            cmd = "rcat" if (not src_remote and dst_remote) else "copyto"
            self.calls.append({
                "cmd": cmd,
                "source": src_str,
                "destination": dst_str,
                "ignore_times": ignore_times,
                "size_bytes": size_bytes,
            })
            if dst_remote:
                dst_rk, _ = self._split(dst_str)
                if dst_rk in self.errors:
                    raise BrowserError(HTTPStatus.BAD_GATEWAY, self.errors[dst_rk])
                queued_errs = self.write_errors.get(dst_rk)
                if queued_errs:
                    err_msg = queued_errs.pop(0)
                    raise BrowserError(HTTPStatus.BAD_GATEWAY, err_msg)
            if src_remote:
                src_rk, src_rel = self._split(src_str)
                if src_rk in self.errors:
                    raise BrowserError(HTTPStatus.BAD_GATEWAY, self.errors[src_rk])
                entry = self.remotes.get(src_rk, {}).get(src_rel)
                if not entry or entry.get("type") != "file":
                    raise BrowserError(HTTPStatus.NOT_FOUND, f"Source not found: {src_str}")
                data = entry["content"]
            else:
                data = Path(src_str).read_bytes()

            if dst_remote:
                dst_rk, dst_rel = self._split(dst_str)
                self._ensure_parents(dst_rk, dst_rel)
                self.remotes.setdefault(dst_rk, {})[dst_rel] = {"type": "file", "content": data}
            else:
                dst_path = Path(dst_str)
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                dst_path.write_bytes(data)


def _post_form(base_url: str, path: str, fields: dict[str, Any] | list[tuple[str, str]]) -> tuple[int, dict[str, Any] | str]:
    body = urlencode(fields, doseq=True).encode("utf-8")
    req = Request(
        f"{base_url}{path}",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


def _wait_sync_done(server: TestServer, op_id: str) -> dict[str, Any]:
    def _poll():
        st = server.get_json(f"/sync-status?id={op_id}")
        return st if st.get("status") in {"complete", "error", "cancelled"} else None

    return wait_until(_poll, description=f"sync op {op_id}")


class Phase4GeneralizedSyncTests(unittest.TestCase):
    def _make_three_backend_server(
        self,
        tmpdir: str,
        remote_state: StatefulMultiRemoteRclone,
        *,
        workers: int = 2,
    ) -> tuple[Path, DropboxBrowser, TestServer]:
        local_root = Path(tmpdir) / "local_root"
        local_root.mkdir(parents=True, exist_ok=True)
        config = {
            "DefaultBackend": "dropbox",
            "Backends": {
                "local": {"Type": "local", "Label": "Local", "Root": str(local_root)},
                "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:"},
            },
        }
        registry = build_backend_registry_from_config(config, rclone=remote_state)
        listing_cache = ListingCacheManager(ttl_seconds=60.0)
        folder_cache = FolderCacheManager(
            remote_state,  # type: ignore[arg-type]
            workers=1,
            ttl_seconds=60.0,
            listing_cache=listing_cache,
            local_root=local_root,
            remote="dropbox:",
            backend_registry=registry,
        )
        app = DropboxBrowser(
            remote_state,  # type: ignore[arg-type]
            "dropbox:",
            local_root,
            folder_cache=folder_cache,
            listing_cache=listing_cache,
            backend_registry=registry,
        )
        sync_jobs = SyncJobManager(app, workers=workers)
        sync_jobs.throttle_retry_delays = (0.01, 0.01, 0.01)
        app.sync_jobs = sync_jobs
        server = TestServer(app)
        return local_root, app, server

    def test_all_six_directions_single_file_exact_bytes_and_no_local_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {
                    "d2l.txt": {"type": "file", "content": b"from-dropbox-to-local-bytes"},
                    "d2g.txt": {"type": "file", "content": b"from-dropbox-to-gdrive-bytes"},
                },
                "gdrive:": {
                    "g2l.txt": {"type": "file", "content": b"from-gdrive-to-local-bytes"},
                    "g2d.txt": {"type": "file", "content": b"from-gdrive-to-dropbox-bytes"},
                },
            })
            local_root, _, server = self._make_three_backend_server(tmpdir, rclone)
            (local_root / "l2d.txt").write_bytes(b"from-local-to-dropbox-bytes")
            (local_root / "l2g.txt").write_bytes(b"from-local-to-gdrive-bytes")

            with server:
                cases = [
                    ("local", "dropbox", "l2d.txt", b"from-local-to-dropbox-bytes"),
                    ("dropbox", "local", "d2l.txt", b"from-dropbox-to-local-bytes"),
                    ("local", "gdrive", "l2g.txt", b"from-local-to-gdrive-bytes"),
                    ("gdrive", "local", "g2l.txt", b"from-gdrive-to-local-bytes"),
                    ("dropbox", "gdrive", "d2g.txt", b"from-dropbox-to-gdrive-bytes"),
                    ("gdrive", "dropbox", "g2d.txt", b"from-gdrive-to-dropbox-bytes"),
                ]
                for src, dst, name, expected in cases:
                    status, payload = _post_form(server.base_url, "/sync", {
                        "path": name,
                        "path_schema": "2",
                        "kind": "file",
                        "source_backend": src,
                        "dest_backend": dst,
                        f"enable_write_{dst}": "1",
                    })
                    self.assertEqual(status, HTTPStatus.ACCEPTED, f"{src}->{dst}: {payload}")
                    result = _wait_sync_done(server, payload["id"])
                    self.assertEqual(result["status"], "complete", f"{src}->{dst}: {result}")
                    if dst == "local":
                        self.assertEqual((local_root / name).read_bytes(), expected)
                    else:
                        self.assertEqual(rclone.get_file(f"{dst}:{name}"), expected)

                # Cross-cloud transfers must use direct remote->remote copyto with ignore_times=True
                # and never materialize files inside local_root.
                self.assertFalse((local_root / "d2g.txt").exists())
                self.assertFalse((local_root / "g2d.txt").exists())
                cross_calls = [
                    c for c in rclone.calls
                    if c["cmd"] == "copyto" and c["source"] == "dropbox:d2g.txt" and c["destination"] == "gdrive:d2g.txt"
                ]
                self.assertEqual(len(cross_calls), 1)
                self.assertTrue(cross_calls[0]["ignore_times"])

    def test_arbitrary_configured_cloud_only_backends_without_local_or_dropbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "alpha:": {"hello.txt": {"type": "file", "content": b"alpha-bytes-123"}},
                "beta:": {},
                "gamma:": {},
            })
            config = {
                "DefaultBackend": "alpha",
                "Backends": {
                    "alpha": {"Type": "rclone", "Label": "Alpha", "Root": "alpha:"},
                    "beta": {"Type": "rclone", "Label": "Beta", "Root": "beta:"},
                    "gamma": {"Type": "rclone", "Label": "Gamma", "Root": "gamma:"},
                },
            }
            registry = build_backend_registry_from_config(config, rclone=rclone)
            app = DropboxBrowser(rclone, "alpha:", None, backend_registry=registry)  # type: ignore[arg-type]
            sync_jobs = SyncJobManager(app, workers=2)
            app.sync_jobs = sync_jobs
            with TestServer(app) as server:
                status, payload = _post_form(server.base_url, "/sync", [
                    ("path", "hello.txt"),
                    ("path_schema", "2"),
                    ("kind", "file"),
                    ("source_backend", "alpha"),
                    ("dest_backend", "beta"),
                    ("dest_backend", "gamma"),
                    ("enable_write_beta", "1"),
                    ("enable_write_gamma", "1"),
                ])
                self.assertEqual(status, HTTPStatus.ACCEPTED, payload)
                result = _wait_sync_done(server, payload["id"])
                self.assertEqual(result["status"], "complete")
                self.assertEqual(rclone.get_file("beta:hello.txt"), b"alpha-bytes-123")
                self.assertEqual(rclone.get_file("gamma:hello.txt"), b"alpha-bytes-123")
                self.assertEqual(result["targets"]["beta"]["succeeded"], 1)
                self.assertEqual(result["targets"]["gamma"]["succeeded"], 1)

    def test_single_file_overwrite_requires_bound_confirm_token_and_rejects_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {"doc.txt": {"type": "file", "content": b"new-dropbox-version-12345"}},
                "gdrive:": {"doc.txt": {"type": "file", "content": b"old-gd"}},
            })
            local_root, _, server = self._make_three_backend_server(tmpdir, rclone)
            with server:
                # 1. Initial call targeting [local (absent), gdrive (differs)] returns 409 + bound confirm_token.
                status, payload = _post_form(server.base_url, "/sync", [
                    ("path", "doc.txt"),
                    ("path_schema", "2"),
                    ("kind", "file"),
                    ("source_backend", "dropbox"),
                    ("dest_backend", "local"),
                    ("dest_backend", "gdrive"),
                    ("enable_write_local", "1"),
                    ("enable_write_gdrive", "1"),
                ])
                self.assertEqual(status, HTTPStatus.CONFLICT)
                self.assertEqual(payload["code"], "overwrite_confirmation_required")
                token = payload["confirm_token"]
                self.assertTrue(token)
                self.assertEqual(payload["plan"]["overwrite_count"], 1)
                self.assertEqual(payload["plan"]["create_count"], 1)
                # No writes happened!
                self.assertFalse((local_root / "doc.txt").exists())
                self.assertEqual(rclone.get_file("gdrive:doc.txt"), b"old-gd")

                # 2. Mutate previously-absent local destination before confirming -> drift rejected with 409!
                (local_root / "doc.txt").write_bytes(b"sneaky-local")
                status2, payload2 = _post_form(server.base_url, "/sync", [
                    ("path", "doc.txt"),
                    ("path_schema", "2"),
                    ("kind", "file"),
                    ("source_backend", "dropbox"),
                    ("dest_backend", "local"),
                    ("dest_backend", "gdrive"),
                    ("enable_write_local", "1"),
                    ("enable_write_gdrive", "1"),
                    ("confirm_token", token),
                ])
                self.assertEqual(status2, HTTPStatus.CONFLICT)
                self.assertEqual((local_root / "doc.txt").read_bytes(), b"sneaky-local")
                self.assertEqual(rclone.get_file("gdrive:doc.txt"), b"old-gd")

                # 3. Reusing consumed token fails with 400!
                status3, _ = _post_form(server.base_url, "/sync", [
                    ("path", "doc.txt"),
                    ("path_schema", "2"),
                    ("kind", "file"),
                    ("source_backend", "dropbox"),
                    ("dest_backend", "local"),
                    ("dest_backend", "gdrive"),
                    ("enable_write_local", "1"),
                    ("enable_write_gdrive", "1"),
                    ("confirm_token", token),
                ])
                self.assertEqual(status3, HTTPStatus.BAD_REQUEST)

                # 4. Replan now sees BOTH local and gdrive as overwrites -> confirm succeeds cleanly!
                status4, payload4 = _post_form(server.base_url, "/sync", [
                    ("path", "doc.txt"),
                    ("path_schema", "2"),
                    ("kind", "file"),
                    ("source_backend", "dropbox"),
                    ("dest_backend", "local"),
                    ("dest_backend", "gdrive"),
                    ("enable_write_local", "1"),
                    ("enable_write_gdrive", "1"),
                ])
                self.assertEqual(status4, HTTPStatus.CONFLICT)
                self.assertEqual(payload4["plan"]["overwrite_count"], 2)
                status5, payload5 = _post_form(server.base_url, "/sync", [
                    ("path", "doc.txt"),
                    ("path_schema", "2"),
                    ("kind", "file"),
                    ("source_backend", "dropbox"),
                    ("dest_backend", "local"),
                    ("dest_backend", "gdrive"),
                    ("enable_write_local", "1"),
                    ("enable_write_gdrive", "1"),
                    ("confirm_token", payload4["confirm_token"]),
                ])
                self.assertEqual(status5, HTTPStatus.ACCEPTED, payload5)
                result = _wait_sync_done(server, payload5["id"])
                self.assertEqual(result["status"], "complete")
                self.assertEqual((local_root / "doc.txt").read_bytes(), b"new-dropbox-version-12345")
                self.assertEqual(rclone.get_file("gdrive:doc.txt"), b"new-dropbox-version-12345")

    def test_recursive_multi_target_batch_skips_matches_overwrites_diffs_and_never_deletes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {
                    "same.txt": {"type": "file", "content": b"same!"},
                    "diff.txt": {"type": "file", "content": b"updated-content-longer"},
                    "sub/nested.txt": {"type": "file", "content": b"nested-bytes"},
                    "empty_dir": {"type": "dir"},
                },
                "gdrive:": {
                    "same.txt": {"type": "file", "content": b"same!"},
                    "diff.txt": {"type": "file", "content": b"old"},
                    "gdrive_only.txt": {"type": "file", "content": b"keep-me-gdrive"},
                },
            })
            local_root, _, server = self._make_three_backend_server(tmpdir, rclone)
            (local_root / "same.txt").write_bytes(b"same!")
            (local_root / "diff.txt").write_bytes(b"old-loc")
            (local_root / "local_only.txt").write_bytes(b"keep-me-local")

            with server:
                plan_fields = [
                    ("path", ""),
                    ("path_schema", "2"),
                    ("action", "copy_all"),
                    ("recursive", "1"),
                    ("source_backend", "dropbox"),
                    ("dest_backend", "local"),
                    ("dest_backend", "gdrive"),
                    ("enable_write_local", "1"),
                    ("enable_write_gdrive", "1"),
                ]
                st, plan_start = _post_form(server.base_url, "/sync-batch-plan", plan_fields)
                self.assertEqual(st, HTTPStatus.ACCEPTED, plan_start)
                plan_res = _wait_sync_done(server, plan_start["id"])
                self.assertEqual(plan_res["status"], "complete", plan_res)
                plan = plan_res["plan"]
                # same.txt skipped on both targets (2 matches skipped)
                self.assertEqual(plan["skipped_matches"], 2)
                # diff.txt overwritten on BOTH local (symmetric remote->local!) and gdrive
                self.assertEqual(plan["overwrite_count"], 2)

                run_st, run_start = _post_form(
                    server.base_url,
                    "/sync-batch",
                    plan_fields + [("plan_token", plan_res["plan_token"])],
                )
                self.assertEqual(run_st, HTTPStatus.ACCEPTED, run_start)
                run_res = _wait_sync_done(server, run_start["id"])
                self.assertEqual(run_res["status"], "complete", run_res)
                self.assertEqual(run_res["errors"], [])

                # Verify exact bytes and empty dir creation on BOTH targets
                self.assertEqual((local_root / "diff.txt").read_bytes(), b"updated-content-longer")
                self.assertEqual((local_root / "sub" / "nested.txt").read_bytes(), b"nested-bytes")
                self.assertTrue((local_root / "empty_dir").is_dir())
                self.assertEqual(rclone.get_file("gdrive:diff.txt"), b"updated-content-longer")
                self.assertEqual(rclone.get_file("gdrive:sub/nested.txt"), b"nested-bytes")
                self.assertTrue(rclone.has_dir("gdrive:empty_dir"))

                # Destination-only files MUST NEVER be deleted
                self.assertEqual((local_root / "local_only.txt").read_bytes(), b"keep-me-local")
                self.assertEqual(rclone.get_file("gdrive:gdrive_only.txt"), b"keep-me-gdrive")

    def test_gate_enforcement_self_copy_and_capability_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {"a.txt": {"type": "file", "content": b"abc"}},
                "gdrive:": {},
            })
            local_root = Path(tmpdir) / "local_root"
            local_root.mkdir()
            config = {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "local": {"Type": "local", "Label": "Local", "Root": str(local_root)},
                    "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                    "gdrive": {
                        "Type": "rclone",
                        "Label": "GDrive",
                        "Root": "gdrive:",
                        "Capabilities": {"Writable": False},
                    },
                },
            }
            registry = build_backend_registry_from_config(config, rclone=rclone)
            app = DropboxBrowser(rclone, "dropbox:", local_root, backend_registry=registry)  # type: ignore[arg-type]
            sync_jobs = SyncJobManager(app, workers=1)
            app.sync_jobs = sync_jobs
            with TestServer(app) as server:
                # Gate OFF -> 403
                st, _ = _post_form(server.base_url, "/sync", {
                    "path": "a.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "local",
                })
                self.assertEqual(st, HTTPStatus.FORBIDDEN)
                # Self-copy -> 400
                st, _ = _post_form(server.base_url, "/sync", {
                    "path": "a.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "dropbox",
                    "enable_write_dropbox": "1",
                })
                self.assertEqual(st, HTTPStatus.BAD_REQUEST)
                # Non-writable capability -> 403 even if gate=1
                st, _ = _post_form(server.base_url, "/sync", {
                    "path": "a.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "gdrive",
                    "enable_write_gdrive": "1",
                })
                self.assertEqual(st, HTTPStatus.FORBIDDEN)
                # Mixed legacy + generalized -> 400
                st, _ = _post_form(server.base_url, "/sync", {
                    "path": "a.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "local",
                    "direction": "dropbox_to_local", "enable_write_local": "1",
                })
                self.assertEqual(st, HTTPStatus.BAD_REQUEST)
                self.assertFalse((local_root / "a.txt").exists())

    def test_multi_target_partial_failure_independent_targets_and_throttle_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {"report.txt": {"type": "file", "content": b"quarterly-data"}},
                "gdrive:": {},
            })
            # Fail gdrive permanently on write; local should still succeed independently!
            rclone.write_errors["gdrive:"] = ["permission denied on gdrive"]
            local_root, _, server = self._make_three_backend_server(tmpdir, rclone)
            with server:
                st, payload = _post_form(server.base_url, "/sync", [
                    ("path", "report.txt"),
                    ("path_schema", "2"),
                    ("kind", "file"),
                    ("source_backend", "dropbox"),
                    ("dest_backend", "local"),
                    ("dest_backend", "gdrive"),
                    ("enable_write_local", "1"),
                    ("enable_write_gdrive", "1"),
                ])
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                res = _wait_sync_done(server, payload["id"])
                self.assertEqual(res["status"], "complete")
                self.assertEqual((local_root / "report.txt").read_bytes(), b"quarterly-data")
                self.assertIsNone(rclone.get_file("gdrive:report.txt"))
                self.assertEqual(res["targets"]["local"]["succeeded"], 1)
                self.assertEqual(res["targets"]["gdrive"]["failed"], 1)

                # Now test GDrive transient throttle retry succeeds!
                rclone.write_errors["gdrive:"] = ["userRateLimitExceeded: rate limit"]
                st2, payload2 = _post_form(server.base_url, "/sync", {
                    "path": "report.txt",
                    "path_schema": "2",
                    "kind": "file",
                    "source_backend": "dropbox",
                    "dest_backend": "gdrive",
                    "enable_write_gdrive": "1",
                })
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                res2 = _wait_sync_done(server, payload2["id"])
                self.assertEqual(res2["status"], "complete")
                self.assertEqual(rclone.get_file("gdrive:report.txt"), b"quarterly-data")

    def test_case_sensitivity_duplicates_type_conflict_and_native_doc_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {
                    "conflict": {"type": "dir"},
                    "foo.txt": {"type": "file", "content": b"lower"},
                },
                "gdrive:": {
                    "FOO.txt": {"type": "file", "content": b"UPPER-GDRIVE"},
                    "foo.txt": {"type": "file", "content": b"lower-gdrive"},
                    "conflict": {"type": "file", "content": b"file-vs-dir"},
                    "native.gdoc": {"type": "file", "content": b"", "size": -1, "mime": "application/vnd.google-apps.document"},
                    "dup.txt": {"type": "file", "content": b"dup1"},
                },
            })
            # Add duplicate sibling on gdrive
            rclone._put_entry("gdrive:", "dup.txt", {"type": "file", "content": b"dup2"})
            local_root, _, server = self._make_three_backend_server(tmpdir, rclone)
            with server:
                # 1. File-vs-folder type conflict fails closed (409)
                st, _ = _post_form(server.base_url, "/sync", {
                    "path": "conflict", "path_schema": "2", "kind": "file",
                    "source_backend": "gdrive", "dest_backend": "dropbox",
                    "enable_write_dropbox": "1",
                })
                self.assertEqual(st, HTTPStatus.CONFLICT)

                # 2. Duplicate sibling fails closed (409)
                st, _ = _post_form(server.base_url, "/sync", {
                    "path": "dup.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "gdrive", "dest_backend": "local",
                    "enable_write_local": "1",
                })
                self.assertEqual(st, HTTPStatus.CONFLICT)

                # 3. GDrive native doc (Size: -1) fails closed (400 UnsupportedPathError)
                st, _ = _post_form(server.base_url, "/sync", {
                    "path": "native.gdoc", "path_schema": "2", "kind": "file",
                    "source_backend": "gdrive", "dest_backend": "local",
                    "enable_write_local": "1",
                })
                self.assertEqual(st, HTTPStatus.BAD_REQUEST)

                # 4. GDrive FOO.txt -> Dropbox (which has foo.txt, case_sensitive=False)
                # MUST detect existing foo.txt as overwrite conflict (409), NOT absent create!
                st, payload = _post_form(server.base_url, "/sync", {
                    "path": "FOO.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "gdrive", "dest_backend": "dropbox",
                    "enable_write_dropbox": "1",
                })
                self.assertEqual(st, HTTPStatus.CONFLICT)
                self.assertEqual(payload["code"], "overwrite_confirmation_required")
                self.assertEqual(rclone.get_file("dropbox:foo.txt"), b"lower")

                # 5. Batch copy_all from GDrive (having both FOO.txt and foo.txt) -> Local fails closed!
                st, plan_start = _post_form(server.base_url, "/sync-batch-plan", {
                    "path": "", "path_schema": "2", "action": "copy_all", "recursive": "0",
                    "source_backend": "gdrive", "dest_backend": "local",
                    "enable_write_local": "1",
                })
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                plan_res = _wait_sync_done(server, plan_start["id"])
                self.assertEqual(plan_res["status"], "error")

    def test_sync_cancel_stops_active_operation_and_invalidates_touched_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {"slow.txt": {"type": "file", "content": b"slow-data"}},
                "gdrive:": {},
            })
            rclone.copy_started = threading.Event()
            rclone.copy_gate = threading.Event()
            _, _, server = self._make_three_backend_server(tmpdir, rclone, workers=1)
            with server:
                st, payload = _post_form(server.base_url, "/sync", {
                    "path": "slow.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "gdrive",
                    "enable_write_gdrive": "1",
                })
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                self.assertTrue(rclone.copy_started.wait(timeout=5.0))
                cst, cpayload = _post_form(server.base_url, "/sync-cancel", {"id": payload["id"]})
                self.assertEqual(cst, HTTPStatus.OK)
                self.assertTrue(cpayload["cancelled"])
                res = _wait_sync_done(server, payload["id"])
                self.assertEqual(res["status"], "cancelled")
                self.assertIsNone(rclone.get_file("gdrive:slow.txt"))

    def test_queued_execution_guard_refuses_destination_appearing_after_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {
                    "first.txt": {"type": "file", "content": b"first"},
                    "second.txt": {"type": "file", "content": b"second"},
                },
                "gdrive:": {},
            })
            rclone.copy_started = threading.Event()
            rclone.copy_gate = threading.Event()
            _, _, server = self._make_three_backend_server(tmpdir, rclone, workers=1)
            with server:
                plan_fields = {
                    "path": "", "path_schema": "2", "action": "copy_all", "recursive": "0",
                    "source_backend": "dropbox", "dest_backend": "gdrive", "enable_write_gdrive": "1",
                }
                st, ps = _post_form(server.base_url, "/sync-batch-plan", plan_fields)
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                plan_res = _wait_sync_done(server, ps["id"])
                self.assertEqual(plan_res["status"], "complete")

                st2, run_start = _post_form(
                    server.base_url,
                    "/sync-batch",
                    {**plan_fields, "plan_token": plan_res["plan_token"]},
                )
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                self.assertTrue(rclone.copy_started.wait(timeout=5.0))
                # While first.txt is running, second.txt appears externally on gdrive!
                rclone.set_file("gdrive:second.txt", b"external-do-not-overwrite")
                rclone.copy_gate.set()

                res = _wait_sync_done(server, run_start["id"])
                self.assertEqual(res["status"], "complete")
                # first.txt succeeded, second.txt refused unapproved overwrite!
                self.assertEqual(rclone.get_file("gdrive:first.txt"), b"first")
                self.assertEqual(rclone.get_file("gdrive:second.txt"), b"external-do-not-overwrite")
                self.assertEqual(res["targets"]["gdrive"]["succeeded"], 1)
                self.assertEqual(res["targets"]["gdrive"]["failed"], 1)

    def test_overlapping_subpath_roots_rejected_for_source_and_multi_dest(self) -> None:
        rclone = StatefulMultiRemoteRclone({"dropbox:": {}, "gdrive:": {}})
        config = {
            "DefaultBackend": "dropbox",
            "Backends": {
                "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                "dropbox_sub": {"Type": "rclone", "Label": "Dropbox Sub", "Root": "dropbox:Archive"},
                "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:"},
            },
        }
        registry = build_backend_registry_from_config(config, rclone=rclone)
        app = DropboxBrowser(rclone, "dropbox:", None, backend_registry=registry)  # type: ignore[arg-type]
        with self.assertRaises(BrowserError) as ctx1:
            app.generalized_sync.validate_endpoints("dropbox", ["dropbox_sub"])
        self.assertEqual(ctx1.exception.status, HTTPStatus.BAD_REQUEST)
        with self.assertRaises(BrowserError) as ctx2:
            app.generalized_sync.validate_endpoints("gdrive", ["dropbox", "dropbox_sub"])
        self.assertEqual(ctx2.exception.status, HTTPStatus.BAD_REQUEST)

    def test_dir_copy_throttle_retry_with_single_worker_does_not_deadlock_child_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {
                    "Sub": {"type": "dir"},
                    "Sub/child.txt": {"type": "file", "content": b"child-after-mkdir-retry"},
                },
                "gdrive:": {},
            })
            # First mkdir attempt on gdrive hits a transient throttle error!
            rclone.write_errors["gdrive:"] = ["userRateLimitExceeded: rate limit"]
            _, _, server = self._make_three_backend_server(tmpdir, rclone, workers=1)
            with server:
                plan_fields = {
                    "path": "", "path_schema": "2", "action": "copy_all", "recursive": "1",
                    "source_backend": "dropbox", "dest_backend": "gdrive", "enable_write_gdrive": "1",
                }
                st, ps = _post_form(server.base_url, "/sync-batch-plan", plan_fields)
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                plan_res = _wait_sync_done(server, ps["id"])
                self.assertEqual(plan_res["status"], "complete")

                st2, run_start = _post_form(
                    server.base_url,
                    "/sync-batch",
                    {**plan_fields, "plan_token": plan_res["plan_token"]},
                )
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                res = _wait_sync_done(server, run_start["id"])
                self.assertEqual(res["status"], "complete", res)
                self.assertEqual(res["errors"], [])
                self.assertTrue(rclone.has_dir("gdrive:Sub"))
                self.assertEqual(rclone.get_file("gdrive:Sub/child.txt"), b"child-after-mkdir-retry")

    def test_throttle_marker_classification(self) -> None:
        self.assertTrue(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.BAD_GATEWAY, "userRateLimitExceeded")))
        self.assertTrue(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.BAD_GATEWAY, "HTTP 429 Too Many Requests")))
        self.assertFalse(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.BAD_GATEWAY, "storageQuotaExceeded")))
        self.assertFalse(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.BAD_GATEWAY, "file_429_report.txt failed")))
        self.assertFalse(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.CONFLICT, "rate limit conflict")))


if __name__ == "__main__":
    unittest.main()
