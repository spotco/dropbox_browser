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
from tests.support import IsolatedPathsTestCase, TestServer, wait_until


class StatefulMultiRemoteRclone:
    """In-memory multi-remote rclone test double with exact byte storage and fault injection."""

    def __init__(self, initial: dict[str, dict[str, Any]] | None = None) -> None:
        self._lock = threading.Lock()
        # remotes[remote_prefix][rel_path] = {"type": "file"|"dir", "content": bytes, "mime": str, "size": int}
        self.remotes: dict[str, dict[str, dict[str, Any]]] = {}
        self.duplicates: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.errors: dict[str, str] = {}
        self.write_errors: dict[str, list[str]] = {}
        self.on_write_error: Any = None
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

    def set_file(self, target: str, content: bytes, *, mod_time: str = "2024-01-01T12:00:00Z", file_id: str = "") -> None:
        with self._lock:
            rk, rel = self._split(target)
            self._ensure_parents(rk, rel)
            rec: dict[str, Any] = {"type": "file", "content": content, "mod_time": mod_time}
            if file_id:
                rec["id"] = file_id
            self.remotes.setdefault(rk, {})[rel] = rec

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

    def lsjson(
        self,
        target: str,
        *,
        flight_key: Any = None,
        bypass_singleflight: bool = False,
        extra_args: tuple[str, ...] | list[str] = (),
        cancel_token: Any = None,
        timeout_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        del flight_key, bypass_singleflight, cancel_token, timeout_seconds
        with self._lock:
            self.calls.append({"cmd": "lsjson", "target": target, "extra_args": tuple(extra_args)})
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
                        "ModTime": rec.get("mod_time", "2024-01-01T12:00:00Z"),
                    }
                    if rec.get("id"):
                        row["ID"] = rec["id"]
                    if rec.get("mime"):
                        row["MimeType"] = rec["mime"]
                    rows.append(row)
                children[child] = rows
            out: list[dict[str, Any]] = []
            for name in sorted(children, key=str.casefold):
                out.extend(children[name])
            return out

    def run(self, *args: str, cancel_token: Any = None):
        from types import SimpleNamespace
        if args and args[0] == "lsjson":
            target = args[-1]
            try:
                items = self.lsjson(target, cancel_token=cancel_token)
                return SimpleNamespace(returncode=0, stdout=json.dumps(items).encode("utf-8"), stderr=b"")
            except BrowserError as exc:
                msg = str(exc).encode("utf-8")
                rc = 3 if "directory not found" in str(exc).lower() else 1
                return SimpleNamespace(returncode=rc, stdout=b"", stderr=msg)
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"unsupported command")

    def mkdir(
        self,
        target: str,
        *,
        cancel_token: RcloneCancelToken | None = None,
        before_attempt: Any = None,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> None:
        if cancel_token is not None and cancel_token.cancelled:
            from dropbox_browser.rclone import RcloneCancelled
            raise RcloneCancelled()
        if callable(before_attempt):
            before_attempt()
        err_to_raise: str | None = None
        with self._lock:
            self.calls.append({"cmd": "mkdir", "target": target, "extra_args": tuple(extra_args)})
            rk, rel = self._split(target)
            if rk in self.errors:
                raise BrowserError(HTTPStatus.BAD_GATEWAY, self.errors[rk])
            queued_errs = self.write_errors.get(rk)
            if queued_errs:
                err_to_raise = queued_errs.pop(0)
            elif rel:
                self._ensure_parents(rk, rel)
                self.remotes.setdefault(rk, {})[rel] = {"type": "dir"}
        if err_to_raise is not None:
            if callable(self.on_write_error):
                self.on_write_error("mkdir", target, err_to_raise)
            raise BrowserError(HTTPStatus.BAD_GATEWAY, err_to_raise)

    def copy_file_overwrite(
        self,
        source: str | Path,
        destination: str | Path,
        size_bytes: int | None = None,
        *,
        before_attempt: Any = None,
        ignore_times: bool = False,
        cancel_token: RcloneCancelToken | None = None,
        extra_args: tuple[str, ...] | list[str] = (),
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

        err_to_raise: str | None = None
        with self._lock:
            cmd = "rcat" if (not src_remote and dst_remote) else "copyto"
            self.calls.append({
                "cmd": cmd,
                "source": src_str,
                "destination": dst_str,
                "ignore_times": ignore_times,
                "size_bytes": size_bytes,
                "extra_args": tuple(extra_args),
            })
            if dst_remote:
                dst_rk, _ = self._split(dst_str)
                if dst_rk in self.errors:
                    raise BrowserError(HTTPStatus.BAD_GATEWAY, self.errors[dst_rk])
                queued_errs = self.write_errors.get(dst_rk)
                if queued_errs:
                    err_to_raise = queued_errs.pop(0)
            if err_to_raise is None:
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
        if err_to_raise is not None:
            if callable(self.on_write_error):
                self.on_write_error("copy", dst_str, err_to_raise)
            raise BrowserError(HTTPStatus.BAD_GATEWAY, err_to_raise)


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


class Phase4GeneralizedSyncTests(IsolatedPathsTestCase):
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
        listing_cache = ListingCacheManager(ttl_seconds=1800.0)
        folder_cache = FolderCacheManager(
            remote_state,  # type: ignore[arg-type]
            workers=1,
            ttl_seconds=float(14 * 24 * 60 * 60),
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

    def test_overwrite_retry_refuses_external_destination_replacement_and_metadata_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {"doc.txt": {"type": "file", "content": b"new-source-payload-12345", "id": "src-1", "mod_time": "2024-02-01T00:00:00Z"}},
                "gdrive:": {"doc.txt": {"type": "file", "content": b"old-gd", "id": "dst-v1", "mod_time": "2024-01-01T00:00:00Z"}},
            })
            # Attempt 1 hits throttle; before retry attempt 2 runs, external actor replaces
            # gdrive:doc.txt with SAME SIZE (6 bytes) but NEW provider ID/ModTime!
            rclone.write_errors["gdrive:"] = ["userRateLimitExceeded: rate limit"]
            def _mutate_on_throttle(op_kind: str, target: str, _err: str) -> None:
                if op_kind == "copy" and target == "gdrive:doc.txt":
                    rclone.set_file("gdrive:doc.txt", b"ext-v2", mod_time="2024-03-01T00:00:00Z", file_id="dst-v2")
            rclone.on_write_error = _mutate_on_throttle

            _, _, server = self._make_three_backend_server(tmpdir, rclone, workers=1)
            with server:
                st, payload = _post_form(server.base_url, "/sync", {
                    "path": "doc.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "gdrive", "enable_write_gdrive": "1",
                })
                self.assertEqual(st, HTTPStatus.CONFLICT)
                st2, payload2 = _post_form(server.base_url, "/sync", {
                    "path": "doc.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "gdrive", "enable_write_gdrive": "1",
                    "confirm_token": payload["confirm_token"],
                })
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                res = _wait_sync_done(server, payload2["id"])
                self.assertEqual(res["status"], "error", res)
                # External replacement bytes MUST be preserved untouched!
                self.assertEqual(rclone.get_file("gdrive:doc.txt"), b"ext-v2")
                # Exactly 1 copyto attempted (attempt 2 blocked by guard before calling copyto).
                copy_calls = [c for c in rclone.calls if c["cmd"] == "copyto" and c["destination"] == "gdrive:doc.txt"]
                self.assertEqual(len(copy_calls), 1)

    def test_pre_mkdir_guards_block_file_and_dir_mkdir_when_state_mutates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {
                    "Block": {"type": "dir"},
                    "Block/a.txt": {"type": "file", "content": b"first"},
                    "NewDir": {"type": "dir"},
                    "NewDir/nested.txt": {"type": "file", "content": b"nested"},
                },
                "gdrive:": {},
            })
            rclone.copy_started = threading.Event()
            rclone.copy_gate = threading.Event()
            _, _, server = self._make_three_backend_server(tmpdir, rclone, workers=1)
            with server:
                # 1. File copy with missing remote parent: if source disappears while queued,
                # ZERO mkdir and ZERO copyto calls run for that target!
                st, payload = _post_form(server.base_url, "/sync", {
                    "path": "Block/a.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "gdrive", "enable_write_gdrive": "1",
                })
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                self.assertTrue(rclone.copy_started.wait(timeout=5.0))
                # Queue a second single-file op for NewDir/nested.txt while worker is busy.
                st2, payload2 = _post_form(server.base_url, "/sync", {
                    "path": "NewDir/nested.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "gdrive", "enable_write_gdrive": "1",
                })
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                # Delete source NewDir/nested.txt before worker picks it up!
                rclone.remotes["dropbox:"].pop("NewDir/nested.txt", None)
                rclone.copy_gate.set()

                res1 = _wait_sync_done(server, payload["id"])
                res2 = _wait_sync_done(server, payload2["id"])
                self.assertEqual(res1["status"], "complete")
                self.assertEqual(res2["status"], "error")
                # ZERO mkdir calls for gdrive:NewDir!
                self.assertFalse(any(c["cmd"] == "mkdir" and c["target"] == "gdrive:NewDir" for c in rclone.calls))
                self.assertFalse(rclone.has_dir("gdrive:NewDir"))

                # 2. dir_copy throttle retry: if a file appears at destination before retry,
                # retry guard rejects BEFORE calling mkdir and preserves the file bytes!
                rclone.copy_started = None
                rclone.copy_gate = None
                rclone.remotes["dropbox:"]["DirRace"] = {"type": "dir"}
                rclone.write_errors["gdrive:"] = ["userRateLimitExceeded: rate limit"]
                def _turn_into_file(op_kind: str, target: str, _err: str) -> None:
                    if op_kind == "mkdir" and target == "gdrive:DirRace":
                        rclone.set_file("gdrive:DirRace", b"external-file-bytes")
                rclone.on_write_error = _turn_into_file

                pf = {
                    "path": "", "path_schema": "2", "action": "copy_all", "recursive": "0",
                    "source_backend": "dropbox", "dest_backend": "gdrive", "enable_write_gdrive": "1",
                }
                stp, psp = _post_form(server.base_url, "/sync-batch-plan", pf)
                self.assertEqual(stp, HTTPStatus.ACCEPTED)
                pres = _wait_sync_done(server, psp["id"])
                self.assertEqual(pres["status"], "complete")
                stb, rsb = _post_form(server.base_url, "/sync-batch", {**pf, "plan_token": pres["plan_token"]})
                self.assertEqual(stb, HTTPStatus.ACCEPTED)
                bres = _wait_sync_done(server, rsb["id"])
                self.assertEqual(bres["status"], "complete")
                self.assertTrue(bres["errors"])
                self.assertEqual(rclone.get_file("gdrive:DirRace"), b"external-file-bytes")
                # Only 1 mkdir attempted (attempt 2 blocked by guard before mkdir).
                mkdir_calls = [c for c in rclone.calls if c["cmd"] == "mkdir" and c["target"] == "gdrive:DirRace"]
                self.assertEqual(len(mkdir_calls), 1)

    def test_complete_sibling_reservation_prevents_translated_name_stealing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {
                    "track?.mp3": {"type": "file", "content": b"ascii-question-bytes"},
                    "track\uff1f.mp3": {"type": "file", "content": b"fullwidth-question-bytes"},
                    "Dir\uff1f": {"type": "dir"},
                    "Dir\uff1f/note.txt": {"type": "file", "content": b"fullwidth-dir-note"},
                    "Dir?": {"type": "dir"},
                    "Dir?/note.txt": {"type": "file", "content": b"ascii-dir-note"},
                },
                "gdrive:": {},
            })
            local_root, _, server = self._make_three_backend_server(tmpdir, rclone)
            # Local has exact fullwidth sibling track？.mp3 and Dir？/note.txt
            (local_root / "track\uff1f.mp3").write_bytes(b"exact-local-fullwidth")
            (local_root / "Dir\uff1f").mkdir()
            (local_root / "Dir\uff1f" / "note.txt").write_bytes(b"exact-local-nested")

            with server:
                # Syncing remote track?.mp3 -> local MUST NOT steal local track？.mp3!
                st, _ = _post_form(server.base_url, "/sync", {
                    "path": "track?.mp3", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "local", "enable_write_local": "1",
                })
                self.assertIn(st, {HTTPStatus.BAD_REQUEST, HTTPStatus.CONFLICT})
                self.assertEqual((local_root / "track\uff1f.mp3").read_bytes(), b"exact-local-fullwidth")

                # Syncing remote Dir?/note.txt -> local MUST NOT steal local Dir？/note.txt!
                st_nested, _ = _post_form(server.base_url, "/sync", {
                    "path": "Dir?/note.txt", "path_schema": "2", "kind": "file",
                    "source_backend": "dropbox", "dest_backend": "local", "enable_write_local": "1",
                })
                self.assertIn(st_nested, {HTTPStatus.BAD_REQUEST, HTTPStatus.CONFLICT})
                self.assertEqual((local_root / "Dir\uff1f" / "note.txt").read_bytes(), b"exact-local-nested")

    def test_adapter_capability_flags_applied_to_live_listing_and_transfer(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {
                    "item.txt": {"type": "file", "content": b"hello"},
                    "EmptyFolder": {"type": "dir"},
                },
                "gdrive:": {},
            })
            config = {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                    "gdrive": {
                        "Type": "rclone",
                        "Label": "GDrive",
                        "Root": "gdrive:",
                        "Capabilities": {
                            "SkipNativeDocs": True,
                            "SkipShortcuts": True,
                            "Encoding": "Slash,Del,Ctl",
                            "SupportsEmptyDirs": False,
                        },
                    },
                },
            }
            registry = build_backend_registry_from_config(config, rclone=rclone)
            app = DropboxBrowser(rclone, "dropbox:", None, backend_registry=registry)  # type: ignore[arg-type]
            sync_jobs = SyncJobManager(app, workers=1)
            app.sync_jobs = sync_jobs
            with TestServer(app) as server:
                pf = {
                    "path": "", "path_schema": "2", "action": "copy_all", "recursive": "1",
                    "source_backend": "dropbox", "dest_backend": "gdrive", "enable_write_gdrive": "1",
                }
                st, ps = _post_form(server.base_url, "/sync-batch-plan", pf)
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                pres = _wait_sync_done(server, ps["id"])
                self.assertEqual(pres["status"], "complete")
                # SupportsEmptyDirs=False -> EmptyFolder dir_copy is NOT planned!
                self.assertEqual(pres["plan"]["dir_count"], 0)
                self.assertEqual(pres["plan"]["create_count"], 1)

                st2, rs = _post_form(server.base_url, "/sync-batch", {**pf, "plan_token": pres["plan_token"]})
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                bres = _wait_sync_done(server, rs["id"])
                self.assertEqual(bres["status"], "complete")
                self.assertEqual(rclone.get_file("gdrive:item.txt"), b"hello")
                # Verify browse lsjson + sync lsjson + copyto received configured capability/encoding flags,
                # and --hash is passed on lsjson (never copyto) for SHA-256-capable backends like GDrive.
                with urlopen(f"{server.base_url}/browse/endpoints/listing?backend=gdrive&path=&path_schema=2", timeout=10) as resp:
                    self.assertEqual(resp.status, HTTPStatus.OK)
                gd_ls = [c for c in rclone.calls if c["cmd"] == "lsjson" and c["target"].startswith("gdrive:")]
                self.assertTrue(gd_ls)
                self.assertIn("--drive-skip-gdocs", gd_ls[-1]["extra_args"])
                self.assertIn("--drive-skip-shortcuts", gd_ls[-1]["extra_args"])
                self.assertIn("--drive-encoding", gd_ls[-1]["extra_args"])
                self.assertIn("--hash", gd_ls[-1]["extra_args"])
                gd_copy = [c for c in rclone.calls if c["cmd"] == "copyto" and c["destination"] == "gdrive:item.txt"]
                self.assertEqual(len(gd_copy), 1)
                self.assertIn("--drive-skip-gdocs", gd_copy[0]["extra_args"])
                self.assertIn("--drive-encoding", gd_copy[0]["extra_args"])
                self.assertNotIn("--hash", gd_copy[0]["extra_args"])

    def test_nested_batch_sync_reuses_validated_ancestors_and_avoids_redundant_mkdir_lsjson(self) -> None:
        """Batch syncing multiple files in a nested folder (dropbox -> gdrive) must not re-list
        non-leaf ancestors on every file or re-run full ancestor guards on mkdir attempt 1."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            dropbox_entries: dict[str, dict[str, Any]] = {
                "music": {"type": "dir"},
                "music/misc_2026": {"type": "dir"},
                "music/misc_2026/added": {"type": "dir"},
            }
            for i in range(1, 6):
                dropbox_entries[f"music/misc_2026/added/track_{i}.mp3"] = {
                    "type": "file",
                    "content": f"audio-bytes-{i}".encode("utf-8"),
                }
            rclone = StatefulMultiRemoteRclone({"dropbox:": dropbox_entries, "gdrive:": {}})
            config = {
                "DefaultBackend": "dropbox",
                "Backends": {
                    "dropbox": {"Type": "rclone", "Label": "Dropbox", "Root": "dropbox:"},
                    "gdrive": {"Type": "rclone", "Label": "GDrive", "Root": "gdrive:"},
                },
            }
            registry = build_backend_registry_from_config(config, rclone=rclone)
            app = DropboxBrowser(rclone, "dropbox:", None, backend_registry=registry)  # type: ignore[arg-type]
            app.sync_jobs = SyncJobManager(app, workers=1)
            with TestServer(app) as server:
                pf = {
                    "path": "music/misc_2026/added",
                    "path_schema": "2",
                    "action": "copy_all",
                    "recursive": "1",
                    "source_backend": "dropbox",
                    "dest_backend": "gdrive",
                    "enable_write_gdrive": "1",
                }
                st, ps = _post_form(server.base_url, "/sync-batch-plan", pf)
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                pres = _wait_sync_done(server, ps["id"])
                self.assertEqual(pres["status"], "complete")
                self.assertEqual(pres["plan"]["create_count"], 5)

                # Reset call log right before execution so we measure execution-only lsjson overhead.
                rclone.calls.clear()
                st2, rs = _post_form(server.base_url, "/sync-batch", {**pf, "plan_token": pres["plan_token"]})
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                bres = _wait_sync_done(server, rs["id"])
                self.assertEqual(bres["status"], "complete")

                for i in range(1, 6):
                    self.assertEqual(
                        rclone.get_file(f"gdrive:music/misc_2026/added/track_{i}.mp3"),
                        f"audio-bytes-{i}".encode("utf-8"),
                    )

                ls_calls = [c["target"] for c in rclone.calls if c["cmd"] == "lsjson"]
                # Non-leaf ancestors must NOT be re-listed for every file or every mkdir attempt!
                # (1 in confirm + 1 on file 1 pre-mkdir + 1 on file 1 post-mkdir = at most 3; 0 on files 2..5!)
                self.assertLessEqual(ls_calls.count("dropbox:"), 2, f"Excessive dropbox: lsjson calls: {ls_calls}")
                self.assertLessEqual(ls_calls.count("dropbox:music"), 2, f"Excessive dropbox:music lsjson calls: {ls_calls}")
                self.assertLessEqual(ls_calls.count("gdrive:"), 3, f"Excessive gdrive: lsjson calls: {ls_calls}")
                self.assertLessEqual(ls_calls.count("gdrive:music"), 2, f"Excessive gdrive:music lsjson calls: {ls_calls}")
                # Total execution lsjson calls for 5 files in a 3-deep folder should stay <= 24 (was 67!).
                self.assertLessEqual(len(ls_calls), 24, f"Too many execution lsjson calls ({len(ls_calls)}): {ls_calls}")

    def test_throttle_marker_classification(self) -> None:
        self.assertTrue(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.BAD_GATEWAY, "userRateLimitExceeded")))
        self.assertTrue(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.BAD_GATEWAY, "HTTP 429 Too Many Requests")))
        self.assertFalse(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.BAD_GATEWAY, "storageQuotaExceeded")))
        self.assertFalse(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.BAD_GATEWAY, "file_429_report.txt failed")))
        self.assertFalse(is_retryable_provider_throttle_error(BrowserError(HTTPStatus.CONFLICT, "rate limit conflict")))

    def test_post_sync_status_refresh_single_and_batch_selected_and_nonselected_under_bg_crawl(self) -> None:
        """After single-file and batch dropbox -> gdrive uploads, gdrive status must
        update cleanly for selected (gdrive), non-selected (dropbox, local), and parent
        views—even when tier-1 background recursive crawl jobs are queued."""
        from dropbox_browser.foldercache import PRIORITY_TIER_ACTIVE_RECURSIVE

        def _get_json(base_url: str, path: str) -> tuple[int, dict[str, Any]]:
            req = Request(base_url + path, method="GET")
            with urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = StatefulMultiRemoteRclone({
                "dropbox:": {
                    "anime": {"type": "dir"},
                    "anime/Batch": {"type": "dir"},
                    "anime/Batch/Season 1": {"type": "dir"},
                    "anime/Batch/Season 1/ep01.mkv": {"type": "file", "content": b"ep01-bytes"},
                    "anime/Batch/Season 1/ep02.mkv": {"type": "file", "content": b"ep02-bytes"},
                    "anime/Batch/Season 1/ep03.mkv": {"type": "file", "content": b"ep03-bytes"},
                    "slow_bg_1": {"type": "dir"},
                    "slow_bg_1/a.bin": {"type": "file", "content": b"a"},
                    "slow_bg_2": {"type": "dir"},
                    "slow_bg_2/b.bin": {"type": "file", "content": b"b"},
                    "slow_bg_3": {"type": "dir"},
                    "slow_bg_3/c.bin": {"type": "file", "content": b"c"},
                },
                "gdrive:": {},
            })
            # Make slow_bg_* lsjson block until released so tier-1 recursive crawls
            # starve tier-2 current-folder comparison when priority is too low.
            bg1_entered = threading.Event()
            bg1_release = threading.Event()
            bg_all_release = threading.Event()
            orig_lsjson = rclone.lsjson

            def _gated_lsjson(*args, **kwargs):
                remote_path = args[0] if args else kwargs.get("target", "")
                if remote_path == "dropbox:slow_bg_1":
                    bg1_entered.set()
                    bg1_release.wait(timeout=4.0)
                elif remote_path == "dropbox:slow_bg_2":
                    bg_all_release.wait(timeout=4.0)
                return orig_lsjson(*args, **kwargs)

            rclone.lsjson = _gated_lsjson
            _, app, server = self._make_three_backend_server(tmpdir, rclone)
            try:
                with server:
                    # Prime initial listing of Season 1 on dropbox (gdrive missing)
                    st0, body0 = _get_json(
                        server.base_url,
                        "/browse/endpoints/listing?path=anime%2FBatch%2FSeason+1&path_schema=2",
                    )
                    self.assertEqual(st0, HTTPStatus.OK)
                    rows0 = {r["display_name"]: r for r in body0["rows"]}
                    self.assertIn(rows0["ep01.mkv"]["replicas"]["gdrive"]["state"], {"missing", "unknown"})

                    # 1. Single-file upload dropbox -> gdrive (ep01.mkv) with dropbox selected
                    st_s, ps_s = _post_form(server.base_url, "/sync", {
                        "path": "anime/Batch/Season 1/ep01.mkv",
                        "path_schema": "2",
                        "kind": "file",
                        "source_backend": "dropbox",
                        "dest_backend": "gdrive",
                        "enable_write_gdrive": "1",
                    })
                    self.assertEqual(st_s, HTTPStatus.ACCEPTED)
                    res_s = _wait_sync_done(server, ps_s["id"])
                    self.assertEqual(res_s["status"], "complete")

                    # Fill the sole folder-cache worker with a tier-1 recursive crawl (slow_bg_1)
                    # and queue slow_bg_2 at tier 1. Then trigger post-sync refresh and release slow_bg_1:
                    # gdrive current-folder comparison MUST run BEFORE slow_bg_2 (not starve at tier 2)!
                    older_ts = time.time() - 5.0
                    bg_consumer = app.folder_cache.browse_consumer("slow_bg_1", "bg-tab", backend_id="dropbox")
                    app.folder_cache.request_for_backend("dropbox", "slow_bg_1", older_ts, priority_tier=PRIORITY_TIER_ACTIVE_RECURSIVE, consumer=bg_consumer)
                    self.assertTrue(bg1_entered.wait(timeout=3.0), "slow_bg_1 did not start")
                    app.folder_cache.request_for_backend("dropbox", "slow_bg_2", older_ts, priority_tier=PRIORITY_TIER_ACTIVE_RECURSIVE, consumer=bg_consumer)

                    # Trigger post-sync listing refresh on dropbox (non-selected dest gdrive), then free the worker
                    st_first, _ = _get_json(
                        server.base_url,
                        "/browse/endpoints/listing?path=anime%2FBatch%2FSeason+1&path_schema=2",
                    )
                    self.assertEqual(st_first, HTTPStatus.OK)
                    bg1_release.set()

                    deadline = time.monotonic() + 2.0
                    ep01_gdrive = None
                    while time.monotonic() < deadline:
                        st_l, body_l = _get_json(
                            server.base_url,
                            "/browse/endpoints/listing?path=anime%2FBatch%2FSeason+1&path_schema=2",
                        )
                        self.assertEqual(st_l, HTTPStatus.OK)
                        row_map = {r["display_name"]: r for r in body_l["rows"]}
                        if row_map["ep01.mkv"]["replicas"]["gdrive"]["state"] == "present":
                            ep01_gdrive = row_map["ep01.mkv"]["replicas"]["gdrive"]
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(
                        ep01_gdrive,
                        "gdrive status for ep01.mkv starved behind tier-1 background crawls after upload!",
                    )
                    self.assertEqual(ep01_gdrive["equality_group"], "A")
                    bg_all_release.set()

                    # 2. Batch upload dropbox -> gdrive (ep02.mkv + ep03.mkv)
                    pf = {
                        "path": "anime/Batch/Season 1",
                        "path_schema": "2",
                        "action": "copy_all",
                        "recursive": "0",
                        "source_backend": "dropbox",
                        "dest_backend": "gdrive",
                        "enable_write_gdrive": "1",
                    }
                    stp, psp = _post_form(server.base_url, "/sync-batch-plan", pf)
                    self.assertEqual(stp, HTTPStatus.ACCEPTED)
                    pres = _wait_sync_done(server, psp["id"])
                    self.assertEqual(pres["status"], "complete")
                    stb, rsb = _post_form(server.base_url, "/sync-batch", {**pf, "plan_token": pres["plan_token"]})
                    self.assertEqual(stb, HTTPStatus.ACCEPTED)
                    bres = _wait_sync_done(server, rsb["id"])
                    self.assertEqual(bres["status"], "complete")

                    # Check non-selected dest (dropbox active)
                    deadline = time.monotonic() + 2.5
                    all_present_db = False
                    while time.monotonic() < deadline:
                        _, b_db = _get_json(
                            server.base_url,
                            "/browse/endpoints/listing?path=anime%2FBatch%2FSeason+1&path_schema=2",
                        )
                        rmap = {r["display_name"]: r for r in b_db["rows"]}
                        if all(rmap[f]["replicas"]["gdrive"]["state"] == "present" for f in ("ep01.mkv", "ep02.mkv", "ep03.mkv")):
                            all_present_db = True
                            break
                        time.sleep(0.05)
                    self.assertTrue(all_present_db, "Batch upload did not update gdrive status on dropbox view")

                    # Check selected dest (gdrive active)
                    st_g, b_gd = _get_json(
                        server.base_url,
                        "/browse/endpoints/listing?backend=gdrive&path=anime%2FBatch%2FSeason+1&path_schema=2",
                    )
                    self.assertEqual(st_g, HTTPStatus.OK)
                    rmap_gd = {r["display_name"]: r for r in b_gd["rows"]}
                    for fname in ("ep01.mkv", "ep02.mkv", "ep03.mkv"):
                        self.assertEqual(rmap_gd[fname]["replicas"]["gdrive"]["state"], "present")
                        self.assertEqual(rmap_gd[fname]["replicas"]["gdrive"]["equality_group"], "A")

                    # Check neither-selected view (local active)
                    st_loc, b_loc = _get_json(
                        server.base_url,
                        "/browse/endpoints/listing?backend=local&path=anime%2FBatch%2FSeason+1&path_schema=2",
                    )
                    self.assertEqual(st_loc, HTTPStatus.OK)
                    rmap_loc = {r["display_name"]: r for r in b_loc["rows"]}
                    for fname in ("ep01.mkv", "ep02.mkv", "ep03.mkv"):
                        self.assertEqual(rmap_loc[fname]["replicas"]["gdrive"]["state"], "present")

                    # Check parent folder view (anime/Batch -> Season 1 folder row updates to G:A!)
                    deadline = time.monotonic() + 3.0
                    s1_equal = False
                    while time.monotonic() < deadline:
                        _, b_par = _get_json(
                            server.base_url,
                            "/browse/endpoints/listing?path=anime%2FBatch&path_schema=2",
                        )
                        pmap = {r["display_name"]: r for r in b_par["rows"]}
                        s1_rep = pmap["Season 1"]["replicas"]["gdrive"]
                        if s1_rep["state"] == "present" and s1_rep.get("equality_group") == "A":
                            s1_equal = True
                            break
                        _get_json(
                            server.base_url,
                            "/folder-info?paths=anime%2FBatch%2FSeason+1&current=anime%2FBatch&path_schema=2",
                        )
                        time.sleep(0.05)
                    self.assertTrue(s1_equal, "Parent folder row Season 1 did not update to G:A after batch upload")
            finally:
                bg1_release.set()
                bg_all_release.set()
                app.folder_cache.shutdown()

    def test_large_flat_folder_guard_uses_lsjson_entry_and_preserves_safety_checks(self) -> None:
        """Per-file guards in batch execution must use targeted O(1) lsjson_entry
        lookups instead of re-listing the entire leaf directory (e.g. Camera Uploads),
        while still refusing externally appearing destinations, propagating cancel_token,
        and falling back to full lsjson for names containing newlines."""

        class _EntryAwareRclone(StatefulMultiRemoteRclone):
            supports_lsjson_entry = True

            def __init__(self, initial: dict[str, dict[str, Any]]) -> None:
                super().__init__(initial)
                self.entry_calls: list[dict[str, Any]] = []

            def lsjson_entry(
                self,
                parent_target: str,
                name: str,
                *,
                extra_args: tuple[str, ...] | list[str] = (),
                cancel_token: RcloneCancelToken | None = None,
                timeout_seconds: float | None = None,
            ) -> list[dict[str, Any]]:
                del timeout_seconds
                with self._lock:
                    self.entry_calls.append({
                        "parent": parent_target,
                        "name": name,
                        "extra_args": tuple(extra_args),
                        "has_cancel_token": cancel_token is not None,
                    })
                    rk, rel_dir = self._split(parent_target)
                    bucket = self.remotes.get(rk, {})
                    full_rel = f"{rel_dir}/{name}" if rel_dir else name
                    rec = bucket.get(full_rel)
                    if rec is None:
                        return []
                    is_dir = rec.get("type") == "dir"
                    return [{
                        "Name": name,
                        "Path": name,
                        "IsDir": is_dir,
                        "Size": 0 if is_dir else rec.get("size", len(rec.get("content", b""))),
                        "ModTime": rec.get("mod_time", "2024-01-01T12:00:00Z"),
                        **({"ID": rec["id"]} if rec.get("id") else {}),
                    }]

        with tempfile.TemporaryDirectory() as tmpdir:
            rclone = _EntryAwareRclone({
                "dropbox:": {
                    "Camera Uploads/a.jpg": {"type": "file", "content": b"photo-a"},
                    "Camera Uploads/b.jpg": {"type": "file", "content": b"photo-b"},
                    "Camera Uploads/line\nbreak.jpg": {"type": "file", "content": b"photo-nl"},
                },
                "gdrive:": {
                    "Camera Uploads": {"type": "dir"},
                },
            })
            rclone.copy_started = threading.Event()
            rclone.copy_gate = threading.Event()
            _, _, server = self._make_three_backend_server(tmpdir, rclone, workers=1)
            with server:
                pf = {
                    "path": "Camera Uploads",
                    "path_schema": "2",
                    "action": "copy_all",
                    "recursive": "1",
                    "source_backend": "dropbox",
                    "dest_backend": "gdrive",
                    "enable_write_gdrive": "1",
                }
                st, ps = _post_form(server.base_url, "/sync-batch-plan", pf)
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                pres = _wait_sync_done(server, ps["id"])
                self.assertEqual(pres["status"], "complete")

                rclone.calls.clear()
                rclone.entry_calls.clear()
                st2, rs = _post_form(server.base_url, "/sync-batch", {**pf, "plan_token": pres["plan_token"]})
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                self.assertTrue(rclone.copy_started.wait(timeout=5.0))
                # Externally appear on gdrive before b.jpg runs -> must still be refused!
                rclone.set_file("gdrive:Camera Uploads/b.jpg", b"external-do-not-overwrite")
                rclone.copy_gate.set()
                bres = _wait_sync_done(server, rs["id"])
                self.assertEqual(bres["status"], "complete")

                self.assertEqual(rclone.get_file("gdrive:Camera Uploads/a.jpg"), b"photo-a")
                self.assertEqual(rclone.get_file("gdrive:Camera Uploads/b.jpg"), b"external-do-not-overwrite")
                self.assertEqual(rclone.get_file("gdrive:Camera Uploads/line\nbreak.jpg"), b"photo-nl")
                self.assertEqual(bres["targets"]["gdrive"]["succeeded"], 2)
                self.assertEqual(bres["targets"]["gdrive"]["failed"], 1)

                # Confirm a.jpg and b.jpg used lsjson_entry (with cancel_token), not full leaf lsjson!
                entry_names = {(c["parent"], c["name"]) for c in rclone.entry_calls}
                self.assertIn(("dropbox:Camera Uploads", "a.jpg"), entry_names)
                self.assertIn(("gdrive:Camera Uploads", "a.jpg"), entry_names)
                self.assertIn(("dropbox:Camera Uploads", "b.jpg"), entry_names)
                self.assertIn(("gdrive:Camera Uploads", "b.jpg"), entry_names)
                self.assertTrue(all(c["has_cancel_token"] for c in rclone.entry_calls))
                # Newline filename must fall back cleanly to full lsjson instead of lsjson_entry.
                self.assertNotIn(("dropbox:Camera Uploads", "line\nbreak.jpg"), entry_names)
                self.assertNotIn(("gdrive:Camera Uploads", "line\nbreak.jpg"), entry_names)
                # Execution-phase leaf lsjson calls: 1 each from revalidate + 1 each for newline fallback
                # (+ 1 post-sync gdrive re-warm because b.jpg failed and marked the parent uncertain).
                exec_ls = [c["target"] for c in rclone.calls if c["cmd"] == "lsjson"]
                self.assertEqual(exec_ls.count("dropbox:Camera Uploads"), 2, exec_ls)
                self.assertLessEqual(exec_ls.count("gdrive:Camera Uploads"), 3, exec_ls)

    def test_entry_lookup_skips_case_insensitive_dest_local_source_and_bucket_remotes(self) -> None:
        """lsjson_entry must NOT be used on:
        - case-insensitive destinations (e.g. Dropbox echoes queried casing / misses NFKC),
        - local -> remote destinations (avoids extra wasted RPC before full sibling reservation),
        - arbitrary/bucket remotes without verified ErrorIsDir semantics."""

        class _EchoEntryRclone(StatefulMultiRemoteRclone):
            supports_lsjson_entry = True

            def __init__(self, initial: dict[str, dict[str, Any]]) -> None:
                super().__init__(initial)
                self.entry_calls: list[tuple[str, str]] = []

            def lsjson_entry(
                self,
                parent_target: str,
                name: str,
                *,
                extra_args: tuple[str, ...] | list[str] = (),
                cancel_token: RcloneCancelToken | None = None,
                timeout_seconds: float | None = None,
            ) -> list[dict[str, Any]]:
                del extra_args, cancel_token, timeout_seconds
                with self._lock:
                    self.entry_calls.append((parent_target, name))
                    rk, rel_dir = self._split(parent_target)
                    bucket = self.remotes.get(rk, {})
                    full_rel = f"{rel_dir}/{name}" if rel_dir else name
                    rec = bucket.get(full_rel)
                    if rec is None and rk == "dropbox:":
                        # Model live Dropbox case-insensitive echo of queried casing.
                        for path, candidate in bucket.items():
                            if path.casefold() == full_rel.casefold():
                                rec = candidate
                                break
                    if rec is None:
                        return []
                    is_dir = rec.get("type") == "dir"
                    return [{
                        "Name": name,
                        "Path": name,
                        "IsDir": is_dir,
                        "Size": 0 if is_dir else rec.get("size", len(rec.get("content", b""))),
                        "ModTime": rec.get("mod_time", "2024-01-01T12:00:00Z"),
                    }]

        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. gdrive -> dropbox case-mismatch overwrite must preserve canonical Dropbox target
            #    and skip lsjson_entry on the case-insensitive Dropbox destination.
            rclone = _EchoEntryRclone({
                "gdrive:": {"Photos/IMG_0001.JPG": {"type": "file", "content": b"new-bigger-photo"}},
                "dropbox:": {"Photos/img_0001.jpg": {"type": "file", "content": b"old"}},
            })
            local_root, _, server = self._make_three_backend_server(tmpdir, rclone, workers=1)
            with server:
                pf = {
                    "path": "Photos",
                    "path_schema": "2",
                    "action": "copy_all",
                    "recursive": "1",
                    "source_backend": "gdrive",
                    "dest_backend": "dropbox",
                    "enable_write_dropbox": "1",
                }
                st, ps = _post_form(server.base_url, "/sync-batch-plan", pf)
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                pres = _wait_sync_done(server, ps["id"])
                self.assertEqual(pres["status"], "complete")
                self.assertEqual(pres["plan"]["overwrite_count"], 1)

                rclone.entry_calls.clear()
                st2, rs = _post_form(server.base_url, "/sync-batch", {**pf, "plan_token": pres["plan_token"]})
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                bres = _wait_sync_done(server, rs["id"])
                self.assertEqual(bres["status"], "complete")
                self.assertEqual(bres["targets"]["dropbox"]["succeeded"], 1)
                self.assertEqual(rclone.get_file("dropbox:Photos/img_0001.jpg"), b"new-bigger-photo")
                # gdrive source used lsjson_entry; dropbox dest did NOT.
                self.assertIn(("gdrive:Photos", "IMG_0001.JPG"), rclone.entry_calls)
                self.assertFalse(any(p.startswith("dropbox:") for p, _ in rclone.entry_calls), rclone.entry_calls)

                # 2. local -> gdrive new file must skip lsjson_entry on destination.
                (local_root / "Photos").mkdir(parents=True, exist_ok=True)
                (local_root / "Photos" / "local_only.jpg").write_bytes(b"local-bytes")
                pf_loc = {
                    "path": "Photos",
                    "path_schema": "2",
                    "action": "copy_all",
                    "recursive": "1",
                    "source_backend": "local",
                    "dest_backend": "gdrive",
                    "enable_write_gdrive": "1",
                }
                st3, ps3 = _post_form(server.base_url, "/sync-batch-plan", pf_loc)
                self.assertEqual(st3, HTTPStatus.ACCEPTED)
                pres3 = _wait_sync_done(server, ps3["id"])
                self.assertEqual(pres3["status"], "complete")
                rclone.entry_calls.clear()
                st4, rs4 = _post_form(server.base_url, "/sync-batch", {**pf_loc, "plan_token": pres3["plan_token"]})
                self.assertEqual(st4, HTTPStatus.ACCEPTED)
                bres4 = _wait_sync_done(server, rs4["id"])
                self.assertEqual(bres4["status"], "complete")
                self.assertEqual(rclone.entry_calls, [])

        # 3. Bucket-like/arbitrary rclone remote must skip lsjson_entry on both source and dest.
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone_s3 = _EchoEntryRclone({
                "s3a:": {"bucket/file.jpg": {"type": "file", "content": b"s3-data"}},
                "s3b:": {},
            })
            config_s3 = {
                "DefaultBackend": "s3a",
                "Backends": {
                    "s3a": {"Type": "rclone", "Label": "S3A", "Root": "s3a:", "Capabilities": {"CaseSensitive": True}},
                    "s3b": {"Type": "rclone", "Label": "S3B", "Root": "s3b:", "Capabilities": {"CaseSensitive": True}},
                },
            }
            reg_s3 = build_backend_registry_from_config(config_s3, rclone=rclone_s3)
            app_s3 = DropboxBrowser(rclone_s3, "s3a:", None, backend_registry=reg_s3)  # type: ignore[arg-type]
            app_s3.sync_jobs = SyncJobManager(app_s3, workers=1)
            with TestServer(app_s3) as server_s3:
                pf_s3 = {
                    "path": "bucket",
                    "path_schema": "2",
                    "action": "copy_all",
                    "recursive": "1",
                    "source_backend": "s3a",
                    "dest_backend": "s3b",
                    "enable_write_s3b": "1",
                }
                st, ps = _post_form(server_s3.base_url, "/sync-batch-plan", pf_s3)
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                pres = _wait_sync_done(server_s3, ps["id"])
                self.assertEqual(pres["status"], "complete")
                rclone_s3.entry_calls.clear()
                st2, rs = _post_form(server_s3.base_url, "/sync-batch", {**pf_s3, "plan_token": pres["plan_token"]})
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                bres = _wait_sync_done(server_s3, rs["id"])
                self.assertEqual(bres["status"], "complete")
                self.assertEqual(rclone_s3.get_file("s3b:bucket/file.jpg"), b"s3-data")
                self.assertEqual(rclone_s3.entry_calls, [])

        # 4. File-vs-directory conflict via lsjson_entry IsDir: True fails closed during guard!
        with tempfile.TemporaryDirectory() as tmpdir:
            rclone_dc = _EchoEntryRclone({
                "dropbox:": {
                    "Folder/a_first.jpg": {"type": "file", "content": b"first-bytes"},
                    "Folder/b_clash.jpg": {"type": "file", "content": b"file-bytes"},
                },
                "gdrive:": {"Folder": {"type": "dir"}},
            })
            rclone_dc.copy_started = threading.Event()
            rclone_dc.copy_gate = threading.Event()
            _, _, server_dc = self._make_three_backend_server(tmpdir, rclone_dc, workers=1)
            with server_dc:
                pf_dc = {
                    "path": "Folder",
                    "path_schema": "2",
                    "action": "copy_all",
                    "recursive": "1",
                    "source_backend": "dropbox",
                    "dest_backend": "gdrive",
                    "enable_write_gdrive": "1",
                }
                st, ps = _post_form(server_dc.base_url, "/sync-batch-plan", pf_dc)
                self.assertEqual(st, HTTPStatus.ACCEPTED)
                pres = _wait_sync_done(server_dc, ps["id"])
                self.assertEqual(pres["status"], "complete")
                st2, rs = _post_form(server_dc.base_url, "/sync-batch", {**pf_dc, "plan_token": pres["plan_token"]})
                self.assertEqual(st2, HTTPStatus.ACCEPTED)
                self.assertTrue(rclone_dc.copy_started.wait(timeout=5.0))
                # Externally turn gdrive:Folder/b_clash.jpg into a directory after confirm!
                rclone_dc.remotes["gdrive:"]["Folder/b_clash.jpg"] = {"type": "dir"}
                rclone_dc.copy_gate.set()
                bres = _wait_sync_done(server_dc, rs["id"])
                self.assertEqual(bres["status"], "complete")
                self.assertEqual(bres["targets"]["gdrive"]["succeeded"], 1)
                self.assertEqual(bres["targets"]["gdrive"]["failed"], 1)
                self.assertIn(("gdrive:Folder", "b_clash.jpg"), rclone_dc.entry_calls)


if __name__ == "__main__":
    unittest.main()
