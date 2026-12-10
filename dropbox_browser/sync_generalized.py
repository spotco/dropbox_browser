"""Generalized Phase 4 explicit any-to-any single-file and multi-target batch sync."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from http import HTTPStatus
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
from typing import Any
import uuid

from .backends import BaseBackendAdapter, LocalBackendAdapter, RcloneBackendAdapter
from .browse_service import remote_siblings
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
    logical_segments,
    parent_canonical_path,
    remote_target,
    safe_join_local,
)
import stat as _stat


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink, Windows junction, or NTFS reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if _stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if file_attrs and (file_attrs & reparse_flag):
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            if is_junction(path):
                return True
        except OSError:
            pass
    return False
from .rclone import RcloneCancelToken, is_directory_not_found_message
from .windows_names import (
    decode_rclone_literal_escapes,
    match_sibling_names,
)

GENERALIZED_PLAN_TTL_SECONDS = 15 * 60
MAX_STORED_GENERALIZED_PLANS = 256
_GOOGLE_NATIVE_DOC_PREFIX = "application/vnd.google-apps."
_GOOGLE_FOLDER_MIME = "application/vnd.google-apps.folder"
_GOOGLE_SHORTCUT_MIME = "application/vnd.google-apps.shortcut"


@dataclass(frozen=True)
class BackendEntry:
    """Normalized live entry on one backend directory."""

    canonical_name: str
    raw_name: str
    is_dir: bool
    size: int | None
    physical_path: Path | None = None
    duplicate: bool = False
    unsupported: bool = False
    unsupported_reason: str = ""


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


class GeneralizedSyncEngine:
    """Any-to-any explicit multi-target sync planner, revalidator, and executor."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._plan_lock = threading.Lock()
        self._plans: dict[str, StoredGeneralizedPlan] = {}

    # ------------------------------------------------------------------
    # Backend validation & gate checks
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

    def _list_remote_dir_live(
        self,
        adapter: RcloneBackendAdapter,
        rel_dir: str,
        *,
        cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        allow_missing: bool = True,
    ) -> tuple[dict[str, BackendEntry], bool]:
        key = (adapter.backend_id, rel_dir)
        cached = cache.get(key)
        if cached is not None:
            return cached
        target = remote_target(adapter.root, rel_dir)
        try:
            items = self.app.rclone.lsjson(target, bypass_singleflight=True)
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
            entries[name] = BackendEntry(
                canonical_name=name,
                raw_name=name,
                is_dir=is_dir,
                size=size_val,
                physical_path=None,
                duplicate=dup,
                unsupported=unsupported,
                unsupported_reason=reason,
            )
        result = (entries, True)
        cache[key] = result
        return result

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
            if _is_reparse_or_symlink(child):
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
            is_dir = child.is_dir()
            size_val = None if is_dir else child.stat().st_size
            entries[child.name] = BackendEntry(
                canonical_name=decoded,
                raw_name=child.name,
                is_dir=is_dir,
                size=size_val,
                physical_path=child,
            )
        result = (entries, True)
        cache[key] = result
        return result

    def _resolve_source_entry(
        self,
        adapter: BaseBackendAdapter,
        rel_path: str,
        *,
        expect_dir: bool | None,
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
        local_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]],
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
                _verify_local_target(adapter, matched_entry.physical_path, child_canonical_path(canonical_path(resolved_segments), matched_entry.canonical_name))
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
            # Verify root is reachable live.
            self._list_remote_dir_live(adapter, "", cache=remote_cache, allow_missing=True)
            return "", None, None
        parent_rel = ""
        current_entry = None
        for idx, seg in enumerate(segments):
            if is_ignored_name(seg):
                raise MissingPathError(f"Source path {rel_path!r} not found.")
            entries, exists = self._list_remote_dir_live(adapter, parent_rel, cache=remote_cache, allow_missing=False if parent_rel else True)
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
            is_leaf = idx == len(segments) - 1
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
    ) -> tuple[str, BackendEntry | None, bool]:
        """Resolve destination target for ``rel_path`` live.

        Returns ``(dest_target_str, existing_entry_or_None, dest_parent_exists)``.
        Raises ``AmbiguousPathError`` on type conflicts/duplicates/collisions and
        ``UnsupportedPathError`` if the path cannot be safely represented.
        """
        segments = logical_segments(rel_path)
        if not segments:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Destination path cannot be empty.")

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
            parent_exists = True
            for idx, seg in enumerate(segments):
                is_leaf = idx == len(segments) - 1
                if current_dir is None:
                    built_parts.append(seg)
                    # Validate representability via safe_join_local
                    safe_join_local(dest_adapter.root_path, canonical_path(built_parts))
                    if is_leaf:
                        return str(dest_adapter.root_path.joinpath(*built_parts)), None, False
                    continue

                entries, exists = self._list_local_dir_live(dest_adapter, current_dir, cache=local_cache)
                if not exists:
                    parent_exists = False
                    current_dir = None
                    built_parts.append(seg)
                    safe_join_local(dest_adapter.root_path, canonical_path(built_parts))
                    if is_leaf:
                        return str(dest_adapter.root_path.joinpath(*built_parts)), None, False
                    continue

                locals_map = {name: entry.physical_path for name, entry in entries.items() if entry.physical_path is not None}
                pairing = match_sibling_names([seg], locals_map)
                if pairing.ambiguous:
                    raise AmbiguousPathError(
                        f"Destination sibling name match is ambiguous for {rel_path!r} on {dest_adapter.label}."
                    )
                matched_name = pairing.matched_names().get(seg)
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
                        return str(entry.physical_path), entry, True
                else:
                    # Check case/compare-key collision against any existing sibling.
                    seg_key = filename_compare_key(seg)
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
                    if not is_leaf:
                        parent_exists = False
                        current_dir = None
                    else:
                        return str(candidate), None, parent_exists
            raise BrowserError(HTTPStatus.INTERNAL_SERVER_ERROR, "Unreachable local destination state.")

        assert isinstance(dest_adapter, RcloneBackendAdapter)
        parent_rel = ""
        parent_exists = True
        for idx, seg in enumerate(segments):
            is_leaf = idx == len(segments) - 1
            if not parent_exists:
                parent_rel = child_canonical_path(parent_rel, seg)
                if is_leaf:
                    return remote_target(dest_adapter.root, parent_rel), None, False
                continue
            entries, exists = self._list_remote_dir_live(
                dest_adapter,
                parent_rel,
                cache=remote_cache,
                allow_missing=True,
            )
            if not exists:
                parent_exists = False
                parent_rel = child_canonical_path(parent_rel, seg)
                if is_leaf:
                    return remote_target(dest_adapter.root, parent_rel), None, False
                continue
            matched = self._match_remote_segment(dest_adapter, seg, entries)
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
                    return remote_target(dest_adapter.root, parent_rel), matched, True
            else:
                parent_rel = child_canonical_path(parent_rel, seg)
                if not is_leaf:
                    parent_exists = False
                else:
                    return remote_target(dest_adapter.root, parent_rel), None, True
        raise BrowserError(HTTPStatus.INTERNAL_SERVER_ERROR, "Unreachable remote destination state.")

    # ------------------------------------------------------------------
    # Single-file and recursive batch planning
    # ------------------------------------------------------------------

    def build_single_file_plan(
        self,
        rel_path: str,
        source_backend_id: str,
        dest_backend_ids: list[str] | tuple[str, ...],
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
            dest_target, dest_entry, dest_parent_exists = self._resolve_dest_binding(
                dest_adapter,
                resolved_rel,
                is_dir=False,
                remote_cache=remote_cache,
                local_cache=local_cache,
            )
            if dest_entry is not None:
                if dest_entry.size == src_entry.size:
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
        skipped_matches = 0

        def _walk(cur_rel: str, cur_local: Path | None) -> None:
            nonlocal skipped_matches
            if isinstance(source_adapter, LocalBackendAdapter):
                assert cur_local is not None
                entries_map, _ = self._list_local_dir_live(source_adapter, cur_local, cache=local_cache)
            else:
                assert isinstance(source_adapter, RcloneBackendAdapter)
                entries_map, _ = self._list_remote_dir_live(
                    source_adapter, cur_rel, cache=remote_cache, allow_missing=(cur_rel == "")
                )

            entries_list = sorted(entries_map.values(), key=lambda e: (e.canonical_name.casefold(), e.canonical_name))
            exact_name_counts = Counter(e.canonical_name for e in entries_list)
            if any_case_insensitive_dest:
                key_counts = Counter(filename_compare_key(e.canonical_name) for e in entries_list)
            else:
                key_counts = Counter()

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
                    dest_target, dest_entry, dest_parent_exists = self._resolve_dest_binding(
                        dest_adapter,
                        child_rel,
                        is_dir=entry.is_dir,
                        remote_cache=remote_cache,
                        local_cache=local_cache,
                    )
                    if entry.is_dir:
                        if dest_entry is None:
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
                                )
                            )
                if entry.is_dir and recursive:
                    _walk(child_rel, entry.physical_path)

        _walk(root_rel, root_local)
        # Order directories shallowest-first per destination so parents precede children.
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
        if (
            snap.rel_path != rel_path
            or snap.action != action
            or snap.recursive != bool(recursive)
            or snap.source_backend_id != source_backend_id
            or snap.dest_backend_ids != tuple(dest_backend_ids)
        ):
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "Sync plan does not match the confirmed request. Please replan and confirm again.",
            )
        # Verify backend roots & fingerprints did not change since planning.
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
            if not is_dir and (op.source_size is None or src_entry.size != op.source_size):
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Source file changed since planning for {op.path!r}. Please replan and confirm again.",
                )

            # 2. Revalidate destination live.
            dest_adapter = dest_by_id[op.dest_backend_id]
            dest_target, dest_entry, _ = self._resolve_dest_binding(
                dest_adapter,
                op.path,
                is_dir=is_dir,
                remote_cache=remote_cache,
                local_cache=local_cache,
            )
            if dest_target != op.dest_target:
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Destination binding changed since planning for {op.path!r} on {dest_adapter.label}. "
                    "Please replan and confirm again.",
                )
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
                if not is_dir and (op.dest_size is None or dest_entry.size != op.dest_size):
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Destination file changed since planning for {op.path!r} on {dest_adapter.label}. "
                        "Please replan and confirm again.",
                    )
            operations.append((op.kind, op.to_dict()))
        return operations

    # ------------------------------------------------------------------
    # Execution-time guards & transfer
    # ------------------------------------------------------------------

    def _guard_file_transfer(
        self,
        source_adapter: BaseBackendAdapter,
        dest_adapter: BaseBackendAdapter,
        item: dict[str, Any],
        *,
        attempt_num: int,
    ) -> None:
        rel_path = str(item.get("path") or "")
        expected_source_size = item.get("source_size", item.get("size"))
        dest_exists = bool(item.get("dest_exists"))
        expected_dest_size = item.get("dest_size")
        remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
        local_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}

        # 1. Source guard on EVERY attempt (attempt 1 and retries).
        if isinstance(source_adapter, LocalBackendAdapter):
            src_path = _verify_local_target(source_adapter, Path(str(item["source_target"])), rel_path)
            if _is_reparse_or_symlink(src_path) or not src_path.is_file():
                raise BrowserError(HTTPStatus.NOT_FOUND, f"Local source file not found: {rel_path!r}.")
            live_size = src_path.stat().st_size
            if expected_source_size is not None and live_size != int(expected_source_size):
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Source file changed before execution for {rel_path!r}. Please replan and confirm again.",
                )
        else:
            assert isinstance(source_adapter, RcloneBackendAdapter)
            resolved_rel, src_entry, _ = self._resolve_source_entry(
                source_adapter,
                rel_path,
                expect_dir=False,
                remote_cache=remote_cache,
                local_cache=local_cache,
            )
            if src_entry is None:
                raise MissingPathError(f"Source file {rel_path!r} disappeared on {source_adapter.label}.")
            if resolved_rel != rel_path:
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Source identity changed before execution for {rel_path!r} on {source_adapter.label}. "
                    "Please replan and confirm again.",
                )
            if expected_source_size is not None and src_entry.size != int(expected_source_size):
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Source file changed before execution for {rel_path!r} on {source_adapter.label}. "
                    "Please replan and confirm again.",
                )

        # 2. Destination guard.
        if isinstance(dest_adapter, LocalBackendAdapter):
            dst_path = _verify_local_target(dest_adapter, Path(str(item["dest_target"])), rel_path)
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
                if dst_path.parent.is_dir():
                    entries, _ = self._list_local_dir_live(dest_adapter, dst_path.parent, cache=local_cache)
                    leaf_key = filename_compare_key(dst_path.name)
                    if any(filename_compare_key(name) == leaf_key for name in entries):
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            f"Local destination sibling appeared before execution for {rel_path!r}. Refusing unapproved overwrite.",
                        )
            elif attempt_num == 1:
                if not dst_path.is_file():
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Local destination disappeared or changed type before overwrite for {rel_path!r}.",
                    )
                if expected_dest_size is not None and dst_path.stat().st_size != int(expected_dest_size):
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Local destination changed before overwrite for {rel_path!r}. Please replan and confirm again.",
                    )
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            _verify_local_target(dest_adapter, dst_path, rel_path)
        else:
            assert isinstance(dest_adapter, RcloneBackendAdapter)
            if not dest_exists:
                _, dest_entry, _ = self._resolve_dest_binding(
                    dest_adapter,
                    rel_path,
                    is_dir=False,
                    remote_cache=remote_cache,
                    local_cache=local_cache,
                )
                if dest_entry is not None:
                    stage = "retry" if attempt_num > 1 else "execution"
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Destination appeared before {stage} for {rel_path!r} on {dest_adapter.label}. "
                        "Refusing unapproved overwrite.",
                    )
            elif attempt_num == 1:
                _, dest_entry, _ = self._resolve_dest_binding(
                    dest_adapter,
                    rel_path,
                    is_dir=False,
                    remote_cache=remote_cache,
                    local_cache=local_cache,
                )
                if dest_entry is None:
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Destination disappeared before overwrite for {rel_path!r} on {dest_adapter.label}. "
                        "Please replan and confirm again.",
                    )
                if expected_dest_size is not None and dest_entry.size != int(expected_dest_size):
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Destination changed before overwrite for {rel_path!r} on {dest_adapter.label}. "
                        "Please replan and confirm again.",
                    )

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
            os.replace(tmp_path, dst_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def execute_operation(
        self,
        kind: str,
        item: dict[str, Any],
        *,
        attempt: int = 1,
        cancel_token: RcloneCancelToken | None = None,
        ensure_remote_mkdir: Any = None,
    ) -> None:
        source_backend_id = str(item["source_backend"])
        dest_backend_id = str(item["dest_backend"])
        source_adapter, (dest_adapter,) = self.validate_endpoints(source_backend_id, [dest_backend_id])
        rel_path = str(item.get("path") or "")

        if kind == "dir_copy":
            # Verify source dir still exists.
            remote_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
            local_cache: dict[tuple[str, str], tuple[dict[str, BackendEntry], bool]] = {}
            self._resolve_source_entry(
                source_adapter,
                rel_path,
                expect_dir=True,
                remote_cache=remote_cache,
                local_cache=local_cache,
            )
            if isinstance(dest_adapter, LocalBackendAdapter):
                dst_path = _verify_local_target(dest_adapter, Path(str(item["dest_target"])), rel_path)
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
                dst_path.mkdir(parents=True, exist_ok=True)
                _verify_local_target(dest_adapter, dst_path, rel_path)
                return

            assert isinstance(dest_adapter, RcloneBackendAdapter)
            segments = logical_segments(rel_path) if rel_path else []
            for index in range(1, len(segments) + 1):
                prefix = canonical_path(segments[:index])
                target = remote_target(dest_adapter.root, prefix)
                if callable(ensure_remote_mkdir):
                    ensure_remote_mkdir(dest_adapter.backend_id, target, cancel_token=cancel_token)
                else:
                    self.app.rclone.mkdir(target, cancel_token=cancel_token)
            return

        if kind != "file_copy":
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"Unsupported generalized sync kind: {kind!r}.")

        # If destination is remote and its parent did not exist at plan time,
        # serialize ancestor mkdir creation before copying the file (prevents
        # duplicate folder creation on allows_duplicate_names=True backends).
        if isinstance(dest_adapter, RcloneBackendAdapter) and not item.get("dest_parent_exists", True):
            parent_rel = parent_canonical_path(rel_path)
            if parent_rel:
                segments = logical_segments(parent_rel)
                for index in range(1, len(segments) + 1):
                    prefix = canonical_path(segments[:index])
                    target = remote_target(dest_adapter.root, prefix)
                    if callable(ensure_remote_mkdir):
                        ensure_remote_mkdir(dest_adapter.backend_id, target, cancel_token=cancel_token)
                    else:
                        self.app.rclone.mkdir(target, cancel_token=cancel_token)

        current_attempt = attempt

        def _before_attempt() -> None:
            nonlocal current_attempt
            self._guard_file_transfer(source_adapter, dest_adapter, item, attempt_num=current_attempt)
            current_attempt += 1

        src_target = str(item["source_target"])
        dst_target = str(item["dest_target"])
        size_bytes = int(item["source_size"]) if item.get("source_size") is not None else (
            int(item["size"]) if item.get("size") is not None else None
        )

        if isinstance(source_adapter, LocalBackendAdapter) and isinstance(dest_adapter, LocalBackendAdapter):
            _before_attempt()
            self._atomic_local_copy(Path(src_target), Path(dst_target))
            return

        src_arg: str | Path = Path(src_target) if isinstance(source_adapter, LocalBackendAdapter) else src_target
        dst_arg: str | Path = Path(dst_target) if isinstance(dest_adapter, LocalBackendAdapter) else dst_target
        ignore_times = bool(item.get("overwrite")) or (
            isinstance(source_adapter, RcloneBackendAdapter) and isinstance(dest_adapter, RcloneBackendAdapter)
        )
        copy_fn = self.app.rclone.copy_file_overwrite
        kwargs: dict[str, Any] = {"size_bytes": size_bytes}
        # Pass optional kwargs only if supported (keeps compatibility with lightweight test doubles).
        import inspect
        try:
            params = inspect.signature(copy_fn).parameters
        except (TypeError, ValueError):
            params = {}
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "before_attempt" in params or has_var_kw:
            kwargs["before_attempt"] = _before_attempt
        else:
            _before_attempt()
        if "ignore_times" in params or has_var_kw:
            kwargs["ignore_times"] = ignore_times
        if "cancel_token" in params or has_var_kw:
            kwargs["cancel_token"] = cancel_token
        copy_fn(src_arg, dst_arg, **kwargs)
