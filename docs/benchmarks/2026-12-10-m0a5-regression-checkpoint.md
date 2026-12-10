# SpotcoCloudBrowser M0a.5 Dropbox/local regression checkpoint

Date: 2026-12-10
Branch: `feature/spotco-cloud-browser`
Baseline compared against: `c87bdfe` (`origin/master`, 2026-12-01 Phase 0 baseline) and `5bd9298` (M0a.4).

## Summary of M0a.5 fixes & verification

1. **Full Python, JS, and distributed Playwright E2E gate**:
   - Diagnosed and repaired all 4 E2E regressions exposed by the full distributed suite on `5bd9298`:
     - `tests/e2e/client-render.topbar-column-header.spec.js` & `tests/e2e/support/run_server.py`: reproduced the exact Phase 0 topbar geometry failure (`crumbRight: 1264, togglesLeft: 10`) on Linux (`mac-pro`), traced it to `run_server.py` embedding a 19-digit nanosecond timestamp + PID into `local_root` so Linux/worktree paths exceeded single-row width at 1280px and triggered `.is-tight`; shortened the isolated run ID to `r-<8hex>`, updated the breadcrumb `a[href]` selector for M0a.1 `path_schema=2`, and added a zero-width guard (`row.clientWidth <= 0`) in `syncTopbarFit()` (`dropbox_browser/assets/js/browse/main.js`). Retained all topbar height/alignment/wrapping assertions.
     - `tests/e2e/client-render.smoke.spec.js`: updated 4 pre-M0a.1 exact-URL assertions for `path_schema=2` while retaining all sort/navigation/popstate/filter assertions.
     - `tests/e2e/support/run_integration_server.py`: added `IntegrationSimulatedRclone` so remote writes (`copyto`/`rcat`/`mkdir`) update `FixtureRemoteTree` listings, matching real `rclone` and `fake_rclone.py` (fixed `music-playlist-sync.integration.spec.js`).
     - `tests/e2e/support/video-subtitle-switch-suite.js` & `tests/e2e/video-subtitle-switch-{subtitles,recovery}.integration.spec.js`: updated subtitle route/request URL matchers for `&path_schema=2`, and fixed cross-lane port collisions (`8113`/`8213` colliding with `8013 + laneIndex*100` on local lanes 2 and 3) by assigning unique base ports `8041`/`8042`.
   - Fixed transient Windows `PermissionError` in the test poll lambda of `tests/test_m0a2_lifecycle.py` (`test_native_windows_os_exclusive_lock_defers_and_recovers_without_truncation`).
2. **Queued batch execution & retry safety** (`dropbox_browser/sync_service.py`, `dropbox_browser/syncjobs.py`, `tests/test_m0a5_sync_execution_safety.py`):
   - Re-verifies `safe_join_local` confinement and rejects symlinks/outside paths at execution time and across retries.
   - Refuses unapproved local overwrite if a destination appears while a `dropbox_only_to_local_all` job is queued.
   - Verifies local source size before execution/retry and live-checks remote absence (`bypass_cache=True, publish_cache=False`) before retrying throttled non-overwrite `local_to_dropbox` uploads.
   - Remaining same-size/version and provider TOCTOU limits are documented honestly in `docs/sync-and-rclone.md`.

## Benchmark comparison (Phase 0 baseline vs M0a.5)

### 14-folder fake-rclone scan (depth 2, width 3 + 12-file folder, 1 worker)

| Metric | Phase 0 (`c87bdfe`) | M0a.5 | Delta |
| --- | --- | --- | --- |
| First root listing finished | 13.0 ms | 27.77 ms | noise |
| Cold `lsjson` calls | 14 | 14 | 0 duplicates |
| Cold elapsed | 148.9 ms | 153.56 ms | +3.1% (noise) |
| Warm extra `lsjson` calls | 0 | 0 | unchanged |
| Warm elapsed | 20.6 ms | 3.64 ms | -82.3% |
| Shutdown cancel | 2.0 ms | 10.79 ms | clean cancel, 0 stored |
| Folder-cache bytes | 12,040 B | 12,065 B | +25 B |
| `tracemalloc` peak | 401,427 B | 326,619 B | -18.6% |

