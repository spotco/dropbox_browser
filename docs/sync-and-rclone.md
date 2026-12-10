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
