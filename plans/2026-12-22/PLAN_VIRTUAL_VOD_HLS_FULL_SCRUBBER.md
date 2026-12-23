# Plan: Virtual VOD HLS for Full-Video Native Scrubber on Mobile (iOS)

Date: 2026-12-22  
Branch: `investigate/video-streaming-perf`

## Problem Statement

On iOS (Safari, Chrome, and Brave — all WebKit-backed), entering native video fullscreen (`AVPlayerViewController`) replaces our custom HTML `#video-progress-slider` with Apple's native scrubber. Apple's native scrubber derives total duration and seekable range **exclusively from the HLS `.m3u8` playlist** (sum of `#EXTINF` durations and `#EXT-X-ENDLIST`).

Because the current HLS session writes a growing `#EXT-X-PLAYLIST-TYPE:EVENT` playlist starting from `0:00` of the current transcode segment range (with no `#EXT-X-ENDLIST` until FFmpeg finishes the entire file), iOS native fullscreen displays only the currently streamed/encoded clip (`0:06 → 0:12 → ...`) instead of the full video duration (e.g. `0:00 / 24:00`), and dragging past the encoded edge is impossible inside native fullscreen.

## Goals

1. **Full-video native iOS fullscreen scrubber (`0:00 / full_duration`)**: Immediately expose the full video duration in `#EXT-X-PLAYLIST-TYPE:VOD` + `#EXT-X-ENDLIST` so iOS `AVPlayerViewController` (plus PiP / AirPlay / Lock Screen) shows and scrubs across the entire video.
2. **Transparent server-side on-demand seek transcoding**: Dragging the native iOS scrubber (or our custom scrubber) to any unencoded timestamp `T` transparently restarts FFmpeg at `segment_index = floor(T / 3.0)` with aligned MPEG-TS timestamps and aligned burned-in subtitles, without tearing down the browser `<video>` session or exiting iOS fullscreen.
3. **Inline playback by default + usable iOS fullscreen toggle**: Keep `playsinline webkit-playsinline` so playback starts inline, while enabling `#video-fullscreen-toggle` on iPhone Safari via `webkitEnterFullscreen()` fallback when `Element.requestFullscreen` is unavailable.
4. **Zero regression to desktop & existing E2E contracts**: Scope Virtual VOD activation to explicit `virtual_vod=1` requests (sent automatically on mobile / iOS / native-HLS clients), keeping desktop `hls.js` fMP4 event-HLS behavior and all 44 existing Playwright E2E specs intact.

## Architecture Design

### 1. Segment Format: Self-Contained MPEG-TS (`.ts`) with `-output_ts_offset`

- Virtual VOD sessions use `-hls_segment_type mpegts` (`segment_%05d.ts`, `video/mp2t`), matching the Jellyfin/Plex architecture for iOS `AVPlayer`.
- **Why MPEG-TS over fMP4 for Virtual VOD**:
  - Every `.ts` segment is self-contained (PAT, PMT, SPS/PPS IDR frame, 90 kHz PTS/DTS) with zero shared `init.mp4` dependency across seek restarts.
  - Verified with bundled `.tools/linux-x64/bin/ffmpeg`: `-ss <T> ... -output_ts_offset <T> -start_number <K> -hls_segment_type mpegts -hls_flags independent_segments+temp_file` produces `segment_<K>.ts` with `start_time` shifted by exact `+T` and nominal `3.0s` duration (whereas fMP4 restart emits inflated cumulative duration metadata).
  - Forced 3-second keyframes (`-force_key_frames expr:gte(t,n_forced*3)`) guarantee every transcoded segment aligns tightly to the nominal `3.0s` slot duration.
  - When `virtual_vod=1` is requested and `duration_seconds` is known (`>= 3.0s`), force video transcoding so keyframes are always deterministic 3-second slots (falling back cleanly to standard event HLS if `duration_seconds` is unknown/missing).

### 2. Server-Side Virtual VOD Playlist Synthesis (`dropbox_browser/video.py`)

Add pure helper `build_virtual_vod_playlist(session_id, duration_seconds, segment_duration=3.0) -> bytes`:

```m3u8
#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:3
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-MEDIA-SEQUENCE:0
#EXT-X-INDEPENDENT-SEGMENTS
#EXTINF:3.000000,
/video/endpoints/session/file?id=<session_id>&name=segment_00000.ts
...
#EXTINF:<last_segment_duration>,
/video/endpoints/session/file?id=<session_id>&name=segment_<N-1>.ts
#EXT-X-ENDLIST
```

