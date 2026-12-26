"""Validated, browser-owned Photo Map metadata cache."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
from pathlib import Path
from typing import Any
from .cacheio import replace_file_atomic
from .config import PHOTO_MAP_CACHE_BATCH_LIMIT, PHOTO_MAP_CACHE_DIR
from .errors import BrowserError
from .paths import (
    PATH_SCHEMA_CANONICAL,
    PATH_SCHEMA_LEGACY,
    CanonicalPathError,
    clean_rel_path,
    from_legacy_rel_path,
    logical_segments,
    parent_canonical_path,
)


CACHE_DIR = PHOTO_MAP_CACHE_DIR
CACHE_SCHEMA_VERSION = PATH_SCHEMA_CANONICAL
MAX_BATCH_ENTRIES = PHOTO_MAP_CACHE_BATCH_LIMIT
MAX_CACHED_ENTRIES = 50_000
MAX_CONTENT_CACHE_ENTRIES = 50_000
MAX_CAPTURE_DATE_LENGTH = 128
_CACHE_LOCK = threading.RLock()
_CONTENT_CACHE_COUNT_ROOT: Path | None = None
_CONTENT_CACHE_COUNT: int | None = None


def _bad(message: str) -> BrowserError:
    from http import HTTPStatus

    return BrowserError(HTTPStatus.BAD_REQUEST, message)


def normalize_cache_path(raw: object, *, allow_empty: bool = False) -> str:
    """Accept one HTTP or API path after the caller's single URL decode.

    ``clean_rel_path`` rejects a leading slash, a raw backslash, a drive
    prefix, parent segments, and every percent token other than the three
    canonical escapes. This function does not call ``unquote`` again.
    """
    text = "" if raw is None else str(raw)
    try:
        normalized = clean_rel_path(text)
        if normalized:
            logical_segments(normalized)
    except CanonicalPathError as exc:
        raise _bad("Photo Map paths must be relative remote paths.") from exc
    if not allow_empty and not normalized:
        raise _bad("Photo Map file path is required.")
    return normalized


def _legacy_cache_path(raw: object) -> str:
    """Migrate one schema-1 path. Percent signs are literal; nothing is guessed."""
    text = "" if raw is None else str(raw)
    if text.startswith(("/", "\\")):
        raise CanonicalPathError("Legacy Photo Map path is not relative.")
    return from_legacy_rel_path(text)


def _is_direct_child(path: str, folder: str) -> bool:
    if not path:
        return False
    return parent_canonical_path(path) == (folder or "")


def normalize_listing_identity(size: object, modified_time: object) -> tuple[int, float | None]:
    if isinstance(size, bool):
        raise _bad("Photo Map listing size must be a non-negative integer.")
    try:
        normalized_size = int(size)
    except (TypeError, ValueError, OverflowError) as exc:
        raise _bad("Photo Map listing size must be a non-negative integer.") from exc
    if normalized_size < 0 or normalized_size != size:
        raise _bad("Photo Map listing size must be a non-negative integer.")

    normalized_time = _finite_optional(modified_time, "Photo Map modification time must be finite or null.")
    return normalized_size, normalized_time


def photo_map_cache_key(path: object, size: object, modified_time: object) -> str:
    normalized_path = normalize_cache_path(path)
    normalized_size, normalized_time = normalize_listing_identity(size, modified_time)
    identity = {
        "modified_time": normalized_time,
        "path": normalized_path,
        "size": normalized_size,
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _cache_file_path(folder: str, *, backend_namespace: str | None = None) -> Path:
    key_text = f"{backend_namespace}\x00{folder}" if backend_namespace else folder
    digest = hashlib.sha256(key_text.encode("utf-8")).hexdigest()
    return CACHE_DIR / digest[:2] / f"{digest}.json"


def _finite_optional(value: object, message: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise _bad(message)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise _bad(message) from exc
    if not math.isfinite(number):
        raise _bad(message)
    return number


def _validate_record(record: object, folder: str) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise _bad("Each Photo Map cache entry must be an object.")
    path = normalize_cache_path(record.get("path"))
    if not _is_direct_child(path, folder):
        raise _bad("Photo Map cache entries must belong to the requested folder.")
    source_path = normalize_cache_path(record.get("source_path", path))
    if source_path != path:
        raise _bad("Photo Map source_path must match path.")
    size, modified_time = normalize_listing_identity(record.get("size"), record.get("modified_time"))
    status = str(record.get("status") or "")
    if status not in {"located", "no-location", "unsupported", "error"}:
        raise _bad("Unsupported Photo Map cache status.")

    latitude = _finite_optional(record.get("latitude"), "Photo Map latitude must be finite or null.")
    longitude = _finite_optional(record.get("longitude"), "Photo Map longitude must be finite or null.")
    if status == "located":
        if latitude is None or longitude is None or not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
            raise _bad("Located Photo Map entries require valid coordinates.")
    elif latitude is not None or longitude is not None:
        raise _bad("Non-located Photo Map entries cannot contain coordinates.")

    capture_date = record.get("capture_date")
    if capture_date is not None and (not isinstance(capture_date, str) or len(capture_date) > MAX_CAPTURE_DATE_LENGTH):
        raise _bad("Photo Map capture_date must be a short string or null.")
    capture_date_ms = _finite_optional(record.get("capture_date_ms"), "Photo Map capture_date_ms must be finite or null.")
    listing_date_ms = _finite_optional(record.get("listing_date_ms"), "Photo Map listing_date_ms must be finite or null.")
    media_kind = record.get("media_kind")
    if media_kind is not None and media_kind not in {"photo", "video"}:
        raise _bad("Photo Map media_kind is invalid.")
    reason = record.get("reason")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 128):
        raise _bad("Photo Map reason must be a short string or null.")
    quicktime_parser_version = record.get("quicktime_parser_version")
    if quicktime_parser_version is not None and (
        not isinstance(quicktime_parser_version, str) or len(quicktime_parser_version) > 128
    ):
        raise _bad("Photo Map QuickTime parser version must be a short string or null.")

    normalized = {
        "path": path,
        "source_path": source_path,
        "size": size,
        "modified_time": modified_time,
        "status": status,
        "media_kind": media_kind,
        "latitude": latitude,
        "longitude": longitude,
        "capture_date": capture_date,
        "capture_date_ms": capture_date_ms,
        "listing_date_ms": listing_date_ms,
        "reason": reason,
    }
    if quicktime_parser_version is not None:
        normalized["quicktime_parser_version"] = quicktime_parser_version
    normalized["cache_key"] = photo_map_cache_key(path, size, modified_time)
    return normalized


def _read_payload(path: Path, folder: str, *, backend_namespace: str | None = None) -> dict[str, Any]:
    empty = {"schema_version": CACHE_SCHEMA_VERSION, "folder": folder, "entries": {}}
    if backend_namespace:
        empty["backend_namespace"] = backend_namespace
    if not path.is_file():
        return empty
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return empty
    if not isinstance(payload, dict):
        return empty
    version = payload.get("schema_version")
    stored_folder = payload.get("folder")
    stored_namespace = payload.get("backend_namespace")
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return empty
    if backend_namespace:
        if stored_namespace != backend_namespace:
            return empty
    elif stored_namespace is not None:
        return empty
    if version == PATH_SCHEMA_LEGACY:
        if backend_namespace:
            return empty
        try:
            stored_folder = _legacy_cache_path(stored_folder or "")
        except CanonicalPathError:
            return empty
        if stored_folder != folder:
            return empty
        migrated: dict[str, Any] = {}
        for record in entries.values():
            if not isinstance(record, dict):
                continue
            rewritten = dict(record)
            try:
                rewritten["path"] = _legacy_cache_path(rewritten.get("path"))
                if "source_path" in rewritten:
                    rewritten["source_path"] = _legacy_cache_path(rewritten.get("source_path"))
                migrated_key = photo_map_cache_key(
                    rewritten["path"],
                    rewritten.get("size"),
                    rewritten.get("modified_time"),
                )
            except (BrowserError, CanonicalPathError, TypeError, ValueError):
                continue
            migrated[migrated_key] = rewritten
        return {"schema_version": CACHE_SCHEMA_VERSION, "folder": folder, "entries": migrated}
    if version != CACHE_SCHEMA_VERSION or stored_folder != folder:
        return empty
    result = {"schema_version": CACHE_SCHEMA_VERSION, "folder": folder, "entries": entries}
    if backend_namespace:
        result["backend_namespace"] = backend_namespace
    return result


def _write_payload(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="photo-map-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        replace_file_atomic(Path(temp_name), path)
    finally:
        try:
            Path(temp_name).unlink(missing_ok=True)
        except OSError:
            pass


class PhotoMapCache:
    def read(
        self,
        folder_path: object,
        *,
        backend_namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        folder = normalize_cache_path(folder_path, allow_empty=True)
        ns = str(backend_namespace).strip() if backend_namespace else None
        with _CACHE_LOCK:
            payload = _read_payload(_cache_file_path(folder, backend_namespace=ns), folder, backend_namespace=ns)
        records = []
        for key, record in payload["entries"].items():
            try:
                normalized = _validate_record(record, folder)
            except BrowserError:
                continue
            if normalized["cache_key"] == key:
                records.append(normalized)
        records.sort(key=lambda item: (str(item["path"]).casefold(), item["cache_key"]))
        return records

    def write_batch(
        self,
        folder_path: object,
        records: object,
        *,
        backend_namespace: str | None = None,
    ) -> int:
        folder = normalize_cache_path(folder_path, allow_empty=True)
        ns = str(backend_namespace).strip() if backend_namespace else None
        if not isinstance(records, list) or not records:
            raise _bad("Photo Map cache entries must be a non-empty array.")
        if len(records) > MAX_BATCH_ENTRIES:
            raise _bad(f"Photo Map cache batches are limited to {MAX_BATCH_ENTRIES} entries.")
        normalized_records = [_validate_record(record, folder) for record in records]
        with _CACHE_LOCK:
            path = _cache_file_path(folder, backend_namespace=ns)
            payload = _read_payload(path, folder, backend_namespace=ns)
            entries = dict(payload["entries"])
            paths_written = {record["path"] for record in normalized_records}
            for key, old_record in list(entries.items()):
                if isinstance(old_record, dict) and old_record.get("path") in paths_written:
                    del entries[key]
            for record in normalized_records:
                entries[record["cache_key"]] = record
            if len(entries) > MAX_CACHED_ENTRIES:
                raise _bad(f"Photo Map cache is limited to {MAX_CACHED_ENTRIES} entries per folder.")
            out_payload: dict[str, Any] = {
                "schema_version": CACHE_SCHEMA_VERSION,
                "folder": folder,
                "entries": entries,
            }
            if ns:
                out_payload["backend_namespace"] = ns
            _write_payload(path, out_payload)
        return len(normalized_records)

    @staticmethod
    def _content_cache_path(content_id: str) -> Path:
        digest = hashlib.sha256(str(content_id).encode("utf-8")).hexdigest()
        return CACHE_DIR / "by_content" / digest[:2] / f"{digest}.json"

    def has_content_entries(self) -> bool:
        """Return True if at least one shared ``by_content/`` Photo Map record exists."""
        root = CACHE_DIR / "by_content"
        with _CACHE_LOCK:
            if not root.is_dir():
                return False
            try:
                for shard in root.iterdir():
                    if shard.is_dir():
                        for item in shard.iterdir():
                            if item.is_file() and item.suffix == ".json":
                                return True
            except OSError:
                return False
            return False

    def read_by_content_id(self, content_id: str) -> dict[str, Any] | None:
        """Read validated Photo Map GPS/capture metadata keyed by verified ``content_id``."""
        cid = str(content_id or "").strip()
        if not cid:
            return None
        path = self._content_cache_path(cid)
        with _CACHE_LOCK:
            if not path.is_file():
                return None
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                return None
            if not isinstance(raw, dict) or raw.get("schema_version") != CACHE_SCHEMA_VERSION:
                return None
            if raw.get("content_id") != cid or not isinstance(raw.get("metadata"), dict):
                return None
            try:
                os.utime(path, None)
            except OSError:
                pass
            return dict(raw["metadata"])

    def write_by_content_id(
        self,
        content_id: str,
        record: dict[str, Any],
        *,
        prune: bool = True,
    ) -> bool:
        """Store validated Photo Map GPS/capture metadata under a verified ``content_id``."""
        cid = str(content_id or "").strip()
        if not cid or not isinstance(record, dict):
            return False
        status = str(record.get("status") or "").strip()
        if status == "error":
            return False
        if status not in {"located", "no-location", "unsupported"}:
            raise _bad("Photo Map content cache status is invalid.")
        media_kind = record.get("media_kind")
        if media_kind is not None:
            media_kind = str(media_kind).strip()
            if media_kind not in {"photo", "video"}:
                raise _bad("Photo Map media_kind must be photo or video.")
        lat = _finite_optional(record.get("latitude"), "Photo Map latitude must be finite.")
        lon = _finite_optional(record.get("longitude"), "Photo Map longitude must be finite.")
        if status == "located":
            if lat is None or lon is None:
                raise _bad("Located Photo Map records require finite latitude and longitude.")
        if lat is not None and not (-90.0 <= lat <= 90.0):
            raise _bad("Photo Map latitude is out of range.")
        if lon is not None and not (-180.0 <= lon <= 180.0):
            raise _bad("Photo Map longitude is out of range.")
        capture_date = record.get("capture_date")
        if capture_date is not None:
            capture_date = str(capture_date)[:MAX_CAPTURE_DATE_LENGTH]
        capture_date_ms = _finite_optional(record.get("capture_date_ms"), "Photo Map capture_date_ms must be finite.")
        listing_date_ms = _finite_optional(record.get("listing_date_ms"), "Photo Map listing_date_ms must be finite.")
        metadata = {
            "status": status,
            "media_kind": media_kind,
            "latitude": lat,
            "longitude": lon,
            "capture_date": capture_date,
            "capture_date_ms": capture_date_ms,
            "listing_date_ms": listing_date_ms,
            "reason": str(record.get("reason"))[:256] if record.get("reason") is not None else None,
            "quicktime_parser_version": record.get("quicktime_parser_version"),
        }
        payload = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "content_id": cid,
            "metadata": metadata,
        }
        with _CACHE_LOCK:
            global _CONTENT_CACHE_COUNT_ROOT, _CONTENT_CACHE_COUNT
            root = CACHE_DIR / "by_content"
            target_path = self._content_cache_path(cid)
            existed = target_path.is_file()
            _write_payload(target_path, payload)
            if _CONTENT_CACHE_COUNT_ROOT == root and _CONTENT_CACHE_COUNT is not None:
                if not existed:
                    _CONTENT_CACHE_COUNT += 1
            else:
                _CONTENT_CACHE_COUNT_ROOT = root
                _CONTENT_CACHE_COUNT = None
            if prune:
                self._prune_content_cache_locked()
        return True

    def prune_content_cache(self, *, force: bool = False) -> int:
        """Evict oldest shared content-cache entries above ``MAX_CONTENT_CACHE_ENTRIES``."""
        with _CACHE_LOCK:
            return self._prune_content_cache_locked(force=force)

    def _prune_content_cache_locked(self, *, force: bool = False) -> int:
        global _CONTENT_CACHE_COUNT_ROOT, _CONTENT_CACHE_COUNT
        max_entries = max(1, int(MAX_CONTENT_CACHE_ENTRIES))
        root = CACHE_DIR / "by_content"
        if not root.is_dir():
            _CONTENT_CACHE_COUNT_ROOT = root
            _CONTENT_CACHE_COUNT = 0
            return 0
        if (
            not force
            and _CONTENT_CACHE_COUNT_ROOT == root
            and _CONTENT_CACHE_COUNT is not None
            and _CONTENT_CACHE_COUNT <= max_entries
        ):
            return 0
        files: list[tuple[int, str, Path]] = []
        for item in root.rglob("*.json"):
            try:
                st = item.stat()
                files.append((int(st.st_mtime_ns), item.name, item))
            except OSError:
                continue
        _CONTENT_CACHE_COUNT_ROOT = root
        if len(files) <= max_entries:
            _CONTENT_CACHE_COUNT = len(files)
            return 0
        files.sort(key=lambda row: (row[0], row[1]))
        evict_count = len(files) - max_entries
        removed = 0
        for _, _, victim in files[:evict_count]:
            try:
                victim.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        _CONTENT_CACHE_COUNT = max(0, len(files) - removed)
        return removed
