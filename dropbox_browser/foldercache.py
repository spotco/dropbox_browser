"""Background folder metadata cache (recursive size, file count, newest mtime).

Each folder is fetched non-recursively (one rclone lsjson call per folder).
Results are accumulated upward: as each subfolder's direct-children fetch
completes, its totals are propagated to its parent. The displayed numbers
grow in real time until the full subtree is done.

Ownership & lifecycle model
---------------------------
- One authoritative ``DirectoryRecord`` per ``remote_path`` in ``self._records``
  owns version/generation fences, explicit lifecycle state
  (``idle``/``queued``/``running``/``completed``/``failed``/``cancelled``),
  direct listing data, local diff comparison, and recursive aggregation.
- ``DemandTracker`` (``self._demand``) tracks active consumers separately from
  cache-record validity. Work is abandoned only when its last consumer leaves;
  global page-epoch timestamps are used solely for queue priority, never for
  cancelling work owned by another browser tab, search session, media library,
  or explicit refresh.
- Cache files live under ``Cache/FolderInfo/<sha256>.json`` and are written
  outside the manager lock with atomic-only rename retries and write-epoch
  verification. Exhausted Windows ``PermissionError`` (WinError 5) retries
  defer the dirty flush instead of truncating or killing the worker.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .rclone import RcloneClient

from .cacheio import write_json_atomic
from .config import PROJECT_ROOT
from .foldercache_compute import parse_direct_listing
from .foldercache_records import DIFF_CACHE_SCHEMA_VERSION, build_cache_record, validate_cache_record
from .foldercache_state import (
    DemandTracker,
    DirectoryRecord,
    STATE_CANCELLED,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_IDLE,
    STATE_QUEUED,
    STATE_RUNNING,
    apply_child_delta,
)
from .folderdiff import (
    DIFF_DROPBOX_ONLY,
    DIFF_HAS_DIFFS,
    DIFF_LOADING,
    DIFF_SYNCED,
    DIFF_UNAVAILABLE,
    compare_direct_children,
    enumerate_local_children,
)
from .listingcache import ListingCacheManager
from .paths import AmbiguousPathError, CanonicalPathError, ResolutionStatus, canonical_from_remote_path, remote_target
from .priorityqueue import PriorityQueue
from .rclone import RcloneCancelled, RcloneCancelToken, is_directory_not_found_message
from .windows_names import resolve_local_source
from . import workertrace

CACHE_DIR = PROJECT_ROOT / "Cache" / "FolderInfo"

# Folders are intentionally processed breadth-first within each page load.
# Depth is capped so very deep paths share the same effective priority.
BREADTH_FIRST_DEPTH_CAP = 3

# Background lsjson retry schedule (seconds slept before each extra attempt)
# for failures other than "directory not found".
DEFAULT_LISTING_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.5)
DEFAULT_LISTING_FAILURE_COOLDOWN_SECONDS = 10.0

# Bounded atomic replace retry policy for deferred disk flushes.
_FLUSH_REPLACE_BACKOFFS: tuple[float, ...] = (0.005, 0.01, 0.02)
_DEFERRED_FLUSH_BASE_DELAY_SECONDS = 0.2
_DEFERRED_FLUSH_MAX_DELAY_SECONDS = 5.0

# Bounded in-memory retention caps.
_MAX_BROWSE_CLIENTS = 64
_BROWSE_CLIENT_IDLE_TTL_SECONDS = 300.0
_MAX_RECORDS = 4096
_MAX_PROGRESS_EPOCHS = 64
_MAX_TREE_INVALIDATIONS = 256
_CLIENT_ID_MAX_LEN = 64
_CLIENT_ID_PATTERN = re.compile(r"[^A-Za-z0-9_.:-]")


def sanitize_client_id(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = _CLIENT_ID_PATTERN.sub("", raw.strip())[:_CLIENT_ID_MAX_LEN]
    return cleaned or None


def _same_or_child_path(path: str, root: str) -> bool:
    root = root.rstrip("/")
    if path == root:
        return True
    if root.endswith(":"):
        return path.startswith(root)
    return path.startswith(root + "/")


@dataclass(order=True, frozen=True)
class FolderJob:
    """Queued folder-cache job."""

    priority_page: float
    breadth_depth: int
    job_priority: int
    sort_path: str
    page_epoch: float = field(compare=False)
    remote_path: str = field(compare=False)
    job_type: str = field(default="folder", compare=False)

    @classmethod
    def create(cls, remote_path: str, page_epoch: float, breadth_depth: int) -> "FolderJob":
        return cls(-page_epoch, breadth_depth, 0, remote_path, page_epoch, remote_path)


@dataclass(order=True, frozen=True)
class FolderShutdownJob:
    priority_page: float = 0.0
    breadth_depth: int = 0
    job_priority: int = 1
    sort_path: str = ""


@dataclass
class ActiveFolderJob:
    remote_path: str
    page_epoch: float
    generation: int
    cancel_token: RcloneCancelToken


class FolderCacheManager:
    supports_record_lookup = True

    def __init__(
        self,
        rclone: "RcloneClient",
        workers: int,
        ttl_seconds: float,
        listing_cache: ListingCacheManager | None = None,
        local_root: Path | None = None,
        remote: str | None = None,
        *,
        listing_retry_delays: tuple[float, ...] | list[float] | None = None,
        listing_failure_cooldown_seconds: float | None = None,
    ):
        self.rclone = rclone
        self.ttl_seconds = ttl_seconds
        self.listing_retry_delays: tuple[float, ...] = tuple(
            max(0.0, float(delay))
            for delay in (DEFAULT_LISTING_RETRY_DELAYS if listing_retry_delays is None else listing_retry_delays)
        )
        self.listing_failure_cooldown_seconds = max(
            0.0,
            float(
                DEFAULT_LISTING_FAILURE_COOLDOWN_SECONDS
                if listing_failure_cooldown_seconds is None
                else listing_failure_cooldown_seconds
            ),
        )
        self.listing_cache = listing_cache
        self.local_root = local_root.resolve() if local_root else None
        self.remote = (remote or "").rstrip("/")

        self._queue: PriorityQueue = PriorityQueue()
        self._lock = threading.RLock()

        # Single authoritative record table per remote_path (LRU-ordered for bounded retention).
        self._records: OrderedDict[str, DirectoryRecord] = OrderedDict()
        # Global monotonic generation & write-epoch counters prevent ABA reuse across evictions.
        self._generation_seq: int = 0
        self._generation_floor: int = 0
        self._write_epoch_seq: int = 0
        self._evicted_invalidated_at: float | None = None
        # O(1) active/in-progress counters maintained on state transitions.
        self._active_job_count: int = 0
        self._in_progress_count: int = 0
        # Consumer demand ownership (strictly separate from record validity).
        self._demand = DemandTracker(max_consumers=256, idle_ttl_seconds=_BROWSE_CLIENT_IDLE_TTL_SECONDS)
        # Per-client browse state: client_key -> (page_key, nav_seq, page_epoch, last_seen_monotonic)
        self._client_pages: OrderedDict[str, tuple[str | None, int, float, float]] = OrderedDict()
        # Paths pending disk flush (immediate), ref-counted in-flight flushes, and deferred after WinError 5.
        self._dirty_paths: set[str] = set()
        self._flushing_counts: dict[str, int] = {}
        self._deferred_dirty_paths: set[str] = set()
        self._deferred_flush_timer: threading.Timer | None = None
        self._deferred_flush_retries = 0
        # Tree invalidation cutoffs for disk/memory freshness checks (bounded).
        self._tree_invalidations: OrderedDict[str, float] = OrderedDict()
        # Progress counters for display/logging only (never used for cancellation).
        self._latest_page_time: float = 0.0
        self._page_dispatched: int = 0
        self._page_completed: int = 0
        self._progress_by_epoch: OrderedDict[float, dict[str, int]] = OrderedDict()
        # In-process revision for recursive media/search snapshots.
        self._revision = 0
        self._shutdown = False
        self._workers: list[threading.Thread] = []
        self._cleanup_threads: set[threading.Thread] = set()

        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        worker_count = max(1, workers)
        workertrace.append(
            "manager_started",
            workers=worker_count,
            local_root=str(self.local_root) if self.local_root is not None else None,
            remote=self.remote,
        )
        for index in range(worker_count):
            t = threading.Thread(target=self._worker, daemon=True, name=f"folder-cache-worker-{index + 1}")
            t.start()
            self._workers.append(t)
            workertrace.append("worker_started", worker=t.name)

    def shutdown(self, timeout: float = 5.0) -> None:
        timer: threading.Timer | None = None
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            timer = self._deferred_flush_timer
            self._deferred_flush_timer = None
            for record in self._records.values():
                if record.active_job is not None:
                    record.active_job.cancel_token.cancel()
        if timer is not None:
            timer.cancel()
        for _ in self._workers:
            self._queue.put(FolderShutdownJob())
        per_thread_timeout = timeout / max(1, len(self._workers))
        for worker in self._workers:
            worker.join(timeout=per_thread_timeout)
        with self._lock:
            cleanup_threads = list(self._cleanup_threads)
        for cleanup_thread in cleanup_threads:
            cleanup_thread.join(timeout=min(1.0, per_thread_timeout))

    # ------------------------------------------------------------------
    # Record & observability helpers
    # ------------------------------------------------------------------

    def _set_record_state_locked(self, record: DirectoryRecord, new_state: str) -> None:
        old_in_progress = record.state in {STATE_QUEUED, STATE_RUNNING}
        new_in_progress = new_state in {STATE_QUEUED, STATE_RUNNING}
        if old_in_progress != new_in_progress:
            self._in_progress_count += 1 if new_in_progress else -1
            if self._in_progress_count < 0:
                self._in_progress_count = 0
        record.state = new_state

    def _set_active_job_locked(self, record: DirectoryRecord, active_job: ActiveFolderJob | None) -> None:
        had_active = record.active_job is not None
        has_active = active_job is not None
        if had_active != has_active:
            self._active_job_count += 1 if has_active else -1
            if self._active_job_count < 0:
                self._active_job_count = 0
        record.active_job = active_job

    def _alloc_generation_locked(self, min_after: int = 0) -> int:
        self._generation_seq = max(self._generation_seq, min_after) + 1
        return self._generation_seq

    def _alloc_write_epoch_locked(self, min_after: int = 0) -> int:
        self._write_epoch_seq = max(self._write_epoch_seq, min_after) + 1
        return self._write_epoch_seq

    def _bound_records_locked(self, *, protect: str | None = None) -> None:
        if len(self._records) <= _MAX_RECORDS:
            return
        for path, rec in list(self._records.items()):
            if len(self._records) <= _MAX_RECORDS:
                break
            if (
                path == protect
                or rec.active_job is not None
                or rec.state in {STATE_QUEUED, STATE_RUNNING}
                or rec.dirty_write_epoch is not None
                or path in self._dirty_paths
                or path in self._flushing_counts
                or path in self._deferred_dirty_paths
                or rec.pending_children
                or self._demand.has_holders(path)
            ):
                continue
            self._records.pop(path, None)
            # Advance global floor strictly past the evicted record's generation so
            # any future recreation can never suffer generation ABA reuse.
            self._generation_floor = self._alloc_generation_locked(rec.generation)
            if rec.invalidated_at is not None:
                self._evicted_invalidated_at = (
                    rec.invalidated_at
                    if self._evicted_invalidated_at is None
                    else max(self._evicted_invalidated_at, rec.invalidated_at)
                )

    def _get_or_create_record_locked(self, remote_path: str) -> DirectoryRecord:
        record = self._records.get(remote_path)
        if record is None:
            record = DirectoryRecord(
                remote_path=remote_path,
                generation=self._generation_floor,
                diff_status=DIFF_UNAVAILABLE if self.local_root is None else DIFF_LOADING,
                diff_complete=self.local_root is None,
            )
            self._records[remote_path] = record
            self._bound_records_locked(protect=remote_path)
        else:
            self._records.move_to_end(remote_path)
        return record

    def _is_record_fresh_complete_locked(self, record: DirectoryRecord, now: float | None = None) -> bool:
        if not record.is_complete(has_local_root=self.local_root is not None):
            return False
        inv_at = self._invalidated_at_locked(record.remote_path)
        if inv_at is not None and record.cached_at <= inv_at:
            return False
        current_time = time.time() if now is None else now
        if current_time - record.cached_at > self.ttl_seconds:
            return False
        return True

    def generation(self, remote_path: str) -> int:
        """Return the current invalidation generation for one folder path."""
        with self._lock:
            record = self._records.get(remote_path)
            return record.generation if record is not None else self._generation_floor

    def demand_holders(self, remote_path: str) -> frozenset[str]:
        """Return the current set of consumer IDs retaining ``remote_path``."""
        with self._lock:
            return self._demand.holders(remote_path)

    def record_state(self, remote_path: str) -> str:
        """Return the lifecycle state of ``remote_path`` ('idle' if unknown)."""
        with self._lock:
            record = self._records.get(remote_path)
            return record.state if record is not None else STATE_IDLE

    def cancel_active_job(self, remote_path: str) -> bool:
        """Cancel a currently running listing for ``remote_path`` if present."""
        with self._lock:
            record = self._records.get(remote_path)
            if record is None or record.active_job is None:
                return False
            record.active_job.cancel_token.cancel()
            return True

    def _active_job_count_locked(self) -> int:
        return self._active_job_count

    def _in_progress_count_locked(self) -> int:
        return self._in_progress_count

    # ------------------------------------------------------------------
    # Cache file helpers
    # ------------------------------------------------------------------

    def _cache_path(self, remote_path: str) -> Path:
        key = hashlib.sha256(remote_path.encode()).hexdigest()
        return CACHE_DIR / f"{key}.json"

    def _remote_rel_path(self, remote_path: str) -> str | None:
        if not self.remote:
            return None
        return canonical_from_remote_path(self.remote, remote_path)

    def _cached_sibling_names(self, parent_rel: str) -> list[str] | None:
        """Return sibling names already stored for this parent."""
        if self.listing_cache is None:
            return None
        try:
            remote = remote_target(self.remote, parent_rel)
        except CanonicalPathError:
            return None
        items = self.listing_cache.get(remote)
        if items is None:
            return None
        names: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("Name") or item.get("Path") or ""
            if isinstance(name, str) and name and "/" not in name:
                names.append(name)
        return names

    def _local_folder_for_remote(self, remote_path: str) -> Path | None:
        if self.local_root is None:
            return None
        rel_path = self._remote_rel_path(remote_path)
        if rel_path is None:
            return None
        try:
            source = resolve_local_source(
                self.local_root,
                rel_path,
                sibling_names_for_parent=self._cached_sibling_names,
                legacy_when_unlisted=True,
            )
        except AmbiguousPathError:
            return None
        if source.status in {ResolutionStatus.EXACT, ResolutionStatus.COMPATIBILITY, ResolutionStatus.MISSING} and isinstance(source.physical_path, Path):
            return source.physical_path
        return None

    def _invalidated_at_locked(self, remote_path: str) -> float | None:
        invalidated_at = self._evicted_invalidated_at
        record = self._records.get(remote_path)
        if record is not None and record.invalidated_at is not None:
            invalidated_at = (
                record.invalidated_at
                if invalidated_at is None
                else max(invalidated_at, record.invalidated_at)
            )
        for root, cutoff in self._tree_invalidations.items():
            if _same_or_child_path(remote_path, root):
                invalidated_at = cutoff if invalidated_at is None else max(invalidated_at, cutoff)
        return invalidated_at

    def _next_cached_at_locked(self, remote_path: str) -> float:
        now = time.time()
        invalidated_at = self._invalidated_at_locked(remote_path)
        if invalidated_at is not None and now <= invalidated_at:
            return math.nextafter(invalidated_at, math.inf)
        return now

    def _read_disk_record(self, remote_path: str) -> dict[str, Any] | None:
        """Read and validate one on-disk cache record against TTL and invalidation fences."""
        p = self._cache_path(remote_path)
        if not p.exists():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        with self._lock:
            invalidated_at = self._invalidated_at_locked(remote_path)
        if invalidated_at is not None and data.get("cached_at", 0) <= invalidated_at:
            return None
        expected_local_root = str(self.local_root) if self.local_root is not None else None
        return validate_cache_record(
            data,
            expected_local_root=expected_local_root,
            ttl_seconds=self.ttl_seconds,
            now=time.time(),
        )

    def get(self, remote_path: str) -> dict | None:
        """Return cached data (partial or complete), or None if unavailable.

        Checks the authoritative in-memory ``DirectoryRecord`` first so readers
        never observe stale disk lag between completion and deferred flush,
        falling back to disk for records persisted across restarts.
        """
        started = time.perf_counter()
        result: dict | None = None
        expected_local_root = str(self.local_root) if self.local_root is not None else None
        try:
            with self._lock:
                record = self._records.get(remote_path)
                invalidated_at = self._invalidated_at_locked(remote_path)
                if record is not None and record.has_data:
                    cached_at = record.cached_at
                    if invalidated_at is None or cached_at > invalidated_at:
                        complete = record.is_complete(has_local_root=self.local_root is not None)
                        snapshot = build_cache_record(
                            remote_path,
                            record.to_acc_dict(),
                            complete=complete,
                            local_root=expected_local_root,
                            now=cached_at,
                        )
                        validated = validate_cache_record(
                            snapshot,
                            expected_local_root=expected_local_root,
                            ttl_seconds=self.ttl_seconds,
                            now=time.time(),
                        )
                        if validated is not None:
                            result = validated
                            return result
            result = self._read_disk_record(remote_path)
            return result
        finally:
            elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            if elapsed_ms >= workertrace.SLOW_OPERATION_THRESHOLD_MS:
                p = self._cache_path(remote_path)
                file_size = None
                try:
                    file_size = p.stat().st_size
                except OSError:
                    file_size = None
                workertrace.record_diagnostic(
                    "slow_folder_cache_read",
                    remote_path=remote_path,
                    cache_path=str(p),
                    elapsed_ms=elapsed_ms,
                    hit=result is not None,
                    complete=bool(result and result.get("complete")),
                    file_size=file_size,
                )

    def get_direct_listing(self, remote_path: str) -> list[dict] | None:
        """Return cached direct lsjson items for one folder, or None on miss."""
        data = self.get(remote_path)
        if data is None:
            return None
        direct_items = data.get("direct_items")
        if not isinstance(direct_items, list) or not all(isinstance(item, dict) for item in direct_items):
            return None
        return [dict(item) for item in direct_items]

    @property
    def revision(self) -> int:
        """Return the current in-process cache revision."""
        with self._lock:
            return self._revision

    def _advance_revision_locked(self) -> None:
        self._revision += 1

    def invalidate(self, remote_path: str) -> None:
        """Forget cached and in-memory metadata for one remote folder."""
        invalidated_at = time.time()
        with self._lock:
            self._advance_revision_locked()
            record = self._get_or_create_record_locked(remote_path)
            old_parent = record.parent
            old_parent_gen = record.parent_generation
            was_in_progress = record.state in {STATE_QUEUED, STATE_RUNNING}
            next_gen = self._alloc_generation_locked(record.generation)
            next_we = self._alloc_write_epoch_locked(record.write_epoch)
            record.reset_for_invalidation(
                invalidated_at,
                next_generation=next_gen,
                next_write_epoch=next_we,
            )
            if was_in_progress and record.state == STATE_IDLE:
                self._in_progress_count = max(0, self._in_progress_count - 1)
            self._dirty_paths.discard(remote_path)
            self._deferred_dirty_paths.discard(remote_path)
            self._demand.clear_path(remote_path)
            # Detach children that pointed to this invalidated parent.
            for other in self._records.values():
                if other.parent == remote_path:
                    other.parent = None
                    other.parent_generation = None
            # If an existing parent still waited on this invalidated child, mark
            # that parent incomplete/abandoned rather than silently dropping the
            # dependency and letting it complete with missing child data.
            if old_parent is not None:
                parent_rec = self._records.get(old_parent)
                if (
                    parent_rec is not None
                    and parent_rec.generation == old_parent_gen
                    and remote_path in parent_rec.pending_children
                ):
                    parent_rec.abandoned = True
                    if parent_rec.has_data:
                        self._mark_cache_dirty_locked(old_parent, complete=False)
            # Unlink under the lock; even if unlink fails on Windows,
            # record.invalidated_at prevents stale disk records from being read.
            try:
                self._cache_path(remote_path).unlink(missing_ok=True)
            except Exception:
                pass

    def invalidate_tree(self, remote_path: str) -> list[str]:
        """Forget cached and in-memory metadata for a folder and known descendants."""
        invalidated_at = time.time()
        paths = {remote_path}
        with self._lock:
            root_key = remote_path.rstrip("/")
            self._tree_invalidations[root_key] = invalidated_at
            self._tree_invalidations.move_to_end(root_key)
            while len(self._tree_invalidations) > _MAX_TREE_INVALIDATIONS:
                _old_root, old_cutoff = self._tree_invalidations.popitem(last=False)
                self._evicted_invalidated_at = (
                    old_cutoff
                    if self._evicted_invalidated_at is None
                    else max(self._evicted_invalidated_at, old_cutoff)
                )
            for path, record in list(self._records.items()):
                if _same_or_child_path(path, remote_path):
                    paths.add(path)
                for child in record.pending_children:
                    if _same_or_child_path(child, remote_path):
                        paths.add(child)
        for path in sorted(paths, key=lambda value: value.count("/"), reverse=True):
            self.invalidate(path)
        self._start_tree_cleanup(remote_path, invalidated_at)
        return sorted(paths, key=str.casefold)

    def _start_tree_cleanup(self, remote_path: str, invalidated_at: float) -> None:
        thread = threading.Thread(
            target=self._cleanup_tree,
            args=(remote_path, invalidated_at),
            daemon=True,
            name="folder-cache-cleanup",
        )
        with self._lock:
            if self._shutdown:
                return
            self._cleanup_threads.add(thread)
        thread.start()

    def _cleanup_tree(self, remote_path: str, invalidated_at: float) -> None:
        try:
            for cache_file in list(CACHE_DIR.glob("*.json")):
                if self._shutdown:
                    return
                try:
                    data = json.loads(cache_file.read_text(encoding="utf-8"))
                except Exception:
                    continue
                cached_path = data.get("remote_path")
                cached_at = data.get("cached_at", 0)
                if not (
                    isinstance(cached_path, str)
                    and _same_or_child_path(cached_path, remote_path)
                    and cached_at <= invalidated_at
                ):
                    continue
                with self._lock:
                    if self._shutdown:
                        return
                    try:
                        data = json.loads(cache_file.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    cached_path = data.get("remote_path")
                    cached_at = data.get("cached_at", 0)
                    if (
                        isinstance(cached_path, str)
                        and _same_or_child_path(cached_path, remote_path)
                        and cached_at <= invalidated_at
                    ):
                        try:
                            cache_file.unlink(missing_ok=True)
                        except Exception:
                            pass
        finally:
            with self._lock:
                self._cleanup_threads.discard(threading.current_thread())

    def _cache_record_data_locked(self, remote_path: str, complete: bool) -> dict:
        """Build one cache record snapshot from the authoritative in-memory record."""
        record = self._records.get(remote_path)
        acc = record.to_acc_dict() if record is not None else {}
        cached_at = self._next_cached_at_locked(remote_path)
        if record is not None:
            record.cached_at = cached_at
        return build_cache_record(
            remote_path,
            acc,
            complete=complete,
            local_root=str(self.local_root) if self.local_root is not None else None,
            now=cached_at,
        )

    def _write_cache_record(self, remote_path: str, data: dict, target_path: Path | None = None) -> None:
        write_json_atomic(target_path or self._cache_path(remote_path), data)

    def _write_cache(self, remote_path: str, complete: bool) -> None:
        """Flush one cache record to disk immediately."""
        with self._lock:
            self._advance_revision_locked()
            record = self._get_or_create_record_locked(remote_path)
            record.write_epoch = self._alloc_write_epoch_locked(record.write_epoch)
            record.dirty_write_epoch = None
            self._dirty_paths.discard(remote_path)
            self._deferred_dirty_paths.discard(remote_path)
            data = self._cache_record_data_locked(remote_path, complete)
            self._write_cache_record(remote_path, data)

    def _mark_cache_dirty_locked(self, remote_path: str, complete: bool) -> None:
        """Mark one cache record for disk flush after the lock is released."""
        self._advance_revision_locked()
        record = self._get_or_create_record_locked(remote_path)
        record.write_epoch = self._alloc_write_epoch_locked(record.write_epoch)
        record.dirty_write_epoch = record.write_epoch
        record.dirty_complete = bool(complete or (record.dirty_complete and remote_path in self._dirty_paths))
        record.cached_at = self._next_cached_at_locked(remote_path)
        self._dirty_paths.add(remote_path)
        self._deferred_dirty_paths.discard(remote_path)

    def _schedule_deferred_flush_locked(self) -> None:
        if self._shutdown or not self._deferred_dirty_paths:
            return
        if self._deferred_flush_timer is not None:
            return
        delay = min(
            _DEFERRED_FLUSH_MAX_DELAY_SECONDS,
            _DEFERRED_FLUSH_BASE_DELAY_SECONDS * (2 ** min(self._deferred_flush_retries, 5)),
        )
        self._deferred_flush_retries += 1
        timer = threading.Timer(delay, self._run_deferred_flush)
        timer.daemon = True
        timer.name = "folder-cache-deferred-flush"
        self._deferred_flush_timer = timer
        timer.start()

    def _run_deferred_flush(self) -> None:
        with self._lock:
            self._deferred_flush_timer = None
            if self._shutdown:
                return
            self._dirty_paths.update(self._deferred_dirty_paths)
            self._deferred_dirty_paths.clear()
        try:
            self._flush_dirty_cache_writes()
        except Exception:
            self._trace("cache_write_failed", traceback=traceback.format_exc())

    def _flush_dirty_cache_writes(self) -> None:
        """Write pending cache snapshots outside the manager lock using atomic rename only.

        Bounded atomic replace retries handle transient Windows ``WinError 5``
        sharing violations without truncating the target file or blocking the
        lock. Paths whose replace still fails are moved to ``_deferred_dirty_paths``
        and retried by a bounded background timer so a worker is never trapped
        in an infinite retry loop.
        """
        with self._lock:
            if not self._dirty_paths:
                return
            pending_paths = list(self._dirty_paths)
            self._dirty_paths.clear()
            snapshots: list[tuple[str, dict, int, int, bool]] = []
            for remote_path in pending_paths:
                record = self._records.get(remote_path)
                if record is None or record.dirty_write_epoch is None or not record.has_data:
                    continue
                epoch = record.dirty_write_epoch
                snap_gen = record.generation
                complete = record.is_complete(has_local_root=self.local_root is not None) or record.dirty_complete
                record.dirty_write_epoch = None
                record.dirty_complete = False
                self._flushing_counts[remote_path] = self._flushing_counts.get(remote_path, 0) + 1
                data = self._cache_record_data_locked(remote_path, complete)
                snapshots.append((remote_path, data, snap_gen, epoch, complete))

        any_succeeded = False
        for remote_path, data, snap_gen, epoch, complete in snapshots:
            target_path = self._cache_path(remote_path)
            temporary_path = target_path.with_name(
                f".{target_path.name}.{epoch}.{uuid.uuid4().hex}.tmp"
            )
            try:
                with self._lock:
                    record = self._records.get(remote_path)
                    current_epoch = record.write_epoch if record is not None else -1
                    current_gen = record.generation if record is not None else -1
                    if current_epoch != epoch or current_gen != snap_gen:
                        self._trace_locked(
                            "cache_write_skipped_stale",
                            remote_path,
                            write_epoch=epoch,
                            current_epoch=current_epoch,
                        )
                        continue
                self._write_cache_record(remote_path, data, temporary_path)
                replaced = False
                deferred = False
                last_winerror: int | None = None
                last_error = ""
                max_attempts = len(_FLUSH_REPLACE_BACKOFFS) + 1
                for attempt in range(max_attempts):
                    with self._lock:
                        record = self._records.get(remote_path)
                        current_epoch = record.write_epoch if record is not None else -1
                        current_gen = record.generation if record is not None else -1
                        if current_epoch != epoch or current_gen != snap_gen:
                            self._trace_locked(
                                "cache_write_skipped_stale",
                                remote_path,
                                write_epoch=epoch,
                                current_epoch=current_epoch,
                            )
                            replaced = True
                            break
                        try:
                            temporary_path.replace(target_path)
                            replaced = True
                            any_succeeded = True
                            break
                        except FileNotFoundError:
                            # Cache directory removed during teardown.
                            replaced = True
                            break
                        except PermissionError as exc:
                            winerror = getattr(exc, "winerror", None)
                            if winerror not in (None, 5):
                                raise
                            last_winerror = winerror
                            last_error = str(exc)[:500]
                            if attempt == max_attempts - 1:
                                deferred = True
                                break
                    time.sleep(_FLUSH_REPLACE_BACKOFFS[attempt])

                if deferred and not replaced:
                    with self._lock:
                        record = self._records.get(remote_path)
                        if record is not None and record.generation == snap_gen and record.write_epoch == epoch and record.has_data:
                            record.dirty_write_epoch = epoch
                            record.dirty_complete = complete
                            self._deferred_dirty_paths.add(remote_path)
                            self._schedule_deferred_flush_locked()
                        self._trace_locked(
                            "cache_write_replace_deferred",
                            remote_path,
                            error=last_error,
                            winerror=last_winerror,
                        )
            finally:
                with self._lock:
                    remaining = self._flushing_counts.get(remote_path, 0) - 1
                    if remaining <= 0:
                        self._flushing_counts.pop(remote_path, None)
                    else:
                        self._flushing_counts[remote_path] = remaining
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

        if any_succeeded:
            with self._lock:
                self._deferred_flush_retries = 0

    def prime_direct_listing(
        self,
        remote_path: str,
        items: list[dict],
        page_time: float | None = None,
        *,
        expected_generation: int | None = None,
    ) -> None:
        """Seed direct child metadata from a foreground listing.

        Never resets an already-running, direct-done, or complete record, and
        rejects stale payloads when ``expected_generation`` no longer matches.
        """
        direct_listing = parse_direct_listing(items, remote_path)
        if page_time is None:
            page_time = time.time()
        current = self.get(remote_path)
        if current is not None and current.get("complete"):
            return
        with self._lock:
            if self._shutdown:
                return
            record = self._get_or_create_record_locked(remote_path)
            if expected_generation is not None and record.generation != expected_generation:
                return
            if record.direct_done or record.state == STATE_RUNNING:
                return
            record.has_data = True
            record.size = direct_listing.direct_size
            record.count = direct_listing.direct_count
            record.mtime = direct_listing.direct_mtime
            record.diff_status = DIFF_UNAVAILABLE if self.local_root is None else DIFF_LOADING
            record.diff_complete = self.local_root is None
            record.first_diff_path = None
            record.file_statuses = {}
            record.direct_items = direct_listing.direct_items
            record.direct_files = direct_listing.direct_files
            record.direct_folders = direct_listing.direct_folders
            record.child_paths = tuple(direct_listing.subfolders)
            self._mark_cache_dirty_locked(remote_path, complete=False)
            self._trace_locked(
                "direct_listing_primed",
                remote_path,
                page_epoch=page_time,
                direct_files=direct_listing.direct_count,
                subfolders=len(direct_listing.subfolders),
            )
        self._flush_dirty_cache_writes()

    def _trace(self, event: str, remote_path: str | None = None, **details: object) -> None:
        with self._lock:
            self._trace_locked(event, remote_path, **details)

    def _trace_locked(self, event: str, remote_path: str | None = None, **details: object) -> None:
        payload: dict[str, object] = {
            "queue_size": self._queue.qsize(),
            "active_jobs": self._active_job_count_locked(),
            "in_progress": self._in_progress_count_locked(),
            "page_completed": self._page_completed,
            "page_dispatched": self._page_dispatched,
        }
        if remote_path is not None:
            payload["remote_path"] = remote_path
        payload.update(details)
        workertrace.append(event, **payload)

    def _queue_job(self, job: FolderJob, reason: str) -> None:
        self._queue.put(job)
        self._trace(
            "job_queued",
            job.remote_path,
            reason=reason,
            job_type=job.job_type,
            page_epoch=job.page_epoch,
            breadth_depth=job.breadth_depth,
        )

    # ------------------------------------------------------------------
    # Public API & client demand ownership
    # ------------------------------------------------------------------

    @staticmethod
    def browse_consumer(page_key: str, client_id: str | None = None) -> str:
        sanitized = sanitize_client_id(client_id)
        if sanitized:
            return f"browse:{sanitized}:{page_key}"
        return f"browse:{page_key}"

    def _prune_idle_clients_locked(self, now: float) -> None:
        expired_clients = [
            key
            for key, (_page, _seq, _epoch, last_seen) in list(self._client_pages.items())
            if (now - last_seen) > _BROWSE_CLIENT_IDLE_TTL_SECONDS
        ]
        for key in expired_clients:
            prev_page, _seq, _epoch, _last_seen = self._client_pages.pop(key)
            if prev_page is not None:
                client_id = None if key == "_default" else key
                self._release_consumer_locked(self.browse_consumer(prev_page, client_id), cancel_queued=True)
        while len(self._client_pages) > _MAX_BROWSE_CLIENTS:
            key, (prev_page, _seq, _epoch, _last_seen) = self._client_pages.popitem(last=False)
            if prev_page is not None:
                client_id = None if key == "_default" else key
                self._release_consumer_locked(self.browse_consumer(prev_page, client_id), cancel_queued=True)
        for consumer, orphaned in self._demand.prune_idle(now):
            self._handle_orphaned_paths_locked(orphaned, consumer=consumer, cancel_queued=True)

    def _is_stale_client_nav_locked(self, client_id: str | None, nav_seq: int | None) -> bool:
        if nav_seq is None:
            return False
        sanitized = sanitize_client_id(client_id)
        if not sanitized:
            return False
        entry = self._client_pages.get(sanitized)
        if entry is None:
            return False
        return nav_seq < entry[1]

    def is_stale_client_nav(self, client_id: str | None, nav_seq: int | None) -> bool:
        """Return True when a delayed request carries an older ``nav_seq`` for ``client_id``."""
        with self._lock:
            return self._is_stale_client_nav_locked(client_id, nav_seq)

    def touch_browse_client(self, client_id: str | None, page_key: str | None = None) -> None:
        """Refresh the idle lease for one active browser tab."""
        now = time.monotonic()
        sanitized = sanitize_client_id(client_id)
        client_key = sanitized or "_default"
        with self._lock:
            entry = self._client_pages.get(client_key)
            if entry is not None:
                self._client_pages[client_key] = (entry[0], entry[1], entry[2], now)
                self._client_pages.move_to_end(client_key)
            if page_key is not None:
                self._demand.touch(self.browse_consumer(page_key, sanitized), now)

    def status(self, remote_path: str) -> str:
        """Return 'complete', 'partial', 'calculating', or 'pending'."""
        data = self.get(remote_path)
        with self._lock:
            record = self._records.get(remote_path)
            if data is not None and not (record is not None and record.abandoned and not data.get("complete")):
                return "complete" if data.get("complete") else "partial"
            if record is not None and record.state in {STATE_QUEUED, STATE_RUNNING}:
                return "calculating"
        return "pending"

    def notify_page_load(
        self,
        page_time: float,
        *,
        page_key: str | None = None,
        force: bool = False,
        client_id: str | None = None,
        nav_seq: int | None = None,
    ) -> None:
        """Register one client's active page and release only that client's previous page demand."""
        started = time.perf_counter()
        lock_wait_started = time.perf_counter()
        sanitized = sanitize_client_id(client_id)
        client_key = sanitized or "_default"
        now = time.monotonic()
        with self._lock:
            lock_wait_ms = round((time.perf_counter() - lock_wait_started) * 1000, 3)
            self._prune_idle_clients_locked(now)
            previous = self._client_pages.get(client_key)
            previous_page_key = previous[0] if previous is not None else None
            previous_nav_seq = previous[1] if previous is not None else 0

            if nav_seq is not None and previous is not None and nav_seq < previous_nav_seq:
                self._trace_locked(
                    "page_load_stale_ignored",
                    page_epoch=page_time,
                    page_key=page_key,
                    client_id=sanitized,
                    nav_seq=nav_seq,
                    current_nav_seq=previous_nav_seq,
                )
                return

            if (
                not force
                and page_key is not None
                and page_key == previous_page_key
                and (nav_seq is None or nav_seq == previous_nav_seq)
            ):
                self._client_pages[client_key] = (previous_page_key, previous_nav_seq, previous[2], now)
                self._client_pages.move_to_end(client_key)
                self._demand.touch(self.browse_consumer(page_key, sanitized), now)
                self._trace_locked(
                    "page_load_reused",
                    page_epoch=page_time,
                    page_key=page_key,
                    client_id=sanitized,
                    lock_wait_ms=lock_wait_ms,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                )
                return

            effective_seq = nav_seq if nav_seq is not None else (previous_nav_seq + 1)
            self._advance_page_time(page_time)
            self._client_pages[client_key] = (page_key, effective_seq, page_time, now)
            self._client_pages.move_to_end(client_key)
            if previous_page_key is not None and previous_page_key != page_key:
                self._release_consumer_locked(
                    self.browse_consumer(previous_page_key, sanitized),
                    cancel_queued=True,
                )
            self._trace_locked(
                "page_load",
                page_epoch=page_time,
                removed_jobs=0,
                page_key=page_key,
                client_id=sanitized,
                nav_seq=effective_seq,
                force=force,
                lock_wait_ms=lock_wait_ms,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
            )

    def page_epoch_for(self, page_key: str, *, client_id: str | None = None) -> float:
        """Return the active page epoch for ``page_key`` (scoped to ``client_id`` when given)."""
        sanitized = sanitize_client_id(client_id)
        with self._lock:
            if sanitized is not None:
                entry = self._client_pages.get(sanitized)
                if entry is not None and entry[0] == page_key and entry[2]:
                    return entry[2]
            else:
                entry = self._client_pages.get("_default")
                if entry is not None and entry[0] == page_key and entry[2]:
                    return entry[2]
                for entry_page, _seq, entry_epoch, _seen in reversed(self._client_pages.values()):
                    if entry_page == page_key and entry_epoch:
                        return entry_epoch
        return time.time()

    def _advance_page_time(self, page_time: float) -> None:
        """Update display progress counters for the newest page epoch. Lock must be held."""
        if page_time > self._latest_page_time:
            self._latest_page_time = page_time
            self._page_dispatched = 0
            self._page_completed = 0
        self._progress_by_epoch.setdefault(page_time, {"completed": 0, "dispatched": 0})
        self._progress_by_epoch.move_to_end(page_time)
        while len(self._progress_by_epoch) > _MAX_PROGRESS_EPOCHS:
            self._progress_by_epoch.popitem(last=False)

    def _retain_locked(self, remote_path: str, consumer: str) -> None:
        if not consumer:
            return
        self._demand.retain(remote_path, consumer, time.monotonic())

    def release_consumer(self, consumer: str) -> None:
        """Drop one consumer and abandon queued paths whose last consumer left."""
        with self._lock:
            self._release_consumer_locked(consumer, cancel_queued=True)

    def _release_consumer_locked(self, consumer: str, *, cancel_queued: bool) -> None:
        orphaned = self._demand.release_consumer(consumer)
        self._handle_orphaned_paths_locked(orphaned, consumer=consumer, cancel_queued=cancel_queued)

    def _handle_orphaned_paths_locked(self, orphaned: list[str], *, consumer: str, cancel_queued: bool) -> None:
        has_local_root = self.local_root is not None
        for path in orphaned:
            record = self._records.get(path)
            if record is None:
                continue
            if record.is_complete(has_local_root=has_local_root) or record.active_job is not None:
                # A running listing has already started its rclone call; let it
                # finish so a revisit reuses the record instead of listing again.
                continue
            if cancel_queued and record.state == STATE_QUEUED:
                self._set_record_state_locked(record, STATE_CANCELLED)
                self._mark_abandoned_locked(path)
                self._trace_locked("job_canceled", path, consumer=consumer, reason="last_consumer")

    def _mark_abandoned_locked(self, path: str) -> None:
        """Mark incomplete ancestors as partial/abandoned when a child is abandoned."""
        record = self._records.get(path)
        if record is None:
            return
        parent_path = record.parent
        parent_gen = record.parent_generation
        if parent_path is None:
            return
        parent_rec = self._records.get(parent_path)
        if parent_rec is None or parent_rec.generation != parent_gen:
            return
        parent_rec.abandoned = True
        if parent_rec.has_data:
            self._mark_cache_dirty_locked(parent_path, complete=False)
        self._mark_abandoned_locked(parent_path)

    def current_progress(self) -> tuple[int, int]:
        """Return (completed, dispatched) counts for the current page."""
        with self._lock:
            return (self._page_completed, self._page_dispatched)

    def _progress_text_for_epoch(self, page_epoch: float) -> str:
        with self._lock:
            progress = self._progress_by_epoch.get(page_epoch)
            if progress is None:
                return f"{self._page_completed}/{self._page_dispatched}]"
            return f"{progress.get('completed', 0)}/{progress.get('dispatched', 0)}]"

    def _bound_progress_epochs_locked(self, page_epoch: float) -> dict[str, int]:
        progress = self._progress_by_epoch.setdefault(page_epoch, {"completed": 0, "dispatched": 0})
        self._progress_by_epoch.move_to_end(page_epoch)
        while len(self._progress_by_epoch) > _MAX_PROGRESS_EPOCHS:
            self._progress_by_epoch.popitem(last=False)
        return progress

    def _record_dispatched(self, page_epoch: float) -> None:
        progress = self._bound_progress_epochs_locked(page_epoch)
        progress["dispatched"] += 1
        if page_epoch >= self._latest_page_time:
            self._page_dispatched += 1

    def _record_completed(self, page_epoch: float) -> None:
        progress = self._bound_progress_epochs_locked(page_epoch)
        progress["completed"] += 1
        if page_epoch >= self._latest_page_time:
            self._page_completed += 1

    def _resume_unfinished_descendants_locked(
        self,
        root_path: str,
        page_time: float,
        base_depth: int,
        consumer: str,
    ) -> list[tuple[str, float, int]]:
        """Retain ``consumer`` on unfinished descendants and enqueue idle/failed ones."""
        has_local_root = self.local_root is not None
        now_mono = time.monotonic()
        to_enqueue: list[tuple[str, float, int]] = []
        queue: list[tuple[str, int]] = [(root_path, base_depth)]
        seen: set[str] = set()
        idx = 0
        while idx < len(queue):
            current_path, depth = queue[idx]
            idx += 1
            if current_path in seen:
                continue
            seen.add(current_path)
            rec = self._records.get(current_path)
            if rec is None:
                continue
            rec.abandoned = False
            child_depth = min(depth + 1, BREADTH_FIRST_DEPTH_CAP)
            for child_path in list(rec.pending_children):
                child = self._get_or_create_record_locked(child_path)
                # Restore parent link in case the child was invalidated earlier.
                child.parent = current_path
                child.parent_generation = rec.generation
                self._retain_locked(child_path, consumer)
                if self._is_record_fresh_complete_locked(child):
                    self._fold_child_into_parent_locked(child_path, current_path)
                    rec.pending_children.discard(child_path)
                    continue
                if child.is_complete(has_local_root=has_local_root):
                    # Expired complete child must be recomputed.
                    child.direct_done = False
                    child.pending_children.clear()
                    child.child_contribs.clear()
                    self._set_record_state_locked(child, STATE_IDLE)
                if child.direct_done:
                    child.abandoned = False
                    queue.append((child_path, child_depth))
                    continue
                if child.failure_cooldown_until is not None:
                    if now_mono < child.failure_cooldown_until:
                        continue
                    child.failure_cooldown_until = None
                if child.state == STATE_RUNNING and child.active_job is not None:
                    if child.active_job.cancel_token.cancelled or child.active_job.generation != child.generation:
                        prev = child.reschedule_priority or 0.0
                        child.reschedule_priority = max(prev, page_time)
                        self._trace_locked("request_rescheduled", child_path, page_epoch=page_time)
                elif child.state in {STATE_IDLE, STATE_FAILED, STATE_CANCELLED}:
                    self._set_record_state_locked(child, STATE_QUEUED)
                    child.priority_epoch = max(child.priority_epoch, page_time)
                    child.abandoned = False
                    self._record_dispatched(page_time)
                    self._trace_locked(
                        "child_enqueued",
                        child_path,
                        parent=current_path,
                        page_epoch=page_time,
                        breadth_depth=child_depth,
                        reason="resume",
                    )
                    to_enqueue.append((child_path, page_time, child_depth))
        return to_enqueue

    def _request_with_depth(
        self,
        remote_path: str,
        page_time: float,
        breadth_depth: int,
        *,
        cached_data: dict | None = None,
        cached_data_provided: bool = False,
        trace_dedup: bool = True,
        consumer: str | None = None,
        client_id: str | None = None,
        nav_seq: int | None = None,
    ) -> bool:
        """Ensure one folder (and any unfinished descendants) is queued."""
        data = cached_data if cached_data_provided else self.get(remote_path)
        if data is not None and data.get("complete"):
            self._trace("request_skipped_cached", remote_path, page_epoch=page_time)
            return False

        consumer_id = consumer or "scheduler"
        jobs_to_enqueue: list[tuple[FolderJob, str]] = []
        should_flush = False

        with self._lock:
            if self._shutdown:
                return False
            if self._is_stale_client_nav_locked(client_id, nav_seq):
                return False
            self._prune_idle_clients_locked(time.monotonic())
            record = self._get_or_create_record_locked(remote_path)
            has_local_root = self.local_root is not None
            if self._is_record_fresh_complete_locked(record):
                self._trace_locked("request_skipped_cached", remote_path, page_epoch=page_time)
                return False
            if record.is_complete(has_local_root=has_local_root):
                # Record is complete in memory but expired by TTL or invalidated;
                # clear completion state so a fresh listing is enqueued.
                record.direct_done = False
                record.pending_children.clear()
                record.child_contribs.clear()
                self._set_record_state_locked(record, STATE_IDLE)

            self._retain_locked(remote_path, consumer_id)

            if record.failure_cooldown_until is not None:
                if time.monotonic() < record.failure_cooldown_until:
                    if trace_dedup:
                        self._trace_locked("request_deferred_listing_failure", remote_path, page_epoch=page_time)
                    return False
                record.failure_cooldown_until = None

            if record.direct_done:
                resumed = self._resume_unfinished_descendants_locked(
                    remote_path,
                    page_time,
                    breadth_depth,
                    consumer_id,
                )
                for child_path, child_epoch, child_depth in resumed:
                    jobs_to_enqueue.append((FolderJob.create(child_path, child_epoch, child_depth), "resume_child"))
                if not record.pending_children and not record.abandoned:
                    self._maybe_complete_locked(remote_path)
                    should_flush = True
                elif not jobs_to_enqueue:
                    if trace_dedup:
                        self._trace_locked("request_deduplicated", remote_path, page_epoch=page_time)
            elif record.state == STATE_RUNNING and record.active_job is not None:
                if record.active_job.cancel_token.cancelled or record.active_job.generation != record.generation:
                    prev = record.reschedule_priority or 0.0
                    record.reschedule_priority = max(prev, page_time)
                    self._trace_locked("request_rescheduled", remote_path, page_epoch=page_time)
                elif page_time > record.priority_epoch:
                    record.priority_epoch = page_time
                    self._trace_locked("request_refreshed", remote_path, page_epoch=page_time)
                elif trace_dedup:
                    self._trace_locked(
                        "request_deduplicated",
                        remote_path,
                        page_epoch=page_time,
                        owner_page_epoch=record.priority_epoch,
                        active=True,
                    )
            elif record.state == STATE_QUEUED:
                if page_time > record.priority_epoch:
                    record.priority_epoch = page_time
                    removed = self._queue.remove_matching(
                        lambda item: isinstance(item, FolderJob) and item.remote_path == remote_path
                    )
                    self._advance_page_time(page_time)
                    self._record_dispatched(page_time)
                    self._trace_locked(
                        "request_reenqueued",
                        remote_path,
                        page_epoch=page_time,
                        removed_jobs=len(removed),
                    )
                    jobs_to_enqueue.append((FolderJob.create(remote_path, page_time, breadth_depth), "request_reenqueue"))
                elif trace_dedup:
                    self._trace_locked(
                        "request_deduplicated",
                        remote_path,
                        page_epoch=page_time,
                        owner_page_epoch=record.priority_epoch,
                        active=False,
                    )
            else:
                self._set_record_state_locked(record, STATE_QUEUED)
                record.priority_epoch = page_time
                record.abandoned = False
                self._advance_page_time(page_time)
                self._record_dispatched(page_time)
                self._trace_locked("request_enqueued", remote_path, page_epoch=page_time)
                jobs_to_enqueue.append((FolderJob.create(remote_path, page_time, breadth_depth), "request"))

        if should_flush:
            self._flush_dirty_cache_writes()
        for job, reason in jobs_to_enqueue:
            self._queue_job(job, reason)
        return bool(jobs_to_enqueue)

    def request(
        self,
        remote_path: str,
        page_time: float | None = None,
        *,
        consumer: str | None = None,
        client_id: str | None = None,
        nav_seq: int | None = None,
    ) -> None:
        """Enqueue a folder at depth 0 (page-level) for background computation."""
        if page_time is None:
            page_time = time.time()
        self._request_with_depth(
            remote_path,
            page_time,
            0,
            consumer=consumer,
            client_id=client_id,
            nav_seq=nav_seq,
        )

    def ensure_known_subtree(
        self,
        remote_path: str,
        page_epoch: float,
        *,
        record_lookup=None,
        trace_dedup: bool = True,
        consumer: str | None = None,
    ) -> dict[str, int | float]:
        """Queue known missing or incomplete subtree records without blocking."""
        result: dict[str, int | float] = {
            "page_epoch": page_epoch,
            "queued_folder_count": 0,
            "pending_folder_count": 0,
            "missing_folder_count": 0,
        }
        seen: set[str] = set()
        queue: list[tuple[str, int]] = [(remote_path, 0)]
        index = 0

        while index < len(queue):
            current_path, breadth_depth = queue[index]
            index += 1
            if current_path in seen:
                continue
            seen.add(current_path)

            current_data = record_lookup(current_path) if record_lookup is not None else self.get(current_path)
            if current_data is not None:
                current_status = "complete" if current_data.get("complete") else "partial"
            else:
                current_status = self.status(current_path)
            if current_status != "complete":
                result["pending_folder_count"] += 1
                if current_data is None:
                    result["missing_folder_count"] += 1
                if self._request_with_depth(
                    current_path,
                    page_epoch,
                    breadth_depth,
                    cached_data=current_data,
                    cached_data_provided=record_lookup is not None,
                    trace_dedup=trace_dedup,
                    consumer=consumer or f"media:{remote_path}",
                ):
                    result["queued_folder_count"] += 1

            if current_data is None:
                continue

            direct_folders = current_data.get("direct_folders", [])
            if not isinstance(direct_folders, list):
                continue
            child_depth = min(breadth_depth + 1, BREADTH_FIRST_DEPTH_CAP)
            for child in direct_folders:
                if not isinstance(child, dict):
                    continue
                child_remote_path = child.get("remote_path")
                if isinstance(child_remote_path, str) and child_remote_path:
                    queue.append((child_remote_path, child_depth))

        return result

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------

    def _worker(self) -> None:
        while True:
            job = self._queue.get()
            if isinstance(job, FolderShutdownJob):
                self._queue.task_done()
                return
            if not isinstance(job, FolderJob):
                self._queue.task_done()
                continue
            remote_path = job.remote_path
            page_epoch = job.page_epoch
            claimed_active = False
            cancel_token: RcloneCancelToken | None = None
            generation = 0
            effective_page_time = page_epoch
            try:
                with self._lock:
                    self._trace_locked(
                        "job_dequeued",
                        remote_path,
                        page_epoch=page_epoch,
                        job_type=job.job_type,
                        breadth_depth=job.breadth_depth,
                    )
                    record = self._records.get(remote_path)
                    if record is None or record.state != STATE_QUEUED:
                        if record is not None and record.direct_done:
                            self._record_completed(page_epoch)
                            self._trace_locked("job_skipped_complete", remote_path, page_epoch=page_epoch)
                        else:
                            self._trace_locked("job_skipped_unowned", remote_path, page_epoch=page_epoch)
                        continue
                    effective_page_time = max(page_epoch, record.priority_epoch)
                    if record.direct_done:
                        self._set_record_state_locked(
                            record,
                            STATE_COMPLETED
                            if record.is_complete(has_local_root=self.local_root is not None)
                            else STATE_IDLE,
                        )
                        self._record_completed(effective_page_time)
                        self._trace_locked("job_skipped_complete", remote_path, page_epoch=effective_page_time)
                        continue
                    if not self._demand.has_holders(remote_path):
                        self._set_record_state_locked(record, STATE_CANCELLED)
                        self._mark_abandoned_locked(remote_path)
                        self._trace_locked("job_canceled", remote_path, page_epoch=effective_page_time, reason="last_consumer")
                        continue
                    if record.active_job is not None:
                        continue
                    generation = record.generation
                    cancel_token = RcloneCancelToken()
                    self._set_active_job_locked(
                        record,
                        ActiveFolderJob(
                            remote_path,
                            effective_page_time,
                            generation,
                            cancel_token,
                        ),
                    )
                    self._set_record_state_locked(record, STATE_RUNNING)
                    claimed_active = True

                assert cancel_token is not None
                self._trace("job_started", remote_path, page_epoch=effective_page_time, breadth_depth=job.breadth_depth)
                outcome = self._compute(remote_path, effective_page_time, job.breadth_depth, generation, cancel_token)
                with self._lock:
                    record = self._records.get(remote_path)
                    if outcome == "ok":
                        self._record_completed(effective_page_time)
                        self._trace_locked("job_finished", remote_path, page_epoch=effective_page_time)
                    else:
                        if record is not None and record.generation == generation and record.state == STATE_RUNNING:
                            self._set_record_state_locked(
                                record,
                                STATE_FAILED if outcome == "failed" else STATE_IDLE,
                            )
                            if outcome == "failed":
                                self._demand.release_path_consumer(remote_path, "scheduler")
                        self._record_completed(effective_page_time)
                        self._trace_locked("job_aborted", remote_path, page_epoch=effective_page_time)
            except RcloneCancelled:
                with self._lock:
                    record = self._records.get(remote_path)
                    if record is not None and record.generation == generation:
                        self._set_record_state_locked(record, STATE_CANCELLED)
                        self._mark_abandoned_locked(remote_path)
                    self._record_completed(effective_page_time)
                    self._trace_locked("job_canceled_running", remote_path, page_epoch=effective_page_time)
            except Exception:
                # A failed job is not an empty folder and is not complete.
                # Retain any previous valid record; never publish zero metadata.
                with self._lock:
                    record = self._records.get(remote_path)
                    if claimed_active and record is not None and record.generation != generation:
                        self._record_completed(effective_page_time)
                    else:
                        if record is not None:
                            self._set_record_state_locked(record, STATE_FAILED)
                            record.failure_cooldown_until = time.monotonic() + self.listing_failure_cooldown_seconds
                        self._demand.release_path_consumer(remote_path, "scheduler")
                        self._record_completed(effective_page_time)
                        self._trace_locked(
                            "job_failed",
                            remote_path,
                            page_epoch=effective_page_time,
                            error="Background folder job failed",
                            retained_record=bool(record is not None and record.has_data),
                        )
                self._trace(
                    "job_error",
                    remote_path,
                    page_epoch=effective_page_time,
                    traceback=traceback.format_exc(),
                )
            finally:
                reschedule_epoch: float | None = None
                with self._lock:
                    record = self._records.get(remote_path)
                    if claimed_active and record is not None:
                        if record.active_job is not None and record.active_job.cancel_token is cancel_token:
                            self._set_active_job_locked(record, None)
                        if record.state == STATE_RUNNING:
                            self._set_record_state_locked(
                                record,
                                STATE_COMPLETED
                                if record.is_complete(has_local_root=self.local_root is not None)
                                else STATE_IDLE,
                            )
                        if record.reschedule_priority is not None and record.state != STATE_QUEUED:
                            reschedule_epoch = record.reschedule_priority
                            record.reschedule_priority = None
                            record.abandoned = False
                            record.direct_done = False
                            record.pending_children.clear()
                            record.child_contribs.clear()
                            self._set_record_state_locked(record, STATE_QUEUED)
                            record.priority_epoch = reschedule_epoch
                            self._record_dispatched(reschedule_epoch)
                            self._trace_locked("job_rescheduled", remote_path, page_epoch=reschedule_epoch)
                try:
                    self._flush_dirty_cache_writes()
                except Exception:
                    self._trace(
                        "cache_write_failed",
                        remote_path,
                        traceback=traceback.format_exc(),
                    )
                self._queue.task_done()
                if reschedule_epoch is not None:
                    self._queue_job(
                        FolderJob.create(remote_path, reschedule_epoch, job.breadth_depth),
                        "reschedule_after_cancel",
                    )

    def _run_lsjson(self, remote_path: str, page_time: float, cancel_token: RcloneCancelToken):
        context_factory = getattr(self.rclone, "progress_context", None)
        if context_factory is None:
            return self.rclone.run("lsjson", "--", remote_path, cancel_token=cancel_token)
        with context_factory(lambda: self._progress_text_for_epoch(page_time)):
            return self.rclone.run("lsjson", "--", remote_path, cancel_token=cancel_token)

    def _sleep_before_listing_retry(self, delay: float, cancel_token: RcloneCancelToken) -> None:
        deadline = time.monotonic() + delay
        while True:
            if cancel_token.cancelled or self._shutdown:
                raise RcloneCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.05, remaining))

    def _fetch_direct_listing(
        self,
        remote_path: str,
        page_time: float,
        generation: int,
        cancel_token: RcloneCancelToken,
    ) -> tuple[list[dict] | None, str]:
        """Run a live lsjson with bounded retries and generation-safe listing publication."""
        delays = self.listing_retry_delays
        attempts = len(delays) + 1
        last_error = ""
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                self._sleep_before_listing_retry(delays[attempt - 2], cancel_token)
                with self._lock:
                    record = self._records.get(remote_path)
                    if record is None or record.generation != generation:
                        return None, "superseded"
            listing_gen = (
                self.listing_cache.generation(remote_path)
                if self.listing_cache is not None and hasattr(self.listing_cache, "generation")
                else None
            )
            proc = self._run_lsjson(remote_path, page_time, cancel_token)
            stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
            if proc.returncode == 0:
                raw = (proc.stdout or b"").strip()
                if not raw:
                    items: object = []
                else:
                    try:
                        items = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        last_error = f"invalid lsjson output: {exc}"
                        items = None
                if isinstance(items, list):
                    with self._lock:
                        record = self._records.get(remote_path)
                        if record is None or record.generation != generation:
                            return None, "superseded"
                        record.failure_cooldown_until = None
                    if self.listing_cache is not None:
                        if listing_gen is not None:
                            stored = self.listing_cache.set(remote_path, items, expected_generation=listing_gen)
                            if not stored:
                                return None, "superseded"
                        else:
                            self.listing_cache.set(remote_path, items)
                    return items, "rclone" if attempt == 1 else "rclone_retry"
                if items is not None:
                    last_error = "invalid lsjson output: expected a JSON list"
            elif is_directory_not_found_message(stderr):
                with self._lock:
                    record = self._records.get(remote_path)
                    if record is not None:
                        record.failure_cooldown_until = None
                return [], "rclone_not_found"
            else:
                last_error = stderr or f"rclone lsjson exited with code {proc.returncode}"
            self._trace(
                "folder_listing_attempt_failed",
                remote_path,
                page_epoch=page_time,
                attempt=attempt,
                max_attempts=attempts,
                returncode=proc.returncode,
                error=last_error[:500],
            )
        with self._lock:
            record = self._records.get(remote_path)
            if record is not None and record.generation == generation:
                record.failure_cooldown_until = time.monotonic() + self.listing_failure_cooldown_seconds
            self._trace_locked(
                "folder_listing_failed",
                remote_path,
                page_epoch=page_time,
                attempts=attempts,
                error=last_error[:500],
                cooldown_seconds=self.listing_failure_cooldown_seconds,
            )
        return None, "failed"

    def _hydrate_record_from_disk_locked(self, child: DirectoryRecord, cached: dict[str, Any], page_time: float) -> None:
        child.has_data = True
        child.direct_done = True
        child.direct_done_epoch = page_time
        child.abandoned = False
        child.size = int(cached.get("size") or 0)
        child.count = int(cached.get("file_count") or 0)
        child.mtime = cached.get("newest_mtime")
        child.diff_status = cached.get("diff_status", DIFF_LOADING)
        child.diff_complete = bool(cached.get("diff_complete", False))
        child.first_diff_path = cached.get("first_diff_path")
        child.file_statuses = dict(cached.get("file_statuses") or {})
        child.direct_items = [dict(item) for item in (cached.get("direct_items") or [])]
        child.direct_files = [dict(item) for item in (cached.get("direct_files") or [])]
        child.direct_folders = [dict(item) for item in (cached.get("direct_folders") or [])]
        child.cached_at = float(cached.get("cached_at") or self._next_cached_at_locked(child.remote_path))
        child.pending_children.clear()
        self._set_record_state_locked(child, STATE_COMPLETED)

    def _compute(
        self,
        remote_path: str,
        page_time: float,
        breadth_depth: int,
        generation: int,
        cancel_token: RcloneCancelToken,
    ) -> str:
        """Fetch direct children via lsjson (or listing cache), update record, queue subfolders.

        Returns ``'ok'``, ``'superseded'``, or ``'failed'``.
        """
        items = None
        listing_source = "cache"
        if self.listing_cache:
            items = self.listing_cache.get(remote_path)
        if items is None:
            items, listing_source = self._fetch_direct_listing(remote_path, page_time, generation, cancel_token)
            if items is None:
                return listing_source
        self._trace("folder_listing_loaded", remote_path, page_epoch=page_time, source=listing_source, item_count=len(items))

        direct_listing = parse_direct_listing(items, remote_path)
        subfolders = direct_listing.subfolders

        local_folder = self._local_folder_for_remote(remote_path)
        direct_diff_reason: str | None = None
        direct_diff_status = DIFF_HAS_DIFFS
        file_statuses: dict[str, dict] = {}
        if self.local_root is not None:
            local_snapshot = enumerate_local_children(local_folder)
            direct_diff = compare_direct_children(
                direct_listing.remote_children,
                local_snapshot.children,
                local_folder_exists=local_snapshot.folder_exists,
            )
            direct_diff_reason = direct_diff.diff_reason
            direct_diff_status = direct_diff.diff_status
            file_statuses = direct_diff.file_statuses

        # Capture each child's generation before reading pre-lock disk snapshots so
        # a child invalidated between snapshot and attachment is never resurrected.
        with self._lock:
            sf_pre_gen: dict[str, int] = {
                sf: (self._records[sf].generation if sf in self._records else self._generation_floor)
                for sf in subfolders
            }
        sf_disk: dict[str, dict | None] = {sf: self._read_disk_record(sf) for sf in subfolders}

        jobs_to_enqueue: list[tuple[FolderJob, str]] = []
        has_local_root = self.local_root is not None
        now_mono = time.monotonic()

        with self._lock:
            record = self._records.get(remote_path)
            if record is None or record.generation != generation:
                return "superseded"
            page_time = max(page_time, record.priority_epoch)
            record.abandoned = False
            record.has_data = True
            record.direct_done = True
            record.direct_done_epoch = page_time
            record.size = direct_listing.direct_size
            record.count = direct_listing.direct_count
            record.mtime = direct_listing.direct_mtime
            record.diff_status = DIFF_UNAVAILABLE if not has_local_root else DIFF_LOADING
            record.diff_complete = not has_local_root
            record.first_diff_path = None
            record.file_statuses = file_statuses
            record.direct_items = direct_listing.direct_items
            record.direct_files = direct_listing.direct_files
            record.direct_folders = direct_listing.direct_folders
            record.child_paths = tuple(subfolders)
            record.pending_children.clear()
            record.child_contribs.clear()

            if direct_diff_reason is not None:
                self._trace_locked("direct_diff_found", remote_path, reason=direct_diff_reason, diff_status=direct_diff_status)
                self._note_diff_locked(remote_path, direct_diff_reason, direct_diff_status)

            # Phase A (completion barrier): register ALL children before folding or
            # checking parent completion so completion never fires prematurely.
            parent_holders = self._demand.holders(remote_path)
            complete_children: list[str] = []
            child_depth = min(breadth_depth + 1, BREADTH_FIRST_DEPTH_CAP)
            for sf in subfolders:
                child = self._get_or_create_record_locked(sf)
                child.parent = remote_path
                child.parent_generation = generation

                memory_complete = child.is_complete(has_local_root=has_local_root)
                if memory_complete and not self._is_record_fresh_complete_locked(child):
                    # Expired or invalidated complete child must be recomputed.
                    memory_complete = False
                    child.direct_done = False
                    child.pending_children.clear()
                    child.child_contribs.clear()
                    self._set_record_state_locked(child, STATE_IDLE)

                disk_cached = sf_disk.get(sf)
                disk_valid = (
                    not memory_complete
                    and child.state not in {STATE_QUEUED, STATE_RUNNING}
                    and child.generation == sf_pre_gen[sf]
                    and disk_cached is not None
                    and bool(disk_cached.get("complete"))
                )
                if disk_valid and disk_cached is not None:
                    inv_at = self._invalidated_at_locked(sf)
                    if inv_at is not None and disk_cached.get("cached_at", 0) <= inv_at:
                        disk_valid = False

                if disk_valid and disk_cached is not None:
                    self._hydrate_record_from_disk_locked(child, disk_cached, page_time)
                    complete_children.append(sf)
                elif memory_complete:
                    complete_children.append(sf)
                else:
                    record.pending_children.add(sf)
                    for holder in parent_holders:
                        self._retain_locked(sf, holder)
                    if not parent_holders:
                        record.abandoned = True
                    elif child.direct_done:
                        # Child already has its direct listing; inherit demand and
                        # resume any unfinished descendants under it.
                        for holder in parent_holders:
                            resumed = self._resume_unfinished_descendants_locked(sf, page_time, child_depth, holder)
                            for desc_path, desc_epoch, desc_depth in resumed:
                                jobs_to_enqueue.append((FolderJob.create(desc_path, desc_epoch, desc_depth), "child_folder"))
                    elif child.state in {STATE_IDLE, STATE_FAILED, STATE_CANCELLED}:
                        cooldown = child.failure_cooldown_until
                        if cooldown is None or now_mono >= cooldown:
                            child.failure_cooldown_until = None
                            self._set_record_state_locked(child, STATE_QUEUED)
                            child.priority_epoch = max(child.priority_epoch, page_time)
                            child.abandoned = False
                            self._record_dispatched(page_time)
                            self._trace_locked(
                                "child_enqueued",
                                sf,
                                parent=remote_path,
                                page_epoch=page_time,
                                breadth_depth=child_depth,
                            )
                            jobs_to_enqueue.append((FolderJob.create(sf, page_time, child_depth), "child_folder"))

            # Phase B: fold already-complete children, propagate totals upward,
            # then evaluate completion ONCE with the full pending set registered.
            for sf in complete_children:
                self._fold_child_into_parent_locked(sf, remote_path)

            self._mark_cache_dirty_locked(remote_path, complete=False)
            self._propagate_upward_locked(remote_path)

            self._trace_locked(
                "folder_state_updated",
                remote_path,
                page_epoch=page_time,
                subfolders=len(subfolders),
                direct_files=direct_listing.direct_count,
            )
            self._maybe_complete_locked(remote_path)

        for job, reason in jobs_to_enqueue:
            self._queue_job(job, reason)
        return "ok"

    # ------------------------------------------------------------------
    # Aggregation & completion helpers (all require self._lock held)
    # ------------------------------------------------------------------

    def _fold_child_into_parent_locked(self, child_path: str, parent_path: str) -> None:
        parent = self._records.get(parent_path)
        child = self._records.get(child_path)
        if parent is None or child is None or not parent.has_data:
            return
        apply_child_delta(parent, child)
        if child.diff_status in {DIFF_HAS_DIFFS, DIFF_DROPBOX_ONLY}:
            self._note_diff_locked(parent_path, child.first_diff_path or child_path, DIFF_HAS_DIFFS)

    def _propagate_upward_locked(self, path: str) -> None:
        record = self._records.get(path)
        if record is None or not record.has_data:
            return
        parent_path = record.parent
        parent_gen = record.parent_generation
        if parent_path is None:
            return
        parent = self._records.get(parent_path)
        if parent is None or parent.generation != parent_gen or not parent.has_data:
            return
        if not apply_child_delta(parent, record):
            return
        parent_complete = parent.is_complete(has_local_root=self.local_root is not None)
        self._mark_cache_dirty_locked(parent_path, complete=parent_complete)
        self._propagate_upward_locked(parent_path)

    def _on_child_subtree_complete_locked(self, child_path: str) -> None:
        child = self._records.get(child_path)
        if child is None:
            return
        parent_path = child.parent
        parent_gen = child.parent_generation
        if parent_path is None:
            return
        parent = self._records.get(parent_path)
        if parent is None or parent.generation != parent_gen or not parent.has_data:
            return
        if child_path not in parent.pending_children:
            return
        self._fold_child_into_parent_locked(child_path, parent_path)
        parent.pending_children.discard(child_path)
        self._propagate_upward_locked(parent_path)
        if parent.direct_done and not parent.pending_children:
            if parent.abandoned:
                self._mark_cache_dirty_locked(parent_path, complete=False)
                return
            self._maybe_complete_locked(parent_path)

    def _note_diff_locked(self, path: str, reason: str, diff_status: str = DIFF_HAS_DIFFS) -> None:
        """Record completed diff status without forcing metadata completion."""
        record = self._get_or_create_record_locked(path)
        for status in record.file_statuses.values():
            if status.get("diff_status") == DIFF_LOADING:
                status["diff_status"] = diff_status
                status.setdefault("reason", "Skipped after first diff")
        if record.diff_status not in {DIFF_HAS_DIFFS, DIFF_DROPBOX_ONLY}:
            record.diff_status = diff_status
        record.diff_complete = True
        if not record.first_diff_path:
            record.first_diff_path = reason
        self._trace_locked("subtree_diff_marked", path, reason=reason, diff_status=diff_status)

    def _maybe_complete_locked(self, path: str) -> None:
        """Finalize a subtree when direct and all pending child work is done."""
        record = self._records.get(path)
        if record is None or not record.has_data:
            return
        if record.abandoned:
            self._mark_cache_dirty_locked(path, complete=False)
            return
        if not record.direct_done or record.pending_children:
            self._mark_cache_dirty_locked(path, complete=False)
            return
        if record.diff_status in {DIFF_HAS_DIFFS, DIFF_DROPBOX_ONLY}:
            pass
        elif self.local_root is None:
            record.diff_status = DIFF_UNAVAILABLE
            record.diff_complete = True
        else:
            record.diff_status = DIFF_SYNCED
            record.diff_complete = True
        self._set_record_state_locked(record, STATE_COMPLETED)
        self._demand.clear_path(path)
        self._mark_cache_dirty_locked(path, complete=True)
        self._trace_locked("subtree_complete", path, diff_status=record.diff_status)
        self._on_child_subtree_complete_locked(path)
