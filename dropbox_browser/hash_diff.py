"""Read-only local-vs-remote binary hash comparison and recursive corruption scanner.

Strictly read-only: never modifies, creates, or deletes any local or remote file.
Supports Dropbox's 4 MiB chunked SHA-256 content_hash (``dropbox``) alongside
standard ``sha256``, ``sha1``, and ``md5`` hashes used by Google Drive and other
rclone backends.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
from http import HTTPStatus
import os
from pathlib import Path
import threading
import time
import uuid
from typing import Any, Callable, Mapping, Sequence

from .backends import LocalBackendAdapter, RcloneBackendAdapter, rclone_lsjson_flags_for_adapter
from .errors import BrowserError
from .ignored import is_ignored_name
from .namekeys import filename_compare_key
from .paths import clean_rel_path, parent_canonical_path, safe_join_local
from .windows_names import resolve_local_source

DROPBOX_HASH_BLOCK_SIZE = 4 * 1024 * 1024
SUPPORTED_HASH_ALGORITHMS: tuple[str, ...] = ("dropbox", "sha256", "sha1", "md5")


def compute_dropbox_content_hash(path: Path) -> str:
    """Compute Dropbox's official 4 MiB block SHA-256 content_hash for a local file."""
    return compute_local_file_hashes(path, ("dropbox",))["dropbox"]


def compute_local_file_hashes(path: Path, algorithms: Sequence[str]) -> dict[str, str]:
    """Compute one or more supported hashes for ``path`` in a single read-only pass."""
    requested: list[str] = []
    for raw in algorithms:
        alg = str(raw or "").strip().casefold()
        if alg in SUPPORTED_HASH_ALGORITHMS and alg not in requested:
            requested.append(alg)
    if not requested:
        return {}
    if path.is_symlink():
        raise BrowserError(HTTPStatus.BAD_REQUEST, "Symlinks are not supported for hash comparison.")
    if not path.is_file():
        raise BrowserError(HTTPStatus.NOT_FOUND, "Local file not found.")

    std_hashers = {
        alg: hashlib.new(alg)
        for alg in requested
        if alg in {"sha256", "sha1", "md5"}
    }
    want_dropbox = "dropbox" in requested
    dropbox_block_digests = bytearray()

    with path.open("rb") as handle:
        while True:
            chunk = handle.read(DROPBOX_HASH_BLOCK_SIZE)
            if not chunk:
                break
            if want_dropbox:
                dropbox_block_digests.extend(hashlib.sha256(chunk).digest())
            for hasher in std_hashers.values():
                hasher.update(chunk)

    result: dict[str, str] = {}
    if want_dropbox:
        result["dropbox"] = hashlib.sha256(bytes(dropbox_block_digests)).hexdigest()
    for alg, hasher in std_hashers.items():
        result[alg] = hasher.hexdigest()
    return result