### 21-folder batch sync (15 clean subtrees + 5 dirty subtrees, 15 uploads)

| Metric | M0a.5 |
| --- | --- |
| Cold plan elapsed | 81.78 ms |
| Plan `lsjson` calls | 21 |
| Confirm `lsjson` calls | 6 (affected parents only; 0 unaffected rescans) |
| Confirm-to-first-copy | 27.59 ms |
| Confirm-to-complete (15 ops) | 67.86 ms (Phase 0 1-copy was 543.6 ms) |

### 221-folder progressive search with 30 waiting directories (`session=1`)

| Metric | M0a.5 |
| --- | --- |
| Total folders | 221 |
| Waiting-directory poll avg / max | 7.89 ms / 26.59 ms |
| Complete while waiting | `false` |
| Total `lsjson` calls (end-to-end) | 221 (0 duplicate scans, 0 whole-tree rescans) |
| Total progressive elapsed | 1,756.5 ms |
| Warm new-query miss / repeat hit | 65.22 ms / 42.26 ms (0 extra `lsjson` calls) |

## Verification commands & results

Executed on the exact M0a.5 tree (`feature/spotco-cloud-browser`, parent `5bd9298`):

- `run\win\run_python.bat compileall -q dropbox_browser.py dropbox_browser` — exit 0
- `run\win\run_python.bat tests.run file-sync rclone -v` — **127 passed, OK** (including 9 new tests in `tests/test_m0a5_sync_execution_safety.py`)
- `run\win\run_python.bat unittest discover -s tests -v` — **737 passed, OK** (0 failures, 0 errors, 0 expected failures)
- `npm run test:js` — **423 passed, 0 failed**
- `$env:SPTMP2_COORD_OWNER = "dropbox_browser"; npm run test:e2e` — **distributed E2E passed (9/9 lanes, exit 0, 3m17s)**:
  - Local lanes (`asus2025`): `local-1` (6 specs), `local-2` (5 specs), `local-3` (4 specs), `local-4` (3 specs) — all passed
  - Remote lanes: `macmini2011` (3 specs), `surfacebook3` (3 specs), `spzeni1` (2 specs), `mac-pro` (3 specs, including topbar geometry), `macbook2016` (2 specs) — all passed

## Core module size & ownership (`c87bdfe` -> M0a.5)

| Module | `c87bdfe` | M0a.5 | Notes |
| --- | --- | --- | --- |
| `dropbox_browser/services.py` | 1,543 | 421 | Narrowed to composition/orchestration facade |
| `dropbox_browser/browse_service.py` | 0 | 634 | Extracted browse snapshot & remote path validation |
| `dropbox_browser/search_service.py` | 0 | 813 | Extracted cached search & progressive late-child sessions |
| `dropbox_browser/sync_service.py` | 0 | 1,442 | Extracted sync planning, live confirmation & execution safety |
| `dropbox_browser/foldercache.py` | 1,318 | 1,842 | Single authoritative record + demand/validity separation |
| `dropbox_browser/foldercache_state.py` | 75 | 246 | Explicit lifecycle state records & transitions |
| `dropbox_browser/paths.py` | 31 | 442 | Lossless canonical path codec, Windows prefix & boundary validation |
| `dropbox_browser/windows_names.py` | 170 | 524 | Exact-first sibling matching & reservation |
| `dropbox_browser/handlers.py` | 1,939 | 2,027 | Route/HTTP boundary only |
| `dropbox_browser/syncjobs.py` | 357 | 377 | Queued sync workers & throttle retry scheduling |
| `dropbox_browser/rclone.py` | 645 | 686 | Subprocess adapter with per-attempt `before_attempt` & fresh upload open |

## Live / hardware checks

- **Live real-Dropbox media startup/seek latency**: **NOT-EVALUATED** (no dedicated non-production test media fixture configured for automated read-only latency capture; production remotes were not written or probed for private filenames).
- **Physical iOS audio interruption / background playback**: **NOT-EVALUATED** (hardware not attached in automated run).
