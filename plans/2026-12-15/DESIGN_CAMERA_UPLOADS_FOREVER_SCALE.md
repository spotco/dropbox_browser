# Camera Uploads & Forever-Scale Large-Folder Architecture

Date: 2026-12-15  
Status: Investigation & Architecture Proposal (for review — not yet an implementation plan)

---

## 1. Problem Statement & Requirements

`Camera Uploads` is a required, first-class workflow in Dropbox Browser. Because Dropbox's mobile auto-upload dumps every photo and video flat into a single top-level directory, `Camera Uploads` has a fundamentally different shape from ordinary hierarchical folders:

- **Current size (2026-12-15)**: **27,473 files** in one flat directory (`dropbox:Camera Uploads`, 0 subfolders).
- **Growth trajectory**: Unbounded and monotonic — over time this folder will grow to **50,000 → 100,000 → 250,000 → 500,000+ files**.
- **Required behavior**:
  - Fast, reliable browsing, sorting, filtering, previewing, and thumbnail loading on both **desktop and mobile** (including mobile Safari memory limits).
  - Non-erroring under concurrent workload (e.g., while video transcoding, thumbnail generation, or multi-backend comparison is active).
  - Must work cleanly across **both Dropbox and Google Drive** (plus graceful fallback for local and arbitrary `rclone` remotes).
  - Must remain a dependency-free Python application (stdlib `sqlite3`, etc.) using `rclone` for cloud I/O, fitting cleanly into the existing per-platform tool-pack distribution (`tools/build_tool_packs.py` / `tools-v1`).

We have repeatedly hit timeouts, `504`/`500` errors, multi-second stalls, and complete page-load freezes in `Camera Uploads`. This document records our live forensic repro, measured benchmarks, architectural bottlenecks across all layers, evaluated alternatives, and the proposed forever-scale architecture.

---

## 2. Live Dropbox Repro & Forensic Timeline

Captured from the live tmux server (`python3 -m dropbox_browser.cli --host 0.0.0.0 --port 8000 --remote dropbox: --https --https-optional`) and `Temp/runs/1797293601/foldercache_threads.jsonl` on **2026-12-15 00:12–00:15**.

### 2.1 The Outage Cascade (Why Page Loads Stopped)

1. **`00:12:04` — Opening `Camera Uploads` hits stale cache (SWR)**
   - `ListingCache` entry for `dropbox:Camera Uploads` had exceeded its 30-minute TTL (`1800s`).
   - `browse_listing_endpoint` served the 27,473 rows in **3.96s** via `listing_source: "stale_while_revalidate"` and scheduled a background refresh.
2. **`00:12:08` → `00:13:34` — Thumbnails bypass SWR and hammer `lsjson`**
   - As soon as rows rendered, the browser fired **~17+ `/thumbnail?backend=dropbox&path=Camera+Uploads/...`** requests across visible rows and scroll positions.
   - Each `/thumbnail` request ran `serve_thumbnail()` (`dropbox_browser/handlers.py:1436`) → `_resolve_media_read_source()` → `_resolve_rclone_file()` (`dropbox_browser/read_resolver.py:181`) → `app.fresh_directory_listing("Camera Uploads")` (`dropbox_browser/services.py:233`).
   - `fresh_directory_listing()` **only checks `listing_cache.get()` (fresh-only)** and **ignores `last_good` / stale entries**, even though `browse_listing_endpoint` had just served those exact rows from `last_good` milliseconds earlier.
   - All ~17 thumbnail handler threads blocked waiting on a live `rclone lsjson -- 'dropbox:Camera Uploads'`.
3. **`00:13:01`, `00:13:34`, `00:14:25` — Infinite 30s `lsjson` timeout loop**
   - Under concurrent load (active `ffmpeg` HLS video session + thumbnail fetches), `rclone lsjson -- 'dropbox:Camera Uploads'` exceeded `LSJSON_TIMEOUT_SECONDS = 30.0` (`dropbox_browser/rclone.py:400`).
   - Logged repeatedly:
     ```text
     [00:13:01] [30.68s timeout exhausted attempts=1] rclone lsjson -- 'dropbox:Camera Uploads'
     [00:13:34] [31.41s timeout exhausted attempts=1] rclone lsjson -- 'dropbox:Camera Uploads'
     [00:14:25] [33.26s timeout exhausted attempts=1] rclone lsjson -- 'dropbox:Camera Uploads'
     ```
   - `live_lsjson_with_retry()` (`dropbox_browser/browse_service.py:345`) runs `attempts = 2`, so every blocked thumbnail request sat pinned for **~60 seconds** before returning **`504 Gateway Timeout`** (`00:13:43`–`00:13:52`, and again `00:14:28`–`00:14:31`).
   - Because every `lsjson` attempt timed out at 30s, the cache could **never** repopulate, trapping the folder in a self-reinforcing timeout loop.
