"""Server-side SQLite-backed windowed browsing for huge folders (> 5,000 rows).

Normal folders (<= WINDOWED_BROWSE_ROW_THRESHOLD) continue to return the
existing full compact-v2 payload unchanged. Huge folders materialize their
merged/compared rows once per source signature into IndexDB's
``browse_window_views`` / ``browse_window_rows`` tables and serve all
subsequent scroll, sort, filter, and reveal requests via O(log N) covering
SQLite indexes in <20 ms with ~10-30 KB wire payloads.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import os
import stat
import threading
import time
from typing import Any

from . import workertrace
from .backends import RcloneBackendAdapter
from .browse_service import BrowseSnapshot, file_statuses_for_entries, local_directory, sort_entries, status_label_for_entry
from .formatting import file_type, parse_rclone_time
from .listing_response_cache import _folder_cache_file_stat, _local_directory_signature, get_listing_response_cache
from .namekeys import filename_compare_key
from .paths import AmbiguousPathError, ResolutionStatus, child_canonical_path, logical_segments, remote_target
from .windows_names import decode_rclone_literal_escapes, resolve_local_source

WINDOWED_BROWSE_ROW_THRESHOLD = 5000
DEFAULT_WINDOW_LIMIT = 200
MAX_WINDOW_LIMIT = 1000
_LOCAL_SIG_MEMO_MIN_ENTRIES = 2000
_LOCAL_SIG_MEMO_TTL_SECONDS = 2.0


@dataclass
class BrowseWindowQuery:
    offset: int = 0
    limit: int = DEFAULT_WINDOW_LIMIT
    explicit_offset: bool = False
    explicit_limit: bool = False
    query: str = ""
    kind: str = "all"
    status: str = "all"
    file_type: str = "all"
    reveal: str = ""

    @property
    def has_window_params(self) -> bool:
        return bool(
            self.explicit_offset
            or self.explicit_limit
            or self.query
            or self.kind != "all"
            or self.status != "all"
            or self.file_type != "all"
        )


@dataclass
class BrowseWindowResult:
    windowed: bool
    snapshot: BrowseSnapshot
    window_meta: dict[str, Any] | None = None
    view_cache_hit: bool = False


def windowed_browse_threshold(app: Any) -> int:
    raw = getattr(app, "windowed_browse_threshold", WINDOWED_BROWSE_ROW_THRESHOLD)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return WINDOWED_BROWSE_ROW_THRESHOLD
    return max(0, val)


def build_window_view_key(rel_path: str, active_backend_id: str, active_only: bool) -> str:
    return json.dumps([str(active_backend_id or ""), bool(active_only), str(rel_path or "")], separators=(",", ":"))


def _local_sig_memo_store(app: Any) -> tuple[threading.Lock, dict[str, tuple[int, int, object, float]]]:
    lock = getattr(app, "_window_local_sig_lock", None)
    memo = getattr(app, "_window_local_sig_memo", None)
    if lock is None or memo is None:
        lock = threading.Lock()
        memo = {}
        try:
            setattr(app, "_window_local_sig_lock", lock)
            setattr(app, "_window_local_sig_memo", memo)
        except Exception:
            pass
    return lock, memo


def invalidate_local_dir_sig_cache(app: Any, rel_path: str | None = None) -> None:
    lock = getattr(app, "_window_local_sig_lock", None)
    memo = getattr(app, "_window_local_sig_memo", None)
    if lock is None or memo is None:
        return
    with lock:
        if rel_path is None:
            memo.clear()
        else:
            memo.pop(rel_path, None)


def _fast_local_dir_signature(
    app: Any,
    local_root: Any,
    rel_path: str,
    *,
    force_scan: bool = False,
) -> tuple[object, bool]:
    if local_root is None:
        return ("no_root", False)
    if rel_path:
        try:
            candidate = local_root.joinpath(*logical_segments(rel_path))
        except Exception:
            return ("invalid", False)
    else:
        candidate = local_root
    try:
        st = candidate.stat()
    except OSError:
        return ("missing", False)
    if not stat.S_ISDIR(st.st_mode):
        return ("not_dir", False)

    now = time.monotonic()
    lock, memo = _local_sig_memo_store(app)
    if not force_scan:
        with lock:
            cached = memo.get(rel_path)
            if cached is not None:
                cached_mtime_ns, cached_count, cached_res, cached_at = cached
                if (
                    cached_mtime_ns == st.st_mtime_ns
                    and cached_count >= _LOCAL_SIG_MEMO_MIN_ENTRIES
                    and (now - cached_at) <= _LOCAL_SIG_MEMO_TTL_SECONDS
                ):
                    return cached_res  # type: ignore[return-value]

    res = _local_directory_signature(local_root, rel_path)
    if res is None:
        return ("err", False)
    sig_val, has_dirs = res
    entry_count = 0
    if isinstance(sig_val, tuple) and len(sig_val) >= 2 and isinstance(sig_val[1], int):
        entry_count = sig_val[1]
    if entry_count >= _LOCAL_SIG_MEMO_MIN_ENTRIES:
        with lock:
            memo[rel_path] = (st.st_mtime_ns, entry_count, res, now)
            if len(memo) > 32:
                memo.pop(next(iter(memo)), None)
    return res


def compute_window_source_signature(
    app: Any,
    rel_path: str,
    active_adapter: Any,
    *,
    active_only: bool,
    has_subfolders_hint: bool = False,
    force_local_scan: bool = False,
) -> str:
    """Compute a fast deterministic signature of all inputs to a folder's materialized view."""
    index_db = getattr(app, "index_db", None)
    listing_cache = getattr(app, "listing_cache", None)
    folder_cache = getattr(app, "folder_cache", None)
    get_lsig = getattr(listing_cache, "get_cache_signature", None) if listing_cache is not None else None
    fc_sig_fn = getattr(folder_cache, "record_signature_for_backend", None) if folder_cache is not None else None

    folder_rev = index_db.folder_revision(rel_path) if index_db is not None else (0, 0)
    backend_sigs: list[object] = []
    any_subfolders = bool(has_subfolders_hint)

    for adapter in app.backend_registry.backends:
        caps = adapter.capabilities
        if not caps.readable:
            backend_sigs.append((adapter.backend_id, adapter.fingerprint, "unreadable"))
            continue
        if adapter.is_local:
            local_sig, local_has_dirs = _fast_local_dir_signature(
                app,
                adapter.root_path,
                rel_path,
                force_scan=force_local_scan,
            )
            if local_has_dirs:
                any_subfolders = True
            backend_sigs.append((adapter.backend_id, adapter.fingerprint, local_sig))
        else:
            target = adapter.target(rel_path)
            lsig: object = None
            if callable(get_lsig):
                try:
                    lsig = get_lsig(target, namespace=adapter.cache_namespace)
                except Exception:
                    lsig = None
            if isinstance(lsig, tuple) and len(lsig) >= 4 and lsig[3]:
                any_subfolders = True
            fc_sig: object = None
            adapter_indexed = False
            if index_db is not None and isinstance(adapter, RcloneBackendAdapter):
                try:
                    adapter_indexed, scope_kind, _ = index_db.has_indexed_scope(
                        adapter.backend_id,
                        adapter.fingerprint,
                        rel_path,
                        case_sensitive=bool(adapter.capabilities.case_sensitive),
                    )
                    adapter_indexed = bool(adapter_indexed and scope_kind in {"root", "folder"})
                except Exception:
                    adapter_indexed = False
            if folder_cache is not None and not adapter_indexed:
                if callable(fc_sig_fn):
                    try:
                        fc_sig = fc_sig_fn(adapter.backend_id, rel_path)
                    except Exception:
                        fc_sig = _folder_cache_file_stat(folder_cache, adapter.backend_id, rel_path)
                else:
                    fc_sig = _folder_cache_file_stat(folder_cache, adapter.backend_id, rel_path)
            backend_sigs.append((adapter.backend_id, adapter.fingerprint, lsig if not adapter_indexed else None, fc_sig))

    child_fc_rev: int | None = None
    if any_subfolders and folder_cache is not None:
        try:
            child_fc_rev = int(folder_cache.revision)
        except Exception:
            child_fc_rev = None

    sig_payload = (
        rel_path,
        active_adapter.backend_id,
        bool(active_only),
        bool(app.local_root is not None),
        folder_rev,
        child_fc_rev,
        tuple(backend_sigs),
    )
    return hashlib.blake2b(repr(sig_payload).encode("utf-8", "surrogateescape"), digest_size=16).hexdigest()


