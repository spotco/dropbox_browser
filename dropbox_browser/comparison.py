"""Pure multi-backend canonical union and comparison engine.

Zero I/O, zero locks, deterministic canonical spelling independent of active
backend selection. Name/type/size comparison is explicitly labeled as
non-content identity (``comparison_policy="name_type_size"``,
``content_identity=False``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .backends import BackendConfig
from .foldercache_compute import (
    PRESENCE_AMBIGUOUS,
    PRESENCE_ERROR,
    PRESENCE_MISSING,
    PRESENCE_PRESENT,
    PRESENCE_STALE,
    PRESENCE_UNKNOWN,
    PRESENCE_UNSUPPORTED,
)
from .namekeys import filename_compare_key
from .paths import child_canonical_path
from .windows_names import match_sibling_names

COMPARISON_POLICY = "name_type_size"
_GROUP_LABELS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _group_label(index: int) -> str:
    if 0 <= index < len(_GROUP_LABELS):
        return _GROUP_LABELS[index]
    return f"G{index + 1}"


@dataclass(frozen=True)
class BackendDirectorySnapshot:
    """Direct directory state for one backend at one canonical path."""

    backend_id: str
    presence: str = PRESENCE_UNKNOWN
    entries: tuple[dict[str, Any], ...] = ()
    error: str | None = None
    stale: bool = False
    cached_at: float | None = None
    listing_source: str = "unknown"


@dataclass(frozen=True)
class ComparisonSummary:
    """Summary of one row's multi-backend comparison state."""

    policy: str = COMPARISON_POLICY
    content_identity: bool = False
    complete: bool = False
    partial: bool = False
    all_equal: bool = False
    known_diff: bool = False
    type_conflict: bool = False
    ambiguous: bool = False
    equality_groups: dict[str, list[str]] = field(default_factory=dict)
    pending_backends: tuple[str, ...] = ()
    error_backends: tuple[str, ...] = ()
    missing_backends: tuple[str, ...] = ()
    unsupported_backends: tuple[str, ...] = ()
    ambiguous_backends: tuple[str, ...] = ()
    stale_backends: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "content_identity": self.content_identity,
            "complete": self.complete,
            "partial": self.partial,
            "all_equal": self.all_equal,
            "known_diff": self.known_diff,
            "type_conflict": self.type_conflict,
            "ambiguous": self.ambiguous,
            "equality_groups": {k: list(v) for k, v in self.equality_groups.items()},
            "pending_backends": list(self.pending_backends),
            "error_backends": list(self.error_backends),
            "missing_backends": list(self.missing_backends),
            "unsupported_backends": list(self.unsupported_backends),
            "ambiguous_backends": list(self.ambiguous_backends),
            "stale_backends": list(self.stale_backends),
        }


