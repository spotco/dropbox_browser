from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path


def _create_repo_temp_root(repo_root: Path, prefix: str) -> Path:
    base = repo_root / ".dropbox-browser-temp" / "e2e"
    base.mkdir(parents=True, exist_ok=True)
    run_id = f"{prefix[:1]}-{__import__('uuid').uuid4().hex[:8]}"
    temp_root = base / run_id
    temp_root.mkdir(parents=True, exist_ok=False)
    return temp_root


def _patch_isolated_paths(temp_root: Path) -> None:
    from dropbox_browser import config as config_module
    from dropbox_browser import foldercache as foldercache_module
    from dropbox_browser import index_db as index_db_module
    from dropbox_browser import listingcache as listingcache_module
    from dropbox_browser import photo_map_cache as photo_map_cache_module
    from dropbox_browser import thumbnails as thumbnails_module
    from dropbox_browser import video as video_module
    from dropbox_browser import workertrace as workertrace_module

    folder_cache_dir = temp_root / "Cache" / "FolderInfo"
    listing_cache_dir = temp_root / "Cache" / "ListingCache"
    photo_map_cache_dir = temp_root / "Cache" / "PhotoMap"
    temp_dir = temp_root / "Temp"
    thumb_cache_dir = temp_root / "ThumbnailCache"
    config_module.TEMP_DIR = temp_dir
    config_module.THUMBNAIL_CACHE_DIR = thumb_cache_dir
    thumbnails_module.TEMP_DIR = temp_dir
    thumbnails_module.THUMBNAIL_CACHE_DIR = thumb_cache_dir
    video_module.TEMP_DIR = temp_dir
    video_module.SUBTITLE_CACHE_DIR = temp_dir / "subtitle_cache"
    video_module.VIDEO_DEBUG_LOG_PATH = temp_dir / "video_debug.jsonl"
    foldercache_module.CACHE_DIR = folder_cache_dir
    index_db_module.CACHE_DIR = temp_root / "Cache"
    listingcache_module.CACHE_DIR = listing_cache_dir
    photo_map_cache_module.CACHE_DIR = photo_map_cache_dir
    workertrace_module.TEMP_DIR = temp_dir
    workertrace_module.TRACE_LOG_PATH = temp_dir / "foldercache_threads.jsonl"

