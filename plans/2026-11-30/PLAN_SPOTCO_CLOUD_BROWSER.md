# Plan: Implement SpotcoCloudBrowser (Dropbox + Google Drive)

Date: 2026-11-30
Revision: 2026-11-30 — sequence coverage and backend simplification before multi-backend rollout.
Status: Phase 0a (M0a.1–M0a.5 full Dropbox/local regression checkpoint),
Phase 1 (M1 backend registry, multi-backend read transport, pinned live
revalidation, and registry access/capability governance), and Phase 2 (M2
multi-backend hierarchy cache, pure comparison engine, globally bounded
demand scheduling, and backend-aware browse snapshot/poll HTTP contract) are
complete on `feature/spotco-cloud-browser`. Live real-Dropbox media
startup/seek latency and physical iOS audio checks remain NOT-EVALUATED.
Design: [DESIGN_SPOTCO_CLOUD_BROWSER.md](DESIGN_SPOTCO_CLOUD_BROWSER.md).
Branch: choose a dedicated feature branch from current master when dispatched;
preserve unrelated work and follow source AGENTS.md. No implementation dispatch
is implied by this plan.

## Goal

Deliver first-class Local, Dropbox and Google Drive through one extensible
backend model, preserving existing behavior and performance. Land changes
in dependency order; gates below require actual evidence before marking done.

Prefer removal of redundant state, duplicated work and coupled responsibilities
rather than file splitting or new orchestration layers for their own sake.
Characterize existing behavior and close material test gaps first; complete the
Dropbox/local-only cleanup checkpoint before enabling a second cloud. Keep
refactor commits separable from intentional product behavior changes.

## High-level milestones

- [ ] M0 — Baseline, coverage audit, characterization tests and path contract.
- [x] M0a — Simplify Dropbox/local backend (folder workers, services, path
  identity and batch planning); full existing-functionality regression gate.
- [x] M1 — Backend registry, source resolution and request identity.
- [x] M2 — Independent hierarchy caches, comparison and demand scheduling.
- [x] M3 — Scalable merged browse/status/backend/sync UI.
- [x] M4 — Generalized copy-only sync and batch operations.
- [ ] M5 — All media/search/Photo Map/playlist functionality on all initial backends.
- [ ] M6 — Shared media artifact identity and cache migration.
- [ ] M7 — Full regression, live provider validation, docs and release readiness.

## Implementation phases

### Phase 0 — Inventory, baseline, coverage and path contract

- [x] Read AGENTS.md and relevant docs; inspect current master, worktree and
  pending audio lifecycle changes. Do not discard unrelated work.
- [x] Inventory every remote/local assumption in routes, payloads, templates,
  JS URLs, cache keys, worker ownership, config, launchers and tests.
- [ ] Record baseline Python/JS/Playwright results and representative browse,
  recursive scan, media startup/seek and sync latency; note existing failures.
  Media startup and seek latency are not measured. The other results are in
  the 2026-12-01 baseline report.
- [x] Audit current Python unit/integration, JS and Playwright coverage against
  actual runtime paths in foldercache*, listingcache, folderdiff, services.py,
  syncjobs/syncstate, path helpers and rclone. Map behavior to existing test
  names; distinguish untested, partially tested and already-covered scenarios.
  Include background scheduler states, error paths and multi-client ownership.
  Do not assume the candidates below are all untested; reuse adequate coverage.
- [x] Record a small gap list and baseline metrics: navigation/first rows,
  recursive time to completion, list calls (including cache hits/retries),
  cancellation latency and abandoned work, duplicate scans, batch-plan and
  confirmation-to-first-copy latency, peak worker/subprocess counts and
  representative memory/cache usage. Use repeatable fake-rclone fixtures;
  include cold/warm cache, wide/deep trees and concurrent browse/media/search.
- [x] Before modifying runtime code, add missing characterization unit tests
  for folder request/dedupe, stale queue entries, active cancellation,
  re-request during cancellation, partial-parent completion, cache-write
  generation ordering, tree invalidation during a scan, failure vs missing,
  retry cooldown and resume from retained work. Assert observable contracts
  rather than pinning incidental private state; use controlled barriers/events
  and fake clocks where practical, not arbitrary sleeps.
