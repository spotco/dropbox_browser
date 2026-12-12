#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any


DEFAULT_MOD_TIME = "2024-01-01T12:00:00Z"
# Real Dropbox rclone lsjson returns a placeholder ModTime for directories.
DROPBOX_DIR_PLACEHOLDER_MOD_TIME = "2000-01-01T00:00:00Z"


def _fixture_path() -> Path:
    fixture_path = os.environ.get("DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE")
    if not fixture_path:
        raise SystemExit("DROPBOX_BROWSER_FAKE_RCLONE_FIXTURE is required")
    return Path(fixture_path)


def _state_path() -> Path:
    state_path = os.environ.get("DROPBOX_BROWSER_FAKE_RCLONE_STATE")
    if not state_path:
        raise SystemExit("DROPBOX_BROWSER_FAKE_RCLONE_STATE is required")
    return Path(state_path)


def _decode_content(entry: dict[str, Any]) -> bytes:
    if "base64" in entry:
        return base64.b64decode(entry["base64"])
    return str(entry.get("content", "")).encode("utf-8")


def _is_remote_target(value: str) -> bool:
    if ":" not in value:
        return False
    prefix = value.split(":", 1)[0]
    return len(prefix) >= 2 and all(ch.isalnum() or ch in "_.-" for ch in prefix)


