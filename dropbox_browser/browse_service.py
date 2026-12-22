"""Browse snapshot construction, pure row comparison/sorting, and common listing/identity helpers."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from http import HTTPStatus
import inspect
from pathlib import Path
import threading
import time
from typing import Any

from . import workertrace
from .backends import (
    BaseBackendAdapter,
    LocalBackendAdapter,
    RcloneBackendAdapter,
    rclone_lsjson_flags_for_adapter,
)
from .comparison import (
    BackendDirectorySnapshot,
    COMPARISON_POLICY,
    assign_recursive_equality_groups,
    compare_folder_replicas,
)
from .errors import BrowserError
from .foldercache_compute import (
    PRESENCE_AMBIGUOUS,
    PRESENCE_ERROR,
    PRESENCE_MISSING,
    PRESENCE_PRESENT,
    PRESENCE_STALE,
    PRESENCE_UNKNOWN,
    PRESENCE_UNSUPPORTED,
    enumerate_local_directory,
    parse_direct_listing,
    parse_direct_listing_entries,
)
from .formatting import display_date, file_type, human_size, parse_rclone_time, status_class
from .ignored import is_ignored_name
from .index_sync import adapter_changes_kind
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
)
from .rclone import is_directory_not_found_message
from .windows_names import (
    decode_rclone_literal_escapes,
    dropbox_local_name_equal,
    match_sibling_names,
    resolve_local_source,
)

# Listing sources for which the Dropbox side is unknown (live listing failed and
# no previous listing was available). Rows are local-only and every status is
# reported as UNKNOWN_STATUS_LABEL rather than "Local Only".
REMOTE_UNKNOWN_LISTING_SOURCES = frozenset({"local_only_after_remote_error"})
UNKNOWN_STATUS_LABEL = "Unknown"
# Folders with at least this many cached entries serve an uninvalidated TTL-expired
# snapshot immediately while refreshing via rclone lsjson in the background.
STALE_WHILE_REVALIDATE_MIN_ITEMS = 500


def diff_label(status: str | None) -> str:
    return {
        "synced": "Synced",
        "has_diffs": "Has Diffs",
        "dropbox_only": "Dropbox Only",
        "local_only": "Local Only",
        "loading": "Loading",
    }.get(status or "", "Loading")


def remote_siblings(items: list[dict[str, Any]], *, include_ignored: bool = False) -> dict[str, list[dict[str, Any]]]:
    siblings: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        name = item.get("Name") or item.get("Path") or ""
        if name and "/" not in name and "\\" not in name and (include_ignored or not is_ignored_name(name)):
            siblings.setdefault(name, []).append(item)
    return siblings


def local_directory(app: Any, rel_path: str) -> Path | None:
    if app.local_root is None:
        return None
    try:
        source = app.resolve_local_for_read(rel_path)
    except AmbiguousPathError:
        return None
    if source.status == ResolutionStatus.UNSUPPORTED or not isinstance(source.physical_path, Path):
        return None
    return source.physical_path


@dataclass
class BrowseSnapshot:
    rel_path: str
    sort_key: str
    direction: str
    force_refresh: bool
    page_time: float
    remote_path: str
    entries: list[dict[str, Any]]
    folder_cache_map: dict[str, Any]
    current_folder_cache: dict[str, Any] | None
    listing_source: str
    remote_folder_count: int
    folder_cache_hits: int
    folder_cache_missing: int
    folder_cache_requests: int
    timings_ms: dict[str, float]
    remote_error: str | None = None
    listing_stale: bool = False
    stale_cached_at: float | None = None
    active_backend_id: str | None = None
    active_only: bool = False
    backend_states: dict[str, dict[str, Any]] | None = None
    pending_comparison_backends: tuple[str, ...] = ()
    multi_backend: bool = False


@dataclass
class DirectListingResult:
    entries: list[dict[str, Any]]
    source: str
    remote_error: str | None = None
    stale: bool = False
    stale_cached_at: float | None = None

    @property
    def remote_unknown(self) -> bool:
        return self.source in REMOTE_UNKNOWN_LISTING_SOURCES


def entries_from_remote_items(
    remote_items: list[dict[str, Any]],
    local_folder: Path | None,
    *,
    candidate_remote_names: set[str] | None = None,
    candidate_local_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Pure merge of direct remote listing items with an optional local directory."""
    remote_entries = remote_siblings(remote_items)

    local_entries: dict[str, Path] = {}
    if local_folder and local_folder.exists() and local_folder.is_dir():
        for child in local_folder.iterdir():
            if not is_ignored_name(child.name):
                local_entries[child.name] = child

    sibling_match = match_sibling_names(
        (name for name, items in remote_entries.items() for _ in items),
        local_entries,
    )
    matches = sibling_match.matched_names()
    matched_local_names = set(matches.values())
    ambiguous_remote = {name for item in sibling_match.ambiguous for name in item.remote_names}
    ambiguous_local = {name for item in sibling_match.ambiguous for name in item.local_names}
    rows: list[dict[str, Any]] = []

    for remote_name, items in remote_entries.items():
        if candidate_remote_names is not None and remote_name not in candidate_remote_names:
            continue
        if remote_name in ambiguous_remote:
            unique_item = items[0] if len(items) == 1 else None
            is_dir = any(item.get("IsDir") for item in items)
            exact_local = local_entries.get(remote_name) if unique_item is None else None
            if exact_local is not None:
                matched_local_names.add(remote_name)
            rows.append({
                "name": remote_name,
                "remote_name": remote_name,
                "local_name": exact_local.name if exact_local is not None else None,
                "local_path": str(exact_local) if exact_local is not None else None,
                "is_dir": is_dir,
                "remote": True,
                "local": exact_local is not None,
                "ambiguous": True,
                "remote_size": unique_item.get("Size") if unique_item is not None and not is_dir else None,
                "local_size": None,
                "remote_mtime": parse_rclone_time(unique_item.get("ModTime")) if unique_item is not None else None,
                "local_mtime": None,
            })
            continue
        item = items[0]
        local_name = matches.get(remote_name)
        child = local_entries.get(local_name) if local_name is not None else None
        stat = child.stat() if child is not None else None
        is_dir = bool(item.get("IsDir"))
        rows.append({
            "name": remote_name,
            "remote_name": remote_name,
            "local_name": child.name if child is not None else None,
            "local_path": str(child) if child is not None else None,
            "is_dir": bool(is_dir or (child.is_dir() if child is not None else False)),
            "remote": True,
            "local": child is not None,
            "remote_size": None if is_dir else item.get("Size"),
            "local_size": None if child is None or child.is_dir() else stat.st_size,
            "remote_mtime": parse_rclone_time(item.get("ModTime")),
            "local_mtime": None if child is None else stat.st_mtime,
        })

    for local_name, child in local_entries.items():
        if candidate_local_names is not None and local_name not in candidate_local_names:
            continue
        if local_name in matched_local_names:
            continue
        display_name = decode_rclone_literal_escapes(local_name)
        stat = child.stat()
        rows.append({
            "name": display_name,
            "remote_name": None,
            "local_name": local_name,
            "local_path": str(child),
            "is_dir": child.is_dir(),
            "remote": False,
            "local": True,
            "ambiguous": local_name in ambiguous_local,
            "remote_size": None,
            "local_size": None if child.is_dir() else stat.st_size,
            "remote_mtime": None,
            "local_mtime": stat.st_mtime,
        })

    return rows


def sort_entries(entries: list[dict[str, Any]], sort_key: str, direction: str) -> list[dict[str, Any]]:
    reverse = direction == "desc"

    def key(row: dict[str, Any]) -> tuple[Any, str]:
        name = row["name"].lower()
        is_multi = "replicas" in row
        if sort_key == "type":
            primary = file_type(row["name"], row["is_dir"])
        elif sort_key == "date":
            if is_multi:
                val = row.get("display_mtime")
                if val is None and row["is_dir"]:
                    val = row.get("cached_mtime")
                primary = val or 0
            elif row["is_dir"] and row.get("cached_mtime") is not None:
                primary = row.get("cached_mtime") or 0
            else:
                primary = max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0)
        elif sort_key == "size":
            if is_multi:
                val = row.get("display_size")
                if val is None and row["is_dir"]:
                    val = row.get("cached_size")
                primary = val or 0
            elif row["is_dir"]:
                primary = row.get("cached_size") or 0
            else:
                primary = row.get("remote_size") or row.get("local_size") or 0
        elif sort_key == "status":
            primary = row.get("status_label") or ""
        else:
            primary = name
        return (primary, name)

    folders = sorted((row for row in entries if row["is_dir"]), key=key, reverse=reverse)
    files = sorted((row for row in entries if not row["is_dir"]), key=key, reverse=reverse)
    return folders + files


def status_label_for_entry(
    row: dict[str, Any],
    *,
    has_local_root: bool,
    folder_cache_map: dict | None = None,
    current_folder_cache: dict | None = None,
    remote_label: str = "Dropbox",
) -> str:
    if row.get("ambiguous"):
        return "Ambiguous"
    remote_only_label = f"{remote_label} Only"
    status = "Both" if row["remote"] and row["local"] else remote_only_label if row["remote"] else "Local Only"
    if not has_local_root:
        return status

    name = row["name"]
    if row["is_dir"]:
        if not row["remote"]:
            return "Local Only"
        if not row["local"]:
            return remote_only_label
        cached = (folder_cache_map or {}).get(name)
        if cached is not None and cached.get("diff_complete"):
            label = diff_label(cached.get("diff_status"))
            return remote_only_label if label == "Dropbox Only" else label
        return "Loading"

    if not row["remote"]:
        return "Local Only"
    if not row["local"]:
        return remote_only_label
    file_status = ((current_folder_cache or {}).get("file_statuses") or {}).get(name, {})
    label = diff_label(file_status.get("diff_status"))
    return remote_only_label if label == "Dropbox Only" else label


def file_statuses_for_entries(entries: list[dict[str, Any]], *, has_local_root: bool) -> dict[str, dict[str, str]]:
    """Compute direct file diff status from one live merged listing."""
    if not has_local_root:
        return {}
    statuses: dict[str, dict[str, str]] = {}
    for row in entries:
        if row["is_dir"]:
            continue
        name = row["name"]
        if not row["remote"]:
            statuses[name] = {"diff_status": "local_only", "reason": f"Local only: {name}"}
        elif not row["local"]:
            statuses[name] = {"diff_status": "dropbox_only", "reason": f"Dropbox only: {name}"}
        elif (row.get("remote_size") or 0) != (row.get("local_size") or 0):
            statuses[name] = {"diff_status": "has_diffs", "reason": f"Size differs: {name}"}
        else:
            statuses[name] = {"diff_status": "synced"}
    return statuses


def adaptive_lsjson_timeout_seconds(
    known_item_count: int | None = None,
    *,
    base_timeout: float = 45.0,
    max_timeout: float = 300.0,
    background: bool = False,
) -> float:
    """Compute an outer wall-clock lsjson timeout scaled to known folder size."""
    floor = max(base_timeout, 60.0) if background else float(base_timeout)
    if known_item_count is None or known_item_count <= 0:
        return min(max_timeout, floor)
    estimated = 30.0 + float(known_item_count) * 0.003
    return min(max_timeout, max(floor, estimated))


def _known_listing_item_count(listing_cache: Any, remote: str, *, namespace: str | None = None) -> int | None:
    fn = getattr(listing_cache, "known_item_count", None)
    if not callable(fn):
        return None
    try:
        return fn(remote, namespace=namespace)
    except Exception:
        return None


def call_rclone_lsjson(
    rclone: Any,
    remote: str,
    *,
    flight_key: Any | None = None,
    bypass_singleflight: bool = False,
    extra_args: tuple[str, ...] = (),
    timeout_seconds: float | None = None,
) -> list[dict[str, Any]]:
    lsjson_fn = rclone.lsjson
    try:
        params = inspect.signature(lsjson_fn).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs: dict[str, Any] = {}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if flight_key is not None and ("flight_key" in params or has_var_kw):
        kwargs["flight_key"] = flight_key
    if bypass_singleflight and ("bypass_singleflight" in params or has_var_kw):
        kwargs["bypass_singleflight"] = True
    if extra_args and ("extra_args" in params or has_var_kw):
        kwargs["extra_args"] = extra_args
    if timeout_seconds is not None and ("timeout_seconds" in params or has_var_kw):
        kwargs["timeout_seconds"] = timeout_seconds
    return lsjson_fn(remote, **kwargs)


