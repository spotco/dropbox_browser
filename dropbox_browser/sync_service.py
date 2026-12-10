"""Sync path binding, batch planning/confirmation, execution, and local-only script helpers."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
from http import HTTPStatus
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
from .rclone import is_directory_not_found_message
from .windows_names import (
    decode_rclone_literal_escapes,
    decode_rclone_literal_escapes_path,
    match_sibling_names,
    resolve_local_source,
)

BATCH_PLAN_TTL_SECONDS = 15 * 60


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


@dataclass
class StoredBatchPlan:
    token: str
    created_at: float
    rel_path: str
    action: str
    recursive: bool
    plan: dict[str, Any]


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

    def plan_batch_sync(self, rel_path: str, action: str, recursive: bool, status_id: str | None = None) -> dict[str, Any]:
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
        groups: dict[str, list[dict[str, str]]] = {
            "local_dir_to_dropbox": [],
            "local_to_dropbox": [],
            "dropbox_dir_to_local": [],
            "dropbox_to_local": [],
        }
        for row in rows:
            item = {
                "path": row["path"],
                "local_path": row["local_path"],
                "remote_path": row["remote_path"],
            }
            if action == "local_to_dropbox_all":
                if row["status"] == "local_only_dir":
                    groups["local_dir_to_dropbox"].append(item)
                elif row["status"] in {"local_only", "has_diffs"}:
                    item["size"] = row.get("local_size", row.get("size", 0))
                    groups["local_to_dropbox"].append(item)
            elif action == "dropbox_only_to_local_all":
                if row["status"] in {"dropbox_only_dir", "dropbox_only"} and row.get("unsupported_local"):
                    raise UnsupportedPathError("Path cannot be represented as a local file name.")
                if row["status"] == "dropbox_only_dir":
                    groups["dropbox_dir_to_local"].append(item)
                elif row["status"] == "dropbox_only":
                    item["size"] = row.get("remote_size", row.get("size", 0))
                    groups["dropbox_to_local"].append(item)

        def _dir_plan_key(item: dict[str, str]) -> tuple[int, str]:
            path = str(item.get("path") or "")
            return (-path.count("/"), path.casefold())

        groups["local_dir_to_dropbox"].sort(key=_dir_plan_key)
        groups["dropbox_dir_to_local"].sort(key=_dir_plan_key)
        return {
            "action": action,
            "recursive": recursive,
            "groups": groups,
            "total": sum(len(items) for items in groups.values()),
        }

    def local_only_delete_batch(self, rel_path: str, recursive: bool) -> tuple[str, int]:
        if self.app.local_root is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local comparison is not configured.")
        rows = self._batch_rows(rel_path, recursive, workers=self._sync_plan_workers())
        local_only_files = [
            row
            for row in rows
            if row.get("status") == "local_only" and row.get("local_path") and Path(row["local_path"]).is_file()
        ]
        local_only_files.sort(key=lambda row: str(row["local_path"]).casefold())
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
        lines.extend(f"del /f /q {batch_literal(Path(row['local_path']))}" for row in local_only_files)
        lines.extend(["", "endlocal", ""])
        return "\r\n".join(lines), len(local_only_files)

    def _cleanup_batch_plans_locked(self, now: float | None = None) -> None:
        ttl = getattr(self.app, "BATCH_PLAN_TTL_SECONDS", BATCH_PLAN_TTL_SECONDS)
        cutoff = (now if now is not None else time.time()) - ttl
        for token, record in list(self._batch_plans.items()):
            if record.created_at < cutoff:
                self._batch_plans.pop(token, None)

    def store_batch_plan(self, rel_path: str, action: str, recursive: bool, plan: dict[str, Any]) -> str:
        token = uuid.uuid4().hex
        with self._batch_plan_lock:
            self._cleanup_batch_plans_locked()
            self._batch_plans[token] = StoredBatchPlan(
                token=token,
                created_at=time.time(),
                rel_path=rel_path,
                action=action,
                recursive=recursive,
                plan=plan,
            )
        return token

    def consume_batch_plan(self, token: str, rel_path: str, action: str, recursive: bool) -> dict[str, Any]:
        with self._batch_plan_lock:
            self._cleanup_batch_plans_locked()
            record = self._batch_plans.pop(token, None)
        if record is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Batch plan is missing, expired, or already used.")
        if record.rel_path != rel_path or record.action != action or record.recursive != recursive:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Batch plan does not match the confirmed request.")
        return record.plan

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
            try:
                plan = self.plan_batch_sync(rel_path, action, recursive, status_id=op_id)
                token = self.store_batch_plan(rel_path, action, recursive, plan)
                syncstate.update(op_id, plan=plan, plan_token=token, total=plan["total"], command="")
                syncstate.complete(op_id, "Batch plan complete")
            except Exception as exc:
                syncstate.fail(op_id, str(exc))

        thread = threading.Thread(target=run_plan, daemon=True, name="sync-batch-plan")
        thread.start()
        return op_id

    def batch_sync_operations(self, plan: dict[str, Any]) -> list[tuple[str, dict[str, str]]]:
        operations: list[tuple[str, dict[str, str]]] = []
        for kind in ("local_dir_to_dropbox", "dropbox_dir_to_local", "local_to_dropbox", "dropbox_to_local"):
            operations.extend((kind, item) for item in plan.get("groups", {}).get(kind, []))
        checked_listings: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for kind, item in operations:
            planned_path = item["path"]
            resolved_path, siblings = self.app.validate_remote_path(
                planned_path,
                checked_listings=checked_listings,
                allow_missing_parents=True,
                bypass_cache=True,
            )
            if resolved_path != planned_path:
                raise AmbiguousPathError(
                    f"Remote identity changed since planning for {planned_path!r} (resolved to {resolved_path!r})."
                )
            leaf_name = canonical_basename(planned_path)
            matches = siblings.get(leaf_name, [])
            if len(matches) > 1:
                raise AmbiguousPathError(f"Remote path is ambiguous: more than one sibling is named {leaf_name!r}.")
            is_dir_op = kind in {"local_dir_to_dropbox", "dropbox_dir_to_local"}
            from_remote = kind in {"dropbox_to_local", "dropbox_dir_to_local"}
            if from_remote and not matches:
                raise MissingPathError(f"Remote {'folder' if is_dir_op else 'file'} {leaf_name!r} not found.")
            if matches:
                remote_is_dir = bool(matches[0].get("IsDir"))
                if remote_is_dir != is_dir_op:
                    raise AmbiguousPathError(f"Remote item type changed since planning for {planned_path!r}.")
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

    def execute_sync_operation(self, kind: str, item: dict[str, str]) -> None:
        local_path = Path(item["local_path"])
        remote_path = item["remote_path"]
        if kind == "local_to_dropbox":
            if not local_path.is_file():
                raise BrowserError(HTTPStatus.NOT_FOUND, "Local file not found.")
            size_bytes = int(item.get("size") or local_path.stat().st_size)
            self.app.rclone.copy_file_overwrite(local_path, remote_path, size_bytes=size_bytes)
        elif kind == "local_dir_to_dropbox":
            if not local_path.is_dir():
                raise BrowserError(HTTPStatus.NOT_FOUND, "Local folder not found.")
            segments = logical_segments(item["path"]) if item.get("path") else []
            for index in range(1, len(segments) + 1):
                self.app.rclone.mkdir(remote_target(self.app.remote, canonical_path(segments[:index])))
        elif kind == "dropbox_to_local":
            local_path.parent.mkdir(parents=True, exist_ok=True)
            size_bytes = int(item["size"]) if item.get("size") is not None else None
            self.app.rclone.copy_file_overwrite(remote_path, local_path, size_bytes=size_bytes)
        elif kind == "dropbox_dir_to_local":
            local_path.mkdir(parents=True, exist_ok=True)
        else:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Unsupported sync direction.")

    def invalidate_sync_parents(self, parents: list[str] | set[str]) -> None:
        for parent in parents:
            normalized = parent or ""
            if self.app.listing_cache:
                segments = logical_segments(normalized) if normalized else []
                for index in range(len(segments), -1, -1):
                    ancestor = canonical_path(segments[:index])
                    self.app.listing_cache.invalidate(remote_target(self.app.remote, ancestor))
            self.app.invalidate_folder_metadata(normalized)

    def sync_item(self, rel_path: str, direction: str) -> None:
        kind, item = self.single_sync_operation(rel_path, direction)
        self.execute_sync_operation(kind, item)
        self.invalidate_sync_parents({parent_canonical_path(item["path"])})
