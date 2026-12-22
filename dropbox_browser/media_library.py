"""Shared media library listing helpers (recursive folder-cache walk).

Music and video library endpoints both use ``build_recursive_library_payload``.
"""
from __future__ import annotations

import inspect
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import urlencode

from .foldercache_compute import enumerate_local_directory, parse_direct_listing
from .index_sync import adapter_changes_kind
from .paths import (
    CanonicalPathError,
    UnsupportedPathError,
    canonical_basename,
    canonical_from_remote_path,
    child_canonical_path,
    clean_rel_path,
    remote_target,
)
from .windows_names import match_sibling_names

FileEnricher = Callable[[dict[str, Any]], dict[str, Any] | None]


class MediaLibrarySnapshotCache:
    """Small app-local LRU for recursive media-library response snapshots."""

    def __init__(self, max_entries: int = 8) -> None:
        self.max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[tuple[Any, ...], tuple[int, dict[str, Any]]] = OrderedDict()

    def get(self, key: tuple[Any, ...], revision: int) -> dict[str, Any] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        cached_revision, payload = entry
        if cached_revision != revision:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return payload

    def put(self, key: tuple[Any, ...], revision: int, payload: dict[str, Any]) -> None:
        self._entries[key] = (revision, payload)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)


def display_name_for_root(rel_path: str, *, default_label: str = "Dropbox") -> str:
    if not rel_path:
        return default_label or "Dropbox"
    try:
        return canonical_basename(rel_path) or default_label or "Dropbox"
    except CanonicalPathError:
        return default_label or "Dropbox"


def is_supported_media(name: str, supported_extensions: Sequence[str]) -> bool:
    extensions = {ext.casefold() for ext in supported_extensions}
    return Path(name).suffix.casefold() in extensions


def folder_id(remote_path: str) -> str:
    return "folder:" + remote_path


def media_file_id(remote_path: str, *, id_prefix: str = "item") -> str:
    prefix = (id_prefix or "item").rstrip(":")
    return prefix + ":" + remote_path


def parse_library_query(app: Any, params: dict[str, list[str]]) -> tuple[str, str | None, bool]:
    """Parse shared ``(rel_path, backend_id, active_only)`` query params for music/video libraries."""
    from .paths import http_path_param

    raw_backend = params.get("backend", [""])[0].strip() if "backend" in params else ""
    backend_id = raw_backend or None
    active_only = params.get("active_only", [""])[0].strip().lower() in {"1", "true", "yes"}
    path_remote = app.remote
    registry = getattr(app, "backend_registry", None)
    if registry is not None:
        adapter = registry.get(backend_id) if backend_id is not None else registry.default_backend
        path_remote = None if adapter.is_local else adapter.root
    rel_path = http_path_param(params, remote=path_remote)
    return rel_path, backend_id, active_only


def _folder_cache_revision(cache: Any) -> int:
    value = getattr(cache, "revision", 0)
    if callable(value):
        value = value()
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _snapshot_cache_for_app(app: Any) -> MediaLibrarySnapshotCache:
    cache = getattr(app, "_media_library_snapshot_cache", None)
    if not isinstance(cache, MediaLibrarySnapshotCache):
        cache = MediaLibrarySnapshotCache()
        setattr(app, "_media_library_snapshot_cache", cache)
    return cache


def _accepts_keyword(function: Callable[..., Any], name: str) -> bool:
    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == name or parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


def _canonical_stream_path(remote_root: str, remote_path: str) -> str | None:
    """Return the canonical path for an rclone target, or None when it cannot be addressed."""
    if not isinstance(remote_path, str) or not remote_path:
        return None
    canonical = canonical_from_remote_path(remote_root, remote_path)
    if not canonical:
        return None
    try:
        remote_target(remote_root, canonical)
    except (CanonicalPathError, UnsupportedPathError):
        return None
    return canonical


