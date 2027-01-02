const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href + `?t=${Date.now()}`);
}

function makeEventTargetEl(extra) {
  const listeners = Object.create(null);
  return Object.assign(
    {
      hidden: false,
      value: "",
      style: { setProperty() {} },
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      addEventListener(type, fn) {
        if (!listeners[type]) listeners[type] = [];
        listeners[type].push(fn);
      },
      removeEventListener(type, fn) {
        if (!listeners[type]) return;
        listeners[type] = listeners[type].filter((item) => item !== fn);
      },
      dispatchEvent(evt) {
        const list = listeners[evt && evt.type] || [];
        list.forEach((fn) => fn(evt));
      },
      setAttribute() {},
      getAttribute() { return ""; },
      removeAttribute() {},
      appendChild() {},
      replaceChildren() {},
      querySelector() { return null; },
      querySelectorAll() { return []; },
      pause() { this.paused = true; },
      play() { this.paused = false; return Promise.resolve(); },
      paused: false,
      ended: false,
      load() {},
      textTracks: [],
      currentTime: 0,
      duration: 600,
      buffered: { length: 0, start() { return 0; }, end() { return 0; } },
      seekable: { length: 0, start() { return 0; }, end() { return 0; } },
      error: null,
      _listeners: listeners,
    },
    extra || {}
  );
}

function createCtx(activeItem) {
  const toasts = [];
  const diagnostics = [];
  const videoEl = makeEventTargetEl({ currentTime: 12.0, paused: false });
  return {
    els: {
      videoEl,
      playbackStageEl: makeEventTargetEl(),
      loadingOverlayEl: makeEventTargetEl(),
      loadingTitleEl: makeEventTargetEl(),
      loadingMetaEl: makeEventTargetEl(),
      loadingProgressEl: makeEventTargetEl(),
      loadingProgressLabelEl: makeEventTargetEl(),
      progressSliderEl: makeEventTargetEl(),
      elapsedTimeEl: makeEventTargetEl(),
      subtitleTrackSelectEl: makeEventTargetEl(),
      subtitleShadowEnabledEl: makeEventTargetEl(),
      subtitleStrokeEnabledEl: makeEventTargetEl({ checked: true }),
      subtitleFontSizeInputEl: makeEventTargetEl({ value: "28" }),
      subtitleOffsetInputEl: makeEventTargetEl({ value: "0" }),
    },
    state: {
      paneActive: true,
      queue: [activeItem],
      activeQueueIndex: 0,
      videoClientId: "client-corrupt-1",
      compatibilityAvailable: true,
      playbackMode: "compatibility",
      playbackSyncToken: 5,
      pendingAutoplay: false,
      transportWantsPlay: true,
      seekRestartInProgress: false,
      compatibilityRecoveryAttempts: 0,
      compatibilityRecoveryTimer: 0,
      compatibilityRecoveryScheduled: false,
      compatibilityRecoveryForceVideoTranscode: false,
      compatibilityRecoveryForceAudioTranscode: false,
      compatibilityRecoveryFallbackKey: "",
      compatibilityForcedVideoTranscodeRetryKeys: Object.create(null),
      compatibilityForcedAudioTranscodeRetryKeys: Object.create(null),
      compatibilitySessionId: "session-corrupt-1",
      compatibilitySessionPath: activeItem.path,
      compatibilitySessionVideoMode: "video_transcode",
      compatibilitySessionVideoModeReason: "video_codec_not_h264",
      compatibilitySessionAudioMode: "audio_transcode",
      compatibilitySessionAudioModeReason: "audio_codec_not_aac",
      compatibilityAudioStreamIndex: null,
      compatibilitySessionBurnedInSubtitleStreamIndex: null,
      compatibilityStartSeconds: 80,
      compatibilityEncodedMediaEndSeconds: 18,
      compatibilitySubtitleStreamIndex: null,
      compatibilityBufferedFragmentCount: 2,
      compatibilitySessionStatusRequestInFlight: false,
      compatibilitySessionStatusTimer: 0,
      compatibilitySessionProgressRequestInFlight: false,
      compatibilitySessionProgressTimer: 0,
      compatibilitySessionProgressPendingImmediate: false,
      compatibilityProgressBurstUntilMs: 0,
      compatibilityPlaybackRevealed: true,
      compatibilityPlaybackRevealPending: false,
      compatibilitySubtitleWaitStageActive: false,
      requestedSeekSeconds: null,
      pendingSubtitleStyleApply: false,
      hlsController: null,
      probeCache: {
        [activeItem.path]: { duration_seconds: 1466.93 },
      },
      selectedAudioStreamIndexByPath: Object.create(null),
      selectedSubtitleStreamIndexByPath: Object.create(null),
      subtitleStyleDraft: null,
      subtitleStyleApplied: null,
      subtitleTrackPreferenceByLayout: Object.create(null),
      subtitleFullVttCacheByPath: Object.create(null),
      subtitleWarmInFlightByPath: Object.create(null),
      subtitleWindowCacheByPath: Object.create(null),
      subtitleWindowInFlightByPath: Object.create(null),
      subtitleCoverageByPath: Object.create(null),
      subtitleBackgroundCoverageByPath: Object.create(null),
      subtitleMountedWindowByPath: Object.create(null),
      subtitleObjectUrls: [],
      subtitleDebug: {
        rawVtt: "",
        cues: [],
        fetchStartSeconds: 0,
        streamIndex: "",
        trackLabel: "",
        lastLoggedCueKey: "",
      },
    },
    playlistApi: {
      showPlaylistErrorToast(msg) {
        toasts.push(String(msg || ""));
      },
    },
    _toasts: toasts,
    _diagnostics: diagnostics,
    _lastStatus: "",
    activeQueueItem() { return activeItem; },
    activeItemTitle(it) {
      const p = String((it && it.path) || activeItem.path || "");
      return p.split("/").pop() || "Video";
    },
    currentGlobalPlaybackSeconds() {
      return (Number(this.state.compatibilityStartSeconds) || 0) + (Number(this.els.videoEl.currentTime) || 0);
    },
    formatPlaybackTime(seconds) {
      const total = Math.max(0, Math.floor(Number(seconds) || 0));
      const m = Math.floor(total / 60);
      const s = total % 60;
      return `${m}:${String(s).padStart(2, "0")}`;
    },
    formatNativePlaybackTime(seconds) {
      return this.formatPlaybackTime(seconds);
    },
    setStatus(msg) { this._lastStatus = String(msg || ""); },
    setPlaybackSummary() {},
    renderAudioTrackSelector() {},
    showLoadingOverlay() {},
    loadingOverlayCopy() { return {}; },
    reportVideoDiagnostic(payload) { diagnostics.push(payload); },
    resetPlaybackTiming() {},
    reportPlaybackTiming() {},
    reportCompatibilitySeekTiming() {},
    mediaRangesSummary() { return []; },
    currentProcessedRangeSnapshot() { return {}; },
    selectedAudioStreamIndex() { return null; },
    selectedBurnedInSubtitleStreamIndex() { return null; },
    subtitlesEnabledForItem() { return false; },
    renderSubtitleTrackSelector() {},
    resetSubtitlesForActiveItemChange() {},
    compatibilityNeededMeta() { return ""; },
    compatibilityNeededStatus() { return ""; },
    persistSubtitleSelectionFromUi() {},
    clearSubtitleTrack() {},
    showPlaybackVideo() {},
    syncPlaybackProgress() {},
    syncTransportControls() {},
    hideLoadingOverlay() {},
    requestVideoPlay() {},
    playbackShouldBeRunning() { return Boolean(this.state.transportWantsPlay); },
    resyncSubtitleTrackAfterHlsRecovery() {},
    playbackSyncTokenIsCurrent(tok) { return tok === this.state.playbackSyncToken; },
    ensureAudioTracksForItem: async function () {
      return { duration_seconds: 1466.93 };
    },
    normalizeSubtitleStreamIndex(v) { return v == null ? null : Number(v); },
    scheduleSubtitlesAfterPlaybackReady() {},
    showCompatibilitySubtitleWaitStage() {},
    applySubtitlesForSeek() {},
    ensureSubtitlesAfterPlaybackReady() {},
    hideVideoElement() {},
    clearVideoSource() {},
    showPlaybackPlaceholder() {},
    resetPlaybackProgress() {},
    flushNativeSubtitleRenderSurface() {},
    appliedSubtitleStyleOptions() {
      return { shadowEnabled: true, strokeEnabled: true, fontSizePx: 28, offsetPx: 0 };
    },
  };
}

