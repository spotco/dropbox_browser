"""Generalized Phase 4 explicit any-to-any single-file and multi-target batch sync."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http import HTTPStatus
import inspect
import os
from pathlib import Path
import shutil
import stat as _stat
import tempfile
import threading
import time
from typing import Any
import uuid

from . import syncstate
from .artifact_identity import BackendVersionRef
from .backends import (
    BaseBackendAdapter,
    LocalBackendAdapter,
    RcloneBackendAdapter,
    rclone_flags_for_adapter,
    rclone_lsjson_flags_for_adapter,
)
from .browse_service import remote_siblings
from .cacheio import replace_file_atomic
from .errors import BrowserError
from .ignored import is_ignored_name
from .namekeys import filename_compare_key
from .paths import (
    AmbiguousPathError,
    MissingPathError,
    UnsupportedPathError,
    canonical_basename,
    canonical_path,
    child_canonical_path,
    is_reparse_or_symlink as _is_reparse_or_symlink,
    logical_segments,
    parent_canonical_path,
    remote_target,
    safe_join_local,
    stat_is_reparse_or_symlink as _stat_is_reparse_or_symlink,
)
from .rclone import RcloneCancelToken, RcloneClient, is_directory_not_found_message
from .windows_names import (
    decode_rclone_literal_escapes,
    match_sibling_names,
)

GENERALIZED_PLAN_TTL_SECONDS = 15 * 60
MAX_STORED_GENERALIZED_PLANS = 256
_GOOGLE_NATIVE_DOC_PREFIX = "application/vnd.google-apps."
_GOOGLE_FOLDER_MIME = "application/vnd.google-apps.folder"
_GOOGLE_SHORTCUT_MIME = "application/vnd.google-apps.shortcut"


def _normalize_stat_tuple(raw: Any) -> tuple[int, int, int, int] | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
        except (TypeError, ValueError):
            return None
    return None


def _merge_rclone_flags(*adapters: BaseBackendAdapter) -> tuple[str, ...]:
    """Combine rclone flags from one or more adapters without duplicating bare flags."""
    merged: list[str] = []
    seen_flags: set[str] = set()
    for adapter in adapters:
        flags = rclone_flags_for_adapter(adapter)
        idx = 0
        while idx < len(flags):
            flag = flags[idx]
            if flag.endswith("-encoding") and idx + 1 < len(flags):
                pair_key = f"{flag}={flags[idx + 1]}"
                if pair_key not in seen_flags:
                    seen_flags.add(pair_key)
                    merged.extend([flag, flags[idx + 1]])
                idx += 2
                continue
            if flag not in seen_flags:
                seen_flags.add(flag)
                merged.append(flag)
            idx += 1
    return tuple(merged)


def _accepts_kwarg(func: Any, name: str) -> bool:
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    return any(
        param.name == name or param.kind == inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )


@dataclass(frozen=True)
class BackendEntry:
    """Normalized live entry on one backend directory with drift-detection identity."""

    canonical_name: str
    raw_name: str
    is_dir: bool
    size: int | None
    physical_path: Path | None = None
    duplicate: bool = False
    unsupported: bool = False
    unsupported_reason: str = ""
    mtime: str = ""
    provider_id: str = ""
    local_stat: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class GeneralizedSyncOp:
    """Immutable planned operation binding exact source and destination identities."""

    kind: str  # "dir_copy" | "file_copy"
    path: str
    source_backend_id: str
    dest_backend_id: str
    source_target: str
    dest_target: str
    source_size: int | None = None
    dest_exists: bool = False
    dest_size: int | None = None
    overwrite: bool = False
    source_status: str = ""
    dest_parent_exists: bool = True
    source_mtime: str = ""
    source_provider_id: str = ""
    source_local_stat: tuple[int, int, int, int] | None = None
    dest_mtime: str = ""
    dest_provider_id: str = ""
    dest_local_stat: tuple[int, int, int, int] | None = None

    def to_dict(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "kind": self.kind,
            "path": self.path,
            "source_backend": self.source_backend_id,
            "dest_backend": self.dest_backend_id,
            "source_target": self.source_target,
            "dest_target": self.dest_target,
            "dest_exists": self.dest_exists,
            "overwrite": self.overwrite,
            "dest_parent_exists": self.dest_parent_exists,
        }
        if self.source_size is not None:
            item["size"] = self.source_size
            item["source_size"] = self.source_size
        if self.dest_size is not None:
            item["dest_size"] = self.dest_size
        if self.source_status:
            item["source_status"] = self.source_status
        if self.source_mtime:
            item["source_mtime"] = self.source_mtime
        if self.source_provider_id:
            item["source_provider_id"] = self.source_provider_id
        if self.source_local_stat is not None:
            item["source_local_stat"] = list(self.source_local_stat)
        if self.dest_mtime:
            item["dest_mtime"] = self.dest_mtime
        if self.dest_provider_id:
            item["dest_provider_id"] = self.dest_provider_id
        if self.dest_local_stat is not None:
            item["dest_local_stat"] = list(self.dest_local_stat)
        return item


@dataclass(frozen=True)
class GeneralizedSyncPlanSnapshot:
    """Immutable generalized sync plan snapshot isolated from execution and JSON payloads."""

    rel_path: str
    action: str  # "copy_all" | "copy_file"
    kind: str  # "folder" | "file"
    recursive: bool
    source_backend_id: str
    source_root: str
    source_fingerprint: str
    dest_backend_ids: tuple[str, ...]
    dest_roots: tuple[tuple[str, str], ...]
    dest_fingerprints: tuple[tuple[str, str], ...]
    operations: tuple[GeneralizedSyncOp, ...]
    skipped_matches: int = 0
    requested_rel_path: str | None = None

    @property
    def total(self) -> int:
        return len(self.operations)

    @property
    def overwrite_count(self) -> int:
        return sum(1 for op in self.operations if op.overwrite)

    @property
    def create_count(self) -> int:
        return sum(1 for op in self.operations if op.kind == "file_copy" and not op.overwrite)

    @property
    def dir_count(self) -> int:
        return sum(1 for op in self.operations if op.kind == "dir_copy")

    def to_public_dict(self, registry: Any) -> dict[str, Any]:
        def _label(bid: str) -> str:
            try:
                return registry.get(bid).label
            except Exception:
                return bid

        targets_by_id: dict[str, dict[str, Any]] = {}
        for bid in self.dest_backend_ids:
            targets_by_id[bid] = {
                "dest_backend": bid,
                "label": _label(bid),
                "total": 0,
                "dir_count": 0,
                "create_count": 0,
                "overwrite_count": 0,
                "overwrites": [],
                "creates": [],
                "dirs": [],
                "operations": [],
            }
        groups: dict[str, list[dict[str, Any]]] = {
            "dir_copy": [],
            "file_copy_create": [],
            "file_copy_overwrite": [],
        }
        for op in self.operations:
            op_dict = op.to_dict()
            bucket = targets_by_id.get(op.dest_backend_id)
            if bucket is not None:
                bucket["total"] += 1
                bucket["operations"].append(op_dict)
                if op.kind == "dir_copy":
                    bucket["dir_count"] += 1
                    bucket["dirs"].append(op.path)
                elif op.overwrite:
                    bucket["overwrite_count"] += 1
                    bucket["overwrites"].append(op.path)
                else:
                    bucket["create_count"] += 1
                    bucket["creates"].append(op.path)
            if op.kind == "dir_copy":
                groups["dir_copy"].append(op_dict)
            elif op.overwrite:
                groups["file_copy_overwrite"].append(op_dict)
            else:
                groups["file_copy_create"].append(op_dict)
        return {
            "generalized": True,
            "action": self.action,
            "kind": self.kind,
            "path": self.rel_path,
            "recursive": self.recursive,
            "source_backend": {
                "id": self.source_backend_id,
                "label": _label(self.source_backend_id),
            },
            "dest_backends": [
                {"id": bid, "label": _label(bid)}
                for bid in self.dest_backend_ids
            ],
            "total": self.total,
            "dir_count": self.dir_count,
            "create_count": self.create_count,
            "overwrite_count": self.overwrite_count,
            "skipped_matches": self.skipped_matches,
            "targets": [targets_by_id[bid] for bid in self.dest_backend_ids],
            "groups": groups,
        }


@dataclass(frozen=True)
class StoredGeneralizedPlan:
    token: str
    created_at: float
    snapshot: GeneralizedSyncPlanSnapshot


def _dest_is_case_sensitive(adapter: BaseBackendAdapter) -> bool:
    if adapter.is_local:
        return False
    return adapter.capabilities.case_sensitive is True


def _adapter_supports_entry_lookup(adapter: RcloneBackendAdapter) -> bool:
    """Return True only for remote providers whose ``NewObject`` returns ``ErrorIsDir``
    for directory targets (so file-vs-folder type conflicts fail closed rather than
    returning empty results like bucket-based object stores)."""
    return (adapter.provider_kind or "") in {"dropbox", "gdrive"}


def _is_unsupported_remote_item(item: dict[str, Any]) -> tuple[bool, str]:
    mime = str(item.get("MimeType") or "").strip().casefold()
    if mime == _GOOGLE_SHORTCUT_MIME:
        return True, "Provider shortcuts are not supported for sync."
    if mime.startswith(_GOOGLE_NATIVE_DOC_PREFIX) and mime != _GOOGLE_FOLDER_MIME:
        return True, "Provider native documents are not supported for sync."
    is_dir = bool(item.get("IsDir"))
    if is_dir:
        return False, ""
    raw_size = item.get("Size")
    if raw_size is None:
        return True, "Remote file size is unavailable."
    try:
        size_val = int(raw_size)
    except (TypeError, ValueError):
        return True, "Remote file size is invalid."
    if size_val < 0:
        return True, "Provider native or virtual items with negative size are not supported for sync."
    return False, ""


def _roots_overlap(a: BaseBackendAdapter, b: BaseBackendAdapter) -> bool:
    """Return True if two backend adapters point to the same or nested storage root."""
    if a.backend_type != b.backend_type:
        return False
    if isinstance(a, LocalBackendAdapter) and isinstance(b, LocalBackendAdapter):
        pa, pb = a.root_path, b.root_path
        return pa == pb or pa.is_relative_to(pb) or pb.is_relative_to(pa)
    if isinstance(a, RcloneBackendAdapter) and isinstance(b, RcloneBackendAdapter):
        ra_name, ra_sub = a.root.split(":", 1)
        rb_name, rb_sub = b.root.split(":", 1)
        if ra_name.casefold() != rb_name.casefold():
            return False
        case_sensitive = (a.capabilities.case_sensitive is True) and (b.capabilities.case_sensitive is True)
        sa = [p if case_sensitive else filename_compare_key(p) for p in ra_sub.strip("/").split("/") if p]
        sb = [p if case_sensitive else filename_compare_key(p) for p in rb_sub.strip("/").split("/") if p]
        shorter = min(len(sa), len(sb))
        return sa[:shorter] == sb[:shorter]
    return a.root == b.root


def _check_local_ancestors_no_reparse(root_path: Path, target_path: Path) -> None:
    """Verify root and every existing ancestor/leaf under root has no symlink/reparse point."""
    try:
        rel_parts = target_path.relative_to(root_path).parts
    except ValueError as exc:
        raise BrowserError(
            HTTPStatus.CONFLICT,
            f"Local path escapes configured local root {root_path.name!r}.",
        ) from exc
    current = root_path
    if _is_reparse_or_symlink(current):
        raise AmbiguousPathError("Configured local root is a symlink or reparse point.")
    for part in rel_parts:
        current = current / part
        if _is_reparse_or_symlink(current):
            raise AmbiguousPathError(f"Local path segment {part!r} is a symlink or reparse point.")


def _verify_local_target(adapter: LocalBackendAdapter, candidate: Path, rel_path: str) -> Path:
    root_path = adapter.root_path
    if not root_path.is_dir():
        raise BrowserError(HTTPStatus.BAD_REQUEST, f"Local backend {adapter.backend_id!r} root is unavailable.")
    try:
        rel_parts = candidate.relative_to(root_path).parts
    except ValueError as exc:
        raise BrowserError(
            HTTPStatus.CONFLICT,
            f"Local path is outside configured root for {rel_path!r}.",
        ) from exc
    if not rel_parts:
        raise BrowserError(
            HTTPStatus.CONFLICT,
            f"Local path cannot target backend root directly for {rel_path!r}.",
        )
    _check_local_ancestors_no_reparse(root_path, candidate)
    confined = safe_join_local(root_path, canonical_path(rel_parts))
    if confined.parts != candidate.parts:
        raise AmbiguousPathError(f"Local sync path {rel_path!r} resolves outside its bound location.")
    return confined


def _assert_entry_identity_matches(
    entry: BackendEntry,
    *,
    role: str,
    rel_path: str,
    backend_label: str,
    expected_size: int | None,
    expected_provider_id: str,
    expected_mtime: str,
    expected_local_stat: tuple[int, int, int, int] | None,
) -> None:
    """Verify live entry metadata/identity matches the planned snapshot (drift detection)."""
    if expected_size is not None and entry.size != int(expected_size):
        raise BrowserError(
            HTTPStatus.CONFLICT,
            f"{role} file size changed since planning for {rel_path!r} on {backend_label}. "
            "Please replan and confirm again.",
        )
    if expected_provider_id and entry.provider_id != expected_provider_id:
        raise BrowserError(
            HTTPStatus.CONFLICT,
            f"{role} provider object identity changed since planning for {rel_path!r} on {backend_label}. "
            "Please replan and confirm again.",
        )
    if expected_mtime and entry.mtime != expected_mtime:
        raise BrowserError(
            HTTPStatus.CONFLICT,
            f"{role} modification time changed since planning for {rel_path!r} on {backend_label}. "
            "Please replan and confirm again.",
        )
    if expected_local_stat is not None and entry.local_stat != expected_local_stat:
        raise BrowserError(
            HTTPStatus.CONFLICT,
            f"{role} local file identity changed since planning for {rel_path!r} on {backend_label}. "
            "Please replan and confirm again.",
        )


class GeneralizedSyncEngine:
    """Any-to-any explicit multi-target sync planner, revalidator, and executor."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._plan_lock = threading.Lock()
        self._plans: dict[str, StoredGeneralizedPlan] = {}

    # ------------------------------------------------------------------
    # Backend validation
    # ------------------------------------------------------------------

    def validate_endpoints(
        self,
        source_backend_id: str,
        dest_backend_ids: list[str] | tuple[str, ...],
    ) -> tuple[BaseBackendAdapter, tuple[BaseBackendAdapter, ...]]:
        registry = self.app.backend_registry
        source_adapter = registry.get(source_backend_id)
        if not source_adapter.capabilities.readable:
            raise BrowserError(
                HTTPStatus.FORBIDDEN,
                f"Source backend {source_adapter.backend_id!r} is not readable.",
            )
        if not dest_backend_ids:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "At least one destination backend is required.")
        seen: set[str] = set()
        dest_adapters: list[BaseBackendAdapter] = []
        for raw_dest in dest_backend_ids:
            dest_adapter = registry.get(raw_dest)
            if dest_adapter.backend_id == source_adapter.backend_id:
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    f"Self-copy is not allowed (source and destination are both {source_adapter.backend_id!r}).",
                )
            if dest_adapter.backend_id in seen:
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    f"Duplicate destination backend {dest_adapter.backend_id!r}.",
                )
            if not dest_adapter.capabilities.writable:
                raise BrowserError(
                    HTTPStatus.FORBIDDEN,
                    f"Destination backend {dest_adapter.backend_id!r} does not allow writes.",
                )
            if _roots_overlap(source_adapter, dest_adapter):
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    f"Source {source_adapter.backend_id!r} and destination {dest_adapter.backend_id!r} have overlapping roots.",
                )
            for existing_dest in dest_adapters:
                if _roots_overlap(existing_dest, dest_adapter):
                    raise BrowserError(
                        HTTPStatus.BAD_REQUEST,
                        f"Destinations {existing_dest.backend_id!r} and {dest_adapter.backend_id!r} have overlapping roots.",
                    )
            seen.add(dest_adapter.backend_id)
            dest_adapters.append(dest_adapter)
        return source_adapter, tuple(dest_adapters)

    # ------------------------------------------------------------------
    # Live directory listing & binding (never trusts warm read caches)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_remote_entries(items: list[dict[str, Any]]) -> dict[str, BackendEntry]:
        siblings = remote_siblings(items, include_ignored=False)
        entries: dict[str, BackendEntry] = {}
        for name, raw_list in siblings.items():
            raw = raw_list[0]
            is_dir = bool(raw.get("IsDir"))
            dup = len(raw_list) > 1
            unsupported, reason = _is_unsupported_remote_item(raw)
            size_val: int | None = None
            if not is_dir and not unsupported:
                size_val = int(raw.get("Size"))
            mtime_val = str(raw.get("ModTime") or "")
            provider_id_val = str(raw.get("ID") or "")
            entries[name] = BackendEntry(
                canonical_name=name,
                raw_name=name,
                is_dir=is_dir,
                size=size_val,
                physical_path=None,
                duplicate=dup,
                unsupported=unsupported,
                unsupported_reason=reason,
                mtime=mtime_val,
                provider_id=provider_id_val,
            )
        return entries

    def _supports_recursive_lsjson(self) -> bool:
        rclone = self.app.rclone
        if isinstance(rclone, RcloneClient):
            return True
        if bool(getattr(rclone, "supports_recursive_lsjson", False)):
            return True
        lsjson_fn = getattr(rclone, "lsjson", None)
        return callable(lsjson_fn) and _accepts_kwarg(lsjson_fn, "recursive")

    def _supports_lsjson_entry(self) -> bool:
        rclone = self.app.rclone
        if isinstance(rclone, RcloneClient):
            return True
        return bool(getattr(rclone, "supports_lsjson_entry", False)) and callable(
            getattr(rclone, "lsjson_entry", None)
        )

    def _probe_remote_file_entry(
        self,
        adapter: RcloneBackendAdapter,
        parent_rel: str,
        name: str,
        *,
        cancel_token: RcloneCancelToken | None = None,
    ) -> dict[str, BackendEntry]:
        """Run a live O(1) lookup for a single direct child file on ``adapter``."""
        target = remote_target(adapter.root, parent_rel)
        extra_args = rclone_lsjson_flags_for_adapter(adapter)
        lsjson_entry_fn = self.app.rclone.lsjson_entry
        kwargs: dict[str, Any] = {}
        if extra_args and _accepts_kwarg(lsjson_entry_fn, "extra_args"):
            kwargs["extra_args"] = extra_args
        if cancel_token is not None and _accepts_kwarg(lsjson_entry_fn, "cancel_token"):
            kwargs["cancel_token"] = cancel_token
        items = lsjson_entry_fn(target, name, **kwargs)
        if not isinstance(items, list):
            raise BrowserError(
                HTTPStatus.BAD_GATEWAY,
                f"Backend {adapter.label} file lookup returned unexpected data.",
            )
        return self._parse_remote_entries(items)

    def _prefetch_remote_tree_recursive(
        self,
        adapter: RcloneBackendAdapter,
        root_rel: str,
        *,
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        allow_missing: bool = True,
    ) -> bool:
        """Bulk-populate ``remote_cache`` for ``root_rel`` and all descendants in a single
        ``rclone lsjson -R`` call. Returns ``True`` when the tree was populated (or confirmed
        missing), ``False`` when callers should fall back to per-folder listing."""
        if not self._supports_recursive_lsjson():
            return False
        target = remote_target(adapter.root, root_rel)
        extra_args = list(rclone_lsjson_flags_for_adapter(adapter))
        lsjson_fn = self.app.rclone.lsjson
        kwargs: dict[str, Any] = {}
        if _accepts_kwarg(lsjson_fn, "bypass_singleflight"):
            kwargs["bypass_singleflight"] = True
        if _accepts_kwarg(lsjson_fn, "recursive"):
            kwargs["recursive"] = True
            if extra_args and _accepts_kwarg(lsjson_fn, "extra_args"):
                kwargs["extra_args"] = tuple(extra_args)
        elif _accepts_kwarg(lsjson_fn, "extra_args"):
            if "-R" not in extra_args and "--recursive" not in extra_args:
                extra_args.append("-R")
            kwargs["extra_args"] = tuple(extra_args)
        else:
            return False
        try:
            items = lsjson_fn(target, **kwargs)
        except BrowserError as exc:
            if allow_missing and is_directory_not_found_message(exc.message):
                remote_cache[(adapter.backend_id, root_rel)] = ({}, False)
                return True
            return False
        except Exception:
            return False
        if not isinstance(items, list):
            return False

        dir_raw_items: dict[str, list[dict[str, Any]]] = {root_rel: []}
        for raw in items:
            if not isinstance(raw, dict):
                continue
            raw_path = str(raw.get("Path") or raw.get("Name") or "").replace("\\", "/").strip("/")
            if not raw_path:
                continue
            parts = [seg for seg in raw_path.split("/") if seg]
            if not parts:
                continue
            # Skip anything nested inside an ignored directory.
            if any(is_ignored_name(seg) for seg in parts[:-1]):
                continue
            leaf_name = parts[-1]
            parent_rel = root_rel
            for ancestor_seg in parts[:-1]:
                parent_rel = child_canonical_path(parent_rel, ancestor_seg)
                dir_raw_items.setdefault(parent_rel, [])
            normalized = dict(raw)
            normalized["Name"] = leaf_name
            normalized["Path"] = leaf_name
            dir_raw_items.setdefault(parent_rel, []).append(normalized)
            if bool(raw.get("IsDir")) and not is_ignored_name(leaf_name):
                child_dir_rel = child_canonical_path(parent_rel, leaf_name)
                dir_raw_items.setdefault(child_dir_rel, [])

        for dir_rel, raw_list in dir_raw_items.items():
            remote_cache[(adapter.backend_id, dir_rel)] = (
                self._parse_remote_entries(raw_list),
                True,
            )
        return True

    def _prefetch_remote_trees_parallel(
        self,
        adapters: list[RcloneBackendAdapter],
        root_rel: str,
        *,
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        allow_missing_by_backend: dict[str, bool],
    ) -> dict[str, bool]:
        if not adapters or not self._supports_recursive_lsjson():
            return {}
        results: dict[str, bool] = {}
        local_caches: dict[str, dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]]] = {
            ad.backend_id: {} for ad in adapters
        }

        def _run_one(ad: RcloneBackendAdapter) -> tuple[str, bool]:
            ok = self._prefetch_remote_tree_recursive(
                ad,
                root_rel,
                remote_cache=local_caches[ad.backend_id],
                allow_missing=allow_missing_by_backend.get(ad.backend_id, True),
            )
            return ad.backend_id, ok

        if len(adapters) == 1:
            bid, ok = _run_one(adapters[0])
            results[bid] = ok
        else:
            with ThreadPoolExecutor(max_workers=len(adapters)) as pool:
                for bid, ok in pool.map(_run_one, adapters):
                    results[bid] = ok

        for bid, ok in results.items():
            if ok:
                remote_cache.update(local_caches[bid])
        return results

    def _list_remote_dir_live(
        self,
        adapter: RcloneBackendAdapter,
        rel_dir: str,
        *,
        cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        allow_missing: bool = True,
        allow_singleflight: bool = False,
    ) -> tuple[dict[str, BackendEntry], bool]:
        key = (adapter.backend_id, rel_dir)
        cached = cache.get(key)
        if cached is not None:
            return cached
        target = remote_target(adapter.root, rel_dir)
        extra_args = rclone_lsjson_flags_for_adapter(adapter)
        lsjson_fn = self.app.rclone.lsjson
        kwargs: dict[str, Any] = {}
        if _accepts_kwarg(lsjson_fn, "bypass_singleflight"):
            kwargs["bypass_singleflight"] = not allow_singleflight
        if extra_args and _accepts_kwarg(lsjson_fn, "extra_args"):
            kwargs["extra_args"] = extra_args
        try:
            items = lsjson_fn(target, **kwargs)
        except BrowserError as exc:
            if allow_missing and is_directory_not_found_message(exc.message):
                result: tuple[dict[str, BackendEntry], bool] = ({}, False)
                cache[key] = result
                return result
            raise
        except ValueError as exc:
            raise BrowserError(
                HTTPStatus.BAD_GATEWAY,
                f"Backend {adapter.label} listing returned invalid JSON.",
            ) from exc
        if not isinstance(items, list):
            raise BrowserError(
                HTTPStatus.BAD_GATEWAY,
                f"Backend {adapter.label} listing returned unexpected data.",
            )
        entries = self._parse_remote_entries(items)
        result = (entries, True)
        cache[key] = result
        return result

    def _list_remote_dir_for_binding(
        self,
        adapter: RcloneBackendAdapter,
        rel_dir: str,
        *,
        is_leaf: bool,
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        ancestor_cache: tuple[dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]], Any] | None = None,
        allow_missing: bool = False,
        cache_leaf: bool = False,
        allow_singleflight: bool = False,
    ) -> tuple[dict[str, BackendEntry], bool]:
        """List a remote directory for binding resolution.

        Leaf parent directories (``is_leaf=True``) are listed live by default so every
        file write re-verifies current source and destination identity.
        Non-leaf ancestor directories (and attempt-1 ``dir_copy`` batch guards via
        ``cache_leaf=True``) may reuse a batch-scoped ``ancestor_cache`` to avoid
        O(N * depth) redundant lsjson calls.
        """
        if (not is_leaf or cache_leaf) and ancestor_cache is not None:
            cache_dict, cache_lock = ancestor_cache
            key = (adapter.backend_id, rel_dir)
            with cache_lock:
                cached = cache_dict.get(key)
            if cached is not None:
                remote_cache[key] = cached
                return cached
            result = self._list_remote_dir_live(
                adapter,
                rel_dir,
                cache=remote_cache,
                allow_missing=allow_missing,
                allow_singleflight=allow_singleflight,
            )
            if result[1]:
                with cache_lock:
                    cache_dict[key] = result
            return result
        return self._list_remote_dir_live(
            adapter,
            rel_dir,
            cache=remote_cache,
            allow_missing=allow_missing,
            allow_singleflight=allow_singleflight,
        )

    @staticmethod
    def _invalidate_ancestor_cache_for_prefix(
        ancestor_cache: tuple[dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]], Any] | None,
        backend_id: str,
        prefix: str,
    ) -> None:
        if ancestor_cache is None:
            return
        cache_dict, cache_lock = ancestor_cache
        parent_rel = parent_canonical_path(prefix)
        leaf_name = canonical_basename(prefix)
        with cache_lock:
            parent_cached = cache_dict.get((backend_id, parent_rel))
            if parent_cached is not None and parent_cached[1] and leaf_name:
                # Patch the newly created directory into the cached parent listing in-place
                # so sibling/child batch jobs reuse the parent listing without re-listing it.
                updated_entries = dict(parent_cached[0])
                if leaf_name not in updated_entries:
                    updated_entries[leaf_name] = BackendEntry(
                        canonical_name=leaf_name,
                        raw_name=leaf_name,
                        is_dir=True,
                        size=None,
                        physical_path=None,
                    )
                    cache_dict[(backend_id, parent_rel)] = (updated_entries, True)
            else:
                cache_dict.pop((backend_id, parent_rel), None)
            # Mark the newly created directory itself as existing & empty if not yet cached.
            existing_prefix = cache_dict.get((backend_id, prefix))
            if existing_prefix is None or not existing_prefix[1]:
                cache_dict[(backend_id, prefix)] = ({}, True)

    def _list_local_dir_live(
        self,
        adapter: LocalBackendAdapter,
        local_dir: Path,
        *,
        cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
    ) -> tuple[dict[str, BackendEntry], bool]:
        key = (adapter.backend_id, str(local_dir))
        cached = cache.get(key)
        if cached is not None:
            return cached
        if _is_reparse_or_symlink(local_dir):
            raise AmbiguousPathError(f"Local directory {local_dir.name!r} is a symlink or reparse point.")
        if not local_dir.exists():
            result: tuple[dict[str, BackendEntry], bool] = ({}, False)
            cache[key] = result
            return result
        if not local_dir.is_dir():
            raise AmbiguousPathError(f"Local path {local_dir.name!r} is not a directory.")
        entries: dict[str, BackendEntry] = {}
        for child in local_dir.iterdir():
            if is_ignored_name(child.name):
                continue
            decoded = decode_rclone_literal_escapes(child.name)
            st = os.lstat(child)
            if _stat_is_reparse_or_symlink(st, child):
                entries[child.name] = BackendEntry(
                    canonical_name=decoded,
                    raw_name=child.name,
                    is_dir=False,
                    size=None,
                    physical_path=child,
                    unsupported=True,
                    unsupported_reason=f"Local symlink or reparse point {child.name!r} is not supported for sync.",
                )
                continue
            is_dir = _stat.S_ISDIR(st.st_mode)
            stat_id = None if is_dir else (int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))
            size_val = None if is_dir else int(st.st_size)
            entries[child.name] = BackendEntry(
                canonical_name=decoded,
                raw_name=child.name,
                is_dir=is_dir,
                size=size_val,
                physical_path=child,
                local_stat=stat_id,
            )
        result = (entries, True)
        cache[key] = result
        return result

    def _source_sibling_names_at(
        self,
        source_adapter: BaseBackendAdapter | None,
        parent_rel: str,
        *,
        fallback_seg: str,
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        local_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
    ) -> list[str]:
        """Return the complete list of canonical sibling names on ``source_adapter`` at ``parent_rel``."""
        if source_adapter is None:
            return [fallback_seg]
        if isinstance(source_adapter, RcloneBackendAdapter):
            entries, exists = self._list_remote_dir_live(
                source_adapter,
                parent_rel,
                cache=remote_cache,
                allow_missing=True,
            )
            if not exists:
                return [fallback_seg]
            names = [e.canonical_name for e in entries.values()]
            if fallback_seg not in names:
                names.append(fallback_seg)
            return names
        assert isinstance(source_adapter, LocalBackendAdapter)
        _, _, parent_local = self._resolve_source_entry(
            source_adapter,
            parent_rel,
            expect_dir=True,
            remote_cache=remote_cache,
            local_cache=local_cache,
        )
        if parent_local is None:
            return [fallback_seg]
        entries, exists = self._list_local_dir_live(source_adapter, parent_local, cache=local_cache)
        if not exists:
            return [fallback_seg]
        names = [e.canonical_name for e in entries.values()]
        if fallback_seg not in names:
            names.append(fallback_seg)
        return names

    def _resolve_source_entry(
        self,
        adapter: BaseBackendAdapter,
        rel_path: str,
        *,
        expect_dir: bool | None,
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        local_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        ancestor_cache: tuple[dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]], Any] | None = None,
        cache_leaf: bool = False,
        allow_singleflight: bool = False,
        prefer_entry_lookup: bool = False,
        cancel_token: RcloneCancelToken | None = None,
    ) -> tuple[str, BackendEntry | None, Path | None]:
        """Resolve an existing canonical path on the source backend live.

        Returns ``(canonical_rel, entry_or_None_for_root, local_path_or_None)``.
        """
        segments = logical_segments(rel_path) if rel_path else []
        if isinstance(adapter, LocalBackendAdapter):
            if not adapter.root_path.is_dir():
                raise MissingPathError(f"Source backend {adapter.label!r} root folder not found.")
            if _is_reparse_or_symlink(adapter.root_path):
                raise AmbiguousPathError(f"Source backend {adapter.label!r} root is a symlink or reparse point.")
            if not segments:
                return "", None, adapter.root_path
            current_dir = adapter.root_path
            current_entry: BackendEntry | None = None
            resolved_segments: list[str] = []
            for idx, seg in enumerate(segments):
                if is_ignored_name(seg):
                    raise MissingPathError(f"Source path {rel_path!r} not found.")
                entries, exists = self._list_local_dir_live(adapter, current_dir, cache=local_cache)
                if not exists:
                    raise MissingPathError(f"Source folder {rel_path!r} not found on {adapter.label}.")
                matched_entry = self._match_local_source_segment(seg, entries)
                if matched_entry is None:
                    raise MissingPathError(f"Source path {rel_path!r} not found on {adapter.label}.")
                if matched_entry.unsupported:
                    raise UnsupportedPathError(matched_entry.unsupported_reason or f"Unsupported source {rel_path!r}.")
                assert matched_entry.physical_path is not None
                _verify_local_target(
                    adapter,
                    matched_entry.physical_path,
                    child_canonical_path(canonical_path(resolved_segments), matched_entry.canonical_name),
                )
                is_leaf = idx == len(segments) - 1
                if not is_leaf and not matched_entry.is_dir:
                    raise AmbiguousPathError(f"Source parent {seg!r} is a file on {adapter.label}.")
                if is_leaf and expect_dir is not None and matched_entry.is_dir != expect_dir:
                    raise AmbiguousPathError(f"Source item type mismatch for {rel_path!r} on {adapter.label}.")
                resolved_segments.append(matched_entry.canonical_name)
                current_entry = matched_entry
                current_dir = matched_entry.physical_path
            return canonical_path(resolved_segments), current_entry, current_dir

        assert isinstance(adapter, RcloneBackendAdapter)
        if not segments:
            self._list_remote_dir_live(adapter, "", cache=remote_cache, allow_missing=True)
            return "", None, None
        parent_rel = ""
        current_entry = None
        for idx, seg in enumerate(segments):
            if is_ignored_name(seg):
                raise MissingPathError(f"Source path {rel_path!r} not found.")
            is_leaf = idx == len(segments) - 1
            if (
                is_leaf
                and prefer_entry_lookup
                and expect_dir is False
                and not cache_leaf
                and self._supports_lsjson_entry()
                and _adapter_supports_entry_lookup(adapter)
                and not any(ch in seg for ch in ("\n", "\r", "\x00"))
            ):
                entries = self._probe_remote_file_entry(
                    adapter,
                    parent_rel,
                    seg,
                    cancel_token=cancel_token,
                )
                exists = True
            else:
                # Note: RcloneClient.lsjson does not accept cancel_token so singleflight
                # cancellation semantics remain unchanged for ancestor/fallback listings.
                entries, exists = self._list_remote_dir_for_binding(
                    adapter,
                    parent_rel,
                    is_leaf=is_leaf,
                    remote_cache=remote_cache,
                    ancestor_cache=ancestor_cache,
                    allow_missing=False if parent_rel else True,
                    cache_leaf=cache_leaf,
                    allow_singleflight=allow_singleflight,
                )
            if not exists:
                raise MissingPathError(f"Source path {rel_path!r} not found on {adapter.label}.")
            matched_entry = self._match_remote_segment(adapter, seg, entries)
            if matched_entry is None:
                raise MissingPathError(f"Source path {rel_path!r} not found on {adapter.label}.")
            if matched_entry.duplicate:
                raise AmbiguousPathError(
                    f"Source path {rel_path!r} is ambiguous: duplicate sibling {seg!r} on {adapter.label}."
                )
            if matched_entry.unsupported:
                raise UnsupportedPathError(matched_entry.unsupported_reason or f"Unsupported source {rel_path!r}.")
            if not is_leaf and not matched_entry.is_dir:
                raise AmbiguousPathError(f"Source parent {seg!r} is a file on {adapter.label}.")
            if is_leaf and expect_dir is not None and matched_entry.is_dir != expect_dir:
                raise AmbiguousPathError(f"Source item type mismatch for {rel_path!r} on {adapter.label}.")
            parent_rel = child_canonical_path(parent_rel, matched_entry.canonical_name)
            current_entry = matched_entry
        return parent_rel, current_entry, None

    @staticmethod
    def _match_local_source_segment(seg: str, entries: dict[str, BackendEntry]) -> BackendEntry | None:
        if seg in entries:
            return entries[seg]
        decoded = decode_rclone_literal_escapes(seg)
        # Check exact canonical match across entries before falling back to compatibility matcher.
        canonical_matches = [e for e in entries.values() if e.canonical_name == decoded]
        if len(canonical_matches) > 1:
            raise AmbiguousPathError(f"Local sibling canonical name match is ambiguous for {seg!r}.")
        if len(canonical_matches) == 1:
            return canonical_matches[0]
        locals_map = {name: entry.physical_path for name, entry in entries.items() if entry.physical_path is not None}
        pairing = match_sibling_names([decoded], locals_map)
        if pairing.ambiguous:
            raise AmbiguousPathError(f"Local sibling name match is ambiguous for {seg!r}.")
        matched_name = pairing.matched_names().get(decoded)
        if matched_name is not None:
            return entries[matched_name]
        return None

    @staticmethod
    def _match_remote_segment(
        adapter: RcloneBackendAdapter,
        seg: str,
        entries: dict[str, BackendEntry],
    ) -> BackendEntry | None:
        exact = entries.get(seg)
        if exact is not None:
            return exact
        if _dest_is_case_sensitive(adapter):
            return None
        seg_key = filename_compare_key(seg)
        matches = [entry for name, entry in entries.items() if filename_compare_key(name) == seg_key]
        if len(matches) > 1:
            raise AmbiguousPathError(f"Sibling name match is ambiguous for {seg!r} on {adapter.label}.")
        return matches[0] if matches else None

    def _resolve_dest_binding(
        self,
        dest_adapter: BaseBackendAdapter,
        rel_path: str,
        *,
        is_dir: bool,
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        local_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        source_adapter: BaseBackendAdapter | None = None,
        ancestor_cache: tuple[dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]], Any] | None = None,
        cache_leaf: bool = False,
        allow_singleflight: bool = False,
        prefer_entry_lookup: bool = False,
        cancel_token: RcloneCancelToken | None = None,
    ) -> tuple[str, BackendEntry | None, bool, tuple[str, ...]]:
        """Resolve destination target for ``rel_path`` live using complete sibling reservation.

        Returns ``(dest_target_str, existing_entry_or_None, dest_parent_exists, missing_dir_prefixes)``.
        Raises ``AmbiguousPathError`` on type conflicts/duplicates/collisions and
        ``UnsupportedPathError`` if the path cannot be safely represented.
        """
        segments = logical_segments(rel_path)
        if not segments:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Destination path cannot be empty.")

        missing_prefixes: list[str] = []

        if isinstance(dest_adapter, LocalBackendAdapter):
            if not dest_adapter.root_path.is_dir():
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    f"Destination backend {dest_adapter.label!r} root folder is unavailable.",
                )
            if _is_reparse_or_symlink(dest_adapter.root_path):
                raise AmbiguousPathError(
                    f"Destination backend {dest_adapter.label!r} root is a symlink or reparse point."
                )
            current_dir: Path | None = dest_adapter.root_path
            built_parts: list[str] = []
            parent_rel = ""
            parent_exists = True
            for idx, seg in enumerate(segments):
                is_leaf = idx == len(segments) - 1
                cur_rel = child_canonical_path(parent_rel, seg)
                if current_dir is None:
                    built_parts.append(seg)
                    safe_join_local(dest_adapter.root_path, canonical_path(built_parts))
                    if not is_leaf or is_dir:
                        missing_prefixes.append(cur_rel)
                    if is_leaf:
                        return str(dest_adapter.root_path.joinpath(*built_parts)), None, False, tuple(missing_prefixes)
                    parent_rel = cur_rel
                    continue

                entries, exists = self._list_local_dir_live(dest_adapter, current_dir, cache=local_cache)
                if not exists:
                    parent_exists = False
                    current_dir = None
                    built_parts.append(seg)
                    safe_join_local(dest_adapter.root_path, canonical_path(built_parts))
                    if not is_leaf or is_dir:
                        missing_prefixes.append(cur_rel)
                    if is_leaf:
                        return str(dest_adapter.root_path.joinpath(*built_parts)), None, False, tuple(missing_prefixes)
                    parent_rel = cur_rel
                    continue

                # Complete sibling reservation: pass ALL source siblings at parent_rel so
                # translated names (e.g. track?.mp3) cannot steal an exact sibling (track？.mp3).
                all_source_siblings = self._source_sibling_names_at(
                    source_adapter,
                    parent_rel,
                    fallback_seg=seg,
                    remote_cache=remote_cache,
                    local_cache=local_cache,
                )
                locals_map = {name: entry.physical_path for name, entry in entries.items() if entry.physical_path is not None}
                pairing = match_sibling_names(all_source_siblings, locals_map)
                ambiguous_remote = {name for conflict in pairing.ambiguous for name in conflict.remote_names}
                if seg in ambiguous_remote:
                    raise AmbiguousPathError(
                        f"Destination sibling name match is ambiguous for {rel_path!r} on {dest_adapter.label}."
                    )
                matches = pairing.matched_names()
                matched_name = matches.get(seg)
                if matched_name is not None:
                    entry = entries[matched_name]
                    if entry.unsupported:
                        raise UnsupportedPathError(
                            entry.unsupported_reason or f"Unsupported destination entry {rel_path!r}."
                        )
                    assert entry.physical_path is not None
                    built_parts.append(matched_name)
                    _verify_local_target(dest_adapter, entry.physical_path, rel_path)
                    if not is_leaf:
                        if not entry.is_dir:
                            raise AmbiguousPathError(
                                f"Destination parent {seg!r} is a file (type conflict) on {dest_adapter.label}."
                            )
                        current_dir = entry.physical_path
                    else:
                        if entry.is_dir != is_dir:
                            raise AmbiguousPathError(
                                f"File and folder type conflict for {rel_path!r} on {dest_adapter.label}."
                            )
                        return str(entry.physical_path), entry, True, tuple(missing_prefixes)
                else:
                    # Reject if seg collides by compare-key with any unmatched source sibling
                    # OR any existing local sibling (paired or unpaired!).
                    seg_key = filename_compare_key(seg)
                    unmatched_key_count = sum(
                        1 for name in pairing.unmatched_remote if filename_compare_key(name) == seg_key
                    )
                    if unmatched_key_count > 1:
                        raise AmbiguousPathError(
                            f"Multiple unmatched source siblings collide on local destination {dest_adapter.label} for {rel_path!r}."
                        )
                    if any(filename_compare_key(existing_name) == seg_key for existing_name in entries):
                        raise AmbiguousPathError(
                            f"Destination sibling collision for {rel_path!r} on {dest_adapter.label}."
                        )
                    built_parts.append(seg)
                    try:
                        confined = safe_join_local(dest_adapter.root_path, canonical_path(built_parts))
                    except UnsupportedPathError as exc:
                        raise UnsupportedPathError(
                            f"{seg!r} cannot be represented on local backend {dest_adapter.label!r}."
                        ) from exc
                    candidate = current_dir / seg
                    try:
                        candidate.lstat()
                    except FileNotFoundError:
                        pass
                    else:
                        raise AmbiguousPathError(
                            f"Local destination {seg!r} aliases an existing entry on {dest_adapter.label}."
                        )
                    if confined.parts != candidate.parts:
                        raise AmbiguousPathError(
                            f"Local destination {rel_path!r} resolves outside its bound location."
                        )
                    if not is_leaf or is_dir:
                        missing_prefixes.append(cur_rel)
                    if not is_leaf:
                        parent_exists = False
                        current_dir = None
                    else:
                        return str(candidate), None, parent_exists, tuple(missing_prefixes)
                parent_rel = cur_rel
            raise BrowserError(HTTPStatus.INTERNAL_SERVER_ERROR, "Unreachable local destination state.")

        assert isinstance(dest_adapter, RcloneBackendAdapter)
        parent_rel = ""
        source_parent_rel = ""
        parent_exists = True
        for idx, seg in enumerate(segments):
            is_leaf = idx == len(segments) - 1
            if not parent_exists:
                parent_rel = child_canonical_path(parent_rel, seg)
                source_parent_rel = child_canonical_path(source_parent_rel, seg)
                if not is_leaf or is_dir:
                    missing_prefixes.append(parent_rel)
                if is_leaf:
                    return remote_target(dest_adapter.root, parent_rel), None, False, tuple(missing_prefixes)
                continue
            if (
                is_leaf
                and prefer_entry_lookup
                and not is_dir
                and not cache_leaf
                and not isinstance(source_adapter, LocalBackendAdapter)
                and _dest_is_case_sensitive(dest_adapter)
                and self._supports_lsjson_entry()
                and _adapter_supports_entry_lookup(dest_adapter)
                and not any(ch in seg for ch in ("\n", "\r", "\x00"))
            ):
                # Only use targeted entry lookup on case-sensitive, ErrorIsDir-verified
                # remote destinations for non-local sources:
                # - Case-insensitive destinations (e.g. Dropbox) echo queried casing and
                #   cannot detect NFKC-equivalent siblings server-side.
                # - Local -> remote requires complete sibling reservation when missing, so
                #   skipping entry lookup avoids an extra wasted RPC per new file.
                # - Bucket stores without ErrorIsDir must keep full directory listings to
                #   detect file-vs-folder type conflicts.
                entries = self._probe_remote_file_entry(
                    dest_adapter,
                    parent_rel,
                    seg,
                    cancel_token=cancel_token,
                )
                exists = True
            else:
                # Note: RcloneClient.lsjson does not accept cancel_token so singleflight
                # cancellation semantics remain unchanged for ancestor/fallback listings.
                entries, exists = self._list_remote_dir_for_binding(
                    dest_adapter,
                    parent_rel,
                    is_leaf=is_leaf,
                    remote_cache=remote_cache,
                    ancestor_cache=ancestor_cache,
                    allow_missing=True,
                    cache_leaf=cache_leaf,
                    allow_singleflight=allow_singleflight,
                )
            if not exists:
                parent_exists = False
                parent_rel = child_canonical_path(parent_rel, seg)
                source_parent_rel = child_canonical_path(source_parent_rel, seg)
                if not is_leaf or is_dir:
                    missing_prefixes.append(parent_rel)
                if is_leaf:
                    return remote_target(dest_adapter.root, parent_rel), None, False, tuple(missing_prefixes)
                continue
            matched = self._match_remote_segment(dest_adapter, seg, entries)
            if matched is None and isinstance(source_adapter, LocalBackendAdapter) and entries:
                all_local_siblings = self._source_sibling_names_at(
                    source_adapter,
                    source_parent_rel,
                    fallback_seg=seg,
                    remote_cache=remote_cache,
                    local_cache=local_cache,
                )
                pairing = match_sibling_names(list(entries.keys()), all_local_siblings)
                ambiguous_local = {name for conflict in pairing.ambiguous for name in conflict.local_names}
                if seg in ambiguous_local:
                    raise AmbiguousPathError(
                        f"Destination sibling name match is ambiguous for {rel_path!r} on {dest_adapter.label}."
                    )
                matched_by_local = {
                    local_name: remote_name
                    for remote_name, local_name in pairing.matched_names().items()
                }
                matched_remote_name = matched_by_local.get(seg)
                if matched_remote_name is not None:
                    matched = entries[matched_remote_name]
            if matched is not None:
                if matched.duplicate:
                    raise AmbiguousPathError(
                        f"Destination path {rel_path!r} is ambiguous: duplicate sibling {seg!r} on {dest_adapter.label}."
                    )
                if matched.unsupported:
                    raise UnsupportedPathError(
                        matched.unsupported_reason or f"Unsupported destination entry {rel_path!r} on {dest_adapter.label}."
                    )
                parent_rel = child_canonical_path(parent_rel, matched.canonical_name)
                source_parent_rel = child_canonical_path(source_parent_rel, seg)
                if not is_leaf:
                    if not matched.is_dir:
                        raise AmbiguousPathError(
                            f"Destination parent {seg!r} is a file (type conflict) on {dest_adapter.label}."
                        )
                else:
                    if matched.is_dir != is_dir:
                        raise AmbiguousPathError(
                            f"File and folder type conflict for {rel_path!r} on {dest_adapter.label}."
                        )
                    return remote_target(dest_adapter.root, parent_rel), matched, True, tuple(missing_prefixes)
            else:
                parent_rel = child_canonical_path(parent_rel, seg)
                source_parent_rel = child_canonical_path(source_parent_rel, seg)
                if not is_leaf or is_dir:
                    missing_prefixes.append(parent_rel)
                if not is_leaf:
                    parent_exists = False
                else:
                    return remote_target(dest_adapter.root, parent_rel), None, True, tuple(missing_prefixes)
        raise BrowserError(HTTPStatus.INTERNAL_SERVER_ERROR, "Unreachable remote destination state.")

    # ------------------------------------------------------------------
    # Single-file and recursive batch planning
    # ------------------------------------------------------------------

    def build_single_file_plan(
        self,
        rel_path: str,
        source_backend_id: str,
        dest_backend_ids: list[str] | tuple[str, ...],
        *,
        force_overwrite: bool = False,
    ) -> GeneralizedSyncPlanSnapshot:
        if not rel_path:
            raise MissingPathError("Sync file path is required.")
        source_adapter, dest_adapters = self.validate_endpoints(source_backend_id, dest_backend_ids)
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
        local_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}

        resolved_rel, src_entry, src_local = self._resolve_source_entry(
            source_adapter,
            rel_path,
            expect_dir=False,
            remote_cache=remote_cache,
            local_cache=local_cache,
        )
        assert src_entry is not None and src_entry.size is not None
        source_target = (
            str(src_local)
            if isinstance(source_adapter, LocalBackendAdapter) and src_local is not None
            else remote_target(source_adapter.root, resolved_rel)
        )
        operations: list[GeneralizedSyncOp] = []
        skipped_matches = 0
        for dest_adapter in dest_adapters:
            dest_target, dest_entry, dest_parent_exists, _ = self._resolve_dest_binding(
                dest_adapter,
                resolved_rel,
                is_dir=False,
                remote_cache=remote_cache,
                local_cache=local_cache,
                source_adapter=source_adapter,
            )
            if dest_entry is not None:
                if dest_entry.size == src_entry.size and not force_overwrite:
                    skipped_matches += 1
                    continue
                operations.append(
                    GeneralizedSyncOp(
                        kind="file_copy",
                        path=resolved_rel,
                        source_backend_id=source_adapter.backend_id,
                        dest_backend_id=dest_adapter.backend_id,
                        source_target=source_target,
                        dest_target=dest_target,
                        source_size=src_entry.size,
                        dest_exists=True,
                        dest_size=dest_entry.size,
                        overwrite=True,
                        source_status="differs_on_dest",
                        dest_parent_exists=dest_parent_exists,
                        source_mtime=src_entry.mtime,
                        source_provider_id=src_entry.provider_id,
                        source_local_stat=src_entry.local_stat,
                        dest_mtime=dest_entry.mtime,
                        dest_provider_id=dest_entry.provider_id,
                        dest_local_stat=dest_entry.local_stat,
                    )
                )
            else:
                operations.append(
                    GeneralizedSyncOp(
                        kind="file_copy",
                        path=resolved_rel,
                        source_backend_id=source_adapter.backend_id,
                        dest_backend_id=dest_adapter.backend_id,
                        source_target=source_target,
                        dest_target=dest_target,
                        source_size=src_entry.size,
                        dest_exists=False,
                        dest_size=None,
                        overwrite=False,
                        source_status="missing_on_dest",
                        dest_parent_exists=dest_parent_exists,
                        source_mtime=src_entry.mtime,
                        source_provider_id=src_entry.provider_id,
                        source_local_stat=src_entry.local_stat,
                    )
                )
        return GeneralizedSyncPlanSnapshot(
            rel_path=resolved_rel,
            action="copy_file",
            kind="file",
            recursive=False,
            source_backend_id=source_adapter.backend_id,
            source_root=source_adapter.root,
            source_fingerprint=source_adapter.fingerprint,
            dest_backend_ids=tuple(d.backend_id for d in dest_adapters),
            dest_roots=tuple((d.backend_id, d.root) for d in dest_adapters),
            dest_fingerprints=tuple((d.backend_id, d.fingerprint) for d in dest_adapters),
            operations=tuple(operations),
            skipped_matches=skipped_matches,
            requested_rel_path=rel_path,
        )

    def build_batch_plan_snapshot(
        self,
        rel_path: str,
        source_backend_id: str,
        dest_backend_ids: list[str] | tuple[str, ...],
        *,
        recursive: bool,
        kind: str = "folder",
        status_id: str | None = None,
    ) -> GeneralizedSyncPlanSnapshot:
        if kind == "file":
            return self.build_single_file_plan(rel_path, source_backend_id, dest_backend_ids)
        if kind != "folder":
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported sync kind.")

        source_adapter, dest_adapters = self.validate_endpoints(source_backend_id, dest_backend_ids)
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
        local_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}

        root_rel, _, root_local = self._resolve_source_entry(
            source_adapter,
            rel_path,
            expect_dir=True,
            remote_cache=remote_cache,
            local_cache=local_cache,
        )
        any_case_insensitive_dest = any(not _dest_is_case_sensitive(d) for d in dest_adapters)
        dir_ops: list[GeneralizedSyncOp] = []
        file_ops: list[GeneralizedSyncOp] = []
        bound_dest_targets: dict[tuple[str, str], str] = {}
        skipped_matches = 0
        scanned_dirs = 0
        discovered_dirs = 1

        def _update_plan_progress(cur_rel: str) -> None:
            if not status_id:
                return
            pct = int(scanned_dirs / max(1, discovered_dirs) * 100)
            syncstate.update(
                status_id,
                percent=min(99, pct),
                current=scanned_dirs,
                total=discovered_dirs,
                message=f"Scanning folders ({scanned_dirs}/{discovered_dirs})",
                command=f"Scanning {cur_rel or '/'}",
            )

        def _claim_dest_target(dest_adapter: BaseBackendAdapter, dest_target: str, child_rel: str) -> None:
            norm = dest_target if _dest_is_case_sensitive(dest_adapter) else dest_target.casefold()
            claim_key = (dest_adapter.backend_id, norm)
            prev = bound_dest_targets.get(claim_key)
            if prev is not None and prev != child_rel:
                raise AmbiguousPathError(
                    f"Multiple distinct source paths ({prev!r} and {child_rel!r}) bind to the same "
                    f"destination target on {dest_adapter.label}."
                )
            bound_dest_targets[claim_key] = child_rel

        def _prefetch_remote_dirs(targets_to_fetch: list[tuple[RcloneBackendAdapter, str]]) -> None:
            pending = [
                (ad, rel)
                for ad, rel in targets_to_fetch
                if (ad.backend_id, rel) not in remote_cache
            ]
            if len(pending) <= 1:
                return
            fetched_lock = threading.Lock()
            fetched_results: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
            prefetched_count = 0
            prefetch_total = len(pending)
            max_workers = min(
                max(4, int(getattr(self.app, "folder_cache_workers", 8) or 8)),
                len(pending),
            )

            def _fetch_one(ad: RcloneBackendAdapter, rel: str) -> None:
                nonlocal prefetched_count
                local_tmp: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
                try:
                    res = self._list_remote_dir_live(
                        ad, rel, cache=local_tmp, allow_missing=True
                    )
                except Exception:
                    return
                with fetched_lock:
                    fetched_results[(ad.backend_id, rel)] = res
                    prefetched_count += 1
                    done_now = prefetched_count
                if status_id:
                    pct = int((scanned_dirs + done_now) / max(1, discovered_dirs) * 100)
                    syncstate.update(
                        status_id,
                        percent=min(99, pct),
                        current=scanned_dirs + done_now,
                        total=discovered_dirs,
                        message=f"Listing folders ({scanned_dirs + done_now}/{discovered_dirs})",
                        command=f"Listing {rel or '/'}",
                    )

            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                list(pool.map(lambda pair: _fetch_one(pair[0], pair[1]), pending))
            remote_cache.update(fetched_results)

        if recursive and self._supports_recursive_lsjson():
            self._prefetch_bulk_remote_trees(
                source_adapter,
                dest_adapters,
                root_rel,
                remote_cache=remote_cache,
                status_id=status_id,
            )

        def _walk(cur_rel: str, cur_local: Path | None) -> None:
            nonlocal skipped_matches, scanned_dirs, discovered_dirs
            _update_plan_progress(cur_rel)
            if isinstance(source_adapter, LocalBackendAdapter):
                assert cur_local is not None
                entries_map, _ = self._list_local_dir_live(source_adapter, cur_local, cache=local_cache)
            else:
                assert isinstance(source_adapter, RcloneBackendAdapter)
                entries_map, _ = self._list_remote_dir_live(
                    source_adapter, cur_rel, cache=remote_cache, allow_missing=(cur_rel == "")
                )

            # Prefetch all remote destinations for cur_rel in parallel when multi-target.
            remote_dests_for_dir = [
                (d, cur_rel)
                for d in dest_adapters
                if isinstance(d, RcloneBackendAdapter)
            ]
            if len(remote_dests_for_dir) > 1:
                _prefetch_remote_dirs(remote_dests_for_dir)

            entries_list = sorted(entries_map.values(), key=lambda e: (e.canonical_name.casefold(), e.canonical_name))
            exact_name_counts = Counter(e.canonical_name for e in entries_list)
            if any_case_insensitive_dest:
                key_counts = Counter(filename_compare_key(e.canonical_name) for e in entries_list)
            else:
                key_counts = Counter()

            child_dirs_to_walk: list[tuple[str, Path | None]] = []
            for entry in entries_list:
                if entry.duplicate or exact_name_counts[entry.canonical_name] > 1:
                    raise AmbiguousPathError(
                        f"Source contains duplicate sibling {entry.canonical_name!r} in {cur_rel or '/'} on {source_adapter.label}."
                    )
                if entry.unsupported:
                    raise UnsupportedPathError(
                        entry.unsupported_reason
                        or f"Source item {entry.canonical_name!r} is unsupported on {source_adapter.label}."
                    )
                child_rel = child_canonical_path(cur_rel, entry.canonical_name)
                if isinstance(source_adapter, LocalBackendAdapter):
                    assert entry.physical_path is not None
                    _verify_local_target(source_adapter, entry.physical_path, child_rel)
                    src_target = str(entry.physical_path)
                else:
                    src_target = remote_target(source_adapter.root, child_rel)

                for dest_adapter in dest_adapters:
                    if not _dest_is_case_sensitive(dest_adapter) and key_counts[filename_compare_key(entry.canonical_name)] > 1:
                        raise AmbiguousPathError(
                            f"Source folder {cur_rel or '/'} has sibling names colliding on destination {dest_adapter.label}: {entry.canonical_name!r}."
                        )
                    dest_target, dest_entry, dest_parent_exists, _ = self._resolve_dest_binding(
                        dest_adapter,
                        child_rel,
                        is_dir=entry.is_dir,
                        remote_cache=remote_cache,
                        local_cache=local_cache,
                        source_adapter=source_adapter,
                    )
                    _claim_dest_target(dest_adapter, dest_target, child_rel)
                    if entry.is_dir:
                        if dest_entry is None and dest_adapter.capabilities.supports_empty_dirs:
                            dir_ops.append(
                                GeneralizedSyncOp(
                                    kind="dir_copy",
                                    path=child_rel,
                                    source_backend_id=source_adapter.backend_id,
                                    dest_backend_id=dest_adapter.backend_id,
                                    source_target=src_target,
                                    dest_target=dest_target,
                                    source_size=None,
                                    dest_exists=False,
                                    dest_size=None,
                                    overwrite=False,
                                    source_status="missing_dir_on_dest",
                                    dest_parent_exists=dest_parent_exists,
                                )
                            )
                    else:
                        assert entry.size is not None
                        if dest_entry is not None:
                            if dest_entry.size == entry.size:
                                skipped_matches += 1
                                continue
                            file_ops.append(
                                GeneralizedSyncOp(
                                    kind="file_copy",
                                    path=child_rel,
                                    source_backend_id=source_adapter.backend_id,
                                    dest_backend_id=dest_adapter.backend_id,
                                    source_target=src_target,
                                    dest_target=dest_target,
                                    source_size=entry.size,
                                    dest_exists=True,
                                    dest_size=dest_entry.size,
                                    overwrite=True,
                                    source_status="differs_on_dest",
                                    dest_parent_exists=dest_parent_exists,
                                    source_mtime=entry.mtime,
                                    source_provider_id=entry.provider_id,
                                    source_local_stat=entry.local_stat,
                                    dest_mtime=dest_entry.mtime,
                                    dest_provider_id=dest_entry.provider_id,
                                    dest_local_stat=dest_entry.local_stat,
                                )
                            )
                        else:
                            file_ops.append(
                                GeneralizedSyncOp(
                                    kind="file_copy",
                                    path=child_rel,
                                    source_backend_id=source_adapter.backend_id,
                                    dest_backend_id=dest_adapter.backend_id,
                                    source_target=src_target,
                                    dest_target=dest_target,
                                    source_size=entry.size,
                                    dest_exists=False,
                                    dest_size=None,
                                    overwrite=False,
                                    source_status="missing_on_dest",
                                    dest_parent_exists=dest_parent_exists,
                                    source_mtime=entry.mtime,
                                    source_provider_id=entry.provider_id,
                                    source_local_stat=entry.local_stat,
                                )
                            )
                if entry.is_dir and recursive:
                    child_dirs_to_walk.append((child_rel, entry.physical_path))

            scanned_dirs += 1
            if child_dirs_to_walk:
                discovered_dirs += len(child_dirs_to_walk)
                _update_plan_progress(cur_rel)
                if isinstance(source_adapter, RcloneBackendAdapter) and len(child_dirs_to_walk) > 1:
                    _prefetch_remote_dirs([(source_adapter, cr) for cr, _ in child_dirs_to_walk])
                for child_rel, child_local in child_dirs_to_walk:
                    _walk(child_rel, child_local)

        _walk(root_rel, root_local)
        dir_ops.sort(key=lambda op: (op.path.count("/"), op.path.casefold(), op.dest_backend_id))
        file_ops.sort(key=lambda op: (op.path.casefold(), op.dest_backend_id))
        return GeneralizedSyncPlanSnapshot(
            rel_path=root_rel,
            action="copy_all",
            kind="folder",
            recursive=bool(recursive),
            source_backend_id=source_adapter.backend_id,
            source_root=source_adapter.root,
            source_fingerprint=source_adapter.fingerprint,
            dest_backend_ids=tuple(d.backend_id for d in dest_adapters),
            dest_roots=tuple((d.backend_id, d.root) for d in dest_adapters),
            dest_fingerprints=tuple((d.backend_id, d.fingerprint) for d in dest_adapters),
            operations=tuple(dir_ops + file_ops),
            skipped_matches=skipped_matches,
            requested_rel_path=rel_path,
        )

    # ------------------------------------------------------------------
    # Plan token store (one-use, expiring, bounded)
    # ------------------------------------------------------------------

    def _cleanup_plans_locked(self, now: float | None = None) -> None:
        ttl = getattr(self.app, "BATCH_PLAN_TTL_SECONDS", GENERALIZED_PLAN_TTL_SECONDS)
        cutoff = (now if now is not None else time.time()) - ttl
        for token, record in list(self._plans.items()):
            if record.created_at < cutoff:
                self._plans.pop(token, None)
        while len(self._plans) >= MAX_STORED_GENERALIZED_PLANS:
            oldest_token = min(self._plans, key=lambda t: self._plans[t].created_at)
            self._plans.pop(oldest_token, None)

    def store_plan(self, snapshot: GeneralizedSyncPlanSnapshot) -> str:
        token = uuid.uuid4().hex
        with self._plan_lock:
            self._cleanup_plans_locked()
            self._plans[token] = StoredGeneralizedPlan(
                token=token,
                created_at=time.time(),
                snapshot=snapshot,
            )
        return token

    def consume_plan(
        self,
        token: str,
        *,
        rel_path: str,
        action: str,
        recursive: bool,
        source_backend_id: str,
        dest_backend_ids: list[str] | tuple[str, ...],
    ) -> GeneralizedSyncPlanSnapshot:
        with self._plan_lock:
            self._cleanup_plans_locked()
            record = self._plans.pop(token, None)
        if record is None:
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "Sync plan is missing, expired, or already used. Please replan and confirm again.",
            )
        snap = record.snapshot
        allowed_paths = {snap.rel_path}
        if snap.requested_rel_path is not None:
            allowed_paths.add(snap.requested_rel_path)
        if (
            rel_path not in allowed_paths
            or snap.action != action
            or snap.recursive != bool(recursive)
            or snap.source_backend_id != source_backend_id
            or snap.dest_backend_ids != tuple(dest_backend_ids)
        ):
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "Sync plan does not match the confirmed request. Please replan and confirm again.",
            )
        source_adapter, dest_adapters = self.validate_endpoints(source_backend_id, dest_backend_ids)
        if (
            source_adapter.root != snap.source_root
            or source_adapter.fingerprint != snap.source_fingerprint
            or tuple((d.backend_id, d.root) for d in dest_adapters) != snap.dest_roots
            or tuple((d.backend_id, d.fingerprint) for d in dest_adapters) != snap.dest_fingerprints
        ):
            raise BrowserError(
                HTTPStatus.CONFLICT,
                "Backend configuration changed since planning. Please replan and confirm again.",
            )
        return snap

    # ------------------------------------------------------------------
    # Live pre-write revalidation (before queuing any writes)
    # ------------------------------------------------------------------

    def revalidate_plan(
        self,
        snapshot: GeneralizedSyncPlanSnapshot,
    ) -> list[tuple[str, dict[str, Any]]]:
        if not snapshot.operations:
            return []
        source_adapter, dest_adapters = self.validate_endpoints(
            snapshot.source_backend_id, snapshot.dest_backend_ids
        )
        dest_by_id = {d.backend_id: d for d in dest_adapters}
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
        local_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
        bound_dest_targets: dict[tuple[str, str], str] = {}

        # For recursive multi-operation plans, bulk-list remote trees once with `rclone lsjson -R`
        # instead of serially re-listing hundreds of folders one by one before execution starts.
        if snapshot.recursive and len(snapshot.operations) > 1 and self._supports_recursive_lsjson():
            self._prefetch_bulk_remote_trees(
                source_adapter,
                dest_adapters,
                snapshot.rel_path,
                remote_cache=remote_cache,
            )

        operations: list[tuple[str, dict[str, Any]]] = []
        for op in snapshot.operations:
            is_dir = op.kind == "dir_copy"
            # 1. Revalidate source live.
            resolved_rel, src_entry, src_local = self._resolve_source_entry(
                source_adapter,
                op.path,
                expect_dir=is_dir,
                remote_cache=remote_cache,
                local_cache=local_cache,
            )
            if resolved_rel != op.path or src_entry is None:
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Source identity changed since planning for {op.path!r}. Please replan and confirm again.",
                )
            expected_src_target = (
                str(src_local)
                if isinstance(source_adapter, LocalBackendAdapter) and src_local is not None
                else remote_target(source_adapter.root, resolved_rel)
            )
            if expected_src_target != op.source_target:
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Source target changed since planning for {op.path!r}. Please replan and confirm again.",
                )
            if not is_dir:
                _assert_entry_identity_matches(
                    src_entry,
                    role="Source",
                    rel_path=op.path,
                    backend_label=source_adapter.label,
                    expected_size=op.source_size,
                    expected_provider_id=op.source_provider_id,
                    expected_mtime=op.source_mtime,
                    expected_local_stat=op.source_local_stat,
                )

            # 2. Revalidate destination live with complete sibling reservation.
            dest_adapter = dest_by_id[op.dest_backend_id]
            dest_target, dest_entry, _, _ = self._resolve_dest_binding(
                dest_adapter,
                op.path,
                is_dir=is_dir,
                remote_cache=remote_cache,
                local_cache=local_cache,
                source_adapter=source_adapter,
            )
            if dest_target != op.dest_target:
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Destination binding changed since planning for {op.path!r} on {dest_adapter.label}. "
                    "Please replan and confirm again.",
                )
            norm = dest_target if _dest_is_case_sensitive(dest_adapter) else dest_target.casefold()
            claim_key = (dest_adapter.backend_id, norm)
            prev = bound_dest_targets.get(claim_key)
            if prev is not None and prev != op.path:
                raise AmbiguousPathError(
                    f"Multiple operations ({prev!r} and {op.path!r}) bind the same destination target on {dest_adapter.label}."
                )
            bound_dest_targets[claim_key] = op.path

            if op.dest_exists is False:
                if dest_entry is not None:
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Destination appeared since planning for {op.path!r} on {dest_adapter.label}. "
                        "Please replan and confirm again.",
                    )
            else:
                if dest_entry is None:
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Destination disappeared since planning for {op.path!r} on {dest_adapter.label}. "
                        "Please replan and confirm again.",
                    )
                if not is_dir:
                    _assert_entry_identity_matches(
                        dest_entry,
                        role="Destination",
                        rel_path=op.path,
                        backend_label=dest_adapter.label,
                        expected_size=op.dest_size,
                        expected_provider_id=op.dest_provider_id,
                        expected_mtime=op.dest_mtime,
                        expected_local_stat=op.dest_local_stat,
                    )
            operations.append((op.kind, op.to_dict()))
        return operations

    # ------------------------------------------------------------------
    # Execution-time guards (run on EVERY attempt: attempt 1 and all retries)
    # ------------------------------------------------------------------

    def _prefetch_bulk_remote_trees(
        self,
        source_adapter: BaseBackendAdapter,
        dest_adapters: tuple[BaseBackendAdapter, ...] | list[BaseBackendAdapter],
        root_rel: str,
        *,
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        status_id: str | None = None,
    ) -> None:
        bulk_adapters: list[RcloneBackendAdapter] = []
        allow_missing_map: dict[str, bool] = {}
        if isinstance(source_adapter, RcloneBackendAdapter):
            bulk_adapters.append(source_adapter)
            allow_missing_map[source_adapter.backend_id] = (root_rel == "")
        for dest_ad in dest_adapters:
            if isinstance(dest_ad, RcloneBackendAdapter):
                bulk_adapters.append(dest_ad)
                allow_missing_map[dest_ad.backend_id] = True
        if not bulk_adapters:
            return
        if status_id:
            labels = ", ".join(ad.label for ad in bulk_adapters)
            syncstate.update(
                status_id,
                percent=5,
                current=0,
                total=1,
                message=f"Listing remote trees ({labels})...",
                command=f"rclone lsjson -R {root_rel or '/'}",
            )
        self._prefetch_remote_trees_parallel(
            bulk_adapters,
            root_rel,
            remote_cache=remote_cache,
            allow_missing_by_backend=allow_missing_map,
        )

    def _resolve_source_and_dest_live(
        self,
        source_adapter: BaseBackendAdapter,
        dest_adapter: BaseBackendAdapter,
        rel_path: str,
        *,
        is_dir: bool,
        ancestor_cache: tuple[dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]], Any] | None = None,
        cache_leaf: bool = False,
        prefer_entry_lookup: bool = False,
        cancel_token: RcloneCancelToken | None = None,
    ) -> tuple[str, BackendEntry | None, Path | None, str, BackendEntry | None, tuple[str, ...]]:
        remote_cache_src: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
        remote_cache_dst: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
        local_cache_src: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
        local_cache_dst: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}

        def _src() -> tuple[str, BackendEntry | None, Path | None]:
            return self._resolve_source_entry(
                source_adapter,
                rel_path,
                expect_dir=is_dir,
                remote_cache=remote_cache_src,
                local_cache=local_cache_src,
                ancestor_cache=ancestor_cache,
                cache_leaf=cache_leaf,
                allow_singleflight=True,
                prefer_entry_lookup=prefer_entry_lookup,
                cancel_token=cancel_token,
            )

        def _dst() -> tuple[str, BackendEntry | None, Path | None, tuple[str, ...]]:
            return self._resolve_dest_binding(
                dest_adapter,
                rel_path,
                is_dir=is_dir,
                remote_cache=remote_cache_dst,
                local_cache=local_cache_dst,
                source_adapter=source_adapter,
                ancestor_cache=ancestor_cache,
                cache_leaf=cache_leaf,
                allow_singleflight=True,
                prefer_entry_lookup=prefer_entry_lookup,
                cancel_token=cancel_token,
            )

        if isinstance(source_adapter, RcloneBackendAdapter) and isinstance(dest_adapter, RcloneBackendAdapter):
            with ThreadPoolExecutor(max_workers=2) as pool:
                src_fut = pool.submit(_src)
                dst_fut = pool.submit(_dst)
                resolved_rel, src_entry, src_local = src_fut.result()
                live_dst_target, dest_entry, _, missing_prefixes = dst_fut.result()
        else:
            resolved_rel, src_entry, src_local = _src()
            live_dst_target, dest_entry, _, missing_prefixes = _dst()
        return resolved_rel, src_entry, src_local, live_dst_target, dest_entry, missing_prefixes

    def _guard_dir_operation(
        self,
        source_adapter: BaseBackendAdapter,
        dest_adapter: BaseBackendAdapter,
        item: dict[str, Any],
        *,
        ancestor_cache: tuple[dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]], Any] | None = None,
    ) -> tuple[str, tuple[str, ...]]:
        """Re-verify exact bound source dir and destination dir/ancestors before any mkdir."""
        rel_path = str(item.get("path") or "")
        planned_src_target = str(item["source_target"])
        planned_dst_target = str(item["dest_target"])
        resolved_rel, src_entry, src_local, live_dst_target, _dest_entry, missing_prefixes = (
            self._resolve_source_and_dest_live(
                source_adapter,
                dest_adapter,
                rel_path,
                is_dir=True,
                ancestor_cache=ancestor_cache,
                cache_leaf=ancestor_cache is not None,
            )
        )

        if resolved_rel != rel_path or src_entry is None:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Source folder identity changed before execution for {rel_path!r}. Please replan and confirm again.",
            )
        live_src_target = (
            str(src_local)
            if isinstance(source_adapter, LocalBackendAdapter) and src_local is not None
            else remote_target(source_adapter.root, resolved_rel)
        )
        if live_src_target != planned_src_target:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Source folder target changed before execution for {rel_path!r}. Please replan and confirm again.",
            )
        if live_dst_target != planned_dst_target:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Destination folder binding changed before execution for {rel_path!r} on {dest_adapter.label}. "
                "Please replan and confirm again.",
            )
        if isinstance(dest_adapter, LocalBackendAdapter):
            dst_path = _verify_local_target(dest_adapter, Path(live_dst_target), rel_path)
            if _is_reparse_or_symlink(dst_path):
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Local destination {rel_path!r} is a symlink or reparse point. Refusing write.",
                )
            if dst_path.exists() and not dst_path.is_dir():
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Local destination {rel_path!r} is a file (type conflict). Refusing write.",
                )
        # dest_entry is either None (planned creation) or a validated existing directory (idempotent).
        return live_dst_target, missing_prefixes

    def _guard_file_transfer(
        self,
        source_adapter: BaseBackendAdapter,
        dest_adapter: BaseBackendAdapter,
        item: dict[str, Any],
        *,
        attempt_num: int,
        ancestor_cache: tuple[dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]], Any] | None = None,
        cancel_token: RcloneCancelToken | None = None,
    ) -> tuple[str, tuple[str, ...]]:
        """Re-verify exact bound source and destination identity on EVERY attempt.

        Runs on attempt 1 AND every rclone/job retry. Any external replacement,
        type change, duplicate, ancestor rebinding, or metadata drift fails closed
        with 409 Conflict requiring replan (we never retry over an unverified
        destination mutation without proven own-attempt provenance).
        """
        rel_path = str(item.get("path") or "")
        planned_src_target = str(item["source_target"])
        planned_dst_target = str(item["dest_target"])
        expected_source_size = item.get("source_size", item.get("size"))
        expected_source_mtime = str(item.get("source_mtime") or "")
        expected_source_pid = str(item.get("source_provider_id") or "")
        expected_source_stat = _normalize_stat_tuple(item.get("source_local_stat"))
        dest_exists = bool(item.get("dest_exists"))
        expected_dest_size = item.get("dest_size")
        expected_dest_mtime = str(item.get("dest_mtime") or "")
        expected_dest_pid = str(item.get("dest_provider_id") or "")
        expected_dest_stat = _normalize_stat_tuple(item.get("dest_local_stat"))

        effective_ancestor_cache = ancestor_cache if attempt_num == 1 else None
        # 1 & 2. Live source and destination guards on EVERY attempt (run concurrently when both remote).
        resolved_rel, src_entry, src_local, live_dst_target, dest_entry, missing_prefixes = (
            self._resolve_source_and_dest_live(
                source_adapter,
                dest_adapter,
                rel_path,
                is_dir=False,
                ancestor_cache=effective_ancestor_cache,
                prefer_entry_lookup=True,
                cancel_token=cancel_token,
            )
        )
        if src_entry is None:
            raise MissingPathError(f"Source file {rel_path!r} disappeared on {source_adapter.label}.")
        if resolved_rel != rel_path:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Source identity changed before execution for {rel_path!r} on {source_adapter.label}. "
                "Please replan and confirm again.",
            )
        live_src_target = (
            str(src_local)
            if isinstance(source_adapter, LocalBackendAdapter) and src_local is not None
            else remote_target(source_adapter.root, resolved_rel)
        )
        if live_src_target != planned_src_target:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Source target binding changed before execution for {rel_path!r} on {source_adapter.label}. "
                "Please replan and confirm again.",
            )
        if isinstance(source_adapter, LocalBackendAdapter):
            src_path = _verify_local_target(source_adapter, Path(live_src_target), rel_path)
            if _is_reparse_or_symlink(src_path) or not src_path.is_file():
                raise BrowserError(HTTPStatus.NOT_FOUND, f"Local source file not found: {rel_path!r}.")
        _assert_entry_identity_matches(
            src_entry,
            role="Source",
            rel_path=rel_path,
            backend_label=source_adapter.label,
            expected_size=int(expected_source_size) if expected_source_size is not None else None,
            expected_provider_id=expected_source_pid,
            expected_mtime=expected_source_mtime,
            expected_local_stat=expected_source_stat,
        )

        if live_dst_target != planned_dst_target:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Destination binding changed before execution for {rel_path!r} on {dest_adapter.label}. "
                "Please replan and confirm again.",
            )
        if not dest_exists:
            if dest_entry is not None:
                stage = "retry" if attempt_num > 1 else "execution"
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Destination appeared before {stage} for {rel_path!r} on {dest_adapter.label}. "
                    "Refusing unapproved overwrite.",
                )
        else:
            if dest_entry is None:
                stage = "retry" if attempt_num > 1 else "overwrite"
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Destination disappeared before {stage} for {rel_path!r} on {dest_adapter.label}. "
                    "Please replan and confirm again.",
                )
            _assert_entry_identity_matches(
                dest_entry,
                role="Destination",
                rel_path=rel_path,
                backend_label=dest_adapter.label,
                expected_size=int(expected_dest_size) if expected_dest_size is not None else None,
                expected_provider_id=expected_dest_pid,
                expected_mtime=expected_dest_mtime,
                expected_local_stat=expected_dest_stat,
            )

        if isinstance(dest_adapter, LocalBackendAdapter):
            dst_path = _verify_local_target(dest_adapter, Path(live_dst_target), rel_path)
            if _is_reparse_or_symlink(dst_path):
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Local destination {rel_path!r} is a symlink or reparse point. Refusing write.",
                )
            if not dest_exists:
                try:
                    dst_path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Local destination appeared before execution for {rel_path!r}. Refusing unapproved overwrite.",
                    )
            elif not dst_path.is_file():
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Local destination is not a regular file before overwrite for {rel_path!r}.",
                )
        return live_dst_target, missing_prefixes

    @staticmethod
    def _atomic_local_copy(src_path: Path, dst_path: Path) -> None:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".sync-tmp-", dir=str(dst_path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as dst_handle, src_path.open("rb") as src_handle:
                shutil.copyfileobj(src_handle, dst_handle, length=256 * 1024)
                dst_handle.flush()
                os.fsync(dst_handle.fileno())
            replace_file_atomic(tmp_path, dst_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _call_remote_mkdir(
        self,
        dest_adapter: RcloneBackendAdapter,
        target: str,
        *,
        cancel_token: RcloneCancelToken | None,
        before_attempt: Any,
        ensure_remote_mkdir: Any,
    ) -> None:
        extra_args = rclone_flags_for_adapter(dest_adapter)
        fn = ensure_remote_mkdir if callable(ensure_remote_mkdir) else self.app.rclone.mkdir
        kwargs: dict[str, Any] = {}
        if _accepts_kwarg(fn, "cancel_token"):
            kwargs["cancel_token"] = cancel_token
        if _accepts_kwarg(fn, "before_attempt"):
            kwargs["before_attempt"] = before_attempt
        elif callable(before_attempt):
            before_attempt()
        if extra_args and _accepts_kwarg(fn, "extra_args"):
            kwargs["extra_args"] = extra_args
        if callable(ensure_remote_mkdir):
            ensure_remote_mkdir(dest_adapter.backend_id, target, **kwargs)
        else:
            fn(target, **kwargs)

    def execute_operation(
        self,
        kind: str,
        item: dict[str, Any],
        *,
        attempt: int = 1,
        cancel_token: RcloneCancelToken | None = None,
        ensure_remote_mkdir: Any = None,
        ancestor_cache: tuple[dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]], Any] | None = None,
    ) -> None:
        source_backend_id = str(item["source_backend"])
        dest_backend_id = str(item["dest_backend"])
        source_adapter, (dest_adapter,) = self.validate_endpoints(source_backend_id, [dest_backend_id])
        rel_path = str(item.get("path") or "")
        effective_ancestor_cache = ancestor_cache if attempt == 1 else None

        if kind == "dir_copy":
            if not dest_adapter.capabilities.supports_empty_dirs:
                raise UnsupportedPathError(
                    f"Destination backend {dest_adapter.label!r} does not support empty directories."
                )
            live_dst_target, missing_prefixes = self._guard_dir_operation(
                source_adapter,
                dest_adapter,
                item,
                ancestor_cache=effective_ancestor_cache,
            )
            if isinstance(dest_adapter, LocalBackendAdapter):
                dst_path = Path(live_dst_target)
                dst_path.mkdir(parents=True, exist_ok=True)
                _verify_local_target(dest_adapter, dst_path, rel_path)
                return

            assert isinstance(dest_adapter, RcloneBackendAdapter)
            if not missing_prefixes:
                # Validated idempotent directory already exists on remote; zero mkdir calls needed.
                return

            for prefix in missing_prefixes:
                target = remote_target(dest_adapter.root, prefix)
                mkdir_attempt = 0

                def _guard_dir_attempt() -> None:
                    nonlocal mkdir_attempt
                    mkdir_attempt += 1
                    if mkdir_attempt == 1:
                        return
                    self._guard_dir_operation(source_adapter, dest_adapter, item, ancestor_cache=None)

                self._call_remote_mkdir(
                    dest_adapter,
                    target,
                    cancel_token=cancel_token,
                    before_attempt=_guard_dir_attempt,
                    ensure_remote_mkdir=ensure_remote_mkdir,
                )
                self._invalidate_ancestor_cache_for_prefix(ancestor_cache, dest_adapter.backend_id, prefix)
            return

        if kind != "file_copy":
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"Unsupported generalized sync kind: {kind!r}.")

        # 1. Run full file/ancestor guard BEFORE ANY mkdir or copy!
        live_dst_target, missing_prefixes = self._guard_file_transfer(
            source_adapter,
            dest_adapter,
            item,
            attempt_num=attempt,
            ancestor_cache=effective_ancestor_cache,
            cancel_token=cancel_token,
        )

        # 2. Create only validated missing ancestors (serialized & guarded on remote;
        # confined & reparse-checked on local).
        if isinstance(dest_adapter, RcloneBackendAdapter) and missing_prefixes:
            for prefix in missing_prefixes:
                target = remote_target(dest_adapter.root, prefix)
                mkdir_attempt = 0

                def _guard_parent_mkdir() -> None:
                    nonlocal mkdir_attempt
                    mkdir_attempt += 1
                    if mkdir_attempt == 1:
                        return
                    self._guard_file_transfer(
                        source_adapter,
                        dest_adapter,
                        item,
                        attempt_num=max(2, attempt),
                        ancestor_cache=None,
                        cancel_token=cancel_token,
                    )

                self._call_remote_mkdir(
                    dest_adapter,
                    target,
                    cancel_token=cancel_token,
                    before_attempt=_guard_parent_mkdir,
                    ensure_remote_mkdir=ensure_remote_mkdir,
                )
                self._invalidate_ancestor_cache_for_prefix(ancestor_cache, dest_adapter.backend_id, prefix)
        elif isinstance(dest_adapter, LocalBackendAdapter):
            dst_path = Path(live_dst_target)
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            _verify_local_target(dest_adapter, dst_path, rel_path)

        # 3. Execute file transfer with per-attempt guard (attempt 1 AND all rclone internal retries).
        current_attempt = attempt
        first_prechecked = True

        def _before_attempt() -> None:
            nonlocal current_attempt, first_prechecked
            if first_prechecked and not missing_prefixes:
                # Already ran _guard_file_transfer immediately above with no intervening mkdir.
                first_prechecked = False
                current_attempt += 1
                return
            first_prechecked = False
            self._guard_file_transfer(
                source_adapter,
                dest_adapter,
                item,
                attempt_num=current_attempt,
                ancestor_cache=effective_ancestor_cache if current_attempt == 1 else None,
                cancel_token=cancel_token,
            )
            if isinstance(dest_adapter, LocalBackendAdapter):
                dst_p = Path(str(item["dest_target"]))
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                _verify_local_target(dest_adapter, dst_p, rel_path)
            current_attempt += 1

        src_target = str(item["source_target"])
        dst_target = str(item["dest_target"])
        size_bytes = int(item["source_size"]) if item.get("source_size") is not None else (
            int(item["size"]) if item.get("size") is not None else None
        )

        if isinstance(source_adapter, LocalBackendAdapter) and isinstance(dest_adapter, LocalBackendAdapter):
            _before_attempt()
            self._atomic_local_copy(Path(src_target), Path(dst_target))
            self._record_copy_provenance(
                source_adapter,
                dest_adapter,
                rel_path,
                src_target,
                dst_target,
                item,
                is_batch=(ancestor_cache is not None),
            )
            return

        src_arg: str | Path = Path(src_target) if isinstance(source_adapter, LocalBackendAdapter) else src_target
        dst_arg: str | Path = Path(dst_target) if isinstance(dest_adapter, LocalBackendAdapter) else dst_target
        ignore_times = bool(item.get("overwrite")) or (
            isinstance(source_adapter, RcloneBackendAdapter) and isinstance(dest_adapter, RcloneBackendAdapter)
        )
        extra_args = _merge_rclone_flags(source_adapter, dest_adapter)
        copy_fn = self.app.rclone.copy_file_overwrite
        kwargs: dict[str, Any] = {"size_bytes": size_bytes}
        if _accepts_kwarg(copy_fn, "before_attempt"):
            kwargs["before_attempt"] = _before_attempt
        else:
            _before_attempt()
        if _accepts_kwarg(copy_fn, "ignore_times"):
            kwargs["ignore_times"] = ignore_times
        if _accepts_kwarg(copy_fn, "cancel_token"):
            kwargs["cancel_token"] = cancel_token
        if extra_args and _accepts_kwarg(copy_fn, "extra_args"):
            kwargs["extra_args"] = extra_args
        copy_fn(src_arg, dst_arg, **kwargs)
        self._record_copy_provenance(
            source_adapter,
            dest_adapter,
            rel_path,
            src_target,
            dst_target,
            item,
            is_batch=(ancestor_cache is not None),
        )

    def _record_copy_provenance(
        self,
        source_adapter: BaseBackendAdapter,
        dest_adapter: BaseBackendAdapter,
        rel_path: str,
        src_target: str,
        dst_target: str,
        item: dict[str, Any],
        *,
        is_batch: bool = False,
    ) -> None:
        """Invalidate destination aliases and record verified copy provenance when versions are known."""
        identity_store = getattr(self.app, "artifact_identity", None)
        if identity_store is None:
            return
        from .read_resolver import _compute_source_version

        identity_store.invalidate_path(dest_adapter.backend_id, rel_path)

        src_version = ""
        if isinstance(source_adapter, LocalBackendAdapter):
            src_local_stat = item.get("source_local_stat")
            # _local_stat_identity stores (st_dev, st_ino, st_size, st_mtime_ns)
            if isinstance(src_local_stat, (list, tuple)) and len(src_local_stat) >= 4:
                src_size, src_mtime_ns = int(src_local_stat[2]), int(src_local_stat[3])
                src_version = _compute_source_version(
                    source_adapter.backend_id,
                    source_adapter.fingerprint,
                    Path(src_target),
                    src_size,
                    str(src_mtime_ns),
                )
        else:
            src_size_val = item.get("source_size")
            if src_size_val is not None:
                stamp = f"{item.get('source_provider_id') or ''}|{item.get('source_mtime') or ''}"
                src_version = _compute_source_version(
                    source_adapter.backend_id,
                    source_adapter.fingerprint,
                    src_target,
                    int(src_size_val),
                    stamp,
                )
        if not src_version:
            return

        src_ref = BackendVersionRef(
            backend_id=source_adapter.backend_id,
            backend_fingerprint=source_adapter.fingerprint,
            rel_path=rel_path,
            source_version=src_version,
        )
        src_hashes = item.get("source_hashes") if isinstance(item.get("source_hashes"), dict) else None

        if isinstance(dest_adapter, LocalBackendAdapter):
            try:
                dst_path = Path(dst_target)
                st = dst_path.stat()
                dst_version = _compute_source_version(
                    dest_adapter.backend_id,
                    dest_adapter.fingerprint,
                    dst_path,
                    int(st.st_size),
                    str(st.st_mtime_ns),
                )
            except OSError:
                return
            dst_ref = BackendVersionRef(
                backend_id=dest_adapter.backend_id,
                backend_fingerprint=dest_adapter.fingerprint,
                rel_path=rel_path,
                source_version=dst_version,
            )
            identity_store.record_verified_copy(src_ref, dst_ref, src_hashes=src_hashes)
            return

        # For single-file remote destinations (non-batch), verify post-write remote version
        # via stat() so local -> cloud and cross-cloud copies establish provenance too.
        if not is_batch and isinstance(dest_adapter, RcloneBackendAdapter):
            try:
                rclone = dest_adapter.rclone or self.app.rclone
                dst_flags = rclone_flags_for_adapter(dest_adapter)
                try:
                    stat_item = rclone.stat(
                        dst_target,
                        include_modtime=True,
                        include_hash=True,
                        extra_args=dst_flags,
                    )
                except TypeError:
                    stat_item = rclone.stat(dst_target)
                if not isinstance(stat_item, dict) or stat_item.get("IsDir"):
                    return
                dst_size_val = stat_item.get("Size")
                if dst_size_val is None:
                    return
                dst_stamp = f"{stat_item.get('ID') or ''}|{stat_item.get('ModTime') or ''}"
                dst_version = _compute_source_version(
                    dest_adapter.backend_id,
                    dest_adapter.fingerprint,
                    dst_target,
                    int(dst_size_val),
                    dst_stamp,
                )
                dst_hashes = stat_item.get("Hashes") if isinstance(stat_item.get("Hashes"), dict) else None
                item["_post_write_listing_item"] = {
                    "Name": str(stat_item.get("Name") or canonical_basename(rel_path)),
                    "Path": str(stat_item.get("Name") or canonical_basename(rel_path)),
                    "Size": int(dst_size_val),
                    "IsDir": False,
                    "ModTime": str(stat_item.get("ModTime") or ""),
                    **({"ID": str(stat_item["ID"])} if stat_item.get("ID") else {}),
                    **({"Hashes": dict(dst_hashes)} if dst_hashes else {}),
                }
            except Exception:
                return
            dst_ref = BackendVersionRef(
                backend_id=dest_adapter.backend_id,
                backend_fingerprint=dest_adapter.fingerprint,
                rel_path=rel_path,
                source_version=dst_version,
            )
            identity_store.record_verified_copy(
                src_ref,
                dst_ref,
                src_hashes=src_hashes,
                dst_hashes=dst_hashes,
            )
