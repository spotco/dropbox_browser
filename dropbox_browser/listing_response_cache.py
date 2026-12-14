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
        self._cache: OrderedDict[tuple[object, ...], tuple[bytes, bytes | None, int, str]] = OrderedDict()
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
        compact_version: int | bool,
    ) -> tuple[object, ...] | None:
        """Compute an exact stat/revision signature for the listing response, or None if uncacheable."""
        listing_cache = getattr(app, "listing_cache", None)
        folder_cache = getattr(app, "folder_cache", None)
        if listing_cache is None or folder_cache is None:
            return None
        get_sig = getattr(listing_cache, "get_cache_signature", None)
        if not callable(get_sig):
            return None
        backend_sigs: list[object] = []
        any_subfolders = False
        fc_sig_fn = getattr(folder_cache, "record_signature_for_backend", None)
        for adapter in app.backend_registry.backends:
            if not adapter.capabilities.readable:
                continue
            if adapter.is_local:
                local_res = _local_directory_signature(adapter.root_path, rel_path)
                if local_res is None:
                    return None
                local_sig, local_has_dirs = local_res
                if local_has_dirs:
                    any_subfolders = True
                backend_sigs.append((adapter.backend_id, local_sig))
            else:
                target = adapter.target(rel_path)
                lsig = get_sig(target, namespace=adapter.cache_namespace)
                if adapter.backend_id == active_id and lsig is None:
                    return None
                if isinstance(lsig, tuple) and len(lsig) >= 4:
                    if lsig[3]:
                        any_subfolders = True
                elif lsig is not None:
                    # Unknown subfolder state on a stub cache: stay conservative.
                    any_subfolders = True
                if callable(fc_sig_fn):
                    try:
                        fc_sig: object = fc_sig_fn(adapter.backend_id, rel_path)
                    except Exception:
                        fc_sig = _folder_cache_file_stat(folder_cache, adapter.backend_id, rel_path)
                else:
                    fc_sig = _folder_cache_file_stat(folder_cache, adapter.backend_id, rel_path)
                backend_sigs.append((adapter.backend_id, lsig, fc_sig))

        # Only folders that actually contain child subfolders display child
        # FolderCache rows; leaf/photo folders (e.g. Camera Uploads) must not
        # be invalidated by unrelated background scans elsewhere in the tree.
        child_fc_rev: int | None = None
        if any_subfolders:
            try:
                child_fc_rev = folder_cache.revision
            except Exception:
                return None

        compact_ver = int(compact_version) if not isinstance(compact_version, bool) else (1 if compact_version else 0)
        return (
            rel_path,
            active_id,
            active_only,
            sort_key,
            direction,
            compact_ver,
            child_fc_rev,
            tuple(backend_sigs),
        )

    @staticmethod
    def etag_for_key(key: tuple[object, ...]) -> str:
        digest = hashlib.blake2b(repr(key).encode("utf-8", "surrogateescape"), digest_size=8).hexdigest()
        return f'W/"l-{digest}"'

    def get(self, key: tuple[object, ...]) -> tuple[bytes, bytes | None, int, str] | None:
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
    ) -> str:
        etag = self.etag_for_key(key)
        with self._cache_lock:
            self._cache[key] = (raw_body, gzipped_body, row_count, etag)
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_entries:
                self._cache.popitem(last=False)
        return etag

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


def _local_directory_signature(local_root: Any, rel_path: str) -> tuple[object, bool] | None:
    if local_root is None:
        return ("no_root", False)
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
        return ("missing", False)
    if not candidate.is_dir():
        return None
    h = hashlib.blake2b(digest_size=16)
    entry_count = 0
    has_dirs = False
    try:
        with os.scandir(candidate) as it:
            for entry in it:
                try:
                    est = entry.stat(follow_symlinks=False)
                    if entry.is_dir(follow_symlinks=False):
                        has_dirs = True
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
    return ((st.st_mtime_ns, entry_count, h.digest()), has_dirs)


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
