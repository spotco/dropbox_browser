# Phase 7 Human Testing Guide — SpotcoCloudBrowser

**Branch:** `feature/spotco-cloud-browser`  
**Status:** Automated engineering gates complete; live real-provider & physical iPhone checks are `NOT-EVALUATED` and ready for owner human testing.

> [!CAUTION]
> **Mandatory Safety Rule for Live Testing:** Never mutate, overwrite, move, rename, or delete production Dropbox or Google Drive files. Restrict all live write/sync/playlist tests strictly to dedicated disposable test paths under `/dropbox_browser/` (e.g., `dropbox_browser/human_test_sandbox/` and `dropbox_browser/dev_test_music_playlists.json` / `dropbox_browser/dev_test_video_playlists.json`).

## 1. Setup (Local + Dropbox + GDrive simultaneously configured)

Ensure `config_local.json` configures all three backends (preserving the `.tools\windows-x64\python\python.exe` bootstrap with no system Python):

```json
{
  "DefaultBackend": "dropbox",
  "PlaylistSyncBackend": "dropbox",
  "Backends": {
    "local": { "Type": "local", "Label": "Local", "ShortLabel": "L", "Root": "./DropboxLocal" },
    "dropbox": { "Type": "rclone", "Label": "Dropbox", "ShortLabel": "D", "Root": "dropbox:" },
    "gdrive": { "Type": "rclone", "Label": "GDrive", "ShortLabel": "G", "Root": "gdrive:" }
  }
}
```

Launch with `run\win\run.bat` and open `http://127.0.0.1:8000/`.

## 2. Live Human Test Matrix

| Area | Steps | Expected Result |
| --- | --- | --- |
| **Multi-cloud Browse & Web Links** | Switch top-bar Backend selector between `Dropbox`, `GDrive`, and `Local` inside a shared folder. Toggle `Active only`. | Canonical folder path is preserved; `L/D/G` replica strip shows equality groups (`A/B/C`) and missing (`-`); `Go to Dropbox` switches to `Go to GDrive` (folder ID link) when on GDrive; inactive-cloud-only rows have no preview/download link. |
| **Six-Direction Copy-Only Sync (Disposable Sandbox Only)** | Inside `dropbox_browser/human_test_sandbox/`, enable one write gate at a time (`To Local`, `To Dropbox`, `To GDrive`) and test single-file + recursive `Sync Folder` across all 6 pairs (`L<->D`, `L<->G`, `D<->G`). | Write gates default off; `Recursive` checkbox appears whenever any destination write gate is enabled; `Sync Folder` hides self & unchecked destinations; overwrites require confirmation; destination-only files are NEVER deleted; same-size matches are skipped. |
| **Windows Complex Names & GDrive Native Docs** | Browse a test folder containing Unicode/emoji/CJK/punctuation/trailing-dot names and (on GDrive) a native Google Doc / shortcut. | Complex names display/open cleanly without double-decoding; GDrive native docs/shortcuts are skipped by default; ambiguous duplicates fail closed without silent overwrite. |
| **Media Streaming, Seek & Pinned Playback** | Play a song (Music) and a video (Video + subtitles) from `Dropbox`, then switch the top-bar selector to `GDrive` mid-playback; seek near start/middle/end; advance to next track. | Current track/video stays pinned to its original source during seeks/pause/resume/HLS restarts; next item resolves against `GDrive` (with Local fallback if missing); compare startup/seek latency against baseline. |
| **Shared Portable Playlists (Disposable Paths Only)** | Open `/?path=dropbox_browser&music_playlist_sync_path=dropbox_browser/dev_test_music_playlists.json&video_playlist_sync_path=dropbox_browser/dev_test_video_playlists.json` with selector on `GDrive`. Push, reorder same-size playlist and Push again, Pull, test Cancel/no-op, and test offline local-only save + Local pull fallback. | Playlist sync targets `PlaylistSyncBackend` (`Dropbox`) independent of `GDrive` selector; exports `version: 2`, `path_schema: 2` canonical paths; reorder-only Push overwrites cleanly; offline Push offers explicit local-only save with truthful unsynced status and no reconnect auto-sync; Music & Video stay independent. |
| **Shared Artifact Caches (Phase 6)** | Copy a test image/video from `Dropbox` -> `Local` (inside sandbox), load thumbnail/video probe/Photo Map on `Dropbox`, then switch to `Local`. Test same-size differing bytes across `Dropbox` and `GDrive`. | Verified copy reuses cached thumbnail/probe/Photo Map/waveform (`X-Content-Identity` header present); same-size differing files remain strictly isolated; overwriting a file invalidates its stale alias. |
| **Desktop & Physical iPhone Audio Lifecycle** | On physical iPhone (if LAN `LocalhostOnlyAccess: false` is enabled), test background audio playback, lock-screen Media Session controls, and call/interruption resume. | Playback continues in background and resumes cleanly after audio session interruption. *(Automated status: `NOT-EVALUATED` — requires physical iOS hardware.)* |

## 3. Items Explicitly `NOT-EVALUATED` in Automated Campaign

- Live real-Dropbox and real-Google-Drive network I/O, OAuth/throttling behavior, and real-provider startup/seek latency measurements.
- Real pinned-rclone Unicode/Windows round trips against live cloud storage.
- Physical iPhone background playback and audio-session interruption checks.
- Master merge and release certification (explicitly held pending owner approval).