def live_lsjson_with_retry(
    rclone: Any,
    remote: str,
    rel_path: str,
    *,
    retry_delay_seconds: float,
    flight_key: Any | None = None,
    bypass_singleflight: bool = False,
    extra_args: tuple[str, ...] = (),
    timeout_seconds: float | None = None,
    known_item_count: int | None = None,
    background: bool = False,
) -> list[dict[str, Any]]:
    """Foreground/SWR lsjson with one escalating retry for transient/timeout failures."""
    attempts = 2
    base_timeout = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else adaptive_lsjson_timeout_seconds(known_item_count, background=background)
    )
    for attempt in range(1, attempts + 1):
        attempt_timeout = min(300.0, base_timeout * (2.0 ** (attempt - 1)))
        try:
            items = call_rclone_lsjson(
                rclone,
                remote,
                flight_key=flight_key,
                bypass_singleflight=bypass_singleflight,
                extra_args=extra_args,
                timeout_seconds=attempt_timeout,
            )
            if not isinstance(items, list):
                raise BrowserError(HTTPStatus.BAD_GATEWAY, "Dropbox listing returned unexpected data.")
            return items
        except ValueError as exc:
            error = BrowserError(HTTPStatus.BAD_GATEWAY, f"Dropbox listing returned invalid JSON: {exc}")
        except BrowserError as exc:
            if is_directory_not_found_message(exc.message):
                raise
            error = exc
        workertrace.append(
            "navigation_listing_attempt_failed",
            rel_path=rel_path,
            remote_path=remote,
            attempt=attempt,
            max_attempts=attempts,
            timeout_seconds=attempt_timeout,
            error=str(error.message)[:500],
        )
        if attempt < attempts:
            delay = max(0.0, float(retry_delay_seconds or 0.0))
            if delay:
                time.sleep(delay)
    raise error


def publish_listing_cache(
    listing_cache: Any,
    remote: str,
    items: list[dict[str, Any]],
    expected_generation: int | None,
    *,
    namespace: str | None = None,
) -> bool:
    if listing_cache is None:
        return True
    kwargs: dict[str, Any] = {}
    if expected_generation is not None and hasattr(listing_cache, "generation"):
        kwargs["expected_generation"] = expected_generation
    if namespace is not None:
        kwargs["namespace"] = namespace
    return bool(listing_cache.set(remote, items, **kwargs))


def validate_remote_path(
    app: Any,
    rel_path: str,
    *,
    checked_listings: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    allow_missing_parents: bool = False,
    bypass_cache: bool = False,
    publish_cache: bool = True,
) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """Resolve one path through authoritative sibling lists and retain its identity."""
    remote_target(app.remote, rel_path)
    parent = ""
    siblings: dict[str, list[dict[str, Any]]] = {}
    segments = logical_segments(rel_path)
    for index, name in enumerate(segments):
        if checked_listings is not None and parent in checked_listings:
            siblings = checked_listings[parent]
        else:
            try:
                items = app.fresh_directory_listing(
                    parent,
                    bypass_cache=bypass_cache,
                    publish_cache=publish_cache,
                )
            except BrowserError as exc:
                if parent or not is_directory_not_found_message(exc.message):
                    raise
                items = []
            siblings = remote_siblings(items, include_ignored=True)
            if checked_listings is not None:
                checked_listings[parent] = siblings
        exact = siblings.get(name)
        if exact is not None:
            if len(exact) > 1:
                raise AmbiguousPathError(f"Remote path is ambiguous: more than one sibling is named {name!r}.")
            actual_name = name
            item = exact[0]
        else:
            key = filename_compare_key(name)
            matches = [
                (sibling, item)
                for sibling, rows in siblings.items()
                if filename_compare_key(sibling) == key
                for item in rows
            ]
            if len(matches) > 1:
                raise AmbiguousPathError(f"Remote name match for {name!r} is ambiguous.")
            if matches:
                actual_name, item = matches[0]
            elif index < len(segments) - 1:
                if allow_missing_parents:
                    prefix = logical_segments(parent) if parent else []
                    return canonical_path([*prefix, *segments[index:]]), {}
                raise MissingPathError(f"Remote folder {name!r} not found.")
            else:
                actual_name = name
                item = None
        if index < len(segments) - 1 and item is not None and not bool(item.get("IsDir")):
            raise MissingPathError(f"Remote folder {actual_name!r} not found.")
        parent = child_canonical_path(parent, actual_name)
    return parent, siblings


def list_entries_with_state(
    app: Any,
    rel_path: str,
    *,
    force_refresh: bool = False,
    page_time: float | None = None,
) -> DirectListingResult:
    started = time.perf_counter()
    remote = remote_target(app.remote, rel_path)
    local_folder = local_directory(app, rel_path)

    remote_items = None
    source = "rclone"
    remote_error: str | None = None
    stale = False
    stale_cached_at: float | None = None
    default_adapter = (
        app.backend_registry.default_backend
        if getattr(app, "backend_registry", None) is not None and not app.backend_registry.default_backend.is_local
        else None
    )
    default_ns = default_adapter.cache_namespace if default_adapter is not None else None
    allow_legacy_fallback = _is_unmodified_legacy_dropbox_adapter(default_adapter)
    index_db = getattr(app, "index_db", None)
    index_sync = getattr(app, "index_sync", None)

    if index_db is not None and isinstance(default_adapter, RcloneBackendAdapter):
        case_sensitive = bool(default_adapter.capabilities.case_sensitive)
        _, backend_kind = adapter_changes_kind(default_adapter)
        indexed, scope_kind, _synced_at = index_db.has_indexed_scope(
            default_adapter.backend_id,
            default_adapter.fingerprint,
            rel_path,
            case_sensitive=case_sensitive,
        )
        # On cold browse of a non-root Dropbox folder when backend changes is known-supported
        # (or the folder is known-large), bootstrap a fast non-recursive folder cursor without
        # waiting for drive-wide root indexing to finish.
        if (
            not indexed
            and rel_path
            and backend_kind == "dropbox"
            and index_sync is not None
            and index_sync.is_supported(default_adapter)
        ):
            rclone_ref = default_adapter.rclone if default_adapter.rclone is not None else app.rclone
            sup_fn = getattr(rclone_ref, "supports_backend_command", None)
            changes_known_supported = bool(callable(sup_fn) and sup_fn(default_adapter.root, "changes") is True)
            known_cnt = _known_listing_item_count(app.listing_cache, remote, namespace=default_ns)
            if changes_known_supported or (known_cnt is not None and known_cnt >= STALE_WHILE_REVALIDATE_MIN_ITEMS):
                boot_res = index_sync.bootstrap_dropbox_folder(default_adapter, rel_path)
                if boot_res.get("ok"):
                    indexed, scope_kind, _synced_at = index_db.has_indexed_scope(
                        default_adapter.backend_id,
                        default_adapter.fingerprint,
                        rel_path,
                        case_sensitive=case_sensitive,
                    )
        if indexed and scope_kind in {"root", "folder"}:
            dir_state = (
                "present"
                if (not rel_path or scope_kind == "folder")
                else index_db.verify_directory_exists(
                    default_adapter.backend_id,
                    default_adapter.fingerprint,
                    rel_path,
                    case_sensitive=case_sensitive,
                )
            )
            if dir_state == "ambiguous":
                raise AmbiguousPathError(f"Remote folder path is ambiguous: {rel_path!r}.")
            if dir_state == "present":
                scope_path = "" if scope_kind == "root" else rel_path
                if force_refresh and index_sync is not None and index_sync.is_supported(default_adapter):
                    poll_res = index_sync.poll_delta(
                        default_adapter,
                        scope=scope_kind,
                        scope_path=scope_path,
                    )
                    if poll_res.get("ok"):
                        post_state = (
                            "present"
                            if (not rel_path or scope_kind == "folder")
                            else index_db.verify_directory_exists(
                                default_adapter.backend_id,
                                default_adapter.fingerprint,
                                rel_path,
                                case_sensitive=case_sensitive,
                            )
                        )
                        if post_state == "present":
                            remote_items = index_db.list_children(
                                default_adapter.backend_id,
                                default_adapter.fingerprint,
                                rel_path,
                                case_sensitive=case_sensitive,
                                backend_kind=backend_kind,
                            )
                            source = "sqlite_index_delta"
                elif not force_refresh:
                    remote_items = index_db.list_children(
                        default_adapter.backend_id,
                        default_adapter.fingerprint,
                        rel_path,
                        case_sensitive=case_sensitive,
                        backend_kind=backend_kind,
                    )
                    source = "sqlite_index"
                    if index_sync is not None and index_sync.is_supported(default_adapter):
                        index_sync.trigger_background_poll(
                            default_adapter,
                            scope=scope_kind,
                            scope_path=scope_path,
                        )

    if remote_items is None and app.listing_cache and not force_refresh:
        remote_items = _get_namespaced_listing_cache(
            app.listing_cache,
            remote,
            namespace=default_ns,
            allow_legacy_fallback=allow_legacy_fallback,
        )
        if remote_items is not None:
            source = "listing_cache"
    if remote_items is None and app.folder_cache and not force_refresh:
        get_record = getattr(app.folder_cache, "get", None)
        get_direct_listing = getattr(app.folder_cache, "get_direct_listing", None)
        cached_rec = get_record(remote) if callable(get_record) else None
        if cached_rec is not None:
            if _is_folder_cache_direct_fresh_for_listing(app, cached_rec):
                direct_items = cached_rec.get("direct_items")
                if isinstance(direct_items, list) and all(isinstance(i, dict) for i in direct_items):
                    remote_items = [dict(i) for i in direct_items]
                    source = "folder_cache_direct"
        elif get_direct_listing is not None:
            remote_items = get_direct_listing(remote)
            if remote_items is not None:
                source = "folder_cache_direct"
    if remote_items is None:
        listing_gen = _listing_cache_generation(app.listing_cache, remote, namespace=default_ns)
        legacy_listing_gen = (
            _listing_cache_generation(app.listing_cache, remote, namespace=None)
            if default_ns is not None and allow_legacy_fallback
            else None
        )
        folder_gen = (
            app.folder_cache.generation(remote)
            if app.folder_cache is not None and hasattr(app.folder_cache, "generation")
            else None
        )
        try:
            lsjson_flags = (
                rclone_lsjson_flags_for_adapter(default_adapter)
                if isinstance(default_adapter, RcloneBackendAdapter)
                else ()
            )
            remote_items = live_lsjson_with_retry(
                app.rclone,
                remote,
                rel_path,
                retry_delay_seconds=getattr(app, "listing_retry_delay_seconds", 0.5),
                flight_key=(default_ns, listing_gen) if default_ns else listing_gen,
                bypass_singleflight=force_refresh,
                extra_args=lsjson_flags,
                known_item_count=_known_listing_item_count(app.listing_cache, remote, namespace=default_ns),
            )
        except BrowserError as exc:
            local_available = bool(local_folder and local_folder.exists() and local_folder.is_dir())
            if is_directory_not_found_message(exc.message):
                if not local_available:
                    raise
                remote_items = []
                source = "local_only_remote_missing"
            else:
                last_good = _get_namespaced_last_good(app.listing_cache, remote, namespace=default_ns)
                if last_good is None and default_ns is not None and allow_legacy_fallback:
                    last_good = _get_namespaced_last_good(app.listing_cache, remote, namespace=None)
                if last_good is not None:
                    remote_items, stale_cached_at = last_good
                    source = "stale_after_remote_error"
                    stale = True
                    remote_error = exc.message
                elif local_available:
                    remote_items = []
                    source = "local_only_after_remote_error"
                    remote_error = exc.message
                else:
                    raise
        else:
            if index_db is not None and isinstance(default_adapter, RcloneBackendAdapter):
                _, backend_kind = adapter_changes_kind(default_adapter)
                try:
                    index_db.replace_directory_entries(
                        default_adapter.backend_id,
                        default_adapter.fingerprint,
                        rel_path,
                        remote_items,
                        case_sensitive=bool(default_adapter.capabilities.case_sensitive),
                        backend_kind=backend_kind,
                    )
                except Exception:
                    pass
            published = publish_listing_cache(
                app.listing_cache,
                remote,
                remote_items,
                listing_gen,
                namespace=default_ns,
            )
            if published and default_ns is not None and allow_legacy_fallback:
                publish_listing_cache(
                    app.listing_cache,
                    remote,
                    remote_items,
                    legacy_listing_gen,
                    namespace=None,
                )
            prime_direct_listing = getattr(app.folder_cache, "prime_direct_listing", None)
            if published and prime_direct_listing is not None:
                try:
                    prime_params = inspect.signature(prime_direct_listing).parameters
                except (TypeError, ValueError):
                    prime_params = {}
                if "expected_generation" in prime_params:
                    prime_direct_listing(remote, remote_items, page_time, expected_generation=folder_gen)
                else:
                    prime_direct_listing(remote, remote_items, page_time)

    entries = entries_from_remote_items(remote_items, local_folder)
    workertrace.append(
        "navigation_listing_source",
        rel_path=rel_path,
        remote_path=remote,
        source=source,
        force_refresh=force_refresh,
        item_count=len(remote_items),
        row_count=len(entries),
        remote_error=(remote_error or "")[:500] or None,
        stale=stale,
        elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
    )
    return DirectListingResult(
        entries=entries,
        source=source,
        remote_error=remote_error,
        stale=stale,
        stale_cached_at=stale_cached_at,
    )


