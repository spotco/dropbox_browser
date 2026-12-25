from __future__ import annotations

import io
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from dropbox_browser.errors import BrowserError
from dropbox_browser import rclone as rclone_module
from dropbox_browser.rclone import (
    RcloneClient,
    RcloneCancelled,
    RcloneRetryPolicy,
    is_retryable_dropbox_throttle_message,
    write_retry_policy_from_config,
)


class FakeCatProcess:
    def __init__(self, returncode: int = 0, stderr: bytes = b"") -> None:
        self.stdout = io.BytesIO(b"hello")
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode


class KillableCatProcess(FakeCatProcess):
    def __init__(self, returncode: int | None = None, stderr: bytes = b"") -> None:
        super().__init__(returncode=0 if returncode is None else returncode, stderr=stderr)
        self.returncode = returncode
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        return -9 if self.returncode is None else self.returncode


class TimeoutThenSuccessProcess:
    instances: list["TimeoutThenSuccessProcess"] = []

    def __init__(self, cmd: list[str], stdin: object | None = None, stdout: object | None = None, stderr: object | None = None) -> None:
        self.cmd = cmd
        self.returncode = 0
        self.killed = False
        self.communicate_timeouts: list[float | None] = []
        TimeoutThenSuccessProcess.instances.append(self)

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        self.communicate_timeouts.append(timeout)
        if len(TimeoutThenSuccessProcess.instances) == 1 and not self.killed:
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        return b"", b""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class RecordingSuccessProcess:
    instances: list["RecordingSuccessProcess"] = []

    def __init__(self, cmd: list[str], stdin: object | None = None, stdout: object | None = None, stderr: object | None = None) -> None:
        self.cmd = cmd
        self.stdin = stdin
        self.returncode = 0
        RecordingSuccessProcess.instances.append(self)

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        return b"", b""


class AlwaysTimeoutProcess:
    instances: list["AlwaysTimeoutProcess"] = []

    def __init__(self, cmd: list[str], stdin: object | None = None, stdout: object | None = None, stderr: object | None = None) -> None:
        self.cmd = cmd
        self.returncode = 0
        self.killed = False
        self.communicate_timeouts: list[float | None] = []
        AlwaysTimeoutProcess.instances.append(self)

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        self.communicate_timeouts.append(timeout)
        if not self.killed:
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        return b"", b""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class TimeoutAndSignalKillProcess:
    instances: list["TimeoutAndSignalKillProcess"] = []
    first_kill_event = threading.Event()

    def __init__(self, cmd: list[str], stdin: object | None = None, stdout: object | None = None, stderr: object | None = None) -> None:
        self.cmd = cmd
        self.returncode = 0
        self.killed = False
        TimeoutAndSignalKillProcess.instances.append(self)

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        raise subprocess.TimeoutExpired(self.cmd, timeout)

    def poll(self) -> int | None:
        return None if not self.killed else self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        TimeoutAndSignalKillProcess.first_kill_event.set()