test("video player skips corrupt media section on server media_error status and shows error toast with timestamp and filename", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "anime/Season 4/Detective Conan - S04E18.mkv" };
  const ctx = createCtx(item);
  // Current global playback time is 80 + 12 = 92s (right at error_at_seconds 92.05)
  const sessionCreates = [];
  global.window = {
    setTimeout() { return 1; },
    clearTimeout() {},
    performance: { now: () => Date.now() },
  };
  global.fetch = async function (url, options) {
    const urlStr = String(url);
    if (urlStr.startsWith("/video/endpoints/status")) {
      return {
        ok: true,
        async json() {
          return {
            active_sessions: [
              {
                session_id: "session-corrupt-1",
                path: item.path,
                encoded_media_end_seconds: 18,
                media_error: {
                  detected: true,
                  resolved: true,
                  reason: "corrupt_media_section",
                  message: "0x00 at pos 12825118 invalid as first byte of an EBML number",
                  error_at_seconds: 92.05,
                  resume_at_seconds: 200.21,
                  premature_eof: false,
                },
              },
            ],
          };
        },
      };
    }
    if (urlStr === "/video/endpoints/session/stop") {
      return { ok: true, async json() { return { status: "ok", stopped: true }; } };
    }
    if (urlStr === "/video/endpoints/session") {
      sessionCreates.push(String((options && options.body) || ""));
      return {
        ok: true,
        async json() {
          return {
            status: "ok",
            session_id: "session-corrupt-2",
            playlist_url: "/video/endpoints/session/file?id=session-corrupt-2&name=stream.m3u8",
            start_time_seconds: 200.21,
            encoded_media_end_seconds: 6,
            hls_segment_duration_seconds: 6,
            video_mode: "video_transcode",
            audio_mode: "audio_transcode",
          };
        },
      };
    }
    return { ok: true, async json() { return {}; } };
  };

  initCompatibility(ctx);
  // Avoid needing real hls.js DOM attachment in node test
  ctx.attachCompatibilityVideo = function () {};
  await ctx.pollCompatibilitySessionStatus();
  // Allow async skip restart microtasks to settle
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(sessionCreates.length, 1, "Expected automatic session restart to next playable section");
  assert.match(sessionCreates[0], /start_time_seconds=200\.21/);
  assert.equal(ctx._toasts.length, 1, "Expected a non-blocking error toast");
  assert.match(ctx._toasts[0], /1:32/, "Toast must include formatted error timestamp");
  assert.match(ctx._toasts[0], /Detective Conan - S04E18\.mkv/, "Toast must include filename");
});