def build_browse_snapshot(
    app: Any,
    rel_path: str,
    sort_key: str,
    direction: str,
    *,
    force_refresh: bool = False,
    page_time: float | None = None,
    queue_current_folder_metadata: bool = True,
    load_child_folder_metadata: bool = True,
    client_id: str | None = None,
    nav_seq: int | None = None,
) -> BrowseSnapshot:
    canonical_sort_key = sort_key if sort_key in {"name", "type", "date", "size", "status"} else "name"
    canonical_direction = direction if direction in {"asc", "desc"} else "asc"
    page_time_value = time.time() if page_time is None else page_time
    current_remote = remote_target(app.remote, rel_path)
    cache = app.folder_cache

    notify_started = time.perf_counter()
    stale_nav = False
    if cache:
        is_stale_fn = getattr(cache, "is_stale_client_nav", None)
        if callable(is_stale_fn):
            stale_nav = bool(is_stale_fn(client_id, nav_seq))
        notify_fn = cache.notify_page_load
        try:
            notify_params = inspect.signature(notify_fn).parameters
        except (TypeError, ValueError):
            notify_params = {}
        notify_kwargs: dict[str, Any] = {"page_key": rel_path, "force": force_refresh}
        if "client_id" in notify_params:
            notify_kwargs["client_id"] = client_id
        if "nav_seq" in notify_params:
            notify_kwargs["nav_seq"] = nav_seq
        notify_fn(page_time_value, **notify_kwargs)
        if force_refresh and not stale_nav:
            cache.invalidate(current_remote)
    notify_elapsed_ms = round((time.perf_counter() - notify_started) * 1000, 3)

    list_started = time.perf_counter()
    listing = list_entries_with_state(
        app,
        rel_path,
        force_refresh=force_refresh,
        page_time=page_time_value,
    )
    entries = listing.entries
    listing_source = listing.source
    list_elapsed_ms = round((time.perf_counter() - list_started) * 1000, 3)

    current_cache_started = time.perf_counter()
    current_folder_cache: dict[str, Any] | None = None
    if app.local_root:
        live_file_statuses = file_statuses_for_entries(entries, has_local_root=True)
        cached_current = cache.get(current_remote) if cache else None
        if cached_current is None:
            current_folder_cache = {"file_statuses": live_file_statuses}
        else:
            current_folder_cache = dict(cached_current)
            current_folder_cache["file_statuses"] = live_file_statuses
        if cache and queue_current_folder_metadata and not stale_nav and (
            cached_current is None or not cached_current.get("complete")
        ):
            consumer_fn = getattr(cache, "browse_consumer", None)
            consumer_id = consumer_fn(rel_path, client_id) if callable(consumer_fn) else f"browse:{rel_path}"
            try:
                req_params = inspect.signature(cache.request).parameters
            except (TypeError, ValueError):
                req_params = {}
            req_kwargs: dict[str, Any] = {"consumer": consumer_id}
            if "client_id" in req_params:
                req_kwargs["client_id"] = client_id
            if "nav_seq" in req_params:
                req_kwargs["nav_seq"] = nav_seq
            cache.request(current_remote, page_time_value, **req_kwargs)
    current_cache_elapsed_ms = round((time.perf_counter() - current_cache_started) * 1000, 3)

    folder_map_started = time.perf_counter()
    folder_cache_map: dict[str, Any] = {}
    remote_folder_count = 0
    folder_cache_hits = 0
    folder_cache_missing = 0
    folder_cache_requests = 0
    if cache and load_child_folder_metadata:
        for entry in entries:
            if entry["is_dir"] and entry["remote"]:
                remote_folder_count += 1
                child = child_canonical_path(rel_path, entry["name"])
                try:
                    full_remote = remote_target(app.remote, child)
                except UnsupportedPathError:
                    folder_cache_map[entry["name"]] = None
                    entry["cached_size"] = None
                    entry["cached_mtime"] = None
                    continue
                if force_refresh:
                    cache.invalidate(full_remote)
                cached_data = cache.get(full_remote)
                if cached_data is not None:
                    folder_cache_hits += 1
                else:
                    folder_cache_missing += 1
                folder_cache_map[entry["name"]] = cached_data
                entry["cached_size"] = cached_data.get("size") if cached_data else None
                entry["cached_mtime"] = cached_data.get("newest_mtime") if cached_data else None
    folder_map_elapsed_ms = round((time.perf_counter() - folder_map_started) * 1000, 3)

    status_started = time.perf_counter()
    for entry in entries:
        if listing.remote_unknown:
            entry["status_label"] = UNKNOWN_STATUS_LABEL
        else:
            entry["status_label"] = status_label_for_entry(
                entry,
                has_local_root=bool(app.local_root),
                folder_cache_map=folder_cache_map,
                current_folder_cache=current_folder_cache,
            )
    status_elapsed_ms = round((time.perf_counter() - status_started) * 1000, 3)

    sort_started = time.perf_counter()
    sorted_entries = sort_entries(entries, canonical_sort_key, canonical_direction)
    sort_elapsed_ms = round((time.perf_counter() - sort_started) * 1000, 3)

    return BrowseSnapshot(
        rel_path=rel_path,
        sort_key=canonical_sort_key,
        direction=canonical_direction,
        force_refresh=force_refresh,
        page_time=page_time_value,
        remote_path=current_remote,
        entries=sorted_entries,
        folder_cache_map=folder_cache_map,
        current_folder_cache=current_folder_cache,
        listing_source=listing_source,
        remote_folder_count=remote_folder_count,
        folder_cache_hits=folder_cache_hits,
        folder_cache_missing=folder_cache_missing,
        folder_cache_requests=folder_cache_requests,
        timings_ms={
            "notify": notify_elapsed_ms,
            "list": list_elapsed_ms,
            "current_cache": current_cache_elapsed_ms,
            "folder_map": folder_map_elapsed_ms,
            "status": status_elapsed_ms,
            "sort": sort_elapsed_ms,
        },
        remote_error=listing.remote_error,
        listing_stale=listing.stale,
        stale_cached_at=listing.stale_cached_at,
    )


def _is_unmodified_legacy_dropbox_adapter(adapter: Any) -> bool:
    if adapter is None or getattr(adapter, "is_local", True):
        return False
    caps = getattr(adapter, "capabilities", None)
    if caps is None:
        return False
    return (
        getattr(adapter, "backend_id", None) == "dropbox"
        and getattr(caps, "encoding", None) == "dropbox"
        and not bool(getattr(caps, "skip_native_docs", False))
        and not bool(getattr(caps, "skip_shortcuts", False))
    )


def _get_namespaced_listing_cache(
    listing_cache: Any,
    remote: str,
    *,
    namespace: str | None,
    allow_legacy_fallback: bool = False,
) -> list[dict[str, Any]] | None:
    if listing_cache is None:
        return None
    if namespace is not None:
        hit = listing_cache.get(remote, namespace=namespace)
        if hit is not None or not allow_legacy_fallback:
            return hit
    return listing_cache.get(remote)


def _get_namespaced_last_good(
    listing_cache: Any,
    remote: str,
    *,
    namespace: str | None,
) -> tuple[list[dict[str, Any]], float] | None:
    get_last_good = getattr(listing_cache, "get_last_good", None)
    if not callable(get_last_good):
        return None
    return get_last_good(remote, namespace=namespace) if namespace is not None else get_last_good(remote)


def _listing_cache_generation(
    listing_cache: Any,
    remote: str,
    *,
    namespace: str | None,
) -> int | None:
    gen_fn = getattr(listing_cache, "generation", None)
    if not callable(gen_fn):
        return None
    return gen_fn(remote, namespace=namespace) if namespace is not None else gen_fn(remote)


def _merged_cached_cloud_siblings(app: Any, parent_rel: str) -> list[str] | None:
    """Return cached non-local sibling names for exact-first local reservation (zero network I/O)."""
    fc = getattr(app, "folder_cache", None)
    helper = getattr(fc, "_merged_cloud_sibling_names", None)
    if callable(helper):
        return helper(parent_rel)
    names: list[str] = []
    found = False
    registry = getattr(app, "backend_registry", None)
    if registry is None:
        return None
    for adapter in registry.backends:
        if adapter.is_local or not isinstance(adapter, RcloneBackendAdapter) or not adapter.capabilities.readable:
            continue
        items = None
        if getattr(app, "listing_cache", None) is not None:
            try:
                items = _get_namespaced_listing_cache(
                    app.listing_cache,
                    adapter.target(parent_rel),
                    namespace=adapter.cache_namespace,
                    allow_legacy_fallback=False,
                )
            except Exception:
                items = None
        if items is not None:
            found = True
            for item in items:
                if isinstance(item, dict):
                    name = item.get("Name") or item.get("Path") or ""
                    if isinstance(name, str) and name and "/" not in name:
                        names.append(name)
    return list(dict.fromkeys(names)) if found else None


def _is_folder_cache_direct_fresh_for_listing(app: Any, cached_rec: dict[str, Any]) -> bool:
    """Enforce ListingCacheTTLSeconds when reusing FolderCache direct_items as a fresh listing."""
    listing_cache = getattr(app, "listing_cache", None)
    if listing_cache is None:
        return True
    listing_ttl = getattr(listing_cache, "ttl_seconds", None)
    if listing_ttl is None:
        return True
    cached_at = cached_rec.get("cached_at")
    if cached_at is None:
        return False
    try:
        return (time.time() - float(cached_at)) <= float(listing_ttl)
    except (TypeError, ValueError):
        return False


def _snapshot_from_cached_folder_record(
    app: Any,
    adapter: RcloneBackendAdapter,
    rel_path: str,
    cached_rec: dict[str, Any],
    *,
    allow_stale_direct: bool = False,
) -> BackendDirectorySnapshot | None:
    rec_presence = str(cached_rec.get("presence") or PRESENCE_PRESENT)
    if rec_presence == PRESENCE_MISSING:
        if not allow_stale_direct and not _is_folder_cache_direct_fresh_for_listing(app, cached_rec):
            return None
        return BackendDirectorySnapshot(
            backend_id=adapter.backend_id,
            presence=PRESENCE_MISSING,
            entries=(),
            cached_at=cached_rec.get("cached_at"),
            listing_source="folder_cache_missing",
        )
    if rec_presence in {PRESENCE_AMBIGUOUS, PRESENCE_UNSUPPORTED}:
        return BackendDirectorySnapshot(
            backend_id=adapter.backend_id,
            presence=rec_presence,
            entries=(),
            error=cached_rec.get("last_error"),
            cached_at=cached_rec.get("cached_at"),
            listing_source="folder_cache_direct",
        )
    if not allow_stale_direct and not _is_folder_cache_direct_fresh_for_listing(app, cached_rec):
        return None
    norm_entries = cached_rec.get("normalized_entries")
    direct_items = cached_rec.get("direct_items")
    if isinstance(norm_entries, list) and (
        (len(norm_entries) > 0 and isinstance(norm_entries[0], dict))
        or (len(norm_entries) == 0 and isinstance(direct_items, list) and len(direct_items) == 0)
    ):
        return BackendDirectorySnapshot(
            backend_id=adapter.backend_id,
            presence=PRESENCE_PRESENT,
            entries=tuple(norm_entries),
            cached_at=cached_rec.get("cached_at"),
            listing_source="folder_cache_direct",
        )
    if isinstance(direct_items, list):
        return BackendDirectorySnapshot(
            backend_id=adapter.backend_id,
            presence=PRESENCE_PRESENT,
            entries=tuple(parse_direct_listing_entries(direct_items, rel_path=rel_path)),
            cached_at=cached_rec.get("cached_at"),
            listing_source="folder_cache_direct",
        )
    if cached_rec.get("lightweight"):
        fc = getattr(app, "folder_cache", None)
        get_direct = getattr(fc, "get_direct_listing_for_backend", None) if fc is not None else None
        hydrated_items = get_direct(adapter.backend_id, rel_path) if callable(get_direct) else None
        if isinstance(hydrated_items, list):
            return BackendDirectorySnapshot(
                backend_id=adapter.backend_id,
                presence=PRESENCE_PRESENT,
                entries=tuple(parse_direct_listing_entries(hydrated_items, rel_path=rel_path)),
                cached_at=cached_rec.get("cached_at"),
                listing_source="folder_cache_direct",
            )
    return None


