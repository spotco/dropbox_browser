# Background Workers

Read this when changing `dropbox_browser/foldercache.py`,
`dropbox_browser/syncjobs.py`, `/folder-info`, recursive batch planning, or
worker trace/debug behavior. The public route shapes are summarized in
[HTTP/API contracts](http-api.md); this page focuses on ownership, scheduling,
cache records, and observability.

## Folder Cache

`FolderCacheManager` owns recursive folder metadata and folder diff status.
Normal page loads should not synchronously recurse through Dropbox. Page loads
request background work, then `/folder-info` polling returns updated size, date,
count, and status fields.

Initial HTML rendering does not wait for child folder metadata. It uses cached
child metadata when already available, renders missing child metadata as loading,
and relies on `/folder-info` polling to queue and update child folder rows after
the page is visible.

Folder cache jobs:

- consolidate per-folder version/generation fences, explicit lifecycle state
  (`idle`/`queued`/`running`/`completed`/`failed`/`cancelled`), explicit
  directory `presence` (`unknown`/`present`/`missing`/`stale`/`error`/`unsupported`/`ambiguous`),
  direct listing data, normalized entries, recursive `subtree_digest`, and
  legacy local diff comparison into one authoritative `DirectoryRecord` per
  collision-safe `RecordKey` `(backend_id, backend_fingerprint, rel_path)` in
  `_records` (bounded LRU with monotonic `_generation_seq`/`_generation_floor`
  and `_write_epoch_seq`);
- run in isolated per-backend worker pools (`workers` threads per registered
  backend — `local`, `dropbox`, `gdrive`, and additional instances — via
  `foldercache_pool.BackendWorkerPool`) with per-backend priority tiers
  (`active direct` > `active recursive` > `comparison`) and per-backend
  foreground preemption/pause gates so a hung or throttled remote can never
  starve another backend;
- use `rclone lsjson` for rclone backends and direct safe filesystem enumeration
  (with `lstat` symlink-escape checks and explicit `OSError` -> `error`) for
  local backends, publishing to schema-v2 namespace-isolated `ListingCacheManager`;
- write schema-v10 namespace-verified JSON cache files under `Cache/FolderInfo`
  via atomic-only rename retries with dual `(generation, write_epoch)` fencing
  and ref-counted `_flushing_counts` eviction protection;
- use page-load timestamps and priority tiers solely for queue ordering (never
  global page-epoch cancellation);
- support atomic generation-fenced cancellation of running unowned jobs on
  explicit `release_consumer(..., cancel_running=True)` and idle lease expiry,
  while preserving completed records and resuming missing work on revisit;
- continue metadata work even after a direct diff is discovered, because size,
  date, and count still need to finish before `complete: true`;
- compare the local folder with exact-first sibling reservation when the
  parent listing is already cached, and with the independent local walk when
  it is not. Metadata resolution does not start a new ancestor listing.

A failed job is not an empty folder. An unexpected exception leaves any
existing record in place, does not mark the subtree complete, releases
`scheduler` demand only when the failing job's generation is still current, and
sets the listing-failure cooldown. Only rclone's "directory not found" becomes a
real empty directory. Replacing a folder-cache `.tmp` file can raise Windows
`PermissionError` 5; bounded atomic replace retries run outside the manager
lock, and exhausted retries defer the path to a bounded exponential-backoff
flush timer (`cache_write_replace_deferred`) instead of truncating the file or
ending the worker thread. A flush error is traced as `cache_write_failed` and
does not end the worker thread.

## Demand

Cache records stay the validity record. `DemandTracker` (`_demand`) only
records who still wants a path. `request` retains a consumer; the default
consumer is `scheduler`. Page navigation does not release `scheduler`, so an
explicit refresh and a raw cache request survive a page change. Each browser
tab generates an in-memory `client_id` and monotonic `nav_seq`, retaining
`browse:{client_id}:{page_key}` (or legacy `browse:{page_key}` without
`client_id`) and releasing only that client's previous page consumer on
navigation; stale `nav_seq` requests are rejected atomically under lock.
Search retains `search:{session id}` until that session is cancelled or pruned.
Media library traversal retains `media:{root}`. A child job inherits its
parent's holders when enqueued or resumed, and completed paths clear their
demand entries immediately so retention stays bounded.