4. **Why page loads stopped completely**
   - Over HTTP/1.1, browsers allow at most **6 concurrent TCP connections per host** (`http://mac-pro:8000`).
   - With 6+ `/thumbnail` requests pinned for ~60s each waiting on failing `lsjson` calls, **the browser's connection pool was 100% saturated** — new page loads and `/browse/endpoints/listing` requests queued in the browser behind stalled thumbnails and appeared completely frozen.
   - When a `gdrive:Camera Uploads` listing request did reach the server (`00:13:56`), it took **71.1 seconds** (`00:15:07`, `total_elapsed_ms: 71072.9`, `status_elapsed_ms: 23512.7`) while `dropbox:Camera Uploads` was uncached and competing for the GIL.
   - Even after `dropbox:Camera Uploads` was back in `ListingCache` (`00:15:13`), a listing rebuild under load took **19.0 seconds** (`list_elapsed_ms: 6970.4`, `status_elapsed_ms: 8611.4`, `notify_elapsed_ms: 1097.5`).

### 2.2 Secondary Errors Observed in the Same Session

1. **`404` on `/file?backend=dropbox&amp;path=...` (`00:13:40`–`00:13:41`)**:
   - The server received two requests with literal HTML-escaped `&amp;` in the query string:
     ```text
     GET /file?backend=dropbox&amp;path=Camera%20Uploads%2F2018-03-09%2013.34.08.png&amp;path_schema=2 HTTP/1.1" 404
     ```
   - `parse_qs` parsed `amp;path` instead of `path`, leaving `rel_path == ""` → `404 Remote file not found`.
   - Verified our Python (`handlers.py`, `views.py`) and JS (`compact.js`, `render.js`) URL builders all emit `&` and `+`, not `&amp;` and `%20`, so that 404 came from an HTML-escaped `href` being opened externally/directly rather than double-escaping in `render.js`.
2. **Spurious `200` followed immediately by `500` on identical URLs**:
   - Multiple `/thumbnail` and `/browse/endpoints/listing` requests logged `200 -` and then `500 -` within the same second.
   - Cause: when the browser aborts a request mid-response (e.g., user scrolls away or navigates), `self.wfile.write(body)` raises `BrokenPipeError` / `ConnectionResetError` **after** `200 OK` headers were already written. `do_GET()` (`dropbox_browser/handlers.py:612`) catches bare `Exception` and calls `render_error(500, ...)`, logging a bogus `500` on an already-closed socket.

---

## 3. Measured Benchmarks on Live `Camera Uploads` (27,473 Files)

All measurements taken directly against the live folder and `Cache/` on 2026-12-15 (`rclone v1.75.0`):

