# Sync and rclone write behavior

Sync is an explicit, browser-triggered copy feature for installations that have
a local comparison root. It is copy-only: it can overwrite the selected
destination in the selected direction, but it never removes destination-only
files.

## Directions and gates

For a file row, `POST /sync` accepts:

- `local_to_dropbox` — reads the safe local path and writes the remote file;
- `dropbox_to_local` — reads the remote file and writes the safe local path.

The corresponding UI checkbox must be sent with the request:
`enable_write_dropbox=1` for local-to-Dropbox or `enable_to_local=1` for
Dropbox-to-local. The handler checks the gate again, so a hidden/stale UI cannot
silently start a copy.

Folder rows do not have single-item sync forms. Batch actions are available for
the current folder and can be recursive:

- `local_to_dropbox_all` copies local-only folders/files and differing
  (`has_diffs`) files to Dropbox;
- `dropbox_only_to_local_all` copies Dropbox-only folders and Dropbox-only
  files locally. Differing local files are intentionally left untouched in this
  legacy action (generalized explicit-source overwrite is deferred to Phase 4);
- `download_local_only_delete_bat` downloads reviewable commands for local-only
  files. The server never runs those commands.

## Batch confirmation

Batch execution has two asynchronous phases:

1. `/sync-batch-plan` scans the selected tree (skipping confirmed-synced
   subtrees when `folder_cache` marks them complete and synced), builds an
   immutable `BatchPlanSnapshot` bound to the exact action, root, recursive
   option, remote, local root, and per-operation source/destination evidence,
   and stores it under a one-use expiring `plan_token`.
2. `/sync-batch` atomically consumes the one-use `plan_token`, verifies the
   request matches the stored envelope, and runs live pre-write revalidation on
   affected operations before queuing any jobs in `SyncJobManager`.

Live revalidation never trusts a `listing_cache` TTL, `folder_cache` status, or
in-process revision as proof against external mutation. It lists each affected
remote parent live at most once with `bypass_cache=True, publish_cache=False`
(explicitly keeping live confirmation reads separate from read-cache
publication so warm read caches and generation fences remain intact) and
revalidates remote identity, type, presence, size, and sibling collisions
alongside local confinement, symlink safety, parent sibling reservations,
presence, type, and size. Unaffected subtrees are not rescanned during
confirmation. Any stale, ambiguous, unreachable, or materially changed plan is
rejected with an explicit replan/reconfirmation error before any write is
queued. Single-file jobs have priority over queued batch work. Batch jobs
continue after individual execution failures and expose errors in the operation
status.

After a successful copy, affected listing and folder-cache parents are
invalidated. The UI can then refresh metadata and status without relying on a
stale snapshot.

## Generalized explicit any-to-any sync (Phase 4)

In addition to the preserved legacy `local_to_dropbox` / `dropbox_to_local`
and `local_to_dropbox_all` / `dropbox_only_to_local_all` actions, sync supports
explicit any-to-any single-file and recursive multi-target copy across any
configured readable source backend and one or more distinct writable
destination backends (including all six Local/Dropbox/GDrive directions and
arbitrary configured backend instances):

- **Explicit binding & capabilities**: callers pass `source_backend=<id>` and
  one or more distinct `dest_backend=<id>` (or `dest_backends=<csv>`). Self-copy
  and overlapping roots are rejected (`400`); unreadable sources and
  non-writable destinations are rejected (`403`). No implicit fallback to local
  or another cloud is ever used as a sync source.
- **Per-destination write gates**: every destination requires its explicit
  registry-driven gate (`enable_write_<backend_id>=1`, plus legacy
  `enable_to_local=1` / `enable_write_dropbox=1` compatibility). All gates
  default off in the UI and are re-verified on the server (`403` when off).
- **Symmetric overwrite confirmation & no-delete**: matching files (under the
  `name_type_size` policy) are skipped; missing files/folders are created;
  differing files in every direction (including remote-to-local) require
  explicit confirmation. Destination-only items are never deleted.
  - Generalized `POST /sync` returns `409` (`code: "overwrite_confirmation_required"`)
    with a one-use expiring bound `confirm_token` and target plan whenever any
    destination would be overwritten; confirming with `confirm_token` atomically
    consumes the token and live-revalidates before queuing.
  - Generalized `POST /sync-batch-plan` (`action=copy_all`) scans source and
    every destination live (resolving unknown/stale/error states before
    planning), stores an immutable `GeneralizedSyncPlanSnapshot` under a
    one-use expiring `plan_token`, and `POST /sync-batch` consumes the token
    and live-revalidates all affected parents before queuing.
- **Case sensitivity, collisions, and unsupported items**: `case_sensitive=True`
  backends (such as Google Drive) use exact matching; `case_sensitive=False`
  backends (Dropbox) and local roots enforce `filename_compare_key` collision
  checks and fail closed on colliding source siblings. Duplicate remote
  siblings, file/folder type conflicts, provider native documents/shortcuts
  (`Size < 0` or Google native MIME types), and local symlinks/reparse points
  fail closed before writes.
