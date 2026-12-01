# Plan: Implement SpotcoCloudBrowser (Dropbox + Google Drive)

Date: 2026-11-30
Status: Planned — no implementation or test completion claimed.
Design: [DESIGN_SPOTCO_CLOUD_BROWSER.md](DESIGN_SPOTCO_CLOUD_BROWSER.md).
Branch: choose a dedicated feature branch from current master when dispatched;
preserve unrelated work and follow source AGENTS.md. No implementation dispatch
is implied by this plan.

## Goal

Deliver first-class Local, Dropbox and Google Drive through one extensible
backend model, preserving existing behavior and performance. Land changes
in dependency order; gates below require actual evidence before marking done.

## High-level milestones

- [ ] M0 — Baseline, canonical path and compatibility contracts.
- [ ] M1 — Backend registry, source resolution and request identity.
- [ ] M2 — Independent hierarchy caches, comparison and demand scheduling.
- [ ] M3 — Scalable merged browse/status/backend/sync UI.
- [ ] M4 — Generalized copy-only sync and batch operations.
- [ ] M5 — All media/search/Photo Map/playlist functionality on all initial backends.
- [ ] M6 — Shared media artifact identity and cache migration.
- [ ] M7 — Full regression, live provider validation, docs and release readiness.

## Implementation phases

### Phase 0 — Inventory, baseline and path contract

- [ ] Read AGENTS.md and relevant docs; inspect current master, worktree and
  pending audio lifecycle changes. Do not discard unrelated work.
- [ ] Inventory every remote/local assumption in routes, payloads, templates,
  JS URLs, cache keys, worker ownership, config, launchers and tests.
- [ ] Record baseline Python/JS/Playwright results and representative browse,
  recursive scan, media startup/seek and sync latency; note existing failures.
- [ ] Write docs/canonical-paths.md with exact grammar, reversible escaping,
  root mapping, case preservation, matching, collision handling and migration.
- [ ] Inspect pinned rclone version/flags and actual Dropbox/Drive/local
  encoding, limits, IDs, native docs, shortcuts and hash capabilities.
- [ ] Extend names/path fixtures: existing fullwidth/private-use/colon legacy
  cases, U+201B, CJK, emoji, NFC/NFD, compatibility forms, ASCII/fullwidth
  collisions, case variants, trailing dot/space, reserved Windows names,
  literal slash/backslash/percent/encoded names, traversal and symlink escape.
- [ ] Establish deterministic canonical spelling independent of active backend;
  exact identities remain distinct; ambiguous cases fail closed.
- [ ] Gate: existing names/diff/file-sync/path safety regressions plus new
  round-trip unit fixtures; no existing data renamed.

### Phase 1 — Registry and backend-aware read transport

- [ ] Add backend registry, stable instance IDs, roots, capability model and
  config validation; generic rclone and local adapters.
- [ ] Adapt legacy --remote, --local-root, DropboxFolder and RCloneConfig;
  expose configured registry/default to frontend, not secrets.
- [ ] Generalize path helpers and exact source refs; validate IDs, roots and
  request paths; separate canonical and physical identity.
- [ ] Define explicit request context and single read resolver (primary,
  local, unavailable); strict explicit-source mode for sync and pinned reads.
- [ ] Generalize /file, /download, HEAD, range, preview, internal loopback
  transport without changing HTTP semantics; pin resolved source for a stream.
- [ ] Keep legacy requests compatible; no global mutable active remote.
- [ ] Extend fake_rclone and integration harness for multiple roots/remotes,
  distinct content, errors and provider-like restrictions.
- [ ] Gate: config/rclone/streaming/access-control tests and concurrent
  clients using identical logical paths on different sources.

### Phase 2 — Hierarchy cache and comparison

- [ ] Split direct/recursive discovery and aggregation from cross-backend
  status logic in services.py, listingcache, foldercache*, folderdiff.
- [ ] Normalize same-schema per-backend listings; namespace by instance,
  root/config/encoding and cache schema. Version or rebuild disposable caches.
- [ ] Model present/missing/unknown/stale/error/unsupported/ambiguous separately;
  never convert failed listings to empty directories.
- [ ] Build deterministic merged union with exact names/type/size grouping,
  recursive folder equality, partial completeness and source metadata.
