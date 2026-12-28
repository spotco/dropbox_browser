"""Application service facade composing browse, progressive search, and sync services."""
from __future__ import annotations

from pathlib import Path
import threading
from typing import Any

from .backends import (
    BackendRegistry,
    RcloneBackendAdapter,
    build_legacy_backend_registry,
    rclone_lsjson_flags_for_adapter,
)
from .browse_service import (
    BrowseSnapshot,
    DirectListingResult,
    REMOTE_UNKNOWN_LISTING_SOURCES,
    STALE_WHILE_REVALIDATE_MIN_ITEMS,
    UNKNOWN_STATUS_LABEL,
    build_browse_snapshot as _build_browse_snapshot,
    build_multi_backend_browse_snapshot as _build_multi_backend_browse_snapshot,
    diff_label,
    file_statuses_for_entries as _file_statuses_for_entries,
    _is_unmodified_legacy_dropbox_adapter,
    list_entries_with_state as _list_entries_with_state,
    live_lsjson_with_retry as _live_lsjson_with_retry,
    local_directory as _local_directory,
    poll_folder_info_for_backend as _poll_folder_info_for_backend,
    publish_listing_cache as _publish_listing_cache,
    remote_siblings as _remote_siblings,
    validate_remote_path as _validate_remote_path,
)
from .config import (
    MUSIC_WAVEFORM_CACHE_ENTRY_LIMIT_DEFAULT,
    MUSIC_WAVEFORM_MAX_RESOLUTION_DEFAULT,
    THUMBNAIL_CACHE_DIR,
    ThumbnailConfig,
    VideoToolsConfig,
)
from .artifact_identity import ArtifactIdentityStore
from .errors import BrowserError
from .index_db import IndexDB
from .index_sync import IndexSyncCoordinator, adapter_changes_kind
from .listing_response_cache import BrowseListingResponseCache
from .listingcache import ListingCacheManager
from .paths import (
    AmbiguousPathError,
    MissingPathError,
    PhysicalSource,
    ResolutionStatus,
    canonical_path,
    logical_segments,
    remote_target,
)
from .photo_map_cache import PhotoMapCache
from .rclone import RcloneClient, is_directory_not_found_message
from .read_resolver import (
    ReadRequestContext,
    ResolvedReadSource,
    resolve_read_source as _resolve_read_source,
)
from .search_service import (
    CachedRecursiveSearchSnapshot,
    CachedSearchSession,
    CachedSearchSessionManager,
    SearchSnapshotCache,
    build_cached_recursive_search as _build_cached_recursive_search,
    normalize_search_text,
    tokenize_search_text,
)
from .sync_service import (
    BATCH_PLAN_TTL_SECONDS,
    BatchPlanProgress,
    BatchPlanSnapshot,
    PlannedSyncOperation,
    StoredBatchPlan,
    SyncEntry,
    SyncPath,
    SyncService,
)
from .thumbnails import ThumbnailService
from .video_thumbnails import VideoThumbnailService
from .windowed_browse import WINDOWED_BROWSE_ROW_THRESHOLD, invalidate_local_dir_sig_cache
from .windows_names import resolve_local_source

__all__ = [
    "BATCH_PLAN_TTL_SECONDS",
    "BatchPlanProgress",
    "BatchPlanSnapshot",
    "BrowseSnapshot",
    "CachedRecursiveSearchSnapshot",
    "CachedSearchSession",
    "CachedSearchSessionManager",
    "DirectListingResult",
    "DropboxBrowser",
    "PlannedSyncOperation",
    "REMOTE_UNKNOWN_LISTING_SOURCES",
    "SearchSnapshotCache",
    "StoredBatchPlan",
    "SyncEntry",
    "SyncPath",
    "UNKNOWN_STATUS_LABEL",
    "diff_label",
    "normalize_search_text",
    "tokenize_search_text",
]