- **Cross-cloud transfers & execution guards**: `local -> remote` uses
  `rclone rcat --size N`, `remote -> local` uses `rclone copyto` (with
  `--ignore-times` on overwrites), `remote -> remote` uses
  `rclone copyto --ignore-times` directly without full local disk staging, and
  `local -> local` uses atomic temp-file copy + `os.replace`. Configured
  backend capability/encoding flags (`--drive-skip-gdocs`,
  `--drive-skip-shortcuts`, custom `--<provider>-encoding`) are forwarded to
  live listing, `mkdir`, and transfer commands. Every write attempt (attempt 1
  and all rclone/job retries) re-runs `before_attempt` live source/destination
  binding and identity guards — binding available provider `ID`/`ModTime`/size
  and local `(st_dev, st_ino, st_size, st_mtime_ns)` separately from the
  `name_type_size` equality/skip policy — BEFORE any remote `mkdir` or file
  copy. Any external destination replacement, metadata drift, type change,
  duplicate, or ancestor rebinding fails closed (`409 Conflict`) requiring
  replan (normal throttle retries where the provider rejected the write before
  mutating the destination recover cleanly). Unavoidable provider limitations:
  if an external actor replaces a remote file in-place with identical size,
  `ModTime`, and `ID` (or during the brief provider TOCTOU window between the
  live `lsjson` pre-check and `rclone copyto`/`rcat`), rclone cannot enforce
  an atomic compare-and-swap precondition at the provider layer.
- **Concurrency, retries, cancellation, and invalidation**: single-file jobs
  retain priority over batch jobs; each destination target runs independently
  with per-target progress and errors in `/sync-status`; remote ancestor
  `mkdir` creation is serialized manager-wide per `(dest_backend, target)` to
  prevent duplicate folders on `allows_duplicate_names=True` backends; provider
  throttle retries apply to all remote writes; `POST /sync-cancel` cancels
  active/queued operations cleanly while explicit jobs survive page navigation.
  Completion or cancellation invalidates every touched `(dest_backend, ancestor)`
  listing/folder cache (plus paired diff-cache entries when local is mutated),
  and the browser refreshes in place only when still viewing the original
  folder and backend.

## rclone operations

`RcloneClient` owns all subprocess invocation:

- `lsjson` for direct remote listings;
- `lsjson --stat`/fallback listing for file resolution;
- `cat` for preview/download streams and ranged reads;
- `rcat` for local-to-Dropbox file writes;
- `copyto` for Dropbox-to-local writes;
- `mkdir` when a recursive copy needs a remote parent.

Commands use `--` before targets. A single-flight guard coalesces identical
`lsjson` work, and `RcloneCancelToken` can kill active background listing work
or tagged video input when the owner is no longer relevant.

## Write retries

Writes use `RcloneRetryPolicy`. The default timeout for an attempt is based on
the source size, capped and multiplied for later attempts. Timeout and retry
settings are configurable through the `RcloneWrite*` keys described in
[Configuration](configuration.md). Dropbox throttle messages such as rate
limits and too-many-write-operation responses are also recognized by sync
workers and retried with bounded backoff.

The retry policy applies to the write operations, not to arbitrary user file
uploads: browser upload routes are intentionally absent.

## Queued execution, retry safety, and remaining limits

After confirmation, every actual write attempt (including queued first attempts,
throttled queue retries, and `RcloneClient` timeout retries via `before_attempt`)
re-verifies local confinement (`safe_join_local`) and rejects symlinks or paths
escaping `local_root` before reading or writing. Batch `dropbox_only_to_local_all`
jobs (`local_exists=False`) refuse to overwrite if a local destination appears
before any write attempt. Non-overwrite local uploads (`remote_exists=False`)
verify local file size and perform a live remote absence check
(`bypass_cache=True, publish_cache=False`) before every write attempt.

Remaining inherent limits (characterized honestly, not silently masked):

- **Same-size/version content changes**: status and confirmation match by name,
  type, and byte size rather than cryptographic hashes, so an external edit that
  preserves exact byte size is not detected before transfer.
- **Provider TOCTOU window**: `rclone rcat` / `rclone copyto` do not expose an
  atomic create-only remote precondition, so a remote file created during the
  brief window between live confirmation (or retry pre-check) and the actual
  `rclone` write cannot be prevented atomically at the provider layer.

## Status semantics

File status is based on normalized names, item type, and size. Modification time
alone does not make an item different. A same-name file/folder conflict is a
diff. Name matching uses Unicode NFKC normalization followed by `casefold()`;
when a Dropbox spelling cannot exist on Windows, the actual local filesystem
path is used for the destination.

See [Background Workers](background-workers.md) for recursive diff propagation
and [Windows Name Matching](windows-name-matching.md) for path-resolution rules.
