"""M0a.5 queued sync execution and retry safety tests (confinement and no-unapproved-overwrite)."""
from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
import threading

from dropbox_browser import syncstate
from dropbox_browser.errors import BrowserError
from dropbox_browser.paths import CanonicalPathError

try:
    from tests.app_test_support import AppTestCase
    from tests.support import (
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        wait_until,
    )
except ImportError:
    from app_test_support import AppTestCase
    from support import (
        SimulatedLsjsonResponse,
        SimulatedRclone,
        TestServer,
        wait_until,
    )


def _file(name: str, size: int) -> dict[str, object]:
    return {
        "Name": name,
        "Path": name,
        "IsDir": False,
        "Size": size,
        "ModTime": "2024-01-01T12:00:00Z",
    }


def _delete_calls(rclone: SimulatedRclone) -> list[dict[str, object]]:
    return [call for call in rclone.calls if call["args"][0] in {"delete", "deletefile", "purge", "rmdir"}]


class M0a5SyncExecutionSafetyTests(AppTestCase):
    def _wait_status(self, server: TestServer, op_id: str) -> dict[str, object]:
        return wait_until(
            lambda: server.get_json("/sync-status?id=" + op_id)
            if server.get_json("/sync-status?id=" + op_id).get("status") != "running"
            else None,
            description=f"sync op {op_id}",
        )

    def test_queued_dropbox_to_local_refuses_overwrite_when_destination_appears_after_confirm(self) -> None:
        local_root = self.create_local_root({})
        rclone = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[_file("first.txt", 5), _file("second.txt", 6)]),
                ],
            },
            cat_data={
                "dropbox:first.txt": b"first",
                "dropbox:second.txt": b"second",
            },
        )
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        original_copy = rclone.copy_file_overwrite
        first_started = threading.Event()
        release_first = threading.Event()

        def gated_copy(source: str | Path, destination: str | Path, size_bytes: int | None = None) -> None:
            if str(source) == "dropbox:first.txt":
                first_started.set()
                release_first.wait(timeout=5.0)
            original_copy(source, destination, size_bytes=size_bytes)

        rclone.copy_file_overwrite = gated_copy  # type: ignore[method-assign]
        fields = {
            "path": "",
            "action": "dropbox_only_to_local_all",
            "recursive": "0",
            "enable_to_local": "1",
        }
        with TestServer(app) as server:
            planned = self._wait_status(server, server.post_json("/sync-batch-plan", fields)["id"])
            self.assertEqual(planned["status"], "complete")
            run = server.post_json("/sync-batch", {**fields, "plan_token": str(planned["plan_token"])})
            self.assertTrue(first_started.wait(timeout=5.0))
            # While second.txt is queued behind first.txt, a local file appears at destination.
            (local_root / "second.txt").write_bytes(b"preexisting-user-data")
            release_first.set()
            finished = self._wait_status(server, run["id"])

        self.assertEqual((local_root / "first.txt").read_bytes(), b"first")
        self.assertEqual((local_root / "second.txt").read_bytes(), b"preexisting-user-data")
        errors = finished.get("errors") or []
        self.assertEqual(len(errors), 1)
        self.assertIn("second.txt", str(errors[0]))
        self.assertIn("unapproved overwrite", str(errors[0]).casefold())
        self.assertEqual(_delete_calls(rclone), [])

    def test_queued_local_to_dropbox_retry_refuses_overwrite_when_remote_appears(self) -> None:
        local_root = self.create_local_root({"upload.txt": b"local-bytes"})
        rclone = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[]),  # plan
                    SimulatedLsjsonResponse(items=[]),  # confirm
                    SimulatedLsjsonResponse(items=[]),  # attempt 1 pre-check
                    SimulatedLsjsonResponse(items=[_file("upload.txt", 13)]),  # retry pre-check
                ],
            },
            cat_data={"dropbox:upload.txt": b"remote-winner"},
        )
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        app.sync_jobs.throttle_retry_delays = (0.05,)
        original_copy = rclone.copy_file_overwrite
        attempts = 0

        def throttle_first(source: str | Path, destination: str | Path, size_bytes: int | None = None) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise BrowserError(
                    HTTPStatus.BAD_GATEWAY,
                    "dropbox upload failed: too_many_write_operations, please retry",
                )
            original_copy(source, destination, size_bytes=size_bytes)

        rclone.copy_file_overwrite = throttle_first  # type: ignore[method-assign]
        fields = {
            "path": "",
            "action": "local_to_dropbox_all",
            "recursive": "0",
            "enable_write_dropbox": "1",
        }
        with TestServer(app) as server:
            planned = self._wait_status(server, server.post_json("/sync-batch-plan", fields)["id"])
            self.assertEqual(planned["status"], "complete")
            run = server.post_json("/sync-batch", {**fields, "plan_token": str(planned["plan_token"])})
            finished = self._wait_status(server, run["id"])

        self.assertEqual(attempts, 1)
        self.assertEqual(rclone.cat_data["dropbox:upload.txt"], b"remote-winner")
        errors = finished.get("errors") or []
        self.assertEqual(len(errors), 1)
        self.assertIn("upload.txt", str(errors[0]))
        self.assertIn("retry", str(errors[0]).casefold())
        self.assertEqual(_delete_calls(rclone), [])

    def test_queued_local_to_dropbox_retry_refuses_mutated_local_size(self) -> None:
        local_root = self.create_local_root({"mutated.txt": b"12345"})
        rclone = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[])]})
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        app.sync_jobs.throttle_retry_delays = (0.05,)
        original_copy = rclone.copy_file_overwrite
        attempts = 0

        def throttle_then_mutate(source: str | Path, destination: str | Path, size_bytes: int | None = None) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                (local_root / "mutated.txt").write_bytes(b"1234567890")
                raise BrowserError(
                    HTTPStatus.BAD_GATEWAY,
                    "dropbox upload failed: too_many_write_operations, please retry",
                )
            original_copy(source, destination, size_bytes=size_bytes)

        rclone.copy_file_overwrite = throttle_then_mutate  # type: ignore[method-assign]
        fields = {
            "path": "",
            "action": "local_to_dropbox_all",
            "recursive": "0",
            "enable_write_dropbox": "1",
        }
        with TestServer(app) as server:
            planned = self._wait_status(server, server.post_json("/sync-batch-plan", fields)["id"])
            run = server.post_json("/sync-batch", {**fields, "plan_token": str(planned["plan_token"])})
            finished = self._wait_status(server, run["id"])

        self.assertEqual(attempts, 1)
        self.assertNotIn("dropbox:mutated.txt", rclone.cat_data)
        errors = finished.get("errors") or []
        self.assertEqual(len(errors), 1)
        self.assertIn("changed before execution", str(errors[0]).casefold())

    def test_execution_rejects_local_path_escaping_local_root(self) -> None:
        local_root = self.create_local_root({"inside.txt": b"ok"})
        outside_dir = local_root.parent / "outside"
        outside_dir.mkdir(parents=True, exist_ok=True)
        outside_file = outside_dir / "escape.txt"
        outside_file.write_bytes(b"secret")
        rclone = SimulatedRclone({"dropbox:": [SimulatedLsjsonResponse(items=[])]}, cat_data={"dropbox:escape.txt": b"x"})
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)

        with self.assertRaises(BrowserError) as upload_err:
            app.execute_sync_operation(
                "local_to_dropbox",
                {
                    "path": "escape.txt",
                    "local_path": str(outside_file),
                    "remote_path": "dropbox:escape.txt",
                    "size": 6,
                },
            )
        self.assertEqual(upload_err.exception.status, HTTPStatus.CONFLICT)
        self.assertEqual(rclone.calls, [])

        with self.assertRaises(BrowserError) as download_err:
            app.execute_sync_operation(
                "dropbox_to_local",
                {
                    "path": "escape.txt",
                    "local_path": str(outside_dir / "written.txt"),
                    "remote_path": "dropbox:escape.txt",
                    "size": 1,
                    "local_exists": False,
                },
            )
        self.assertEqual(download_err.exception.status, HTTPStatus.CONFLICT)
        self.assertFalse((outside_dir / "written.txt").exists())

        with self.assertRaises(BrowserError) as dir_err:
            app.execute_sync_operation(
                "local_dir_to_dropbox",
                {
                    "path": "escape",
                    "local_path": str(outside_dir),
                    "remote_path": "dropbox:escape",
                },
            )
        self.assertEqual(dir_err.exception.status, HTTPStatus.CONFLICT)
        self.assertEqual(rclone.calls, [])

    def test_execution_rejects_symlink_escape_when_supported(self) -> None:
        local_root = self.create_local_root({})
        outside_dir = local_root.parent / "outside-symlink-target"
        outside_dir.mkdir(parents=True, exist_ok=True)
        link_dir = local_root / "linked"
        try:
            link_dir.symlink_to(outside_dir, target_is_directory=True)
        except OSError:
            self.skipTest("OS/user policy does not permit creating directory symlinks")

        rclone = SimulatedRclone(
            {"dropbox:": [SimulatedLsjsonResponse(items=[])]},
            cat_data={"dropbox:linked/payload.txt": b"payload"},
        )
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        with self.assertRaises((CanonicalPathError, BrowserError)):
            app.execute_sync_operation(
                "dropbox_to_local",
                {
                    "path": "linked/payload.txt",
                    "local_path": str(link_dir / "payload.txt"),
                    "remote_path": "dropbox:linked/payload.txt",
                    "size": 7,
                    "local_exists": False,
                },
            )
        self.assertFalse((outside_dir / "payload.txt").exists())
        self.assertEqual(rclone.calls, [])

    def test_queued_local_to_dropbox_attempt1_refuses_overwrite_when_remote_appears_while_queued(self) -> None:
        local_root = self.create_local_root({"first.txt": b"111", "second.txt": b"222"})
        rclone = SimulatedRclone(
            {
                "dropbox:": [
                    SimulatedLsjsonResponse(items=[]),  # plan
                    SimulatedLsjsonResponse(items=[]),  # confirm
                    SimulatedLsjsonResponse(items=[]),  # attempt 1 pre-check for first.txt
                    SimulatedLsjsonResponse(items=[_file("first.txt", 3), _file("second.txt", 9)]),  # attempt 1 pre-check for second.txt
                ],
            },
            cat_data={"dropbox:second.txt": b"external9"},
        )
        app = self._build_app(rclone, local_root=local_root, workers=1, sync_workers=1)
        fields = {
            "path": "",
            "action": "local_to_dropbox_all",
            "recursive": "0",
            "enable_write_dropbox": "1",
        }
        with TestServer(app) as server:
            planned = self._wait_status(server, server.post_json("/sync-batch-plan", fields)["id"])
            run = server.post_json("/sync-batch", {**fields, "plan_token": str(planned["plan_token"])})
            finished = self._wait_status(server, run["id"])

        self.assertEqual(rclone.cat_data["dropbox:first.txt"], b"111")
        self.assertEqual(rclone.cat_data["dropbox:second.txt"], b"external9")
        errors = finished.get("errors") or []
        self.assertEqual(len(errors), 1)
        self.assertIn("second.txt", str(errors[0]))
        self.assertIn("unapproved overwrite", str(errors[0]).casefold())

    def test_rclone_timeout_retry_reinvokes_before_attempt_guard_before_second_spawn(self) -> None:
        from unittest.mock import patch
        import subprocess
        from dropbox_browser.rclone import RcloneClient, RcloneRetryPolicy

        client = RcloneClient("rclone", None)
        client.write_retry_policy = RcloneRetryPolicy(
            max_attempts=3,
            min_timeout=0.05,
            timeout_per_gib=0.0,
            max_initial_timeout=0.05,
            timeout_multiplier=1.0,
            max_timeout=0.05,
            retry_sleep=(0.0,),
        )
        guard_calls = 0
        spawn_calls = 0

        def guard() -> None:
            nonlocal guard_calls
            guard_calls += 1
            if guard_calls == 2:
                raise BrowserError(HTTPStatus.CONFLICT, "Destination mutated before timeout retry.")

        class _TimeoutProc:
            returncode = 0

            def communicate(self, timeout=None):
                if timeout is not None:
                    raise subprocess.TimeoutExpired(cmd=["rclone"], timeout=timeout)
                return b"", b""

            def kill(self):
                return None

        def fake_popen(*args, **kwargs):
            nonlocal spawn_calls
            spawn_calls += 1
            return _TimeoutProc()

        with patch("dropbox_browser.rclone.subprocess.Popen", side_effect=fake_popen):
            with self.assertRaises(BrowserError) as caught:
                client.copy_file_overwrite(
                    "dropbox:a.txt",
                    Path("C:/unused/a.txt"),
                    size_bytes=5,
                    before_attempt=guard,
                )
        self.assertEqual(caught.exception.status, HTTPStatus.CONFLICT)
        self.assertEqual(guard_calls, 2)
        self.assertEqual(spawn_calls, 1)

    def test_syncjobs_does_not_replay_internal_typeerror_with_default_attempt(self) -> None:
        from dropbox_browser.syncjobs import SyncJobManager

        calls: list[int] = []

        class _BoomApp:
            def execute_sync_operation(self, kind: str, item: dict[str, object], *, attempt: int = 1) -> None:
                calls.append(attempt)
                raise TypeError("internal type bug")

            def invalidate_sync_parents(self, parents: list[str]) -> None:
                return None

        mgr = SyncJobManager(_BoomApp(), workers=1)  # type: ignore[arg-type]
        try:
            op_id = mgr.submit(
                "single",
                [("local_to_dropbox", {"path": "a.txt", "local_path": "a.txt", "remote_path": "dropbox:a.txt"})],
                batch=False,
                success_message="done",
            )
            finished = wait_until(
                lambda: syncstate.get(op_id) if (syncstate.get(op_id) or {}).get("status") != "running" else None
            )
        finally:
            mgr.shutdown(timeout=5.0)
        self.assertEqual(finished["status"], "error")
        self.assertEqual(calls, [1])

    def test_rclone_upload_timeout_retry_closes_and_reopens_source_per_attempt(self) -> None:
        from unittest.mock import patch
        import subprocess
        from dropbox_browser.rclone import RcloneClient, RcloneRetryPolicy

        local_root = self.create_local_root({"up.txt": b"first"})
        source_file = local_root / "up.txt"
        client = RcloneClient("rclone", None)
        client.write_retry_policy = RcloneRetryPolicy(
            max_attempts=3,
            min_timeout=0.05,
            timeout_per_gib=0.0,
            max_initial_timeout=0.05,
            timeout_multiplier=1.0,
            max_timeout=0.05,
            retry_sleep=(0.0,),
        )
        guard_calls = 0
        opened_payloads: list[bytes] = []

        def guard() -> None:
            nonlocal guard_calls
            guard_calls += 1

        class _UploadProc:
            def __init__(self, attempt_num: int, stdin_obj: object) -> None:
                self.attempt_num = attempt_num
                self.stdin_obj = stdin_obj
                self.returncode = 0

            def communicate(self, timeout=None):
                if self.attempt_num == 1 and timeout is not None:
                    raise subprocess.TimeoutExpired(cmd=["rclone"], timeout=timeout)
                if self.attempt_num == 2 and timeout is not None:
                    opened_payloads.append(self.stdin_obj.read())  # type: ignore[union-attr]
                return b"", b""

            def kill(self):
                return None

        spawn_num = 0

        def fake_popen(*args, **kwargs):
            nonlocal spawn_num
            spawn_num += 1
            if spawn_num == 1:
                return _UploadProc(1, kwargs.get("stdin"))
            # Replace file bytes before attempt 2 (would fail on Windows if attempt 1 leaked an open handle)
            return _UploadProc(2, kwargs.get("stdin"))

        orig_guard = guard

        def guard_with_replace() -> None:
            orig_guard()
            if guard_calls == 2:
                source_file.write_bytes(b"fresh")

        with patch("dropbox_browser.rclone.subprocess.Popen", side_effect=fake_popen):
            client.copy_file_overwrite(
                source_file,
                "dropbox:up.txt",
                size_bytes=5,
                before_attempt=guard_with_replace,
            )
        self.assertEqual(guard_calls, 2)
        self.assertEqual(spawn_num, 2)
        self.assertEqual(opened_payloads, [b"fresh"])
