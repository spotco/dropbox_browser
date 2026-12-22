# Plan: Video Streaming Performance Optimization & Server-Side ASS Burn-In Global Default

Date: 2026-12-22  
Status: **IMPLEMENTED & VERIFIED** — Core optimizations (Phases 0–5) implemented on `investigate/video-streaming-perf`, verified against unit/JS suites and live `gdrive:anime/` benchmarks on `MacPro2013` (primary target) and `macmini2011` (stress test).  
Dev Branch: `investigate/video-streaming-perf` (branched cleanly from `master` @ `2b8d5471`)  
Optimization Target Path: **Server-side ASS/text subtitle burn-in (`force_subtitle_burn_in=1`)** as the primary optimization target (no UI settings changes or stored-settings migration), with all optimizations designed to lift PGS burn-in, WebVTT sidecar, and remux paths as well.  
Target Platforms: **Windows (`windows-x64`) & Linux (`linux-x64`)** servers (tuned for `MacPro2013`, stress-tested on `macmini2011`); **mobile Safari/iOS, mobile Chrome, and desktop Chromium/Firefox/Safari** clients.

---

## Goal

Make **server-side ASS/text subtitle burn-in** the reliable, fast, global default for Dropbox Browser video playback, and eliminate the structural bottlenecks across remote I/O, subtitle extraction, FFmpeg filtering/encoding, backpressure throttling, and client startup so real-world streaming approaches the theoretical hardware and Google Drive ceilings across **all** configurations (forced ASS burn-in, native PGS bitmap burn-in, WebVTT sidecar, and subtitle-free remux).

### Standing Guardrails
- Keep `dropbox_browser` a dependency-free Python stdlib application using only bundled `.tools/` binaries (`ffmpeg`, `ffprobe`, `rclone`) — preserve the Windows PowerShell 5.1 / `.tools\windows-x64\python\python.exe` runtime invariant.
- Preserve all hard safety rules: read-only remote streaming, no delete/overwrite/upload behavior, safe local/remote path validation, no hotlinked assets.
- All automated live streaming benchmarks use the **`gdrive` backend only** on `/anime` (strictly read-only, isolated temp/cache directories, never disturbing a running port-8000 user server).
- Coordinate CPU/network-heavy benchmarks and distributed E2E runs via `sptmp2_network_computers` before claiming local (`MacPro2013`) or remote (`macmini2011`) hosts.
- Keep fallback paths intact: stock `rclone cat` fallback if persistent `rclone serve http` is disabled or fails; single-phase burn-in fallback if two-phase continuation cannot be used; clean WebVTT opt-out path.

---

## Baseline vs. Theoretical Ceiling vs. Plan Targets (`gdrive:anime/` on `MacPro2013`)

Measured on `MacPro2013` (Xeon E5-1650 v2 6C/12T, `.tools/linux-x64/bin/` FFmpeg `n8.1.1` + `rclone v1.76.1-DEV`, raw GDrive ceiling **45.5 MB/s** / persistent `rclone serve http` **29.5 MB/s**, **234–387 ms** range TTFB):

| Metric / Scenario | Current Baseline | Theoretical Ceiling | Plan Target |
| --- | --- | --- | --- |
| **Cold ASS burn-in startup (typical 200–480 MB MKV)** | **13.9–19.5 s** | ~1.5–2.5 s | **2.5–4.5 s** (-75% to -85%) |
| **Cold ASS burn-in startup (6.5 GB Blu-ray MKV, *Conan M24*)** | **94.1 s** | ~2.0–3.0 s | **3.5–5.5 s** (-94%) |
| **Warm replay / mid-video seek ASS burn-in (*Eureka Seven* `t=600s`)** | **13.7 s** (re-extracts 100%!) | ~1.3–2.0 s | **1.5–2.5 s** (-85%) |
| **Cold probe (*Fairy Tail* late-header MKV)** | **12.71 s** | ~2.60 s | **2.8–3.5 s** (-75%) |
| **Warm `/probe` (cache hit)** | **533–1,180 ms** | < 10 ms | **< 25 ms** (-97%) |
| **Encode throughput (1080p HEVC 10-bit + ASS burn-in)** | **1.04–1.62x** (`-readrate 1.1`) | **5.6–7.1x** | **4.0–6.0x** (instant OP/ED skip buffer) |
| **Backpressure steady-state speed (*5cm/s* copy)** | **0.59x** (32x `read1()` bug!) | **15.9–25.9x** | **>= 2.0x** under throttle, never sub-realtime |
| **Transcoded output bitrate (1.5–1.9 Mbps anime source)** | **5.5–9.0 Mbps** (`ultrafast`) | ~2.5–4.5 Mbps | **3.0–5.0 Mbps** (-30% to -45% mobile bandwidth) |
| **Native PGS bitmap burn-in (*Eureka Seven* / *Kyou Kara Maou* / *Conan M24*)** | **0.0–0.35x** / **HTTP 502 timeouts** | **3.44x** | **>= 2.5–3.4x**, **0 timeouts** |
| **WebVTT sidecar (opt-out) stop/switch hygiene** | 3x download storm + **8/8 leaked backfills** | 1x download, 0 leaks | **1x download, 0 leaks on stop** |