class FakeRemoteState:
    def __init__(self, fixture: dict[str, Any]) -> None:
        self.remotes: dict[str, dict[str, dict[str, Any]]] = {}
        self.remote_errors: dict[str, str] = {}
        self.remote_delays_ms: dict[str, int] = {}
        self.path_delays_ms: dict[str, int] = {
            str(k): max(0, int(v))
            for k, v in (fixture.get("path_delays_ms") or {}).items()
        }
        self.path_errors: dict[str, str] = {
            str(k): str(v)
            for k, v in (fixture.get("path_errors") or {}).items()
        }
        self.cat_delays_ms: dict[str, int] = {
            str(k): max(0, int(v))
            for k, v in (fixture.get("cat_delays_ms") or {}).items()
        }
        self.copy_delays_ms: dict[str, int] = {
            str(k): max(0, int(v))
            for k, v in (fixture.get("copy_delays_ms") or {}).items()
        }
        self.duplicate_siblings: dict[str, dict[str, list[dict[str, Any]]]] = {}
        raw_remotes = fixture.get("remotes")
        if isinstance(raw_remotes, dict) and raw_remotes:
            for raw_name, spec in raw_remotes.items():
                remote_key = self._remote_prefix(str(raw_name))
                spec_dict = spec if isinstance(spec, dict) else {}
                if spec_dict.get("error"):
                    self.remote_errors[remote_key] = str(spec_dict["error"])
                if spec_dict.get("delay_ms"):
                    self.remote_delays_ms[remote_key] = max(0, int(spec_dict["delay_ms"]))
                self.remotes[remote_key] = {}
                self.duplicate_siblings[remote_key] = {}
                self._load_entries_into(remote_key, spec_dict.get("entries", []))
        else:
            self.remotes["dropbox:"] = {}
            self.duplicate_siblings["dropbox:"] = {}
            self._load_entries_into("dropbox:", fixture.get("entries", []))

    @property
    def entries(self) -> dict[str, dict[str, Any]]:
        return self.remotes.setdefault("dropbox:", {})

    @staticmethod
    def _remote_prefix(target: str) -> str:
        if ":" in target:
            return target.split(":", 1)[0] + ":"
        return "dropbox:"

    def _split_target(self, target: str) -> tuple[str, str]:
        if ":" in target:
            prefix, rest = target.split(":", 1)
            return prefix + ":", self._clean_rel_path(rest)
        return "dropbox:", self._clean_rel_path(target)

    def _load_entries_into(self, remote_key: str, raw_entries: list[dict[str, Any]]) -> None:
        bucket = self.remotes.setdefault(remote_key, {})
        dups = self.duplicate_siblings.setdefault(remote_key, {})
        for raw_entry in raw_entries:
            entry = dict(raw_entry)
            rel_path = self._clean_rel_path(entry["path"])
            kind = entry["type"]
            if kind == "dir":
                default_dir_mtime = (
                    DROPBOX_DIR_PLACEHOLDER_MOD_TIME
                    if remote_key == "dropbox:"
                    else DEFAULT_MOD_TIME
                )
                record = {
                    "type": "dir",
                    "mod_time": entry.get("mod_time", default_dir_mtime),
                }
                if entry.get("id"):
                    record["id"] = str(entry["id"])
                if entry.get("gdoc"):
                    record["gdoc"] = True
                if rel_path in bucket:
                    dups.setdefault(rel_path, [bucket[rel_path]]).append(record)
                else:
                    bucket[rel_path] = record
            elif kind == "file":
                record = {
                    "type": "file",
                    "mod_time": entry.get("mod_time", DEFAULT_MOD_TIME),
                    "content": _decode_content(entry),
                }
                if entry.get("id"):
                    record["id"] = str(entry["id"])
                if entry.get("gdoc"):
                    record["gdoc"] = True
                if rel_path in bucket:
                    dups.setdefault(rel_path, [bucket[rel_path]]).append(record)
                else:
                    bucket[rel_path] = record
                self._ensure_parent_dirs(rel_path, remote_key=remote_key)
            else:
                raise SystemExit(f"Unsupported fake entry type: {kind!r}")

    def to_json(self) -> dict[str, Any]:
        if (
            set(self.remotes.keys()) == {"dropbox:"}
            and not self.remote_errors
            and not self.duplicate_siblings.get("dropbox:")
            and not self.path_delays_ms
            and not self.path_errors
            and not self.cat_delays_ms
            and not self.copy_delays_ms
        ):
            return {"entries": self._serialize_entries("dropbox:")}
        remotes_payload: dict[str, Any] = {}
        for remote_key in sorted(self.remotes.keys()):
            spec: dict[str, Any] = {"entries": self._serialize_entries(remote_key)}
            if remote_key in self.remote_errors:
                spec["error"] = self.remote_errors[remote_key]
            if remote_key in self.remote_delays_ms:
                spec["delay_ms"] = self.remote_delays_ms[remote_key]
            remotes_payload[remote_key] = spec
        result: dict[str, Any] = {"remotes": remotes_payload}
        if self.path_delays_ms:
            result["path_delays_ms"] = dict(self.path_delays_ms)
        if self.path_errors:
            result["path_errors"] = dict(self.path_errors)
        if self.cat_delays_ms:
            result["cat_delays_ms"] = dict(self.cat_delays_ms)
        if self.copy_delays_ms:
            result["copy_delays_ms"] = dict(self.copy_delays_ms)
        return result

    def _serialize_entries(self, remote_key: str) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        bucket = self.remotes.get(remote_key, {})
        dups = self.duplicate_siblings.get(remote_key, {})
        for rel_path, entry in sorted(bucket.items()):
            records = dups.get(rel_path, [entry])
            for rec in records:
                record: dict[str, Any] = {
                    "path": rel_path,
                    "type": rec["type"],
                    "mod_time": rec.get("mod_time", DEFAULT_MOD_TIME),
                }
                if rec.get("id"):
                    record["id"] = rec["id"]
                if rec.get("gdoc"):
                    record["gdoc"] = True
                if rec["type"] == "file":
                    record["base64"] = base64.b64encode(rec["content"]).decode("ascii")
                entries.append(record)
        return entries

    def _clean_rel_path(self, value: str) -> str:
        return "/".join(part for part in str(value).replace("\\", "/").split("/") if part)

    def _ensure_parent_dirs(self, rel_path: str, *, remote_key: str = "dropbox:") -> None:
        bucket = self.remotes.setdefault(remote_key, {})
        default_dir_mtime = (
            DROPBOX_DIR_PLACEHOLDER_MOD_TIME
            if remote_key == "dropbox:"
            else DEFAULT_MOD_TIME
        )
        parts = self._clean_rel_path(rel_path).split("/")
        for count in range(1, len(parts)):
            parent = "/".join(parts[:count])
            bucket.setdefault(parent, {"type": "dir", "mod_time": default_dir_mtime})

    def list_dir(
        self,
        remote_path: str,
        *,
        include_hash: bool = False,
        skip_gdocs: bool = False,
        recursive: bool = False,
    ) -> list[dict[str, Any]]:
        remote_key, rel_dir = self._split_target(remote_path)
        full_key = f"{remote_key}{rel_dir}"
        path_delay = self.path_delays_ms.get(full_key, 0)
        if path_delay > 0:
            time.sleep(path_delay / 1000.0)
        delay_ms = self.remote_delays_ms.get(remote_key, 0)
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
        if full_key in self.path_errors:
            raise RuntimeError(self.path_errors[full_key])
        if remote_key in self.remote_errors:
            raise RuntimeError(self.remote_errors[remote_key])
        bucket = self.remotes.get(remote_key)
        if bucket is None:
            raise RuntimeError(f"didn't find section in config file for {remote_key}")
        dups = self.duplicate_siblings.get(remote_key, {})
        prefix = rel_dir + "/" if rel_dir else ""
        if rel_dir:
            dir_entry = bucket.get(rel_dir)
            has_descendants = any(p.startswith(prefix) for p in bucket)
            if dir_entry is None and not has_descendants:
                raise FileNotFoundError(f"ERROR : : error listing: directory not found ({remote_path})")
            if dir_entry is not None and dir_entry.get("type") != "dir" and not has_descendants:
                raise FileNotFoundError(f"ERROR : : error listing: directory not found ({remote_path})")
        children: dict[str, list[dict[str, Any]]] = {}
        for rel_path in bucket:
            if rel_dir:
                if rel_path == rel_dir or not rel_path.startswith(prefix):
                    continue
                remainder = rel_path[len(prefix):]
            else:
                remainder = rel_path
            if not remainder:
                continue
            if recursive:
                entry_key = remainder
                leaf_name = remainder.rsplit("/", 1)[-1]
                child_rel = rel_path
            else:
                entry_key = remainder.split("/", 1)[0]
                leaf_name = entry_key
                child_rel = entry_key if not rel_dir else prefix + entry_key
            if entry_key in children:
                continue
            if child_rel in dups:
                records = dups[child_rel]
            else:
                records = [bucket.get(child_rel) or {"type": "dir", "mod_time": DEFAULT_MOD_TIME}]
            rows: list[dict[str, Any]] = []
            for rec in records:
                is_gdoc = bool(rec.get("gdoc"))
                if is_gdoc and skip_gdocs:
                    continue
                row: dict[str, Any] = {
                    "Name": leaf_name,
                    "Path": entry_key,
                    "IsDir": rec["type"] == "dir",
                    "Size": -1 if is_gdoc else (0 if rec["type"] == "dir" else len(rec["content"])),
                    "ModTime": rec.get("mod_time", DEFAULT_MOD_TIME),
                }
                if rec.get("id"):
                    row["ID"] = rec["id"]
                elif remote_key == "gdrive:":
                    row["ID"] = "gd-" + hashlib.sha1(f"{remote_key}{child_rel}".encode("utf-8")).hexdigest()[:12]
                if include_hash and rec["type"] == "file" and not is_gdoc:
                    content = rec["content"]
                    row["Hashes"] = {
                        "sha256": hashlib.sha256(content).hexdigest(),
                        "md5": hashlib.md5(content).hexdigest(),
                    }
                rows.append(row)
            if rows:
                children[entry_key] = rows
        flattened: list[dict[str, Any]] = []
        for child_name in sorted(children.keys(), key=str.casefold):
            flattened.extend(children[child_name])
        return flattened

    def stat_entry(self, remote_path: str, *, include_hash: bool = False) -> dict[str, Any]:
        remote_key, rel_path = self._split_target(remote_path)
        if remote_key in self.remote_errors:
            raise RuntimeError(self.remote_errors[remote_key])
        bucket = self.remotes.get(remote_key, {})
        entry = bucket.get(rel_path)
        if entry is None:
            raise FileNotFoundError(remote_path)
        is_gdoc = bool(entry.get("gdoc"))
        row: dict[str, Any] = {
            "Name": rel_path.rsplit("/", 1)[-1],
            "Path": rel_path,
            "IsDir": entry["type"] == "dir",
            "Size": -1 if is_gdoc else (0 if entry["type"] == "dir" else len(entry["content"])),
            "ModTime": entry.get("mod_time", DEFAULT_MOD_TIME),
        }
        if entry.get("id"):
            row["ID"] = entry["id"]
        elif remote_key == "gdrive:":
            row["ID"] = "gd-" + hashlib.sha1(f"{remote_key}{rel_path}".encode("utf-8")).hexdigest()[:12]
        if include_hash and entry["type"] == "file" and not is_gdoc:
            content = entry["content"]
            row["Hashes"] = {
                "sha256": hashlib.sha256(content).hexdigest(),
                "md5": hashlib.md5(content).hexdigest(),
            }
        return row

    def cat(self, remote_path: str) -> bytes:
        remote_key, rel_path = self._split_target(remote_path)
        if remote_key in self.remote_errors:
            raise RuntimeError(self.remote_errors[remote_key])
        bucket = self.remotes.get(remote_key, {})
        entry = bucket.get(rel_path)
        if entry is None or entry["type"] != "file":
            raise FileNotFoundError(remote_path)
        return entry["content"]

    def mkdir(self, remote_path: str) -> None:
        remote_key, rel_path = self._split_target(remote_path)
        if remote_key in self.remote_errors:
            raise RuntimeError(self.remote_errors[remote_key])
        if rel_path:
            self._ensure_parent_dirs(rel_path, remote_key=remote_key)
            self.remotes.setdefault(remote_key, {})[rel_path] = {"type": "dir", "mod_time": DEFAULT_MOD_TIME}

    def copyto(self, source: str, destination: str) -> None:
        dest_is_remote = _is_remote_target(destination)
        source_is_remote = _is_remote_target(source)
        if source_is_remote and dest_is_remote:
            data = self.cat(source)
            remote_key, rel_path = self._split_target(destination)
            if remote_key in self.remote_errors:
                raise RuntimeError(self.remote_errors[remote_key])
            self._ensure_parent_dirs(rel_path, remote_key=remote_key)
            self.remotes.setdefault(remote_key, {})[rel_path] = {
                "type": "file",
                "content": data,
                "mod_time": DEFAULT_MOD_TIME,
            }
            return
        if source_is_remote and not dest_is_remote:
            target = Path(destination)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.cat(source))
            return
        if dest_is_remote and not source_is_remote:
            source_path = Path(source)
            data = source_path.read_bytes()
            remote_key, rel_path = self._split_target(destination)
            if remote_key in self.remote_errors:
                raise RuntimeError(self.remote_errors[remote_key])
            self._ensure_parent_dirs(rel_path, remote_key=remote_key)
            self.remotes.setdefault(remote_key, {})[rel_path] = {
                "type": "file",
                "content": data,
                "mod_time": DEFAULT_MOD_TIME,
            }
            return
        raise SystemExit(f"Unsupported fake copyto direction: {source!r} -> {destination!r}")

    def rcat(self, destination: str, data: bytes) -> None:
        if not _is_remote_target(destination):
            raise SystemExit(f"Unsupported fake rcat destination: {destination!r}")
        remote_key, rel_path = self._split_target(destination)
        if remote_key in self.remote_errors:
            raise RuntimeError(self.remote_errors[remote_key])
        self._ensure_parent_dirs(rel_path, remote_key=remote_key)
        self.remotes.setdefault(remote_key, {})[rel_path] = {
            "type": "file",
            "content": data,
            "mod_time": DEFAULT_MOD_TIME,
        }