def normalize_remote_hashes(raw_hashes: Any) -> dict[str, str]:
    if not isinstance(raw_hashes, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, value in raw_hashes.items():
        alg = str(key or "").strip().casefold()
        digest = str(value or "").strip().casefold()
        if alg in SUPPORTED_HASH_ALGORITHMS and digest:
            out[alg] = digest
    return out


def choose_hash_algorithm(
    remote_hashes: Mapping[str, str],
    preferred_algorithms: Sequence[str] = (),
) -> str | None:
    norm = normalize_remote_hashes(remote_hashes)
    if not norm:
        return None
    for alg in preferred_algorithms:
        key = str(alg or "").strip().casefold()
        if key in norm:
            return key
    for alg in SUPPORTED_HASH_ALGORITHMS:
        if alg in norm:
            return alg
    return None


def _resolve_local_and_target_adapters(
    app: Any,
    target_backend: str | None = None,
) -> tuple[LocalBackendAdapter, RcloneBackendAdapter]:
    registry = getattr(app, "backend_registry", None)
    if registry is None:
        raise BrowserError(HTTPStatus.BAD_REQUEST, "Backend registry is unavailable.", {"json_error": True})
    local_adapter = registry.local_backend
    if local_adapter is None:
        raise BrowserError(
            HTTPStatus.BAD_REQUEST,
            "Local folder comparison is not configured.",
            {"json_error": True},
        )
    if not local_adapter.capabilities.readable:
        raise BrowserError(
            HTTPStatus.FORBIDDEN,
            "Local backend is not readable.",
            {"json_error": True},
        )

    requested_id = str(target_backend or "").strip()
    if not requested_id:
        if registry.has("dropbox") and not registry.get("dropbox").is_local:
            requested_id = "dropbox"
        elif not registry.default_backend.is_local:
            requested_id = registry.default_backend_id
        else:
            remote_adapters = [a for a in registry.backends if isinstance(a, RcloneBackendAdapter)]
            if not remote_adapters:
                raise BrowserError(
                    HTTPStatus.BAD_REQUEST,
                    "No remote backend is configured for hash comparison.",
                    {"json_error": True},
                )
            requested_id = remote_adapters[0].backend_id

    target = registry.get(requested_id)
    if not isinstance(target, RcloneBackendAdapter):
        raise BrowserError(
            HTTPStatus.BAD_REQUEST,
            f"Target backend {requested_id!r} must be a remote rclone backend.",
            {"json_error": True},
        )
    if not target.capabilities.readable:
        raise BrowserError(
            HTTPStatus.FORBIDDEN,
            f"Target backend {target.backend_id!r} is not readable.",
            {"json_error": True},
        )
    return local_adapter, target


def _resolve_safe_local_file(local_root: Path, rel_path: str) -> Path | None:
    candidate = safe_join_local(local_root, rel_path)
    if candidate.is_symlink():
        raise BrowserError(
            HTTPStatus.BAD_REQUEST,
            "Local file is a symlink and cannot be hashed.",
            {"json_error": True},
        )
    if candidate.is_file():
        return candidate
    if candidate.exists():
        return None
    resolved = resolve_local_source(local_root, rel_path)
    resolved_path = getattr(resolved, "physical_path", resolved) if resolved is not None else None
    if isinstance(resolved_path, (Path, str)):
        path_obj = Path(resolved_path)
        if path_obj.is_symlink():
            raise BrowserError(
                HTTPStatus.BAD_REQUEST,
                "Local file is a symlink and cannot be hashed.",
                {"json_error": True},
            )
        if path_obj.is_file():
            return path_obj
    return None


def _remote_stat_with_hash(adapter: RcloneBackendAdapter, rel_path: str) -> dict[str, Any] | None:
    rclone = getattr(adapter, "rclone", None)
    if rclone is None:
        raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, "rclone client is unavailable.", {"json_error": True})
    extra_args = rclone_lsjson_flags_for_adapter(adapter)
    parent_rel = parent_canonical_path(rel_path)
    leaf = rel_path.rsplit("/", 1)[-1]
    # Prefer live parent lsjson --hash (works with both real rclone and SimulatedRclone
    # and detects duplicate exact sibling collisions cleanly).
    try:
        items = rclone.lsjson(
            adapter.target(parent_rel),
            include_hash=True,
            bypass_singleflight=True,
            extra_args=extra_args,
        )
    except BrowserError as exc:
        if exc.status == HTTPStatus.NOT_FOUND:
            return None
        # Fallback to rclone.stat if parent listing failed for a non-404 reason.
        stat_fn = getattr(rclone, "stat", None)
        if callable(stat_fn):
            try:
                info = stat_fn(adapter.target(rel_path), include_hash=True, include_modtime=True, extra_args=extra_args)
                return info if isinstance(info, dict) and not info.get("IsDir") else None
            except BrowserError as stat_exc:
                if stat_exc.status == HTTPStatus.NOT_FOUND:
                    return None
                raise
        raise

    exact_matches = [
        item for item in items
        if isinstance(item, dict) and not item.get("IsDir") and str(item.get("Name") or "") == leaf
    ]
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(exact_matches) > 1:
        raise BrowserError(
            HTTPStatus.CONFLICT,
            f"Ambiguous duplicate remote files named {leaf!r} on {adapter.label}.",
            {"json_error": True, "diff_state": "ambiguous"},
        )
    if adapter.capabilities.case_sensitive is False:
        leaf_key = filename_compare_key(leaf)
        norm_matches = [
            item for item in items
            if isinstance(item, dict)
            and not item.get("IsDir")
            and filename_compare_key(str(item.get("Name") or "")) == leaf_key
        ]
        if len(norm_matches) == 1:
            return norm_matches[0]
        if len(norm_matches) > 1:
            raise BrowserError(
                HTTPStatus.CONFLICT,
                f"Ambiguous colliding remote files matching {leaf!r} on {adapter.label}.",
                {"json_error": True, "diff_state": "ambiguous"},
            )
    return None