---

## High-Level Milestones

- [x] **Phase 0** — Reproducible `gdrive:anime/` benchmark harness & baseline regression suite + data-driven encoder preset/bitrate sweep on `MacPro2013`.
- [x] **Phase 1** — Fast, cached, two-phase ASS burn-in pipeline (unified `Temp/subtitle_cache/`, `.ass` native filter rendering, `mkvtimestamp_v2` byte-cutoff windowed cold start + seamless `#EXT-X-DISCONTINUITY` continuation, cancellable single-flight background full extraction).
- [x] **Phase 2** — Persistent per-backend `rclone serve http` loopback pool, loopback read pins, and adaptive range probing.
- [x] **Phase 3** — Backpressure `copy_exact_with_throttle` byte-quantum fix, `-readrate 0` tuning, 3s HLS segment cadence, MacPro-optimal encoder config (`superfast`, CRF 23, 6 Mbps VBV cap), and MKV stereo AAC copy.
- [x] **Phase 4** — Native PGS bitmap burn-in rescue (single-overlay + `eof_action=pass:repeatlast=0`, disabling slow synthetic PGS shadow/stroke passes) and WebVTT leaked-backfill cancellation.
- [x] **Phase 5** — Client startup waterfall trimming (`HEAD` pin folded into `/probe`), `hls.js` buffer tuning, regression test suites, and live `gdrive:anime/` benchmarks on `MacPro2013` + stress test on `macmini2011`.

---

## Detailed Implementation Plan

### Phase 0 — Reproducible `gdrive:anime/` Benchmark Harness & Regression Guardrails

Establish a repeatable, committed (or scriptable under `misc/`) benchmark command so every phase is validated quantitatively against the Phase 0 baseline rather than guesswork.

- [ ] **Upgrade benchmark runner (`misc/benchmark_video_startup.py` or new `misc/benchmark_video_streaming.py`):**
  - Support isolated `--backend gdrive` testing against the representative `/anime` matrix (small H.264 MKV, 1080p HEVC 10-bit ASS, 1080p AV1 10-bit ASS, late-header MKV, large attachments MKV, multi-GB Blu-ray MKV with ASS + PGS, PGS-only DVD/BD MKV, subtitle-free MP4).
  - Measure per-stage timings: `HEAD`, cold/warm `/probe`, subtitle extraction time, `POST /session`, `playlist` ready, `init.mp4` + `seg0` ready (TTFF), 15s steady-state encode speed (`x realtime`), average segment bitrate (Mbps), mid-video seek (`t=600s`), 3x concurrent sessions, backpressure throughput, and post-stop leaked background task count.
  - Output structured JSON + markdown summary table for clean before/after diffs.
- [ ] **Baseline test check:**
  - Verify current `video`, `streaming`, `rclone`, `web` Python test groups and `npm run test:js` pass cleanly on `investigate/video-streaming-perf` before making edits.

---

### Phase 1 — Scope Guardrail (Owner Decision: Keep UI Settings & Stored Defaults Untouched)

Per owner direction:
- Do **not** migrate persisted `localStorage` subtitle settings and do **not** add or modify UI settings controls/labels.
- Treat server-side ASS burn-in (`force_subtitle_burn_in=1`) logically in the backend/client performance architecture as the primary target path while preserving existing Style-Parity UI controls (`fontSizePx`, `offsetPx`, `stroke`, `shadow`, `background`).

---

