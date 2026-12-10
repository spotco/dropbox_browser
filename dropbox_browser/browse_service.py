"""Browse snapshot construction, pure row comparison/sorting, and common listing/identity helpers."""
from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
import inspect
from pathlib import Path
import time
from typing import Any

from . import workertrace
from .errors import BrowserError
from .formatting import file_type, parse_rclone_time
from .ignored import is_ignored_name
from .namekeys import filename_compare_key
from .paths import (
    AmbiguousPathError,
    MissingPathError,
    PhysicalSource,
    ResolutionStatus,
    UnsupportedPathError,
    canonical_path,
    child_canonical_path,
    logical_segments,
    remote_target,
)
from .rclone import is_directory_not_found_message
from .windows_names import (
    decode_rclone_literal_escapes,
    match_sibling_names,
    resolve_local_source,
)

# Listing sources for which the Dropbox side is unknown (live listing failed and
# no previous listing was available). Rows are local-only and every status is
# reported as UNKNOWN_STATUS_LABEL rather than "Local Only".
REMOTE_UNKNOWN_LISTING_SOURCES = frozenset({"local_only_after_remote_error"})
UNKNOWN_STATUS_LABEL = "Unknown"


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
        if name and "/" not in name and (include_ignored or not is_ignored_name(name)):
            siblings.setdefault(name, []).append(item)
    return siblings


def representable_local_path(local_root: Path | None, rel_path: str) -> Path | None:
    """Return a local path for a canonical relative path.

    Exact, compatibility, and missing native paths are returned. Unsupported
    paths return ``None``. Ambiguous siblings raise ``AmbiguousPathError``.
    """
    if local_root is None:
        return None
    source = resolve_local_source(local_root, rel_path)
    if source.status == ResolutionStatus.UNSUPPORTED or not isinstance(source.physical_path, Path):
        return None
    return source.physical_path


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
        if sort_key == "type":
            primary = file_type(row["name"], row["is_dir"])
        elif sort_key == "date":
            if row["is_dir"] and row.get("cached_mtime") is not None:
                primary = row.get("cached_mtime") or 0
            else:
                primary = max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0)
        elif sort_key == "size":
            if row["is_dir"]:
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
) -> str:
    if row.get("ambiguous"):
        return "Ambiguous"
    status = "Both" if row["remote"] and row["local"] else "Dropbox Only" if row["remote"] else "Local Only"
    if not has_local_root:
        return status

    name = row["name"]
    if row["is_dir"]:
        if not row["remote"]:
            return "Local Only"
        if not row["local"]:
            return "Dropbox Only"
        cached = (folder_cache_map or {}).get(name)
        if cached is not None and cached.get("diff_complete"):
            return diff_label(cached.get("diff_status"))
        return "Loading"

    if not row["remote"]:
        return "Local Only"
    if not row["local"]:
        return "Dropbox Only"
    file_status = ((current_folder_cache or {}).get("file_statuses") or {}).get(name, {})
    return diff_label(file_status.get("diff_status"))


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


def call_rclone_lsjson(
    rclone: Any,
    remote: str,
    *,
    flight_key: Any | None = None,
    bypass_singleflight: bool = False,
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
    return lsjson_fn(remote, **kwargs)


def live_lsjson_with_retry(
    rclone: Any,
    remote: str,
    rel_path: str,
    *,
    retry_delay_seconds: float,
    flight_key: Any | None = None,
    bypass_singleflight: bool = False,
) -> list[dict[str, Any]]:
    """Foreground lsjson with one retry for transient/throttle failures."""
    attempts = 2
    for attempt in range(1, attempts + 1):
        try:
            items = call_rclone_lsjson(
                rclone,
                remote,
                flight_key=flight_key,
                bypass_singleflight=bypass_singleflight,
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
) -> bool:
    if listing_cache is None:
        return True
    if expected_generation is not None and hasattr(listing_cache, "generation"):
        return bool(listing_cache.set(remote, items, expected_generation=expected_generation))
    listing_cache.set(remote, items)
    return True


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
    if app.listing_cache and not force_refresh:
        remote_items = app.listing_cache.get(remote)
        if remote_items is not None:
            source = "listing_cache"
    if remote_items is None and app.folder_cache and not force_refresh:
        get_direct_listing = getattr(app.folder_cache, "get_direct_listing", None)
        if get_direct_listing is not None:
            remote_items = get_direct_listing(remote)
            if remote_items is not None:
                source = "folder_cache_direct"
    if remote_items is None:
        listing_gen = (
            app.listing_cache.generation(remote)
            if app.listing_cache is not None and hasattr(app.listing_cache, "generation")
            else None
        )
        folder_gen = (
            app.folder_cache.generation(remote)
            if app.folder_cache is not None and hasattr(app.folder_cache, "generation")
            else None
        )
        try:
            remote_items = live_lsjson_with_retry(
                app.rclone,
                remote,
                rel_path,
                retry_delay_seconds=getattr(app, "listing_retry_delay_seconds", 0.5),
                flight_key=listing_gen,
                bypass_singleflight=force_refresh,
            )
        except BrowserError as exc:
            local_available = bool(local_folder and local_folder.exists() and local_folder.is_dir())
            if is_directory_not_found_message(exc.message):
                if not local_available:
                    raise
                remote_items = []
                source = "local_only_remote_missing"
            else:
                get_last_good = getattr(app.listing_cache, "get_last_good", None)
                last_good = get_last_good(remote) if get_last_good is not None else None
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
            published = publish_listing_cache(app.listing_cache, remote, remote_items, listing_gen)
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
    if cache and app.local_root:
        current_folder_cache = cache.get(current_remote)
        live_file_statuses = file_statuses_for_entries(entries, has_local_root=bool(app.local_root))
        if current_folder_cache is None:
            current_folder_cache = {"file_statuses": live_file_statuses}
        else:
            current_folder_cache = dict(current_folder_cache)
            current_folder_cache["file_statuses"] = live_file_statuses
        if queue_current_folder_metadata and not stale_nav and (
            current_folder_cache is None or not current_folder_cache.get("complete")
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
