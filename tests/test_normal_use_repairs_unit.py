"""Focused unit tests for normal-use repair invariants (reparse tags, topology, retry cap)."""
from __future__ import annotations

import stat as stat_module
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dropbox_browser.backends import (
    BackendCapabilities,
    BackendConfig,
    BackendRegistry,
    build_backend_registry_from_config,
)
from dropbox_browser.comparison import assign_recursive_equality_groups
from dropbox_browser.foldercache_compute import (
    PRESENCE_PRESENT,
    _is_reparse_or_symlink as compute_is_reparse_or_symlink,
)
from dropbox_browser.sync_generalized import _is_reparse_or_symlink as sync_is_reparse_or_symlink


class NormalUseRepairUnitTests(unittest.TestCase):
    def test_reparse_tag_distinguishes_cloud_files_placeholder_from_junction_and_symlink(self) -> None:
        reparse_attr = getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        # Non-surrogate Windows Cloud Files placeholder (0x9000101A) and WOF (0x80000017) -> NOT links.
        cloud_placeholder = SimpleNamespace(
            st_mode=stat_module.S_IFREG | 0o644,
            st_file_attributes=reparse_attr,
            st_reparse_tag=0x9000101A,
        )
        wof_compressed = SimpleNamespace(
            st_mode=stat_module.S_IFREG | 0o644,
            st_file_attributes=reparse_attr,
            st_reparse_tag=0x80000017,
        )
        # Name-surrogate reparse points: junction/mount (0xA0000003) and symlink (0xA000000C) -> ARE links.
        junction = SimpleNamespace(
            st_mode=stat_module.S_IFDIR | 0o755,
            st_file_attributes=reparse_attr,
            st_reparse_tag=0xA0000003,
        )
        symlink_reparse = SimpleNamespace(
            st_mode=stat_module.S_IFREG | 0o644,
            st_file_attributes=reparse_attr,
            st_reparse_tag=0xA000000C,
        )
        fake_path = Path("C:/nonexistent/entry")
        with patch("os.path.isjunction", return_value=False, create=True):
            with patch("os.lstat", return_value=cloud_placeholder):
                self.assertFalse(compute_is_reparse_or_symlink(fake_path))
                self.assertFalse(sync_is_reparse_or_symlink(fake_path))
            with patch("os.lstat", return_value=wof_compressed):
                self.assertFalse(compute_is_reparse_or_symlink(fake_path))
                self.assertFalse(sync_is_reparse_or_symlink(fake_path))
            with patch("os.lstat", return_value=junction):
                self.assertTrue(compute_is_reparse_or_symlink(fake_path))
                self.assertTrue(sync_is_reparse_or_symlink(fake_path))
            with patch("os.lstat", return_value=symlink_reparse):
                self.assertTrue(compute_is_reparse_or_symlink(fake_path))
                self.assertTrue(sync_is_reparse_or_symlink(fake_path))

    def test_is_legacy_browse_topology_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp) / "local"
            local_dir.mkdir()

            # 1) Single-cloud Dropbox alone -> legacy
            reg_single = build_backend_registry_from_config(
                {
                    "DefaultBackend": "dropbox",
                    "Backends": {"dropbox": {"Type": "rclone", "Root": "dropbox:"}},
                },
                cli_remote="dropbox:",
                cli_remote_explicit=False,
                cli_local_root=None,
                cli_local_root_explicit=False,
                base_dir=Path(tmp),
            )
            self.assertTrue(reg_single.is_legacy_browse_topology())

            # 2) Legacy Dropbox + Local -> legacy
            reg_dropbox_local = build_backend_registry_from_config(
                {
                    "DefaultBackend": "dropbox",
                    "Backends": {
                        "local": {"Type": "local", "Root": str(local_dir)},
                        "dropbox": {"Type": "rclone", "Root": "dropbox:"},
                    },
                },
                cli_remote="dropbox:",
                cli_remote_explicit=False,
                cli_local_root=local_dir,
                cli_local_root_explicit=False,
                base_dir=Path(tmp),
            )
            self.assertTrue(reg_dropbox_local.is_legacy_browse_topology())

            # 3) Dual-cloud Dropbox + GDrive (no Local, 2 backends) -> multi-backend (NOT legacy!)
            reg_dual_no_local = build_backend_registry_from_config(
                {
                    "DefaultBackend": "dropbox",
                    "Backends": {
                        "dropbox": {"Type": "rclone", "Root": "dropbox:"},
                        "gdrive": {"Type": "rclone", "Root": "gdrive:"},
                    },
                },
                cli_remote="dropbox:",
                cli_remote_explicit=False,
                cli_local_root=None,
                cli_local_root_explicit=False,
                base_dir=Path(tmp),
            )
            self.assertFalse(reg_dual_no_local.is_legacy_browse_topology())

            # 4) Default GDrive + Local -> multi-backend (NOT legacy!)
            reg_gdrive_default = build_backend_registry_from_config(
                {
                    "DefaultBackend": "gdrive",
                    "Backends": {
                        "local": {"Type": "local", "Root": str(local_dir)},
                        "gdrive": {"Type": "rclone", "Root": "gdrive:"},
                    },
                },
                cli_remote="dropbox:",
                cli_remote_explicit=False,
                cli_local_root=local_dir,
                cli_local_root_explicit=False,
                base_dir=Path(tmp),
            )
            self.assertFalse(reg_gdrive_default.is_legacy_browse_topology())

    def test_local_first_equality_groups_merge_identical_clouds_without_transitive_cloud_merge(self) -> None:
        backends = (
            BackendConfig(
                backend_id="local",
                backend_type="local",
                label="Local",
                short_label="L",
                root="/loc",
                capabilities=BackendCapabilities(),
                fingerprint="fp-local",
            ),
            BackendConfig(
                backend_id="dropbox",
                backend_type="rclone",
                label="Dropbox",
                short_label="D",
                root="dropbox:",
                capabilities=BackendCapabilities(),
                fingerprint="fp-dropbox",
            ),
            BackendConfig(
                backend_id="gdrive",
                backend_type="rclone",
                label="GDrive",
                short_label="G",
                root="gdrive:",
                capabilities=BackendCapabilities(),
                fingerprint="fp-gdrive",
            ),
        )

        # Case 1: Identical clouds (Vacation.JPG) + case-differing Local (vacation.jpg) -> all in group A!
        records_same_cloud = {
            ("local", "Photos"): {
                "complete": True,
                "presence": PRESENCE_PRESENT,
                "subtree_digest": "digest-local-lower",
                "normalized_entries": [{"canonical_name": "vacation.jpg", "is_dir": False, "size": 10, "readable": True}],
            },
            ("dropbox", "Photos"): {
                "complete": True,
                "presence": PRESENCE_PRESENT,
                "subtree_digest": "digest-cloud-upper",
                "normalized_entries": [{"canonical_name": "Vacation.JPG", "is_dir": False, "size": 10, "readable": True}],
            },
            ("gdrive", "Photos"): {
                "complete": True,
                "presence": PRESENCE_PRESENT,
                "subtree_digest": "digest-cloud-upper",
                "normalized_entries": [{"canonical_name": "Vacation.JPG", "is_dir": False, "size": 10, "readable": True}],
            },
        }
        replicas_same = {
            bid: {
                "state": PRESENCE_PRESENT,
                "complete": True,
                "_subtree_digest": records_same_cloud[(bid, "Photos")]["subtree_digest"],
            }
            for bid in ("local", "dropbox", "gdrive")
        }
        groups_same = assign_recursive_equality_groups(
            backends=backends,
            rel_path="Photos",
            replicas=replicas_same,
            local_backend_id="local",
            record_reader=lambda b, p: records_same_cloud.get((b, p)),
        )
        self.assertEqual(groups_same, {"A": ["local", "dropbox", "gdrive"]})

        # Case 2: Two clouds differ by Windows-compat name (Show:1 vs Show_1) with Local (Show_1) ->
        # clouds must NOT transitively merge into one group via Local!
        records_diff_cloud = {
            ("local", "Shows"): {
                "complete": True,
                "presence": PRESENCE_PRESENT,
                "subtree_digest": "digest-underscore",
                "normalized_entries": [{"canonical_name": "Show_1.txt", "is_dir": False, "size": 10, "readable": True}],
            },
            ("dropbox", "Shows"): {
                "complete": True,
                "presence": PRESENCE_PRESENT,
                "subtree_digest": "digest-colon",
                "normalized_entries": [{"canonical_name": "Show:1.txt", "is_dir": False, "size": 10, "readable": True}],
            },
            ("gdrive", "Shows"): {
                "complete": True,
                "presence": PRESENCE_PRESENT,
                "subtree_digest": "digest-question",
                "normalized_entries": [{"canonical_name": "Show?1.txt", "is_dir": False, "size": 10, "readable": True}],
            },
        }
        replicas_diff = {
            bid: {
                "state": PRESENCE_PRESENT,
                "complete": True,
                "_subtree_digest": records_diff_cloud[(bid, "Shows")]["subtree_digest"],
            }
            for bid in ("local", "dropbox", "gdrive")
        }
        groups_diff = assign_recursive_equality_groups(
            backends=backends,
            rel_path="Shows",
            replicas=replicas_diff,
            local_backend_id="local",
            record_reader=lambda b, p: records_diff_cloud.get((b, p)),
        )
        self.assertEqual(groups_diff, {"A": ["local", "dropbox"], "B": ["gdrive"]})


if __name__ == "__main__":
    unittest.main()