| Operation | Measured Result | Notes |
|---|---|---|
| `rclone lsjson -- 'dropbox:Camera Uploads'` (idle) | **16.09s** (5.15 MB JSON) | ~14 sequential Dropbox `list_folder` pages; easily exceeds 30s under load |
| `rclone lsjson --no-mimetype -- 'dropbox:Camera Uploads'` | **15.23s** (4.49 MB JSON) | Marginal savings (~5%); pagination latency dominates |
| `rclone lsjson --max-age 1h -- 'dropbox:Camera Uploads'` | **16.32s** (4 bytes `[]\n`) | Proves rclone filters **client-side** after full Dropbox pagination |
| `rclone lsjson --stat -- 'dropbox:Camera Uploads/<file>'` | **0.43s** (194 bytes) | True **O(1)** single-file `files/get_metadata` call |
| `Cache/FolderInfo/<hash>.json` (`dropbox:Camera Uploads`) | **21 MB** on disk; **521.8 ms** `json.load()` | Duplicates 27,362 entries **3×**: `direct_items` (5.24 MB) + `direct_files` (5.15 MB) + `normalized_entries` (10.58 MB) |
| `Cache/ListingCache/<hash>.json` (`dropbox:Camera Uploads`) | **2× 4.9 MB** on disk (9.8 MB); **80.9 ms** `json.load()` | Written twice: namespaced (`dropbox:<fp>`) and `legacy` |
| Shallow copy `[dict(x) for x in items]` (27,473 dicts) | **26.4 ms** | Done on every `ListingCache.get()` call |
| `parse_direct_listing_entries(27473)` | **415.4 ms** | Pure Python loop over all 27k entries |
| `/browse/endpoints/listing` (`X-Browse-Compact: 2`, gzip) — **Response cache HIT** | **2.6 ms** (300 KB wire) | Fast when identical view repeats with unchanged cache signatures |
| `/browse/endpoints/listing` (`X-Browse-Compact: 2`, gzip) — **ListingCache HIT, Response cache MISS (idle)** | **5,141 ms** (300 KB wire) | Breakdown: `list=369ms`, `status=2,080ms`, `current_cache=441ms`, `sort=42ms`, compact v2 serialize + JSON + gzip = **~2,210ms** |
| `/browse/endpoints/listing` (non-compact JSON) | **76.1 MB** uncompressed | Only hit by non-compact callers, but shows raw row-dict inflation |
| `/browse/endpoints/listing` under load (ffmpeg + thumbs + gdrive) | **19.0s – 71.1s** | Python GIL contention stretches `status_elapsed_ms` to **8.6s – 23.5s** |
| Single remote image thumbnail generation | **3.8s – 6.4s** each | Downloads full **6–11 MB** original JPEG via `rclone copyto`, runs ImageMagick locally to make a **64px (~10 KB) PNG** |

---

## 4. Issues in the Existing Architecture

The current architecture assumes every folder is a small, ephemeral unit (10–2,000 entries) that can be fetched atomically, copied freely in Python, compared in full, serialized in full, and held in browser memory. Every layer breaks down as `Camera Uploads` grows from 27k → 100k → 500k+ files:

### Layer 1 — Remote Listing Acquisition (`rclone.py`, `browse_service.py`, `listingcache.py`, `sync_service.py`)
- **Full-folder pagination on every refresh**: Dropbox `files/list_folder` returns ~2,000 entries per sequential round-trip. At 27k files that is ~14 round-trips (16s idle). At 100k files it is ~50 round-trips (**~60s+ idle**); at 250k files it is ~125 round-trips (**~2.5+ min idle**).
- **Hard 30s timeout (`LSJSON_TIMEOUT_SECONDS = 30.0`, `rclone.py:400`)**: Already too tight for 27k files under load; guaranteed to fail at 50k–100k+ files. Combined with `live_lsjson_with_retry()` (`attempts = 2`), every failure burns 60+ seconds.
- **Flat 30-minute TTL (`listingcache.py:53`) & full-folder invalidation on 1-file sync (`sync_service.py:1682`)**: Syncing or modifying a single file in `Camera Uploads` throws away all 27,473 cached entries and forces a complete re-download from Dropbox.
- **No incremental/cursor sync**: Stock `rclone lsjson` has no cursor mode. `rclone backend features dropbox:` confirms `"ListR": false` (so `--fast-list` does not apply to Dropbox).

### Layer 2 — Single-File Read & Thumbnail Resolution (`read_resolver.py`, `services.py`, `thumbnails.py`, `handlers.py`)
- **Single-file reads require a fresh N-entry directory listing**: `_resolve_rclone_file()` (`read_resolver.py:181`) → `fresh_directory_listing()` (`services.py:233`) refuses stale (`last_good`) listings and blocks on a full-folder `rclone lsjson` whenever the 30-min TTL expires — directly defeating `browse_listing_endpoint`'s `stale_while_revalidate` design.
- **No O(1) fallback**: Even on a cold cache miss, resolving one file could use `rclone lsjson --stat` (`0.43s`) instead of listing 27k+ siblings (`16–60s+`).
- **Full-image downloads for 64px thumbnails**: `thumbnails.py` downloads the entire 6–11 MB source JPEG via `rclone copyto` into `Temp/` and invokes ImageMagick just to output a ~10 KB 64×64 PNG (~4–6s each). This saturates bandwidth, disk I/O, and Dropbox rate limits while scrolling `Camera Uploads`.

