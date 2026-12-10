# SpotcoCloudBrowser Phase 0 coverage baseline

Date: 2026-12-01
Branch: `feature/spotco-cloud-browser`
Base: `c87bdfe3cfac5eddfa1b40135bed1875c6037ae6` (`origin/master`)
Base includes audio-session commit `c87bdfe` and plan commit `6060661`.
Runtime code was not changed. The canonical path contract is
[docs/canonical-paths.md](../canonical-paths.md). Production still uses
`clean_rel_path` until Phase 0a.1.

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
| First root listing finished | 13.0 ms |
| Cold `lsjson` calls | 14 |
| Cold elapsed | 148.9 ms |
| Warm extra `lsjson` calls | 0 |
| Warm elapsed | 20.6 ms |
| Shutdown cancel | 2.0 ms, 1 started `lsjson`, no stored record |
| Peak folder workers in the bound test | 2 configured, third folder stayed queued |
| Folder-cache bytes after the cold scan | 12040 |
| tracemalloc peak during the cold scan | 401427 bytes |
| Batch plan | 25.3 ms |
| Confirmation to complete, one copy | 543.6 ms |

These are in-process fake listings, not live Dropbox latency. The memory
figures are the fake scan's Python allocation peak and the JSON cache files
it wrote. No media startup or seek latency was measured. Existing video tests
check playback behavior; `tests/test_video_benchmark.py` checks playlist
metric arithmetic, not player startup.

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
Held child recursion, A→B→A, a second browser context kept open across that
navigation, the original search session polled after the child listing is
released, and one batch confirmation through a single copy and terminal
status.

## Defects

The listing-cache refill and cache-replace expected failures below were the
2026-12-01 baseline. Both are normal passing tests after the 2026-12-09 M0a.2
repairs. See [M0a.2 media identity](2026-12-09-m0a2-media-identity.md).

`test_in_flight_listing_does_not_refill_listing_cache_after_invalidate` was an
expected failure. `_fetch_direct_listing` stored the payload before the
generation check, so an in-flight success could refill `ListingCache` after
`invalidate`. Folder metadata for that generation was still discarded. The
setup and the folder-generation assertion ran outside the expected-failure
marker, so a setup error failed the test normally. The 2026-12-09 repair
stores the listing only while the generation is still current.

`test_cache_replace_access_denied_keeps_the_worker_alive` was an expected
failure. A forced `PermissionError` with WinError 5 from `Path.replace` left
`_flush_dirty_cache_writes` and ended the worker thread. The same failure is
what a concurrent reader can provoke on Windows. The 2026-12-09 repair copies
the temp bytes into the cache file and keeps the worker alive.

On this date, page navigation did not cancel a running listing. Queued stale
jobs were skipped, and `shutdown` cancelled an active token. That behavior
stays for the default `scheduler` consumer, pinned by
`test_newer_page_load_keeps_active_old_job_and_allows_new_page_to_finish`.
A browse page now releases only its own `browse:{page key}` when the page
key changes.

The scan metric still waits on the trace log, then reads cache-file sizes
only after the finished-job count is reached. A denied replace during that
window is the expected failure above, not a timing-only note.

## Suites

Commands ran from this worktree. Python and JavaScript ran locally at low
priority. Playwright ran only on `surfacebook3`; the local lane was disabled
and the other workers were blocked for that run.

JavaScript: `node --test tests/js/*.test.js` — 419 passed, 0 failed, 2665 ms.

Python, rechecked on this branch: `python -m unittest discover -s tests -v`
— 648 tests, 133.5 s, OK, 5 expected failures. Those five are the listing-cache
refill, the cache-rename worker failure, and the three canonical-path
divergences. The two earlier full-run failures,
`test_stale_parent_with_subfolders_does_not_persist_complete_zero_metadata`
and `test_local_file_write_gates_and_sync_upload`, passed in this full run
and when repeated alone. They are not a current failure.

Playwright, rechecked on `surfacebook3` only. The coverage spec passed in
14.0 s. The top-bar spec failed again with the same geometry: breadcrumb
right edge 1264 px, sync toggles left edge 10 px. That spec and
`dropbox_browser/assets/app.css` are unchanged from `c87bdfe`, so this is the
master header code failing on that machine. It is not an interference flake.

## Path contract

[Canonical paths](../canonical-paths.md) specifies the spelling, the single
HTTP decode, root mapping, exact-first matching, fail-closed collisions,
legacy playlist migration, and the provider constraints. The round-trip
fixtures are `tests/test_canonical_paths.py`. Three expected failures record
where `clean_rel_path` and the current local matcher do not implement that
contract yet. rclone v1.74.1 was probed read-only on this machine. Dropbox
root had no case-insensitive duplicate names and exposed the `dropbox` hash.
Drive root had five repeated display names and `md5`, `sha1`, and `sha256`.
No Drive native-doc MIME type or shortcut flag was in that root listing.
Windows preserved NFC and NFD as distinct names, and it stripped a trailing
space and a trailing dot.

## Suite recheck

The coverage spec keeps the second browser context open through navigation
and polls the original search `session_id`. On surfacebook3 that session
reached a terminal poll without `deep.txt`. The scan had finished from the
cache it could see before the held child listing was released. A second
session is not started. M0a.2 kept that one-shot search behavior and requires
`status.complete` to stay false while listings are missing. The rescan remains
M0a.3. The coverage spec still does not require `deep.txt`.

## Left for the next assignment

Phase 0a.1 implements this path contract in production. Phase 0a.2 repairs
the listing-cache refill and the cache-rename worker failure. Ancestor listing
counts for a nested byte range are recorded in
[M0a.2 media identity](2026-12-09-m0a2-media-identity.md). Live player startup
and seek latency are still unmeasured.
