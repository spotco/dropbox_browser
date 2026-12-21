# 2026-12-20 Plan: Video Corruption Recovery, Hash Diff Tooling, and Detective Conan Repair

## Goal

1. Preserve copies of corrupted Dropbox files under `dropbox:Codex/2026-12-20-detective-conan-corrupt-backup/`.
2. Harden video streaming (Video Player pane and `/preview` player) so hitting a corrupted section skips/seeks to the next playable portion instead of freezing/stopping, while showing a non-blocking temporary error toast (reusing the existing toast UI) with the error timestamp and filename. Add a code-generated synthetic failing-then-passing regression test.
3. Add backend hash-diff functionality comparing local files against a target remote backend (`dropbox`, `gdrive`, etc.) and expose a hidden-by-default `"Check Diff"` button in the Browse Sync column via a browser console command.
4. Use the new backend hash-diff tool (temporarily pointing local root to `D:\`, strictly read-only) to scan every file in `anime/[PsyPlex] Detective Conan 1-1006 + Movies 1-23 Batch/` and identify all corrupted files on Dropbox and Google Drive.
5. Back up any newly discovered corrupted files and upload clean copies from `D:\` to both Dropbox and Google Drive without ever modifying any file on `D:\`.

---

## Known Corrupted Files (Initial 5 Episodes)

All 5 initial episodes were verified **100% clean** in source (`D:\anime\[PsyPlex] Detective Conan 1-1006 + Movies 1-23 Batch\`: 0 `ffprobe`/`ffmpeg` decode errors, 0 zero-byte holes, full frame count) and **corrupted** in Dropbox. Local copies of the bad Dropbox files are also archived at `Temp/bad_dropbox_conan/`.

| Episode | Relative Path | Source Size (`D:\`) | Dropbox Size | Same Size? | Source SHA-256 | Dropbox SHA-256 | Corruption Details & First Error Position |
| --- | --- | ---: | ---: | :---: | --- | --- | --- |
| **S03E14** | `Season 3/Detective Conan - S03E14 - Baron of the Night Murder Case (1) SDTV-Judas.mkv` | 74,735,745 | 74,735,745 | Yes | `db6657b06b82d43201d00c89cc0fb7dbb838265589068b1dd42fd4b8b7575950` | `02dd7b9a891fec941d86b24ef55d48f03c5038ee3c8b3f5d5db5d692b742bfd5` | 36 zero-byte holes (15,040,514 B / 20.12%), 15 EBML/HEVC errors; 15 gaps between `00:02:48.384` and `00:09:13.351` (largest `00:02:48.384 -> 00:07:50.060`, 301.68 s missing). First bad byte `0xf34847`. |
| **S03E27** | `Season 3/Detective Conan - S03E27 - The Kidnapping of a Popular Artist Case (1) SDTV-Judas.mkv` | 72,160,837 | 55,676,068 | No | `bff2db79fe62cf88e5f2d54fd294fd12ab6bc8231bbc76a4bdcdc9030c99dac3` | `859e1c1394fdd2756f758ae955e7b21a5920cebc27d5d4785c94e1bb2b542c82` | Truncated tail: missing final 16,484,769 B (~5m26s) and trailing `Cues`. `File ended prematurely` at `00:19:02.314` (header duration `00:24:27.974`). |
| **S03E28** | `Season 3/Detective Conan - S03E28 - The Kidnapping of a Popular Artist Case (2) SDTV-Judas.mkv` | 66,171,684 | 66,171,684 | Yes | `c71ae317e90637aaf5302a090c15f043d1834a7612e98f045799c00f59d4d0c5` | `45db1b1a0009a4f5099572df8ebc67370f7f511f0a7a83653bf4a7b7c1d71835` | Leading 292,447 B (`0x00000000–0x0004765f`, 0.44%) zeroed out; EBML header & TrackEntry destroyed (`0x00 at pos 0`). Unprobeable / unplayable. |
| **S04E18** | `Season 4/Detective Conan - S04E18 - The Memories of the First Love Case (1) SDTV-Judas.mkv` | 64,679,128 | 64,679,128 | Yes | `99ca509367829b9f761fb5ad5e76264b1b79aaa3104514e89c66b53dbaec7ae2` | `7b783a56b80712f3f27bdec1f478f84b4caea9a5c1ee8fd9744231d3f36c8705` | 5 zero-byte holes (4,849,664 B / 7.50%), 3 EBML errors & HEVC RPS errors; 3 gaps: `00:01:32.057 -> 00:03:20.207` (108.15 s), `00:16:52.435 -> 00:17:20.004` (27.57 s), `00:18:41.586 -> 00:18:43.963` (2.38 s). First bad byte `0xc3b120`. |
| **S04E19** | `Season 4/Detective Conan - S04E19 - The Memories of the First Love Case (2) SDTV-Judas.mkv` | 64,823,829 | 64,823,829 | Yes | `0857ae91a2ccfb4a6db1065f574e3a1277e263742e89d63260acede351e0a3ad` | `f57134683f435b59ef58bf55721a40a8980c694e0d64885878a86766b073a1df` | 1 exact 16 MiB zero-byte hole (`0xe8c448–0x1e8c448`, 16,777,216 B); 1 gap: `00:02:18.145 -> 00:09:37.542` (439.40 s missing). First bad byte `0xe8c448`. |

### Root Cause of Streaming Hang on Corrupted Videos

1. **FFmpeg `-readrate` stalls across PTS jumps**: When FFmpeg reads across a zero-filled hole (e.g., `01:32 -> 03:20` or `02:18 -> 09:37`), the next valid packet's DTS jumps by 108–439 seconds, causing `-readrate 1.1` to sleep for minutes before emitting the next HLS segment.
2. **Audio-less filler segments stall browser MSE / `hls.js`**: Even without `-readrate`, FFmpeg's CFR video muxing fills the timestamp gap with frozen duplicate video frames while emitting **0 audio packets** for those segments, causing `<video>` / `hls.js` to stall indefinitely at the audio buffer hole.
3. **Undrained FFmpeg `stderr` pipe**: `VideoSessionManager.create_session` opened `stderr=subprocess.PIPE` without continuously draining it after `_wait_for_playlist`, losing live demux/decode error signals (`invalid as first byte of an EBML number`, `File ended prematurely`, HEVC RPS errors).
4. **Truncated / headerless files**: Seeking past premature EOF (`S03E27` > `19:02`) produced 0-second segments or failed; headerless files (`S03E28`) failed at `00:00` without a user-facing non-blocking error toast.

---

## Execution Steps & Tracking

- [x] **[1] Backup bad files on Dropbox** to `dropbox:Codex/2026-12-20-detective-conan-corrupt-backup/` (14 corrupted Dropbox files total: initial 5 + 9 additional discovered in Step 5).
- [x] **[2] Create dated plan** (`plans/2026-12-20/PLAN_VIDEO_CORRUPTION_RECOVERY_AND_HASH_DIFF.md`).
- [x] **[3] Harden video playback & preview against corrupt sections**:
  - Continuously drain FFmpeg `stderr` on `VideoHlsSession`, classify container/decode/EOF errors, probe exact `(error_at_seconds, resume_at_seconds)` via `find_next_playable_timestamp`, expose `media_error` on `/video/endpoints/status`, and add `GET /video/endpoints/next-playable`.
  - Updated Video Player (`assets/js/video/compatibility-core.js`, `compatibility.js`, `playback.js`, `assets/css/video.css`) and Preview Player (`assets/js/photo-map-preview.js`, `photo-map-preview.css`) to automatically skip/seek past corrupt sections, reuse the existing non-blocking temporary error toast (`#video-playlist-save-toast` / `.music-playlist-save-toast[data-variant="error"]`) with timestamp and filename (including full-window/fullscreen stage portaling), and handle premature EOF / unplayable headers cleanly.
  - Added code-generated synthetic tests: `tests/test_video_corrupt_recovery.py`, `tests/js/video-corrupt-recovery.test.js`, `tests/e2e/fixtures/video_corrupt_generated_fixture.py`, `tests/e2e/video-corrupt-recovery.integration.spec.js`. Verified tests failed before the fix and passed after (`3/3` repeat Playwright Chromium runs, `203/203` Python `video` tests, `473/473` JS unit tests).
  - Verified live streaming recovery across all 5 real corrupted episodes (`S03E14`: `168.384s -> 480.779s`, `S04E18` hole 1: `92.057s -> 200.207s`, `S04E18` hole 2: `1012.435s -> 1044.175s`, `S04E19`: `138.145s -> 577.542s`, `S03E27`: `premature_eof` at `1142.273s`, `S03E28`: structured `corrupt_container_data` at `0.0s`).
- [x] **[4] Add backend hash-diff check + console-enabled Sync column `"Check Diff"` button**:
  - Added `dropbox_browser/hash_diff.py` (`compute_dropbox_content_hash`, `compute_local_file_hashes`, `check_file_hash_diff`, `scan_folder_hash_diff`, `HashDiffScanManager`).
  - Added routes `POST /browse/endpoints/hash-diff`, `POST /browse/endpoints/hash-diff-scan`, and `GET /browse/endpoints/hash-diff-scan?id=<job_id>`.
  - Added console-gated Sync column `"Check Diff"` button (`window.enableHashDiffCheck(true)` / `window.DropboxBrowseDebug.setHashDiffEnabled(true)`), hidden by default.
  - Added `tests/test_hash_diff.py` and `tests/js/hash-diff-ui.test.js` (all passing).
- [x] **[5] Full Detective Conan batch scan (`1,116` total entries / `1,115` local files / `300.98 GiB`)**:
  - Ran read-only via `POST /browse/endpoints/hash-diff-scan` with temporary `--local-root D:\` on port `8002` (`workers=1`, 27m 15s).
  - Verified `D:\` baseline snapshot before and after: `1,115` files, `0` added, `0` removed, `0` modified.
- [x] **[6] Backup newly found bad files & upload clean `D:\` files to Dropbox and GDrive**:
  - Verified all 10 newly discovered mismatched `D:\` source files have `0` 16 KiB zero-blocks and `0` `ffmpeg` decode errors.
  - Backed up the 9 newly discovered corrupted Dropbox files to `dropbox:Codex/2026-12-20-detective-conan-corrupt-backup/`.
  - Uploaded clean `D:\` copies with `--ignore-times` to Dropbox (14 files; `S03E03` already matched Dropbox) and Google Drive (15 files).
  - Re-verified all 15 repaired files via `POST /browse/endpoints/hash-diff` -> **15/15 `match` on BOTH Dropbox (`dropbox`) and Google Drive (`md5`)**.

---

## Full Scan Results (Step 5)

- **Total entries compared**: `1,116` (`1,115` files on `D:\`; `1,005` shared with Dropbox & GDrive)
- **Bit-for-bit matched prior to repair**: `990` on Dropbox, `989` on Google Drive (`989` matched on both)
- **Corrupted / Mismatched files found**: **15 total** (14 corrupted on both Dropbox & GDrive + 1 [`S03E03`] matching Dropbox but corrupted on GDrive)

| # | Relative Path | `D:\` Size (B) | Remote Size Before (B) | Dropbox Before | GDrive Before | `D:\` FFmpeg / Zero Check | Repaired & Verified |
| --- | --- | ---: | ---: | --- | --- | --- | --- |
| 1 | `Season 3/Detective Conan - S03E02 - The Ojamanbō Murder Case SDTV-Judas.mkv` | 67,720,831 | 59,908,908 | `size_mismatch` | `size_mismatch` | Clean (0 errs) | Both `match` |
| 2 | `Season 3/Detective Conan - S03E03 - Holmes Freak Murder Case (1) SDTV-Judas.mkv` | 68,871,997 | 68,871,997 | `match` | `hash_mismatch` | Clean (0 errs) | Both `match` (uploaded to GDrive) |
| 3 | `Season 3/Detective Conan - S03E14 - Baron of the Night Murder Case (1) SDTV-Judas.mkv` | 74,735,745 | 74,735,745 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 4 | `Season 3/Detective Conan - S03E27 - The Kidnapping of a Popular Artist Case (1) SDTV-Judas.mkv` | 72,160,837 | 55,676,068 | `size_mismatch` | `size_mismatch` | Clean (0 errs) | Both `match` |
| 5 | `Season 3/Detective Conan - S03E28 - The Kidnapping of a Popular Artist Case (2) SDTV-Judas.mkv` | 66,171,684 | 66,171,684 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 6 | `Season 4/Detective Conan - S04E18 - The Memories of the First Love Case (1) SDTV-Judas.mkv` | 64,679,128 | 64,679,128 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 7 | `Season 4/Detective Conan - S04E19 - The Memories of the First Love Case (2) SDTV-Judas.mkv` | 64,823,829 | 64,823,829 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 8 | `Season 7/Detective Conan - S07E12 - The 20 Year old Murder Case - The Symphony Serial Murders SDTV-Baaro.mkv` | 647,224,986 | 643,374,332 | `size_mismatch` | `size_mismatch` | Clean (0 errs) | Both `match` |
| 9 | `Season 8/Detective Conan - S08E08 - The Tenth Passenger (part 1) SDTV-KnKF.avi` | 179,666,944 | 179,666,944 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 10 | `Season 8/Detective Conan - S08E09 - The Tenth Passenger (part 2) SDTV-KnKF.avi` | 180,205,568 | 180,205,568 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 11 | `Season 8/Detective Conan - S08E10-E11 - The Black Wings of Icarus (part 1) + The Black Wings of Icarus (part 2) SDTV-DCTP.avi` | 366,989,312 | 366,989,312 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 12 | `Season 8/Detective Conan - S08E14 - The Deduction That Was Too Good SDTV v2-AZFS.avi` | 180,729,856 | 180,729,856 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 13 | `Season 8/Detective Conan - S08E15 - The Entrance to the Maze - The Anger of the Colossus SDTV-Neg.avi` | 349,407,232 | 349,407,232 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 14 | `Season 9/Detective Conan - S09E26 - The Gunshot in the Sunflower Building SDTV-AZFS.avi` | 179,464,192 | 179,464,192 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |
| 15 | `Season 12/Detective Conan - S12E11 - Red Horse Inside the Flame - Investigation Chapter SDTV-Kienai.mp4` | 180,417,384 | 180,417,384 | `hash_mismatch` | `hash_mismatch` | Clean (0 errs) | Both `match` |

### Non-Mismatch Presence Differences Noted (Left Untouched)

- **Filename difference (`S07E13`)**: Dropbox & GDrive have `Season 7/Detective Conan - S07E13 - The Man Who Was Killed Four Times SDTV-KnKF.avi` (`183,504,896 B`), while `D:\` has `Season 7/Detective Conan - S07E13 - The Man Who Was Killed Four Times SDTV-KnKF.recovered.avi` (`181,074,784 B`). Not renamed or deleted automatically.
- **Local-only on `D:\` (not on Dropbox or GDrive)**:
  - `Season 9/Detective Conan - S09E03-E05 - And Then There Were No Mermaids ... SDTV.mkv` (`298,092,703 B`)
  - `Specials/Detective Conan Movie 24..28` (5 movies, `4.9–7.5 GB` each; remote batch covers Movies 1–23)
  - `conan_misc/` and `conan_misc.zip` (104 files)

## Repair & Verification Log (Step 6)

- **Backup location on Dropbox**: `dropbox:Codex/2026-12-20-detective-conan-corrupt-backup/` (14 corrupted Dropbox files preserved with Season subdirectories).
- **Post-repair verification**: All 15 files returned `diff_state: "match"` against both `dropbox` (`dropbox` 4 MiB content hash) and `gdrive` (`md5`).
- **`D:\` untouched sanity check**: `files_before=1115`, `files_after=1115`, `added=0`, `removed=0`, `modified=0`.

---

## Follow-Up Regression Fix: Remote Pinned Dropbox Streaming Hang (`S03E14` at ~`2:46`)

### Root Cause & Why Tests Missed It
When streaming the backed-up broken `S03E14` directly from remote Dropbox (`backend=dropbox&pinned_backend=dropbox&pinned_version=...`), recovery hung for 60–120+ seconds instead of skipping cleanly:
1. **Per-range live `rclone lsjson` storm**: `_start_media_error_recovery_probe` used `untagged_input_url` (which included `pinned_version` without `video_session_id`), and `/video/endpoints/next-playable` did not register a `loopback_pin`, causing `serve_file` to run a live `rclone lsjson` on every single HTTP range request (`~0.5–1.0s` each).
2. **Multi-spawn `ffprobe` storm on >35s holes**: `find_next_playable_timestamp` spawned 15–20 separate `ffprobe` processes (expanding steps + 5 binary-search probes + health check), re-opening the remote MKV and re-reading the zeroed hole over and over.
3. **Competing client stall watchdog**: While `media_error` was `{ detected: true, resolved: false }`, the browser stall watchdog fired a duplicate `/video/endpoints/next-playable` request after 4.5s, doubling Dropbox I/O.
4. **Why tests missed it**: Existing tests used 0ms latency `SimulatedRclone`, unpinned `source=remote`, a tiny 24s MKV whose hole fit inside the first 35s window (never exercising multi-spawn stepping), and had no JS test covering the stall watchdog during an in-flight server probe.

### Fix & Verification
- **Single-open streaming `ffprobe`** (`dropbox_browser/video.py`): Replaced the multi-spawn loop in `find_next_playable_timestamp` with a single streaming `ffprobe` (`-read_intervals "{start}%" -of compact=p=0`), terminating immediately upon confirming a >1.5s PTS gap + post-gap video/audio (or premature EOF).
- **Zero per-range `rclone lsjson`**: `_start_media_error_recovery_probe` now uses `session.tagged_input_url` (`video_session_id`) with `_backpressure_decision_for_session` unthrottled once `session.media_error_detected` is set (and kills any active recovery `ffprobe` on session stop). `/video/endpoints/next-playable` now registers an ephemeral `_register_ephemeral_read_pin` (`loopback_pin`) for remote reads so `pinned_version` is revalidated once at route entry.
- **Watchdog suppression** (`dropbox_browser/assets/js/video/compatibility.js`, `photo-map-preview.js`): Suppress competing `/video/endpoints/next-playable` calls while `media_error.detected && !media_error.resolved` is within the server probe grace window.
- **Reproducing tests (failed before fix, pass after)**:
  - `tests/test_video_corrupt_recovery.py::test_pinned_remote_long_hole_avoids_lsjson_and_ffprobe_storm` (70s synthetic MKV, ~47s hole, pinned remote backend, 120ms/call latency, asserting `lsjson_count == 0` for session recovery and `lsjson_count <= 1`, `cat_count <= 5` for `/video/endpoints/next-playable`).
  - `tests/js/video-corrupt-recovery.test.js`: stall watchdog suppresses competing `/video/endpoints/next-playable` while server probe is resolving.
- **Live remote Dropbox verification**:
  - `S03E14` pinned remote session (`start=160.3s`): resolved `168.384s -> 470.268s` in **6.63s** (was 60–120+s hang); direct pinned `/video/endpoints/next-playable` resolved in **5.90s**.
  - `204/204` Python `video` tests, `474/474` JS unit tests, `2/2` Playwright Chromium E2E runs passing.