def _append_call(args: list[str]) -> None:
    call_log = os.environ.get("DROPBOX_BROWSER_FAKE_RCLONE_CALL_LOG")
    if not call_log:
        return
    path = Path(call_log)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"args": args}) + "\n")


# Optional fault injection for E2E tests. DROPBOX_BROWSER_FAKE_RCLONE_FAULTS
# names a JSON file such as:
#   {"lsjson_target": "dropbox:folder", "remaining": 2, "after_write": true,
#    "stderr": "too_many_requests"}
# While "after_write" is true the faults are dormant; the next successful remote
# write (rcat, or copyto into dropbox:) arms them. Each armed directory lsjson
# of lsjson_target then exits 1 with stderr until "remaining" reaches 0.
def _faults_path() -> Path | None:
    value = os.environ.get("DROPBOX_BROWSER_FAKE_RCLONE_FAULTS")
    return Path(value) if value else None


def _with_faults_lock(callback):
    path = _faults_path()
    if path is None or not path.exists():
        return None
    lock_path = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + 5.0
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.01)
    try:
        faults = json.loads(path.read_text(encoding="utf-8"))
        result, changed = callback(faults)
        if changed:
            path.write_text(json.dumps(faults), encoding="utf-8")
        return result
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
        try:
            lock_path.unlink()
        except OSError:
            pass