test("video player shows error toast with timestamp and filename on premature EOF without infinite retry", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "anime/Season 3/Detective Conan - S03E27.mkv" };
  const ctx = createCtx(item);
  ctx.state.compatibilityStartSeconds = 1130;
  ctx.els.videoEl.currentTime = 12.2; // global 1142.2s (19:02)
  global.window = {
    setTimeout() { return 1; },
    clearTimeout() {},
    performance: { now: () => Date.now() },
  };
  global.fetch = async function (url) {
    if (String(url).startsWith("/video/endpoints/status")) {
      return {
        ok: true,
        async json() {
          return {
            active_sessions: [
              {
                session_id: "session-corrupt-1",
                path: item.path,
                encoded_media_end_seconds: 12.3,
                media_error: {
                  detected: true,
                  resolved: true,
                  reason: "premature_eof",
                  message: "File ended prematurely",
                  error_at_seconds: 1142.27,
                  resume_at_seconds: null,
                  premature_eof: true,
                },
              },
            ],
          };
        },
      };
    }
    return { ok: true, async json() { return {}; } };
  };

  initCompatibility(ctx);
  await ctx.pollCompatibilitySessionStatus();
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(ctx._toasts.length, 1, "Expected error toast for premature EOF");
  assert.match(ctx._toasts[0], /19:02/, "Toast must include error timestamp");
  assert.match(ctx._toasts[0], /Detective Conan - S03E27\.mkv/, "Toast must include filename");
});

test("stall watchdog suppresses competing next-playable probe while server media_error probe is still resolving", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "Codex/Detective Conan - S03E14.mkv" };
  const ctx = createCtx(item);
  ctx.state.compatibilityStartSeconds = 160.3;
  ctx.els.videoEl.currentTime = 5.95; // global 166.25s (~2:46)
  ctx.state.compatibilityEncodedMediaEndSeconds = 6.0;

  let resolvedFromServer = false;
  const nextPlayableCalls = [];
  const sessionCreates = [];
  let watchdogCallback = null;

  global.window = {
    setTimeout(fn, delay) {
      if (typeof fn === "function" && String(fn).includes("checkCompatibilityPlaybackStall")) {
        watchdogCallback = fn;
      }
      return 1;
    },
    clearTimeout() {},
    performance: { now: () => Date.now() },
  };
  global.fetch = async function (url, options) {
    const urlStr = String(url);
    if (urlStr.startsWith("/video/endpoints/next-playable")) {
      nextPlayableCalls.push(urlStr);
      return { ok: true, async json() { return { status: "ok", resume_at_seconds: 470.27, error_at_seconds: 168.38 }; } };
    }
    if (urlStr.startsWith("/video/endpoints/status")) {
      return {
        ok: true,
        async json() {
          return {
            active_sessions: [
              {
                session_id: "session-corrupt-1",
                path: item.path,
                encoded_media_end_seconds: 6.0,
                media_error: resolvedFromServer
                  ? {
                      detected: true,
                      resolved: true,
                      reason: "corrupt_container_data",
                      message: "0x00 invalid as first byte of an EBML number",
                      error_at_seconds: 168.38,
                      resume_at_seconds: 470.27,
                      premature_eof: false,
                    }
                  : {
                      detected: true,
                      resolved: false,
                      reason: "corrupt_container_data",
                      message: "0x00 invalid as first byte of an EBML number",
                      error_at_seconds: null,
                      resume_at_seconds: null,
                      premature_eof: false,
                    },
              },
            ],
          };
        },
      };
    }
    if (urlStr === "/video/endpoints/session/stop") {
      return { ok: true, async json() { return { status: "ok", stopped: true }; } };
    }
    if (urlStr === "/video/endpoints/session") {
      sessionCreates.push(String((options && options.body) || ""));
      return {
        ok: true,
        async json() {
          return {
            status: "ok",
            session_id: "session-corrupt-2",
            playlist_url: "/video/endpoints/session/file?id=session-corrupt-2&name=stream.m3u8",
            start_time_seconds: 470.27,
            encoded_media_end_seconds: 6,
            hls_segment_duration_seconds: 6,
            video_mode: "video_transcode",
            audio_mode: "audio_transcode",
          };
        },
      };
    }
    return { ok: true, async json() { return {}; } };
  };

  initCompatibility(ctx);
  ctx.els.videoEl.canPlayType = () => "maybe";
  ctx.attachCompatibilityVideo(
    "/video/endpoints/session/file?id=session-corrupt-1&name=stream.m3u8",
    item.path,
    "",
    160.3,
    ctx.state.playbackSyncToken
  );
  // Restore post-attach revealed state and playback time at 2:46 (~5.95s into session)
  ctx.state.compatibilityPlaybackRevealed = true;
  ctx.els.videoEl.currentTime = 5.95;
  ctx.attachCompatibilityVideo = function () {};

  // 1. Server reports media_error detected=true, resolved=false (server probe in progress).
  await ctx.pollCompatibilitySessionStatus();
  assert.equal(ctx.state.compatibilityPendingMediaError.detected, true);
  assert.equal(ctx.state.compatibilityPendingMediaError.resolved, false);

  // 2. Simulate playback stalled at 5.95s for 5 seconds and fire stall watchdog.
  ctx.state.compatibilityStallLastMediaTime = 5.95;
  ctx.state.compatibilityStallLastAdvanceMs = Date.now() - 5000;
  assert.ok(watchdogCallback, "Expected stall watchdog callback to be scheduled");
  watchdogCallback();
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(
    nextPlayableCalls.length,
    0,
    "Stall watchdog must NOT launch a competing /video/endpoints/next-playable while server probe is in flight"
  );

  // 3. Once server probe resolves on next status poll, player skips cleanly and shows toast.
  resolvedFromServer = true;
  await ctx.pollCompatibilitySessionStatus();
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(sessionCreates.length, 1, "Expected automatic skip once server probe resolves");
  assert.match(sessionCreates[0], /start_time_seconds=470\.27/);
  assert.equal(ctx._toasts.length, 1);
  assert.match(ctx._toasts[0], /2:48/);
  assert.match(ctx._toasts[0], /Detective Conan - S03E14\.mkv/);
});