def _schedule_background_listing_refresh(
    app: Any,
    adapter: RcloneBackendAdapter,
    rclone_client: Any,
    target: str,
    resolved_rel: str,
    *,
    cache_ns: str,
    listing_gen: int | None,
    folder_gen: int | None,
    page_time: float | None,
) -> bool:
    """Kick off at most one background lsjson refresh per (backend, folder) for SWR."""
    swr_lock = getattr(app, "_swr_refresh_lock", None)
    swr_in_flight = getattr(app, "_swr_refresh_in_flight", None)
    if swr_lock is None or swr_in_flight is None:
        swr_lock = threading.Lock()
        swr_in_flight = set()
        try:
            setattr(app, "_swr_refresh_lock", swr_lock)
            setattr(app, "_swr_refresh_in_flight", swr_in_flight)
        except Exception:
            pass
    flight_key = (adapter.fingerprint, resolved_rel)
    with swr_lock:
        if flight_key in swr_in_flight:
            return False
        swr_in_flight.add(flight_key)

    fc = getattr(app, "folder_cache", None)

    def _run_refresh() -> None:
        started = time.perf_counter()
        ok = False
        err_msg: str | None = None
        item_count = 0
        try:
            with _track_io_for_backend(fc, adapter.backend_id):
                fresh_items = live_lsjson_with_retry(
                    rclone_client,
                    target,
                    resolved_rel,
                    retry_delay_seconds=getattr(app, "listing_retry_delay_seconds", 0.5),
                    flight_key=(adapter.fingerprint, listing_gen),
                    bypass_singleflight=False,
                    extra_args=rclone_lsjson_flags_for_adapter(adapter),
                    known_item_count=_known_listing_item_count(app.listing_cache, target, namespace=cache_ns),
                    background=True,
                )
            item_count = len(fresh_items)
            published = publish_listing_cache(
                app.listing_cache,
                target,
                fresh_items,
                listing_gen,
                namespace=cache_ns,
            )
            prime_fn = getattr(fc, "prime_direct_listing_for_backend", None)
            if published and callable(prime_fn):
                prime_fn(
                    adapter.backend_id,
                    resolved_rel,
                    fresh_items,
                    page_time,
                    expected_generation=folder_gen,
                )
            ok = True
        except Exception as exc:
            err_msg = str(exc)[:300]
        finally:
            with swr_lock:
                swr_in_flight.discard(flight_key)
            workertrace.append(
                "listing_swr_refresh_complete",
                backend_id=adapter.backend_id,
                rel_path=resolved_rel,
                remote_path=target,
                ok=ok,
                item_count=item_count,
                error=err_msg,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 3),
            )

    thread = threading.Thread(
        target=_run_refresh,
        name=f"listing-swr-{adapter.backend_id}",
        daemon=True,
    )
    thread.start()
    return True


def _try_stale_while_revalidate_snapshot(
    app: Any,
    adapter: RcloneBackendAdapter,
    rclone_client: Any,
    target: str,
    rel_path: str,
    resolved_rel: str,
    *,
    cache_ns: str,
    cached_rec: dict[str, Any] | None,
    page_time: float | None,
) -> BackendDirectorySnapshot | None:
    """Return an immediate snapshot for a large TTL-expired (uninvalidated) folder and refresh async."""
    raw_min = getattr(app, "stale_while_revalidate_min_items", STALE_WHILE_REVALIDATE_MIN_ITEMS)
    if raw_min is None:
        return None
    try:
        min_items = int(raw_min)
    except (TypeError, ValueError):
        return None
    if min_items <= 0:
        return None

    listing_cache = getattr(app, "listing_cache", None)
    invalidated_at: float | None = None
    if listing_cache is not None:
        inv_fn = getattr(listing_cache, "_invalidated_at", None)
        if callable(inv_fn):
            try:
                invalidated_at = inv_fn(target, namespace=cache_ns)
            except Exception:
                invalidated_at = None

    entries: tuple[dict[str, Any], ...] | None = None
    stale_cached_at: float | None = None

    if isinstance(cached_rec, dict):
        rec_presence = str(cached_rec.get("presence") or PRESENCE_PRESENT)
        rec_cached_at = cached_rec.get("cached_at")
        if rec_presence == PRESENCE_PRESENT and rec_cached_at is not None:
            try:
                rec_ts = float(rec_cached_at)
            except (TypeError, ValueError):
                rec_ts = None
            if rec_ts is not None and (invalidated_at is None or rec_ts > invalidated_at):
                norm_entries = cached_rec.get("normalized_entries")
                direct_items = cached_rec.get("direct_items")
                if isinstance(norm_entries, list) and len(norm_entries) >= min_items and isinstance(norm_entries[0], dict):
                    entries = tuple(norm_entries)
                    stale_cached_at = rec_ts
                elif isinstance(direct_items, list) and len(direct_items) >= min_items:
                    entries = tuple(parse_direct_listing_entries(direct_items, rel_path=rel_path))
                    stale_cached_at = rec_ts

    if entries is None and listing_cache is not None:
        stale_fn = getattr(listing_cache, "get_uninvalidated_stale", None)
        if callable(stale_fn):
            stale_hit = stale_fn(target, namespace=cache_ns)
            if stale_hit is not None:
                stale_items, hit_ts = stale_hit
                if len(stale_items) >= min_items:
                    entries = tuple(parse_direct_listing_entries(stale_items, rel_path=rel_path))
                    stale_cached_at = hit_ts

    if entries is None:
        return None

    fc = getattr(app, "folder_cache", None)
    listing_gen = _listing_cache_generation(listing_cache, target, namespace=cache_ns)
    folder_gen = (
        fc.generation_for_backend(adapter.backend_id, resolved_rel)
        if fc is not None and hasattr(fc, "generation_for_backend")
        else None
    )
    _schedule_background_listing_refresh(
        app,
        adapter,
        rclone_client,
        target,
        resolved_rel,
        cache_ns=cache_ns,
        listing_gen=listing_gen,
        folder_gen=folder_gen,
        page_time=page_time,
    )
    return BackendDirectorySnapshot(
        backend_id=adapter.backend_id,
        presence=PRESENCE_PRESENT,
        entries=entries,
        cached_at=stale_cached_at,
        listing_source="stale_while_revalidate",
    )


def _pause_bg_for_live_browse(fc: Any, backend_id: str):
    pause_fn = getattr(fc, "pause_background_for_foreground_io", None) if fc is not None else None
    if not callable(pause_fn):
        return nullcontext()
    return pause_fn(reason="browse_listing", grace_seconds=0.0, backend_id=backend_id)


def _track_io_for_backend(fc: Any, backend_id: str):
    io_ctx_factory = getattr(fc, "track_io", None) if fc is not None else None
    if not callable(io_ctx_factory):
        return nullcontext()
    return io_ctx_factory(backend_id=backend_id)


def _validate_rclone_directory_ancestors(
    app: Any,
    adapter: RcloneBackendAdapter,
    rel_path: str,
    *,
    force_refresh: bool = False,
    cache_only: bool = False,
) -> tuple[str, str | None, str | None]:
    """Validate nested ancestor segments for exact-first binding, duplicate parents, and dir type.

    Returns ``(status, resolved_rel_path, error_message)`` where status is one of
    ``'ok'``, ``'missing'``, ``'ambiguous'``, ``'unknown'``, or ``'error'``.
    When ``cache_only=True``, never performs live network I/O; returns
    ``'unknown'`` if any ancestor listing is uncached so background work can
    validate it.
    """
    if not rel_path:
        return ("ok", "", None)
    segments = logical_segments(rel_path)
    parent = ""
    rclone_client = adapter.rclone if adapter.rclone is not None else app.rclone
    cache_ns = adapter.cache_namespace
    fc = getattr(app, "folder_cache", None)

    for name in segments:
        parent_target = adapter.target(parent)
        items = None
        used_cache = False
        used_sqlite = False
        index_db = getattr(app, "index_db", None)
        if index_db is not None:
            case_sensitive = bool(adapter.capabilities.case_sensitive)
            _, backend_kind = adapter_changes_kind(adapter)
            indexed, scope_kind, _synced_at = index_db.has_indexed_scope(
                adapter.backend_id,
                adapter.fingerprint,
                parent,
                case_sensitive=case_sensitive,
            )
            if indexed and scope_kind in {"root", "folder"}:
                parent_state = (
                    "present"
                    if (not parent or scope_kind == "folder")
                    else index_db.verify_directory_exists(
                        adapter.backend_id,
                        adapter.fingerprint,
                        parent,
                        case_sensitive=case_sensitive,
                    )
                )
                if parent_state == "present":
                    items = index_db.list_children(
                        adapter.backend_id,
                        adapter.fingerprint,
                        parent,
                        case_sensitive=case_sensitive,
                        backend_kind=backend_kind,
                    )
                    used_cache = True
                    used_sqlite = True
        if items is None and app.listing_cache is not None:
            items = _get_namespaced_listing_cache(
                app.listing_cache,
                parent_target,
                namespace=cache_ns,
                allow_legacy_fallback=False,
            )
            if items is not None:
                used_cache = True
        if items is None and fc is not None:
            get_for_backend = getattr(fc, "get_for_backend", None)
            cached_parent_rec = get_for_backend(adapter.backend_id, parent) if callable(get_for_backend) else None
            if cached_parent_rec is not None and (
                cache_only or _is_folder_cache_direct_fresh_for_listing(app, cached_parent_rec)
            ):
                direct_items = cached_parent_rec.get("direct_items")
                if isinstance(direct_items, list):
                    items = [dict(i) for i in direct_items if isinstance(i, dict)]
                    used_cache = True

        def _fetch_live_parent() -> tuple[list[dict[str, Any]] | None, str | None, str | None]:
            listing_gen = _listing_cache_generation(app.listing_cache, parent_target, namespace=cache_ns)
            try:
                with _pause_bg_for_live_browse(fc, adapter.backend_id), _track_io_for_backend(fc, adapter.backend_id):
                    live_items = live_lsjson_with_retry(
                        rclone_client,
                        parent_target,
                        parent,
                        retry_delay_seconds=getattr(app, "listing_retry_delay_seconds", 0.5),
                        flight_key=(adapter.fingerprint, listing_gen),
                        bypass_singleflight=force_refresh,
                        extra_args=rclone_lsjson_flags_for_adapter(adapter),
                    )
            except BrowserError as exc:
                if is_directory_not_found_message(exc.message):
                    return (None, "missing", None)
                return (None, "error", exc.message)
            else:
                publish_listing_cache(
                    app.listing_cache,
                    parent_target,
                    live_items,
                    listing_gen,
                    namespace=cache_ns,
                )
                return (live_items, None, None)

        if items is None:
            if cache_only:
                return ("unknown", None, None)
            items, err_status, err_msg = _fetch_live_parent()
            if err_status is not None:
                return (err_status, None, err_msg)
            assert items is not None

        def _match_segment(dir_items: list[dict[str, Any]]):
            siblings = remote_siblings(dir_items, include_ignored=True)
            exact = siblings.get(name)
            if exact is not None:
                if len(exact) > 1:
                    return ("ambiguous", None, None, f"Remote path is ambiguous: more than one sibling is named {name!r}.")
                return ("ok", name, exact[0], None)
            if adapter.capabilities.case_sensitive is True:
                return ("missing", None, None, None)
            key = filename_compare_key(name)
            matches = [
                (sibling, row)
                for sibling, rows in siblings.items()
                if filename_compare_key(sibling) == key
                for row in rows
            ]
            if len(matches) > 1:
                return ("ambiguous", None, None, f"Remote name match for {name!r} is ambiguous.")
            if matches:
                return ("ok", matches[0][0], matches[0][1], None)
            return ("missing", None, None, None)

        match_status, actual_name, item, match_err = _match_segment(items)
        # On force_refresh or stale SQLite ancestor miss (e.g. folder created after the last
        # cursor poll), retry that ancestor live once before declaring it missing — avoiding
        # needless ancestor lsjson calls on healthy hits.
        if (force_refresh or used_sqlite) and used_cache and not cache_only and match_status == "missing":
            live_items, err_status, err_msg = _fetch_live_parent()
            if err_status is not None:
                return (err_status, None, err_msg)
            assert live_items is not None
            match_status, actual_name, item, match_err = _match_segment(live_items)

        if match_status != "ok":
            return (match_status, None, match_err)
        assert actual_name is not None and item is not None

        if not bool(item.get("IsDir")):
            return ("missing", None, f"Remote path {actual_name!r} is not a directory.")
        parent = child_canonical_path(parent, actual_name)

    return ("ok", parent, None)


