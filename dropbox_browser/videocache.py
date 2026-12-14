"""Disk-backed cache stores with TTL and LRU byte-cap eviction."""
from __future__ import annotations

import heapq
import json
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cacheio import replace_file_atomic, write_json_atomic

_ACCESS_TIME_FLUSH_INTERVAL_SECONDS = 5.0
_STORE_CACHE_LOCK = threading.Lock()
_STORE_CACHE: OrderedDict[Path, "DiskCacheStore"] = OrderedDict()


@dataclass
class _CacheEntry:
    key: str
    rel_path: str
    size_bytes: int
    cached_at: float
    accessed_at: float
    persisted_accessed_at: float = 0.0


class DiskCacheStore:
    """Filesystem cache with per-entry TTL and oldest-accessed eviction."""

    def __init__(self, root_dir: Path, *, ttl_seconds: float, max_bytes: int) -> None:
        self.root_dir = root_dir
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.max_bytes = max(0, int(max_bytes))
        self._lock = threading.Lock()
        self._manifest_path = root_dir / "manifest.json"
        self._files_dir = root_dir / "files"
        self._entries: dict[str, _CacheEntry] = {}
        self._last_manifest_sig: tuple[int, int] | None = None
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._files_dir.mkdir(parents=True, exist_ok=True)
        self._load_manifest()

    def _sync_external_manifest_locked(self) -> None:
        try:
            st = self._manifest_path.stat()
            sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if sig == self._last_manifest_sig:
            return
        if sig is None:
            self._entries.clear()
            self._last_manifest_sig = None
            return
        self._load_manifest_locked(sig)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            self._sync_external_manifest_locked()
            return sum(entry.size_bytes for entry in self._entries.values())

    def get_path(self, cache_key: str, *, suffix: str = "") -> Path | None:
        with self._lock:
            self._sync_external_manifest_locked()
            entry = self._entries.get(cache_key)
            if entry is None:
                return None
            if self._is_expired(entry):
                self._remove_entry_locked(cache_key)
                self._save_manifest_locked()
                return None
            path = self.root_dir / entry.rel_path
            if not path.is_file():
                self._remove_entry_locked(cache_key)
                self._save_manifest_locked()
                return None
            now = time.time()
            entry.accessed_at = now
            if now - entry.persisted_accessed_at >= _ACCESS_TIME_FLUSH_INTERVAL_SECONDS:
                self._save_manifest_locked()
            return path

    def read_bytes(self, cache_key: str, *, suffix: str = "") -> bytes | None:
        path = self.get_path(cache_key, suffix=suffix)
        if path is None:
            return None
        try:
            return path.read_bytes()
        except OSError:
            with self._lock:
                self._remove_entry_locked(cache_key)
            return None

    def read_json(self, cache_key: str, *, suffix: str = ".json") -> Any | None:
        path = self.get_path(cache_key, suffix=suffix)
        if path is None:
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            with self._lock:
                self._remove_entry_locked(cache_key)
            return None

    def write_bytes(self, cache_key: str, body: bytes, *, suffix: str = "") -> Path:
        rel_path = f"files/{cache_key}{suffix}"
        path = self.root_dir / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temp_path.write_bytes(body)
            replace_file_atomic(temp_path, path)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        now = time.time()
        with self._lock:
            self._sync_external_manifest_locked()
            self._remove_entry_locked(cache_key, skip_rel_path=rel_path)
            self._evict_for_size_locked(len(body))
            self._entries[cache_key] = _CacheEntry(
                key=cache_key,
                rel_path=rel_path,
                size_bytes=len(body),
                cached_at=now,
                accessed_at=now,
                persisted_accessed_at=now,
            )
            self._save_manifest_locked()
        return path

    def write_json(self, cache_key: str, payload: Any, *, suffix: str = ".json") -> Path:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return self.write_bytes(cache_key, encoded, suffix=suffix)

    def remove(self, cache_key: str) -> None:
        with self._lock:
            self._sync_external_manifest_locked()
            self._remove_entry_locked(cache_key)
            self._save_manifest_locked()

    def clear(self) -> None:
        with self._lock:
            self._sync_external_manifest_locked()
            keys = list(self._entries)
            for cache_key in keys:
                self._remove_entry_locked(cache_key)
            self._save_manifest_locked()

    def _is_expired(self, entry: _CacheEntry) -> bool:
        if self.ttl_seconds <= 0:
            return False
        return time.time() - entry.cached_at > self.ttl_seconds

    def _load_manifest(self) -> None:
        with self._lock:
            try:
                st = self._manifest_path.stat()
                sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
            except OSError:
                self._last_manifest_sig = None
                return
            self._load_manifest_locked(sig)

    def _load_manifest_locked(self, sig: tuple[int, int]) -> None:
        try:
            raw_text = self._manifest_path.read_text(encoding="utf-8")
        except OSError:
            # Leave _last_manifest_sig unchanged so transient read/sharing errors retry.
            return
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            self._entries.clear()
            self._last_manifest_sig = sig
            return
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            self._entries.clear()
            self._last_manifest_sig = sig
            return
        loaded: dict[str, _CacheEntry] = {}
        for key, row in entries.items():
            if not isinstance(key, str) or not isinstance(row, dict):
                continue
            rel_path = row.get("rel_path")
            if not isinstance(rel_path, str):
                continue
            try:
                acc = float(row.get("accessed_at") or 0)
                loaded[key] = _CacheEntry(
                    key=key,
                    rel_path=rel_path,
                    size_bytes=int(row.get("size_bytes") or 0),
                    cached_at=float(row.get("cached_at") or 0),
                    accessed_at=acc,
                    persisted_accessed_at=acc,
                )
            except (TypeError, ValueError):
                continue
        self._entries = loaded
        self._prune_invalid_locked()
        self._last_manifest_sig = sig

    def _save_manifest_locked(self) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._files_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "entries": {
                key: {
                    "rel_path": entry.rel_path,
                    "size_bytes": entry.size_bytes,
                    "cached_at": entry.cached_at,
                    "accessed_at": entry.accessed_at,
                }
                for key, entry in self._entries.items()
            }
        }
        write_json_atomic(self._manifest_path, payload)
        for entry in self._entries.values():
            entry.persisted_accessed_at = entry.accessed_at
        try:
            st = self._manifest_path.stat()
            self._last_manifest_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._last_manifest_sig = None

    def _prune_invalid_locked(self) -> None:
        for cache_key in list(self._entries):
            entry = self._entries[cache_key]
            path = self.root_dir / entry.rel_path
            if self._is_expired(entry) or not path.is_file():
                self._remove_entry_locked(cache_key)

    def _remove_entry_locked(self, cache_key: str, *, skip_rel_path: str | None = None) -> None:
        entry = self._entries.pop(cache_key, None)
        if entry is None:
            return
        if skip_rel_path is not None and entry.rel_path == skip_rel_path:
            return
        try:
            (self.root_dir / entry.rel_path).unlink(missing_ok=True)
        except OSError:
            pass

    def _evict_for_size_locked(self, incoming_bytes: int) -> None:
        if self.max_bytes <= 0:
            return
        self._prune_invalid_locked()
        total = sum(entry.size_bytes for entry in self._entries.values())
        if total + incoming_bytes <= self.max_bytes:
            return
        heap: list[tuple[float, float, str]] = []
        for cache_key, entry in self._entries.items():
            heapq.heappush(heap, (entry.accessed_at, entry.cached_at, cache_key))
        while heap and total + incoming_bytes > self.max_bytes:
            _, _, cache_key = heapq.heappop(heap)
            if cache_key not in self._entries:
                continue
            removed = self._entries[cache_key]
            total -= removed.size_bytes
            self._remove_entry_locked(cache_key)


def get_cached_disk_store(root_dir: Path, *, ttl_seconds: float, max_bytes: int) -> DiskCacheStore:
    """Return a shared ``DiskCacheStore`` keyed by resolved ``root_dir``, updating TTL/cap dynamically."""
    resolved = root_dir.resolve()
    norm_ttl = max(0.0, float(ttl_seconds))
    norm_max = max(0, int(max_bytes))
    with _STORE_CACHE_LOCK:
        store = _STORE_CACHE.get(resolved)
        if store is not None:
            _STORE_CACHE.move_to_end(resolved)
    if store is None:
        candidate = DiskCacheStore(resolved, ttl_seconds=norm_ttl, max_bytes=norm_max)
        with _STORE_CACHE_LOCK:
            existing = _STORE_CACHE.get(resolved)
            if existing is not None:
                _STORE_CACHE.move_to_end(resolved)
                store = existing
            else:
                if len(_STORE_CACHE) >= 32:
                    _STORE_CACHE.popitem(last=False)
                _STORE_CACHE[resolved] = candidate
                return candidate
    with store._lock:
        store.ttl_seconds = norm_ttl
        store.max_bytes = norm_max
    return store