test("video player refuses to loop on the same start_time_seconds if media_error resume_at does not advance", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "Codex/Detective Conan - S03E14.mkv" };
  const ctx = createCtx(item);
  ctx.state.compatibilityStartSeconds = 489.705;
  ctx.els.videoEl.currentTime = 0;
  ctx.state.compatibilityEncodedMediaEndSeconds = 0;
  ctx.state.compatibilityPlaybackRevealed = false;

  const sessionCreates = [];
  global.window = {
    setTimeout() { return 1; },
    clearTimeout() {},
    performance: { now: () => Date.now() },
  };
  global.fetch = async function (url, options) {
    const urlStr = String(url);
    if (urlStr.startsWith("/video/endpoints/status")) {
      return {
        ok: true,
        async json() {
          return {
            active_sessions: [
              {
                session_id: "session-corrupt-1",
                path: item.path,
                encoded_media_end_seconds: 0,
                media_error: {
                  detected: true,
                  resolved: true,
                  reason: "corrupt_container_data",
                  message: "0x00 invalid as first byte of an EBML number",
                  error_at_seconds: 481.196,
                  resume_at_seconds: 489.705,
                  premature_eof: false,
                },
              },
            ],
          };
        },
      };
    }
    if (urlStr === "/video/endpoints/session") {
      sessionCreates.push(String((options && options.body) || ""));
      return { ok: true, async json() { return { status: "ok", session_id: "session-loop" }; } };
    }
    return { ok: true, async json() { return {}; } };
  };

  initCompatibility(ctx);
  await ctx.pollCompatibilitySessionStatus();
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(
    sessionCreates.length,
    0,
    "Must NOT restart a session at the exact same start_time_seconds (infinite loop guard)"
  );
  assert.equal(ctx._toasts.length, 1, "Expected error toast when no forward resume target exists");
});