def _trigger_background_delta_if_indexed(app: Any, active_adapter: Any, rel_path: str) -> None:
    index_db = getattr(app, "index_db", None)
    index_sync = getattr(app, "index_sync", None)
    if index_db is None or index_sync is None or not isinstance(active_adapter, RcloneBackendAdapter):
        return
    if not index_sync.is_supported(active_adapter):
        return
    try:
        indexed, scope_kind, _ = index_db.has_indexed_scope(
            active_adapter.backend_id,
            active_adapter.fingerprint,
            rel_path,
            case_sensitive=bool(active_adapter.capabilities.case_sensitive),
        )
        if indexed and scope_kind in {"root", "folder"}:
            index_sync.trigger_background_poll(
                active_adapter,
                scope=scope_kind,
                scope_path="" if scope_kind == "root" else rel_path,
            )
    except Exception:
        pass


def _overlay_live_window_file_statuses(
    app: Any,
    rel_path: str,
    entries: list[dict[str, Any]],
    *,
    multi_backend: bool,
) -> dict[str, Any] | None:
    """Build a bounded window-only current_folder_cache overlay for legacy local-comparison rows."""
    if multi_backend or not getattr(app, "local_root", None):
        return None
    fc = getattr(app, "folder_cache", None)
    cached_statuses: dict[str, Any] = {}
    if fc is not None and getattr(app, "remote", None):
        try:
            rec = fc.get(remote_target(app.remote, rel_path))
            if isinstance(rec, dict) and isinstance(rec.get("file_statuses"), dict):
                cached_statuses = rec["file_statuses"]
        except Exception:
            cached_statuses = {}
    live_statuses = file_statuses_for_entries(entries, has_local_root=True)
    merged: dict[str, Any] = {}
    for entry in entries:
        if entry.get("is_dir"):
            continue
        name = str(entry.get("name") or "")
        if not name:
            continue
        if name in live_statuses:
            merged[name] = live_statuses[name]
        elif name in cached_statuses:
            cached_entry = cached_statuses[name]
            if isinstance(cached_entry, dict) and cached_entry.get("diff_status") != "loading":
                merged[name] = cached_entry
    return {"file_statuses": merged}