- Segment count `N = max(1, ceil(duration_seconds / 3.0))` (with trailing remainder `< 0.25s` folded into the final segment so FFmpeg never gets asked for a zero-frame tail).
- `session_playlist_bytes(session_id)` returns this synthesized VOD playlist immediately for any session with `session.virtual_vod == True`.
- `create_session(..., virtual_vod=False)`:
  - Computes `start_segment = max(0, min(total_segments - 1, int(start_time_seconds // 3.0)))`.
  - Spawns initial FFmpeg starting at `start_segment` (`-ss start_segment*3.0`, `-output_ts_offset start_segment*3.0`, `-start_number start_segment`, `-hls_segment_type mpegts`, `-hls_flags independent_segments+temp_file`).
  - Waits for `segment_<start_segment>.ts` (and `segment_<start_segment + 1>.ts` if `start_segment + 1 < total_segments`) before returning `200 OK`, ensuring immediate freeze-free playback on initial start.
  - Response JSON includes `"virtual_vod": True`, `"vod_segment_count": N`, `"vod_segment_duration_seconds": 3.0`, `"start_time_seconds": start_segment * 3.0`, and `"duration_seconds": duration_seconds`.

### 3. On-Demand Seek Transcoding in `session_asset()` (`dropbox_browser/video.py`)

Store Virtual VOD encoder state and rebuild parameters on `VideoHlsSession`:
- `virtual_vod: bool = False`
- `vod_segment_count: int = 0`
- `vod_segment_duration: float = 3.0`
- `vod_encoder_start_segment: int = 0`
- `vod_generation: int = 0`
- `vod_encode_params: dict[str, Any]` (ffmpeg exe, input URLs, audio/subtitle stream indices, subtitle style & burn-in cache key, encoder preset/CRF/maxrate/threads, priority kwargs)
- `_vod_lock: threading.Lock`

When `GET /video/endpoints/session/file?id=<sid>&name=segment_<K>.ts` arrives for a `virtual_vod` session:
1. Validate `0 <= K < session.vod_segment_count` (return `404` otherwise).
2. **Fast disk hit**: If `segment_<K>.ts` already exists on disk (atomic rename via `+temp_file`), serve immediately (`0 ms`, no encoder touch).
3. **Serialized decision under `session._vod_lock`**:
   - Re-check if `segment_<K>.ts` now exists on disk.
   - Measure active encoder progress `head_seg` (highest contiguous/existing segment index `>= vod_encoder_start_segment`).
   - If active FFmpeg is alive AND `vod_encoder_start_segment <= K <= max(vod_encoder_start_segment, head_seg) + VOD_WAIT_AHEAD_SEGMENTS` (4 segments = 12s lookahead): **do NOT restart** — simply wait for the active encoder to reach `K` (handles iOS `AVPlayer` prefetching `K`, `K+1`, `K+2` concurrently without thrashing!).
   - Otherwise (backward seek `K < vod_encoder_start_segment`, forward jump `K > head_seg + 4`, or active FFmpeg exited before producing `K`):
     - Increment `session.vod_generation`.
     - Terminate the previous FFmpeg process cleanly (`_kill_process_tree`).
     - Prepare burned-in subtitles for `seek_time = K * 3.0`:
       - If full `.srt` is in `Temp/subtitle_cache/`, write shifted `burnin_vod_<gen>.ass` for `seek_time` (`0 ms`).
       - If cold remote file `> 64 MiB` and background full extraction is still running, extract a fast 60s window around `seek_time` (and set `-t 60` so when the encoder reaches `K + 20` or the next segment request arrives, it seamlessly picks up the completed full `.srt` cache!).
     - Spawn new FFmpeg starting at `K` (`-ss seek_time`, `-output_ts_offset seek_time`, `-start_number K`, `-hls_segment_type mpegts`, `-hls_flags independent_segments+temp_file`, writing to `vod_gen_<gen>.m3u8` and shared `session_dir / "segment_%05d.ts"`).
     - Track the spawned process in `session.process` / `session.phase_processes` so `stop_session()` and `shutdown()` always kill everything cleanly.
4. **Wait & serve**: Wait for `segment_<K>.ts` (exiting early if `session.stop_event` is set, session is removed, or `session.vod_generation` is superseded by a newer seek!). Serve with `Content-Type: video/mp2t`.

### 4. Client Mobile / iOS Integration (`compatibility.js`, `controls.js`, `video.js`)

1. **Detection helper (`shouldUseVirtualVodForPlayback`)**:
   - Returns `true` when running on iOS (`iPhone|iPad|iPod` or `MacIntel` with `maxTouchPoints > 1`) OR mobile coarse-pointer touch viewport (`matchMedia('(pointer: coarse)')` / mobile UA) OR native-only HLS (`!Hls.isSupported() && videoEl.canPlayType('application/vnd.apple.mpegurl')`).
   - Sends `virtual_vod=1` on `POST /video/endpoints/session`.