test("seeking backward into a corrupt hole skips directly using 422 resolved resume_at_seconds without 502 retry loop", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "Codex/Detective Conan - S03E14.mkv" };
  const ctx = createCtx(item);
  // Simulate user was previously playing at 10:00 (600s), then scrubbed backward to 2:42 (162.1s).
  ctx.state.compatibilityStartSeconds = 600;
  ctx.els.videoEl.currentTime = 15;
  ctx.state.compatibilitySessionId = "session-old-600";

  const sessionCreates = [];
  const nextPlayableCalls = [];
  global.window = {
    setTimeout() { return 1; },
    clearTimeout() {},
    performance: { now: () => Date.now() },
  };
  global.fetch = async function (url, options) {
    const urlStr = String(url);
    if (urlStr.startsWith("/video/endpoints/next-playable")) {
      nextPlayableCalls.push(urlStr);
      return { ok: true, async json() { return { status: "ok", resume_at_seconds: 553.351 }; } };
    }
    if (urlStr === "/video/endpoints/session/stop") {
      return { ok: true, async json() { return { status: "ok", stopped: true }; } };
    }
    if (urlStr === "/video/endpoints/session") {
      const bodyStr = String((options && options.body) || "");
      sessionCreates.push(bodyStr);
      if (bodyStr.includes("start_time_seconds=162.1")) {
        return {
          ok: false,
          status: 422,
          headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? "application/json" : "") },
          async json() {
            return {
              status: "error",
              error_code: "corrupt_container_data",
              error: "0x00 at pos 15943777 invalid as first byte of an EBML number",
              error_at_seconds: 168.384,
              resume_at_seconds: 553.351,
              premature_eof: false,
              media_error: {
                detected: true,
                resolved: true,
                reason: "corrupt_container_data",
                message: "0x00 at pos 15943777 invalid as first byte of an EBML number",
                error_at_seconds: 168.384,
                resume_at_seconds: 553.351,
                premature_eof: false,
              },
            };
          },
        };
      }
      return {
        ok: true,
        status: 200,
        async json() {
          return {
            status: "ok",
            session_id: "session-resumed-553",
            playlist_url: "/video/endpoints/session/file?id=session-resumed-553&name=stream.m3u8",
            start_time_seconds: 553.351,
            encoded_media_end_seconds: 6,
            hls_segment_duration_seconds: 6,
            video_mode: "video_transcode",
            audio_mode: "audio_transcode",
          };
        },
      };
    }
    return { ok: true, async json() { return {}; } };
  };

  initCompatibility(ctx);
  ctx.attachCompatibilityVideo = function () {};
  await ctx.restartCompatibilityAt(162.1, "scrub", { forceSessionRestart: true });
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(sessionCreates.length, 2, "Expected initial 162.1s attempt followed immediately by 553.351s skip");
  assert.match(sessionCreates[0], /start_time_seconds=162\.1/);
  assert.match(sessionCreates[1], /start_time_seconds=553\.351/);
  assert.equal(nextPlayableCalls.length, 0, "Should reuse resolved resume_at_seconds from 422 without extra probe");
  assert.equal(ctx._toasts.length, 1);
  assert.match(ctx._toasts[0], /2:48/);
  assert.match(ctx._toasts[0], /9:13/);
});

test("stall watchdog skips next-playable while videoEl.seeking is true and ignores stale probe after playback resumes", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "anime/Season 7/Detective Conan - S07E29.avi" };
  const ctx = createCtx(item);
  ctx.state.compatibilityStartSeconds = 0;
  ctx.state.compatibilityVirtualVod = true;
  ctx.els.videoEl.currentTime = 1435.3;
  ctx.els.videoEl.seeking = true;
  ctx.els.videoEl.readyState = 1;

  const nextPlayableCalls = [];
  let resolveSlowProbe = null;
  let watchdogCallback = null;
  global.window = {
    setTimeout(fn) {
      if (typeof fn === "function" && String(fn).includes("checkCompatibilityPlaybackStall")) {
        watchdogCallback = fn;
      }
      return 1;
    },
    clearTimeout() {},
    performance: { now: () => Date.now() },
  };
  global.fetch = function (url) {
    const urlStr = String(url);
    if (urlStr.startsWith("/video/endpoints/next-playable")) {
      nextPlayableCalls.push(urlStr);
      return new Promise((resolve) => {
        resolveSlowProbe = () => resolve({
          ok: true,
          async json() {
            return {
              status: "ok",
              error_at_seconds: 1435.3,
              resume_at_seconds: null,
              premature_eof: true,
              reason: "premature_eof",
              message: "No decodable video remaining.",
            };
          },
        });
      });
    }
    return Promise.resolve({ ok: true, async json() { return {}; } });
  };

  initCompatibility(ctx);
  ctx.els.videoEl.canPlayType = () => "maybe";
  ctx.attachCompatibilityVideo(
    "/video/endpoints/session/file?id=session-corrupt-1&name=stream.m3u8",
    item.path,
    "",
    0,
    ctx.state.playbackSyncToken,
    { virtualVod: true }
  );
  ctx.state.compatibilityPlaybackRevealed = true;
  ctx.els.videoEl.currentTime = 1435.3;
  ctx.els.videoEl.seeking = true;
  ctx.els.videoEl.paused = false;

  // 1. While seeking for 6s (< seek grace), stall watchdog must NOT call /next-playable.
  ctx.state.compatibilityStallLastMediaTime = 1435.3;
  ctx.state.compatibilityStallLastAdvanceMs = Date.now() - 6000;
  assert.ok(watchdogCallback);
  watchdogCallback();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(nextPlayableCalls.length, 0, "Stall watchdog must not fire /next-playable during a normal Virtual VOD seek");

  // 2. If a stall-watchdog probe IS launched (not seeking), and playback recovers and advances before
  //    the probe resolves, the stale premature_eof result must NOT pause the actively playing video.
  ctx.els.videoEl.seeking = false;
  ctx.els.videoEl.readyState = 2;
  ctx.state.compatibilityStallLastMediaTime = 1435.3;
  ctx.state.compatibilityStallLastAdvanceMs = Date.now() - 5000;
  watchdogCallback();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(nextPlayableCalls.length, 1, "Expected watchdog probe when genuinely stalled while not seeking");

  // Playback resumes and advances cleanly to 1448.4s while probe is still in flight
  ctx.els.videoEl.currentTime = 1448.4;
  ctx.els.videoEl.readyState = 4;
  ctx.els.videoEl.paused = false;
  resolveSlowProbe();
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(ctx.els.videoEl.paused, false, "Stale watchdog probe must NOT pause healthy playing video");
  assert.equal(ctx.state.transportWantsPlay, true, "Stale watchdog probe must NOT clear transportWantsPlay");
  assert.equal(ctx._toasts.length, 0, "Stale watchdog probe must NOT show corrupt video toast");
});

