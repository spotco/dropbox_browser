# Testing

The suite uses stdlib `unittest`, fake rclone responses, and isolated temp/cache
paths. Keep regression coverage focused and cheap to run while iterating.

On Windows, install the pack first with `run\win\setup_exe.bat`, then use
`run\win\run_python.bat <module> [arguments]` in place of every
`python -m <module> [arguments]` command below. It uses only the portable
tool-pack Python and adds the checkout to its intentionally isolated import
path; never substitute a system Python.

## Test Groups

List groups:

```powershell
python -m tests.run --list
```

Common groups and aliases:

- `web` (also `ui`, `javascript`, `webpage`) - rendered pages, assets, and
  UI contracts.
- `streaming` and `streaming-http` - pure range/streaming helpers plus
  `/file` and `/download` HTTP behavior.
- `file-sync`, `sync`, `sync-routes`, and `sync-jobs` - sync routes, plans,
  write workers, and grouped progress.
- `background-file-info`, `background`, `folder-info`, `foldercache`,
  `foldercache-compute`, `foldercache-records`, and `foldercache-state` -
  folder-cache workers, records, computation, and `/folder-info` polling.
- `diff`, `folderdiff`, and `status` - Dropbox/local status semantics.
- `cache` - listing/folder cache invalidation and cache behavior.
- `client-log` - browser-to-server client log ingestion and filtering.
- `cli` - command-line/config/startup contracts.
- `names` and `windows-names` - Windows-safe name matching and listing merge.
- `rclone` - rclone adapter behavior, cancellation, and retry policy.
- `thumbnails` and `video-thumbnails` - image/video thumbnail config, cache,
  routes, and listing fields.
- `photo-map` and `photo-map-cache` - Photo Map metadata/cache behavior.
- `music` and `music-endpoints` - music library and endpoint contracts.
- `video` and `video-endpoints` - video probes, HLS sessions, subtitles, and
  endpoint contracts.

Run one or more groups:

```powershell
python -m tests.run web rclone -v
python -m tests.run --group file-sync --group background-file-info
```

Run a specific unittest:

```powershell
python -m unittest tests.test_sync_routes.SyncRouteTests.test_sync_local_only_file_copies_local_to_dropbox -v
```

Run full suite:

```powershell
python -m unittest discover -s tests -v
```

Photo Map-only checks:

```powershell
python -m tests.run photo-map -v
npm run test:js:photo-map
```

Other focused client/server commands include:

```powershell
npm run test:js
npm run test:e2e:client-render
npm run test:e2e:mobile
npm run test:e2e:mobile-webkit
npm run test:e2e:music
npm run test:e2e:video
npm run test:all
```

`npm run test:e2e:mobile` runs the Chromium touch-emulated mobile browse specs (`tests/e2e/client-render.mobile-browse-ux.spec.js` and `tests/e2e/client-render.mobile-overscroll.spec.js`), which are also discovered automatically by `npm run test:e2e` and `npm run test:e2e:client-render`. `npm run test:e2e:mobile-webkit` runs `client-render.mobile-browse-ux.spec.js` against Playwright's WebKit engine using `playwright.webkit.config.js` (isolated from Chromium executable/launch arguments; requires `npx playwright install webkit`).

Run `npm install` once before the Node/Playwright commands. The Python suite
does not require third-party runtime dependencies; the E2E suites require the
development dependencies declared in `package.json` and a discoverable
FFmpeg binary for media fixtures.

The client-render Playwright suite also covers the Photo Map pane lifecycle:
it verifies that Photo Map requests do not start while Music/Video is selected,
that switching away destroys the active map, and that returning to Photo Map
reuses completed local cache records without re-reading the remote media.

Run that focused browser check with:

```powershell
npx playwright test tests/e2e/client-render.photo-map.spec.js --project=client-render
```

Use the full suite before checkin/commit, before handoff of broad cross-module
changes, or when a shared helper used by multiple groups changes.

## Branch Naming

For this project, “main” means the `master` branch. The canonical project
branch is `master`; when a task or conversation refers to “main”, use `master`.

## Client-Rendered Browse Assumption

The suite treats client-rendered browse as the only maintained UI mode.
`--no-client-render` remains a CLI flag, but it is not regression-tested.

When a test needs browse row data, call
`GET /browse/endpoints/listing` instead of parsing `GET /` table HTML. Shared
helper: `browse_listing()` in `tests/app_test_support.py`.