def _library_relative_path(stream_path: str, root_rel_path: str, name: str) -> str:
    if not root_rel_path:
        return stream_path
    if stream_path == root_rel_path:
        return child_canonical_path("", name)
    prefix = root_rel_path + "/"
    if stream_path.startswith(prefix):
        return stream_path[len(prefix):]
    return stream_path


def _direct_files(
    folder_data: dict[str, Any],
    *,
    app: Any = None,
    adapter: Any = None,
    folder_stream_path: str = "",
) -> list[dict[str, Any]]:
    files = folder_data.get("direct_files")
    if isinstance(files, list) and (files or not folder_data.get("lightweight")):
        return files
    if folder_data.get("lightweight") and app is not None:
        if adapter is not None and getattr(adapter, "is_local", False):
            root_path = getattr(adapter, "root_path", None)
            if root_path is not None:
                enum = enumerate_local_directory(root_path, folder_stream_path, backend_id=adapter.backend_id)
                if enum.listing is not None:
                    return list(enum.listing.direct_files)
        index_db = getattr(app, "index_db", None)
        if index_db is not None and adapter is not None and not getattr(adapter, "is_local", True):
            case_sensitive = bool(adapter.capabilities.case_sensitive)
            _, backend_kind = adapter_changes_kind(adapter)
            indexed, scope_kind, _synced_at = index_db.has_indexed_scope(
                adapter.backend_id,
                adapter.fingerprint,
                folder_stream_path,
                case_sensitive=case_sensitive,
                max_lsjson_age_seconds=-1.0,
            )
            dir_ok = indexed and (
                not folder_stream_path
                or scope_kind != "root"
                or index_db.verify_directory_exists(
                    adapter.backend_id,
                    adapter.fingerprint,
                    folder_stream_path,
                    case_sensitive=case_sensitive,
                ) == "present"
            )
            items = (
                index_db.list_children(
                    adapter.backend_id,
                    adapter.fingerprint,
                    folder_stream_path,
                    case_sensitive=case_sensitive,
                    backend_kind=backend_kind,
                )
                if dir_ok
                else []
            )
            if items:
                remote_target_path = _target_for_backend(app, adapter, folder_stream_path)
                return parse_direct_listing(items, remote_target_path, rel_path=folder_stream_path).direct_files
        fc = getattr(app, "folder_cache", None)
        if fc is not None and adapter is not None:
            get_direct = getattr(fc, "get_direct_listing_for_backend", None)
            items = get_direct(adapter.backend_id, folder_stream_path) if callable(get_direct) else None
            if items:
                remote_target_path = _target_for_backend(app, adapter, folder_stream_path)
                return parse_direct_listing(items, remote_target_path, rel_path=folder_stream_path).direct_files
    return []


def _direct_folders(folder_data: dict[str, Any]) -> list[dict[str, Any]]:
    folders = folder_data.get("direct_folders", [])
    return folders if isinstance(folders, list) else []


def _resolve_library_backend(app: Any, backend_id: str | None) -> tuple[Any | None, Any | None]:
    registry = getattr(app, "backend_registry", None)
    if registry is None:
        return None, None
    active = registry.get(backend_id) if backend_id is not None else registry.default_backend
    local_adapter = getattr(registry, "local_backend", None)
    return active, local_adapter


def _target_for_backend(app: Any, adapter: Any | None, rel_path: str) -> str:
    if adapter is not None:
        if adapter.is_local:
            return f"{adapter.backend_id}:{rel_path}" if rel_path else f"{adapter.backend_id}:"
        return adapter.target(rel_path)
    return remote_target(app.remote, rel_path)


