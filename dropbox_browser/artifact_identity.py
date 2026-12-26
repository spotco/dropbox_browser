"""Phase 6 shared derived artifact content identity and backend version alias store.

Design invariants:
- Separate logical path, exact backend/root/config/version reference, strong
  content identity, and derived artifact key.
- Share derived artifacts across backends ONLY when:
  1. Both backends present a verified matching digest for the SAME hash
     algorithm (e.g. both sha256, both md5, or both dropbox — NEVER unlike
     algorithms such as Dropbox content hash vs Google Drive md5/sha1), OR
  2. Verified copy provenance from an explicit transfer links the exact
     source version and exact post-write destination version.
- NEVER infer content equality from filename, size, or modification time alone.
- NEVER perform full-tree hashing or background downloads to dedupe.
- Unknown or uncertain identity fails closed to an exact backend/root/version
  scope so same-size differing bytes across backends can never collide.
- Invalidate stale aliases on sync writes, local file writes, manual refresh,
  or version uncertainty.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import threading
from typing import Any, Mapping

from .cacheio import write_json_atomic
from .config import PROJECT_ROOT
from .paths import clean_rel_path, parent_canonical_path

ARTIFACT_IDENTITY_SCHEMA_VERSION = 1
CACHE_DIR = PROJECT_ROOT / "Cache"
DEFAULT_ARTIFACT_IDENTITY_MAX_ENTRIES = 50_000
DEFAULT_ARTIFACT_IDENTITY_FILENAME = "artifact_identity_v1.json"

# Canonical hash preference order when multiple verified typed hashes exist.
_PREFERRED_HASH_ALGORITHMS: tuple[str, ...] = (
    "sha256",
    "sha1",
    "md5",
    "dropbox",
    "quickxor",
)
_ALG_ALIASES: dict[str, str] = {
    "sha-256": "sha256",
    "sha256": "sha256",
    "sha-1": "sha1",
    "sha1": "sha1",
    "md5": "md5",
    "dropbox": "dropbox",
    "quickxor": "quickxor",
    "quickxorhash": "quickxor",
}
_HEX_RE = re.compile(r"^[0-9a-f]{16,128}$")


def normalize_typed_hashes(raw: Mapping[str, Any] | tuple[tuple[str, str], ...] | None) -> tuple[tuple[str, str], ...]:
    """Normalize provider-supplied typed hashes into sorted ``(algorithm, hex_digest)`` pairs.

    Drops blank, non-hex, or malformed values. Preserves algorithm type strictly
    so unlike hash algorithms can never be compared.
    """
    if not raw:
        return ()
    items = raw.items() if isinstance(raw, Mapping) else raw
    normalized: dict[str, str] = {}
    for alg_raw, digest_raw in items:
        alg_text = str(alg_raw or "").strip().casefold()
        alg = _ALG_ALIASES.get(alg_text, alg_text)
        if not alg or not alg.replace("_", "").replace("-", "").isalnum():
            continue
        digest = str(digest_raw or "").strip().casefold()
        if not _HEX_RE.match(digest):
            continue
        normalized[alg] = digest
    return tuple(sorted(normalized.items()))


def strong_hash_content_id(hashes: Mapping[str, Any] | tuple[tuple[str, str], ...] | None) -> str | None:
    """Return a canonical typed hash content ID ``hash:<alg>:<digest>`` or ``None``."""
    pairs = normalize_typed_hashes(hashes)
    if not pairs:
        return None
    by_alg = dict(pairs)
    for alg in _PREFERRED_HASH_ALGORITHMS:
        canonical_alg = _ALG_ALIASES.get(alg, alg)
        if canonical_alg in by_alg:
            return f"hash:{canonical_alg}:{by_alg[canonical_alg]}"
    alg, digest = pairs[0]
    return f"hash:{alg}:{digest}"


def hashes_agree_or_disjoint(
    left_hashes: Mapping[str, Any] | tuple[tuple[str, str], ...] | None,
    right_hashes: Mapping[str, Any] | tuple[tuple[str, str], ...] | None,
) -> tuple[bool, str | None]:
    """Check whether two typed hash maps agree on any shared algorithm.

    Returns ``(compatible, shared_content_id)``:
    - If both have a common algorithm and digests DIFFER -> ``(False, None)`` (conflict!).
    - If both have a common algorithm and digests MATCH -> ``(True, "hash:<alg>:<digest>")``.
    - If they have NO common algorithm (e.g. Dropbox hash vs GDrive md5) -> ``(True, None)``.
    """
    left = dict(normalize_typed_hashes(left_hashes))
    right = dict(normalize_typed_hashes(right_hashes))
    common = set(left).intersection(right)
    if not common:
        return True, None
    for alg in sorted(common):
        if left[alg] != right[alg]:
            return False, None
    for alg in _PREFERRED_HASH_ALGORITHMS:
        canonical_alg = _ALG_ALIASES.get(alg, alg)
        if canonical_alg in common:
            return True, f"hash:{canonical_alg}:{left[canonical_alg]}"
    first = sorted(common)[0]
    return True, f"hash:{first}:{left[first]}"


@dataclass(frozen=True)
class BackendVersionRef:
    """Exact versioned object reference on one configured backend instance."""

    backend_id: str
    backend_fingerprint: str
    rel_path: str
    source_version: str

    def alias_key(self) -> str:
        rel = clean_rel_path(self.rel_path) if self.rel_path else ""
        return f"{self.backend_id}\x00{self.backend_fingerprint}\x00{rel}\x00{self.source_version}"

    def is_valid(self) -> bool:
        return bool(
            str(self.backend_id or "").strip()
            and str(self.backend_fingerprint or "").strip()
            and str(self.rel_path or "").strip()
            and str(self.source_version or "").strip()
        )


def ref_from_resolved_source(resolved: Any) -> BackendVersionRef:
    """Build a ``BackendVersionRef`` from a ``ResolvedReadSource``."""
    return BackendVersionRef(
        backend_id=str(getattr(resolved, "resolved_backend_id", "") or ""),
        backend_fingerprint=str(getattr(resolved, "backend_fingerprint", "") or ""),
        rel_path=str(getattr(resolved, "canonical_path", "") or ""),
        source_version=str(getattr(resolved, "source_version", "") or ""),
    )


class ArtifactIdentityStore:
    """Thread-safe bounded LRU mapping of exact ``BackendVersionRef`` aliases to strong content IDs."""

    def __init__(
        self,
        *,
        persist_path: Path | None = None,
        max_entries: int = DEFAULT_ARTIFACT_IDENTITY_MAX_ENTRIES,
        flush_delay_seconds: float = 1.0,
    ) -> None:
        self._lock = threading.RLock()
        self._persist_lock = threading.Lock()
        self._max_entries = max(16, int(max_entries))
        self._persist_path = persist_path
        self._flush_delay_seconds = max(0.0, float(flush_delay_seconds))
        self._flush_timer: threading.Timer | None = None
        self._closed = False
        self._dirty = False
        # alias_key -> {"content_id": str, "backend_id": str, "rel_path": str, "hashes": dict[str, str]}
        self._aliases: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # typed_hash_key ("hash:<alg>:<digest>") -> canonical content_id
        self._hash_to_content_id: OrderedDict[str, str] = OrderedDict()
        if self._persist_path is not None:
            self._load_disk()

    @classmethod
    def default_store(cls, cache_dir: Path | None = None) -> "ArtifactIdentityStore":
        root = CACHE_DIR if cache_dir is None else cache_dir
        return cls(persist_path=root / DEFAULT_ARTIFACT_IDENTITY_FILENAME, flush_delay_seconds=5.0)

    def resolve_content_id(
        self,
        ref: BackendVersionRef,
        *,
        hashes: Mapping[str, Any] | tuple[tuple[str, str], ...] | None = None,
        persist: bool = True,
    ) -> str | None:
        """Resolve a verified strong ``content_id`` for ``ref``, or ``None`` if unknown.

        Never fabricates a shared identity from path/size/mtime alone.
        Pass ``persist=False`` inside tight batch loops and call ``flush()`` once afterwards.
        """
        if not ref.is_valid():
            return None
        key = ref.alias_key()
        norm_hashes = normalize_typed_hashes(hashes)
        should_persist = False
        result_cid: str | None = None
        with self._lock:
            existing = self._aliases.get(key)
            if existing is not None:
                # If caller now supplies hashes that conflict with stored hashes on the
                # same version key, fail closed and purge the stale alias.
                stored_hashes = existing.get("hashes") or {}
                if norm_hashes and stored_hashes:
                    compatible, _ = hashes_agree_or_disjoint(stored_hashes, norm_hashes)
                    if not compatible:
                        self._aliases.pop(key, None)
                        self._dirty = True
                        should_persist = persist
                        result_cid = None
                    else:
                        result_cid = str(existing["content_id"])
                else:
                    result_cid = str(existing["content_id"])
                if result_cid is not None:
                    if norm_hashes:
                        merged = dict(stored_hashes)
                        changed = False
                        for alg, digest in norm_hashes:
                            if merged.get(alg) != digest:
                                merged[alg] = digest
                                changed = True
                            hkey = f"hash:{alg}:{digest}"
                            if self._hash_to_content_id.get(hkey) != result_cid:
                                self._hash_to_content_id[hkey] = result_cid
                                self._hash_to_content_id.move_to_end(hkey)
                                changed = True
                        if changed:
                            existing["hashes"] = merged
                            self._dirty = True
                            should_persist = persist
                    self._aliases.move_to_end(key)
            elif norm_hashes:
                # Check if any verified typed hash already maps to a canonical content_id
                # (for example via earlier verified copy provenance linking Dropbox + GDrive).
                resolved_cid: str | None = None
                for alg, digest in norm_hashes:
                    hkey = f"hash:{alg}:{digest}"
                    mapped = self._hash_to_content_id.get(hkey)
                    if mapped:
                        self._hash_to_content_id.move_to_end(hkey)
                        resolved_cid = mapped
                        break

                if resolved_cid is None:
                    resolved_cid = strong_hash_content_id(norm_hashes)
                if resolved_cid is not None:
                    self._bind_locked(ref, resolved_cid, norm_hashes)
                    self._dirty = True
                    should_persist = persist
                    result_cid = resolved_cid
        if should_persist:
            self._schedule_flush()
        return result_cid

    def record_verified_copy(
        self,
        src_ref: BackendVersionRef,
        dst_ref: BackendVersionRef,
        *,
        src_hashes: Mapping[str, Any] | tuple[tuple[str, str], ...] | None = None,
        dst_hashes: Mapping[str, Any] | tuple[tuple[str, str], ...] | None = None,
    ) -> str | None:
        """Bind ``src_ref`` and ``dst_ref`` to one shared ``content_id`` after a verified copy.

        Fails closed (invalidating ``dst_ref``'s path and returning ``None``) if
        either version is missing/uncertain or if common hashes disagree.
        """
        if not src_ref.is_valid() or not dst_ref.is_valid():
            if dst_ref.backend_id and dst_ref.rel_path:
                self.invalidate_path(dst_ref.backend_id, dst_ref.rel_path)
            return None

        src_norm = normalize_typed_hashes(src_hashes)
        dst_norm = normalize_typed_hashes(dst_hashes)
        compatible, common_hash_cid = hashes_agree_or_disjoint(src_norm, dst_norm)
        if not compatible:
            self.invalidate_path(dst_ref.backend_id, dst_ref.rel_path)
            return None

        with self._lock:
            # First invalidate any older aliases on the destination path since it was just overwritten.
            self._invalidate_path_locked(dst_ref.backend_id, dst_ref.rel_path)

            src_key = src_ref.alias_key()
            existing_src = self._aliases.get(src_key)
            content_id: str | None = None
            if existing_src is not None:
                content_id = str(existing_src["content_id"])
            if content_id is None and common_hash_cid is not None:
                content_id = common_hash_cid
            if content_id is None:
                for alg, digest in src_norm + dst_norm:
                    mapped = self._hash_to_content_id.get(f"hash:{alg}:{digest}")
                    if mapped:
                        content_id = mapped
                        break
            if content_id is None:
                content_id = strong_hash_content_id(src_norm) or strong_hash_content_id(dst_norm)
            if content_id is None:
                digest = hashlib.sha256(src_key.encode("utf-8")).hexdigest()[:32]
                content_id = f"prov:{digest}"

            self._bind_locked(src_ref, content_id, src_norm)
            self._bind_locked(dst_ref, content_id, dst_norm)
            self._dirty = True
        self.flush()
        return content_id

    def artifact_scope(
        self,
        ref: BackendVersionRef,
        *,
        hashes: Mapping[str, Any] | tuple[tuple[str, str], ...] | None = None,
    ) -> str:
        """Return a shared ``cid:<content_id>`` scope if verified, else exact backend/version scope."""
        cid = self.resolve_content_id(ref, hashes=hashes)
        if cid is not None:
            return f"cid:{cid}"
        return f"scoped:{ref.backend_id}:{ref.backend_fingerprint}:{ref.source_version}"

    def invalidate_path(self, backend_id: str, rel_path: str) -> int:
        """Remove all aliases for ``(backend_id, rel_path)`` across all versions."""
        bid = str(backend_id or "").strip()
        rel = clean_rel_path(rel_path) if rel_path else ""
        if not bid:
            return 0
        with self._lock:
            removed = self._invalidate_path_locked(bid, rel)
            if removed:
                self._dirty = True
        if removed:
            self.flush()
        return removed

    def invalidate_direct_children(self, backend_id: str, folder_rel_path: str) -> int:
        """Remove aliases for ``folder_rel_path`` and all direct child files inside it."""
        bid = str(backend_id or "").strip()
        folder = clean_rel_path(folder_rel_path) if folder_rel_path else ""
        if not bid:
            return 0
        with self._lock:
            to_delete = [
                key
                for key, entry in self._aliases.items()
                if entry.get("backend_id") == bid
                and (
                    entry.get("rel_path") == folder
                    or (entry.get("rel_path") and parent_canonical_path(str(entry.get("rel_path"))) == folder)
                )
            ]
            for key in to_delete:
                self._aliases.pop(key, None)
            if to_delete:
                self._dirty = True
        if to_delete:
            self.flush()
        return len(to_delete)

    def invalidate_tree(self, backend_id: str, rel_path: str) -> int:
        """Remove all aliases for ``(backend_id, rel_path)`` and all descendants."""
        bid = str(backend_id or "").strip()
        rel = clean_rel_path(rel_path) if rel_path else ""
        if not bid:
            return 0
        prefix = f"{rel}/" if rel else ""
        with self._lock:
            to_delete = [
                key
                for key, entry in self._aliases.items()
                if entry.get("backend_id") == bid
                and (not rel or entry.get("rel_path") == rel or str(entry.get("rel_path") or "").startswith(prefix))
            ]
            for key in to_delete:
                self._aliases.pop(key, None)
            if to_delete:
                self._dirty = True
        if to_delete:
            self.flush()
        return len(to_delete)

    def schedule_flush(self) -> None:
        """Schedule a debounced background flush of dirty alias state."""
        self._schedule_flush()

    def _schedule_flush(self) -> None:
        """Coalesce high-frequency read-path alias updates into one debounced background disk write."""
        if self._persist_path is None:
            return
        if self._flush_delay_seconds <= 0.0:
            self.flush()
            return
        with self._lock:
            if self._closed or not self._dirty or self._flush_timer is not None:
                return
            timer = threading.Timer(self._flush_delay_seconds, self._run_scheduled_flush)
            timer.daemon = True
            self._flush_timer = timer
            timer.start()

    def _run_scheduled_flush(self) -> None:
        with self._lock:
            self._flush_timer = None
        try:
            self.flush()
        except Exception:
            pass

    def close(self) -> None:
        """Cancel any pending debounce timer and flush remaining dirty state."""
        with self._lock:
            self._closed = True
            timer = self._flush_timer
            self._flush_timer = None
        if timer is not None:
            timer.cancel()
        self.flush()

    def flush(self) -> None:
        """Persist dirty alias state atomically outside ``self._lock``."""
        if self._persist_path is None:
            return
        with self._lock:
            timer = self._flush_timer
            self._flush_timer = None
        if timer is not None:
            timer.cancel()
        with self._persist_lock:
            with self._lock:
                if not self._dirty:
                    return
                payload = {
                    "schema_version": ARTIFACT_IDENTITY_SCHEMA_VERSION,
                    "aliases": {k: dict(v) for k, v in self._aliases.items()},
                    "hash_to_content_id": dict(self._hash_to_content_id),
                }
                self._dirty = False
            try:
                write_json_atomic(self._persist_path, payload)
            except OSError:
                # Disposable cache persistence errors must never break reads/sync;
                # keep dirty set so the next flush retries.
                with self._lock:
                    self._dirty = True

    def entry_count(self) -> int:
        with self._lock:
            return len(self._aliases)

    def _invalidate_path_locked(self, backend_id: str, rel_path: str) -> int:
        rel = clean_rel_path(rel_path) if rel_path else ""
        to_delete = [
            key
            for key, entry in self._aliases.items()
            if entry.get("backend_id") == backend_id and entry.get("rel_path") == rel
        ]
        for key in to_delete:
            self._aliases.pop(key, None)
        return len(to_delete)

    def _bind_locked(
        self,
        ref: BackendVersionRef,
        content_id: str,
        norm_hashes: tuple[tuple[str, str], ...],
    ) -> None:
        key = ref.alias_key()
        rel = clean_rel_path(ref.rel_path) if ref.rel_path else ""
        self._aliases[key] = {
            "content_id": content_id,
            "backend_id": ref.backend_id,
            "rel_path": rel,
            "hashes": dict(norm_hashes),
        }
        self._aliases.move_to_end(key)
        for alg, digest in norm_hashes:
            hkey = f"hash:{alg}:{digest}"
            self._hash_to_content_id[hkey] = content_id
            self._hash_to_content_id.move_to_end(hkey)
        while len(self._aliases) > self._max_entries:
            self._aliases.popitem(last=False)
        while len(self._hash_to_content_id) > self._max_entries * 2:
            self._hash_to_content_id.popitem(last=False)

    def _load_disk(self) -> None:
        if self._persist_path is None or not self._persist_path.is_file():
            return
        try:
            raw = json.loads(self._persist_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(raw, dict) or raw.get("schema_version") != ARTIFACT_IDENTITY_SCHEMA_VERSION:
            return
        aliases = raw.get("aliases")
        if isinstance(aliases, dict):
            for key, entry in aliases.items():
                if not isinstance(key, str) or not isinstance(entry, dict):
                    continue
                cid = str(entry.get("content_id") or "").strip()
                bid = str(entry.get("backend_id") or "").strip()
                rel = str(entry.get("rel_path") or "")
                hashes_dict = dict(normalize_typed_hashes(entry.get("hashes")))
                if cid and bid:
                    self._aliases[key] = {
                        "content_id": cid,
                        "backend_id": bid,
                        "rel_path": rel,
                        "hashes": hashes_dict,
                    }
        hash_map = raw.get("hash_to_content_id")
        if isinstance(hash_map, dict):
            for hkey, cid in hash_map.items():
                if isinstance(hkey, str) and isinstance(cid, str) and hkey.startswith("hash:") and cid:
                    self._hash_to_content_id[hkey] = cid
        while len(self._aliases) > self._max_entries:
            self._aliases.popitem(last=False)
        while len(self._hash_to_content_id) > self._max_entries * 2:
            self._hash_to_content_id.popitem(last=False)