## JavaScript and Browser Tests

Node-based tests live under `tests/js/` and use the built-in `node:test`
runner:

```powershell
npm run test:js
```

`tests/js/audio-session.test.js` covers the Audio Session helper with a fake
`navigator.audioSession`: missing, throwing, and partial APIs, the one-time
playback category, and interruption resume when `statechange` exists. The
music playback tests cover user intent separately from a platform `pause`.
`npm run test:e2e:music` includes `music-audio-session.integration.spec.js`,
which drives that fake in Chromium. Playwright's bundled Chromium does not
implement the real API. The default `playwright.config.js` suite has no WebKit
project (focused mobile WebKit checks run separately via
`npm run test:e2e:mobile-webkit` / `playwright.webkit.config.js`). Desktop
Chromium, Firefox, WebKit, and mobile-device emulation do not simulate an iOS
audio interruption, the silent switch, or lock-screen ownership, so those cases
stay on the physical-iPhone checklist in [Music player](music-player.md).

Browser integration tests live under `tests/e2e/` and use Playwright against a
real Python server process:

```powershell
npm run test:e2e
npm run test:e2e:local
npm run test:e2e:remote
```

`npm run test:e2e` is the default full E2E command. It runs
`tools/run_distributed_e2e.py`, a thin declarative `DistributedE2EAdapter`
job-populating shim over the shared `sptmp2_network_computers` distributed E2E
engine (`network_computers.distributed_e2e.run_distributed_session`). All
distributed execution behavior — topology resolution, host wake/availability,
worker admission, keep-awake power guards, single-pass direct worktree
synchronization, lane expansion, run-scoped port allocation, staged remote
launch/poll/retry, artifact retrieval, lost-lane recovery, and concurrent
work-stealing execution — belongs in `sptmp2_network_computers`. Dropbox
Browser retains only spec discovery, work-unit population, Playwright
invocation/preflight (`DropboxBrowserAdapter`), and summary formatting. Automatic mode fails closed when
distributed setup or all remote workers are unavailable; it never silently
claims a local-only run as distributed. Use `npm run test:e2e:local` to force a
local-only diagnostic, or `npm run test:e2e:remote` when remote execution is
required and a missing or unusable remote setup should fail the command. The
gitignored `LOCAL_NOTES.md` selects the shared root, project name, coordination
owner, and local lane. Credentials and worker topology remain in the shared
worker checkout; the product source dynamically links the shared SDK when it is
present and does not vendor that checkout.

Workers may use an installed browser instead of Playwright's bundled Chromium.
Set the worker's private `browser` path when needed; the distributed runner
exports it as `DROPBOX_BROWSER_BROWSER_EXECUTABLE`, and the Playwright config
uses that executable for the lane. Linux workers with no configured browser
path use the bundled Chromium.

Before a remote run, the default `--publish-workers auto` calls the shared
`network_computers.direct_worktree_sync` protocol. It resolves the local
branch and committed `HEAD`, compares each worker's branch/HEAD/cleanliness,
and uses an SCP'd local Git bundle plus direct file transfer. All local
non-ignored Git-visible dirt is synchronized to every selected worker by
default: staged, unstaged, untracked, deleted, and renamed paths, including
spaces and Unicode. Ignored files are excluded. Remote non-ignored dirt is
disposable: the runner emits a visible worker-specific warning, hard-resets
tracked changes, removes non-ignored untracked files with `git clean -fd`, and
does not stash or use `git clean -fdx`. The shared protocol verifies exact
overlay hashes, expected deletions, branch, `HEAD`, and no unexpected
non-ignored dirt. It never fetches `origin`, updates `origin/*`, or runs
`git push`. `--include-worktree` is retained as a compatibility no-op;
`--publish-source auto`/`local` are local-bundle compatibility modes and
`--publish-source origin` fails closed. Use `--publish-workers never` to fail
before changing workers, or `--sync-clean`/`--publish-workers always` to force
the destructive reset path while still applying the local overlay.

Scheduling is owned by the same shared `network_computers.adaptive_e2e` module
used by OSPhoto. An empty ignored `sptmp2/e2e/adaptive-schedule.json`
uses topology capacity; successful runs append bounded lane timing samples and
future plans minimize predicted makespan across only the lanes available for
that run. No product-specific hardcoded weight algorithm or tracked learning
file is used.

