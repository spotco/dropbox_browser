"""Stdlib SQLite (WAL) directory, cursor, and folder-aggregate index store.

Zero external dependencies: relies exclusively on Python's bundled ``sqlite3``.
Provides:
- WAL-mode concurrent thread-local reads without global Python read locks.
- Serialized ``BEGIN IMMEDIATE`` write transactions via a single write lock.
- Schema versioning and automatic corruption recovery (clean recreate + re-seed).
- Dropbox path-keyed upserts with case-insensitive descendant prefix delete cascade.
- Google Drive ``remote_id``-keyed upserts preserving duplicate same-parent names,
  native docs/shortcuts (``size = -1``), iterative BFS ``parent_id -> parent_path``
  resolution (handling out-of-order parent arrivals), and folder move/rename/delete
  descendant cascades.
- Lightweight ``folder_aggregates`` storage (zero 3x file-array duplication).
"""
from __future__ import annotations

from collections import deque
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterable
import weakref

from . import config
from .formatting import file_type, parse_rclone_time
from .ignored import is_ignored_name
from .namekeys import filename_compare_key
from .paths import (
    CanonicalPathError,
    canonical_basename,
    canonical_path,
    child_canonical_path,
    clean_rel_path,
    logical_segments,
    parent_canonical_path,
)

# Patchable in IsolatedPathsTestCase (tests/support.py) for isolated test runs.
CACHE_DIR = config.PROJECT_ROOT / "Cache"

INDEX_SCHEMA_VERSION = 1
DEFAULT_DB_FILENAME = "index_v1.sqlite3"
_BUSY_TIMEOUT_MS = 5000
_MAX_IDLE_READERS = 16

_ACTIVE_INSTANCES_LOCK = threading.Lock()
_ACTIVE_INSTANCES: weakref.WeakSet["IndexDB"] = weakref.WeakSet()


def close_all_index_dbs() -> None:
    """Close all open IndexDB instances (used by test teardown on Windows)."""
    with _ACTIVE_INSTANCES_LOCK:
        instances = list(_ACTIVE_INSTANCES)
    for instance in instances:
        try:
            instance.close()
        except Exception:
            pass


def path_compare_key(rel_path: str) -> str:
    """Return a normalized case-insensitive key for a canonical relative path."""
    if not rel_path:
        return ""
    try:
        segs = logical_segments(rel_path)
    except CanonicalPathError:
        segs = [s for s in str(rel_path).strip("/").split("/") if s]
    return "/".join(filename_compare_key(seg) for seg in segs)


def _escape_like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _encode_hash_value(raw_hash: Any, raw_hashes: Any = None) -> str:
    if isinstance(raw_hashes, dict) and raw_hashes:
        cleaned = {str(k).strip().lower(): str(v).strip() for k, v in raw_hashes.items() if str(k).strip() and str(v).strip()}
        if cleaned:
            return json.dumps(cleaned, sort_keys=True, separators=(",", ":"))
    if isinstance(raw_hash, str):
        return raw_hash.strip()
    return ""