def try_patch_window_views_for_entries(
    app: Any,
    parent_rel: str,
    items: list[dict[str, Any]],
) -> int:
    """Incrementally patch active materialized window views for single-file sync updates without full rebuild."""
    index_db = getattr(app, "index_db", None)
    if index_db is None or not items:
        return 0
    views = index_db.list_window_views_for_path(parent_rel)
    if not views:
        return 0
    invalidate_local_dir_sig_cache(app, parent_rel)
    registry = getattr(app, "backend_registry", None)
    if registry is None:
        return 0
    patched_views = 0
    for view in views:
        meta = view.get("snapshot_meta") or {}
        if meta.get("multi_backend"):
            # Multi-backend views rely on cross-backend equality groups; invalidate so next read recomputes cleanly.
            index_db.invalidate_window_views(parent_rel)
            return 0
        try:
            active_adapter = registry.get(view["active_backend_id"])
        except Exception:
            continue
        has_subfolders = int(view.get("folder_count") or 0) > 0 or int(view.get("remote_folder_count") or 0) > 0
        new_sig = compute_window_source_signature(
            app,
            parent_rel,
            active_adapter,
            active_only=bool(view.get("active_only", False)),
            has_subfolders_hint=has_subfolders,
            force_local_scan=True,
        )
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("Name") or item.get("Path") or "")
            if not name or "/" in name or "\\" in name:
                continue
            is_dir = bool(item.get("IsDir"))
            child_rel = child_canonical_path(parent_rel, name)
            remote_size = None if is_dir else item.get("Size")
            remote_mtime = parse_rclone_time(item.get("ModTime"))
            local_child = None
            local_stat = None
            if getattr(app, "local_root", None) is not None:
                # Avoid loading all 50k parent siblings into Python during single-row sync patching:
                # only pass exact sibling reservation when resolving parent_rel itself via O(log N) lookup.
                def _fast_siblings(p: str, _target_parent: str = parent_rel, _target_name: str = name) -> list[str] | None:
                    if p == _target_parent:
                        return [_target_name]
                    return None

                try:
                    resolved_local = resolve_local_source(
                        app.local_root,
                        child_rel,
                        sibling_names_for_parent=_fast_siblings,
                        legacy_when_unlisted=True,
                    )
                except AmbiguousPathError:
                    # Ambiguous local collision requires full sibling matching; invalidate safely.
                    index_db.invalidate_window_views(parent_rel)
                    return 0
                if (
                    resolved_local.status in (ResolutionStatus.EXACT, ResolutionStatus.COMPATIBILITY)
                    and resolved_local.physical_path is not None
                    and resolved_local.physical_path.exists()
                ):
                    local_child = resolved_local.physical_path
                    try:
                        local_stat = local_child.stat()
                    except OSError:
                        local_child = None
                        local_stat = None
            entry: dict[str, Any] = {
                "name": name,
                "remote_name": name,
                "local_name": local_child.name if local_child is not None else None,
                "local_path": str(local_child) if local_child is not None else None,
                "is_dir": is_dir,
                "remote": True,
                "local": local_child is not None,
                "remote_size": remote_size,
                "local_size": None if (local_child is None or local_child.is_dir()) else (local_stat.st_size if local_stat else None),
                "remote_mtime": remote_mtime,
                "local_mtime": None if local_stat is None else local_stat.st_mtime,
            }
            live_statuses = file_statuses_for_entries([entry], has_local_root=bool(app.local_root))
            entry["status_label"] = status_label_for_entry(
                entry,
                has_local_root=bool(app.local_root),
                current_folder_cache={"file_statuses": live_statuses} if app.local_root else None,
            )
            replace_keys: list[str] = []
            if local_child is not None:
                kind_prefix = "folder" if is_dir else "file"
                for candidate_local_name in (local_child.name, decode_rclone_literal_escapes(local_child.name)):
                    if candidate_local_name and candidate_local_name != name:
                        rk = f"{kind_prefix}:{child_canonical_path(parent_rel, candidate_local_name)}"
                        if rk not in replace_keys:
                            replace_keys.append(rk)
            index_db.patch_window_row(
                view["view_key"],
                entry,
                new_source_sig=new_sig,
                replace_row_keys=replace_keys,
            )
        patched_views += 1
    return patched_views


