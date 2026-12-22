"""Authoritative per-directory record and consumer demand tracker for FolderCacheManager."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Hashable

from .foldercache_compute import PRESENCE_UNKNOWN, compute_subtree_digest
from .folderdiff import DIFF_DROPBOX_ONLY, DIFF_HAS_DIFFS, DIFF_LOADING

STATE_IDLE = "idle"
STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"

# Collision-safe internal directory identity: (backend_id, backend_fingerprint, rel_path).
RecordKey = tuple[str, str, str]


@dataclass
class DirectoryRecord:
    """Single authoritative in-memory record for one backend directory."""

    remote_path: str
    record_key: RecordKey | None = None
    backend_id: str = ""
    backend_fingerprint: str = ""
    rel_path: str = ""

    # Version / persistence fences (never reset on invalidate)
    generation: int = 0
    write_epoch: int = 0
    invalidated_at: float | None = None
    dirty_write_epoch: int | None = None
    dirty_complete: bool = False
    last_disk_mark_mono: float = 0.0
    cached_at: float = 0.0

    # Explicit lifecycle state
    state: str = STATE_IDLE
    priority_epoch: float = 0.0
    priority_tier: int = 1
    active_job: Any = None
    reschedule_priority: float | None = None
    reschedule_tier: int | None = None
    failure_cooldown_until: float | None = None
    consecutive_failures: int = 0
    abandoned: bool = False

    # Explicit backend directory presence / error semantics
    presence: str = PRESENCE_UNKNOWN
    last_error: str | None = None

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
    normalized_entries: list[dict[str, Any]] = field(default_factory=list)
    arrays_evicted: bool = False
    precomputed_subtree_digest: str | None = None
    child_paths: tuple[Any, ...] = ()

    # Recursive comparison digest & flags (purely derived from complete children)
    direct_has_internal_ambiguity: bool = False
    direct_has_compat_names: bool = False
    has_internal_ambiguity: bool = False
    has_compat_names: bool = False
    subtree_digest: str | None = None

    # Recursive tree aggregation (generation-qualified parent link)
    parent: Any = None
    parent_generation: int | None = None
    pending_children: set[Any] = field(default_factory=set)
    child_contribs: dict[Any, tuple[int, int, float | None]] = field(default_factory=dict)
    child_digests: dict[str, str | None] = field(default_factory=dict)
    child_flags: dict[Any, tuple[bool, bool]] = field(default_factory=dict)

    def is_complete(self, *, has_local_root: bool) -> bool:
        if not self.has_data or not self.direct_done or self.abandoned or self.pending_children:
            return False
        if not has_local_root:
            return True
        if self.diff_status in {DIFF_HAS_DIFFS, DIFF_DROPBOX_ONLY}:
            return True
        return bool(self.diff_complete)

    def recompute_subtree_digest(self) -> str | None:
        any_ambig = self.direct_has_internal_ambiguity or any(amb for amb, _ in self.child_flags.values())
        any_compat = self.direct_has_compat_names or any(compat for _, compat in self.child_flags.values())
        self.has_internal_ambiguity = any_ambig
        self.has_compat_names = any_compat
        if not self.direct_done or self.abandoned or self.pending_children:
            self.subtree_digest = None
            return None
        if self.arrays_evicted and not self.normalized_entries and self.precomputed_subtree_digest is not None:
            self.subtree_digest = None if self.has_internal_ambiguity else self.precomputed_subtree_digest
            return self.subtree_digest
        self.subtree_digest = compute_subtree_digest(
            self.normalized_entries,
            self.child_digests,
            presence=self.presence,
            has_internal_ambiguity=self.has_internal_ambiguity,
        )
        if self.arrays_evicted and self.subtree_digest is not None:
            self.precomputed_subtree_digest = self.subtree_digest
            self.normalized_entries = []
        return self.subtree_digest

    def to_lightweight_snapshot(self) -> dict[str, Any]:
        """O(1) lock-safe shallow snapshot without deep-copying large file arrays under ``_lock``."""
        return {
            "presence": self.presence,
            "last_error": self.last_error,
            "size": self.size,
            "count": self.count,
            "mtime": self.mtime,
            "subtree_digest": self.subtree_digest,
            "has_internal_ambiguity": self.has_internal_ambiguity,
            "has_compat_names": self.has_compat_names,
            "diff_status": self.diff_status,
            "diff_complete": self.diff_complete,
            "first_diff_path": self.first_diff_path,
            "file_statuses_ref": self.file_statuses,
            "direct_items_ref": self.direct_items,
            "direct_files_ref": self.direct_files,
            "direct_folders_ref": self.direct_folders,
            "normalized_entries_ref": self.normalized_entries,
            "arrays_evicted": bool(self.arrays_evicted),
        }

    def to_disk_acc_dict(self) -> dict[str, Any]:
        """Lightweight aggregate-only view for SQLite ``folder_aggregates`` and disk JSON."""
        return {
            "presence": self.presence,
            "last_error": self.last_error,
            "size": self.size,
            "count": self.count,
            "mtime": self.mtime,
            "subtree_digest": self.subtree_digest,
            "has_internal_ambiguity": self.has_internal_ambiguity,
            "has_compat_names": self.has_compat_names,
            "diff_status": self.diff_status,
            "diff_complete": self.diff_complete,
            "first_diff_path": self.first_diff_path,
            "file_statuses": self.file_statuses,
            "direct_folders": self.direct_folders,
        }

    def to_acc_dict(self) -> dict[str, Any]:
        """Return a detached dictionary view compatible with build_cache_record."""
        return {
            "presence": self.presence,
            "last_error": self.last_error,
            "size": self.size,
            "count": self.count,
            "mtime": self.mtime,
            "subtree_digest": self.subtree_digest,
            "has_internal_ambiguity": self.has_internal_ambiguity,
            "has_compat_names": self.has_compat_names,
            "diff_status": self.diff_status,
            "diff_complete": self.diff_complete,
            "first_diff_path": self.first_diff_path,
            "file_statuses": {k: dict(v) for k, v in self.file_statuses.items()},
            "direct_items": [dict(item) for item in self.direct_items],
            "direct_files": [dict(item) for item in self.direct_files],
            "direct_folders": [dict(item) for item in self.direct_folders],
            "normalized_entries": [dict(item) for item in self.normalized_entries],
        }

    def reset_subtree_progress(self) -> None:
        """Clear partial/complete recursive child aggregation state before recomputing."""
        self.direct_done = False
        self.pending_children.clear()
        self.child_contribs.clear()
        self.child_digests.clear()
        self.child_flags.clear()
        self.subtree_digest = None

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
        self.priority_tier = 2
        self.reschedule_priority = None
        self.reschedule_tier = None
        self.failure_cooldown_until = None
        self.consecutive_failures = 0
        self.abandoned = False
        self.presence = PRESENCE_UNKNOWN
        self.last_error = None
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
        self.normalized_entries = []
        self.arrays_evicted = False
        self.precomputed_subtree_digest = None
        self.child_paths = ()
        self.direct_has_internal_ambiguity = False
        self.direct_has_compat_names = False
        self.has_internal_ambiguity = False
        self.has_compat_names = False
        self.subtree_digest = None
        self.parent = None
        self.parent_generation = None
        self.pending_children.clear()
        self.child_contribs.clear()
        self.child_digests.clear()
        self.child_flags.clear()


class DemandTracker:
    """Tracks which active consumers still want each backend directory key.

    Consumer ownership is strictly separate from cache-record validity.
    Bounded by max consumer count and idle TTL to prevent unbounded retention.
    Keys may be collision-safe ``RecordKey`` tuples or legacy path strings.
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
        self._by_path: dict[Hashable, set[str]] = {}
        self._by_consumer: dict[str, set[Hashable]] = {}
        self._last_seen: OrderedDict[str, float] = OrderedDict()
        self._scheduler_path_seen: OrderedDict[Hashable, float] = OrderedDict()

    def retain(self, path_key: Hashable, consumer: str, now: float) -> None:
        if not consumer:
            return
        self._by_path.setdefault(path_key, set()).add(consumer)
        self._by_consumer.setdefault(consumer, set()).add(path_key)
        self._last_seen[consumer] = now
        self._last_seen.move_to_end(consumer)
        if consumer == "scheduler":
            self._scheduler_path_seen[path_key] = now
            self._scheduler_path_seen.move_to_end(path_key)

    def touch(self, consumer: str, now: float) -> None:
        if consumer in self._last_seen:
            self._last_seen[consumer] = now
            self._last_seen.move_to_end(consumer)

    def holders(self, path_key: Hashable) -> frozenset[str]:
        return frozenset(self._by_path.get(path_key, ()))

    def has_holders(self, path_key: Hashable) -> bool:
        return bool(self._by_path.get(path_key))

    def clear_path(self, path_key: Hashable) -> None:
        self._scheduler_path_seen.pop(path_key, None)
        holders = self._by_path.pop(path_key, None)
        if not holders:
            return
        for consumer in holders:
            paths = self._by_consumer.get(consumer)
            if paths is not None:
                paths.discard(path_key)
                if not paths:
                    self._by_consumer.pop(consumer, None)
                    self._last_seen.pop(consumer, None)

    def release_path_consumer(self, path_key: Hashable, consumer: str) -> bool:
        """Drop ``consumer`` from one path only. Returns True if that path now has zero holders."""
        if consumer == "scheduler":
            self._scheduler_path_seen.pop(path_key, None)
        holders = self._by_path.get(path_key)
        if not holders or consumer not in holders:
            return False
        holders.discard(consumer)
        paths = self._by_consumer.get(consumer)
        if paths is not None:
            paths.discard(path_key)
            if not paths:
                self._by_consumer.pop(consumer, None)
                self._last_seen.pop(consumer, None)
        if not holders:
            self._by_path.pop(path_key, None)
            return True
        return False

    def release_consumer(self, consumer: str) -> list[Any]:
        """Drop one consumer and return keys that now have zero holders."""
        self._last_seen.pop(consumer, None)
        if consumer == "scheduler":
            self._scheduler_path_seen.clear()
        paths = self._by_consumer.pop(consumer, None)
        if not paths:
            return []
        orphaned: list[Any] = []
        for path_key in paths:
            holders = self._by_path.get(path_key)
            if not holders:
                continue
            holders.discard(consumer)
            if not holders:
                self._by_path.pop(path_key, None)
                orphaned.append(path_key)
        return orphaned

    def prune_idle(self, now: float) -> list[tuple[str, list[Any]]]:
        """Evict expired or excess consumers (including stale scheduler paths)."""
        evicted: list[tuple[str, list[Any]]] = []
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
            path_key
            for path_key, seen in list(self._scheduler_path_seen.items())
            if (now - seen) > self.scheduler_idle_ttl_seconds
        ]
        if expired_sched_paths:
            orphaned_sched: list[Any] = []
            for path_key in expired_sched_paths:
                if self.release_path_consumer(path_key, "scheduler"):
                    orphaned_sched.append(path_key)
            if orphaned_sched:
                evicted.append(("scheduler", orphaned_sched))
        return evicted