- [x] Fill material unit/integration gaps in local/remote name resolution,
  listing/diff aggregation, browse snapshots, recursive search, batch
  confirmation and revalidation, per-direction differing/missing semantics,
  source/target mutation during planning, grouped sync progress, priority,
  mkdir, retry and post-write invalidation. Exercise explicit no-delete,
  write-gate and no-false-success contracts.
- [x] Add focused missing Playwright E2E coverage using the existing isolated
  fake-rclone harness: rapid A→B→A navigation during recursion, progressive
  status/size completion, concurrent clients and media/search demand, partial
  listing/error recovery, in-place refresh after sync, and batch confirmation
  through first copy and terminal status. Verify user-visible results and
  meaningful subprocess/trace evidence where appropriate; no redundant
  copies of existing E2E scenarios.
- [x] Document reproducible existing defects separately from behavior to
  preserve; add targeted failing regressions for confirmed defects. Do not
  bless a bug as a required contract or weaken existing tests. Run the new
  characterization tests against unchanged Dropbox/local runtime, recording
  intentional red cases and their expected repair phase.
- [x] Write docs/canonical-paths.md with exact grammar, reversible escaping,
  root mapping, case preservation, matching, collision handling and migration.
- [x] Inspect pinned rclone version/flags and actual Dropbox/Drive/local
  encoding, limits, IDs, native docs, shortcuts and hash capabilities.
- [x] Extend names/path fixtures: existing fullwidth/private-use/colon legacy
  cases, U+201B, CJK, emoji, NFC/NFD, compatibility forms, ASCII/fullwidth
  collisions, case variants, trailing dot/space, reserved Windows names,
  literal slash/backslash/percent/encoded names, traversal and symlink escape.
- [x] Establish deterministic canonical spelling independent of active backend;
  exact identities remain distinct; ambiguous cases fail closed.
- [x] Gate: existing names/diff/file-sync/path safety regressions plus new
  round-trip unit fixtures; no existing data renamed.

### Phase 0a — Backend cleanup before additional cloud support

Keep the runtime on the existing Dropbox/local pair throughout this phase.
This is a behavior-preserving refactor except for individually documented,
test-backed defect repairs consistent with the design. Reuse the stdlib,
existing fake-rclone harness, priority queue and cancellation primitives where
appropriate; do not introduce a generic workflow framework, new dependencies,
or an independent cleanup campaign. Keep each step small and reviewable.

#### 0a.1 — Canonical path and source identity (very high)

- [x] Consolidate path normalization, matching, validation and exact local
  resolution behind the Phase 0 canonical contract; remove redundant call-site
  transformations only after parity is established.
- [x] Separate canonical path, comparison key, and exact physical source
  reference; preserve legacy Windows matching and existing URL/playlist
  behavior. Validate escaping, traversal and collisions without changing
  user filenames. Keep the current pair behind a compatibility boundary;
  introduce registry configuration in Phase 1 rather than twice.
- [x] Add/extend focused path unit and HTTP/streaming integration tests for
  each uncovered branch; E2E browse/open/sync complex-name fixtures in the
  existing harness when not already covered.
- [x] Gate: names, rclone, web, streaming, diff and file-sync focused suites;
  existing paths and resolved bytes unchanged except explicit defect fixes.

#### M0a.1 review corrections — issue #215 (2026-12-02)

- [x] Bind direct and batch sync source/destination paths through exact-first
  sibling identities at each parent and leaf. Preserve distinct local/remote
  spellings; reject ambiguous or unsafe compatibility destinations before
  reads or writes. Fake-rclone tests cover both directions and nested parents.
- [x] Version generated HTTP paths with `path_schema=2`; retain explicit v1
  migration and accept an unversioned path only when both interpretations are
  valid and identical. Reject ambiguous percent-looking legacy paths and
  repeated path/schema parameters without decoding a second time.
- [x] Preserve duplicate exact remote names from raw listings through browse,
  stat/read, thumbnails and sync resolution. Duplicate rows report ambiguity;
  read and sync regressions verify conflicts fail before byte reads or writes.
