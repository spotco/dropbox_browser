"""Parallel sync job queue for browser-triggered file operations.

Design decisions:

- Keep sync work separate from folder metadata workers. Metadata jobs are
  page-driven, cancelable, and read-only; sync jobs are side-effecting
  and should keep running once accepted (surviving page navigation, cancelled
  only on explicit user cancel or shutdown).
- Use one fixed-size worker pool with one queued job per file/path/target
  operation so batch and multi-target sync run with bounded concurrency.
- Preserve one browser-visible operation id per user action. A batch or
  multi-target request is shown as one operation in ``syncstate`` with
  per-target progress and independent failure reporting.
- Give single-file sync requests higher priority than batch jobs.
- Serialize remote ancestor ``mkdir`` calls manager-wide per
  ``(dest_backend_id, remote_target)`` so concurrent workers or operations
  never race duplicate folder creation on ``allows_duplicate_names=True``
  backends (such as Google Drive).
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import heapq
from http import HTTPStatus
import inspect
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any

from . import syncstate
from .errors import BrowserError
from .paths import canonical_basename, canonical_from_remote_path, canonical_path, logical_segments, parent_canonical_path, remote_target
from .priorityqueue import PriorityQueue
from .rclone import (
    RcloneCancelToken,
    RcloneCancelled,
    _is_remote_target,
    is_retryable_provider_throttle_error,
)

if TYPE_CHECKING:
    from .services import DropboxBrowser


@dataclass(order=True, frozen=True)
class SyncJob:
    priority_rank: int
    phase_rank: int
    depth_rank: int
    submit_order: int
    op_id: str = field(compare=False)
    kind: str = field(compare=False)
    item: dict[str, Any] = field(compare=False)
    message: str = field(compare=False)
    command: str = field(compare=False)
    parent_rel: str = field(compare=False)
    attempt: int = field(default=1, compare=False)


@dataclass(order=True, frozen=True)
class SyncShutdownJob:
    priority_rank: int = 999
    phase_rank: int = 0
    depth_rank: int = 0
    submit_order: int = 0


@dataclass
class RemoteMkdirState:
    event: threading.Event = field(default_factory=threading.Event)
    error: Exception | None = None


@dataclass
class TargetProgress:
    dest_backend: str
    total: int = 0
    completed: int = 0
    succeeded: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dest_backend": self.dest_backend,
            "total": self.total,
            "completed": self.completed,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "errors": list(self.errors),
        }


@dataclass
class SyncGroup:
    total: int
    batch: bool
    success_message: str
    completed: int = 0
    running: int = 0
    pending_retries: int = 0
    cancelled: bool = False
    errors: list[str] = field(default_factory=list)
    touched_parents: set[str] = field(default_factory=set)
    touched_targets: set[tuple[str, str]] = field(default_factory=set)
    synced_item_updates: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    uncertain_targets: set[tuple[str, str]] = field(default_factory=set)
    remote_mkdirs: dict[tuple[str, str], RemoteMkdirState] = field(default_factory=dict)
    targets: dict[str, TargetProgress] = field(default_factory=dict)
    active_tokens: set[RcloneCancelToken] = field(default_factory=set)
    retry_timers: set[threading.Timer] = field(default_factory=set)
    dir_pending: set[tuple[str, str]] = field(default_factory=set)
    dir_waiters: dict[tuple[str, str], list[SyncJob]] = field(default_factory=dict)
    dir_errors: dict[tuple[str, str], str] = field(default_factory=dict)
    ancestor_cache: dict[tuple[str, str], tuple[dict[str, Any], bool]] = field(default_factory=dict)
    ancestor_cache_lock: threading.Lock = field(default_factory=threading.Lock)

    def targets_snapshot(self) -> dict[str, dict[str, Any]]:
        return {bid: tp.to_dict() for bid, tp in self.targets.items()}


def _job_message(kind: str, item: dict[str, Any]) -> tuple[str, str]:
    rel_path = str(item.get("path") or "")
    if kind in {"dir_copy", "file_copy"}:
        src_id = str(item.get("source_backend") or "")
        dst_id = str(item.get("dest_backend") or "")
        src_target = str(item.get("source_target") or "")
        dst_target = str(item.get("dest_target") or "")
        if kind == "dir_copy":
            if _is_remote_target(dst_target):
                return (
                    f"Creating {dst_id} folder: {rel_path}",
                    f"rclone mkdir -- {dst_target}",
                )
            return (
                f"Creating {dst_id} folder: {rel_path}",
                f"mkdir -- {dst_target}",
            )
        if not _is_remote_target(src_target) and _is_remote_target(dst_target):
            size_text = str(int(item.get("source_size", item.get("size")) or 0))
            return (
                f"Copying {src_id} to {dst_id}: {rel_path}",
                f"rclone rcat --size {size_text} -- {dst_target}",
            )
        if _is_remote_target(src_target) or _is_remote_target(dst_target):
            return (
                f"Copying {src_id} to {dst_id}: {rel_path}",
                f"rclone copyto -- {src_target} {dst_target}",
            )
        return (
            f"Copying {src_id} to {dst_id}: {rel_path}",
            f"copy -- {src_target} {dst_target}",
        )
    local_path = str(item.get("local_path") or "")
    remote_path = str(item.get("remote_path") or "")
    if kind == "local_dir_to_dropbox":
        return (
            f"Creating Dropbox folder: {rel_path}",
            f"rclone mkdir -- {remote_path}",
        )
    if kind == "local_to_dropbox":
        size_text = str(int(item.get("size") or 0))
        return (
            f"Copying local to Dropbox: {rel_path}",
            f"rclone rcat --size {size_text} -- {remote_path}",
        )
    if kind == "dropbox_dir_to_local":
        return (
            f"Creating local folder: {rel_path}",
            f"mkdir -- {local_path}",
        )
    if kind == "dropbox_to_local":
        return (
            f"Copying Dropbox to local: {rel_path}",
            f"rclone copyto -- {remote_path} {local_path}",
        )
    return (f"Unsupported sync operation: {rel_path}", "")


def _is_remote_write_job(job: SyncJob) -> bool:
    if job.kind in {"local_to_dropbox", "local_dir_to_dropbox"}:
        return True
    if job.kind in {"file_copy", "dir_copy"}:
        return _is_remote_target(str(job.item.get("dest_target") or ""))
    return False


class _SyncBackendPool:
    def __init__(self, pool_id: str) -> None:
        self.pool_id = pool_id
        self.queue: PriorityQueue = PriorityQueue()
        self.workers: list[threading.Thread] = []
        self.large_running: int = 0
        self.large_waiters: list[SyncJob] = []


class SyncJobManager:
    DEFAULT_THROTTLE_RETRY_DELAYS = (2.0, 5.0) + (10.0,) * 18
    DEFAULT_LARGE_FILE_MIN_BYTES = 50 * 1024 * 1024
    DEFAULT_LARGE_FILE_MAX_WORKERS = 3

    def __init__(
        self,
        app: "DropboxBrowser",
        workers: int,
        *,
        large_file_min_bytes: int = DEFAULT_LARGE_FILE_MIN_BYTES,
        large_file_max_workers: int = DEFAULT_LARGE_FILE_MAX_WORKERS,
    ):
        self.app = app
        self._lock = threading.Lock()
        self._submit_order = 0
        self._groups: dict[str, SyncGroup] = {}
        self._shutdown = False
        self._pools: dict[str, _SyncBackendPool] = {}
        self._retry_timers: set[threading.Timer] = set()
        self._global_mkdir_lock = threading.Lock()
        self._global_mkdir_locks: dict[tuple[str, str], threading.Lock] = {}
        self.throttle_retry_delays = self.DEFAULT_THROTTLE_RETRY_DELAYS
        worker_count = max(1, workers)
        self.worker_count = worker_count
        self.large_file_min_bytes = max(0, int(large_file_min_bytes))
        self.large_file_max_workers = max(0, int(large_file_max_workers))

    @property
    def _workers(self) -> list[threading.Thread]:
        with self._lock:
            return [worker for pool in self._pools.values() for worker in pool.workers]

    @property
    def pool_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._pools.keys())

    def _is_local_backend(self, backend_id: str) -> bool:
        if not backend_id:
            return False
        registry = getattr(self.app, "backend_registry", None)
        if registry is not None and registry.has(backend_id):
            return bool(registry.get(backend_id).is_local)
        return backend_id == "local"

    def _pool_id_for_job(self, job: SyncJob) -> str:
        src_bid = str(job.item.get("source_backend") or "")
        dst_bid = str(job.item.get("dest_backend") or "")
        src_remote = bool(src_bid) and not self._is_local_backend(src_bid)
        dst_remote = bool(dst_bid) and not self._is_local_backend(dst_bid)
        if dst_remote:
            return dst_bid
        if src_remote:
            return src_bid
        if job.kind in {"local_to_dropbox", "local_dir_to_dropbox", "dropbox_to_local", "dropbox_dir_to_local"}:
            return "dropbox"
        return dst_bid or src_bid or "local"

    def _involved_backend_ids(self, job: SyncJob) -> tuple[str, ...]:
        ids: list[str] = []
        for key in ("source_backend", "dest_backend"):
            bid = str(job.item.get(key) or "")
            if bid and bid not in ids:
                ids.append(bid)
        if not ids and job.kind in {"local_to_dropbox", "local_dir_to_dropbox", "dropbox_to_local", "dropbox_dir_to_local"}:
            ids.append("dropbox")
        return tuple(ids)

    def _get_or_create_pool(self, pool_id: str) -> _SyncBackendPool:
        with self._lock:
            pool = self._pools.get(pool_id)
            if pool is not None:
                return pool
            pool = _SyncBackendPool(pool_id)
            self._pools[pool_id] = pool
            if not self._shutdown:
                for index in range(self.worker_count):
                    worker = threading.Thread(
                        target=self._worker,
                        args=(pool,),
                        daemon=True,
                        name=f"sync-job-worker-{pool_id}-{index + 1}",
                    )
                    worker.start()
                    pool.workers.append(worker)
            return pool

    def _enqueue_job(self, job: SyncJob) -> None:
        pool = self._get_or_create_pool(self._pool_id_for_job(job))
        pool.queue.put(job)

    def shutdown(self, timeout: float = 5.0) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            tokens = [
                tok
                for group in self._groups.values()
                for tok in group.active_tokens
            ]
            pools = list(self._pools.values())
            for pool in pools:
                pool.large_waiters.clear()
            timers = list(self._retry_timers)
            self._retry_timers.clear()
        for tok in tokens:
            tok.cancel()
        for timer in timers:
            timer.cancel()
        for pool in pools:
            for _ in pool.workers:
                pool.queue.put(SyncShutdownJob())
        all_workers = [worker for pool in pools for worker in pool.workers]
        per_thread_timeout = timeout / max(1, len(all_workers))
        for worker in all_workers:
            worker.join(timeout=per_thread_timeout)

    def submit(
        self,
        label: str,
        operations: list[tuple[str, dict[str, Any]]],
        *,
        batch: bool,
        success_message: str,
    ) -> str:
        op_id = syncstate.start(label)
        total = len(operations)
        syncstate.update(op_id, percent=0, total=total, errors=[])
        if total == 0:
            syncstate.complete(op_id, success_message)
            return op_id
        jobs: list[SyncJob] = []
        with self._lock:
            if self._shutdown:
                syncstate.fail(op_id, "Sync job manager is shutting down.")
                return op_id
            group = SyncGroup(total=total, batch=batch, success_message=success_message)
            for kind, item in operations:
                dest_bid = str(item.get("dest_backend") or "")
                if dest_bid:
                    tp = group.targets.get(dest_bid)
                    if tp is None:
                        tp = TargetProgress(dest_backend=dest_bid)
                        group.targets[dest_bid] = tp
                    tp.total += 1
                if kind == "dir_copy" and dest_bid:
                    dir_path = str(item.get("path") or "")
                    if dir_path:
                        group.dir_pending.add((dest_bid, dir_path))
                self._submit_order += 1
                jobs.append(self._make_job(op_id, kind, item, batch=batch, submit_order=self._submit_order))
            self._groups[op_id] = group
            if group.targets:
                syncstate.update(op_id, targets=group.targets_snapshot())
        for job in jobs:
            self._enqueue_job(job)
        return op_id

    def cancel(self, op_id: str) -> bool:
        """Cancel a running/queued sync operation. Returns True if the op existed and was active."""
        finalize: tuple[SyncGroup, list[str], set[tuple[str, str]]] | None = None
        with self._lock:
            group = self._groups.get(op_id)
            if group is None:
                return False
            group.cancelled = True
            timers = list(group.retry_timers)
            group.retry_timers.clear()
            for timer in timers:
                self._retry_timers.discard(timer)
                timer.cancel()
            group.pending_retries = 0
            tokens = list(group.active_tokens)
            group.dir_pending.clear()
            group.dir_waiters.clear()
            for pool in self._pools.values():
                if pool.large_waiters:
                    pool.large_waiters = [w for w in pool.large_waiters if w.op_id != op_id]
                    heapq.heapify(pool.large_waiters)
            if group.running == 0:
                finalize = (
                    group,
                    sorted(group.touched_parents, key=str.casefold),
                    set(group.touched_targets),
                )
                self._groups.pop(op_id, None)
        for tok in tokens:
            tok.cancel()
        if finalize is not None:
            group, parents, targets = finalize
            self._invalidate_after_group(parents, targets)
            syncstate.update(
                op_id,
                errors=list(group.errors),
                targets=group.targets_snapshot() if group.targets else None,
            )
            syncstate.cancel(op_id, "Sync cancelled")
        return True

    def _make_job(self, op_id: str, kind: str, item: dict[str, Any], *, batch: bool, submit_order: int) -> SyncJob:
        phase_rank = 0
        depth_rank = 0
        rel_path = str(item.get("path") or "")
        if kind in {"local_dir_to_dropbox", "dropbox_dir_to_local", "dir_copy"}:
            phase_rank = -1
            depth_rank = len(Path(rel_path).parts)
        message, command = _job_message(kind, item)
        parent_rel = parent_canonical_path(rel_path) if rel_path else ""
        return SyncJob(
            priority_rank=1 if batch else 0,
            phase_rank=phase_rank,
            depth_rank=depth_rank,
            submit_order=submit_order,
            op_id=op_id,
            kind=kind,
            item=item,
            message=message,
            command=command,
            parent_rel=parent_rel,
        )

    def _is_large_file_job(self, job: SyncJob) -> bool:
        if (
            self.large_file_min_bytes <= 0
            or self.large_file_max_workers <= 0
            or self.large_file_max_workers >= self.worker_count
        ):
            return False
        if job.kind not in {"file_copy", "local_to_dropbox", "dropbox_to_local"}:
            return False
        raw_size = job.item.get("source_size")
        if raw_size is None:
            raw_size = job.item.get("size")
        try:
            size_bytes = int(raw_size or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        return size_bytes >= self.large_file_min_bytes

    def _pop_next_large_waiter_locked(self, pool: _SyncBackendPool) -> SyncJob | None:
        while pool.large_waiters:
            candidate = heapq.heappop(pool.large_waiters)
            group = self._groups.get(candidate.op_id)
            if group is None or group.cancelled:
                continue
            return candidate
        return None

    def _worker(self, pool: _SyncBackendPool) -> None:
        while True:
            job = pool.queue.get()
            try:
                if isinstance(job, SyncShutdownJob):
                    return
                if not isinstance(job, SyncJob):
                    return
                self._run_job(job, pool)
            finally:
                pool.queue.task_done()

    def _pending_or_failed_ancestor_locked(
        self,
        job: SyncJob,
        group: SyncGroup,
    ) -> tuple[tuple[str, str] | None, str | None]:
        if job.kind != "file_copy":
            return None, None
        dest_bid = str(job.item.get("dest_backend") or "")
        if not dest_bid or not job.parent_rel:
            return None, None
        segments = logical_segments(job.parent_rel)
        for index in range(1, len(segments) + 1):
            prefix = canonical_path(segments[:index])
            key = (dest_bid, prefix)
            if key in group.dir_pending:
                return key, None
            dir_err = group.dir_errors.get(key)
            if dir_err:
                return None, f"Parent folder creation failed for {prefix!r}: {dir_err}"
        return None, None

    def _run_job(self, job: SyncJob, pool: _SyncBackendPool | None = None) -> None:
        cancel_token = RcloneCancelToken()
        ancestor_error: str | None = None
        acquired_large_slot = False
        with self._lock:
            group = self._groups.get(job.op_id)
            if group is None or group.cancelled:
                return
            pending_key, ancestor_error = self._pending_or_failed_ancestor_locked(job, group)
            if pending_key is not None:
                # Non-blocking deferral: release this worker thread immediately and
                # re-enqueue the file job when its ancestor dir_copy resolves.
                group.dir_waiters.setdefault(pending_key, []).append(job)
                return
            if pool is not None and self._is_large_file_job(job):
                if pool.large_running >= self.large_file_max_workers:
                    # Non-blocking deferral: keep free workers available for small files
                    # while capping concurrent large-file transfers per backend pool.
                    heapq.heappush(pool.large_waiters, job)
                    return
                pool.large_running += 1
                acquired_large_slot = True
            group.running += 1
            group.active_tokens.add(cancel_token)
            update_fields: dict[str, Any] = {
                "message": job.message,
                "command": job.command,
                "percent": int(group.completed / group.total * 100) if group.total else 100,
                "current": self._current_progress(group),
                "total": group.total,
                "errors": list(group.errors),
            }
            if group.targets:
                update_fields["targets"] = group.targets_snapshot()
            syncstate.update(job.op_id, **update_fields)
        error_message: str | None = None
        retry_job: SyncJob | None = None
        retry_delay = 0.0
        was_cancelled = False
        try:
            if ancestor_error is not None:
                raise BrowserError(HTTPStatus.BAD_GATEWAY, ancestor_error)
            rclone = getattr(self.app, "rclone", None)
            context_factory = getattr(rclone, "progress_context", None)
            context = (
                context_factory(lambda: self._progress_text(job.op_id))
                if context_factory is not None
                else nullcontext()
            )
            fc = getattr(self.app, "folder_cache", None)
            pause_bg_fn = getattr(fc, "pause_background_for_foreground_io", None) if fc is not None else None
            involved_bids = self._involved_backend_ids(job)
            if callable(pause_bg_fn):
                try:
                    pause_bg = pause_bg_fn(reason="sync", backend_ids=involved_bids or None)
                except TypeError:
                    pause_bg = pause_bg_fn(reason="sync")
            else:
                pause_bg = nullcontext()
            with pause_bg, context:
                self._execute_job_operation(job, cancel_token=cancel_token)
        except RcloneCancelled:
            was_cancelled = True
        except Exception as exc:
            dest_bid = str(job.item.get("dest_backend") or "")
            is_multi = group.batch or len(group.targets) > 1
            if (group.batch or job.kind in {"file_copy", "dir_copy"}) and self._should_retry_throttled_job(job, exc):
                retry_delay = self._retry_delay_for_attempt(job.attempt)
                if retry_delay > 0:
                    retry_job = self._clone_job_for_retry(job)
                else:
                    prefix = f"[{dest_bid}] " if dest_bid else ""
                    error_message = f"{prefix}{job.item['path']}: {exc}" if is_multi else str(exc)
            elif is_multi:
                prefix = f"[{dest_bid}] " if dest_bid else ""
                error_message = f"{prefix}{job.item['path']}: {exc}"
            else:
                error_message = str(exc)
        finally:
            if acquired_large_slot and pool is not None:
                next_large: SyncJob | None = None
                with self._lock:
                    pool.large_running = max(0, pool.large_running - 1)
                    if not self._shutdown and pool.large_running < self.large_file_max_workers:
                        next_large = self._pop_next_large_waiter_locked(pool)
                if next_large is not None:
                    self._enqueue_job(next_large)

        # Resolve destination canonical path outside self._lock so Path.resolve()
        # never holds the SyncJobManager lock across filesystem I/O.
        dest_bid_outer = str(job.item.get("dest_backend") or "")
        dest_rel_outer: str | None = None
        dest_parent_outer: str | None = None
        if dest_bid_outer:
            dest_target_str = str(job.item.get("dest_target") or "")
            registry = getattr(self.app, "backend_registry", None)
            if dest_target_str and registry is not None:
                try:
                    dest_adapter = registry.get(dest_bid_outer)
                    if dest_adapter.is_local:
                        rel_parts = Path(dest_target_str).resolve().relative_to(dest_adapter.root_path.resolve()).parts
                        dest_rel_outer = canonical_path(rel_parts) if rel_parts else ""
                    else:
                        dest_rel_outer = canonical_from_remote_path(dest_adapter.root, dest_target_str)
                except Exception:
                    dest_rel_outer = None
            if dest_rel_outer:
                try:
                    dest_parent_outer = parent_canonical_path(dest_rel_outer)
                except Exception:
                    dest_parent_outer = None

        finalize: tuple[SyncGroup, list[str], set[tuple[str, str]], bool] | None = None
        released_waiters: list[SyncJob] = []
        with self._lock:
            group = self._groups.get(job.op_id)
            if group is None:
                return
            group.active_tokens.discard(cancel_token)
            group.running = max(0, group.running - 1)
            dest_bid = dest_bid_outer
            if group.cancelled:
                was_cancelled = True
                retry_job = None

            # Record touched parents even on cancel/partial failure so cache invalidation stays accurate.
            if job.parent_rel or job.parent_rel == "":
                group.touched_parents.add(job.parent_rel)
                if dest_bid:
                    group.touched_targets.add((dest_bid, job.parent_rel))
            # Also record the bound destination parent/dir path when destination casing or
            # Windows-compat translation differs from source item['path'] (e.g. local 'notes' -> remote 'Notes',
            # or remote 'Show: 1' -> local 'Show_ 1').
            dest_rel = dest_rel_outer
            dest_parent = dest_parent_outer
            if dest_bid and dest_rel and dest_parent is not None:
                group.touched_parents.add(dest_parent)
                group.touched_targets.add((dest_bid, dest_parent))
                if job.kind in {"local_dir_to_dropbox", "dropbox_dir_to_local", "dir_copy"}:
                    group.touched_parents.add(dest_rel)
                    group.touched_targets.add((dest_bid, dest_rel))
            if job.kind in {"local_dir_to_dropbox", "dropbox_dir_to_local", "dir_copy"}:
                dir_path = str(job.item.get("path") or "")
                group.touched_parents.add(dir_path)
                if dest_bid:
                    group.touched_targets.add((dest_bid, dir_path))
                    if retry_job is None:
                        key = (dest_bid, dir_path)
                        group.dir_pending.discard(key)
                        if error_message is not None:
                            group.dir_errors[key] = error_message
                        waiters = group.dir_waiters.pop(key, [])
                        if not group.cancelled:
                            released_waiters.extend(waiters)

            effective_dest_bid = dest_bid or (
                "dropbox" if job.kind in {"local_to_dropbox", "local_dir_to_dropbox"} else ""
            )
            effective_parent = dest_parent if dest_parent is not None else job.parent_rel
            if effective_dest_bid and effective_parent is not None:
                if error_message is not None or was_cancelled:
                    group.uncertain_targets.add((effective_dest_bid, effective_parent))
                elif retry_job is None:
                    post_item = self._build_post_write_listing_item(job, dest_rel=dest_rel)
                    if post_item is not None:
                        group.synced_item_updates.setdefault(
                            (effective_dest_bid, effective_parent), []
                        ).append(post_item)

            if retry_job is not None:
                group.pending_retries += 1
            elif not was_cancelled:
                group.completed += 1
                if error_message is not None:
                    group.errors.append(error_message)
                if dest_bid and dest_bid in group.targets:
                    tp = group.targets[dest_bid]
                    tp.completed += 1
                    if error_message is not None:
                        tp.failed += 1
                        tp.errors.append(error_message)
                    else:
                        tp.succeeded += 1

            if group.cancelled:
                if group.running == 0 and group.pending_retries == 0:
                    finalize = (
                        group,
                        sorted(group.touched_parents, key=str.casefold),
                        set(group.touched_targets),
                        True,
                    )
                    self._groups.pop(job.op_id, None)
            elif self._group_is_complete(group):
                finalize = (
                    group,
                    sorted(group.touched_parents, key=str.casefold),
                    set(group.touched_targets),
                    False,
                )
                self._groups.pop(job.op_id, None)
            elif retry_job is not None:
                retry_target_label = "Dropbox" if retry_job.kind == "local_to_dropbox" else "remote"
                retry_fields: dict[str, Any] = {
                    "message": f"Retrying throttled {retry_target_label} writes ({group.pending_retries} pending)",
                    "command": f"{retry_job.command} (retry {retry_job.attempt}/{self._max_throttle_attempts()} in {retry_delay:.2f}s)",
                    "percent": int(group.completed / group.total * 100),
                    "current": self._current_progress(group),
                    "total": group.total,
                    "errors": list(group.errors),
                }
                if group.targets:
                    retry_fields["targets"] = group.targets_snapshot()
                syncstate.update(job.op_id, **retry_fields)
            else:
                prog_fields: dict[str, Any] = {
                    "percent": int(group.completed / group.total * 100),
                    "current": self._current_progress(group),
                    "total": group.total,
                    "errors": list(group.errors),
                }
                if group.targets:
                    prog_fields["targets"] = group.targets_snapshot()
                syncstate.update(job.op_id, **prog_fields)

        for waiter in released_waiters:
            self._enqueue_job(waiter)
        if retry_job is not None:
            self._schedule_retry(retry_job, retry_delay)
        if finalize is not None:
            group, parents, targets, cancelled = finalize
            patchable_items = (
                {
                    k: list(v)
                    for k, v in group.synced_item_updates.items()
                    if k not in group.uncertain_targets
                }
                if not cancelled
                else None
            )
            self._invalidate_after_group(parents, targets, synced_items=patchable_items)
            if group.targets:
                syncstate.update(job.op_id, targets=group.targets_snapshot(), errors=list(group.errors))
            if cancelled:
                syncstate.cancel(job.op_id, "Sync cancelled")
            elif group.errors:
                if group.batch or len(group.targets) > 1:
                    syncstate.update(job.op_id, errors=list(group.errors))
                    syncstate.complete(
                        job.op_id,
                        f"{'Batch' if group.batch else 'Sync'} complete with {len(group.errors)} error(s)",
                    )
                else:
                    syncstate.fail(job.op_id, group.errors[0])
            else:
                syncstate.complete(job.op_id, group.success_message)

    @staticmethod
    def _build_post_write_listing_item(job: SyncJob, *, dest_rel: str | None = None) -> dict[str, Any] | None:
        captured = job.item.get("_post_write_listing_item")
        if isinstance(captured, dict) and captured.get("Name"):
            return dict(captured)
        rel_path = dest_rel or str(job.item.get("path") or "")
        if not rel_path:
            return None
        name = canonical_basename(rel_path)
        if not name:
            return None
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if job.kind in {"dir_copy", "local_dir_to_dropbox"}:
            return {
                "Name": name,
                "Path": name,
                "Size": 0,
                "IsDir": True,
                "ModTime": now_iso,
            }
        if job.kind in {"file_copy", "local_to_dropbox"}:
            size_val = job.item.get("source_size", job.item.get("size"))
            if size_val is None:
                return None
            try:
                size_int = int(size_val)
            except (TypeError, ValueError):
                return None
            return {
                "Name": name,
                "Path": name,
                "Size": size_int,
                "IsDir": False,
                "ModTime": str(job.item.get("source_mtime") or now_iso),
            }
        return None

    def _invalidate_after_group(
        self,
        parents: list[str],
        targets: set[tuple[str, str]],
        *,
        synced_items: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    ) -> None:
        if targets and callable(getattr(self.app, "invalidate_sync_targets", None)):
            try:
                self.app.invalidate_sync_targets(targets, synced_items=synced_items)
            except TypeError:
                self.app.invalidate_sync_targets(targets)
        elif parents and callable(getattr(self.app, "invalidate_sync_parents", None)):
            self.app.invalidate_sync_parents(parents)

    def _progress_text(self, op_id: str) -> str:
        with self._lock:
            group = self._groups.get(op_id)
            if group is None:
                op = syncstate.get(op_id) or {}
                return f"{int(op.get('current') or 0)}/{int(op.get('total') or 0)}]"
            current = self._current_progress(group)
            return f"{current}/{group.total}]"

    def _current_progress(self, group: SyncGroup) -> int:
        return min(group.total, group.completed + group.running + group.pending_retries)

    def _group_is_complete(self, group: SyncGroup) -> bool:
        return group.completed >= group.total and group.running == 0 and group.pending_retries == 0

    def _should_retry_throttled_job(self, job: SyncJob, exc: Exception) -> bool:
        return (
            _is_remote_write_job(job)
            and is_retryable_provider_throttle_error(exc)
            and job.attempt < self._max_throttle_attempts()
        )

    def _retry_delay_for_attempt(self, attempt: int) -> float:
        delays = self.throttle_retry_delays or ()
        if not delays:
            return 0.0
        index = min(max(0, attempt - 1), len(delays) - 1)
        return float(delays[index])

    def _max_throttle_attempts(self) -> int:
        return max(1, len(self.throttle_retry_delays) + 1)

    def _clone_job_for_retry(self, job: SyncJob) -> SyncJob:
        with self._lock:
            self._submit_order += 1
            submit_order = self._submit_order
        return SyncJob(
            priority_rank=job.priority_rank,
            phase_rank=job.phase_rank,
            depth_rank=job.depth_rank,
            submit_order=submit_order,
            op_id=job.op_id,
            kind=job.kind,
            item=job.item,
            message=job.message,
            command=job.command,
            parent_rel=job.parent_rel,
            attempt=job.attempt + 1,
        )

    def _schedule_retry(self, job: SyncJob, delay: float) -> None:
        timer = threading.Timer(delay, self._enqueue_retry_job, args=(job,))
        timer.daemon = True
        with self._lock:
            group = self._groups.get(job.op_id)
            if self._shutdown or group is None or group.cancelled:
                return
            self._retry_timers.add(timer)
            group.retry_timers.add(timer)
        timer.start()

    def _enqueue_retry_job(self, job: SyncJob) -> None:
        with self._lock:
            self._retry_timers = {timer for timer in self._retry_timers if timer.is_alive()}
            group = self._groups.get(job.op_id)
            if group is None or group.cancelled or self._shutdown:
                return
            group.retry_timers = {timer for timer in group.retry_timers if timer.is_alive()}
            group.pending_retries = max(0, group.pending_retries - 1)
        self._enqueue_job(job)

    @staticmethod
    def _supported_executor_kwargs(func: Any) -> tuple[set[str], bool]:
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError):
            return set(), False
        names = set(sig.parameters.keys())
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        return names, has_var_kw

    def _execute_job_operation(self, job: SyncJob, *, cancel_token: RcloneCancelToken | None = None) -> None:
        if job.kind != "local_dir_to_dropbox":
            executor = self.app.execute_sync_operation
            names, has_var_kw = self._supported_executor_kwargs(executor)
            kwargs: dict[str, Any] = {}
            if "attempt" in names or has_var_kw:
                kwargs["attempt"] = job.attempt
            if "cancel_token" in names or has_var_kw:
                kwargs["cancel_token"] = cancel_token
            if "ensure_remote_mkdir" in names or has_var_kw:
                kwargs["ensure_remote_mkdir"] = (
                    lambda bid, target, cancel_token=None, before_attempt=None, extra_args=(): self._ensure_remote_mkdir_once(
                        job.op_id,
                        target,
                        backend_id=bid,
                        cancel_token=cancel_token,
                        before_attempt=before_attempt,
                        extra_args=extra_args,
                    )
                )
            if "ancestor_cache" in names or has_var_kw:
                with self._lock:
                    group = self._groups.get(job.op_id)
                    if group is not None and group.batch:
                        kwargs["ancestor_cache"] = (group.ancestor_cache, group.ancestor_cache_lock)
            executor(job.kind, job.item, **kwargs)
            return

        rel_path = str(job.item.get("path") or "")
        local_path = Path(job.item["local_path"])
        verifier = getattr(self.app, "verify_execution_local_path", None)
        if callable(verifier):
            local_path = verifier(local_path, rel_path)
        if local_path.is_symlink() or not local_path.is_dir():
            raise BrowserError(HTTPStatus.NOT_FOUND, "Local folder not found.")
        segments = logical_segments(rel_path) if rel_path else []
        for index in range(1, len(segments) + 1):
            prefix = canonical_path(segments[:index])
            self._ensure_remote_mkdir_once(
                job.op_id,
                remote_target(self.app.remote, prefix),
                backend_id="dropbox",
                cancel_token=cancel_token,
            )

    def _global_mkdir_lock_for(self, key: tuple[str, str]) -> threading.Lock:
        with self._global_mkdir_lock:
            lock = self._global_mkdir_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._global_mkdir_locks[key] = lock
            return lock

    def _remote_mkdir_parent_rel(self, backend_id: str, target: str) -> str | None:
        root = ""
        registry = getattr(self.app, "backend_registry", None)
        if registry is not None and registry.has(backend_id):
            adapter = registry.get(backend_id)
            root = str(getattr(adapter, "root", "") or "")
        elif backend_id == "dropbox":
            root = str(getattr(self.app, "remote", "") or "")
        if not root:
            return None
        prefix = root if root.endswith(":") else (root.rstrip("/") + "/")
        if not target.startswith(prefix):
            return None
        dir_rel = target[len(prefix):].strip("/")
        if not dir_rel:
            return None
        return parent_canonical_path(dir_rel)

    def _ensure_remote_mkdir_once(
        self,
        op_id: str,
        target: str,
        *,
        backend_id: str = "dropbox",
        cancel_token: RcloneCancelToken | None = None,
        before_attempt: Any = None,
        extra_args: tuple[str, ...] | list[str] = (),
    ) -> None:
        key = (backend_id, target)
        owner = False
        with self._lock:
            group = self._groups.get(op_id)
            if group is None:
                return
            state = group.remote_mkdirs.get(key)
            if state is None:
                state = RemoteMkdirState()
                group.remote_mkdirs[key] = state
                owner = True

        if owner:
            global_lock = self._global_mkdir_lock_for(key)
            failed = False
            try:
                with global_lock:
                    if cancel_token is not None and cancel_token.cancelled:
                        raise RcloneCancelled()
                    mkdir_fn = self.app.rclone.mkdir
                    names, has_var_kw = self._supported_executor_kwargs(mkdir_fn)
                    kwargs: dict[str, Any] = {}
                    if "cancel_token" in names or has_var_kw:
                        kwargs["cancel_token"] = cancel_token
                    if "before_attempt" in names or has_var_kw:
                        kwargs["before_attempt"] = before_attempt
                    elif callable(before_attempt):
                        before_attempt()
                    if extra_args and ("extra_args" in names or has_var_kw):
                        kwargs["extra_args"] = extra_args
                    mkdir_fn(target, **kwargs)
                    dir_parent_rel = self._remote_mkdir_parent_rel(backend_id, target)
                    if dir_parent_rel is not None:
                        with self._lock:
                            group = self._groups.get(op_id)
                            if group is not None:
                                group.touched_targets.add((backend_id, dir_parent_rel))
                                group.uncertain_targets.add((backend_id, dir_parent_rel))
            except Exception as exc:
                failed = True
                state.error = exc
                raise
            finally:
                if failed:
                    with self._lock:
                        group = self._groups.get(op_id)
                        if group is not None and group.remote_mkdirs.get(key) is state:
                            group.remote_mkdirs.pop(key, None)
                state.event.set()
            return

        state.event.wait()
        if state.error is not None:
            raise state.error