### Layer 3 — Monolithic JSON Disk Caches & Lock Contention (`foldercache.py`, `foldercache_records.py`, `foldercache_state.py`, `listingcache.py`)
- **3× duplication inside `FolderInfo` JSON (`21 MB` for one folder)**: `foldercache_records.py:41-45` writes `direct_items` (5.24 MB), `direct_files` (5.15 MB), and `normalized_entries` (10.58 MB) into the same JSON file, even though `ListingCache` already stores the listing and `FolderInfo` only needs aggregate folder metadata (`size`, `file_count`, `newest_mtime`, `subtree_digest`, `diff_status`, `direct_folders`).
- **Global lock freeze**: `FolderCacheManager._get_for_key()` (`foldercache.py:1045`) calls `record.to_acc_dict()` (`foldercache_state.py:113`) **while holding `self._lock`**, shallow-copying ~82,000 dicts (`direct_items` + `direct_files` + `normalized_entries`) and stalling `notify_page_load` and `/folder-info` across all clients.
- **Repeated 21 MB disk reads**: When a record is not in `self._records`, `_read_disk_record_for_key()` (`foldercache.py:1076`) reads and parses the 21 MB JSON from disk on **every** call without caching it back in memory (`current_cache_elapsed_ms: 441ms` on every `Camera Uploads` load).
- **Dual `ListingCache` disk writes**: Writes both `dropbox:<fp>` and `legacy` namespaces (**2× 4.9 MB**) and copies all 27k dicts (`listingcache.py:399`) on every `get()`.

### Layer 4 — Full-Folder Snapshot, Comparison, & Serialization CPU/GIL Cliff (`browse_service.py`, `comparison.py`, `browse_compact.py`, `handlers.py`)
- Even on a warm `ListingCache` hit, building a response cache miss takes **5.14s idle** (`status_elapsed_ms: 2.08s`, compact v2 + JSON + gzip: `~2.21s`) and **19s–71s under GIL contention**.
- `BrowseListingResponseCache` (`2.6 ms` hit) only hides repeated identical requests; any sort toggle, `active_only` switch, 1-file sync, TTL expiry, or server restart pays the full O(N) Python tax — which scales linearly to **20–90s at 100k files**.

### Layer 5 — HTTP/1.1 Socket Starvation & Client Resilience (`assets/js/browse/thumbnails.js`, `main.js`, `handlers.py`)
- Browsers cap HTTP/1.1 at **6 connections per origin**. `DEFAULT_MAX_CONCURRENT_THUMBNAILS = 4` (`thumbnails.js:2`) plus video HLS polling, `/folder-info` polling, and `/logs` leaves almost no headroom.
- Navigation does not abort in-flight thumbnail fetches before issuing `/browse/endpoints/listing`, so stalled thumbnails block navigation sockets.
- `thumbnails.js:272` permanently caches any non-abort error (including transient `503`/`504`) in `failedUrls` for the lifetime of the page, leaving thumbnails permanently broken after transient server hiccups.
- `handlers.py:612` logs `BrokenPipeError`/`ConnectionResetError` after `200 OK` as `500 Internal Server Error`.

### Layer 6 — Browser Memory & Secondary Pane Blast Radius (`assets/js/browse/compact.js`, `sort.js`, `photo-map`, `search_service.py`)
- Compact v2 keeps wire transfer small at 27k rows (300 KB gzipped), **but** the browser still hydrates, sorts, and filters all N rows in JS memory. At 100k–500k rows this becomes 1–5+ MB gzipped and hundreds of MB of JS heap — a crash risk on mobile Safari.
- Recursive `File Search` and `Photo Map` also scan monolithic folder JSON caches whenever `Camera Uploads` is in scope.

---

## 5. Alternatives Evaluated

We evaluated three approaches for the cloud I/O layer before selecting the forked-`rclone` direction:

