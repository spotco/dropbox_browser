from __future__ import annotations

import unittest

from dropbox_browser.foldercache_state import (
    DemandTracker,
    DirectoryRecord,
    STATE_IDLE,
    STATE_QUEUED,
    apply_child_delta,
)
from dropbox_browser.folderdiff import DIFF_HAS_DIFFS, DIFF_LOADING, DIFF_SYNCED


class DirectoryRecordStateTests(unittest.TestCase):
    def test_apply_child_delta_updates_parent_and_tracks_deltas(self) -> None:
        parent = DirectoryRecord(remote_path="root", has_data=True, direct_done=True, size=10, count=1, mtime=5.0)
        child = DirectoryRecord(remote_path="root/child", has_data=True, direct_done=True, size=7, count=2, mtime=9.0)

        changed = apply_child_delta(parent, child)
        self.assertTrue(changed)
        self.assertEqual(parent.size, 17)
        self.assertEqual(parent.count, 3)
        self.assertEqual(parent.mtime, 9.0)
        self.assertEqual(parent.child_contribs["root/child"], (7, 2, 9.0))

        # No-op when child totals did not change
        self.assertFalse(apply_child_delta(parent, child))

        # Repeated update applies delta only
        child.size = 9
        child.count = 3
        self.assertTrue(apply_child_delta(parent, child))
        self.assertEqual(parent.size, 19)
        self.assertEqual(parent.count, 4)

    def test_is_complete_enforces_direct_pending_abandoned_and_diff_invariants(self) -> None:
        rec = DirectoryRecord(remote_path="root", has_data=True, direct_done=True, diff_status=DIFF_LOADING, diff_complete=False)
        self.assertTrue(rec.is_complete(has_local_root=False))
        self.assertFalse(rec.is_complete(has_local_root=True))

        rec.diff_status = DIFF_HAS_DIFFS
        self.assertTrue(rec.is_complete(has_local_root=True))

        rec.pending_children.add("root/child")
        self.assertFalse(rec.is_complete(has_local_root=True))
        self.assertFalse(rec.is_complete(has_local_root=False))

        rec.pending_children.clear()
        rec.abandoned = True
        self.assertFalse(rec.is_complete(has_local_root=False))

        rec.abandoned = False
        rec.diff_status = DIFF_SYNCED
        rec.diff_complete = True
        self.assertTrue(rec.is_complete(has_local_root=True))

    def test_reset_for_invalidation_bumps_generation_and_preserves_tombstone(self) -> None:
        rec = DirectoryRecord(
            remote_path="root",
            generation=2,
            write_epoch=5,
            has_data=True,
            direct_done=True,
            state=STATE_QUEUED,
            size=42,
            count=3,
        )
        rec.pending_children.add("root/sub")
        rec.reset_for_invalidation(1234.5)

        self.assertEqual(rec.generation, 3)
        self.assertEqual(rec.write_epoch, 6)
        self.assertEqual(rec.invalidated_at, 1234.5)
        self.assertEqual(rec.state, STATE_IDLE)
        self.assertFalse(rec.has_data)
        self.assertFalse(rec.direct_done)
        self.assertEqual(rec.size, 0)
        self.assertEqual(rec.pending_children, set())


class DemandTrackerTests(unittest.TestCase):
    def test_overlapping_consumers_only_orphan_path_when_last_leaves(self) -> None:
        tracker = DemandTracker(max_consumers=8, idle_ttl_seconds=60.0)
        tracker.retain("dropbox:a", "browse:tab1:a", 10.0)
        tracker.retain("dropbox:a", "browse:tab2:a", 11.0)
        tracker.retain("dropbox:a", "search:s1", 12.0)

        self.assertEqual(tracker.release_consumer("browse:tab1:a"), [])
        self.assertTrue(tracker.has_holders("dropbox:a"))
        self.assertEqual(tracker.release_consumer("browse:tab2:a"), [])
        self.assertTrue(tracker.has_holders("dropbox:a"))
        self.assertEqual(tracker.release_consumer("search:s1"), ["dropbox:a"])
        self.assertFalse(tracker.has_holders("dropbox:a"))

    def test_clear_path_and_idle_pruning_bound_retention(self) -> None:
        tracker = DemandTracker(max_consumers=2, idle_ttl_seconds=30.0)
        tracker.retain("dropbox:p1", "browse:c1:p1", 10.0)
        tracker.retain("dropbox:p2", "browse:c2:p2", 20.0)
        tracker.retain("dropbox:p3", "browse:c3:p3", 30.0)
        tracker.retain("dropbox:sched", "scheduler", 1.0)

        evicted = tracker.prune_idle(50.0)
        # c1 expired (50 - 10 > 30); scheduler is exempt from TTL/LRU eviction
        evicted_consumers = [c for c, _ in evicted]
        self.assertIn("browse:c1:p1", evicted_consumers)
        self.assertNotIn("scheduler", evicted_consumers)
        self.assertTrue(tracker.has_holders("dropbox:sched"))

        tracker.clear_path("dropbox:sched")
        self.assertFalse(tracker.has_holders("dropbox:sched"))


if __name__ == "__main__":
    unittest.main()