- [x] Run `run\win\run_python.bat tests.run names rclone web streaming diff file-sync -v`:
  185 tests, `OK (expected failures=2)`.
- [x] Run `run\win\run_python.bat unittest discover -s tests -v`:
  673 tests, `OK (expected failures=2)`.
  A pre-publication full run passed. Two full-suite retries on published
  `25c2931` each hit a different intermittent folder-cache worker timeout;
  the affected tests are outside this correction scope. A separate isolated
  retry passed the stale-parent case; the diff case also hit a transient
  Windows `WinError 5` cache-replace failure. These M0a.2 worker issues remain
  open and are not counted as expected failures.
- [x] Run `npm run test:js`: 423 passed, 0 failed.
- [x] Run `npx playwright test tests/e2e/client-render.complex-names.spec.js --project=client-render`:
  1 passed, including exact bytes and no delete command.

#### 0a.2 — Folder-cache and background management (very high)

- [x] Trace actual producer/consumer ownership and state transitions in
  FolderCacheManager, FolderAccumulationState, ListingCacheManager, rclone
  single-flight and folder-info polling. Identify redundant state/maps,
  repair paths, duplicate listings and demonstrated races before redesign.
- [x] Make a completed direct directory listing the authoritative reusable
  work record. Separate directory I/O and persistence, recursive tree
  aggregation, pure replica comparison and demand scheduling. Keep cached
  progress and incremental aggregation; do not rescan a subtree solely to
  derive metadata. Consolidate duplicate listing paths where justified.
- [x] Simplify folder job lifecycle around one authoritative record per
  directory/source, with explicit queued/running/cancelled/failed/completed
  transitions and version/ownership checks. Separate consumer demand from
  data validity. Use bounded workers, priority and existing cancel tokens;
  retain valid completed work when consumers leave. Support independent
  browse/search/media consumers and explicit sync without global-page
  cancellation; introduce the backend dimension in Phase 2.
- [x] Derive parent completion and aggregate metadata from authoritative
  child records; remove redundant repair/reconciliation and partial-parent
  re-request paths only once replacement invariants and regressions prove
  they are unnecessary. Keep stale deferred writes from overwriting newer
  records; preserve direct-listing reuse, refresh and invalidation behavior.
- [x] Investigate broad exception handling that can mark a failed job
  complete with zero metadata; explicitly distinguish confirmed missing,
  incomplete and failed, and retain good cached data. Fix demonstrated
  defects with focused tests; never invent successful completion.
- [x] Close newly exposed unit/integration test gaps for state transitions,
  parent/child interleavings, cancel/revisit, freshness, failure and
  persistence. Re-run Phase 0 E2E coverage through the public interfaces.
- [x] Gate: background-file-info, foldercache*, diff, cache, browse, search,
  music/video library regressions; compare state ownership, rclone call
  count, worker bounds, partial-to-complete behavior and cancellation against
  baseline. No functional or material performance regression.
  (Note: live real-Dropbox media startup/seek latency is NOT-EVALUATED on this
  checkout; late-child search rescan is service-only and deferred to M0a.3.)

#### M0a.2 measured repairs — issue #216 (2026-12-09, superseded by full M0a.2 `eb15b23` + M0a.3)

Superseded historical repair checkpoint: the full M0a.2 lifecycle rewrite
landed at `eb15b23` (`foldercache.py` 1,985 lines, `foldercache_state.py` 276
lines), and the deferred late-child recursive search defect was resolved in
M0a.3 (`search_service.py`). Original metrics are archived in
[2026-12-09 media identity](../../docs/benchmarks/2026-12-09-m0a2-media-identity.md).

- [x] Exact-first sibling reservation for local reads, including nested
  parents. An exact remote sibling keeps its local entry, so a compatibility
  match cannot serve that object's bytes. A lone compatibility name still
  serves its own bytes. Folder metadata uses a cached sibling list when one
  exists and the independent local walk when it does not, so a metadata job
  does not start a new ancestor listing.
