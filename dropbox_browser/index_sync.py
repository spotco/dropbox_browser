"""Cursor-based incremental index sync coordinator for Dropbox and Google Drive.

Bridges ``RcloneClient.backend_changes`` with ``IndexDB``:
- Drive-wide ``scope='root'`` cursor sync for Dropbox (``dropbox:``) and
  root-scoped Google Drive (``gdrive:``).
- Checkpointed initial bootstrap (``max_pages`` / ``list_page_token``) that
  persists progress across server restarts and runs one immediate Drive delta
  catch-up after ``Files.List`` finishes.
- Optional targeted Dropbox ``scope='folder'`` bootstrap for fast cold loads
  of huge folders before drive-wide indexing completes.
- Automatic ``reset: true`` recovery (clears scope and re-seeds cleanly).
- Per-``(backend_id, scope, scope_path)`` lock serialization so foreground
  refresh and background polls never trigger concurrent Dropbox rate limits.
- Transparent fallback to ``lsjson`` on stock ``rclone``, subpath-rooted Drive
  adapters, or unsupported backend types.
"""
from __future__ import annotations

import threading
import time
from typing import Any

from . import workertrace
from .backends import (
    BackendRegistry,
    BaseBackendAdapter,
    RcloneBackendAdapter,
    rclone_lsjson_flags_for_adapter,
)
from .index_db import IndexDB
from .paths import canonical_path, clean_rel_path, logical_segments
from .rclone import BackendChangesResult, RcloneCancelToken, RcloneCancelled

DEFAULT_BOOTSTRAP_MAX_PAGES = 10
DEFAULT_BACKGROUND_POLL_MIN_INTERVAL_SECONDS = 15.0
DEFAULT_DELTA_MAX_PAGES = 25
_MAX_RESET_RETRIES = 2


def adapter_changes_kind(adapter: BaseBackendAdapter | None) -> tuple[bool, str]:
    """Return ``(supports_changes, backend_kind)`` for one registered adapter.

    - Dropbox adapters support ``backend changes`` (both root and subpath roots).
    - Google Drive adapters support ``backend changes`` ONLY when rooted at the
      remote root (``gdrive:`` with empty subpath); subpath-rooted Drive adapters
      fall back to ``lsjson`` because Drive's Changes API is drive-wide.
    """
    if adapter is None or adapter.is_local or not isinstance(adapter, RcloneBackendAdapter):
        return False, ""
    if not adapter.capabilities.readable:
        return False, ""
    enc = str(getattr(adapter.capabilities, "encoding", "") or "").strip().lower()
    if enc == "dropbox":
        return True, "dropbox"
    if enc == "drive":
        root = str(adapter.root or "").strip()
        if ":" in root and root.split(":", 1)[1] == "":
            return True, "drive"
        return False, "drive"
    return False, ""


def _changes_extra_args_for_adapter(adapter: RcloneBackendAdapter) -> tuple[str, ...]:
    """Return safe backend global flags for ``rclone backend changes`` (excluding lsjson-only flags)."""
    raw_flags = rclone_lsjson_flags_for_adapter(adapter)
    allowed: list[str] = []
    for flag in raw_flags:
        if flag in {"--drive-skip-gdocs", "--drive-skip-shortcuts"}:
            allowed.append(flag)
    return tuple(allowed)