def apply_child_delta(parent: DirectoryRecord, child: DirectoryRecord) -> bool:
    """Fold ``child``'s current totals and comparison metadata into ``parent``.

    Returns True when ``parent``'s accumulated totals or digest metadata changed.
    """
    child_key = child.record_key if child.record_key is not None else child.remote_path
    old_size, old_count, old_mtime = parent.child_contribs.get(child_key, (0, 0, None))
    delta_size = child.size - old_size
    delta_count = child.count - old_count

    old_flags = parent.child_flags.get(child_key)
    new_flags = (child.has_internal_ambiguity, child.has_compat_names)
    flags_changed = old_flags != new_flags
    parent.child_flags[child_key] = new_flags

    digest_changed = False
    if child.rel_path:
        old_digest = parent.child_digests.get(child.rel_path)
        if old_digest != child.subtree_digest:
            parent.child_digests[child.rel_path] = child.subtree_digest
            digest_changed = True

    if delta_size == 0 and delta_count == 0 and child.mtime == old_mtime and not flags_changed and not digest_changed:
        return False
    parent.child_contribs[child_key] = (child.size, child.count, child.mtime)
    parent.size += delta_size
    parent.count += delta_count
    if child.mtime is not None and (parent.mtime is None or child.mtime > parent.mtime):
        parent.mtime = child.mtime
    return True
