"""Pre-serialized browse-listing response cache and singleflight coalescer.

Eliminates redundant snapshot construction, replica comparison, row
serialization, JSON encoding, and gzip compression when multiple browser tabs
or retries request the same folder concurrently or back-to-back while the
underlying ListingCache, FolderCache, and local directory state are unchanged.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import os
import threading
from typing import Any, Callable, Generic, TypeVar

from .paths import logical_segments

T = TypeVar("T")

DEFAULT_MAX_RESPONSE_CACHE_ENTRIES = 12


class _InFlightCall(Generic[T]):
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: T | None = None
        self.error: BaseException | None = None


class BrowseListingResponseCache:
    """Thread-safe exact-signature LRU + singleflight coalescer for listing responses."""

    def __init__(self, *, max_entries: int = DEFAULT_MAX_RESPONSE_CACHE_ENTRIES) -> None:
        self._max_entries = max(1, int(max_entries))
        self._cache_lock = threading.Lock()
        self._cache: OrderedDict[tuple[object, ...], tuple[bytes, bytes | None, int]] = OrderedDict()
        self._flight_lock = threading.Lock()
        self._in_flight: dict[tuple[object, ...], _InFlightCall[Any]] = {}

    def build_cache_key(
        self,
        app: Any,
        rel_path: str,
        active_id: str,
        active_only: bool,
        sort_key: str,
        direction: str,
        use_compact: bool,
    ) -> tuple[object, ...] | None:
        """Compute an exact stat/revision signature for the listing response, or None if uncacheable."""
        listing_cache = getattr(app, "listing_cache", None)
        folder_cache = getattr(app, "folder_cache", None)
        if listing_cache is None or folder_cache is None:
            return None
        get_sig = getattr(listing_cache, "get_cache_signature", None)
        if not callable(get_sig):
            return None
        try:
            fc_rev = folder_cache.revision
            lc_seq = listing_cache.invalidation_seq
        except Exception:
            return None

        backend_sigs: list[object] = []
        for adapter in app.backend_registry.backends:
            if not adapter.capabilities.readable:
                continue
            if adapter.is_local:
                local_sig = _local_directory_signature(adapter.root_path, rel_path)
                if local_sig is None:
                    return None
                backend_sigs.append((adapter.backend_id, local_sig))
            else:
                target = adapter.target(rel_path)
                lsig = get_sig(target, namespace=adapter.cache_namespace)
                if adapter.backend_id == active_id and lsig is None:
                    return None
                fc_stat = _folder_cache_file_stat(folder_cache, adapter.backend_id, rel_path)
                backend_sigs.append((adapter.backend_id, lsig, fc_stat))

        return (
            rel_path,
            active_id,
            active_only,
            sort_key,
            direction,
            use_compact,
            fc_rev,
            lc_seq,
            tuple(backend_sigs),
        )

    def get(self, key: tuple[object, ...]) -> tuple[bytes, bytes | None, int] | None:
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is not None:
                self._cache.move_to_end(key)
            return entry

    def put(
        self,
        key: tuple[object, ...],
        raw_body: bytes,
        gzipped_body: bytes | None,
        row_count: int,
    ) -> None:
        with self._cache_lock:
            self._cache[key] = (raw_body, gzipped_body, row_count)
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_entries:
                self._cache.popitem(last=False)

    def clear(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def run_singleflight(
        self,
        flight_key: tuple[object, ...],
        producer: Callable[[], T],
    ) -> tuple[T, bool]:
        """Execute ``producer`` once per concurrent ``flight_key``.

        Returns ``(result, coalesced)`` where ``coalesced`` is True when the
        caller shared an already-running in-flight call instead of invoking
        ``producer`` itself.
        """
        with self._flight_lock:
            existing = self._in_flight.get(flight_key)
            if existing is None:
                flight: _InFlightCall[T] = _InFlightCall()
                self._in_flight[flight_key] = flight
                is_owner = True
            else:
                flight = existing
                is_owner = False

        if not is_owner:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return flight.result, True  # type: ignore[return-value]

        try:
            result = producer()
            flight.result = result
            return result, False
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._flight_lock:
                if self._in_flight.get(flight_key) is flight:
                    self._in_flight.pop(flight_key, None)
            flight.event.set()


def get_listing_response_cache(app: Any) -> BrowseListingResponseCache:
    """Return the app's ``BrowseListingResponseCache``, creating one lazily for test stubs."""
    cache = getattr(app, "listing_response_cache", None)
    if isinstance(cache, BrowseListingResponseCache):
        return cache
    cache = BrowseListingResponseCache()
    try:
        setattr(app, "listing_response_cache", cache)
    except Exception:
        pass
    return cache


def _local_directory_signature(local_root: Any, rel_path: str) -> object | None:
    if local_root is None:
        return "no_root"
    if rel_path:
        try:
            candidate = local_root.joinpath(*logical_segments(rel_path))
        except Exception:
            return None
    else:
        candidate = local_root
    try:
        st = candidate.stat()
    except OSError:
        return "missing"
    if not candidate.is_dir():
        return None
    h = hashlib.blake2b(digest_size=16)
    entry_count = 0
    try:
        with os.scandir(candidate) as it:
            for entry in it:
                try:
                    est = entry.stat(follow_symlinks=False)
                    h.update(
                        f"{entry.name}\x00{est.st_size}\x00{est.st_mtime_ns}\x00".encode(
                            "utf-8", "surrogateescape"
                        )
                    )
                except OSError:
                    h.update(f"{entry.name}\x00err\x00".encode("utf-8", "surrogateescape"))
                entry_count += 1
    except OSError:
        return None
    return (st.st_mtime_ns, entry_count, h.digest())


def _folder_cache_file_stat(folder_cache: Any, backend_id: str, rel_path: str) -> tuple[int, int] | None:
    key_fn = getattr(folder_cache, "_key_for_backend", None)
    path_fn = getattr(folder_cache, "_cache_path_for_key", None)
    if not (callable(key_fn) and callable(path_fn)):
        return None
    try:
        rkey, _, _ = key_fn(backend_id, rel_path)
        fst = path_fn(rkey).stat()
        return (fst.st_mtime_ns, fst.st_size)
    except OSError:
        return None
