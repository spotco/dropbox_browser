"""Cached recursive search, progressive late-child sessions, and pure candidate filtering."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
from http import HTTPStatus
import inspect
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
import uuid

from .browse_service import (
    entries_from_remote_items,
    file_statuses_for_entries,
    local_directory,
    remote_siblings,
    sort_entries,
    status_label_for_entry,
)
from .errors import BrowserError
from .foldercache_compute import parse_direct_listing
from .ignored import is_ignored_name
from .namekeys import filename_compare_key
from .paths import (
    UnsupportedPathError,
    canonical_basename,
    child_canonical_path,
    remote_target,
)
from .windows_names import decode_rclone_literal_escapes, match_sibling_names

_SEARCH_SEPARATOR_RE = re.compile(r"[_./\\\-\s]+")


def normalize_search_text(value: str) -> str:
    return " ".join(
        part for part in _SEARCH_SEPARATOR_RE.split(filename_compare_key(value or "")) if part
    )


def tokenize_search_text(value: str) -> list[str]:
    normalized = normalize_search_text(value)
    return normalized.split(" ") if normalized else []


def root_relative_path(root_rel_path: str, full_path: str) -> str:
    if not root_rel_path:
        return full_path
    prefix = root_rel_path.rstrip("/") + "/"
    if full_path == root_rel_path:
        return ""
    if full_path.startswith(prefix):
        return full_path[len(prefix):]
    return full_path


def search_candidate_names(
    rel_path: str,
    remote_items: list[dict[str, Any]],
    local_folder: Path | None,
    query_tokens: list[str],
    search_root_path: str | None = None,
) -> tuple[set[str], set[str]]:
    """Return remote/local names that can produce search rows without stating local files."""
    remote_entries = remote_siblings(remote_items)

    local_entries: dict[str, Path] = {}
    if local_folder and local_folder.exists() and local_folder.is_dir():
        try:
            for child in local_folder.iterdir():
                if not is_ignored_name(child.name):
                    local_entries[child.name] = child
        except OSError:
            local_entries = {}

    sibling_match = match_sibling_names(
        (name for name, items in remote_entries.items() for _ in items),
        local_entries,
    )
    matched_local_names = set(sibling_match.matched_names().values())
    root_path = search_root_path if search_root_path is not None else rel_path

    def matches_query(name: str) -> bool:
        if not query_tokens:
            return True
        child_rel_path = child_canonical_path(rel_path, name)
        child_relative_path = root_relative_path(root_path, child_rel_path)
        name_key = normalize_search_text(name)
        path_key = normalize_search_text(child_relative_path)
        return all(token in name_key or token in path_key for token in query_tokens)

    candidate_remote_names = {
        name for name in remote_entries if matches_query(name)
    }
    candidate_local_names = {
        name
        for name in local_entries
        if name not in matched_local_names
        and matches_query(decode_rclone_literal_escapes(name))
    }
    return candidate_remote_names, candidate_local_names


@dataclass
class CachedRecursiveSearchSnapshot:
    rel_path: str
    remote_path: str
    query: str
    entries: list[dict[str, Any]]
    cache_status: str
    complete: bool
    pending: bool
    pending_folder_count: int
    queued_folder_count: int
    missing_folder_count: int
    missing_listing_count: int
    scanned_folder_count: int
    generated_at: float
    scanned_direct_item_count: int = 0
    hydrated_row_count: int = 0
    folder_cache_record_read_count: int = 0
    planning_elapsed_ms: float = 0.0
    candidate_scan_elapsed_ms: float = 0.0
    row_hydration_elapsed_ms: float = 0.0
    snapshot_cache_hit: bool = False


class SearchSnapshotCache:
    """Small revision-keyed LRU for complete remote-only search snapshots."""

    def __init__(self, max_entries: int = 8) -> None:
        self.max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[tuple[Any, ...], CachedRecursiveSearchSnapshot] = OrderedDict()

    def get(self, key: tuple[Any, ...]) -> CachedRecursiveSearchSnapshot | None:
        snapshot = self._entries.get(key)
        if snapshot is None:
            return None
        self._entries.move_to_end(key)
        return replace(snapshot, entries=[dict(row) for row in snapshot.entries], snapshot_cache_hit=True)

    def put(self, key: tuple[Any, ...], snapshot: CachedRecursiveSearchSnapshot) -> None:
        self._entries[key] = replace(snapshot, entries=[dict(row) for row in snapshot.entries])
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)


def cached_direct_items_for_search(
    app: Any,
    remote_path: str,
    record_lookup: Callable[[str], dict[str, Any] | None] | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
    folder_data: dict[str, Any] | None = None
    if app.folder_cache is not None:
        cached = record_lookup(remote_path) if record_lookup is not None else app.folder_cache.get(remote_path)
        if isinstance(cached, dict):
            folder_data = cached
            direct_items = cached.get("direct_items")
            if isinstance(direct_items, list) and all(isinstance(item, dict) for item in direct_items):
                return folder_data, [dict(item) for item in direct_items]
    if app.listing_cache is not None:
        default_ns = (
            app.backend_registry.default_backend.cache_namespace
            if getattr(app, "backend_registry", None) is not None and not app.backend_registry.default_backend.is_local
            else None
        )
        direct_items = None
        if default_ns is not None:
            try:
                direct_items = app.listing_cache.get(remote_path, namespace=default_ns)
            except TypeError:
                direct_items = None
        if direct_items is None:
            direct_items = app.listing_cache.get(remote_path)
        if direct_items is not None:
            return folder_data, [dict(item) for item in direct_items]
    return folder_data, None


def _accepts_keyword(function: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == name or parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


def _folder_cache_revision(folder_cache: Any) -> int | None:
    if folder_cache is None:
        return None
    revision_value = getattr(folder_cache, "revision", None)
    if callable(revision_value):
        revision_value = revision_value()
    if isinstance(revision_value, int) and not isinstance(revision_value, bool):
        return revision_value
    return None


def _request_search_folder(folder_cache: Any, remote_path: str, page_epoch: float, consumer: str | None) -> bool:
    if folder_cache is None or not hasattr(folder_cache, "request"):
        return False
    try:
        if consumer is not None and _accepts_keyword(folder_cache.request, "consumer"):
            folder_cache.request(remote_path, page_epoch, consumer=consumer)
        else:
            folder_cache.request(remote_path, page_epoch)
        return True
    except Exception:
        return False


def build_cached_recursive_search(
    app: Any,
    rel_path: str,
    query: str,
    *,
    recursive: bool = True,
    on_result: Callable[[dict[str, Any]], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    demand_consumer: str | None = None,
    wait_for_progress: Callable[[float], None] | None = None,
    max_wait_seconds: float = 60.0,
    wait_poll_interval: float = 0.03,
) -> CachedRecursiveSearchSnapshot:
    """Scan cached folder listings recursively, with optional progressive late-child waiting.

    When ``on_result`` and ``wait_for_progress`` are supplied (incremental
    ``CachedSearchSession``), directories whose direct listing is not yet
    available are requested under ``demand_consumer`` and tracked in
    ``waiting_paths``. Only those waiting directories are checked as background
    workers finish — already-scanned directories are never rescanned and
    emitted rows are deduplicated by ``(is_dir, canonical_path)``.
    """
    root_remote_path = remote_target(app.remote, rel_path)
    normalized_query = (query or "").strip()
    query_tokens = tokenize_search_text(normalized_query)
    snapshot_cache_key: tuple[Any, ...] | None = None
    if app.local_root is None and app.folder_cache is not None:
        revision_value = _folder_cache_revision(app.folder_cache)
        if revision_value is not None:
            snapshot_cache_key = (root_remote_path, normalized_query, bool(recursive), revision_value)
            cached_snapshot = app._search_snapshot_cache.get(snapshot_cache_key)
            if cached_snapshot is not None:
                if on_result is not None:
                    for cached_row in cached_snapshot.entries:
                        on_result(dict(cached_row))
                if on_progress is not None:
                    on_progress({
                        "scanned_folder_count": cached_snapshot.scanned_folder_count,
                        "scanned_direct_item_count": cached_snapshot.scanned_direct_item_count,
                        "hydrated_row_count": cached_snapshot.hydrated_row_count,
                        "folder_cache_record_read_count": 0,
                        "planning_elapsed_ms": 0.0,
                        "candidate_scan_elapsed_ms": 0.0,
                        "row_hydration_elapsed_ms": 0.0,
                        "pending_folder_count": 0,
                        "queued_folder_count": 0,
                        "missing_folder_count": 0,
                        "missing_listing_count": 0,
                    })
                return cached_snapshot

    record_cache: dict[str, dict[str, Any] | None] = {}
    folder_cache_record_read_count = 0

    def record_lookup(remote_path: str, *, fresh: bool = False) -> dict[str, Any] | None:
        nonlocal folder_cache_record_read_count
        if fresh or remote_path not in record_cache:
            if app.folder_cache is None:
                record_cache[remote_path] = None
            else:
                folder_cache_record_read_count += 1
                cached = app.folder_cache.get(remote_path)
                record_cache[remote_path] = cached if isinstance(cached, dict) else None
        return record_cache[remote_path]

    ensure_result: dict[str, int | float] = {
        "queued_folder_count": 0,
        "pending_folder_count": 0,
        "missing_folder_count": 0,
    }
    incremental_session = on_result is not None
    can_wait_for_workers = bool(
        incremental_session
        and wait_for_progress is not None
        and app.folder_cache is not None
        and hasattr(app.folder_cache, "request")
    )
    search_page_epoch = time.time()
    if (
        incremental_session
        and app.folder_cache is not None
        and hasattr(app.folder_cache, "page_epoch_for")
    ):
        try:
            search_page_epoch = app.folder_cache.page_epoch_for(rel_path)
        except Exception:
            search_page_epoch = time.time()
    if (
        not incremental_session
        and recursive
        and app.folder_cache is not None
        and hasattr(app.folder_cache, "page_epoch_for")
        and hasattr(app.folder_cache, "ensure_known_subtree")
    ):
        planning_started = time.perf_counter()
        page_epoch = app.folder_cache.page_epoch_for(rel_path)
        ensure_method = app.folder_cache.ensure_known_subtree
        if (
            getattr(app.folder_cache, "supports_record_lookup", False)
            and _accepts_keyword(ensure_method, "record_lookup")
        ):
            ensure_result = ensure_method(
                root_remote_path,
                page_epoch,
                record_lookup=record_lookup,
                trace_dedup=False,
            )
        else:
            ensure_result = ensure_method(root_remote_path, page_epoch)
        planning_elapsed_ms = (time.perf_counter() - planning_started) * 1000
    else:
        planning_elapsed_ms = 0.0

    results: list[dict[str, Any]] = []
    emitted_keys: set[tuple[bool, str]] = set()
    scanned_remote_paths: set[str] = set()
    # remote_path -> (rel_path, requested_at_monotonic, retried_once)
    waiting_paths: OrderedDict[str, tuple[str, float, bool]] = OrderedDict()
    failed_paths: set[str] = set()
    frontier: list[tuple[str, str]] = [(rel_path, root_remote_path)]
    queued_for_search_count = 0

    scanned_folder_count = 0
    scanned_direct_item_count = 0
    hydrated_row_count = 0
    scanned_pending_folder_count = 0
    candidate_scan_elapsed = 0.0
    row_hydration_elapsed = 0.0
    scan_cancelled = False

    def publish_progress() -> None:
        if on_progress is None:
            return
        missing_now = len(waiting_paths) + len(failed_paths)
        on_progress({
            "scanned_folder_count": scanned_folder_count,
            "scanned_direct_item_count": scanned_direct_item_count,
            "hydrated_row_count": hydrated_row_count,
            "folder_cache_record_read_count": folder_cache_record_read_count,
            "planning_elapsed_ms": round(planning_elapsed_ms, 3),
            "candidate_scan_elapsed_ms": round(candidate_scan_elapsed, 3),
            "row_hydration_elapsed_ms": round(row_hydration_elapsed, 3),
            "pending_folder_count": max(missing_now, scanned_pending_folder_count),
            "queued_folder_count": queued_for_search_count,
            "missing_folder_count": missing_now,
            "missing_listing_count": missing_now,
        })

    def drain_frontier(
        *,
        fresh_lookup: bool = False,
        preloaded: dict[str, tuple[dict[str, Any] | None, list[dict[str, Any]]]] | None = None,
    ) -> None:
        nonlocal scanned_folder_count, scanned_direct_item_count, hydrated_row_count
        nonlocal scanned_pending_folder_count, candidate_scan_elapsed, row_hydration_elapsed
        nonlocal scan_cancelled, queued_for_search_count

        index = 0
        while index < len(frontier):
            if cancel_check is not None and cancel_check():
                scan_cancelled = True
                break
            current_rel_path, current_remote_path = frontier[index]
            index += 1
            if current_remote_path in scanned_remote_paths or current_remote_path in failed_paths:
                continue

            if preloaded is not None and current_remote_path in preloaded:
                folder_data, direct_items = preloaded.pop(current_remote_path)
            else:
                folder_data, direct_items = cached_direct_items_for_search(
                    app,
                    current_remote_path,
                    lambda path, fresh=fresh_lookup: record_lookup(path, fresh=fresh),
                )
            if direct_items is None:
                if current_remote_path not in waiting_paths:
                    if incremental_session and _request_search_folder(
                        app.folder_cache,
                        current_remote_path,
                        search_page_epoch,
                        demand_consumer,
                    ):
                        queued_for_search_count += 1
                    if can_wait_for_workers:
                        waiting_paths[current_remote_path] = (current_rel_path, time.monotonic(), False)
                    else:
                        failed_paths.add(current_remote_path)
                    publish_progress()
                continue

            waiting_paths.pop(current_remote_path, None)
            scanned_remote_paths.add(current_remote_path)

            if (
                incremental_session
                and not can_wait_for_workers
                and isinstance(folder_data, dict)
                and not folder_data.get("complete")
            ):
                scanned_pending_folder_count += 1

            scanned_folder_count += 1
            scanned_direct_item_count += len(direct_items)
            candidate_started = time.perf_counter()
            local_folder = local_directory(app, current_rel_path)
            candidate_remote_names, candidate_local_names = search_candidate_names(
                current_rel_path,
                direct_items,
                local_folder,
                query_tokens,
                rel_path,
            )
            listing_metadata = parse_direct_listing(direct_items, current_remote_path)
            candidate_scan_elapsed += (time.perf_counter() - candidate_started) * 1000

            hydration_started = time.perf_counter()
            entries = entries_from_remote_items(
                direct_items,
                local_folder,
                candidate_remote_names=candidate_remote_names,
                candidate_local_names=candidate_local_names,
            )
            entries = sort_entries(entries, "name", "asc")
            current_folder_cache = dict(folder_data) if folder_data is not None else {}
            if app.local_root:
                current_folder_cache["file_statuses"] = file_statuses_for_entries(
                    entries,
                    has_local_root=True,
                )

            folder_cache_map: dict[str, Any] = {}
            for entry in entries:
                if entry["is_dir"] and entry["remote"]:
                    child_rel_path = child_canonical_path(current_rel_path, entry["name"])
                    try:
                        child_remote_path = remote_target(app.remote, child_rel_path)
                    except UnsupportedPathError:
                        child_remote_path = ""
                    if child_remote_path:
                        child_folder_data = record_lookup(child_remote_path)
                        folder_cache_map[entry["name"]] = child_folder_data
                        entry["cached_size"] = child_folder_data.get("size") if isinstance(child_folder_data, dict) else None
                        entry["cached_mtime"] = child_folder_data.get("newest_mtime") if isinstance(child_folder_data, dict) else None
                    else:
                        folder_cache_map[entry["name"]] = None
                        entry["cached_size"] = None
                        entry["cached_mtime"] = None
                entry["status_label"] = status_label_for_entry(
                    entry,
                    has_local_root=bool(app.local_root),
                    folder_cache_map=folder_cache_map,
                    current_folder_cache=current_folder_cache,
                )
            hydrated_row_count += len(entries)
            row_hydration_elapsed += (time.perf_counter() - hydration_started) * 1000

            remote_child_paths = {
                str(folder.get("name")): str(folder.get("remote_path"))
                for folder in listing_metadata.direct_folders
                if folder.get("name") and folder.get("remote_path")
            }
            for entry in entries:
                child_rel_path = child_canonical_path(current_rel_path, entry["name"])
                result_key = (bool(entry["is_dir"]), child_rel_path)
                if result_key not in emitted_keys:
                    emitted_keys.add(result_key)
                    result_row = dict(entry)
                    result_row["path"] = child_rel_path
                    result_row["relative_path"] = root_relative_path(rel_path, child_rel_path)
                    if entry["is_dir"]:
                        result_row["search_child_folder_cache"] = folder_cache_map.get(entry["name"])
                    results.append(result_row)
                    if on_result is not None:
                        on_result(dict(result_row))

                if recursive and entry["is_dir"] and entry["remote"]:
                    try:
                        fallback_remote = remote_target(app.remote, child_rel_path)
                    except UnsupportedPathError:
                        fallback_remote = ""
                    child_remote_path = remote_child_paths.get(entry["name"], fallback_remote)
                    if child_remote_path and child_remote_path not in scanned_remote_paths:
                        frontier.append((child_rel_path, child_remote_path))

            if recursive:
                hydrated_remote_names = {
                    str(entry["name"])
                    for entry in entries
                    if entry["is_dir"] and entry["remote"]
                }
                for child_name, child_remote_path in remote_child_paths.items():
                    if child_name not in hydrated_remote_names and child_remote_path not in scanned_remote_paths:
                        child_rel_path = child_canonical_path(current_rel_path, child_name)
                        frontier.append((child_rel_path, child_remote_path))

            publish_progress()
        frontier.clear()

    # Initial BFS pass over everything currently cached.
    drain_frontier(fresh_lookup=False)

    # Progressive late-child consumption: wait only for missing directories in
    # waiting_paths (never rescanning already-scanned folders).
    if can_wait_for_workers and waiting_paths and not scan_cancelled:
        assert wait_for_progress is not None
        record_state_fn = getattr(app.folder_cache, "record_state", None)
        last_revision = _folder_cache_revision(app.folder_cache)
        while waiting_paths and not scan_cancelled:
            if cancel_check is not None and cancel_check():
                scan_cancelled = True
                break
            if getattr(app.folder_cache, "_shutdown", False):
                failed_paths.update(waiting_paths.keys())
                waiting_paths.clear()
                break

            now_mono = time.monotonic()
            ready_to_scan: list[tuple[str, str]] = []
            ready_payloads: dict[str, tuple[dict[str, Any] | None, list[dict[str, Any]]]] = {}
            progressed = False
            for w_remote, (w_rel, requested_at, retried_once) in list(waiting_paths.items()):
                folder_data, direct_items = cached_direct_items_for_search(
                    app,
                    w_remote,
                    lambda path: record_lookup(path, fresh=True),
                )
                if direct_items is not None:
                    waiting_paths.pop(w_remote, None)
                    ready_to_scan.append((w_rel, w_remote))
                    ready_payloads[w_remote] = (folder_data, direct_items)
                    progressed = True
                    continue
                state = record_state_fn(w_remote) if callable(record_state_fn) else None
                if state == "failed":
                    waiting_paths.pop(w_remote, None)
                    failed_paths.add(w_remote)
                    progressed = True
                    continue
                if now_mono - requested_at >= max_wait_seconds:
                    waiting_paths.pop(w_remote, None)
                    failed_paths.add(w_remote)
                    progressed = True
                    continue
                if state in {"idle", "cancelled"} and not retried_once:
                    if _request_search_folder(app.folder_cache, w_remote, search_page_epoch, demand_consumer):
                        queued_for_search_count += 1
                    waiting_paths[w_remote] = (w_rel, requested_at, True)

            if ready_to_scan:
                frontier.extend(ready_to_scan)
                drain_frontier(fresh_lookup=True, preloaded=ready_payloads)
                last_revision = _folder_cache_revision(app.folder_cache)
                continue

            if progressed:
                publish_progress()
                if not waiting_paths:
                    break

            current_revision = _folder_cache_revision(app.folder_cache)
            if current_revision is not None and current_revision != last_revision:
                last_revision = current_revision
                continue

            wait_for_progress(wait_poll_interval)

    missing_listing_count = len(waiting_paths) + len(failed_paths)
    pending_folder_count = max(
        int(ensure_result.get("pending_folder_count", 0) or 0),
        scanned_pending_folder_count,
        missing_listing_count,
    )
    queued_folder_count = max(
        int(ensure_result.get("queued_folder_count", 0) or 0),
        queued_for_search_count,
    )
    missing_folder_count = max(
        int(ensure_result.get("missing_folder_count", 0) or 0),
        missing_listing_count,
    )
    if can_wait_for_workers:
        pending = len(waiting_paths) > 0
        complete = not scan_cancelled and missing_listing_count == 0
    else:
        pending = pending_folder_count > 0 or missing_listing_count > 0
        complete = (
            not scan_cancelled
            and pending_folder_count == 0
            and missing_folder_count == 0
            and missing_listing_count == 0
        )
    if complete:
        cache_status = "complete"
    elif scanned_folder_count > 0 or pending or missing_listing_count > 0:
        cache_status = "partial"
    else:
        cache_status = "unavailable"

    snapshot = CachedRecursiveSearchSnapshot(
        rel_path=rel_path,
        remote_path=root_remote_path,
        query=normalized_query,
        entries=results,
        cache_status=cache_status,
        complete=complete,
        pending=pending,
        pending_folder_count=pending_folder_count,
        queued_folder_count=queued_folder_count,
        missing_folder_count=missing_folder_count,
        missing_listing_count=missing_listing_count,
        scanned_folder_count=scanned_folder_count,
        generated_at=time.time(),
        scanned_direct_item_count=scanned_direct_item_count,
        hydrated_row_count=hydrated_row_count,
        folder_cache_record_read_count=folder_cache_record_read_count,
        planning_elapsed_ms=round(planning_elapsed_ms, 3),
        candidate_scan_elapsed_ms=round(candidate_scan_elapsed, 3),
        row_hydration_elapsed_ms=round(row_hydration_elapsed, 3),
    )
    if snapshot_cache_key is not None and snapshot.complete:
        latest_rev = _folder_cache_revision(app.folder_cache)
        if latest_rev is not None and latest_rev == snapshot_cache_key[3]:
            app._search_snapshot_cache.put(snapshot_cache_key, snapshot)
    return snapshot


class CachedSearchSession:
    """One cancellable background search scan with progressive late-child consumption."""

    IDLE_TTL_SECONDS = 15 * 60
    MAX_WAIT_SECONDS = 60.0
    WAIT_POLL_INTERVAL_SECONDS = 0.03

    def __init__(
        self,
        manager: "CachedSearchSessionManager",
        session_id: str,
        rel_path: str,
        query: str,
        recursive: bool,
        limit: int,
    ) -> None:
        self.manager = manager
        self.session_id = session_id
        self.rel_path = rel_path
        self.query = query
        self.recursive = recursive
        self.limit = max(1, min(int(limit), 5000))
        self.created_at = time.time()
        self.last_access = self.created_at
        self._condition = threading.Condition()
        self._pending_results: list[dict[str, Any]] = []
        self._total_result_count = 0
        self._first_batch_result_count = 0
        self._snapshot: CachedRecursiveSearchSnapshot | None = None
        self._progress: dict[str, Any] = {
            "scanned_folder_count": 0,
            "scanned_direct_item_count": 0,
            "hydrated_row_count": 0,
            "folder_cache_record_read_count": 0,
            "planning_elapsed_ms": 0.0,
            "candidate_scan_elapsed_ms": 0.0,
            "row_hydration_elapsed_ms": 0.0,
            "pending_folder_count": 0,
            "queued_folder_count": 0,
            "missing_folder_count": 0,
            "missing_listing_count": 0,
        }
        self._started = False
        self._complete = False
        self._cancelled = False
        self._error: str | None = None

    def start(self) -> None:
        with self._condition:
            if self._started:
                return
            self._started = True
        thread = threading.Thread(
            target=self._run,
            name=f"cached-search-{self.session_id[:8]}",
            daemon=True,
        )
        thread.start()

    def _wait_for_progress(self, timeout: float) -> None:
        with self._condition:
            if self._cancelled:
                return
            self._condition.wait(timeout=max(0.005, float(timeout)))

    def _release_search_demand(self) -> None:
        folder_cache = self.manager.app.folder_cache
        release = getattr(folder_cache, "release_consumer", None)
        if release is not None:
            release(f"search:{self.session_id}")

    def _run(self) -> None:
        try:
            snapshot = self.manager.app.build_cached_recursive_search(
                self.rel_path,
                self.query,
                recursive=self.recursive,
                on_result=self._publish_result,
                on_progress=self._publish_progress,
                cancel_check=self.is_cancelled,
                demand_consumer=f"search:{self.session_id}",
                wait_for_progress=self._wait_for_progress,
                max_wait_seconds=self.MAX_WAIT_SECONDS,
                wait_poll_interval=self.WAIT_POLL_INTERVAL_SECONDS,
            )
            with self._condition:
                self._snapshot = snapshot
                self._complete = not self._cancelled
                self._condition.notify_all()
        except Exception as exc:
            with self._condition:
                self._error = str(exc)
                self._complete = True
                self._condition.notify_all()
        finally:
            self._release_search_demand()

    def is_cancelled(self) -> bool:
        with self._condition:
            return self._cancelled

    def cancel(self) -> None:
        with self._condition:
            self._cancelled = True
            self._condition.notify_all()
        self._release_search_demand()

    def _publish_result(self, row: dict[str, Any]) -> None:
        with self._condition:
            if self._cancelled:
                return
            self._pending_results.append(dict(row))
            self._total_result_count += 1
            self._condition.notify_all()

    def _publish_progress(self, progress: dict[str, Any]) -> None:
        with self._condition:
            self._progress.update(progress)
            self._condition.notify_all()

    def payload(self, limit: int | None = None) -> dict[str, Any]:
        batch_limit = self.limit if limit is None else max(1, min(int(limit), 5000))
        with self._condition:
            self.last_access = time.time()
            if self._error is not None:
                raise BrowserError(HTTPStatus.INTERNAL_SERVER_ERROR, self._error)
            rows = self._pending_results[:batch_limit]
            del self._pending_results[:len(rows)]
            if self._first_batch_result_count == 0 and rows:
                self._first_batch_result_count = len(rows)
            snapshot = self._snapshot
            progress = dict(self._progress)
            search_complete = bool(self._complete and snapshot is not None and not self._pending_results)
            cache_status = snapshot.cache_status if snapshot is not None else "partial"
            pending = snapshot.pending if snapshot is not None else True
            complete = bool(search_complete and snapshot is not None and snapshot.complete)
            if self._cancelled:
                search_complete = True
                complete = False
                pending = False
            pending_folder_count = (
                snapshot.pending_folder_count
                if snapshot is not None
                else int(progress.get("pending_folder_count") or 0)
            )
            queued_folder_count = (
                snapshot.queued_folder_count
                if snapshot is not None
                else int(progress.get("queued_folder_count") or 0)
            )
            missing_folder_count = (
                snapshot.missing_folder_count
                if snapshot is not None
                else int(progress.get("missing_folder_count") or 0)
            )
            missing_listing_count = (
                snapshot.missing_listing_count
                if snapshot is not None
                else int(progress.get("missing_listing_count") or 0)
            )
            status = {
                **progress,
                "cache_status": cache_status,
                "complete": complete,
                "pending": pending,
                "search_scan_complete": search_complete,
                "search_pending": not search_complete,
                "has_more_results": bool(self._pending_results) or not search_complete,
                "pending_folder_count": pending_folder_count,
                "queued_folder_count": queued_folder_count,
                "missing_folder_count": missing_folder_count,
                "missing_listing_count": missing_listing_count,
                "message": (
                    "Cached recursive search is complete."
                    if complete
                    else "Recursive search was cancelled."
                    if self._cancelled
                    else "Recursive search finished with some unavailable folder listings."
                    if search_complete and missing_listing_count > 0
                    else "Recursive search is scanning cached metadata."
                ),
                "generated_at": snapshot.generated_at if snapshot is not None else time.time(),
                "first_batch_result_count": self._first_batch_result_count,
            }
            return {
                "session_id": self.session_id,
                "root": {
                    "remote_path": snapshot.remote_path if snapshot is not None else remote_target(self.manager.app.remote, self.rel_path),
                    "path": self.rel_path,
                    "display_name": canonical_basename(self.rel_path) or "Dropbox",
                },
                "search": {
                    "query": self.query,
                    "recursive": self.recursive,
                    "result_count": self._total_result_count,
                    "scanned_folder_count": progress.get("scanned_folder_count", 0),
                    "first_batch_result_count": self._first_batch_result_count,
                },
                "status": status,
                "results": rows,
            }


class CachedSearchSessionManager:
    """Bounded app-local manager for incremental progressive cached search scans."""

    MAX_SESSIONS = 8

    def __init__(self, app: Any) -> None:
        self.app = app
        self._lock = threading.Lock()
        self._sessions: dict[str, CachedSearchSession] = {}

    def _prune_locked(self) -> None:
        now = time.time()
        expired = [
            session_id
            for session_id, session in self._sessions.items()
            if now - session.last_access > CachedSearchSession.IDLE_TTL_SECONDS
        ]
        for session_id in expired:
            session = self._sessions.pop(session_id)
            session.cancel()
        while len(self._sessions) >= self.MAX_SESSIONS:
            session_id, session = min(self._sessions.items(), key=lambda item: item[1].last_access)
            self._sessions.pop(session_id, None)
            session.cancel()

    def start(self, rel_path: str, query: str, *, recursive: bool, limit: int) -> dict[str, Any]:
        with self._lock:
            self._prune_locked()
            session_id = uuid.uuid4().hex
            session = CachedSearchSession(self, session_id, rel_path, query, recursive, limit)
            self._sessions[session_id] = session
        session.start()
        return session.payload(limit)

    def poll(self, session_id: str, *, limit: int) -> dict[str, Any]:
        with self._lock:
            self._prune_locked()
            session = self._sessions.get(session_id)
        if session is None:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Search session was not found or has expired.")
        return session.payload(limit)

    def cancel(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise BrowserError(HTTPStatus.NOT_FOUND, "Search session was not found or has expired.")
        session.cancel()
        return session.payload(limit=session.limit)

    def shutdown(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.cancel()
