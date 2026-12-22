"""Folder-cache record schema, serialization, and validation helpers."""
from __future__ import annotations

from typing import Any

from .folderdiff import DIFF_LOADING, DIFF_UNAVAILABLE

DIFF_CACHE_SCHEMA_VERSION = 10


def build_cache_record(
    remote_path: str,
    acc: dict[str, Any],
    *,
    complete: bool,
    local_root: str | None,
    now: float,
    backend_id: str | None = None,
    backend_fingerprint: str | None = None,
    rel_path: str | None = None,
) -> dict[str, Any]:
    """Build the on-disk folder-cache record for one accumulated state."""
    return {
        "schema_version": DIFF_CACHE_SCHEMA_VERSION,
        "backend_id": backend_id,
        "backend_fingerprint": backend_fingerprint,
        "rel_path": rel_path,
        "remote_path": remote_path,
        "local_root": local_root,
        "presence": acc.get("presence", "present"),
        "last_error": acc.get("last_error"),
        "size": acc.get("size", 0),
        "file_count": acc.get("count", 0),
        "newest_mtime": acc.get("mtime"),
        "subtree_digest": acc.get("subtree_digest") if complete else None,
        "has_internal_ambiguity": bool(acc.get("has_internal_ambiguity", False)),
        "has_compat_names": bool(acc.get("has_compat_names", False)),
        "diff_status": acc.get("diff_status", DIFF_UNAVAILABLE if local_root is None else DIFF_LOADING),
        "diff_complete": acc.get("diff_complete", local_root is None),
        "first_diff_path": acc.get("first_diff_path"),
        "file_statuses": acc.get("file_statuses", {}),
        "direct_items": acc.get("direct_items", []),
        "direct_files": acc.get("direct_files", []),
        "direct_folders": acc.get("direct_folders", []),
        "normalized_entries": acc.get("normalized_entries", []),
        "complete": complete,
        "cached_at": now,
    }


def build_lightweight_cache_record(
    remote_path: str,
    acc: dict[str, Any],
    *,
    complete: bool,
    local_root: str | None,
    now: float,
    backend_id: str | None = None,
    backend_fingerprint: str | None = None,
    rel_path: str | None = None,
) -> dict[str, Any]:
    """Build a compact aggregate-only folder-cache record (zero 3x file-array duplication)."""
    return {
        "schema_version": DIFF_CACHE_SCHEMA_VERSION,
        "lightweight": True,
        "backend_id": backend_id,
        "backend_fingerprint": backend_fingerprint,
        "rel_path": rel_path,
        "remote_path": remote_path,
        "local_root": local_root,
        "presence": acc.get("presence", "present"),
        "last_error": acc.get("last_error"),
        "size": acc.get("size", 0),
        "file_count": acc.get("count", 0),
        "newest_mtime": acc.get("mtime"),
        "subtree_digest": acc.get("subtree_digest") if complete else None,
        "has_internal_ambiguity": bool(acc.get("has_internal_ambiguity", False)),
        "has_compat_names": bool(acc.get("has_compat_names", False)),
        "diff_status": acc.get("diff_status", DIFF_UNAVAILABLE if local_root is None else DIFF_LOADING),
        "diff_complete": acc.get("diff_complete", local_root is None),
        "first_diff_path": acc.get("first_diff_path"),
        "file_statuses": acc.get("file_statuses", {}),
        "direct_folders": acc.get("direct_folders", []),
        "complete": complete,
        "cached_at": now,
    }


def validate_cache_record(
    data: dict[str, Any],
    *,
    expected_local_root: str | None,
    ttl_seconds: float,
    now: float,
    expected_backend_id: str | None = None,
    expected_backend_fingerprint: str | None = None,
    expected_rel_path: str | None = None,
    expected_remote_path: str | None = None,
) -> dict[str, Any] | None:
    """Return a usable cache record, or None when schema/context/TTL rules reject it."""
    if not isinstance(data, dict):
        return None
    if expected_backend_id is not None and data.get("schema_version") != DIFF_CACHE_SCHEMA_VERSION:
        return None
    if expected_backend_id is not None and data.get("backend_id") != expected_backend_id:
        return None
    if expected_backend_fingerprint is not None and data.get("backend_fingerprint") != expected_backend_fingerprint:
        return None
    if expected_rel_path is not None and data.get("rel_path") != expected_rel_path:
        return None
    if expected_remote_path is not None and data.get("remote_path") != expected_remote_path:
        return None
    if data.get("local_root") != expected_local_root:
        return None
    if expected_local_root is not None and data.get("schema_version") != DIFF_CACHE_SCHEMA_VERSION:
        return None
    if data.get("complete") and data.get("schema_version") != DIFF_CACHE_SCHEMA_VERSION:
        return None
    if data.get("complete"):
        if data.get("lightweight"):
            if "direct_folders" not in data:
                return None
        elif "direct_items" not in data or "direct_files" not in data or "direct_folders" not in data:
            return None
    if data.get("complete") and data.get("diff_complete") and any(
        (status or {}).get("diff_status") == DIFF_LOADING
        for status in (data.get("file_statuses") or {}).values()
    ):
        return None
    cached_at = data.get("cached_at")
    if cached_at is None:
        return None
    try:
        if now - float(cached_at) > ttl_seconds:
            return None
    except (TypeError, ValueError):
        return None
    return data
