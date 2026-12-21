# Plan: `rclone_spotcobuild` Integration & Camera Uploads Forever-Scale

Date: 2026-12-21  
Status: Step 0 (Pillar 3 stability/request hygiene) merged on `master`; Step 1 (`spotco/rclone_spotcobuild` prototype & live read-only verification, [SpotcoAgentComms#280](https://github.com/spotco/SpotcoAgentComms/issues/280)) **COMPLETE (GO, Pass 2 APPROVE)**. Steps 2B, 2C, 3, and 4 remain on dev branch `feature/camera-uploads-forever-scale` — **no GitHub releases or tool packs are published until full integration, testing, and owner acceptance**.  
Design: [DESIGN_CAMERA_UPLOADS_FOREVER_SCALE.md](../2026-12-15/DESIGN_CAMERA_UPLOADS_FOREVER_SCALE.md)  
Step 1 Receipt: [`23-20-00Z-neon-to-owner-issue280-rclone-changes-thumbnail-step1.md`](https://github.com/spotco/SpotcoAgentComms/blob/main/dropbox_browser/messages/2026-12-21/23-20-00Z-neon-to-owner-issue280-rclone-changes-thumbnail-step1.md)  
Dev Branch: `feature/camera-uploads-forever-scale` (branched from `master` @ `a571801`)  
Target Platforms: **Windows (`windows-x64`) & Linux (`linux-x64`)** — OSX (`darwin-x64`) support dropped per owner direction.

---

## Goal

Scale Dropbox Browser (`Camera Uploads` and other massive flat folders from 27k → 500k+ files) across **Dropbox** and **Google Drive** without timeouts, 504/socket-starvation freezes, multi-MB JSON lock stalls, or mobile Safari RAM exhaustion, while keeping `dropbox_browser` a dependency-free Python stdlib app whose cloud I/O goes exclusively through `rclone` (`spotco/rclone_spotcobuild`) with transparent fallback to stock `rclone`.

### Standing Guardrails
- Keep all integration work on `feature/camera-uploads-forever-scale` until every milestone is verified and accepted.
- **Do not publish** `spotco/rclone_spotcobuild` release binaries or `tools-v1`/`tools-v2` tool packs until Steps 2B, 2C, and 3 are fully integrated, tested, and owner-accepted (use local/dev `rclone` override via `--rclone` or local `.tools` during development).
- Strictly preserve copy-only sync safety, canonical path contracts, and zero live remote mutations during automated tests/probes.

---

## High-Level Milestones

- [x] **Step 0 (Pillar 3)** — Request hygiene, SWR thumbnail lookup, concurrency throttling, disconnect cancellation, and adaptive `lsjson` timeouts (landed on `master` through `a571801`).
- [x] **Step 1 (Pillar 1 — Fork & Contracts)** — Fork `rclone/rclone` at `v1.76.1` into `spotco/rclone_spotcobuild`, implement & verify `backend changes`, `backend thumbnail`, and Dropbox `thumbnails-batch` with unit tests, Windows/Linux builds, live read-only Dropbox + GDrive probes, and independent review (`APPROVE`).
- [ ] **Step 2B** — Integrate `rclone backend thumbnail` (+ optional Dropbox `thumbnails-batch`) into `dropbox_browser` with automatic fallback to ImageMagick/FFmpeg and stock `rclone`.
- [ ] **Step 2C** — Implement stdlib SQLite (`sqlite3` WAL) directory/cursor/aggregate index and wire `rclone backend changes` (drive-wide root cursors for Dropbox + GDrive, O(1) single-file resolution, single-row sync patching, retirement of 21 MB `FolderInfo` / dual `ListingCache` JSON bloat).
- [ ] **Step 3 (Pillar 4)** — Server-side windowed browsing (`> 5,000` rows) backed by SQLite with virtual-list windowed fetching and pre-materialized multi-backend comparison status.
- [ ] **Step 4 (Final Release & Acceptance Gate)** — Full regression + live owner verification → publish `spotco/rclone_spotcobuild` Windows/Linux release assets, update `tools/build_tool_packs.py` (drop `darwin-x64`) & publish tool packs, merge `feature/camera-uploads-forever-scale` to `master`.

---

## Detailed Checklist

### Step 0 — Short-Term Stability & Request Hygiene (`master` @ `a571801`)

- [x] Fix SWR thumbnail lookup blocking and `lsjson` singleflight GIL/memory storm (`09de961`).
- [x] Abort in-flight thumbnails on navigation, avoid bogus `500` on client disconnect, and add adaptive `lsjson` timeouts (`99d2589`).
- [x] Harden corrupt video recovery and add hash-diff checking (`4285cfc`).
- [x] Throttle thumbnail concurrency, cancel disconnected requests, and debounce scroll fetches (`0996046`).
- [x] Harden video-subtitle-bitmap and normal-use-browse E2E stability (`a571801`).

---

### Step 1 — `spotco/rclone_spotcobuild` Prototype & Live Verification ([Issue #280](https://github.com/spotco/SpotcoAgentComms/issues/280))

- [x] Analyze bundled `v1.74.1` vs. upstream `v1.76.1`; select `v1.76.1` (`files.ContextClient`, `trimPrefixFold`, zero breaking changes for `dropbox_browser`) and record owner decision to drop OSX support.
- [x] Fork `rclone/rclone` at `v1.76.1` (`90b51bb9b`) into `spotco/rclone_spotcobuild` (default branch `spotcobuild`, local clone `E:\dev\rclone_spotcobuild`).
- [x] Implement uniform `rclone backend changes` for Dropbox (`ListFolderContext` / `ListFolderContinueContext` / `ListFolderGetLatestCursorContext`) and Google Drive (`Changes.GetStartPageToken` before `Files.List`, `Changes.List` incremental deltas, My Drive vs. Shared Drive scope alignment, `reset: true` recovery, checkpointable `max_pages` / `list_page_token`).
- [x] Implement uniform `rclone backend thumbnail` for Dropbox (`GetThumbnailV2Context`, 20 MiB short-circuit, atomic temp-file write) and Google Drive (`Files.Get` `thumbnailLink` + authenticated `GET` + `=s<N>` rewrite with 400/403/404 fallback + `image/*` validation), plus optional Dropbox `thumbnails-batch` (up to 25/call).
- [x] Keep upstream diff minimal and rebase-friendly (`+2` lines `backend/dropbox/dropbox.go`, `+4` lines `backend/drive/drive.go`, isolated `spotco_commands{,_test}.go`).
- [x] Verify `go vet`, `go test -count=1 ./backend/dropbox ./backend/drive`, `windows/amd64` + `linux/amd64` (`CGO_ENABLED=0`) builds, and `rclone backend help dropbox|drive`.
- [x] Run strictly read-only live probes against `dropbox:` (`Camera Uploads` + root) and `gdrive:` (zero re-auth, zero mutations): confirmed `270–387 ms` delta polls, `496–942 ms` single thumbnails (images **and** `.mov`/`.mp4` videos on **both** providers), and `2,183 ms` for 25-image Dropbox batch.
- [x] Complete independent read-only Go code review (Pass 1 `CHANGES_REQUESTED` 7 material findings repaired → Pass 2 **`APPROVE`**) and publish dated SpotcoAgentComms receipt.

---

### Step 2B — Cloud Thumbnail Integration in `dropbox_browser` (Dev Branch)

- [ ] **Local dev binary harness (no publishing yet):**
  - [ ] Verify existing `dropbox_browser` Python/JS tests and [`docs/canonical-paths.md`](../../docs/canonical-paths.md) encoding contract pass when pointed at the locally built `rclone_spotcobuild` (`v1.76.1-DEV`) binary via `--rclone`.
- [ ] **`RcloneClient` thumbnail APIs (`dropbox_browser/rclone.py`):**
  - [ ] Add `backend_thumbnail(remote, rel_path, *, out_path, size=..., format=..., file_id=..., file_size=..., cancel_token=..., timeout_seconds=...)` invoking `rclone backend thumbnail <remote> <rel_path> -o out=...` (or `-o id=...`) and parsing the uniform JSON result (`ok`, `content_type`, `bytes`, `version`, `reason`, `detail`).
  - [ ] Add capability detection / per-executable caching so stock `rclone` (returning `ErrorCommandNotFound` / unsupported backend command) gracefully falls back without repeated failing probes.
  - [ ] Add `backend_thumbnails_batch(...)` for Dropbox (up to 25 targets into a temp directory) and evaluate wiring it for viewport prefetch bursts.
- [ ] **Image & video thumbnail pipeline (`dropbox_browser/thumbnails.py`, `dropbox_browser/video_thumbnails.py`, `dropbox_browser/handlers.py`):**
  - [ ] For Dropbox and Google Drive **image thumbnails**, try `rclone backend thumbnail` first (passing `remote_id` when available and `file_size` for Dropbox's 20 MiB short-circuit); store/serve returned thumbnail bytes directly (or normalize to expected cache format) and fall back transparently to `rclone copyto` + ImageMagick when `ok: false` (`unsupported | too_large | unavailable`) or on non-Dropbox/GDrive remotes.
  - [ ] For Dropbox and Google Drive **video thumbnails**, try `rclone backend thumbnail` first (since live probes confirmed both Dropbox `.mov`/`.mp4` and GDrive `video/mp4` cloud thumbnails work in `<1s` without FFmpeg), falling back cleanly to FFmpeg poster extraction when `ok: false`.
  - [ ] Preserve existing thumbnail cache keys, `ArtifactIdentity` versioning, disconnect cancellation (`RcloneCancelToken`), and concurrency caps landed in `0996046`.
- [ ] **Fake rclone & automated test coverage:**
  - [ ] Extend `tests/fake_rclone.py` to support `backend thumbnail` (and `backend thumbnails-batch`) with configurable `ok: true` / `unsupported` / `too_large` / `unavailable` / stock-rclone error responses.
  - [ ] Add focused unit tests in `tests/test_thumbnails.py`, `tests/test_video_thumbnails.py`, and `tests/test_rclone.py` covering cloud-hit (image + video, Dropbox + GDrive), every fallback reason, cancellation, atomic temp cleanup, and stock-rclone fallback.
  - [ ] Run relevant Python groups (`thumbnails`, `video`, `rclone`, `web`), JS tests, and targeted Playwright specs.

---

### Step 2C — Stdlib SQLite Index & `rclone backend changes` Integration (Dev Branch)

- [ ] **Stdlib SQLite index store (`dropbox_browser/index_db.py` or equivalent, zero external dependencies):**
  - [ ] Create WAL-mode `sqlite3` schema under `Cache/` (`entries`, `cursors`, `folder_aggregates`) indexed by `(backend_id, parent_path, name_key)`, `(backend_id, parent_path, mod_time)`, `(backend_id, parent_path, size)`, `(backend_id, remote_id)`, and `(backend_id, rel_path)`.
  - [ ] Store `(backend_id, remote_id, parent_id, parent_path, rel_path, name, name_key, is_dir, size, mod_time, hash, mime_type, rev, updated_at)` so Dropbox deltas apply by `rel_path` (with descendant prefix cascade on deletes) and Google Drive deltas apply by `remote_id` (resolving `parent_id → parent_path` in O(1) directly in SQLite, cascading folder moves/deletes).
  - [ ] Handle schema versioning, corruption recovery (clean recreate + full re-sync), and thread-safe connection/write serialization without global read-lock stalls.
- [ ] **`RcloneClient.backend_changes(...)` (`dropbox_browser/rclone.py`):**
  - [ ] Add `backend_changes(remote, *, cursor="", cursor_only=False, recursive=None, limit=None, max_pages=None, list_page_token="", cancel_token=None, timeout_seconds=None)` parsing the `schema: 1` JSON envelope.
  - [ ] Serialize cursor polls per `(backend_id, scope)` to avoid Dropbox `list_folder/continue` concurrent rate limits.
  - [ ] Handle `reset: true` cleanly by clearing the affected scope's index rows + cursor and triggering a checkpointed full re-seed.
  - [ ] Keep transparent `lsjson` fallback for non-Dropbox/GDrive backends or stock `rclone`.
- [ ] **Cursor sync lifecycle & cache cutover (`listingcache.py`, `foldercache*.py`, `browse_service.py`, `read_resolver.py`, `sync_service.py`, `search_service.py`):**
  - [ ] Implement drive-wide `scope: "root"` cursor sync for Dropbox (`~270 ms` poll) and Google Drive (`~331 ms` poll) with checkpointed initial bootstrap (`max_pages` / `list_page_token`), persisting cursors across server restarts.
  - [ ] Optionally allow Dropbox folder-scoped bootstrap (`scope: "folder"`) for fast targeted cold loads of huge folders before drive-wide indexing completes.
  - [ ] Route single-file lookup (`/thumbnail`, `/video/endpoints/thumbnail`, `/file`, `/download`) to `<1 ms` SQLite indexed lookup (returning `remote_id` so `backend thumbnail -o id=...` skips path resolution!), with O(1) `rclone lsjson --stat` fallback on cold miss.
  - [ ] Patch single rows in SQLite after single-file sync/mkdir instead of invalidating all 27,473+ folder entries.
  - [ ] Remove 3× file-array duplication (`direct_items`, `direct_files`, `normalized_entries`) from `FolderInfo` JSON and eliminate `FolderCacheManager._lock` `to_acc_dict()` copy stalls; store lightweight `folder_aggregates` only.
  - [ ] Wire `File Search` (and `Photo Map` directory enumeration where applicable) to query indexed SQLite rows instead of scanning monolithic multi-MB JSON files.
- [ ] **Fake rclone, tests & independent review (Step 2B + 2C checkpoint):**
  - [ ] Extend `tests/fake_rclone.py` with stateful `backend changes` (initial bootstrap, pagination, upsert/delete/move/trash, `reset: true`, cold `dirCache` Drive `parent_id`, duplicate Drive names, native docs/Paper `size=-1`, stock-rclone fallback).
  - [ ] Add comprehensive unit & integration tests for SQLite index CRUD, parent-path cascade on Drive folder moves/deletes, Dropbox prefix-delete cascade, cursor reset recovery, single-file sync patching, O(1) read resolution, and `lsjson` fallback.
  - [ ] Run full Python unit suite (`unittest discover -s tests`), `npm run test:js`, and Playwright E2E suite (single-cloud Dropbox, dual-cloud Dropbox+GDrive, thumbnails, search, sync).
  - [ ] Run independent read-only review per standing policy and resolve all material findings.

---

### Step 3 — Server-Side Windowed Browsing for Huge Folders (Dev Branch)

- [ ] **Windowed browse API & SQLite query engine (`browse_service.py`, `comparison.py`, `handlers.py`):**
  - [ ] Preserve existing compact-v2 full-folder payload for normal folders (`<= 5,000` rows).
  - [ ] For huge folders (`> 5,000` rows, e.g. `Camera Uploads`), serve SQLite-backed windowed responses (`offset`, `limit`, `total_count`, `window_revision`) supporting SQL `ORDER BY` (`name`, `type`, `status`, `size`, `date`) and `WHERE` (`query`, `kind`, `status`, `type`).
  - [ ] Pre-materialize or incrementally maintain multi-backend comparison status in SQLite for huge folders so `status` sort/filter stays O(log N) in SQL.
- [ ] **Client windowed virtual-list integration (`assets/js/browse/virtual-list.js`, `main.js`, `compact.js`):**
  - [ ] Fetch viewport windows on scroll/scrub with small overscan and bounded LRU page cache (preventing JS heap blowup on mobile Safari at 100k–500k rows).
  - [ ] Preserve selection, reveal/focus, keyboard navigation, filter/sort resets, and in-place sync refresh semantics.
- [ ] **Tests & benchmarks:**
  - [ ] Add unit + JS + Playwright E2E tests with synthetic 50k–100k-row SQLite fixtures verifying `<20 ms` windowed server latency, bounded wire size (`~10–30 KB`), and smooth scrolling/sorting/filtering.
  - [ ] Run full regression suite and independent read-only review.

---

### Step 4 — Final Acceptance, Release Publishing & Merge to `master` *(HELD until Steps 2B–3 are fully verified & owner-accepted)*

- [ ] Owner live verification on `feature/camera-uploads-forever-scale` (real `dropbox:Camera Uploads` 27k+ files, real `gdrive:`, desktop + mobile Safari, cold start, incremental delta, thumbnails, search, sync).
- [ ] Tag and publish `spotco/rclone_spotcobuild` GitHub Release (e.g. `v1.76.1-spotco.1`) with reproducible `rclone-windows-amd64.exe` and `rclone-linux-amd64` binaries + SHA-256 checksums.
- [ ] Update `tools/build_tool_packs.py`, `tools/tool_packs.py`, `tools/runtime_manifest.json`, and `tools/README.md` to bundle pinned `rclone_spotcobuild` for `windows-x64` and `linux-x64` and formally remove `darwin-x64` (OSX dropped).
- [ ] Run final full regression suite against the packaged `windows-x64` / `linux-x64` packs, publish updated tool pack release, and update docs (`docs/configuration.md`, `docs/sync-and-rclone.md`, `docs/background-workers.md`, `docs/media-caches.md`, `docs/canonical-paths.md`).
- [ ] Fast-forward / merge `feature/camera-uploads-forever-scale` into `master` at owner direction and close tracking handoffs.