def _arm_faults_after_write() -> None:
    def arm(faults):
        if faults.get("after_write"):
            faults["after_write"] = False
            return None, True
        return None, False
    _with_faults_lock(arm)


def _consume_lsjson_fault(target: str) -> str | None:
    def consume(faults):
        if faults.get("after_write") or int(faults.get("remaining") or 0) <= 0:
            return None, False
        if str(faults.get("lsjson_target", "")).rstrip("/") != target.rstrip("/"):
            return None, False
        faults["remaining"] = int(faults["remaining"]) - 1
        faults.setdefault("consumed", []).append(target)
        return str(faults.get("stderr") or "fake rclone injected lsjson failure"), True
    return _with_faults_lock(consume)


def _with_state_lock(callback):
    state_path = _state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_name(state_path.name + ".lock")
    deadline = time.monotonic() + 10.0
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise RuntimeError("Timed out acquiring fake_rclone state lock")
            time.sleep(0.01)
    try:
        return callback()
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink()
        except OSError:
            pass


def _load_state() -> FakeRemoteState:
    state_path = _state_path()
    if state_path.exists():
        last_exc: Exception | None = None
        for _ in range(25):
            try:
                text = state_path.read_text(encoding="utf-8")
                if text.strip():
                    return FakeRemoteState(json.loads(text))
            except (OSError, ValueError) as exc:
                last_exc = exc
            time.sleep(0.02)
        if last_exc is not None:
            raise last_exc
    payload = json.loads(_fixture_path().read_text(encoding="utf-8"))
    state = FakeRemoteState(payload)
    _save_state(state)
    return state


