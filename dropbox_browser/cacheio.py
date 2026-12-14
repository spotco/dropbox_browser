from __future__ import annotations

import json
import shutil
import time
import tempfile
from pathlib import Path
from typing import Any

_REPLACE_RETRIES = 8
_REPLACE_RETRY_DELAY_SECONDS = 0.02


def replace_file_atomic(tmp_path: Path, target_path: Path) -> None:
    """Atomically replace ``target_path`` with ``tmp_path``, retrying Windows PermissionError races."""
    delay = _REPLACE_RETRY_DELAY_SECONDS
    for attempt in range(_REPLACE_RETRIES):
        try:
            tmp_path.replace(target_path)
            return
        except PermissionError:
            if attempt == _REPLACE_RETRIES - 1:
                raise
            time.sleep(delay)
            delay *= 2


def copy_file_atomic(target_path: Path, source_path: Path, *, prefix: str = "cache-copy-") -> None:
    """Copy ``source_path`` to ``target_path`` atomically via a sibling temp file."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target_path.parent,
            prefix=prefix,
            suffix=target_path.suffix or ".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
        shutil.copyfile(source_path, tmp_path)
        replace_file_atomic(tmp_path, target_path)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def stage_json_temp_file(path: Path, data: Any) -> Path | None:
    """Serialize JSON into a sibling temp file next to ``path`` without replacing ``path`` yet."""
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            delete=False,
        ) as tmp:
            json.dump(data, tmp, separators=(",", ":"))
            tmp_path = Path(tmp.name)
        return tmp_path
    except FileNotFoundError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def write_json_atomic(path: Path, data: Any) -> None:
    """Write JSON by replacing the cache file only after a full temp write."""
    if path.name.endswith(".tmp"):
        # Caller already allocated a unique staged temp file and will perform the atomic replace.
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as handle:
                json.dump(data, handle, separators=(",", ":"))
        except FileNotFoundError:
            return
        return
    tmp_path: Path | None = None
    try:
        tmp_path = stage_json_temp_file(path, data)
        if tmp_path is None:
            return
        replace_file_atomic(tmp_path, path)
    except FileNotFoundError:
        # Cache state is disposable.  A test or server teardown can remove the
        # isolated cache directory after the temp file is created but before
        # the atomic replace; do not turn that shutdown race into a worker
        # failure.
        return
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