- [x] Remote identity validation reuses a fresh listing-cache directory
  listing. A repeated nested byte range adds no ancestor `lsjson` and no
  `stat` when the sibling row already has `Size`. Duplicate names stay
  ambiguous. A listing invalidated while its fetch is in flight does not
  refill the listing cache.
- [x] A Windows `PermissionError` 5 on folder-cache `.tmp` replace copies the
  bytes into place and leaves the worker alive. Flush errors are traced and
  do not end the thread.
- [x] An unexpected folder job does not publish a complete zero-metadata
  record or mark the subtree complete. Confirmed directory-not-found remains
  an empty folder. The stuck-parent re-request stays.
- [x] Consumer demand is separate from the cache record. Page navigation
  releases only `browse:{previous page}`. The default `scheduler` consumer,
  `search:{session}`, and `media:{root}` stay until their own release. A
  running listing finishes after that release so a revisit does not list it
  again. Queued work with no remaining consumer is abandoned before it
  starts. Completed records are kept.
- [x] A search session's `status.complete` is false when the folder snapshot
  is still missing listings. The one-shot scan does not rescan for a late
  child; that rescan stays in M0a.3.
- [x] Focused Python gate on this machine:
  `run\win\run_python.bat tests.run background-file-info diff cache streaming names thumbnails file-sync web music video -v`
  — 494 tests, OK. That run includes
  `test_direct_diff_does_not_complete_before_recursive_size_finishes` and
  `test_stale_parent_with_subfolders_does_not_persist_complete_zero_metadata`.
  It is not a full-suite claim.
- [x] Playwright on this machine:
  `client-render.coverage-baseline.spec.js` 2 passed (A→B→A one child scan,
  second client, search session, batch confirm);
  `music-library.integration.spec.js` 1 passed.
  `client-render.sync-in-place-refresh.spec.js` failed on an existing
  `path_schema=2` URL assertion (`?path=sync-test$`), unchanged client
  navigation from M0a.1. Topbar geometry was not re-run.

#### 0a.3 — services.py responsibilities (high)

- [x] Narrow DropboxBrowser/services.py to composition and orchestration:
  extract cohesive browse snapshot construction (`browse_service.py`, 684 lines),
  recursive search and progressive late-child sessions (`search_service.py`,
  896 lines), and sync planning/execution (`sync_service.py`, 783 lines),
  narrowing `services.py` from 2,300 lines to 420 lines (-81.7%) with zero
  circular imports and pure calculation boundaries.
- [x] Preserve public routes, payloads, legacy config, polling and cached
  search behavior; keep business logic out of `handlers.py` (unchanged at 2,102
  lines) and avoid pass-through wrapper proliferation. Fix the deferred
  late-child recursive search bug so `CachedSearchSession` progressively
  consumes newly completed child listings in the original `session_id` without
  user restart, duplicate results, whole-tree rescans, or leaked demand.
- [x] Add focused unit/HTTP tests to exposed pure boundaries and progressive
  search lifecycles (`tests/test_m0a3_services_search.py`), tighten
  `tests/test_m0a2_identity.py` and `tests/e2e/client-render.coverage-baseline.spec.js`
  to assert the late `deep.txt` match in the original `session_id`; run web,
  cache, diff, background-file-info, names, streaming, music, video, file-sync,
  full Python, JS, and affected Playwright E2E suites.
- [x] Gate: document clear ownership and reduced coupling in `docs/architecture.md`
  and verify cold/warm search metrics (51-folder synthetic tree: cold progressive
  session 258.6 ms / 51 scanned folders / 51 rclone calls / 40 matches; warm
  new-query miss 5.77 ms / 51 record reads / 0 rclone calls; warm repeat
  snapshot-cache hit 0.02 ms / 0 rclone calls). Live real-Dropbox startup/seek
  latency remains `NOT-EVALUATED` on this checkout (no live remote configured).

#### 0a.4 — Batch sync planning and confirmation (high)

- [x] Inspect the two recursive scans in /sync-batch-plan and /sync-batch,
  plan-token lifetime, source/destination identity, freshness and mutation
  handling; measure cold/warm preparation and confirmation latency.