def _snapshot_from_window_query(
    app: Any,
    qres: dict[str, Any],
    *,
    sort_key: str,
    direction: str,
    force_refresh: bool,
    page_time: float,
    query_ms: float,
    build_timings: dict[str, float] | None = None,
) -> BrowseSnapshot:
    meta = qres.get("snapshot_meta") if isinstance(qres.get("snapshot_meta"), dict) else {}
    pending_comp = meta.get("pending_comparison_backends")
    pending_tuple = tuple(str(b) for b in pending_comp) if isinstance(pending_comp, list) else ()
    timings = dict(build_timings) if build_timings is not None else {
        "notify": 0.0,
        "list": 0.0,
        "current_cache": 0.0,
        "folder_map": 0.0,
        "status": 0.0,
        "sort": 0.0,
    }
    timings["window_query"] = round(query_ms, 3)
    multi_backend = bool(meta.get("multi_backend", False))
    entries_list = list(qres["entries"])
    current_fc_overlay = _overlay_live_window_file_statuses(
        app,
        str(qres["rel_path"]),
        entries_list,
        multi_backend=multi_backend,
    )
    return BrowseSnapshot(
        rel_path=str(qres["rel_path"]),
        sort_key=sort_key,
        direction=direction,
        force_refresh=force_refresh,
        page_time=page_time,
        remote_path=str(meta.get("remote_path") or ""),
        entries=entries_list,
        folder_cache_map=dict(qres.get("folder_cache_map") or {}),
        current_folder_cache=current_fc_overlay,
        listing_source=str(meta.get("listing_source") or "sqlite_window"),
        remote_folder_count=int(qres.get("remote_folder_count") or 0),
        folder_cache_hits=int(meta.get("folder_cache_hits") or 0),
        folder_cache_missing=int(meta.get("folder_cache_missing") or 0),
        folder_cache_requests=int(meta.get("folder_cache_requests") or 0),
        timings_ms=timings,
        remote_error=meta.get("remote_error"),
        listing_stale=bool(meta.get("listing_stale", False)),
        stale_cached_at=meta.get("stale_cached_at"),
        active_backend_id=str(qres.get("active_backend_id") or "") or None,
        active_only=bool(qres.get("active_only", False)),
        backend_states=meta.get("backend_states"),
        pending_comparison_backends=pending_tuple,
        multi_backend=multi_backend,
    )


def _window_meta_from_query(qres: dict[str, Any], window_query: BrowseWindowQuery) -> dict[str, Any]:
    return {
        "offset": int(qres["offset"]),
        "limit": int(qres["limit"]),
        "returned_count": len(qres["entries"]),
        "total_count": int(qres["total_count"]),
        "unfiltered_total_count": int(qres["unfiltered_total_count"]),
        "window_revision": str(qres["window_revision"]),
        "type_options": list(qres.get("type_options") or []),
        "reveal_index": qres.get("reveal_index"),
        "filters": {
            "query": window_query.query,
            "kind": window_query.kind,
            "status": window_query.status,
            "type": window_query.file_type,
        },
    }