def _media_from_direct_file(
    app: Any,
    root_rel_path: str,
    parent_id: str,
    file_data: dict[str, Any],
    *,
    parent_stream_path: str = "",
    active_adapter: Any | None = None,
    resolved_backend_id: str | None = None,
    source_kind: str = "remote",
    fallback: bool = False,
    ambiguous: bool = False,
    explicit_backend: bool = False,
    supported_extensions: Sequence[str],
    id_prefix: str,
    enrich_file: FileEnricher | None,
) -> dict[str, Any] | None:
    name = file_data.get("name") or file_data.get("path") or ""
    raw_remote_path = file_data.get("remote_path") or ""
    if not isinstance(name, str) or not name:
        return None
    if not is_supported_media(name, supported_extensions):
        return None
    stream_path: str | None = None
    if active_adapter is not None:
        try:
            stream_path = child_canonical_path(parent_stream_path, name)
        except (CanonicalPathError, UnsupportedPathError):
            stream_path = None
    elif isinstance(raw_remote_path, str) and raw_remote_path:
        stream_path = _canonical_stream_path(app.remote, raw_remote_path)
    if not stream_path:
        return None
    rel_path = _library_relative_path(stream_path, root_rel_path, name)
    try:
        exact_remote = _target_for_backend(app, active_adapter, stream_path)
    except (CanonicalPathError, UnsupportedPathError):
        return None
    backend_id_value = active_adapter.backend_id if active_adapter is not None else None
    row: dict[str, Any] = {
        "id": media_file_id(exact_remote, id_prefix=id_prefix),
        "parent_id": parent_id,
        "remote_path": exact_remote,
        "stream_path": stream_path,
        "rel_path": rel_path,
        "display_name": name,
        "filename": name,
        "type": "file",
        "extension": Path(name).suffix.casefold(),
        "size": file_data.get("size"),
        "mtime": file_data.get("mtime"),
    }
    if explicit_backend:
        row["source"] = source_kind
        if backend_id_value is not None:
            row["backend_id"] = backend_id_value
        if resolved_backend_id is not None:
            row["resolved_backend_id"] = resolved_backend_id
        if fallback:
            row["fallback"] = True
        if ambiguous:
            row["ambiguous"] = True
    if enrich_file is not None:
        enriched = enrich_file(row)
        if enriched is None:
            return None
        row = enriched
    return row


