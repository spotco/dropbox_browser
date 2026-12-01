# SpotcoCloudBrowser Phase 0 coverage baseline

Date: 2026-12-01
Branch: `feature/spotco-cloud-browser`
Base: `c87bdfe3cfac5eddfa1b40135bed1875c6037ae6` (`origin/master`)
Base includes audio-session commit `c87bdfe` and plan commit `6060661`.
Runtime code was not changed. Canonical path specification is not started.

## Inventory

The running app still has one rclone remote and one optional local root.

- Routes and payloads address that pair. `clean_rel_path` guards URL paths.
  `remote_target` builds `dropbox:` paths. `safe_join_local` keeps local files
  under `--local-root`. There is no backend id in `/browse/endpoints/listing`,
  `/folder-info`, `/file`, `/download`, `/sync`, `/sync-batch-plan`, or
  `/sync-batch`.
- Templates and client JS use those same URLs, row paths, and sync actions
  (`local_to_dropbox`, `dropbox_to_local`, and the two batch actions).
- Folder-cache files, listing-cache files, and worker trace paths are keyed by
  the rclone remote path. `FolderCacheManager` and `SyncJobManager` are the
  background owners. Page loads do not recursively walk Dropbox themselves.
- Config and launchers still mean Dropbox plus local: `--remote`,
  `--local-root`, `DropboxFolder`, and `RCloneConfig`. Tests use
  `SimulatedRclone` or `tests/fake_rclone.py`.

## Metrics

Fake-rclone, one folder-cache worker, depth 2, width 3, plus one 12-file
folder. Cold scan completed 14 folders. Warm requests added no listings.
Shutdown of one held listing did not store a record.

| Measurement | Result |
| --- | --- |
| Cold `lsjson` calls | 14 |
| Cold elapsed | 103.0 ms |
| Warm extra `lsjson` calls | 0 |
| Warm elapsed | 19.5 ms |
| Shutdown cancel | 1.9 ms, 1 started `lsjson`, no stored record |
| Peak folder workers in the bound test | 2 configured, third folder stayed queued |
| Batch confirmation | one `copyto`/`rcat`, second token rejected |

These are in-process fake listings, not live Dropbox latency or process
memory. Media startup and seek stay covered by the existing video tests and
were not re-benchmarked here.

## Coverage map

Reused, not duplicated:

- Request dedupe, stale queued jobs, partial parent completion, and worker
  exceptions: `tests/test_folder_info_workers.py`.
- Failure versus directory-not-found, retry, and cooldown deferral:
  `tests/test_sync_refresh_listing.py`.
- Staged flush versus invalidate: `tests/test_cache_invalidation.py`.
- Batch direction selection, expired and mismatched tokens, mkdir, priority,
  and write gates: `tests/test_sync_routes.py`, `tests/test_syncjobs.py`.
- In-place refresh, listing recovery, and progressive music library:
  `client-render.sync-in-place-refresh.spec.js`,
  `client-render.upload-refresh.spec.js`,
  `music-library.integration.spec.js`.

Added in `tests/test_m0_coverage_baseline.py`:

- Shutdown cancels an in-flight listing and does not store it.
- A re-request while that listing's cancel token is set runs one replacement.
- Invalidate during a listing drops that folder generation. A later request
  records the fresh listing.
- Cooldown deferral and resume use a fake monotonic clock.
- A third folder waits until one of two workers is free.
- A consumed batch token cannot copy twice.
- Deleting a planned source before confirm reports the error, copies the
  remaining file, and issues no delete command.
- Parent segments, encoded traversal, symlink escape, NFC/NFD, the fullwidth
  digit compatibility key, trailing dot/space, and `CON` casefold.

Added Playwright: `tests/e2e/client-render.coverage-baseline.spec.js`.
Held child recursion, A→B→A, a second browser context, a search session, and
one batch confirmation through a single copy and terminal status.

## Defects

`test_in_flight_listing_does_not_refill_listing_cache_after_invalidate` is an
expected failure. `_fetch_direct_listing` stores the payload before the
generation check, so an in-flight success can refill `ListingCache` after
`invalidate`. Folder metadata for that generation is still discarded. Repair
is Phase 0a folder-cache generation work. The expected failure turns into an
unexpected success when the refill stops.

Page navigation does not cancel a running listing. Queued stale jobs are
skipped, and `shutdown` is what cancels an active token. That is current
behavior, already pinned by
`test_newer_page_load_keeps_active_old_job_and_allows_new_page_to_finish`.
Phase 0a is where last-owner cancellation should change.

A folder-cache flush that loses `Path.replace` with Windows access denied
escapes the worker `finally` and ends that thread. It showed up when a test
read the same cache file during the replace. The scan metric waits on the
trace log instead. Not given a red test because it is timing-dependent.

## Suites

Commands ran from this worktree. Python and JavaScript ran locally at low
priority. Playwright ran only on `surfacebook3`; the local lane was disabled
and the other workers were blocked for that run.

JavaScript: `node --test tests/js/*.test.js` — 419 passed, 0 failed, 2665 ms.

Python: `python -m unittest discover -s tests -v` — 639 tests, 140.7 s.
One expected failure is the listing-cache refill above. Two other results
failed in that full run and passed when repeated alone:
`test_stale_parent_with_subfolders_does_not_persist_complete_zero_metadata`
(cache record did not become complete within 5 s) and
`test_local_file_write_gates_and_sync_upload` (`WinError 10053` connection
abort). They are recorded as run interference, not new product failures.

Playwright: `python tools/run_distributed_e2e.py` on `surfacebook3` only,
30 spec files, 646.5 s. The new coverage spec passed, 2 tests. One inherited
failure: `client-render.topbar-column-header.spec.js` "top bar shows only the
breadcrumb title and keeps its original height". The breadcrumb's right edge
was 1264 px and the sync toggles' left edge was 10 px, so they were not on
one row. This branch does not change that header. The rest of the spec files
passed, including music, video, and the other client-render files.

## Left for the next assignment

Canonical path grammar, the full name-fixture matrix, pinned rclone/Drive
capability notes, and Phase 0a remain open.