| Option | Pros | Cons / Blockers |
|---|---|---|
| **A. Stock `rclone` only (`lsjson` + `test changenotify` + `lsjson --stat`)** | Zero fork maintenance; `ChangeNotify` works on both Dropbox and GDrive while the server is running; `lsjson --stat` is already O(1) (`0.43s`). | `rclone test changenotify` does **not** persist cursors across server restarts (always starts from *"now"*, requiring a full `lsjson` reconcile after offline periods); lives under `rclone test` with unstructured log output; `rclone rcd` VFS invalidates the *entire* directory on any single-file change; still downloads full 6–11 MB JPEGs for thumbnails. |
| **B. Direct Dropbox/GDrive HTTP calls from Python alongside `rclone`** | Direct access to cursors and thumbnails without touching `rclone`. | **OAuth token-refresh race condition** on `rclone.conf` (both Python and `rclone` refreshing/writing tokens concurrently); duplicates pacer, retry, proxy, TLS, shared-drive, and path-encoding logic already solved in `rclone`; breaks the "all cloud I/O goes through `rclone`" boundary. |
| **C. Minimal forked `rclone` (`rclone backend changes` + `rclone backend thumbnail`)** | Reuses rclone's OAuth2 store, pacer, retries, proxy/TLS, and path encoding (**zero re-auth, zero token races**); clean structured JSON via rclone's native `fs.Commander` (`rclone backend <cmd>`); persists cursors across restarts; native cloud thumbnails for **both Dropbox and GDrive**; tiny isolated Go patch (~2 files) that cross-compiles for `windows-x64`/`linux-x64`/`osx-intel` in ~15s and slots straight into `tools/build_tool_packs.py --publish`; automatic graceful fallback to stock `rclone` for other remotes. | Small ongoing cost of rebasing ~2 isolated files when upgrading upstream `rclone` releases. |

**Conclusion**: **Option C (minimal forked `rclone`) + SQLite + cache cleanup + windowed browsing** is the cleanest, hack-free, pure-`rclone` path to forever-scale.

---

## 6. Proposed Forever-Scale Architecture (4 Pillars)

### Pillar 1 — Forked `rclone`: Uniform `backend changes` & `backend thumbnail` (Dropbox + Google Drive)

Verified directly against upstream rclone (`backend/dropbox/dropbox.go`, `backend/drive/drive.go`), the Dropbox Go SDK already in rclone's `go.mod` (`dropbox-sdk-go-unofficial/v6/dropbox/files`), and Google Drive REST API v3 specs.

#### Verification of SDKs & OAuth Scopes (Zero Re-Auth Required)

| Capability | Dropbox (`backend/dropbox`) | Google Drive (`backend/drive`) |
|---|---|---|
| **Go SDK already vendored in rclone?** | Yes (`github.com/dropbox/dropbox-sdk-go-unofficial/v6/dropbox/files`) | Yes (`google.golang.org/api/drive/v3`) |
| **OAuth scopes already requested by rclone?** | `files.metadata.write`, `files.content.write`, `files.content.read`, `sharing.write`, `account_info.read` (`dropbox.go:100`) | `https://www.googleapis.com/auth/drive` (`drive.go:83`) |
| **Cursor / delta APIs** | `ListFolderContext`, `ListFolderGetLatestCursorContext`, `ListFolderContinueContext` (returns `ListFolderContinueErrorReset = "reset"` on expiry) | `Changes.GetStartPageToken()`, `Changes.List(pageToken)` (Google Drive docs: page tokens **do not expire**) |
| **Cloud thumbnail APIs** | `GetThumbnailV2Context` & `GetThumbnailBatchContext` (up to **25/call**; formats `jpeg/png/webp`; sizes `w32h32`–`w2048h1536`; `jpg/jpeg/png/tiff/tif/gif/webp/ppm/bmp` ≤ 20 MB) | `Files.Get(id).Fields("id,hasThumbnail,thumbnailLink,thumbnailVersion")` + authenticated GET via rclone's `f.client` (supports **images & videos** when `hasThumbnail == true`) |
| **Extension hook** | Implement `fs.Commander` (`Command(...)`) on `dropbox.Fs` | Extend existing `Command(...)` on `drive.Fs` (`drive.go:4056`) |

#### Uniform Command Contracts & Accounting for Dropbox vs. GDrive Differences

