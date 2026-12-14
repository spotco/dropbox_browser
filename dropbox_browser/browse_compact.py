"""Compact browse-listing row serializers (schema v1 row-wise and schema v2 columnar).

Extracted from ``handlers.py`` to keep HTTP request handling separate from
compact wire encoding. Schema v1 emits per-row tuples with string/comparison
interning; schema v2 adds columnar layout with constant-column folding,
deduplicated/interned replica specs (omitting unused ``provider_id``),
client-derivable ``size_display``/``date_display``, and delta-encoded
timestamps (~3x smaller over gzip than v1 and ~250x smaller than full JSON).
"""
from __future__ import annotations

import json as _json
from typing import Any, Callable
from urllib.parse import quote_plus, urlencode

from .comparison import PRESENCE_MISSING
from .formatting import display_date, file_type, human_size
from .namekeys import filename_compare_key
from .paths import child_canonical_path
from .services import diff_label
from .thumbnails import is_thumbnailable_image, thumbnail_source_for_row
from .video_thumbnails import is_video_thumbnailable, video_thumbnail_source_for_row
from .views import icon_for_entry

_BASE_REP_KEYS = frozenset((
    "backend_id", "label", "short_label", "state", "is_dir", "exact_name",
    "size", "mtime", "provider_id", "hashes", "equality_group",
    "complete", "partial", "error", "reason", "cached_at",
    "file_count", "recursive_size",
))
_COMP_KNOWN_KEYS = (
    "policy", "content_identity", "complete", "partial",
    "all_equal", "known_diff", "type_conflict", "ambiguous",
    "pending_backends", "error_backends", "ambiguous_backends",
    "unsupported_backends", "equality_groups",
)
_PRESENT_STATES = ("present", "stale")
_EMPTY_DICT: dict[str, object] = {}


