"""Disk-backed cache for backend folder listings (rclone lsjson / local snapshots).

Cache files live in Cache/ListingCache/<sha256(schema, namespace, remote_path)>.json.
TTL is enforced strictly — an expired entry is treated as a miss.
The cache is invalidated immediately after operations that can change a folder.

Separately, the manager keeps a small in-memory "last good" copy of each
recently seen listing. It survives invalidation and TTL expiry so a page load
whose live listing fails can show the previous listing marked as stale instead
of nothing. It is never returned by ``get()`` and never treated as fresh.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import OrderedDict
from pathlib import Path

from .cacheio import replace_file_atomic, stage_json_temp_file, write_json_atomic
from .config import PROJECT_ROOT
from .namekeys import filename_compare_key
from . import workertrace

CACHE_DIR = PROJECT_ROOT / "Cache" / "ListingCache"
LISTING_CACHE_SCHEMA_VERSION = 2
LEGACY_NAMESPACE = "legacy"
LAST_GOOD_LIMIT = 256
_MAX_INVALIDATION_ENTRIES = 2048
_MAX_TREE_INVALIDATION_ENTRIES = 256

ScopedListingKey = tuple[str, str]


def _normalize_namespace(namespace: str | None) -> str:
    return namespace if namespace else LEGACY_NAMESPACE


def _same_or_child_path(path: str, root: str) -> bool:
    root = root.rstrip("/")
    if path == root:
        return True
    if root == "":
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
        self._path_invalidated_seq: OrderedDict[ScopedListingKey, int] = OrderedDict()
        self._tree_invalidated_seq: OrderedDict[ScopedListingKey, int] = OrderedDict()
        self._path_invalidated_at: OrderedDict[ScopedListingKey, float] = OrderedDict()
        self._tree_invalidations: OrderedDict[ScopedListingKey, float] = OrderedDict()
        self._unscoped_path_invalidated_at: OrderedDict[str, float] = OrderedDict()
        self._unscoped_path_invalidated_seq: OrderedDict[str, int] = OrderedDict()
        self._last_good_limit = max(0, int(last_good_limit))
        self._last_good_lock = threading.Lock()
        # (namespace, remote_path) -> (items, cached_at); most recently used last.
        self._last_good: OrderedDict[ScopedListingKey, tuple[list[dict], float]] = OrderedDict()
        self._mem_cache_lock = threading.Lock()
        # (namespace, remote_path) -> (items, cached_at, mtime_ns, size_bytes, has_subfolders); bounded LRU.
        self._mem_cache: OrderedDict[ScopedListingKey, tuple[list[dict], float, int, int, bool]] = OrderedDict()
        # (namespace, remote_path) -> (mtime_ns, size_bytes, siblings_by_name); bounded LRU for O(1) file lookups.
        self._siblings_cache: OrderedDict[ScopedListingKey, tuple[int, int, dict[str, list[dict]]]] = OrderedDict()
        # Fixed stripe of per-key write locks to serialize stage_json_temp_file per (ns, remote_path)
        # without blocking reads or writes of other folders on self._lock.
        self._write_stripes: tuple[threading.Lock, ...] = tuple(threading.Lock() for _ in range(64))
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self._load_tree_invalidations()

    @staticmethod
    def _scoped_key(remote_path: str, namespace: str | None = None) -> ScopedListingKey:
        return (_normalize_namespace(namespace), remote_path)

    def _generation_locked(self, remote_path: str, namespace: str | None = None) -> int:
        ns = _normalize_namespace(namespace)
        key = (ns, remote_path)
        gen = max(
            self._evicted_invalidation_seq,
            self._path_invalidated_seq.get(key, 0),
            self._unscoped_path_invalidated_seq.get(remote_path, 0),
        )
        for (tree_ns, root), seq in self._tree_invalidated_seq.items():
            if tree_ns == ns and _same_or_child_path(remote_path, root) and seq > gen:
                gen = seq
        return gen

    def _evict_invalidation_map_locked(self, seq_map: OrderedDict, at_map: OrderedDict, max_size: int) -> None:
        while len(seq_map) > max_size:
            old_key, old_seq = seq_map.popitem(last=False)
            self._evicted_invalidation_seq = max(self._evicted_invalidation_seq, old_seq)
            old_at = at_map.pop(old_key, None)
            if old_at is not None:
                self._evicted_invalidated_at = (
                    old_at if self._evicted_invalidated_at is None else max(self._evicted_invalidated_at, old_at)
                )

    def _bound_invalidations_locked(self) -> None:
        self._evict_invalidation_map_locked(self._path_invalidated_seq, self._path_invalidated_at, _MAX_INVALIDATION_ENTRIES)
        self._evict_invalidation_map_locked(self._tree_invalidated_seq, self._tree_invalidations, _MAX_TREE_INVALIDATION_ENTRIES)

    def generation(self, remote_path: str, *, namespace: str | None = None) -> int:
        """Return the current invalidation generation for one folder path."""
        with self._lock:
            return self._generation_locked(remote_path, namespace)

    def _remember_last_good(
        self,
        remote_path: str,
        items: object,
        cached_at: float,
        *,
        namespace: str | None = None,
    ) -> None:
        if self._last_good_limit <= 0 or not isinstance(items, list):
            return
        key = self._scoped_key(remote_path, namespace)
        with self._last_good_lock:
            previous = self._last_good.get(key)
            if previous is not None and previous[1] > cached_at:
                self._last_good.move_to_end(key)
                return
            self._last_good[key] = (items, cached_at)
            self._last_good.move_to_end(key)
            while len(self._last_good) > self._last_good_limit:
                self._last_good.popitem(last=False)

    def _matches_envelope(self, data: object, remote_path: str, ns: str) -> bool:
        if not isinstance(data, dict):
            return False
        if data.get("schema_version") != LISTING_CACHE_SCHEMA_VERSION:
            return False
        if data.get("namespace") != ns:
            return False
        if data.get("remote_path") != remote_path:
            return False
        return isinstance(data.get("items"), list)

    def _remember_last_good_from_disk(self, remote_path: str, *, namespace: str | None = None) -> None:
        ns = _normalize_namespace(namespace)
        try:
            data = json.loads(self._cache_path(remote_path, namespace=ns).read_text(encoding="utf-8"))
        except Exception:
            return
        if self._matches_envelope(data, remote_path, ns):
            self._remember_last_good(
                remote_path,
                data.get("items"),
                float(data.get("cached_at", 0) or 0),
                namespace=ns,
            )

    def get_last_good(
        self,
        remote_path: str,
        *,
        namespace: str | None = None,
    ) -> tuple[list[dict], float] | None:
        """Return ``(items, cached_at)`` of the last successful listing, if known.

        This ignores TTL and invalidation on purpose: it is only for showing a
        clearly-labelled stale fallback when a live listing fails.
        """
        ns = _normalize_namespace(namespace)
        key = (ns, remote_path)
        with self._last_good_lock:
            entry = self._last_good.get(key)
        if entry is None:
            p = self._cache_path(remote_path, namespace=ns)
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
            if not self._matches_envelope(data, remote_path, ns):
                return None
            entry = (data["items"], float(data.get("cached_at", 0) or 0))
        items, cached_at = entry
        return [dict(item) if isinstance(item, dict) else item for item in items], cached_at

    def get_uninvalidated_stale(
        self,
        remote_path: str,
        *,
        namespace: str | None = None,
    ) -> tuple[list[dict], float] | None:
        """Return ``(items, cached_at)`` for a TTL-expired entry that has NOT been invalidated.

        Used for stale-while-revalidate on very large folders: explicit invalidations
        (e.g. post-sync writes or refresh requests) are strictly respected and return
        ``None``, whereas passive TTL expiry can still be served immediately while a
        background refresh runs.
        """
        ns = _normalize_namespace(namespace)
        key = (ns, remote_path)
        entry: tuple[list[dict], float] | None = None
        with self._mem_cache_lock:
            mem_entry = self._mem_cache.get(key)
        if mem_entry is not None:
            entry = (mem_entry[0], mem_entry[1])
        else:
            with self._last_good_lock:
                lg = self._last_good.get(key)
            if lg is not None:
                entry = lg
            else:
                p = self._cache_path(remote_path, namespace=ns)
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    return None
                if not self._matches_envelope(data, remote_path, ns):
                    return None
                entry = (data["items"], float(data.get("cached_at", 0) or 0))
        items, cached_at = entry
        invalidated_at = self._invalidated_at(remote_path, namespace=ns)
        if invalidated_at is not None and cached_at <= invalidated_at:
            return None
        return [dict(item) if isinstance(item, dict) else item for item in items], cached_at

    def _cache_path(self, remote_path: str, *, namespace: str | None = None) -> Path:
        ns = _normalize_namespace(namespace)
        payload = f"v{LISTING_CACHE_SCHEMA_VERSION}\x00{ns}\x00{remote_path}".encode("utf-8")
        key = hashlib.sha256(payload).hexdigest()
        return CACHE_DIR / f"{key}.json"

    def _remember_mem_cache(
        self,
        key: ScopedListingKey,
        items: list[dict],
        cached_at: float,
        mtime_ns: int,
        size_bytes: int,
    ) -> None:
        has_subfolders = any(isinstance(item, dict) and bool(item.get("IsDir")) for item in items)
        with self._mem_cache_lock:
            self._mem_cache[key] = (items, cached_at, mtime_ns, size_bytes, has_subfolders)
            self._mem_cache.move_to_end(key)
            self._siblings_cache.pop(key, None)
            while len(self._mem_cache) > 32:
                evicted_key, _ = self._mem_cache.popitem(last=False)
                self._siblings_cache.pop(evicted_key, None)

    def _evict_mem_cache(self, remote_path: str | None = None, *, namespace: str | None = None, tree: bool = False) -> None:
        with self._mem_cache_lock:
            if remote_path is None:
                self._mem_cache.clear()
                self._siblings_cache.clear()
                return
            if not tree:
                if namespace is None:
                    for key in [k for k in self._mem_cache if k[1] == remote_path]:
                        self._mem_cache.pop(key, None)
                    for key in [k for k in self._siblings_cache if k[1] == remote_path]:
                        self._siblings_cache.pop(key, None)
                else:
                    scoped = (_normalize_namespace(namespace), remote_path)
                    self._mem_cache.pop(scoped, None)
                    self._siblings_cache.pop(scoped, None)
                return
            ns = _normalize_namespace(namespace) if namespace is not None else None
            for key in [
                k for k in self._mem_cache
                if (ns is None or k[0] == ns) and _same_or_child_path(k[1], remote_path)
            ]:
                self._mem_cache.pop(key, None)
            for key in [
                k for k in self._siblings_cache
                if (ns is None or k[0] == ns) and _same_or_child_path(k[1], remote_path)
            ]:
                self._siblings_cache.pop(key, None)

    def _remember_last_good_before_invalidate(self, remote_path: str, *, namespace: str | None = None) -> None:
        """Preserve the last-good listing without synchronous disk reads when already in memory."""
        if self._last_good_limit <= 0:
            return
        ns = _normalize_namespace(namespace)
        key = (ns, remote_path)
        with self._mem_cache_lock:
            mem_entry = self._mem_cache.get(key)
        if mem_entry is not None:
            self._remember_last_good(remote_path, mem_entry[0], mem_entry[1], namespace=ns)
            return
        with self._last_good_lock:
            if key in self._last_good:
                return
        self._remember_last_good_from_disk(remote_path, namespace=ns)

    def _load_fresh_entry(
        self,
        remote_path: str,
        ns: str,
        *,
        allow_disk_read: bool = True,
        lock_held: bool = False,
        touch_lru: bool = False,
        allow_stale: bool = False,
    ) -> tuple[list[dict], float, int, int, bool] | None:
        """Load and validate a non-invalidated entry from mem-cache or disk.

        Unless ``allow_stale=True``, entries older than ``self.ttl_seconds`` are
        rejected as misses. Explicit invalidations are ALWAYS enforced.
        """
        key = (ns, remote_path)
        p = self._cache_path(remote_path, namespace=ns)
        try:
            st = p.stat()
        except OSError:
            self._evict_mem_cache(remote_path, namespace=ns)
            return None
        mtime_ns = st.st_mtime_ns
        size_bytes = st.st_size
        with self._mem_cache_lock:
            mem_entry = self._mem_cache.get(key)
            if touch_lru and mem_entry is not None:
                self._mem_cache.move_to_end(key)
        loaded_from_disk = False
        if mem_entry is not None and mem_entry[2] == mtime_ns and mem_entry[3] == size_bytes:
            items, cached_at, _, _, has_subfolders = mem_entry
        elif not allow_disk_read:
            return None
        else:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
            if not self._matches_envelope(data, remote_path, ns):
                return None
            items = data["items"]
            cached_at = float(data.get("cached_at", 0) or 0)
            has_subfolders = any(isinstance(item, dict) and bool(item.get("IsDir")) for item in items)
            loaded_from_disk = True
        invalidated_at = (
            self._invalidated_at_locked(remote_path, ns)
            if lock_held
            else self._invalidated_at(remote_path, namespace=ns)
        )
        if invalidated_at is not None and cached_at <= invalidated_at:
            self._evict_mem_cache(remote_path, namespace=ns)
            self._unlink_stale_disk_file(
                p,
                expected_mtime_ns=mtime_ns,
                expected_size=size_bytes,
                lock_held=lock_held,
            )
            return None
        if not allow_stale and time.time() - cached_at > self.ttl_seconds:
            return None
        if loaded_from_disk and not lock_held:
            self._remember_mem_cache(key, items, cached_at, mtime_ns, size_bytes)
            self._remember_last_good(remote_path, items, cached_at, namespace=ns)
        return (items, cached_at, mtime_ns, size_bytes, has_subfolders)

    def get_cache_signature(self, remote_path: str, *, namespace: str | None = None) -> tuple[int, int, float, bool] | None:
        """Fast stat-backed signature (mtime_ns, size_bytes, cached_at, has_subfolders) for a fresh entry, or None."""
        ns = _normalize_namespace(namespace)
        loaded = self._load_fresh_entry(remote_path, ns, allow_disk_read=False)
        if loaded is None:
            return None
        _, cached_at, mtime_ns, size_bytes, has_subfolders = loaded
        return (mtime_ns, size_bytes, cached_at, has_subfolders)

    def known_item_count(self, remote_path: str, *, namespace: str | None = None) -> int | None:
        """Fast in-memory hint of the last known item count for adaptive lsjson timeouts."""
        ns = _normalize_namespace(namespace)
        key = (ns, remote_path)
        with self._mem_cache_lock:
            mem_entry = self._mem_cache.get(key)
        if mem_entry is not None:
            return len(mem_entry[0])
        with self._last_good_lock:
            lg = self._last_good.get(key)
        if lg is not None:
            return len(lg[0])
        return None

    def get_siblings_map(
        self,
        remote_path: str,
        *,
        namespace: str | None = None,
        allow_stale: bool = False,
    ) -> dict[str, list[dict]] | None:
        """Return a cached read-only {name: [item, ...]} map for O(1) lookup, or None on miss.

        When ``allow_stale=True``, passively TTL-expired (but NOT explicitly
        invalidated) entries are accepted — used by read-only thumbnail
        resolution during stale-while-revalidate so thumbnails do not block
        behind slow background folder refreshes.
        """
        ns = _normalize_namespace(namespace)
        key = (ns, remote_path)
        loaded = self._load_fresh_entry(remote_path, ns, allow_disk_read=True, allow_stale=allow_stale)
        if loaded is None:
            return None
        raw_items, _, mtime_ns, size_bytes, _ = loaded
        with self._mem_cache_lock:
            sib_entry = self._siblings_cache.get(key)
            if sib_entry is not None and sib_entry[0] == mtime_ns and sib_entry[1] == size_bytes:
                self._siblings_cache.move_to_end(key)
                return sib_entry[2]

        siblings: dict[str, list[dict]] = {}
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            item_name = item.get("Name") or item.get("Path") or ""
            if not item_name or "/" in item_name or "\\" in item_name:
                continue
            bucket = siblings.get(item_name)
            if bucket is None:
                siblings[item_name] = [item]
            else:
                bucket.append(item)
        with self._mem_cache_lock:
            self._siblings_cache[key] = (mtime_ns, size_bytes, siblings)
            self._siblings_cache.move_to_end(key)
            while len(self._siblings_cache) > 32:
                self._siblings_cache.popitem(last=False)
        return siblings

    def get(self, remote_path: str, *, namespace: str | None = None) -> list[dict] | None:
        """Return cached lsjson items, or None if missing or expired."""
        started = time.perf_counter()
        ns = _normalize_namespace(namespace)
        result: list[dict] | None = None
        file_size: int | None = None
        try:
            loaded = self._load_fresh_entry(remote_path, ns, allow_disk_read=True, touch_lru=True)
            if loaded is None:
                return None
            raw_items, _, _, file_size, _ = loaded
            result = [dict(item) if isinstance(item, dict) else item for item in raw_items]
            return result
        except Exception:
            return None
        finally:
            elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            if elapsed_ms >= workertrace.SLOW_OPERATION_THRESHOLD_MS:
                p = self._cache_path(remote_path, namespace=ns)
                if file_size is None:
                    try:
                        file_size = p.stat().st_size
                    except OSError:
                        file_size = None
                workertrace.record_diagnostic(
                    "slow_listing_cache_read",
                    remote_path=remote_path,
                    namespace=ns,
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
        namespace: str | None = None,
        skip_if_fresh: bool = False,
    ) -> bool:
        """Write items to cache atomically if ``expected_generation`` is still current.

        Returns True when stored (or kept usable after a non-fatal disk write
        failure) and False when rejected because the path or an ancestor was
        invalidated while the listing was in flight.
        """
        ns = _normalize_namespace(namespace)
        with self._lock:
            if expected_generation is not None and self._generation_locked(remote_path, ns) != expected_generation:
                return False
            cached_at = time.time()
            invalidated_at = self._invalidated_at_locked(remote_path, ns)
            if invalidated_at is not None and cached_at <= invalidated_at:
                cached_at = math.nextafter(invalidated_at, math.inf)
        data = {
            "schema_version": LISTING_CACHE_SCHEMA_VERSION,
            "namespace": ns,
            "remote_path": remote_path,
            "items": items,
            "cached_at": cached_at,
        }
        cache_path = self._cache_path(remote_path, namespace=ns)
        stripe = self._write_stripes[hash((ns, remote_path)) % len(self._write_stripes)]
        tmp_path: Path | None = None
        write_error: OSError | None = None
        with stripe:
            with self._lock:
                if expected_generation is not None and self._generation_locked(remote_path, ns) != expected_generation:
                    return False
                if skip_if_fresh:
                    mem_entry = self._mem_cache.get((ns, remote_path))
                    if mem_entry is not None and (time.time() - mem_entry[1]) <= self.ttl_seconds:
                        inv_at = self._invalidated_at_locked(remote_path, ns)
                        if inv_at is None or mem_entry[1] > inv_at:
                            return True
            try:
                # Serialize and write the temp file outside self._lock so large
                # folder writes never stall concurrent reads or invalidations,
                # while the per-key stripe prevents overlapping temp writes to the same path.
                tmp_path = stage_json_temp_file(cache_path, data)
            except OSError as exc:
                write_error = exc

            try:
                with self._lock:
                    if expected_generation is not None and self._generation_locked(remote_path, ns) != expected_generation:
                        return False
                    if write_error is not None:
                        self._evict_mem_cache(remote_path, namespace=ns)
                        workertrace.append(
                            "listing_cache_write_failed",
                            remote_path=remote_path,
                            namespace=ns,
                            error=str(write_error)[:500],
                        )
                    elif tmp_path is not None:
                        try:
                            replace_file_atomic(tmp_path, cache_path)
                            tmp_path = None
                            st = cache_path.stat()
                            self._remember_mem_cache((ns, remote_path), items, cached_at, st.st_mtime_ns, st.st_size)
                        except FileNotFoundError:
                            self._evict_mem_cache(remote_path, namespace=ns)
                        except OSError as exc:
                            self._evict_mem_cache(remote_path, namespace=ns)
                            workertrace.append(
                                "listing_cache_write_failed",
                                remote_path=remote_path,
                                namespace=ns,
                                error=str(exc)[:500],
                            )
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
        self._remember_last_good(remote_path, items, cached_at, namespace=ns)
        return True

    def patch_items(
        self,
        remote_path: str,
        upserts: list[dict],
        *,
        namespace: str | None = None,
        case_sensitive: bool = False,
    ) -> list[dict] | None:
        """Atomically upsert items into an existing valid cached listing in place.

        Returns the updated listing copy on cache hit, or None on cache miss/expiry
        (never fabricates a partial directory listing from scratch).
        """
        if not upserts:
            return None
        ns = _normalize_namespace(namespace)
        key = (ns, remote_path)
        p = self._cache_path(remote_path, namespace=ns)
        with self._lock:
            loaded = self._load_fresh_entry(remote_path, ns, allow_disk_read=True, lock_held=True)
            if loaded is None:
                return None
            existing_items = loaded[0]
            invalidated_at = self._invalidated_at_locked(remote_path, ns)

            updated: list[dict] = [dict(item) if isinstance(item, dict) else item for item in existing_items]
            for new_item in upserts:
                if not isinstance(new_item, dict):
                    continue
                new_name = str(new_item.get("Name") or new_item.get("Path") or "")
                if not new_name:
                    continue
                new_key = new_name if case_sensitive else filename_compare_key(new_name)
                replaced = False
                for idx, old_item in enumerate(updated):
                    if not isinstance(old_item, dict):
                        continue
                    old_name = str(old_item.get("Name") or old_item.get("Path") or "")
                    old_key = old_name if case_sensitive else filename_compare_key(old_name)
                    if old_key == new_key:
                        # Replace outright so stale pre-overwrite provider ID, Hashes,
                        # MimeType, or Unsupported metadata can never survive.
                        updated[idx] = dict(new_item)
                        replaced = True
                        break
                if not replaced:
                    updated.append(dict(new_item))

            cached_at = time.time()
            if invalidated_at is not None and cached_at <= invalidated_at:
                cached_at = math.nextafter(invalidated_at, math.inf)
            data = {
                "schema_version": LISTING_CACHE_SCHEMA_VERSION,
                "namespace": ns,
                "remote_path": remote_path,
                "items": updated,
                "cached_at": cached_at,
            }
            try:
                write_json_atomic(p, data)
                st_new = p.stat()
                self._remember_mem_cache(key, updated, cached_at, st_new.st_mtime_ns, st_new.st_size)
                # Advance generation sequence so any pre-sync in-flight lsjson call
                # holding an older expected_generation cannot overwrite this patched listing.
                self._invalidation_seq += 1
                self._path_invalidated_seq[key] = self._invalidation_seq
                self._path_invalidated_seq.move_to_end(key)
                self._bound_invalidations_locked()
            except OSError as exc:
                self._evict_mem_cache(remote_path, namespace=ns)
                workertrace.append(
                    "listing_cache_write_failed",
                    remote_path=remote_path,
                    namespace=ns,
                    error=str(exc)[:500],
                )
                return None
        self._remember_last_good(remote_path, updated, cached_at, namespace=ns)
        return [dict(item) if isinstance(item, dict) else item for item in updated]

    def invalidate(self, remote_path: str, *, namespace: str | None = None) -> None:
        """Delete the cached listing after an operation changes a folder."""
        ns = _normalize_namespace(namespace)
        key = (ns, remote_path)
        now = time.time()
        with self._lock:
            self._remember_last_good_before_invalidate(remote_path, namespace=ns)
            self._evict_mem_cache(remote_path, namespace=namespace)
            self._invalidation_seq += 1
            self._path_invalidated_seq[key] = self._invalidation_seq
            self._path_invalidated_seq.move_to_end(key)
            self._path_invalidated_at[key] = now
            self._path_invalidated_at.move_to_end(key)
            if namespace is None:
                self._unscoped_path_invalidated_seq[remote_path] = self._invalidation_seq
                self._unscoped_path_invalidated_seq.move_to_end(remote_path)
                self._unscoped_path_invalidated_at[remote_path] = now
                self._unscoped_path_invalidated_at.move_to_end(remote_path)
                self._evict_invalidation_map_locked(
                    self._unscoped_path_invalidated_seq,
                    self._unscoped_path_invalidated_at,
                    _MAX_INVALIDATION_ENTRIES,
                )
            self._bound_invalidations_locked()
            try:
                self._cache_path(remote_path, namespace=ns).unlink(missing_ok=True)
            except Exception:
                pass

    def invalidate_tree(self, remote_path: str, *, namespace: str | None = None) -> list[str]:
        """Invalidate cached listings for a folder and known descendants in ``namespace``."""
        ns = _normalize_namespace(namespace)
        invalidated_at = time.time()
        root_key = (ns, remote_path.rstrip("/"))
        path_key = (ns, remote_path)
        with self._lock:
            self._remember_last_good_before_invalidate(remote_path, namespace=ns)
            self._evict_mem_cache(remote_path, namespace=namespace, tree=True)
            self._invalidation_seq += 1
            self._tree_invalidated_seq[root_key] = self._invalidation_seq
            self._tree_invalidated_seq.move_to_end(root_key)
            self._tree_invalidations[root_key] = invalidated_at
            self._tree_invalidations.move_to_end(root_key)
            self._path_invalidated_seq[path_key] = self._invalidation_seq
            self._path_invalidated_seq.move_to_end(path_key)
            self._path_invalidated_at[path_key] = invalidated_at
            self._path_invalidated_at.move_to_end(path_key)
            self._bound_invalidations_locked()
            try:
                self._cache_path(remote_path, namespace=ns).unlink(missing_ok=True)
            except Exception:
                pass
        # Persist the bounded tree-invalidation cutoffs so stale descendant files on disk
        # are rejected across restarts and lazily unlinked on read — without spawning
        # full-directory *.json scans that thrash the GIL on large ListingCache directories.
        self._persist_tree_invalidations()
        return [remote_path]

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
                    if not isinstance(item, list) or len(item) != 3:
                        continue
                    ns_val, root_val, cutoff = item
                    if not isinstance(cutoff, (int, float)):
                        continue
                    key: ScopedListingKey = (_normalize_namespace(str(ns_val)), str(root_val))
                    self._invalidation_seq += 1
                    self._tree_invalidated_seq[key] = self._invalidation_seq
                    self._tree_invalidated_seq.move_to_end(key)
                    prev = self._tree_invalidations.get(key)
                    self._tree_invalidations[key] = float(cutoff) if prev is None else max(prev, float(cutoff))
                    self._tree_invalidations.move_to_end(key)
                self._bound_invalidations_locked()

    def _persist_tree_invalidations(self) -> None:
        with self._lock:
            payload = {
                "schema_version": 1,
                "evicted": self._evicted_invalidated_at,
                "entries": [
                    [k[0], k[1], float(cutoff)]
                    for k, cutoff in self._tree_invalidations.items()
                ],
            }
        try:
            write_json_atomic(self._tree_invalidations_state_path(), payload)
        except Exception:
            pass

    def _unlink_stale_disk_file(
        self,
        path: Path,
        *,
        expected_mtime_ns: int,
        expected_size: int,
        lock_held: bool,
    ) -> None:
        def _do_unlink() -> None:
            try:
                st = path.stat()
            except OSError:
                return
            if st.st_mtime_ns == expected_mtime_ns and st.st_size == expected_size:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

        if lock_held:
            _do_unlink()
        else:
            with self._lock:
                _do_unlink()

    def _invalidated_at(self, remote_path: str, *, namespace: str | None = None) -> float | None:
        with self._lock:
            return self._invalidated_at_locked(remote_path, _normalize_namespace(namespace))

    def _invalidated_at_locked(self, remote_path: str, ns: str) -> float | None:
        invalidated_at = self._evicted_invalidated_at
        path_cutoff = self._path_invalidated_at.get((ns, remote_path))
        if path_cutoff is not None:
            invalidated_at = path_cutoff if invalidated_at is None else max(invalidated_at, path_cutoff)
        unscoped_cutoff = self._unscoped_path_invalidated_at.get(remote_path)
        if unscoped_cutoff is not None:
            invalidated_at = unscoped_cutoff if invalidated_at is None else max(invalidated_at, unscoped_cutoff)
        tree_cutoff = self._tree_invalidated_at_locked(remote_path, ns)
        if tree_cutoff is not None:
            invalidated_at = tree_cutoff if invalidated_at is None else max(invalidated_at, tree_cutoff)
        return invalidated_at

    def _tree_invalidated_at_locked(self, remote_path: str, ns: str) -> float | None:
        invalidated_at: float | None = None
        for (tree_ns, root), cutoff in self._tree_invalidations.items():
            if tree_ns == ns and _same_or_child_path(remote_path, root):
                invalidated_at = cutoff if invalidated_at is None else max(invalidated_at, cutoff)
        return invalidated_at