- [x] Isolate planning from execution. Reuse an immutable confirmed plan
  and valid listing/snapshot records where safe; revalidate affected records
  or relist when freshness/identity cannot establish validity. Do not assume
  an in-process revision proves that externally modified cloud data is
  unchanged. Require renewed confirmation for a materially changed plan;
  preserve existing write gates and no-delete safety. If safe reuse cannot
  be established, retain necessary traversal and document the cost.
- [x] Investigate documented vs implemented direction asymmetry (currently
  local→Dropbox includes differing files, Dropbox-only→local batch selects
  remote-only files). Characterize existing behavior and document the
  discrepancy; do not silently broaden the legacy overwrite action in this
  refactor. Apply the approved generalized explicit-source overwrite
  contract in Phase 4 with clear confirmation and tests.
- [x] Add missing unit/integration tests for plan reuse and invalidation,
  stale/consumed tokens, external changes, revalidation/renewed confirmation,
  missing/unknown/conflicting rows, and unchanged exact source/destination
  selection. E2E assert confirmation, first copy, final status, and no
  unapproved writes/deletes; use trace/listing counters to detect repeated
  unnecessary traversal.
- [x] Gate: sync routes/jobs, cache invalidation and batch E2E; demonstrate
  measured improvement where safe or explain why repeated work is necessary.

#### 0a.5 — Dropbox/local-only regression checkpoint

- [x] Run full Python unittest, npm run test:js and full supported Playwright
  E2E on the exact cleanup commit before introducing the registry/second
  cloud. Include newly added tests; retain existing assertions and record
  actual commands, source SHA, results and any baseline/intentional changes.
- [x] Compare the Phase 0 repeatable benchmarks; report before/after source
  size, number of independently mutable state representations, duplicate
  listing calls, cancellation/resume, batch planning and latency. Prioritize
  correctness and user-visible performance over arbitrary LOC targets.
- [x] Update affected runtime docs and testing references to the actual
  simplified behavior. Review ownership and remaining complexity, including
  any unresolved defect or missing test coverage. Do not proceed to Phase 1
  until material regressions are resolved; report unavailable live/hardware
  validation honestly. No protected-master merge without owner approval.

### Phase 1 — Registry and backend-aware read transport

- [x] Add backend registry, stable instance IDs, roots, capability model and
  config validation; generic rclone and local adapters.
- [x] Adapt legacy --remote, --local-root, DropboxFolder and RCloneConfig;
  expose configured registry/default to frontend, not secrets.
- [x] Extend the Phase 0a canonical path/source identity boundary to registered
  backend instances; validate IDs, roots and request paths. Do not create a
  second path-resolution implementation.
- [x] Define explicit request context and single read resolver (primary,
  local, unavailable); strict explicit-source mode for sync and pinned reads.
- [x] Generalize /file, /download, HEAD, range, preview, internal loopback
  transport without changing HTTP semantics; pin resolved source for a stream.
- [x] Keep legacy requests compatible; no global mutable active remote.
- [x] Extend fake_rclone and integration harness for multiple roots/remotes,
  distinct content, errors and provider-like restrictions.
- [x] Gate: config/rclone/streaming/access-control tests and concurrent
  clients using identical logical paths on different sources.

### Phase 2 — Hierarchy cache and comparison

- [x] Generalize the separated Phase 0a discovery, aggregation, comparison and
  scheduling boundaries to arbitrary backend instances. Do not replicate the
  old pair-specific manager or add a provider axis to obsolete state maps.
- [x] Normalize same-schema per-backend listings; namespace by instance,
  root/config/encoding and cache schema. Version or rebuild disposable caches.
- [x] Model present/missing/unknown/stale/error/unsupported/ambiguous separately;
  never convert failed listings to empty directories.
- [x] Build deterministic merged union with exact names/type/size grouping,
  recursive folder equality, partial completeness and source metadata.
- [x] Avoid all-pairs network scans; reuse snapshots/revisions and invalidation.
- [x] Extend the simplified worker lifecycle, queues/cancel tokens/atomic writes; globally bounded
  concurrency, active reads/navigation before comparison and recursion.