Before an actual remote run, set the coordination owner (the local notes may
also provide `coord_owner`):

```powershell
$env:SPTMP2_COORD_OWNER = "dropbox_browser"
python tools/run_distributed_e2e.py
```

The runner claims each selected worker for a bounded interval before remote
preflight, passes the owner through availability checks, and releases leases
when the run ends. `--dry-run` does not claim resources. Use
`python -m network_computers.cli coord status` to inspect the shared board;
maintenance should use `coord offline set`. Never force another project's
lease before its recorded `force_after` time.

The Playwright harness launches `python -m dropbox_browser.cli` with an
isolated `--local-root` through `tests/e2e/support/run_server.py` plus
`tests/fake_rclone.cmd`, which forwards to `tests/fake_rclone.py`. The
Playwright worker starts and stops that server explicitly so short E2E runs do
not hang during teardown. Remote Dropbox data comes from the fixture configured
by `DROPBOX_BROWSER_E2E_FIXTURE`.

### Music e2e fixtures and suites

Music library/playlist behavior is locked by Playwright against a real local
server (not live Dropbox). Two serial suites:

| Suite | Port | Fixture | Focus |
|-------|------|---------|--------|
| `tests/e2e/music-library.integration.spec.js` | `8011` | committed `tests/e2e/fixtures/music-library-deep.json` | Partial folder-cache poll → complete library |
| `tests/e2e/music-player.integration.spec.js` | `8012` | generated `tests/e2e/fixtures/music_player_generated_fixture.py` | Full library + playlist + playback |

Harness: `tests/e2e/support/integration_server.js` +
`tests/e2e/support/run_integration_server.py` (isolated temp/cache paths).

The generated music-player fixture builds short WAV tracks with vendored ffmpeg
under the integration temp root so `/file` + `<audio>` work offline. It covers
library load/sort, shift-range and sibling select-all, playlist
add/dedupe/reorder/remove, context Play, save/load/rename/overwrite/delete,
overwrite and discard **cancel** paths, m3u + JSON import, JSON export, playback
transport (play/pause, next/prev, loop, deterministic shuffle non-sequential
next, seek, volume), and Settings survival across reload (library sort, pane
widths, playlist column widths, load-dialog sort/filter).

Shared client code for that surface lives under
`dropbox_browser/assets/js/media-library/` (also used by the video player).
There is **no** shared music/video e2e suite; video keeps its own specs and
updates selectors for the music-like library/playlist DOM.

Playlist Dropbox sync is covered by `tests/js/playlist-sync.test.js`,
`tests/test_playlist_sync_routes.py`, and
`tests/e2e/music-playlist-sync.integration.spec.js`. The Playwright spec
uses the fake rclone server and the query paths
`folder/dev_test_music_playlists.json` and
`folder/dev_test_video_playlists.json`. It must not read or write
`dropbox_browser_music_playlists.json` or
`dropbox_browser_videos_playlists.json`. A later check on a running local
server uses `dropbox_browser/dev_test_music_playlists.json` and
`dropbox_browser/dev_test_video_playlists.json` only.

### Video e2e fixtures

Video-player integration tests may point `DROPBOX_BROWSER_E2E_FIXTURE` at a
Python fixture generator script. The integration harness executes that script
into its isolated temp root, lets it materialize binary test media on disk, and
then loads the returned JSON fixture description. After the shared media-library
wire-up, video e2es typically click **Load Current Folder** before selecting
tree rows (recursive library, not a flat live listing).

Playwright projects group e2e specs by feature area (see `playwright.config.js`):

| Project | Match | npm script |
|---------|-------|------------|
| `music` | `music-*.spec.js` | `npm run test:e2e:music` |
| `video` | `video-*.spec.js` | `npm run test:e2e:video` |
| `client-render` | `client-render.*.spec.js` | `npm run test:e2e:client-render` |

`tests/e2e/client-render.coverage-baseline.spec.js` uses the integration
server and `coverage-navigation.json` for held child recursion, a second
browser context, search-session demand, and one batch confirmation. It is
part of the client-render project. The Phase 0 measurements and coverage map
are in [the 2026-12-01 baseline](benchmarks/2026-12-01-m0-coverage-baseline.md).
The path contract is [canonical paths](canonical-paths.md); its round-trip
fixtures live in `tests/test_canonical_paths.py`.

Run only music-player e2es (library deep-poll + full player suite):