def check_file_hash_diff(
    app: Any,
    rel_path: str,
    *,
    target_backend: str | None = None,
) -> dict[str, Any]:
    """Compare one local file's binary hash against the live remote hash on ``target_backend``."""
    started = time.monotonic()
    clean_path = clean_rel_path(rel_path)
    if not clean_path:
        raise BrowserError(HTTPStatus.BAD_REQUEST, "A file path is required.", {"json_error": True})
    local_adapter, target_adapter = _resolve_local_and_target_adapters(app, target_backend)

    local_file = _resolve_safe_local_file(local_adapter.root_path, clean_path)
    remote_item = _remote_stat_with_hash(target_adapter, clean_path)

    local_size = local_file.stat().st_size if local_file is not None else None
    remote_size_raw = remote_item.get("Size") if isinstance(remote_item, dict) else None
    remote_size = int(remote_size_raw) if isinstance(remote_size_raw, (int, float)) and remote_size_raw >= 0 else None
    remote_hashes = normalize_remote_hashes(remote_item.get("Hashes") if isinstance(remote_item, dict) else None)

    base: dict[str, Any] = {
        "status": "ok",
        "path": clean_path,
        "target_backend": target_adapter.backend_id,
        "target_label": target_adapter.label,
        "local_exists": local_file is not None,
        "remote_exists": remote_item is not None,
        "local_size": local_size,
        "remote_size": remote_size,
        "algorithm": None,
        "local_hash": None,
        "remote_hash": None,
    }

    if local_file is None and remote_item is None:
        base.update({"diff_state": "both_missing", "matches": None})
    elif local_file is None:
        base.update({"diff_state": "local_missing", "matches": False})
    elif remote_item is None:
        base.update({"diff_state": "remote_missing", "matches": False})
    else:
        alg = choose_hash_algorithm(remote_hashes, target_adapter.capabilities.hash_algorithms)
        if alg is None:
            size_match = (local_size == remote_size) if (local_size is not None and remote_size is not None) else None
            base.update({
                "diff_state": "size_mismatch" if size_match is False else "unsupported",
                "matches": False if size_match is False else None,
            })
        else:
            local_hashes = compute_local_file_hashes(local_file, (alg,))
            local_hash = local_hashes.get(alg)
            remote_hash = remote_hashes.get(alg)
            sizes_equal = (local_size == remote_size)
            hashes_equal = bool(local_hash and remote_hash and local_hash == remote_hash)
            if sizes_equal and hashes_equal:
                diff_state = "match"
                matches = True
            elif not sizes_equal:
                diff_state = "size_mismatch"
                matches = False
            else:
                diff_state = "hash_mismatch"
                matches = False
            base.update({
                "algorithm": alg,
                "local_hash": local_hash,
                "remote_hash": remote_hash,
                "diff_state": diff_state,
                "matches": matches,
            })

    base["elapsed_ms"] = round((time.monotonic() - started) * 1000.0, 2)
    return base


def _walk_local_files(local_root: Path, rel_folder: str) -> dict[str, tuple[str, Path, int]]:
    """Return ``normalized_rel_key -> (canonical_rel_path, abs_path, size)`` strictly read-only."""
    base_dir = safe_join_local(local_root, rel_folder) if rel_folder else local_root.resolve()
    if not base_dir.exists() or not base_dir.is_dir():
        return {}
    prefix = clean_rel_path(rel_folder)
    files: dict[str, tuple[str, Path, int]] = {}
    for root_str, dirnames, filenames in os.walk(base_dir):
        dirnames[:] = sorted(
            d for d in dirnames
            if not is_ignored_name(d) and not (Path(root_str) / d).is_symlink()
        )
        root_path = Path(root_str)
        rel_dir = root_path.relative_to(base_dir).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        for fname in sorted(filenames):
            if is_ignored_name(fname):
                continue
            fpath = root_path / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            sub_rel = f"{rel_dir}/{fname}" if rel_dir else fname
            full_rel = f"{prefix}/{sub_rel}" if prefix else sub_rel
            norm_key = "/".join(filename_compare_key(seg) for seg in sub_rel.split("/"))
            files[norm_key] = (full_rel, fpath, fpath.stat().st_size)
    return files


