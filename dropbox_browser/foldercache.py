"""Background folder metadata cache (recursive size, file count, newest mtime, subtree digest).

Generalized multi-backend hierarchy manager:
- One authoritative ``DirectoryRecord`` per collision-safe ``RecordKey``
  ``(backend_id, backend_fingerprint, rel_path)`` in ``self._records``.
- Isolated per-backend worker pools (``workers`` threads per registered backend —
  local, Dropbox, GDrive, and any additional configured backend instance) so a
  hung or throttled remote can never starve workers or foreground I/O on another
  backend.
- ``DemandTracker`` (``self._demand``) tracks active consumers separately from
  cache-record validity. Work is abandoned only when its last consumer leaves;
  bounded lease expiry cleans up disconnected clients and cancels orphaned
  queued/running work atomically via generation fencing.
- Cache files live under ``Cache/FolderInfo/<sha256>.json`` with schema v10
  namespace verification and atomic-only rename retries + deferred flush on
  Windows ``WinError 5``.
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
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:
    from .rclone import RcloneClient

from .backends import (
    BackendRegistry,
    BaseBackendAdapter,
    LocalBackendAdapter,
    RcloneBackendAdapter,
    build_legacy_backend_registry,
    rclone_lsjson_flags_for_adapter,
)
from .cacheio import write_json_atomic
from .config import PROJECT_ROOT
from .foldercache_compute import (
    PRESENCE_AMBIGUOUS,
    PRESENCE_ERROR,
    PRESENCE_MISSING,
    PRESENCE_PRESENT,
    PRESENCE_UNSUPPORTED,
    compute_subtree_digest,
    enumerate_local_directory,
    parse_direct_listing,
)
from .foldercache_pool import (
    BackendWorkerPool,
    PRIORITY_TIER_ACTIVE_DIRECT,
    PRIORITY_TIER_ACTIVE_RECURSIVE,
    PRIORITY_TIER_COMPARISON,
)
from .foldercache_records import (
    DIFF_CACHE_SCHEMA_VERSION,
    build_cache_record,
    build_lightweight_cache_record,
    validate_cache_record,
)
from .index_sync import adapter_changes_kind
from .foldercache_state import (
    DemandTracker,
    DirectoryRecord,
    RecordKey,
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
from .paths import (
    AmbiguousPathError,
    CanonicalPathError,
    ResolutionStatus,
    child_canonical_path,
    clean_rel_path,
    canonical_from_remote_path,
    parent_canonical_path,
    remote_target,
)
from .rclone import RcloneCancelled, RcloneCancelToken, is_directory_not_found_message
from .windows_names import resolve_local_source
from . import workertrace

CACHE_DIR = PROJECT_ROOT / "Cache" / "FolderInfo"

# Folders are intentionally processed breadth-first within each priority tier & page load.
BREADTH_FIRST_DEPTH_CAP = 3

# Background lsjson retry schedule (seconds slept before each extra attempt)
# for failures other than "directory not found".
DEFAULT_LISTING_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.5)
DEFAULT_LISTING_FAILURE_COOLDOWN_SECONDS = 10.0

# Bounded atomic replace retry policy for deferred disk flushes.
_FLUSH_REPLACE_BACKOFFS: tuple[float, ...] = (0.005, 0.01, 0.02)
_DEFERRED_FLUSH_BASE_DELAY_SECONDS = 0.2
_DEFERRED_FLUSH_MAX_DELAY_SECONDS = 5.0
# Minimum interval between disk flushes of an incomplete ancestor during rapid
# recursive child propagation; completion and abandonment always flush immediately.
_INCOMPLETE_ANCESTOR_DISK_FLUSH_INTERVAL_SECONDS = 2.0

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


def _same_or_child_rel_path(path: str, root: str) -> bool:
    root_norm = root.strip("/")
    path_norm = path.strip("/")
    if not root_norm:
        return True
    if path_norm == root_norm:
        return True
    return path_norm.startswith(root_norm + "/")


def _same_or_child_key(key: RecordKey, root_key: RecordKey) -> bool:
    if key[0] != root_key[0] or key[1] != root_key[1]:
        return False
    if key[0] == "_raw":
        root = root_key[2].rstrip("/")
        path = key[2]
        if path == root:
            return True
        if root.endswith(":"):
            return path.startswith(root)
        return path.startswith(root + "/")
    return _same_or_child_rel_path(key[2], root_key[2])


@dataclass(order=True, frozen=True)
class FolderJob:
    """Queued folder-cache job ordered by priority tier, page epoch, then breadth depth."""

    priority_tier: int
    priority_page: float
    breadth_depth: int
    job_priority: int
    sort_key: RecordKey
    page_epoch: float = field(compare=False)
    record_key: RecordKey = field(compare=False)
    remote_path: str = field(compare=False)
    job_type: str = field(default="folder", compare=False)

    @classmethod
    def create(
        cls,
        remote_path: str,
        page_epoch: float,
        breadth_depth: int,
        *,
        record_key: RecordKey | None = None,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
    ) -> "FolderJob":
        key = record_key if record_key is not None else ("_raw", "", remote_path)
        return cls(
            priority_tier,
            -page_epoch,
            breadth_depth,
            0,
            key,
            page_epoch,
            key,
            remote_path,
        )


class _RecordTable(OrderedDict):
    """OrderedDict keyed by ``RecordKey`` that transparently resolves legacy ``str`` keys."""

    def __init__(self, resolver) -> None:
        super().__init__()
        self._resolver = resolver

    def _norm(self, key: Any) -> Any:
        if isinstance(key, str):
            return self._resolver(key)[0]
        return key

    def __getitem__(self, key: Any) -> Any:
        return super().__getitem__(self._norm(key))

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(self._norm(key), value)

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(self._norm(key))

    def __contains__(self, key: object) -> bool:
        return super().__contains__(self._norm(key))

    def get(self, key: Any, default: Any = None) -> Any:
        return super().get(self._norm(key), default)

    def pop(self, key: Any, *args: Any) -> Any:
        return super().pop(self._norm(key), *args)

    def move_to_end(self, key: Any, last: bool = True) -> None:
        super().move_to_end(self._norm(key), last=last)


@dataclass(order=True, frozen=True)
class FolderShutdownJob:
    priority_tier: int = 99
    priority_page: float = 0.0
    breadth_depth: int = 0
    job_priority: int = 1
    sort_key: RecordKey = ("", "", "")


@dataclass
class ActiveFolderJob:
    record_key: RecordKey
    remote_path: str
    page_epoch: float
    generation: int
    cancel_token: RcloneCancelToken
    priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE
    preempted: bool = False


class FolderCacheManager:
    supports_record_lookup = True
    LARGE_FOLDER_ARRAY_EVICT_THRESHOLD = 2000

    def __init__(
        self,
        rclone: "RcloneClient",
        workers: int,
        ttl_seconds: float,
        listing_cache: ListingCacheManager | None = None,
        local_root: Path | None = None,
        remote: str | None = None,
        *,
        backend_registry: BackendRegistry | None = None,
        index_db: Any = None,
        listing_retry_delays: tuple[float, ...] | list[float] | None = None,
        listing_failure_cooldown_seconds: float | None = None,
        max_listing_failures: int | None = None,
    ):
        self.rclone = rclone
        self.ttl_seconds = ttl_seconds
        self.index_db = index_db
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
        self.max_listing_failures = max(
            1,
            int(3 if max_listing_failures is None else max_listing_failures),
        )
        self.listing_cache = listing_cache
        self.local_root = local_root.resolve() if local_root else None
        self.remote = (remote or "").rstrip("/")

        if backend_registry is not None:
            self.backend_registry = backend_registry
        else:
            self.backend_registry = build_legacy_backend_registry(
                remote=self.remote or "dropbox:",
                local_root=self.local_root,
                rclone=self.rclone,
            )

        # Legacy Dropbox/local diff computation applies only to the legacy default remote backend
        # when local_root is configured.
        default_adapter = self.backend_registry.default_backend
        self._legacy_remote_backend_id: str | None = (
            default_adapter.backend_id if not default_adapter.is_local else None
        )
        if not self.remote and not default_adapter.is_local:
            self.remote = default_adapter.root.rstrip("/")
        if self.local_root is None and self.backend_registry.local_backend is not None:
            self.local_root = self.backend_registry.local_backend.root_path

        self._lock = threading.RLock()

        # Single authoritative record table keyed by collision-safe RecordKey (LRU-ordered).
        self._records: OrderedDict[RecordKey, DirectoryRecord] = _RecordTable(self._resolve_legacy_remote_path)
        self._disk_read_cache_lock = threading.Lock()
        self._disk_read_cache: OrderedDict[Path, tuple[int, int, dict[str, Any]]] = OrderedDict()
        # Separate tier for large folder records (>= 256 KB) so background crawls of tiny folders never evict them.
        self._large_disk_read_cache: OrderedDict[Path, tuple[int, int, dict[str, Any]]] = OrderedDict()
        # Global monotonic generation & write-epoch counters prevent ABA reuse across evictions.
        self._generation_seq: int = 0
        self._generation_floor: int = 0
        self._write_epoch_seq: int = 0
        self._evicted_invalidated_at: float | None = None
        # O(1) active/in-progress counters maintained on state transitions.
        self._active_job_count: int = 0
        self._peak_active_job_count: int = 0
        self._in_progress_count: int = 0
        # Isolated per-backend worker pools: each registered backend owns its own
        # priority queue, worker threads, I/O concurrency budget, and foreground
        # preemption/pause gate so a hung backend never starves another backend.
        worker_count = max(1, workers)
        self.worker_limit = worker_count
        self._pools: dict[str, BackendWorkerPool] = {}
        self._default_pool_id: str = (
            self._legacy_remote_backend_id
            if self._legacy_remote_backend_id
            else default_adapter.backend_id
        )
        # Consumer demand ownership (strictly separate from record validity).
        self._demand = DemandTracker(max_consumers=256, idle_ttl_seconds=_BROWSE_CLIENT_IDLE_TTL_SECONDS)
        # Per-client browse state: client_key -> (page_key, nav_seq, page_epoch, last_seen_monotonic)
        self._client_pages: OrderedDict[str, tuple[str | None, int, float, float]] = OrderedDict()
        # Paths pending disk flush (immediate), ref-counted in-flight flushes, and deferred after WinError 5.
        self._dirty_paths: set[RecordKey] = set()
        self._flushing_counts: dict[RecordKey, int] = _RecordTable(self._resolve_legacy_remote_path)
        self._deferred_dirty_paths: set[RecordKey] = set()
        self._deferred_flush_timer: threading.Timer | None = None
        self._deferred_flush_retries = 0
        # Tree invalidation cutoffs for disk/memory freshness checks (bounded, namespaced by RecordKey).
        self._tree_invalidations: OrderedDict[RecordKey, float] = OrderedDict()
        # Progress counters for display/logging only (never used for cancellation).
        self._latest_page_time: float = 0.0
        self._page_dispatched: int = 0
        self._page_completed: int = 0
        self._progress_by_epoch: OrderedDict[float, dict[str, int]] = OrderedDict()
        # In-process revision for recursive media/search/comparison snapshots.
        self._revision = 0
        self._children_revisions: dict[str, int] = {}
        self._shutdown = False
        self._cleanup_threads: set[threading.Thread] = set()

        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self._load_tree_invalidations()
        workertrace.append(
            "manager_started",
            workers=worker_count,
            workers_per_backend=worker_count,
            local_root=str(self.local_root) if self.local_root is not None else None,
            remote=self.remote,
            backends=list(self.backend_registry.backend_ids),
        )
        eager_pool_ids = [
            adapter.backend_id
            for adapter in self.backend_registry.backends
            if adapter.capabilities.readable
        ]
        if not eager_pool_ids:
            eager_pool_ids = [self._default_pool_id]
        if self._default_pool_id not in eager_pool_ids:
            self._default_pool_id = eager_pool_ids[0]
        for pool_id in eager_pool_ids:
            self._get_or_create_pool(pool_id)

    def _get_or_create_pool(self, pool_id: str | None) -> BackendWorkerPool:
        resolved_id = pool_id or self._default_pool_id
        with self._lock:
            pool = self._pools.get(resolved_id)
            if pool is not None:
                return pool
            pool = BackendWorkerPool(resolved_id, self.worker_limit)
            self._pools[resolved_id] = pool
            if not self._shutdown:
                pool.start(
                    self._worker,
                    on_worker_started=lambda t: workertrace.append(
                        "worker_started",
                        worker=t.name,
                        backend_id=resolved_id,
                    ),
                )
            return pool

    def _target_pools(
        self,
        *,
        backend_id: str | None = None,
        backend_ids: Iterable[str] | None = None,
    ) -> list[BackendWorkerPool]:
        ids: list[str] = []
        if backend_ids is not None:
            for bid in backend_ids:
                if bid and bid not in ids:
                    ids.append(bid)
        elif backend_id is not None:
            ids.append(backend_id)
        if ids:
            return [self._get_or_create_pool(bid) for bid in ids]
        with self._lock:
            return list(self._pools.values())

    @property
    def _workers(self) -> list[threading.Thread]:
        with self._lock:
            return [worker for pool in self._pools.values() for worker in pool.workers]

    @property
    def _io_limit(self) -> int:
        return self.worker_limit

    @_io_limit.setter
    def _io_limit(self, value: int) -> None:
        limit = max(1, int(value))
        self.worker_limit = limit
        with self._lock:
            pools = list(self._pools.values())
        for pool in pools:
            pool.set_io_limit(limit)

    def shutdown(self, timeout: float = 5.0) -> None:
        timer: threading.Timer | None = None
        cancel_tokens: list[RcloneCancelToken] = []
        pools: list[BackendWorkerPool] = []
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            timer = self._deferred_flush_timer
            self._deferred_flush_timer = None
            pools = list(self._pools.values())
            for record in self._records.values():
                if record.active_job is not None:
                    cancel_tokens.append(record.active_job.cancel_token)
        for token in cancel_tokens:
            token.cancel()
        if timer is not None:
            timer.cancel()
        for pool in pools:
            pool.enqueue_shutdown(FolderShutdownJob)
        total_workers = sum(len(pool.workers) for pool in pools)
        per_thread_timeout = timeout / max(1, total_workers)
        for pool in pools:
            pool.join(per_thread_timeout)
        with self._lock:
            cleanup_threads = list(self._cleanup_threads)
        for cleanup_thread in cleanup_threads:
            cleanup_thread.join(timeout=min(1.0, per_thread_timeout))

    # ------------------------------------------------------------------
    # Collision-safe backend/key resolution
    # ------------------------------------------------------------------

    def _adapter_for_key(self, key: RecordKey) -> BaseBackendAdapter | None:
        backend_id = key[0]
        if backend_id == "_raw":
            return None
        try:
            adapter = self.backend_registry.get(backend_id)
        except Exception:
            return None
        if adapter.fingerprint != key[1]:
            return None
        return adapter

    def _has_legacy_local_diff(self, key: RecordKey) -> bool:
        if self.local_root is None:
            return False
        if key[0] == "_raw":
            return True
        return key[0] == self._legacy_remote_backend_id

    def _expected_local_root_for_key(self, key: RecordKey) -> str | None:
        return str(self.local_root) if self._has_legacy_local_diff(key) and self.local_root is not None else None

    def _key_for_backend(self, backend_id: str, rel_path: str) -> tuple[RecordKey, str, BaseBackendAdapter]:
        adapter = self.backend_registry.get(backend_id)
        norm_rel = rel_path.strip("/")
        key: RecordKey = (adapter.backend_id, adapter.fingerprint, norm_rel)
        if isinstance(adapter, RcloneBackendAdapter):
            provider_target = adapter.target(norm_rel)
        else:
            provider_target = f"{adapter.backend_id}:{norm_rel}"
        return key, provider_target, adapter

    def _resolve_legacy_remote_path(self, remote_path: str) -> tuple[RecordKey, str, BaseBackendAdapter | None]:
        # Prefer default remote adapter when remote_path matches its root.
        candidates: list[RcloneBackendAdapter] = []
        default_adapter = self.backend_registry.default_backend
        if isinstance(default_adapter, RcloneBackendAdapter):
            candidates.append(default_adapter)
        for adapter in self.backend_registry.backends:
            if isinstance(adapter, RcloneBackendAdapter) and adapter is not default_adapter:
                candidates.append(adapter)
        for adapter in candidates:
            rel_path = canonical_from_remote_path(adapter.root, remote_path)
            if rel_path is not None:
                return (adapter.backend_id, adapter.fingerprint, rel_path), remote_path, adapter
        return ("_raw", "", remote_path), remote_path, None

    def _provider_target_for_key(self, key: RecordKey, fallback_remote: str = "") -> str:
        if key[0] == "_raw":
            return key[2]
        adapter = self._adapter_for_key(key)
        if isinstance(adapter, RcloneBackendAdapter):
            return adapter.target(key[2])
        if adapter is not None:
            return f"{adapter.backend_id}:{key[2]}"
        return fallback_remote or key[2]

    # ------------------------------------------------------------------
    # Record & observability helpers
    # ------------------------------------------------------------------

    @property
    def peak_active_jobs(self) -> int:
        with self._lock:
            return self._peak_active_job_count

    def peak_active_jobs_for_backend(self, backend_id: str) -> int:
        with self._lock:
            pool = self._pools.get(backend_id)
            return pool.peak_active_job_count if pool is not None else 0

    @property
    def in_flight_io_count(self) -> int:
        with self._lock:
            pools = list(self._pools.values())
        return sum(pool.in_flight_io_count for pool in pools)

    @property
    def peak_in_flight_io_count(self) -> int:
        with self._lock:
            pools = list(self._pools.values())
        return max((pool.peak_in_flight_io_count for pool in pools), default=0)

    def peak_in_flight_io_count_for_backend(self, backend_id: str) -> int:
        with self._lock:
            pool = self._pools.get(backend_id)
        return pool.peak_in_flight_io_count if pool is not None else 0

    def _preempt_one_background_job(self, *, pool_id: str | None = None) -> bool:
        """Preempt one running background job in ``pool_id`` (tier-2 comparison first,
        then oldest tier-1 recursive) so foreground HTTP navigation never starves."""
        victim_token: RcloneCancelToken | None = None
        with self._lock:
            if pool_id is not None:
                pool = self._pools.get(pool_id)
                pools = [pool] if pool is not None else []
            else:
                pools = list(self._pools.values())
            candidates = [
                job
                for p in pools
                for job in p.running_background_jobs.values()
                if not job.preempted and not job.cancel_token.cancelled
            ]
            if not candidates:
                return False
            # Prefer preempting orphaned jobs (no remaining demand holders) first,
            # then lower-priority tiers (higher priority_tier number), then older page_epoch jobs.
            candidates.sort(
                key=lambda j: (
                    0 if not self._demand.has_holders(j.record_key) else 1,
                    -j.priority_tier,
                    j.page_epoch,
                )
            )
            victim = candidates[0]
            victim.preempted = True
            victim_token = victim.cancel_token
            self._trace_locked(
                "job_preempt_requested",
                victim.remote_path,
                backend_id=victim.record_key[0],
                priority_tier=victim.priority_tier,
            )
        victim_token.cancel()
        return True

    def _preempt_all_background_jobs(
        self,
        *,
        reason: str = "thumbnail",
        pool_ids: Iterable[str] | None = None,
    ) -> int:
        """Preempt running background jobs in the target pool(s) (or all pools when None)."""
        victim_tokens: list[RcloneCancelToken] = []
        target_set = set(pool_ids) if pool_ids is not None else None
        with self._lock:
            pools = [
                pool
                for pid, pool in self._pools.items()
                if target_set is None or pid in target_set
            ]
            for pool in pools:
                for job in list(pool.running_background_jobs.values()):
                    if not job.preempted and not job.cancel_token.cancelled:
                        job.preempted = True
                        victim_tokens.append(job.cancel_token)
                        self._trace_locked(
                            "job_preempt_requested",
                            job.remote_path,
                            backend_id=job.record_key[0],
                            priority_tier=job.priority_tier,
                            reason=reason,
                        )
        for token in victim_tokens:
            token.cancel()
        return len(victim_tokens)

    @contextmanager
    def pause_background_for_foreground_io(
        self,
        *,
        reason: str = "foreground_io",
        grace_seconds: float = 0.35,
        backend_id: str | None = None,
        backend_ids: Iterable[str] | None = None,
    ):
        """Immediately preempt running background jobs and pause new background I/O
        on the target backend pool(s) (or all pools when unspecified)."""
        pools = self._target_pools(backend_id=backend_id, backend_ids=backend_ids)
        pool_ids = [pool.pool_id for pool in pools]
        for pool in pools:
            pool.begin_foreground_pause()
        self._preempt_all_background_jobs(reason=reason, pool_ids=pool_ids)
        try:
            yield
        finally:
            for pool in pools:
                pool.end_foreground_pause(grace_seconds)

    @contextmanager
    def pause_background_for_thumbnails(
        self,
        *,
        grace_seconds: float = 0.75,
        backend_id: str | None = None,
    ):
        """Immediately preempt running background jobs and pause new background I/O while thumbnails generate."""
        with self.pause_background_for_foreground_io(
            reason="thumbnail",
            grace_seconds=grace_seconds,
            backend_id=backend_id,
        ):
            yield

    @contextmanager
    def track_io(
        self,
        *,
        priority: int = PRIORITY_TIER_ACTIVE_DIRECT,
        allow_preempt: bool = True,
        backend_id: str | None = None,
    ):
        """Acquire one per-backend priority-aware I/O slot shared by foreground and background listings."""
        pool = self._get_or_create_pool(backend_id)
        with pool.track_io(
            priority=priority,
            allow_preempt=allow_preempt,
            is_shutdown=lambda: self._shutdown,
            preempt_one=lambda: self._preempt_one_background_job(pool_id=pool.pool_id),
        ):
            yield

    @staticmethod
    def _extract_sibling_names(items: list[dict[str, Any]]) -> list[str]:
        names: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("Name") or item.get("Path") or ""
            if isinstance(name, str) and name and "/" not in name and "\\" not in name:
                names.append(name)
        return names

    def _merged_cloud_sibling_names(self, parent_rel: str) -> list[str] | None:
        """Return cached non-local sibling names for exact-first local reservation (zero network I/O)."""
        names: list[str] = []
        found_any = False
        for adapter in self.backend_registry.backends:
            if adapter.is_local or not isinstance(adapter, RcloneBackendAdapter) or not adapter.capabilities.readable:
                continue
            items = None
            if self.listing_cache is not None:
                try:
                    target = adapter.target(parent_rel)
                    items = self.listing_cache.get(target, namespace=adapter.cache_namespace)
                except Exception:
                    items = None
            if items is None:
                items = self.get_direct_listing_for_backend(adapter.backend_id, parent_rel)
            if items is not None:
                found_any = True
                names.extend(self._extract_sibling_names(items))
        return list(dict.fromkeys(names)) if found_any else None

    @staticmethod
    def _is_permanent_listing_error(message: str | None) -> bool:
        text = (message or "").casefold()
        if not text:
            return False
        return any(
            marker in text
            for marker in ("permission denied", "access denied", "forbidden", "insufficient permissions")
        )

    def _is_failure_blocked_locked(self, record: DirectoryRecord, now_mono: float) -> bool:
        if record.consecutive_failures >= self.max_listing_failures:
            return True
        return bool(record.failure_cooldown_until is not None and now_mono < record.failure_cooldown_until)

    def record_presence_for_backend(self, backend_id: str, rel_path: str) -> tuple[str, str | None, bool]:
        """Return ``(presence, last_error, in_cooldown)`` for one backend path without disk I/O."""
        key, _, _ = self._key_for_backend(backend_id, rel_path)
        now_mono = time.monotonic()
        with self._lock:
            record = self._records.get(key)
            if record is None:
                return ("unknown", None, False)
            in_cooldown = self._is_failure_blocked_locked(record, now_mono)
            return (record.presence, record.last_error, in_cooldown)

    def _set_record_state_locked(self, record: DirectoryRecord, new_state: str) -> None:
        old_in_progress = record.state in {STATE_QUEUED, STATE_RUNNING}
        new_in_progress = new_state in {STATE_QUEUED, STATE_RUNNING}
        if old_in_progress != new_in_progress:
            self._in_progress_count += 1 if new_in_progress else -1
            if self._in_progress_count < 0:
                self._in_progress_count = 0
        record.state = new_state

    def _set_active_job_locked(self, record: DirectoryRecord, active_job: ActiveFolderJob | None) -> None:
        old_job = record.active_job
        if old_job is not None:
            old_pool = self._pools.get(old_job.record_key[0])
            if old_pool is not None:
                old_pool.running_background_jobs.pop(id(old_job), None)
                old_pool.active_job_count = max(0, old_pool.active_job_count - 1)
        if active_job is not None:
            new_pool = self._pools.get(active_job.record_key[0])
            if new_pool is not None:
                new_pool.running_background_jobs[id(active_job)] = active_job
                new_pool.active_job_count += 1
                if new_pool.active_job_count > new_pool.peak_active_job_count:
                    new_pool.peak_active_job_count = new_pool.active_job_count
        had_active = old_job is not None
        has_active = active_job is not None
        if had_active != has_active:
            self._active_job_count += 1 if has_active else -1
            if self._active_job_count < 0:
                self._active_job_count = 0
            if self._active_job_count > self._peak_active_job_count:
                self._peak_active_job_count = self._active_job_count
        record.active_job = active_job

    def _alloc_generation_locked(self, min_after: int = 0) -> int:
        self._generation_seq = max(self._generation_seq, min_after) + 1
        return self._generation_seq

    def _alloc_write_epoch_locked(self, min_after: int = 0) -> int:
        self._write_epoch_seq = max(self._write_epoch_seq, min_after) + 1
        return self._write_epoch_seq

    def _bound_records_locked(self, *, protect: RecordKey | None = None) -> None:
        if len(self._records) <= _MAX_RECORDS:
            return
        for key, rec in list(self._records.items()):
            if len(self._records) <= _MAX_RECORDS:
                break
            if (
                key == protect
                or rec.active_job is not None
                or rec.state in {STATE_QUEUED, STATE_RUNNING}
                or rec.dirty_write_epoch is not None
                or key in self._dirty_paths
                or key in self._flushing_counts
                or key in self._deferred_dirty_paths
                or rec.pending_children
                or self._demand.has_holders(key)
            ):
                continue
            self._records.pop(key, None)
            self._generation_floor = self._alloc_generation_locked(rec.generation)
            if rec.invalidated_at is not None:
                self._evicted_invalidated_at = (
                    rec.invalidated_at
                    if self._evicted_invalidated_at is None
                    else max(self._evicted_invalidated_at, rec.invalidated_at)
                )

    def _get_or_create_record_locked(self, key: RecordKey | str, remote_path: str | None = None) -> DirectoryRecord:
        if isinstance(key, str):
            norm_key, resolved_remote, _ = self._resolve_legacy_remote_path(key)
            key = norm_key
            if remote_path is None:
                remote_path = resolved_remote
        record = self._records.get(key)
        if record is None:
            has_local_diff = self._has_legacy_local_diff(key)
            target = remote_path if remote_path is not None else self._provider_target_for_key(key)
            record = DirectoryRecord(
                remote_path=target,
                record_key=key,
                backend_id=key[0],
                backend_fingerprint=key[1],
                rel_path=key[2],
                generation=self._generation_floor,
                diff_status=DIFF_UNAVAILABLE if not has_local_diff else DIFF_LOADING,
                diff_complete=not has_local_diff,
            )
            self._records[key] = record
            self._bound_records_locked(protect=key)
        else:
            self._records.move_to_end(key)
        return record

    def _is_record_fresh_complete_locked(self, record: DirectoryRecord, now: float | None = None) -> bool:
        key = record.record_key
        assert key is not None
        if not record.is_complete(has_local_root=self._has_legacy_local_diff(key)):
            return False
        inv_at = self._invalidated_at_locked(key)
        if inv_at is not None and record.cached_at <= inv_at:
            return False
        current_time = time.time() if now is None else now
        if current_time - record.cached_at > self.ttl_seconds:
            return False
        return True

    def _generation_for_key(self, key: RecordKey) -> int:
        with self._lock:
            record = self._records.get(key)
            return record.generation if record is not None else self._generation_floor

    def generation_for_backend(self, backend_id: str, rel_path: str) -> int:
        key, _, _ = self._key_for_backend(backend_id, rel_path)
        return self._generation_for_key(key)

    def generation(self, remote_path: str) -> int:
        """Return the current invalidation generation for one folder path."""
        key, _, _ = self._resolve_legacy_remote_path(remote_path)
        return self._generation_for_key(key)

    def demand_holders_for_backend(self, backend_id: str, rel_path: str) -> frozenset[str]:
        key, _, _ = self._key_for_backend(backend_id, rel_path)
        with self._lock:
            return self._demand.holders(key)

    def demand_holders(self, remote_path: str) -> frozenset[str]:
        """Return the current set of consumer IDs retaining ``remote_path``."""
        key, _, _ = self._resolve_legacy_remote_path(remote_path)
        with self._lock:
            return self._demand.holders(key)

    def _record_state_for_key(self, key: RecordKey) -> str:
        with self._lock:
            record = self._records.get(key)
            return record.state if record is not None else STATE_IDLE

    def record_state_for_backend(self, backend_id: str, rel_path: str) -> str:
        key, _, _ = self._key_for_backend(backend_id, rel_path)
        return self._record_state_for_key(key)

    def record_state(self, remote_path: str) -> str:
        """Return the lifecycle state of ``remote_path`` ('idle' if unknown)."""
        key, _, _ = self._resolve_legacy_remote_path(remote_path)
        return self._record_state_for_key(key)

    def cancel_active_job(self, remote_path: str) -> bool:
        """Cancel a currently running listing for ``remote_path`` if present."""
        key, _, _ = self._resolve_legacy_remote_path(remote_path)
        with self._lock:
            record = self._records.get(key)
            if record is None or record.active_job is None:
                return False
            token = record.active_job.cancel_token
        token.cancel()
        return True

    # ------------------------------------------------------------------
    # Cache file helpers
    # ------------------------------------------------------------------

    def _cache_path_for_key(self, key: RecordKey) -> Path:
        payload = f"v{DIFF_CACHE_SCHEMA_VERSION}\x00{key[0]}\x00{key[1]}\x00{key[2]}".encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        return CACHE_DIR / f"{digest}.json"

    def _cache_path(self, remote_path: str) -> Path:
        key, _, _ = self._resolve_legacy_remote_path(remote_path)
        return self._cache_path_for_key(key)

    def _remote_rel_path(self, remote_path: str) -> str | None:
        if not self.remote:
            return None
        return canonical_from_remote_path(self.remote, remote_path)

    def _cached_sibling_names(self, parent_rel: str) -> list[str] | None:
        """Return sibling names already stored for this parent on the legacy remote."""
        if self.listing_cache is None or not self.remote:
            return None
        try:
            remote = remote_target(self.remote, parent_rel)
        except CanonicalPathError:
            return None
        items = None
        if self._legacy_remote_backend_id:
            try:
                adapter = self.backend_registry.get(self._legacy_remote_backend_id)
                items = self.listing_cache.get(remote, namespace=adapter.cache_namespace)
            except Exception:
                items = None
        if items is None:
            items = self.listing_cache.get(remote)
        if items is None:
            return None
        return self._extract_sibling_names(items)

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

    def _invalidated_at_locked(self, key: RecordKey) -> float | None:
        invalidated_at = self._evicted_invalidated_at
        record = self._records.get(key)
        if record is not None and record.invalidated_at is not None:
            invalidated_at = (
                record.invalidated_at
                if invalidated_at is None
                else max(invalidated_at, record.invalidated_at)
            )
        for root_key, cutoff in self._tree_invalidations.items():
            if _same_or_child_key(key, root_key):
                invalidated_at = cutoff if invalidated_at is None else max(invalidated_at, cutoff)
        return invalidated_at

    def _next_cached_at_locked(self, key: RecordKey) -> float:
        now = time.time()
        invalidated_at = self._invalidated_at_locked(key)
        if invalidated_at is not None and now <= invalidated_at:
            return math.nextafter(invalidated_at, math.inf)
        return now

    def _evict_disk_read_cache(self, path: Path) -> None:
        with self._disk_read_cache_lock:
            self._disk_read_cache.pop(path, None)
            self._large_disk_read_cache.pop(path, None)

    def _read_disk_record_for_key(self, key: RecordKey, remote_path: str) -> dict[str, Any] | None:
        """Read and validate one on-disk cache record against namespace, schema, TTL and invalidation fences."""
        p = self._cache_path_for_key(key)
        try:
            st = p.stat()
        except OSError:
            self._evict_disk_read_cache(p)
            return None
        mtime_ns = st.st_mtime_ns
        size_bytes = st.st_size
        is_large = size_bytes >= 262144
        data: dict[str, Any] | None = None
        with self._disk_read_cache_lock:
            target_cache = self._large_disk_read_cache if is_large else self._disk_read_cache
            cached = target_cache.get(p)
            if cached is not None and cached[0] == mtime_ns and cached[1] == size_bytes:
                target_cache.move_to_end(p)
                data = cached[2]
        if data is None:
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                self._evict_disk_read_cache(p)
                return None
            if not isinstance(loaded, dict):
                self._evict_disk_read_cache(p)
                return None
            data = loaded
            with self._disk_read_cache_lock:
                if is_large:
                    self._disk_read_cache.pop(p, None)
                    self._large_disk_read_cache[p] = (mtime_ns, size_bytes, data)
                    self._large_disk_read_cache.move_to_end(p)
                    while len(self._large_disk_read_cache) > 16:
                        self._large_disk_read_cache.popitem(last=False)
                else:
                    self._large_disk_read_cache.pop(p, None)
                    self._disk_read_cache[p] = (mtime_ns, size_bytes, data)
                    self._disk_read_cache.move_to_end(p)
                    while len(self._disk_read_cache) > 64:
                        self._disk_read_cache.popitem(last=False)
        with self._lock:
            invalidated_at = self._invalidated_at_locked(key)
        if invalidated_at is not None and data.get("cached_at", 0) <= invalidated_at:
            self._evict_disk_read_cache(p)
            self._unlink_stale_disk_file(p, expected_mtime_ns=mtime_ns, expected_size=size_bytes)
            return None
        expected_local_root = self._expected_local_root_for_key(key)
        is_legacy_disk_envelope = (
            data.get("backend_id") is None
            and key[0] in {self._legacy_remote_backend_id, "_raw"}
        )
        return validate_cache_record(
            data,
            expected_local_root=expected_local_root,
            ttl_seconds=self.ttl_seconds,
            now=time.time(),
            expected_backend_id=None if is_legacy_disk_envelope else key[0],
            expected_backend_fingerprint=None if is_legacy_disk_envelope else key[1],
            expected_rel_path=None if is_legacy_disk_envelope else key[2],
            expected_remote_path=remote_path,
        )

    def _get_for_key(self, key: RecordKey, remote_path: str) -> dict[str, Any] | None:
        started = time.perf_counter()
        result: dict[str, Any] | None = None
        expected_local_root = self._expected_local_root_for_key(key)
        has_local_diff = self._has_legacy_local_diff(key)
        try:
            mem_snap: tuple[str, dict[str, Any], bool, float, float] | None = None
            mem_expired = False
            with self._lock:
                record = self._records.get(key)
                invalidated_at = self._invalidated_at_locked(key)
                if record is not None and record.has_data:
                    cached_at = record.cached_at
                    now = time.time()
                    if (invalidated_at is None or cached_at > invalidated_at) and (now - cached_at <= self.ttl_seconds):
                        complete = record.is_complete(has_local_root=has_local_diff)
                        mem_snap = (
                            record.remote_path,
                            record.to_lightweight_snapshot(),
                            complete,
                            cached_at,
                            now,
                        )
                    else:
                        mem_expired = True
            # Construct detached response outside self._lock so readers never stall writers/pollers.
            if mem_snap is not None:
                rec_remote_path, raw_snap, complete, cached_at, now = mem_snap
                if raw_snap.get("arrays_evicted"):
                    acc = {
                        "presence": raw_snap["presence"],
                        "last_error": raw_snap["last_error"],
                        "size": raw_snap["size"],
                        "count": raw_snap["count"],
                        "mtime": raw_snap["mtime"],
                        "subtree_digest": raw_snap["subtree_digest"],
                        "has_internal_ambiguity": raw_snap["has_internal_ambiguity"],
                        "has_compat_names": raw_snap["has_compat_names"],
                        "diff_status": raw_snap["diff_status"],
                        "diff_complete": raw_snap["diff_complete"],
                        "first_diff_path": raw_snap["first_diff_path"],
                        "file_statuses": {k: dict(v) for k, v in (raw_snap["file_statuses_ref"] or {}).items()},
                        "direct_folders": [dict(item) for item in (raw_snap["direct_folders_ref"] or ())],
                    }
                    snapshot = build_lightweight_cache_record(
                        rec_remote_path,
                        acc,
                        complete=complete,
                        local_root=expected_local_root,
                        now=cached_at,
                        backend_id=key[0],
                        backend_fingerprint=key[1],
                        rel_path=key[2],
                    )
                else:
                    acc = {
                        "presence": raw_snap["presence"],
                        "last_error": raw_snap["last_error"],
                        "size": raw_snap["size"],
                        "count": raw_snap["count"],
                        "mtime": raw_snap["mtime"],
                        "subtree_digest": raw_snap["subtree_digest"],
                        "has_internal_ambiguity": raw_snap["has_internal_ambiguity"],
                        "has_compat_names": raw_snap["has_compat_names"],
                        "diff_status": raw_snap["diff_status"],
                        "diff_complete": raw_snap["diff_complete"],
                        "first_diff_path": raw_snap["first_diff_path"],
                        "file_statuses": {k: dict(v) for k, v in (raw_snap["file_statuses_ref"] or {}).items()},
                        "direct_items": [dict(item) for item in (raw_snap["direct_items_ref"] or ())],
                        "direct_files": [dict(item) for item in (raw_snap["direct_files_ref"] or ())],
                        "direct_folders": [dict(item) for item in (raw_snap["direct_folders_ref"] or ())],
                        "normalized_entries": [dict(item) for item in (raw_snap["normalized_entries_ref"] or ())],
                    }
                    snapshot = build_cache_record(
                        rec_remote_path,
                        acc,
                        complete=complete,
                        local_root=expected_local_root,
                        now=cached_at,
                        backend_id=key[0],
                        backend_fingerprint=key[1],
                        rel_path=key[2],
                    )
                validated = validate_cache_record(
                    snapshot,
                    expected_local_root=expected_local_root,
                    ttl_seconds=self.ttl_seconds,
                    now=now,
                    expected_backend_id=key[0],
                    expected_backend_fingerprint=key[1],
                    expected_rel_path=key[2],
                    expected_remote_path=rec_remote_path,
                )
                if validated is not None:
                    result = validated
                    return result
            if not mem_expired and self.index_db is not None and key[0] != "_raw":
                try:
                    db_rec = self.index_db.get_folder_aggregate(
                        key[0],
                        key[1],
                        key[2],
                        local_root=expected_local_root,
                        remote_path=remote_path,
                    )
                except Exception:
                    db_rec = None
                if db_rec is not None:
                    with self._lock:
                        inv_at = self._invalidated_at_locked(key)
                    if inv_at is None or float(db_rec.get("cached_at") or 0.0) > inv_at:
                        validated = validate_cache_record(
                            db_rec,
                            expected_local_root=expected_local_root,
                            ttl_seconds=self.ttl_seconds,
                            now=time.time(),
                            expected_backend_id=key[0],
                            expected_backend_fingerprint=key[1],
                            expected_rel_path=key[2],
                            expected_remote_path=remote_path,
                        )
                        if validated is not None:
                            result = validated
                            return result
            result = self._read_disk_record_for_key(key, remote_path)
            return result
        finally:
            elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            if elapsed_ms >= workertrace.SLOW_OPERATION_THRESHOLD_MS:
                p = self._cache_path_for_key(key)
                file_size = None
                try:
                    file_size = p.stat().st_size
                except OSError:
                    file_size = None
                workertrace.record_diagnostic(
                    "slow_folder_cache_read",
                    remote_path=remote_path,
                    backend_id=key[0],
                    rel_path=key[2],
                    cache_path=str(p),
                    elapsed_ms=elapsed_ms,
                    hit=result is not None,
                    complete=bool(result and result.get("complete")),
                    file_size=file_size,
                )

    def get_for_backend(self, backend_id: str, rel_path: str) -> dict[str, Any] | None:
        """Return cached data (partial or complete) for one backend + canonical path."""
        key, remote_path, _ = self._key_for_backend(backend_id, rel_path)
        return self._get_for_key(key, remote_path)

    def get(self, remote_path: str) -> dict | None:
        """Return cached data (partial or complete), or None if unavailable."""
        key, target, _ = self._resolve_legacy_remote_path(remote_path)
        return self._get_for_key(key, target)

    @staticmethod
    def _extract_direct_items(data: dict | None) -> list[dict] | None:
        if data is None:
            return None
        direct_items = data.get("direct_items")
        if not isinstance(direct_items, list) or not all(isinstance(item, dict) for item in direct_items):
            return None
        return [dict(item) for item in direct_items]

    def get_direct_listing_for_backend(self, backend_id: str, rel_path: str) -> list[dict] | None:
        rec = self.get_for_backend(backend_id, rel_path)
        items = self._extract_direct_items(rec)
        if items is not None:
            return items
        if rec is None:
            return None
        key, remote_path, adapter = self._key_for_backend(backend_id, rel_path)
        if self.index_db is not None and isinstance(adapter, RcloneBackendAdapter):
            case_sensitive = bool(adapter.capabilities.case_sensitive)
            _, backend_kind = adapter_changes_kind(adapter)
            indexed, scope_kind, _synced_at = self.index_db.has_indexed_scope(
                adapter.backend_id,
                adapter.fingerprint,
                key[2],
                case_sensitive=case_sensitive,
                max_lsjson_age_seconds=-1.0,
            )
            if indexed:
                dir_ok = (
                    not key[2]
                    or scope_kind != "root"
                    or self.index_db.verify_directory_exists(
                        adapter.backend_id,
                        adapter.fingerprint,
                        key[2],
                        case_sensitive=case_sensitive,
                    ) == "present"
                )
                if dir_ok:
                    return self.index_db.list_children(
                        adapter.backend_id,
                        adapter.fingerprint,
                        key[2],
                        case_sensitive=case_sensitive,
                        backend_kind=backend_kind,
                    )
        if self.listing_cache is not None and isinstance(adapter, RcloneBackendAdapter):
            cached = self.listing_cache.get(remote_path, namespace=adapter.cache_namespace)
            if cached is not None:
                return [dict(item) for item in cached]
        return None

    def get_direct_listing(self, remote_path: str) -> list[dict] | None:
        """Return cached direct lsjson items for one folder, or None on miss."""
        key, target, adapter = self._resolve_legacy_remote_path(remote_path)
        rec = self._get_for_key(key, target)
        items = self._extract_direct_items(rec)
        if items is not None:
            return items
        if rec is None:
            return None
        if self.index_db is not None and isinstance(adapter, RcloneBackendAdapter):
            case_sensitive = bool(adapter.capabilities.case_sensitive)
            _, backend_kind = adapter_changes_kind(adapter)
            indexed, scope_kind, _synced_at = self.index_db.has_indexed_scope(
                adapter.backend_id,
                adapter.fingerprint,
                key[2],
                case_sensitive=case_sensitive,
                max_lsjson_age_seconds=-1.0,
            )
            if indexed:
                dir_ok = (
                    not key[2]
                    or scope_kind != "root"
                    or self.index_db.verify_directory_exists(
                        adapter.backend_id,
                        adapter.fingerprint,
                        key[2],
                        case_sensitive=case_sensitive,
                    ) == "present"
                )
                if dir_ok:
                    return self.index_db.list_children(
                        adapter.backend_id,
                        adapter.fingerprint,
                        key[2],
                        case_sensitive=case_sensitive,
                        backend_kind=backend_kind,
                    )
        if self.listing_cache is not None:
            ns = adapter.cache_namespace if isinstance(adapter, RcloneBackendAdapter) else None
            cached = self.listing_cache.get(target, namespace=ns) if ns is not None else self.listing_cache.get(target)
            if cached is not None:
                return [dict(item) for item in cached]
        return None

    @property
    def revision(self) -> int:
        """Return the current in-process cache revision."""
        with self._lock:
            return self._revision

    def children_revision(self, rel_path: str) -> int:
        """Return a per-parent revision bumped only when direct child folder records change."""
        norm = clean_rel_path(rel_path) if rel_path else ""
        with self._lock:
            return self._children_revisions.get(norm, 0)

    def record_signature_for_backend(self, backend_id: str, rel_path: str) -> tuple[object, ...]:
        """Fast O(1) per-directory signature using in-memory state when loaded, else disk stat."""
        key, _target, _adapter = self._key_for_backend(backend_id, rel_path)
        has_local_diff = self._has_legacy_local_diff(key)
        with self._lock:
            record = self._records.get(key)
            if record is not None and record.has_data:
                return (
                    "mem",
                    record.generation,
                    record.write_epoch,
                    record.cached_at,
                    record.size,
                    record.count,
                    record.is_complete(has_local_root=has_local_diff),
                )
        try:
            st = self._cache_path_for_key(key).stat()
            return ("disk", st.st_mtime_ns, st.st_size)
        except OSError:
            return ("none",)

    def _advance_revision_locked(self, key: RecordKey | None = None) -> None:
        self._revision += 1
        if key is not None:
            child_rel = key[2]
            if child_rel:
                parent_rel = parent_canonical_path(child_rel)
                self._children_revisions[parent_rel] = self._children_revisions.get(parent_rel, 0) + 1

    def _invalidate_key(self, key: RecordKey, remote_path: str) -> None:
        invalidated_at = time.time()
        cancel_token: RcloneCancelToken | None = None
        with self._lock:
            self._advance_revision_locked(key)
            record = self._get_or_create_record_locked(key, remote_path)
            if record.active_job is not None and not record.active_job.cancel_token.cancelled:
                cancel_token = record.active_job.cancel_token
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
            self._dirty_paths.discard(key)
            self._deferred_dirty_paths.discard(key)
            self._demand.clear_path(key)
            for other in self._records.values():
                if other.parent == key:
                    other.parent = None
                    other.parent_generation = None
            if old_parent is not None:
                parent_rec = self._records.get(old_parent)
                if (
                    parent_rec is not None
                    and parent_rec.generation == old_parent_gen
                    and key in parent_rec.pending_children
                ):
                    parent_rec.abandoned = True
                    if parent_rec.has_data:
                        self._mark_cache_dirty_locked(old_parent, complete=False)
        if cancel_token is not None:
            cancel_token.cancel()
        if self.index_db is not None and key[0] != "_raw":
            try:
                self.index_db.invalidate_folder_aggregate(key[0], key[1], key[2])
            except Exception:
                pass
        cache_file = self._cache_path_for_key(key)
        self._evict_disk_read_cache(cache_file)
        try:
            cache_file.unlink(missing_ok=True)
        except Exception:
            pass

    def invalidate_for_backend(self, backend_id: str, rel_path: str) -> None:
        key, target, _ = self._key_for_backend(backend_id, rel_path)
        self._invalidate_key(key, target)

    def invalidate(self, remote_path: str) -> None:
        """Forget cached and in-memory metadata for one remote folder."""
        key, target, _ = self._resolve_legacy_remote_path(remote_path)
        self._invalidate_key(key, target)

    def _invalidate_tree_key(self, root_key: RecordKey, root_remote_path: str) -> list[str]:
        invalidated_at = time.time()
        keys: dict[RecordKey, str] = {root_key: root_remote_path}
        with self._lock:
            self._tree_invalidations[root_key] = invalidated_at
            self._tree_invalidations.move_to_end(root_key)
            while len(self._tree_invalidations) > _MAX_TREE_INVALIDATIONS:
                _old_root, old_cutoff = self._tree_invalidations.popitem(last=False)
                self._evicted_invalidated_at = (
                    old_cutoff
                    if self._evicted_invalidated_at is None
                    else max(self._evicted_invalidated_at, old_cutoff)
                )
            for key, record in list(self._records.items()):
                if _same_or_child_key(key, root_key):
                    keys[key] = record.remote_path
                for child_key in record.pending_children:
                    if isinstance(child_key, tuple) and _same_or_child_key(child_key, root_key):
                        keys[child_key] = self._provider_target_for_key(child_key)
        for key, target in sorted(keys.items(), key=lambda kv: kv[0][2].count("/"), reverse=True):
            self._invalidate_key(key, target)
        if self.index_db is not None and root_key[0] != "_raw":
            try:
                self.index_db.invalidate_folder_aggregates_tree(root_key[0], root_key[1], root_key[2])
            except Exception:
                pass
        # Persist the bounded tree-invalidation cutoffs so stale descendant files on disk
        # are rejected across restarts and lazily unlinked on read — without spawning
        # multi-threaded full-directory *.json scans that thrash the GIL on large caches.
        self._persist_tree_invalidations()
        return sorted(keys.values(), key=str.casefold)

    def _tree_invalidations_state_path(self) -> Path:
        return CACHE_DIR / "_tree_invalidations.state"

    def _load_tree_invalidations(self) -> None:
        state_path = self._tree_invalidations_state_path()
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        evicted = raw.get("evicted")
        entries = raw.get("entries")
        with self._lock:
            if isinstance(evicted, (int, float)):
                self._evicted_invalidated_at = (
                    float(evicted)
                    if self._evicted_invalidated_at is None
                    else max(self._evicted_invalidated_at, float(evicted))
                )
            if isinstance(entries, list):
                for item in entries:
                    if not isinstance(item, list) or len(item) != 4:
                        continue
                    bid, fp, rel, cutoff = item
                    if not isinstance(cutoff, (int, float)):
                        continue
                    key: RecordKey = (str(bid), str(fp), str(rel))
                    prev = self._tree_invalidations.get(key)
                    self._tree_invalidations[key] = float(cutoff) if prev is None else max(prev, float(cutoff))
                    self._tree_invalidations.move_to_end(key)
                while len(self._tree_invalidations) > _MAX_TREE_INVALIDATIONS:
                    _old_root, old_cutoff = self._tree_invalidations.popitem(last=False)
                    self._evicted_invalidated_at = (
                        old_cutoff
                        if self._evicted_invalidated_at is None
                        else max(self._evicted_invalidated_at, old_cutoff)
                    )

    def _persist_tree_invalidations(self) -> None:
        with self._lock:
            payload = {
                "schema_version": 1,
                "evicted": self._evicted_invalidated_at,
                "entries": [
                    [k[0], k[1], k[2], float(cutoff)]
                    for k, cutoff in self._tree_invalidations.items()
                ],
            }
        try:
            write_json_atomic(self._tree_invalidations_state_path(), payload)
        except Exception:
            pass

    def _unlink_stale_disk_file(self, path: Path, *, expected_mtime_ns: int, expected_size: int) -> None:
        with self._lock:
            try:
                st = path.stat()
            except OSError:
                return
            if st.st_mtime_ns == expected_mtime_ns and st.st_size == expected_size:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def invalidate_tree_for_backend(self, backend_id: str, rel_path: str) -> list[str]:
        root_key, target, _ = self._key_for_backend(backend_id, rel_path)
        return self._invalidate_tree_key(root_key, target)

    def invalidate_tree(self, remote_path: str) -> list[str]:
        """Forget cached and in-memory metadata for a folder and known descendants."""
        root_key, target, _ = self._resolve_legacy_remote_path(remote_path)
        return self._invalidate_tree_key(root_key, target)

    def _cache_record_data_locked(self, key: RecordKey, complete: bool) -> dict[str, Any]:
        """Build a lightweight aggregate-only cache snapshot under lock (zero 3x file-array copies)."""
        record = self._records.get(key)
        acc = record.to_disk_acc_dict() if record is not None else {}
        cached_at = self._next_cached_at_locked(key)
        remote_path = record.remote_path if record is not None else self._provider_target_for_key(key)
        if record is not None:
            record.cached_at = cached_at
        return build_lightweight_cache_record(
            remote_path,
            acc,
            complete=complete,
            local_root=self._expected_local_root_for_key(key),
            now=cached_at,
            backend_id=key[0],
            backend_fingerprint=key[1],
            rel_path=key[2],
        )

    def _write_cache_record(self, remote_path: str | RecordKey, data: dict[str, Any], target_path: Path | None = None) -> None:
        if target_path is not None:
            write_json_atomic(target_path, data)
            if not target_path.name.endswith(".tmp"):
                self._evict_disk_read_cache(target_path)
            return
        if isinstance(remote_path, tuple):
            path = self._cache_path_for_key(remote_path)
        else:
            path = self._cache_path(remote_path)
        write_json_atomic(path, data)
        self._evict_disk_read_cache(path)

    def _write_cache(self, remote_path: str, complete: bool) -> None:
        """Flush one cache record to disk immediately under lock (synchronous test/compat seam)."""
        key, target, _ = self._resolve_legacy_remote_path(remote_path)
        with self._lock:
            self._advance_revision_locked(key)
            record = self._get_or_create_record_locked(key, target)
            record.write_epoch = self._alloc_write_epoch_locked(record.write_epoch)
            record.dirty_write_epoch = None
            self._dirty_paths.discard(key)
            self._deferred_dirty_paths.discard(key)
            data = self._cache_record_data_locked(key, complete)
            self._write_cache_record(target, data, self._cache_path_for_key(key))

    def _mark_cache_dirty_locked(self, key: RecordKey | str, complete: bool) -> None:
        """Mark one cache record for disk flush after the lock is released."""
        if isinstance(key, str):
            key, _, _ = self._resolve_legacy_remote_path(key)
        self._advance_revision_locked(key)
        record = self._get_or_create_record_locked(key)
        record.write_epoch = self._alloc_write_epoch_locked(record.write_epoch)
        record.dirty_write_epoch = record.write_epoch
        record.dirty_complete = bool(complete or (record.dirty_complete and key in self._dirty_paths))
        record.last_disk_mark_mono = time.monotonic()
        record.cached_at = self._next_cached_at_locked(key)
        self._dirty_paths.add(key)
        self._deferred_dirty_paths.discard(key)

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
        """Write pending cache snapshots outside the manager lock using atomic rename only."""
        with self._lock:
            if not self._dirty_paths:
                return
            pending_keys = list(self._dirty_paths)
            self._dirty_paths.clear()
            snapshots: list[tuple[RecordKey, str, dict[str, Any], int, int, bool]] = []
            for key in pending_keys:
                record = self._records.get(key)
                if record is None or record.dirty_write_epoch is None or not record.has_data:
                    continue
                epoch = record.dirty_write_epoch
                snap_gen = record.generation
                complete = record.is_complete(has_local_root=self._has_legacy_local_diff(key)) or record.dirty_complete
                record.dirty_write_epoch = None
                record.dirty_complete = False
                self._flushing_counts[key] = self._flushing_counts.get(key, 0) + 1
                data = self._cache_record_data_locked(key, complete)
                snapshots.append((key, record.remote_path, data, snap_gen, epoch, complete))

        any_succeeded = False
        for key, remote_path, data, snap_gen, epoch, complete in snapshots:
            target_path = self._cache_path_for_key(key)
            temporary_path = target_path.with_name(
                f".{target_path.name}.{epoch}.{uuid.uuid4().hex}.tmp"
            )
            try:
                with self._lock:
                    record = self._records.get(key)
                    current_epoch = record.write_epoch if record is not None else -1
                    current_gen = record.generation if record is not None else -1
                    if current_epoch != epoch or current_gen != snap_gen:
                        self._trace_locked(
                            "cache_write_skipped_stale",
                            remote_path,
                            backend_id=key[0],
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
                        record = self._records.get(key)
                        current_epoch = record.write_epoch if record is not None else -1
                        current_gen = record.generation if record is not None else -1
                        cached_at_changed = (
                            record is not None
                            and data.get("cached_at") is not None
                            and record.cached_at != data.get("cached_at")
                        )
                        if current_epoch != epoch or current_gen != snap_gen or cached_at_changed:
                            self._trace_locked(
                                "cache_write_skipped_stale",
                                remote_path,
                                backend_id=key[0],
                                write_epoch=epoch,
                                current_epoch=current_epoch,
                            )
                            replaced = True
                            break
                        try:
                            temporary_path.replace(target_path)
                            self._evict_disk_read_cache(target_path)
                            replaced = True
                            any_succeeded = True
                            break
                        except FileNotFoundError:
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

                if replaced and self.index_db is not None and key[0] != "_raw":
                    try:
                        self.index_db.save_folder_aggregate(key[0], key[1], key[2], data)
                    except Exception:
                        pass
                if deferred and not replaced:
                    with self._lock:
                        record = self._records.get(key)
                        if record is not None and record.generation == snap_gen and record.write_epoch == epoch and record.has_data:
                            record.dirty_write_epoch = epoch
                            record.dirty_complete = complete
                            self._deferred_dirty_paths.add(key)
                            self._schedule_deferred_flush_locked()
                        self._trace_locked(
                            "cache_write_replace_deferred",
                            remote_path,
                            backend_id=key[0],
                            error=last_error,
                            winerror=last_winerror,
                        )
            finally:
                with self._lock:
                    remaining = self._flushing_counts.get(key, 0) - 1
                    if remaining <= 0:
                        self._flushing_counts.pop(key, None)
                    else:
                        self._flushing_counts[key] = remaining
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

        if any_succeeded:
            with self._lock:
                self._deferred_flush_retries = 0

    def prime_direct_listing_for_backend(
        self,
        backend_id: str,
        rel_path: str,
        items: list[dict],
        page_time: float | None = None,
        *,
        expected_generation: int | None = None,
    ) -> None:
        key, target, _ = self._key_for_backend(backend_id, rel_path)
        self._prime_direct_listing_key(key, target, items, page_time, expected_generation=expected_generation)

    def prime_direct_listing(
        self,
        remote_path: str,
        items: list[dict],
        page_time: float | None = None,
        *,
        expected_generation: int | None = None,
    ) -> None:
        """Seed direct child metadata from a foreground listing."""
        key, target, _ = self._resolve_legacy_remote_path(remote_path)
        self._prime_direct_listing_key(key, target, items, page_time, expected_generation=expected_generation)

    def _prime_direct_listing_key(
        self,
        key: RecordKey,
        remote_path: str,
        items: list[dict],
        page_time: float | None = None,
        *,
        expected_generation: int | None = None,
    ) -> None:
        if page_time is None:
            page_time = time.time()
        # Fast pre-check before allocating and parsing direct_listing.
        with self._lock:
            if self._shutdown:
                return
            existing = self._records.get(key)
            if existing is not None:
                if expected_generation is not None and existing.generation != expected_generation:
                    return
                if existing.direct_done or existing.state == STATE_RUNNING:
                    return
        current = self._get_for_key(key, remote_path)
        if current is not None and current.get("complete"):
            return
        adapter = self._adapter_for_key(key)
        if self.index_db is not None and isinstance(adapter, RcloneBackendAdapter):
            _, backend_kind = adapter_changes_kind(adapter)
            try:
                self.index_db.replace_directory_entries(
                    adapter.backend_id,
                    adapter.fingerprint,
                    key[2],
                    items,
                    case_sensitive=bool(adapter.capabilities.case_sensitive),
                    backend_kind=backend_kind,
                )
            except Exception:
                pass
        direct_listing = parse_direct_listing(items, remote_path, rel_path=key[2])
        evict_arrays = (
            self.index_db is not None
            and isinstance(adapter, RcloneBackendAdapter)
            and len(direct_listing.direct_items) > self.LARGE_FOLDER_ARRAY_EVICT_THRESHOLD
        )
        has_local_diff = self._has_legacy_local_diff(key)
        with self._lock:
            if self._shutdown:
                return
            record = self._get_or_create_record_locked(key, remote_path)
            if expected_generation is not None and record.generation != expected_generation:
                return
            if record.direct_done or record.state == STATE_RUNNING:
                return
            record.has_data = True
            record.presence = PRESENCE_PRESENT
            record.last_error = None
            record.size = direct_listing.direct_size
            record.count = direct_listing.direct_count
            record.mtime = direct_listing.direct_mtime
            record.diff_status = DIFF_UNAVAILABLE if not has_local_diff else DIFF_LOADING
            record.diff_complete = not has_local_diff
            record.first_diff_path = None
            record.file_statuses = {}
            record.arrays_evicted = evict_arrays
            record.precomputed_subtree_digest = None
            record.direct_items = [] if evict_arrays else direct_listing.direct_items
            record.direct_files = [] if evict_arrays else direct_listing.direct_files
            record.direct_folders = direct_listing.direct_folders
            record.normalized_entries = [] if (evict_arrays and not direct_listing.subfolders) else direct_listing.normalized_entries
            record.direct_has_internal_ambiguity = direct_listing.has_internal_ambiguity
            record.direct_has_compat_names = direct_listing.has_compat_names
            record.child_paths = tuple(
                (key[0], key[1], child_rel) for child_rel in direct_listing.child_rel_paths
            )
            self._mark_cache_dirty_locked(key, complete=False)
            self._trace_locked(
                "direct_listing_primed",
                remote_path,
                backend_id=key[0],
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
            "queue_size": sum(pool.qsize() for pool in self._pools.values()),
            "active_jobs": self._active_job_count,
            "in_progress": self._in_progress_count,
            "page_completed": self._page_completed,
            "page_dispatched": self._page_dispatched,
        }
        if remote_path is not None:
            payload["remote_path"] = remote_path
        payload.update(details)
        workertrace.append(event, **payload)

    def _queue_job(self, job: FolderJob, reason: str) -> None:
        pool = self._get_or_create_pool(job.record_key[0])
        pool.put(job)
        self._trace(
            "job_queued",
            job.remote_path,
            backend_id=job.record_key[0],
            priority_tier=job.priority_tier,
            reason=reason,
            job_type=job.job_type,
            page_epoch=job.page_epoch,
            breadth_depth=job.breadth_depth,
        )

    # ------------------------------------------------------------------
    # Public API & client demand ownership
    # ------------------------------------------------------------------

    @staticmethod
    def browse_consumer(
        page_key: str,
        client_id: str | None = None,
        *,
        backend_id: str | None = None,
    ) -> str:
        sanitized = sanitize_client_id(client_id)
        if backend_id:
            if sanitized:
                return f"browse:{sanitized}:{backend_id}:{page_key}"
            return f"browse:{backend_id}:{page_key}"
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
                self._release_consumer_locked(
                    self.browse_consumer(prev_page, client_id),
                    cancel_queued=True,
                    cancel_running=True,
                )
        while len(self._client_pages) > _MAX_BROWSE_CLIENTS:
            key, (prev_page, _seq, _epoch, _last_seen) = self._client_pages.popitem(last=False)
            if prev_page is not None:
                client_id = None if key == "_default" else key
                self._release_consumer_locked(
                    self.browse_consumer(prev_page, client_id),
                    cancel_queued=True,
                    cancel_running=True,
                )
        for consumer, orphaned in self._demand.prune_idle(now):
            self._handle_orphaned_paths_locked(
                orphaned,
                consumer=consumer,
                cancel_queued=True,
                cancel_running=True,
            )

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

    def touch_browse_client(
        self,
        client_id: str | None,
        page_key: str | None = None,
        *,
        backend_id: str | None = None,
    ) -> None:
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
                self._demand.touch(self.browse_consumer(page_key, sanitized, backend_id=backend_id), now)

    def _status_for_key(self, key: RecordKey, remote_path: str) -> str:
        has_local_diff = self._has_legacy_local_diff(key)
        with self._lock:
            record = self._records.get(key)
            if record is not None and record.has_data:
                inv_at = self._invalidated_at_locked(key)
                if (inv_at is None or record.cached_at > inv_at) and (time.time() - record.cached_at <= self.ttl_seconds):
                    is_complete = record.is_complete(has_local_root=has_local_diff)
                    if not (record.abandoned and not is_complete):
                        return "complete" if is_complete else "partial"
                    if record.state in {STATE_QUEUED, STATE_RUNNING}:
                        return "calculating"
                    return "pending"
        return self._status_and_record_for_key(key, remote_path)[0]

    def status_for_backend(self, backend_id: str, rel_path: str) -> str:
        key, target, _ = self._key_for_backend(backend_id, rel_path)
        return self._status_for_key(key, target)

    def get_status_and_record_for_backend(self, backend_id: str, rel_path: str) -> tuple[str, dict[str, Any] | None]:
        """Return ``(status, record_snapshot)`` in a single cache lookup."""
        key, target, _ = self._key_for_backend(backend_id, rel_path)
        return self._status_and_record_for_key(key, target)

    def status(self, remote_path: str) -> str:
        """Return 'complete', 'partial', 'calculating', or 'pending'."""
        key, target, _ = self._resolve_legacy_remote_path(remote_path)
        return self._status_for_key(key, target)

    def _status_and_record_for_key(self, key: RecordKey, remote_path: str) -> tuple[str, dict[str, Any] | None]:
        data = self._get_for_key(key, remote_path)
        with self._lock:
            record = self._records.get(key)
            if data is not None and not (record is not None and record.abandoned and not data.get("complete")):
                return ("complete" if data.get("complete") else "partial"), data
            if record is not None and record.state in {STATE_QUEUED, STATE_RUNNING}:
                return "calculating", data
        return "pending", data

    def notify_page_load(
        self,
        page_time: float,
        *,
        page_key: str | None = None,
        force: bool = False,
        client_id: str | None = None,
        nav_seq: int | None = None,
        backend_id: str | None = None,
        cancel_running: bool = False,
    ) -> None:
        """Register one client's active page and release only that client's previous page demand."""
        started = time.perf_counter()
        lock_wait_started = time.perf_counter()
        sanitized = sanitize_client_id(client_id)
        client_key = sanitized or "_default"
        scoped_page_key = f"{backend_id}:{page_key}" if (backend_id and page_key is not None) else page_key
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
                    page_key=scoped_page_key,
                    client_id=sanitized,
                    nav_seq=nav_seq,
                    current_nav_seq=previous_nav_seq,
                )
                return

            if (
                not force
                and scoped_page_key is not None
                and scoped_page_key == previous_page_key
                and (nav_seq is None or nav_seq == previous_nav_seq)
            ):
                self._client_pages[client_key] = (previous_page_key, previous_nav_seq, previous[2], now)
                self._client_pages.move_to_end(client_key)
                self._demand.touch(self.browse_consumer(scoped_page_key, sanitized), now)
                self._trace_locked(
                    "page_load_reused",
                    page_epoch=page_time,
                    page_key=scoped_page_key,
                    client_id=sanitized,
                    lock_wait_ms=lock_wait_ms,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
                )
                return

            effective_seq = nav_seq if nav_seq is not None else (previous_nav_seq + 1)
            self._advance_page_time(page_time)
            self._client_pages[client_key] = (scoped_page_key, effective_seq, page_time, now)
            self._client_pages.move_to_end(client_key)
            if previous_page_key is not None and previous_page_key != scoped_page_key:
                self._release_consumer_locked(
                    self.browse_consumer(previous_page_key, sanitized),
                    cancel_queued=True,
                    cancel_running=cancel_running,
                )
            self._trace_locked(
                "page_load",
                page_epoch=page_time,
                removed_jobs=0,
                page_key=scoped_page_key,
                client_id=sanitized,
                nav_seq=effective_seq,
                force=force,
                lock_wait_ms=lock_wait_ms,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
            )

    def page_epoch_for(
        self,
        page_key: str,
        *,
        client_id: str | None = None,
        backend_id: str | None = None,
    ) -> float:
        """Return the active page epoch for ``page_key`` (scoped to ``client_id`` when given)."""
        sanitized = sanitize_client_id(client_id)
        scoped_page_key = f"{backend_id}:{page_key}" if backend_id else page_key
        with self._lock:
            if sanitized is not None:
                entry = self._client_pages.get(sanitized)
                if entry is not None and entry[0] in {scoped_page_key, page_key} and entry[2]:
                    return entry[2]
            else:
                entry = self._client_pages.get("_default")
                if entry is not None and entry[0] in {scoped_page_key, page_key} and entry[2]:
                    return entry[2]
                for entry_page, _seq, entry_epoch, _seen in reversed(self._client_pages.values()):
                    if entry_page in {scoped_page_key, page_key} and entry_epoch:
                        return entry_epoch
        return time.time()

    def _advance_page_time(self, page_time: float) -> None:
        if page_time > self._latest_page_time:
            self._latest_page_time = page_time
            self._page_dispatched = 0
            self._page_completed = 0
        self._progress_by_epoch.setdefault(page_time, {"completed": 0, "dispatched": 0})
        self._progress_by_epoch.move_to_end(page_time)
        while len(self._progress_by_epoch) > _MAX_PROGRESS_EPOCHS:
            self._progress_by_epoch.popitem(last=False)

    def _retain_locked(self, key: RecordKey, consumer: str) -> None:
        if not consumer:
            return
        self._demand.retain(key, consumer, time.monotonic())

    def release_consumer(
        self,
        consumer: str,
        *,
        cancel_queued: bool = True,
        cancel_running: bool = False,
    ) -> None:
        """Drop one consumer and abandon queued (and optionally running) paths whose last consumer left."""
        with self._lock:
            self._release_consumer_locked(
                consumer,
                cancel_queued=cancel_queued,
                cancel_running=cancel_running,
            )

    def _release_consumer_locked(
        self,
        consumer: str,
        *,
        cancel_queued: bool,
        cancel_running: bool = False,
    ) -> None:
        orphaned = self._demand.release_consumer(consumer)
        self._handle_orphaned_paths_locked(
            orphaned,
            consumer=consumer,
            cancel_queued=cancel_queued,
            cancel_running=cancel_running,
        )

    def _handle_orphaned_paths_locked(
        self,
        orphaned: list[RecordKey],
        *,
        consumer: str,
        cancel_queued: bool,
        cancel_running: bool = False,
    ) -> None:
        for key in orphaned:
            record = self._records.get(key)
            if record is None:
                continue
            has_local_diff = self._has_legacy_local_diff(key)
            if record.is_complete(has_local_root=has_local_diff):
                # Never discard valid completed records.
                continue
            if record.active_job is not None:
                if cancel_running:
                    # Atomic ownership transition: advance generation BEFORE cancelling
                    # so the exiting worker cannot publish partial/stale state as complete,
                    # and any concurrent new request cleanly schedules a fresh generation.
                    record.generation = self._alloc_generation_locked(record.generation)
                    record.abandoned = True
                    record.active_job.cancel_token.cancel()
                    self._mark_abandoned_locked(key)
                    self._trace_locked(
                        "job_canceled",
                        record.remote_path,
                        backend_id=key[0],
                        consumer=consumer,
                        reason="last_consumer_running",
                    )
                continue
            if cancel_queued and record.state == STATE_QUEUED:
                self._set_record_state_locked(record, STATE_CANCELLED)
                self._mark_abandoned_locked(key)
                self._trace_locked(
                    "job_canceled",
                    record.remote_path,
                    backend_id=key[0],
                    consumer=consumer,
                    reason="last_consumer",
                )

    def _mark_abandoned_locked(self, key: RecordKey) -> None:
        """Mark incomplete ancestors as partial/abandoned when a child is abandoned."""
        record = self._records.get(key)
        if record is None:
            return
        parent_key = record.parent
        parent_gen = record.parent_generation
        if parent_key is None:
            return
        parent_rec = self._records.get(parent_key)
        if parent_rec is None or parent_rec.generation != parent_gen:
            return
        parent_rec.abandoned = True
        parent_rec.subtree_digest = None
        if parent_rec.has_data:
            self._mark_cache_dirty_locked(parent_key, complete=False)
        self._mark_abandoned_locked(parent_key)

    def current_progress(self) -> tuple[int, int]:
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
        root_key: RecordKey,
        page_time: float,
        base_depth: int,
        consumer: str,
        *,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
    ) -> list[tuple[RecordKey, str, float, int, int]]:
        """Retain ``consumer`` on unfinished descendants and enqueue idle/failed ones."""
        now_mono = time.monotonic()
        to_enqueue: list[tuple[RecordKey, str, float, int, int]] = []
        queue: list[tuple[RecordKey, int]] = [(root_key, base_depth)]
        seen: set[RecordKey] = set()
        idx = 0
        while idx < len(queue):
            current_key, depth = queue[idx]
            idx += 1
            if current_key in seen:
                continue
            seen.add(current_key)
            rec = self._records.get(current_key)
            if rec is None:
                continue
            rec.abandoned = False
            child_depth = min(depth + 1, BREADTH_FIRST_DEPTH_CAP)
            for child_key in list(rec.pending_children):
                child = self._get_or_create_record_locked(child_key)
                child.parent = current_key
                child.parent_generation = rec.generation
                self._retain_locked(child_key, consumer)
                if self._is_record_fresh_complete_locked(child):
                    self._fold_child_into_parent_locked(child_key, current_key)
                    rec.pending_children.discard(child_key)
                    continue
                if child.is_complete(has_local_root=self._has_legacy_local_diff(child_key)):
                    child.reset_subtree_progress()
                    self._set_record_state_locked(child, STATE_IDLE)
                if child.direct_done:
                    child.abandoned = False
                    queue.append((child_key, child_depth))
                    continue
                if self._is_failure_blocked_locked(child, now_mono):
                    continue
                if child.failure_cooldown_until is not None:
                    child.failure_cooldown_until = None
                if child.state == STATE_RUNNING and child.active_job is not None:
                    if child.active_job.cancel_token.cancelled or child.active_job.generation != child.generation:
                        prev = child.reschedule_priority or 0.0
                        child.reschedule_priority = max(prev, page_time)
                        child.reschedule_tier = min(
                            priority_tier,
                            child.reschedule_tier if child.reschedule_tier is not None else priority_tier,
                        )
                        self._trace_locked("request_rescheduled", child.remote_path, backend_id=child_key[0], page_epoch=page_time)
                elif child.state in {STATE_IDLE, STATE_FAILED, STATE_CANCELLED}:
                    self._set_record_state_locked(child, STATE_QUEUED)
                    child.priority_epoch = max(child.priority_epoch, page_time)
                    child.priority_tier = min(child.priority_tier, priority_tier)
                    child.abandoned = False
                    self._record_dispatched(page_time)
                    self._trace_locked(
                        "child_enqueued",
                        child.remote_path,
                        backend_id=child_key[0],
                        parent=rec.remote_path,
                        page_epoch=page_time,
                        breadth_depth=child_depth,
                        reason="resume",
                    )
                    to_enqueue.append((child_key, child.remote_path, page_time, child_depth, priority_tier))
        return to_enqueue

    def _request_key_with_depth(
        self,
        key: RecordKey,
        remote_path: str,
        page_time: float,
        breadth_depth: int,
        *,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
        cached_data: dict | None = None,
        cached_data_provided: bool = False,
        trace_dedup: bool = True,
        consumer: str | None = None,
        client_id: str | None = None,
        nav_seq: int | None = None,
    ) -> bool:
        """Ensure one folder (and any unfinished descendants) is queued."""
        data = cached_data if cached_data_provided else self._get_for_key(key, remote_path)
        if data is not None and data.get("complete"):
            self._trace("request_skipped_cached", remote_path, backend_id=key[0], page_epoch=page_time)
            return False

        consumer_id = consumer or "scheduler"
        jobs_to_enqueue: list[tuple[FolderJob, str]] = []
        should_flush = False
        has_local_diff = self._has_legacy_local_diff(key)

        with self._lock:
            if self._shutdown:
                return False
            if self._is_stale_client_nav_locked(client_id, nav_seq):
                return False
            self._prune_idle_clients_locked(time.monotonic())
            record = self._get_or_create_record_locked(key, remote_path)
            if self._is_record_fresh_complete_locked(record):
                self._trace_locked("request_skipped_cached", remote_path, backend_id=key[0], page_epoch=page_time)
                return False
            if record.is_complete(has_local_root=has_local_diff):
                record.reset_subtree_progress()
                self._set_record_state_locked(record, STATE_IDLE)

            self._retain_locked(key, consumer_id)

            now_mono_req = time.monotonic()
            if self._is_failure_blocked_locked(record, now_mono_req):
                if trace_dedup:
                    self._trace_locked("request_deferred_listing_failure", remote_path, backend_id=key[0], page_epoch=page_time)
                return False
            if record.failure_cooldown_until is not None:
                record.failure_cooldown_until = None

            if record.direct_done:
                resumed = self._resume_unfinished_descendants_locked(
                    key,
                    page_time,
                    breadth_depth,
                    consumer_id,
                    priority_tier=priority_tier,
                )
                for child_key, child_remote, child_epoch, child_depth, child_tier in resumed:
                    jobs_to_enqueue.append(
                        (
                            FolderJob.create(
                                child_remote,
                                child_epoch,
                                child_depth,
                                record_key=child_key,
                                priority_tier=child_tier,
                            ),
                            "resume_child",
                        )
                    )
                if not record.pending_children and not record.abandoned:
                    self._maybe_complete_locked(key)
                    should_flush = True
                elif not jobs_to_enqueue:
                    if trace_dedup:
                        self._trace_locked("request_deduplicated", remote_path, backend_id=key[0], page_epoch=page_time)
            elif record.state == STATE_RUNNING and record.active_job is not None:
                if record.active_job.cancel_token.cancelled or record.active_job.generation != record.generation:
                    prev = record.reschedule_priority or 0.0
                    record.reschedule_priority = max(prev, page_time)
                    record.reschedule_tier = min(
                        priority_tier,
                        record.reschedule_tier if record.reschedule_tier is not None else priority_tier,
                    )
                    self._trace_locked("request_rescheduled", remote_path, backend_id=key[0], page_epoch=page_time)
                elif page_time > record.priority_epoch or priority_tier < record.priority_tier:
                    record.priority_epoch = max(record.priority_epoch, page_time)
                    record.priority_tier = min(record.priority_tier, priority_tier)
                    self._trace_locked("request_refreshed", remote_path, backend_id=key[0], page_epoch=page_time)
                elif trace_dedup:
                    self._trace_locked(
                        "request_deduplicated",
                        remote_path,
                        backend_id=key[0],
                        page_epoch=page_time,
                        owner_page_epoch=record.priority_epoch,
                        active=True,
                    )
            elif record.state == STATE_QUEUED:
                if page_time > record.priority_epoch or priority_tier < record.priority_tier:
                    record.priority_epoch = max(record.priority_epoch, page_time)
                    record.priority_tier = min(record.priority_tier, priority_tier)
                    pool = self._pools.get(key[0])
                    removed = (
                        pool.remove_matching(
                            lambda item: isinstance(item, FolderJob) and item.record_key == key
                        )
                        if pool is not None
                        else []
                    )
                    self._advance_page_time(page_time)
                    self._record_dispatched(page_time)
                    self._trace_locked(
                        "request_reenqueued",
                        remote_path,
                        backend_id=key[0],
                        page_epoch=page_time,
                        removed_jobs=len(removed),
                    )
                    jobs_to_enqueue.append(
                        (
                            FolderJob.create(
                                remote_path,
                                record.priority_epoch,
                                breadth_depth,
                                record_key=key,
                                priority_tier=record.priority_tier,
                            ),
                            "request_reenqueue",
                        )
                    )
                elif trace_dedup:
                    self._trace_locked(
                        "request_deduplicated",
                        remote_path,
                        backend_id=key[0],
                        page_epoch=page_time,
                        owner_page_epoch=record.priority_epoch,
                        active=False,
                    )
            else:
                self._set_record_state_locked(record, STATE_QUEUED)
                record.priority_epoch = page_time
                record.priority_tier = priority_tier
                record.abandoned = False
                self._advance_page_time(page_time)
                self._record_dispatched(page_time)
                self._trace_locked("request_enqueued", remote_path, backend_id=key[0], page_epoch=page_time)
                jobs_to_enqueue.append(
                    (
                        FolderJob.create(
                            remote_path,
                            page_time,
                            breadth_depth,
                            record_key=key,
                            priority_tier=priority_tier,
                        ),
                        "request",
                    )
                )

        if should_flush:
            self._flush_dirty_cache_writes()
        for job, reason in jobs_to_enqueue:
            self._queue_job(job, reason)
        return bool(jobs_to_enqueue)

    def request_for_backend(
        self,
        backend_id: str,
        rel_path: str,
        page_time: float | None = None,
        *,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
        consumer: str | None = None,
        client_id: str | None = None,
        nav_seq: int | None = None,
    ) -> bool:
        """Enqueue a folder on a specific registered backend."""
        adapter = self.backend_registry.get(backend_id)
        if not adapter.capabilities.readable:
            return False
        key, target, _ = self._key_for_backend(backend_id, rel_path)
        if page_time is None:
            page_time = time.time()
        return self._request_key_with_depth(
            key,
            target,
            page_time,
            0,
            priority_tier=priority_tier,
            consumer=consumer,
            client_id=client_id,
            nav_seq=nav_seq,
        )

    def request(
        self,
        remote_path: str,
        page_time: float | None = None,
        *,
        consumer: str | None = None,
        client_id: str | None = None,
        nav_seq: int | None = None,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
    ) -> None:
        """Enqueue a folder at depth 0 (page-level) for background computation."""
        key, target, _ = self._resolve_legacy_remote_path(remote_path)
        if page_time is None:
            page_time = time.time()
        self._request_key_with_depth(
            key,
            target,
            page_time,
            0,
            priority_tier=priority_tier,
            consumer=consumer,
            client_id=client_id,
            nav_seq=nav_seq,
        )

    def _ensure_known_subtree_core(
        self,
        root_item: str,
        page_epoch: float,
        *,
        record_lookup: Any,
        default_get: Any,
        default_status: Any,
        resolve_key_target: Any,
        extract_children: Any,
        consumer: str,
        trace_dedup: bool = True,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
    ) -> dict[str, int | float]:
        result: dict[str, int | float] = {
            "page_epoch": page_epoch,
            "queued_folder_count": 0,
            "pending_folder_count": 0,
            "missing_folder_count": 0,
        }
        seen: set[str] = set()
        queue: list[tuple[str, int]] = [(root_item, 0)]
        index = 0
        while index < len(queue):
            current, breadth_depth = queue[index]
            index += 1
            if current in seen:
                continue
            seen.add(current)

            current_data = record_lookup(current) if record_lookup is not None else default_get(current)
            if current_data is not None:
                current_status = "complete" if current_data.get("complete") else "partial"
            elif record_lookup is not None:
                current_status = default_status(current)
            else:
                # default_get already checked both memory and disk and missed; only check live queue state.
                ckey_chk, _ = resolve_key_target(current)
                with self._lock:
                    rec_chk = self._records.get(ckey_chk)
                    current_status = (
                        "calculating"
                        if rec_chk is not None and rec_chk.state in {STATE_QUEUED, STATE_RUNNING}
                        else "pending"
                    )
            if current_status != "complete":
                result["pending_folder_count"] += 1
                if current_data is None:
                    result["missing_folder_count"] += 1
                ckey, ctarget = resolve_key_target(current)
                if self._request_key_with_depth(
                    ckey,
                    ctarget,
                    page_epoch,
                    breadth_depth,
                    cached_data=current_data,
                    cached_data_provided=record_lookup is not None,
                    trace_dedup=trace_dedup,
                    consumer=consumer,
                    priority_tier=priority_tier,
                ):
                    result["queued_folder_count"] += 1

            if current_data is None:
                continue

            direct_folders = current_data.get("direct_folders", [])
            if not isinstance(direct_folders, list):
                continue
            child_depth = min(breadth_depth + 1, BREADTH_FIRST_DEPTH_CAP)
            for child_item in extract_children(current, direct_folders):
                queue.append((child_item, child_depth))
        return result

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
        def _resolve(path: str) -> tuple[RecordKey, str]:
            ckey, ctarget, _ = self._resolve_legacy_remote_path(path)
            return ckey, ctarget

        def _children(_current: str, direct_folders: list[Any]) -> list[str]:
            out: list[str] = []
            for child in direct_folders:
                if isinstance(child, dict):
                    child_remote = child.get("remote_path")
                    if isinstance(child_remote, str) and child_remote:
                        out.append(child_remote)
            return out

        return self._ensure_known_subtree_core(
            remote_path,
            page_epoch,
            record_lookup=record_lookup,
            default_get=self.get,
            default_status=self.status,
            resolve_key_target=_resolve,
            extract_children=_children,
            consumer=consumer or f"media:{remote_path}",
            trace_dedup=trace_dedup,
        )

    def ensure_known_subtree_for_backend(
        self,
        backend_id: str,
        rel_path: str,
        page_epoch: float,
        *,
        record_lookup=None,
        trace_dedup: bool = True,
        consumer: str | None = None,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
    ) -> dict[str, int | float]:
        """Queue known missing or incomplete subtree records for one backend without blocking."""
        if self.backend_registry is None:
            return {
                "page_epoch": page_epoch,
                "queued_folder_count": 0,
                "pending_folder_count": 0,
                "missing_folder_count": 0,
            }
        adapter = self.backend_registry.get(backend_id)
        if not adapter.capabilities.readable:
            return {
                "page_epoch": page_epoch,
                "queued_folder_count": 0,
                "pending_folder_count": 0,
                "missing_folder_count": 0,
            }
        root_rel = clean_rel_path(rel_path)

        def _resolve(cur_rel: str) -> tuple[RecordKey, str]:
            ckey = (adapter.backend_id, adapter.fingerprint, cur_rel)
            return ckey, self._provider_target_for_key(ckey)

        def _children(cur_rel: str, direct_folders: list[Any]) -> list[str]:
            out: list[str] = []
            for child in direct_folders:
                if not isinstance(child, dict):
                    continue
                child_name = child.get("name") or child.get("path") or ""
                if not isinstance(child_name, str) or not child_name:
                    continue
                try:
                    out.append(child_canonical_path(cur_rel, child_name))
                except CanonicalPathError:
                    continue
            return out

        return self._ensure_known_subtree_core(
            root_rel,
            page_epoch,
            record_lookup=record_lookup,
            default_get=lambda p: self.get_for_backend(backend_id, p),
            default_status=lambda p: self.status_for_backend(backend_id, p),
            resolve_key_target=_resolve,
            extract_children=_children,
            consumer=consumer or f"media:{backend_id}:{root_rel}",
            trace_dedup=trace_dedup,
            priority_tier=priority_tier,
        )

    # ------------------------------------------------------------------
    # Per-backend isolated worker loop
    # ------------------------------------------------------------------

    def _worker(self, pool: BackendWorkerPool) -> None:
        while True:
            job = pool.get()
            if isinstance(job, FolderShutdownJob):
                pool.task_done()
                return
            if not isinstance(job, FolderJob):
                pool.task_done()
                continue
            key = job.record_key
            remote_path = job.remote_path
            page_epoch = job.page_epoch
            claimed_active = False
            cancel_token: RcloneCancelToken | None = None
            active_job: ActiveFolderJob | None = None
            generation = 0
            effective_page_time = page_epoch
            effective_tier = job.priority_tier
            has_local_diff = self._has_legacy_local_diff(key)
            try:
                with self._lock:
                    self._trace_locked(
                        "job_dequeued",
                        remote_path,
                        backend_id=key[0],
                        priority_tier=job.priority_tier,
                        page_epoch=page_epoch,
                        job_type=job.job_type,
                        breadth_depth=job.breadth_depth,
                    )
                    record = self._records.get(key)
                    if record is None or record.state != STATE_QUEUED:
                        if record is not None and record.direct_done:
                            self._record_completed(page_epoch)
                            self._trace_locked("job_skipped_complete", remote_path, backend_id=key[0], page_epoch=page_epoch)
                        else:
                            self._trace_locked("job_skipped_unowned", remote_path, backend_id=key[0], page_epoch=page_epoch)
                        continue
                    effective_page_time = max(page_epoch, record.priority_epoch)
                    effective_tier = min(job.priority_tier, record.priority_tier)
                    if record.direct_done:
                        self._set_record_state_locked(
                            record,
                            STATE_COMPLETED if record.is_complete(has_local_root=has_local_diff) else STATE_IDLE,
                        )
                        self._record_completed(effective_page_time)
                        self._trace_locked("job_skipped_complete", remote_path, backend_id=key[0], page_epoch=effective_page_time)
                        continue
                    if not self._demand.has_holders(key):
                        self._set_record_state_locked(record, STATE_CANCELLED)
                        self._mark_abandoned_locked(key)
                        self._trace_locked("job_canceled", remote_path, backend_id=key[0], page_epoch=effective_page_time, reason="last_consumer")
                        continue
                    if record.active_job is not None:
                        continue
                    generation = record.generation
                    cancel_token = RcloneCancelToken()
                    active_job = ActiveFolderJob(
                        key,
                        remote_path,
                        effective_page_time,
                        generation,
                        cancel_token,
                        priority_tier=effective_tier,
                    )
                    self._set_active_job_locked(record, active_job)
                    self._set_record_state_locked(record, STATE_RUNNING)
                    claimed_active = True

                assert cancel_token is not None
                self._trace(
                    "job_started",
                    remote_path,
                    backend_id=key[0],
                    priority_tier=effective_tier,
                    page_epoch=effective_page_time,
                    breadth_depth=job.breadth_depth,
                )
                outcome = self._compute(
                    key,
                    remote_path,
                    effective_page_time,
                    job.breadth_depth,
                    generation,
                    cancel_token,
                    priority_tier=effective_tier,
                )
                with self._lock:
                    record = self._records.get(key)
                    if outcome == "ok":
                        self._record_completed(effective_page_time)
                        self._trace_locked("job_finished", remote_path, backend_id=key[0], page_epoch=effective_page_time)
                    else:
                        if record is not None and record.generation == generation and record.state == STATE_RUNNING:
                            self._set_record_state_locked(
                                record,
                                STATE_FAILED if outcome == "failed" else STATE_IDLE,
                            )
                            if outcome == "failed":
                                self._demand.release_path_consumer(key, "scheduler")
                        self._record_completed(effective_page_time)
                        self._trace_locked("job_aborted", remote_path, backend_id=key[0], page_epoch=effective_page_time)
            except RcloneCancelled:
                with self._lock:
                    record = self._records.get(key)
                    was_preempted = bool(active_job is not None and active_job.preempted)
                    if was_preempted:
                        if (
                            not self._shutdown
                            and record is not None
                            and record.generation == generation
                            and self._demand.has_holders(key)
                        ):
                            if (
                                record.reschedule_priority is None
                                or effective_page_time > record.reschedule_priority
                            ):
                                record.reschedule_priority = effective_page_time
                            record.reschedule_tier = (
                                min(effective_tier, record.reschedule_tier)
                                if record.reschedule_tier is not None
                                else effective_tier
                            )
                            self._record_completed(effective_page_time)
                            self._trace_locked(
                                "job_preempted",
                                remote_path,
                                backend_id=key[0],
                                priority_tier=effective_tier,
                                page_epoch=effective_page_time,
                            )
                        else:
                            if (
                                record is not None
                                and record.generation == generation
                                and (self._shutdown or not self._demand.has_holders(key))
                            ):
                                self._set_record_state_locked(record, STATE_CANCELLED)
                                self._mark_abandoned_locked(key)
                            self._record_completed(effective_page_time)
                            self._trace_locked(
                                "job_preempted_superseded",
                                remote_path,
                                backend_id=key[0],
                                priority_tier=effective_tier,
                                page_epoch=effective_page_time,
                            )
                    else:
                        if record is not None and record.generation == generation:
                            self._set_record_state_locked(record, STATE_CANCELLED)
                            self._mark_abandoned_locked(key)
                        self._record_completed(effective_page_time)
                        self._trace_locked("job_canceled_running", remote_path, backend_id=key[0], page_epoch=effective_page_time)
            except Exception:
                with self._lock:
                    record = self._records.get(key)
                    if claimed_active and record is not None and record.generation != generation:
                        self._record_completed(effective_page_time)
                    else:
                        if record is not None:
                            self._set_record_state_locked(record, STATE_FAILED)
                            record.presence = PRESENCE_ERROR if not record.has_data else record.presence
                            record.last_error = "Background folder job failed"
                            record.consecutive_failures += 1
                            record.failure_cooldown_until = time.monotonic() + self.listing_failure_cooldown_seconds
                        self._demand.release_path_consumer(key, "scheduler")
                        self._record_completed(effective_page_time)
                        self._trace_locked(
                            "job_failed",
                            remote_path,
                            backend_id=key[0],
                            page_epoch=effective_page_time,
                            error="Background folder job failed",
                            retained_record=bool(record is not None and record.has_data),
                        )
                self._trace(
                    "job_error",
                    remote_path,
                    backend_id=key[0],
                    page_epoch=effective_page_time,
                    traceback=traceback.format_exc(),
                )
            finally:
                reschedule_epoch: float | None = None
                reschedule_tier = PRIORITY_TIER_ACTIVE_RECURSIVE
                with self._lock:
                    record = self._records.get(key)
                    if claimed_active and record is not None:
                        if record.active_job is not None and record.active_job.cancel_token is cancel_token:
                            self._set_active_job_locked(record, None)
                        if record.state == STATE_RUNNING:
                            self._set_record_state_locked(
                                record,
                                STATE_COMPLETED if record.is_complete(has_local_root=has_local_diff) else STATE_IDLE,
                            )
                        if record.reschedule_priority is not None and record.state != STATE_QUEUED:
                            reschedule_epoch = record.reschedule_priority
                            reschedule_tier = (
                                record.reschedule_tier
                                if record.reschedule_tier is not None
                                else PRIORITY_TIER_ACTIVE_RECURSIVE
                            )
                            record.reschedule_priority = None
                            record.reschedule_tier = None
                            record.abandoned = False
                            record.reset_subtree_progress()
                            self._set_record_state_locked(record, STATE_QUEUED)
                            record.priority_epoch = reschedule_epoch
                            record.priority_tier = reschedule_tier
                            self._record_dispatched(reschedule_epoch)
                            self._trace_locked("job_rescheduled", remote_path, backend_id=key[0], page_epoch=reschedule_epoch)
                try:
                    self._flush_dirty_cache_writes()
                except Exception:
                    self._trace(
                        "cache_write_failed",
                        remote_path,
                        backend_id=key[0],
                        traceback=traceback.format_exc(),
                    )
                pool.task_done()
                if reschedule_epoch is not None:
                    self._queue_job(
                        FolderJob.create(
                            remote_path,
                            reschedule_epoch,
                            job.breadth_depth,
                            record_key=key,
                            priority_tier=reschedule_tier,
                        ),
                        "reschedule_after_cancel",
                    )

    def _run_lsjson(
        self,
        rclone_client: Any,
        remote_path: str,
        page_time: float,
        cancel_token: RcloneCancelToken,
        *,
        backend_id: str | None = None,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
        extra_args: tuple[str, ...] = (),
    ):
        context_factory = getattr(rclone_client, "progress_context", None)
        with self.track_io(priority=priority_tier, allow_preempt=False, backend_id=backend_id):
            if cancel_token.cancelled or self._shutdown:
                raise RcloneCancelled()
            if context_factory is None:
                return rclone_client.run("lsjson", *extra_args, "--", remote_path, cancel_token=cancel_token)
            with context_factory(lambda: self._progress_text_for_epoch(page_time)):
                return rclone_client.run("lsjson", *extra_args, "--", remote_path, cancel_token=cancel_token)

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
        key: RecordKey,
        remote_path: str,
        rclone_client: Any,
        cache_namespace: str | None,
        page_time: float,
        generation: int,
        cancel_token: RcloneCancelToken,
        *,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
        extra_args: tuple[str, ...] = (),
    ) -> tuple[list[dict] | None, str, str | None]:
        """Run a live lsjson with bounded retries and generation-safe namespaced listing publication."""
        delays = self.listing_retry_delays
        attempts = len(delays) + 1
        last_error = ""
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                self._sleep_before_listing_retry(delays[attempt - 2], cancel_token)
                with self._lock:
                    record = self._records.get(key)
                    if record is None or record.generation != generation:
                        return None, "superseded", None
            listing_gen = (
                self.listing_cache.generation(remote_path, namespace=cache_namespace)
                if self.listing_cache is not None and hasattr(self.listing_cache, "generation")
                else None
            )
            proc = self._run_lsjson(
                rclone_client,
                remote_path,
                page_time,
                cancel_token,
                backend_id=key[0],
                priority_tier=priority_tier,
                extra_args=extra_args,
            )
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
                        record = self._records.get(key)
                        if record is None or record.generation != generation:
                            return None, "superseded", None
                        record.failure_cooldown_until = None
                        record.consecutive_failures = 0
                    if self.listing_cache is not None:
                        if listing_gen is not None:
                            try:
                                stored = self.listing_cache.set(
                                    remote_path,
                                    items,
                                    expected_generation=listing_gen,
                                    namespace=cache_namespace,
                                    skip_if_fresh=True,
                                )
                            except TypeError:
                                stored = self.listing_cache.set(
                                    remote_path,
                                    items,
                                    expected_generation=listing_gen,
                                    namespace=cache_namespace,
                                )
                            if not stored:
                                return None, "superseded", None
                        else:
                            try:
                                self.listing_cache.set(
                                    remote_path,
                                    items,
                                    namespace=cache_namespace,
                                    skip_if_fresh=True,
                                )
                            except TypeError:
                                self.listing_cache.set(remote_path, items, namespace=cache_namespace)
                    return items, ("rclone" if attempt == 1 else "rclone_retry"), None
                if items is not None:
                    last_error = "invalid lsjson output: expected a JSON list"
            elif is_directory_not_found_message(stderr):
                with self._lock:
                    record = self._records.get(key)
                    if record is not None:
                        record.failure_cooldown_until = None
                        record.consecutive_failures = 0
                return [], "rclone_not_found", None
            else:
                last_error = stderr or f"rclone lsjson exited with code {proc.returncode}"
            self._trace(
                "folder_listing_attempt_failed",
                remote_path,
                backend_id=key[0],
                page_epoch=page_time,
                attempt=attempt,
                max_attempts=attempts,
                returncode=proc.returncode,
                error=last_error[:500],
            )
        with self._lock:
            record = self._records.get(key)
            if record is not None and record.generation == generation:
                record.consecutive_failures += attempts
                if self._is_permanent_listing_error(last_error):
                    record.consecutive_failures = max(record.consecutive_failures, self.max_listing_failures)
                record.failure_cooldown_until = time.monotonic() + self.listing_failure_cooldown_seconds
                record.last_error = last_error[:500]
                if not record.has_data:
                    record.presence = PRESENCE_ERROR
            self._trace_locked(
                "folder_listing_failed",
                remote_path,
                backend_id=key[0],
                page_epoch=page_time,
                attempts=attempts,
                error=last_error[:500],
                cooldown_seconds=self.listing_failure_cooldown_seconds,
            )
        return None, "failed", last_error[:500]

    def _hydrate_record_from_disk_locked(self, child: DirectoryRecord, cached: dict[str, Any], page_time: float) -> None:
        child.has_data = True
        child.direct_done = True
        child.direct_done_epoch = page_time
        child.abandoned = False
        child.presence = str(cached.get("presence") or PRESENCE_PRESENT)
        child.last_error = cached.get("last_error")
        child.size = int(cached.get("size") or 0)
        child.count = int(cached.get("file_count") or 0)
        child.mtime = cached.get("newest_mtime")
        child.subtree_digest = cached.get("subtree_digest")
        child.has_internal_ambiguity = bool(cached.get("has_internal_ambiguity", False))
        child.has_compat_names = bool(cached.get("has_compat_names", False))
        child.direct_has_internal_ambiguity = child.has_internal_ambiguity
        child.direct_has_compat_names = child.has_compat_names
        child.diff_status = cached.get("diff_status", DIFF_LOADING)
        child.diff_complete = bool(cached.get("diff_complete", False))
        child.first_diff_path = cached.get("first_diff_path")
        child.file_statuses = dict(cached.get("file_statuses") or {})
        child.direct_items = [dict(item) for item in (cached.get("direct_items") or [])]
        child.direct_files = [dict(item) for item in (cached.get("direct_files") or [])]
        child.direct_folders = [dict(item) for item in (cached.get("direct_folders") or [])]
        child.normalized_entries = [dict(item) for item in (cached.get("normalized_entries") or [])]
        assert child.record_key is not None
        child.cached_at = float(cached.get("cached_at") or self._next_cached_at_locked(child.record_key))
        child.pending_children.clear()
        self._set_record_state_locked(child, STATE_COMPLETED)

    def _compute(
        self,
        key: RecordKey,
        remote_path: str,
        page_time: float,
        breadth_depth: int,
        generation: int,
        cancel_token: RcloneCancelToken,
        *,
        priority_tier: int = PRIORITY_TIER_ACTIVE_RECURSIVE,
    ) -> str:
        """Fetch direct children for one backend directory, update record, queue subfolders."""
        adapter = self._adapter_for_key(key)
        has_local_diff = self._has_legacy_local_diff(key)

        if adapter is not None and not adapter.capabilities.readable:
            with self._lock:
                record = self._records.get(key)
                if record is None or record.generation != generation:
                    return "superseded"
                record.has_data = True
                record.direct_done = True
                record.presence = PRESENCE_UNSUPPORTED
                record.last_error = "backend_not_readable"
                record.subtree_digest = None
                self._maybe_complete_locked(key)
            return "ok"

        presence = PRESENCE_PRESENT
        last_error: str | None = None
        direct_listing = None

        if isinstance(adapter, LocalBackendAdapter):
            if cancel_token.cancelled or self._shutdown:
                raise RcloneCancelled()
            with self.track_io(priority=priority_tier, allow_preempt=False, backend_id=key[0]):
                if cancel_token.cancelled or self._shutdown:
                    raise RcloneCancelled()
                enum = enumerate_local_directory(
                    adapter.root_path,
                    key[2],
                    backend_id=adapter.backend_id,
                    sibling_names_for_parent=self._merged_cloud_sibling_names,
                )
            presence = enum.presence
            last_error = enum.error
            if presence == PRESENCE_ERROR:
                with self._lock:
                    record = self._records.get(key)
                    if record is not None and record.generation == generation:
                        record.consecutive_failures += 1
                        if self._is_permanent_listing_error(last_error):
                            record.consecutive_failures = max(record.consecutive_failures, self.max_listing_failures)
                        record.failure_cooldown_until = time.monotonic() + self.listing_failure_cooldown_seconds
                        record.last_error = last_error
                        if not record.has_data:
                            record.presence = PRESENCE_ERROR
                return "failed"
            if enum.listing is not None:
                direct_listing = enum.listing
                self._trace(
                    "folder_listing_loaded",
                    remote_path,
                    backend_id=key[0],
                    page_epoch=page_time,
                    source="local_fs",
                    item_count=len(direct_listing.direct_items),
                )
            else:
                direct_listing = parse_direct_listing([], remote_path, rel_path=key[2])
        else:
            rclone_client = (
                adapter.rclone
                if (isinstance(adapter, RcloneBackendAdapter) and adapter.rclone is not None)
                else self.rclone
            )
            cache_ns = adapter.cache_namespace if adapter is not None else None
            items = None
            listing_source = "cache"
            if self.index_db is not None and isinstance(adapter, RcloneBackendAdapter):
                case_sensitive = bool(adapter.capabilities.case_sensitive)
                _, backend_kind = adapter_changes_kind(adapter)
                indexed, scope_kind, _synced_at = self.index_db.has_indexed_scope(
                    adapter.backend_id,
                    adapter.fingerprint,
                    key[2],
                    case_sensitive=case_sensitive,
                )
                if indexed and scope_kind in {"root", "folder"}:
                    dir_state = (
                        "present"
                        if (not key[2] or scope_kind == "folder")
                        else self.index_db.verify_directory_exists(
                            adapter.backend_id,
                            adapter.fingerprint,
                            key[2],
                            case_sensitive=case_sensitive,
                        )
                    )
                    if dir_state == "present":
                        items = self.index_db.list_children(
                            adapter.backend_id,
                            adapter.fingerprint,
                            key[2],
                            case_sensitive=case_sensitive,
                            backend_kind=backend_kind,
                        )
                        listing_source = "sqlite_index"
            if items is None and self.listing_cache:
                items = self.listing_cache.get(remote_path, namespace=cache_ns)
                if items is None and (
                    key[0] == "_raw"
                    or (
                        key[0] == self._legacy_remote_backend_id
                        and adapter is not None
                        and adapter.backend_id == "dropbox"
                        and adapter.capabilities.encoding == "dropbox"
                        and not adapter.capabilities.skip_native_docs
                        and not adapter.capabilities.skip_shortcuts
                    )
                ):
                    # Legacy compatibility strictly for unmodified default Dropbox tests seeding unscoped cache.
                    items = self.listing_cache.get(remote_path)
            if items is None:
                extra_args = rclone_lsjson_flags_for_adapter(adapter) if isinstance(adapter, RcloneBackendAdapter) else ()
                items, listing_source, last_error = self._fetch_direct_listing(
                    key,
                    remote_path,
                    rclone_client,
                    cache_ns,
                    page_time,
                    generation,
                    cancel_token,
                    priority_tier=priority_tier,
                    extra_args=extra_args,
                )
                if items is None:
                    return listing_source
                if self.index_db is not None and isinstance(adapter, RcloneBackendAdapter) and listing_source != "rclone_not_found":
                    _, backend_kind = adapter_changes_kind(adapter)
                    try:
                        self.index_db.replace_directory_entries(
                            adapter.backend_id,
                            adapter.fingerprint,
                            key[2],
                            items,
                            case_sensitive=bool(adapter.capabilities.case_sensitive),
                            backend_kind=backend_kind,
                        )
                    except Exception:
                        pass
            if listing_source == "rclone_not_found":
                presence = PRESENCE_MISSING
            self._trace(
                "folder_listing_loaded",
                remote_path,
                backend_id=key[0],
                page_epoch=page_time,
                source=listing_source,
                item_count=len(items),
            )
            direct_listing = parse_direct_listing(items, remote_path, rel_path=key[2])

        assert direct_listing is not None
        subfolders: list[tuple[RecordKey, str]] = []
        if key[0] == "_raw":
            for sf_remote in direct_listing.subfolders:
                subfolders.append((("_raw", "", sf_remote), sf_remote))
        else:
            for sf_remote, sf_rel in zip(direct_listing.subfolders, direct_listing.child_rel_paths):
                subfolders.append(((key[0], key[1], sf_rel), sf_remote))

        direct_diff_reason: str | None = None
        direct_diff_status = DIFF_HAS_DIFFS
        file_statuses: dict[str, dict] = {}
        if has_local_diff:
            local_folder = self._local_folder_for_remote(remote_path)
            local_snapshot = enumerate_local_children(local_folder)
            direct_diff = compare_direct_children(
                direct_listing.remote_children,
                local_snapshot.children,
                local_folder_exists=local_snapshot.folder_exists,
            )
            direct_diff_reason = direct_diff.diff_reason
            direct_diff_status = direct_diff.diff_status
            file_statuses = direct_diff.file_statuses

        # Capture each child's generation before reading pre-lock disk snapshots,
        # skipping disk reads for children already fresh-complete or actively running/queued in memory.
        sf_need_disk: list[tuple[RecordKey, str]] = []
        with self._lock:
            sf_pre_gen: dict[RecordKey, int] = {}
            for sf_key, sf_remote in subfolders:
                existing_sf = self._records.get(sf_key)
                sf_pre_gen[sf_key] = existing_sf.generation if existing_sf is not None else self._generation_floor
                if existing_sf is None or (
                    existing_sf.state not in {STATE_QUEUED, STATE_RUNNING}
                    and not self._is_record_fresh_complete_locked(existing_sf)
                ):
                    sf_need_disk.append((sf_key, sf_remote))
        sf_disk: dict[RecordKey, dict | None] = {
            sf_key: self._read_disk_record_for_key(sf_key, sf_remote)
            for sf_key, sf_remote in sf_need_disk
        }

        jobs_to_enqueue: list[tuple[FolderJob, str]] = []
        now_mono = time.monotonic()

        with self._lock:
            if cancel_token.cancelled or self._shutdown:
                raise RcloneCancelled()
            record = self._records.get(key)
            if record is None or record.generation != generation:
                return "superseded"
            page_time = max(page_time, record.priority_epoch)
            effective_tier = min(priority_tier, record.priority_tier)
            record.abandoned = False
            record.has_data = True
            record.direct_done = True
            record.direct_done_epoch = page_time
            record.presence = presence
            record.last_error = last_error
            record.size = direct_listing.direct_size
            record.count = direct_listing.direct_count
            record.mtime = direct_listing.direct_mtime
            record.diff_status = DIFF_UNAVAILABLE if not has_local_diff else DIFF_LOADING
            record.diff_complete = not has_local_diff
            record.first_diff_path = None
            evict_arrays = (
                self.index_db is not None
                and isinstance(adapter, RcloneBackendAdapter)
                and len(direct_listing.direct_items) > self.LARGE_FOLDER_ARRAY_EVICT_THRESHOLD
            )
            record.file_statuses = file_statuses
            record.arrays_evicted = evict_arrays
            if evict_arrays and not subfolders:
                record.precomputed_subtree_digest = compute_subtree_digest(
                    direct_listing.normalized_entries,
                    {},
                    presence=presence,
                    has_internal_ambiguity=direct_listing.has_internal_ambiguity,
                )
            else:
                record.precomputed_subtree_digest = None
            record.direct_items = [] if evict_arrays else direct_listing.direct_items
            record.direct_files = [] if evict_arrays else direct_listing.direct_files
            record.direct_folders = direct_listing.direct_folders
            record.normalized_entries = [] if (evict_arrays and not subfolders) else direct_listing.normalized_entries
            record.direct_has_internal_ambiguity = direct_listing.has_internal_ambiguity
            record.direct_has_compat_names = direct_listing.has_compat_names
            record.child_paths = tuple(sf_key for sf_key, _ in subfolders)
            record.pending_children.clear()
            record.child_contribs.clear()
            record.child_digests.clear()
            record.child_flags.clear()
            record.subtree_digest = None

            if direct_diff_reason is not None:
                self._trace_locked("direct_diff_found", remote_path, backend_id=key[0], reason=direct_diff_reason, diff_status=direct_diff_status)
                self._note_diff_locked(key, direct_diff_reason, direct_diff_status)

            # Phase A (completion barrier): register ALL children before folding or
            # checking parent completion so completion never fires prematurely.
            parent_holders = self._demand.holders(key)
            complete_children: list[RecordKey] = []
            child_depth = min(breadth_depth + 1, BREADTH_FIRST_DEPTH_CAP)
            for sf_key, sf_remote in subfolders:
                child = self._get_or_create_record_locked(sf_key, sf_remote)
                child.parent = key
                child.parent_generation = generation

                memory_complete = child.is_complete(has_local_root=self._has_legacy_local_diff(sf_key))
                if memory_complete and not self._is_record_fresh_complete_locked(child):
                    memory_complete = False
                    child.reset_subtree_progress()
                    self._set_record_state_locked(child, STATE_IDLE)

                disk_cached = sf_disk.get(sf_key)
                disk_valid = (
                    not memory_complete
                    and child.state not in {STATE_QUEUED, STATE_RUNNING}
                    and child.generation == sf_pre_gen[sf_key]
                    and disk_cached is not None
                    and bool(disk_cached.get("complete"))
                )
                if disk_valid and disk_cached is not None:
                    inv_at = self._invalidated_at_locked(sf_key)
                    if inv_at is not None and disk_cached.get("cached_at", 0) <= inv_at:
                        disk_valid = False

                if disk_valid and disk_cached is not None:
                    self._hydrate_record_from_disk_locked(child, disk_cached, page_time)
                    complete_children.append(sf_key)
                elif memory_complete:
                    complete_children.append(sf_key)
                else:
                    record.pending_children.add(sf_key)
                    for holder in parent_holders:
                        self._retain_locked(sf_key, holder)
                    if not parent_holders:
                        record.abandoned = True
                    elif child.direct_done:
                        child_tier = max(PRIORITY_TIER_ACTIVE_RECURSIVE, effective_tier)
                        for holder in parent_holders:
                            resumed = self._resume_unfinished_descendants_locked(
                                sf_key,
                                page_time,
                                child_depth,
                                holder,
                                priority_tier=child_tier,
                            )
                            for desc_key, desc_remote, desc_epoch, desc_depth, desc_tier in resumed:
                                jobs_to_enqueue.append(
                                    (
                                        FolderJob.create(
                                            desc_remote,
                                            desc_epoch,
                                            desc_depth,
                                            record_key=desc_key,
                                            priority_tier=desc_tier,
                                        ),
                                        "child_folder",
                                    )
                                )
                    elif child.state in {STATE_IDLE, STATE_FAILED, STATE_CANCELLED}:
                        if not self._is_failure_blocked_locked(child, now_mono):
                            child_tier = max(PRIORITY_TIER_ACTIVE_RECURSIVE, effective_tier)
                            child.failure_cooldown_until = None
                            self._set_record_state_locked(child, STATE_QUEUED)
                            child.priority_epoch = max(child.priority_epoch, page_time)
                            child.priority_tier = min(child.priority_tier, child_tier)
                            child.abandoned = False
                            self._record_dispatched(page_time)
                            self._trace_locked(
                                "child_enqueued",
                                sf_remote,
                                backend_id=sf_key[0],
                                parent=remote_path,
                                page_epoch=page_time,
                                breadth_depth=child_depth,
                            )
                            jobs_to_enqueue.append(
                                (
                                    FolderJob.create(
                                        sf_remote,
                                        page_time,
                                        child_depth,
                                        record_key=sf_key,
                                        priority_tier=child_tier,
                                    ),
                                    "child_folder",
                                )
                            )

            # Phase B: fold already-complete children, propagate totals upward,
            # then evaluate completion ONCE with the full pending set registered.
            for sf_key in complete_children:
                self._fold_child_into_parent_locked(sf_key, key)

            self._mark_cache_dirty_locked(key, complete=False)
            self._propagate_upward_locked(key)

            self._trace_locked(
                "folder_state_updated",
                remote_path,
                backend_id=key[0],
                page_epoch=page_time,
                subfolders=len(subfolders),
                direct_files=direct_listing.direct_count,
            )
            self._maybe_complete_locked(key)

        for job, reason in jobs_to_enqueue:
            self._queue_job(job, reason)
        return "ok"

    # ------------------------------------------------------------------
    # Aggregation & completion helpers (all require self._lock held)
    # ------------------------------------------------------------------

    def _fold_child_into_parent_locked(self, child_key: RecordKey, parent_key: RecordKey) -> None:
        parent = self._records.get(parent_key)
        child = self._records.get(child_key)
        if parent is None or child is None or not parent.has_data:
            return
        apply_child_delta(parent, child)
        if child.diff_status in {DIFF_HAS_DIFFS, DIFF_DROPBOX_ONLY}:
            self._note_diff_locked(parent_key, child.first_diff_path or child.remote_path, DIFF_HAS_DIFFS)

    def _propagate_upward_locked(self, key: RecordKey) -> None:
        record = self._records.get(key)
        if record is None or not record.has_data:
            return
        parent_key = record.parent
        parent_gen = record.parent_generation
        if parent_key is None:
            return
        parent = self._records.get(parent_key)
        if parent is None or parent.generation != parent_gen or not parent.has_data:
            return
        if not apply_child_delta(parent, record):
            return
        parent_complete = parent.is_complete(has_local_root=self._has_legacy_local_diff(parent_key))
        if parent_complete:
            self._mark_cache_dirty_locked(parent_key, complete=True)
        else:
            # In-memory totals are already live for /folder-info polls. Avoid
            # thrashing disk with overlapping partial ancestor writes on every
            # leaf completion; persist immediately on completion, abandonment,
            # or once the throttle window elapses with no flush already running.
            now_mono = time.monotonic()
            if (
                self._flushing_counts.get(parent_key, 0) == 0
                and (now_mono - parent.last_disk_mark_mono) >= _INCOMPLETE_ANCESTOR_DISK_FLUSH_INTERVAL_SECONDS
            ):
                self._mark_cache_dirty_locked(parent_key, complete=False)
            else:
                self._advance_revision_locked(parent_key)
                parent.cached_at = self._next_cached_at_locked(parent_key)
        self._propagate_upward_locked(parent_key)

    def _on_child_subtree_complete_locked(self, child_key: RecordKey) -> None:
        child = self._records.get(child_key)
        if child is None:
            return
        parent_key = child.parent
        parent_gen = child.parent_generation
        if parent_key is None:
            return
        parent = self._records.get(parent_key)
        if parent is None or parent.generation != parent_gen or not parent.has_data:
            return
        if child_key not in parent.pending_children:
            return
        self._fold_child_into_parent_locked(child_key, parent_key)
        parent.pending_children.discard(child_key)
        self._propagate_upward_locked(parent_key)
        if parent.direct_done and not parent.pending_children:
            if parent.abandoned:
                self._mark_cache_dirty_locked(parent_key, complete=False)
                return
            self._maybe_complete_locked(parent_key)

    def _note_diff_locked(self, key: RecordKey, reason: str, diff_status: str = DIFF_HAS_DIFFS) -> None:
        record = self._get_or_create_record_locked(key)
        if (
            record.diff_complete
            and record.diff_status in {DIFF_HAS_DIFFS, DIFF_DROPBOX_ONLY}
            and record.first_diff_path
        ):
            return
        for status in record.file_statuses.values():
            if status.get("diff_status") == DIFF_LOADING:
                status["diff_status"] = diff_status
                status.setdefault("reason", "Skipped after first diff")
        if record.diff_status not in {DIFF_HAS_DIFFS, DIFF_DROPBOX_ONLY}:
            record.diff_status = diff_status
        record.diff_complete = True
        if not record.first_diff_path:
            record.first_diff_path = reason
        self._trace_locked("subtree_diff_marked", record.remote_path, backend_id=key[0], reason=reason, diff_status=diff_status)

    def _maybe_complete_locked(self, key: RecordKey) -> None:
        """Finalize a subtree when direct and all pending child work is done."""
        record = self._records.get(key)
        if record is None or not record.has_data:
            return
        if record.abandoned:
            record.subtree_digest = None
            self._mark_cache_dirty_locked(key, complete=False)
            return
        if not record.direct_done or record.pending_children:
            record.subtree_digest = None
            self._mark_cache_dirty_locked(key, complete=False)
            return
        has_local_diff = self._has_legacy_local_diff(key)
        if record.diff_status in {DIFF_HAS_DIFFS, DIFF_DROPBOX_ONLY}:
            pass
        elif not has_local_diff:
            record.diff_status = DIFF_UNAVAILABLE
            record.diff_complete = True
        else:
            record.diff_status = DIFF_SYNCED
            record.diff_complete = True
        record.recompute_subtree_digest()
        self._set_record_state_locked(record, STATE_COMPLETED)
        self._demand.clear_path(key)
        self._mark_cache_dirty_locked(key, complete=True)
        self._trace_locked("subtree_complete", record.remote_path, backend_id=key[0], diff_status=record.diff_status)
        self._on_child_subtree_complete_locked(key)