```powershell
npm run test:e2e:music
# equivalent:
npx playwright test --project=music
```

Individual files still work:

```powershell
npx playwright test tests/e2e/music-library.integration.spec.js
npx playwright test tests/e2e/music-player.integration.spec.js
```

Keep the split intentional:

- `tests/js/` for focused JavaScript behavior that does not need a full browser.
- `tests/e2e/` for end-to-end browser and server interactions.

## E2E deduplication (branch `e2e-dedup-faster`)

The Playwright suite went from 157 tests in 26 files to 133 tests in
24 files by removing duplicated behaviour, not coverage. PR review
then restored four checks (below) and a second conservative pass
folded eight more, landing at 131 tests in 25 files. Every removed
case either repeated an assertion already made by a kept test, or had
its assertions folded into a kept test (noted inline at each fold
site with an `e2e-dedup-faster` comment):

- Bottom-panel persistence was tested in three files; the mode matrix
  in `client-render.log-panel-persistence.spec.js` now runs in full only
  for `server-log`, with the startup-overwrite-sensitive cases kept for
  the other modes, and the duplicate in
  `client-render.horizontal-scrollbar.spec.js` was removed.
- `client-render.scroll-restore.spec.js`: Back/Forward/re-enter and
  reload/breadcrumb are sequential phases of two tests (8 → 5).
- `client-render.photo-map-preview.spec.js`: close-button and
  browser-history preview dismissal are two phases of one test (6 → 5).
- `support/video-subtitle-switch-suite.js`: the two Clear Cache tests
  are phases of one test; the recovery shard goes 11 → 10.
- Shared `media-pane-ui` helper checks run once in full, against the
  music player; the video file keeps the wide-divider check plus
  compact video-specific checks (see the PR-review restorations below).
- Static CSS/meta reads were folded onto a shared page load:
  `client-render.mobile-overscroll.spec.js` (4 → 2).