class RcloneLoggingTests(unittest.TestCase):
    def test_cat_command_matrix_files_from_mode_preserves_exact_relative_path(self) -> None:
        path_cases = [
            "Camera Uploads/2020-08-07 13.34.35.png",
            "music/宇多田ヒカル/Automatic.mp3",
            "anime/[Group] Show [1080p]/ep[01].mkv",
            "anime/JoJo's Bizarre Adventure/episode 01's cut.mkv",
            "music/＊NSYNC／Greatest Hits／01 - It's Gonna Be Me.mp3",
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            patcher = patch.object(rclone_module, "TEMP_DIR", Path(tmpdir))
            with patcher:
                client = RcloneClient("rclone.exe", None)
                for rel_path in path_cases:
                    cmd, temp_list_path = client._cat_command_for_target(
                        f"dropbox:{rel_path}",
                        remote_form="files-from",
                    )
                    self.assertIsNotNone(temp_list_path)
                    assert temp_list_path is not None
                    self.assertEqual(
                        cmd,
                        [
                            "rclone.exe",
                            "cat",
                            "--files-from",
                            str(temp_list_path),
                            "--no-traverse",
                            "--",
                            "dropbox:",
                        ],
                    )
                    self.assertEqual(temp_list_path.read_text(encoding="utf-8"), rel_path)
                    temp_list_path.unlink()

    def test_cat_command_matrix_direct_mode_preserves_exact_remote_target(self) -> None:
        path_cases = [
            "Camera Uploads/2020-08-07 13.34.35.png",
            "music/宇多田ヒカル/Automatic.mp3",
            "anime/[Group] Show [1080p]/ep[01].mkv",
            "anime/JoJo's Bizarre Adventure/episode 01's cut.mkv",
            "music/＊NSYNC／Greatest Hits／01 - It's Gonna Be Me.mp3",
        ]
        client = RcloneClient("rclone.exe", None)
        for rel_path in path_cases:
            cmd, temp_list_path = client._cat_command_for_target(
                f"dropbox:{rel_path}",
                remote_form="direct",
            )
            self.assertIsNone(temp_list_path)
            self.assertEqual(
                cmd,
                [
                    "rclone.exe",
                    "cat",
                    "--",
                    f"dropbox:{rel_path}",
                ],
            )

    def test_dropbox_throttle_classifier_matches_write_limit_error(self) -> None:
        self.assertTrue(
            is_retryable_dropbox_throttle_message(
                "NOTICE: Failed to rcat: too_many_write_operations/..../please retry later"
            )
        )
        self.assertFalse(is_retryable_dropbox_throttle_message("directory not found"))

    def test_write_retry_policy_from_config_defaults_match_builtin(self) -> None:
        policy = write_retry_policy_from_config({})
        defaults = RcloneRetryPolicy()
        self.assertEqual(policy.max_attempts, defaults.max_attempts)
        self.assertEqual(policy.min_timeout, defaults.min_timeout)
        self.assertEqual(policy.timeout_per_gib, defaults.timeout_per_gib)
        self.assertEqual(policy.max_initial_timeout, defaults.max_initial_timeout)
        self.assertEqual(policy.timeout_multiplier, defaults.timeout_multiplier)
        self.assertEqual(policy.max_timeout, defaults.max_timeout)
        self.assertEqual(policy.idle_timeout, defaults.idle_timeout)
        self.assertEqual(policy.connect_timeout, defaults.connect_timeout)
        # Small files (~5 MiB) fail fast on hangs (~69s); large files (~185 MiB, ~1.5 GiB)
        # get generous attempt-1 headroom so healthy uploads are never killed prematurely.
        self.assertLess(policy.timeout_for_attempt(1, 5 * 1024 * 1024), 90.0)
        self.assertGreaterEqual(policy.timeout_for_attempt(1, 185 * 1024 * 1024), 350.0)
        self.assertGreaterEqual(policy.timeout_for_attempt(1, int(1.5 * 1024 ** 3)), 2400.0)
        self.assertEqual(policy.io_timeout_args(), ["--timeout", "90s", "--contimeout", "30s"])

    def test_write_retry_policy_from_config_applies_overrides(self) -> None:
        policy = write_retry_policy_from_config(
            {
                "RcloneWriteMaxAttempts": 10,
                "RcloneWriteMinTimeoutSeconds": 60,
                "RcloneWriteTimeoutPerGibSeconds": 900,
                "RcloneWriteMaxInitialTimeoutSeconds": 3600,
                "RcloneWriteTimeoutMultiplier": 2.0,
                "RcloneWriteMaxTimeoutSeconds": 7200,
            }
        )
        self.assertEqual(policy.max_attempts, 10)
        self.assertEqual(policy.min_timeout, 60.0)
        self.assertEqual(policy.timeout_per_gib, 900.0)
        self.assertEqual(policy.max_initial_timeout, 3600.0)
        self.assertEqual(policy.timeout_multiplier, 2.0)
        self.assertEqual(policy.max_timeout, 7200.0)
        # ~400 MiB anime episode should get a multi-minute first attempt.
        four_hundred_mib = 400 * 1024 * 1024
        self.assertGreaterEqual(policy.timeout_for_attempt(1, four_hundred_mib), 300.0)
        # ~2 GiB should stay under the initial cap and far above old 37s budget.
        two_gib = 2 * 1024 * 1024 * 1024
        self.assertGreaterEqual(policy.timeout_for_attempt(1, two_gib), 1800.0)
        self.assertLessEqual(policy.timeout_for_attempt(1, two_gib), 3600.0)

    def test_write_retry_policy_from_config_orders_timeout_caps(self) -> None:
        policy = write_retry_policy_from_config(
            {
                "RcloneWriteMinTimeoutSeconds": 100,
                "RcloneWriteMaxInitialTimeoutSeconds": 50,
                "RcloneWriteMaxTimeoutSeconds": 25,
            }
        )
        self.assertEqual(policy.min_timeout, 100.0)
        self.assertEqual(policy.max_initial_timeout, 100.0)
        self.assertEqual(policy.max_timeout, 100.0)

    def test_copyto_local_upload_uses_rcat_with_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "milet「Anytime Anywhere」×「葬送のフリーレン」SPECIAL MUSIC VIDEO／フリーレンEDテーマアニメMV.mp3"
            source.write_bytes(b"audio")
            RecordingSuccessProcess.instances = []
            with (
                patch("dropbox_browser.rclone.subprocess.Popen", side_effect=RecordingSuccessProcess),
                patch("dropbox_browser.rclone.logstore.append", return_value=11),
                patch("dropbox_browser.rclone.logstore.update"),
                patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
                patch("dropbox_browser.rclone.logoutput.log_complete"),
            ):
                client = RcloneClient("rclone.exe", None)
                client.copy_file_overwrite(source, "dropbox:upload.mp3", size_bytes=5)

        self.assertEqual(
            RecordingSuccessProcess.instances[0].cmd,
            [
                "rclone.exe",
                "rcat",
                "--size",
                "5",
                "--timeout",
                "90s",
                "--contimeout",
                "30s",
                "--",
                "dropbox:upload.mp3",
            ],
        )
        self.assertIsNotNone(RecordingSuccessProcess.instances[0].stdin)

    def test_copyto_remote_source_on_windows_does_not_use_local_encoding_workaround(self) -> None:
        RecordingSuccessProcess.instances = []
        with (
            patch("dropbox_browser.rclone.subprocess.Popen", side_effect=RecordingSuccessProcess),
            patch("dropbox_browser.rclone.logstore.append", return_value=11),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None)
            client.copy_file_overwrite("dropbox:track?.mp3", "F:\\Dropbox\\music\\track？.mp3")

        self.assertEqual(
            RecordingSuccessProcess.instances[0].cmd,
            [
                "rclone.exe",
                "copyto",
                "--timeout",
                "90s",
                "--contimeout",
                "30s",
                "--",
                "dropbox:track?.mp3",
                "F:\\Dropbox\\music\\track？.mp3",
            ],
        )

    def test_copyto_escaped_local_source_on_windows_uses_decoded_virtual_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "track‛？.mp3"
            source.write_bytes(b"audio")
            RecordingSuccessProcess.instances = []
            with (
                patch("dropbox_browser.rclone.subprocess.Popen", side_effect=RecordingSuccessProcess),
                patch("dropbox_browser.rclone.logstore.append", return_value=11),
                patch("dropbox_browser.rclone.logstore.update"),
                patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
                patch("dropbox_browser.rclone.logoutput.log_complete"),
            ):
                client = RcloneClient("rclone.exe", None)
                client.copy_file_overwrite(source, "dropbox:track？.mp3", size_bytes=5)

        self.assertEqual(
            RecordingSuccessProcess.instances[0].cmd,
            [
                "rclone.exe",
                "rcat",
                "--size",
                "5",
                "--timeout",
                "90s",
                "--contimeout",
                "30s",
                "--",
                "dropbox:track？.mp3",
            ],
        )

    def test_rcat_retry_rewinds_input_between_attempts(self) -> None:
        class ReadThenTimeoutProcess:
            instances: list["ReadThenTimeoutProcess"] = []

            def __init__(self, cmd: list[str], stdin: object | None = None, stdout: object | None = None, stderr: object | None = None) -> None:
                self.cmd = cmd
                self.stdin = stdin
                self.returncode = 0
                self.killed = False
                self.read_data = b""
                ReadThenTimeoutProcess.instances.append(self)

            def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
                if hasattr(self.stdin, "read"):
                    self.read_data = self.stdin.read()
                if len(ReadThenTimeoutProcess.instances) == 1 and not self.killed:
                    raise subprocess.TimeoutExpired(self.cmd, timeout)
                return b"", b""

            def kill(self) -> None:
                self.killed = True
                self.returncode = -9

        policy = RcloneRetryPolicy(
            max_attempts=2,
            min_timeout=0.01,
            timeout_per_gib=0.0,
            max_initial_timeout=1.0,
            retry_sleep=(0.0,),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            source = Path(tmpdir) / "ヨルシカ「晴る」×「葬送のフリーレン」SPECIAL MUSIC VIDEO／フリーレンOPテーマアニメMV.mp3"
            source.write_bytes(b"abcdef")
            ReadThenTimeoutProcess.instances = []
            with (
                patch("dropbox_browser.rclone.subprocess.Popen", side_effect=ReadThenTimeoutProcess),
                patch("dropbox_browser.rclone.logstore.append", return_value=11),
                patch("dropbox_browser.rclone.logstore.update"),
                patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
                patch("dropbox_browser.rclone.logoutput.log_complete"),
                patch("dropbox_browser.rclone.logoutput.log_plain"),
            ):
                client = RcloneClient("rclone.exe", None)
                client.write_retry_policy = policy
                client.copy_file_overwrite(source, "dropbox:upload.mp3", size_bytes=6)

        self.assertEqual(len(ReadThenTimeoutProcess.instances), 2)

    def test_copyto_retries_after_timeout_without_waiting_full_timeout(self) -> None:
        TimeoutThenSuccessProcess.instances = []
        policy = RcloneRetryPolicy(
            max_attempts=2,
            min_timeout=0.01,
            timeout_per_gib=0.02,
            max_initial_timeout=1.0,
            retry_sleep=(0.0,),
        )
        with (
            patch("dropbox_browser.rclone.subprocess.Popen", side_effect=TimeoutThenSuccessProcess),
            patch("dropbox_browser.rclone.logstore.append", return_value=11) as append_mock,
            patch("dropbox_browser.rclone.logstore.update") as update_mock,
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
            patch("dropbox_browser.rclone.logoutput.log_plain"),
        ):
            client = RcloneClient("rclone.exe", None)
            client.write_retry_policy = policy
            client.copy_file_overwrite("dropbox:local.txt", "local.txt", size_bytes=1024 ** 3)

        self.assertEqual(len(TimeoutThenSuccessProcess.instances), 2)
        self.assertTrue(TimeoutThenSuccessProcess.instances[0].killed)
        self.assertAlmostEqual(TimeoutThenSuccessProcess.instances[0].communicate_timeouts[0] or 0, 0.03, places=3)
        self.assertAlmostEqual(TimeoutThenSuccessProcess.instances[1].communicate_timeouts[0] or 0, 0.06, places=3)
        appended_messages = [call.args[1] for call in append_mock.call_args_list]
        self.assertTrue(any("timeout attempt=1/2" in message and "killed" in message for message in appended_messages))
        self.assertTrue(any("retry attempt=2/2" in message and "timeout=0.06s" in message for message in appended_messages))
        self.assertIn("attempt=2/2", update_mock.call_args[0][1])

    def test_mkdir_timeout_exhaustion_raises_and_logs_retry_context(self) -> None:
        AlwaysTimeoutProcess.instances = []
        policy = RcloneRetryPolicy(
            max_attempts=2,
            min_timeout=0.01,
            timeout_per_gib=0.0,
            max_initial_timeout=1.0,
            retry_sleep=(0.0,),
        )
        with (
            patch("dropbox_browser.rclone.subprocess.Popen", side_effect=AlwaysTimeoutProcess),
            patch("dropbox_browser.rclone.logstore.append", return_value=11) as append_mock,
            patch("dropbox_browser.rclone.logstore.update") as update_mock,
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
            patch("dropbox_browser.rclone.logoutput.log_plain"),
        ):
            client = RcloneClient("rclone.exe", None)
            client.write_retry_policy = policy
            with self.assertRaises(BrowserError) as ctx:
                client.mkdir("dropbox:folder")

        self.assertIn("timed out after 2 attempt", str(ctx.exception))
        self.assertEqual(len(AlwaysTimeoutProcess.instances), 2)
        self.assertTrue(all(process.killed for process in AlwaysTimeoutProcess.instances))
        appended_messages = [call.args[1] for call in append_mock.call_args_list]
        self.assertTrue(any("timeout attempt=1/2" in message for message in appended_messages))
        self.assertTrue(any("retry attempt=2/2" in message for message in appended_messages))
        self.assertIn("timeout exhausted", update_mock.call_args[0][1])

    def test_lsjson_progress_context_adds_plan_progress_to_log(self) -> None:
        completed = subprocess.CompletedProcess(["rclone"], 0, b"[]", b"")
        with (
            patch("dropbox_browser.rclone.subprocess.run", return_value=completed),
            patch("dropbox_browser.rclone.logstore.append", return_value=11),
            patch("dropbox_browser.rclone.logstore.update") as update_mock,
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete") as complete_mock,
        ):
            client = RcloneClient("rclone.exe", None)
            with client.progress_context(lambda: "123/271 planned, 148 remaining] (Plan: 2026-05-18 15:41:21)"):
                self.assertEqual(client.lsjson("dropbox:music"), [])

        update_text = update_mock.call_args[0][1]
        self.assertTrue(update_text.startswith("["))
        self.assertIn("lsjson", update_text)
        self.assertIn("-- dropbox:music", update_text)
        self.assertIn("s 123/271 planned, 148 remaining] (Plan: 2026-05-18 15:41:21) rclone.exe lsjson", update_text)
        self.assertTrue(complete_mock.called)

    def test_cat_stream_logs_start_and_completion(self) -> None:
        process = FakeCatProcess()
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(rclone_module, "TEMP_DIR", Path(tmpdir)),
            patch("dropbox_browser.rclone.subprocess.Popen", return_value=process),
            patch("dropbox_browser.rclone.logstore.append", return_value=11) as append_mock,
            patch("dropbox_browser.rclone.logstore.update") as update_mock,
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22) as start_mock,
            patch("dropbox_browser.rclone.logoutput.log_complete") as complete_mock,
        ):
            client = RcloneClient("E:\\dev\\dropbox_browser\\rclone.exe", None)
            proc = client.open_cat("dropbox:test/file.txt")
            cmd = start_mock.call_args[0][0]
            files_from = cmd.split("--files-from ", 1)[1].split(" --no-traverse", 1)[0].strip("'")
            self.assertTrue(Path(files_from).exists())
            proc.wait(timeout=5)
            client.finish_cat(proc)
            self.assertFalse(Path(files_from).exists())

        self.assertIs(proc, process)
        self.assertTrue(append_mock.called)
        self.assertTrue(append_mock.call_args[0][1].startswith("[...] "))
        self.assertTrue(start_mock.called)
        start_text = start_mock.call_args[0][0]
        self.assertTrue(start_text.startswith("[...] "))
        self.assertIn("cat --files-from", start_text)
        self.assertIn("--no-traverse -- dropbox:", start_text)
        update_text = update_mock.call_args[0][1]
        self.assertTrue(update_text.startswith("["))
        self.assertIn("cat --files-from", update_text)
        self.assertIn("--no-traverse -- dropbox:", update_text)
        self.assertIn("streamed", update_text)
        self.assertTrue(complete_mock.called)

    def test_cat_stream_logs_errors(self) -> None:
        process = FakeCatProcess(returncode=1, stderr=b"remote error")
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(rclone_module, "TEMP_DIR", Path(tmpdir)),
            patch("dropbox_browser.rclone.subprocess.Popen", return_value=process),
            patch("dropbox_browser.rclone.logstore.append", return_value=11),
            patch("dropbox_browser.rclone.logstore.update") as update_mock,
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("E:\\dev\\dropbox_browser\\rclone.exe", None)
            proc = client.open_cat("dropbox:test/file.txt")
            proc.wait(timeout=5)
            client.finish_cat(proc)

        update_text = update_mock.call_args[0][1]
        self.assertIn("error rc=1", update_text)
        self.assertIn("remote error", update_text)

    def test_shutdown_kills_active_cat_process(self) -> None:
        process = KillableCatProcess(returncode=None)
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(rclone_module, "TEMP_DIR", Path(tmpdir)),
            patch("dropbox_browser.rclone.subprocess.Popen", return_value=process),
            patch("dropbox_browser.rclone.logstore.append", return_value=11),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None)
            proc = client.open_cat("dropbox:test/file.txt")
            client.shutdown()
            client.finish_cat(proc)

        self.assertTrue(process.killed)

    def test_shutdown_interrupts_retry_waits(self) -> None:
        TimeoutAndSignalKillProcess.instances = []
        TimeoutAndSignalKillProcess.first_kill_event = threading.Event()
        policy = RcloneRetryPolicy(
            max_attempts=3,
            min_timeout=0.01,
            timeout_per_gib=0.0,
            max_initial_timeout=1.0,
            retry_sleep=(60.0,),
        )
        client = RcloneClient("rclone.exe", None)
        client.write_retry_policy = policy
        result: dict[str, BaseException] = {}

        def run_mkdir() -> None:
            try:
                client.mkdir("dropbox:folder")
            except BaseException as exc:
                result["error"] = exc

        with (
            patch("dropbox_browser.rclone.subprocess.Popen", side_effect=TimeoutAndSignalKillProcess),
            patch("dropbox_browser.rclone.logstore.append", return_value=11),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
            patch("dropbox_browser.rclone.logoutput.log_plain"),
        ):
            thread = threading.Thread(target=run_mkdir, daemon=True)
            thread.start()
            self.assertTrue(TimeoutAndSignalKillProcess.first_kill_event.wait(timeout=1))
            client.shutdown()
            thread.join(timeout=1)

        self.assertFalse(thread.is_alive())
        self.assertIsInstance(result.get("error"), RcloneCancelled)

    def test_cat_stream_can_open_byte_range(self) -> None:
        process = FakeCatProcess()
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(rclone_module, "TEMP_DIR", Path(tmpdir)),
            patch("dropbox_browser.rclone.subprocess.Popen", return_value=process) as popen_mock,
            patch("dropbox_browser.rclone.logstore.append", return_value=11),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("E:\\dev\\dropbox_browser\\rclone.exe", None)
            proc = client.open_cat("dropbox:test/video.mp4", offset=10, count=5)
            self.assertIs(proc, process)
            cmd = popen_mock.call_args[0][0]
            self.assertEqual(cmd[0], "E:\\dev\\dropbox_browser\\rclone.exe")
            self.assertEqual(cmd[1:7], ["cat", "--files-from", cmd[3], "--no-traverse", "--offset", "10"])
            self.assertEqual(cmd[7:11], ["--count", "5", "--", "dropbox:"])
            self.assertEqual(Path(cmd[3]).read_text(encoding="utf-8"), "test/video.mp4")

    def test_cat_command_direct_mode_can_open_byte_range(self) -> None:
        client = RcloneClient("rclone.exe", None)
        cmd, temp_list_path = client._cat_command_for_target(
            "dropbox:test/video.mp4",
            offset=10,
            count=5,
            remote_form="direct",
        )
        self.assertIsNone(temp_list_path)
        self.assertEqual(
            cmd,
            [
                "rclone.exe",
                "cat",
                "--offset",
                "10",
                "--count",
                "5",
                "--",
                "dropbox:test/video.mp4",
            ],
        )

    def test_cat_stream_uses_files_from_and_no_traverse_for_single_remote_file(self) -> None:
        process = FakeCatProcess()
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(rclone_module, "TEMP_DIR", Path(tmpdir)),
            patch("dropbox_browser.rclone.subprocess.Popen", return_value=process) as popen_mock,
            patch("dropbox_browser.rclone.logstore.append", return_value=11),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None)
            proc = client.open_cat("dropbox:Camera Uploads/2020-08-07 13.34.35.png")
            cmd = popen_mock.call_args[0][0]
            files_from_path = Path(cmd[3])
            self.assertTrue(files_from_path.exists())
            self.assertEqual(
                cmd,
                [
                    "rclone.exe",
                    "cat",
                    "--files-from",
                    str(files_from_path),
                    "--no-traverse",
                    "--",
                    "dropbox:",
                ],
            )
            self.assertEqual(files_from_path.read_text(encoding="utf-8"), "Camera Uploads/2020-08-07 13.34.35.png")
            client.finish_cat(proc)
            self.assertFalse(files_from_path.exists())

    def test_lsjson_entry_uses_files_from_raw_and_handles_edge_cases(self) -> None:
        observed_paths: list[Path] = []
        observed_contents: list[str] = []

        def _fake_run(cmd, **_kwargs):
            idx = cmd.index("--files-from-raw") + 1
            p = Path(cmd[idx])
            observed_paths.append(p)
            text = p.read_text(encoding="utf-8")
            observed_contents.append(text)
            if text == "dup.jpg":
                return subprocess.CompletedProcess(
                    cmd, 0, b"[]", b"NOTICE: dup.jpg: Duplicate object found in source - ignoring"
                )
            if text == "dir_conflict":
                return subprocess.CompletedProcess(
                    cmd, 1, b"", b"ERROR : dir_conflict: --files-from failed to read file: is a directory not a file"
                )
            if text == "is a directory not a file.png":
                return subprocess.CompletedProcess(
                    cmd, 1, b"", b"ERROR : is a directory not a file.png: network timeout"
                )
            if text == "missing_parent.jpg":
                return subprocess.CompletedProcess(cmd, 3, b"", b"ERROR : directory not found")
            if text == "empty_ok.jpg":
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            if text == "bad_json.jpg":
                return subprocess.CompletedProcess(cmd, 0, b"{not json", b"")
            if text == "non_list.jpg":
                return subprocess.CompletedProcess(cmd, 0, b'{"Name":"non_list.jpg"}', b"")
            if text == "generic_err.jpg":
                return subprocess.CompletedProcess(cmd, 1, b"", b"ERROR : permission denied")
            return subprocess.CompletedProcess(
                cmd,
                0,
                b'[{"Name":"shot.jpg","Path":"shot.jpg","IsDir":false,"Size":123,"ID":"id-1"}]',
                b"",
            )

        with (
            patch("dropbox_browser.rclone.subprocess.run", side_effect=_fake_run) as run_mock,
            patch("dropbox_browser.rclone.logstore.append", return_value=11),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None)
            items = client.lsjson_entry(
                "gdrive:Camera Uploads",
                "shot.jpg",
                extra_args=("--hash", "--timeout=12s", "--contimeout=6s"),
            )
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["ID"], "id-1")
            cmd_args = run_mock.call_args[0][0]
            self.assertIn("--files-from-raw", cmd_args)
            self.assertIn("--no-traverse", cmd_args)
            self.assertIn("--hash", cmd_args)
            self.assertNotIn("--timeout", cmd_args)
            self.assertNotIn("--contimeout", cmd_args)
            self.assertEqual(cmd_args[-2:], ["--", "gdrive:Camera Uploads"])

            # Special characters preserved verbatim under --files-from-raw.
            special_name = "-flag [1] 'q' #; café.jpg"
            client.lsjson_entry("gdrive:Camera Uploads", special_name)
            self.assertEqual(observed_contents[-1], special_name)

            dir_items = client.lsjson_entry("gdrive:Camera Uploads", "dir_conflict")
            self.assertEqual(dir_items, [{"Name": "dir_conflict", "Path": "dir_conflict", "IsDir": True, "Size": 0}])

            # Filename containing error phrase must not spoof IsDir: True on transient error.
            with self.assertRaises(BrowserError) as spoof_ctx:
                client.lsjson_entry("gdrive:Camera Uploads", "is a directory not a file.png")
            self.assertEqual(spoof_ctx.exception.status, 502)

            self.assertEqual(client.lsjson_entry("gdrive:Missing", "missing_parent.jpg"), [])
            self.assertEqual(client.lsjson_entry("gdrive:Camera Uploads", "empty_ok.jpg"), [])

            for bad_name in ("bad_json.jpg", "non_list.jpg", "generic_err.jpg"):
                with self.assertRaises(BrowserError) as err_ctx:
                    client.lsjson_entry("gdrive:Camera Uploads", bad_name)
                self.assertEqual(err_ctx.exception.status, 502)

            with self.assertRaises(BrowserError) as ctx:
                client.lsjson_entry("gdrive:Camera Uploads", "dup.jpg")
            self.assertEqual(ctx.exception.status, 409)

            for invalid in ("", ".", "..", "a/b.jpg", "a\nb.jpg", "a\rb.jpg", "a\x00b.jpg"):
                with self.assertRaises(BrowserError) as inv_ctx:
                    client.lsjson_entry("gdrive:Camera Uploads", invalid)
                self.assertEqual(inv_ctx.exception.status, 400)

        self.assertTrue(all(not p.exists() for p in observed_paths))

    def test_stat_uses_lsjson_stat_flags(self) -> None:
        completed = subprocess.CompletedProcess(
            ["rclone"],
            0,
            b'{"Name":"file.txt","Path":"dir/file.txt","IsDir":false,"Size":5}',
            b"",
        )
        with (
            patch("dropbox_browser.rclone.subprocess.run", return_value=completed) as run_mock,
            patch("dropbox_browser.rclone.logstore.append", return_value=11),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=22),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None)
            item = client.stat("dropbox:dir/file.txt")

        self.assertEqual(
            run_mock.call_args[0][0],
            [
                "rclone.exe",
                "lsjson",
                "--stat",
                "--no-modtime",
                "--no-mimetype",
                "--",
                "dropbox:dir/file.txt",
            ],
        )
        self.assertEqual(item["Path"], "dir/file.txt")
        self.assertEqual(item["Size"], 5)


