from __future__ import annotations

import hashlib
import json
import unittest
from http import HTTPStatus
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dropbox_browser.hash_diff import (
    DROPBOX_HASH_BLOCK_SIZE,
    check_file_hash_diff,
    compute_dropbox_content_hash,
    compute_local_file_hashes,
    scan_folder_hash_diff,
)

try:
    from tests.app_test_support import AppTestCase
    from tests.support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, wait_until
except ImportError:
    from app_test_support import AppTestCase
    from support import SimulatedLsjsonResponse, SimulatedRclone, TestServer, wait_until


def _dropbox_hash_bytes(data: bytes) -> str:
    digests = bytearray()
    for offset in range(0, len(data), DROPBOX_HASH_BLOCK_SIZE):
        digests.extend(hashlib.sha256(data[offset : offset + DROPBOX_HASH_BLOCK_SIZE]).digest())
    return hashlib.sha256(bytes(digests)).hexdigest()


class HashDiffTests(AppTestCase):
    def test_dropbox_content_hash_empty_small_and_multichunk(self) -> None:
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        empty = self.temp_dir / "empty.bin"
        empty.write_bytes(b"")
        self.assertEqual(compute_dropbox_content_hash(empty), hashlib.sha256(b"").hexdigest())

        small_data = b"hello dropbox content hash"
        small = self.temp_dir / "small.bin"
        small.write_bytes(small_data)
        self.assertEqual(compute_dropbox_content_hash(small), _dropbox_hash_bytes(small_data))

        multi_data = (b"A" * DROPBOX_HASH_BLOCK_SIZE) + (b"B" * 12345)
        multi = self.temp_dir / "multi.bin"
        multi.write_bytes(multi_data)
        hashes = compute_local_file_hashes(multi, ("dropbox", "sha256", "md5"))
        self.assertEqual(hashes["dropbox"], _dropbox_hash_bytes(multi_data))
        self.assertEqual(hashes["sha256"], hashlib.sha256(multi_data).hexdigest())
        self.assertEqual(hashes["md5"], hashlib.md5(multi_data).hexdigest())

    def test_single_file_hash_diff_endpoint_detects_match_same_size_corruption_and_size_mismatch(self) -> None:
        local_root = self.temp_dir / "local_root"
        (local_root / "Season 3").mkdir(parents=True, exist_ok=True)

        good_bytes = b"clean video payload 1234567890"
        corrupt_same_size_bytes = b"clean video \x00\x00\x00\x00\x00\x00\x00 1234567890"
        self.assertEqual(len(good_bytes), len(corrupt_same_size_bytes))
        truncated_bytes = good_bytes[:10]

        (local_root / "Season 3" / "ok.mkv").write_bytes(good_bytes)
        (local_root / "Season 3" / "hole.mkv").write_bytes(good_bytes)
        (local_root / "Season 3" / "trunc.mkv").write_bytes(good_bytes)

        items = [
            {
                "Path": "ok.mkv",
                "Name": "ok.mkv",
                "Size": len(good_bytes),
                "IsDir": False,
                "Hashes": {"dropbox": _dropbox_hash_bytes(good_bytes)},
            },
            {
                "Path": "hole.mkv",
                "Name": "hole.mkv",
                "Size": len(corrupt_same_size_bytes),
                "IsDir": False,
                "Hashes": {"dropbox": _dropbox_hash_bytes(corrupt_same_size_bytes)},
            },
            {
                "Path": "trunc.mkv",
                "Name": "trunc.mkv",
                "Size": len(truncated_bytes),
                "IsDir": False,
                "Hashes": {"dropbox": _dropbox_hash_bytes(truncated_bytes)},
            },
            {
                "Path": "remote_only.htm",
                "Name": "remote_only.htm",
                "Size": len(good_bytes),
                "IsDir": False,
                "Hashes": {"dropbox": _dropbox_hash_bytes(good_bytes)},
            },
        ]
        rclone = SimulatedRclone(
            lsjson_responses={"dropbox:Season 3": [SimulatedLsjsonResponse(items=items)]}
        )
        app = self._build_app(rclone, local_root=local_root)
        with TestServer(app) as server:
            ok_res = server.post_json(
                "/browse/endpoints/hash-diff",
                {"path": "Season 3/ok.mkv", "path_schema": "2", "target_backend": "dropbox"},
            )
            self.assertEqual(ok_res["diff_state"], "match")
            self.assertTrue(ok_res["matches"])
            self.assertEqual(ok_res["algorithm"], "dropbox")
            self.assertEqual(ok_res["local_hash"], ok_res["remote_hash"])

            hole_res = server.post_json(
                "/browse/endpoints/hash-diff",
                {"path": "Season 3/hole.mkv", "path_schema": "2", "target_backend": "dropbox"},
            )
            self.assertEqual(hole_res["diff_state"], "hash_mismatch")
            self.assertFalse(hole_res["matches"])
            self.assertEqual(hole_res["local_size"], hole_res["remote_size"])
            self.assertNotEqual(hole_res["local_hash"], hole_res["remote_hash"])

            trunc_res = server.post_json(
                "/browse/endpoints/hash-diff",
                {"path": "Season 3/trunc.mkv", "path_schema": "2", "target_backend": "dropbox"},
            )
            self.assertEqual(trunc_res["diff_state"], "size_mismatch")
            self.assertFalse(trunc_res["matches"])

            missing_res = server.post_json(
                "/browse/endpoints/hash-diff",
                {"path": "Season 3/remote_only.htm", "path_schema": "2", "target_backend": "dropbox"},
            )
            self.assertEqual(missing_res["diff_state"], "local_missing")
            self.assertFalse(missing_res["matches"])
            self.assertFalse(missing_res["local_exists"])
            self.assertTrue(missing_res["remote_exists"])

    def test_recursive_hash_diff_scan_sync_and_async_endpoints(self) -> None:
        local_root = self.temp_dir / "local_scan"
        (local_root / "Show" / "Season 1").mkdir(parents=True, exist_ok=True)
        good_a = b"episode one clean bytes"
        good_b = b"episode two clean bytes"
        bad_b = b"episode two \x00\x00\x00\x00\x00 bytes"
        self.assertEqual(len(good_b), len(bad_b))

        (local_root / "Show" / "Season 1" / "ep1.mkv").write_bytes(good_a)
        (local_root / "Show" / "Season 1" / "ep2.mkv").write_bytes(good_b)

        items = [
            {
                "Path": "Season 1/ep1.mkv",
                "Name": "ep1.mkv",
                "Size": len(good_a),
                "IsDir": False,
                "Hashes": {"dropbox": _dropbox_hash_bytes(good_a)},
            },
            {
                "Path": "Season 1/ep2.mkv",
                "Name": "ep2.mkv",
                "Size": len(bad_b),
                "IsDir": False,
                "Hashes": {"dropbox": _dropbox_hash_bytes(bad_b)},
            },
        ]
        rclone = SimulatedRclone(
            lsjson_responses={"dropbox:Show": [SimulatedLsjsonResponse(items=items)]}
        )
        app = self._build_app(rclone, local_root=local_root)
        with TestServer(app) as server:
            sync_res = server.post_json(
                "/browse/endpoints/hash-diff-scan",
                {"path": "Show", "path_schema": "2", "target_backend": "dropbox", "workers": "2"},
            )
            self.assertEqual(sync_res["total_files"], 2)
            self.assertEqual(sync_res["issue_count"], 1)
            self.assertEqual(sync_res["issues"][0]["path"], "Show/Season 1/ep2.mkv")
            self.assertEqual(sync_res["issues"][0]["backends"]["dropbox"]["diff_state"], "hash_mismatch")

            started = server.post_json(
                "/browse/endpoints/hash-diff-scan",
                {"path": "Show", "path_schema": "2", "target_backend": "dropbox", "async": "1"},
            )
            job_id = started["id"]
            final_job: dict[str, object] = {}

            def _done() -> bool:
                job = server.get_json(f"/browse/endpoints/hash-diff-scan?id={job_id}")
                if job.get("status") == "complete":
                    final_job.update(job)
                    return True
                return False

            self.assertTrue(wait_until(_done, timeout=10.0, interval=0.05))
            self.assertEqual(final_job["result"]["issue_count"], 1)


if __name__ == "__main__":
    unittest.main()