class DropboxBrowser:
    BATCH_PLAN_TTL_SECONDS = BATCH_PLAN_TTL_SECONDS
    # Pause before the single retry of a failed foreground lsjson (page load).
    LISTING_RETRY_DELAY_SECONDS = 0.5

    def __init__(
        self,
        rclone: RcloneClient,
        remote: str,
        local_root: Path | None,
        folder_cache: Any = None,
        listing_cache: ListingCacheManager | None = None,
        *,
        client_render: bool = True,
        thumbnail_config: ThumbnailConfig | None = None,
        video_tools_config: VideoToolsConfig | None = None,
        photo_map_cache: PhotoMapCache | None = None,
        backend_registry: BackendRegistry | None = None,
        artifact_identity: ArtifactIdentityStore | None = None,
        index_db: IndexDB | None = None,
        index_sync: IndexSyncCoordinator | None = None,
    ):
        self.rclone = rclone
        self.remote = remote
        self.local_root = local_root.resolve() if local_root else None
        self.backend_registry = backend_registry or build_legacy_backend_registry(
            remote=self.remote,
            local_root=self.local_root,
            rclone=self.rclone,
        )
        self.folder_cache = folder_cache
        self.listing_cache = listing_cache
        self.index_db = index_db if index_db is not None else IndexDB()
        if self.folder_cache is not None and getattr(self.folder_cache, "index_db", None) is None:
            try:
                setattr(self.folder_cache, "index_db", self.index_db)
            except Exception:
                pass
        self.index_sync = index_sync if index_sync is not None else IndexSyncCoordinator(
            self.backend_registry,
            self.index_db,
            rclone=self.rclone,
            listing_cache=self.listing_cache,
            folder_cache=self.folder_cache,
        )
        self.client_render = bool(client_render)
        self.thumbnail_config = thumbnail_config
        self.video_tools_config = video_tools_config
        self.photo_map_cache = photo_map_cache or PhotoMapCache()
        self.artifact_identity = artifact_identity or ArtifactIdentityStore.default_store()
        self.listing_retry_delay_seconds = self.LISTING_RETRY_DELAY_SECONDS
        self.stale_while_revalidate_min_items = STALE_WHILE_REVALIDATE_MIN_ITEMS
        self.windowed_browse_threshold = WINDOWED_BROWSE_ROW_THRESHOLD
        self.video_debug_logs = False
        self.music_waveform_cache_entry_limit = MUSIC_WAVEFORM_CACHE_ENTRY_LIMIT_DEFAULT
        self.music_waveform_max_resolution = MUSIC_WAVEFORM_MAX_RESOLUTION_DEFAULT
        self.client_log_enabled = True
        self.client_log_subsystems = {
            "video": True,
            "video-timing": True,
            "video-subtitles": False,
            "browse-reveal": False,
            "file-search": False,
            "music-metadata": False,
            "music-waveform": False,
            "audio-session": False,
            "photo-map": False,
        }
        self._thumbnail_service: ThumbnailService | None = None
        self._video_thumbnail_service: VideoThumbnailService | None = None
        self._video_session_manager: Any | None = None
        self.sync_jobs: Any | None = None
        self._search_session_manager = CachedSearchSessionManager(self)
        self._search_snapshot_cache = SearchSnapshotCache()
        self.listing_response_cache = BrowseListingResponseCache()
        self._sync = SyncService(self)
        self._batch_plan_lock = self._sync._batch_plan_lock
        self._batch_plans = self._sync._batch_plans
        self.live_identity_listings = 0
        self.cached_identity_listings = 0

    def public_backend_metadata(self) -> dict[str, Any]:
        """Return safe public backend registry metadata without secrets or paths."""
        return self.backend_registry.public_metadata()

    def resolve_read_source(self, ctx: ReadRequestContext) -> ResolvedReadSource:
        """Resolve one explicit immutable read context to a pinned backend source."""
        return _resolve_read_source(self, ctx)

    @property
    def thumbnail_service(self) -> ThumbnailService | None:
        if self.thumbnail_config is None:
            return None
        if self._thumbnail_service is None:
            self._thumbnail_service = ThumbnailService(
                self.rclone,
                self.remote,
                self.local_root,
                self.thumbnail_config,
                local_resolver=self.resolve_local_for_read,
            )
        return self._thumbnail_service

    @property
    def video_thumbnail_service(self) -> VideoThumbnailService | None:
        if self.video_tools_config is None:
            return None
        if self._video_thumbnail_service is None:
            self._video_thumbnail_service = VideoThumbnailService(
                self.rclone,
                self.remote,
                self.local_root,
                self.video_tools_config,
                cache_dir=self.thumbnail_config.cache_dir if self.thumbnail_config is not None else THUMBNAIL_CACHE_DIR,
                local_resolver=self.resolve_local_for_read,
            )
        return self._video_thumbnail_service

    def shutdown(self) -> None:
        from .windowed_browse import wait_for_pending_window_materializations

        wait_for_pending_window_materializations(self, timeout=15.0)
        remote_range_cache = getattr(self, "remote_range_cache", None)
        if remote_range_cache is not None and callable(getattr(remote_range_cache, "clear", None)):
            remote_range_cache.clear()
        for manager in (
            self.index_sync,
            self.rclone,
            self.folder_cache,
            self.sync_jobs,
            self._video_session_manager,
            self._search_session_manager,
            self.artifact_identity,
            self.index_db,
        ):
            shutdown = getattr(manager, "shutdown", None) or getattr(manager, "close", None)
            if shutdown is not None:
                shutdown()

    # ------------------------------------------------------------------
    # Common listing, local resolution, and cache invalidation
    # ------------------------------------------------------------------

    def _default_rclone_namespace(self) -> tuple[str | None, bool]:
        default_adapter = (
            self.backend_registry.default_backend
            if getattr(self, "backend_registry", None) is not None and not self.backend_registry.default_backend.is_local
            else None
        )
        if default_adapter is None:
            return None, False
        return default_adapter.cache_namespace, _is_unmodified_legacy_dropbox_adapter(default_adapter)

    def fresh_directory_listing(
        self,
        rel_path: str,
        *,
        bypass_cache: bool = False,
        publish_cache: bool = True,
    ) -> list[dict[str, Any]]:
        """Return directory entries from fresh listing cache or live rclone lsjson.

        Uses the default backend's unified ``cache_namespace`` so browse,
        read-resolution, background workers, and refresh/sync invalidations share
        one authoritative cache entry without cross-instance leakage.
        ``publish_cache=False`` keeps live pre-write sync confirmation reads
        separate from read-cache publication.
        """
        remote = remote_target(self.remote, rel_path)
        default_ns, allow_legacy = self._default_rclone_namespace()
        default_adapter = (
            self.backend_registry.default_backend
            if getattr(self, "backend_registry", None) is not None and not self.backend_registry.default_backend.is_local
            else None
        )
        if not bypass_cache and self.index_db is not None and isinstance(default_adapter, RcloneBackendAdapter):
            indexed, scope_kind, _synced_at = self.index_db.has_indexed_scope(
                default_adapter.backend_id,
                default_adapter.fingerprint,
                rel_path,
                case_sensitive=bool(default_adapter.capabilities.case_sensitive),
            )
            if indexed and scope_kind in {"root", "folder"}:
                _, backend_kind = adapter_changes_kind(default_adapter)
                self.cached_identity_listings += 1
                return self.index_db.list_children(
                    default_adapter.backend_id,
                    default_adapter.fingerprint,
                    rel_path,
                    case_sensitive=bool(default_adapter.capabilities.case_sensitive),
                    backend_kind=backend_kind,
                )
        if not bypass_cache and self.listing_cache is not None:
            cached = self.listing_cache.get(remote, namespace=default_ns) if default_ns is not None else None
            if cached is None and (default_ns is None or allow_legacy):
                cached = self.listing_cache.get(remote)
            if cached is not None:
                self.cached_identity_listings += 1
                return cached
        listing_gen = None
        legacy_gen = None
        if publish_cache and self.listing_cache is not None and hasattr(self.listing_cache, "generation"):
            listing_gen = (
                self.listing_cache.generation(remote, namespace=default_ns)
                if default_ns is not None
                else self.listing_cache.generation(remote)
            )
            if default_ns is not None and allow_legacy:
                legacy_gen = self.listing_cache.generation(remote, namespace=None)
        default_fp = default_adapter.fingerprint if default_adapter is not None else None
        lsjson_flags = (
            rclone_lsjson_flags_for_adapter(default_adapter)
            if isinstance(default_adapter, RcloneBackendAdapter)
            else ()
        )
        fetch_key: tuple[Any, ...] | None = None
        fetch_inflight: dict[str, Any] | None = None
        fetch_owner = False
        if not bypass_cache:
            guard = getattr(self, "_listing_fetch_inflight_guard", None)
            inflight_map = getattr(self, "_listing_fetch_inflight", None)
            if guard is None or inflight_map is None:
                guard = threading.Lock()
                inflight_map = {}
                self._listing_fetch_inflight_guard = guard
                self._listing_fetch_inflight = inflight_map
            fetch_key = (default_fp or "", remote, listing_gen, bool(publish_cache))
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

        try:
            known_count = (
                self.listing_cache.known_item_count(remote, namespace=default_ns)
                if self.listing_cache is not None and hasattr(self.listing_cache, "known_item_count")
                else None
            )
            items = _live_lsjson_with_retry(
                self.rclone,
                remote,
                rel_path,
                retry_delay_seconds=self.listing_retry_delay_seconds,
                flight_key=(default_fp, listing_gen) if default_fp is not None else listing_gen,
                bypass_singleflight=bypass_cache,
                extra_args=lsjson_flags,
                known_item_count=known_count,
            )
            self.live_identity_listings += 1
            if publish_cache and self.index_db is not None and isinstance(default_adapter, RcloneBackendAdapter):
                _, backend_kind = adapter_changes_kind(default_adapter)
                try:
                    self.index_db.replace_directory_entries(
                        default_adapter.backend_id,
                        default_adapter.fingerprint,
                        rel_path,
                        items,
                        case_sensitive=bool(default_adapter.capabilities.case_sensitive),
                        backend_kind=backend_kind,
                    )
                except Exception:
                    pass
            if publish_cache and self.listing_cache is not None:
                stored = _publish_listing_cache(
                    self.listing_cache,
                    remote,
                    items,
                    listing_gen,
                    namespace=default_ns,
                )
                if stored and default_ns is not None and allow_legacy:
                    _publish_listing_cache(self.listing_cache, remote, items, legacy_gen, namespace=None)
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
                with self._listing_fetch_inflight_guard:
                    if fetch_key is not None and self._listing_fetch_inflight.get(fetch_key) is fetch_inflight:
                        self._listing_fetch_inflight.pop(fetch_key, None)

    def _sibling_names_for_reservation(self, parent_rel: str) -> list[str] | None:
        if not self.remote:
            return None
        try:
            items = self.fresh_directory_listing(parent_rel)
        except BrowserError as exc:
            if is_directory_not_found_message(exc.message):
                return []
            return None
        return list(_remote_siblings(items, include_ignored=True))

    def _cached_sibling_names_for_backend(self, backend_id: str | None, parent_rel: str) -> list[str] | None:
        if not backend_id or getattr(self, "backend_registry", None) is None:
            return None
        try:
            adapter = self.backend_registry.get(backend_id)
        except Exception:
            return None
        if adapter.is_local:
            return None
        items: list[dict[str, Any]] | None = None
        if self.listing_cache is not None:
            items = self.listing_cache.get(adapter.target(parent_rel), namespace=adapter.cache_namespace)
        if items is None and self.folder_cache is not None:
            get_direct = getattr(self.folder_cache, "get_direct_listing_for_backend", None)
            if callable(get_direct):
                items = get_direct(adapter.backend_id, parent_rel)
        if items is None:
            return None
        return list(_remote_siblings(items, include_ignored=True))

    def resolve_local_for_read(self, rel_path: str) -> PhysicalSource:
        """Resolve a local read with exact-first sibling reservations at every parent."""
        if self.local_root is None:
            raise MissingPathError("Local path does not exist.")
        return resolve_local_source(
            self.local_root,
            rel_path,
            sibling_names_for_parent=self._sibling_names_for_reservation,
        )

    def validate_remote_path(
        self,
        rel_path: str,
        *,
        checked_listings: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
        allow_missing_parents: bool = False,
        bypass_cache: bool = False,
        publish_cache: bool = True,
    ) -> tuple[str, dict[str, list[dict[str, Any]]]]:
        return _validate_remote_path(
            self,
            rel_path,
            checked_listings=checked_listings,
            allow_missing_parents=allow_missing_parents,
            bypass_cache=bypass_cache,
            publish_cache=publish_cache,
        )

    def local_display_path(
        self,
        rel_path: str,
        *,
        backend_id: str | None = None,
        cache_only: bool = False,
    ) -> Path | None:
        if self.local_root is None:
            return None
        if cache_only or (
            backend_id is not None
            and (
                not self.remote
                or (
                    getattr(self, "backend_registry", None) is not None
                    and backend_id != self.backend_registry.default_backend_id
                )
            )
        ):
            try:
                source = resolve_local_source(
                    self.local_root,
                    rel_path,
                    sibling_names_for_parent=(
                        (lambda p: self._cached_sibling_names_for_backend(backend_id, p))
                        if backend_id is not None
                        else None
                    ),
                    legacy_when_unlisted=True,
                )
            except AmbiguousPathError:
                return None
            if source.status == ResolutionStatus.UNSUPPORTED or not isinstance(source.physical_path, Path):
                return None
            return source.physical_path
        return _local_directory(self, rel_path)

    def invalidate_folder_metadata(self, rel_path: str, *, backend_id: str | None = None) -> None:
        """Invalidate cached folder totals for this folder and its ancestors on one backend."""
        invalidate_local_dir_sig_cache(self, rel_path)
        if not self.folder_cache:
            return
        segments = logical_segments(rel_path) if rel_path else []
        if backend_id is not None and hasattr(self.folder_cache, "invalidate_for_backend"):
            for index in range(len(segments), -1, -1):
                path = canonical_path(segments[:index])
                self.folder_cache.invalidate_for_backend(backend_id, path)
            return
        default_adapter = (
            self.backend_registry.default_backend
            if getattr(self, "backend_registry", None) is not None
            else None
        )
        if default_adapter is not None and hasattr(self.folder_cache, "invalidate_for_backend"):
            for index in range(len(segments), -1, -1):
                path = canonical_path(segments[:index])
                self.folder_cache.invalidate_for_backend(default_adapter.backend_id, path)
            return
        for index in range(len(segments), -1, -1):
            path = canonical_path(segments[:index])
            self.folder_cache.invalidate(remote_target(self.remote, path))

    def invalidate_backend_cache(
        self,
        backend_id: str,
        rel_path: str,
        *,
        recursive: bool = False,
        include_ancestors: bool = True,
        invalidate_ancestor_listings: bool = False,
        invalidate_listing: bool = True,
        invalidate_artifact_identity: bool = True,
        invalidate_window_views: bool = True,
    ) -> list[str]:
        """Invalidate listing and folder caches for one backend without touching other instances."""
        adapter = self.backend_registry.get(backend_id)
        if invalidate_artifact_identity and getattr(self, "artifact_identity", None) is not None:
            if recursive:
                self.artifact_identity.invalidate_tree(adapter.backend_id, rel_path)
            else:
                self.artifact_identity.invalidate_direct_children(adapter.backend_id, rel_path)
        invalidated: list[str] = []
        full_target = (
            remote_target(adapter.root, rel_path)
            if not adapter.is_local
            else f"{adapter.backend_id}:{rel_path}"
        )
        if not adapter.is_local:
            remote_range_cache = getattr(self, "remote_range_cache", None)
            if remote_range_cache is not None and callable(getattr(remote_range_cache, "invalidate_prefix", None)):
                remote_range_cache.invalidate_prefix(full_target)
        _, allow_legacy_default = self._default_rclone_namespace()
        invalidate_legacy = allow_legacy_default and backend_id == self.backend_registry.default_backend_id
        if invalidate_listing and self.listing_cache is not None and not adapter.is_local:
            cache_ns = adapter.cache_namespace
            if recursive and hasattr(self.listing_cache, "invalidate_tree"):
                invalidated.extend(self.listing_cache.invalidate_tree(full_target, namespace=cache_ns))
                if invalidate_legacy:
                    self.listing_cache.invalidate_tree(full_target, namespace="legacy")
            else:
                self.listing_cache.invalidate(full_target, namespace=cache_ns)
                invalidated.append(full_target)
                if invalidate_legacy:
                    self.listing_cache.invalidate(full_target, namespace="legacy")
        if self.folder_cache is not None:
            if recursive and hasattr(self.folder_cache, "invalidate_tree_for_backend"):
                invalidated.extend(self.folder_cache.invalidate_tree_for_backend(backend_id, rel_path))
            elif recursive and hasattr(self.folder_cache, "invalidate_tree"):
                invalidated.extend(self.folder_cache.invalidate_tree(full_target))
            elif hasattr(self.folder_cache, "invalidate_for_backend"):
                self.folder_cache.invalidate_for_backend(backend_id, rel_path)
                invalidated.append(full_target)
            else:
                self.folder_cache.invalidate(full_target)
                invalidated.append(full_target)
        if include_ancestors and rel_path:
            segments = logical_segments(rel_path)
            for index in range(len(segments) - 1, -1, -1):
                ancestor = canonical_path(segments[:index])
                if invalidate_ancestor_listings and self.listing_cache is not None and not adapter.is_local:
                    anc_target = remote_target(adapter.root, ancestor)
                    self.listing_cache.invalidate(anc_target, namespace=adapter.cache_namespace)
                    if invalidate_legacy:
                        self.listing_cache.invalidate(anc_target, namespace="legacy")
                if self.folder_cache is not None:
                    if hasattr(self.folder_cache, "invalidate_for_backend"):
                        self.folder_cache.invalidate_for_backend(backend_id, ancestor)
                    elif not adapter.is_local:
                        self.folder_cache.invalidate(remote_target(adapter.root, ancestor))
        invalidate_local_dir_sig_cache(self, None if recursive else rel_path)
        if invalidate_window_views and (invalidate_listing or recursive) and getattr(self, "index_db", None) is not None:
            try:
                from .windowed_browse import invalidate_pending_window_views

                invalidate_pending_window_views(self, rel_path, recursive=recursive)
                self.index_db.invalidate_window_views(rel_path, recursive=recursive)
            except Exception:
                pass
        return sorted(set(invalidated), key=str.casefold)

    # ------------------------------------------------------------------
    # Browse facade
    # ------------------------------------------------------------------

    def list_entries(
        self,
        rel_path: str,
        force_refresh: bool = False,
        page_time: float | None = None,
    ) -> list[dict[str, Any]]:
        return _list_entries_with_state(
            self,
            rel_path,
            force_refresh=force_refresh,
            page_time=page_time,
        ).entries

    def build_browse_snapshot(
        self,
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
        backend_id: str | None = None,
        active_only: bool = False,
    ) -> BrowseSnapshot:
        use_multi = (
            backend_id is not None
            or active_only
            or not self.backend_registry.is_legacy_browse_topology()
        )
        if use_multi:
            return _build_multi_backend_browse_snapshot(
                self,
                rel_path,
                sort_key,
                direction,
                backend_id=backend_id,
                active_only=active_only,
                force_refresh=force_refresh,
                page_time=page_time,
                queue_current_folder_metadata=queue_current_folder_metadata,
                load_child_folder_metadata=load_child_folder_metadata,
                client_id=client_id,
                nav_seq=nav_seq,
            )
        return _build_browse_snapshot(
            self,
            rel_path,
            sort_key,
            direction,
            force_refresh=force_refresh,
            page_time=page_time,
            queue_current_folder_metadata=queue_current_folder_metadata,
            load_child_folder_metadata=load_child_folder_metadata,
            client_id=client_id,
            nav_seq=nav_seq,
        )

    def poll_folder_info(
        self,
        rel_paths: list[str],
        *,
        current_rel: str | None = None,
        backend_id: str | None = None,
        active_only: bool = False,
        client_id: str | None = None,
        nav_seq: int | None = None,
    ) -> dict[str, Any]:
        return _poll_folder_info_for_backend(
            self,
            rel_paths,
            current_rel=current_rel,
            backend_id=backend_id,
            active_only=active_only,
            client_id=client_id,
            nav_seq=nav_seq,
        )

    def file_statuses_for_entries(self, entries: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
        return _file_statuses_for_entries(entries, has_local_root=bool(self.local_root))

    # ------------------------------------------------------------------
    # Recursive search & progressive session facade
    # ------------------------------------------------------------------

    def start_cached_search_session(
        self,
        rel_path: str,
        query: str,
        *,
        recursive: bool = True,
        limit: int = 100,
        backend_id: str | None = None,
        active_only: bool = False,
    ) -> dict[str, Any]:
        return self._search_session_manager.start(
            rel_path,
            query,
            recursive=recursive,
            limit=limit,
            backend_id=backend_id,
            active_only=active_only,
        )

    def poll_cached_search_session(
        self,
        session_id: str,
        *,
        limit: int = 100,
        backend_id: str | None = None,
    ) -> dict[str, Any]:
        return self._search_session_manager.poll(session_id, limit=limit, backend_id=backend_id)

    def cancel_cached_search_session(
        self,
        session_id: str,
        *,
        backend_id: str | None = None,
    ) -> dict[str, Any]:
        return self._search_session_manager.cancel(session_id, backend_id=backend_id)

    def build_cached_recursive_search(
        self,
        rel_path: str,
        query: str,
        *,
        backend_id: str | None = None,
        active_only: bool = False,
        recursive: bool = True,
        on_result: Any | None = None,
        on_progress: Any | None = None,
        cancel_check: Any | None = None,
        demand_consumer: str | None = None,
        wait_for_progress: Any | None = None,
        max_wait_seconds: float = 60.0,
        wait_poll_interval: float = 0.03,
    ) -> CachedRecursiveSearchSnapshot:
        return _build_cached_recursive_search(
            self,
            rel_path,
            query,
            backend_id=backend_id,
            active_only=active_only,
            recursive=recursive,
            on_result=on_result,
            on_progress=on_progress,
            cancel_check=cancel_check,
            demand_consumer=demand_consumer,
            wait_for_progress=wait_for_progress,
            max_wait_seconds=max_wait_seconds,
            wait_poll_interval=wait_poll_interval,
        )

    # ------------------------------------------------------------------
    # Sync facade (delegated to SyncService)
    # ------------------------------------------------------------------

    def build_batch_plan_snapshot(
        self,
        rel_path: str,
        action: str,
        recursive: bool = False,
        status_id: str | None = None,
    ) -> BatchPlanSnapshot:
        return self._sync.build_batch_plan_snapshot(rel_path, action, recursive=recursive, status_id=status_id)

    def plan_batch_sync(
        self,
        rel_path: str,
        action: str,
        recursive: bool = False,
        status_id: str | None = None,
    ) -> dict[str, Any]:
        return self._sync.plan_batch_sync(rel_path, action, recursive=recursive, status_id=status_id)

    def local_only_delete_batch(self, rel_path: str, recursive: bool = False) -> tuple[str, int]:
        return self._sync.local_only_delete_batch(rel_path, recursive=recursive)

    def store_batch_plan(
        self,
        rel_path: str,
        action: str,
        recursive: bool,
        plan: BatchPlanSnapshot | dict[str, Any],
    ) -> str:
        return self._sync.store_batch_plan(rel_path, action, recursive, plan)

    def consume_batch_plan_snapshot(
        self,
        token: str,
        rel_path: str,
        action: str,
        recursive: bool,
    ) -> BatchPlanSnapshot:
        return self._sync.consume_batch_plan_snapshot(token, rel_path, action, recursive)

    def consume_batch_plan(self, token: str, rel_path: str, action: str, recursive: bool) -> dict[str, Any]:
        return self._sync.consume_batch_plan(token, rel_path, action, recursive)

    def start_batch_plan(self, rel_path: str, action: str, recursive: bool) -> str:
        return self._sync.start_batch_plan(rel_path, action, recursive)

    def batch_sync_operations(
        self,
        plan: BatchPlanSnapshot | dict[str, Any],
    ) -> list[tuple[str, dict[str, Any]]]:
        return self._sync.batch_sync_operations(plan)

    def single_sync_operation(self, rel_path: str, direction: str) -> tuple[str, dict[str, str]]:
        return self._sync.single_sync_operation(rel_path, direction)

    def verify_execution_local_path(self, local_path: Path, rel_path: str) -> Path:
        return self._sync.verify_execution_local_path(local_path, rel_path)

    def execute_sync_operation(
        self,
        kind: str,
        item: dict[str, Any],
        *,
        attempt: int = 1,
        cancel_token: Any | None = None,
        ensure_remote_mkdir: Any = None,
        ancestor_cache: Any = None,
    ) -> None:
        self._sync.execute_sync_operation(
            kind,
            item,
            attempt=attempt,
            cancel_token=cancel_token,
            ensure_remote_mkdir=ensure_remote_mkdir,
            ancestor_cache=ancestor_cache,
        )

    def invalidate_sync_targets(
        self,
        touched: set[tuple[str, str]] | list[tuple[str, str]],
        *,
        synced_items: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    ) -> None:
        self._sync.invalidate_sync_targets(touched, synced_items=synced_items)

    def invalidate_sync_parents(self, parents: list[str] | set[str]) -> None:
        self._sync.invalidate_sync_parents(parents)

    def start_generalized_batch_plan(
        self,
        rel_path: str,
        source_backend_id: str,
        dest_backend_ids: list[str] | tuple[str, ...],
        *,
        recursive: bool = False,
        kind: str = "folder",
    ) -> str:
        return self._sync.start_generalized_batch_plan(
            rel_path,
            source_backend_id,
            dest_backend_ids,
            recursive=recursive,
            kind=kind,
        )

    @property
    def generalized_sync(self) -> Any:
        return self._sync.generalized

    def sync_item(self, rel_path: str, direction: str) -> None:
        self._sync.sync_item(rel_path, direction)