### Phase 2 — Fast, Cached, Two-Phase ASS Burn-In Pipeline (Highest-Impact Win)

Eliminate the 14s–94s cold-start and 14s–94s every-seek full-file download penalty, and speed up libass frame rendering by ~3x.

#### 2A. Unified Persistent Subtitle Disk Cache (`dropbox_browser/video.py`, `dropbox_browser/video_burnin.py`)
- [ ] **Reuse `_subtitle_cache_store(app)` (`Temp/subtitle_cache/`) for burn-in assets:**
  - Key cached full-track subtitle files by the existing content-aware cache key (`build_subtitle_cache_key` with `content_id` / `backend_scope` / `source_version` / `file_size` / `subtitle_stream_index` + format suffix `.ass` or `.srt`).
  - On **cache hit** (replay, resume, style change, or **any mid-video seek**), materialize the session subtitle file directly from disk cache with in-memory rebasing (`-start_time_seconds`) in **< 10 ms** — zero remote download!
  - Automatically cleared by existing `clear_video_caches()`.
- [ ] **Cancellable single-flight background full extraction:**
  - Track active full-track extraction jobs per `(cache_key)` with a dedicated cancellation handle + subprocess handle (`Popen`, not blocking `subprocess.run`).
  - When a session starts or seeks, reuse an already-running full extraction for the same `(file, stream)` instead of launching duplicates.
  - Cancel/terminate orphaned extraction processes when the user switches videos or stops playback (preventing bandwidth leaks), while optionally allowing nearly-finished extractions on small episodes to complete only if no newer playback needs the connection.
  - Tag extraction HTTP requests (or route through the Phase 3 loopback proxy with explicit cancellation tokens) so canceling a job immediately closes the upstream stream and avoids extra uncached `rclone stat` calls.

