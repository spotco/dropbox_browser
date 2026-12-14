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
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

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

    def _bound_invalidations_locked(self) -> None:
        while len(self._path_invalidated_seq) > _MAX_INVALIDATION_ENTRIES:
            old_key, old_seq = self._path_invalidated_seq.popitem(last=False)
            self._evicted_invalidation_seq = max(self._evicted_invalidation_seq, old_seq)
            old_at = self._path_invalidated_at.pop(old_key, None)
            if old_at is not None:
                self._evicted_invalidated_at = (
                    old_at if self._evicted_invalidated_at is None else max(self._evicted_invalidated_at, old_at)
                )
        while len(self._tree_invalidated_seq) > _MAX_TREE_INVALIDATION_ENTRIES:
            old_key, old_seq = self._tree_invalidated_seq.popitem(last=False)
            self._evicted_invalidation_seq = max(self._evicted_invalidation_seq, old_seq)
            old_at = self._tree_invalidations.pop(old_key, None)
            if old_at is not None:
                self._evicted_invalidated_at = (
                    old_at if self._evicted_invalidated_at is None else max(self._evicted_invalidated_at, old_at)
                )

    @property
    def invalidation_seq(self) -> int:
        with self._lock:
            return self._invalidation_seq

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

    def get_cache_signature(self, remote_path: str, *, namespace: str | None = None) -> tuple[int, int, float, bool] | None:
        """Fast stat-backed signature (mtime_ns, size_bytes, cached_at, has_subfolders) for a fresh entry, or None."""
        ns = _normalize_namespace(namespace)
        key = (ns, remote_path)
        p = self._cache_path(remote_path, namespace=ns)
        try:
            st = p.stat()
        except OSError:
            self._evict_mem_cache(remote_path, namespace=ns)
            return None
        with self._mem_cache_lock:
            mem_entry = self._mem_cache.get(key)
        if mem_entry is not None and mem_entry[2] == st.st_mtime_ns and mem_entry[3] == st.st_size:
            cached_at = mem_entry[1]
            invalidated_at = self._invalidated_at(remote_path, namespace=ns)
            if invalidated_at is not None and cached_at <= invalidated_at:
                return None
            if time.time() - cached_at > self.ttl_seconds:
                return None
            return (st.st_mtime_ns, st.st_size, cached_at, mem_entry[4])
        return None

    def get_siblings_map(self, remote_path: str, *, namespace: str | None = None) -> dict[str, list[dict]] | None:
        """Return a cached read-only {name: [item, ...]} map for O(1) lookup, or None on miss."""
        ns = _normalize_namespace(namespace)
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
            sib_entry = self._siblings_cache.get(key)
        if mem_entry is not None and mem_entry[2] == mtime_ns and mem_entry[3] == size_bytes:
            cached_at = mem_entry[1]
            invalidated_at = self._invalidated_at(remote_path, namespace=ns)
            if invalidated_at is not None and cached_at <= invalidated_at:
                return None
            if time.time() - cached_at > self.ttl_seconds:
                return None
            if sib_entry is not None and sib_entry[0] == mtime_ns and sib_entry[1] == size_bytes:
                with self._mem_cache_lock:
                    self._siblings_cache.move_to_end(key)
                return sib_entry[2]
            raw_items = mem_entry[0]
        else:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return None
            if not self._matches_envelope(data, remote_path, ns):
                return None
            cached_at = float(data.get("cached_at", 0) or 0)
            invalidated_at = self._invalidated_at(remote_path, namespace=ns)
            if invalidated_at is not None and cached_at <= invalidated_at:
                return None
            if time.time() - cached_at > self.ttl_seconds:
                return None
            raw_items = data["items"]
            self._remember_mem_cache(key, raw_items, cached_at, mtime_ns, size_bytes)
            self._remember_last_good(remote_path, raw_items, cached_at, namespace=ns)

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
        key = (ns, remote_path)
        p = self._cache_path(remote_path, namespace=ns)
        try:
            st = p.stat()
        except OSError:
            self._evict_mem_cache(remote_path, namespace=ns)
            return None
        result: list[dict] | None = None
        try:
            with self._mem_cache_lock:
                mem_entry = self._mem_cache.get(key)
                if mem_entry is not None:
                    self._mem_cache.move_to_end(key)
            if mem_entry is not None:
                mem_items, mem_cached_at, mem_mtime_ns, mem_size = mem_entry[:4]
                if mem_mtime_ns == st.st_mtime_ns and mem_size == st.st_size:
                    invalidated_at = self._invalidated_at(remote_path, namespace=ns)
                    if invalidated_at is not None and mem_cached_at <= invalidated_at:
                        return None
                    if time.time() - mem_cached_at > self.ttl_seconds:
                        return None
                    result = [dict(item) if isinstance(item, dict) else item for item in mem_items]
                    return result
            data = json.loads(p.read_text(encoding="utf-8"))
            if not self._matches_envelope(data, remote_path, ns):
                return None
            cached_at = float(data.get("cached_at", 0) or 0)
            invalidated_at = self._invalidated_at(remote_path, namespace=ns)
            if invalidated_at is not None and cached_at <= invalidated_at:
                return None
            if time.time() - cached_at > self.ttl_seconds:
                return None
            raw_items = data["items"]
            self._remember_mem_cache(key, raw_items, cached_at, st.st_mtime_ns, st.st_size)
            self._remember_last_good(
                remote_path,
                raw_items,
                cached_at,
                namespace=ns,
            )
            result = [dict(item) if isinstance(item, dict) else item for item in raw_items]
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
        tmp_path: Path | None = None
        write_error: OSError | None = None
        try:
            # Serialize and write the temp file outside self._lock so large
            # folder writes never stall concurrent reads or invalidations.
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
            existing_items: list[dict] | None = None
            existing_cached_at: float | None = None
            try:
                st = p.stat()
            except OSError:
                self._evict_mem_cache(remote_path, namespace=ns)
                return None
            with self._mem_cache_lock:
                mem_entry = self._mem_cache.get(key)
            if mem_entry is not None and mem_entry[2] == st.st_mtime_ns and mem_entry[3] == st.st_size:
                existing_items, existing_cached_at = mem_entry[0], mem_entry[1]
            else:
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    return None
                if not self._matches_envelope(raw, remote_path, ns):
                    return None
                existing_items = raw["items"]
                existing_cached_at = float(raw.get("cached_at", 0) or 0)
            if existing_items is None or existing_cached_at is None:
                return None
            invalidated_at = self._invalidated_at_locked(remote_path, ns)
            if invalidated_at is not None and existing_cached_at <= invalidated_at:
                return None
            if time.time() - existing_cached_at > self.ttl_seconds:
                return None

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
                while len(self._unscoped_path_invalidated_seq) > _MAX_INVALIDATION_ENTRIES:
                    old_p, old_s = self._unscoped_path_invalidated_seq.popitem(last=False)
                    self._evicted_invalidation_seq = max(self._evicted_invalidation_seq, old_s)
                    old_t = self._unscoped_path_invalidated_at.pop(old_p, None)
                    if old_t is not None:
                        self._evicted_invalidated_at = (
                            old_t if self._evicted_invalidated_at is None else max(self._evicted_invalidated_at, old_t)
                        )
            self._bound_invalidations_locked()
            self._remember_last_good_from_disk(remote_path, namespace=ns)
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
            self._remember_last_good_from_disk(remote_path, namespace=ns)
            try:
                self._cache_path(remote_path, namespace=ns).unlink(missing_ok=True)
            except Exception:
                pass
        self._start_tree_cleanup(remote_path, invalidated_at, ns)
        return [remote_path]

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

    def _tree_invalidated_at(self, remote_path: str, *, namespace: str | None = None) -> float | None:
        with self._lock:
            return self._tree_invalidated_at_locked(remote_path, _normalize_namespace(namespace))

    def _tree_invalidated_at_locked(self, remote_path: str, ns: str) -> float | None:
        invalidated_at: float | None = None
        for (tree_ns, root), cutoff in self._tree_invalidations.items():
            if tree_ns == ns and _same_or_child_path(remote_path, root):
                invalidated_at = cutoff if invalidated_at is None else max(invalidated_at, cutoff)
        return invalidated_at

    def _start_tree_cleanup(self, remote_path: str, invalidated_at: float, ns: str) -> None:
        thread = threading.Thread(
            target=self._cleanup_tree,
            args=(remote_path, invalidated_at, ns),
            daemon=True,
            name="listing-cache-cleanup",
        )
        thread.start()

    def _cleanup_tree(self, remote_path: str, invalidated_at: float, ns: str) -> None:
        # Pre-filter candidate files outside self._lock so disk scans never stall
        # concurrent get()/set()/invalidate() calls across backends, then re-verify
        # under self._lock immediately before unlinking each matching file.
        for cache_file in list(CACHE_DIR.glob("*.json")):
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict) or data.get("namespace") != ns:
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
                try:
                    fresh_data = json.loads(cache_file.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if (
                    isinstance(fresh_data, dict)
                    and fresh_data.get("namespace") == ns
                    and isinstance(fresh_data.get("remote_path"), str)
                    and _same_or_child_path(fresh_data["remote_path"], remote_path)
                    and fresh_data.get("cached_at", 0) <= invalidated_at
                ):
                    try:
                        cache_file.unlink(missing_ok=True)
                    except Exception:
                        pass