test("corrupt-media-skip forces video transcode so post-corruption seeks avoid stream-copy timestamp shift", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "anime/Season 9/Detective Conan - S09E18.mkv" };
  const ctx = createCtx(item);
  ctx.state.compatibilitySessionVideoMode = "video_copy";
  ctx.state.compatibilitySessionAudioMode = "audio_copy";
  ctx.state.compatibilityStartSeconds = 0;
  ctx.els.videoEl.currentTime = 1329.7;
  ctx.state.probeCache[item.path] = { duration_seconds: 1482.282 };
  ctx.ensureAudioTracksForItem = async () => ({ duration_seconds: 1482.282 });

  const sessionCreates = [];
  global.window = {
    setTimeout() { return 1; },
    clearTimeout() {},
    performance: { now: () => Date.now() },
  };
  global.fetch = async function (url, options) {
    const urlStr = String(url);
    if (urlStr.startsWith("/video/endpoints/status")) {
      return {
        ok: true,
        async json() {
          return {
            active_sessions: [
              {
                session_id: "session-corrupt-1",
                path: item.path,
                encoded_media_end_seconds: 1331.2,
                media_error: {
                  detected: true,
                  resolved: true,
                  reason: "corrupt_container_data",
                  message: "0x00 invalid as first byte of an EBML number",
                  error_at_seconds: 1331.163,
                  resume_at_seconds: 1408.157,
                  premature_eof: false,
                },
              },
            ],
          };
        },
      };
    }
    if (urlStr === "/video/endpoints/session/stop") {
      return { ok: true, async json() { return { status: "ok", stopped: true }; } };
    }
    if (urlStr === "/video/endpoints/session") {
      sessionCreates.push(String((options && options.body) || ""));
      return {
        ok: true,
        async json() {
          return {
            status: "ok",
            session_id: "session-corrupt-2",
            playlist_url: "/video/endpoints/session/file?id=session-corrupt-2&name=stream.m3u8",
            start_time_seconds: 1408.157,
            encoded_media_end_seconds: 6,
            hls_segment_duration_seconds: 3,
            video_mode: "video_transcode",
            audio_mode: "audio_copy",
          };
        },
      };
    }
    return { ok: true, async json() { return {}; } };
  };

  initCompatibility(ctx);
  ctx.attachCompatibilityVideo = function () {};
  await ctx.pollCompatibilitySessionStatus();
  await new Promise((r) => setTimeout(r, 20));

  assert.equal(sessionCreates.length, 1);
  assert.match(sessionCreates[0], /start_time_seconds=1408\.157/);
  assert.match(sessionCreates[0], /force_video_transcode=1/, "corrupt-media-skip must force video transcode");
});

test("stall watchdog falls back from video_copy to transcode instead of looping next-playable when playlist ended with no_media_error_found", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const {compatibilityRecoveryRequiresSessionRestart} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility-core.js");
  const item = { path: "anime/Season 9/Detective Conan - S09E18.mkv" };
  const ctx = createCtx(item);
  ctx.state.compatibilityStartSeconds = 1401.108;
  ctx.state.compatibilityEncodedMediaEndSeconds = 73.973;
  ctx.state.compatibilitySessionVideoMode = "video_copy";
  ctx.state.compatibilitySessionAudioMode = "audio_copy";
  ctx.state.compatibilitySessionServerState = "stopped";
  ctx.state.probeCache[item.path] = { duration_seconds: 1482.282 };
  ctx.els.videoEl.currentTime = 73.186;
  ctx.els.videoEl.duration = 81.174;
  ctx.els.videoEl.readyState = 2;
  ctx.els.videoEl.paused = false;
  ctx.state.hlsController = {
    levels: [{ details: { live: false, endSN: 13 } }],
  };

  let watchdogCallback = null;
  const scheduledRecoveries = [];
  const nextPlayableCalls = [];
  global.window = {
    setTimeout(fn, delay) {
      if (typeof fn === "function" && String(fn).includes("checkCompatibilityPlaybackStall")) {
        watchdogCallback = fn;
        return 1;
      }
      scheduledRecoveries.push({ fn, delay });
      return scheduledRecoveries.length + 10;
    },
    clearTimeout() {},
    performance: { now: () => Date.now() },
  };
  global.fetch = async function (url) {
    const urlStr = String(url);
    if (urlStr.startsWith("/video/endpoints/next-playable")) {
      nextPlayableCalls.push(urlStr);
      return {
        ok: true,
        async json() {
          return {
            status: "ok",
            error_at_seconds: 1474.294,
            resume_at_seconds: null,
            premature_eof: false,
            reason: "no_media_error_found",
            message: "",
          };
        },
      };
    }
    return { ok: true, async json() { return {}; } };
  };

  initCompatibility(ctx);
  ctx.els.videoEl.canPlayType = () => "maybe";
  ctx.attachCompatibilityVideo(
    "/video/endpoints/session/file?id=session-corrupt-1&name=stream.m3u8",
    item.path,
    "",
    1401.108,
    ctx.state.playbackSyncToken
  );
  // Restore post-attach state matching live 24:34 hang
  ctx.state.compatibilityPlaybackRevealed = true;
  ctx.state.compatibilitySessionVideoMode = "video_copy";
  ctx.state.compatibilitySessionAudioMode = "audio_copy";
  ctx.state.compatibilitySessionServerState = "stopped";
  ctx.state.hlsController = { levels: [{ details: { live: false, endSN: 13 } }] };
  ctx.els.videoEl.currentTime = 73.186;
  ctx.els.videoEl.readyState = 2;
  ctx.els.videoEl.paused = false;
  ctx.state.compatibilityStallLastMediaTime = 73.186;
  ctx.state.compatibilityStallLastAdvanceMs = Date.now() - 5000;
  scheduledRecoveries.length = 0;

  assert.ok(watchdogCallback);
  watchdogCallback();
  await new Promise((r) => setTimeout(r, 25));

  assert.equal(nextPlayableCalls.length, 1, "Should probe next-playable once at stalled timestamp");
  assert.equal(ctx.state.compatibilityRecoveryScheduled, true, "Should schedule video-copy fallback recovery instead of hanging");
  assert.equal(ctx.state.compatibilityRecoveryForceVideoTranscode, true, "Fallback recovery must force video transcode");
  assert.equal(scheduledRecoveries.length, 1);
  assert.equal(compatibilityRecoveryRequiresSessionRestart("hls-stall-copy-fallback"), true);
  assert.equal(compatibilityRecoveryRequiresSessionRestart("hls-stall-watchdog-recovery"), true);
});

