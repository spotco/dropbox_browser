"""Disk-backed cache for Dropbox folder listings (rclone lsjson output).

Cache files live in Cache/ListingCache/<sha256(remote_path)>.json.
TTL is enforced strictly — an expired entry is treated as a miss.
The cache is invalidated immediately after operations that can change a folder.

Separately, the manager keeps a small in-memory "last good" copy of each
recently seen listing.  It survives invalidation and TTL expiry so a page load
whose live ``rclone lsjson`` fails (for example Dropbox throttling right after
an upload) can show the previous listing marked as stale instead of nothing.
It is never returned by ``get()`` and never treated as fresh.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import OrderedDict
from pathlib import Path

from .cacheio import write_json_atomic
from .config import PROJECT_ROOT
from . import workertrace

CACHE_DIR = PROJECT_ROOT / "Cache" / "ListingCache"
LAST_GOOD_LIMIT = 256
_MAX_INVALIDATION_ENTRIES = 2048
_MAX_TREE_INVALIDATION_ENTRIES = 256


def _same_or_child_path(path: str, root: str) -> bool:
    root = root.rstrip("/")
    if path == root:
        return True
    if root.endswith(":"):
        return path.startswith(root)
    return path.startswith(root + "/")


class ListingCacheManager:
    def __init__(self, ttl_seconds: float = 1800, last_good_limit: int = LAST_GOOD_LIMIT):
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._invalidation_seq: int = 0
        self._evicted_invalidation_seq: int = 0
        self._evicted_invalidated_at: float | None = None
        self._path_invalidated_seq: OrderedDict[str, int] = OrderedDict()
        self._tree_invalidated_seq: OrderedDict[str, int] = OrderedDict()
        self._path_invalidated_at: OrderedDict[str, float] = OrderedDict()
        self._tree_invalidations: OrderedDict[str, float] = OrderedDict()
        self._last_good_limit = max(0, int(last_good_limit))
        self._last_good_lock = threading.Lock()
        # remote_path -> (items, cached_at); most recently used last.
        self._last_good: OrderedDict[str, tuple[list[dict], float]] = OrderedDict()
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

    def _generation_locked(self, remote_path: str) -> int:
        gen = max(self._evicted_invalidation_seq, self._path_invalidated_seq.get(remote_path, 0))
        for root, seq in self._tree_invalidated_seq.items():
            if _same_or_child_path(remote_path, root) and seq > gen:
                gen = seq
        return gen

    def _bound_invalidations_locked(self) -> None:
        while len(self._path_invalidated_seq) > _MAX_INVALIDATION_ENTRIES:
            old_path, old_seq = self._path_invalidated_seq.popitem(last=False)
            self._evicted_invalidation_seq = max(self._evicted_invalidation_seq, old_seq)
            old_at = self._path_invalidated_at.pop(old_path, None)
            if old_at is not None:
                self._evicted_invalidated_at = (
                    old_at if self._evicted_invalidated_at is None else max(self._evicted_invalidated_at, old_at)
                )
        while len(self._tree_invalidated_seq) > _MAX_TREE_INVALIDATION_ENTRIES:
            old_root, old_seq = self._tree_invalidated_seq.popitem(last=False)
            self._evicted_invalidation_seq = max(self._evicted_invalidation_seq, old_seq)
            old_at = self._tree_invalidations.pop(old_root, None)
            if old_at is not None:
                self._evicted_invalidated_at = (
                    old_at if self._evicted_invalidated_at is None else max(self._evicted_invalidated_at, old_at)
                )

    def generation(self, remote_path: str) -> int:
        """Return the current invalidation generation for one folder path."""
        with self._lock:
            return self._generation_locked(remote_path)

    def _remember_last_good(self, remote_path: str, items: object, cached_at: float) -> None:
        if self._last_good_limit <= 0 or not isinstance(items, list):
            return
        with self._last_good_lock:
            previous = self._last_good.get(remote_path)
            if previous is not None and previous[1] > cached_at:
                self._last_good.move_to_end(remote_path)
                return
            self._last_good[remote_path] = (items, cached_at)
            self._last_good.move_to_end(remote_path)
            while len(self._last_good) > self._last_good_limit:
                self._last_good.popitem(last=False)

    def _remember_last_good_from_disk(self, remote_path: str) -> None:
        try:
            data = json.loads(self._cache_path(remote_path).read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(data, dict) and data.get("remote_path", remote_path) == remote_path:
            self._remember_last_good(remote_path, data.get("items"), float(data.get("cached_at", 0) or 0))

    def get_last_good(self, remote_path: str) -> tuple[list[dict], float] | None:
        """Return ``(items, cached_at)`` of the last successful listing, if known.

        This ignores TTL and invalidation on purpose: it is only for showing a
        clearly-labelled stale fallback when a live listing fails.
        """
        with self._last_good_lock:
            entry = self._last_good.get(remote_path)
        if entry is None:
            p = self._cache_path(remote_path)
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list) or data.get("remote_path", remote_path) != remote_path:
                return None
            entry = (items, float(data.get("cached_at", 0) or 0))
        items, cached_at = entry
        return [dict(item) if isinstance(item, dict) else item for item in items], cached_at

    def _cache_path(self, remote_path: str) -> Path:
        key = hashlib.sha256(remote_path.encode()).hexdigest()
        return CACHE_DIR / f"{key}.json"

    def get(self, remote_path: str) -> list[dict] | None:
        """Return cached lsjson items, or None if missing or expired."""
        started = time.perf_counter()
        p = self._cache_path(remote_path)
        if not p.exists():
            return None
        result: list[dict] | None = None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            invalidated_at = self._invalidated_at(remote_path)
            if invalidated_at is not None and data.get("cached_at", 0) <= invalidated_at:
                return None
            if time.time() - data.get("cached_at", 0) > self.ttl_seconds:
                return None
            result = data["items"]
            self._remember_last_good(remote_path, result, float(data.get("cached_at", 0) or 0))
            return result
        except Exception:
            return None
        finally:
            elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            if elapsed_ms >= workertrace.SLOW_OPERATION_THRESHOLD_MS:
                file_size = None
                try:
                    file_size = p.stat().st_size
                except OSError:
                    file_size = None
                workertrace.record_diagnostic(
                    "slow_listing_cache_read",
                    remote_path=remote_path,
                    cache_path=str(p),
                    elapsed_ms=elapsed_ms,
                    hit=result is not None,
                    file_size=file_size,
                )

    def set(
        self,
        remote_path: str,
        items: list[dict],
        *,
        expected_generation: int | None = None,
    ) -> bool:
        """Write items to cache atomically if ``expected_generation`` is still current.

        Returns True when stored (or kept usable after a non-fatal disk write
        failure) and False when rejected because the path or an ancestor was
        invalidated while the listing was in flight.
        """
        with self._lock:
            if expected_generation is not None and self._generation_locked(remote_path) != expected_generation:
                return False
            cached_at = time.time()
            invalidated_at = self._invalidated_at_locked(remote_path)
            if invalidated_at is not None and cached_at <= invalidated_at:
                cached_at = math.nextafter(invalidated_at, math.inf)
            data = {"remote_path": remote_path, "items": items, "cached_at": cached_at}
            try:
                write_json_atomic(self._cache_path(remote_path), data)
            except OSError as exc:
                workertrace.append(
                    "listing_cache_write_failed",
                    remote_path=remote_path,
                    error=str(exc)[:500],
                )
        self._remember_last_good(remote_path, items, cached_at)
        return True

    def invalidate(self, remote_path: str) -> None:
        """Delete the cached listing after an operation changes a folder."""
        with self._lock:
            self._invalidation_seq += 1
            self._path_invalidated_seq[remote_path] = self._invalidation_seq
            self._path_invalidated_seq.move_to_end(remote_path)
            self._path_invalidated_at[remote_path] = time.time()
            self._path_invalidated_at.move_to_end(remote_path)
            self._bound_invalidations_locked()
            self._remember_last_good_from_disk(remote_path)
            try:
                self._cache_path(remote_path).unlink(missing_ok=True)
            except Exception:
                pass

    def invalidate_tree(self, remote_path: str) -> list[str]:
        """Invalidate cached listings for a folder and known descendants."""
        invalidated_at = time.time()
        root_key = remote_path.rstrip("/")
        with self._lock:
            self._invalidation_seq += 1
            self._tree_invalidated_seq[root_key] = self._invalidation_seq
            self._tree_invalidated_seq.move_to_end(root_key)
            self._tree_invalidations[root_key] = invalidated_at
            self._tree_invalidations.move_to_end(root_key)
            self._path_invalidated_seq[remote_path] = self._invalidation_seq
            self._path_invalidated_seq.move_to_end(remote_path)
            self._path_invalidated_at[remote_path] = invalidated_at
            self._path_invalidated_at.move_to_end(remote_path)
            self._bound_invalidations_locked()
            self._remember_last_good_from_disk(remote_path)
            try:
                self._cache_path(remote_path).unlink(missing_ok=True)
            except Exception:
                pass
        self._start_tree_cleanup(remote_path, invalidated_at)
        return [remote_path]

    def _invalidated_at(self, remote_path: str) -> float | None:
        with self._lock:
            return self._invalidated_at_locked(remote_path)

    def _invalidated_at_locked(self, remote_path: str) -> float | None:
        invalidated_at = self._evicted_invalidated_at
        path_cutoff = self._path_invalidated_at.get(remote_path)
        if path_cutoff is not None:
            invalidated_at = path_cutoff if invalidated_at is None else max(invalidated_at, path_cutoff)
        tree_cutoff = self._tree_invalidated_at_locked(remote_path)
        if tree_cutoff is not None:
            invalidated_at = tree_cutoff if invalidated_at is None else max(invalidated_at, tree_cutoff)
        return invalidated_at

    def _tree_invalidated_at(self, remote_path: str) -> float | None:
        with self._lock:
            return self._tree_invalidated_at_locked(remote_path)

    def _tree_invalidated_at_locked(self, remote_path: str) -> float | None:
        invalidated_at: float | None = None
        for root, cutoff in self._tree_invalidations.items():
            if _same_or_child_path(remote_path, root):
                invalidated_at = cutoff if invalidated_at is None else max(invalidated_at, cutoff)
        return invalidated_at

    def _start_tree_cleanup(self, remote_path: str, invalidated_at: float) -> None:
        thread = threading.Thread(
            target=self._cleanup_tree,
            args=(remote_path, invalidated_at),
            daemon=True,
            name="listing-cache-cleanup",
        )
        thread.start()

    def _cleanup_tree(self, remote_path: str, invalidated_at: float) -> None:
        # Hold the same lock as set() while inspecting and deleting entries.
        # Otherwise cleanup can read an old record, set() can atomically write a
        # fresh record, and cleanup can then unlink that fresh record by path.
        with self._lock:
            for cache_file in list(CACHE_DIR.glob("*.json")):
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