def _stale_or_error_snapshot(
    app: Any,
    adapter: RcloneBackendAdapter,
    target: str,
    rel_path: str,
    error_msg: str | None,
    cache_ns: str,
) -> BackendDirectorySnapshot:
    last_good = _get_namespaced_last_good(app.listing_cache, target, namespace=cache_ns)
    if last_good is not None:
        stale_items, stale_cached_at = last_good
        return BackendDirectorySnapshot(
            backend_id=adapter.backend_id,
            presence=PRESENCE_STALE,
            entries=tuple(parse_direct_listing_entries(stale_items, rel_path=rel_path)),
            error=error_msg,
            stale=True,
            cached_at=stale_cached_at,
            listing_source="stale_after_remote_error",
        )
    return BackendDirectorySnapshot(
        backend_id=adapter.backend_id,
        presence=PRESENCE_ERROR,
        entries=(),
        error=error_msg,
        listing_source="remote_error",
    )


def list_backend_directory(
    app: Any,
    adapter: BaseBackendAdapter,
    rel_path: str,
    *,
    force_refresh: bool = False,
    page_time: float | None = None,
    cache_only: bool = False,
) -> BackendDirectorySnapshot:
    """List one canonical directory on one registered backend without cross-backend leakage.

    When ``cache_only=True`` (used for cold inactive cloud backends during
    progressive browse), never blocks on live network I/O; returns
    ``PRESENCE_UNKNOWN`` (or ``PRESENCE_STALE`` / ``PRESENCE_ERROR`` /
    ``PRESENCE_MISSING`` if already known) so the caller can enqueue background
    comparison on the globally bounded worker pool.
    """
    if not adapter.capabilities.readable:
        return BackendDirectorySnapshot(
            backend_id=adapter.backend_id,
            presence=PRESENCE_UNSUPPORTED,
            entries=(),
            error="backend_not_readable",
            listing_source="unsupported",
        )

    fc = getattr(app, "folder_cache", None)

    if isinstance(adapter, LocalBackendAdapter):
        with _track_io_for_backend(fc, adapter.backend_id):
            enum = enumerate_local_directory(
                adapter.root_path,
                rel_path,
                backend_id=adapter.backend_id,
                sibling_names_for_parent=lambda p: _merged_cached_cloud_siblings(app, p),
            )
        entries = tuple(enum.listing.normalized_entries) if enum.listing is not None else ()
        return BackendDirectorySnapshot(
            backend_id=adapter.backend_id,
            presence=enum.presence,
            entries=entries,
            error=enum.error,
            cached_at=time.time() if enum.presence == PRESENCE_PRESENT else None,
            listing_source="local_fs",
        )

    if not isinstance(adapter, RcloneBackendAdapter):
        return BackendDirectorySnapshot(
            backend_id=adapter.backend_id,
            presence=PRESENCE_UNSUPPORTED,
            entries=(),
            error="unsupported_backend_type",
            listing_source="unsupported",
        )

    rclone_client = adapter.rclone if adapter.rclone is not None else app.rclone
    cache_ns = adapter.cache_namespace
    resolved_rel = rel_path

    if rel_path:
        anc_status, anc_rel, anc_err = _validate_rclone_directory_ancestors(
            app,
            adapter,
            rel_path,
            force_refresh=force_refresh,
            cache_only=cache_only,
        )
        if anc_status == "unknown":
            # In cache_only progressive mode, an uncached ancestor does not mean
            # the target folder itself is unknown: check ListingCache first (matching
            # normal precedence so patched/fresh listings win), then FolderCache.
            if not force_refresh and app.listing_cache is not None:
                direct_cached = _get_namespaced_listing_cache(
                    app.listing_cache,
                    adapter.target(rel_path),
                    namespace=cache_ns,
                    allow_legacy_fallback=False,
                )
                if isinstance(direct_cached, list):
                    return BackendDirectorySnapshot(
                        backend_id=adapter.backend_id,
                        presence=PRESENCE_PRESENT,
                        entries=tuple(parse_direct_listing_entries(direct_cached, rel_path=rel_path)),
                        listing_source="listing_cache_direct",
                    )
            if not force_refresh and fc is not None:
                get_for_backend = getattr(fc, "get_for_backend", None)
                cached_rec = get_for_backend(adapter.backend_id, rel_path) if callable(get_for_backend) else None
                if cached_rec is not None:
                    snap = _snapshot_from_cached_folder_record(
                        app,
                        adapter,
                        rel_path,
                        cached_rec,
                        allow_stale_direct=cache_only,
                    )
                    if snap is not None:
                        return snap
            if not force_refresh and fc is not None and hasattr(fc, "record_presence_for_backend"):
                rec_pres, rec_err, in_cooldown = fc.record_presence_for_backend(adapter.backend_id, rel_path)
                if rec_pres == PRESENCE_ERROR and in_cooldown:
                    return _stale_or_error_snapshot(app, adapter, adapter.target(rel_path), rel_path, rec_err, cache_ns)
            return BackendDirectorySnapshot(
                backend_id=adapter.backend_id,
                presence=PRESENCE_UNKNOWN,
                entries=(),
                listing_source="pending_background",
            )
        if anc_status == "ambiguous":
            return BackendDirectorySnapshot(
                backend_id=adapter.backend_id,
                presence=PRESENCE_AMBIGUOUS,
                entries=(),
                error=anc_err,
                listing_source="ancestor_ambiguous",
            )
        if anc_status == "missing":
            return BackendDirectorySnapshot(
                backend_id=adapter.backend_id,
                presence=PRESENCE_MISSING,
                entries=(),
                listing_source="ancestor_missing",
            )
        if anc_status == "error":
            return _stale_or_error_snapshot(app, adapter, adapter.target(rel_path), rel_path, anc_err, cache_ns)
        if anc_rel is not None:
            resolved_rel = anc_rel

    target = adapter.target(resolved_rel)
    items: list[dict[str, Any]] | None = None
    source = "rclone"
    index_db = getattr(app, "index_db", None)
    index_sync = getattr(app, "index_sync", None)

    if index_db is not None:
        case_sensitive = bool(adapter.capabilities.case_sensitive)
        _, backend_kind = adapter_changes_kind(adapter)
        indexed, scope_kind, _synced_at = index_db.has_indexed_scope(
            adapter.backend_id,
            adapter.fingerprint,
            resolved_rel,
            case_sensitive=case_sensitive,
        )
        if (
            not indexed
            and not cache_only
            and resolved_rel
            and backend_kind == "dropbox"
            and index_sync is not None
            and index_sync.is_supported(adapter)
        ):
            sup_fn = getattr(rclone_client, "supports_backend_command", None)
            changes_known_supported = bool(callable(sup_fn) and sup_fn(adapter.root, "changes") is True)
            known_cnt = _known_listing_item_count(app.listing_cache, target, namespace=cache_ns)
            if changes_known_supported or (known_cnt is not None and known_cnt >= STALE_WHILE_REVALIDATE_MIN_ITEMS):
                boot_res = index_sync.bootstrap_dropbox_folder(adapter, resolved_rel)
                if boot_res.get("ok"):
                    indexed, scope_kind, _synced_at = index_db.has_indexed_scope(
                        adapter.backend_id,
                        adapter.fingerprint,
                        resolved_rel,
                        case_sensitive=case_sensitive,
                    )
        if indexed and scope_kind in {"root", "folder"}:
            dir_state = (
                "present"
                if (not resolved_rel or scope_kind == "folder")
                else index_db.verify_directory_exists(
                    adapter.backend_id,
                    adapter.fingerprint,
                    resolved_rel,
                    case_sensitive=case_sensitive,
                )
            )
            if dir_state == "ambiguous":
                return BackendDirectorySnapshot(
                    backend_id=adapter.backend_id,
                    presence=PRESENCE_AMBIGUOUS,
                    entries=(),
                    error=f"Remote folder path is ambiguous: {resolved_rel!r}.",
                    listing_source="sqlite_index_ambiguous",
                )
            if dir_state == "present":
                scope_path = "" if scope_kind == "root" else resolved_rel
                if force_refresh and not cache_only and index_sync is not None and index_sync.is_supported(adapter):
                    poll_res = index_sync.poll_delta(
                        adapter,
                        scope=scope_kind,
                        scope_path=scope_path,
                    )
                    if poll_res.get("ok"):
                        post_state = (
                            "present"
                            if (not resolved_rel or scope_kind == "folder")
                            else index_db.verify_directory_exists(
                                adapter.backend_id,
                                adapter.fingerprint,
                                resolved_rel,
                                case_sensitive=case_sensitive,
                            )
                        )
                        if post_state == "present":
                            items = index_db.list_children(
                                adapter.backend_id,
                                adapter.fingerprint,
                                resolved_rel,
                                case_sensitive=case_sensitive,
                                backend_kind=backend_kind,
                                ordered=False,
                            )
                            source = "sqlite_index_delta"
                elif not force_refresh:
                    items = index_db.list_children(
                        adapter.backend_id,
                        adapter.fingerprint,
                        resolved_rel,
                        case_sensitive=case_sensitive,
                        backend_kind=backend_kind,
                        ordered=False,
                    )
                    source = "sqlite_index"
                    if not cache_only and index_sync is not None and index_sync.is_supported(adapter):
                        index_sync.trigger_background_poll(
                            adapter,
                            scope=scope_kind,
                            scope_path=scope_path,
                        )

    if items is None and not force_refresh and app.listing_cache is not None:
        items = _get_namespaced_listing_cache(
            app.listing_cache,
            target,
            namespace=cache_ns,
            allow_legacy_fallback=False,
        )
        if items is not None:
            source = "listing_cache"

    cached_rec: dict[str, Any] | None = None
    if items is None and not force_refresh and fc is not None:
        get_for_backend = getattr(fc, "get_for_backend", None)
        if callable(get_for_backend):
            cached_rec = get_for_backend(adapter.backend_id, resolved_rel)
            if cached_rec is not None:
                snap = _snapshot_from_cached_folder_record(
                    app,
                    adapter,
                    resolved_rel,
                    cached_rec,
                    allow_stale_direct=cache_only,
                )
                if snap is not None:
                    return snap

    if items is None and not force_refresh and not cache_only:
        swr_snap = _try_stale_while_revalidate_snapshot(
            app,
            adapter,
            rclone_client,
            target,
            rel_path,
            resolved_rel,
            cache_ns=cache_ns,
            cached_rec=cached_rec,
            page_time=page_time,
        )
        if swr_snap is not None:
            return swr_snap

    if items is None and cache_only:
        # Non-blocking progressive mode for inactive clouds: report cooldown error,
        # stale last-good (when refreshing), or unknown so caller enqueues background work.
        if fc is not None and hasattr(fc, "record_presence_for_backend"):
            rec_pres, rec_err, in_cooldown = fc.record_presence_for_backend(adapter.backend_id, resolved_rel)
            if rec_pres == PRESENCE_ERROR and in_cooldown:
                return _stale_or_error_snapshot(app, adapter, target, rel_path, rec_err, cache_ns)
        return BackendDirectorySnapshot(
            backend_id=adapter.backend_id,
            presence=PRESENCE_UNKNOWN,
            entries=(),
            listing_source="pending_background",
        )

    if items is None:
        listing_gen = _listing_cache_generation(app.listing_cache, target, namespace=cache_ns)
        folder_gen = (
            fc.generation_for_backend(adapter.backend_id, resolved_rel)
            if fc is not None and hasattr(fc, "generation_for_backend")
            else None
        )
        try:
            with _pause_bg_for_live_browse(fc, adapter.backend_id), _track_io_for_backend(fc, adapter.backend_id):
                items = live_lsjson_with_retry(
                    rclone_client,
                    target,
                    resolved_rel,
                    retry_delay_seconds=getattr(app, "listing_retry_delay_seconds", 0.5),
                    flight_key=(adapter.fingerprint, listing_gen),
                    bypass_singleflight=force_refresh,
                    extra_args=rclone_lsjson_flags_for_adapter(adapter),
                    known_item_count=_known_listing_item_count(app.listing_cache, target, namespace=cache_ns),
                )
        except BrowserError as exc:
            if is_directory_not_found_message(exc.message):
                return BackendDirectorySnapshot(
                    backend_id=adapter.backend_id,
                    presence=PRESENCE_MISSING,
                    entries=(),
                    listing_source="rclone_not_found",
                )
            return _stale_or_error_snapshot(app, adapter, target, rel_path, exc.message, cache_ns)
        else:
            if index_db is not None:
                _, backend_kind = adapter_changes_kind(adapter)
                try:
                    index_db.replace_directory_entries(
                        adapter.backend_id,
                        adapter.fingerprint,
                        resolved_rel,
                        items,
                        case_sensitive=bool(adapter.capabilities.case_sensitive),
                        backend_kind=backend_kind,
                    )
                except Exception:
                    pass
            published = publish_listing_cache(
                app.listing_cache,
                target,
                items,
                listing_gen,
                namespace=cache_ns,
            )
            prime_fn = getattr(fc, "prime_direct_listing_for_backend", None)
            if published and callable(prime_fn):
                prime_fn(
                    adapter.backend_id,
                    resolved_rel,
                    items,
                    page_time,
                    expected_generation=folder_gen,
                )

    return BackendDirectorySnapshot(
        backend_id=adapter.backend_id,
        presence=PRESENCE_PRESENT,
        entries=tuple(parse_direct_listing_entries(items, rel_path=rel_path)),
        cached_at=time.time(),
        listing_source=source,
    )