def _has_resolved_pending_comparison_backends(
    app: Any,
    rel_path: str,
    snapshot_meta: dict[str, Any] | None,
) -> bool:
    """Return True if a materialized view recorded pending_comparison_backends that are now ready."""
    if not isinstance(snapshot_meta, dict):
        return False
    pending = snapshot_meta.get("pending_comparison_backends")
    if not pending or not isinstance(pending, (list, tuple)):
        return False
    registry = getattr(app, "backend_registry", None)
    if registry is None:
        return True
    index_db = getattr(app, "index_db", None)
    listing_cache = getattr(app, "listing_cache", None)
    folder_cache = getattr(app, "folder_cache", None)
    for bid in pending:
        try:
            adapter = registry.get(str(bid))
        except Exception:
            return True
        if adapter.is_local or not adapter.capabilities.readable:
            return True
        if index_db is not None and isinstance(adapter, RcloneBackendAdapter):
            try:
                indexed, scope_kind, _ = index_db.has_indexed_scope(
                    adapter.backend_id,
                    adapter.fingerprint,
                    rel_path,
                    case_sensitive=bool(adapter.capabilities.case_sensitive),
                )
                if indexed and scope_kind in {"root", "folder"}:
                    return True
            except Exception:
                pass
        if listing_cache is not None and isinstance(adapter, RcloneBackendAdapter):
            get_lsig = getattr(listing_cache, "get_cache_signature", None)
            if callable(get_lsig):
                try:
                    if get_lsig(adapter.target(rel_path), namespace=adapter.cache_namespace) is not None:
                        return True
                except Exception:
                    pass
        if folder_cache is not None:
            get_for_backend = getattr(folder_cache, "get_for_backend", None)
            if callable(get_for_backend):
                try:
                    rec = get_for_backend(adapter.backend_id, rel_path)
                    if isinstance(rec, dict) and isinstance(rec.get("direct_items"), list):
                        return True
                except Exception:
                    pass
    return False