2. **Native HLS preference on iOS for Virtual VOD**:
   - When `sessionPayload.virtual_vod` is `true` AND `videoEl.canPlayType('application/vnd.apple.mpegurl')` is truthy on iOS (even if `ManagedMediaSource` makes `Hls.isSupported()` true on iOS 17+), attach `<video src="playlistUrl">` directly to native iOS `AVPlayer` so native iOS fullscreen (`AVPlayerViewController`), PiP, AirPlay, and Lock Screen receive the full VOD playlist natively.
   - On non-iOS mobile browsers (e.g., Android Chrome where `canPlayType('application/vnd.apple.mpegurl')` is empty), attach via `hls.js` with `liveDurationInfinity: false` so `hls.js` exposes the full VOD duration and seeks directly by segment index.
3. **Full-video timeline & seamless seeking when `compatibilityVirtualVod === true`**:
   - Set `ctx.state.compatibilityStartSeconds = 0` (the media timeline IS the full `0 → duration_seconds` timeline!).
   - If `startSeconds > 0` (e.g., audio/subtitle switch mid-video), seek `videoEl.currentTime = startSeconds` on `loadedmetadata` (or `hls.startLoad(startSeconds)`).
   - In `trySeekCompatibilityInSession` / `seekVideoBySeconds`: when `compatibilityVirtualVod === true` and tracks haven't changed, seek `videoEl.currentTime = clampedTarget` directly (no JS session teardown/recreate needed; the server's `session_asset` handles any unencoded jump transparently!).
4. **iPhone Fullscreen button (`controls.js`)**:
   - When `fullscreenHost.requestFullscreen` is unavailable (iPhone Safari), enable `#video-fullscreen-toggle` if `typeof ctx.els.videoEl.webkitEnterFullscreen === 'function'`, and call `ctx.els.videoEl.webkitEnterFullscreen()` on explicit tap (while keeping `playsinline webkit-playsinline` so normal play never auto-fullscreens!).
   - Listen to `webkitbeginfullscreen` / `webkitendfullscreen` on `videoEl` to keep button state synced.

## Verification & TDD Plan

1. **Write failing tests first (RED)**:
   - `tests/test_video_virtual_vod.py`:
     - Pure VOD playlist generation (`#EXT-X-PLAYLIST-TYPE:VOD`, `#EXT-X-ENDLIST`, exact segment count & remainder folding, `.ts` URLs).
     - Real FFmpeg integration test on a 15-second synthetic MKV with ASS subtitles:
       - `POST /video/endpoints/session` with `virtual_vod=1` returns `virtual_vod: True` and a complete 5-segment VOD playlist (`segment_00000.ts` … `segment_00004.ts`).
       - `GET segment_00000.ts` serves immediately (`200 OK`, `video/mp2t`).
       - `GET segment_00004.ts` (far jump beyond initial encode window, or after pausing/stopping early) transparently restarts FFmpeg at `12.0s` (`-output_ts_offset 12`, `-start_number 4`), serves valid MPEG-TS bytes whose `ffprobe` `start_time` is aligned to `~12s+muxdelay` (not `~0s`), and cleans up the old FFmpeg process.
       - Backward seek to an already-encoded segment serves from disk without restarting FFmpeg (`vod_generation` unchanged); backward seek to an unencoded segment (e.g. session started at `start_time_seconds=9`, then requesting `segment_00000.ts`) transparently restarts FFmpeg at `0.0s`.
       - Burned-in ASS subtitle seek test: verifies shifted ASS file is generated for the sought segment offset and burned in cleanly.
       - `stop_session()` cleans up all FFmpeg processes and session directory (`session_count == 0`).
   - `tests/js/video-virtual-vod.test.js`:
     - Verifies `shouldUseVirtualVodForPlayback` detects iOS/mobile vs desktop.
     - Verifies `POST /video/endpoints/session` sends `virtual_vod=1` on iOS/mobile and omits it on desktop.
     - Verifies Virtual VOD prefers native `<video src>` on iOS WebKit and keeps `compatibilityStartSeconds === 0` + direct `videoEl.currentTime` seeking.
     - Verifies `webkitEnterFullscreen` fallback on iPhone Safari when `requestFullscreen` is absent (without auto-entering fullscreen on play).
2. **Implement server + client changes (GREEN)**.
3. **Run full validation**:
   - New tests (`test_video_virtual_vod`, `video-virtual-vod.test.js`).
   - `python3 -m tests.run video streaming web -v` and `npm run test:js`.
   - Relevant Playwright video E2E specs.
   - Restart `dropbox_browser:1` (`server`) tmux window and verify live Virtual VOD session creation + segment seeking on `gdrive:anime/` via `curl` + `ffprobe`.
