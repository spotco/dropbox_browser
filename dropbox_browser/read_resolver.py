"""Explicit immutable read request context and single multi-backend read resolver.

Phase 1 invariants:
- No process-global mutable active backend; every read resolves from an explicit
  immutable ``ReadRequestContext``.
- Unknown or malformed backend IDs fail closed (HTTP 400); never silently target
  the default backend.
- Ordinary non-strict cloud reads prefer the requested backend, then fall back
  ONLY to the configured local backend if unambiguous. Never fall back to
  another cloud backend.
- Strict mode (``strict=1``, pinned reads, legacy ``source=remote``/``source=local``)
  never falls back.
- Ambiguous and unsupported paths fail closed without fallback.
- Pinned reads verify ``pinned_backend`` and optional ``pinned_version`` so
  ranged streams, previews, and internal FFmpeg loopback reads never switch
  backends or splice different file versions mid-stream.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
from http import HTTPStatus
from pathlib import Path
import stat
import threading
from typing import Any, Literal

from .backends import (
    BackendRegistry,
    BaseBackendAdapter,
    LocalBackendAdapter,
    RcloneBackendAdapter,
    rclone_lsjson_flags_for_adapter,
)
from .browse_service import (
    live_lsjson_with_retry,
    publish_listing_cache,
    remote_siblings,
)
from .artifact_identity import normalize_typed_hashes, ref_from_resolved_source
from .errors import BrowserError
from .index_sync import adapter_changes_kind
from .namekeys import filename_compare_key
from .paths import (
    AmbiguousPathError,
    MissingPathError,
    ResolutionStatus,
    UnsupportedPathError,
    canonical_path,
    child_canonical_path,
    logical_segments,
    parent_canonical_path,
    safe_join_local,
)
from .rclone import is_directory_not_found_message
from .windows_names import resolve_local_source

PrimaryStatus = Literal["ok", "missing", "error"]


@dataclass(frozen=True)
class ReadRequestContext:
    """Explicit immutable read context parsed at the HTTP or service boundary."""

    rel_path: str
    requested_backend_id: str | None = None
    legacy_source: Literal["remote", "local"] | None = None
    strict_source: bool = False
    pinned_backend_id: str | None = None
    pinned_version: str | None = None
    allow_stale_listing: bool = False


@dataclass(frozen=True)
class ResolvedReadSource:
    """Exact resolved file identity pinned for one read/stream/probe operation."""

    requested_backend_id: str
    resolved_backend_id: str
    backend_type: Literal["local", "rclone"]
    backend_fingerprint: str
    canonical_path: str
    logical_segments: tuple[str, ...]
    physical_path: Path | str
    size: int
    source_version: str
    fallback_used: bool = False
    primary_status: PrimaryStatus = "ok"
    modified_time: float | None = None
    hashes: tuple[tuple[str, str], ...] = ()
    content_id: str | None = None
    remote_id: str | None = None

    @property
    def is_local(self) -> bool:
        return self.backend_type == "local"

    @property
    def cache_namespace(self) -> str:
        return f"{self.resolved_backend_id}:{self.backend_fingerprint}"


def _parse_mod_time_seconds(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _attach_content_id(app: Any, resolved: ResolvedReadSource) -> ResolvedReadSource:
    identity_store = getattr(app, "artifact_identity", None)
    if identity_store is not None and resolved.content_id is None:
        cid = identity_store.resolve_content_id(
            ref_from_resolved_source(resolved),
            hashes=resolved.hashes,
        )
        if cid is not None:
            return replace(resolved, content_id=cid)
    return resolved


def _compute_source_version(
    backend_id: str,
    fingerprint: str,
    physical_path: Path | str,
    size: int,
    stamp: str,
) -> str:
    raw = f"{backend_id}\x00{fingerprint}\x00{physical_path}\x00{size}\x00{stamp}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _fresh_backend_directory_listing(
    app: Any,
    adapter: RcloneBackendAdapter,
    rel_dir: str,
    *,
    bypass_cache: bool = False,
    publish_cache: bool = True,
) -> list[dict[str, Any]]:
    registry: BackendRegistry = app.backend_registry
    if adapter.backend_id == registry.default_backend_id and adapter.root == app.remote:
        return app.fresh_directory_listing(
            rel_dir,
            bypass_cache=bypass_cache,
            publish_cache=publish_cache,
        )
    target = adapter.target(rel_dir)
    cache_ns = adapter.cache_namespace
    listing_cache = getattr(app, "listing_cache", None)
    if not bypass_cache and listing_cache is not None:
        cached = listing_cache.get(target, namespace=cache_ns)
        if cached is not None:
            app.cached_identity_listings = getattr(app, "cached_identity_listings", 0) + 1
            return cached
    listing_gen = None
    if publish_cache and listing_cache is not None and hasattr(listing_cache, "generation"):
        listing_gen = listing_cache.generation(target, namespace=cache_ns)
    fetch_key: tuple[Any, ...] | None = None
    fetch_inflight: dict[str, Any] | None = None
    fetch_owner = False
    if not bypass_cache:
        guard = getattr(app, "_listing_fetch_inflight_guard", None)
        inflight_map = getattr(app, "_listing_fetch_inflight", None)
        if guard is None or inflight_map is None:
            guard = threading.Lock()
            inflight_map = {}
            try:
                setattr(app, "_listing_fetch_inflight_guard", guard)
                setattr(app, "_listing_fetch_inflight", inflight_map)
            except Exception:
                guard = None
                inflight_map = None
        if guard is not None and inflight_map is not None:
            fetch_key = (adapter.fingerprint, target, listing_gen, bool(publish_cache))
            with guard:
                fetch_inflight = inflight_map.get(fetch_key)
                if fetch_inflight is None:
                    fetch_inflight = {"event": threading.Event(), "items": None, "error": None}
                    inflight_map[fetch_key] = fetch_inflight
                    fetch_owner = True
            if not fetch_owner and fetch_inflight is not None:
                fetch_inflight["event"].wait()
                if fetch_inflight["error"] is not None:
                    raise fetch_inflight["error"]
                shared_items = fetch_inflight["items"]
                return [dict(item) if isinstance(item, dict) else item for item in shared_items]
    rclone = adapter.rclone or app.rclone
    fc = getattr(app, "folder_cache", None)
    track_io = getattr(fc, "track_io", None) if fc is not None else None
    io_ctx = track_io(backend_id=adapter.backend_id) if callable(track_io) else nullcontext()
    try:
        with io_ctx:
            known_count = (
                listing_cache.known_item_count(target, namespace=cache_ns)
                if listing_cache is not None and hasattr(listing_cache, "known_item_count")
                else None
            )
            items = live_lsjson_with_retry(
                rclone,
                target,
                rel_dir,
                retry_delay_seconds=getattr(app, "listing_retry_delay_seconds", 0.5),
                flight_key=(adapter.fingerprint, listing_gen),
                bypass_singleflight=bypass_cache,
                extra_args=rclone_lsjson_flags_for_adapter(adapter),
                known_item_count=known_count,
            )
        app.live_identity_listings = getattr(app, "live_identity_listings", 0) + 1
        index_db = getattr(app, "index_db", None)
        if publish_cache and index_db is not None:
            _, backend_kind = adapter_changes_kind(adapter)
            try:
                index_db.replace_directory_entries(
                    adapter.backend_id,
                    adapter.fingerprint,
                    rel_dir,
                    items,
                    case_sensitive=bool(adapter.capabilities.case_sensitive),
                    backend_kind=backend_kind,
                )
            except Exception:
                pass
        if publish_cache and listing_cache is not None:
            publish_listing_cache(listing_cache, target, items, listing_gen, namespace=cache_ns)
        if fetch_owner and fetch_inflight is not None:
            fetch_inflight["items"] = items
        return items
    except BaseException as exc:
        if fetch_owner and fetch_inflight is not None:
            fetch_inflight["error"] = exc
        raise
    finally:
        if fetch_owner and fetch_inflight is not None:
            fetch_inflight["event"].set()
            guard = getattr(app, "_listing_fetch_inflight_guard", None)
            inflight_map = getattr(app, "_listing_fetch_inflight", None)
            if guard is not None and inflight_map is not None:
                with guard:
                    if fetch_key is not None and inflight_map.get(fetch_key) is fetch_inflight:
                        inflight_map.pop(fetch_key, None)


def _resolved_from_rclone_item(
    adapter: RcloneBackendAdapter,
    resolved_rel: str,
    item: dict[str, Any],
    *,
    requested_backend_id: str,
) -> ResolvedReadSource:
    remote_path = adapter.target(resolved_rel)
    size_val = item.get("Size")
    size_int = int(size_val)
    mod_time = str(item.get("ModTime") or "")
    item_id = str(item.get("ID") or "")
    raw_hashes = item.get("Hashes") if isinstance(item.get("Hashes"), dict) else None
    norm_hashes = normalize_typed_hashes(raw_hashes)
    stamp = f"{item_id}|{mod_time}"
    version = _compute_source_version(
        adapter.backend_id,
        adapter.fingerprint,
        remote_path,
        size_int,
        stamp,
    )
    return ResolvedReadSource(
        requested_backend_id=requested_backend_id,
        resolved_backend_id=adapter.backend_id,
        backend_type="rclone",
        backend_fingerprint=adapter.fingerprint,
        canonical_path=resolved_rel,
        logical_segments=tuple(logical_segments(resolved_rel)),
        physical_path=remote_path,
        size=size_int,
        source_version=version,
        fallback_used=False,
        primary_status="ok",
        modified_time=_parse_mod_time_seconds(mod_time),
        hashes=norm_hashes,
        remote_id=(item_id or None),
    )


def _try_resolve_via_index_or_stat(
    app: Any,
    adapter: RcloneBackendAdapter,
    rel_path: str,
    *,
    requested_backend_id: str,
    allow_stale_listing: bool = False,
) -> tuple[ResolvedReadSource | None, bool]:
    """Fast O(1) resolution via SQLite IndexDB, with O(1) ``rclone lsjson --stat`` fallback on cold miss.

    Returns ``(resolved_source_or_none, had_indexed_miss)``. When ``had_indexed_miss``
    is True and no live ``--stat`` resolution occurred (e.g. strict Drive reads), the
    caller must revalidate against a live remote listing rather than reading the same
    stale SQLite listing again.
    """
    index_db = getattr(app, "index_db", None)
    parent_rel = parent_canonical_path(rel_path)
    case_sensitive = bool(adapter.capabilities.case_sensitive)
    _, backend_kind = adapter_changes_kind(adapter)
    listing_cache = getattr(app, "listing_cache", None)
    listing_ttl = float(getattr(listing_cache, "ttl_seconds", 1800.0) or 1800.0) if listing_cache is not None else None
    had_indexed_miss = False

    if index_db is not None:
        # Check authoritative cursor scopes ('root', 'folder') first; only consult 'lsjson'
        # mirrors when ListingCache is not warm and has not been invalidated since synced_at.
        indexed, scope_kind, synced_at = index_db.has_indexed_scope(
            adapter.backend_id,
            adapter.fingerprint,
            parent_rel,
            case_sensitive=case_sensitive,
            max_lsjson_age_seconds=None,
        )
        if not indexed and listing_cache is not None:
            get_sibs = getattr(listing_cache, "get_siblings_map", None)
            target_parent = adapter.target(parent_rel)
            warm_in_listing_cache = callable(get_sibs) and get_sibs(target_parent, namespace=adapter.cache_namespace) is not None
            if not warm_in_listing_cache:
                max_lsjson_age = -1.0 if allow_stale_listing else listing_ttl
                ls_indexed, ls_scope, ls_synced_at = index_db.has_indexed_scope(
                    adapter.backend_id,
                    adapter.fingerprint,
                    parent_rel,
                    case_sensitive=case_sensitive,
                    max_lsjson_age_seconds=max_lsjson_age,
                )
                if ls_indexed and ls_scope == "lsjson":
                    inv_fn = getattr(listing_cache, "_invalidated_at", None)
                    inv_at = inv_fn(target_parent, namespace=adapter.cache_namespace) if callable(inv_fn) else None
                    if inv_at is None or (ls_synced_at is not None and ls_synced_at > inv_at):
                        indexed, scope_kind, synced_at = True, ls_scope, ls_synced_at
        if indexed:
            status, item = index_db.lookup_entry(
                adapter.backend_id,
                adapter.fingerprint,
                rel_path,
                case_sensitive=case_sensitive,
                backend_kind=backend_kind,
            )
            if status == "ambiguous":
                raise AmbiguousPathError(f"Remote path is ambiguous: more than one entry matches {rel_path!r}.")
            if status == "ok" and item is not None:
                if bool(item.get("IsDir")):
                    raise MissingPathError("Remote file not found.")
                if item.get("Size") is not None:
                    resolved_rel = str(item.get("_rel_path") or rel_path)
                    app.cached_identity_listings = getattr(app, "cached_identity_listings", 0) + 1
                    return _resolved_from_rclone_item(
                        adapter,
                        resolved_rel,
                        item,
                        requested_backend_id=requested_backend_id,
                    ), False
            elif status == "missing":
                had_indexed_miss = True
            # On indexed miss, do NOT return 404 without live revalidation (e.g. newly uploaded
            # Camera Uploads or Drive files before the next delta poll): fall through to O(1)
            # lsjson --stat (Dropbox) or live parent listing (Drive duplicate safety).

    # Cold miss O(1) stat fallback: avoids listing a 27k+ parent directory when neither
    # SQLite nor ListingCache has the parent folder. Only used on backends that cannot have
    # duplicate same-parent names (e.g. Dropbox) or during interactive stale-allowed thumbnail
    # reads, and only when the rclone client supports the stat fast path.
    rclone = adapter.rclone or app.rclone
    if not getattr(rclone, "supports_stat_fast_path", False):
        return None, had_indexed_miss
    if backend_kind == "drive" and not allow_stale_listing:
        # Strict Drive reads require sibling ambiguity detection via live parent listing.
        return None, had_indexed_miss
    # Skip stat if parent listing is already warm in ListingCache (in-memory O(1) lookup),
    # unless we already missed in SQLite and need live revalidation.
    if not had_indexed_miss and listing_cache is not None:
        get_sibs = getattr(listing_cache, "get_siblings_map", None)
        target_parent = adapter.target(parent_rel)
        if callable(get_sibs) and get_sibs(target_parent, namespace=adapter.cache_namespace) is not None:
            return None, False

    remote_path = adapter.target(rel_path)
    try:
        stat_flags = rclone_lsjson_flags_for_adapter(adapter)
        stat_item = rclone.stat(
            remote_path,
            include_hash=bool(adapter.capabilities.hash_algorithms),
            include_modtime=True,
            extra_args=stat_flags,
        )
    except (BrowserError, TypeError, ValueError):
        return None, had_indexed_miss
    if not isinstance(stat_item, dict) or stat_item.get("IsDir") or stat_item.get("Size") is None:
        return None, had_indexed_miss
    stat_name = str(stat_item.get("Name") or "")
    resolved_rel = (
        child_canonical_path(parent_rel, stat_name)
        if stat_name and "/" not in stat_name and "\\" not in stat_name
        else rel_path
    )
    if index_db is not None:
        try:
            index_db.patch_entry(
                adapter.backend_id,
                adapter.fingerprint,
                resolved_rel,
                stat_item,
                case_sensitive=case_sensitive,
                backend_kind=backend_kind,
            )
        except Exception:
            pass
    return _resolved_from_rclone_item(
        adapter,
        resolved_rel,
        stat_item,
        requested_backend_id=requested_backend_id,
    ), False


def _resolve_rclone_file(
    app: Any,
    adapter: RcloneBackendAdapter,
    rel_path: str,
    *,
    requested_backend_id: str,
    bypass_cache: bool = False,
    publish_cache: bool = True,
    allow_stale_listing: bool = False,
) -> ResolvedReadSource:
    if not rel_path:
        raise MissingPathError("Remote file not found.")
    # Validate canonical path and rclone-addressability up front.
    adapter.target(rel_path)
    had_indexed_miss = False
    if not bypass_cache:
        fast_resolved, had_indexed_miss = _try_resolve_via_index_or_stat(
            app,
            adapter,
            rel_path,
            requested_backend_id=requested_backend_id,
            allow_stale_listing=allow_stale_listing,
        )
        if fast_resolved is not None:
            return fast_resolved
    effective_bypass_cache = bool(bypass_cache or had_indexed_miss)
    segments = logical_segments(rel_path)
    parent = ""
    siblings: dict[str, list[dict[str, Any]]] = {}
    for index, name in enumerate(segments):
        is_leaf = index == len(segments) - 1
        step_bypass = bool(effective_bypass_cache and is_leaf)
        step_publish = publish_cache
        cached_siblings: dict[str, list[dict[str, Any]]] | None = None
        used_stale_siblings = False
        listing_cache = getattr(app, "listing_cache", None)
        get_sibs = getattr(listing_cache, "get_siblings_map", None) if listing_cache is not None else None
        target_parent = adapter.target(parent)
        if not step_bypass and callable(get_sibs):
            cached_siblings = get_sibs(target_parent, namespace=adapter.cache_namespace)
            if cached_siblings is None and allow_stale_listing:
                try:
                    cached_siblings = get_sibs(
                        target_parent,
                        namespace=adapter.cache_namespace,
                        allow_stale=True,
                    )
                    used_stale_siblings = cached_siblings is not None
                except TypeError:
                    cached_siblings = None
            if cached_siblings is not None:
                app.cached_identity_listings = getattr(app, "cached_identity_listings", 0) + 1
        if cached_siblings is not None:
            siblings = cached_siblings
        else:
            try:
                items = _fresh_backend_directory_listing(
                    app,
                    adapter,
                    parent,
                    bypass_cache=step_bypass,
                    publish_cache=step_publish,
                )
            except BrowserError as exc:
                if is_directory_not_found_message(exc.message):
                    if not parent:
                        items = []
                    else:
                        raise MissingPathError(f"Remote folder {parent!r} not found.") from exc
                else:
                    raise
            refreshed_sibs = (
                get_sibs(target_parent, namespace=adapter.cache_namespace)
                if (step_publish and callable(get_sibs))
                else None
            )
            siblings = refreshed_sibs if refreshed_sibs is not None else remote_siblings(items, include_ignored=True)
        # If an ancestor was read from cache during a live revalidation (or a stale
        # SWR/SQLite listing missed a newly added file/folder), retry live once before declaring missing.
        if ((effective_bypass_cache and not is_leaf) or used_stale_siblings) and name not in siblings:
            key_check = filename_compare_key(name)
            if not any(filename_compare_key(s) == key_check for s in siblings):
                try:
                    items = _fresh_backend_directory_listing(
                        app,
                        adapter,
                        parent,
                        bypass_cache=True,
                        publish_cache=publish_cache,
                    )
                    siblings = remote_siblings(items, include_ignored=True)
                except BrowserError as exc:
                    if is_directory_not_found_message(exc.message):
                        if not parent:
                            siblings = {}
                        else:
                            raise MissingPathError(f"Remote folder {parent!r} not found.") from exc
                    else:
                        raise
        exact = siblings.get(name)
        if exact is not None:
            if len(exact) > 1:
                raise AmbiguousPathError(f"Remote path is ambiguous: more than one sibling is named {name!r}.")
            actual_name = name
            item = exact[0]
        elif adapter.capabilities.case_sensitive is True:
            if index < len(segments) - 1:
                raise MissingPathError(f"Remote folder {name!r} not found.")
            raise MissingPathError("Remote file not found.")
        else:
            key = filename_compare_key(name)
            matches = [
                (sibling, row)
                for sibling, rows in siblings.items()
                if filename_compare_key(sibling) == key
                for row in rows
            ]
            if len(matches) > 1:
                raise AmbiguousPathError(f"Remote name match for {name!r} is ambiguous.")
            if matches:
                actual_name, item = matches[0]
            elif index < len(segments) - 1:
                raise MissingPathError(f"Remote folder {name!r} not found.")
            else:
                raise MissingPathError("Remote file not found.")
        if index < len(segments) - 1:
            if not bool(item.get("IsDir")):
                raise MissingPathError(f"Remote folder {name!r} not found.")
            parent = child_canonical_path(parent, actual_name)
        else:
            if bool(item.get("IsDir")):
                raise MissingPathError("Remote file not found.")
            resolved_rel = child_canonical_path(parent, actual_name)
            remote_path = adapter.target(resolved_rel)
            size_val = item.get("Size")
            mod_time = str(item.get("ModTime") or "")
            item_id = str(item.get("ID") or "")
            raw_hashes = item.get("Hashes") if isinstance(item.get("Hashes"), dict) else None
            if size_val is None:
                rclone = adapter.rclone or app.rclone
                try:
                    stat_flags = rclone_lsjson_flags_for_adapter(adapter)
                    stat_item = rclone.stat(
                        remote_path,
                        include_hash=bool(adapter.capabilities.hash_algorithms),
                        include_modtime=True,
                        extra_args=stat_flags,
                    )
                except TypeError:
                    stat_item = rclone.stat(remote_path)
                except BrowserError as exc:
                    if exc.status != HTTPStatus.BAD_GATEWAY:
                        raise
                    raise BrowserError(
                        HTTPStatus.BAD_GATEWAY,
                        f"Backend {adapter.backend_id!r} listing did not include the file size.",
                    ) from exc
                if stat_item.get("IsDir"):
                    raise MissingPathError("Remote file not found.")
                size_val = stat_item.get("Size")
                if size_val is None:
                    raise BrowserError(
                        HTTPStatus.BAD_GATEWAY,
                        f"Backend {adapter.backend_id!r} listing did not include the file size.",
                    )
                mod_time = str(stat_item.get("ModTime") or mod_time)
                item_id = str(stat_item.get("ID") or item_id)
                if isinstance(stat_item.get("Hashes"), dict):
                    raw_hashes = stat_item.get("Hashes")
            size_int = int(size_val)
            norm_hashes = normalize_typed_hashes(raw_hashes)
            stamp = f"{item_id}|{mod_time}"
            version = _compute_source_version(
                adapter.backend_id,
                adapter.fingerprint,
                remote_path,
                size_int,
                stamp,
            )
            return ResolvedReadSource(
                requested_backend_id=requested_backend_id,
                resolved_backend_id=adapter.backend_id,
                backend_type="rclone",
                backend_fingerprint=adapter.fingerprint,
                canonical_path=resolved_rel,
                logical_segments=tuple(logical_segments(resolved_rel)),
                physical_path=remote_path,
                size=size_int,
                source_version=version,
                fallback_used=False,
                primary_status="ok",
                modified_time=_parse_mod_time_seconds(mod_time),
                hashes=norm_hashes,
                remote_id=(item_id or None),
            )
    raise MissingPathError("Remote file not found.")


def _backend_sibling_names_for_parent(
    app: Any,
    adapter: RcloneBackendAdapter,
    parent_rel: str,
    *,
    cache_only: bool = False,
) -> list[str] | None:
    """Return remote sibling names for exact-first local reservation during fallback."""
    if cache_only:
        listing_cache = getattr(app, "listing_cache", None)
        items: list[dict[str, Any]] | None = None
        if listing_cache is not None:
            target = adapter.target(parent_rel)
            items = listing_cache.get(target, namespace=adapter.cache_namespace)
        if items is None:
            fc = getattr(app, "folder_cache", None)
            get_direct = getattr(fc, "get_direct_listing_for_backend", None) if fc is not None else None
            if callable(get_direct):
                items = get_direct(adapter.backend_id, parent_rel)
        if items is None:
            return None
        siblings = remote_siblings(items, include_ignored=True)
        return [name for name, rows in siblings.items() for _ in rows]
    try:
        items = _fresh_backend_directory_listing(app, adapter, parent_rel)
    except BrowserError as exc:
        if not parent_rel and is_directory_not_found_message(exc.message):
            return []
        return None
    siblings = remote_siblings(items, include_ignored=True)
    return [name for name, rows in siblings.items() for _ in rows]


def _resolve_local_file(
    app: Any,
    adapter: LocalBackendAdapter,
    rel_path: str,
    *,
    requested_backend_id: str,
    fallback_used: bool = False,
    primary_status: PrimaryStatus = "ok",
    use_legacy_remote_reservation: bool = False,
    primary_rclone_adapter: RcloneBackendAdapter | None = None,
    cache_only_reservation: bool = False,
) -> ResolvedReadSource:
    if not rel_path:
        raise MissingPathError("Local file not found.")
    if use_legacy_remote_reservation and adapter.root_path == app.local_root:
        source = app.resolve_local_for_read(rel_path)
    elif primary_rclone_adapter is not None:
        cloud_errored = [primary_status == "error"]

        def _sibling_lookup(parent_rel: str) -> list[str] | None:
            names = _backend_sibling_names_for_parent(
                app, primary_rclone_adapter, parent_rel, cache_only=cache_only_reservation
            )
            if names is None:
                cloud_errored[0] = True
            return names

        source = resolve_local_source(
            adapter.root_path,
            rel_path,
            sibling_names_for_parent=_sibling_lookup,
            legacy_when_unlisted=(primary_status == "error"),
        )
        if source.status in {ResolutionStatus.MISSING, ResolutionStatus.UNSUPPORTED} and cloud_errored[0]:
            source = resolve_local_source(
                adapter.root_path,
                rel_path,
                sibling_names_for_parent=lambda _parent_rel: None,
                legacy_when_unlisted=True,
            )
    else:
        source = resolve_local_source(adapter.root_path, rel_path)
    if source.status == ResolutionStatus.AMBIGUOUS:
        raise AmbiguousPathError("Local file match is ambiguous.")
    if source.status == ResolutionStatus.UNSUPPORTED:
        raise UnsupportedPathError("Path cannot be resolved safely inside the configured local folder.")
    if source.status == ResolutionStatus.MISSING or not isinstance(source.physical_path, Path):
        raise MissingPathError("Local file not found.")
    resolved_path = source.physical_path
    # Double-check confinement against the configured local root.
    try:
        rel_parts = resolved_path.relative_to(adapter.root_path).parts
    except ValueError as exc:
        raise UnsupportedPathError("Local path escapes the configured local folder.") from exc
    if rel_parts:
        safe_join_local(adapter.root_path, canonical_path(rel_parts))
    try:
        st = resolved_path.stat()
    except OSError as exc:
        raise MissingPathError("Local file not found.") from exc
    if not stat.S_ISREG(st.st_mode):
        raise MissingPathError("Local file not found.")
    size_int = int(st.st_size)
    version = _compute_source_version(
        adapter.backend_id,
        adapter.fingerprint,
        resolved_path,
        size_int,
        str(st.st_mtime_ns),
    )
    return ResolvedReadSource(
        requested_backend_id=requested_backend_id,
        resolved_backend_id=adapter.backend_id,
        backend_type="local",
        backend_fingerprint=adapter.fingerprint,
        canonical_path=rel_path,
        logical_segments=tuple(logical_segments(rel_path)),
        physical_path=resolved_path,
        size=size_int,
        source_version=version,
        fallback_used=fallback_used,
        primary_status=primary_status,
        modified_time=float(st.st_mtime),
    )


def resolve_read_source(app: Any, ctx: ReadRequestContext) -> ResolvedReadSource:
    """Resolve one explicit immutable ``ReadRequestContext`` to a concrete source."""
    registry: BackendRegistry = app.backend_registry

    revalidate_live = ctx.pinned_version is not None
    can_use_legacy_remote_reservation = (
        not registry.default_backend.is_local
        and registry.default_backend.capabilities.readable
        and bool(getattr(app, "remote", ""))
    )

    if ctx.pinned_backend_id is not None:
        pinned_adapter = registry.get(ctx.pinned_backend_id)
        requested_adapter: BaseBackendAdapter | None = None
        if ctx.requested_backend_id is not None:
            requested_adapter = registry.get(ctx.requested_backend_id)
            requested_id = requested_adapter.backend_id
            if pinned_adapter.backend_id != requested_id:
                # Only allow requested_cloud -> pinned_local fallback pins; never cross-cloud or local->cloud.
                if not pinned_adapter.is_local or requested_adapter.is_local:
                    raise BrowserError(
                        HTTPStatus.BAD_REQUEST,
                        f"Pinned backend {pinned_adapter.backend_id!r} cannot serve requested backend {requested_id!r}.",
                    )
                if not requested_adapter.capabilities.readable:
                    raise BrowserError(
                        HTTPStatus.FORBIDDEN,
                        f"Backend {requested_id!r} is not readable.",
                    )
        else:
            requested_id = pinned_adapter.backend_id
        if ctx.legacy_source == "local" and (
            not pinned_adapter.is_local
            or (requested_adapter is not None and not requested_adapter.is_local)
        ):
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                f"Conflicting parameters: source='local' cannot be combined with non-local backend {requested_id!r}.",
            )
        if ctx.legacy_source == "remote" and (
            pinned_adapter.is_local
            or (requested_adapter is not None and requested_adapter.is_local)
        ):
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                f"Conflicting parameters: source='remote' cannot be combined with local backend {pinned_adapter.backend_id!r}.",
            )
        if not pinned_adapter.capabilities.readable:
            raise BrowserError(
                HTTPStatus.FORBIDDEN,
                f"Backend {pinned_adapter.backend_id!r} is not readable.",
            )
        if isinstance(pinned_adapter, LocalBackendAdapter):
            fallback_primary = (
                requested_adapter
                if isinstance(requested_adapter, RcloneBackendAdapter)
                else None
            )
            resolved = _resolve_local_file(
                app,
                pinned_adapter,
                ctx.rel_path,
                requested_backend_id=requested_id,
                fallback_used=(requested_id != pinned_adapter.backend_id),
                use_legacy_remote_reservation=(
                    ctx.legacy_source == "local"
                    and fallback_primary is None
                    and can_use_legacy_remote_reservation
                ),
                primary_rclone_adapter=fallback_primary,
                cache_only_reservation=False,
            )
        elif isinstance(pinned_adapter, RcloneBackendAdapter):
            resolved = _resolve_rclone_file(
                app,
                pinned_adapter,
                ctx.rel_path,
                requested_backend_id=requested_id,
                bypass_cache=revalidate_live,
                publish_cache=True,
                allow_stale_listing=bool(ctx.allow_stale_listing and not revalidate_live),
            )
        else:
            raise BrowserError(HTTPStatus.BAD_REQUEST, f"Unsupported backend adapter: {pinned_adapter.backend_id!r}.")
        if ctx.pinned_version is not None and resolved.source_version != ctx.pinned_version:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                "Pinned source version no longer matches; refusing to splice stream.",
            )
        return _attach_content_id(app, resolved)

    if ctx.requested_backend_id is not None:
        primary_adapter = registry.get(ctx.requested_backend_id)
        if ctx.legacy_source == "local" and not primary_adapter.is_local:
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                f"Conflicting parameters: source='local' cannot be combined with non-local backend {primary_adapter.backend_id!r}.",
            )
        if ctx.legacy_source == "remote" and primary_adapter.is_local:
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                f"Conflicting parameters: source='remote' cannot be combined with local backend {primary_adapter.backend_id!r}.",
            )
        effective_strict = (
            bool(ctx.strict_source)
            or (ctx.legacy_source == "remote")
            or (ctx.pinned_version is not None)
        )
    elif ctx.legacy_source == "local":
        local_adapter = registry.local_backend
        if local_adapter is None:
            raise BrowserError(HTTPStatus.BAD_REQUEST, "Local comparison is not configured.")
        primary_adapter = local_adapter
        effective_strict = True
    else:
        primary_adapter = registry.default_backend
        if ctx.legacy_source == "remote" and primary_adapter.is_local:
            raise BrowserError(
                HTTPStatus.NOT_IMPLEMENTED,
                f"Remote reads require a remote default backend; active default backend is {primary_adapter.backend_id!r}.",
            )
        effective_strict = bool(ctx.strict_source) or (ctx.legacy_source == "remote") or (ctx.pinned_version is not None)

    if not primary_adapter.capabilities.readable:
        raise BrowserError(
            HTTPStatus.FORBIDDEN,
            f"Backend {primary_adapter.backend_id!r} is not readable.",
        )

    if isinstance(primary_adapter, LocalBackendAdapter):
        resolved = _resolve_local_file(
            app,
            primary_adapter,
            ctx.rel_path,
            requested_backend_id=primary_adapter.backend_id,
            use_legacy_remote_reservation=(
                ctx.requested_backend_id is None
                and ctx.legacy_source == "local"
                and can_use_legacy_remote_reservation
            ),
        )
    elif isinstance(primary_adapter, RcloneBackendAdapter):
        primary_error: BrowserError | None = None
        primary_status: PrimaryStatus = "ok"
        try:
            resolved = _resolve_rclone_file(
                app,
                primary_adapter,
                ctx.rel_path,
                requested_backend_id=primary_adapter.backend_id,
                bypass_cache=revalidate_live,
                publish_cache=True,
                allow_stale_listing=bool(ctx.allow_stale_listing and not revalidate_live),
            )
        except (AmbiguousPathError, UnsupportedPathError):
            raise
        except MissingPathError as exc:
            primary_error = exc
            primary_status = "missing"
            resolved = None  # type: ignore[assignment]
        except BrowserError as exc:
            if exc.status == HTTPStatus.NOT_FOUND:
                primary_error = exc
                primary_status = "missing"
            else:
                primary_error = exc
                primary_status = "error"
            resolved = None  # type: ignore[assignment]

        if primary_error is not None:
            local_fallback = None if effective_strict else registry.local_backend
            if local_fallback is None or not local_fallback.capabilities.readable:
                raise primary_error
            try:
                resolved = _resolve_local_file(
                    app,
                    local_fallback,
                    ctx.rel_path,
                    requested_backend_id=primary_adapter.backend_id,
                    fallback_used=True,
                    primary_status=primary_status,
                    primary_rclone_adapter=primary_adapter,
                    cache_only_reservation=(primary_status == "error"),
                )
            except AmbiguousPathError:
                raise
            except (MissingPathError, UnsupportedPathError, BrowserError):
                # Preserve the original primary error (e.g. 502 stays 502, 404 stays 404).
                raise primary_error
    else:
        raise BrowserError(HTTPStatus.BAD_REQUEST, f"Unsupported backend adapter: {primary_adapter.backend_id!r}.")

    if ctx.pinned_version is not None and resolved.source_version != ctx.pinned_version:
        raise BrowserError(
            HTTPStatus.CONFLICT,
            "Pinned source version no longer matches; refusing to splice stream.",
        )
    return _attach_content_id(app, resolved)