def resolve_browse_window(
    app: Any,
    rel_path: str,
    sort_key: str,
    direction: str,
    *,
    window_query: BrowseWindowQuery,
    force_refresh: bool = False,
    page_time: float | None = None,
    client_id: str | None = None,
    nav_seq: int | None = None,
    backend_id: str | None = None,
    active_adapter: Any,
    active_only: bool = False,
    notify_page_load_fn: Any = None,
) -> BrowseWindowResult:
    """Resolve one browse listing request, using SQLite windowing for huge folders (> 5,000 rows)."""
    canonical_sort = sort_key if sort_key in {"name", "type", "status", "size", "date"} else "name"
    canonical_dir = "desc" if direction == "desc" else "asc"
    effective_page_time = time.time() if page_time is None else page_time
    index_db = getattr(app, "index_db", None)
    threshold = windowed_browse_threshold(app)
    active_id = active_adapter.backend_id
    view_key = build_window_view_key(rel_path, active_id, active_only)
    align_to_reveal = bool(window_query.reveal and not window_query.explicit_offset)

    if index_db is None or threshold <= 0:
        snapshot = app.build_browse_snapshot(
            rel_path,
            canonical_sort,
            canonical_dir,
            force_refresh=force_refresh,
            page_time=effective_page_time,
            queue_current_folder_metadata=True,
            load_child_folder_metadata=True,
            client_id=client_id,
            nav_seq=nav_seq,
            backend_id=backend_id,
            active_only=active_only,
        )
        return BrowseWindowResult(windowed=False, snapshot=snapshot)

    def _try_warm_hit(*, allow_force_refresh: bool = False) -> BrowseWindowResult | None:
        if force_refresh and not allow_force_refresh:
            return None
        existing = index_db.get_window_view(view_key)
        if existing is None or int(existing["total_count"]) <= threshold:
            return None
        if _has_resolved_pending_comparison_backends(app, rel_path, existing.get("snapshot_meta")):
            return None
        has_subfolders = int(existing["folder_count"]) > 0 or int(existing["remote_folder_count"]) > 0
        current_sig = compute_window_source_signature(
            app,
            rel_path,
            active_adapter,
            active_only=active_only,
            has_subfolders_hint=has_subfolders,
            force_local_scan=allow_force_refresh,
        )
        if existing["source_sig"] != current_sig:
            return None
        q_started = time.perf_counter()
        qres = index_db.query_window(
            view_key,
            offset=window_query.offset,
            limit=window_query.limit,
            sort_key=canonical_sort,
            direction=canonical_dir,
            query=window_query.query,
            kind=window_query.kind,
            status=window_query.status,
            file_type_filter=window_query.file_type,
            reveal_path=window_query.reveal,
            align_offset_to_reveal=align_to_reveal,
        )
        if qres is None:
            return None
        query_ms = (time.perf_counter() - q_started) * 1000.0
        if callable(notify_page_load_fn):
            notify_page_load_fn()
        if not allow_force_refresh:
            _trigger_background_delta_if_indexed(app, active_adapter, rel_path)
        snap = _snapshot_from_window_query(
            app,
            qres,
            sort_key=canonical_sort,
            direction=canonical_dir,
            force_refresh=allow_force_refresh,
            page_time=effective_page_time,
            query_ms=query_ms,
        )
        snap.listing_source = "sqlite_index_delta" if allow_force_refresh else "sqlite_window"
        return BrowseWindowResult(
            windowed=True,
            snapshot=snap,
            window_meta=_window_meta_from_query(qres, window_query),
            view_cache_hit=True,
        )

    warm = _try_warm_hit()
    if warm is not None:
        return warm

    effective_force_refresh = bool(force_refresh)
    if force_refresh:
        # Fast delta-check path: when every readable remote backend is already cursor-indexed,
        # run incremental poll_delta first. If nothing changed on any backend or local disk,
        # reuse the existing materialized SQLite window view in ~350ms instead of rebuilding
        # 27k+ rows and FTS5 trigrams unnecessarily.
        existing_for_refresh = index_db.get_window_view(view_key)
        index_sync = getattr(app, "index_sync", None)
        if (
            existing_for_refresh is not None
            and int(existing_for_refresh["total_count"]) > threshold
            and index_sync is not None
        ):
            remote_adapters = [
                a for a in app.backend_registry.backends
                if a.capabilities.readable and isinstance(a, RcloneBackendAdapter)
            ]
            all_polled_ok = bool(remote_adapters)
            for radapter in remote_adapters:
                if not index_sync.is_supported(radapter):
                    all_polled_ok = False
                    break
                indexed, scope_kind, _ = index_db.has_indexed_scope(
                    radapter.backend_id,
                    radapter.fingerprint,
                    rel_path,
                    case_sensitive=bool(radapter.capabilities.case_sensitive),
                )
                if not (indexed and scope_kind in {"root", "folder"}):
                    all_polled_ok = False
                    break
                scope_path = "" if scope_kind == "root" else rel_path
                poll_res = index_sync.poll_delta(
                    radapter,
                    scope=scope_kind,
                    scope_path=scope_path,
                )
                if not poll_res.get("ok"):
                    all_polled_ok = False
                    break
            if all_polled_ok:
                invalidate_local_dir_sig_cache(app, rel_path)
                warm_after_delta = _try_warm_hit(allow_force_refresh=True)
                if warm_after_delta is not None:
                    return warm_after_delta
                # Delta polls already refreshed every remote backend; rebuild from SQLite
                # without repeating network delta polls or triggering redundant invalidations.
                effective_force_refresh = False

    def _build_or_materialize() -> tuple[BrowseSnapshot | None, bool, dict[str, float] | None]:
        # Re-check warm hit inside singleflight in case a peer request just materialized it.
        if not effective_force_refresh:
            existing = index_db.get_window_view(view_key)
            if (
                existing is not None
                and int(existing["total_count"]) > threshold
                and not _has_resolved_pending_comparison_backends(app, rel_path, existing.get("snapshot_meta"))
            ):
                has_subfolders = int(existing["folder_count"]) > 0 or int(existing["remote_folder_count"]) > 0
                current_sig = compute_window_source_signature(
                    app,
                    rel_path,
                    active_adapter,
                    active_only=active_only,
                    has_subfolders_hint=has_subfolders,
                    force_local_scan=False,
                )
                if existing["source_sig"] == current_sig:
                    return None, True, None

        snapshot = None
        has_subfolders = False
        chosen_sig = ""
        remote_readable_adapters = [
            a for a in app.backend_registry.backends
            if a.capabilities.readable and isinstance(a, RcloneBackendAdapter)
        ]
        max_attempts = 1 if effective_force_refresh else 2
        for attempt in range(max_attempts):
            pre_folder_rev = index_db.folder_revision(rel_path)
            was_indexed_before = bool(remote_readable_adapters) and all(
                index_db.has_indexed_scope(
                    a.backend_id,
                    a.fingerprint,
                    rel_path,
                    case_sensitive=bool(a.capabilities.case_sensitive),
                )[0]
                for a in remote_readable_adapters
            )
            pre_sig_no_sub = compute_window_source_signature(
                app,
                rel_path,
                active_adapter,
                active_only=active_only,
                has_subfolders_hint=False,
                force_local_scan=False,
            )
            pre_sig_with_sub = compute_window_source_signature(
                app,
                rel_path,
                active_adapter,
                active_only=active_only,
                has_subfolders_hint=True,
                force_local_scan=False,
            )
            snapshot = app.build_browse_snapshot(
                rel_path,
                canonical_sort,
                canonical_dir,
                force_refresh=effective_force_refresh,
                page_time=effective_page_time,
                queue_current_folder_metadata=True,
                load_child_folder_metadata=True,
                client_id=client_id,
                nav_seq=nav_seq,
                backend_id=backend_id,
                active_only=active_only,
            )
            if len(snapshot.entries) <= threshold:
                try:
                    existing = index_db.get_window_view(view_key)
                    if existing is not None:
                        index_db.invalidate_window_views(rel_path)
                except Exception:
                    pass
                return snapshot, False, None

            has_subfolders = snapshot.remote_folder_count > 0 or any(bool(e.get("is_dir")) for e in snapshot.entries)
            expected_pre_sig = pre_sig_with_sub if has_subfolders else pre_sig_no_sub
            post_folder_rev = index_db.folder_revision(snapshot.rel_path)
            post_sig = compute_window_source_signature(
                app,
                snapshot.rel_path,
                active_adapter,
                active_only=active_only,
                has_subfolders_hint=has_subfolders,
                force_local_scan=effective_force_refresh,
            )
            raced_index = (
                (not effective_force_refresh)
                and was_indexed_before
                and (post_folder_rev != pre_folder_rev)
            )
            if not raced_index:
                chosen_sig = post_sig
                break
            if attempt + 1 < max_attempts:
                # A concurrent delta poll or sync mutated the indexed folder while listing
                # was in flight; discard the pre-change snapshot and re-list once so we never
                # stamp a newer signature onto older rows.
                continue
            # Still racing after retry: store under the pre-listing signature so the next read
            # naturally detects the newer state instead of serving stale rows.
            chosen_sig = expected_pre_sig

        assert snapshot is not None
        # If the materialized view already matches chosen_sig (e.g. non-indexed force_refresh
        # whose listing produced identical content), skip re-writing SQLite + FTS5.
        existing_after = index_db.get_window_view(view_key)
        if (
            existing_after is not None
            and int(existing_after["total_count"]) > threshold
            and existing_after["source_sig"] == chosen_sig
            and not effective_force_refresh
            and not _has_resolved_pending_comparison_backends(app, snapshot.rel_path, existing_after.get("snapshot_meta"))
        ):
            return None, True, None

        mat_started = time.perf_counter()
        snapshot_meta: dict[str, Any] = {
            "remote_path": snapshot.remote_path,
            "listing_source": snapshot.listing_source,
            "folder_cache_hits": snapshot.folder_cache_hits,
            "folder_cache_missing": snapshot.folder_cache_missing,
            "folder_cache_requests": snapshot.folder_cache_requests,
            "remote_error": snapshot.remote_error,
            "listing_stale": bool(snapshot.listing_stale),
            "stale_cached_at": snapshot.stale_cached_at,
            "backend_states": snapshot.backend_states,
            "pending_comparison_backends": list(snapshot.pending_comparison_backends),
            "multi_backend": bool(snapshot.multi_backend),
            "current_folder_cache": None,
        }
        index_db.materialize_window_view(
            view_key,
            rel_path=snapshot.rel_path,
            active_backend_id=snapshot.active_backend_id or active_id,
            active_only=bool(snapshot.active_only),
            source_sig=chosen_sig,
            entries=snapshot.entries,
            folder_cache_map=snapshot.folder_cache_map,
            remote_folder_count=snapshot.remote_folder_count,
            snapshot_meta=snapshot_meta,
        )
        mat_ms = round((time.perf_counter() - mat_started) * 1000.0, 3)
        build_timings = dict(snapshot.timings_ms)
        build_timings["window_materialize"] = mat_ms
        workertrace.append(
            "browse_window_materialized",
            rel_path=snapshot.rel_path,
            active_backend_id=snapshot.active_backend_id or active_id,
            active_only=bool(snapshot.active_only),
            total_count=len(snapshot.entries),
            materialize_elapsed_ms=mat_ms,
        )
        return None, True, build_timings

    if effective_force_refresh:
        full_snap, is_windowed, build_timings = _build_or_materialize()
    else:
        response_cache = get_listing_response_cache(app)
        (full_snap, is_windowed, build_timings), _coalesced = response_cache.run_singleflight(
            ("window_materialize", view_key),
            _build_or_materialize,
        )

    if not is_windowed:
        assert full_snap is not None
        if full_snap.sort_key != canonical_sort or full_snap.direction != canonical_dir:
            full_snap = replace(
                full_snap,
                sort_key=canonical_sort,
                direction=canonical_dir,
                entries=sort_entries(full_snap.entries, canonical_sort, canonical_dir),
            )
        return BrowseWindowResult(windowed=False, snapshot=full_snap)

    q_started = time.perf_counter()
    qres = index_db.query_window(
        view_key,
        offset=window_query.offset,
        limit=window_query.limit,
        sort_key=canonical_sort,
        direction=canonical_dir,
        query=window_query.query,
        kind=window_query.kind,
        status=window_query.status,
        file_type_filter=window_query.file_type,
        reveal_path=window_query.reveal,
        align_offset_to_reveal=align_to_reveal,
    )
    if qres is None:
        # View was evicted concurrently under LRU cap; rematerialize once instead of sending 50k rows!
        _build_or_materialize()
        q_started = time.perf_counter()
        qres = index_db.query_window(
            view_key,
            offset=window_query.offset,
            limit=window_query.limit,
            sort_key=canonical_sort,
            direction=canonical_dir,
            query=window_query.query,
            kind=window_query.kind,
            status=window_query.status,
            file_type_filter=window_query.file_type,
            reveal_path=window_query.reveal,
            align_offset_to_reveal=align_to_reveal,
        )
    query_ms = (time.perf_counter() - q_started) * 1000.0
    if qres is None:
        # Last-resort bounded in-memory window slice: NEVER emit an unwindowed 50k payload above threshold.
        snapshot = app.build_browse_snapshot(
            rel_path,
            canonical_sort,
            canonical_dir,
            force_refresh=force_refresh,
            page_time=effective_page_time,
            queue_current_folder_metadata=True,
            load_child_folder_metadata=True,
            client_id=client_id,
            nav_seq=nav_seq,
            backend_id=backend_id,
            active_only=active_only,
        )
        if len(snapshot.entries) <= threshold:
            return BrowseWindowResult(windowed=False, snapshot=snapshot)
        all_entries = snapshot.entries
        q_key = filename_compare_key(window_query.query.strip())
        filtered = [
            e for e in all_entries
            if (window_query.kind == "all" or (window_query.kind == "folder") == bool(e.get("is_dir")))
            and (window_query.status == "all" or str(e.get("status_label") or "") == window_query.status)
            and (window_query.file_type == "all" or file_type(str(e.get("name") or ""), bool(e.get("is_dir"))) == window_query.file_type)
            and (not q_key or q_key in filename_compare_key(str(e.get("name") or "")))
        ]
        safe_limit = max(1, min(MAX_WINDOW_LIMIT, int(window_query.limit or DEFAULT_WINDOW_LIMIT)))
        reveal_idx: int | None = None
        if window_query.reveal:
            for idx_e, e in enumerate(filtered):
                if child_canonical_path(snapshot.rel_path, str(e.get("name") or "")) == window_query.reveal:
                    reveal_idx = idx_e
                    break
        eff_off = (reveal_idx // safe_limit) * safe_limit if (align_to_reveal and reveal_idx is not None) else max(0, min(len(filtered), window_query.offset))
        sliced = filtered[eff_off : eff_off + safe_limit]
        type_opts = sorted({file_type(str(e.get("name") or ""), bool(e.get("is_dir"))) for e in all_entries})
        bounded_snap = replace(snapshot, entries=sliced)
        return BrowseWindowResult(
            windowed=True,
            snapshot=bounded_snap,
            window_meta={
                "offset": eff_off,
                "limit": safe_limit,
                "returned_count": len(sliced),
                "total_count": len(filtered),
                "unfiltered_total_count": len(all_entries),
                "window_revision": f"w-mem-{int(time.time() * 1000)}",
                "type_options": type_opts,
                "reveal_index": reveal_idx,
                "filters": {
                    "query": window_query.query,
                    "kind": window_query.kind,
                    "status": window_query.status,
                    "type": window_query.file_type,
                },
            },
            view_cache_hit=False,
        )

    snap = _snapshot_from_window_query(
        app,
        qres,
        sort_key=canonical_sort,
        direction=canonical_dir,
        force_refresh=force_refresh,
        page_time=effective_page_time,
        query_ms=query_ms,
        build_timings=build_timings,
    )
    return BrowseWindowResult(
        windowed=True,
        snapshot=snap,
        window_meta=_window_meta_from_query(qres, window_query),
        view_cache_hit=(build_timings is None),
    )