def _save_state(state: FakeRemoteState) -> None:
    state_path = _state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(state.to_json(), indent=2), encoding="utf-8")
    for attempt in range(25):
        try:
            os.replace(tmp_path, state_path)
            return
        except PermissionError:
            if attempt == 24:
                raise
            time.sleep(0.02)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    # Rclone places global options before the subcommand.  The browser always
    # supplies --config, so accept it even though this fake backend does not
    # need to read the config file.
    parser.add_argument("--config")
    parser.add_argument("command")
    parser.add_argument("rest", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    rest = list(args.rest)
    _append_call([command, *rest])
    state = _load_state()

    if command == "lsjson":
        target = rest[-1]
        include_hash = "--hash" in rest
        skip_gdocs = "--drive-skip-gdocs" in rest
        recursive = ("-R" in rest) or ("--recursive" in rest)
        if "--stat" in rest:
            try:
                sys.stdout.write(json.dumps(state.stat_entry(target, include_hash=include_hash)))
            except FileNotFoundError as exc:
                sys.stderr.write(f"ERROR : {exc}: object not found\n")
                return 3
            except RuntimeError as exc:
                sys.stderr.write(str(exc) + "\n")
                return 1
            return 0
        fault = _consume_lsjson_fault(target)
        if fault is not None:
            sys.stderr.write(fault + "\n")
            return 1
        try:
            sys.stdout.write(
                json.dumps(
                    state.list_dir(
                        target,
                        include_hash=include_hash,
                        skip_gdocs=skip_gdocs,
                        recursive=recursive,
                    )
                )
            )
        except FileNotFoundError as exc:
            sys.stderr.write(str(exc) + "\n")
            return 3
        except RuntimeError as exc:
            sys.stderr.write(str(exc) + "\n")
            return 1
        return 0

    if command == "cat":
        offset = None
        count = None
        files_from = None
        target = ""
        index = 0
        while index < len(rest):
            if rest[index] == "--files-from":
                files_from = rest[index + 1]
                index += 2
                continue
            part = rest[index]
            if part == "--offset":
                offset = int(rest[index + 1])
                index += 2
                continue
            if part == "--count":
                count = int(rest[index + 1])
                index += 2
                continue
            if part == "--":
                target = rest[index + 1]
                break
            index += 1
        if files_from:
            file_paths = Path(files_from).read_text(encoding="utf-8").splitlines()
            if not file_paths:
                raise FileNotFoundError(files_from)
            target = target + file_paths[0] if target.endswith(":") else file_paths[0]
        try:
            data = state.cat(target)
        except FileNotFoundError as exc:
            sys.stderr.write(f"ERROR : {exc}: object not found\n")
            return 3
        except RuntimeError as exc:
            sys.stderr.write(str(exc) + "\n")
            return 1
        if offset is not None:
            data = data[offset:]
        if count is not None:
            data = data[:count]
        remote_key, rel_path = state._split_target(target)
        cat_delay = state.cat_delays_ms.get(f"{remote_key}{rel_path}", 0)
        if cat_delay > 0 and len(data) > 1:
            split_at = max(1, len(data) // 2)
            sys.stdout.buffer.write(data[:split_at])
            sys.stdout.buffer.flush()
            time.sleep(cat_delay / 1000.0)
            sys.stdout.buffer.write(data[split_at:])
            sys.stdout.buffer.flush()
            return 0
        sys.stdout.buffer.write(data)
        return 0

    if command == "copyto":
        source = rest[-2]
        destination = rest[-1]
        delay_ms = state.copy_delays_ms.get(destination, 0) or state.copy_delays_ms.get(source, 0)
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
        def _do_copyto() -> None:
            locked_state = _load_state()
            locked_state.copyto(source, destination)
            _save_state(locked_state)
        _with_state_lock(_do_copyto)
        if _is_remote_target(destination):
            _arm_faults_after_write()
        return 0

    if command == "rcat":
        destination = rest[-1]
        data = sys.stdin.buffer.read()
        delay_ms = state.copy_delays_ms.get(destination, 0)
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
        def _do_rcat() -> None:
            locked_state = _load_state()
            locked_state.rcat(destination, data)
            _save_state(locked_state)
        _with_state_lock(_do_rcat)
        _arm_faults_after_write()
        return 0

    if command == "mkdir":
        target = rest[-1]
        def _do_mkdir() -> None:
            locked_state = _load_state()
            locked_state.mkdir(target)
            _save_state(locked_state)
        _with_state_lock(_do_mkdir)
        return 0

    raise SystemExit(f"Unsupported fake rclone command: {command!r}")


if __name__ == "__main__":
    raise SystemExit(main())
