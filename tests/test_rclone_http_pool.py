from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import threading
import unittest
from unittest.mock import patch

from dropbox_browser.rclone import RcloneClient
from dropbox_browser.rclone_http_pool import RcloneHttpServePool, _split_remote_target


class _FakeSidecarProcess:
    def __init__(self, stderr_bytes: bytes, returncode: int | None = None) -> None:
        self.stderr = io.BytesIO(stderr_bytes)
        self._returncode = returncode
        self.killed = False

    def poll(self) -> int | None:
        return self._returncode

    def kill(self) -> None:
        self.killed = True
        if self._returncode is None:
            self._returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self._returncode is None:
            self._returncode = 0
        return self._returncode


class RcloneHttpServePoolTests(unittest.TestCase):
    def test_split_remote_target_rejects_local_and_drive_paths(self) -> None:
        self.assertIsNone(_split_remote_target(""))
        self.assertIsNone(_split_remote_target("/tmp/local.mkv"))
        self.assertIsNone(_split_remote_target(r"C:\Videos\clip.mkv"))
        self.assertEqual(
            _split_remote_target("gdrive:anime/[Sub] Ep 01.mkv"),
            ("gdrive", "anime/[Sub] Ep 01.mkv"),
        )
        self.assertEqual(
            _split_remote_target("dropbox:folder/file#1?v=2.mp4"),
            ("dropbox", "folder/file#1?v=2.mp4"),
        )

    def test_pool_authenticates_serves_ranges_and_shuts_down(self) -> None:
        payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        seen_auth: list[str] = []
        seen_paths: list[str] = []
        expected_creds: dict[str, str] = {}

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization") or ""
                seen_auth.append(auth)
                seen_paths.append(self.path)
                expected = "Basic " + base64.b64encode(
                    f"{expected_creds['user']}:{expected_creds['pass']}".encode("utf-8")
                ).decode("ascii")
                if auth != expected:
                    self.send_response(401)
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    start_s, end_s = rng[len("bytes="):].split("-", 1)
                    start = int(start_s)
                    end = int(end_s) if end_s else len(payload) - 1
                    chunk = payload[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{start + len(chunk) - 1}/{len(payload)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        fake_proc: list[_FakeSidecarProcess] = []

        def _fake_popen(cmd, **kwargs):
            user_idx = cmd.index("--user") + 1
            pass_idx = cmd.index("--pass") + 1
            expected_creds["user"] = cmd[user_idx]
            expected_creds["pass"] = cmd[pass_idx]
            self.assertIn("--read-only", cmd)
            # dir-cache-time must exceed poll-interval (e.g. 24h vs 1m) so huge folders
            # like Camera Uploads are not re-listed from Dropbox every 60 seconds.
            dct_idx = cmd.index("--dir-cache-time") + 1
            self.assertEqual(cmd[dct_idx], "24h")
            poll_idx = cmd.index("--poll-interval") + 1
            self.assertEqual(cmd[poll_idx], "1m")
            proc = _FakeSidecarProcess(
                f"2026/12/22 NOTICE: HTTP Server started on [http://127.0.0.1:{port}/]\n".encode("utf-8"),
                returncode=None,
            )
            fake_proc.append(proc)
            return proc

        rclone = RcloneClient("rclone", None, log_commands=False)
        pool = RcloneHttpServePool(rclone, startup_timeout_seconds=3.0)
        try:
            with patch("dropbox_browser.rclone_http_pool.subprocess.Popen", side_effect=_fake_popen):
                stream = pool.open_range_stream("gdrive:anime/ep [01] #test.mkv", offset=10, count=8)
                self.assertIsNotNone(stream)
                assert stream is not None
                data = stream.stdout.read()
                stream.close()
                self.assertEqual(data, payload[10:18])
                self.assertEqual(pool.active_count(), 1)
                self.assertEqual(len(fake_proc), 1)
                # Second call reuses the exact same sidecar process.
                full = pool.open_range_stream("gdrive:anime/ep [01] #test.mkv")
                self.assertIsNotNone(full)
                assert full is not None
                full_data = full.stdout.read()
                full.close()
                self.assertEqual(full_data, payload)
                self.assertEqual(len(fake_proc), 1)
                self.assertEqual(seen_paths[0], "/anime/ep%20%5B01%5D%20%23test.mkv")
        finally:
            pool.shutdown()
            server.shutdown()
            server.server_close()
        self.assertTrue(fake_proc[0].killed)
        self.assertEqual(pool.active_count(), 0)

    def test_unsupported_binary_caches_fallback_and_returns_none(self) -> None:
        popen_calls = 0

        def _failing_popen(cmd, **kwargs):
            nonlocal popen_calls
            popen_calls += 1
            return _FakeSidecarProcess(b"Error: unknown command 'serve'\n", returncode=1)

        rclone = RcloneClient("fake-rclone", None, log_commands=False)
        pool = RcloneHttpServePool(rclone, startup_timeout_seconds=2.0)
        try:
            with patch("dropbox_browser.rclone_http_pool.subprocess.Popen", side_effect=_failing_popen):
                self.assertIsNone(pool.open_range_stream("gdrive:anime/ep.mkv", offset=0, count=64))
                self.assertIsNone(pool.open_range_stream("gdrive:anime/ep.mkv", offset=64, count=64))
            self.assertEqual(popen_calls, 1)
            self.assertIs(pool.is_supported_for_executable(), False)
        finally:
            pool.shutdown()

    def test_serve_file_uses_no_traverse_cat_for_cold_full_read_in_large_remote_dir(self) -> None:
        from dropbox_browser.handlers import RequestHandler
        from types import SimpleNamespace

        # Check helper directly: full (non-partial) read in a huge directory (>= 500 entries)
        # should NOT open a cold rclone serve http VFS ReadDir across 27k files.
        should_use_http = getattr(RequestHandler, "_should_use_http_serve_for_file", None)
        self.assertIsNotNone(
            should_use_http,
            "RequestHandler._should_use_http_serve_for_file must exist to guard cold huge-dir full reads",
        )
        fake_index = SimpleNamespace(
            count_children=lambda *a, **kw: 27536,
        )
        fake_app = SimpleNamespace(index_db=fake_index, listing_cache=None)
        fake_adapter = SimpleNamespace(
            backend_id="dropbox",
            fingerprint="fp-1",
            is_local=False,
            capabilities=SimpleNamespace(case_sensitive=False),
            target=lambda rel: f"dropbox:{rel}",
            cache_namespace="dropbox:fp-1",
        )
        fake_handler = SimpleNamespace(app=fake_app)
        # Full read (is_partial=False) in 27,536-file dir -> skip serve http, use rclone cat --no-traverse!
        self.assertFalse(
            should_use_http(
                fake_handler,
                rel_path="Camera Uploads/2024-12-25 23.08.48.jpg",
                stream_adapter=fake_adapter,
                is_partial=False,
                is_tagged_video=False,
            )
        )
        # Ranged read (is_partial=True) -> keep using serve http pool!
        self.assertTrue(
            should_use_http(
                fake_handler,
                rel_path="Camera Uploads/2024-12-25 23.08.48.jpg",
                stream_adapter=fake_adapter,
                is_partial=True,
                is_tagged_video=False,
            )
        )


if __name__ == "__main__":
    unittest.main()