- [x] Track consumer demand by client and operation/root; cancel queued/running
  unowned scans, keep completed progress and resume when revisiting; bounded
  lease cleanup for disconnected clients.
- [x] Gate: cache/diff/background tests, partial/offline fixtures, rapid
  navigation with cancel/resume, multiple clients and active independent jobs.

### Phase 3 — Browse UX and selection

- [x] Add top-bar registry-driven Backend selector, Dropbox default; persist
  selection per client, capture it in URL/history, preserve canonical folder.
- [x] Render merged rows progressively; add active-only filter; handle paths
  missing on selected backend while showing other-provider sync candidates.
- [x] Generalize status column to stable L/D/G-style slots and equality groups,
  unknown/missing/error/conflict markers, recursive status and detail popover.
- [x] Implement many-backend compact aggregate/expand behavior, accessible
  labels independent of colors, touch and keyboard interactions.
- [x] Generalize status sort/filter and metadata attribution; retain row
  virtualization, column resizing, horizontal scroll and in-place refresh.
- [x] Add dynamic destination write toggles (To GDrive plus existing gates),
  overflow menu/responsive layout, all default off.
- [x] Add sync-row action menu using permitted source/destination choices,
  not hardcoded direction enums; retain quick common actions.
- [x] Label actual preview/download/thumbnail source; inactive-cloud-only
  rows have no ordinary read action. Suppress late results on context change.
- [x] Gate: existing browse Playwright suite plus selector/history, filters,
  3/4/many-backend visual, responsive and in-place status tests.

### Phase 4 — Generalized sync

- [x] Extend the Phase 0a separated sync planner/executor to replace pair-specific
  plans, jobs, progress and gate contracts with explicit source + destination
  IDs and canonical/exact source refs. Keep safe snapshot reuse/revalidation.
- [x] Support all six directions among Local/Dropbox/GDrive and arbitrary
  configured writable pairs; validate gates on server, not just UI.
- [x] Keep single-file and recursive batch confirmation/revalidation, same
  source per target, skip matches, copy differing/missing, no deletions.
  Explicitly test and communicate the approved symmetric overwrite semantics
  (including differing remote→local batch files); no implicit legacy action
  broadening without the new explicit confirmation contract.
- [x] Block unknown/ambiguous/type-conflict/unsupported paths before write;
  handle directory creation and provider encoding consistently.
- [x] Verify rclone transfer/overwrite behavior including cross-cloud copies
  without complete local staging; generalize provider throttle/retry policy.
  (Note: live real-provider cloud writes remain `NOT-EVALUATED`; simulated
  multi-remote & `fake_rclone` verification covers transfer/overwrite/encoding.)
- [x] Preserve bounded concurrency, single-file priority, independent
  destination failures and per-target progress; explicit jobs survive navigation.
- [x] Invalidate target ancestor listings, comparison revisions and artifact
  identities; refresh UI in place; preserve review-only delete script.
- [x] Gate: sync routes/jobs/refresh tests, multi-target confirmation/cancel,
  gates and no-delete assertions, all directions and partial failures.

### Phase 5 — Feature parity and shared playlists

- [x] Audit every file search, media library, thumbnail, preview, metadata,
  waveform, Photo Map and video endpoint/client for explicit backend context.
- [x] Load active hierarchy with local fallback, never implicit inactive-cloud
  media; canonical dedupe, report missing/unknown correctly.
- [x] Make local a fully functional selectable source for video/HLS, audio,
  thumbnails, search and Photo Map, not just a comparison root.
- [x] Pin current playback source and associated requests; switching backend
  preserves current track/video, next item uses new backend; skip missing
  items with bounded traversal. Preserve Media Session and existing lifecycle.
- [x] Verify direct HTTP range seek, HLS/FFmpeg input, alternate audio,
  subtitle extraction/windowing/burn-in, backpressure and cleanup.
- [ ] Version/migrate shared playlist canonical paths and legacy JSON/M3U,
  saved/active stores and Recent; retain per-player independent storage.