def _legacy_status_label_from_comparison(
    row: dict[str, Any],
    *,
    active_backend_id: str,
    local_backend_id: str | None,
) -> str:
    comp = row.get("comparison") or {}
    if comp.get("ambiguous"):
        return "Ambiguous"
    if comp.get("type_conflict"):
        return "Has Diffs"
    replicas = row.get("replicas") or {}
    active_rep = replicas.get(active_backend_id) or {}
    if active_rep.get("state") in {PRESENCE_ERROR, PRESENCE_UNKNOWN}:
        return UNKNOWN_STATUS_LABEL
    if comp.get("all_equal"):
        return "Synced"
    if comp.get("known_diff"):
        if (
            local_backend_id
            and active_backend_id != local_backend_id
            and len(replicas) == 2
        ):
            local_rep = replicas.get(local_backend_id) or {}
            if active_rep.get("state") == PRESENCE_PRESENT and local_rep.get("state") == PRESENCE_MISSING:
                return "Dropbox Only"
            if active_rep.get("state") == PRESENCE_MISSING and local_rep.get("state") == PRESENCE_PRESENT:
                return "Local Only"
        return "Has Diffs"
    if not comp.get("complete"):
        return "Loading"
    return "Synced" if comp.get("all_equal") else UNKNOWN_STATUS_LABEL


def build_multi_backend_browse_snapshot(
    app: Any,
    rel_path: str,
    sort_key: str,
    direction: str,
    *,
    backend_id: str | None = None,
    active_only: bool = False,
    force_refresh: bool = False,
    page_time: float | None = None,
    queue_current_folder_metadata: bool = True,
    load_child_folder_metadata: bool = True,
    client_id: str | None = None,
    nav_seq: int | None = None,
) -> BrowseSnapshot:
    """Build a registry-driven multi-backend merged browse snapshot."""
    canonical_sort_key = sort_key if sort_key in {"name", "type", "date", "size", "status"} else "name"
    canonical_direction = direction if direction in {"asc", "desc"} else "asc"
    page_time_value = time.time() if page_time is None else page_time

    registry = app.backend_registry
    active_adapter = registry.get(backend_id) if backend_id is not None else registry.default_backend
    if not active_adapter.capabilities.readable:
        raise BrowserError(
            HTTPStatus.FORBIDDEN,
            f"Backend {active_adapter.backend_id!r} is not readable.",
        )
    active_id = active_adapter.backend_id
    local_adapter = registry.local_backend
    local_id = local_adapter.backend_id if local_adapter is not None else None
    current_target = (
        active_adapter.target(rel_path)
        if isinstance(active_adapter, RcloneBackendAdapter)
        else f"{active_id}:{rel_path}"
    )

    cache = app.folder_cache
    notify_started = time.perf_counter()
    stale_nav = False
    if cache is not None:
        is_stale_fn = getattr(cache, "is_stale_client_nav", None)
        if callable(is_stale_fn):
            stale_nav = bool(is_stale_fn(client_id, nav_seq))
        notify_fn = cache.notify_page_load
        try:
            notify_params = inspect.signature(notify_fn).parameters
        except (TypeError, ValueError):
            notify_params = {}
        notify_kwargs: dict[str, Any] = {"page_key": rel_path, "force": force_refresh}
        if "client_id" in notify_params:
            notify_kwargs["client_id"] = client_id
        if "nav_seq" in notify_params:
            notify_kwargs["nav_seq"] = nav_seq
        if "backend_id" in notify_params:
            notify_kwargs["backend_id"] = active_id
        notify_fn(page_time_value, **notify_kwargs)
        if force_refresh and not stale_nav:
            inv_backend_fn = getattr(app, "invalidate_backend_cache", None)
            if callable(inv_backend_fn):
                inv_params: dict[str, Any] = {}
                try:
                    if "invalidate_window_views" in inspect.signature(inv_backend_fn).parameters:
                        inv_params["invalidate_window_views"] = False
                except (TypeError, ValueError):
                    pass
                for adapter in registry.backends:
                    if adapter.capabilities.readable:
                        inv_backend_fn(
                            adapter.backend_id,
                            rel_path,
                            recursive=False,
                            include_ancestors=True,
                            **inv_params,
                        )
            else:
                inv_for_backend = getattr(cache, "invalidate_for_backend", None)
                if callable(inv_for_backend):
                    for adapter in registry.backends:
                        if adapter.capabilities.readable:
                            inv_for_backend(adapter.backend_id, rel_path)
                else:
                    cache.invalidate(current_target)
    notify_elapsed_ms = round((time.perf_counter() - notify_started) * 1000, 3)

    list_started = time.perf_counter()
    directory_states: dict[str, BackendDirectorySnapshot] = {}
    pending_comparison_backends: list[str] = []

    # 1. Prioritize active backend direct listing (never stalled by slow/offline inactive clouds).
    directory_states[active_id] = list_backend_directory(
        app,
        active_adapter,
        rel_path,
        force_refresh=force_refresh,
        page_time=page_time_value,
        cache_only=False,
    )

    # 2. Gather other backends: local runs fast with merged sibling reservations;
    # inactive cloud backends use cached state immediately when warm and queue
    # cold/refresh comparison work onto the globally bounded FolderCacheManager
    # worker pool instead of blocking the active HTTP browse response.
    for adapter in registry.backends:
        bid = adapter.backend_id
        if bid == active_id:
            continue
        is_inactive_cloud = not adapter.is_local
        use_cache_only = bool(is_inactive_cloud and cache is not None)
        dstate = list_backend_directory(
            app,
            adapter,
            rel_path,
            force_refresh=force_refresh,
            page_time=page_time_value,
            cache_only=use_cache_only,
        )
        directory_states[bid] = dstate
        if dstate.presence == PRESENCE_UNKNOWN and adapter.capabilities.readable and not (active_only and is_inactive_cloud):
            pending_comparison_backends.append(bid)

    active_dir_state = directory_states[active_id]
    list_elapsed_ms = round((time.perf_counter() - list_started) * 1000, 3)

    # Load already-cached child folder records per backend (zero synchronous recursion).
    folder_map_started = time.perf_counter()
    child_folder_records: dict[str, dict[str, dict[str, Any]]] = {}
    folder_cache_map: dict[str, Any] = {}
    remote_folder_count = 0
    folder_cache_hits = 0
    folder_cache_missing = 0
    folder_cache_requests = 0

    if cache is not None and load_child_folder_metadata:
        get_for_backend = getattr(cache, "get_for_backend", None)
        if callable(get_for_backend):
            for adapter in registry.backends:
                bid = adapter.backend_id
                dstate = directory_states[bid]
                if dstate.presence not in {PRESENCE_PRESENT, PRESENCE_STALE}:
                    continue
                bucket = child_folder_records.setdefault(bid, {})
                for entry in dstate.entries:
                    if not entry.get("is_dir"):
                        continue
                    cname = str(entry.get("canonical_name") or entry.get("name") or "")
                    child_rel = str(entry.get("rel_path") or child_canonical_path(rel_path, cname))
                    if bid == active_id:
                        remote_folder_count += 1
                    rec = get_for_backend(bid, child_rel)
                    if rec is not None:
                        bucket[child_rel] = rec
                        if bid == active_id:
                            folder_cache_hits += 1
                            folder_cache_map[cname] = rec
                    else:
                        if bid == active_id:
                            folder_cache_missing += 1
                            folder_cache_map[cname] = None
    folder_map_elapsed_ms = round((time.perf_counter() - folder_map_started) * 1000, 3)

    # Pure multi-backend canonical union & comparison.
    status_started = time.perf_counter()
    record_reader = getattr(cache, "get_for_backend", None) if cache is not None else None
    merged_rows = compare_folder_replicas(
        backends=tuple(adapter.config for adapter in registry.backends),
        rel_path=rel_path,
        active_backend_id=active_id,
        local_backend_id=local_id,
        directory_states=directory_states,
        child_folder_records=child_folder_records,
        record_reader=record_reader if callable(record_reader) else None,
        active_only=active_only,
    )

    local_physical_paths: dict[str, str] = {}
    if local_id is not None and local_id in directory_states:
        for loc_entry in directory_states[local_id].entries:
            phys = loc_entry.get("physical_path")
            if isinstance(phys, str) and phys:
                exact_n = str(loc_entry.get("exact_name") or loc_entry.get("name") or "")
                if exact_n:
                    local_physical_paths[exact_n] = phys

    entries: list[dict[str, Any]] = []
    for mrow in merged_rows:
        replicas = mrow["replicas"]
        active_rep = replicas.get(active_id) or {}
        local_rep = replicas.get(local_id) if local_id else None
        is_dir = bool(mrow["is_dir"])
        active_present = active_rep.get("state") in {PRESENCE_PRESENT, PRESENCE_STALE}
        local_present = bool(local_rep and local_rep.get("state") in {PRESENCE_PRESENT, PRESENCE_STALE})
        status_label = _legacy_status_label_from_comparison(
            mrow,
            active_backend_id=active_id,
            local_backend_id=local_id,
        )
        local_path_str: str | None = None
        if local_adapter is not None and local_present:
            local_exact = str(local_rep.get("exact_name") or "") if local_rep else ""
            if local_exact and local_exact in local_physical_paths:
                local_path_str = local_physical_paths[local_exact]
            else:
                try:
                    loc_src = resolve_local_source(local_adapter.root_path, mrow["path"], legacy_when_unlisted=True)
                    if isinstance(loc_src.physical_path, Path):
                        local_path_str = str(loc_src.physical_path)
                except AmbiguousPathError:
                    local_path_str = None

        row_dict: dict[str, Any] = {
            "name": mrow["name"],
            "remote_name": active_rep.get("exact_name") if active_present else None,
            "local_name": local_rep.get("exact_name") if (local_rep and local_present) else None,
            "local_path": local_path_str,
            "is_dir": is_dir,
            "remote": active_present if not active_adapter.is_local else False,
            "local": local_present,
            "ambiguous": bool(mrow["ambiguous"]),
            "type_conflict": bool(mrow["type_conflict"]),
            "remote_size": None if is_dir else (active_rep.get("size") if not active_adapter.is_local else None),
            "local_size": None if is_dir else (local_rep.get("size") if (local_rep and local_present) else None),
            "remote_mtime": active_rep.get("mtime") if not active_adapter.is_local else None,
            "local_mtime": local_rep.get("mtime") if (local_rep and local_present) else None,
            "cached_size": mrow["size"] if is_dir else None,
            "cached_mtime": mrow["mtime"] if is_dir else None,
            "display_size": mrow["size"],
            "display_mtime": mrow["mtime"],
            "status_label": status_label,
            # Phase 2 multi-backend contract fields:
            "replicas": replicas,
            "comparison": mrow["comparison"],
            "metadata_source": mrow["metadata_source"],
            "readable_in_active_view": mrow["readable_in_active_view"],
            "read_source": mrow["read_source"],
            "active_backend_id": active_id,
        }
        entries.append(row_dict)
    status_elapsed_ms = round((time.perf_counter() - status_started) * 1000, 3)

    # Queue background metadata work on demand (active backend priority 0, other readable backends priority 2).
    current_cache_started = time.perf_counter()
    current_folder_cache: dict[str, Any] | None = None
    if cache is not None and queue_current_folder_metadata and not stale_nav:
        req_for_backend = getattr(cache, "request_for_backend", None)
        consumer_fn = getattr(cache, "browse_consumer", None)
        consumer_id = (
            consumer_fn(rel_path, client_id, backend_id=active_id)
            if callable(consumer_fn)
            else f"browse:{active_id}:{rel_path}"
        )
        if callable(req_for_backend):
            for adapter in registry.backends:
                if not adapter.capabilities.readable:
                    continue
                if active_only and adapter.backend_id != active_id and not adapter.is_local:
                    continue
                dstate = directory_states[adapter.backend_id]
                if dstate.presence not in {PRESENCE_PRESENT, PRESENCE_STALE, PRESENCE_UNKNOWN}:
                    continue
                # If an inactive cloud is UNKNOWN because only a lightweight aggregate exists
                # without backing direct entries (e.g. cold restart after SQLite wipe), invalidate
                # the stale aggregate so the worker actually fetches fresh entries instead of
                # treating the aggregate as complete and stalling at Unknown forever.
                if dstate.presence == PRESENCE_UNKNOWN and not adapter.is_local:
                    get_for_backend = getattr(cache, "get_for_backend", None)
                    inv_for_backend = getattr(cache, "invalidate_for_backend", None)
                    existing_rec = get_for_backend(adapter.backend_id, rel_path) if callable(get_for_backend) else None
                    if isinstance(existing_rec, dict) and existing_rec.get("lightweight") and existing_rec.get("complete") and callable(inv_for_backend):
                        inv_for_backend(adapter.backend_id, rel_path)
                # Each backend has its own isolated worker pool, so requesting the
                # current visible folder at tier 0 ensures it runs ahead of child
                # subfolder crawls (tier 1 / tier 2) on that backend without colliding
                # with any other backend or skewing page_epoch progress counters.
                if req_for_backend(
                    adapter.backend_id,
                    rel_path,
                    page_time_value,
                    priority_tier=0,
                    consumer=consumer_id,
                    client_id=client_id,
                    nav_seq=nav_seq,
                ):
                    folder_cache_requests += 1
        get_for_backend = getattr(cache, "get_for_backend", None)
        if callable(get_for_backend):
            current_folder_cache = get_for_backend(active_id, rel_path)
    current_cache_elapsed_ms = round((time.perf_counter() - current_cache_started) * 1000, 3)

    sort_started = time.perf_counter()
    sorted_entries = sort_entries(entries, canonical_sort_key, canonical_direction)
    sort_elapsed_ms = round((time.perf_counter() - sort_started) * 1000, 3)

    backend_states_summary = {
        bid: {
            "presence": st.presence,
            "listing_source": st.listing_source,
            "stale": st.stale,
            "error": st.error,
            "cached_at": st.cached_at,
        }
        for bid, st in directory_states.items()
    }

    return BrowseSnapshot(
        rel_path=rel_path,
        sort_key=canonical_sort_key,
        direction=canonical_direction,
        force_refresh=force_refresh,
        page_time=page_time_value,
        remote_path=current_target,
        entries=sorted_entries,
        folder_cache_map=folder_cache_map,
        current_folder_cache=current_folder_cache,
        listing_source=active_dir_state.listing_source,
        remote_folder_count=remote_folder_count,
        folder_cache_hits=folder_cache_hits,
        folder_cache_missing=folder_cache_missing,
        folder_cache_requests=folder_cache_requests,
        timings_ms={
            "notify": notify_elapsed_ms,
            "list": list_elapsed_ms,
            "current_cache": current_cache_elapsed_ms,
            "folder_map": folder_map_elapsed_ms,
            "status": status_elapsed_ms,
            "sort": sort_elapsed_ms,
        },
        remote_error=active_dir_state.error,
        listing_stale=active_dir_state.stale,
        stale_cached_at=active_dir_state.cached_at if active_dir_state.stale else None,
        active_backend_id=active_id,
        active_only=active_only,
        backend_states=backend_states_summary,
        pending_comparison_backends=tuple(pending_comparison_backends),
        multi_backend=True,
    )