class IndexSyncCoordinator:
    """Manages cursor bootstrap, incremental delta polling, and cache sync for ``IndexDB``."""

    def __init__(
        self,
        backend_registry: BackendRegistry,
        index_db: IndexDB,
        *,
        rclone: Any = None,
        listing_cache: Any = None,
        folder_cache: Any = None,
        bootstrap_max_pages: int = DEFAULT_BOOTSTRAP_MAX_PAGES,
        poll_min_interval_seconds: float = DEFAULT_BACKGROUND_POLL_MIN_INTERVAL_SECONDS,
    ) -> None:
        self.backend_registry = backend_registry
        self.index_db = index_db
        self._default_rclone = rclone
        self.listing_cache = listing_cache
        self.folder_cache = folder_cache
        self.bootstrap_max_pages = max(1, int(bootstrap_max_pages))
        self.poll_min_interval_seconds = max(0.0, float(poll_min_interval_seconds))

        self._lock = threading.Lock()
        self._scope_locks: dict[tuple[str, str, str], threading.Lock] = {}
        self._unsupported_backends: set[str] = set()
        self._inflight_bg: set[tuple[str, str, str]] = set()
        self._threads: set[threading.Thread] = set()
        self._active_tokens: set[RcloneCancelToken] = set()
        self._shutdown_event = threading.Event()

    def _rclone_for(self, adapter: RcloneBackendAdapter) -> Any:
        return adapter.rclone if adapter.rclone is not None else self._default_rclone

    def _scope_lock(self, key: tuple[str, str, str]) -> threading.Lock:
        # Lock per (backend_fingerprint, scope, scope_path) so foreground targeted
        # folder bootstraps (e.g. Camera Uploads) run immediately instead of blocking
        # for minutes behind a background drive-wide root bootstrap, while duplicate
        # requests for the same scope still coalesce cleanly.
        with self._lock:
            lock = self._scope_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._scope_locks[key] = lock
            return lock

    def is_supported(self, adapter: BaseBackendAdapter | None) -> bool:
        ok, _ = adapter_changes_kind(adapter)
        if not ok or not isinstance(adapter, RcloneBackendAdapter):
            return False
        with self._lock:
            if adapter.fingerprint in self._unsupported_backends:
                return False
        rclone = self._rclone_for(adapter)
        if rclone is None or not callable(getattr(rclone, "backend_changes", None)):
            return False
        sup_fn = getattr(rclone, "supports_backend_command", None)
        if callable(sup_fn):
            cached = sup_fn(adapter.root, "changes")
            if cached is False:
                return False
        return True

    def _mark_unsupported(self, adapter: RcloneBackendAdapter) -> None:
        with self._lock:
            self._unsupported_backends.add(adapter.fingerprint)

    def _make_token(self, external: RcloneCancelToken | None = None) -> RcloneCancelToken:
        if external is not None:
            return external
        token = RcloneCancelToken()
        with self._lock:
            if self._shutdown_event.is_set():
                token.cancel()
            else:
                self._active_tokens.add(token)
        return token

    def _release_token(self, token: RcloneCancelToken, external: RcloneCancelToken | None) -> None:
        if external is None:
            with self._lock:
                self._active_tokens.discard(token)

    def _invalidate_touched_caches(
        self,
        adapter: RcloneBackendAdapter,
        touched_parents: set[str],
        *,
        full_reset: bool = False,
    ) -> None:
        if full_reset:
            self.index_db.invalidate_folder_aggregates_tree(adapter.backend_id, adapter.fingerprint, "")
            if self.listing_cache is not None and hasattr(self.listing_cache, "invalidate_tree"):
                try:
                    self.listing_cache.invalidate_tree(adapter.root, namespace=adapter.cache_namespace)
                except Exception:
                    pass
            if self.folder_cache is not None and hasattr(self.folder_cache, "invalidate_tree_for_backend"):
                try:
                    self.folder_cache.invalidate_tree_for_backend(adapter.backend_id, "")
                except Exception:
                    pass
            return

        if not touched_parents:
            return

        ancestors: set[str] = set()
        for parent in touched_parents:
            norm = clean_rel_path(parent) if parent else ""
            if self.listing_cache is not None:
                try:
                    target = adapter.target(norm)
                    self.listing_cache.invalidate(target, namespace=adapter.cache_namespace)
                except Exception:
                    pass
            segs = logical_segments(norm) if norm else []
            for idx in range(len(segs), -1, -1):
                ancestors.add(canonical_path(segs[:idx]))

        for anc in ancestors:
            self.index_db.invalidate_folder_aggregate(adapter.backend_id, adapter.fingerprint, anc)
            if self.folder_cache is not None and hasattr(self.folder_cache, "invalidate_for_backend"):
                try:
                    self.folder_cache.invalidate_for_backend(adapter.backend_id, anc)
                except Exception:
                    pass

    def bootstrap_root(
        self,
        adapter: RcloneBackendAdapter,
        *,
        max_pages: int | None = None,
        cancel_token: RcloneCancelToken | None = None,
    ) -> dict[str, Any]:
        """Run or resume a checkpointed drive-wide ``scope='root'`` cursor bootstrap."""
        ok, kind = adapter_changes_kind(adapter)
        if not ok or not self.is_supported(adapter):
            return {"ok": False, "reason": "unsupported"}
        lock = self._scope_lock((adapter.fingerprint, "root", ""))
        with lock:
            return self._bootstrap_root_locked(
                adapter,
                backend_kind=kind,
                max_pages=max_pages or self.bootstrap_max_pages,
                cancel_token=cancel_token,
            )

    def _bootstrap_root_locked(
        self,
        adapter: RcloneBackendAdapter,
        *,
        backend_kind: str,
        max_pages: int,
        cancel_token: RcloneCancelToken | None,
    ) -> dict[str, Any]:
        rclone = self._rclone_for(adapter)
        if rclone is None:
            return {"ok": False, "reason": "no_rclone"}
        token = self._make_token(cancel_token)
        extra_args = _changes_extra_args_for_adapter(adapter)
        target = adapter.root
        total_upserts = 0
        total_deletes = 0
        pages_batches = 0
        resets = 0
        started = time.perf_counter()

        try:
            existing = self.index_db.get_cursor(adapter.backend_id, adapter.fingerprint, "root", "")
            if existing is not None and existing.get("status") == "ready" and existing.get("cursor"):
                return self._poll_delta_locked(
                    adapter,
                    backend_kind=backend_kind,
                    scope="root",
                    scope_path="",
                    cancel_token=token,
                    min_interval_seconds=0.0,
                )

            # Resume checkpoint if previously bootstrapping.
            saved_cursor = str(existing.get("cursor") or "") if existing else ""
            list_page_token = str(existing.get("list_page_token") or "") if existing else ""
            root_id = str(existing.get("root_id") or "") if existing else ""
            drive_id = str(existing.get("drive_id") or "") if existing else ""
            is_fresh_start = not (existing and existing.get("status") == "bootstrapping" and (saved_cursor or list_page_token))

            if is_fresh_start:
                saved_cursor = ""
                list_page_token = ""
            bootstrap_started_wall = time.time()

            while True:
                if self._shutdown_event.is_set() or token.cancelled:
                    raise RcloneCancelled()

                if backend_kind == "drive":
                    # Drive initial bootstrap uses list_page_token (with empty cursor!) and keeps
                    # the page-1 startPageToken in saved_cursor for post-bootstrap delta catch-up.
                    res: BackendChangesResult = rclone.backend_changes(
                        target,
                        cursor="",
                        list_page_token=list_page_token,
                        max_pages=max_pages,
                        cancel_token=token,
                        extra_args=extra_args,
                    )
                else:
                    res = rclone.backend_changes(
                        target,
                        cursor=saved_cursor,
                        recursive=True,
                        max_pages=max_pages,
                        cancel_token=token,
                        extra_args=extra_args,
                    )

                if not res.ok:
                    if res.reason == "command_unsupported":
                        self._mark_unsupported(adapter)
                    return {"ok": False, "reason": res.reason, "detail": res.detail}

                if res.reset:
                    resets += 1
                    self.index_db.clear_scope(
                        adapter.backend_id,
                        adapter.fingerprint,
                        "root",
                        "",
                        case_sensitive=(backend_kind == "drive"),
                    )
                    self._invalidate_touched_caches(adapter, set(), full_reset=True)
                    if resets > _MAX_RESET_RETRIES:
                        return {"ok": False, "reason": "reset_loop"}
                    saved_cursor = ""
                    list_page_token = ""
                    root_id = ""
                    drive_id = ""
                    is_fresh_start = True
                    continue

                pages_batches += 1
                if res.root_id:
                    root_id = res.root_id
                if res.drive_id:
                    drive_id = res.drive_id
                if backend_kind == "drive":
                    if res.cursor and not saved_cursor:
                        saved_cursor = res.cursor
                    list_page_token = res.list_page_token
                else:
                    saved_cursor = res.cursor

                still_more = bool(res.has_more)
                # For Drive, wait to mark ready until post-bootstrap delta catch-up finishes.
                batch_status = "bootstrapping" if (still_more or backend_kind == "drive") else "ready"
                stats = self.index_db.apply_changes_batch(
                    adapter.backend_id,
                    adapter.fingerprint,
                    backend_kind=backend_kind,
                    scope="root",
                    scope_path="",
                    entries=[e.to_dict() for e in res.entries],
                    cursor=saved_cursor,
                    list_page_token=list_page_token if still_more else "",
                    root_id=root_id,
                    drive_id=drive_id,
                    has_more=still_more,
                    status=batch_status,
                    reset=is_fresh_start,
                    preserve_newer_than=bootstrap_started_wall if is_fresh_start else None,
                )
                is_fresh_start = False
                total_upserts += stats["upserts"]
                total_deletes += stats["deletes"]

                if not still_more:
                    break

            # Google Drive post-bootstrap delta catch-up using the startPageToken captured on page 1.
            if backend_kind == "drive" and saved_cursor:
                catchup = self._poll_delta_locked(
                    adapter,
                    backend_kind=backend_kind,
                    scope="root",
                    scope_path="",
                    cancel_token=token,
                    min_interval_seconds=0.0,
                    allow_reset_rebootstrap=False,
                )
                if not catchup.get("ok"):
                    # Even if the immediate delta catch-up hits a transient error, mark cursor saved
                    # so subsequent retries don't discard the completed Files.List bootstrap.
                    return catchup
                total_upserts += int(catchup.get("upserts") or 0)
                total_deletes += int(catchup.get("deletes") or 0)

            elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            workertrace.append(
                "index_bootstrap_complete",
                backend_id=adapter.backend_id,
                backend_kind=backend_kind,
                scope="root",
                batches=pages_batches,
                upserts=total_upserts,
                deletes=total_deletes,
                elapsed_ms=elapsed_ms,
            )
            return {
                "ok": True,
                "scope": "root",
                "upserts": total_upserts,
                "deletes": total_deletes,
                "batches": pages_batches,
                "cursor": saved_cursor,
            }
        except RcloneCancelled:
            return {"ok": False, "reason": "cancelled"}
        finally:
            self._release_token(token, cancel_token)

    def bootstrap_dropbox_folder(
        self,
        adapter: RcloneBackendAdapter,
        rel_path: str,
        *,
        max_pages: int | None = None,
        cancel_token: RcloneCancelToken | None = None,
    ) -> dict[str, Any]:
        """Fast targeted non-recursive bootstrap for one huge Dropbox folder."""
        ok, kind = adapter_changes_kind(adapter)
        if not ok or kind != "dropbox" or not self.is_supported(adapter):
            return {"ok": False, "reason": "unsupported"}
        norm_path = clean_rel_path(rel_path) if rel_path else ""
        if not norm_path:
            return self.bootstrap_root(adapter, max_pages=max_pages, cancel_token=cancel_token)
        lock = self._scope_lock((adapter.fingerprint, "folder", norm_path))
        with lock:
            rclone = self._rclone_for(adapter)
            if rclone is None:
                return {"ok": False, "reason": "no_rclone"}
            token = self._make_token(cancel_token)
            extra_args = _changes_extra_args_for_adapter(adapter)
            target = adapter.target(norm_path)
            saved_cursor = ""
            is_fresh_start = True
            total_upserts = 0
            total_deletes = 0
            batches = 0
            resets = 0
            try:
                # If drive-wide root indexing already completed while we waited or
                # before we started, reuse it instead of wiping and re-fetching the folder.
                indexed, scope_kind, _synced_at = self.index_db.has_indexed_scope(
                    adapter.backend_id,
                    adapter.fingerprint,
                    norm_path,
                    case_sensitive=False,
                )
                if indexed and scope_kind == "root":
                    return {
                        "ok": True,
                        "scope": "root",
                        "scope_path": "",
                        "skipped": True,
                        "upserts": 0,
                        "deletes": 0,
                        "batches": 0,
                    }
                existing = self.index_db.get_cursor(adapter.backend_id, adapter.fingerprint, "folder", norm_path)
                if existing and existing.get("status") == "ready" and existing.get("cursor"):
                    return self._poll_delta_locked(
                        adapter,
                        backend_kind="dropbox",
                        scope="folder",
                        scope_path=norm_path,
                        cancel_token=token,
                        min_interval_seconds=0.0,
                    )
                if existing and existing.get("status") == "bootstrapping" and existing.get("cursor"):
                    saved_cursor = str(existing["cursor"])
                    is_fresh_start = False

                while True:
                    if self._shutdown_event.is_set() or token.cancelled:
                        raise RcloneCancelled()
                    res = rclone.backend_changes(
                        target,
                        cursor=saved_cursor,
                        recursive=False,
                        max_pages=max_pages or self.bootstrap_max_pages,
                        cancel_token=token,
                        extra_args=extra_args,
                    )
                    if not res.ok:
                        if res.reason == "command_unsupported":
                            self._mark_unsupported(adapter)
                        return {"ok": False, "reason": res.reason, "detail": res.detail}
                    if res.reset:
                        resets += 1
                        self.index_db.clear_scope(
                            adapter.backend_id,
                            adapter.fingerprint,
                            "folder",
                            norm_path,
                            case_sensitive=False,
                        )
                        self._invalidate_touched_caches(adapter, {norm_path}, full_reset=False)
                        if resets > _MAX_RESET_RETRIES:
                            return {"ok": False, "reason": "reset_loop"}
                        saved_cursor = ""
                        is_fresh_start = True
                        continue
                    batches += 1
                    saved_cursor = res.cursor
                    still_more = bool(res.has_more)
                    stats = self.index_db.apply_changes_batch(
                        adapter.backend_id,
                        adapter.fingerprint,
                        backend_kind="dropbox",
                        scope="folder",
                        scope_path=norm_path,
                        entries=[e.to_dict() for e in res.entries],
                        cursor=saved_cursor,
                        has_more=still_more,
                        status="bootstrapping" if still_more else "ready",
                        reset=is_fresh_start,
                    )
                    is_fresh_start = False
                    total_upserts += stats["upserts"]
                    total_deletes += stats["deletes"]
                    if not still_more:
                        break
                return {
                    "ok": True,
                    "scope": "folder",
                    "scope_path": norm_path,
                    "upserts": total_upserts,
                    "deletes": total_deletes,
                    "batches": batches,
                    "cursor": saved_cursor,
                }
            except RcloneCancelled:
                return {"ok": False, "reason": "cancelled"}
            finally:
                self._release_token(token, cancel_token)

    def poll_delta(
        self,
        adapter: RcloneBackendAdapter,
        *,
        scope: str = "root",
        scope_path: str = "",
        cancel_token: RcloneCancelToken | None = None,
        min_interval_seconds: float = 0.0,
    ) -> dict[str, Any]:
        """Poll incremental changes for an indexed scope; handles ``reset: true`` cleanly."""
        ok, kind = adapter_changes_kind(adapter)
        if not ok or not self.is_supported(adapter):
            return {"ok": False, "reason": "unsupported"}
        norm_scope_path = clean_rel_path(scope_path) if scope_path else ""
        lock = self._scope_lock((adapter.fingerprint, scope, norm_scope_path))
        with lock:
            return self._poll_delta_locked(
                adapter,
                backend_kind=kind,
                scope=scope,
                scope_path=norm_scope_path,
                cancel_token=cancel_token,
                min_interval_seconds=min_interval_seconds,
            )

    def _poll_delta_locked(
        self,
        adapter: RcloneBackendAdapter,
        *,
        backend_kind: str,
        scope: str,
        scope_path: str,
        cancel_token: RcloneCancelToken | None,
        min_interval_seconds: float,
        allow_reset_rebootstrap: bool = True,
    ) -> dict[str, Any]:
        rclone = self._rclone_for(adapter)
        if rclone is None:
            return {"ok": False, "reason": "no_rclone"}
        cur = self.index_db.get_cursor(adapter.backend_id, adapter.fingerprint, scope, scope_path)
        if cur is None or not cur.get("cursor"):
            if scope == "folder" and scope_path and backend_kind == "dropbox":
                return {"ok": False, "reason": "no_cursor"}
            return self._bootstrap_root_locked(
                adapter,
                backend_kind=backend_kind,
                max_pages=self.bootstrap_max_pages,
                cancel_token=cancel_token,
            )

        now = time.time()
        synced_at = float(cur.get("synced_at") or 0.0)
        if min_interval_seconds > 0 and cur.get("status") == "ready" and (now - synced_at) < min_interval_seconds:
            return {"ok": True, "skipped": True, "upserts": 0, "deletes": 0, "cursor": cur["cursor"]}

        token = self._make_token(cancel_token)
        extra_args = _changes_extra_args_for_adapter(adapter)
        target = adapter.target(scope_path) if scope_path else adapter.root
        cursor = str(cur["cursor"])
        root_id = str(cur.get("root_id") or "")
        drive_id = str(cur.get("drive_id") or "")
        total_upserts = 0
        total_deletes = 0
        all_touched: set[str] = set()
        started = time.perf_counter()

        try:
            while True:
                if self._shutdown_event.is_set() or token.cancelled:
                    raise RcloneCancelled()
                res = rclone.backend_changes(
                    target,
                    cursor=cursor,
                    recursive=(True if scope == "root" else False) if backend_kind == "dropbox" else None,
                    max_pages=DEFAULT_DELTA_MAX_PAGES,
                    cancel_token=token,
                    extra_args=extra_args,
                )
                if not res.ok:
                    if res.reason == "command_unsupported":
                        self._mark_unsupported(adapter)
                    return {"ok": False, "reason": res.reason, "detail": res.detail}

                if res.reset:
                    self.index_db.clear_scope(
                        adapter.backend_id,
                        adapter.fingerprint,
                        scope,
                        scope_path,
                        case_sensitive=(backend_kind == "drive"),
                    )
                    self._invalidate_touched_caches(adapter, set(), full_reset=True)
                    workertrace.append(
                        "index_cursor_reset",
                        backend_id=adapter.backend_id,
                        backend_kind=backend_kind,
                        scope=scope,
                        scope_path=scope_path,
                    )
                    if allow_reset_rebootstrap:
                        if scope == "root":
                            reseed = self._bootstrap_root_locked(
                                adapter,
                                backend_kind=backend_kind,
                                max_pages=self.bootstrap_max_pages,
                                cancel_token=token,
                            )
                            reseed["reset_recovered"] = True
                            return reseed
                    return {"ok": False, "reason": "reset", "reset": True}

                cursor = res.cursor or cursor
                if res.root_id:
                    root_id = res.root_id
                if res.drive_id:
                    drive_id = res.drive_id
                still_more = bool(res.has_more)
                stats = self.index_db.apply_changes_batch(
                    adapter.backend_id,
                    adapter.fingerprint,
                    backend_kind=backend_kind,
                    scope=scope,
                    scope_path=scope_path,
                    entries=[e.to_dict() for e in res.entries],
                    cursor=cursor,
                    root_id=root_id,
                    drive_id=drive_id,
                    has_more=still_more,
                    status="bootstrapping" if still_more else "ready",
                )
                total_upserts += stats["upserts"]
                total_deletes += stats["deletes"]
                all_touched.update(stats["touched_parents"])
                if not still_more:
                    break

            if all_touched:
                self._invalidate_touched_caches(adapter, all_touched, full_reset=False)
            elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            workertrace.append(
                "index_delta_poll",
                backend_id=adapter.backend_id,
                backend_kind=backend_kind,
                scope=scope,
                scope_path=scope_path,
                upserts=total_upserts,
                deletes=total_deletes,
                touched_parents=len(all_touched),
                elapsed_ms=elapsed_ms,
            )
            return {
                "ok": True,
                "scope": scope,
                "scope_path": scope_path,
                "upserts": total_upserts,
                "deletes": total_deletes,
                "touched_parents": all_touched,
                "cursor": cursor,
            }
        except RcloneCancelled:
            return {"ok": False, "reason": "cancelled"}
        finally:
            self._release_token(token, cancel_token)

    def trigger_background_poll(
        self,
        adapter: RcloneBackendAdapter,
        *,
        scope: str = "root",
        scope_path: str = "",
        min_interval_seconds: float | None = None,
    ) -> bool:
        """Schedule a deduplicated non-blocking background delta poll (or bootstrap)."""
        if self._shutdown_event.is_set() or not self.is_supported(adapter):
            return False
        norm_scope_path = clean_rel_path(scope_path) if scope_path else ""
        key = (adapter.fingerprint, scope, norm_scope_path)
        effective_min = (
            self.poll_min_interval_seconds
            if min_interval_seconds is None
            else max(0.0, float(min_interval_seconds))
        )
        with self._lock:
            if self._shutdown_event.is_set() or key in self._inflight_bg:
                return False
            self._inflight_bg.add(key)

        def _worker() -> None:
            try:
                cur = self.index_db.get_cursor(adapter.backend_id, adapter.fingerprint, scope, norm_scope_path)
                if cur is not None and cur.get("status") == "ready" and cur.get("cursor"):
                    self.poll_delta(
                        adapter,
                        scope=scope,
                        scope_path=norm_scope_path,
                        min_interval_seconds=effective_min,
                    )
                elif scope == "folder" and norm_scope_path:
                    self.bootstrap_dropbox_folder(adapter, norm_scope_path)
                else:
                    self.bootstrap_root(adapter)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._inflight_bg.discard(key)
                    self._threads.discard(threading.current_thread())

        thread = threading.Thread(
            target=_worker,
            daemon=True,
            name=f"index-sync-{adapter.backend_id}",
        )
        with self._lock:
            if self._shutdown_event.is_set():
                self._inflight_bg.discard(key)
                return False
            self._threads.add(thread)
        thread.start()
        return True

    def start_background_sync(self) -> list[str]:
        """Start background drive-wide cursor sync for every eligible registered backend."""
        started: list[str] = []
        for adapter in self.backend_registry.backends:
            if isinstance(adapter, RcloneBackendAdapter) and self.is_supported(adapter):
                if self.trigger_background_poll(adapter, scope="root", scope_path="", min_interval_seconds=0.0):
                    started.append(adapter.backend_id)
        return started

    def shutdown(self) -> None:
        self._shutdown_event.set()
        with self._lock:
            tokens = list(self._active_tokens)
            threads = list(self._threads)
        for token in tokens:
            token.cancel()
        for thread in threads:
            thread.join(timeout=2.0)