- The narrow-layout snapshots in `music-player.integration.spec.js`
  are phases of one test (the music file's test count drops by 4), and
  the format matrix from the deleted
  `music-formats.integration.spec.js` runs in
  `music-media-session.integration.spec.js`, which already used the
  same fixture and helpers.
- Removed as a superset: the first `video-subtitle-startup-wait` test
  (the kept test asserts the same subtitle-wait state plus full
  coverage).

Deliberately kept despite surface similarity: the two probe-cache
recovery tests (different server fallback branches), the
`sync-in-place-refresh` / `upload-refresh` pair (different fault
injection: HTTP 500 vs rclone throttling, different listing states),
and both media-session suites (opposite pane-hide behaviour).

### PR-review restorations (old → new mapping)

Four removals from the first pass were judged coverage losses on
review and are restored; the unit tests named in the first pass do not
exercise these integration paths.

| Removed in pass 1 | Restored as | Assertions / fixtures preserved |
| --- | --- | --- |
| Video playlist-column, context-menu and narrow-divider tests (`video-playback-small-layout`) | Column floors restored verbatim via `checkPlaylistColumnFloors` with the `video-playlist-column-widths` key and the assertion that `music-playlist-column-widths` is never written; context-menu and narrow-divider return as compact smokes (corner-flip clamp on `#video-playlist-context-menu`; two collapse drags via `paneLayout`) | Video DOM ids, video settings keys and initialization; exhaustive shared geometry stays music-only |
| Styled-font size-parity test (`video-subtitle-size-parity`) | Same test, same file (kept separate from the forced-burn-in test: different fixture file `styled-font.mkv`, own session-body assertion, both playbacks would still be paid inside one 240s budget) | Full ASS → SRT → sanitizer → FFmpeg → rendered-frame path; measured text-size ratio 0.75–1.33 vs overlay; `subtitle_display_height_px` in the forced session body |
| `client-render.row-height.spec.js` (folded into `virtualization`) | Spec restored verbatim with its `audio-downloads-long.json` fixture; the virtualization fold was reverted | Absolute 49px row height, uniform heights, `.status`/`.col-size`/`.col-date` `nowrap`, filename `title` attribute and visible text fidelity for the long filename |
| Browse-column cascade test (`client-render.smoke`) | Same test restored verbatim, with its `waitForBrowseColumnsFitted` helper | Successive 16px floors through real handles, drag past full exhaustion as a no-op, unchanged current/preferred widths after a viewport refit |

### Second pass (PR follow-up)

Seven further folds plus one investigated merge, all test-only. Each
row lists the surviving location and what had to be preserved; the
fault-injection, cold-start and persistence properties called out in
the review are noted explicitly.

| Old test | Surviving test / phase | Preserved |
| --- | --- | --- |
| upload-refresh: "in-place refresh right after an upload keeps Dropbox-only files when the first listing is throttled" | Phase 1 of "once Dropbox recovers, reloading shows the Dropbox listing again…" | Same single-fault arming (`armLsjsonFaultsAfterNextUpload(1)`); Dropbox-only row kept, upload `Synced`, local-only status, no warning — all asserted **before** any reload; phase 2 keeps the two healthy reloads. Persistent-throttling and initial local-only tests stay separate |
| smoke: "hiding the filter bar clears active filters and restores all rows" | Middle phase of "filter bar toggles from the top action row and persists" | Visible-state and hidden-state reload persistence (toggle test), filter fill → 1 row + `q=remote` URL, hide → 3 rows, `data-browse-filter-active=0`, `q` removed from URL |
| topbar: "column header row stays visible and aligned while main scrolls" | Trailing phases of "top bar shows only the breadcrumb title…" | 85px height, breadcrumb/toggle non-overlap, missing legacy `thead`, alignment at initial/middle/bottom scroll. Narrow/minimized, sorting and drag-extremes tests untouched |
| photo-map-preview: "returns to the grid and accepts another real member click" | Phase 3 of "restores the selected member after dismissing its full preview…" | The details-popup branch specifically: `Close preview` **inside the details** (not the overlay close) → details gone, `aria-pressed=false` → real click on a member → details visible, `aria-pressed=true` |
| smoke: "mode fetches and renders browse rows from the listing endpoint" | Phase 1 of "folder navigation uses history without a full page reload" | Title, `data-client-render`, endpoint attribute, no empty state, preview (`/file?`) and download links, zero page errors — all on the initial load, before navigation |
| smoke: "deep link loads the requested folder" | Phase 2 of the navigation test | A genuinely fresh `page.goto('/?path=folder')` (new document), URL/`data-current-folder-path`/`nested.txt` assertions — not warm in-app navigation |
| smoke: "ignores legacy sort and direction URL parameters" | Phase 3 of the navigation test | Cold `page.goto('/?sort=date&dir=desc')`; parameters stripped from the URL, `data-current-sort-key=name`, direction `asc`. No sort is changed earlier in the host test, so no persisted per-folder sort interferes |
| switch suite: "Space shortcut toggles playback…" + "controls stay visible and usable in fullscreen" | Single test "video controls and Space shortcut work in embedded and fullscreen modes without hijacking text inputs" (core shard 10 → 9) | One HLS-stub setup (`fragmentCount: 4, playlistFragmentCount: 5`), alpha playback + bravo queued; embedded Space, text-input exemption, fullscreen geometry/control state, fullscreen Space, loop/next/previous navigation, back-15 seek — in that order |

Discarded candidate: sharing one server across the four
`camera-uploads-large.json` specs (`file-search`, `virtualization`,
`horizontal-scrollbar`, `topbar-column-header`). Playwright isolates
spec files in separate workers, so sharing would need an external
daemon or merging the files. Measured on spzeni1, the four specs cost
6.0s / ~9s / 8.1s / 13.0s of test time in total and run on different
distributed lanes in parallel; server boot is only ~1–2s of each.
Merging them into one lane would serialize ~35s of tests to save
~4–6s of boots — a net wall-clock loss, plus cross-test state risk.

## Regression Workflow

When a regression can be represented in the test harness:

1. Add a focused unit test that reproduces the bad behavior.
2. Run that specific test and verify it fails for the expected reason.
3. Apply the smallest fix that addresses the regression.
4. Rerun the specific test and verify it passes.
5. Run the relevant test group.
6. Run the full suite before checkin/commit or for broad/shared changes.

Do not rely only on browser/manual verification for regressions that can be
represented with fake rclone and isolated temp/cache paths.

## Test Support

Shared test helpers live in `tests/support.py` and `tests/app_test_support.py`.

Useful helpers:

- `SimulatedRclone`
- `SimulatedLsjsonResponse`
- `TestServer`
- `IsolatedPathsTestCase`
- `wait_until`
- `remote_file_item`
- `remote_dir_item`

`IsolatedPathsTestCase.read_trace_events()` reads the isolated worker JSONL
trace log for background-worker assertions.

For feature-specific behavior, see [Browse UI](browse-ui.md),
[Music Player](music-player.md), [Photo Map](photo-map.md),
[Media Caches](media-caches.md), and [Video Player](video-player.md).

## Compile/Smoke Checks

Useful quick checks:

```powershell
python -m py_compile dropbox_browser.py
python -m compileall -q dropbox_browser.py dropbox_browser
python dropbox_browser.py --help
```

If starting the server from an agent shell, use a hidden background process and
verify the root URL returns HTTP 200:

```powershell
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/ -TimeoutSec 30
```

## Multi-cloud test topology (Phases 3–7)

Local + Dropbox + Google Drive simultaneously configured is the normal integration/E2E topology (using simulated `fake_rclone` remotes and disposable temp roots, never production data):

- `tests/test_phase3_ui_and_priority.py` — multi-backend browse shell, tier-1/tier-2 preemption, GDrive web folder links, and inactive-cloud cached lookup.
- `tests/test_phase4_generalized_sync.py` — all 6 sync directions (`Local`/`Dropbox`/`GDrive`), write gates, `confirm_token` revalidation, batch ancestor caching, and no-delete guarantees.
- `tests/test_phase5a_media_search_parity.py` — backend-aware search, media libraries, thumbnails, Photo Map, pinned playback, and real-media HLS/range streaming.
- `tests/test_phase5b_playlists.py` & `tests/e2e/music-phase5b-shared-playlists.integration.spec.js` — portable v2 playlists, Recent v2 backend attribution, independent `PlaylistSyncBackend`, validated Local pull fallback, explicit local-only offline save, and same-size reorder-only `force_overwrite=1` Push.
- `tests/test_phase6_artifact_caches.py` — strong typed content identity, unlike-hash isolation, copy provenance, invalidation, `X-Content-Identity`, and cross-backend thumbnail/video/Photo Map/waveform caches.
- `tests/test_phase7_engineering_readiness.py` — fourth fictional backend (`s3archive`) extensibility, access control, traversal rejection, and no upload/server-delete enforcement.
- See [Phase 7 Human Testing Guide](phase7-human-testing.md) for live real-provider human test steps.

## Live Read-Only Chaos Monkey Suite (`tools/live_chaos_monkey.mjs`)

For real-world verification against live `dropbox:` and `gdrive:` `/Camera Uploads`
(27k+ / 11k+ files), use the reusable read-only chaos monkey runner in
[`tools/live_chaos_monkey.mjs`](../tools/live_chaos_monkey.mjs). A canonical
backup of the runner and its usage notes is stored on Dropbox under
`dropbox:dropbox_browser/live_chaos_monkey/`.

### Setup & Prerequisites (With Dropbox Access)

If asked to run or resume the live chaos monkey process on a machine with
Dropbox (`rclone`) access:

1. **Verify dependencies and `rclone` access:**
   - Ensure the local tool pack is installed (`run\win\setup_exe.bat`) and
     Node/Playwright packages are installed (`npm install`; add
     `npx playwright install chromium` if running standalone headless without
     `--cdp`).
   - Confirm `config_local.json` points at the configured `dropbox:` (and
     optional `gdrive:`) remotes and verify `rclone` can reach Dropbox:
     ```powershell
     # Use Temp\rclone_spotcobuild.exe if testing custom backend changes/thumbnail RPCs,
     # or the default rclone from .tools\windows-x64\rclone\rclone.exe:
     .\Temp\rclone_spotcobuild.exe lsjson -- dropbox:dropbox_browser/live_chaos_monkey
     ```
2. **Pull or sync the chaos runner from Dropbox (if missing or on a fresh checkout):**
   ```powershell
   .\Temp\rclone_spotcobuild.exe copyto -- dropbox:dropbox_browser/live_chaos_monkey/live_chaos_monkey.mjs tools/live_chaos_monkey.mjs
   ```
   *(If you expand `tools/live_chaos_monkey.mjs` with new scenarios, update the
   backup copy in `dropbox:dropbox_browser/live_chaos_monkey/` only — never write
   to any other Dropbox folder.)*
3. **Start the live local server against real remotes:**
   ```powershell
   # With custom rclone_spotcobuild (recommended for cursor-delta & cloud thumbnails):
   run\win\run_server.bat --rclone Temp\rclone_spotcobuild.exe --port 8000
   # Or standard launcher:
   run\win\run.bat
   ```
   Confirm `http://127.0.0.1:8000/` responds HTTP 200 before starting the run.
4. **Execute the read-only chaos monkey suite:**
   ```powershell
   # Standalone headless Chromium against the running live server:
   node tools/live_chaos_monkey.mjs --url http://127.0.0.1:8000 --path "Camera Uploads" --soak-ms 6000 --json-out Temp/live_chaos_report.json

   # Or attach directly to an already-open Brave/Chromium CDP session:
   node tools/live_chaos_monkey.mjs --cdp http://127.0.0.1:9222 --path "Camera Uploads" --soak-ms 6000 --json-out Temp/live_chaos_report.json
   ```
5. **Triage & lock down any live failure:**
   - Inspect `Temp/live_chaos_report.json` and the server logs (`Temp/runs/<run-id>/`)
     for any non-zero failures, HTTP `5xx`, soak loops, or hung thumbnails.
   - Reproduce and fix the root cause, add a focused automated Python/JS/Playwright
     regression test, restart the live server, and re-run until all 9/9 scenarios
     pass cleanly.

### Chaos Monkey Interaction Principles (Human Speed & Obvious UI Actions)

All live Chaos Monkey suites (`tools/live_chaos_monkey.mjs`, `tools/live_chaos_camera_uploads_perf.mjs`, and `tools/live_chaos_video_player.mjs`) must follow two strict interaction rules:

1. **Human speed**: Perform clicks, typing, scrolling, track switches, episode skips, and scrubbing at realistic human pacing (e.g., pausing ~0.6–1.8 s between deliberate UI actions, typing with human keystroke delays, and letting playback or loaded views run for a few seconds before reacting). Do not fire machine-speed bursts (100–350 ms synthetic loops) that no human could produce unless specifically reproducing a documented user double-click/impatient-skip behavior.
2. **Obvious human UI interactions**: Always drive visible UI controls the way a user does — hover over overlays before clicking hidden transport controls, click or drag directly on `#video-progress-slider` using real mouse pointer coordinates, type into visible inputs, select dropdown options, click real buttons/links, and scroll the real viewport. Never bypass UI chrome with private JS internals, synthetic `dispatchEvent` slider hacks, or hit-test-bypassing `{ force: true }` clicks on obscured controls.

### Hard Read-Only Safeguard

The runner installs a Playwright network interceptor that aborts and fails the
run immediately if any request attempts to hit `/sync`, `/sync-batch`,
`/sync-batch-plan`, `/upload`, or `/local-only-delete-bat`. It exercises
client-side navigation, thumbnails, sorting, filtering, refreshes, and read-only
panes only; it never modifies remote or local user files.

### Scenarios Covered

1. **Initial load & budgets** — windowed compact-v2 wire payload (`<40 KB` compressed / `<90 KB` decoded), bounded DOM pool, initial visible thumbnails (`naturalWidth > 0`), and initial idle soak.
2. **Human-jitter scrubbing & bottom reachability** — erratic scrollbar jumps/reversals across 0–100%, LRU window cache cap (`<= 12`), exact last row (`rowCount - 1`) mounted at `maxScroll`, and deep thumbnail settlement.
3. **Real UI sort bursts & filter jitter** — clicks real column sort headers in rapid bursts, opens `#browse-filter-toggle`, types with jitter into `#browse-filter-query`, filters by type, clicks `#browse-filter-reset`, and hides filters.
4. **Real UI `↻ refresh` button (`POST /refresh-cache` → `refresh=1`) + quiet-settle soak** — clicks the actual `#refresh-cache` button (never bypassing UI chrome via internal JS APIs), dwells idle (`--soak-ms`, default 6 s) asserting `browseInPlaceRefreshCount` stays constant, `/folder-info` stays quiet, and visible thumbnails load without `ERR_ABORTED` churn, then verifies deep-scroll (50%) in-place refresh preserves scroll offset and loads page 0 cleanly on jump-to-top.
5. **Multi-backend peer switching + soak** — switches `#browse-backend-select` across `dropbox`, `gdrive`, and `local`, toggles `Active only`, verifies live GDrive cloud thumbnails, opens/closes deep status popovers, rapidly bounces backends, and soaks idle.
6. **Concurrent multi-subsystem stress** — opens Photo Map (`#bottom-pane-mode = photo-map`) and leaves it actively scanning while clicking `#refresh-cache`, scrolling deep, and running a 6 s concurrent soak.
7. **Keyboard navigation & deep `reveal=`** — `ArrowDown`, `PageDown`, `End` (exact last row keeps focus, never drops to `BODY`), `Home` (returns to row `0`), and direct `reveal=` URL navigation.
8. **History navigation chaos & mobile viewport** — real parent (`#browse-up-level`)/sibling folder navigation, rapid browser `Back` bounces, and narrow (`390×844`) viewport scrubbing.
9. **Global audit** — zero JS/page errors, zero HTTP `5xx`, and zero read-only safeguard violations.

## Video Player Live Read-Only Chaos Monkey (`tools/live_chaos_video_player.mjs`)

For real-world browser verification of video playback, forced ASS burn-in, PGS bitmap burn-in, dual-audio switching, human-speed scrubbing, episode skipping, and mobile viewport behavior against live `gdrive:` `/anime` folders, use [`tools/live_chaos_video_player.mjs`](../tools/live_chaos_video_player.mjs):

```bash
node tools/live_chaos_video_player.mjs --url http://127.0.0.1:8000 --backend gdrive --path "anime/[bonkai77] Eureka Seven [BD-1080p] [DUAL-AUDIO] [x265] [HEVC] [AAC] [10bit] {FILTERED}" --json-out Temp/video_chaos_report.json
```

It follows the **Human Speed & Obvious UI Actions** principles above (hovering `#video-playback-stage` to reveal controls, clicking real `#video-progress-slider` coordinates with mouse pointer events, typing at human cadence, and pausing/watching at human intervals), enforces the same network-level read-only safeguard (blocking `/sync`, `/sync-batch`, `/sync-batch-plan`, `/upload`, `/local-only-delete-bat`, and playlist push routes), and exercises 9 real-UI scenarios:
1. Open Video Player on `gdrive`, load recursive library (`#video-library-load`), expand folders, and queue a multi-episode playlist via real context-menu clicks.
2. Open Tracks, enable Force ASS Burn-In, double-click episode 1, verify real `<video>` frame advancement across a 5 s watch window, trimmed probe waterfall (zero blocking `HEAD /file` before `/probe`), and zero WebVTT sidecar storm.
3. Human-speed transport & scrubbing: hover to reveal controls, click `+15s`/`-15s` buttons, click real positions along `#video-progress-slider` (OP skip and mid-episode jumps), and verify clean session teardown and playback recovery.
4. Dual-audio track switching, subtitle track switching (`Off → PGS → ASS`), and live Subtitle Style typing/apply/reset (`font-size`, background box).
5. Human-paced Next/Previous episode browsing (clicking Next, Next, Previous with realistic reaction pauses and verifying final-track playback and zero leaked sessions).
6. `Space` play/pause shortcut (with text-input exemption), full-window enter/exit via real button clicks, and mobile portrait (`390×844`) layout + real pointer scrub on `#video-progress-slider`.
7. WebVTT opt-out toggle and restore to forced burn-in.
8. Debug Clear Cache, bottom-pane switch teardown, quiet-settle soak, recovery playback, and post-unload server session leak audit (`session_count === 0`).
9. Global audit: zero JS/console errors, zero HTTP `5xx`, zero unexpected `4xx`, and zero read-only violations.

## Photo Map Live Read-Only Chaos Monkey (`tools/live_chaos_photo_map.mjs`)

For real-world browser verification of Photo Map on both PC (`1280×820`) and mobile (`390×844` + `390×664` touch emulation), use [`tools/live_chaos_photo_map.mjs`](../tools/live_chaos_photo_map.mjs):

```bash
node tools/live_chaos_photo_map.mjs --mode both --url http://127.0.0.1:8000 --path "Camera Uploads" --json-out Temp/photo_map_chaos_report.json
node tools/live_chaos_photo_map.mjs --mode pc --url http://127.0.0.1:8000 --path "Camera Uploads"
node tools/live_chaos_photo_map.mjs --mode mobile --url http://127.0.0.1:8000 --path "Camera Uploads"
```

It enforces the same read-only network safeguard and human-paced real UI interaction rules, verifying lazy load & geolocation centering, cluster drill-down and pan/zoom, large grouped pin member selection & viewport bounds (including mobile `390×664` resize), full-preview overlay open/close restore, toolbar grouping/date-range/reload controls, tab teardown & quiet soak, and global error/5xx audit.