- [ ] Avoid all-pairs network scans; reuse snapshots/revisions and invalidation.
- [ ] Reuse worker queues/cancel tokens/atomic writes; globally bounded
  concurrency, active reads/navigation before comparison and recursion.
- [ ] Track consumer demand by client and operation/root; cancel queued/running
  unowned scans, keep completed progress and resume when revisiting; bounded
  lease cleanup for disconnected clients.
- [ ] Gate: cache/diff/background tests, partial/offline fixtures, rapid
  navigation with cancel/resume, multiple clients and active independent jobs.

### Phase 3 — Browse UX and selection

- [ ] Add top-bar registry-driven Backend selector, Dropbox default; persist
  selection per client, capture it in URL/history, preserve canonical folder.
- [ ] Render merged rows progressively; add active-only filter; handle paths
  missing on selected backend while showing other-provider sync candidates.
- [ ] Generalize status column to stable L/D/G-style slots and equality groups,
  unknown/missing/error/conflict markers, recursive status and detail popover.
- [ ] Implement many-backend compact aggregate/expand behavior, accessible
  labels independent of colors, touch and keyboard interactions.
- [ ] Generalize status sort/filter and metadata attribution; retain row
  virtualization, column resizing, horizontal scroll and in-place refresh.
- [ ] Add dynamic destination write toggles (To GDrive plus existing gates),
  overflow menu/responsive layout, all default off.
- [ ] Add sync-row action menu using permitted source/destination choices,
  not hardcoded direction enums; retain quick common actions.
- [ ] Label actual preview/download/thumbnail source; inactive-cloud-only
  rows have no ordinary read action. Suppress late results on context change.
- [ ] Gate: existing browse Playwright suite plus selector/history, filters,
  3/4/many-backend visual, responsive and in-place status tests.

### Phase 4 — Generalized sync

- [ ] Replace pair-specific sync plans, jobs, progress and gate contracts with
  explicit source + destination IDs and canonical/exact source refs.
- [ ] Support all six directions among Local/Dropbox/GDrive and arbitrary
  configured writable pairs; validate gates on server, not just UI.
- [ ] Keep single-file and recursive batch confirmation/revalidation, same
  source per target, skip matches, copy differing/missing, no deletions.
- [ ] Block unknown/ambiguous/type-conflict/unsupported paths before write;
  handle directory creation and provider encoding consistently.
- [ ] Verify rclone transfer/overwrite behavior including cross-cloud copies
  without complete local staging; generalize provider throttle/retry policy.
- [ ] Preserve bounded concurrency, single-file priority, independent
  destination failures and per-target progress; explicit jobs survive navigation.
- [ ] Invalidate target ancestor listings, comparison revisions and artifact
  identities; refresh UI in place; preserve review-only delete script.
- [ ] Gate: sync routes/jobs/refresh tests, multi-target confirmation/cancel,
  gates and no-delete assertions, all directions and partial failures.

### Phase 5 — Feature parity and shared playlists

- [ ] Audit every file search, media library, thumbnail, preview, metadata,
  waveform, Photo Map and video endpoint/client for explicit backend context.
- [ ] Load active hierarchy with local fallback, never implicit inactive-cloud
  media; canonical dedupe, report missing/unknown correctly.
- [ ] Make local a fully functional selectable source for video/HLS, audio,
  thumbnails, search and Photo Map, not just a comparison root.
- [ ] Pin current playback source and associated requests; switching backend
  preserves current track/video, next item uses new backend; skip missing
  items with bounded traversal. Preserve Media Session and existing lifecycle.
- [ ] Verify direct HTTP range seek, HLS/FFmpeg input, alternate audio,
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

Focused checks first, then broad groups per AGENTS.md and docs/testing.md.
Use synthetic fixtures for deterministic automated tests and dedicated live
test roots for real provider behavior. Test old one-cloud installs, three
initial backends and an additional fictional backend; multi-tab/client
isolation; offline/pending states; same-size differing content; arbitrary
sync pairs; rapid navigation cancellation; range and HLS seeking. Record
baseline vs new results and actual live coverage. No production credentials,
generated caches or private file names in Git. Do not mark checkboxes until
evidence exists; if a gate cannot run, identify it and report NOT EVALUATED.