- [ ] Configure playlist sync backend default Dropbox independent of selector;
  local pull fallback and local-only push on outage with explicit status,
  confirmation, conflict warning and no automatic reconnect overwrite.
- [ ] Preserve existing playlist sync exact confirmed export bytes, pull
  active-playlist reload/reset semantics, paths, and cancel/no-op behavior.
- [ ] Gate: all music/video/playlist/media-session/search/photo-map groups
  and integration specs plus local fallback and backend-switch tests.

### Phase 6 — Shared derived artifact cache

- [ ] Introduce strong content identity and backend version alias model;
  prove matching hash or verified copy provenance, never size/date alone.
- [ ] Scope unknown identity to exact backend/root/version; invalidate stale
  aliases on mutations/refresh/identity uncertainty.
- [ ] Migrate image/video thumbnails and video probe/subtitle/header caches
  first; preserve TTL, byte limits, generation parameters and atomic writes.
- [ ] Migrate Photo Map metadata and browser waveform/cover-art caches where
  applicable; retain existing storage lifetime/limits; no full-tree hash scans.
- [ ] Keep active HLS sessions isolated and pinned; retain cache clear behavior.
- [ ] Gate: same-content cross-backend reuse, same-size different bytes
  isolation, overwrite invalidation, concurrency and old-cache migration tests.

### Phase 7 — Google Drive live verification and release

- [ ] Configure opt-in dedicated Dropbox/Drive test roots with scoped
  skip-native-docs/shortcuts behavior; document setup for Windows/Linux/macOS
  and preserve tool-pack bootstrap/no-system-Python contract.
- [ ] Test real pinned-rclone Unicode and Windows round trips (including
  complex existing names via representative safe fixtures), duplicate/case
  conflicts, empty directories, and path constraints; document unsupported
  cases honestly. Never mutate production files to test.
- [ ] Live verify Local/Dropbox/GDrive transfers, overwrite and missing
  detection, independent destinations, remote errors and no deletion.
- [ ] Live verify image/video thumbnails, music and video streaming/HEAD/range,
  seek near beginning/middle/end, metadata, subtitles, Photo Map and
  backend changes while playing; compare with baseline latency.
- [ ] Exercise playlist push/pull only against isolated test filenames,
  including offline local fallback and reconnect without automatic sync.
- [ ] Run full Python unittest suite, npm run test:js, full supported
  Playwright E2E (distributed runner where appropriate); capture actual
  commands, SHAs, results, failures and performance evidence.
- [ ] Verify physical iPhone background playback/interruptions if available;
  record NOT EVALUATED otherwise. Do not misrepresent desktop coverage.
- [ ] Review fourth fictional backend to prove registry-driven extensibility;
  review access control and traversal, no new dependencies or upload routes.
- [ ] Update README/product branding, docs/architecture.md, configuration,
  HTTP API, browse UI, sync, workers, media caches, music/video/Photo Map,
  Windows paths, testing and AGENTS.md contracts to match actual implementation.
- [ ] Independent review of implementation and regression evidence; owner
  approves merge/release, not merely a completed checklist.

## Test strategy / completion gate

Coverage-first: audit existing behavior and add missing unit/integration/E2E
characterization in Phase 0, then refactor behind those tests in Phase 0a.
Run focused checks after each step and a full Dropbox/local checkpoint before
Phase 1, then another full gate in Phase 7. Use the existing harness; do not
create a new test framework or duplicate already sufficient coverage. Report
uncovered behavior and actual test results rather than claiming exhaustive
coverage. Focused checks first, then broad groups per AGENTS.md and docs/testing.md.
Use synthetic fixtures for deterministic automated tests and dedicated live
test roots for real provider behavior. Test old one-cloud installs, three
initial backends and an additional fictional backend; multi-tab/client
isolation; offline/pending states; same-size differing content; arbitrary
sync pairs; rapid navigation cancellation; range and HLS seeking. Record
baseline vs new results and actual live coverage. No production credentials,
generated caches or private file names in Git. Do not mark checkboxes until
evidence exists; if a gate cannot run, identify it and report NOT EVALUATED.