class RcloneBackendThumbnailTests(unittest.TestCase):
    def test_backend_thumbnail_by_path_and_by_id_builds_expected_command(self) -> None:
        captured_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            captured_cmds.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd,
                0,
                b'{"ok":true,"backend":"dropbox","content_type":"image/jpeg","bytes":123,"version":"rev1"}',
                b"",
            )

        with (
            patch("dropbox_browser.rclone.subprocess.run", side_effect=fake_run),
            patch("dropbox_browser.rclone.logstore.append", return_value=1),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=1),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None, log_commands=False)
            res_path = client.backend_thumbnail(
                "dropbox:Camera Uploads",
                " 2025 photo.jpg ",
                out_path="C:\\temp\\thumb.jpg",
                size=128,
                format="jpeg",
                file_size=4096,
            )
            res_id = client.backend_thumbnail(
                "gdrive:",
                out_path="C:\\temp\\thumb2.jpg",
                size=256,
                format="jpeg",
                file_id="1AbCdEf",
            )

        self.assertTrue(res_path.ok)
        self.assertEqual(res_path.backend, "dropbox")
        self.assertEqual(res_path.content_type, "image/jpeg")
        self.assertEqual(res_path.bytes_written, 123)
        self.assertEqual(res_path.version, "rev1")
        self.assertEqual(
            captured_cmds[0],
            [
                "rclone.exe",
                "backend",
                "thumbnail",
                "--timeout",
                "15s",
                "--contimeout",
                "15s",
                "-o",
                "out=C:\\temp\\thumb.jpg",
                "-o",
                "size=128",
                "-o",
                "format=jpeg",
                "-o",
                "file_size=4096",
                "--",
                "dropbox:Camera Uploads",
                " 2025 photo.jpg ",
            ],
        )
        self.assertTrue(res_id.ok)
        self.assertEqual(
            captured_cmds[1],
            [
                "rclone.exe",
                "backend",
                "thumbnail",
                "--timeout",
                "15s",
                "--contimeout",
                "15s",
                "-o",
                "out=C:\\temp\\thumb2.jpg",
                "-o",
                "size=256",
                "-o",
                "format=jpeg",
                "-o",
                "id=1AbCdEf",
                "--",
                "gdrive:",
            ],
        )
        self.assertIs(client.supports_backend_command("dropbox:", "thumbnail"), True)
        self.assertIs(client.supports_backend_command("gdrive:", "thumbnail"), True)

    def test_backend_thumbnail_caches_stock_rclone_unsupported_per_remote(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            if "dropbox:" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    b"",
                    b"Failed to backend: Dropbox root '': doesn't support backend commands",
                )
            return subprocess.CompletedProcess(
                cmd,
                1,
                b"",
                b'Failed to backend: "thumbnail" command not found',
            )

        with (
            patch("dropbox_browser.rclone.subprocess.run", side_effect=fake_run),
            patch("dropbox_browser.rclone.logstore.append", return_value=1),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=1),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None, log_commands=False)
            first_db = client.backend_thumbnail("dropbox:", "a.jpg", out_path="a.tmp")
            second_db = client.backend_thumbnail("dropbox:SubFolder", "b.jpg", out_path="b.tmp")
            first_gd = client.backend_thumbnail("gdrive:", "c.jpg", out_path="c.tmp")
            second_gd = client.backend_thumbnail("gdrive:", "d.jpg", out_path="d.tmp")

        self.assertFalse(first_db.ok)
        self.assertEqual(first_db.reason, "command_unsupported")
        self.assertFalse(second_db.ok)
        self.assertEqual(second_db.reason, "command_unsupported")
        self.assertEqual(second_db.detail, "cached_unsupported")
        self.assertFalse(first_gd.ok)
        self.assertEqual(first_gd.reason, "command_unsupported")
        self.assertEqual(second_gd.detail, "cached_unsupported")
        # Exactly one probe per remote prefix; second calls hit the capability cache.
        self.assertEqual(len(calls), 2)

    def test_backend_thumbnail_coalesces_concurrent_cold_stock_rclone_probes(self) -> None:
        probe_count = 0
        probe_guard = threading.Lock()
        first_started = threading.Event()
        release_first = threading.Event()

        def fake_run(cmd, **_kwargs):
            nonlocal probe_count
            with probe_guard:
                probe_count += 1
            first_started.set()
            release_first.wait(timeout=5.0)
            return subprocess.CompletedProcess(
                cmd,
                1,
                b"",
                b"Failed to backend: Dropbox root '': doesn't support backend commands",
            )

        with (
            patch("dropbox_browser.rclone.subprocess.run", side_effect=fake_run),
            patch("dropbox_browser.rclone.logstore.append", return_value=1),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=1),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None, log_commands=False)
            results: list[object] = [None] * 4

            def worker(idx: int) -> None:
                results[idx] = client.backend_thumbnail("dropbox:", f"p{idx}.jpg", out_path=f"p{idx}.tmp")

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            threads[0].start()
            self.assertTrue(first_started.wait(timeout=2.0))
            for t in threads[1:]:
                t.start()
            import time
            time.sleep(0.08)
            release_first.set()
            for t in threads:
                t.join(timeout=5.0)

        self.assertEqual(probe_count, 1)
        self.assertTrue(all(getattr(r, "reason", None) == "command_unsupported" for r in results))

    def test_backend_thumbnail_does_not_cache_transient_nonzero_error(self) -> None:
        calls = 0

        def fake_run(cmd, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return subprocess.CompletedProcess(cmd, 1, b"", b"temporary network error")
            return subprocess.CompletedProcess(
                cmd,
                0,
                b'{"ok":true,"backend":"dropbox","content_type":"image/jpeg","bytes":42,"version":"v1"}',
                b"",
            )

        with (
            patch("dropbox_browser.rclone.subprocess.run", side_effect=fake_run),
            patch("dropbox_browser.rclone.logstore.append", return_value=1),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=1),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None, log_commands=False)
            first = client.backend_thumbnail("dropbox:", "a.jpg", out_path="a.tmp")
            second = client.backend_thumbnail("dropbox:", "a.jpg", out_path="a.tmp")

        self.assertFalse(first.ok)
        self.assertEqual(first.reason, "error")
        self.assertTrue(second.ok)
        self.assertEqual(calls, 2)

    def test_backend_thumbnails_batch_parses_mixed_items_and_enforces_limit(self) -> None:
        def fake_run(cmd, **_kwargs):
            payload = (
                '{"backend":"dropbox","count":2,"items":['
                '{"target":"a.jpg","ok":true,"out_path":"/tmp/thumb_00.jpg","content_type":"image/jpeg","bytes":100,"version":"r1"},'
                '{"target":"bad.txt","ok":false,"reason":"unsupported","detail":"unsupported_extension"}'
                ']}'
            ).encode("utf-8")
            return subprocess.CompletedProcess(cmd, 0, payload, b"")

        with (
            patch("dropbox_browser.rclone.subprocess.run", side_effect=fake_run),
            patch("dropbox_browser.rclone.logstore.append", return_value=1),
            patch("dropbox_browser.rclone.logstore.update"),
            patch("dropbox_browser.rclone.logoutput.log_start", return_value=1),
            patch("dropbox_browser.rclone.logoutput.log_complete"),
        ):
            client = RcloneClient("rclone.exe", None, log_commands=False)
            with self.assertRaises(ValueError):
                client.backend_thumbnails_batch("dropbox:", [], out_dir="/tmp")
            with self.assertRaises(ValueError):
                client.backend_thumbnails_batch("dropbox:", [f"f{i}.jpg" for i in range(26)], out_dir="/tmp")

            res = client.backend_thumbnails_batch("dropbox:", ["a.jpg", "bad.txt"], out_dir="/tmp")

        self.assertTrue(res.ok)
        self.assertEqual(res.backend, "dropbox")
        self.assertEqual(res.count, 2)
        self.assertEqual(len(res.items), 2)
        self.assertTrue(res.items[0].ok)
        self.assertEqual(res.items[0].out_path, "/tmp/thumb_00.jpg")
        self.assertFalse(res.items[1].ok)
        self.assertEqual(res.items[1].reason, "unsupported")

    def test_fake_rclone_subprocess_backend_thumbnail_and_batch_integration(self) -> None:
        import json
        import os
        import sys

        fake_rclone_cmd = Path(__file__).resolve().parent / ("fake_rclone.cmd" if sys.platform == "win32" else "fake_rclone.py")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            fixture_path = tmp / "fixture.json"
            state_path = tmp / "state.json"
            fixture_path.write_text(
                json.dumps({
                    "remotes": {
                        "dropbox:": {
                            "entries": [
                                {"path": "Camera Uploads/shot.jpg", "type": "file", "content": "raw-jpg", "id": "id:db-shot"},
                                {"path": "Camera Uploads/unavail.jpg", "type": "file", "content": "raw", "id": "id:db-unavail"},
                            ],
                            "backend_thumbnails": {
                                "enabled": True,
                                "paths": {
                                    "Camera Uploads/unavail.jpg": {"ok": False, "reason": "unavailable", "detail": "conversion_error"},
                                },
                            },
                        },
                        "gdrive:": {
                            "entries": [
                                {"path": "clip.mp4", "type": "file", "content": "raw-mp4", "id": "gd-clip-1"},
                            ],
                            "backend_thumbnails": {
                                "enabled": True,
                            },
                        },
                    }
                }),
                encoding="utf-8",
            )
            env_patch = {
                "DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE": str(fixture_path),
                "DROPBOX_BROWSER_FAKE_RCLONE_STATE": str(state_path),
            }
            with patch.dict(os.environ, env_patch, clear=False):
                client = RcloneClient(str(fake_rclone_cmd), None, log_commands=False)
                out_db = tmp / "db.jpg"
                db_hit = client.backend_thumbnail(
                    "dropbox:",
                    out_path=out_db,
                    size=64,
                    format="jpeg",
                    file_id="id:db-shot",
                )
                self.assertTrue(db_hit.ok)
                self.assertEqual(db_hit.backend, "dropbox")
                self.assertEqual(db_hit.content_type, "image/jpeg")
                self.assertTrue(out_db.is_file())
                self.assertGreater(out_db.stat().st_size, 0)

                out_large = tmp / "large.jpg"
                db_large = client.backend_thumbnail(
                    "dropbox:",
                    "Camera Uploads/shot.jpg",
                    out_path=out_large,
                    file_size=21 * 1024 * 1024,
                )
                self.assertFalse(db_large.ok)
                self.assertEqual(db_large.reason, "too_large")
                self.assertFalse(out_large.exists())

                out_gd = tmp / "gd.jpg"
                gd_hit = client.backend_thumbnail(
                    "gdrive:",
                    out_path=out_gd,
                    size=256,
                    file_id="gd-clip-1",
                )
                self.assertTrue(gd_hit.ok)
                self.assertEqual(gd_hit.backend, "drive")
                self.assertTrue(out_gd.is_file())

                batch_dir = tmp / "batch"
                batch_res = client.backend_thumbnails_batch(
                    "dropbox:",
                    ["Camera Uploads/shot.jpg", "Camera Uploads/unavail.jpg"],
                    out_dir=batch_dir,
                    size=128,
                    format="jpeg",
                )
                self.assertTrue(batch_res.ok)
                self.assertEqual(batch_res.count, 2)
                self.assertTrue(batch_res.items[0].ok)
                self.assertTrue(Path(batch_res.items[0].out_path).is_file())
                self.assertFalse(batch_res.items[1].ok)
                self.assertEqual(batch_res.items[1].reason, "unavailable")

                # Google Drive does not support thumbnails-batch -> cached unsupported.
                gd_batch = client.backend_thumbnails_batch("gdrive:", ["clip.mp4"], out_dir=batch_dir)
                self.assertFalse(gd_batch.ok)
                self.assertEqual(gd_batch.reason, "command_unsupported")
                self.assertIs(client.supports_backend_command("gdrive:", "thumbnails-batch"), False)
