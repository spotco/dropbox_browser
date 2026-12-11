# Music player

Music is a bottom-pane player backed by the shared recursive media-library and
playlist UI. The server exposes a small JSON library endpoint; playback,
metadata, embedded artwork, and waveform work happen in the browser.

## Server library contract

`GET /music/endpoints/library?path=<folder>` walks known folder-cache records
under the requested folder and returns:

- `root` — library identity and display name;
- `folders` — recursive folder nodes with `complete`/`pending` metadata flags;
- `songs` and `items` — the same audio rows, retained for music and shared UI
  compatibility;
- `status` — cache state, pending/queued/missing counts, and snapshot timing;
- `supported_extensions` — `.mp3`, `.m4a`, `.m4b`, `.aac`, `.wav`, `.ogg`,
  `.oga`, `.opus`, and `.flac`.

The library is remote-only and cache-backed. It does not recurse live on every
poll. The client starts with **Load Current Folder**, then polls while folder
metadata is partial. A folder-cache revision invalidates the small app-local
recursive snapshot cache.

`GET /music/endpoints/status` reports the endpoint root and supported extension
list. There are no music-specific server metadata or waveform endpoints.

## Library and playlist UI

The shared UI in `assets/js/media-library/` provides:

- a recursive tree with expansion, sibling selection, shift-range selection,
  and context-menu add/play actions. Right-click opens the menu. A touch
  long-press opens the same menu on library rows and active-playlist rows.
  Touch menus toggle submenus by tap; mouse menus keep hover flyouts. A second
  short tap on a library song adds it and starts playback, the same as a
  desktop double-click. A second short tap on an active-playlist row plays
  that row. Both use `touch-action: manipulation`, so the browser does not
  emit `dblclick` for that touch;
- an active playlist with deduplication by normalized stream path;
- drag reorder, multi-select remove, and playlist context actions;
- named saved playlists, load/rename/delete, overwrite confirmation, and
  cancel-safe dialogs;
- JSON export/import and M3U import/export;
- Sync Pull and Sync Push for the saved-playlist collection. The buttons
  are **Playlists**, **Rename**, **Sync Pull**, and **Sync Push**. The load
  dialog title stays "Load Playlist: Songs". Music opts in with
  `dropbox_browser_music_playlists.json`. A page query
  `music_playlist_sync_path` replaces that path for the load; an empty
  value turns sync off. Browse history keeps that query (and
  `video_playlist_sync_path`) when it updates the folder URL, and the
  opening search string is snapshotted before those modules run. Pull reads `GET /file?source=remote`, replaces the
  saved collection with `importPersistedPlaylists`, and reloads a linked
  active playlist or resets it to New Playlist. Push exports once, writes
  those bytes with `POST /local-file`, then uses `POST /sync`. A failed
  upload says the remote state was not verified. Video uses the same
  controller with its own path and does not share this store;
- a per-player Recent history with selectable records and restoration logic;
- resizable library/playlist/playback panes and playlist columns.

Saved playlists use the browser's `Settings` wrapper and the
`music-playlists` key. Exported playlist JSON stores Dropbox absolute paths,
not copied media or metadata. M3U imports ignore comment lines and treat the
remaining lines as paths. Playlist entries are deduplicated; loading a playlist
can report paths that are no longer present in the current library.

Recent history is separate for music and video, capped at 100 records, and
stored under `music-recent-history` or `video-recent-history`. Starting the same
song from the same playlist again updates the adjacent recent record instead of
adding a duplicate.

## Playback

The player uses a native `<audio>` element with a remote `/file?source=remote`
URL. HTTP range support makes seeking possible without a server-side media
session. Playback includes play/pause, previous/next, seek, volume, loop, and a
deterministic shuffle sequence that avoids repeating the current sequence until
it is exhausted. A failed load has bounded retries before the player moves on
or reports an error.

Persisted music settings include:

- `music-volume`;
- `music-shuffle-enabled`;
- `music-loop-playlist`;
- `music-library-sort`;
- `music-playlist-load-sort` and `music-playlist-load-filter`;
- `music-recent-sort`;
- `music-playlist-column-widths`;
- `music-pane-widths` for wide mode, plus `music-narrow-pane-widths` and
  `music-narrow-pane-heights` for the narrow library/playlist/playback split;
- `music-waveform-open`.

## Metadata and cover art

When a song becomes active, `music/metadata.js` fetches bounded byte ranges
from `/file` rather than downloading metadata through a separate service. It
parses:

- ID3 title/artist text for MP3;
- RIFF/WAV metadata;
- MP4/M4A/M4B metadata atoms, including a tail range when needed.
- Vorbis comments and embedded pictures for Ogg Vorbis, Opus, and FLAC.

Embedded artwork extraction supports ID3 APIC, MP4 cover atoms, and the
Vorbis/FLAC `METADATA_BLOCK_PICTURE` comment/block for browser-supported image
MIME types. Artwork is held as a temporary object URL and is revoked when the
song changes. The cover request runs with the metadata read and does not wait
for window focus or for the tab to be visible. Metadata and artwork are
best-effort; playback does not depend on them.

## System media controls

The playing song is published through the browser Media Session API
(`navigator.mediaSession`), so Windows media controls, the Chrome media popup
and a phone lock screen show it and can send play, pause, previous, next,
seek and scrub back to the page.

- `assets/js/media-library/media-session.js` is the single writer of
  `navigator.mediaSession` for the page; music and video bind to it with their
  own transport callbacks. The player that most recently started, resumed,
  paused, sought or skipped owns the session; the other player's progress
  ticks never overwrite it. Pausing keeps the card; hiding the music pane does
  not clear it. Clearing the current song, advancing onto no next song and
  leaving the page release it.
- Title is the playlist display name until embedded metadata arrives, then the
  embedded title and artist. Artwork is the embedded cover's object URL
  (`state.currentArtObjectUrl`); no new request is made for it, and revoking
  that URL on a song change republishes without it.
- Previous and next call the pane buttons' functions (shuffle and loop apply).
  Scrubbing (`seekto`, registered once the duration is known) sets
  `audio.currentTime` like the progress slider.
- `seekbackward` / `seekforward` are deliberately never registered (and are
  cleared on every claim), for music and video alike: iOS shows skip-interval
  buttons instead of previous/next track on the lock screen whenever those
  handlers exist.
- Updates ride on the existing audio events (no timer); position writes are
  throttled to about once per second except on claim, seek, pause or track
  change.

## Audio session

`assets/js/media-library/audio-session.js` is the only writer of
`navigator.audioSession`. Music and video register with it when they bind the
media session, which is during page startup, before a play gesture.