def _decode_hashes_dict(stored_hash: str, *, backend_kind: str = "") -> dict[str, str] | None:
    text = (stored_hash or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                out = {str(k): str(v) for k, v in parsed.items() if k and v}
                return out or None
        except ValueError:
            return None
    kind = (backend_kind or "").strip().lower()
    if kind == "dropbox":
        return {"dropbox": text}
    if kind == "drive":
        return {"md5": text}
    return None


def _row_to_lsjson_item(row: sqlite3.Row, *, backend_kind: str = "") -> dict[str, Any]:
    is_dir = bool(row["is_dir"])
    name = str(row["name"] or "")
    rel_path = str(row["rel_path"] or "")
    item: dict[str, Any] = {
        "Name": name,
        "Path": name,
        "IsDir": is_dir,
    }
    size_val = row["size"]
    if size_val is not None:
        item["Size"] = int(size_val)
    elif is_dir:
        item["Size"] = 0
    mod_time = str(row["mod_time"] or "")
    if mod_time:
        item["ModTime"] = mod_time
    mod_time_ts = row["mod_time_ts"]
    if mod_time_ts is not None:
        item["_mod_time_ts"] = float(mod_time_ts)
    remote_id = str(row["remote_id"] or "")
    if remote_id:
        item["ID"] = remote_id
    mime_type = str(row["mime_type"] or "")
    if mime_type:
        item["MimeType"] = mime_type
    hashes = _decode_hashes_dict(str(row["hash"] or ""), backend_kind=backend_kind)
    if hashes:
        item["Hashes"] = hashes
    if rel_path:
        item["_rel_path"] = rel_path
    return item


_CORRUPTION_ERROR_MARKERS = (
    "file is not a database",
    "database disk image is malformed",
    "malformed",
    "corrupt",
    "not a database",
    "unsupported file format",
    "schema version mismatch",
    "missing meta table",
    "quick_check failed",
)


def _is_corruption_error(exc: BaseException) -> bool:
    """True only for genuine SQLite corruption or schema mismatch (never lock/busy/IO/DataError)."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    msg = str(exc).casefold()
    return any(marker in msg for marker in _CORRUPTION_ERROR_MARKERS)


def _is_transient_lock_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).casefold()
    return "locked" in msg or "busy" in msg


def _safe_clean_rel_path(raw: str) -> str:
    text = (raw or "").strip().lstrip("/")
    if not text:
        return ""
    try:
        return clean_rel_path(text)
    except CanonicalPathError:
        return ""


def _canonicalize_rclone_path(raw: str) -> str:
    """Convert an rclone standard/display path (e.g. ``Camera Uploads/100%.jpg``) to canonical form."""
    text = str(raw or "").strip().strip("/")
    if not text:
        return ""
    parts = [part for part in text.split("/") if part]
    if not parts:
        return ""
    try:
        return canonical_path(parts)
    except CanonicalPathError:
        return ""


def _entry_key_for_item(
    *,
    rel_path: str,
    rel_path_key: str,
    remote_id: str,
    backend_kind: str,
    case_sensitive: bool,
) -> str:
    if backend_kind == "drive" and remote_id:
        return f"id:{remote_id}"
    if case_sensitive:
        if remote_id:
            return f"id:{remote_id}"
        return f"exact:{rel_path}"
    return f"path:{rel_path_key}"


class IndexDB:
    """Thread-safe WAL-mode SQLite index for directory entries, cursors, and folder aggregates."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._explicit_path = Path(db_path) if db_path is not None else None
        self._write_lock = threading.Lock()
        self._conn_lock = threading.Lock()
        self._connections: set[sqlite3.Connection] = set()
        self._idle_readers: list[sqlite3.Connection] = []
        self._db_epoch = 0
        self._writer_conn: sqlite3.Connection | None = None
        self._initialized = False
        self._closed = False
        self._revision = 0
        self._window_seq = 0
        self._global_entry_epoch = 0
        self._parent_revisions: dict[str, int] = {}
        self._view_access_times: dict[str, float] = {}
        self._window_landmarks: dict[tuple[str, int, str, str], dict[int, tuple[Any, ...]]] = {}
        self._has_fts5 = False
        self._revision_lock = threading.Lock()
        with _ACTIVE_INSTANCES_LOCK:
            _ACTIVE_INSTANCES.add(self)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @property
    def db_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return CACHE_DIR / DEFAULT_DB_FILENAME

    @property
    def revision(self) -> int:
        with self._revision_lock:
            return self._revision

    def _bump_revision(self) -> int:
        with self._revision_lock:
            self._revision += 1
            return self._revision

    def folder_revision(self, rel_path: str) -> tuple[int, int]:
        """Return ``(global_epoch, parent_rev)`` for one directory so unrelated folder edits don't churn its window."""
        self._ensure_ready()
        norm = _safe_clean_rel_path(rel_path)
        key = path_compare_key(norm)
        with self._revision_lock:
            return (self._global_entry_epoch, self._parent_revisions.get(key, 0))

    def _bump_parent_revisions(self, parents: Iterable[str] | None = None, *, global_reset: bool = False) -> None:
        with self._revision_lock:
            if global_reset:
                self._global_entry_epoch += 1
                self._parent_revisions.clear()
                return
            if parents is not None:
                for p in parents:
                    key = path_compare_key(_safe_clean_rel_path(p))
                    self._parent_revisions[key] = self._parent_revisions.get(key, 0) + 1

    def _bump_parent_revisions_in_tx(
        self,
        conn: sqlite3.Connection,
        parents: Iterable[str] | None = None,
        *,
        global_reset: bool = False,
    ) -> None:
        if global_reset:
            with self._revision_lock:
                self._global_entry_epoch += 1
                epoch = self._global_entry_epoch
                self._parent_revisions.clear()
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('global_entry_epoch', ?)",
                (str(epoch),),
            )
            conn.execute("DELETE FROM parent_revisions")
            return
        if parents is not None:
            unique_keys = {path_compare_key(_safe_clean_rel_path(p)) for p in parents}
            if not unique_keys:
                return
            updates: list[tuple[str, int]] = []
            with self._revision_lock:
                for key in unique_keys:
                    new_val = self._parent_revisions.get(key, 0) + 1
                    self._parent_revisions[key] = new_val
                    updates.append((key, new_val))
            conn.executemany(
                "INSERT OR REPLACE INTO parent_revisions (parent_path_key, rev) VALUES (?, ?)",
                updates,
            )

    def _clear_window_landmarks(self, view_key: str | None = None) -> None:
        with self._revision_lock:
            if view_key is None:
                self._window_landmarks.clear()
            else:
                for k in [k for k in self._window_landmarks if k[0] == view_key]:
                    self._window_landmarks.pop(k, None)

    def allocate_window_revision(self, view_key: str, source_sig: str) -> str:
        """Allocate a monotonic window revision token before async/sync materialization."""
        return self._next_window_revision(view_key, source_sig)

    def _next_window_revision(self, view_key: str, source_sig: str) -> str:
        with self._revision_lock:
            self._window_seq += 1
            seq = self._window_seq
        digest = hashlib.blake2b(
            f"{view_key}\x00{source_sig}\x00{seq}".encode("utf-8", "surrogateescape"),
            digest_size=8,
        ).hexdigest()
        return f"w-{seq}-{digest}"

    def _open_connection(self, *, read_only: bool = False) -> sqlite3.Connection:
        path = self.db_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(path),
            timeout=_BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA temp_store=MEMORY")
            if not read_only:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            else:
                conn.execute("PRAGMA query_only=ON")
        except BaseException:
            try:
                conn.close()
            except Exception:
                pass
            raise
        with self._conn_lock:
            self._connections.add(conn)
        return conn

    def _close_all_connections(self) -> None:
        with self._conn_lock:
            self._db_epoch += 1
            conns = list(self._connections)
            self._connections.clear()
            self._idle_readers.clear()
            self._writer_conn = None
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._write_lock:
            with self._conn_lock:
                self._closed = True
            self._initialized = False
            self._close_all_connections()

    shutdown = close

    def _unlink_db_files(self) -> None:
        base = self.db_path
        for candidate in (
            base,
            Path(str(base) + "-wal"),
            Path(str(base) + "-shm"),
            Path(str(base) + "-journal"),
        ):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS entries (
                backend_id TEXT NOT NULL,
                backend_fingerprint TEXT NOT NULL,
                entry_key TEXT NOT NULL,
                remote_id TEXT NOT NULL DEFAULT '',
                parent_id TEXT NOT NULL DEFAULT '',
                parent_path TEXT NOT NULL DEFAULT '',
                parent_path_key TEXT NOT NULL DEFAULT '',
                rel_path TEXT NOT NULL DEFAULT '',
                rel_path_key TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL DEFAULT '',
                name_key TEXT NOT NULL DEFAULT '',
                is_dir INTEGER NOT NULL DEFAULT 0,
                size INTEGER,
                mod_time TEXT NOT NULL DEFAULT '',
                mod_time_ts REAL,
                hash TEXT NOT NULL DEFAULT '',
                mime_type TEXT NOT NULL DEFAULT '',
                rev TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (backend_id, backend_fingerprint, entry_key)
            );

            CREATE INDEX IF NOT EXISTS idx_entries_parent_name
                ON entries (backend_id, backend_fingerprint, parent_path, name_key);
            CREATE INDEX IF NOT EXISTS idx_entries_parent_mtime
                ON entries (backend_id, backend_fingerprint, parent_path, mod_time_ts);
            CREATE INDEX IF NOT EXISTS idx_entries_parent_size
                ON entries (backend_id, backend_fingerprint, parent_path, size);
            CREATE INDEX IF NOT EXISTS idx_entries_parent_key_name
                ON entries (backend_id, backend_fingerprint, parent_path_key, name_key);
            CREATE INDEX IF NOT EXISTS idx_entries_remote_id
                ON entries (backend_id, backend_fingerprint, remote_id);
            CREATE INDEX IF NOT EXISTS idx_entries_rel_path
                ON entries (backend_id, backend_fingerprint, rel_path);
            CREATE INDEX IF NOT EXISTS idx_entries_rel_path_key
                ON entries (backend_id, backend_fingerprint, rel_path_key);
            CREATE INDEX IF NOT EXISTS idx_entries_parent_id
                ON entries (backend_id, backend_fingerprint, parent_id);

            CREATE TABLE IF NOT EXISTS cursors (
                backend_id TEXT NOT NULL,
                backend_fingerprint TEXT NOT NULL,
                scope TEXT NOT NULL,
                scope_path TEXT NOT NULL DEFAULT '',
                cursor TEXT NOT NULL DEFAULT '',
                list_page_token TEXT NOT NULL DEFAULT '',
                root_id TEXT NOT NULL DEFAULT '',
                drive_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'idle',
                has_more INTEGER NOT NULL DEFAULT 0,
                synced_at REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (backend_id, backend_fingerprint, scope, scope_path)
            );

            CREATE TABLE IF NOT EXISTS folder_aggregates (
                backend_id TEXT NOT NULL,
                backend_fingerprint TEXT NOT NULL,
                rel_path TEXT NOT NULL DEFAULT '',
                local_root TEXT NOT NULL DEFAULT '',
                schema_version INTEGER NOT NULL DEFAULT 0,
                presence TEXT NOT NULL DEFAULT 'present',
                last_error TEXT,
                size INTEGER NOT NULL DEFAULT 0,
                file_count INTEGER NOT NULL DEFAULT 0,
                newest_mtime REAL,
                subtree_digest TEXT,
                has_internal_ambiguity INTEGER NOT NULL DEFAULT 0,
                has_compat_names INTEGER NOT NULL DEFAULT 0,
                diff_status TEXT NOT NULL DEFAULT 'unavailable',
                diff_complete INTEGER NOT NULL DEFAULT 0,
                first_diff_path TEXT,
                file_statuses_json TEXT NOT NULL DEFAULT '{}',
                direct_folders_json TEXT NOT NULL DEFAULT '[]',
                complete INTEGER NOT NULL DEFAULT 0,
                cached_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (backend_id, backend_fingerprint, rel_path, local_root)
            );

            CREATE TABLE IF NOT EXISTS browse_window_views (
                view_key TEXT PRIMARY KEY,
                rel_path TEXT NOT NULL DEFAULT '',
                active_backend_id TEXT NOT NULL DEFAULT '',
                active_only INTEGER NOT NULL DEFAULT 0,
                source_sig TEXT NOT NULL DEFAULT '',
                window_revision TEXT NOT NULL DEFAULT '',
                total_count INTEGER NOT NULL DEFAULT 0,
                folder_count INTEGER NOT NULL DEFAULT 0,
                file_count INTEGER NOT NULL DEFAULT 0,
                remote_folder_count INTEGER NOT NULL DEFAULT 0,
                type_options_json TEXT NOT NULL DEFAULT '[]',
                snapshot_meta_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL DEFAULT 0,
                last_accessed_at REAL NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS browse_window_rows (
                view_key TEXT NOT NULL,
                row_key TEXT NOT NULL,
                is_dir INTEGER NOT NULL DEFAULT 0,
                name TEXT NOT NULL DEFAULT '',
                name_key TEXT NOT NULL DEFAULT '',
                rel_path TEXT NOT NULL DEFAULT '',
                type_label TEXT NOT NULL DEFAULT '',
                status_label TEXT NOT NULL DEFAULT '',
                size_sort INTEGER NOT NULL DEFAULT 0,
                date_sort REAL NOT NULL DEFAULT 0,
                row_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (view_key, row_key)
            );

            CREATE INDEX IF NOT EXISTS idx_bwr_name
                ON browse_window_rows (view_key, is_dir, name_key, row_key);
            CREATE INDEX IF NOT EXISTS idx_bwr_type
                ON browse_window_rows (view_key, is_dir, type_label, name_key, row_key);
            CREATE INDEX IF NOT EXISTS idx_bwr_status
                ON browse_window_rows (view_key, is_dir, status_label, name_key, row_key);
            CREATE INDEX IF NOT EXISTS idx_bwr_size
                ON browse_window_rows (view_key, is_dir, size_sort, name_key, row_key);
            CREATE INDEX IF NOT EXISTS idx_bwr_date
                ON browse_window_rows (view_key, is_dir, date_sort, name_key, row_key);
            CREATE INDEX IF NOT EXISTS idx_bwr_rel_path
                ON browse_window_rows (view_key, rel_path);
            CREATE INDEX IF NOT EXISTS idx_bwr_status_filter
                ON browse_window_rows (view_key, status_label, is_dir, name_key, row_key);
            CREATE INDEX IF NOT EXISTS idx_bwr_type_filter
                ON browse_window_rows (view_key, type_label, is_dir, name_key, row_key);
            CREATE TABLE IF NOT EXISTS parent_revisions (
                parent_path_key TEXT PRIMARY KEY,
                rev INTEGER NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(INDEX_SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('data_revision', '0')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('window_seq', '0')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('global_entry_epoch', '0')"
        )
        try:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS browse_window_fts
                USING fts5(name_key, tokenize='trigram')
                """
            )
            self._has_fts5 = True
        except sqlite3.OperationalError:
            self._has_fts5 = False

    def _init_writer_locked(self) -> sqlite3.Connection:
        with self._conn_lock:
            if self._closed:
                self._closed = False
        if self._initialized and self._writer_conn is not None:
            return self._writer_conn
        for attempt in range(2):
            try:
                conn = self._open_connection(read_only=False)
                # Fast structural & schema check on startup (avoids scanning hundreds of MB via
                # full-DB PRAGMA quick_check on every cold open; genuine corrupt headers/pages
                # still raise DatabaseError here or on read and trigger automatic recovery).
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "meta" in tables:
                    ver_row = conn.execute(
                        "SELECT value FROM meta WHERE key='schema_version'"
                    ).fetchone()
                    if ver_row is None or str(ver_row[0]) != str(INDEX_SCHEMA_VERSION):
                        raise sqlite3.DatabaseError("IndexDB schema version mismatch")
                elif tables:
                    # Unexpected tables without meta -> recreate cleanly.
                    raise sqlite3.DatabaseError("IndexDB missing meta table")
                self._create_schema(conn)
                if self._has_fts5:
                    try:
                        fts_count = int(conn.execute("SELECT COUNT(*) FROM browse_window_fts").fetchone()[0])
                        row_count = int(conn.execute("SELECT COUNT(*) FROM browse_window_rows").fetchone()[0])
                        if fts_count != row_count:
                            self._resync_window_fts_in_tx(conn)
                            conn.commit()
                    except sqlite3.DatabaseError:
                        pass
                rev_row = conn.execute(
                    "SELECT value FROM meta WHERE key='data_revision'"
                ).fetchone()
                wseq_row = conn.execute(
                    "SELECT value FROM meta WHERE key='window_seq'"
                ).fetchone()
                epoch_row = conn.execute(
                    "SELECT value FROM meta WHERE key='global_entry_epoch'"
                ).fetchone()
                prev_rows = conn.execute(
                    "SELECT parent_path_key, rev FROM parent_revisions"
                ).fetchall()
                with self._revision_lock:
                    if rev_row is not None:
                        try:
                            self._revision = max(self._revision, int(rev_row[0]))
                        except (TypeError, ValueError):
                            pass
                    if wseq_row is not None:
                        try:
                            self._window_seq = max(self._window_seq, int(wseq_row[0]))
                        except (TypeError, ValueError):
                            pass
                    if epoch_row is not None:
                        try:
                            self._global_entry_epoch = max(self._global_entry_epoch, int(epoch_row[0]))
                        except (TypeError, ValueError):
                            pass
                    for prow in prev_rows:
                        pkey = str(prow["parent_path_key"])
                        pval = int(prow["rev"] or 0)
                        if pval > self._parent_revisions.get(pkey, 0):
                            self._parent_revisions[pkey] = pval
                with self._conn_lock:
                    self._writer_conn = conn
                    self._db_epoch += 1
                self._initialized = True
                return conn
            except sqlite3.DatabaseError as exc:
                self._close_all_connections()
                if not _is_corruption_error(exc):
                    raise
                self._unlink_db_files()
                if attempt == 1:
                    raise
        raise sqlite3.DatabaseError("Unable to initialize IndexDB")

    def _recover_corrupt_db(self) -> None:
        with self._write_lock:
            self._initialized = False
            self._close_all_connections()
            self._unlink_db_files()
            self._init_writer_locked()
            self._bump_revision()
            self._bump_parent_revisions(global_reset=True)
            self._clear_window_landmarks(None)

    def _ensure_ready(self) -> None:
        if self._initialized and self._writer_conn is not None:
            return
        with self._write_lock:
            self._init_writer_locked()

    def _borrow_reader(self) -> tuple[sqlite3.Connection, int]:
        for _ in range(3):
            self._ensure_ready()
            with self._conn_lock:
                if self._closed:
                    raise sqlite3.ProgrammingError("IndexDB is closed")
                if self._writer_conn is None:
                    continue
                epoch = self._db_epoch
                while self._idle_readers:
                    conn = self._idle_readers.pop()
                    if conn in self._connections:
                        return conn, epoch
            conn = self._open_connection(read_only=True)
            with self._conn_lock:
                if (
                    not self._closed
                    and self._writer_conn is not None
                    and self._db_epoch == epoch
                    and conn in self._connections
                ):
                    return conn, epoch
                self._connections.discard(conn)
                closed = self._closed
            try:
                conn.close()
            except Exception:
                pass
            if closed:
                raise sqlite3.ProgrammingError("IndexDB is closed")
        raise sqlite3.OperationalError("IndexDB rotated during reader open")

    def _release_reader(self, conn: sqlite3.Connection, epoch: int, *, discard: bool = False) -> None:
        close_now = False
        with self._conn_lock:
            if (
                discard
                or self._closed
                or epoch != self._db_epoch
                or conn not in self._connections
                or len(self._idle_readers) >= _MAX_IDLE_READERS
            ):
                self._connections.discard(conn)
                close_now = True
            else:
                self._idle_readers.append(conn)
        if close_now:
            try:
                conn.close()
            except Exception:
                pass

    def _run_read(self, fn, *, default: Any = None):
        if not self._initialized and not self.db_path.exists():
            return default
        for attempt in range(3):
            conn: sqlite3.Connection | None = None
            epoch = -1
            discard = False
            try:
                conn, epoch = self._borrow_reader()
                return fn(conn)
            except sqlite3.DatabaseError as exc:
                if _is_corruption_error(exc) and attempt == 0:
                    if conn is not None:
                        self._release_reader(conn, epoch, discard=True)
                        conn = None
                    self._recover_corrupt_db()
                    continue
                if isinstance(exc, sqlite3.ProgrammingError) and attempt < 2:
                    with self._conn_lock:
                        rotated = not self._closed and self._db_epoch != epoch
                    if rotated:
                        discard = True
                        continue
                if _is_transient_lock_error(exc) and attempt < 2:
                    time.sleep(0.02 * (attempt + 1))
                    continue
                discard = True
                raise
            finally:
                if conn is not None:
                    self._release_reader(conn, epoch, discard=discard)
        return default

    def _run_write(self, fn, *, bump_revision: bool = True):
        for attempt in range(3):
            with self._write_lock:
                conn = self._init_writer_locked()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    result = fn(conn)
                    if bump_revision:
                        new_rev = self._bump_revision()
                        conn.execute(
                            "INSERT OR REPLACE INTO meta (key, value) VALUES ('data_revision', ?)",
                            (str(new_rev),),
                        )
                    conn.execute("COMMIT")
                    return result
                except sqlite3.DatabaseError as exc:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    if _is_corruption_error(exc) and attempt == 0:
                        self._initialized = False
                        self._close_all_connections()
                        self._unlink_db_files()
                        continue
                    if _is_transient_lock_error(exc) and attempt < 2:
                        time.sleep(0.02 * (attempt + 1))
                        continue
                    raise
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
        raise sqlite3.DatabaseError("IndexDB write failed")

    # ------------------------------------------------------------------
    # Cursor state & scope availability
    # ------------------------------------------------------------------

    def get_cursor(
        self,
        backend_id: str,
        backend_fingerprint: str,
        scope: str,
        scope_path: str = "",
    ) -> dict[str, Any] | None:
        norm_scope_path = _safe_clean_rel_path(scope_path)

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT backend_id, backend_fingerprint, scope, scope_path,
                       cursor, list_page_token, root_id, drive_id,
                       status, has_more, synced_at, updated_at
                FROM cursors
                WHERE backend_id = ? AND backend_fingerprint = ? AND scope = ? AND scope_path = ?
                """,
                (backend_id, backend_fingerprint, scope, norm_scope_path),
            ).fetchone()
            return dict(row) if row is not None else None

        return self._run_read(_query)

    def set_cursor(
        self,
        backend_id: str,
        backend_fingerprint: str,
        scope: str,
        scope_path: str = "",
        *,
        cursor: str = "",
        list_page_token: str = "",
        root_id: str = "",
        drive_id: str = "",
        status: str = "ready",
        has_more: bool = False,
        synced_at: float | None = None,
    ) -> None:
        now = time.time()
        norm_scope_path = _safe_clean_rel_path(scope_path)
        effective_synced_at = float(synced_at) if synced_at is not None else (now if status == "ready" else 0.0)

        def _write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO cursors (
                    backend_id, backend_fingerprint, scope, scope_path,
                    cursor, list_page_token, root_id, drive_id,
                    status, has_more, synced_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (backend_id, backend_fingerprint, scope, scope_path)
                DO UPDATE SET
                    cursor = excluded.cursor,
                    list_page_token = excluded.list_page_token,
                    root_id = CASE WHEN excluded.root_id != '' THEN excluded.root_id ELSE cursors.root_id END,
                    drive_id = CASE WHEN excluded.drive_id != '' THEN excluded.drive_id ELSE cursors.drive_id END,
                    status = excluded.status,
                    has_more = excluded.has_more,
                    synced_at = CASE WHEN excluded.synced_at > 0 THEN excluded.synced_at ELSE cursors.synced_at END,
                    updated_at = excluded.updated_at
                """,
                (
                    backend_id,
                    backend_fingerprint,
                    scope,
                    norm_scope_path,
                    cursor,
                    list_page_token,
                    root_id,
                    drive_id,
                    status,
                    1 if has_more else 0,
                    effective_synced_at,
                    now,
                ),
            )

        self._run_write(_write)

    def clear_scope(
        self,
        backend_id: str,
        backend_fingerprint: str,
        scope: str,
        scope_path: str = "",
        *,
        case_sensitive: bool = False,
    ) -> None:
        norm_scope_path = _safe_clean_rel_path(scope_path)

        def _write(conn: sqlite3.Connection) -> None:
            self._clear_scope_in_tx(
                conn,
                backend_id,
                backend_fingerprint,
                scope,
                norm_scope_path,
                case_sensitive=case_sensitive,
            )
            if scope == "root" or not norm_scope_path:
                self._bump_parent_revisions_in_tx(conn, global_reset=True)
            else:
                self._bump_parent_revisions_in_tx(conn, [norm_scope_path])

        self._run_write(_write)

    def _clear_scope_in_tx(
        self,
        conn: sqlite3.Connection,
        backend_id: str,
        backend_fingerprint: str,
        scope: str,
        norm_scope_path: str,
        *,
        case_sensitive: bool = False,
        preserve_newer_than: float | None = None,
    ) -> None:
        if scope == "root" or not norm_scope_path:
            if preserve_newer_than is not None:
                conn.execute(
                    "DELETE FROM entries WHERE backend_id = ? AND backend_fingerprint = ? AND updated_at < ?",
                    (backend_id, backend_fingerprint, float(preserve_newer_than)),
                )
                conn.execute(
                    """
                    DELETE FROM cursors
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND (scope != 'folder' OR updated_at < ?)
                    """,
                    (backend_id, backend_fingerprint, float(preserve_newer_than)),
                )
            else:
                conn.execute(
                    "DELETE FROM entries WHERE backend_id = ? AND backend_fingerprint = ?",
                    (backend_id, backend_fingerprint),
                )
                conn.execute(
                    "DELETE FROM cursors WHERE backend_id = ? AND backend_fingerprint = ?",
                    (backend_id, backend_fingerprint),
                )
            conn.execute(
                "DELETE FROM folder_aggregates WHERE backend_id = ? AND backend_fingerprint = ?",
                (backend_id, backend_fingerprint),
            )
            return

        # Non-recursive folder scope owns only direct children of norm_scope_path;
        # never delete nested descendants that an in-progress root bootstrap may have written.
        if case_sensitive:
            conn.execute(
                """
                DELETE FROM entries
                WHERE backend_id = ? AND backend_fingerprint = ?
                  AND parent_path = ? AND rel_path != ''
                """,
                (backend_id, backend_fingerprint, norm_scope_path),
            )
        else:
            scope_key = path_compare_key(norm_scope_path)
            conn.execute(
                """
                DELETE FROM entries
                WHERE backend_id = ? AND backend_fingerprint = ?
                  AND parent_path_key = ? AND rel_path != ''
                """,
                (backend_id, backend_fingerprint, scope_key),
            )
        conn.execute(
            """
            DELETE FROM cursors
            WHERE backend_id = ? AND backend_fingerprint = ? AND scope = ? AND scope_path = ?
            """,
            (backend_id, backend_fingerprint, scope, norm_scope_path),
        )

    def has_indexed_scope(
        self,
        backend_id: str,
        backend_fingerprint: str,
        rel_dir: str = "",
        *,
        case_sensitive: bool = False,
        max_lsjson_age_seconds: float | None = None,
    ) -> tuple[bool, str, float | None]:
        """Return ``(indexed, scope_kind, synced_at)`` for one backend directory.

        Precedence:
        1. ``scope='root'`` with ``status='ready'`` (authoritative drive-wide cursor).
        2. ``scope='folder'`` with ``status='ready'`` matching ``rel_dir``.
        3. Optional ``scope='lsjson'`` within ``max_lsjson_age_seconds``.
        """
        norm_dir = _safe_clean_rel_path(rel_dir)
        now = time.time()

        def _query(conn: sqlite3.Connection) -> tuple[bool, str, float | None]:
            root_row = conn.execute(
                """
                SELECT status, synced_at FROM cursors
                WHERE backend_id = ? AND backend_fingerprint = ?
                  AND scope = 'root' AND scope_path = '' AND status = 'ready' AND has_more = 0
                """,
                (backend_id, backend_fingerprint),
            ).fetchone()
            if root_row is not None:
                return True, "root", float(root_row["synced_at"] or 0.0)

            folder_rows = conn.execute(
                """
                SELECT scope_path, synced_at FROM cursors
                WHERE backend_id = ? AND backend_fingerprint = ?
                  AND scope = 'folder' AND status = 'ready' AND has_more = 0
                """,
                (backend_id, backend_fingerprint),
            ).fetchall()
            target_key = norm_dir if case_sensitive else path_compare_key(norm_dir)
            for row in folder_rows:
                sp = str(row["scope_path"] or "")
                sp_key = sp if case_sensitive else path_compare_key(sp)
                if sp_key == target_key:
                    return True, "folder", float(row["synced_at"] or 0.0)

            if max_lsjson_age_seconds is not None:
                ls_row = conn.execute(
                    """
                    SELECT synced_at FROM cursors
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND scope = 'lsjson' AND scope_path = ? AND status = 'ready' AND has_more = 0
                    """,
                    (backend_id, backend_fingerprint, norm_dir),
                ).fetchone()
                if ls_row is not None:
                    synced_at = float(ls_row["synced_at"] or 0.0)
                    if max_lsjson_age_seconds < 0 or (now - synced_at) <= max_lsjson_age_seconds:
                        return True, "lsjson", synced_at
            return False, "", None

        return self._run_read(_query, default=(False, "", None))

    def verify_directory_exists(
        self,
        backend_id: str,
        backend_fingerprint: str,
        rel_dir: str = "",
        *,
        case_sensitive: bool = False,
    ) -> str:
        """Verify whether ``rel_dir`` exists as a directory in SQLite (``'present'``, ``'missing'``, ``'ambiguous'``)."""
        norm_dir = _safe_clean_rel_path(rel_dir)
        if not norm_dir:
            return "present"
        try:
            segs = logical_segments(norm_dir)
        except CanonicalPathError:
            return "missing"

        def _query(conn: sqlite3.Connection) -> str:
            cur_parent = ""
            for seg in segs:
                candidate = child_canonical_path(cur_parent, seg)
                rows = conn.execute(
                    """
                    SELECT rel_path, is_dir FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path = ?
                    LIMIT 2
                    """,
                    (backend_id, backend_fingerprint, candidate),
                ).fetchall()
                if not rows and not case_sensitive:
                    rows = conn.execute(
                        """
                        SELECT rel_path, is_dir FROM entries
                        WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path_key = ?
                        LIMIT 2
                        """,
                        (backend_id, backend_fingerprint, path_compare_key(candidate)),
                    ).fetchall()
                if len(rows) > 1:
                    return "ambiguous"
                if not rows or not bool(rows[0]["is_dir"]):
                    return "missing"
                cur_parent = str(rows[0]["rel_path"])
            return "present"

        return self._run_read(_query, default="missing")
    # ------------------------------------------------------------------

    def apply_changes_batch(
        self,
        backend_id: str,
        backend_fingerprint: str,
        *,
        backend_kind: str,
        scope: str,
        scope_path: str = "",
        entries: Iterable[dict[str, Any]],
        cursor: str = "",
        list_page_token: str = "",
        root_id: str = "",
        drive_id: str = "",
        has_more: bool = False,
        status: str = "ready",
        synced_at: float | None = None,
        reset: bool = False,
        preserve_newer_than: float | None = None,
    ) -> dict[str, Any]:
        """Atomically apply one ``rclone backend changes`` batch and update its cursor.

        Returns ``{"upserts": int, "deletes": int, "touched_parents": set[str]}``.
        """
        kind = (backend_kind or "").strip().lower()
        norm_scope_path = _safe_clean_rel_path(scope_path)
        entry_list = list(entries)
        now = time.time()
        effective_synced_at = float(synced_at) if synced_at is not None else (now if status == "ready" else 0.0)
        case_sensitive = kind == "drive"

        def _write(conn: sqlite3.Connection) -> dict[str, Any]:
            if reset:
                self._clear_scope_in_tx(
                    conn,
                    backend_id,
                    backend_fingerprint,
                    scope,
                    norm_scope_path,
                    case_sensitive=case_sensitive,
                    preserve_newer_than=preserve_newer_than,
                )

            effective_root_id = root_id
            if not effective_root_id and kind == "drive":
                existing_cur = conn.execute(
                    """
                    SELECT root_id FROM cursors
                    WHERE backend_id = ? AND backend_fingerprint = ? AND scope = ? AND scope_path = ?
                    """,
                    (backend_id, backend_fingerprint, scope, norm_scope_path),
                ).fetchone()
                if existing_cur is not None:
                    effective_root_id = str(existing_cur["root_id"] or "")

            touched_parents: set[str] = set()
            upserts = 0
            deletes = 0

            if kind == "drive":
                upserts, deletes, touched_parents = self._apply_drive_entries_in_tx(
                    conn,
                    backend_id,
                    backend_fingerprint,
                    entry_list,
                    root_id=effective_root_id,
                    now=now,
                )
            else:
                upserts, deletes, touched_parents = self._apply_dropbox_entries_in_tx(
                    conn,
                    backend_id,
                    backend_fingerprint,
                    entry_list,
                    scope_path=norm_scope_path,
                    now=now,
                )

            conn.execute(
                """
                INSERT INTO cursors (
                    backend_id, backend_fingerprint, scope, scope_path,
                    cursor, list_page_token, root_id, drive_id,
                    status, has_more, synced_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (backend_id, backend_fingerprint, scope, scope_path)
                DO UPDATE SET
                    cursor = excluded.cursor,
                    list_page_token = excluded.list_page_token,
                    root_id = CASE WHEN excluded.root_id != '' THEN excluded.root_id ELSE cursors.root_id END,
                    drive_id = CASE WHEN excluded.drive_id != '' THEN excluded.drive_id ELSE cursors.drive_id END,
                    status = excluded.status,
                    has_more = excluded.has_more,
                    synced_at = CASE WHEN excluded.synced_at > 0 THEN excluded.synced_at ELSE cursors.synced_at END,
                    updated_at = excluded.updated_at
                """,
                (
                    backend_id,
                    backend_fingerprint,
                    scope,
                    norm_scope_path,
                    cursor,
                    list_page_token,
                    effective_root_id,
                    drive_id,
                    status,
                    1 if has_more else 0,
                    effective_synced_at,
                    now,
                ),
            )
            changed = bool(reset or upserts > 0 or deletes > 0 or touched_parents)
            if changed:
                new_rev = self._bump_revision()
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('data_revision', ?)",
                    (str(new_rev),),
                )
                if reset and (scope == "root" or not norm_scope_path):
                    self._bump_parent_revisions_in_tx(conn, global_reset=True)
                elif touched_parents:
                    self._bump_parent_revisions_in_tx(conn, touched_parents)
                elif norm_scope_path:
                    self._bump_parent_revisions_in_tx(conn, [norm_scope_path])
            return {
                "upserts": upserts,
                "deletes": deletes,
                "touched_parents": touched_parents,
            }

        return self._run_write(_write, bump_revision=False)

    def _apply_dropbox_entries_in_tx(
        self,
        conn: sqlite3.Connection,
        backend_id: str,
        backend_fingerprint: str,
        entries: list[dict[str, Any]],
        *,
        scope_path: str,
        now: float,
    ) -> tuple[int, int, set[str]]:
        upserts = 0
        deletes = 0
        touched_parents: set[str] = set()
        scope_segs = logical_segments(scope_path) if scope_path else []
        for raw in entries:
            op = str(raw.get("op") or "upsert").strip().lower()
            raw_path_text = str(raw.get("path") or "").strip().strip("/")
            raw_segs = [part for part in raw_path_text.split("/") if part] if raw_path_text else []
            if not raw_segs:
                raw_name = str(raw.get("name") or "").strip()
                if raw_name and "/" not in raw_name:
                    raw_segs = [raw_name]
                else:
                    continue
            try:
                full_rel = canonical_path([*scope_segs, *raw_segs])
            except CanonicalPathError:
                continue
            rel_key = path_compare_key(full_rel)
            parent = parent_canonical_path(full_rel)
            parent_key = path_compare_key(parent)
            touched_parents.add(parent)

            if op == "delete" or bool(raw.get("trashed")):
                # Dropbox DeletedMetadata omits id/is_dir; cascade delete exact path and all descendants.
                prefix = _escape_like(rel_key + "/") + "%"
                cur = conn.execute(
                    """
                    DELETE FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND (rel_path_key = ? OR rel_path_key LIKE ? ESCAPE '\\')
                    """,
                    (backend_id, backend_fingerprint, rel_key, prefix),
                )
                deletes += max(1, cur.rowcount or 0)
                continue

            name = str(raw.get("name") or "") or raw_segs[-1]
            name_key = filename_compare_key(name)
            is_dir = 1 if bool(raw.get("is_dir")) else 0
            raw_size = raw.get("size")
            size_val: int | None
            if is_dir:
                size_val = 0
            elif raw_size is None:
                size_val = None
            else:
                size_val = int(raw_size)
            mod_time = str(raw.get("mod_time") or "")
            mod_time_ts = parse_rclone_time(mod_time) if mod_time else None
            stored_hash = _encode_hash_value(raw.get("hash"), raw.get("hashes"))
            remote_id = str(raw.get("id") or "")
            mime_type = str(raw.get("mime_type") or "")
            rev = str(raw.get("rev") or "")
            entry_key = f"path:{rel_key}"

            conn.execute(
                """
                INSERT OR REPLACE INTO entries (
                    backend_id, backend_fingerprint, entry_key,
                    remote_id, parent_id, parent_path, parent_path_key,
                    rel_path, rel_path_key, name, name_key,
                    is_dir, size, mod_time, mod_time_ts,
                    hash, mime_type, rev, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    backend_id,
                    backend_fingerprint,
                    entry_key,
                    remote_id,
                    str(raw.get("parent_id") or ""),
                    parent,
                    parent_key,
                    full_rel,
                    rel_key,
                    name,
                    name_key,
                    is_dir,
                    size_val,
                    mod_time,
                    mod_time_ts,
                    stored_hash,
                    mime_type,
                    rev,
                    now,
                ),
            )
            upserts += 1
        return upserts, deletes, touched_parents

    def _apply_drive_entries_in_tx(
        self,
        conn: sqlite3.Connection,
        backend_id: str,
        backend_fingerprint: str,
        entries: list[dict[str, Any]],
        *,
        root_id: str,
        now: float,
    ) -> tuple[int, int, set[str]]:
        upserts = 0
        deletes = 0
        touched_parents: set[str] = set()
        # Folder remote_ids whose path changed or was newly resolved (need child BFS cascade).
        folders_to_cascade: list[str] = []
        # Newly upserted entry_keys whose rel_path was empty and needs parent lookup after batch insert.
        unresolved_keys: list[str] = []

        for raw in entries:
            op = str(raw.get("op") or "upsert").strip().lower()
            remote_id = str(raw.get("id") or "").strip()
            raw_path = _canonicalize_rclone_path(str(raw.get("path") or ""))

            if op == "delete" or bool(raw.get("trashed")):
                if remote_id:
                    existing = conn.execute(
                        """
                        SELECT entry_key, parent_path, rel_path, is_dir FROM entries
                        WHERE backend_id = ? AND backend_fingerprint = ? AND remote_id = ?
                        """,
                        (backend_id, backend_fingerprint, remote_id),
                    ).fetchone()
                    if existing is not None and existing["parent_path"] is not None:
                        touched_parents.add(str(existing["parent_path"]))
                    # Cascade delete any descendants via BFS over parent_id (with cycle guard).
                    to_delete_ids: list[str] = [remote_id]
                    visited_del: set[str] = {remote_id}
                    queue_del: deque[str] = deque([remote_id])
                    while queue_del:
                        cur_id = queue_del.popleft()
                        children = conn.execute(
                            """
                            SELECT remote_id, parent_path, is_dir FROM entries
                            WHERE backend_id = ? AND backend_fingerprint = ? AND parent_id = ?
                            """,
                            (backend_id, backend_fingerprint, cur_id),
                        ).fetchall()
                        for ch in children:
                            ch_id = str(ch["remote_id"] or "")
                            if ch["parent_path"] is not None:
                                touched_parents.add(str(ch["parent_path"]))
                            if ch_id and ch_id not in visited_del:
                                visited_del.add(ch_id)
                                to_delete_ids.append(ch_id)
                                if bool(ch["is_dir"]):
                                    queue_del.append(ch_id)
                    for del_id in to_delete_ids:
                        cur = conn.execute(
                            """
                            DELETE FROM entries
                            WHERE backend_id = ? AND backend_fingerprint = ?
                              AND (entry_key = ? OR remote_id = ?)
                            """,
                            (backend_id, backend_fingerprint, f"id:{del_id}", del_id),
                        )
                        deletes += cur.rowcount or 0
                elif raw_path:
                    touched_parents.add(parent_canonical_path(raw_path))
                    prefix = _escape_like(raw_path + "/") + "%"
                    cur = conn.execute(
                        """
                        DELETE FROM entries
                        WHERE backend_id = ? AND backend_fingerprint = ?
                          AND (rel_path = ? OR rel_path LIKE ? ESCAPE '\\')
                        """,
                        (backend_id, backend_fingerprint, raw_path, prefix),
                    )
                    deletes += cur.rowcount or 0
                continue

            name = str(raw.get("name") or "") or (canonical_basename(raw_path) if raw_path else "")
            if not name and not remote_id:
                continue
            parent_id = str(raw.get("parent_id") or "").strip()
            is_dir = 1 if bool(raw.get("is_dir")) else 0
            raw_size = raw.get("size")
            if is_dir:
                size_val: int | None = 0
            elif raw_size is None:
                size_val = None
            else:
                size_val = int(raw_size)  # Preserves -1 for Google Docs / shortcuts
            mod_time = str(raw.get("mod_time") or "")
            mod_time_ts = parse_rclone_time(mod_time) if mod_time else None
            stored_hash = _encode_hash_value(raw.get("hash"), raw.get("hashes"))
            mime_type = str(raw.get("mime_type") or "")
            rev = str(raw.get("rev") or "")
            name_key = filename_compare_key(name)
            entry_key = f"id:{remote_id}" if remote_id else f"exact:{raw_path}"

            old_row = conn.execute(
                """
                SELECT parent_id, parent_path, rel_path, name, is_dir FROM entries
                WHERE backend_id = ? AND backend_fingerprint = ? AND entry_key = ?
                """,
                (backend_id, backend_fingerprint, entry_key),
            ).fetchone()
            if old_row is not None and old_row["rel_path"]:
                touched_parents.add(str(old_row["parent_path"] or ""))

            # Compute rel_path immediately if supplied or if parent_id == root_id.
            rel_path = raw_path
            parent_path = ""
            if rel_path:
                parent_path = parent_canonical_path(rel_path)
            elif parent_id and root_id and parent_id == root_id and name:
                parent_path = ""
                rel_path = child_canonical_path("", name)
            elif parent_id:
                parent_row = conn.execute(
                    """
                    SELECT rel_path FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ? AND remote_id = ? AND rel_path != ''
                    LIMIT 1
                    """,
                    (backend_id, backend_fingerprint, parent_id),
                ).fetchone()
                if parent_row is not None and name:
                    parent_path = str(parent_row["rel_path"])
                    rel_path = child_canonical_path(parent_path, name)

            rel_key = path_compare_key(rel_path) if rel_path else ""
            parent_key = path_compare_key(parent_path) if parent_path else ""

            if remote_id and rel_path:
                # Reconcile any synthetic post-sync placeholder (empty remote_id)
                # inserted by patch_entry before the provider delta assigned an ID.
                self._delete_synthetic_placeholder_in_tx(
                    conn,
                    backend_id,
                    backend_fingerprint,
                    rel_path,
                    is_dir=is_dir,
                )

            conn.execute(
                """
                INSERT OR REPLACE INTO entries (
                    backend_id, backend_fingerprint, entry_key,
                    remote_id, parent_id, parent_path, parent_path_key,
                    rel_path, rel_path_key, name, name_key,
                    is_dir, size, mod_time, mod_time_ts,
                    hash, mime_type, rev, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    backend_id,
                    backend_fingerprint,
                    entry_key,
                    remote_id,
                    parent_id,
                    parent_path,
                    parent_key,
                    rel_path,
                    rel_key,
                    name,
                    name_key,
                    is_dir,
                    size_val,
                    mod_time,
                    mod_time_ts,
                    stored_hash,
                    mime_type,
                    rev,
                    now,
                ),
            )
            upserts += 1
            if rel_path:
                touched_parents.add(parent_path)
            else:
                unresolved_keys.append(entry_key)

            if is_dir and remote_id:
                old_rel = str(old_row["rel_path"] or "") if old_row is not None else ""
                old_pid = str(old_row["parent_id"] or "") if old_row is not None else ""
                old_name = str(old_row["name"] or "") if old_row is not None else ""
                if rel_path != old_rel or parent_id != old_pid or name != old_name:
                    folders_to_cascade.append(remote_id)

        # Resolve any items whose parent folder arrived later in the same batch (or earlier).
        if unresolved_keys or folders_to_cascade:
            self._resolve_drive_paths_in_tx(
                conn,
                backend_id,
                backend_fingerprint,
                root_id=root_id,
                seed_folder_ids=folders_to_cascade,
                unresolved_keys=unresolved_keys,
                touched_parents=touched_parents,
            )

        return upserts, deletes, touched_parents

    @staticmethod
    def _delete_synthetic_placeholder_in_tx(
        conn: sqlite3.Connection,
        backend_id: str,
        backend_fingerprint: str,
        rel_path: str,
        *,
        is_dir: int,
    ) -> None:
        conn.execute(
            """
            DELETE FROM entries
            WHERE backend_id = ? AND backend_fingerprint = ?
              AND entry_key = ? AND remote_id = '' AND is_dir = ?
            """,
            (backend_id, backend_fingerprint, f"exact:{rel_path}", is_dir),
        )

    def _resolve_drive_paths_in_tx(
        self,
        conn: sqlite3.Connection,
        backend_id: str,
        backend_fingerprint: str,
        *,
        root_id: str,
        seed_folder_ids: list[str],
        unresolved_keys: list[str],
        touched_parents: set[str],
    ) -> None:
        """Iteratively resolve Drive ``parent_id -> parent_path`` and cascade folder moves/renames."""
        # 1. Try resolving newly inserted entries with empty rel_path via parent chains.
        cascade_queue: deque[str] = deque()
        queued_folders: set[str] = set()
        for fid in seed_folder_ids:
            if fid and fid not in queued_folders:
                queued_folders.add(fid)
                cascade_queue.append(fid)

        # Build fast lookup helper for unresolved parents (handles multi-level out-of-order batches).
        if unresolved_keys:
            pending = set(unresolved_keys)
            # Bounded passes over still-unresolved keys in case depth > 1 within one batch.
            for _ in range(64):
                if not pending:
                    break
                progressed = False
                for key in list(pending):
                    row = conn.execute(
                        """
                        SELECT entry_key, remote_id, parent_id, name, is_dir, rel_path FROM entries
                        WHERE backend_id = ? AND backend_fingerprint = ? AND entry_key = ?
                        """,
                        (backend_id, backend_fingerprint, key),
                    ).fetchone()
                    if row is None or row["rel_path"]:
                        pending.discard(key)
                        continue
                    pid = str(row["parent_id"] or "")
                    name = str(row["name"] or "")
                    if not pid or not name:
                        pending.discard(key)
                        continue
                    new_parent: str | None = None
                    if root_id and pid == root_id:
                        new_parent = ""
                    else:
                        prow = conn.execute(
                            """
                            SELECT rel_path FROM entries
                            WHERE backend_id = ? AND backend_fingerprint = ? AND remote_id = ? AND rel_path != ''
                            LIMIT 1
                            """,
                            (backend_id, backend_fingerprint, pid),
                        ).fetchone()
                        if prow is not None:
                            new_parent = str(prow["rel_path"])
                    if new_parent is not None:
                        new_rel = child_canonical_path(new_parent, name) if new_parent else child_canonical_path("", name)
                        if row["remote_id"]:
                            self._delete_synthetic_placeholder_in_tx(
                                conn,
                                backend_id,
                                backend_fingerprint,
                                new_rel,
                                is_dir=int(row["is_dir"]),
                            )
                        conn.execute(
                            """
                            UPDATE entries
                            SET parent_path = ?, parent_path_key = ?, rel_path = ?, rel_path_key = ?
                            WHERE backend_id = ? AND backend_fingerprint = ? AND entry_key = ?
                            """,
                            (
                                new_parent,
                                path_compare_key(new_parent),
                                new_rel,
                                path_compare_key(new_rel),
                                backend_id,
                                backend_fingerprint,
                                key,
                            ),
                        )
                        touched_parents.add(new_parent)
                        pending.discard(key)
                        progressed = True
                        if bool(row["is_dir"]) and row["remote_id"]:
                            fid = str(row["remote_id"])
                            if fid not in queued_folders:
                                queued_folders.add(fid)
                                cascade_queue.append(fid)
                if not progressed:
                    break

        # 2. BFS downward from every folder whose path changed or was newly resolved.
        visited: set[str] = set()
        while cascade_queue:
            folder_id = cascade_queue.popleft()
            if not folder_id or folder_id in visited:
                continue
            visited.add(folder_id)
            frow = conn.execute(
                """
                SELECT rel_path FROM entries
                WHERE backend_id = ? AND backend_fingerprint = ? AND remote_id = ?
                LIMIT 1
                """,
                (backend_id, backend_fingerprint, folder_id),
            ).fetchone()
            folder_rel = str(frow["rel_path"] or "") if frow is not None else ""
            children = conn.execute(
                """
                SELECT entry_key, remote_id, name, is_dir, parent_path, rel_path FROM entries
                WHERE backend_id = ? AND backend_fingerprint = ? AND parent_id = ?
                """,
                (backend_id, backend_fingerprint, folder_id),
            ).fetchall()
            for ch in children:
                ch_key = str(ch["entry_key"])
                ch_name = str(ch["name"] or "")
                old_ch_parent = str(ch["parent_path"] or "")
                old_ch_rel = str(ch["rel_path"] or "")
                if folder_rel and ch_name:
                    new_parent = folder_rel
                    new_rel = child_canonical_path(folder_rel, ch_name)
                else:
                    # Parent folder became detached/orphaned -> clear descendant paths too.
                    new_parent = ""
                    new_rel = ""
                if new_rel != old_ch_rel or new_parent != old_ch_parent:
                    conn.execute(
                        """
                        UPDATE entries
                        SET parent_path = ?, parent_path_key = ?, rel_path = ?, rel_path_key = ?
                        WHERE backend_id = ? AND backend_fingerprint = ? AND entry_key = ?
                        """,
                        (
                            new_parent,
                            path_compare_key(new_parent),
                            new_rel,
                            path_compare_key(new_rel),
                            backend_id,
                            backend_fingerprint,
                            ch_key,
                        ),
                    )
                    if old_ch_rel:
                        touched_parents.add(old_ch_parent)
                    if new_rel:
                        touched_parents.add(new_parent)
                    if bool(ch["is_dir"]) and ch["remote_id"]:
                        ch_id = str(ch["remote_id"])
                        if ch_id not in visited:
                            cascade_queue.append(ch_id)

    def replace_directory_entries(
        self,
        backend_id: str,
        backend_fingerprint: str,
        parent_path: str,
        items: list[dict[str, Any]],
        *,
        case_sensitive: bool = False,
        backend_kind: str = "",
        synced_at: float | None = None,
    ) -> None:
        """Mirror a direct ``lsjson`` listing into SQLite for one parent directory."""
        norm_parent = _safe_clean_rel_path(parent_path)
        parent_key = path_compare_key(norm_parent)
        kind = (backend_kind or "").strip().lower()
        now = float(synced_at) if synced_at is not None else time.time()

        def _write(conn: sqlite3.Connection) -> None:
            # Never clobber rows owned by an authoritative ready cursor (root or matching folder).
            auth_root = conn.execute(
                """
                SELECT 1 FROM cursors
                WHERE backend_id = ? AND backend_fingerprint = ?
                  AND scope = 'root' AND scope_path = '' AND status = 'ready'
                LIMIT 1
                """,
                (backend_id, backend_fingerprint),
            ).fetchone()
            if auth_root is not None:
                return
            auth_folder = conn.execute(
                """
                SELECT 1 FROM cursors
                WHERE backend_id = ? AND backend_fingerprint = ?
                  AND scope = 'folder' AND scope_path = ? AND status = 'ready'
                LIMIT 1
                """,
                (backend_id, backend_fingerprint, norm_parent),
            ).fetchone()
            if auth_folder is not None:
                return
            if case_sensitive:
                conn.execute(
                    """
                    DELETE FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND parent_path = ? AND rel_path != ''
                    """,
                    (backend_id, backend_fingerprint, norm_parent),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND parent_path_key = ? AND rel_path != ''
                    """,
                    (backend_id, backend_fingerprint, parent_key),
                )

            # Resolve parent_id if Drive parent folder is already indexed.
            parent_remote_id = ""
            if kind == "drive" and norm_parent:
                prow = conn.execute(
                    """
                    SELECT remote_id FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path = ? AND is_dir = 1
                    LIMIT 1
                    """,
                    (backend_id, backend_fingerprint, norm_parent),
                ).fetchone()
                if prow is not None:
                    parent_remote_id = str(prow["remote_id"] or "")

            rows_to_insert: list[tuple[Any, ...]] = []
            seen_keys: set[str] = set()
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                name = str(item.get("Name") or item.get("Path") or "")
                if not name or "/" in name or "\\" in name:
                    continue
                rel_path = child_canonical_path(norm_parent, name)
                rel_key = path_compare_key(rel_path)
                name_key = filename_compare_key(name)
                is_dir = 1 if bool(item.get("IsDir")) else 0
                raw_size = item.get("Size")
                if is_dir:
                    size_val: int | None = 0
                elif raw_size is None:
                    size_val = None
                else:
                    try:
                        size_val = int(raw_size)
                    except (TypeError, ValueError):
                        size_val = None
                mod_time = str(item.get("ModTime") or "")
                mod_time_ts = parse_rclone_time(mod_time) if mod_time else None
                remote_id = str(item.get("ID") or "")
                mime_type = str(item.get("MimeType") or "")
                stored_hash = _encode_hash_value(item.get("Hash"), item.get("Hashes"))
                entry_key = _entry_key_for_item(
                    rel_path=rel_path,
                    rel_path_key=rel_key,
                    remote_id=remote_id,
                    backend_kind=kind,
                    case_sensitive=case_sensitive,
                )
                if entry_key in seen_keys:
                    # Preserve synthetic duplicate entries even when remote_id is absent in test fixtures.
                    entry_key = f"{entry_key}#{idx}"
                seen_keys.add(entry_key)
                rows_to_insert.append((
                    backend_id,
                    backend_fingerprint,
                    entry_key,
                    remote_id,
                    parent_remote_id,
                    norm_parent,
                    parent_key,
                    rel_path,
                    rel_key,
                    name,
                    name_key,
                    is_dir,
                    size_val,
                    mod_time,
                    mod_time_ts,
                    stored_hash,
                    mime_type,
                    "",
                    now,
                ))

            if rows_to_insert:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO entries (
                        backend_id, backend_fingerprint, entry_key,
                        remote_id, parent_id, parent_path, parent_path_key,
                        rel_path, rel_path_key, name, name_key,
                        is_dir, size, mod_time, mod_time_ts,
                        hash, mime_type, rev, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_insert,
                )

            conn.execute(
                """
                INSERT INTO cursors (
                    backend_id, backend_fingerprint, scope, scope_path,
                    cursor, list_page_token, root_id, drive_id,
                    status, has_more, synced_at, updated_at
                ) VALUES (?, ?, 'lsjson', ?, '', '', '', '', 'ready', 0, ?, ?)
                ON CONFLICT (backend_id, backend_fingerprint, scope, scope_path)
                DO UPDATE SET
                    status = 'ready',
                    synced_at = excluded.synced_at,
                    updated_at = excluded.updated_at
                """,
                (backend_id, backend_fingerprint, norm_parent, now, now),
            )
            self._bump_parent_revisions_in_tx(conn, [norm_parent])

        self._run_write(_write)

    def patch_entry(
        self,
        backend_id: str,
        backend_fingerprint: str,
        rel_path: str,
        item: dict[str, Any],
        *,
        case_sensitive: bool = False,
        backend_kind: str = "",
    ) -> None:
        """Upsert a single file or folder row without invalidating sibling entries."""
        norm_rel = _safe_clean_rel_path(rel_path)
        if not norm_rel:
            return
        parent = parent_canonical_path(norm_rel)
        parent_key = path_compare_key(parent)
        rel_key = path_compare_key(norm_rel)
        name = str(item.get("Name") or item.get("name") or "") or canonical_basename(norm_rel)
        name_key = filename_compare_key(name)
        is_dir = 1 if bool(item.get("IsDir", item.get("is_dir", False))) else 0
        raw_size = item.get("Size", item.get("size"))
        if is_dir:
            size_val: int | None = 0
        elif raw_size is None:
            size_val = None
        else:
            size_val = int(raw_size)
        mod_time = str(item.get("ModTime", item.get("mod_time")) or "")
        mod_time_ts = parse_rclone_time(mod_time) if mod_time else None
        remote_id = str(item.get("ID", item.get("id")) or "")
        mime_type = str(item.get("MimeType", item.get("mime_type")) or "")
        stored_hash = _encode_hash_value(item.get("Hash", item.get("hash")), item.get("Hashes", item.get("hashes")))
        kind = (backend_kind or "").strip().lower()
        now = time.time()

        def _write(conn: sqlite3.Connection) -> None:
            effective_id = remote_id
            effective_parent_id = str(item.get("parent_id") or "")
            if kind == "drive" and not effective_id:
                existing = conn.execute(
                    """
                    SELECT entry_key, remote_id, parent_id FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path = ?
                    LIMIT 1
                    """,
                    (backend_id, backend_fingerprint, norm_rel),
                ).fetchone()
                if existing is not None:
                    effective_id = str(existing["remote_id"] or "")
                    if not effective_parent_id:
                        effective_parent_id = str(existing["parent_id"] or "")
            if kind == "drive" and not effective_parent_id:
                if not parent:
                    cur_row = conn.execute(
                        """
                        SELECT root_id FROM cursors
                        WHERE backend_id = ? AND backend_fingerprint = ? AND scope = 'root' AND scope_path = ''
                        LIMIT 1
                        """,
                        (backend_id, backend_fingerprint),
                    ).fetchone()
                    if cur_row is not None:
                        effective_parent_id = str(cur_row["root_id"] or "")
                else:
                    prow = conn.execute(
                        """
                        SELECT remote_id FROM entries
                        WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path = ? AND is_dir = 1
                        LIMIT 1
                        """,
                        (backend_id, backend_fingerprint, parent),
                    ).fetchone()
                    if prow is not None:
                        effective_parent_id = str(prow["remote_id"] or "")
            entry_key = _entry_key_for_item(
                rel_path=norm_rel,
                rel_path_key=rel_key,
                remote_id=effective_id,
                backend_kind=kind,
                case_sensitive=case_sensitive,
            )
            if effective_id and entry_key == f"id:{effective_id}":
                self._delete_synthetic_placeholder_in_tx(
                    conn,
                    backend_id,
                    backend_fingerprint,
                    norm_rel,
                    is_dir=is_dir,
                )
            conn.execute(
                """
                INSERT INTO entries (
                    backend_id, backend_fingerprint, entry_key,
                    remote_id, parent_id, parent_path, parent_path_key,
                    rel_path, rel_path_key, name, name_key,
                    is_dir, size, mod_time, mod_time_ts,
                    hash, mime_type, rev, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (backend_id, backend_fingerprint, entry_key)
                DO UPDATE SET
                    remote_id = CASE WHEN excluded.remote_id != '' THEN excluded.remote_id ELSE entries.remote_id END,
                    parent_id = CASE WHEN excluded.parent_id != '' THEN excluded.parent_id ELSE entries.parent_id END,
                    parent_path = excluded.parent_path,
                    parent_path_key = excluded.parent_path_key,
                    rel_path = excluded.rel_path,
                    rel_path_key = excluded.rel_path_key,
                    name = excluded.name,
                    name_key = excluded.name_key,
                    is_dir = excluded.is_dir,
                    size = CASE WHEN excluded.size IS NOT NULL THEN excluded.size ELSE entries.size END,
                    mod_time = CASE WHEN excluded.mod_time != '' THEN excluded.mod_time ELSE entries.mod_time END,
                    mod_time_ts = CASE WHEN excluded.mod_time_ts IS NOT NULL THEN excluded.mod_time_ts ELSE entries.mod_time_ts END,
                    hash = CASE
                        WHEN excluded.hash != '' THEN excluded.hash
                        WHEN excluded.size IS NOT NULL AND entries.size IS NOT NULL AND excluded.size != entries.size THEN ''
                        ELSE entries.hash
                    END,
                    mime_type = CASE WHEN excluded.mime_type != '' THEN excluded.mime_type ELSE entries.mime_type END,
                    rev = CASE WHEN excluded.rev != '' THEN excluded.rev ELSE entries.rev END,
                    updated_at = excluded.updated_at
                """,
                (
                    backend_id,
                    backend_fingerprint,
                    entry_key,
                    effective_id,
                    effective_parent_id,
                    parent,
                    parent_key,
                    norm_rel,
                    rel_key,
                    name,
                    name_key,
                    is_dir,
                    size_val,
                    mod_time,
                    mod_time_ts,
                    stored_hash,
                    mime_type,
                    str(item.get("rev") or ""),
                    now,
                ),
            )
            self._bump_parent_revisions_in_tx(conn, [parent])

        self._run_write(_write)

    def delete_entry(
        self,
        backend_id: str,
        backend_fingerprint: str,
        rel_path: str,
        *,
        case_sensitive: bool = False,
        remote_id: str = "",
    ) -> int:
        norm_rel = _safe_clean_rel_path(rel_path)

        def _write(conn: sqlite3.Connection) -> int:
            deleted_count = 0
            if remote_id:
                cur = conn.execute(
                    """
                    DELETE FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND (entry_key = ? OR remote_id = ?)
                    """,
                    (backend_id, backend_fingerprint, f"id:{remote_id}", remote_id),
                )
                deleted_count = cur.rowcount or 0
            elif not norm_rel:
                return 0
            elif case_sensitive:
                prefix = _escape_like(norm_rel + "/") + "%"
                cur = conn.execute(
                    """
                    DELETE FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND (rel_path = ? OR rel_path LIKE ? ESCAPE '\\')
                    """,
                    (backend_id, backend_fingerprint, norm_rel, prefix),
                )
                deleted_count = cur.rowcount or 0
            else:
                rel_key = path_compare_key(norm_rel)
                prefix = _escape_like(rel_key + "/") + "%"
                cur = conn.execute(
                    """
                    DELETE FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND (rel_path_key = ? OR rel_path_key LIKE ? ESCAPE '\\')
                    """,
                    (backend_id, backend_fingerprint, rel_key, prefix),
                )
                deleted_count = cur.rowcount or 0
            if deleted_count:
                if norm_rel:
                    if deleted_count > 1:
                        self._bump_parent_revisions_in_tx(conn, global_reset=True)
                    else:
                        self._bump_parent_revisions_in_tx(conn, [parent_canonical_path(norm_rel)])
                else:
                    self._bump_parent_revisions_in_tx(conn, global_reset=True)
            return deleted_count

        return self._run_write(_write)

    # ------------------------------------------------------------------
    # Fast indexed queries (list, O(1) lookup, search)
    # ------------------------------------------------------------------

    def list_children(
        self,
        backend_id: str,
        backend_fingerprint: str,
        parent_path: str = "",
        *,
        case_sensitive: bool = False,
        backend_kind: str = "",
        ordered: bool = True,
    ) -> list[dict[str, Any]]:
        """Return direct child items in ``lsjson`` shape from SQLite."""
        norm_parent = _safe_clean_rel_path(parent_path)
        parent_key = path_compare_key(norm_parent)
        order_sql = " ORDER BY is_dir DESC, name_key ASC, name ASC" if ordered else ""

        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if case_sensitive:
                rows = conn.execute(
                    f"""
                    SELECT * FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND parent_path = ? AND rel_path != ''{order_sql}
                    """,
                    (backend_id, backend_fingerprint, norm_parent),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT * FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND parent_path_key = ? AND rel_path != ''{order_sql}
                    """,
                    (backend_id, backend_fingerprint, parent_key),
                ).fetchall()
            return [_row_to_lsjson_item(r, backend_kind=backend_kind) for r in rows]

        return self._run_read(_query, default=[])

    def count_children(
        self,
        backend_id: str,
        backend_fingerprint: str,
        parent_path: str = "",
        *,
        case_sensitive: bool = False,
    ) -> int:
        """Return direct child count for one directory via covering index."""
        norm_parent = _safe_clean_rel_path(parent_path)
        parent_key = path_compare_key(norm_parent)

        def _query(conn: sqlite3.Connection) -> int:
            if case_sensitive:
                row = conn.execute(
                    """
                    SELECT COUNT(*) FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND parent_path = ? AND rel_path != ''
                    """,
                    (backend_id, backend_fingerprint, norm_parent),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND parent_path_key = ? AND rel_path != ''
                    """,
                    (backend_id, backend_fingerprint, parent_key),
                ).fetchone()
            return int(row[0]) if row is not None else 0

        return int(self._run_read(_query, default=0) or 0)

    def lookup_entry(
        self,
        backend_id: str,
        backend_fingerprint: str,
        rel_path: str,
        *,
        case_sensitive: bool = False,
        backend_kind: str = "",
    ) -> tuple[str, dict[str, Any] | None]:
        """O(1) single-path lookup returning ``(status, lsjson_item | None)``.

        Status is ``'ok'``, ``'missing'``, or ``'ambiguous'`` (when multiple
        entries match, e.g. duplicate Google Drive names in the same folder).
        """
        norm_rel = _safe_clean_rel_path(rel_path)
        if not norm_rel:
            return "missing", None

        def _query(conn: sqlite3.Connection) -> tuple[str, dict[str, Any] | None]:
            if case_sensitive:
                exact_rows = conn.execute(
                    """
                    SELECT * FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path = ?
                    LIMIT 2
                    """,
                    (backend_id, backend_fingerprint, norm_rel),
                ).fetchall()
                if len(exact_rows) > 1:
                    return "ambiguous", None
                if len(exact_rows) == 1:
                    return "ok", _row_to_lsjson_item(exact_rows[0], backend_kind=backend_kind)
                return "missing", None

            # Case-insensitive: exact match first, then casefold key match.
            exact_rows = conn.execute(
                """
                SELECT * FROM entries
                WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path = ?
                LIMIT 2
                """,
                (backend_id, backend_fingerprint, norm_rel),
            ).fetchall()
            if len(exact_rows) > 1:
                return "ambiguous", None
            if len(exact_rows) == 1:
                return "ok", _row_to_lsjson_item(exact_rows[0], backend_kind=backend_kind)

            rel_key = path_compare_key(norm_rel)
            key_rows = conn.execute(
                """
                SELECT * FROM entries
                WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path_key = ?
                LIMIT 2
                """,
                (backend_id, backend_fingerprint, rel_key),
            ).fetchall()
            if len(key_rows) > 1:
                return "ambiguous", None
            if len(key_rows) == 1:
                return "ok", _row_to_lsjson_item(key_rows[0], backend_kind=backend_kind)
            return "missing", None

        return self._run_read(_query, default=("missing", None))

    def lookup_by_remote_id(
        self,
        backend_id: str,
        backend_fingerprint: str,
        remote_id: str,
        *,
        backend_kind: str = "",
    ) -> dict[str, Any] | None:
        clean_id = (remote_id or "").strip()
        if not clean_id:
            return None

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT * FROM entries
                WHERE backend_id = ? AND backend_fingerprint = ? AND remote_id = ?
                LIMIT 1
                """,
                (backend_id, backend_fingerprint, clean_id),
            ).fetchone()
            return _row_to_lsjson_item(row, backend_kind=backend_kind) if row is not None else None

        return self._run_read(_query)

    def count_entries(
        self,
        backend_id: str,
        backend_fingerprint: str,
        *,
        parent_path: str | None = None,
        case_sensitive: bool = False,
    ) -> int:
        def _query(conn: sqlite3.Connection) -> int:
            if parent_path is None:
                row = conn.execute(
                    """
                    SELECT COUNT(*) FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path != ''
                    """,
                    (backend_id, backend_fingerprint),
                ).fetchone()
            elif case_sensitive:
                row = conn.execute(
                    """
                    SELECT COUNT(*) FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND parent_path = ? AND rel_path != ''
                    """,
                    (backend_id, backend_fingerprint, _safe_clean_rel_path(parent_path)),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) FROM entries
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND parent_path_key = ? AND rel_path != ''
                    """,
                    (backend_id, backend_fingerprint, path_compare_key(_safe_clean_rel_path(parent_path))),
                ).fetchone()
            return int(row[0]) if row is not None else 0

        return self._run_read(_query, default=0)

    def search_entries(
        self,
        backend_id: str,
        backend_fingerprint: str,
        root_rel_path: str,
        query_tokens: list[str],
        *,
        recursive: bool = True,
        case_sensitive: bool = False,
        backend_kind: str = "",
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Search indexed SQLite entries under ``root_rel_path``.

        Returns ``(matched_items, scanned_count)``. Each returned item includes
        ``_rel_path`` and ``_parent_path`` in addition to standard ``lsjson`` keys.
        """
        norm_root = _safe_clean_rel_path(root_rel_path)
        root_key = path_compare_key(norm_root)
        tokens = [t for t in query_tokens if t]

        def _query(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], int]:
            params: list[Any] = [backend_id, backend_fingerprint]
            where_clauses = ["backend_id = ?", "backend_fingerprint = ?", "rel_path != ''"]

            if not recursive:
                if case_sensitive:
                    where_clauses.append("parent_path = ?")
                    params.append(norm_root)
                else:
                    where_clauses.append("parent_path_key = ?")
                    params.append(root_key)
            elif norm_root:
                if case_sensitive:
                    where_clauses.append("rel_path LIKE ? ESCAPE '\\'")
                    params.append(_escape_like(norm_root + "/") + "%")
                else:
                    where_clauses.append("rel_path_key LIKE ? ESCAPE '\\'")
                    params.append(_escape_like(root_key + "/") + "%")

            # Push down simple single-substring token filters into SQL LIKE on rel_path_key
            # (search_service normalizes separators to spaces, so individual alphanumeric tokens
            # always appear as substrings of rel_path_key).
            for tok in tokens:
                where_clauses.append("rel_path_key LIKE ? ESCAPE '\\'")
                params.append("%" + _escape_like(tok) + "%")

            sql = (
                "SELECT * FROM entries WHERE "
                + " AND ".join(where_clauses)
                + " ORDER BY is_dir DESC, rel_path_key ASC"
            )
            if limit is not None and limit > 0:
                sql += f" LIMIT {int(limit)}"

            rows = conn.execute(sql, params).fetchall()
            results: list[dict[str, Any]] = []
            for r in rows:
                name = str(r["name"] or "")
                if not name or is_ignored_name(name):
                    continue
                item = _row_to_lsjson_item(r, backend_kind=backend_kind)
                item["_parent_path"] = str(r["parent_path"] or "")
                item["_rel_path"] = str(r["rel_path"] or "")
                results.append(item)
            return results, len(rows)

        return self._run_read(_query, default=([], 0))

    # ------------------------------------------------------------------
    # Lightweight folder aggregates (replaces 21 MB FolderInfo JSON bloat)
    # ------------------------------------------------------------------

    def save_folder_aggregate(
        self,
        backend_id: str,
        backend_fingerprint: str,
        rel_path: str,
        record: dict[str, Any],
    ) -> None:
        norm_rel = _safe_clean_rel_path(rel_path)
        local_root = str(record.get("local_root") or "")
        file_statuses = record.get("file_statuses")
        direct_folders = record.get("direct_folders")
        file_statuses_json = json.dumps(file_statuses if isinstance(file_statuses, dict) else {}, separators=(",", ":"))
        direct_folders_json = json.dumps(direct_folders if isinstance(direct_folders, list) else [], separators=(",", ":"))

        def _write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT OR REPLACE INTO folder_aggregates (
                    backend_id, backend_fingerprint, rel_path, local_root,
                    schema_version, presence, last_error,
                    size, file_count, newest_mtime, subtree_digest,
                    has_internal_ambiguity, has_compat_names,
                    diff_status, diff_complete, first_diff_path,
                    file_statuses_json, direct_folders_json,
                    complete, cached_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    backend_id,
                    backend_fingerprint,
                    norm_rel,
                    local_root,
                    int(record.get("schema_version") or 0),
                    str(record.get("presence") or "present"),
                    record.get("last_error"),
                    int(record.get("size") or 0),
                    int(record.get("file_count") or 0),
                    record.get("newest_mtime"),
                    record.get("subtree_digest"),
                    1 if record.get("has_internal_ambiguity") else 0,
                    1 if record.get("has_compat_names") else 0,
                    str(record.get("diff_status") or "unavailable"),
                    1 if record.get("diff_complete") else 0,
                    record.get("first_diff_path"),
                    file_statuses_json,
                    direct_folders_json,
                    1 if record.get("complete") else 0,
                    float(record.get("cached_at") or 0.0),
                ),
            )

        self._run_write(_write, bump_revision=False)

    def get_folder_aggregate(
        self,
        backend_id: str,
        backend_fingerprint: str,
        rel_path: str,
        *,
        local_root: str | None = None,
        remote_path: str = "",
    ) -> dict[str, Any] | None:
        norm_rel = _safe_clean_rel_path(rel_path)
        local_root_str = str(local_root or "")

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT * FROM folder_aggregates
                WHERE backend_id = ? AND backend_fingerprint = ?
                  AND rel_path = ? AND local_root = ?
                """,
                (backend_id, backend_fingerprint, norm_rel, local_root_str),
            ).fetchone()
            if row is None:
                return None
            try:
                file_statuses = json.loads(row["file_statuses_json"] or "{}")
            except ValueError:
                file_statuses = {}
            try:
                direct_folders = json.loads(row["direct_folders_json"] or "[]")
            except ValueError:
                direct_folders = []
            return {
                "schema_version": int(row["schema_version"]),
                "lightweight": True,
                "backend_id": backend_id,
                "backend_fingerprint": backend_fingerprint,
                "rel_path": norm_rel,
                "remote_path": remote_path,
                "local_root": local_root if local_root is not None else None,
                "presence": str(row["presence"]),
                "last_error": row["last_error"],
                "size": int(row["size"]),
                "file_count": int(row["file_count"]),
                "newest_mtime": row["newest_mtime"],
                "subtree_digest": row["subtree_digest"],
                "has_internal_ambiguity": bool(row["has_internal_ambiguity"]),
                "has_compat_names": bool(row["has_compat_names"]),
                "diff_status": str(row["diff_status"]),
                "diff_complete": bool(row["diff_complete"]),
                "first_diff_path": row["first_diff_path"],
                "file_statuses": file_statuses if isinstance(file_statuses, dict) else {},
                "direct_folders": direct_folders if isinstance(direct_folders, list) else [],
                "complete": bool(row["complete"]),
                "cached_at": float(row["cached_at"]),
            }

        return self._run_read(_query)

    def invalidate_folder_aggregate(
        self,
        backend_id: str,
        backend_fingerprint: str,
        rel_path: str,
    ) -> None:
        norm_rel = _safe_clean_rel_path(rel_path)

        def _write(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                DELETE FROM folder_aggregates
                WHERE backend_id = ? AND backend_fingerprint = ? AND rel_path = ?
                """,
                (backend_id, backend_fingerprint, norm_rel),
            )

        self._run_write(_write, bump_revision=False)

    def invalidate_folder_aggregates_tree(
        self,
        backend_id: str,
        backend_fingerprint: str,
        rel_path: str = "",
    ) -> None:
        norm_rel = _safe_clean_rel_path(rel_path)

        def _write(conn: sqlite3.Connection) -> None:
            if not norm_rel:
                conn.execute(
                    "DELETE FROM folder_aggregates WHERE backend_id = ? AND backend_fingerprint = ?",
                    (backend_id, backend_fingerprint),
                )
            else:
                prefix = _escape_like(norm_rel + "/") + "%"
                conn.execute(
                    """
                    DELETE FROM folder_aggregates
                    WHERE backend_id = ? AND backend_fingerprint = ?
                      AND (rel_path = ? OR rel_path LIKE ? ESCAPE '\\')
                    """,
                    (backend_id, backend_fingerprint, norm_rel, prefix),
                )

        self._run_write(_write, bump_revision=False)

    # ------------------------------------------------------------------
    # Materialized windowed browse views (Step 3 — huge folders > 5,000 rows)
    # ------------------------------------------------------------------

    MAX_MATERIALIZED_WINDOW_VIEWS = 6

    def list_window_views_for_path(self, rel_path: str) -> list[dict[str, Any]]:
        """Return all currently materialized window views for one folder."""
        norm_rel = _safe_clean_rel_path(rel_path)

        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                """
                SELECT view_key, rel_path, active_backend_id, active_only,
                       source_sig, window_revision, total_count, folder_count, file_count,
                       remote_folder_count, type_options_json, snapshot_meta_json,
                       created_at, last_accessed_at
                FROM browse_window_views
                WHERE rel_path = ?
                """,
                (norm_rel,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                try:
                    snapshot_meta = json.loads(row["snapshot_meta_json"] or "{}")
                except ValueError:
                    snapshot_meta = {}
                out.append({
                    "view_key": str(row["view_key"]),
                    "rel_path": str(row["rel_path"]),
                    "active_backend_id": str(row["active_backend_id"]),
                    "active_only": bool(row["active_only"]),
                    "source_sig": str(row["source_sig"]),
                    "window_revision": str(row["window_revision"]),
                    "total_count": int(row["total_count"]),
                    "folder_count": int(row["folder_count"]),
                    "file_count": int(row["file_count"]),
                    "remote_folder_count": int(row["remote_folder_count"]),
                    "snapshot_meta": snapshot_meta if isinstance(snapshot_meta, dict) else {},
                })
            return out

        return self._run_read(_query, default=[])

    @staticmethod
    def _resync_window_fts_in_tx(conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM browse_window_fts")
        conn.execute(
            """
            INSERT INTO browse_window_fts(rowid, name_key)
            SELECT rowid, name_key FROM browse_window_rows
            """
        )

    @staticmethod
    def _delete_window_view_in_tx(conn: sqlite3.Connection, view_key: str, *, has_fts5: bool) -> None:
        if has_fts5:
            try:
                other_exists = conn.execute(
                    "SELECT 1 FROM browse_window_rows WHERE view_key != ? LIMIT 1",
                    (view_key,),
                ).fetchone()
                if other_exists is None:
                    conn.execute("DELETE FROM browse_window_fts")
                else:
                    conn.execute(
                        "DELETE FROM browse_window_fts WHERE rowid IN (SELECT rowid FROM browse_window_rows WHERE view_key = ?)",
                        (view_key,),
                    )
            except sqlite3.OperationalError:
                pass
        conn.execute("DELETE FROM browse_window_rows WHERE view_key = ?", (view_key,))
        conn.execute("DELETE FROM browse_window_views WHERE view_key = ?", (view_key,))

    _REPLICA_DEFAULTS: dict[str, Any] = {
        "is_dir": None,
        "exact_name": None,
        "size": None,
        "mtime": None,
        "provider_id": None,
        "hashes": {},
        "equality_group": None,
        "complete": False,
        "partial": False,
        "error": None,
        "reason": None,
        "cached_at": None,
        "file_count": None,
        "recursive_size": None,
    }
    _TOP_MULTI_DEFAULTS: dict[str, Any] = {
        "remote_name": None,
        "local_name": None,
        "local_path": None,
        "is_dir": False,
        "remote": False,
        "local": False,
        "ambiguous": False,
        "type_conflict": False,
        "remote_size": None,
        "local_size": None,
        "remote_mtime": None,
        "local_mtime": None,
        "cached_size": None,
        "cached_mtime": None,
        "display_size": None,
        "display_mtime": None,
    }

    @classmethod
    def _compact_window_entry(
        cls,
        entry: dict[str, Any],
        replica_labels: dict[str, list[str]] | None = None,
        replica_cached_at: dict[str, float | None] | None = None,
    ) -> dict[str, Any]:
        """Strip repeated default/derivable multi-backend boilerplate before JSON storage."""
        replicas = entry.get("replicas")
        if not isinstance(replicas, dict):
            return entry
        name = entry.get("name")
        is_dir = bool(entry.get("is_dir"))
        disp_size = entry.get("display_size")
        disp_mtime = entry.get("display_mtime")
        compact: dict[str, Any] = {"_c": 2}
        defaults_top = cls._TOP_MULTI_DEFAULTS
        defaults_rep = cls._REPLICA_DEFAULTS
        for k, v in entry.items():
            if k == "replicas":
                compact_reps: dict[str, Any] = {}
                for bid, rep in replicas.items():
                    if not isinstance(rep, dict):
                        compact_reps[bid] = rep
                        continue
                    if replica_labels is not None and bid not in replica_labels:
                        replica_labels[bid] = [str(rep.get("label") or ""), str(rep.get("short_label") or "")]
                    if replica_cached_at is not None and bid not in replica_cached_at:
                        replica_cached_at[bid] = rep.get("cached_at")
                    crep: dict[str, Any] = {}
                    state = rep.get("state")
                    is_present_like = state in {"present", "stale"}
                    for rk, rv in rep.items():
                        if rk == "backend_id" and rv == bid:
                            continue
                        if replica_labels is not None and rk == "label" and rv == replica_labels[bid][0]:
                            continue
                        if replica_labels is not None and rk == "short_label" and rv == replica_labels[bid][1]:
                            continue
                        if replica_cached_at is not None and rk == "cached_at" and rv == replica_cached_at[bid]:
                            continue
                        if is_present_like:
                            if rk == "exact_name" and rv == name:
                                continue
                            if rk == "is_dir" and rv is is_dir:
                                continue
                            if rk == "size" and rv == disp_size:
                                continue
                            if rk == "mtime" and rv == disp_mtime:
                                continue
                        if rk in defaults_rep and rv == defaults_rep[rk]:
                            continue
                        crep[rk] = rv
                    if crep == {"state": "missing", "complete": True}:
                        compact_reps[bid] = 0
                    else:
                        compact_reps[bid] = crep
                compact["replicas"] = compact_reps
            elif k == "comparison" and isinstance(v, dict):
                ccomp: dict[str, Any] = {}
                present_ids = [
                    bid for bid, rep in replicas.items()
                    if isinstance(rep, dict) and rep.get("state") in {"present", "stale"}
                ]
                missing_ids = [
                    bid for bid, rep in replicas.items()
                    if isinstance(rep, dict) and rep.get("state") == "missing"
                ]
                for ck, cv in v.items():
                    if ck == "policy" and cv == "name_type_size":
                        continue
                    if ck == "content_identity" and cv is False:
                        continue
                    if ck == "pending_backends" and cv == []:
                        continue
                    if ck == "present_backends" and cv == present_ids:
                        continue
                    if ck == "missing_backends" and cv == missing_ids:
                        continue
                    ccomp[ck] = cv
                compact["comparison"] = ccomp
            elif k == "remote_name" and entry.get("remote") and v == name:
                continue
            elif k == "remote_size" and entry.get("remote") and not is_dir and v == disp_size:
                continue
            elif k == "remote_mtime" and entry.get("remote") and v == disp_mtime:
                continue
            elif k in defaults_top and v == defaults_top[k]:
                continue
            else:
                compact[k] = v
        return compact

    @classmethod
    def _hydrate_window_entry(
        cls,
        parsed: dict[str, Any],
        replica_labels: dict[str, Any] | None = None,
        replica_cached_at: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Losslessly restore a compacted window row dict back to full BrowseSnapshot shape."""
        ver = parsed.get("_c")
        if ver not in (1, 2):
            return parsed
        out: dict[str, Any] = dict(cls._TOP_MULTI_DEFAULTS)
        labels_map = replica_labels if isinstance(replica_labels, dict) else {}
        cached_at_map = replica_cached_at if isinstance(replica_cached_at, dict) else {}
        for k, v in parsed.items():
            if k in ("_c", "replicas", "comparison"):
                continue
            out[k] = v
        name = out.get("name")
        is_dir = bool(out.get("is_dir"))
        disp_size = out.get("display_size")
        disp_mtime = out.get("display_mtime")
        if ver == 2 and out.get("remote"):
            if "remote_name" not in parsed:
                out["remote_name"] = name
            if not is_dir and "remote_size" not in parsed:
                out["remote_size"] = disp_size
            if "remote_mtime" not in parsed:
                out["remote_mtime"] = disp_mtime

        raw_reps = parsed.get("replicas")
        if isinstance(raw_reps, dict):
            full_reps: dict[str, dict[str, Any]] = {}
            for bid, crep in raw_reps.items():
                lbl_pair = labels_map.get(bid)
                rep: dict[str, Any] = {
                    "backend_id": bid,
                    "label": str(lbl_pair[0]) if isinstance(lbl_pair, list) and len(lbl_pair) >= 2 else bid,
                    "short_label": str(lbl_pair[1]) if isinstance(lbl_pair, list) and len(lbl_pair) >= 2 else bid[:1].upper(),
                    "state": "unknown",
                }
                rep.update(cls._REPLICA_DEFAULTS)
                rep["hashes"] = {}
                if ver == 2 and bid in cached_at_map:
                    rep["cached_at"] = cached_at_map[bid]
                if crep == 0:
                    rep["state"] = "missing"
                    rep["complete"] = True
                elif isinstance(crep, dict):
                    state = crep.get("state")
                    if ver == 2 and state in {"present", "stale"}:
                        rep["exact_name"] = name
                        rep["is_dir"] = is_dir
                        rep["size"] = disp_size
                        rep["mtime"] = disp_mtime
                    rep.update(crep)
                full_reps[bid] = rep
            out["replicas"] = full_reps

        raw_comp = parsed.get("comparison")
        if isinstance(raw_comp, dict):
            comp: dict[str, Any] = {
                "policy": "name_type_size",
                "content_identity": False,
                "pending_backends": [],
            }
            if ver == 2 and isinstance(out.get("replicas"), dict):
                comp["present_backends"] = [
                    bid for bid, r in out["replicas"].items()
                    if isinstance(r, dict) and r.get("state") in {"present", "stale"}
                ]
                comp["missing_backends"] = [
                    bid for bid, r in out["replicas"].items()
                    if isinstance(r, dict) and r.get("state") == "missing"
                ]
            comp.update(raw_comp)
            out["comparison"] = comp
        return out

    @classmethod
    def _extract_window_row_tuple(
        cls,
        view_key: str,
        rel_path: str,
        entry: dict[str, Any],
        *,
        cached_folder: dict[str, Any] | None = None,
        replica_labels: dict[str, list[str]] | None = None,
        replica_cached_at: dict[str, float | None] | None = None,
    ) -> tuple[Any, ...]:
        name = str(entry.get("name") or "")
        is_dir = 1 if bool(entry.get("is_dir")) else 0
        if name and "/" not in name and "\\" not in name and "%" not in name:
            child_rel = f"{rel_path}/{name}" if rel_path else name
        else:
            child_rel = child_canonical_path(rel_path, name) if name else rel_path
        row_key = f"{'folder' if is_dir else 'file'}:{child_rel}"
        name_key = name.lower() if name.isascii() else filename_compare_key(name)
        type_label = file_type(name, bool(is_dir))
        status_label = str(
            entry.get("status_label")
            or ("Both" if entry.get("remote") and entry.get("local") else "Dropbox Only" if entry.get("remote") else "Local Only")
        )
        is_multi = "replicas" in entry
        if is_multi:
            raw_size = entry.get("display_size")
            if raw_size is None and is_dir:
                raw_size = entry.get("cached_size")
            raw_date = entry.get("display_mtime")
            if raw_date is None and is_dir:
                raw_date = entry.get("cached_mtime")
            size_sort = int(raw_size or 0)
            date_sort = float(raw_date or 0)
        elif is_dir:
            size_sort = int(entry.get("cached_size") or 0)
            cached_mtime = entry.get("cached_mtime")
            if cached_mtime is not None:
                date_sort = float(cached_mtime or 0)
            else:
                date_sort = float(max(entry.get("remote_mtime") or 0, entry.get("local_mtime") or 0) or 0)
        else:
            size_sort = int(entry.get("remote_size") if entry.get("remote_size") is not None else (entry.get("local_size") or 0))
            date_sort = float(max(entry.get("remote_mtime") or 0, entry.get("local_mtime") or 0) or 0)

        stored_entry = (
            cls._compact_window_entry(
                entry,
                replica_labels=replica_labels,
                replica_cached_at=replica_cached_at,
            )
            if is_multi
            else entry
        )
        if cached_folder is not None:
            stored_entry = dict(stored_entry)
            stored_entry["_cached_folder"] = cached_folder
        row_json = json.dumps(stored_entry, separators=(",", ":"))
        return (
            view_key,
            row_key,
            is_dir,
            name,
            name_key,
            child_rel,
            type_label,
            status_label,
            size_sort,
            date_sort,
            row_json,
        )

    def get_window_view(self, view_key: str) -> dict[str, Any] | None:
        """Return metadata for a materialized browse window view, or None if absent."""
        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                """
                SELECT view_key, rel_path, active_backend_id, active_only,
                       source_sig, window_revision, total_count, folder_count, file_count,
                       remote_folder_count, type_options_json, snapshot_meta_json,
                       created_at, last_accessed_at
                FROM browse_window_views
                WHERE view_key = ?
                """,
                (view_key,),
            ).fetchone()
            if row is None:
                return None
            try:
                type_options = json.loads(row["type_options_json"] or "[]")
            except ValueError:
                type_options = []
            try:
                snapshot_meta = json.loads(row["snapshot_meta_json"] or "{}")
            except ValueError:
                snapshot_meta = {}
            return {
                "view_key": str(row["view_key"]),
                "rel_path": str(row["rel_path"]),
                "active_backend_id": str(row["active_backend_id"]),
                "active_only": bool(row["active_only"]),
                "source_sig": str(row["source_sig"]),
                "window_revision": str(row["window_revision"]),
                "total_count": int(row["total_count"]),
                "folder_count": int(row["folder_count"]),
                "file_count": int(row["file_count"]),
                "remote_folder_count": int(row["remote_folder_count"]),
                "type_options": type_options if isinstance(type_options, list) else [],
                "snapshot_meta": snapshot_meta if isinstance(snapshot_meta, dict) else {},
                "created_at": float(row["created_at"]),
                "last_accessed_at": float(row["last_accessed_at"]),
            }

        return self._run_read(_query)

    def materialize_window_view(
        self,
        view_key: str,
        *,
        rel_path: str,
        active_backend_id: str,
        active_only: bool,
        source_sig: str,
        entries: Iterable[dict[str, Any]],
        folder_cache_map: dict[str, Any] | None = None,
        remote_folder_count: int = 0,
        snapshot_meta: dict[str, Any] | None = None,
        max_views: int | None = None,
        window_revision: str | None = None,
    ) -> dict[str, Any]:
        """Materialize one huge folder view into SQLite for O(log N) windowed queries.

        Evicts oldest views beyond ``max_views`` so disk usage remains bounded.
        Does NOT bump ``data_revision`` (materialization is a derived read cache).
        """
        norm_rel = _safe_clean_rel_path(rel_path)
        fc_map = folder_cache_map or {}
        now = time.time()
        effective_revision = window_revision if window_revision else self._next_window_revision(view_key, source_sig)
        cap = max(1, int(max_views if max_views is not None else self.MAX_MATERIALIZED_WINDOW_VIEWS))

        tuples: list[tuple[Any, ...]] = []
        type_set: set[str] = set()
        replica_labels: dict[str, list[str]] = {}
        replica_cached_at: dict[str, float | None] = {}
        folder_count = 0
        file_count = 0
        for entry in entries:
            is_dir = bool(entry.get("is_dir"))
            name = str(entry.get("name") or "")
            cached_folder = fc_map.get(name) if is_dir and name in fc_map else None
            tup = self._extract_window_row_tuple(
                view_key,
                norm_rel,
                entry,
                cached_folder=cached_folder if isinstance(cached_folder, dict) else None,
                replica_labels=replica_labels,
                replica_cached_at=replica_cached_at,
            )
            tuples.append(tup)
            if tup[2]:
                folder_count += 1
            else:
                file_count += 1
            if tup[6]:
                type_set.add(str(tup[6]))

        total_count = folder_count + file_count
        type_options = sorted(type_set)
        type_options_json = json.dumps(type_options, separators=(",", ":"))
        snapshot_meta_dict = dict(snapshot_meta) if isinstance(snapshot_meta, dict) else {}
        if replica_labels:
            snapshot_meta_dict["_replica_labels"] = replica_labels
        if replica_cached_at:
            snapshot_meta_dict["_replica_cached_at"] = replica_cached_at
        snapshot_meta_json = json.dumps(snapshot_meta_dict, separators=(",", ":"))

        def _write(conn: sqlite3.Connection) -> None:
            self._delete_window_view_in_tx(conn, view_key, has_fts5=self._has_fts5)
            if tuples:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO browse_window_rows (
                        view_key, row_key, is_dir, name, name_key, rel_path,
                        type_label, status_label, size_sort, date_sort, row_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    tuples,
                )
                if self._has_fts5:
                    try:
                        conn.execute(
                            """
                            INSERT INTO browse_window_fts(rowid, name_key)
                            SELECT rowid, name_key FROM browse_window_rows WHERE view_key = ?
                            """,
                            (view_key,),
                        )
                    except sqlite3.IntegrityError:
                        self._resync_window_fts_in_tx(conn)
                    except sqlite3.OperationalError:
                        pass
            conn.execute(
                """
                INSERT OR REPLACE INTO browse_window_views (
                    view_key, rel_path, active_backend_id, active_only,
                    source_sig, window_revision, total_count, folder_count, file_count,
                    remote_folder_count, type_options_json, snapshot_meta_json,
                    created_at, last_accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    view_key,
                    norm_rel,
                    active_backend_id,
                    1 if active_only else 0,
                    source_sig,
                    effective_revision,
                    total_count,
                    folder_count,
                    file_count,
                    int(remote_folder_count),
                    type_options_json,
                    snapshot_meta_json,
                    now,
                    now,
                ),
            )
            with self._revision_lock:
                cur_wseq = self._window_seq
                self._view_access_times[view_key] = now
                access_snapshot = dict(self._view_access_times)
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('window_seq', ?)",
                (str(cur_wseq),),
            )
            # True LRU eviction combining DB timestamps with in-memory read access times.
            other_rows = conn.execute(
                "SELECT view_key, last_accessed_at, created_at FROM browse_window_views WHERE view_key != ?",
                (view_key,),
            ).fetchall()
            if len(other_rows) > max(0, cap - 1):
                ranked = sorted(
                    other_rows,
                    key=lambda r: (
                        max(float(r["last_accessed_at"] or 0.0), float(access_snapshot.get(str(r["view_key"]), 0.0))),
                        float(r["created_at"] or 0.0),
                    ),
                    reverse=True,
                )
                stale_keys = [str(r["view_key"]) for r in ranked[max(0, cap - 1):]]
                for stale_key in stale_keys:
                    self._delete_window_view_in_tx(conn, stale_key, has_fts5=self._has_fts5)
                    with self._revision_lock:
                        self._view_access_times.pop(stale_key, None)
                    self._clear_window_landmarks(stale_key)

        self._run_write(_write, bump_revision=False)
        self._clear_window_landmarks(view_key)
        return {
            "view_key": view_key,
            "rel_path": norm_rel,
            "active_backend_id": active_backend_id,
            "active_only": bool(active_only),
            "source_sig": source_sig,
            "window_revision": effective_revision,
            "total_count": total_count,
            "folder_count": folder_count,
            "file_count": file_count,
            "remote_folder_count": int(remote_folder_count),
            "type_options": type_options,
            "snapshot_meta": snapshot_meta_dict,
            "created_at": now,
            "last_accessed_at": now,
        }

    def patch_window_row(
        self,
        view_key: str,
        entry: dict[str, Any],
        *,
        new_source_sig: str,
        cached_folder: dict[str, Any] | None = None,
        replace_row_keys: Iterable[str] = (),
    ) -> dict[str, Any] | None:
        """Incrementally upsert one row in a materialized window view without rebuilding all N rows."""
        existing = self.get_window_view(view_key)
        if existing is None:
            return None
        norm_rel = existing["rel_path"]
        tup = self._extract_window_row_tuple(
            view_key,
            norm_rel,
            entry,
            cached_folder=cached_folder if isinstance(cached_folder, dict) else None,
        )
        extra_remove = [rk for rk in replace_row_keys if rk and rk != tup[1]]
        now = time.time()
        window_revision = self._next_window_revision(view_key, new_source_sig)

        def _write(conn: sqlite3.Connection) -> dict[str, Any] | None:
            view_row = conn.execute(
                "SELECT folder_count, file_count, type_options_json FROM browse_window_views WHERE view_key = ?",
                (view_key,),
            ).fetchone()
            if view_row is None:
                return None
            folder_count = int(view_row["folder_count"])
            file_count = int(view_row["file_count"])
            for old_rk in extra_remove:
                old_prev = conn.execute(
                    "SELECT rowid, is_dir FROM browse_window_rows WHERE view_key = ? AND row_key = ?",
                    (view_key, old_rk),
                ).fetchone()
                if old_prev is not None:
                    if self._has_fts5:
                        try:
                            conn.execute("DELETE FROM browse_window_fts WHERE rowid = ?", (int(old_prev["rowid"]),))
                        except sqlite3.OperationalError:
                            pass
                    conn.execute(
                        "DELETE FROM browse_window_rows WHERE view_key = ? AND row_key = ?",
                        (view_key, old_rk),
                    )
                    if int(old_prev["is_dir"]):
                        folder_count = max(0, folder_count - 1)
                    else:
                        file_count = max(0, file_count - 1)
            prev = conn.execute(
                "SELECT rowid, is_dir, type_label FROM browse_window_rows WHERE view_key = ? AND row_key = ?",
                (view_key, tup[1]),
            ).fetchone()
            if prev is None:
                if tup[2]:
                    folder_count += 1
                else:
                    file_count += 1
            else:
                if self._has_fts5:
                    try:
                        conn.execute("DELETE FROM browse_window_fts WHERE rowid = ?", (int(prev["rowid"]),))
                    except sqlite3.OperationalError:
                        pass
                if int(prev["is_dir"]) != tup[2]:
                    if tup[2]:
                        folder_count += 1
                        file_count = max(0, file_count - 1)
                    else:
                        file_count += 1
                        folder_count = max(0, folder_count - 1)
            cur = conn.execute(
                """
                INSERT OR REPLACE INTO browse_window_rows (
                    view_key, row_key, is_dir, name, name_key, rel_path,
                    type_label, status_label, size_sort, date_sort, row_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tup,
            )
            if self._has_fts5 and cur.lastrowid is not None:
                try:
                    conn.execute(
                        "INSERT INTO browse_window_fts(rowid, name_key) VALUES (?, ?)",
                        (int(cur.lastrowid), tup[4]),
                    )
                except sqlite3.IntegrityError:
                    self._resync_window_fts_in_tx(conn)
                except sqlite3.OperationalError:
                    pass
            try:
                type_opts = set(json.loads(view_row["type_options_json"] or "[]"))
            except ValueError:
                type_opts = set()
            if tup[6]:
                type_opts.add(str(tup[6]))
            sorted_types = sorted(type_opts)
            total_count = folder_count + file_count
            conn.execute(
                """
                UPDATE browse_window_views
                SET source_sig = ?, window_revision = ?,
                    total_count = ?, folder_count = ?, file_count = ?,
                    type_options_json = ?, last_accessed_at = ?
                WHERE view_key = ?
                """,
                (
                    new_source_sig,
                    window_revision,
                    total_count,
                    folder_count,
                    file_count,
                    json.dumps(sorted_types, separators=(",", ":")),
                    now,
                    view_key,
                ),
            )
            with self._revision_lock:
                cur_wseq = self._window_seq
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('window_seq', ?)",
                (str(cur_wseq),),
            )
            return {
                "view_key": view_key,
                "window_revision": window_revision,
                "total_count": total_count,
                "folder_count": folder_count,
                "file_count": file_count,
                "type_options": sorted_types,
            }

        patched = self._run_write(_write, bump_revision=False)
        self._clear_window_landmarks(view_key)
        return patched

    def delete_window_row(
        self,
        view_key: str,
        row_key: str,
        *,
        new_source_sig: str,
    ) -> dict[str, Any] | None:
        """Incrementally delete one row from a materialized window view without rebuilding all N rows."""
        now = time.time()
        window_revision = self._next_window_revision(view_key, new_source_sig)

        def _write(conn: sqlite3.Connection) -> dict[str, Any] | None:
            view_row = conn.execute(
                "SELECT folder_count, file_count FROM browse_window_views WHERE view_key = ?",
                (view_key,),
            ).fetchone()
            if view_row is None:
                return None
            prev = conn.execute(
                "SELECT rowid, is_dir FROM browse_window_rows WHERE view_key = ? AND row_key = ?",
                (view_key, row_key),
            ).fetchone()
            folder_count = int(view_row["folder_count"])
            file_count = int(view_row["file_count"])
            if prev is not None:
                if self._has_fts5:
                    try:
                        conn.execute("DELETE FROM browse_window_fts WHERE rowid = ?", (int(prev["rowid"]),))
                    except sqlite3.OperationalError:
                        pass
                conn.execute(
                    "DELETE FROM browse_window_rows WHERE view_key = ? AND row_key = ?",
                    (view_key, row_key),
                )
                if int(prev["is_dir"]):
                    folder_count = max(0, folder_count - 1)
                else:
                    file_count = max(0, file_count - 1)
            total_count = folder_count + file_count
            conn.execute(
                """
                UPDATE browse_window_views
                SET source_sig = ?, window_revision = ?,
                    total_count = ?, folder_count = ?, file_count = ?,
                    last_accessed_at = ?
                WHERE view_key = ?
                """,
                (new_source_sig, window_revision, total_count, folder_count, file_count, now, view_key),
            )
            with self._revision_lock:
                cur_wseq = self._window_seq
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('window_seq', ?)",
                (str(cur_wseq),),
            )
            return {
                "view_key": view_key,
                "window_revision": window_revision,
                "total_count": total_count,
                "folder_count": folder_count,
                "file_count": file_count,
            }

        res = self._run_write(_write, bump_revision=False)
        self._clear_window_landmarks(view_key)
        return res

    def invalidate_window_views(
        self,
        rel_path: str | None = None,
        *,
        recursive: bool = False,
        preserve_exact: bool = False,
    ) -> int:
        """Delete cached materialized window views for one folder (or all folders when rel_path is None)."""
        def _write(conn: sqlite3.Connection) -> int:
            if rel_path is None:
                keys = [str(r[0]) for r in conn.execute("SELECT view_key FROM browse_window_views").fetchall()]
            else:
                norm_rel = _safe_clean_rel_path(rel_path)
                if recursive and norm_rel:
                    prefix = _escape_like(norm_rel + "/") + "%"
                    if preserve_exact:
                        keys = [
                            str(r[0])
                            for r in conn.execute(
                                "SELECT view_key FROM browse_window_views WHERE rel_path LIKE ? ESCAPE '\\'",
                                (prefix,),
                            ).fetchall()
                        ]
                    else:
                        keys = [
                            str(r[0])
                            for r in conn.execute(
                                "SELECT view_key FROM browse_window_views WHERE rel_path = ? OR rel_path LIKE ? ESCAPE '\\'",
                                (norm_rel, prefix),
                            ).fetchall()
                        ]
                elif recursive and not norm_rel:
                    if preserve_exact:
                        keys = [
                            str(r[0])
                            for r in conn.execute(
                                "SELECT view_key FROM browse_window_views WHERE rel_path != ''",
                            ).fetchall()
                        ]
                    else:
                        keys = [str(r[0]) for r in conn.execute("SELECT view_key FROM browse_window_views").fetchall()]
                elif preserve_exact:
                    keys = []
                else:
                    keys = [
                        str(r[0])
                        for r in conn.execute(
                            "SELECT view_key FROM browse_window_views WHERE rel_path = ?",
                            (norm_rel,),
                        ).fetchall()
                    ]
            if not keys:
                return 0
            total_views = int(conn.execute("SELECT COUNT(*) FROM browse_window_views").fetchone()[0])
            if len(keys) >= total_views:
                if self._has_fts5:
                    try:
                        conn.execute("DELETE FROM browse_window_fts")
                    except sqlite3.OperationalError:
                        pass
                conn.execute("DELETE FROM browse_window_rows")
                conn.execute("DELETE FROM browse_window_views")
                with self._revision_lock:
                    self._view_access_times.clear()
                self._clear_window_landmarks(None)
                return len(keys)
            for key in keys:
                self._delete_window_view_in_tx(conn, key, has_fts5=self._has_fts5)
                with self._revision_lock:
                    self._view_access_times.pop(key, None)
                self._clear_window_landmarks(key)
            return len(keys)

        return int(self._run_write(_write, bump_revision=False) or 0)

    def query_window(
        self,
        view_key: str,
        *,
        offset: int = 0,
        limit: int = 200,
        sort_key: str = "name",
        direction: str = "asc",
        query: str = "",
        kind: str = "all",
        status: str = "all",
        file_type_filter: str = "all",
        reveal_path: str = "",
        align_offset_to_reveal: bool = False,
    ) -> dict[str, Any] | None:
        """Execute an indexed SQLite window query over a materialized view.

        Uses covering indexes ``(view_key, is_dir, <sort_col>, name_key, row_key)``
        so folders always precede files while BOTH ``ASC`` and ``DESC`` execute
        pure index scans without temp B-tree sorts.
        """
        canonical_sort = sort_key if sort_key in {"name", "type", "status", "size", "date"} else "name"
        canonical_dir = "desc" if direction == "desc" else "asc"
        sql_dir = "DESC" if canonical_dir == "desc" else "ASC"
        norm_kind = kind if kind in {"all", "folder", "file"} else "all"
        norm_status = str(status or "all")
        norm_type = str(file_type_filter or "all")
        q_key = filename_compare_key(str(query or "").strip())
        norm_reveal = _safe_clean_rel_path(reveal_path) if reveal_path else ""
        safe_limit = max(1, min(1000, int(limit or 200)))
        safe_offset = max(0, int(offset or 0))

        sort_col_map = {
            "name": None,
            "type": "type_label",
            "status": "status_label",
            "size": "size_sort",
            "date": "date_sort",
        }
        primary_col = sort_col_map[canonical_sort]
        if primary_col is None:
            order_clause = f"r.name_key {sql_dir}, r.row_key {sql_dir}"
            landmark_select_cols = "r.name_key, r.row_key"
            keyset_tuple_sql = "(r.name_key, r.row_key)"
        else:
            order_clause = f"r.{primary_col} {sql_dir}, r.name_key {sql_dir}, r.row_key {sql_dir}"
            landmark_select_cols = f"r.{primary_col}, r.name_key, r.row_key"
            keyset_tuple_sql = f"(r.{primary_col}, r.name_key, r.row_key)"

        use_fts5_trigram = bool(self._has_fts5 and q_key and len(q_key) >= 3)
        fts_match_expr = ('"' + q_key.replace('"', '""') + '"') if use_fts5_trigram else ""

        def _build_from_and_where(is_dir_val: int) -> tuple[str, str, list[Any]]:
            if use_fts5_trigram:
                from_sql = "browse_window_fts f CROSS JOIN browse_window_rows r ON r.rowid = f.rowid"
                clauses = ["f.name_key MATCH ?", "r.view_key = ?", "r.is_dir = ?"]
                args: list[Any] = [fts_match_expr, view_key, is_dir_val]
            else:
                from_sql = "browse_window_rows r"
                clauses = ["r.view_key = ?", "r.is_dir = ?"]
                args = [view_key, is_dir_val]
                if q_key:
                    clauses.append("r.name_key LIKE ? ESCAPE '\\'")
                    args.append(f"%{_escape_like(q_key)}%")
            if norm_status != "all":
                clauses.append("r.status_label = ?")
                args.append(norm_status)
            if norm_type != "all":
                clauses.append("r.type_label = ?")
                args.append(norm_type)
            return from_sql, " AND ".join(clauses), args

        has_extra_filters = bool(q_key or norm_status != "all" or norm_type != "all")

        def _record_landmark(is_dir_val: int, row_offset: int, key_vals: tuple[Any, ...]) -> None:
            lm_key = (view_key, is_dir_val, canonical_sort, canonical_dir)
            with self._revision_lock:
                bucket = self._window_landmarks.setdefault(lm_key, {})
                if len(bucket) > 512:
                    bucket.pop(next(iter(bucket)), None)
                bucket[row_offset] = key_vals

        def _best_landmark_before(is_dir_val: int, target_offset: int) -> tuple[int, tuple[Any, ...]] | None:
            lm_key = (view_key, is_dir_val, canonical_sort, canonical_dir)
            with self._revision_lock:
                bucket = self._window_landmarks.get(lm_key)
                if not bucket:
                    return None
                best_off = -1
                best_vals: tuple[Any, ...] | None = None
                for off, vals in bucket.items():
                    if best_off < off <= target_offset:
                        best_off = off
                        best_vals = vals
                return (best_off, best_vals) if best_vals is not None else None

        def _fetch_group_slice(
            conn: sqlite3.Connection,
            is_dir_val: int,
            take: int,
            group_offset: int,
        ) -> list[str]:
            if take <= 0:
                return []
            rows: list[Any]
            if not has_extra_filters:
                best_lm = _best_landmark_before(is_dir_val, group_offset) if group_offset > 0 else None
                if best_lm is not None and (group_offset - best_lm[0]) < group_offset:
                    lm_off, lm_vals = best_lm
                    rem_off = group_offset - lm_off
                    seek_op = "<=" if canonical_dir == "desc" else ">="
                    placeholders = ", ".join("?" for _ in lm_vals)
                    rows = conn.execute(
                        f"SELECT r.row_json, {landmark_select_cols} FROM browse_window_rows r "
                        f"WHERE r.view_key = ? AND r.is_dir = ? "
                        f"AND {keyset_tuple_sql} {seek_op} ({placeholders}) "
                        f"ORDER BY {order_clause} LIMIT ? OFFSET ?",
                        [view_key, is_dir_val, *lm_vals, take, rem_off],
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"SELECT r.row_json, {landmark_select_cols} FROM browse_window_rows r "
                        f"WHERE r.view_key = ? AND r.is_dir = ? "
                        f"ORDER BY {order_clause} LIMIT ? OFFSET ?",
                        [view_key, is_dir_val, take, group_offset],
                    ).fetchall()
                if rows:
                    _record_landmark(is_dir_val, group_offset, tuple(rows[0][1:]))
                    if len(rows) > 1:
                        _record_landmark(is_dir_val, group_offset + len(rows) - 1, tuple(rows[-1][1:]))
                return [str(r[0]) for r in rows]
            from_sql, where_sql, args_list = _build_from_and_where(is_dir_val)
            rows = conn.execute(
                f"SELECT r.row_json FROM {from_sql} WHERE {where_sql} ORDER BY {order_clause} LIMIT ? OFFSET ?",
                args_list + [take, group_offset],
            ).fetchall()
            return [str(r[0]) for r in rows]

        def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            view_row = conn.execute(
                """
                SELECT view_key, rel_path, active_backend_id, active_only,
                       source_sig, window_revision, total_count, folder_count, file_count,
                       remote_folder_count, type_options_json, snapshot_meta_json
                FROM browse_window_views
                WHERE view_key = ?
                """,
                (view_key,),
            ).fetchone()
            if view_row is None:
                return None

            with self._revision_lock:
                self._view_access_times[view_key] = time.time()

            unfiltered_total = int(view_row["total_count"])
            total_folders = int(view_row["folder_count"])
            total_files = int(view_row["file_count"])

            if not has_extra_filters:
                matching_folders = total_folders if norm_kind in {"all", "folder"} else 0
                matching_files = total_files if norm_kind in {"all", "file"} else 0
            else:
                if norm_kind in {"all", "folder"} and total_folders > 0:
                    from_f, where_f, args_f = _build_from_and_where(1)
                    matching_folders = int(
                        conn.execute(f"SELECT COUNT(*) FROM {from_f} WHERE {where_f}", args_f).fetchone()[0]
                    )
                else:
                    matching_folders = 0
                if norm_kind in {"all", "file"} and total_files > 0:
                    from_fl, where_fl, args_fl = _build_from_and_where(0)
                    matching_files = int(
                        conn.execute(f"SELECT COUNT(*) FROM {from_fl} WHERE {where_fl}", args_fl).fetchone()[0]
                    )
                else:
                    matching_files = 0

            filtered_total = matching_folders + matching_files

            reveal_index: int | None = None
            if norm_reveal and filtered_total > 0:
                target_row = conn.execute(
                    """
                    SELECT is_dir, name_key, row_key, type_label, status_label, size_sort, date_sort
                    FROM browse_window_rows
                    WHERE view_key = ? AND rel_path = ?
                    LIMIT 1
                    """,
                    (view_key, norm_reveal),
                ).fetchone()
                if target_row is not None:
                    t_is_dir = int(target_row["is_dir"])
                    matches_kind = (
                        norm_kind == "all"
                        or (norm_kind == "folder" and t_is_dir == 1)
                        or (norm_kind == "file" and t_is_dir == 0)
                    )
                    matches_status = norm_status == "all" or str(target_row["status_label"]) == norm_status
                    matches_type = norm_type == "all" or str(target_row["type_label"]) == norm_type
                    matches_q = (not q_key) or (q_key in str(target_row["name_key"]))
                    if matches_kind and matches_status and matches_type and matches_q:
                        from_r, where_r, args_r = _build_from_and_where(t_is_dir)
                        cmp_op = ">" if canonical_dir == "desc" else "<"
                        if primary_col is None:
                            rank_sql = f"SELECT COUNT(*) FROM {from_r} WHERE {where_r} AND (r.name_key, r.row_key) {cmp_op} (?, ?)"
                            rank_args = args_r + [target_row["name_key"], target_row["row_key"]]
                        else:
                            rank_sql = (
                                f"SELECT COUNT(*) FROM {from_r} "
                                f"WHERE {where_r} AND (r.{primary_col}, r.name_key, r.row_key) {cmp_op} (?, ?, ?)"
                            )
                            rank_args = args_r + [
                                target_row[primary_col],
                                target_row["name_key"],
                                target_row["row_key"],
                            ]
                        rank_within_group = int(conn.execute(rank_sql, rank_args).fetchone()[0])
                        reveal_index = rank_within_group + (matching_folders if t_is_dir == 0 else 0)

            effective_offset = safe_offset
            if align_offset_to_reveal and reveal_index is not None:
                effective_offset = (reveal_index // safe_limit) * safe_limit
            if filtered_total == 0:
                effective_offset = 0
            elif effective_offset > filtered_total:
                effective_offset = filtered_total

            raw_jsons: list[str] = []
            remaining = safe_limit
            if remaining > 0 and matching_folders > 0 and effective_offset < matching_folders:
                folder_take = min(remaining, matching_folders - effective_offset)
                f_jsons = _fetch_group_slice(conn, 1, folder_take, effective_offset)
                raw_jsons.extend(f_jsons)
                remaining -= len(f_jsons)

            if remaining > 0 and matching_files > 0:
                file_offset = max(0, effective_offset - matching_folders)
                if file_offset < matching_files:
                    fl_jsons = _fetch_group_slice(conn, 0, remaining, file_offset)
                    raw_jsons.extend(fl_jsons)

            try:
                type_options = json.loads(view_row["type_options_json"] or "[]")
            except ValueError:
                type_options = []
            try:
                snapshot_meta = json.loads(view_row["snapshot_meta_json"] or "{}")
            except ValueError:
                snapshot_meta = {}
            replica_labels = snapshot_meta.get("_replica_labels") if isinstance(snapshot_meta, dict) else None
            replica_cached_at = snapshot_meta.get("_replica_cached_at") if isinstance(snapshot_meta, dict) else None

            entries_out: list[dict[str, Any]] = []
            folder_cache_map: dict[str, Any] = {}
            for raw in raw_jsons:
                parsed = self._hydrate_window_entry(
                    json.loads(raw),
                    replica_labels=replica_labels,
                    replica_cached_at=replica_cached_at,
                )
                cached_folder = parsed.pop("_cached_folder", None)
                if cached_folder is not None and parsed.get("name"):
                    folder_cache_map[str(parsed["name"])] = cached_folder
                entries_out.append(parsed)

            return {
                "view_key": str(view_row["view_key"]),
                "rel_path": str(view_row["rel_path"]),
                "active_backend_id": str(view_row["active_backend_id"]),
                "active_only": bool(view_row["active_only"]),
                "source_sig": str(view_row["source_sig"]),
                "window_revision": str(view_row["window_revision"]),
                "offset": effective_offset,
                "limit": safe_limit,
                "total_count": filtered_total,
                "unfiltered_total_count": unfiltered_total,
                "folder_count": matching_folders,
                "file_count": matching_files,
                "remote_folder_count": int(view_row["remote_folder_count"]),
                "type_options": type_options if isinstance(type_options, list) else [],
                "reveal_index": reveal_index,
                "entries": entries_out,
                "folder_cache_map": folder_cache_map,
                "snapshot_meta": snapshot_meta if isinstance(snapshot_meta, dict) else {},
            }

        return self._run_read(_query)
