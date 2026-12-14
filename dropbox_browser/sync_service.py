"""Sync path binding, batch planning/confirmation, execution, and local-only script helpers."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
from http import HTTPStatus
import inspect
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from . import syncstate
from .browse_service import entries_from_remote_items, local_directory, remote_siblings
from .errors import BrowserError
from .ignored import is_ignored_name
from .namekeys import filename_compare_key
from .paths import (
    AmbiguousPathError,
    MissingPathError,
    ResolutionStatus,
    UnsupportedPathError,
    canonical_basename,
    canonical_path,
    child_canonical_path,
    logical_segments,
    parent_canonical_path,
    remote_target,
    safe_join_local,
)
from .rclone import RcloneCancelToken, is_directory_not_found_message
from .sync_generalized import (
    GeneralizedSyncEngine,
    GeneralizedSyncOp,
    GeneralizedSyncPlanSnapshot,
    StoredGeneralizedPlan,
)
from .windows_names import (
    decode_rclone_literal_escapes,
    decode_rclone_literal_escapes_path,
    match_sibling_names,
    resolve_local_source,
)

BATCH_PLAN_TTL_SECONDS = 15 * 60
OPERATION_GROUP_ORDER = (
    "local_dir_to_dropbox",
    "dropbox_dir_to_local",
    "local_to_dropbox",
    "dropbox_to_local",
)


@dataclass(frozen=True)
class SyncPath:
    """A remote spelling bound to a local path through sibling matching."""

    path: str
    local_path: Path
    remote_exists: bool = True
    local_exists: bool = True


@dataclass(frozen=True)
class SyncEntry:
    name: str
    remote: dict[str, Any] | None
    local: Path | None
    ambiguous: bool = False
    creation_conflict: bool = False


@dataclass(frozen=True)
class PlannedSyncOperation:
    """Immutable planned sync operation bound to source/destination evidence."""

    kind: str
    path: str
    local_path: str
    remote_path: str
    size: int | None = None
    source_status: str = ""
    remote_exists: bool | None = None
    local_exists: bool | None = None
    remote_size: int | None = None
    local_size: int | None = None

    def to_dict(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "path": self.path,
            "local_path": self.local_path,
            "remote_path": self.remote_path,
        }
        if self.size is not None:
            item["size"] = self.size
        if self.source_status:
            item["source_status"] = self.source_status
        if self.remote_exists is not None:
            item["remote_exists"] = self.remote_exists
        if self.local_exists is not None:
            item["local_exists"] = self.local_exists
        if self.remote_size is not None:
            item["remote_size"] = self.remote_size
        if self.local_size is not None:
            item["local_size"] = self.local_size
        return item


@dataclass(frozen=True)
class BatchPlanSnapshot:
    """Immutable batch plan snapshot isolated from execution and JSON payloads."""

    rel_path: str
    action: str
    recursive: bool
    remote: str
    local_root: str
    operations: tuple[PlannedSyncOperation, ...]

    @property
    def total(self) -> int:
        return len(self.operations)

    def to_public_dict(self) -> dict[str, Any]:
        groups: dict[str, list[dict[str, Any]]] = {
            "local_dir_to_dropbox": [],
            "local_to_dropbox": [],
            "dropbox_dir_to_local": [],
            "dropbox_to_local": [],
        }
        for op in self.operations:
            if op.kind in groups:
                groups[op.kind].append(op.to_dict())
        return {
            "action": self.action,
            "recursive": self.recursive,
            "groups": groups,
            "total": self.total,
        }


@dataclass(frozen=True)
class StoredBatchPlan:
    token: str
    created_at: float
    rel_path: str
    action: str
    recursive: bool
    remote: str
    local_root: str
    snapshot: BatchPlanSnapshot

    @property
    def plan(self) -> dict[str, Any]:
        return self.snapshot.to_public_dict()


@dataclass
class BatchPlanProgress:
    started_label: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    completed: int = 0
    dispatched: int = 0
    running: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def dispatch(self, count: int = 1) -> None:
        with self.lock:
            self.dispatched += count

    def start(self) -> None:
        with self.lock:
            self.running += 1

    def finish(self) -> None:
        with self.lock:
            self.running = max(0, self.running - 1)
            self.completed += 1

    def text(self) -> str:
        with self.lock:
            current = min(self.dispatched, self.completed + self.running)
            remaining = max(0, self.dispatched - current)
            return f"{current}/{self.dispatched} planned, {remaining} remaining] (Plan: {self.started_label})"

    def snapshot(self) -> dict[str, int | str]:
        with self.lock:
            current = min(self.dispatched, self.completed + self.running)
            remaining = max(0, self.dispatched - current)
            return {
                "current": current,
                "total": self.dispatched,
                "remaining": remaining,
                "text": f"{current}/{self.dispatched} planned, {remaining} remaining] (Plan: {self.started_label})",
            }


def batch_literal(path: Path) -> str:
    text = str(path.resolve())
    if text.startswith("\\\\?\\"):
        extended = text
    elif text.startswith("\\\\"):
        extended = "\\\\?\\UNC\\" + text.lstrip("\\")
    else:
        extended = "\\\\?\\" + text
    return '"' + extended.replace("%", "%%") + '"'


class SyncService:
    """Cohesive sync binding, batch planning/confirmation, and execution helper."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._batch_plan_lock = threading.Lock()
        self._batch_plans: dict[str, StoredBatchPlan] = {}
        self.generalized = GeneralizedSyncEngine(app)

    def _planning_lsjson(
        self,
        remote: str,
        progress: BatchPlanProgress | None,
        status_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if progress is None:
            return self.app.rclone.lsjson(remote)
        progress.start()
        if status_id is not None:
            snapshot = progress.snapshot()
            syncstate.update(
                status_id,
                message="Batch planning",
                command=f"rclone lsjson -- {remote}",
                current=snapshot["current"],
                total=snapshot["total"],
            )
        context_factory = getattr(self.app.rclone, "progress_context", None)
        context = context_factory(progress.text) if context_factory is not None else nullcontext()
        try:
            with context:
                return self.app.rclone.lsjson(remote)
        finally:
            progress.finish()
            if status_id is not None:
                snapshot = progress.snapshot()
                syncstate.update(
                    status_id,
                    message="Batch planning",
                    command=str(snapshot["text"]),
                    current=snapshot["current"],
                    total=snapshot["total"],
                )

    def _sync_entries(
        self,
        folder: SyncPath,
        progress: BatchPlanProgress | None = None,
        status_id: str | None = None,
    ) -> list[SyncEntry]:
        remote_items = []
        if folder.remote_exists:
            try:
                remote_items = self._planning_lsjson(remote_target(self.app.remote, folder.path), progress, status_id)
            except BrowserError as exc:
                if folder.path or not is_directory_not_found_message(exc.message):
                    raise
            except ValueError as exc:
                raise BrowserError(HTTPStatus.BAD_GATEWAY, "Dropbox listing returned invalid JSON.") from exc
            if not isinstance(remote_items, list):
                raise BrowserError(HTTPStatus.BAD_GATEWAY, "Dropbox listing returned unexpected data.")

        remotes = remote_siblings(remote_items)
        remote_names = [name for name, items in remotes.items() for _ in items]
        locals_by_name = {
            child.name: child for child in folder.local_path.iterdir() if not is_ignored_name(child.name)
        } if folder.local_exists else {}
        pairing = match_sibling_names(remote_names, locals_by_name)
        matches = pairing.matched_names()
        paired_locals = set(matches.values())
        ambiguous_remote = {name for conflict in pairing.ambiguous for name in conflict.remote_names}
        ambiguous_local = {name for conflict in pairing.ambiguous for name in conflict.local_names}

        missing_local_keys = Counter(filename_compare_key(name) for name in pairing.unmatched_remote)
        local_only = {
            name: decode_rclone_literal_escapes(name) for name in locals_by_name if name not in paired_locals
        }
        remote_keys = Counter(filename_compare_key(name) for name in remote_names)
        remote_keys.update(filename_compare_key(name) for name in local_only.values())
        return [
            SyncEntry(
                name,
                item,
                locals_by_name.get(matches.get(name)),
                name in ambiguous_remote,
                missing_local_keys[filename_compare_key(name)] > 1,
            )
            for name, items in remotes.items()
            for item in items
        ] + [
            SyncEntry(
                display,
                None,
                locals_by_name[name],
                name in ambiguous_local,
                remote_keys[filename_compare_key(display)] > 1 or is_ignored_name(display),
            )
            for name, display in local_only.items()
        ]

    def _select_sync_entry(self, folder: SyncPath, name: str, *, from_local: bool) -> SyncEntry:
        if is_ignored_name(name):
            raise MissingPathError(f"Sync source {name!r} not found.")
        entries = self._sync_entries(folder)
        for entry in entries:
            if entry.remote is not None and entry.name == name:
                if entry.ambiguous:
                    raise AmbiguousPathError(f"Sibling name match is ambiguous for {name!r}.")
                return entry
        if from_local:
            for entry in entries:
                if entry.local is not None and entry.local.name == name:
                    return entry
            unmatched = {
                entry.local.name: entry for entry in entries if entry.remote is None and entry.local is not None
            }
            requested = decode_rclone_literal_escapes(name)
            match = match_sibling_names([requested], unmatched)
            if match.ambiguous:
                raise AmbiguousPathError(f"Local match for {name!r} is ambiguous.")
            local_name = match.matched_names().get(requested)
            if local_name is not None:
                entry = unmatched[local_name]
                if requested == entry.name:
                    return entry
                conflict = any(
                    sibling is not entry and filename_compare_key(sibling.name) == filename_compare_key(requested)
                    for sibling in entries
                )
                return replace(entry, name=requested, creation_conflict=conflict)
        raise MissingPathError(f"Sync source {name!r} not found.")

    def _bound_sync_local_path(self, folder: SyncPath, entry: SyncEntry) -> Path:
        local_root = self.app.local_root
        assert local_root is not None
        if entry.local is None:
            relative = canonical_path([*folder.local_path.relative_to(local_root).parts, entry.name])
        else:
            relative = canonical_path(entry.local.relative_to(local_root).parts)
        try:
            resolved = safe_join_local(local_root, relative)
        except UnsupportedPathError as exc:
            raise UnsupportedPathError(f"{entry.name!r} cannot be represented as a local file name.") from exc
        candidate = entry.local or folder.local_path / entry.name
        if entry.local is None:
            try:
                candidate.lstat()
            except FileNotFoundError:
                pass
            else:
                raise AmbiguousPathError(f"Local destination {entry.name!r} aliases an existing entry.")
        if resolved.parts != candidate.parts:
            raise AmbiguousPathError(f"Local sync path {entry.name!r} resolves to another entry.")
        return candidate

    def _bind_sync_entry(self, folder: SyncPath, entry: SyncEntry, *, is_dir: bool) -> SyncPath:
        if entry.ambiguous or entry.creation_conflict:
            raise AmbiguousPathError(f"Sibling name match is ambiguous for {entry.name!r}.")
        if (
            (entry.remote is not None and bool(entry.remote.get("IsDir")) != is_dir)
            or (entry.local is not None and entry.local.is_dir() != is_dir)
        ):
            raise AmbiguousPathError(f"File and folder identities conflict for {entry.name!r}.")
        path = child_canonical_path(folder.path, entry.name)
        local_path = self._bound_sync_local_path(folder, entry)
        remote_target(self.app.remote, path)
        return SyncPath(path, local_path, entry.remote is not None, entry.local is not None)

    def _resolve_sync_folder(self, rel_path: str, *, from_local: bool) -> SyncPath:
        local_root = self.app.local_root
        assert local_root is not None
        folder = SyncPath("", local_root, local_exists=local_root.is_dir())
        for name in logical_segments(rel_path):
            entry = self._select_sync_entry(folder, name, from_local=from_local)
            if from_local and entry.local is None and not entry.ambiguous:
                raise MissingPathError(f"Local folder {name!r} not found.")
            folder = self._bind_sync_entry(folder, entry, is_dir=True)
        return folder

    def _sync_item(self, binding: SyncPath) -> dict[str, str]:
        return {
            "path": binding.path,
            "local_path": str(binding.local_path),
            "remote_path": remote_target(self.app.remote, binding.path),
        }

    def _sync_local_path(self, child_path: str, row: dict[str, Any]) -> str:
        if row.get("ambiguous"):
            raise AmbiguousPathError(f"Sibling name match is ambiguous for {row.get('name')!r}.")
        stored = row.get("local_path")
        if stored:
            return str(stored)
        if self.app.local_root is None:
            raise UnsupportedPathError("Path cannot be represented as a local file name.")
        source = resolve_local_source(self.app.local_root, child_path)
        if source.status in {ResolutionStatus.EXACT, ResolutionStatus.COMPATIBILITY} and isinstance(source.physical_path, Path):
            return str(source.physical_path)
        if source.status == ResolutionStatus.MISSING:
            return str(safe_join_local(self.app.local_root, child_path))
        raise UnsupportedPathError("Path cannot be represented as a local file name.")

    def _batch_remote_path(self, child_path: str, *, from_local: bool) -> str:
        remote_rel_path = decode_rclone_literal_escapes_path(child_path) if from_local else child_path
        return remote_target(self.app.remote, remote_rel_path)

    def _optional_sync_local_path(self, child_path: str, row: dict[str, Any]) -> tuple[str | None, bool]:
        try:
            return self._sync_local_path(child_path, row), False
        except UnsupportedPathError:
            return None, True

    def _direct_batch_rows_from_entries(self, rel_path: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for row in entries:
            name = row["name"]
            child_path = child_canonical_path(rel_path, name)
            if row["is_dir"]:
                if not row["remote"]:
                    rows.append({
                        "status": "local_only_dir",
                        "path": child_path,
                        "local_path": self._sync_local_path(child_path, row),
                        "remote_path": self._batch_remote_path(child_path, from_local=True),
                    })
                elif not row["local"]:
                    local_path, unsupported_local = self._optional_sync_local_path(child_path, row)
                    rows.append({
                        "status": "dropbox_only_dir",
                        "path": child_path,
                        "local_path": local_path,
                        "remote_path": self._batch_remote_path(child_path, from_local=False),
                        "unsupported_local": unsupported_local,
                    })
                continue
            if not row["remote"]:
                rows.append({
                    "status": "local_only",
                    "path": child_path,
                    "local_path": self._sync_local_path(child_path, row),
                    "remote_path": self._batch_remote_path(child_path, from_local=True),
                    "size": row.get("local_size") or 0,
                })
            elif not row["local"]:
                local_path, unsupported_local = self._optional_sync_local_path(child_path, row)
                rows.append({
                    "status": "dropbox_only",
                    "path": child_path,
                    "local_path": local_path,
                    "remote_path": self._batch_remote_path(child_path, from_local=False),
                    "size": row.get("remote_size") or 0,
                    "unsupported_local": unsupported_local,
                })
            elif (row.get("remote_size") or 0) != (row.get("local_size") or 0):
                rows.append({
                    "status": "has_diffs",
                    "path": child_path,
                    "local_path": self._sync_local_path(child_path, row),
                    "remote_path": remote_target(self.app.remote, child_path),
                    "local_size": row.get("local_size") or 0,
                    "remote_size": row.get("remote_size") or 0,
                })
        return rows

    def _direct_batch_rows(self, rel_path: str) -> list[dict[str, Any]]:
        entries = self.app.list_entries(rel_path, force_refresh=True)
        return self._direct_batch_rows_from_entries(rel_path, entries)

    def _is_confirmed_synced_subtree(self, rel_path: str) -> bool:
        if not self.app.folder_cache:
            return False
        cached = self.app.folder_cache.get(remote_target(self.app.remote, rel_path))
        return bool(
            cached
            and cached.get("complete")
            and cached.get("diff_complete")
            and cached.get("diff_status") == "synced"
        )

    def _batch_scan(
        self,
        rel_path: str,
        progress: BatchPlanProgress | None = None,
        status_id: str | None = None,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        if self._is_confirmed_synced_subtree(rel_path):
            return [], []
        remote = remote_target(self.app.remote, rel_path)
        local_folder = local_directory(self.app, rel_path)
        try:
            remote_items = self._planning_lsjson(remote, progress, status_id=status_id)
        except BrowserError:
            if not (local_folder and local_folder.exists() and local_folder.is_dir()):
                raise
            remote_items = []
        entries = entries_from_remote_items(remote_items, local_folder)
        children = []
        for row in entries:
            if not row["is_dir"]:
                continue
            child_path = child_canonical_path(rel_path, row["name"])
            if not self._is_confirmed_synced_subtree(child_path):
                children.append(child_path)
        return sorted(dict.fromkeys(children), key=str.casefold), self._direct_batch_rows_from_entries(rel_path, entries)

    def _batch_sync_scan(
        self,
        folder: SyncPath,
        *,
        recursive: bool,
        from_local: bool,
        progress: BatchPlanProgress | None = None,
        status_id: str | None = None,
    ) -> tuple[list[SyncPath], list[dict[str, Any]]]:
        if recursive and folder.local_exists and folder.remote_exists and self._is_confirmed_synced_subtree(folder.path):
            return [], []
        children: list[SyncPath] = []
        rows: list[dict[str, Any]] = []
        for entry in self._sync_entries(folder, progress, status_id):
            if entry.ambiguous:
                raise AmbiguousPathError(f"Sibling name match is ambiguous for {entry.name!r}.")
            local, remote = entry.local, entry.remote
            local_dir = local is not None and local.is_dir()
            remote_dir = remote is not None and bool(remote.get("IsDir"))
            is_dir = local_dir or remote_dir
            paired = local is not None and remote is not None
            if paired and is_dir and (local_dir != remote_dir or not recursive):
                continue

            required = (local is not None if from_local else local is None) or (paired and is_dir)
            try:
                binding = self._bind_sync_entry(folder, entry, is_dir=is_dir)
                row = self._sync_item(binding)
            except AmbiguousPathError:
                if required:
                    raise
                continue
            except UnsupportedPathError:
                if local is not None:
                    if required:
                        raise
                    continue
                path = child_canonical_path(folder.path, entry.name)
                try:
                    target = remote_target(self.app.remote, path)
                except UnsupportedPathError:
                    if required:
                        raise
                    continue
                binding = None
                row = {"path": path, "local_path": None, "remote_path": target}

            if is_dir and recursive and binding is not None:
                if not (paired and self._is_confirmed_synced_subtree(binding.path)):
                    children.append(binding)
            if paired:
                if not is_dir:
                    local_size = local.stat().st_size
                    remote_size = remote.get("Size") or 0
                    if local_size != remote_size:
                        rows.append({**row, "status": "has_diffs", "local_size": local_size, "remote_size": remote_size})
            elif remote is None:
                if is_dir:
                    rows.append({**row, "status": "local_only_dir"})
                else:
                    rows.append({**row, "status": "local_only", "size": local.stat().st_size})
            else:
                row["unsupported_local"] = binding is None
                if is_dir:
                    rows.append({**row, "status": "dropbox_only_dir"})
                else:
                    rows.append({**row, "status": "dropbox_only", "size": remote.get("Size") or 0})
        children.sort(key=lambda child: child.path.casefold())
        return children, rows

    def _batch_rows(
        self,
        folder: str | SyncPath,
        recursive: bool,
        workers: int = 1,
        status_id: str | None = None,
        *,
        from_local: bool = False,
    ) -> list[dict[str, Any]]:
        if recursive:
            return self._batch_rows_parallel(folder, workers, status_id=status_id, from_local=from_local)
        if isinstance(folder, SyncPath):
            _, rows = self._batch_sync_scan(folder, recursive=False, from_local=from_local, status_id=status_id)
            return rows
        return self._direct_batch_rows(folder)

    def _batch_rows_parallel(
        self,
        folder: str | SyncPath,
        workers: int,
        status_id: str | None = None,
        *,
        from_local: bool = False,
    ) -> list[dict[str, Any]]:
        progress = BatchPlanProgress()

        def scan(target: str | SyncPath) -> tuple[str, list[str] | list[SyncPath], list[dict[str, Any]]]:
            if isinstance(target, SyncPath):
                children, rows = self._batch_sync_scan(
                    target, recursive=True, from_local=from_local, progress=progress, status_id=status_id,
                )
                return target.path, children, rows
            children, rows = self._batch_scan(target, progress, status_id=status_id)
            return target, children, rows

        rel_path = folder.path if isinstance(folder, SyncPath) else folder
        results: dict[str, tuple[list[str], list[dict[str, Any]]]] = {}
        scheduled = {rel_path}
        progress.dispatch()
        with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="sync-plan") as executor:
            pending = {executor.submit(scan, folder)}
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    path, children, rows = future.result()
                    child_paths = [child.path if isinstance(child, SyncPath) else child for child in children]
                    results[path] = (child_paths, rows)
                    for child, child_path in zip(children, child_paths):
                        if child_path in scheduled:
                            continue
                        scheduled.add(child_path)
                        progress.dispatch()
                        pending.add(executor.submit(scan, child))

        rows: list[dict[str, Any]] = []

        def append_postorder(path: str) -> None:
            children, direct_rows = results[path]
            for child in children:
                append_postorder(child)
            rows.extend(direct_rows)

        append_postorder(rel_path)
        return rows

    def _sync_plan_workers(self) -> int:
        return max(1, int(getattr(self.app.sync_jobs, "worker_count", 1) or 1))

    def build_batch_plan_snapshot(
        self,
        rel_path: str,
        action: str,
        recursive: bool,
        status_id: str | None = None,
    ) -> BatchPlanSnapshot:
        """Build an immutable batch plan snapshot with source/destination evidence.

        Legacy directional contract (preserved until Phase 4):
        - ``local_to_dropbox_all`` selects local-only dirs, local-only files,
          and differing (``has_diffs``) files.
        - ``dropbox_only_to_local_all`` selects Dropbox-only dirs and
          Dropbox-only files only; differing files are not overwritten locally.
        """
        if self.app.local_root is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local comparison is not configured.")
        if action not in {"local_to_dropbox_all", "dropbox_only_to_local_all"}:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported batch sync action.")

        if status_id is not None:
            syncstate.update(status_id, message="Batch planning", command=f"Planning {rel_path or '/'}")
        from_local = action == "local_to_dropbox_all"
        folder = self._resolve_sync_folder(rel_path, from_local=from_local)
        rows = self._batch_rows(
            folder, recursive, workers=self._sync_plan_workers(), status_id=status_id, from_local=from_local,
        )
        grouped: dict[str, list[PlannedSyncOperation]] = {kind: [] for kind in OPERATION_GROUP_ORDER}
        for row in rows:
            status = row["status"]
            if action == "local_to_dropbox_all":
                if status == "local_only_dir":
                    grouped["local_dir_to_dropbox"].append(PlannedSyncOperation(
                        kind="local_dir_to_dropbox",
                        path=str(row["path"]),
                        local_path=str(row["local_path"]),
                        remote_path=str(row["remote_path"]),
                        size=None,
                        source_status="local_only_dir",
                        remote_exists=False,
                        local_exists=True,
                    ))
                elif status == "local_only":
                    local_size = int(row.get("local_size", row.get("size", 0)) or 0)
                    grouped["local_to_dropbox"].append(PlannedSyncOperation(
                        kind="local_to_dropbox",
                        path=str(row["path"]),
                        local_path=str(row["local_path"]),
                        remote_path=str(row["remote_path"]),
                        size=local_size,
                        source_status="local_only",
                        remote_exists=False,
                        local_exists=True,
                        remote_size=None,
                        local_size=local_size,
                    ))
                elif status == "has_diffs":
                    local_size = int(row.get("local_size", row.get("size", 0)) or 0)
                    remote_size = int(row.get("remote_size", 0) or 0)
                    grouped["local_to_dropbox"].append(PlannedSyncOperation(
                        kind="local_to_dropbox",
                        path=str(row["path"]),
                        local_path=str(row["local_path"]),
                        remote_path=str(row["remote_path"]),
                        size=local_size,
                        source_status="has_diffs",
                        remote_exists=True,
                        local_exists=True,
                        remote_size=remote_size,
                        local_size=local_size,
                    ))
            elif action == "dropbox_only_to_local_all":
                if status in {"dropbox_only_dir", "dropbox_only"} and row.get("unsupported_local"):
                    raise UnsupportedPathError("Path cannot be represented as a local file name.")
                if status == "dropbox_only_dir":
                    grouped["dropbox_dir_to_local"].append(PlannedSyncOperation(
                        kind="dropbox_dir_to_local",
                        path=str(row["path"]),
                        local_path=str(row["local_path"]),
                        remote_path=str(row["remote_path"]),
                        size=None,
                        source_status="dropbox_only_dir",
                        remote_exists=True,
                        local_exists=False,
                    ))
                elif status == "dropbox_only":
                    remote_size = int(row.get("remote_size", row.get("size", 0)) or 0)
                    grouped["dropbox_to_local"].append(PlannedSyncOperation(
                        kind="dropbox_to_local",
                        path=str(row["path"]),
                        local_path=str(row["local_path"]),
                        remote_path=str(row["remote_path"]),
                        size=remote_size,
                        source_status="dropbox_only",
                        remote_exists=True,
                        local_exists=False,
                        remote_size=remote_size,
                        local_size=None,
                    ))

        def _dir_plan_key(op: PlannedSyncOperation) -> tuple[int, str]:
            return (-op.path.count("/"), op.path.casefold())

        grouped["local_dir_to_dropbox"].sort(key=_dir_plan_key)
        grouped["dropbox_dir_to_local"].sort(key=_dir_plan_key)
        ordered_ops: list[PlannedSyncOperation] = []
        for kind in OPERATION_GROUP_ORDER:
            ordered_ops.extend(grouped[kind])
        return BatchPlanSnapshot(
            rel_path=rel_path,
            action=action,
            recursive=bool(recursive),
            remote=self.app.remote,
            local_root=str(self.app.local_root),
            operations=tuple(ordered_ops),
        )

    def plan_batch_sync(self, rel_path: str, action: str, recursive: bool, status_id: str | None = None) -> dict[str, Any]:
        return self.build_batch_plan_snapshot(rel_path, action, recursive, status_id=status_id).to_public_dict()

    def _snapshot_from_plan(
        self,
        plan: BatchPlanSnapshot | dict[str, Any],
        *,
        rel_path: str = "",
        action: str = "",
        recursive: bool = False,
    ) -> BatchPlanSnapshot:
        if isinstance(plan, BatchPlanSnapshot):
            return plan
        groups = plan.get("groups", {}) if isinstance(plan, dict) else {}
        operations: list[PlannedSyncOperation] = []
        for kind in OPERATION_GROUP_ORDER:
            for item in groups.get(kind, []):
                size_raw = item.get("size")
                size_val = int(size_raw) if size_raw is not None else None
                if kind == "local_dir_to_dropbox":
                    op = PlannedSyncOperation(
                        kind=kind,
                        path=str(item["path"]),
                        local_path=str(item["local_path"]),
                        remote_path=str(item["remote_path"]),
                        size=None,
                        source_status="local_only_dir",
                        remote_exists=False,
                        local_exists=True,
                    )
                elif kind == "dropbox_dir_to_local":
                    op = PlannedSyncOperation(
                        kind=kind,
                        path=str(item["path"]),
                        local_path=str(item["local_path"]),
                        remote_path=str(item["remote_path"]),
                        size=None,
                        source_status="dropbox_only_dir",
                        remote_exists=True,
                        local_exists=False,
                    )
                elif kind == "dropbox_to_local":
                    raw_remote_size = item.get("remote_size")
                    explicit_remote_size = int(raw_remote_size) if raw_remote_size is not None else None
                    if (
                        size_val is not None
                        and explicit_remote_size is not None
                        and explicit_remote_size != size_val
                    ):
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            f"Batch plan has inconsistent remote size evidence for {item['path']!r}. "
                            "Please replan and confirm again.",
                        )
                    remote_size = explicit_remote_size if explicit_remote_size is not None else size_val
                    op = PlannedSyncOperation(
                        kind=kind,
                        path=str(item["path"]),
                        local_path=str(item["local_path"]),
                        remote_path=str(item["remote_path"]),
                        size=size_val if size_val is not None else remote_size,
                        source_status="dropbox_only",
                        remote_exists=True,
                        local_exists=False,
                        remote_size=remote_size,
                        local_size=None,
                    )
                else:
                    raw_remote_exists = item.get("remote_exists")
                    remote_exists = bool(raw_remote_exists) if isinstance(raw_remote_exists, bool) else None
                    raw_remote_size = item.get("remote_size")
                    remote_size = int(raw_remote_size) if raw_remote_size is not None else None
                    raw_local_size = item.get("local_size")
                    local_size = int(raw_local_size) if raw_local_size is not None else size_val
                    source_status = str(item.get("source_status") or "")
                    if not source_status and remote_exists is not None:
                        source_status = "has_diffs" if remote_exists else "local_only"
                    op = PlannedSyncOperation(
                        kind=kind,
                        path=str(item["path"]),
                        local_path=str(item["local_path"]),
                        remote_path=str(item["remote_path"]),
                        size=size_val,
                        source_status=source_status,
                        remote_exists=remote_exists,
                        local_exists=True,
                        remote_size=remote_size,
                        local_size=local_size,
                    )
                operations.append(op)
        return BatchPlanSnapshot(
            rel_path=rel_path,
            action=str(action or plan.get("action", "")),
            recursive=bool(recursive if action else plan.get("recursive", recursive)),
            remote=self.app.remote,
            local_root=str(self.app.local_root) if self.app.local_root is not None else "",
            operations=tuple(operations),
        )

    def _local_only_delete_files(self, rel_path: str, recursive: bool) -> list[Path]:
        root_local = local_directory(self.app, rel_path)
        if root_local is None or not root_local.exists() or not root_local.is_dir() or root_local.is_symlink():
            return []

        def scan_dir(
            cur_rel: str,
            cur_local: Path,
            remote_missing: bool,
        ) -> tuple[list[tuple[str, Path, bool]], list[Path]]:
            try:
                local_children = [
                    child
                    for child in cur_local.iterdir()
                    if not is_ignored_name(child.name) and not child.is_symlink()
                ]
            except OSError:
                return [], []
            if not local_children:
                return [], []
            if remote_missing:
                remote_items: list[dict[str, Any]] = []
            else:
                try:
                    remote_items = self.app.rclone.lsjson(remote_target(self.app.remote, cur_rel))
                except BrowserError:
                    remote_items = []
                    remote_missing = True
            entries = entries_from_remote_items(remote_items, cur_local)
            found_files: list[Path] = []
            child_dirs: list[tuple[str, Path, bool]] = []
            for row in entries:
                raw_local = row.get("local_path")
                if not raw_local:
                    continue
                local_path = Path(raw_local)
                if local_path.is_symlink():
                    continue
                if row.get("is_dir"):
                    if recursive and row.get("local") and local_path.is_dir():
                        child_rel = child_canonical_path(cur_rel, row["name"])
                        child_remote_missing = remote_missing or not row.get("remote")
                        child_dirs.append((child_rel, local_path, child_remote_missing))
                elif row.get("local") and not row.get("remote") and local_path.is_file():
                    found_files.append(local_path)
            return child_dirs, found_files

        if not recursive:
            _, files = scan_dir(rel_path, root_local, False)
            files.sort(key=lambda item: str(item).casefold())
            return files

        collected: list[Path] = []
        workers = self._sync_plan_workers()
        with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="delete-bat") as executor:
            pending = {executor.submit(scan_dir, rel_path, root_local, False)}
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    child_dirs, found_files = future.result()
                    collected.extend(found_files)
                    for child_rel, child_local, child_remote_missing in child_dirs:
                        pending.add(executor.submit(scan_dir, child_rel, child_local, child_remote_missing))
        collected.sort(key=lambda item: str(item).casefold())
        return collected

    def local_only_delete_batch(self, rel_path: str, recursive: bool) -> tuple[str, int]:
        if self.app.local_root is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local comparison is not configured.")
        local_only_files = self._local_only_delete_files(rel_path, recursive)
        lines = [
            "@echo off",
            "chcp 65001 >nul",
            "setlocal DisableDelayedExpansion",
            "rem Generated by dropbox_browser. Review before running.",
            "rem Deletes local-only files only; Dropbox files are not touched.",
            f"set /p CONFIRM=Are you sure you want to delete {len(local_only_files)} file(s)? Enter y to continue: ",
            'if /i not "%CONFIRM%"=="y" exit /b 0',
            "",
        ]
        lines.extend(f"del /f /q {batch_literal(local_path)}" for local_path in local_only_files)
        lines.extend(["", "endlocal", ""])
        return "\r\n".join(lines), len(local_only_files)

    def _cleanup_batch_plans_locked(self, now: float | None = None) -> None:
        ttl = getattr(self.app, "BATCH_PLAN_TTL_SECONDS", BATCH_PLAN_TTL_SECONDS)
        cutoff = (now if now is not None else time.time()) - ttl
        for token, record in list(self._batch_plans.items()):
            if record.created_at < cutoff:
                self._batch_plans.pop(token, None)

    def store_batch_plan(
        self,
        rel_path: str,
        action: str,
        recursive: bool,
        plan: BatchPlanSnapshot | dict[str, Any],
    ) -> str:
        current_local_root = str(self.app.local_root) if self.app.local_root is not None else ""
        if isinstance(plan, BatchPlanSnapshot):
            if (
                plan.rel_path != rel_path
                or plan.action != action
                or plan.recursive != bool(recursive)
                or plan.remote != self.app.remote
                or plan.local_root != current_local_root
            ):
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    "Batch plan snapshot does not match storage parameters.",
                )
            snapshot = plan
        else:
            snapshot = self._snapshot_from_plan(plan, rel_path=rel_path, action=action, recursive=recursive)
        token = uuid.uuid4().hex
        with self._batch_plan_lock:
            self._cleanup_batch_plans_locked()
            self._batch_plans[token] = StoredBatchPlan(
                token=token,
                created_at=time.time(),
                rel_path=rel_path,
                action=action,
                recursive=bool(recursive),
                remote=snapshot.remote,
                local_root=snapshot.local_root,
                snapshot=snapshot,
            )
        return token

    def consume_batch_plan_snapshot(
        self,
        token: str,
        rel_path: str,
        action: str,
        recursive: bool,
    ) -> BatchPlanSnapshot:
        with self._batch_plan_lock:
            self._cleanup_batch_plans_locked()
            record = self._batch_plans.pop(token, None)
        if record is None:
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "Batch plan is missing, expired, or already used. Please replan and confirm again.",
            )
        current_local_root = str(self.app.local_root) if self.app.local_root is not None else ""
        if (
            record.rel_path != rel_path
            or record.action != action
            or record.recursive != bool(recursive)
            or record.remote != self.app.remote
            or record.local_root != current_local_root
        ):
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "Batch plan does not match the confirmed request. Please replan and confirm again.",
            )
        return record.snapshot

    def consume_batch_plan(self, token: str, rel_path: str, action: str, recursive: bool) -> dict[str, Any]:
        return self.consume_batch_plan_snapshot(token, rel_path, action, recursive).to_public_dict()

    def start_batch_plan(self, rel_path: str, action: str, recursive: bool) -> str:
        label = f"batch plan {action.replace('_', ' ')}: {rel_path or '/'}"
        op_id = syncstate.start(label)
        syncstate.update(
            op_id,
            percent=0,
            current=0,
            total=0,
            message="Batch planning",
            command=f"Preparing recursive scan for {rel_path or '/'}",
        )

        def run_plan() -> None:
            fc = getattr(self.app, "folder_cache", None)
            pause_bg_fn = getattr(fc, "pause_background_for_foreground_io", None) if fc is not None else None
            default_bid = getattr(getattr(self.app, "backend_registry", None), "default_backend_id", None)
            plan_bids = [bid for bid in (default_bid, "local") if bid]
            if callable(pause_bg_fn):
                try:
                    pause_bg = pause_bg_fn(reason="sync_plan", backend_ids=plan_bids or None)
                except TypeError:
                    pause_bg = pause_bg_fn(reason="sync_plan")
            else:
                pause_bg = nullcontext()
            try:
                with pause_bg:
                    snapshot = self.build_batch_plan_snapshot(rel_path, action, recursive, status_id=op_id)
                token = self.store_batch_plan(rel_path, action, recursive, snapshot)
                public_plan = snapshot.to_public_dict()
                syncstate.update(op_id, plan=public_plan, plan_token=token, total=snapshot.total, command="")
                syncstate.complete(op_id, "Batch plan complete")
            except Exception as exc:
                syncstate.fail(op_id, str(exc))

        thread = threading.Thread(target=run_plan, daemon=True, name="sync-batch-plan")
        thread.start()
        return op_id

    def _local_dir_entries(
        self,
        directory: Path,
        checked_local_dirs: dict[Path, dict[str, Path]],
    ) -> dict[str, Path]:
        cached = checked_local_dirs.get(directory)
        if cached is not None:
            return cached
        entries = {
            child.name: child
            for child in directory.iterdir()
            if not is_ignored_name(child.name)
        }
        checked_local_dirs[directory] = entries
        return entries

    def _revalidate_remote_operation(
        self,
        op: PlannedSyncOperation,
        checked_listings: dict[str, dict[str, list[dict[str, Any]]]],
    ) -> None:
        planned_path = op.path
        expected_remote_target = remote_target(self.app.remote, planned_path)
        if expected_remote_target != op.remote_path:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Remote target changed since planning for {planned_path!r}. Please replan and confirm again.",
            )
        resolved_path, siblings = self.app.validate_remote_path(
            planned_path,
            checked_listings=checked_listings,
            allow_missing_parents=True,
            bypass_cache=True,
            publish_cache=False,
        )
        if resolved_path != planned_path:
            raise AmbiguousPathError(
                f"Remote identity changed since planning for {planned_path!r} (resolved to {resolved_path!r}). "
                "Please replan and confirm again."
            )
        leaf_name = canonical_basename(planned_path)
        matches = siblings.get(leaf_name, [])
        if len(matches) > 1:
            raise AmbiguousPathError(f"Remote path is ambiguous: more than one sibling is named {leaf_name!r}.")
        is_dir_op = op.kind in {"local_dir_to_dropbox", "dropbox_dir_to_local"}
        from_remote = op.kind in {"dropbox_to_local", "dropbox_dir_to_local"}
        if from_remote and not matches:
            raise MissingPathError(
                f"Remote {'folder' if is_dir_op else 'file'} {leaf_name!r} not found. Please replan and confirm again."
            )
        if matches:
            remote_is_dir = bool(matches[0].get("IsDir"))
            if remote_is_dir != is_dir_op:
                raise AmbiguousPathError(
                    f"Remote item type changed since planning for {planned_path!r}. Please replan and confirm again."
                )
        leaf_key = filename_compare_key(leaf_name)
        if op.kind == "dropbox_to_local":
            if op.remote_size is None:
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Batch plan lacks required remote size evidence for {planned_path!r}. Please replan and confirm again.",
                )
            live_size = matches[0].get("Size")
            if live_size is None:
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Remote file size is unavailable for {planned_path!r}. Please replan and confirm again.",
                )
            if int(live_size) != op.remote_size:
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Remote file changed since planning for {planned_path!r}. Please replan and confirm again.",
                )
        elif op.kind == "local_to_dropbox":
            if op.remote_exists is None:
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Batch plan lacks required remote evidence for {planned_path!r}. Please replan and confirm again.",
                )
            if op.remote_exists is False:
                if matches:
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Remote file appeared since planning for {planned_path!r}. Please replan and confirm again.",
                    )
                if any(
                    other != leaf_name and filename_compare_key(other) == leaf_key
                    for other in siblings
                ):
                    raise AmbiguousPathError(
                        f"Remote sibling collision appeared for {planned_path!r}. Please replan and confirm again."
                    )
            elif op.remote_exists is True:
                if not matches:
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Remote file disappeared since planning for {planned_path!r}. Please replan and confirm again.",
                    )
                live_size = matches[0].get("Size")
                if live_size is None or op.remote_size is None or int(live_size) != op.remote_size:
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Remote file changed since planning for {planned_path!r}. Please replan and confirm again.",
                    )
        elif op.kind == "local_dir_to_dropbox":
            if not matches and any(
                other != leaf_name and filename_compare_key(other) == leaf_key
                for other in siblings
            ):
                raise AmbiguousPathError(
                    f"Remote sibling collision appeared for {planned_path!r}. Please replan and confirm again."
                )

    def _revalidate_local_operation(
        self,
        op: PlannedSyncOperation,
        checked_listings: dict[str, dict[str, list[dict[str, Any]]]],
        checked_local_dirs: dict[Path, dict[str, Path]],
    ) -> None:
        local_root = self.app.local_root
        if local_root is None or not local_root.is_dir():
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local comparison is not configured.")
        planned_local = Path(op.local_path)
        try:
            local_rel_parts = planned_local.relative_to(local_root).parts
        except ValueError as exc:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Local path is outside the configured local root for {op.path!r}. Please replan and confirm again.",
            ) from exc
        remote_segments = logical_segments(op.path)
        if not remote_segments or len(local_rel_parts) != len(remote_segments):
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Local destination binding changed since planning for {op.path!r}. Please replan and confirm again.",
            )
        from_local = op.kind in {"local_to_dropbox", "local_dir_to_dropbox"}
        is_dir_op = op.kind in {"local_dir_to_dropbox", "dropbox_dir_to_local"}

        current_local_dir = local_root
        parent_rel = ""
        for index, (remote_seg, local_seg) in enumerate(zip(remote_segments, local_rel_parts)):
            is_leaf = index == len(remote_segments) - 1
            remote_siblings_map = checked_listings.get(parent_rel, {})
            remote_names = [
                name
                for name, items in remote_siblings_map.items()
                if not is_ignored_name(name)
                for _ in items
            ]

            if current_local_dir is None:
                if from_local:
                    raise MissingPathError(
                        f"Local parent folder disappeared since planning for {op.path!r}. Please replan and confirm again."
                    )
                if local_seg != remote_seg:
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Local destination binding changed since planning for {op.path!r}. Please replan and confirm again.",
                    )
                if sum(1 for name in remote_names if filename_compare_key(name) == filename_compare_key(remote_seg)) > 1:
                    raise AmbiguousPathError(
                        f"Remote sibling name collision prevents local creation for {op.path!r}. Please replan and confirm again."
                    )
                parent_rel = child_canonical_path(parent_rel, remote_seg)
                continue

            locals_by_name = self._local_dir_entries(current_local_dir, checked_local_dirs)
            pairing = match_sibling_names(remote_names, locals_by_name)
            matches = pairing.matched_names()
            paired_locals = set(matches.values())
            ambiguous_remote = {name for conflict in pairing.ambiguous for name in conflict.remote_names}
            ambiguous_local = {name for conflict in pairing.ambiguous for name in conflict.local_names}
            if remote_seg in ambiguous_remote or local_seg in ambiguous_local:
                raise AmbiguousPathError(
                    f"Sibling name match is ambiguous for {op.path!r}. Please replan and confirm again."
                )

            prefix_rel = canonical_path(local_rel_parts[: index + 1])
            try:
                confined = safe_join_local(local_root, prefix_rel)
            except UnsupportedPathError as exc:
                raise UnsupportedPathError(
                    f"{local_seg!r} cannot be represented as a local file name."
                ) from exc
            expected_step_path = current_local_dir / local_seg
            if confined.parts != expected_step_path.parts:
                raise AmbiguousPathError(
                    f"Local sync path {op.path!r} resolves outside its bound location. Please replan and confirm again."
                )

            existing_child = locals_by_name.get(local_seg)
            if from_local:
                if existing_child is None:
                    raise MissingPathError(
                        f"Local {'folder' if (is_dir_op or not is_leaf) else 'file'} {op.path!r} disappeared since planning. "
                        "Please replan and confirm again."
                    )
                if remote_seg in matches:
                    if matches[remote_seg] != local_seg:
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            f"Local binding changed since planning for {op.path!r}. Please replan and confirm again.",
                        )
                else:
                    if local_seg in paired_locals:
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            f"Local entry {local_seg!r} now matches another remote sibling. Please replan and confirm again.",
                        )
                    if decode_rclone_literal_escapes(local_seg) != remote_seg:
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            f"Local binding changed since planning for {op.path!r}. Please replan and confirm again.",
                        )
                    seg_key = filename_compare_key(remote_seg)
                    local_only_keys = Counter(
                        filename_compare_key(decode_rclone_literal_escapes(name))
                        for name in locals_by_name
                        if name not in paired_locals
                    )
                    if (
                        any(filename_compare_key(name) == seg_key for name in remote_names)
                        or local_only_keys[seg_key] > 1
                    ):
                        raise AmbiguousPathError(
                            f"Sibling name collision appeared for {op.path!r}. Please replan and confirm again."
                        )
                if not is_leaf:
                    if not existing_child.is_dir():
                        raise AmbiguousPathError(
                            f"Local parent folder changed type since planning for {op.path!r}. Please replan and confirm again."
                        )
                    current_local_dir = existing_child
                else:
                    if existing_child.is_dir() != is_dir_op:
                        raise AmbiguousPathError(
                            f"Local item type changed since planning for {op.path!r}. Please replan and confirm again."
                        )
                    if op.kind == "local_to_dropbox" and op.local_size is not None:
                        live_local_size = existing_child.stat().st_size
                        if live_local_size != op.local_size:
                            raise BrowserError(
                                HTTPStatus.CONFLICT,
                                f"Local file changed since planning for {op.path!r}. Please replan and confirm again.",
                            )
            else:
                if not is_leaf:
                    if existing_child is not None:
                        if not existing_child.is_dir():
                            raise AmbiguousPathError(
                                f"Local parent folder changed type since planning for {op.path!r}. Please replan and confirm again."
                            )
                        if matches.get(remote_seg) != local_seg:
                            raise BrowserError(
                                HTTPStatus.CONFLICT,
                                f"Local parent binding changed since planning for {op.path!r}. Please replan and confirm again.",
                            )
                        current_local_dir = existing_child
                    else:
                        if remote_seg in matches:
                            raise BrowserError(
                                HTTPStatus.CONFLICT,
                                f"Local parent appeared under another spelling since planning for {op.path!r}. "
                                "Please replan and confirm again.",
                            )
                        if local_seg != remote_seg:
                            raise BrowserError(
                                HTTPStatus.CONFLICT,
                                f"Local parent binding changed since planning for {op.path!r}. Please replan and confirm again.",
                            )
                        try:
                            expected_step_path.lstat()
                        except FileNotFoundError:
                            pass
                        else:
                            raise AmbiguousPathError(
                                f"Local parent {local_seg!r} aliases an existing entry. Please replan and confirm again."
                            )
                        seg_key = filename_compare_key(remote_seg)
                        if (
                            sum(1 for name in pairing.unmatched_remote if filename_compare_key(name) == seg_key) > 1
                            or any(
                                filename_compare_key(name) == seg_key
                                for name in locals_by_name
                                if name not in paired_locals
                            )
                        ):
                            raise AmbiguousPathError(
                                f"Local parent sibling collision appeared for {op.path!r}. Please replan and confirm again."
                            )
                        current_local_dir = None
                else:
                    if existing_child is not None or remote_seg in matches:
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            f"Local destination appeared since planning for {op.path!r}. Please replan and confirm again.",
                        )
                    if local_seg != remote_seg:
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            f"Local destination binding changed since planning for {op.path!r}. Please replan and confirm again.",
                        )
                    try:
                        expected_step_path.lstat()
                    except FileNotFoundError:
                        pass
                    else:
                        raise AmbiguousPathError(
                            f"Local destination {local_seg!r} aliases an existing entry. Please replan and confirm again."
                        )
                    seg_key = filename_compare_key(remote_seg)
                    if (
                        sum(1 for name in pairing.unmatched_remote if filename_compare_key(name) == seg_key) > 1
                        or any(
                            filename_compare_key(name) == seg_key
                            for name in locals_by_name
                            if name not in paired_locals
                        )
                    ):
                        raise AmbiguousPathError(
                            f"Local destination sibling collision appeared for {op.path!r}. Please replan and confirm again."
                        )

            parent_rel = child_canonical_path(parent_rel, remote_seg)

        if not from_local:
            full_rel = canonical_path(local_rel_parts)
            try:
                confined_full = safe_join_local(local_root, full_rel)
            except UnsupportedPathError as exc:
                raise UnsupportedPathError(
                    f"{local_rel_parts[-1]!r} cannot be represented as a local file name."
                ) from exc
            if confined_full.parts != planned_local.parts:
                raise AmbiguousPathError(
                    f"Local destination {op.path!r} resolves outside its bound location. Please replan and confirm again."
                )

    def batch_sync_operations(
        self,
        plan: BatchPlanSnapshot | dict[str, Any],
    ) -> list[tuple[str, dict[str, Any]]]:
        snapshot = self._snapshot_from_plan(plan)
        if not snapshot.operations:
            return []
        if self.app.local_root is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local comparison is not configured.")
        if snapshot.remote != self.app.remote or snapshot.local_root != str(self.app.local_root):
            raise BrowserError(
                HTTPStatus.CONFLICT,
                "Batch plan does not match the active remote or local root. Please replan and confirm again.",
            )
        checked_listings: dict[str, dict[str, list[dict[str, Any]]]] = {}
        checked_local_dirs: dict[Path, dict[str, Path]] = {}
        operations: list[tuple[str, dict[str, Any]]] = []
        for op in snapshot.operations:
            self._revalidate_remote_operation(op, checked_listings)
            self._revalidate_local_operation(op, checked_listings, checked_local_dirs)
            operations.append((op.kind, op.to_dict()))
        return operations

    def single_sync_operation(self, rel_path: str, direction: str) -> tuple[str, dict[str, str]]:
        if self.app.local_root is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local comparison is not configured.")
        if direction not in {"local_to_dropbox", "dropbox_to_local"}:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported sync direction.")
        if not rel_path:
            raise MissingPathError("Sync file not found.")
        from_local = direction == "local_to_dropbox"
        if not from_local:
            remote_target(self.app.remote, rel_path)
        folder = self._resolve_sync_folder(parent_canonical_path(rel_path), from_local=from_local)
        name = canonical_basename(rel_path)
        entry = self._select_sync_entry(folder, name, from_local=from_local)
        if from_local and entry.local is None and not entry.ambiguous:
            raise MissingPathError(f"Local file {name!r} not found.")
        binding = self._bind_sync_entry(folder, entry, is_dir=False)
        return direction, self._sync_item(binding)

    def verify_execution_local_path(self, local_path: Path, rel_path: str) -> Path:
        local_root = self.app.local_root
        if local_root is None or not local_root.is_dir():
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local comparison is not configured.")
        try:
            local_rel_parts = local_path.relative_to(local_root).parts
        except ValueError as exc:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Local path is outside the configured local root for {rel_path!r}.",
            ) from exc
        if not local_rel_parts:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Local path cannot target the local root directly for {rel_path!r}.",
            )
        confined = safe_join_local(local_root, canonical_path(local_rel_parts))
        if confined.parts != local_path.parts:
            raise AmbiguousPathError(
                f"Local sync path {rel_path!r} resolves outside its bound location."
            )
        return confined

    def _verify_remote_absent(self, rel_path: str, *, retry: bool = False) -> None:
        resolved_rel, siblings = self.app.validate_remote_path(
            rel_path,
            allow_missing_parents=True,
            bypass_cache=True,
            publish_cache=False,
        )
        name = canonical_basename(resolved_rel)
        existing = siblings.get(name) or []
        if existing:
            stage = "retry" if retry else "execution"
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Remote destination appeared before {stage} for {rel_path!r}. Refusing unapproved overwrite.",
            )

    @staticmethod
    def _accepts_kwarg(func: Any, name: str) -> bool:
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError):
            return False
        return any(
            param.name == name or param.kind == inspect.Parameter.VAR_KEYWORD
            for param in sig.parameters.values()
        )

    def _call_copy_file_overwrite(
        self,
        source: str | Path,
        destination: str | Path,
        *,
        size_bytes: int | None,
        before_attempt: Any,
        cancel_token: RcloneCancelToken | None = None,
    ) -> None:
        copy_fn = self.app.rclone.copy_file_overwrite
        kwargs: dict[str, Any] = {"size_bytes": size_bytes}
        if cancel_token is not None and self._accepts_kwarg(copy_fn, "cancel_token"):
            kwargs["cancel_token"] = cancel_token
        if self._accepts_kwarg(copy_fn, "before_attempt"):
            kwargs["before_attempt"] = before_attempt
            copy_fn(source, destination, **kwargs)
            return
        before_attempt()
        copy_fn(source, destination, **kwargs)

    def execute_sync_operation(
        self,
        kind: str,
        item: dict[str, Any],
        *,
        attempt: int = 1,
        cancel_token: RcloneCancelToken | None = None,
        ensure_remote_mkdir: Any = None,
        ancestor_cache: Any = None,
    ) -> None:
        if kind in {"dir_copy", "file_copy"}:
            self.generalized.execute_operation(
                kind,
                item,
                attempt=attempt,
                cancel_token=cancel_token,
                ensure_remote_mkdir=ensure_remote_mkdir,
                ancestor_cache=ancestor_cache,
            )
            return
        rel_path = str(item.get("path") or "")
        local_path = self.verify_execution_local_path(Path(item["local_path"]), rel_path)
        remote_path = str(item["remote_path"])
        if kind == "local_to_dropbox":
            expected_local_size = item.get("local_size")
            remote_must_be_absent = item.get("remote_exists") is False
            upload_attempt = attempt

            def _guard_upload() -> None:
                nonlocal upload_attempt
                checked_local = self.verify_execution_local_path(local_path, rel_path)
                if checked_local.is_symlink() or not checked_local.is_file():
                    raise BrowserError(HTTPStatus.NOT_FOUND, "Local file not found.")
                live_size = checked_local.stat().st_size
                if expected_local_size is not None and live_size != int(expected_local_size):
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Local file changed before execution for {rel_path!r}. Please replan and confirm again.",
                    )
                if remote_must_be_absent:
                    self._verify_remote_absent(rel_path, retry=upload_attempt > 1)
                upload_attempt += 1

            size_bytes = int(item["size"]) if item.get("size") is not None else None
            self._call_copy_file_overwrite(
                local_path,
                remote_path,
                size_bytes=size_bytes,
                before_attempt=_guard_upload,
                cancel_token=cancel_token,
            )
        elif kind == "local_dir_to_dropbox":
            if local_path.is_symlink() or not local_path.is_dir():
                raise BrowserError(HTTPStatus.NOT_FOUND, "Local folder not found.")
            segments = logical_segments(rel_path) if rel_path else []
            mkdir_fn = self.app.rclone.mkdir
            mkdir_accepts_cancel = self._accepts_kwarg(mkdir_fn, "cancel_token")
            for index in range(1, len(segments) + 1):
                target = remote_target(self.app.remote, canonical_path(segments[:index]))
                if cancel_token is not None and mkdir_accepts_cancel:
                    mkdir_fn(target, cancel_token=cancel_token)
                else:
                    mkdir_fn(target)
        elif kind == "dropbox_to_local":
            local_must_be_absent = item.get("local_exists") is False

            def _guard_download() -> None:
                checked_local = self.verify_execution_local_path(local_path, rel_path)
                if checked_local.is_symlink():
                    raise BrowserError(
                        HTTPStatus.CONFLICT,
                        f"Local destination {rel_path!r} is a symlink. Refusing write.",
                    )
                if local_must_be_absent:
                    try:
                        checked_local.lstat()
                    except FileNotFoundError:
                        pass
                    else:
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            f"Local destination appeared before execution for {rel_path!r}. Refusing unapproved overwrite.",
                        )
                checked_local.parent.mkdir(parents=True, exist_ok=True)
                self.verify_execution_local_path(checked_local, rel_path)

            size_bytes = int(item["size"]) if item.get("size") is not None else None
            self._call_copy_file_overwrite(
                remote_path,
                local_path,
                size_bytes=size_bytes,
                before_attempt=_guard_download,
                cancel_token=cancel_token,
            )
        elif kind == "dropbox_dir_to_local":
            if local_path.is_symlink():
                raise BrowserError(
                    HTTPStatus.CONFLICT,
                    f"Local destination {rel_path!r} is a symlink. Refusing write.",
                )
            if item.get("local_exists") is False:
                try:
                    local_path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    if not local_path.is_dir():
                        raise BrowserError(
                            HTTPStatus.CONFLICT,
                            f"Local destination appeared before execution for {rel_path!r}. Refusing unapproved overwrite.",
                        )
            local_path.mkdir(parents=True, exist_ok=True)
            self.verify_execution_local_path(local_path, rel_path)
        else:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported sync direction.")

    def start_generalized_batch_plan(
        self,
        rel_path: str,
        source_backend_id: str,
        dest_backend_ids: list[str] | tuple[str, ...],
        *,
        recursive: bool = False,
        kind: str = "folder",
    ) -> str:
        # Validate endpoints synchronously before spawning the background planner.
        self.generalized.validate_endpoints(source_backend_id, dest_backend_ids)
        dest_list = tuple(dest_backend_ids)
        label = f"sync plan {source_backend_id} -> {', '.join(dest_list)}: {rel_path or '/'}"
        op_id = syncstate.start(label)
        syncstate.update(
            op_id,
            percent=0,
            current=0,
            total=0,
            message="Batch planning",
            command=f"Preparing live scan for {rel_path or '/'}",
        )

        def run_plan() -> None:
            fc = getattr(self.app, "folder_cache", None)
            pause_bg_fn = getattr(fc, "pause_background_for_foreground_io", None) if fc is not None else None
            plan_bids = [source_backend_id, *dest_list]
            if callable(pause_bg_fn):
                try:
                    pause_bg = pause_bg_fn(reason="sync_plan", backend_ids=plan_bids)
                except TypeError:
                    pause_bg = pause_bg_fn(reason="sync_plan")
            else:
                pause_bg = nullcontext()
            try:
                with pause_bg:
                    snapshot = self.generalized.build_batch_plan_snapshot(
                        rel_path,
                        source_backend_id,
                        dest_list,
                        recursive=recursive,
                        kind=kind,
                        status_id=op_id,
                    )
                token = self.generalized.store_plan(snapshot)
                public_plan = snapshot.to_public_dict(self.app.backend_registry)
                syncstate.update(op_id, plan=public_plan, plan_token=token, total=snapshot.total, command="")
                syncstate.complete(op_id, "Batch plan complete")
            except Exception as exc:
                syncstate.fail(op_id, str(exc))

        thread = threading.Thread(target=run_plan, daemon=True, name="sync-generalized-plan")
        thread.start()
        return op_id

    def invalidate_sync_targets(
        self,
        touched: set[tuple[str, str]] | list[tuple[str, str]],
        *,
        synced_items: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    ) -> None:
        """Smartly patch or invalidate listing, ancestor folder-aggregate, and diff caches
        for every touched ``(backend_id, parent_rel)``.

        - Never invalidates ancestor ``listing_cache`` entries (a write inside ``a/b/c``
          changes recursive aggregates on ``a/b``, ``a``, ``""`` in ``folder_cache``,
          not their direct listings).
        - For remote leaves with a warm ``listing_cache`` entry and verified post-write
          item metadata (``synced_items``), patches ``listing_cache`` in place and primes
          ``folder_cache`` direct items immediately with zero extra ``rclone lsjson`` calls.
        - Falls back to generation-fenced leaf invalidation/re-warm when no warm listing
          exists or the target outcome was uncertain.
        """
        registry = getattr(self.app, "backend_registry", None)
        if registry is None:
            self.invalidate_sync_parents({parent for _, parent in touched})
            return
        from .backends import RcloneBackendAdapter, rclone_lsjson_flags_for_adapter

        listing_cache = getattr(self.app, "listing_cache", None)
        folder_cache = getattr(self.app, "folder_cache", None)
        local_adapter = registry.local_backend
        local_touched_parents: set[str] = set()
        seen_leaves: set[tuple[str, str]] = set()
        unpatched_remote_leaves: list[tuple[RcloneBackendAdapter, str]] = []
        seen_folder_ancestors: set[tuple[str, str]] = set()

        for backend_id, parent in touched:
            normalized = parent or ""
            if not registry.has(backend_id):
                continue
            adapter = registry.get(backend_id)
            leaf_key = (adapter.backend_id, normalized)
            if leaf_key in seen_leaves:
                continue
            seen_leaves.add(leaf_key)

            # 1. Invalidate recursive folder-cache metadata for the leaf and its ancestors.
            segments = logical_segments(normalized) if normalized else []
            for index in range(len(segments), -1, -1):
                ancestor = canonical_path(segments[:index])
                pair = (adapter.backend_id, ancestor)
                if pair in seen_folder_ancestors:
                    continue
                seen_folder_ancestors.add(pair)
                self.app.invalidate_backend_cache(
                    adapter.backend_id,
                    ancestor,
                    recursive=False,
                    include_ancestors=False,
                    invalidate_listing=False,
                    invalidate_artifact_identity=False,
                )

            # 2. For remote leaves, patch warm listing_cache in place when possible;
            #    otherwise invalidate only this leaf's listing_cache.
            if isinstance(adapter, RcloneBackendAdapter) and adapter.capabilities.readable:
                patched_items: list[dict[str, Any]] | None = None
                leaf_updates = (synced_items or {}).get(leaf_key)
                allow_legacy_ns = False
                default_ns_fn = getattr(self.app, "_default_rclone_namespace", None)
                if callable(default_ns_fn):
                    try:
                        _, allow_legacy_flag = default_ns_fn()
                        allow_legacy_ns = bool(
                            allow_legacy_flag and adapter.backend_id == registry.default_backend_id
                        )
                    except Exception:
                        allow_legacy_ns = False
                if (
                    leaf_updates
                    and listing_cache is not None
                    and hasattr(listing_cache, "patch_items")
                ):
                    target = adapter.target(normalized)
                    patched_items = listing_cache.patch_items(
                        target,
                        leaf_updates,
                        namespace=adapter.cache_namespace,
                        case_sensitive=bool(adapter.capabilities.case_sensitive),
                    )
                    if allow_legacy_ns:
                        listing_cache.patch_items(
                            target,
                            leaf_updates,
                            namespace="legacy",
                            case_sensitive=bool(adapter.capabilities.case_sensitive),
                        )
                if patched_items is not None:
                    if folder_cache is not None and hasattr(folder_cache, "prime_direct_listing_for_backend"):
                        folder_cache.prime_direct_listing_for_backend(
                            adapter.backend_id,
                            normalized,
                            patched_items,
                        )
                else:
                    if listing_cache is not None:
                        target = adapter.target(normalized)
                        try:
                            listing_cache.invalidate(target, namespace=adapter.cache_namespace)
                        except TypeError:
                            listing_cache.invalidate(target)
                        if allow_legacy_ns:
                            try:
                                listing_cache.invalidate(target, namespace="legacy")
                            except TypeError:
                                pass
                    unpatched_remote_leaves.append((adapter, normalized))

            if local_adapter is not None and adapter.backend_id == local_adapter.backend_id:
                local_touched_parents.add(normalized)

        # When local is mutated (e.g. dropbox -> local or gdrive -> local), only invalidate
        # paired legacy local-diff folder-cache records on the backend that stores them
        # (not unrelated multi-backend clouds whose FolderCache records are independent of local).
        if local_touched_parents and folder_cache is not None:
            legacy_diff_bid = getattr(folder_cache, "_legacy_remote_backend_id", None)
            if legacy_diff_bid and registry.has(legacy_diff_bid):
                local_ancestors: set[str] = set()
                for parent in local_touched_parents:
                    segs = logical_segments(parent) if parent else []
                    for index in range(len(segs), -1, -1):
                        local_ancestors.add(canonical_path(segs[:index]))
                for ancestor in local_ancestors:
                    self.app.invalidate_folder_metadata(ancestor, backend_id=legacy_diff_bid)

        # For a small set of unpatched remote leaves (cold cache before sync or partial
        # failure), do a generation-fenced re-warm so post-sync UI updates stay snappy
        # without ever resurrecting stale data past a concurrent invalidation.
        if listing_cache is not None and 0 < len(unpatched_remote_leaves) <= 3:
            for adapter, parent_rel in unpatched_remote_leaves:
                rclone_client = adapter.rclone if adapter.rclone is not None else self.app.rclone
                if rclone_client is None:
                    continue
                target = adapter.target(parent_rel)
                extra_args = rclone_lsjson_flags_for_adapter(adapter)
                listing_gen = (
                    listing_cache.generation(target, namespace=adapter.cache_namespace)
                    if hasattr(listing_cache, "generation")
                    else None
                )
                folder_gen = (
                    folder_cache.generation_for_backend(adapter.backend_id, parent_rel)
                    if folder_cache is not None and hasattr(folder_cache, "generation_for_backend")
                    else None
                )
                track_io = getattr(folder_cache, "track_io", None) if folder_cache is not None else None
                if callable(track_io):
                    try:
                        io_ctx = track_io(backend_id=adapter.backend_id)
                    except TypeError:
                        io_ctx = track_io()
                else:
                    io_ctx = nullcontext()
                try:
                    with io_ctx:
                        items = rclone_client.lsjson(
                            target,
                            flight_key=(adapter.cache_namespace, listing_gen),
                            bypass_singleflight=True,
                            extra_args=extra_args,
                        )
                    if isinstance(items, list):
                        stored = True
                        try:
                            if listing_gen is not None:
                                stored = bool(
                                    listing_cache.set(
                                        target,
                                        items,
                                        expected_generation=listing_gen,
                                        namespace=adapter.cache_namespace,
                                    )
                                )
                            else:
                                listing_cache.set(target, items, namespace=adapter.cache_namespace)
                        except TypeError:
                            listing_cache.set(target, items)
                        if (
                            stored
                            and folder_cache is not None
                            and hasattr(folder_cache, "prime_direct_listing_for_backend")
                        ):
                            folder_cache.prime_direct_listing_for_backend(
                                adapter.backend_id,
                                parent_rel,
                                items,
                                expected_generation=folder_gen,
                            )
                except Exception:
                    pass

    def invalidate_sync_parents(self, parents: list[str] | set[str]) -> None:
        default_adapter = (
            self.app.backend_registry.default_backend
            if getattr(self.app, "backend_registry", None) is not None
            and not self.app.backend_registry.default_backend.is_local
            else None
        )
        local_adapter = (
            self.app.backend_registry.local_backend
            if getattr(self.app, "backend_registry", None) is not None
            else None
        )
        for parent in parents:
            normalized = parent or ""
            if default_adapter is not None:
                self.app.invalidate_backend_cache(
                    default_adapter.backend_id,
                    normalized,
                    recursive=False,
                    include_ancestors=True,
                    invalidate_ancestor_listings=False,
                )
            else:
                if self.app.listing_cache:
                    self.app.listing_cache.invalidate(remote_target(self.app.remote, normalized))
                self.app.invalidate_folder_metadata(normalized)
            if local_adapter is not None:
                self.app.invalidate_folder_metadata(normalized, backend_id=local_adapter.backend_id)

    def sync_item(self, rel_path: str, direction: str) -> None:
        kind, item = self.single_sync_operation(rel_path, direction)
        self.execute_sync_operation(kind, item)
        self.invalidate_sync_parents({parent_canonical_path(item["path"])})