def _folder_replica_dict(
    adapter: BaseBackendAdapter,
    *,
    state: str,
    status: str,
    is_dir: bool | None = None,
    complete: bool = False,
    subtree_digest: str | None = None,
    error: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "backend_id": adapter.backend_id,
        "label": adapter.label,
        "short_label": adapter.short_label,
        "state": state,
        "status": status,
        "is_dir": is_dir,
        "complete": complete,
        "partial": False,
        "size": None,
        "recursive_size": None,
        "file_count": None,
        "newest_mtime": None,
        "subtree_digest": subtree_digest,
        "error": error,
        "reason": reason,
    }


def _known_missing_from_cached_parent(
    app: Any,
    cache: Any,
    adapter: BaseBackendAdapter,
    rel_path: str,
    *,
    parent_rec_cache: dict[tuple[str, str], dict[str, Any] | None] | None = None,
    parent_listing_cache: dict[tuple[str, str], list[dict[str, Any]] | None] | None = None,
) -> bool:
    """Return True when an already-cached parent directory listing on ``adapter``
    proves ``rel_path`` does not exist on that backend (zero network I/O)."""
    if not rel_path:
        return False
    bid = adapter.backend_id
    parent_rel = parent_canonical_path(rel_path)
    child_name = canonical_basename(rel_path)
    if not child_name:
        return False
    child_key = filename_compare_key(child_name)

    parent_key = (bid, parent_rel)
    if parent_rec_cache is not None and parent_key in parent_rec_cache:
        parent_data = parent_rec_cache[parent_key]
    else:
        parent_data = cache.get_for_backend(bid, parent_rel) if cache is not None else None
        if parent_rec_cache is not None:
            parent_rec_cache[parent_key] = parent_data if isinstance(parent_data, dict) else None
    if isinstance(parent_data, dict):
        p_pres = str(parent_data.get("presence") or PRESENCE_PRESENT)
        if p_pres == PRESENCE_MISSING:
            return True
        if p_pres == PRESENCE_PRESENT:
            norm_entries = parent_data.get("normalized_entries")
            if isinstance(norm_entries, list):
                for entry in norm_entries:
                    if not isinstance(entry, dict):
                        continue
                    ename = str(entry.get("canonical_name") or entry.get("exact_name") or entry.get("name") or "")
                    if ename == child_name or filename_compare_key(ename) == child_key:
                        return False
                    if adapter.is_local and dropbox_local_name_equal(child_name, ename):
                        return False
                return True

    if isinstance(adapter, RcloneBackendAdapter) and getattr(app, "listing_cache", None) is not None:
        if parent_listing_cache is not None and parent_key in parent_listing_cache:
            items = parent_listing_cache[parent_key]
        else:
            try:
                items = _get_namespaced_listing_cache(
                    app.listing_cache,
                    adapter.target(parent_rel),
                    namespace=adapter.cache_namespace,
                    allow_legacy_fallback=False,
                )
            except Exception:
                items = None
            if parent_listing_cache is not None:
                parent_listing_cache[parent_key] = items if isinstance(items, list) else None
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                ename = str(item.get("Name") or item.get("Path") or "")
                if ename == child_name or filename_compare_key(ename) == child_key:
                    return False
            return True
    return False


def _resolve_local_cached_rel_path(
    cache: Any,
    registry: Any,
    local_bid: str,
    active_id: str,
    rel_path: str,
    *,
    parent_rec_cache: dict[tuple[str, str], dict[str, Any] | None] | None = None,
    local_parent_memo: dict[tuple[str, str], Any] | None = None,
) -> tuple[str | None, bool]:
    """Resolve a cloud canonical folder path to a Windows-compat local cached folder path."""
    parent_rel = parent_canonical_path(rel_path)
    child_name = canonical_basename(rel_path)
    if not child_name or cache is None:
        return None, False

    def _get_parent(bid: str) -> dict[str, Any] | None:
        key = (bid, parent_rel)
        if parent_rec_cache is not None and key in parent_rec_cache:
            return parent_rec_cache[key]
        rec = cache.get_for_backend(bid, parent_rel)
        result = rec if isinstance(rec, dict) else None
        if parent_rec_cache is not None:
            parent_rec_cache[key] = result
        return result

    memo_key = (local_bid, parent_rel)
    cached_parent_info = local_parent_memo.get(memo_key) if local_parent_memo is not None else None
    if cached_parent_info is None:
        local_parent = _get_parent(local_bid)
        if local_parent is None or str(local_parent.get("presence") or PRESENCE_PRESENT) != PRESENCE_PRESENT:
            if local_parent_memo is not None:
                local_parent_memo[memo_key] = False
            return None, False
        norm_entries = local_parent.get("normalized_entries")
        if not isinstance(norm_entries, list) or not norm_entries:
            if local_parent_memo is not None:
                local_parent_memo[memo_key] = False
            return None, False
        local_by_name: dict[str, dict[str, Any]] = {}
        for entry in norm_entries:
            if not isinstance(entry, dict):
                continue
            ename = str(entry.get("canonical_name") or entry.get("exact_name") or entry.get("name") or "")
            if ename:
                local_by_name[ename] = entry
        if not local_by_name:
            if local_parent_memo is not None:
                local_parent_memo[memo_key] = False
            return None, False

        remote_names: list[str] = []
        seen_remote: set[str] = set()
        # Include cached sibling names from the active/cloud backends so exact siblings reserve their local matches.
        candidate_cloud_ids = [active_id] + [
            a.backend_id for a in registry.backends if not a.is_local and a.backend_id != active_id
        ]
        for cbid in candidate_cloud_ids:
            if cbid == local_bid:
                continue
            c_parent = _get_parent(cbid)
            if c_parent is not None and str(c_parent.get("presence") or PRESENCE_PRESENT) == PRESENCE_PRESENT:
                c_entries = c_parent.get("normalized_entries")
                if isinstance(c_entries, list):
                    for ce in c_entries:
                        if not isinstance(ce, dict):
                            continue
                        cname = str(ce.get("canonical_name") or ce.get("exact_name") or ce.get("name") or "")
                        if cname and cname not in seen_remote:
                            seen_remote.add(cname)
                            remote_names.append(cname)
                    if remote_names:
                        break
        base_pairing = match_sibling_names(remote_names, local_by_name) if remote_names else None
        cached_parent_info = (local_by_name, remote_names, seen_remote, base_pairing)
        if local_parent_memo is not None:
            local_parent_memo[memo_key] = cached_parent_info
    elif cached_parent_info is False:
        return None, False

    local_by_name, remote_names, seen_remote, base_pairing = cached_parent_info
    if child_name in seen_remote and base_pairing is not None:
        pairing = base_pairing
    else:
        pairing = match_sibling_names(remote_names + [child_name], local_by_name)
    ambiguous_remote = {n for conflict in pairing.ambiguous for n in conflict.remote_names}
    if child_name in ambiguous_remote:
        return None, True
    matched_local_name = pairing.matched_names().get(child_name)
    if matched_local_name is not None:
        entry = local_by_name[matched_local_name]
        resolved_rel = str(entry.get("rel_path") or child_canonical_path(parent_rel, matched_local_name))
        return resolved_rel, False
    return None, False


