"""Per-backend worker pool and priority-aware I/O gate for FolderCacheManager.

Each registered backend owns an isolated ``BackendWorkerPool`` with its own
priority queue, worker threads, I/O concurrency budget, and foreground
preemption/pause state. A hung or throttled remote (for example Dropbox) can
never starve workers or foreground requests belonging to another backend (for
example Google Drive or Local).
"""
from __future__ import annotations

from contextlib import contextmanager
import threading
import time
from typing import Any, Callable, Iterator

from .priorityqueue import PriorityQueue
from .rclone import RcloneCancelled

# Priority tiers within a backend pool:
# active navigation/direct > active backend recursive > comparison/other.
PRIORITY_TIER_ACTIVE_DIRECT = 0
PRIORITY_TIER_ACTIVE_RECURSIVE = 1
PRIORITY_TIER_COMPARISON = 2


class BackendWorkerPool:
    """Isolated queue, worker threads, and priority-aware I/O budget for one backend."""

    def __init__(self, pool_id: str, worker_limit: int) -> None:
        self.pool_id = pool_id
        self.worker_limit = max(1, int(worker_limit))
        self.queue: PriorityQueue = PriorityQueue()
        self.workers: list[threading.Thread] = []

        # Per-backend active job tracking (protected by FolderCacheManager._lock).
        self.active_job_count: int = 0
        self.peak_active_job_count: int = 0
        self.running_background_jobs: dict[int, Any] = {}

        # Per-backend priority-aware I/O concurrency budget & foreground pause gate.
        # Lock ordering invariant: never acquire FolderCacheManager._lock while
        # holding self._io_cond; always release self._io_cond first.
        self.io_limit: int = self.worker_limit
        self._io_lock = threading.Lock()
        self._io_cond = threading.Condition(self._io_lock)
        self._io_waiters: dict[int, int] = {
            PRIORITY_TIER_ACTIVE_DIRECT: 0,
            PRIORITY_TIER_ACTIVE_RECURSIVE: 0,
            PRIORITY_TIER_COMPARISON: 0,
        }
        self._in_flight_io_count: int = 0
        self._peak_in_flight_io_count: int = 0
        self._active_fg_pause_count: int = 0
        self._fg_pause_until: float = 0.0

    def start(
        self,
        worker_target: Callable[["BackendWorkerPool"], None],
        *,
        on_worker_started: Callable[[threading.Thread], None] | None = None,
    ) -> None:
        for index in range(self.worker_limit):
            thread = threading.Thread(
                target=worker_target,
                args=(self,),
                daemon=True,
                name=f"folder-cache-worker-{self.pool_id}-{index + 1}",
            )
            thread.start()
            self.workers.append(thread)
            if on_worker_started is not None:
                on_worker_started(thread)

    @property
    def in_flight_io_count(self) -> int:
        with self._io_lock:
            return self._in_flight_io_count

    @property
    def peak_in_flight_io_count(self) -> int:
        with self._io_lock:
            return self._peak_in_flight_io_count

    def qsize(self) -> int:
        return self.queue.qsize()

    def put(self, job: Any) -> None:
        self.queue.put(job)

    def get(self) -> Any:
        return self.queue.get()

    def task_done(self) -> None:
        self.queue.task_done()

    def remove_matching(self, predicate: Callable[[Any], bool]) -> list[Any]:
        return self.queue.remove_matching(predicate)

    def notify_all_io(self) -> None:
        with self._io_cond:
            self._io_cond.notify_all()

    def set_io_limit(self, limit: int) -> None:
        with self._io_cond:
            self.io_limit = max(1, int(limit))
            self._io_cond.notify_all()

    def begin_foreground_pause(self) -> None:
        with self._io_cond:
            self._active_fg_pause_count += 1
            self._fg_pause_until = 0.0

    def end_foreground_pause(self, grace_seconds: float) -> None:
        with self._io_cond:
            self._active_fg_pause_count = max(0, self._active_fg_pause_count - 1)
            if self._active_fg_pause_count == 0 and grace_seconds > 0:
                self._fg_pause_until = max(
                    self._fg_pause_until,
                    time.monotonic() + float(grace_seconds),
                )
            self._io_cond.notify_all()

    @contextmanager
    def track_io(
        self,
        *,
        priority: int = PRIORITY_TIER_ACTIVE_DIRECT,
        allow_preempt: bool = True,
        is_shutdown: Callable[[], bool],
        preempt_one: Callable[[], bool],
        foreground_acquire_timeout: float = 5.0,
    ) -> Iterator[None]:
        """Acquire one priority-aware I/O slot for this backend."""
        tier = max(
            PRIORITY_TIER_ACTIVE_DIRECT,
            min(PRIORITY_TIER_COMPARISON, int(priority)),
        )
        fg_deadline = (
            time.monotonic() + max(0.25, float(foreground_acquire_timeout))
            if allow_preempt and tier == PRIORITY_TIER_ACTIVE_DIRECT
            else None
        )
        with self._io_cond:
            self._io_waiters[tier] = self._io_waiters.get(tier, 0) + 1
            try:
                while True:
                    if is_shutdown():
                        raise RcloneCancelled()
                    paused_for_fg = (
                        (tier > PRIORITY_TIER_ACTIVE_DIRECT or not allow_preempt)
                        and (
                            self._active_fg_pause_count > 0
                            or (self._fg_pause_until > 0.0 and time.monotonic() < self._fg_pause_until)
                        )
                    )
                    higher_waiting = any(
                        self._io_waiters.get(p, 0) > 0 for p in range(tier)
                    )
                    if not paused_for_fg and self._in_flight_io_count < self.io_limit and not higher_waiting:
                        self._in_flight_io_count += 1
                        if self._in_flight_io_count > self._peak_in_flight_io_count:
                            self._peak_in_flight_io_count = self._in_flight_io_count
                        break
                    if allow_preempt and tier == PRIORITY_TIER_ACTIVE_DIRECT and self._in_flight_io_count >= self.io_limit:
                        self._io_cond.release()
                        try:
                            preempted = preempt_one()
                        finally:
                            self._io_cond.acquire()
                        if self._in_flight_io_count < self.io_limit:
                            continue
                        if fg_deadline is not None and time.monotonic() >= fg_deadline:
                            # Never permanently wedge foreground navigation behind a hung OS process.
                            self._in_flight_io_count += 1
                            if self._in_flight_io_count > self._peak_in_flight_io_count:
                                self._peak_in_flight_io_count = self._in_flight_io_count
                            break
                        self._io_cond.wait(timeout=0.05 if preempted else 0.1)
                    else:
                        self._io_cond.wait(timeout=0.05 if paused_for_fg else 0.1)
            finally:
                self._io_waiters[tier] = max(0, self._io_waiters.get(tier, 0) - 1)
                self._io_cond.notify_all()
        try:
            yield
        finally:
            with self._io_cond:
                self._in_flight_io_count = max(0, self._in_flight_io_count - 1)
                self._io_cond.notify_all()

    def enqueue_shutdown(self, shutdown_job_factory: Callable[[], Any]) -> None:
        self.notify_all_io()
        for _ in self.workers:
            self.queue.put(shutdown_job_factory())

    def join(self, per_thread_timeout: float) -> None:
        for worker in self.workers:
            worker.join(timeout=per_thread_timeout)