#### 2B. Native `.ass` Generation & Fast `ass=` Filter (`dropbox_browser/video_burnin.py`)
- [ ] **Replace unsanitized SRT pipeline with clean `.ass` rendering:**
  - Extract subtitle streams via fast `-vn -an -dn -c:s copy` (when codec is `ass`/`ssa`) or `-c:s ass` (for `subrip`/`webvtt`/`mov_text`), producing a canonical `.ass` file.
  - Implement fast Python ASS rewriting (`prepare_burnin_ass_file`):
    - **Style-Parity Mode (default, matching existing UI controls):** Write a clean `[Script Info]` (`PlayResX`/`PlayResY=288`) and single `[V4+ Styles]` `Default` entry generated from the user's `font_size_px`, `offset_px`, `stroke_enabled`, `shadow_enabled`, `background_enabled`; normalize dialogue lines to style `Default`, strip overriding `{\fn...}` / `{\fs...}` / font-lookup tags (preserving `{\i1}`/`{\b1}`/`{\u1}`), and rebase `Start`/`End` timestamps by `-start_time_seconds` (dropping cues ending `<= 0`).
    - **Optional Original-ASS Mode (if approved in Open Question #2):** Preserve original `[V4+ Styles]`, positioning tags, and optionally extract embedded MKV font attachments (`-dump_attachment:t ""`) into `session_dir/fonts/` with `ass=filename='burnin.ass':fontsdir='fonts'`.
  - Render via FFmpeg's `ass=filename='burnin.ass'` filter (measured **5.64x** vs **1.82x** for unsanitized `subtitles=burnin.srt` — eliminates fontconfig thrashing).
  - Pre-apply `format=yuv420p` cleanly where appropriate for 10-bit HEVC/AV1 inputs so libass avoids unnecessary 10-bit↔8-bit conversions while preserving color accuracy.

#### 2C. Two-Phase Seamless HLS Continuation for Cold Large Files (`dropbox_browser/video.py`)
- [ ] **Size-aware startup strategy:**
  - **Cache hit:** Single-phase HLS using cached full `.ass` (**0 ms** extraction wait).
  - **Local file or small remote file (`<= 64 MiB`, configurable `VideoBurnInTwoPhaseMinBytes`):** Single-shot full extraction into `subtitle_cache` (~0.5–1.5s) → single-phase HLS.
  - **Cold remote file (`> 64 MiB`):**
    1. **Phase 1 (Fast Startup Window):** Extract only `[start_time_seconds, start_time_seconds + window_seconds]` (e.g. `window_seconds = 60s` aligned to segment boundary, using `-ss <start> -t <window + 5> -vn -an -dn` -> ~10–45 MB, **~0.5–1.5s** over Phase 3 loopback!). Immediately launch Phase 1 HLS FFmpeg with `-ss <start> -t <window_seconds>` writing `phase_0.m3u8` + `init_0.mp4` + `seg_0_*.m4s`.
    2. **Concurrent Background Full Extraction:** Simultaneously kick off the single-flight full-track extraction into `Temp/subtitle_cache/`. For typical 200–480 MB anime episodes, this finishes in ~7–12s — long before playback reaches `t=60s`!
    3. **Phase 2 (Seamless Continuation):** As Phase 1 approaches completion (or immediately once Phase 1 finishes encoding its window), compute exact `handoff_time = start_time_seconds + actual_phase1_duration` from Phase 1's `#EXTINF` sum:
       - If the full `.ass` is now in `subtitle_cache`, launch Phase 2 from `handoff_time` to EOF using the cached full `.ass`.
       - If the full `.ass` is still downloading (e.g., 6.5 GB Blu-ray *Conan M24* at `t=60s`), launch the next rolling window (`120s` chunk, taking ~2.5s) while full extraction continues, and switch to the full cache on the subsequent phase once ready.
    4. **Server-Managed Master Playlist Stitching (`/video/endpoints/session/playlist`):**
       - Dynamically compose `stream.m3u8` from active phase sub-playlists: emit Phase 1's `#EXT-X-MAP:URI="...init_0.mp4"` and segments, then `#EXT-X-DISCONTINUITY` + `#EXT-X-MAP:URI="...init_1.mp4"` + Phase 2 segments with monotonically increasing `#EXT-X-MEDIA-SEQUENCE` / segment continuity, emitting `#EXT-X-ENDLIST` **only** when the final phase reaches true EOF.
       - Never expose an intermediate `#EXT-X-ENDLIST` to `hls.js` or iOS Safari!
       - Preserve `encoded_media_end_seconds` tracking, session status reporting, corrupt-recovery logic, and clean `stop_session` termination across all phase subprocesses.
- [ ] **Unit & integration tests (`tests/test_video_burnin.py`, `tests/test_video_endpoints.py`):**
  - Test ASS rewriting/rebasing/sanitization, cache hits across seeks, single-flight dedup & cancellation on stop, two-phase playlist stitching with `#EXT-X-DISCONTINUITY`, exact `#EXTINF` handoff math (zero cue drift across phase boundary), empty-window edge case (e.g., silent intro with zero cues in `0..60s` — must still render cues in Phase 2!), and seek past last cue.

---

### Phase 3 — Persistent `rclone serve http` Loopback Pool, Leaf Stat Cache & Adaptive Probing

Eliminate the 800–1,847 ms per-range `rclone cat` cold-start penalty (3–8 spawns per play/seek = 2.5–9s wasted) and the 533–1,180 ms warm-probe stat penalty.

- [ ] **Persistent per-backend `rclone serve http` loopback sidecar (`dropbox_browser/rclone_http_pool.py` + `dropbox_browser/rclone.py`):**
  - Lazily start at most one `rclone serve http <remote>:` process per active remote backend on `127.0.0.1:0` (ephemeral free port, `--read-only`, `--vfs-cache-mode off` or minimal metadata-only dir-cache, `--dir-cache-time 60s`, `--user` + random 32-byte per-process `--pass` Basic Auth token so no other local process/user can query it).
  - Manage full lifecycle: idle auto-shutdown (e.g., 10 min idle), health check / crash auto-restart with backoff, clean `atexit` + server shutdown termination, and config toggle (`VideoRcloneServeHttpEnabled`, default `true`).
  - Route `/file` remote byte-range streaming (`handlers.py`) through an internal `http.client` pooled connection to the loopback `rclone serve http` server — **still proxied through `/file`** so backend pinning, `ArtifactIdentity`, backpressure throttling, disconnect cancellation, and session lifecycle remain 100% centralized.
  - Transparent automatic fallback to `rclone cat` if disabled, if `rclone serve http` fails to start, or on non-supported remote/test fake configurations.
- [ ] **Short-TTL leaf stat cache (`dropbox_browser/read_resolver.py` / `dropbox_browser/listingcache.py`):**
  - Cache single-file metadata `(size, mod_time, version, remote_id)` for a short TTL (e.g. `15–30s`, invalidated on sync/write) and reuse listing/index metadata when already fresh, so `/file HEAD` + `/probe` + `/session` + subtitle extraction don't each pay 1,300 ms for repeated `rclone lsjson --stat` calls.
  - Brings warm `/probe` from **533–1,180 ms → < 25 ms**.
- [ ] **Adaptive header probing (`dropbox_browser/video.py`):**
  - With persistent `rclone serve http`, `ffprobe` range-seeking takes **~0.5–2.6s** (even on late-header *Fairy Tail*!).
  - Replace the blind synchronous 8 MiB header download (`_probe_header_cache`) with:
    1. Check persistent `probe_cache` first (hit = <5 ms).
    2. Probe directly over the loopback-backed `/file` URL (letting `ffprobe` fetch only the exact header + EOF `Cues`/`Tracks` ranges it needs — typically 256 KB–1 MB instead of blindly downloading 8 MiB and discarding it on *Fairy Tail* / *Silent Witch*!).
    3. Keep `header_cache` only as an optional fallback when `rclone serve http` is unavailable.
- [ ] **Tests (`tests/test_rclone.py`, `tests/test_video_internal_loopback.py`, `tests/test_video_endpoints.py`):**
  - Test loopback pool startup, Basic Auth enforcement, range `206`/`416` parity, cancellation/disconnect handling, crash recovery, idle teardown, and automatic fallback to `rclone cat`.

---

### Phase 4 — Throughput, Backpressure Bugfix, HLS Segment Cadence & Encoder Optimization

Unlock the server's actual CPU & GDrive throughput (5–15x realtime instead of 0.59x–1.1x) while reducing mobile bandwidth by 30–45% and cutting Time-To-First-Frame.

- [ ] **Fix the 32x over-throttling bug in `copy_exact_with_throttle` (`dropbox_browser/streaming.py`):**
  - Currently `StallGuardedReader.read(2 MiB)` calls `read1()` (returning 64 KiB on Linux pipes), causing `copy_exact_with_throttle` to sleep on every 64 KiB chunk instead of once per byte quantum (`buffer_size` / target byte rate) — collapsing *5cm/s* from **15.9x → 0.59x**!
  - Fix by tracking accumulated `bytes_since_throttle` (or token-bucket / byte-quantum pacing) so `decision_fn()` / `sleep_fn()` scales strictly proportionally to actual bytes transferred, independent of OS pipe chunk size (`4 KiB`–`64 KiB` vs `2 MiB`).
  - Add a dedicated regression test in `tests/test_streaming.py` simulating a 64 KiB `read1()` pipe to lock this down permanently.
- [ ] **Tune `-readrate` and backpressure watermarks (`dropbox_browser/config.py`, `config.json`, `dropbox_browser/video.py`):**
  - Raise or uncap `VideoFFmpegReadRate` (e.g., default `0` for `video_copy` and `0` or `4.0` for transcode, relying on the fixed server backpressure watermarks to throttle cleanly once a healthy ahead-buffer of `90–150s` is built).
  - Benefit: Builds 90–150s of ahead-buffer in ~15–20s, making **in-session OP/ED skipping (+90s)** instant (`0 ms` seek!) without restarting FFmpeg, while keeping disk/bandwidth bounded once ahead-buffer reaches high-water mark.
- [ ] **Shorter HLS segment duration (`dropbox_browser/video.py`, `dropbox_browser/assets/js/video/compatibility-core.js`, `compatibility.js`, `subtitles.js`):**
  - Reduce `HLS_SEGMENT_DURATION_SECONDS` from `6.0s` to **`3.0s`** (or **`2.0s`**, configurable; benchmark showed `2s` cuts local TTFF by **-40%**, from `1.71s → 1.02s`, with negligible playlist overhead).
  - Ensure `-force_key_frames expr:gte(t,n_forced*<seg_dur>)` matches `-hls_time <seg_dur>`, and update client-side `compatibility.js` / `subtitles.js` to always prefer the server-reported `hls_segment_duration_seconds` (and actual `#EXTINF` durations) rather than hardcoding `6`.
- [ ] **Encoder preset / bitrate efficiency (`dropbox_browser/video.py`, `dropbox_browser/config.py`):**
  - Currently `libx264 -preset ultrafast -crf 23` bloats 1.5–1.9 Mbps HEVC anime to **5.5–9.0 Mbps** (3x–6x source size!), hurting mobile Wi-Fi/cellular smoothness and buffering.
  - Switch default preset to **`superfast`** on multi-core hosts (`>= 4` logical cores) with **`-crf 23`** (or `-crf 24` + gentle VBV cap `-maxrate 6M -bufsize 12M` for 1080p), while automatically selecting **`ultrafast`** on constrained hosts (`<= 4` threads / low CPU budget like `macmini2011`), configurable via `VideoFFmpegPreset` / `VideoFFmpegCrf` / `VideoFFmpegMaxBitrateMbps`.
  - Benchmark confirmed `superfast` runs at **5.55x realtime (135 fps)** on `MacPro2013` while shrinking segment bytes by **-26%** (and with CRF 24 / VBV cap, **-35% to -45%**) with sharper anime line art!
- [ ] **Allow stereo AAC copy from MKV (`dropbox_browser/video.py`):**
  - Inspect `_AAC_COPY_SAFE_EXTENSIONS = frozenset({".m4v", ".mp4"})` (line 429): allow 2-channel AAC (`codec_name == "aac"`, `channels <= 2`, valid sample rate) from `.mkv`/`.mka` with `-bsf:a aac_adtstoasc` (when needed for fMP4 muxing), saving ~5–10% CPU and preserving original audio quality on files like *Eureka Seven* and *Anne Shirley*.
  - Verify fMP4 AAC playback on both desktop Chromium (`hls.js`) and WebKit/Safari.

---

### Phase 5 — Native PGS Bitmap Burn-In Rescue & WebVTT Storm / Backfill Leak Cleanup

Ensure non-ASS tracks (Blu-ray PGS bitmaps) and WebVTT opt-out mode also work fast and leak-free.

- [ ] **Fix PGS bitmap burn-in 0.35x stall & HTTP 502 timeouts (`dropbox_browser/video.py`):**
  - Root causes verified empirically:
    1. Current default stroke+shadow builds `format=rgba,split=6` + 5x `colorchannelmixer` + **6 serial full-frame 1080p `overlay`** passes (**0.35x** on *Eureka Seven*, **HTTP 502** on *Kyou Kara Maou* and *Conan M24*).
    2. Missing `eof_action=pass:repeatlast=0` on `overlay` causes framesync startup stalls when PGS packets don't appear until several seconds into the file (*Conan M24* timed out at 31.6s even with 1 overlay!).
  - Fix:
    - Always include `eof_action=pass:repeatlast=0` (and `shortest=0`) on bitmap `overlay` filters so video frames pass through immediately before the first PGS cue arrives.
    - Replace the 6-pass full-frame overlay chain with a **single `overlay=eof_action=pass:repeatlast=0`** pass onto `[0:v:0]` (benchmarked **3.44x = 10x faster**!).
    - If optional shadow/stroke is still desired for PGS (see Open Question #5), composite shadow/outline onto the sparse subtitle bitmap *before* the single overlay onto `[0:v:0]`, or disable synthetic stroke on PGS by default since Blu-ray PGS bitmaps already carry crisp baked-in outlines.
- [ ] **Eliminate WebVTT 3x download storm & fix leaked backfill threads (`dropbox_browser/video.py`, `dropbox_browser/assets/js/video/subtitles.js`, `compatibility.js`):**
  - **Cancel backfill on `stop_session` / track switch:** Store active `playback_sync_token` + session cancellation event on the manager and pass a real cancellation handle (`Popen` kill + `RcloneCancelToken`) into `_run_subtitle_window_backfill`; verify `stop_session` immediately aborts any in-flight backfill subprocess (**0/8 leaks**).
  - **Eliminate duplicate `/subtitles/all` + `/subtitles/window` + backfill storm:** When WebVTT opt-out mode is active, share the exact same unified `Temp/subtitle_cache/` single-flight extractor as burn-in (converting cached `.ass`/`.srt` → `.vtt` locally in <10 ms!), and never launch `/subtitles/all` concurrently with `_run_subtitle_window_backfill`.
  - **Non-blocking reveal:** Never gate initial video playback reveal behind a 300s full-window WebVTT download; use a short startup window (`30–60s`) or reveal video immediately while cues mount asynchronously.
- [ ] **Regression tests (`tests/test_video_endpoints.py`, `tests/e2e/video-subtitle-bitmap.integration.spec.js`):**
  - Add unit test verifying PGS filter uses single overlay with `eof_action=pass:repeatlast=0` and handles delayed-first-cue PGS streams without stalling.
  - Add unit test verifying `stop_session` cancels `_run_subtitle_window_backfill` and leaves zero lingering threads/subprocesses.

---

### Phase 6 — Client Startup Waterfall Trim, Mobile Verification & Final Acceptance

Shave remaining client round-trips and validate everything end-to-end across desktop, mobile Safari/WebKit, and live `gdrive:anime/` on both `MacPro2013` and `macmini2011`.

- [ ] **Trim redundant client startup round-trip (`dropbox_browser/assets/js/video/playback.js`, `probe.js`, `dropbox_browser/handlers.py`):**
  - Have `/video/endpoints/probe` return the resolved pin headers (`X-Media-Pinned-Backend`, `X-Media-Pinned-Version`, `X-Media-Requested-Backend`) directly in its JSON/headers when no pin is supplied yet, eliminating the separate blocking serial `HEAD /file` round-trip before `/probe` (~1–1.5s saved on cold start, ~200 ms on warm start).
  - Keep `HEAD /file` fallback only if needed for non-compatibility or legacy paths.
- [ ] **Client `hls.js` & playlist polling tuning (`dropbox_browser/assets/js/video/compatibility.js`):**
  - Tune `hls.js` manifest refresh / low-latency start (`startFragPrefetch: true`, sane `maxBufferLength` matching the faster server encode speed) so the player grabs `seg_0` immediately upon availability and transitions seamlessly across `#EXT-X-DISCONTINUITY` (Phase 1 → Phase 2).
- [ ] **Comprehensive Verification Suite:**
  - Run Python unit groups: `video`, `streaming`, `rclone`, `web`, `cache`, and full `unittest discover -s tests`.
  - Run `npm run test:js`.
  - Run Playwright E2E video specs (including `video-subtitle-force-burnin`, `video-subtitle-size-parity`, `video-subtitle-bitmap`, `video-subtitle-startup-wait`, `video-subtitle-fullscreen-layout`, plus a new two-phase discontinuity & mobile-viewport E2E spec) — test both Chromium (`hls.js`) and WebKit (native HLS) projects where available.
  - Coordinate via `sptmp2_network_computers` and run the Phase 0 live `gdrive:anime/` benchmark matrix on **both** `MacPro2013` (6C/12T) and `macmini2011` (2C/4T low-end host):
    - Cold ASS burn-in across all 10 anime files (including 6.5 GB *Conan M24*, *Eureka Seven*, *Kyou Kara Maou*, *Fairy Tail*, *Fruits Basket*, *5cm/s*, *Silent Witch*, *Anne Shirley*, *Akagami*).
    - Warm replay & mid-video seek (`t=600s`, `t=1800s`).
    - Phase 1 → Phase 2 boundary playback verification (smooth audio/video + exact subtitle sync across `t=60s`).
    - 3x concurrent 1080p burn-in stress test.
    - Backpressure steady-state test & post-stop zero-leak audit.
  - Record final before/after scorecard in a completion receipt and update `docs/video-player.md` + `docs/configuration.md`.

---

## Owner Decisions (Recorded 2026-12-22)

1. **Settings Migration:** Do **not** migrate existing persisted settings defaults; treat server-side ASS burn-in logically in the codebase as the primary target path for optimization.
2. **UI Settings:** Do **not** change any UI settings or add new UI toggles; preserve existing Style-Parity controls.
3. **Encoder Preset & Bitrate Caps:** Choose the optimal preset/CRF/VBV settings from actual empirical data on `MacPro2013` (do not handicap `MacPro2013` for `macmini2011`); use `macmini2011` as a post-implementation stress test and report results.
4. **Persistent `rclone serve http` Sidecar:** Approved (lazy, read-only, localhost-only, randomly authenticated, with idle shutdown and `rclone cat` fallback).
5. **PGS Synthetic Stroke/Shadow:** Approved to disable expensive multi-pass PGS shadow/stroke effects that cause performance issues (use a single fast `overlay=eof_action=pass:repeatlast=0` pass).