test("stall watchdog finishes playback cleanly when stalled within 1.5s of EOF on an ended playlist", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "anime/Season 9/Detective Conan - S09E18.mkv" };
  const ctx = createCtx(item);
  const paneEvents = [];
  ctx.pane = { dispatchEvent(evt) { paneEvents.push(evt && evt.type); } };
  ctx.state.compatibilityStartSeconds = 1408.0;
  ctx.state.compatibilityEncodedMediaEndSeconds = 74.2;
  ctx.state.compatibilitySessionVideoMode = "video_transcode";
  ctx.state.compatibilitySessionAudioMode = "audio_transcode";
  ctx.state.compatibilitySessionServerState = "stopped";
  ctx.state.probeCache[item.path] = { duration_seconds: 1482.282 };

  let watchdogCallback = null;
  global.window = {
    setTimeout(fn) {
      if (typeof fn === "function" && String(fn).includes("checkCompatibilityPlaybackStall")) {
        watchdogCallback = fn;
      }
      return 1;
    },
    clearTimeout() {},
    performance: { now: () => Date.now() },
  };
  global.fetch = async function (url) {
    if (String(url).startsWith("/video/endpoints/next-playable")) {
      return {
        ok: true,
        async json() {
          return {
            status: "ok",
            error_at_seconds: 1481.5,
            resume_at_seconds: null,
            premature_eof: false,
            reason: "no_media_error_found",
            message: "",
          };
        },
      };
    }
    return { ok: true, async json() { return {}; } };
  };

  initCompatibility(ctx);
  ctx.els.videoEl.canPlayType = () => "maybe";
  ctx.attachCompatibilityVideo(
    "/video/endpoints/session/file?id=session-corrupt-1&name=stream.m3u8",
    item.path,
    "",
    1408.0,
    ctx.state.playbackSyncToken
  );
  ctx.state.compatibilityPlaybackRevealed = true;
  ctx.state.compatibilitySessionServerState = "stopped";
  ctx.state.hlsController = { levels: [{ details: { live: false, endSN: 24 } }] };
  ctx.els.videoEl.currentTime = 73.5; // global = 1481.5s, 0.78s from EOF
  ctx.els.videoEl.paused = false;
  ctx.state.compatibilityStallLastMediaTime = 73.5;
  ctx.state.compatibilityStallLastAdvanceMs = Date.now() - 5000;

  assert.ok(watchdogCallback);
  watchdogCallback();
  await new Promise((r) => setTimeout(r, 25));

  assert.deepEqual(paneEvents, ["video-playback-ended"], "Should dispatch video-playback-ended near EOF on ended playlist");
  assert.equal(ctx.state.transportWantsPlay, false);
});

