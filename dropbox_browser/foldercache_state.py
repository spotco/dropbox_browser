"""Authoritative per-directory record and consumer demand tracker for FolderCacheManager."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from .folderdiff import DIFF_DROPBOX_ONLY, DIFF_HAS_DIFFS, DIFF_LOADING

STATE_IDLE = "idle"
STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"


@dataclass
class DirectoryRecord:
    """Single authoritative in-memory record for one remote directory."""

    remote_path: str
    # Version / persistence fences (never reset on invalidate)
    generation: int = 0
    write_epoch: int = 0
    invalidated_at: float | None = None
    dirty_write_epoch: int | None = None
    dirty_complete: bool = False
    cached_at: float = 0.0

    # Explicit lifecycle state
    state: str = STATE_IDLE
    priority_epoch: float = 0.0
    active_job: Any = None
    reschedule_priority: float | None = None
    failure_cooldown_until: float | None = None
    abandoned: bool = False

    # Direct listing & local comparison payload
    has_data: bool = False
    direct_done: bool = False
    direct_done_epoch: float = 0.0
    size: int = 0
    count: int = 0
    mtime: float | None = None
    diff_status: str = DIFF_LOADING
    diff_complete: bool = False
    first_diff_path: str | None = None
    file_statuses: dict[str, dict[str, Any]] = field(default_factory=dict)
    direct_items: list[dict[str, Any]] = field(default_factory=list)
    direct_files: list[dict[str, Any]] = field(default_factory=list)
    direct_folders: list[dict[str, Any]] = field(default_factory=list)
    child_paths: tuple[str, ...] = ()

    # Recursive tree aggregation (generation-qualified parent link)
    parent: str | None = None
    parent_generation: int | None = None
    pending_children: set[str] = field(default_factory=set)
    child_contribs: dict[str, tuple[int, int, float | None]] = field(default_factory=dict)

    def is_complete(self, *, has_local_root: bool) -> bool:
        if not self.has_data or not self.direct_done or self.abandoned or self.pending_children:
            return False
        if not has_local_root:
            return True
        if self.diff_status in {DIFF_HAS_DIFFS, DIFF_DROPBOX_ONLY}:
            return True
        return bool(self.diff_complete)

    def to_acc_dict(self) -> dict[str, Any]:
        """Return a detached dictionary view compatible with build_cache_record."""
        return {
            "size": self.size,
            "count": self.count,
            "mtime": self.mtime,
            "diff_status": self.diff_status,
            "diff_complete": self.diff_complete,
            "first_diff_path": self.first_diff_path,
            "file_statuses": {k: dict(v) for k, v in self.file_statuses.items()},
            "direct_items": [dict(item) for item in self.direct_items],
            "direct_files": [dict(item) for item in self.direct_files],
            "direct_folders": [dict(item) for item in self.direct_folders],
        }

    def reset_for_invalidation(
        self,
        invalidated_at: float,
        *,
        next_generation: int | None = None,
        next_write_epoch: int | None = None,
    ) -> None:
        """Invalidate data and bump version fences while preserving tombstones."""
        self.generation = (self.generation + 1) if next_generation is None else next_generation
        self.write_epoch = (self.write_epoch + 1) if next_write_epoch is None else next_write_epoch
        self.invalidated_at = invalidated_at
        self.dirty_write_epoch = None
        self.dirty_complete = False
        self.cached_at = 0.0
        if self.active_job is None:
            self.state = STATE_IDLE
        self.priority_epoch = 0.0
        self.reschedule_priority = None
        self.failure_cooldown_until = None
        self.abandoned = False
        self.has_data = False
        self.direct_done = False
        self.direct_done_epoch = 0.0
        self.size = 0
        self.count = 0
        self.mtime = None
        self.diff_status = DIFF_LOADING
        self.diff_complete = False
        self.first_diff_path = None
        self.file_statuses = {}
        self.direct_items = []
        self.direct_files = []
        self.direct_folders = []
        self.child_paths = ()
        self.parent = None
        self.parent_generation = None
        self.pending_children.clear()
        self.child_contribs.clear()


class DemandTracker:
    """Tracks which active consumers still want each remote path.

    Consumer ownership is strictly separate from cache-record validity.
    Bounded by max consumer count and idle TTL to prevent unbounded retention.
    """

    def __init__(
        self,
        *,
        max_consumers: int = 256,
        idle_ttl_seconds: float = 300.0,
        scheduler_idle_ttl_seconds: float = 600.0,
    ) -> None:
        self.max_consumers = max(1, int(max_consumers))
        self.idle_ttl_seconds = max(1.0, float(idle_ttl_seconds))
        self.scheduler_idle_ttl_seconds = max(1.0, float(scheduler_idle_ttl_seconds))
        self._by_path: dict[str, set[str]] = {}
        self._by_consumer: dict[str, set[str]] = {}
        self._last_seen: OrderedDict[str, float] = OrderedDict()
        self._scheduler_path_seen: OrderedDict[str, float] = OrderedDict()

    def retain(self, remote_path: str, consumer: str, now: float) -> None:
        if not consumer:
            return
        self._by_path.setdefault(remote_path, set()).add(consumer)
        self._by_consumer.setdefault(consumer, set()).add(remote_path)
        self._last_seen[consumer] = now
        self._last_seen.move_to_end(consumer)
        if consumer == "scheduler":
            self._scheduler_path_seen[remote_path] = now
            self._scheduler_path_seen.move_to_end(remote_path)

    def touch(self, consumer: str, now: float) -> None:
        if consumer in self._last_seen:
            self._last_seen[consumer] = now
            self._last_seen.move_to_end(consumer)

    def holders(self, remote_path: str) -> frozenset[str]:
        return frozenset(self._by_path.get(remote_path, ()))

    def has_holders(self, remote_path: str) -> bool:
        return bool(self._by_path.get(remote_path))

    def paths_for_consumer(self, consumer: str) -> frozenset[str]:
        return frozenset(self._by_consumer.get(consumer, ()))

    def consumer_count(self) -> int:
        return len(self._by_consumer)

    def path_count(self) -> int:
        return len(self._by_path)

    def clear_path(self, remote_path: str) -> None:
        self._scheduler_path_seen.pop(remote_path, None)
        holders = self._by_path.pop(remote_path, None)
        if not holders:
            return
        for consumer in holders:
            paths = self._by_consumer.get(consumer)
            if paths is not None:
                paths.discard(remote_path)
                if not paths:
                    self._by_consumer.pop(consumer, None)
                    self._last_seen.pop(consumer, None)

    def release_path_consumer(self, remote_path: str, consumer: str) -> bool:
        """Drop ``consumer`` from one path only. Returns True if that path now has zero holders."""
        if consumer == "scheduler":
            self._scheduler_path_seen.pop(remote_path, None)
        holders = self._by_path.get(remote_path)
        if not holders or consumer not in holders:
            return False
        holders.discard(consumer)
        paths = self._by_consumer.get(consumer)
        if paths is not None:
            paths.discard(remote_path)
            if not paths:
                self._by_consumer.pop(consumer, None)
                self._last_seen.pop(consumer, None)
        if not holders:
            self._by_path.pop(remote_path, None)
            return True
        return False

    def release_consumer(self, consumer: str) -> list[str]:
        """Drop one consumer and return paths that now have zero holders."""
        self._last_seen.pop(consumer, None)
        if consumer == "scheduler":
            self._scheduler_path_seen.clear()
        paths = self._by_consumer.pop(consumer, None)
        if not paths:
            return []
        orphaned: list[str] = []
        for path in paths:
            holders = self._by_path.get(path)
            if not holders:
                continue
            holders.discard(consumer)
            if not holders:
                self._by_path.pop(path, None)
                orphaned.append(path)
        return orphaned

    def prune_idle(self, now: float) -> list[tuple[str, list[str]]]:
        """Evict expired or excess consumers (including stale scheduler paths)."""
        evicted: list[tuple[str, list[str]]] = []
        expired = [
            consumer
            for consumer, last_seen in list(self._last_seen.items())
            if consumer != "scheduler" and (now - last_seen) > self.idle_ttl_seconds
        ]
        for consumer in expired:
            orphaned = self.release_consumer(consumer)
            evicted.append((consumer, orphaned))
        while len(self._last_seen) > self.max_consumers:
            oldest = next((c for c in self._last_seen if c != "scheduler"), None)
            if oldest is None:
                break
            orphaned = self.release_consumer(oldest)
            evicted.append((oldest, orphaned))
        expired_sched_paths = [
            path
            for path, seen in list(self._scheduler_path_seen.items())
            if (now - seen) > self.scheduler_idle_ttl_seconds
        ]
        if expired_sched_paths:
            orphaned_sched: list[str] = []
            for path in expired_sched_paths:
                if self.release_path_consumer(path, "scheduler"):
                    orphaned_sched.append(path)
            if orphaned_sched:
                evicted.append(("scheduler", orphaned_sched))
        return evicted


def apply_child_delta(parent: DirectoryRecord, child: DirectoryRecord) -> bool:
    """Fold ``child``'s current totals into ``parent`` using delta tracking.

    Returns True when ``parent``'s accumulated totals changed.
    """
    old_size, old_count, old_mtime = parent.child_contribs.get(child.remote_path, (0, 0, None))
    delta_size = child.size - old_size
    delta_count = child.count - old_count
    if delta_size == 0 and delta_count == 0 and child.mtime == old_mtime:
        return False
    parent.child_contribs[child.remote_path] = (child.size, child.count, child.mtime)
    parent.size += delta_size
    parent.count += delta_count
    if child.mtime is not None and (parent.mtime is None or child.mtime > parent.mtime):
        parent.mtime = child.mtime
    return True