def build_recursive_library_payload(
    app: Any,
    *,
    rel_path: str,
    backend_id: str | None = None,
    active_only: bool = False,
    supported_extensions: Sequence[str],
    id_prefix: str = "item",
    include_songs_key: bool = True,
    include_items_key: bool = True,
    enrich_file: FileEnricher | None = None,
    enrichment_mode: str | None = None,
) -> dict[str, Any]:
    """Recursive folder-cache library used by the shared media-library client.

    Emits ``folders`` plus media rows under ``songs`` and/or ``items`` (same list
    when both flags are true) so music keeps ``songs`` while shared code can read
    ``items``.
    """
    root_rel_path = clean_rel_path(rel_path)
    active_adapter, local_adapter = _resolve_library_backend(app, backend_id)
    active_backend_id = active_adapter.backend_id if active_adapter is not None else None
    active_is_local = bool(active_adapter is not None and active_adapter.is_local)
    active_label = (
        str(getattr(active_adapter.config, "label", "") or active_adapter.backend_id)
        if active_adapter is not None and getattr(active_adapter, "config", None) is not None
        else "Dropbox"
    )
    root_remote_path = _target_for_backend(app, active_adapter, root_rel_path)
    root_id = folder_id(root_remote_path)
    folder_cache = getattr(app, "folder_cache", None)
    use_backend_cache = bool(
        active_adapter is not None
        and folder_cache is not None
        and hasattr(folder_cache, "get_for_backend")
    )
    explicit_backend = bool(backend_id is not None or active_is_local)
    use_local_fallback = bool(
        explicit_backend
        and use_backend_cache
        and not active_is_local
        and not active_only
        and local_adapter is not None
        and local_adapter.capabilities.readable
    )
    revision = _folder_cache_revision(folder_cache)
    enrichment_key = enrichment_mode or ("plain" if enrich_file is None else f"custom:{id(enrich_file)}")
    backend_ns = active_adapter.cache_namespace if active_adapter is not None else ""
    snapshot_key = (
        active_backend_id or "",
        backend_ns,
        explicit_backend,
        root_remote_path,
        bool(active_only),
        tuple(ext.casefold() for ext in supported_extensions),
        id_prefix,
        include_songs_key,
        include_items_key,
        enrichment_key,
    )
    snapshot_cache = _snapshot_cache_for_app(app)
    cached_payload = snapshot_cache.get(snapshot_key, revision)
    if cached_payload is not None:
        status = cached_payload.get("status")
        response = dict(cached_payload)
        if isinstance(status, dict):
            response_status = dict(status)
            response_status.update({
                "snapshot_cache_hit": True,
                "snapshot_build_count": 0,
                "recursive_record_read_count": 0,
                "recursive_traversal_folder_count": 0,
                "payload_build_elapsed_ms": 0.0,
                "snapshot_cache_revision": revision,
                "snapshot_cache_entry_count": len(snapshot_cache),
            })
            response["status"] = response_status
        return response

    build_started = time.perf_counter()
    record_cache: dict[str, dict[str, Any] | None] = {}
    local_record_cache: dict[str, dict[str, Any] | None] = {}

    def record_lookup(path_key: str) -> dict[str, Any] | None:
        if path_key not in record_cache:
            if folder_cache is None:
                data = None
            elif use_backend_cache and active_backend_id is not None:
                data = folder_cache.get_for_backend(active_backend_id, path_key)
            else:
                data = folder_cache.get(path_key)
            record_cache[path_key] = data if isinstance(data, dict) else None
        return record_cache[path_key]

    def local_record_lookup(rel_key: str) -> dict[str, Any] | None:
        if not use_local_fallback or folder_cache is None or local_adapter is None:
            return None
        if rel_key not in local_record_cache:
            data = folder_cache.get_for_backend(local_adapter.backend_id, rel_key)
            local_record_cache[rel_key] = data if isinstance(data, dict) else None
        return local_record_cache[rel_key]

    def status_lookup(path_key: str) -> str:
        data = record_lookup(path_key)
        if isinstance(data, dict):
            return "complete" if data.get("complete") else "partial"
        if folder_cache is None:
            return "unavailable"
        if use_backend_cache and active_backend_id is not None and hasattr(folder_cache, "status_for_backend"):
            st = folder_cache.status_for_backend(active_backend_id, path_key)
            return st if isinstance(st, str) else "unavailable"
        if hasattr(folder_cache, "status"):
            st = folder_cache.status(path_key)
            return st if isinstance(st, str) else "unavailable"
        return "unavailable"

    ensure_result: dict[str, int | float] = {
        "queued_folder_count": 0,
        "pending_folder_count": 0,
        "missing_folder_count": 0,
    }
    if folder_cache is not None and hasattr(folder_cache, "page_epoch_for"):
        if use_backend_cache and active_backend_id is not None and hasattr(folder_cache, "ensure_known_subtree_for_backend"):
            try:
                page_epoch = folder_cache.page_epoch_for(root_rel_path, backend_id=active_backend_id)
            except TypeError:
                page_epoch = folder_cache.page_epoch_for(root_rel_path)
            ensure_result = folder_cache.ensure_known_subtree_for_backend(
                active_backend_id,
                root_rel_path,
                page_epoch,
                record_lookup=record_lookup,
                trace_dedup=False,
            )
            if use_local_fallback and local_adapter is not None:
                local_ensure_result = folder_cache.ensure_known_subtree_for_backend(
                    local_adapter.backend_id,
                    root_rel_path,
                    page_epoch,
                    record_lookup=local_record_lookup,
                    trace_dedup=False,
                )
                if isinstance(local_ensure_result, dict):
                    ensure_result = dict(ensure_result)
                    for count_key in ("queued_folder_count", "pending_folder_count", "missing_folder_count"):
                        ensure_result[count_key] = (
                            int(ensure_result.get(count_key, 0) or 0)
                            + int(local_ensure_result.get(count_key, 0) or 0)
                        )
        elif hasattr(folder_cache, "ensure_known_subtree"):
            page_epoch = folder_cache.page_epoch_for(root_rel_path)
            ensure_method = folder_cache.ensure_known_subtree
            if (
                getattr(folder_cache, "supports_record_lookup", False)
                and _accepts_keyword(ensure_method, "record_lookup")
            ):
                ensure_kwargs = {"record_lookup": record_lookup}
                if _accepts_keyword(ensure_method, "trace_dedup"):
                    ensure_kwargs["trace_dedup"] = False
                ensure_result = ensure_method(root_remote_path, page_epoch, **ensure_kwargs)
            else:
                ensure_result = ensure_method(root_remote_path, page_epoch)

    root_lookup_key = root_rel_path if use_backend_cache else root_remote_path
    root_data = record_lookup(root_lookup_key) or {}
    root_local_data = local_record_lookup(root_rel_path) or {} if use_local_fallback else {}
    root_status = status_lookup(root_lookup_key)
    pending_folder_count = int(ensure_result.get("pending_folder_count", 0) or 0)
    queued_folder_count = int(ensure_result.get("queued_folder_count", 0) or 0)
    missing_folder_count = int(ensure_result.get("missing_folder_count", 0) or 0)

    root: dict[str, Any] = {
        "id": root_id,
        "remote_path": root_remote_path,
        "rel_path": "",
        "stream_path": root_rel_path,
        "display_name": display_name_for_root(root_rel_path, default_label=active_label if explicit_backend else "Dropbox"),
    }
    if explicit_backend and active_backend_id is not None:
        root["backend_id"] = active_backend_id

    empty_media: list[dict[str, Any]] = []
    if not root_data and not root_local_data:
        pending = pending_folder_count > 0
        payload: dict[str, Any] = {
            "root": root,
            "status": {
                "cache_status": "unavailable",
                "complete": False,
                "pending": pending,
                "pending_folder_count": pending_folder_count,
                "queued_folder_count": queued_folder_count,
                "missing_folder_count": missing_folder_count,
                "message": (
                    "Library metadata is loading."
                    if pending or root_status in {"pending", "calculating"}
                    else "No cached folder metadata is available for this folder yet."
                ),
                "generated_at": time.time(),
                "missing_listing_count": missing_folder_count or 1,
            },
            "folders": [],
            "supported_extensions": list(supported_extensions),
        }
        if include_songs_key:
            payload["songs"] = empty_media
        if include_items_key:
            payload["items"] = empty_media
        _complete_media_snapshot(
            app,
            snapshot_cache,
            snapshot_key,
            revision,
            payload,
            record_cache,
            0,
            build_started,
        )
        return payload

    folders: list[dict[str, Any]] = []
    media_items: list[dict[str, Any]] = []
    seen_media_keys: set[tuple[str, int]] = set()
    seen_folder_keys: set[str] = set()
    incomplete_folder_count = 0
    traversal_folder_count = 0

    def append_direct_media(
        parent_id: str,
        folder_stream_path: str,
        folder_data: dict[str, Any],
        local_folder_data: dict[str, Any] | None = None,
    ) -> None:
        primary_files = (
            _direct_files(folder_data, app=app, adapter=active_adapter, folder_stream_path=folder_stream_path)
            if folder_data
            else []
        )
        primary_name_counts: dict[str, int] = {}
        for file_data in primary_files:
            fname = file_data.get("name") or file_data.get("path") or ""
            if isinstance(fname, str) and fname:
                primary_name_counts[fname] = primary_name_counts.get(fname, 0) + 1

        primary_all_names: list[str] = []
        for file_data in primary_files:
            fname = file_data.get("name") or file_data.get("path") or ""
            if isinstance(fname, str) and fname:
                primary_all_names.append(fname)
        for child_folder in _direct_folders(folder_data) if folder_data else []:
            dname = child_folder.get("name") or child_folder.get("path") or ""
            if isinstance(dname, str) and dname:
                primary_all_names.append(dname)

        occurrence_counter: dict[str, int] = {}
        for file_data in primary_files:
            fname = file_data.get("name") or file_data.get("path") or ""
            is_ambiguous = bool(isinstance(fname, str) and primary_name_counts.get(fname, 0) > 1)
            item = _media_from_direct_file(
                app,
                root_rel_path,
                parent_id,
                file_data,
                parent_stream_path=folder_stream_path,
                active_adapter=active_adapter,
                resolved_backend_id=active_backend_id,
                source_kind="local" if active_is_local else "remote",
                fallback=False,
                ambiguous=is_ambiguous,
                explicit_backend=explicit_backend,
                supported_extensions=supported_extensions,
                id_prefix=id_prefix,
                enrich_file=enrich_file,
            )
            if item is None:
                continue
            sp = str(item["stream_path"])
            occ = occurrence_counter.get(sp, 0)
            occurrence_counter[sp] = occ + 1
            if occ > 0:
                item["id"] = f"{item['id']}#{occ}"
            key = (sp, occ)
            if key in seen_media_keys:
                continue
            seen_media_keys.add(key)
            media_items.append(item)

        if local_folder_data and local_adapter is not None:
            local_files = _direct_files(
                local_folder_data,
                app=app,
                adapter=local_adapter,
                folder_stream_path=folder_stream_path,
            )
            local_name_map = {
                str(f.get("name") or f.get("path") or ""): f
                for f in local_files
                if isinstance(f.get("name") or f.get("path"), str) and (f.get("name") or f.get("path"))
            }
            if local_name_map:
                matched = match_sibling_names(primary_all_names, local_name_map)
                matched_local = set(matched.matched_names().values())
                for lname, file_data in local_name_map.items():
                    if lname in matched_local:
                        continue
                    item = _media_from_direct_file(
                        app,
                        root_rel_path,
                        parent_id,
                        file_data,
                        parent_stream_path=folder_stream_path,
                        active_adapter=active_adapter,
                        resolved_backend_id=local_adapter.backend_id,
                        source_kind="local",
                        fallback=True,
                        ambiguous=False,
                        explicit_backend=explicit_backend,
                        supported_extensions=supported_extensions,
                        id_prefix=id_prefix,
                        enrich_file=enrich_file,
                    )
                    if item is None:
                        continue
                    sp = str(item["stream_path"])
                    key = (sp, 0)
                    if key in seen_media_keys:
                        continue
                    seen_media_keys.add(key)
                    media_items.append(item)

    def folder_node(
        parent_id: str,
        folder_rel_path: str,
        folder_stream_path: str,
        folder_remote_path: str,
        name: str,
        folder_mtime: float | None,
        folder_data: dict[str, Any] | None,
        folder_status: str,
    ) -> dict[str, Any]:
        metadata_cached = folder_data is not None
        node: dict[str, Any] = {
            "id": folder_id(folder_remote_path),
            "parent_id": parent_id,
            "remote_path": folder_remote_path,
            "rel_path": folder_rel_path,
            "stream_path": folder_stream_path,
            "display_name": name,
            "filename": name,
            "type": "folder",
            "listing_cached": metadata_cached,
            "metadata_cached": metadata_cached,
            "complete": bool(folder_data and folder_data.get("complete")),
            "pending": folder_status in {"pending", "calculating", "partial"},
            "mtime": folder_data.get("mtime") if folder_data and folder_data.get("mtime") is not None else folder_mtime,
            "recursive_mtime": folder_data.get("newest_mtime") if folder_data else None,
        }
        if explicit_backend and active_backend_id is not None:
            node["backend_id"] = active_backend_id
        return node

    def visit_folder(
        parent_id: str,
        folder_stream_path: str,
        folder_data: dict[str, Any],
        local_folder_data: dict[str, Any] | None = None,
    ) -> None:
        nonlocal incomplete_folder_count, traversal_folder_count
        traversal_folder_count += 1
        append_direct_media(parent_id, folder_stream_path, folder_data, local_folder_data)

        primary_folders = _direct_folders(folder_data) if folder_data else []
        primary_folder_names: list[str] = []
        for child_folder in primary_folders:
            name = child_folder.get("name") or child_folder.get("path") or ""
            child_remote = child_folder.get("remote_path") or ""
            child_folder_mtime = child_folder.get("mtime")
            if not isinstance(name, str) or not name:
                continue
            primary_folder_names.append(name)
            if active_adapter is not None:
                try:
                    item_stream_path = child_canonical_path(folder_stream_path, name)
                except (CanonicalPathError, UnsupportedPathError):
                    continue
            else:
                if not isinstance(child_remote, str) or not child_remote:
                    continue
                item_stream_path = _canonical_stream_path(app.remote, child_remote)
                if not item_stream_path:
                    continue
            try:
                exact_remote = _target_for_backend(app, active_adapter, item_stream_path)
            except (CanonicalPathError, UnsupportedPathError):
                continue
            if item_stream_path in seen_folder_keys:
                continue
            item_rel_path = _library_relative_path(item_stream_path, root_rel_path, name)
            child_lookup_key = item_stream_path if use_backend_cache else exact_remote
            child_data = record_lookup(child_lookup_key)
            if child_data is None and not use_backend_cache and isinstance(child_remote, str) and exact_remote != child_remote:
                child_data = record_lookup(child_remote)
            child_local_data = local_record_lookup(item_stream_path) if use_local_fallback else None
            child_status = status_lookup(child_lookup_key)
            seen_folder_keys.add(item_stream_path)
            if child_data and not child_data.get("complete"):
                incomplete_folder_count += 1
            elif use_local_fallback and child_local_data and not child_local_data.get("complete"):
                incomplete_folder_count += 1
            folders.append(
                folder_node(
                    parent_id,
                    item_rel_path,
                    item_stream_path,
                    exact_remote,
                    name,
                    child_folder_mtime if isinstance(child_folder_mtime, (int, float)) else None,
                    child_data or child_local_data or None,
                    child_status,
                )
            )
            if child_data or child_local_data:
                visit_folder(
                    folder_id(exact_remote),
                    item_stream_path,
                    child_data or {},
                    child_local_data,
                )

        if local_folder_data and local_adapter is not None:
            local_folders = _direct_folders(local_folder_data)
            local_dir_map = {
                str(d.get("name") or d.get("path") or ""): d
                for d in local_folders
                if isinstance(d.get("name") or d.get("path"), str) and (d.get("name") or d.get("path"))
            }
            if local_dir_map:
                matched = match_sibling_names(primary_folder_names, local_dir_map)
                matched_local = set(matched.matched_names().values())
                for lname, child_folder in local_dir_map.items():
                    if lname in matched_local:
                        continue
                    try:
                        item_stream_path = child_canonical_path(folder_stream_path, lname)
                        exact_remote = _target_for_backend(app, active_adapter, item_stream_path)
                    except (CanonicalPathError, UnsupportedPathError):
                        continue
                    if item_stream_path in seen_folder_keys:
                        continue
                    seen_folder_keys.add(item_stream_path)
                    item_rel_path = _library_relative_path(item_stream_path, root_rel_path, lname)
                    child_local_data = local_record_lookup(item_stream_path)
                    if not (child_local_data and child_local_data.get("complete")):
                        incomplete_folder_count += 1
                    child_folder_mtime = child_folder.get("mtime")
                    folders.append(
                        folder_node(
                            parent_id,
                            item_rel_path,
                            item_stream_path,
                            exact_remote,
                            lname,
                            child_folder_mtime if isinstance(child_folder_mtime, (int, float)) else None,
                            child_local_data or None,
                            "complete" if (child_local_data and child_local_data.get("complete")) else "partial",
                        )
                    )
                    if child_local_data:
                        visit_folder(folder_id(exact_remote), item_stream_path, {}, child_local_data)

    if root_data and not root_data.get("complete"):
        incomplete_folder_count += 1
    if use_local_fallback and root_local_data and not root_local_data.get("complete"):
        incomplete_folder_count += 1
    visit_folder(root_id, root_rel_path, root_data, root_local_data or None)
    pending = pending_folder_count > 0
    complete = not pending and incomplete_folder_count == 0
    payload = {
        "root": root,
        "status": {
            "cache_status": "complete" if complete else "partial",
            "complete": complete,
            "pending": pending,
            "pending_folder_count": pending_folder_count,
            "queued_folder_count": queued_folder_count,
            "missing_folder_count": missing_folder_count,
            "message": (
                "Cached library is complete."
                if complete
                else "Library is loading cached metadata."
                if pending
                else "Library may update as cached metadata arrives."
            ),
            "generated_at": time.time(),
            "missing_listing_count": missing_folder_count,
        },
        "folders": folders,
        "supported_extensions": list(supported_extensions),
    }
    if include_songs_key:
        payload["songs"] = media_items
    if include_items_key:
        payload["items"] = media_items
    _complete_media_snapshot(
        app,
        snapshot_cache,
        snapshot_key,
        revision,
        payload,
        record_cache,
        traversal_folder_count,
        build_started,
    )
    return payload