1. **`rclone backend changes <remote>:[path] -o cursor=<token>`**
   - **Initial sync (`cursor=""`)**:
     - **Dropbox**: Calls `ListFolder` + `ListFolderContinue` (either folder-scoped or root-recursive), returning the initial entries and starting `cursor` atomically (zero race window).
     - **Google Drive**: Calls `Changes.GetStartPageToken()` **before** the initial listing (standard Drive pattern so changes made mid-list are captured on the next delta call).
   - **Incremental sync (`cursor=<saved>`)**:
     - Returns a uniform JSON envelope:
       ```json
       {
         "schema": 1,
         "backend": "dropbox | drive",
         "scope": "folder | root",
         "cursor": "<next_cursor>",
         "has_more": false,
         "reset": false,
         "entries": [
           {
             "op": "upsert | delete",
             "id": "<remote_id_if_available>",
             "parent_id": "<parent_folder_id_if_available>",
             "path": "<canonical_rel_path_if_available>",
             "name": "<basename>",
             "is_dir": false,
             "size": 123456,
             "mod_time": "2026-12-15T00:00:00Z",
             "hash": "<content_hash_or_md5>"
           }
         ]
       }
       ```
   - **Handling real Dropbox vs. GDrive differences cleanly**:
     - *Scope*: Dropbox supports both `"folder"` (e.g. `Camera Uploads` only) and `"root"` (recursive). Google Drive `changes.list` is always `"root"` (drive-wide / Shared Drive-wide). Both support drive-wide cursors, and the `"scope"` field tells SQLite how to apply the delta.
     - *Deletes & moves*: Dropbox `DeletedMetadata` only provides `path_lower`/`path_display` (no `id`). Google Drive `Change` with `removed: true` only provides `fileId` (`file` is `nil`), and moved/renamed Drive items provide `id`, `name`, and `parents[]` (parent folder IDs, not full paths, because a fresh CLI invocation has an empty `dirCache`). Storing **`(remote_id, parent_id, rel_path)`** in SQLite lets Dropbox deltas apply by `path` and GDrive deltas apply by `id` (resolving `parent_id → parent_path` in O(1) directly from SQLite with zero extra API calls, and treating `trashed: true` as `delete`).
     - *Known Dropbox API notes* (verified in `dropbox.go:14` and `files/client.go:196`):
       - Case-only filename renames are not emitted by `list_folder/continue` (explicit Refresh still reconciles them).
       - Concurrent `list_folder`/`list_folder_continue` calls with identical parameters can trigger `auth.RateLimitError`; cursor polls must be serialized per `(backend, scope)` in Python.

2. **`rclone backend thumbnail <remote>:<path> -o size=128 -o format=jpeg -o out=<temp_file>`**
   - Because `rclone backend` JSON-encodes its return value (`drive.go:4053`), `-o out=<temp_file>` streams raw thumbnail bytes straight to a temp file (no base64 overhead) and returns small uniform JSON:
     - Success: `{"ok": true, "content_type": "image/jpeg", "bytes": 5120, "version": "..."}`
     - Fallback: `{"ok": false, "reason": "unsupported | too_large | unavailable"}`
   - Drops Dropbox & GDrive image thumbnails from **6–11 MB / ~5s** to **~5 KB / ~150ms** (~30× faster, ~1,500× less bandwidth), while automatically falling back to `rclone copyto` + ImageMagick/FFmpeg for unsupported formats (`.avif`, `.svg`, >20 MB images, Dropbox videos, or non-Dropbox/GDrive remotes).
   - *(Optional future optimization)*: `rclone backend thumbnails-batch` using Dropbox's `GetThumbnailBatchContext` (up to 25 thumbnails in 1 HTTP call).

3. **Graceful fallback to stock `rclone`**:
   - If a backend does not support `backend changes` or `backend thumbnail` (e.g., S3, SFTP, or stock upstream `rclone`), `dropbox_browser` falls back transparently to `rclone lsjson` + `rclone lsjson --stat` + `rclone copyto`.

---

### Pillar 2 — Stdlib SQLite Directory & Metadata Index (`sqlite3`)

Replace monolithic multi-MB JSON files (`21 MB` `FolderInfo` + `2× 4.9 MB` `ListingCache`) with a single stdlib SQLite database (WAL mode, zero external dependencies):

- **`entries` table** indexed by `(backend_id, parent_path, name_key)`, `(backend_id, parent_path, mod_time)`, `(backend_id, parent_path, size)`, `(backend_id, remote_id)`, and `(backend_id, rel_path)`:
  - Stores `(backend_id, remote_id, parent_id, parent_path, rel_path, name, name_key, is_dir, size, mod_time, hash, mime_type, updated_at)`.
- **`cursors` table**:
  - Persists `(backend_id, scope_path, cursor, synced_at, status)` across server restarts.
- **`folder_aggregates` table**:
  - Stores only lightweight per-folder summary metadata (`size`, `file_count`, `newest_mtime`, `subtree_digest`, `diff_status`, `complete`, `cached_at`) — **never duplicating file arrays**.