def serialize_browse_rows_compact(
    *,
    app: Any,
    rel_path: str,
    entries: list[dict[str, Any]],
    current_folder_cache: dict[str, object] | None,
    folder_cache_map: dict[str, dict[str, object] | None] | None,
    active_only: bool = False,
    local_root_prefix: str | None = None,
    row_serialize_ctx: dict[str, object] | None = None,
    multi_backend: bool = False,
    backend_states: dict[str, object] | None = None,
    route_extras_fn: Callable[..., dict[str, object]] | None = None,
    schema_version: int = 1,
) -> tuple[Any, dict[str, object]]:
    """Serialize browse rows into compact schema v1 (row tuples) or v2 (columnar).

    Returns ``(rows_or_columns, compact_meta)``. For ``schema_version == 1``,
    the first element is ``list[list[object]]`` (one tuple per row). For
    ``schema_version == 2``, the first element is ``list[object]`` of 20 columns
    (each either a per-row list or a single folded scalar when constant across
    all rows).
    """
    is_v2 = int(schema_version) >= 2
    ctx = row_serialize_ctx or {}
    has_local_root = bool(ctx.get("has_local_root", bool(app.local_root)))
    current_file_statuses: dict[str, dict[str, object]] = (
        ctx["current_file_statuses"]  # type: ignore[assignment]
        if "current_file_statuses" in ctx
        else (((current_folder_cache or {}).get("file_statuses") or {}) if has_local_root else {})  # type: ignore[assignment]
    )
    local_id: str | None = ctx.get("local_id")  # type: ignore[assignment]
    quoted_local_id: str | None = ctx.get("quoted_local_id")  # type: ignore[assignment]
    if "local_id" not in ctx:
        local_adapter = app.backend_registry.local_backend
        local_id = local_adapter.backend_id if local_adapter is not None else None
        quoted_local_id = quote_plus(local_id) if local_id else None
    ctx_active_id: str | None = ctx.get("active_backend_id")  # type: ignore[assignment]
    quoted_active_id: str | None = ctx.get("quoted_active_id")  # type: ignore[assignment]
    effective_active_id = str(ctx_active_id) if (multi_backend and ctx_active_id) else None
    if not multi_backend and entries:
        first_active = entries[0].get("active_backend_id")
        if first_active:
            effective_active_id = str(first_active)
    effective_quoted_active_id = (
        quoted_active_id
        if (effective_active_id and effective_active_id == ctx_active_id)
        else (quote_plus(effective_active_id) if effective_active_id else None)
    )
    route_extras = ctx.get("route_extras")
    if route_extras is None:
        route_extras = (
            route_extras_fn(backend_id=ctx_active_id, active_only=active_only)
            if callable(route_extras_fn)
            else {}
        )
    route_extras_query = ("&" + urlencode(route_extras)) if route_extras else ""  # type: ignore[arg-type]

    rel_prefix = (rel_path + "/") if rel_path else ""
    local_path_prefix = ""
    if local_root_prefix:
        local_path_prefix = local_root_prefix if local_root_prefix.endswith(("/", "\\")) else (local_root_prefix + "\\")
    elif has_local_root and app.local_root is not None:
        root_str = str(app.local_root)
        sep = "\\" if ("\\" in root_str and "/" not in root_str) else "/"
        local_path_prefix = root_str if root_str.endswith(("/", "\\")) else (root_str + sep)

    type_table: list[str] = []
    type_idx_map: dict[str, int] = {}
    icon_table: list[str] = []
    icon_idx_map: dict[str, int] = {}
    status_table: list[str] = []
    status_idx_map: dict[str, int] = {}
    str_table: list[str] = []
    str_idx_map: dict[str, int] = {}
    state_table: list[str] = []
    state_idx_map: dict[str, int] = {}
    sync_dirs_table: list[list[str]] = [[]]
    sync_dirs_idx_map: dict[tuple[str, ...], int] = {(): 0}
    comparison_table: list[dict[str, object]] = []
    comparison_idx_map: dict[object, int] = {}
    replica_table: list[list[object]] = []
    replica_idx_map: dict[str, int] = {}

    backend_states_map = backend_states if isinstance(backend_states, dict) else {}
    backend_specs: list[dict[str, object]] = [
        {
            "backend_id": adapter.backend_id,
            "label": adapter.label or adapter.backend_id,
            "short_label": adapter.short_label or adapter.backend_id[:1].upper(),
            "cached_at": (backend_states_map.get(adapter.backend_id) or {}).get("cached_at"),
        }
        for adapter in app.backend_registry.backends
    ]
    backend_order = [str(spec["backend_id"]) for spec in backend_specs]

    def intern(table: list[str], idx_map: dict[str, int], value: str) -> int:
        idx = idx_map.get(value)
        if idx is None:
            idx = len(table)
            table.append(value)
            idx_map[value] = idx
        return idx

    def intern_comp(comp: dict[str, object]) -> int:
        if len(comp) <= 13:
            try:
                eq_groups = comp.get("equality_groups")
                eq_key = (
                    tuple((k, tuple(v)) for k, v in eq_groups.items())
                    if isinstance(eq_groups, dict)
                    else None
                )
                key: object = (
                    comp.get("policy"),
                    comp.get("content_identity"),
                    comp.get("complete"),
                    comp.get("partial"),
                    comp.get("all_equal"),
                    comp.get("known_diff"),
                    comp.get("type_conflict"),
                    comp.get("ambiguous"),
                    tuple(comp.get("pending_backends") or ()),
                    tuple(comp.get("error_backends") or ()),
                    tuple(comp.get("ambiguous_backends") or ()),
                    tuple(comp.get("unsupported_backends") or ()),
                    eq_key,
                )
                if len(comp) != sum(1 for k in _COMP_KNOWN_KEYS if k in comp):
                    key = _json.dumps(comp, sort_keys=True, separators=(",", ":"))
            except TypeError:
                key = _json.dumps(comp, sort_keys=True, separators=(",", ":"))
        else:
            key = _json.dumps(comp, sort_keys=True, separators=(",", ":"))
        idx = comparison_idx_map.get(key)
        if idx is None:
            idx = len(comparison_table)
            comparison_table.append(comp)
            comparison_idx_map[key] = idx
        return idx

    _fc_map = folder_cache_map or {}
    compact_rows: list[list[object]] = []
    append_row = compact_rows.append
    cols: list[list[object]] | None = [[] for _ in range(20)] if is_v2 else None
    prev_date_int = 0

    for row in entries:
        name = str(row["name"])
        if "/" not in name and "\\" not in name and "%" not in name:
            child_path = (rel_prefix + name) if rel_prefix else name
            path_override: str | None = None
        else:
            child_path = child_canonical_path(rel_path, name)
            default_path = (rel_prefix + name) if rel_prefix else name
            path_override = None if child_path == default_path else child_path

        is_dir = bool(row["is_dir"])
        remote_flag = bool(row["remote"])
        local_flag = bool(row["local"])
        status = str(
            row.get("status_label")
            or ("Both" if remote_flag and local_flag else "Dropbox Only" if remote_flag else "Local Only")
        )
        type_label = file_type(name, is_dir)
        icon_name = icon_for_entry(name, is_dir)
        source: str | None = "remote" if remote_flag else "local"
        active_backend_id = row.get("active_backend_id")
        is_multi_row = "replicas" in row
        readable_in_active_view = bool(row.get("readable_in_active_view", True))
        thumbnailable = is_thumbnailable_image(name, is_dir)
        video_thumbnailable = is_video_thumbnailable(name, is_dir)

        local_copy_path: str | None = None
        if has_local_root and local_flag:
            raw_lp = row.get("local_path")
            if raw_lp:
                local_copy_path = str(raw_lp)
            else:
                try:
                    display_path = app.local_display_path(
                        child_path,
                        backend_id=active_backend_id,
                        cache_only=True,
                    )
                except TypeError:
                    display_path = app.local_display_path(child_path)
                local_copy_path = str(display_path) if display_path is not None else None

        size_display_override: str | None = None
        date_display_override: str | None = None
        if is_dir:
            cached_folder = (
                _fc_map.get(name)
                if (remote_flag or is_multi_row or row.get("cached_size") is not None)
                else None
            )
            count_display = ""
            if is_multi_row:
                replicas_map = row.get("replicas") if isinstance(row.get("replicas"), dict) else {}
                active_rep = replicas_map.get(active_backend_id) if active_backend_id else None
                active_missing = isinstance(active_rep, dict) and active_rep.get("state") == PRESENCE_MISSING
                comp_dict = row.get("comparison") if isinstance(row.get("comparison"), dict) else {}
                pending_backends = comp_dict.get("pending_backends")
                if active_missing:
                    size_value = None
                    date_value = None
                    size_display = "—"
                    date_display = "—"
                    metadata_complete = True
                else:
                    size_value = row.get("display_size") if row.get("display_size") is not None else row.get("cached_size")
                    date_value = row.get("display_mtime") if row.get("display_mtime") is not None else row.get("cached_mtime")
                    size_display = human_size(int(size_value)) if size_value is not None else "—"
                    date_display = display_date(float(date_value) if isinstance(date_value, (int, float)) else None)
                    if isinstance(pending_backends, list) and active_backend_id:
                        metadata_complete = active_backend_id not in pending_backends
                    else:
                        metadata_complete = bool(comp_dict.get("complete", False))
                    if isinstance(cached_folder, dict):
                        file_count = cached_folder.get("file_count")
                        if file_count is not None:
                            count_display = f"{int(file_count):,} files"
            elif remote_flag:
                size_value = row.get("cached_size")
                date_value = row.get("cached_mtime")
                size_display = human_size(int(size_value)) if size_value is not None else "—"
                date_display = display_date(date_value if isinstance(date_value, (int, float)) else None)
                metadata_complete = False
                if isinstance(cached_folder, dict):
                    metadata_complete = bool(cached_folder.get("complete", False))
                    file_count = cached_folder.get("file_count")
                    if file_count is not None:
                        count_display = f"{int(file_count):,} files"
            else:
                size_value = row.get("cached_size")
                date_value = row.get("cached_mtime") if row.get("cached_mtime") is not None else row.get("local_mtime")
                size_display = human_size(int(size_value)) if size_value is not None else "—"
                date_display = display_date(date_value if isinstance(date_value, (int, float)) else None)
                metadata_complete = True
                if isinstance(cached_folder, dict):
                    metadata_complete = bool(cached_folder.get("complete", True))
                    file_count = cached_folder.get("file_count")
                    if file_count is not None:
                        count_display = f"{int(file_count):,} files"
            sync_dirs: tuple[str, ...] = ()
        else:
            if is_multi_row and row.get("display_size") is not None:
                size_value = row.get("display_size")
            else:
                size_value = row.get("remote_size") if row.get("remote_size") is not None else row.get("local_size")
            if is_multi_row and row.get("display_mtime") is not None:
                date_value = row.get("display_mtime") or 0
            else:
                date_value = max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0) or 0
            if not is_v2:
                size_display = human_size(int(size_value)) if size_value is not None else "—"
                date_display = display_date(float(date_value) if date_value else None)
            else:
                size_display = "—" if size_value is None else ""
                date_display = ""
            if (
                not is_multi_row
                and not row.get("ambiguous")
                and has_local_root
                and remote_flag
                and local_flag
                and name in current_file_statuses
            ):
                file_status = current_file_statuses.get(name, {})
                status = diff_label(file_status.get("diff_status"))
            if has_local_root:
                if status == "Local Only":
                    sync_dirs = ("local_to_dropbox",)
                elif status == "Dropbox Only":
                    sync_dirs = ("dropbox_to_local",)
                elif status == "Has Diffs":
                    sync_dirs = ("local_to_dropbox", "dropbox_to_local")
                else:
                    sync_dirs = ()
            else:
                sync_dirs = ()
            count_display = ""
            metadata_complete = True

        read_source_id = str(row.get("read_source") or "") if row.get("read_source") else None
        use_backend_thumbnail_params = bool(is_multi_row or active_backend_id is not None)
        thumb_source: str | None = None
        if readable_in_active_view and not is_dir:
            if use_backend_thumbnail_params and active_backend_id:
                active_id_str = str(active_backend_id)
                if thumbnailable or video_thumbnailable:
                    thumb_source = (
                        "local"
                        if (local_id and (read_source_id == local_id or active_id_str == local_id))
                        else "remote"
                    )
            else:
                if thumbnailable:
                    thumb_source = thumbnail_source_for_row(row, status_label=status)
                elif video_thumbnailable:
                    thumb_source = video_thumbnail_source_for_row(row, status_label=status)

        sort_date_value = (
            date_value
            if is_multi_row
            else (
                row.get("cached_mtime")
                if is_dir and row.get("cached_mtime") is not None
                else max(row.get("remote_mtime") or 0, row.get("local_mtime") or 0)
            )
        ) or 0
        sort_size_value = (
            size_value or 0
            if is_multi_row
            else (
                row.get("cached_size") or 0
                if is_dir
                else row.get("remote_size") or row.get("local_size") or 0
            )
        )
        sort_size_int = int(sort_size_value)
        sort_date_float = float(sort_date_value)

        if is_v2:
            # In v2, None means "derive on client from sort_size / sort_date".
            if is_dir:
                size_display_override = None if (size_value is not None and int(size_value) == sort_size_int) else size_display
                date_display_override = (
                    None
                    if (
                        isinstance(date_value, (int, float))
                        and date_value
                        and float(date_value) == sort_date_float
                    )
                    else date_display
                )
            else:
                size_display_override = None if (size_value is not None and int(size_value) == sort_size_int) else "—"
                date_display_override = (
                    None
                    if (date_value and float(date_value) == sort_date_float)
                    else (display_date(float(date_value)) if date_value else "")
                )

        ambiguous = bool(row.get("ambiguous"))
        type_conflict = bool(row.get("type_conflict", False))
        if ambiguous or type_conflict:
            sync_dirs = ()

        if is_multi_row or active_backend_id:
            if not readable_in_active_view:
                source = None
            elif not is_dir and active_backend_id:
                source = str(row.get("read_source") or active_backend_id)

        sync_allowed = bool(has_local_root and not is_dir and not ambiguous and bool(sync_dirs))
        sync_dirs_idx = sync_dirs_idx_map.get(sync_dirs)
        if sync_dirs_idx is None:
            sync_dirs_idx = len(sync_dirs_table)
            sync_dirs_table.append(list(sync_dirs))
            sync_dirs_idx_map[sync_dirs] = sync_dirs_idx

        flags = (
            (1 if is_dir else 0)
            | (2 if remote_flag else 0)
            | (4 if local_flag else 0)
            | (8 if thumbnailable else 0)
            | (16 if video_thumbnailable else 0)
            | (32 if metadata_complete else 0)
            | (64 if ambiguous else 0)
            | (128 if readable_in_active_view else 0)
            | (256 if type_conflict else 0)
            | (512 if is_multi_row else 0)
            | (1024 if sync_allowed else 0)
        )

        if name.isascii():
            sort_name_val: str | None = None
        else:
            ck = filename_compare_key(name)
            sort_name_val = None if ck == name.lower() else ck

        local_copy_encoded: str | None = None
        if local_copy_path is not None:
            if local_path_prefix and local_copy_path.startswith(local_path_prefix):
                local_copy_encoded = local_copy_path[len(local_path_prefix):]
            else:
                local_copy_encoded = "\x00" + local_copy_path

        source_idx = None if (is_dir or source is None) else intern(str_table, str_idx_map, source)
        thumb_src_idx = None if thumb_source is None else intern(str_table, str_idx_map, thumb_source)

        comp_idx: int | None = None
        meta_src_idx: int | None = None
        read_src_idx: int | None = None
        compact_replicas: object = None
        if is_multi_row:
            comp_obj = row.get("comparison")
            if isinstance(comp_obj, dict):
                comp_idx = intern_comp(comp_obj)
            meta_src = row.get("metadata_source")
            if meta_src is not None:
                meta_src_idx = intern(str_table, str_idx_map, str(meta_src))
            if read_source_id is not None:
                read_src_idx = intern(str_table, str_idx_map, read_source_id)
            reps_dict = row["replicas"]
            rep_list: list[object] = []
            for idx_b, bid in enumerate(backend_order):
                rep = reps_dict.get(bid)
                if not isinstance(rep, dict):
                    rep_list.append(None)
                    continue
                rep_state = str(rep.get("state") or "")
                st_idx = intern(state_table, state_idx_map, rep_state)
                present_like = rep_state in _PRESENT_STATES
                expected_is_dir = is_dir if present_like else None
                expected_exact = name if present_like else None
                expected_complete = present_like or rep_state == "missing"
                spec_b = backend_specs[idx_b]
                expected_cached_at = spec_b["cached_at"] if present_like else None
                extra: dict[str, object] | None = None
                if rep.get("is_dir") != expected_is_dir:
                    extra = {"is_dir": rep.get("is_dir")}
                if rep.get("exact_name") != expected_exact:
                    if extra is None:
                        extra = {}
                    extra["exact_name"] = rep.get("exact_name")
                # In v2, omit unused provider_id (saves ~250 KB gzip on 27k rows).
                if not is_v2 and rep.get("provider_id") is not None:
                    if extra is None:
                        extra = {}
                    extra["provider_id"] = rep.get("provider_id")
                rep_hashes = rep.get("hashes")
                if rep_hashes != _EMPTY_DICT:
                    if extra is None:
                        extra = {}
                    extra["hashes"] = rep_hashes
                if rep.get("complete") is not expected_complete:
                    if extra is None:
                        extra = {}
                    extra["complete"] = rep.get("complete")
                if rep.get("partial", False) is not False:
                    if extra is None:
                        extra = {}
                    extra["partial"] = rep.get("partial")
                if rep.get("error") is not None:
                    if extra is None:
                        extra = {}
                    extra["error"] = rep.get("error")
                if rep.get("reason") is not None:
                    if extra is None:
                        extra = {}
                    extra["reason"] = rep.get("reason")
                if rep.get("cached_at") != expected_cached_at:
                    if extra is None:
                        extra = {}
                    extra["cached_at"] = rep.get("cached_at")
                if rep.get("file_count") is not None:
                    if extra is None:
                        extra = {}
                    extra["file_count"] = rep.get("file_count")
                if rep.get("recursive_size") is not None:
                    if extra is None:
                        extra = {}
                    extra["recursive_size"] = rep.get("recursive_size")
                if rep.get("label") != spec_b["label"]:
                    if extra is None:
                        extra = {}
                    extra["label"] = rep.get("label")
                if rep.get("short_label") != spec_b["short_label"]:
                    if extra is None:
                        extra = {}
                    extra["short_label"] = rep.get("short_label")
                if not _BASE_REP_KEYS.issuperset(rep):
                    for rk, rv in rep.items():
                        if rk not in _BASE_REP_KEYS:
                            if extra is None:
                                extra = {}
                            extra[rk] = rv
                rep_size = rep.get("size")
                rep_mtime = rep.get("mtime")
                rep_eq = rep.get("equality_group")
                if is_v2:
                    if extra is None and rep_size is None and rep_mtime is None and rep_eq is None:
                        rep_list.append(st_idx)
                    else:
                        s_enc: object = "=" if (rep_size is not None and rep_size == sort_size_int) else rep_size
                        m_enc: object = (
                            "="
                            if (rep_mtime is not None and sort_date_float and float(rep_mtime) == sort_date_float)
                            else rep_mtime
                        )
                        if extra is None:
                            rep_list.append([st_idx, s_enc, m_enc, rep_eq])
                        else:
                            rep_list.append([st_idx, s_enc, m_enc, rep_eq, extra])
                else:
                    if extra is None:
                        rep_list.append([st_idx, rep_size, rep_mtime, rep_eq])
                    else:
                        rep_list.append([st_idx, rep_size, rep_mtime, rep_eq, extra])

            if is_v2:
                rkey = _json.dumps(rep_list, separators=(",", ":"))
                ridx = replica_idx_map.get(rkey)
                if ridx is None:
                    ridx = len(replica_table)
                    replica_table.append(rep_list)
                    replica_idx_map[rkey] = ridx
                compact_replicas = ridx
            else:
                compact_replicas = rep_list

        type_idx = intern(type_table, type_idx_map, type_label)
        icon_idx = intern(icon_table, icon_idx_map, icon_name)
        status_idx = intern(status_table, status_idx_map, status)

        if cols is not None:
            if not sort_date_float:
                date_encoded: object = None
            else:
                d_int = int(sort_date_float)
                if d_int == sort_date_float:
                    date_encoded = d_int - prev_date_int
                    prev_date_int = d_int
                else:
                    date_encoded = [sort_date_float]
            cols[0].append(name)
            cols[1].append(path_override)
            cols[2].append(flags)
            cols[3].append(type_idx)
            cols[4].append(icon_idx)
            cols[5].append(status_idx)
            cols[6].append(source_idx)
            cols[7].append(size_display_override)
            cols[8].append(count_display)
            cols[9].append(date_display_override)
            cols[10].append(sort_name_val)
            cols[11].append(sort_size_int)
            cols[12].append(date_encoded)
            cols[13].append(local_copy_encoded)
            cols[14].append(thumb_src_idx)
            cols[15].append(sync_dirs_idx)
            cols[16].append(comp_idx)
            cols[17].append(meta_src_idx)
            cols[18].append(read_src_idx)
            cols[19].append(compact_replicas)
        else:
            append_row([
                name,
                path_override,
                flags,
                type_idx,
                icon_idx,
                status_idx,
                source_idx,
                size_display,
                count_display,
                date_display,
                sort_name_val,
                sort_size_int,
                sort_date_float,
                local_copy_encoded,
                thumb_src_idx,
                sync_dirs_idx,
                comp_idx,
                meta_src_idx,
                read_src_idx,
                compact_replicas,
            ])

    compact_meta: dict[str, object] = {
        "active_backend_id": effective_active_id,
        "quoted_active_id": effective_quoted_active_id,
        "local_backend_id": local_id,
        "quoted_local_id": quoted_local_id,
        "route_extras_query": route_extras_query,
        "local_path_prefix": local_path_prefix,
        "backends": backend_specs,
        "type_table": type_table,
        "icon_table": icon_table,
        "status_table": status_table,
        "str_table": str_table,
        "state_table": state_table,
        "sync_dirs_table": sync_dirs_table,
        "comparison_table": comparison_table,
    }

    if cols is not None:
        compact_meta["replica_table"] = replica_table
        # Constant-column folding: if every row shares the exact same scalar in a
        # column, store the scalar directly instead of an N-element array.
        # Note: col 12 (delta-encoded dates) is never folded when non-empty unless all None.
        folded_cols: list[object] = []
        row_count = len(entries)
        for col_idx, col_vals in enumerate(cols):
            if row_count > 0:
                first = col_vals[0]
                if not isinstance(first, list) and (col_idx != 12 or first is None):
                    if all(v == first and type(v) is type(first) for v in col_vals):
                        folded_cols.append(first)
                        continue
            folded_cols.append(col_vals)
        return folded_cols, compact_meta

    return compact_rows, compact_meta