def main() -> int:
    repo_root = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(repo_root))
    from dropbox_browser import cli

    fixture_path = Path(
        os.environ.get(
            "DROPBOX_BROWSER_E2E_FIXTURE",
            repo_root / "tests" / "e2e" / "fixtures" / "basic-library.json",
        )
    )
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    env_temp_root = os.environ.get("DROPBOX_BROWSER_E2E_TEMP_ROOT", "").strip()
    if env_temp_root:
        temp_root = Path(env_temp_root).resolve()
        temp_root.mkdir(parents=True, exist_ok=True)
    else:
        temp_root = _create_repo_temp_root(repo_root, "run")
    _patch_isolated_paths(temp_root)

    local_root = temp_root / "local"
    local_root.mkdir(parents=True, exist_ok=True)
    for file_entry in fixture.get("local_files", []):
        target = local_root.joinpath(*str(file_entry["path"]).split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        if "base64" in file_entry:
            target.write_bytes(base64.b64decode(str(file_entry["base64"])))
        else:
            target.write_text(str(file_entry.get("content", "")), encoding="utf-8")
    for rel_dir in fixture.get("local_dirs", []):
        (local_root.joinpath(*str(rel_dir).split("/"))).mkdir(parents=True, exist_ok=True)
    for seed_path, seed_payload in (fixture.get("seed_cache_files") or {}).items():
        cache_file = temp_root.joinpath(*str(seed_path).split("/"))
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(seed_payload, indent=2), encoding="utf-8")

    sqlite_seeds = fixture.get("seed_sqlite_index")
    if isinstance(sqlite_seeds, list) and sqlite_seeds:
        from dropbox_browser.backends import build_legacy_backend_registry
        from dropbox_browser.index_db import IndexDB

        seed_db = IndexDB()
        try:
            for spec in sqlite_seeds:
                if not isinstance(spec, dict):
                    continue
                remote_root = str(spec.get("remote_root") or "dropbox:")
                backend_id = str(spec.get("backend_id") or "dropbox")
                backend_kind = str(spec.get("kind") or "dropbox")
                rel_dir = str(spec.get("rel_dir") or "")
                num_files = int(spec.get("num_files") or 0)
                num_folders = int(spec.get("num_folders") or 0)
                reg = build_legacy_backend_registry(remote=remote_root, local_root=local_root)
                adapter = reg.get(backend_id)
                exts = ("jpg", "png", "mp4", "heic")
                seed_entries = []
                for idx in range(num_folders):
                    fname = f"Album_{idx:03d}"
                    seed_entries.append({
                        "path": fname,
                        "name": fname,
                        "is_dir": True,
                        "deleted": False,
                        "size": 0,
                        "mod_time": "2024-01-01T00:00:00Z",
                        "id": f"id:e2e-dir-{idx:05d}",
                    })
                for idx in range(num_files):
                    ext = exts[idx % len(exts)]
                    fname = f"IMG_{idx:06d}.{ext}"
                    size_val = ((idx * 7919) % 5_000_000) + 1024
                    year_offset = idx % 3
                    month = (idx % 12) + 1
                    day = (idx % 28) + 1
                    hour = idx % 24
                    minute = idx % 60
                    second = idx % 60
                    iso = f"{2022 + year_offset:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}Z"
                    seed_entries.append({
                        "path": fname,
                        "name": fname,
                        "is_dir": False,
                        "deleted": False,
                        "size": size_val,
                        "mod_time": iso,
                        "id": f"id:e2e-file-{idx:06d}",
                        "rev": f"rev-{idx:06d}",
                    })
                seed_db.apply_changes_batch(
                    adapter.backend_id,
                    adapter.fingerprint,
                    backend_kind=backend_kind,
                    scope="folder",
                    scope_path=rel_dir,
                    entries=seed_entries,
                    cursor="e2e-seeded-cursor-1",
                    status="ready",
                    has_more=False,
                )
        finally:
            seed_db.close()

    os.environ["DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE"] = str(fixture_path)
    os.environ["DROPBOX_BROWSER_FAKE_RCLONE_CALL_LOG"] = str(temp_root / "fake-rclone-calls.jsonl")
    os.environ["DROPBOX_BROWSER_FAKE_RCLONE_STATE"] = str(temp_root / "fake-rclone-state.json")

    # Windows uses the .cmd wrapper; POSIX runs the Python fake rclone directly.
    fake_rclone = repo_root / "tests" / ("fake_rclone.cmd" if os.name == "nt" else "fake_rclone.py")
    if os.name != "nt":
        fake_rclone.chmod(fake_rclone.stat().st_mode | 0o111)

    sys.argv = [
        str(Path(__file__).resolve()),
        "--host",
        "127.0.0.1",
        "--port",
        os.environ.get("PLAYWRIGHT_PORT", "8010"),
        "--rclone",
        str(fake_rclone),
    ]
    from dropbox_browser import artifact_identity as artifact_identity_module
    from dropbox_browser import config as config_module

    artifact_identity_module.CACHE_DIR = temp_root / "Cache"
    backends_cfg = fixture.get("backends_config")
    if isinstance(backends_cfg, dict):
        rendered_text = (
            json.dumps(backends_cfg)
            .replace("__LOCAL_ROOT__", str(local_root).replace("\\", "\\\\"))
            .replace("__TEMP_ROOT__", str(temp_root).replace("\\", "\\\\"))
        )
        rendered_cfg = json.loads(rendered_text)
        merged_cfg = config_module._merge_app_config_layers(rendered_cfg)
        config_module.load_app_config = lambda: dict(merged_cfg)
        cli.load_app_config = config_module.load_app_config
    else:
        default_cfg = config_module._merge_app_config_layers({})
        config_module.load_app_config = lambda: dict(default_cfg)
        cli.load_app_config = config_module.load_app_config
        sys.argv.extend(["--remote", "dropbox:", "--local-root", str(local_root)])
    if fixture.get("cli_extra_args"):
        sys.argv.extend(str(a) for a in fixture["cli_extra_args"])
    return cli.main()


if __name__ == "__main__":
    raise SystemExit(main())