Release drops that consumer. If another holder remains, the job continues. A
running listing is left to finish, because that rclone call has already
started and a revisit should reuse the record. A queued path with no remaining
consumer is abandoned before it starts. Completed progress is not discarded
just because a page changed.

Parent completion is derived from authoritative child records using a two-phase
child registration barrier and generation-qualified parent links (`parent`,
`parent_generation`). Resuming an already-`direct_done` parent restores
invalidated child parent links, inherits demand onto unfinished descendants,
and reschedules running obsolete-generation children. `get()` checks the
authoritative in-memory record first (enforcing TTL and invalidation cutoffs)
before falling back to disk, and `/folder-info` resumes disk-only partial
records without needing the retired `stuck_parent_reenqueued` safety net or
`_repair_complete_children_locked`.

Folder cache data can expose diff status before recursive metadata is complete.
This lets the UI show `Has Diffs` while size/date cells continue loading.
Cache records also persist filtered direct child `lsjson` items. Normal page
navigation can reuse those direct items for visible rows when the listing cache
misses, without waiting for recursive size/date/count work to finish.

## Folder-cache consumers

The folder cache is shared by several features:

- Browse uses direct child records for rows and polls `/folder-info` for
  recursive status, size, date, and count fields.
- Recursive File Search starts a bounded session from `services.py` and uses
  cached or partially computed folder data where possible; it reports progress
  rather than blocking the page request on a whole-tree walk.
- Music and Video libraries use `media_library.py` to turn folder-cache
  snapshots into recursive tree/library payloads. Their clients poll while the
  cache is partial, so a library may grow between responses.

These consumers do not share the Photo Map cache or video probe/subtitle/header
caches. Those are separate feature caches with their own invalidation and
limits; see [Media Caches](media-caches.md) and [Photo Map](photo-map.md).

## Diff Status

Status values:

- `loading` - a remote folder is still being computed.
- `synced` - matching item names, item types, and file sizes.
- `has_diffs` - item presence, item type, or file size differs.
- `local_only` - local item exists without a Dropbox match.
- `dropbox_only` - Dropbox item exists without a local match.

Semantics:

- File comparisons use size once names and item types match.
- Modification time differences do not make an item unsynced.
- Local-only folders show `Local Only` immediately; do not enqueue recursive
  Dropbox jobs for local-only folder contents.
- Dropbox-only folders show `Dropbox Only`, not `Has Diffs`, when the matching
  local folder is absent or the subtree is entirely Dropbox-only.
- Same-name file/folder conflicts display `Has Diffs`.
- Old cache files missing current diff fields must be treated as stale.

## Trace Log

Folder-cache workers and foreground navigation write JSONL trace events under
the current server run directory:

```text
Temp/runs/<unix-start-time>/foldercache_threads.jsonl
```

`Temp/current-run.txt` contains the current run id. Each run directory also
contains `server.json` with startup metadata such as PID, remote, local root,
host, and port.

Other useful generated diagnostics include `Temp/slow_operations.jsonl` for
slow foreground operations, `Temp/client_logs.jsonl` for accepted browser
client logs, and `Temp/video_debug.jsonl` when video debug logging is enabled.

Each line is one JSON object. Common fields include:

- `ts`
- `thread`
- `event`
- `remote_path`
- `queue_size`
- `active_jobs`
- `in_progress`
- `page_completed`
- `page_dispatched`

Useful event names:

- `manager_started`, `worker_started` - worker pool startup.
- `page_load`, `page_load_reused` - page epoch changes.
- `navigation_listing_source` - foreground page listing source and row count.
  Sources include `rclone`, `listing_cache`, `folder_cache_direct`,
  `local_only_remote_missing` (rclone said "directory not found"),
  `stale_after_remote_error` (live listing failed; last good listing shown,
  marked stale) and `local_only_after_remote_error` (live listing failed and
  no previous listing; local rows shown with status `Unknown`). The last two
  carry `remote_error` and are never cached.
- `navigation_listing_attempt_failed` - a foreground `lsjson` attempt failed;
  the page load retries once before falling back.
- `navigation_render_complete` - foreground page render phase timings.
- `folder_info_poll` - `/folder-info` batch size, queued request count,
  status counts, and `stuck_parent_reenqueued` when the partial-current
  safety net fires.
- `request_flushed_complete` - a re-request found complete in-memory state and
  rewrote the on-disk record without a full recompute.
- `music_library_poll` - `/music/endpoints/library` response timing, cache
  status, returned folder/song counts, and client poll scheduling fields.
- `request_enqueued`, `request_reenqueued`, `request_refreshed`,
  `request_deduplicated`, `request_skipped_cached` - public folder-cache
  requests and duplicate coalescing.
- `job_queued`, `job_started`, `job_finished`, `job_aborted`,
  `job_canceled_running`, `job_failed`, `cache_write_failed`,
  `cache_write_replace_copied` - worker lifecycle and cache-replace recovery.
  `job_canceled` with `reason=last_consumer` is a queued path abandoned
  because its last consumer left. A running listing is not cancelled by that
  release.
- `folder_listing_loaded` - direct `lsjson` result loaded from rclone or cache.
- `folder_listing_attempt_failed`, `folder_listing_failed` - a background
  `lsjson` attempt failed / all retries failed. A failed listing is never
  recorded as an empty folder: the job aborts, any previous record is kept,
  parents are not marked as different, and new requests for that folder are
  deferred (`request_deferred_listing_failure`) for a short cooldown. Only
  rclone's "directory not found" is treated as an empty Dropbox folder.
- `direct_diff_found`, `subtree_diff_marked` - diff status determined.
- `subtree_complete` - recursive metadata is complete for that path.

For live debugging, inspect the tail while loading pages or polling
`/folder-info`. In tests, `IsolatedPathsTestCase.read_trace_events()` reads the
same JSONL format from the isolated temp directory.

The music-library Playwright integration test also uses these trace events. The
dedicated `8011` integration harness drives an uncached `/?path=music` page,
opens `Music Player`, clicks `Load Current Folder`, and verifies that:

- the initial request returns without blocking on descendant folder recursion;
- Song Library can start in a partial `not cached` state while folder-cache
  workers are still computing descendants;
- staged subtree completion grows the library incrementally through polling
  without another manual click;
- the final library state becomes complete after the background workers finish.

## Sync Job Workers

`SyncJobManager` owns browser-triggered sync work and grouped progress.
Single-file jobs have priority over queued batch jobs. Batch operations must
continue after per-file failures and report errors in `/sync-status`.

Sync may overwrite the selected destination in the selected direction, but it
must not delete destination-only files.

`rclone.py` applies the configured retry/timeout policy to write operations and
records subprocess output according to the logging settings. Browser sync does
not execute a generated local-only `.bat` command; the batch endpoint queues
the approved copy plan through the sync workers. See [Sync and rclone](sync-and-rclone.md).

Known performance caveat: `/sync-batch-plan` computes a plan for confirmation,
then `/sync-batch` recomputes before queuing jobs. On large recursive folders
this can look like the confirmed batch action is hanging before any `rclone
copyto` work starts.

## Relevant Tests

Run targeted groups while working:

```powershell
python -m tests.run background-file-info -v
python -m tests.run file-sync -v
python -m tests.run diff -v
python -m tests.run cache -v
python -m tests.run music -v
python -m tests.run video -v
```

Run the full suite before checkin/commit or after broad shared changes:

```powershell
python -m unittest discover -s tests -v
```