def poll_folder_info_for_backend(
    app: Any,
    rel_paths: list[str],
    *,
    current_rel: str | None = None,
    backend_id: str | None = None,
    active_only: bool = False,
    client_id: str | None = None,
    nav_seq: int | None = None,
) -> dict[str, Any]:
    """Backend-aware /folder-info polling across all registered backends."""
    registry = app.backend_registry
    active_adapter = registry.get(backend_id) if backend_id is not None else registry.default_backend
    if not active_adapter.capabilities.readable:
        raise BrowserError(
            HTTPStatus.FORBIDDEN,
            f"Backend {active_adapter.backend_id!r} is not readable.",
        )
    active_id = active_adapter.backend_id
    cache = app.folder_cache
    stale_nav = False
    browse_consumer: str | None = None
    request_page_time = time.time()

    if cache is not None:
        is_stale_fn = getattr(cache, "is_stale_client_nav", None)
        if callable(is_stale_fn):
            stale_nav = bool(is_stale_fn(client_id, nav_seq))
        if not stale_nav:
            touch_fn = getattr(cache, "touch_browse_client", None)
            if callable(touch_fn):
                touch_fn(client_id, current_rel, backend_id=active_id)
        if current_rel is not None:
            consumer_fn = getattr(cache, "browse_consumer", None)
            browse_consumer = (
                consumer_fn(current_rel, client_id, backend_id=active_id)
                if callable(consumer_fn)
                else f"browse:{active_id}:{current_rel}"
            )
            if hasattr(cache, "page_epoch_for"):
                try:
                    request_page_time = cache.page_epoch_for(current_rel, client_id=client_id, backend_id=active_id)
                except TypeError:
                    request_page_time = cache.page_epoch_for(current_rel)

    results: dict[str, Any] = {}
    requested_count = 0
    parent_rec_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
    parent_listing_cache: dict[tuple[str, str], list[dict[str, Any]] | None] = {}
    local_parent_memo: dict[tuple[str, str], Any] = {}

    for rel_path in rel_paths:
        if cache is None:
            results[rel_path] = {"status": "unavailable", "complete": False, "backend_id": active_id}
            continue

        replicas: dict[str, dict[str, Any]] = {}
        active_data_snapshot: dict[str, Any] = {}
        pending_backends: list[str] = []
        direct_pending_backends: list[str] = []
        complete_backends: list[str] = []
        error_backends: list[str] = []
        missing_backends: list[str] = []
        unsupported_backends: list[str] = []

        for adapter in registry.backends:
            bid = adapter.backend_id
            if not adapter.capabilities.readable:
                unsupported_backends.append(bid)
                replicas[bid] = _folder_replica_dict(
                    adapter,
                    state=PRESENCE_UNSUPPORTED,
                    status="unsupported",
                    reason="backend_not_readable",
                )
                continue

            lookup_rel = rel_path
            get_status_rec = getattr(cache, "get_status_and_record_for_backend", None)
            if callable(get_status_rec):
                st, data = get_status_rec(bid, lookup_rel)
            else:
                st = cache.status_for_backend(bid, lookup_rel)
                data = cache.get_for_backend(bid, lookup_rel)
            if adapter.is_local and data is None:
                mapped_rel, is_local_ambig = _resolve_local_cached_rel_path(
                    cache,
                    registry,
                    bid,
                    active_id,
                    rel_path,
                    parent_rec_cache=parent_rec_cache,
                    local_parent_memo=local_parent_memo,
                )
                if is_local_ambig:
                    replicas[bid] = _folder_replica_dict(
                        adapter,
                        state=PRESENCE_AMBIGUOUS,
                        status="ambiguous",
                        is_dir=True,
                        reason="ambiguous_name_collision",
                    )
                    continue
                if mapped_rel is not None:
                    lookup_rel = mapped_rel
                    if callable(get_status_rec):
                        st, data = get_status_rec(bid, lookup_rel)
                    else:
                        st = cache.status_for_backend(bid, lookup_rel)
                        data = cache.get_for_backend(bid, lookup_rel)
            if bid == active_id:
                active_data_snapshot = data or {}
            if data is not None and st in ("complete", "partial"):
                pres = str(data.get("presence") or PRESENCE_PRESENT)
                has_ambig = bool(data.get("has_internal_ambiguity", False))
                digest = data.get("subtree_digest")
                raw_comp = bool(data.get("complete", st == "complete"))
                # Never claim complete equality/evidence for unknown-size, ambiguous,
                # error, or unsupported subtrees (where subtree_digest is None).
                is_comp = bool(
                    raw_comp
                    and not has_ambig
                    and (
                        pres == PRESENCE_MISSING
                        or (pres == PRESENCE_PRESENT and bool(digest))
                    )
                )
                if pres == PRESENCE_ERROR:
                    error_backends.append(bid)
                elif pres == PRESENCE_MISSING:
                    missing_backends.append(bid)
                    if is_comp:
                        complete_backends.append(bid)
                elif pres == PRESENCE_UNSUPPORTED:
                    unsupported_backends.append(bid)
                elif pres == PRESENCE_AMBIGUOUS or has_ambig:
                    pres = PRESENCE_AMBIGUOUS
                elif is_comp:
                    complete_backends.append(bid)
                elif raw_comp and st == "complete" and pres == PRESENCE_PRESENT and not digest:
                    pres = PRESENCE_UNSUPPORTED
                    unsupported_backends.append(bid)
                else:
                    pending_backends.append(bid)
                replicas[bid] = {
                    "backend_id": bid,
                    "label": adapter.label,
                    "short_label": adapter.short_label,
                    "state": pres,
                    "status": st,
                    "is_dir": True if pres != PRESENCE_MISSING else None,
                    "complete": is_comp,
                    "partial": (st == "partial"),
                    "size": data.get("size"),
                    "recursive_size": None if pres == PRESENCE_MISSING else data.get("size"),
                    "file_count": None if pres == PRESENCE_MISSING else data.get("file_count"),
                    "newest_mtime": None if pres == PRESENCE_MISSING else data.get("newest_mtime"),
                    "subtree_digest": digest,
                    "has_compat_names": bool(data.get("has_compat_names", False)),
                    "has_internal_ambiguity": has_ambig,
                    "error": data.get("last_error"),
                    "reason": (
                        "ambiguous_folder"
                        if pres == PRESENCE_AMBIGUOUS
                        else (
                            (data.get("last_error") or "non_comparable_subtree")
                            if pres == PRESENCE_UNSUPPORTED
                            else (data.get("last_error") if pres == PRESENCE_ERROR else None)
                        )
                    ),
                    "_entry_rel": lookup_rel,
                }
                if st == "partial" and not stale_nav and not (active_only and bid != active_id and not adapter.is_local):
                    is_current_folder = (current_rel is not None and rel_path == current_rel)
                    tier = 0 if is_current_folder else (1 if bid == active_id else 2)
                    if cache.request_for_backend(
                        bid,
                        lookup_rel,
                        request_page_time,
                        priority_tier=tier,
                        consumer=browse_consumer,
                        client_id=client_id,
                        nav_seq=nav_seq,
                    ):
                        requested_count += 1
            else:
                rec_pres_fn = getattr(cache, "record_presence_for_backend", None)
                rec_pres, rec_err, in_cooldown = (
                    rec_pres_fn(bid, lookup_rel) if callable(rec_pres_fn) else (PRESENCE_UNKNOWN, None, False)
                )
                if rec_pres == PRESENCE_ERROR and in_cooldown:
                    error_backends.append(bid)
                    replicas[bid] = _folder_replica_dict(
                        adapter,
                        state=PRESENCE_ERROR,
                        status="error",
                        is_dir=True,
                        error=rec_err,
                        reason=rec_err or "folder_listing_failed",
                    )
                    continue
                if _known_missing_from_cached_parent(
                    app,
                    cache,
                    adapter,
                    rel_path,
                    parent_rec_cache=parent_rec_cache,
                    parent_listing_cache=parent_listing_cache,
                ):
                    missing_backends.append(bid)
                    complete_backends.append(bid)
                    replicas[bid] = _folder_replica_dict(
                        adapter,
                        state=PRESENCE_MISSING,
                        status="complete",
                        complete=True,
                        subtree_digest="missing",
                    )
                    continue
                if active_only and bid != active_id and not adapter.is_local:
                    replicas[bid] = _folder_replica_dict(
                        adapter,
                        state=PRESENCE_UNKNOWN,
                        status="unknown",
                    )
                    continue
                pending_backends.append(bid)
                direct_pending_backends.append(bid)
                if not stale_nav:
                    is_current_folder = (current_rel is not None and rel_path == current_rel)
                    # For child subfolders on an inactive backend, wait until the current
                    # parent folder itself has been listed on that backend before fanning out
                    # hundreds of blind child lsjson requests (most of which may not exist).
                    parent_not_listed_yet = False
                    if (
                        not is_current_folder
                        and current_rel is not None
                        and bid != active_id
                        and not adapter.is_local
                    ):
                        cur_key = (bid, current_rel)
                        if cur_key not in parent_rec_cache:
                            cur_rec = cache.get_for_backend(bid, current_rel)
                            parent_rec_cache[cur_key] = cur_rec if isinstance(cur_rec, dict) else None
                        parent_not_listed_yet = parent_rec_cache[cur_key] is None
                    if parent_not_listed_yet:
                        if cache.request_for_backend(
                            bid,
                            current_rel,
                            request_page_time,
                            priority_tier=0,
                            consumer=browse_consumer,
                            client_id=client_id,
                            nav_seq=nav_seq,
                        ):
                            requested_count += 1
                    else:
                        tier = 0 if is_current_folder else (1 if bid == active_id else 2)
                        if cache.request_for_backend(
                            bid,
                            lookup_rel,
                            request_page_time,
                            priority_tier=tier,
                            consumer=browse_consumer,
                            client_id=client_id,
                            nav_seq=nav_seq,
                        ):
                            requested_count += 1
                replicas[bid] = _folder_replica_dict(
                    adapter,
                    state=PRESENCE_UNKNOWN,
                    status="calculating",
                    is_dir=True,
                )

        # Assign recursive equality groups using the SAME shared helper as browse
        # (exact digest + local-only compatibility matching, no false equality for
        # unknown-size, ambiguous, or unsupported subtrees).
        local_adapter = registry.local_backend
        local_id = local_adapter.backend_id if local_adapter is not None else None
        equality_groups = assign_recursive_equality_groups(
            backends=tuple(adapter.config for adapter in registry.backends),
            rel_path=rel_path,
            replicas=replicas,
            local_backend_id=local_id,
            record_reader=cache.get_for_backend,
        )
        for rep in replicas.values():
            rep.pop("_entry_rel", None)
        ambiguous_backends = [bid for bid, rep in replicas.items() if rep.get("state") == PRESENCE_AMBIGUOUS]
        stale_backends = [bid for bid, rep in replicas.items() if rep.get("state") == PRESENCE_STALE]
        present_backends = [bid for bid, rep in replicas.items() if rep.get("state") == PRESENCE_PRESENT]
        unknown_backends = [bid for bid, rep in replicas.items() if rep.get("state") == PRESENCE_UNKNOWN]

        active_rep = replicas[active_id]
        active_missing = active_rep.get("state") == PRESENCE_MISSING
        sz = None if active_missing else active_rep.get("size")
        fc = None if active_missing else active_rep.get("file_count")
        mtime = None if active_missing else active_rep.get("newest_mtime")
        active_data = active_data_snapshot
        all_complete = (
            not pending_backends
            and not unknown_backends
            and not error_backends
            and not ambiguous_backends
            and not unsupported_backends
            and not stale_backends
        )
        active_metadata_complete = active_id not in pending_backends
        all_equal = bool(
            all_complete
            and not missing_backends
            and len(equality_groups) == 1
            and len(next(iter(equality_groups.values()))) == len(registry.backends)
        )
        known_diff = bool(
            len(equality_groups) > 1
            or (bool(missing_backends) and bool(present_backends))
        )
        has_partial = bool(any(r.get("partial") for r in replicas.values()))
        comparison_payload = {
            "policy": COMPARISON_POLICY,
            "content_identity": False,
            "complete": all_complete,
            "partial": has_partial,
            "all_equal": all_equal,
            "known_diff": known_diff,
            "type_conflict": False,
            "ambiguous": bool(ambiguous_backends),
            "equality_groups": equality_groups,
            "pending_backends": pending_backends,
            "direct_pending_backends": direct_pending_backends,
            "complete_backends": complete_backends,
            "error_backends": error_backends,
            "missing_backends": missing_backends,
            "unsupported_backends": unsupported_backends,
            "ambiguous_backends": ambiguous_backends,
            "stale_backends": stale_backends,
        }
        row_status_label = _legacy_status_label_from_comparison(
            {"replicas": replicas, "comparison": comparison_payload},
            active_backend_id=active_id,
            local_backend_id=local_id,
        )
        overall_status = (
            "complete"
            if all_complete
            else ("partial" if (complete_backends or any(r["status"] == "partial" for r in replicas.values())) else "calculating")
        )
        results[rel_path] = {
            "status": overall_status,
            "complete": all_complete,
            "backend_id": active_id,
            "active_status": active_rep["status"],
            "active_complete": active_rep["complete"],
            "active_metadata_complete": active_metadata_complete,
            "status_label": row_status_label,
            "status_class": status_class(row_status_label),
            "diff_status": active_data.get("diff_status"),
            "diff_complete": bool(active_data.get("diff_complete", all_complete)),
            "first_diff_path": active_data.get("first_diff_path"),
            "file_statuses": active_data.get("file_statuses", {}),
            "size_display": "—" if active_missing else (human_size(sz) if sz is not None else "—"),
            "size_sort_value": 0 if active_missing else (sz or 0),
            "count_display": "" if active_missing else (f"{fc:,} files" if fc is not None else ""),
            "date_display": "—" if active_missing else display_date(mtime),
            "date_sort_value": 0 if active_missing else (mtime or 0),
            "replicas": replicas,
            "comparison": comparison_payload,
        }

    return {
        "results": results,
        "backend_id": active_id,
        "requested_count": requested_count,
        "stale_nav": stale_nav,
    }