def scan_folder_hash_diff(
    app: Any,
    rel_path: str,
    *,
    target_backends: Sequence[str] | None = None,
    workers: int = 4,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Recursively hash-compare all local files under ``rel_path`` against one or more remote backends."""
    started = time.monotonic()
    clean_folder = clean_rel_path(rel_path)
    registry = getattr(app, "backend_registry", None)
    if registry is None:
        raise BrowserError(HTTPStatus.BAD_REQUEST, "Backend registry is unavailable.", {"json_error": True})

    requested_ids = [str(bid).strip() for bid in (target_backends or ()) if str(bid).strip()]
    if not requested_ids:
        local_adapter, default_target = _resolve_local_and_target_adapters(app, None)
        adapters = [default_target]
    else:
        local_adapter = _resolve_local_and_target_adapters(app, requested_ids[0])[0]
        adapters = [_resolve_local_and_target_adapters(app, bid)[1] for bid in requested_ids]

    # 1. Fetch recursive remote listings WITH hashes (one rclone call per backend).
    remote_maps: dict[str, dict[str, dict[str, Any]]] = {}
    needed_algorithms: list[str] = []
    for adapter in adapters:
        rclone = getattr(adapter, "rclone", None)
        if rclone is None:
            raise BrowserError(HTTPStatus.SERVICE_UNAVAILABLE, "rclone client is unavailable.", {"json_error": True})
        extra_args = rclone_lsjson_flags_for_adapter(adapter)
        items = rclone.lsjson(
            adapter.target(clean_folder),
            include_hash=True,
            recursive=True,
            bypass_singleflight=True,
            extra_args=extra_args,
        )
        by_norm: dict[str, dict[str, Any]] = {}
        for item in items:
            if not isinstance(item, dict) or item.get("IsDir"):
                continue
            item_path = str(item.get("Path") or item.get("Name") or "").replace("\\", "/").strip("/")
            if not item_path:
                continue
            norm_key = "/".join(filename_compare_key(seg) for seg in item_path.split("/"))
            hashes = normalize_remote_hashes(item.get("Hashes"))
            alg = choose_hash_algorithm(hashes, adapter.capabilities.hash_algorithms)
            if alg and alg not in needed_algorithms:
                needed_algorithms.append(alg)
            # Track duplicates explicitly so they are never silently masked.
            existing = by_norm.get(norm_key)
            if existing is not None:
                existing["_duplicate_count"] = int(existing.get("_duplicate_count", 1)) + 1
            else:
                entry = dict(item)
                entry["_sub_path"] = item_path
                entry["_hashes"] = hashes
                entry["_alg"] = alg
                by_norm[norm_key] = entry
        remote_maps[adapter.backend_id] = by_norm

    for adapter in adapters:
        for alg in adapter.capabilities.hash_algorithms:
            if alg in SUPPORTED_HASH_ALGORITHMS and alg not in needed_algorithms:
                needed_algorithms.append(alg)

    # 2. Walk local files strictly read-only.
    local_map = _walk_local_files(local_adapter.root_path, clean_folder)
    all_keys = sorted(set(local_map.keys()).union(*(m.keys() for m in remote_maps.values())))
    total_files = len(all_keys)
    worker_count = max(1, min(8, int(workers or 4)))

    if progress_callback is not None:
        progress_callback({
            "phase": "hashing",
            "done": 0,
            "total": total_files,
            "mismatches_found": 0,
        })

    def _check_one(norm_key: str) -> dict[str, Any]:
        local_entry = local_map.get(norm_key)
        local_rel = local_entry[0] if local_entry else None
        local_path = local_entry[1] if local_entry else None
        local_size = local_entry[2] if local_entry else None

        algs_for_file: list[str] = []
        if local_path is not None:
            for adapter in adapters:
                rentry = remote_maps[adapter.backend_id].get(norm_key)
                if rentry and rentry.get("_alg") and rentry["_alg"] not in algs_for_file:
                    algs_for_file.append(rentry["_alg"])
        local_hashes = compute_local_file_hashes(local_path, algs_for_file) if (local_path and algs_for_file) else {}

        display_path = local_rel
        per_backend: dict[str, dict[str, Any]] = {}
        any_issue = False
        for adapter in adapters:
            bid = adapter.backend_id
            rentry = remote_maps[bid].get(norm_key)
            if display_path is None and rentry is not None:
                sub = str(rentry.get("_sub_path") or "")
                display_path = f"{clean_folder}/{sub}" if clean_folder else sub
            if local_path is None and rentry is None:
                per_backend[bid] = {"diff_state": "both_missing", "matches": None}
            elif local_path is None:
                any_issue = True
                per_backend[bid] = {
                    "diff_state": "local_missing",
                    "matches": False,
                    "remote_size": rentry.get("Size"),
                }
            elif rentry is None:
                any_issue = True
                per_backend[bid] = {
                    "diff_state": "remote_missing",
                    "matches": False,
                    "local_size": local_size,
                }
            else:
                rsize_raw = rentry.get("Size")
                rsize = int(rsize_raw) if isinstance(rsize_raw, (int, float)) and rsize_raw >= 0 else None
                alg = rentry.get("_alg")
                rhash = (rentry.get("_hashes") or {}).get(alg) if alg else None
                lhash = local_hashes.get(alg) if alg else None
                dup_count = int(rentry.get("_duplicate_count") or 1)
                if dup_count > 1:
                    diff_state = "ambiguous"
                    matches = False
                    any_issue = True
                elif alg is None:
                    if local_size != rsize:
                        diff_state = "size_mismatch"
                        matches = False
                        any_issue = True
                    else:
                        diff_state = "unsupported"
                        matches = None
                elif local_size == rsize and lhash and rhash and lhash == rhash:
                    diff_state = "match"
                    matches = True
                elif local_size != rsize:
                    diff_state = "size_mismatch"
                    matches = False
                    any_issue = True
                else:
                    diff_state = "hash_mismatch"
                    matches = False
                    any_issue = True
                per_backend[bid] = {
                    "diff_state": diff_state,
                    "matches": matches,
                    "algorithm": alg,
                    "local_size": local_size,
                    "remote_size": rsize,
                    "local_hash": lhash,
                    "remote_hash": rhash,
                    **({"duplicate_count": dup_count} if dup_count > 1 else {}),
                }

        return {
            "path": display_path or norm_key,
            "local_size": local_size,
            "any_issue": any_issue,
            "backends": per_backend,
        }

    issues: list[dict[str, Any]] = []
    per_backend_counts: dict[str, dict[str, int]] = {
        adapter.backend_id: {
            "match": 0,
            "hash_mismatch": 0,
            "size_mismatch": 0,
            "local_missing": 0,
            "remote_missing": 0,
            "ambiguous": 0,
            "unsupported": 0,
            "error": 0,
        }
        for adapter in adapters
    }

    done = 0
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(_check_one, key) for key in all_keys]
        for fut in as_completed(futures):
            row = fut.result()
            done += 1
            for bid, binfo in row["backends"].items():
                st = str(binfo.get("diff_state") or "error")
                per_backend_counts[bid][st] = per_backend_counts[bid].get(st, 0) + 1
            if row["any_issue"]:
                issues.append(row)
            if progress_callback is not None and (done % 10 == 0 or done == total_files):
                progress_callback({
                    "phase": "hashing",
                    "done": done,
                    "total": total_files,
                    "mismatches_found": len(issues),
                })

    issues.sort(key=lambda item: str(item.get("path") or ""))
    return {
        "status": "ok",
        "path": clean_folder,
        "target_backends": [a.backend_id for a in adapters],
        "total_files": total_files,
        "local_file_count": len(local_map),
        "issue_count": len(issues),
        "per_backend_counts": per_backend_counts,
        "issues": issues,
        "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
    }


class HashDiffScanManager:
    """Thread-safe in-memory manager for asynchronous recursive hash-diff scans."""

    def __init__(self, max_jobs: int = 32) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._max_jobs = max(4, int(max_jobs))

    def start_scan(
        self,
        app: Any,
        rel_path: str,
        *,
        target_backends: Sequence[str] | None = None,
        workers: int = 4,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        now = time.time()
        record: dict[str, Any] = {
            "id": job_id,
            "status": "running",
            "path": clean_rel_path(rel_path),
            "target_backends": list(target_backends or ()),
            "started_at": now,
            "updated_at": now,
            "progress": {"phase": "listing", "done": 0, "total": 0, "mismatches_found": 0},
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = record
            if len(self._jobs) > self._max_jobs:
                oldest = sorted(self._jobs.values(), key=lambda j: float(j.get("started_at") or 0.0))[0]
                self._jobs.pop(str(oldest["id"]), None)

        def _on_progress(prog: dict[str, Any]) -> None:
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None:
                    job["progress"] = dict(prog)
                    job["updated_at"] = time.time()

        def _worker() -> None:
            try:
                res = scan_folder_hash_diff(
                    app,
                    rel_path,
                    target_backends=target_backends,
                    workers=workers,
                    progress_callback=_on_progress,
                )
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None:
                        job["status"] = "complete"
                        job["result"] = res
                        job["updated_at"] = time.time()
            except Exception as exc:
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None:
                        job["status"] = "error"
                        job["error"] = str(exc)
                        job["updated_at"] = time.time()

        threading.Thread(target=_worker, daemon=True, name=f"hash-diff-scan-{job_id[:8]}").start()
        return {"id": job_id, "status": "running", "path": record["path"]}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(str(job_id or "").strip())
            if job is None:
                return None
            return dict(job)


def hash_diff_scan_manager(app: Any) -> HashDiffScanManager:
    mgr = getattr(app, "_hash_diff_scan_manager", None)
    if mgr is None:
        mgr = HashDiffScanManager()
        setattr(app, "_hash_diff_scan_manager", mgr)
    return mgr