def _complete_media_snapshot(
    app: Any,
    snapshot_cache: MediaLibrarySnapshotCache,
    snapshot_key: tuple[Any, ...],
    revision: int,
    payload: dict[str, Any],
    record_cache: dict[str, dict[str, Any] | None],
    traversal_folder_count: int,
    build_started: float,
) -> None:
    status = payload.get("status")
    if not isinstance(status, dict):
        return
    current_revision = _folder_cache_revision(getattr(app, "folder_cache", None))
    status.update({
        "snapshot_cache_hit": False,
        "snapshot_build_count": 1,
        "recursive_record_read_count": len(record_cache),
        "recursive_traversal_folder_count": traversal_folder_count,
        "payload_build_elapsed_ms": round((time.perf_counter() - build_started) * 1000, 3),
        "snapshot_cache_revision": revision,
    })
    if current_revision == revision:
        snapshot_cache.put(snapshot_key, revision, payload)
    status["snapshot_cache_entry_count"] = len(snapshot_cache)


def video_file_enricher(
    *,
    compatibility_expected_extensions: Iterable[str] | None = None,
) -> FileEnricher:
    """Add video-specific preview_url / compatibility flags to media rows."""
    expected = {
        ext.casefold()
        for ext in (compatibility_expected_extensions or ())
    }

    def enrich(row: dict[str, Any]) -> dict[str, Any]:
        stream_path = str(row.get("stream_path") or row.get("path") or "")
        extension = str(row.get("extension") or Path(str(row.get("filename") or "")).suffix).casefold()
        next_row = dict(row)
        if stream_path:
            next_row.setdefault("path", stream_path)
            row_backend_id = next_row.get("backend_id")
            if row_backend_id:
                url_params: dict[str, object] = {
                    "backend": str(row_backend_id),
                    "path": stream_path,
                    "path_schema": 2,
                }
                if next_row.get("fallback") and next_row.get("resolved_backend_id"):
                    url_params["pinned_backend"] = str(next_row["resolved_backend_id"])
                next_row["preview_url"] = "/file?" + urlencode(url_params)
            else:
                next_row["preview_url"] = "/file?" + urlencode({"path": stream_path, "source": "remote", "path_schema": 2})
        next_row["compatibility_expected"] = extension in expected if expected else bool(row.get("compatibility_expected"))
        return next_row

    return enrich