def _index_backend_entries(
    entries: tuple[dict[str, Any], ...],
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Index entries by exact canonical name and detect internal compare-key collisions."""
    by_name: dict[str, dict[str, Any]] = {}
    first_for_ck: dict[str, str] = {}
    internal_collisions: set[str] = set()
    for entry in entries:
        cname = entry.get("canonical_name") or entry.get("name") or ""
        if not cname:
            continue
        if not isinstance(cname, str):
            cname = str(cname)
        ck = cname.lower() if cname.isascii() else filename_compare_key(cname)
        prev_name = first_for_ck.get(ck)
        if prev_name is None:
            first_for_ck[ck] = cname
        elif prev_name != cname:
            internal_collisions.add(prev_name)
            internal_collisions.add(cname)
        existing = by_name.get(cname)
        if existing is None:
            by_name[cname] = entry
            if int(entry.get("duplicate_count") or 1) > 1 or entry.get("type_conflict"):
                internal_collisions.add(cname)
        else:
            # Never collapse duplicate exact names silently.
            merged = dict(existing)
            merged["duplicate_count"] = int(existing.get("duplicate_count") or 1) + int(
                entry.get("duplicate_count") or 1
            )
            if bool(existing.get("is_dir")) != bool(entry.get("is_dir")):
                merged["type_conflict"] = True
                merged["is_dir"] = True
            merged["size"] = None
            merged["mtime"] = None
            merged["provider_id"] = None
            merged["hashes"] = {}
            by_name[cname] = merged
            internal_collisions.add(cname)
    return by_name, internal_collisions


def _cached_subtrees_compat_equal(
    backend_a: str,
    backend_b: str,
    rel_path: str,
    record_reader: Callable[[str, str], dict[str, Any] | None],
    *,
    rel_path_b: str | None = None,
    local_backend_id: str | None = None,
    _seen: set[tuple[str, str, str]] | None = None,
) -> bool:
    """Compare two complete cached subtrees using exact-first Windows compatibility matching.

    Uses only cached ``DirectoryRecord`` snapshots — zero network I/O.
    Returns False if either side is missing/incomplete/ambiguous/unsupported or differs.
    """
    path_a = rel_path
    path_b = rel_path if rel_path_b is None else rel_path_b
    # Always pass the cloud/remote side first and the local side second to match_sibling_names.
    if local_backend_id is not None and backend_a == local_backend_id and backend_b != local_backend_id:
        backend_a, backend_b = backend_b, backend_a
        path_a, path_b = path_b, path_a
    seen = _seen if _seen is not None else set()
    visit_key = (path_a, path_b, f"{backend_a}\x00{backend_b}")
    if visit_key in seen:
        return True
    seen.add(visit_key)

    rec_a = record_reader(backend_a, path_a)
    rec_b = record_reader(backend_b, path_b)
    if rec_a is None or rec_b is None:
        return False
    if not rec_a.get("complete") or not rec_b.get("complete"):
        return False
    if rec_a.get("presence") != PRESENCE_PRESENT or rec_b.get("presence") != PRESENCE_PRESENT:
        return False
    if rec_a.get("has_internal_ambiguity") or rec_b.get("has_internal_ambiguity"):
        return False
    digest_a = rec_a.get("subtree_digest")
    digest_b = rec_b.get("subtree_digest")
    if digest_a and digest_b and digest_a == digest_b:
        return True
    # O(1) short-circuit: two complete subtrees cannot be name/type/size equal if
    # their recursive byte totals or file counts differ.
    if rec_a.get("size") != rec_b.get("size") or rec_a.get("file_count") != rec_b.get("file_count"):
        return False

    entries_a, coll_a = _index_backend_entries(tuple(rec_a.get("normalized_entries") or ()))
    entries_b, coll_b = _index_backend_entries(tuple(rec_b.get("normalized_entries") or ()))
    if coll_a or coll_b:
        return False
    if len(entries_a) != len(entries_b):
        return False

    sibling_match = match_sibling_names(entries_a.keys(), entries_b.keys())
    if sibling_match.ambiguous:
        return False
    matched = sibling_match.matched_names()
    if len(matched) != len(entries_a) or len(set(matched.values())) != len(entries_b):
        return False

    for name_a, name_b in matched.items():
        ea = entries_a[name_a]
        eb = entries_b[name_b]
        if ea.get("unsupported") or eb.get("unsupported"):
            return False
        if not ea.get("readable", True) or not eb.get("readable", True):
            return False
        if bool(ea.get("is_dir")) != bool(eb.get("is_dir")):
            return False
        if bool(ea.get("is_dir")):
            child_rel_a = str(ea.get("rel_path") or child_canonical_path(path_a, name_a))
            child_rel_b = str(eb.get("rel_path") or child_canonical_path(path_b, name_b))
            if not _cached_subtrees_compat_equal(
                backend_a,
                backend_b,
                child_rel_a,
                record_reader,
                rel_path_b=child_rel_b,
                local_backend_id=local_backend_id,
                _seen=seen,
            ):
                return False
        else:
            if ea.get("size") is None or eb.get("size") is None or int(ea["size"]) != int(eb["size"]):
                return False
    return True


def _direct_entries_provably_differ(
    entries_a: list[dict[str, Any]],
    entries_b: list[dict[str, Any]],
) -> bool:
    """Return True if two direct listings already prove a name/type/size difference."""
    idx_a, coll_a = _index_backend_entries(tuple(entries_a))
    idx_b, coll_b = _index_backend_entries(tuple(entries_b))
    if coll_a or coll_b:
        return False
    sibling_match = match_sibling_names(idx_a.keys(), idx_b.keys())
    if sibling_match.ambiguous:
        return True
    matched = sibling_match.matched_names()
    if len(matched) != len(idx_a) or len(set(matched.values())) != len(idx_b):
        return True
    for name_a, name_b in matched.items():
        ea = idx_a[name_a]
        eb = idx_b[name_b]
        if bool(ea.get("is_dir")) != bool(eb.get("is_dir")):
            return True
        if not bool(ea.get("is_dir")):
            if ea.get("size") is not None and eb.get("size") is not None and int(ea["size"]) != int(eb["size"]):
                return True
    return False


def assign_recursive_equality_groups(
    *,
    backends: tuple[BackendConfig, ...],
    rel_path: str,
    replicas: Mapping[str, dict[str, Any]],
    local_backend_id: str | None,
    record_reader: Callable[[str, str], dict[str, Any] | None] | None = None,
) -> dict[str, list[str]]:
    """Assign deterministic A/B/C recursive folder equality groups across complete present replicas.

    Shared by both ``compare_folder_replicas`` (browse listing) and
    ``poll_folder_info_for_backend`` (folder-info poll) so both endpoints apply
    identical exact-digest + local-only compatibility-matching rules.
    """
    group_representatives: list[tuple[str, str, dict[str, Any]]] = []
    equality_groups: dict[str, list[str]] = {}

    for cfg in backends:
        bid = cfg.backend_id
        rep = replicas.get(bid)
        if rep is None:
            continue
        digest = rep.get("_subtree_digest") if "_subtree_digest" in rep else rep.get("subtree_digest")
        has_ambig = bool(rep.get("has_internal_ambiguity", False))
        if (
            rep.get("state") != PRESENCE_PRESENT
            or not rep.get("complete")
            or not digest
            or has_ambig
        ):
            rep["equality_group"] = None
            continue
        matched_group: str | None = None
        for grp_label, rep_bid, rep_exemplar in group_representatives:
            ex_digest = (
                rep_exemplar.get("_subtree_digest")
                if "_subtree_digest" in rep_exemplar
                else rep_exemplar.get("subtree_digest")
            )
            group_digests = {
                (
                    replicas[m].get("_subtree_digest")
                    if "_subtree_digest" in replicas[m]
                    else replicas[m].get("subtree_digest")
                )
                for m in equality_groups.get(grp_label, ())
                if m in replicas
            }
            group_digests.discard(None)
            if digest == ex_digest or digest in group_digests:
                matched_group = grp_label
                break
            non_local_in_group = [m for m in equality_groups.get(grp_label, ()) if m != local_backend_id]
            totals_match = (
                rep.get("recursive_size") == rep_exemplar.get("recursive_size")
                and rep.get("file_count") == rep_exemplar.get("file_count")
            )
            can_compat_join = (
                totals_match
                and (rep_bid == local_backend_id or bid == local_backend_id)
                and (bid == local_backend_id or not non_local_in_group)
            )
            if (
                can_compat_join
                and record_reader is not None
                and _cached_subtrees_compat_equal(
                    rep_bid,
                    bid,
                    str(rep_exemplar.get("_entry_rel") or rel_path),
                    record_reader,
                    rel_path_b=str(rep.get("_entry_rel") or rel_path),
                    local_backend_id=local_backend_id,
                )
            ):
                matched_group = grp_label
                break
        if matched_group is None:
            matched_group = _group_label(len(group_representatives))
            group_representatives.append((matched_group, bid, rep))
            equality_groups[matched_group] = []
        rep["equality_group"] = matched_group
        equality_groups[matched_group].append(bid)

    return equality_groups


def compare_folder_replicas(
    *,
    backends: tuple[BackendConfig, ...],
    rel_path: str,
    active_backend_id: str,
    local_backend_id: str | None,
    directory_states: Mapping[str, BackendDirectorySnapshot],
    child_folder_records: Mapping[str, Mapping[str, dict[str, Any]]] | None = None,
    record_reader: Callable[[str, str], dict[str, Any] | None] | None = None,
    active_only: bool = False,
) -> list[dict[str, Any]]:
    """Build deterministic merged canonical rows and multi-backend comparison state.

    Canonical row names and equality-group assignments are strictly independent
    of ``active_backend_id``.
    """
    # Deterministic canonical precedence: non-local backends in stable registry order, then local.
    canonical_order = tuple(b for b in backends if not b.is_local) + tuple(b for b in backends if b.is_local)

    indexed_by_backend: dict[str, dict[str, dict[str, Any]]] = {}
    collisions_by_backend: dict[str, set[str]] = {}
    for cfg in backends:
        bid = cfg.backend_id
        dstate = directory_states.get(bid)
        if dstate is not None and dstate.presence in {PRESENCE_PRESENT, PRESENCE_STALE}:
            idx, colls = _index_backend_entries(dstate.entries)
            indexed_by_backend[bid] = idx
            collisions_by_backend[bid] = colls
        else:
            indexed_by_backend[bid] = {}
            collisions_by_backend[bid] = set()

    # Canonical rows: canonical_name -> {backend_id -> entry dict}
    # Ambiguous compatibility bindings: canonical_name -> set of backend_ids marked ambiguous
    canonical_rows: dict[str, dict[str, dict[str, Any]]] = {}
    compat_ambiguous: dict[str, set[str]] = {}
    reserved_entries: dict[str, set[str]] = {cfg.backend_id: set() for cfg in backends}

    # Pass 1: Exact-first sibling reservation across all backends in canonical order.
    for cfg in canonical_order:
        bid = cfg.backend_id
        for cname, entry in indexed_by_backend[bid].items():
            row_map = canonical_rows.setdefault(cname, {})
            if bid not in row_map:
                row_map[bid] = entry
                reserved_entries[bid].add(cname)

    # Pass 2: Unambiguous compatibility matching for unreserved entries (primarily
    # local Windows-renamed files matching cloud canonical names).
    # Only entries without internal collisions and rows without an existing binding
    # for that backend may participate.
    local_backends = tuple(cfg for cfg in canonical_order if cfg.is_local)
    if local_backends:
        non_local_ids = tuple(b.backend_id for b in backends if not b.is_local)
        cloud_canonical_names: list[str] | None = None
        for cfg in local_backends:
            bid = cfg.backend_id
            collisions_for_bid = collisions_by_backend[bid]
            unreserved_local = [
                name
                for name in indexed_by_backend[bid]
                if name not in collisions_for_bid
                and len(canonical_rows.get(name, ())) == 1
                and bid in canonical_rows[name]
            ]
            if not unreserved_local:
                continue
            if cloud_canonical_names is None:
                cloud_canonical_names = [
                    cname
                    for cname, row_map in canonical_rows.items()
                    if any(nlid in row_map for nlid in non_local_ids)
                ]
            candidate_cloud = [
                cname
                for cname in cloud_canonical_names
                if bid not in canonical_rows[cname]
            ]
            if not candidate_cloud:
                continue
            sibling_match = match_sibling_names(candidate_cloud, unreserved_local)
            for amb in sibling_match.ambiguous:
                for rname in amb.remote_names:
                    compat_ambiguous.setdefault(rname, set()).add(bid)
                for lname in amb.local_names:
                    compat_ambiguous.setdefault(lname, set()).add(bid)
            for cloud_name, local_name in sibling_match.matched_names().items():
                if bid in canonical_rows[cloud_name]:
                    continue
                entry = indexed_by_backend[bid][local_name]
                canonical_rows[cloud_name][bid] = entry
                # Remove the standalone local-only row now that it merged unambiguously.
                standalone = canonical_rows.get(local_name)
                if standalone is not None and len(standalone) == 1 and bid in standalone:
                    canonical_rows.pop(local_name, None)

    folder_records_map = child_folder_records or {}
    merged_rows: list[dict[str, Any]] = []

    # Precompute loop-invariant per-backend metadata so large folders (tens of thousands
    # of rows) avoid repeating registry/snapshot/presence lookups on every row.
    _NON_LISTED_PRESENCES = {
        PRESENCE_ERROR,
        PRESENCE_UNSUPPORTED,
        PRESENCE_AMBIGUOUS,
        PRESENCE_UNKNOWN,
        PRESENCE_MISSING,
    }
    backend_specs: list[tuple[Any, ...]] = []
    backend_ids = tuple(cfg.backend_id for cfg in backends)
    num_backends = len(backends)
    for cfg in backends:
        bid = cfg.backend_id
        dstate = directory_states.get(bid)
        readable = bool(cfg.capabilities.readable)
        dir_presence = dstate.presence if dstate is not None else PRESENCE_UNKNOWN
        is_non_listed = dir_presence in _NON_LISTED_PRESENCES
        is_stale_dir = dir_presence == PRESENCE_STALE or (dstate is not None and dstate.stale)
        dstate_cached_at = dstate.cached_at if dstate is not None else None
        dstate_error = dstate.error if dstate is not None else None
        folder_bucket = folder_records_map.get(bid) or {}
        backend_specs.append((
            bid,
            cfg.label,
            cfg.short_label,
            readable,
            is_non_listed,
            dir_presence,
            is_stale_dir,
            dstate_cached_at,
            dstate_error,
            folder_bucket,
        ))

    metadata_order_list: list[str] = []
    for candidate_id in (active_backend_id, local_backend_id, *backend_ids):
        if candidate_id and candidate_id not in metadata_order_list:
            metadata_order_list.append(candidate_id)
    metadata_order = tuple(metadata_order_list)
    has_compat_ambiguous = bool(compat_ambiguous)
    rel_prefix = f"{rel_path}/" if rel_path else ""

    for cname in sorted(canonical_rows.keys(), key=lambda s: (s.casefold(), s)):
        row_bindings = canonical_rows[cname]
        if "/" not in cname and "\\" not in cname and "%" not in cname:
            child_rel = f"{rel_prefix}{cname}" if rel_prefix else cname
        else:
            child_rel = child_canonical_path(rel_path, cname)

        # Build per-replica state in stable registry order.
        replicas: dict[str, dict[str, Any]] = {}
        dir_extras: dict[str, tuple[str, str | None, bool, dict[str, Any] | None]] | None = None
        present_dir_flags: set[bool] = set()
        entry_type_conflict = False
        amb_set = compat_ambiguous.get(cname) if has_compat_ambiguous else None

        for (
            bid,
            cfg_label,
            cfg_short_label,
            readable,
            is_non_listed,
            dir_presence,
            is_stale_dir,
            dstate_cached_at,
            dstate_error,
            folder_bucket,
        ) in backend_specs:
            entry = row_bindings.get(bid)

            if not readable:
                replicas[bid] = {
                    "backend_id": bid,
                    "label": cfg_label,
                    "short_label": cfg_short_label,
                    "state": PRESENCE_UNSUPPORTED,
                    "is_dir": None,
                    "exact_name": None,
                    "size": None,
                    "mtime": None,
                    "provider_id": None,
                    "hashes": {},
                    "equality_group": None,
                    "complete": False,
                    "partial": False,
                    "error": None,
                    "reason": "backend_not_readable",
                    "cached_at": None,
                    "file_count": None,
                    "recursive_size": None,
                }
                continue

            if is_non_listed:
                replicas[bid] = {
                    "backend_id": bid,
                    "label": cfg_label,
                    "short_label": cfg_short_label,
                    "state": dir_presence,
                    "is_dir": None,
                    "exact_name": None,
                    "size": None,
                    "mtime": None,
                    "provider_id": None,
                    "hashes": {},
                    "equality_group": None,
                    "complete": dir_presence == PRESENCE_MISSING,
                    "partial": False,
                    "error": dstate_error,
                    "reason": dstate_error if dir_presence != PRESENCE_MISSING else None,
                    "cached_at": dstate_cached_at,
                    "file_count": None,
                    "recursive_size": None,
                }
                continue

            # Directory itself was listed (present or stale).
            if entry is None:
                if amb_set is not None and bid in amb_set:
                    replicas[bid] = {
                        "backend_id": bid,
                        "label": cfg_label,
                        "short_label": cfg_short_label,
                        "state": PRESENCE_AMBIGUOUS,
                        "is_dir": None,
                        "exact_name": None,
                        "size": None,
                        "mtime": None,
                        "provider_id": None,
                        "hashes": {},
                        "equality_group": None,
                        "complete": False,
                        "partial": False,
                        "error": None,
                        "reason": "ambiguous_name_collision",
                        "cached_at": dstate_cached_at,
                        "file_count": None,
                        "recursive_size": None,
                    }
                    continue
                replicas[bid] = {
                    "backend_id": bid,
                    "label": cfg_label,
                    "short_label": cfg_short_label,
                    "state": PRESENCE_STALE if is_stale_dir else PRESENCE_MISSING,
                    "is_dir": None,
                    "exact_name": None,
                    "size": None,
                    "mtime": None,
                    "provider_id": None,
                    "hashes": {},
                    "equality_group": None,
                    "complete": not is_stale_dir,
                    "partial": False,
                    "error": dstate_error if is_stale_dir else None,
                    "reason": "stale_parent_listing" if is_stale_dir else None,
                    "cached_at": dstate_cached_at,
                    "file_count": None,
                    "recursive_size": None,
                }
                continue

            is_dir = bool(entry.get("is_dir"))
            raw_tc = bool(entry.get("type_conflict"))
            if raw_tc:
                entry_type_conflict = True
            dup_count = entry.get("duplicate_count")
            is_dup = (dup_count is not None and int(dup_count) > 1) or raw_tc
            is_compat_amb = amb_set is not None and bid in amb_set

            if is_dup or is_compat_amb:
                r_state = PRESENCE_AMBIGUOUS
                reason = "duplicate_exact_siblings" if is_dup else "ambiguous_name_collision"
            elif entry.get("unsupported"):
                r_state = PRESENCE_UNSUPPORTED
                reason = str(entry.get("unsupported_reason") or "unsupported_entry")
            elif not entry.get("readable", True):
                r_state = PRESENCE_ERROR
                reason = "entry_unreadable"
            elif is_stale_dir:
                r_state = PRESENCE_STALE
                reason = "stale_listing"
            else:
                r_state = PRESENCE_PRESENT
                reason = None

            rec_complete = False
            rec_partial = False
            rec_size: int | None = None
            rec_count: int | None = None
            rec_mtime = entry.get("mtime")
            rec_error: str | None = dstate_error if is_stale_dir else None
            rec_cached_at = dstate_cached_at

            if not is_dir:
                rec_complete = r_state == PRESENCE_PRESENT and entry.get("size") is not None
            else:
                entry_rel = str(entry.get("rel_path") or child_rel)
                child_rec: dict[str, Any] | None = None
                if r_state == PRESENCE_PRESENT and folder_bucket:
                    child_rec = folder_bucket.get(entry_rel)
                    if child_rec is None and entry_rel != child_rel:
                        child_rec = folder_bucket.get(child_rel)
                rec_digest: str | None = None
                rec_has_compat = False
                if child_rec is not None:
                    c_presence = child_rec.get("presence", PRESENCE_PRESENT)
                    if c_presence == PRESENCE_MISSING:
                        r_state = PRESENCE_MISSING
                        rec_complete = True
                        rec_mtime = None
                        reason = None
                    elif c_presence == PRESENCE_ERROR:
                        r_state = PRESENCE_ERROR
                        rec_error = child_rec.get("last_error") or "folder_listing_failed"
                    elif c_presence == PRESENCE_UNSUPPORTED:
                        r_state = PRESENCE_UNSUPPORTED
                        reason = child_rec.get("last_error") or "unsupported_folder"
                    elif c_presence == PRESENCE_AMBIGUOUS or (
                        bool(child_rec.get("complete")) and bool(child_rec.get("has_internal_ambiguity"))
                    ):
                        r_state = PRESENCE_AMBIGUOUS
                        reason = child_rec.get("last_error") or "ambiguous_folder"
                        rec_size = child_rec.get("size")
                        rec_count = child_rec.get("file_count")
                        if child_rec.get("newest_mtime") is not None:
                            rec_mtime = child_rec.get("newest_mtime")
                        rec_has_compat = bool(child_rec.get("has_compat_names", False))
                    else:
                        rec_size = child_rec.get("size")
                        rec_count = child_rec.get("file_count")
                        if child_rec.get("newest_mtime") is not None:
                            rec_mtime = child_rec.get("newest_mtime")
                        rec_has_compat = bool(child_rec.get("has_compat_names", False))
                        if (
                            bool(child_rec.get("complete"))
                            and not bool(child_rec.get("has_internal_ambiguity"))
                            and child_rec.get("subtree_digest")
                        ):
                            rec_complete = True
                            rec_digest = str(child_rec["subtree_digest"])
                        elif bool(child_rec.get("complete")):
                            # Walk finished cleanly, but subtree cannot be digested (e.g. unsupported/unknown-size child).
                            # Terminal non-comparable state: never leave in pending_backends.
                            r_state = PRESENCE_UNSUPPORTED
                            reason = child_rec.get("last_error") or "non_comparable_subtree"
                        else:
                            rec_partial = True
                    if child_rec.get("cached_at") is not None:
                        rec_cached_at = child_rec.get("cached_at")
                if dir_extras is None:
                    dir_extras = {}
                dir_extras[bid] = (entry_rel, rec_digest, rec_has_compat, child_rec)

            if r_state == PRESENCE_PRESENT or r_state == PRESENCE_STALE:
                present_dir_flags.add(is_dir)

            raw_hashes = entry.get("hashes")
            replicas[bid] = {
                "backend_id": bid,
                "label": cfg_label,
                "short_label": cfg_short_label,
                "state": r_state,
                "is_dir": is_dir,
                "exact_name": str(entry.get("exact_name") or cname),
                "size": None if is_dir else entry.get("size"),
                "mtime": rec_mtime,
                "provider_id": entry.get("provider_id"),
                "hashes": dict(raw_hashes) if raw_hashes else {},
                "equality_group": None,
                "complete": rec_complete,
                "partial": rec_partial,
                "error": rec_error,
                "reason": reason,
                "cached_at": rec_cached_at,
                "file_count": rec_count,
                "recursive_size": rec_size,
            }

        # Apply active_only filter strictly: confirmed presence on active backend only.
        if active_only:
            active_rep = replicas.get(active_backend_id)
            if active_rep is None or active_rep["state"] != PRESENCE_PRESENT:
                continue

        type_conflict = len(present_dir_flags) > 1 or entry_type_conflict

        # Assign deterministic equality groups (A, B, C, ...) in stable registry order.
        # Only replicas with state == "present" and complete == True qualify.
        group_representatives: list[tuple[str, str, dict[str, Any]]] = []
        equality_groups: dict[str, list[str]] = {}

        for bid in backend_ids:
            rep = replicas[bid]
            if rep["state"] != PRESENCE_PRESENT or not rep["complete"]:
                continue
            rep_is_dir = bool(rep["is_dir"])
            matched_group: str | None = None
            for grp_label, rep_bid, rep_exemplar in group_representatives:
                if bool(rep_exemplar["is_dir"]) != rep_is_dir:
                    continue
                if not rep_is_dir:
                    r_sz = rep["size"]
                    e_sz = rep_exemplar["size"]
                    if r_sz is not None and e_sz is not None and int(r_sz) == int(e_sz):
                        matched_group = grp_label
                        break
                else:
                    extra1 = dir_extras.get(bid) if dir_extras is not None else None
                    extra2 = dir_extras.get(rep_bid) if dir_extras is not None else None
                    d1 = extra1[1] if extra1 is not None else None
                    d2 = extra2[1] if extra2 is not None else None
                    group_digests = {
                        dir_extras[m][1]
                        for m in equality_groups.get(grp_label, ())
                        if dir_extras is not None and m in dir_extras and dir_extras[m][1] is not None
                    }
                    if d1 and ((d2 and d1 == d2) or d1 in group_digests):
                        matched_group = grp_label
                        break
                    non_local_in_group = [m for m in equality_groups.get(grp_label, ()) if m != local_backend_id]
                    totals_match = (
                        rep.get("recursive_size") == rep_exemplar.get("recursive_size")
                        and rep.get("file_count") == rep_exemplar.get("file_count")
                    )
                    can_compat_join = (
                        totals_match
                        and (rep_bid == local_backend_id or bid == local_backend_id)
                        and (bid == local_backend_id or not non_local_in_group)
                    )
                    if (
                        can_compat_join
                        and record_reader is not None
                        and _cached_subtrees_compat_equal(
                            rep_bid,
                            bid,
                            str((extra2[0] if extra2 is not None else "") or child_rel),
                            record_reader,
                            rel_path_b=str((extra1[0] if extra1 is not None else "") or child_rel),
                            local_backend_id=local_backend_id,
                        )
                    ):
                        matched_group = grp_label
                        break
            if matched_group is None:
                matched_group = _group_label(len(group_representatives))
                group_representatives.append((matched_group, bid, rep))
                equality_groups[matched_group] = []
            rep["equality_group"] = matched_group
            equality_groups[matched_group].append(bid)

        pending_backends: list[str] = []
        error_backends: list[str] = []
        missing_backends: list[str] = []
        unsupported_backends: list[str] = []
        ambiguous_backends: list[str] = []
        stale_backends: list[str] = []
        present_backends: list[str] = []
        has_any_partial = False
        for bid in backend_ids:
            rep = replicas[bid]
            rstate = rep["state"]
            if rep["partial"]:
                has_any_partial = True
            if rstate == PRESENCE_PRESENT:
                present_backends.append(bid)
                if rep["is_dir"] and not rep["complete"]:
                    pending_backends.append(bid)
            elif rstate == PRESENCE_MISSING:
                missing_backends.append(bid)
            elif rstate == PRESENCE_UNKNOWN:
                pending_backends.append(bid)
            elif rstate == PRESENCE_ERROR:
                error_backends.append(bid)
            elif rstate == PRESENCE_UNSUPPORTED:
                unsupported_backends.append(bid)
            elif rstate == PRESENCE_AMBIGUOUS:
                ambiguous_backends.append(bid)
            elif rstate == PRESENCE_STALE:
                stale_backends.append(bid)

        comp_complete = (
            not pending_backends
            and not error_backends
            and not stale_backends
        )

        # Early known difference detection even while some backends are still loading/partial.
        known_diff = bool(
            type_conflict
            or len(equality_groups) > 1
            or (present_backends and missing_backends)
        )
        if not known_diff and not comp_complete and dir_extras is not None:
            # Check if two present folder replicas already have direct normalized_entries that differ.
            direct_folder_lists = [
                (bid, dir_extras[bid][3].get("normalized_entries"))
                for bid in present_backends
                if bid in dir_extras and dir_extras[bid][3] is not None and dir_extras[bid][3].get("normalized_entries") is not None
            ]
            if len(direct_folder_lists) >= 2:
                base_entries = direct_folder_lists[0][1]
                for _, other_entries in direct_folder_lists[1:]:
                    if _direct_entries_provably_differ(base_entries, other_entries):
                        known_diff = True
                        break

        all_equal = bool(
            comp_complete
            and not type_conflict
            and not ambiguous_backends
            and not unsupported_backends
            and not missing_backends
            and len(equality_groups) == 1
            and len(next(iter(equality_groups.values()), ())) == num_backends
        )

        comparison_dict = {
            "policy": COMPARISON_POLICY,
            "content_identity": False,
            "complete": comp_complete,
            "partial": has_any_partial or (not comp_complete and bool(equality_groups or known_diff)),
            "all_equal": all_equal,
            "known_diff": known_diff,
            "type_conflict": type_conflict,
            "ambiguous": bool(ambiguous_backends),
            "equality_groups": equality_groups,
            "pending_backends": pending_backends,
            "error_backends": error_backends,
            "missing_backends": missing_backends,
            "unsupported_backends": unsupported_backends,
            "ambiguous_backends": ambiguous_backends,
            "stale_backends": stale_backends,
        }

        # Metadata attribution: active backend -> local fallback -> first present/stale in registry order.
        metadata_source: str | None = None
        for candidate_id in metadata_order:
            cand_rep = replicas.get(candidate_id)
            if cand_rep is not None and (cand_rep["state"] == PRESENCE_PRESENT or cand_rep["state"] == PRESENCE_STALE):
                metadata_source = candidate_id
                break
        if metadata_source is None:
            for bid in backend_ids:
                if replicas[bid]["state"] == PRESENCE_AMBIGUOUS:
                    metadata_source = bid
                    break

        active_rep = replicas.get(active_backend_id)
        local_rep = replicas.get(local_backend_id) if local_backend_id else None
        active_is_readable = active_rep is not None and (active_rep["state"] == PRESENCE_PRESENT or active_rep["state"] == PRESENCE_STALE)
        local_fallback_readable = (
            local_rep is not None
            and local_backend_id != active_backend_id
            and local_rep["state"] == PRESENCE_PRESENT
        )
        readable_in_active_view = active_is_readable or local_fallback_readable
        read_source = (
            active_backend_id
            if active_is_readable
            else (local_backend_id if local_fallback_readable else None)
        )

        meta_rep = replicas.get(metadata_source) if metadata_source else None
        if meta_rep is not None and meta_rep["is_dir"] is not None:
            row_is_dir = bool(meta_rep["is_dir"])
        else:
            row_is_dir = False
            for r in replicas.values():
                if r["is_dir"]:
                    row_is_dir = True
                    break
        row_size = (
            meta_rep["recursive_size"]
            if (meta_rep is not None and row_is_dir)
            else (meta_rep["size"] if meta_rep is not None else None)
        )
        row_mtime = meta_rep["mtime"] if meta_rep is not None else None

        merged_rows.append({
            "name": cname,
            "path": child_rel,
            "is_dir": row_is_dir,
            "type_conflict": type_conflict,
            "ambiguous": bool(ambiguous_backends),
            "size": row_size,
            "mtime": row_mtime,
            "metadata_source": metadata_source,
            "readable_in_active_view": readable_in_active_view,
            "read_source": read_source,
            "replicas": replicas,
            "comparison": comparison_dict,
        })

    return merged_rows