- **Impact**:
  - Applying a 20-file delta from `backend changes` is a `<5 ms` SQLite transaction instead of rewriting 30+ MB of JSON.
  - Single-file lookup for `/thumbnail`, `/file`, `/download` is `<1 ms` indexed query (with `rclone lsjson --stat` `0.43s` fallback on cold miss).
  - Eliminates the `21 MB` disk reads and `FolderCacheManager._lock` freezes from `to_acc_dict()`.
  - `File Search` becomes an indexed SQL query instead of scanning hundreds of MB of JSON files.
  - Single-file sync patches 1 row in SQLite instead of invalidating all 27,473 entries.

---

### Pillar 3 — Cache & Request Hygiene (Stopping Stalls & Connection Starvation)

- **Decouple single-file reads & thumbnails from full-folder listings**: `/thumbnail`, `/video/endpoints/thumbnail`, and non-strict `/file` read from SQLite / `last_good` cache immediately, falling back to O(1) `rclone lsjson --stat` (`0.43s`) rather than blocking on full-folder `lsjson`.
- **Raise / adapt `LSJSON_TIMEOUT_SECONDS`** (e.g. `30s` → `90s+` or higher for background full-reconcile fallback) so initial cold listings or cursor-reset reconciles on 27k–100k+ folders can actually complete under load.
- **Protect HTTP/1.1's 6-socket pool**:
  - Abort all in-flight thumbnail fetches immediately when navigation starts (before sending `/browse/endpoints/listing`).
  - Do not permanently cache transient `503`/`504` thumbnail failures in `failedUrls` (`thumbnails.js`).
- **Clean disconnect handling**: Catch `(BrokenPipeError, ConnectionResetError)` in `do_GET`/`do_HEAD`/`do_POST` without calling `render_error(500, ...)` after headers have already been sent.

---

### Pillar 4 — Server-Side Windowed Browsing for Huge Folders

Keep the fast compact-v2 full-folder path for normal folders (e.g., `<= 5,000` rows), and switch huge folders (`> 5,000` rows, like `Camera Uploads`) to **SQLite-backed windowed queries**:

- Server executes sort (`name`, `type`, `status`, `size`, `date`) and filter (`query`, `kind`, `status`, `type`) directly in SQLite (or pre-joined multi-backend view) and returns only the requested window (`offset`, `limit`, plus `total_count`).
- The existing virtualized table (`assets/js/browse/virtual-list.js`) requests windows on scroll/scrub with small overscan and LRU page caching.
- **Result**: Server CPU (`<20 ms`), wire payload (`~10–30 KB`), and browser memory stay **O(viewport)** whether `Camera Uploads` contains **27,000** or **500,000+** files — eliminating the 5–71s server rebuild cliff and mobile Safari RAM pressure permanently.

---

## 7. High-Level Composition & Review Questions

The four pillars compose incrementally without requiring a single big-bang cutover:
1. Request/cache safety fixes immediately eliminate today's `504`/socket-starvation outages.
2. SQLite + `FolderInfo` cleanup eliminates the 21 MB JSON bloat, global lock freezes, and 5–71s Python overhead.
3. Windowed browse removes the O(N) server-serialization and mobile-RAM ceiling.
4. Forked `rclone` (`backend changes` + `backend thumbnail`) replaces full-folder `lsjson` polling and 10 MB thumbnail downloads with O(delta) cursor sync and ~5 KB cloud thumbnails across both Dropbox and Google Drive.

### Questions to Align On Before Writing an Implementation Plan
1. **Cursor scope**: Should both Dropbox and Google Drive run **drive-wide** root cursors (updating the whole SQLite index in one ~0.3s poll), or should Dropbox also support folder-scoped cursors for targeted refreshes?
2. **Fork repo & release workflow**: Where should the `rclone` fork live (e.g., `github.com/spotco/rclone` on a tracked branch rebased on `v1.75.x`), and should `tools/build_tool_packs.py` build/pull from that fork's release artifacts?
3. **Windowed browse threshold & multi-backend comparison**: For huge folders (> 5,000 rows), should cross-backend comparison (`dropbox` vs `gdrive` vs `local`) be pre-materialized in SQLite (so `status` sort/filter works inside SQL `ORDER BY` / `WHERE` in O(log N))?
4. **Short-term fixes first?**: Should we ship Pillar 3's quick stability fixes right away while reviewing/planning the SQLite + forked-`rclone` work?