test("non-fatal bufferAppendError with MediaSource readyState ended restarts session at pre-reset playback time and resumes playback", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const {compatibilityRecoveryRequiresSessionRestart} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility-core.js");
  const item = { path: "anime/Season 12/Detective Conan - S12E30.mp4" };
  const ctx = createCtx(item);
  ctx.state.compatibilityStartSeconds = 0;
  ctx.state.compatibilityEncodedMediaEndSeconds = 5348.301;
  ctx.state.compatibilitySessionVideoMode = "video_copy";
  ctx.state.compatibilitySessionAudioMode = "audio_copy";
  ctx.state.compatibilitySessionServerState = "stopped";
  ctx.state.probeCache[item.path] = { duration_seconds: 7015.341 };
  ctx.ensureAudioTracksForItem = async () => ({ duration_seconds: 7015.341 });

  const hlsHandlers = Object.create(null);
  const scheduledTimers = [];
  const sessionCreates = [];
  global.window = {
    setTimeout(fn, delay) {
      const id = scheduledTimers.length + 1;
      scheduledTimers.push({ id, fn, delay, cleared: false });
      return id;
    },
    clearTimeout(id) {
      const entry = scheduledTimers.find((t) => t.id === id);
      if (entry) entry.cleared = true;
    },
    performance: { now: () => Date.now() },
  };
  global.fetch = async function (url, options) {
    const urlStr = String(url);
    if (urlStr === "/video/endpoints/session/stop") {
      return { ok: true, async json() { return { status: "ok", stopped: true }; } };
    }
    if (urlStr === "/video/endpoints/session") {
      sessionCreates.push(String((options && options.body) || ""));
      return {
        ok: true,
        async json() {
          return {
            status: "ok",
            session_id: "session-recovered-2",
            playlist_url: "/video/endpoints/session/file?id=session-recovered-2&name=stream.m3u8",
            start_time_seconds: 5298.173,
            encoded_media_end_seconds: 12,
            hls_segment_duration_seconds: 3,
            video_mode: "video_transcode",
            audio_mode: "audio_copy",
          };
        },
      };
    }
    return { ok: true, async json() { return {}; } };
  };

  initCompatibility(ctx);
  // Wire a minimal controls-like pause listener matching controls.js:1429
  ctx.els.videoEl.addEventListener("pause", () => {
    if (!ctx.state.seekRestartInProgress && !ctx.state.itemTransitionInProgress && !ctx.state.compatibilityRecoveryScheduled) {
      ctx.state.pendingAutoplay = false;
      ctx.state.transportWantsPlay = false;
    }
  });
  ctx.els.videoEl.canPlayType = () => "";
  ctx.attachCompatibilityVideo = function () {};

  // Simulate attaching via the real Hls.Events.ERROR callback by exercising handleNonFatalCompatibilityHlsError
  // through the exposed HLS error listener on a real compatibility attachment or mocked Hls instance.
  ctx.state.hlsController = {
    on(evt, fn) { hlsHandlers[evt] = fn; },
    stopLoad() {},
    destroy() {},
    recoverMediaError() {},
  };
  ctx.state.playbackMode = "compatibility";
  ctx.state.compatibilitySessionId = "session-corrupt-1";
  ctx.state.compatibilitySessionPath = item.path;
  ctx.state.compatibilitySessionVideoMode = "video_copy";
  ctx.state.compatibilitySessionAudioMode = "audio_copy";
  ctx.state.transportWantsPlay = true;
  ctx.state.pendingAutoplay = false;
  ctx.els.videoEl.currentTime = 5298.173804;
  ctx.els.videoEl.paused = false;

  // Trigger the exact live sequence:
  // 1) bufferAppendingError while videoEl.currentTime is still 5298.173804
  // 2) hls.js internally detaches media -> currentTime resets to 0 and video pauses
  // 3) bufferAppendError fires with fatal:false and MediaSource readyState: ended
  assert.equal(typeof ctx.handleCompatibilityHlsError, "function", "Expected handleCompatibilityHlsError on ctx");
  await ctx.handleCompatibilityHlsError({
    type: "mediaError",
    details: "bufferAppendingError",
    fatal: false,
    error: new Error("audiovideo SourceBuffer error. MediaSource readyState: ended"),
  });
  ctx.els.videoEl.currentTime = 0;
  ctx.els.videoEl.paused = true;
  ctx.els.videoEl.dispatchEvent({ type: "pause" });
  await ctx.handleCompatibilityHlsError({
    type: "mediaError",
    details: "bufferAppendError",
    fatal: false,
    frag: { sn: 1064, url: "http://127.0.0.1:8000/video/endpoints/session/file?id=session-corrupt-1&name=segment_01064.m4s" },
    error: new Error("audiovideo SourceBuffer error. MediaSource readyState: ended"),
  });

  assert.equal(ctx.state.compatibilityRecoveryScheduled, true, "Non-fatal MediaSource-ended bufferAppendError must schedule session recovery");
  assert.equal(ctx.state.transportWantsPlay, true, "Recovery must preserve transportWantsPlay across hls.js detachMedia pause");
  assert.equal(ctx.state.pendingAutoplay, true, "Recovery must arm pendingAutoplay so playback restarts automatically");
  assert.equal(compatibilityRecoveryRequiresSessionRestart("hls-buffer-append-ended"), true);

  // Fire the recovery timer and verify a new session is created at ~5298.17s (NOT 0s!)
  const pendingTimer = scheduledTimers.find((t) => !t.cleared);
  assert.ok(pendingTimer, "Expected a scheduled recovery timer");
  pendingTimer.fn();
  await new Promise((r) => setTimeout(r, 25));

  assert.equal(sessionCreates.length, 1, "Expected recovery to create a fresh HLS session");
  assert.match(sessionCreates[0], /start_time_seconds=5298\.17/, `Expected resume near 5298.17s (not 0), got ${sessionCreates[0]}`);
  assert.match(sessionCreates[0], /force_video_transcode=1/, "video_copy failure should fall back to transcode");
});