On a browser that implements the API, the page sets `type` to `"playback"`
once, at player bind, and leaves it there. That is the workaround for a
separate Safari bug where video froze after a short background
([WebKit 323022](https://bugs.webkit.org/show_bug.cgi?id=323022)). A missing
getter, a missing `audioSession`, or a throwing read or write leaves the
document on the browser default. Nothing here polls, retries, plays silence,
cycles the category, or starts playback by itself.

Setting `playback` and leaving it is also the part of this patch that runs on
default iPhone Safari. [WebKit 323104 comment 5](https://bugs.webkit.org/show_bug.cgi?id=323104#c5)
reports a different player where, with Silent Mode on, video keeps moving, the
playback clock advances, and JavaScript reports normal playback while the
phone produces no sound. Dropbox Browser has not reproduced that. The reported
mechanism is a recreated media process: the old process still remembers the
`playback` request, the new process falls back to a category that obeys Silent
Mode, and assigning `playback` again is skipped because the cached value
already matches
([`RemoteAudioSession.cpp`](https://github.com/WebKit/WebKit/blob/main/Source/WebKit/WebProcess/GPU/media/RemoteAudioSession.cpp#L60-L105)).
The durable fix is WebKit resending the requested category when the media
process reconnects. If the checklist A/B below reproduces it only on this
patch, the app change is to make the override opt-in and keep `"auto"` as the
default. The reporter restored sound by switching the category away and back.
Safari exposed no signal that sound had dropped, so cycling the category
automatically would be a guess that can interrupt healthy playback.

`state` and `statechange` are optional. Safari on iOS implements `type` from
16.4 and, through Safari 27 / iOS 27, does not implement `statechange`. Where
both a readable state and `statechange` exist, one transition from
`interrupted` to `active` may call `play` once for the owner and track saved
when the interruption began:

- music does this only for the owner and track recorded when the
  interruption began. A platform `pause` event does not count as a user
  pause. The pane Pause button, a media-session pause, a rejected `play()`
  (autoplay), Stop / clear, and a replaced playlist item do not resume.
  Switching the media-session owner, including away and back, clears the
  record, so the other player does not start and the original player does
  not start later either;
- video's existing element `pause` listener already records that playback is
  not wanted, so the helper does not call `play()` again after that pause.
  Video still uses the shared playback category. A video claim during a
  music interruption clears the music resume record;
- a transition from `inactive` to `active` is a normal start and is ignored.

There is no forced republish loop. iOS does not currently deliver
`statechange`, so the page cannot tell when another app such as Foobar has
released the lock-screen controls without polling. Where `statechange` does
resume music, the existing `play` event republishes the media-session card.

Opt-in diagnostics use the `audio-session` client-log subsystem, off by
default. They record whether `type` was set and any `statechange` decision.
Desktop Chromium, Firefox, and WebKit, including Playwright's mobile
emulation, do not reproduce iOS audio-session interruptions, the silent
switch, or lock-screen handoff. Those checks are the manual list below.

### iPhone A/B checklist

Compare the previous build (A) with this one (B) on a physical iPhone in
Safari. Desktop WebKit and responsive emulation are not a substitute. For each
step, record whether audio returns, whether the lock-screen card shows this
page's track, and whether Next still advances. Leave device results as not
evaluated until they are run on hardware.

1. Lock-screen / background next track. Start a playlist of at least three
   songs, lock the phone, and let one song end. The next song should start
   and the card should show it. Repeat with Safari in the background.
2. Short voice interruption. Play a song, start a ChatGPT voice chat for a
   few seconds, then end it. A deliberate pause before the chat must stay
   paused. An undeliberate interruption may resume the same song, not the
   next one and not a song that was skipped during the chat.
3. Long voice interruption. Repeat with a voice chat longer than a minute.
4. Phone call. Place or receive a call during playback, then hang up. Same
   pause and same-song rules as the voice chat.
5. Deliberate pause. Pause from the page and from the lock screen, trigger a
   call or voice chat, then end it. Playback stays paused until Play.
6. Car Bluetooth. Connect to a car, start playback, and press the car's PLAY
   control after a pause and after a call. This does not claim the car will
   wake the phone.
7. Foobar competition. Start playback here, start Foobar (or another app that
   takes the lock-screen card), then let Foobar stop on its own. Record
   whether this page's card and audio return. Do not expect the page to take
   the card back while Foobar is still playing.
8. Music / video switch. Start music, switch to a video and play it, then
   pause the video. Music must not start again by itself. Switch back and
   press Play on the song that was current.
9. HLS video, Silent Mode on, heard with ears. Compare the baseline (`a480283`,
   category left at `auto`) with this patch (`type` set to `playback` at page
   load and left there) on a physical iPhone. On each build, play an HLS
   video with the silent switch on. Background Safari and return, then close
   and reopen the video pane in the same tab. Listen after each step. Picture
   motion, an advancing clock, or a normal JavaScript playback state is not
   sound. Block on this patch only if the baseline stays audible and the
   patched build goes silent. This step is not evaluated until it is run on
   a phone.

## Waveform visualization

The optional waveform panel is deliberately deferred. It does not fetch or
decode audio at initialization. Work starts only when the panel is open and
the current audio is confirmed playing.

The flow is:

1. Fetch the current song through `/file` into browser memory.
2. Decode it with the Web Audio API.
3. Copy channel samples to a module worker.
4. Produce progressive min/max/RMS summaries at increasing resolutions.
5. Draw the summary to a canvas and allow pointer scrubbing through the audio
   playback controller.

The worker yields in short slices so playback remains responsive. Closing the
panel, changing songs, leaving the music pane, or starting a newer request
aborts the old request and suppresses late results. Blurring the window or
hiding the tab does not abort an expanded panel. Completed summaries are packed into a
browser-local cache under `music-waveform-cache`, bounded by
`MusicWaveformCacheEntryLimit`; identity includes path, size, and modification
time. **Reload waveform** discards the active cached summary and recomputes it.

The waveform cache is not server state and is not a Dropbox upload. See
[Configuration](configuration.md) for the entry limit and resolution bounds.

## Client modules and tests

The host is `assets/js/music.js`. Shared library/playlist modules live in
`assets/js/media-library/`; music-only modules are under `assets/js/music/`.
The primary checks are:

```powershell
python -m tests.run music-endpoints -v
npm run test:js
npm run test:e2e:music
```

The music Playwright fixtures run against an isolated local server and fake
rclone; they do not require live Dropbox credentials. See [Testing](testing.md).

## Multi-backend parity and playback pinning (Phase 5A)

- `GET /music/endpoints/library` accepts optional `backend` and `active_only`. On `local` or any configured cloud backend, it reads folder-cache records for that backend (plus unambiguous Local fallback when `active_only` is off) without reading inactive cloud backends.
- When starting a track in multi-backend mode, `assets/js/music/playback.js` runs a `HEAD /file?backend=<active>&path=...&path_schema=2` preflight (`assets/js/media-library/backend-playback.js`) to capture `X-Resolved-Backend` and `X-Source-Version` and pins audio playback, metadata, cover art, and waveform fetches to that exact `(pinned_backend, pinned_version, strict=1)` URL.
- Switching the browse backend selector never interrupts the currently playing track. Next/previous/new track playback resolves against the newly selected backend then Local, skipping unavailable tracks (`404`/`403`/`409`) with bounded traversal (`MAX_UNAVAILABLE_SKIP_ATTEMPTS = 25`) and stopping cleanly on transient backend errors (`5xx`/network).
- Waveform cache keys (`assets/js/music/waveform/cache-key.js`) include `(backend, version)` when pinned so identical paths/sizes across backends stay isolated.

## Phase 5B shared portable playlists and Recent

- **Portable v2 format**: Saved playlists export with `version: 2`, `path_schema: 2`, and root-relative portable canonical paths (no backend prefix). Legacy v1, unversioned JSON, and M3U imports remain backward-compatible and migrate without losing order, Unicode, or `%`/`/`/`\` escaping.
- **Recent v2**: `RecentStore` persists `version: 2` records with canonical `stream_path` and actual resolved `backend` (updated once HEAD pin resolution completes, including `local` fallback), while migrating v1 records cleanly without double-encoding already-canonical paths.
- **Independent `PlaylistSyncBackend`**: Configured via `PlaylistSyncBackend` (default `dropbox`), independent of the active browse/media Backend selector.
  - **Pull**: Reads the designated sync backend (`strict=1`, `cache: 'no-store'`). On missing/unavailable remote, explicitly attempts validated Local fallback and labels the source `Local (Fallback)`. Warns before overwriting unsynced local saved-playlist edits.
  - **Push**: Exports exact confirmed bytes before opening the confirmation dialog; warns on remote drift/conflict; uses generalized `POST /sync` with `force_overwrite=1` + `409 confirm_token` so reorder-only same-size playlists overwrite reliably. On remote outage, permits an explicit local-only offline save with truthful unsynced status (`Saved playlists locally; <Backend> is not synced.`) and never auto-pushes or auto-pulls on reconnect.
