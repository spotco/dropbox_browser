"""Pure helpers for deriving normalized per-backend hierarchy metadata."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat as stat_module
from typing import Any, Mapping

from .formatting import parse_rclone_time
from .ignored import is_ignored_name
from .namekeys import filename_compare_key
from .paths import (
    AmbiguousPathError,
    ResolutionStatus,
    child_canonical_path,
    is_reparse_or_symlink as _is_reparse_or_symlink,
)
from .windows_names import (
    decode_rclone_literal_escapes,
    resolve_local_source,
)

PRESENCE_UNKNOWN = "unknown"
PRESENCE_PRESENT = "present"
PRESENCE_MISSING = "missing"
PRESENCE_STALE = "stale"
PRESENCE_ERROR = "error"
PRESENCE_UNSUPPORTED = "unsupported"
PRESENCE_AMBIGUOUS = "ambiguous"


def _normalize_hashes(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for algo, digest in raw.items():
        if isinstance(algo, str) and isinstance(digest, str):
            a = algo.strip().lower()
            d = digest.strip().lower()
            if a and d:
                out[a] = d
    return out


_WINDOWS_COMPAT_CHARS = frozenset(':*?"<>|\u201b：＊？＂＜＞｜')


def _has_windows_compat_name(name: str) -> bool:
    if not name:
        return False
    if decode_rclone_literal_escapes(name) != name:
        return True
    if name.endswith((" ", ".")):
        return True
    for ch in name:
        if ch in _WINDOWS_COMPAT_CHARS or 0xF000 <= ord(ch) <= 0xF0FF:
            return True
    return False


def _is_path_within_root(candidate: Path, root: Path) -> bool:
    try:
        resolved_root = root.resolve()
        resolved_candidate = candidate.resolve()
        resolved_candidate.relative_to(resolved_root)
        return True
    except (OSError, ValueError):
        return False


@dataclass(frozen=True)
class DirectListingMetadata:
    direct_size: int
    direct_count: int
    direct_mtime: float | None
    subfolders: list[str]
    remote_children: dict[str, dict[str, Any]]
    direct_items: list[dict[str, Any]]
    direct_files: list[dict[str, Any]]
    direct_folders: list[dict[str, Any]]
    normalized_entries: list[dict[str, Any]] = ()  # type: ignore[assignment]
    child_rel_paths: tuple[str, ...] = ()
    has_internal_ambiguity: bool = False
    has_compat_names: bool = False


@dataclass(frozen=True)
class LocalDirectoryEnumeration:
    presence: str
    listing: DirectListingMetadata | None = None
    error: str | None = None


def _fast_suffix_casefold(name: str) -> str:
    """Equivalent to Path(name).suffix.casefold() without Path object allocation."""
    idx = name.rfind(".")
    if 0 < idx < len(name) - 1:
        return name[idx:].casefold()
    return ""


def parse_direct_listing_entries(
    items: list[dict[str, Any]],
    *,
    rel_path: str = "",
) -> list[dict[str, Any]]:
    """Fast path returning only ``normalized_entries`` for one non-recursive listing."""
    raw_by_name: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("Name") or item.get("Path") or ""
        if not name or "/" in name or "\\" in name or is_ignored_name(name):
            continue
        bucket = raw_by_name.get(name)
        if bucket is None:
            raw_by_name[name] = [item]
        else:
            bucket.append(item)

    rel_prefix = f"{rel_path}/" if rel_path else ""
    normalized_entries: list[dict[str, Any]] = []
    append_entry = normalized_entries.append
    for name, group in raw_by_name.items():
        duplicate_count = len(group)
        is_duplicate = duplicate_count > 1
        primary = group[0]
        if is_duplicate:
            any_dir = any(bool(entry.get("IsDir")) for entry in group)
            all_dir = all(bool(entry.get("IsDir")) for entry in group)
            type_conflict = any_dir and not all_dir
            item_time = None
            size_val = None
            provider_id_str = None
            hashes: dict[str, str] = {}
        else:
            any_dir = bool(primary.get("IsDir"))
            type_conflict = False
            item_time = parse_rclone_time(primary.get("ModTime"))
            raw_size = primary.get("Size")
            size_val = None if (any_dir or raw_size is None) else int(raw_size)
            provider_id = primary.get("ID")
            provider_id_str = str(provider_id) if provider_id is not None else None
            raw_hashes = primary.get("Hashes")
            hashes = _normalize_hashes(raw_hashes) if raw_hashes else {}

        child_rel = (rel_prefix + name) if ("%" not in name) else child_canonical_path(rel_path, name)
        unsupported = bool(primary.get("Unsupported", False))
        unsupported_reason = str(primary.get("UnsupportedReason")) if unsupported and primary.get("UnsupportedReason") else None

        append_entry({
            "name": name,
            "exact_name": name,
            "canonical_name": name,
            "rel_path": child_rel,
            "is_dir": any_dir,
            "size": size_val,
            "mtime": item_time,
            "provider_id": provider_id_str,
            "hashes": hashes,
            "readable": not unsupported,
            "unsupported": unsupported,
            "unsupported_reason": unsupported_reason,
            "duplicate_count": duplicate_count,
            "type_conflict": type_conflict,
        })
    return normalized_entries


def parse_direct_listing(
    items: list[dict[str, Any]],
    remote_path: str,
    *,
    rel_path: str = "",
) -> DirectListingMetadata:
    """Return direct folder metadata and normalized entries from one non-recursive listing."""
    direct_size = 0
    direct_count = 0
    direct_mtime: float | None = None
    subfolders: list[str] = []
    child_rel_paths: list[str] = []
    remote_children: dict[str, dict[str, Any]] = {}
    direct_items: list[dict[str, Any]] = []
    direct_files: list[dict[str, Any]] = []
    direct_folders: list[dict[str, Any]] = []

    raw_by_name: dict[str, list[tuple[dict[str, Any], float | None]]] = {}
    compare_key_names: dict[str, set[str]] = {}
    has_compat_names = False

    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("Name") or item.get("Path") or ""
        if not name or "/" in name or "\\" in name or is_ignored_name(name):
            continue
        item_time = parse_rclone_time(item.get("ModTime"))
        bucket = raw_by_name.get(name)
        if bucket is None:
            raw_by_name[name] = [(item, item_time)]
        else:
            bucket.append((item, item_time))
        ck = filename_compare_key(name)
        ck_set = compare_key_names.get(ck)
        if ck_set is None:
            compare_key_names[ck] = {name}
        else:
            ck_set.add(name)
        if not has_compat_names and _has_windows_compat_name(name):
            has_compat_names = True
        remote_children[name] = item
        direct_items.append(dict(item))
        if item_time and (direct_mtime is None or item_time > direct_mtime):
            direct_mtime = item_time

    has_internal_ambiguity = any(len(group) > 1 for group in raw_by_name.values()) or any(
        len(names) > 1 for names in compare_key_names.values()
    )

    normalized_entries: list[dict[str, Any]] = []
    seen_subfolder_paths: set[str] = set()
    rel_prefix = f"{rel_path}/" if rel_path else ""
    remote_prefix = remote_path if remote_path.endswith(":") else (remote_path.rstrip("/") + "/")

    for name, group in raw_by_name.items():
        duplicate_count = len(group)
        is_duplicate = duplicate_count > 1
        primary, primary_time = group[0]
        if is_duplicate:
            any_dir = any(bool(entry.get("IsDir")) for entry, _ in group)
            all_dir = all(bool(entry.get("IsDir")) for entry, _ in group)
            type_conflict = any_dir and not all_dir
            item_time = None
            size_val = None
            provider_id_str = None
            hashes = {}
        else:
            any_dir = bool(primary.get("IsDir"))
            type_conflict = False
            item_time = primary_time
            raw_size = primary.get("Size")
            size_val = None if (any_dir or raw_size is None) else int(raw_size)
            provider_id = primary.get("ID")
            provider_id_str = str(provider_id) if provider_id is not None else None
            raw_hashes = primary.get("Hashes")
            hashes = _normalize_hashes(raw_hashes) if raw_hashes else {}

        child_rel = (rel_prefix + name) if ("%" not in name) else child_canonical_path(rel_path, name)
        unsupported = bool(primary.get("Unsupported", False))
        unsupported_reason = str(primary.get("UnsupportedReason")) if unsupported and primary.get("UnsupportedReason") else None

        normalized_entries.append({
            "name": name,
            "exact_name": name,
            "canonical_name": name,
            "rel_path": child_rel,
            "is_dir": any_dir,
            "size": size_val,
            "mtime": item_time,
            "provider_id": provider_id_str,
            "hashes": hashes,
            "readable": not unsupported,
            "unsupported": unsupported,
            "unsupported_reason": unsupported_reason,
            "duplicate_count": duplicate_count,
            "type_conflict": type_conflict,
        })

        for entry, entry_time in group:
            if entry.get("IsDir"):
                folder_name = entry.get("Path") or entry.get("Name", "")
                if folder_name:
                    folder_remote_path = remote_prefix + folder_name
                    if not is_duplicate and folder_remote_path not in seen_subfolder_paths:
                        seen_subfolder_paths.add(folder_remote_path)
                        subfolders.append(folder_remote_path)
                        child_rel_paths.append(child_rel)
                    direct_folders.append({
                        "name": name,
                        "path": name,
                        "remote_path": folder_remote_path,
                        "mtime": entry_time,
                    })
            else:
                size = entry.get("Size") or 0
                if size > 0:
                    direct_size += size
                direct_count += 1
                file_remote_path = remote_prefix + name
                direct_files.append({
                    "name": name,
                    "path": name,
                    "remote_path": file_remote_path,
                    "extension": _fast_suffix_casefold(name),
                    "size": entry.get("Size"),
                    "mtime": entry_time,
                })

    return DirectListingMetadata(
        direct_size=direct_size,
        direct_count=direct_count,
        direct_mtime=direct_mtime,
        subfolders=subfolders,
        remote_children=remote_children,
        direct_items=direct_items,
        direct_files=direct_files,
        direct_folders=direct_folders,
        normalized_entries=normalized_entries,
        child_rel_paths=tuple(child_rel_paths),
        has_internal_ambiguity=has_internal_ambiguity,
        has_compat_names=has_compat_names,
    )


def enumerate_local_directory(
    local_root: Path,
    rel_path: str,
    *,
    backend_id: str = "local",
    sibling_names_for_parent: Any = None,
) -> LocalDirectoryEnumeration:
    """Enumerate one local backend directory with explicit error/missing/unsupported semantics.

    - Uses exact-first sibling reservation when ``sibling_names_for_parent`` is provided.
    - Confirmed absence -> ``presence="missing"`` (never empty ``present``).
    - ``OSError`` / ``PermissionError`` -> ``presence="error"`` (never empty ``present``).
    - Symlink / reparse point escaping ``local_root`` -> ``presence="unsupported"`` (never followed).
    - Ambiguous compatibility path -> ``presence="ambiguous"``.
    """
    resolved_root = local_root.resolve()
    try:
        resolved = resolve_local_source(
            resolved_root,
            rel_path,
            sibling_names_for_parent=sibling_names_for_parent,
            legacy_when_unlisted=True,
        )
    except AmbiguousPathError as exc:
        return LocalDirectoryEnumeration(presence=PRESENCE_AMBIGUOUS, error=str(exc))

    if resolved.status == ResolutionStatus.UNSUPPORTED:
        return LocalDirectoryEnumeration(
            presence=PRESENCE_UNSUPPORTED,
            error=getattr(resolved, "reason", None) or "Local path is not representable.",
        )
    if resolved.status == ResolutionStatus.MISSING or not isinstance(resolved.physical_path, Path):
        return LocalDirectoryEnumeration(presence=PRESENCE_MISSING)

    target_dir = resolved.physical_path
    if _is_reparse_or_symlink(target_dir) and not _is_path_within_root(target_dir, resolved_root):
        return LocalDirectoryEnumeration(
            presence=PRESENCE_UNSUPPORTED,
            error="Local directory symlink points outside configured root.",
        )
    if not _is_path_within_root(target_dir, resolved_root):
        return LocalDirectoryEnumeration(
            presence=PRESENCE_UNSUPPORTED,
            error="Local directory resolves outside configured root.",
        )
    try:
        dir_stat = os.lstat(target_dir)
    except FileNotFoundError:
        return LocalDirectoryEnumeration(presence=PRESENCE_MISSING)
    except OSError as exc:
        return LocalDirectoryEnumeration(presence=PRESENCE_ERROR, error=str(exc))

    if not stat_module.S_ISDIR(dir_stat.st_mode):
        # Target exists as a file rather than a directory.
        return LocalDirectoryEnumeration(presence=PRESENCE_MISSING)

    try:
        children = sorted(target_dir.iterdir(), key=lambda p: p.name.casefold())
    except FileNotFoundError:
        return LocalDirectoryEnumeration(presence=PRESENCE_MISSING)
    except OSError as exc:
        return LocalDirectoryEnumeration(presence=PRESENCE_ERROR, error=str(exc))

    direct_size = 0
    direct_count = 0
    direct_mtime: float | None = None
    subfolders: list[str] = []
    child_rel_paths: list[str] = []
    remote_children: dict[str, dict[str, Any]] = {}
    direct_items: list[dict[str, Any]] = []
    direct_files: list[dict[str, Any]] = []
    direct_folders: list[dict[str, Any]] = []
    normalized_entries: list[dict[str, Any]] = []
    compare_key_names: dict[str, set[str]] = {}
    has_compat_names = False

    prefix = f"{backend_id}:"
    base_target = prefix if not rel_path else f"{prefix}{rel_path}"

    for child in children:
        exact_name = child.name
        if not exact_name or is_ignored_name(exact_name):
            continue
        canonical_name = decode_rclone_literal_escapes(exact_name)
        child_rel = child_canonical_path(rel_path, canonical_name)
        compare_key_names.setdefault(filename_compare_key(canonical_name), set()).add(exact_name)
        if _has_windows_compat_name(exact_name) or _has_windows_compat_name(canonical_name):
            has_compat_names = True

        is_link = _is_reparse_or_symlink(child)
        if is_link:
            reason = (
                "symlink_outside_root"
                if not _is_path_within_root(child, resolved_root)
                else "local_symlink_or_junction"
            )
            normalized_entries.append({
                "name": canonical_name,
                "exact_name": exact_name,
                "canonical_name": canonical_name,
                "rel_path": child_rel,
                "is_dir": False,
                "size": None,
                "mtime": None,
                "provider_id": None,
                "hashes": {},
                "readable": False,
                "unsupported": True,
                "unsupported_reason": reason,
                "duplicate_count": 1,
                "type_conflict": False,
            })
            continue

        try:
            st = os.lstat(child) if is_link else child.stat()
        except OSError:
            normalized_entries.append({
                "name": canonical_name,
                "exact_name": exact_name,
                "canonical_name": canonical_name,
                "rel_path": child_rel,
                "is_dir": False,
                "size": None,
                "mtime": None,
                "provider_id": None,
                "hashes": {},
                "readable": False,
                "unsupported": False,
                "unsupported_reason": None,
                "duplicate_count": 1,
                "type_conflict": False,
            })
            continue

        is_dir = stat_module.S_ISDIR(st.st_mode)
        mtime = float(st.st_mtime)
        if direct_mtime is None or mtime > direct_mtime:
            direct_mtime = mtime
        size_val = None if is_dir else int(st.st_size)

        item_dict = {
            "Name": canonical_name,
            "Path": canonical_name,
            "ExactName": exact_name,
            "IsDir": is_dir,
            "Size": -1 if is_dir else int(st.st_size),
            "ModTime": mtime,
        }
        remote_children[canonical_name] = item_dict
        direct_items.append(item_dict)

        normalized_entries.append({
            "name": canonical_name,
            "exact_name": exact_name,
            "canonical_name": canonical_name,
            "rel_path": child_rel,
            "physical_path": str(child),
            "is_dir": is_dir,
            "size": size_val,
            "mtime": mtime,
            "provider_id": None,
            "hashes": {},
            "readable": True,
            "unsupported": False,
            "unsupported_reason": None,
            "duplicate_count": 1,
            "type_conflict": False,
        })

        child_target = (
            base_target + canonical_name
            if base_target.endswith(":")
            else base_target.rstrip("/") + "/" + canonical_name
        )
        if is_dir:
            if not is_link:
                subfolders.append(child_target)
                child_rel_paths.append(child_rel)
            direct_folders.append({
                "name": canonical_name,
                "path": canonical_name,
                "remote_path": child_target,
                "mtime": mtime,
            })
        else:
            if size_val and size_val > 0:
                direct_size += size_val
            direct_count += 1
            direct_files.append({
                "name": canonical_name,
                "path": canonical_name,
                "remote_path": child_target,
                "extension": Path(canonical_name).suffix.casefold(),
                "size": size_val,
                "mtime": mtime,
            })

    has_internal_ambiguity = any(len(names) > 1 for names in compare_key_names.values())
    return LocalDirectoryEnumeration(
        presence=PRESENCE_PRESENT,
        listing=DirectListingMetadata(
            direct_size=direct_size,
            direct_count=direct_count,
            direct_mtime=direct_mtime,
            subfolders=subfolders,
            remote_children=remote_children,
            direct_items=direct_items,
            direct_files=direct_files,
            direct_folders=direct_folders,
            normalized_entries=normalized_entries,
            child_rel_paths=tuple(child_rel_paths),
            has_internal_ambiguity=has_internal_ambiguity,
            has_compat_names=has_compat_names,
        ),
    )


def compute_subtree_digest(
    normalized_entries: list[dict[str, Any]],
    child_digests: Mapping[str, str | None],
    *,
    presence: str,
    has_internal_ambiguity: bool,
) -> str | None:
    """Compute a deterministic name/type/size recursive subtree digest.

    Returns ``None`` whenever the directory is incomplete, failed, unsupported,
    ambiguous, or has any child with an incomplete/missing digest.
    """
    if presence == PRESENCE_MISSING:
        return "missing"
    if presence != PRESENCE_PRESENT or has_internal_ambiguity:
        return None
    parts: list[str] = []
    for entry in normalized_entries:
        if entry.get("unsupported") or not entry.get("readable", True):
            return None
        if int(entry.get("duplicate_count") or 1) > 1 or entry.get("type_conflict"):
            return None
        canonical_name = str(entry.get("canonical_name") or entry.get("name") or "")
        is_dir = bool(entry.get("is_dir"))
        if is_dir:
            child_rel = str(entry.get("rel_path") or "")
            child_digest = child_digests.get(child_rel)
            if not child_digest:
                return None
            parts.append(f"D\x00{canonical_name}\x00{child_digest}")
        else:
            size = entry.get("size")
            if size is None:
                return None
            parts.append(f"F\x00{canonical_name}\x00{int(size)}")
    parts.sort()
    payload = "\n".join(parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]
