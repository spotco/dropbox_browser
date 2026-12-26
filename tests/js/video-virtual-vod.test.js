const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href + `?t=${Date.now()}-${Math.random()}`);
}

function makeEl() {
  const attrs = new Map();
  const listeners = new Map();
  return {
    hidden: false,
    disabled: false,
    value: "",
    src: "",
    playsInline: false,
    controls: false,
    muted: false,
    volume: 1,
    paused: true,
    ended: false,
    currentTime: 0,
    duration: Number.NaN,
    readyState: 2,
    videoWidth: 1280,
    videoHeight: 720,
    buffered: { length: 0 },
    seekable: { length: 0 },
    textTracks: [],
    error: null,
    style: { setProperty() {} },
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (this._set.has(c)) this._set.delete(c); else this._set.add(c);
        } else if (force) this._set.add(c);
        else this._set.delete(c);
      },
      contains(c) { return this._set.has(c); },
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      if (!listeners.has(type)) return;
      listeners.set(type, listeners.get(type).filter((f) => f !== fn));
    },
    dispatchEvent(ev) {
      const fns = listeners.get(ev.type) || [];
      for (const fn of [...fns]) fn(ev);
    },
    setAttribute(k, v) { attrs.set(String(k), String(v)); },
    getAttribute(k) { return attrs.has(String(k)) ? attrs.get(String(k)) : ""; },
    removeAttribute(k) { attrs.delete(String(k)); },
    appendChild() {},
    replaceChildren() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    pause() { this.paused = true; },
    play() { this.paused = false; return Promise.resolve(); },
    load() {},
    canPlayType(mime) { return mime === "application/vnd.apple.mpegurl" ? "maybe" : ""; },
  };
}

function createCompatibilityCtx(activeItem) {
  return {
    els: {
      videoEl: makeEl(),
      playbackStageEl: makeEl(),
      loadingOverlayEl: makeEl(),
      loadingTitleEl: makeEl(),
      loadingMetaEl: makeEl(),
      loadingProgressEl: makeEl(),
      loadingProgressLabelEl: makeEl(),
      progressSliderEl: makeEl(),
      elapsedTimeEl: makeEl(),
      subtitleTrackSelectEl: makeEl(),
      subtitleShadowEnabledEl: makeEl(),
      subtitleStrokeEnabledEl: Object.assign(makeEl(), { checked: true }),
      subtitleFontSizeInputEl: Object.assign(makeEl(), { value: "28" }),
      subtitleOffsetInputEl: Object.assign(makeEl(), { value: "0" }),
    },
    state: {
      paneActive: true,
      queue: [activeItem],
      activeQueueIndex: 0,
      videoClientId: "ios-client-1",
      compatibilityAvailable: true,
      playbackMode: "compatibility",
      playbackSyncToken: 3,
      pendingAutoplay: false,
      transportWantsPlay: false,
      seekRestartInProgress: false,
      compatibilityRecoveryAttempts: 0,
      compatibilityRecoveryTimer: 0,
      compatibilityRecoveryScheduled: false,
      compatibilityRecoveryForceVideoTranscode: false,
      compatibilityRecoveryForceAudioTranscode: false,
      compatibilityRecoveryFallbackKey: "",
      compatibilityForcedVideoTranscodeRetryKeys: Object.create(null),
      compatibilityForcedAudioTranscodeRetryKeys: Object.create(null),
      compatibilitySessionId: "",
      compatibilitySessionPath: "",
      compatibilitySessionVideoMode: "",
      compatibilitySessionVideoModeReason: "",
      compatibilitySessionAudioMode: "",
      compatibilitySessionAudioModeReason: "",
      compatibilityAudioStreamIndex: null,
      compatibilitySessionBurnedInSubtitleStreamIndex: null,
      compatibilityStartSeconds: 0,
      compatibilityVirtualVod: false,
      compatibilityEncodedMediaEndSeconds: 0,
      compatibilitySubtitleStreamIndex: null,
      compatibilityBufferedFragmentCount: 0,
      compatibilitySessionStatusRequestInFlight: false,
      compatibilitySessionStatusTimer: 0,
      compatibilitySessionProgressRequestInFlight: false,
      compatibilitySessionProgressTimer: 0,
      compatibilitySessionProgressPendingImmediate: false,
      compatibilityProgressBurstUntilMs: 0,
      compatibilityPlaybackRevealed: false,
      compatibilityPlaybackRevealPending: false,
      compatibilitySubtitleWaitStageActive: false,
      requestedSeekSeconds: null,
      pendingSubtitleStyleApply: false,
      hlsController: null,
      probeCache: Object.create(null),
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
      subtitleMountedSeekSeconds: null,
      subtitleMountedStreamIndex: null,
      subtitleDebug: { rawVtt: "", cues: [], fetchStartSeconds: 0, streamIndex: "", trackLabel: "" },
    },
    activeQueueItem() { return activeItem; },
    activeItemTitle(item) { return item ? item.display_name || item.path : ""; },
    playbackSyncTokenIsCurrent(tok) { return tok === this.state.playbackSyncToken; },
    playbackShouldBeRunning() { return !this.els.videoEl.paused; },
    clearVideoSource() {},
    clearSubtitleTrack() {},
    showPlaybackVideo() {},
    showPlaybackPlaceholder() {},
    showLoadingOverlay() {},
    hideLoadingOverlay() {},
    updateLoadingOverlay() {},
    setStatus() {},
    syncPlaybackProgress() {},
    syncTransportControls() {},
    syncSubtitleDebugDisplay() {},
    reportVideoDiagnostic() {},
    reportPlaybackTiming() {},
    reportCompatibilitySeekTiming() {},
    selectedAudioStreamIndex() { return 1; },
    selectedSubtitleStreamIndex() { return null; },
    selectedBurnedInSubtitleStreamIndex() { return null; },
    subtitleStreamRequiresBurnIn() { return false; },
    subtitlesEnabledForItem() { return false; },
    appliedSubtitleStyleOptions() {
      return { forceBurnIn: true, strokeEnabled: true, shadowEnabled: true, backgroundEnabled: false, fontSizePx: 28, offsetPx: 0 };
    },
    resetPlaybackProgress() {},
    showVideoPlaybackErrorToast() {},
    tryAdvanceToNextPlayableItem() { return false; },
    mediaRangesSummary() { return []; },
    currentGlobalPlaybackSeconds() { return this.els.videoEl.currentTime || 0; },
  };
}

test("shouldUseVirtualVodForPlayback detects iOS/mobile and stays false on desktop", async () => {
  const {shouldUseVirtualVodForPlayback} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility-core.js");
  assert.equal(typeof shouldUseVirtualVodForPlayback, "function");

  // iPhone Safari -> true
  assert.equal(shouldUseVirtualVodForPlayback({
    userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
    platform: "iPhone",
    maxTouchPoints: 5,
    hlsSupported: true,
    nativeHlsSupported: true,
    coarsePointer: true,
  }), true);

  // iPadOS Safari (reports MacIntel with maxTouchPoints > 1) -> true
  assert.equal(shouldUseVirtualVodForPlayback({
    userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15",
    platform: "MacIntel",
    maxTouchPoints: 5,
    hlsSupported: true,
    nativeHlsSupported: true,
    coarsePointer: true,
  }), true);

  // Native-only HLS without hls.js MSE -> true
  assert.equal(shouldUseVirtualVodForPlayback({
    userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15",
    platform: "MacIntel",
    maxTouchPoints: 0,
    hlsSupported: false,
    nativeHlsSupported: true,
    coarsePointer: false,
  }), true);

  // Desktop Linux Chrome -> false
  assert.equal(shouldUseVirtualVodForPlayback({
    userAgent: "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    platform: "Linux x86_64",
    maxTouchPoints: 0,
    hlsSupported: true,
    nativeHlsSupported: false,
    coarsePointer: false,
  }), false);
});

test("createCompatibilitySession sends virtual_vod=1 on iOS and virtual VOD seek updates videoEl.currentTime directly without session restart", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "anime/ep01.mkv", display_name: "ep01.mkv" };
  const ctx = createCompatibilityCtx(item);
  const prevNav = Object.getOwnPropertyDescriptor(global, "navigator");
  const prevWin = global.window;
  const prevFetch = global.fetch;

  const sessionPosts = [];
  Object.defineProperty(global, "navigator", {
    configurable: true,
    value: {
      userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1",
      platform: "iPhone",
      maxTouchPoints: 5,
    },
  });
  global.window = {
    setTimeout,
    clearTimeout,
    matchMedia: () => ({ matches: true }),
    Hls: { isSupported: () => true },
  };
  global.fetch = async (url, opts) => {
    if (String(url).includes("/video/endpoints/session") && opts && opts.method === "POST") {
      sessionPosts.push(String(opts.body || ""));
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        async json() {
          return {
            status: "ok",
            session_id: "vod-sess-1",
            playlist_url: "/video/endpoints/session/file?id=vod-sess-1&name=stream.m3u8",
            start_time_seconds: 0,
            duration_seconds: 1440,
            virtual_vod: true,
            vod_segment_count: 480,
            vod_segment_duration_seconds: 3,
            video_mode: "video_transcode",
            audio_mode: "audio_transcode",
          };
        },
      };
    }
    return { ok: true, status: 200, headers: { get: () => "application/json" }, async json() { return { status: "ok" }; } };
  };

  try {
    initCompatibility(ctx);
    const created = await ctx.createCompatibilitySession(item, 1, 0, null, {});
    assert.equal(sessionPosts.length, 1);
    assert.match(sessionPosts[0], /(?:^|&)virtual_vod=1(?:&|$)/);
    assert.equal(created.virtual_vod, true);

    // Attach Virtual VOD session on iOS -> should prefer native videoEl.src over hls.js and set playsInline
    ctx.state.compatibilitySessionId = "vod-sess-1";
    ctx.state.compatibilitySessionPath = item.path;
    ctx.state.compatibilityAudioStreamIndex = 1;
    ctx.state.compatibilitySessionBurnedInSubtitleStreamIndex = null;
    ctx.state.compatibilityVirtualVod = true;
    ctx.attachCompatibilityVideo(created.playlist_url, "ep01.mkv", "", 120, ctx.state.playbackSyncToken, { virtualVod: true });
    assert.equal(ctx.els.videoEl.playsInline, true);
    assert.equal(ctx.els.videoEl.src, created.playlist_url);
    assert.equal(ctx.state.hlsController, null);
    assert.equal(ctx.state.compatibilityStartSeconds, 0);

    // loadedmetadata seeks to initial non-zero startSeconds (120)
    ctx.els.videoEl.dispatchEvent({ type: "loadedmetadata" });
    assert.equal(ctx.els.videoEl.currentTime, 120);

    // Seeking to 720s (far beyond any buffered range) in Virtual VOD mode sets videoEl.currentTime directly (no session restart!)
    const probePayload = { duration_seconds: 1440, audio_streams: [{ index: 1 }], subtitle_streams: [] };
    const handled = ctx.trySeekCompatibilityInSession(item, probePayload, 720, "slider-seek", "direct");
    assert.equal(handled, true);
    assert.equal(ctx.els.videoEl.currentTime, 720);
  } finally {
    if (typeof ctx.clearCompatibilitySessionStatusPoll === "function") ctx.clearCompatibilitySessionStatusPoll();
    if (typeof ctx.clearCompatibilitySessionProgressReport === "function") ctx.clearCompatibilitySessionProgressReport();
    if (typeof ctx.clearCompatibilityStallWatchdog === "function") ctx.clearCompatibilityStallWatchdog();
    global.window = prevWin;
    global.fetch = prevFetch;
    if (prevNav) Object.defineProperty(global, "navigator", prevNav);
    else delete global.navigator;
  }
});

test("iOS native HLS sets preload=auto and autoplays on loadedmetadata when pendingAutoplay is true", async () => {
  const {initCompatibility} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility.js");
  const item = { path: "anime/ep02.avi", display_name: "ep02.avi" };
  const ctx = createCompatibilityCtx(item);
  const prevNav = Object.getOwnPropertyDescriptor(global, "navigator");
  const prevWin = global.window;
  let playRequestedCount = 0;
  ctx.state.pendingAutoplay = true;
  ctx.state.transportWantsPlay = true;
  ctx.els.videoEl.preload = "metadata";
  ctx.requestVideoPlay = () => { playRequestedCount += 1; };
  ctx.ensureSubtitlesAfterPlaybackReady = () => {};

  Object.defineProperty(global, "navigator", {
    configurable: true,
    value: {
      userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1",
      platform: "iPhone",
      maxTouchPoints: 5,
    },
  });
  global.window = {
    setTimeout,
    clearTimeout,
    matchMedia: () => ({ matches: true }),
    Hls: { isSupported: () => true },
  };
  try {
    initCompatibility(ctx);
    ctx.state.compatibilitySessionId = "vod-sess-ios-autoplay";
    ctx.state.compatibilitySessionPath = item.path;
    ctx.attachCompatibilityVideo(
      "/video/endpoints/session/file?id=vod-sess-ios-autoplay&name=stream.m3u8",
      "ep02.avi",
      "",
      0,
      ctx.state.playbackSyncToken,
      { virtualVod: true }
    );
    assert.equal(ctx.els.videoEl.preload, "auto", "Native HLS path must override preload='metadata' to 'auto'");
    ctx.els.videoEl.dispatchEvent({ type: "loadedmetadata" });
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(playRequestedCount, 1, "Native HLS path must trigger requestVideoPlay on loadedmetadata when pendingAutoplay is true");
  } finally {
    if (typeof ctx.clearCompatibilitySessionStatusPoll === "function") ctx.clearCompatibilitySessionStatusPoll();
    if (typeof ctx.clearCompatibilitySessionProgressReport === "function") ctx.clearCompatibilitySessionProgressReport();
    if (typeof ctx.clearCompatibilityStallWatchdog === "function") ctx.clearCompatibilityStallWatchdog();
    global.window = prevWin;
    if (prevNav) Object.defineProperty(global, "navigator", prevNav);
    else delete global.navigator;
  }
});

test("iPhone Safari fullscreen button falls back to videoEl.webkitEnterFullscreen when requestFullscreen is unavailable", async () => {
  const {initControls} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/controls.js");
  const videoEl = makeEl();
  let webkitEntered = 0;
  videoEl.webkitEnterFullscreen = () => { webkitEntered += 1; };
  const stageEl = makeEl();
  // Explicitly NO requestFullscreen on stageEl (iPhone Safari!)
  const fullscreenButton = makeEl();
  const prevDoc = global.document;
  const prevWin = global.window;
  global.document = {
    fullscreenElement: null,
    addEventListener() {},
    removeEventListener() {},
    body: { classList: makeEl().classList },
  };
  global.window = {
    setTimeout,
    clearTimeout,
    addEventListener() {},
    removeEventListener() {},
  };

  try {
    const ctx = {
      els: {
        videoEl,
        playbackStageEl: stageEl,
        playbackSurfaceEl: makeEl(),
        controlsOverlayEl: makeEl(),
        fullscreenButton,
        fullWindowButton: makeEl(),
        playToggleButton: makeEl(),
        muteToggleButton: makeEl(),
        volumeSliderEl: makeEl(),
        progressSliderEl: makeEl(),
        elapsedTimeEl: makeEl(),
        totalTimeEl: makeEl(),
      },
      pane: makeEl(),
      state: {
        paneActive: true,
        compatibilityAvailable: true,
        queue: [{ path: "anime/ep01.mkv" }],
        activeQueueIndex: 0,
        playbackMode: "compatibility",
        controlsOverlayVisible: true,
        fullWindowActive: false,
        preferredExpandedMode: "fullscreen",
        probeCache: { "anime/ep01.mkv": { duration_seconds: 1440 } },
      },
      activeQueueItem() { return this.state.queue[0]; },
      activeItemPath() { return "anime/ep01.mkv"; },
      activeItemTitle() { return "ep01.mkv"; },
      fullscreenHostElement() { return stageEl; },
      setControlButtonState() {},
      volumeIconForLevel() { return ""; },
      setStatus() {},
      readVideoSetting(_k, def) { return def; },
      writeVideoSetting() {},
      syncSubtitleDebugDisplay() {},
      updateSubtitleOverlayForCurrentTime() {},
    };
    initControls(ctx);
    ctx.syncTransportControls();
    assert.equal(fullscreenButton.disabled, false);

    await ctx.toggleVideoFullscreen();
    assert.equal(webkitEntered, 1);
  } finally {
    global.document = prevDoc;
    global.window = prevWin;
  }
});

test("compatibilityVirtualVodLoadedRange selects active encoded/buffered range around playhead instead of full seekable", async () => {
  const {compatibilityVirtualVodLoadedRange} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/compatibility-core.js");
  assert.equal(typeof compatibilityVirtualVodLoadedRange, "function");

  // Initial load: only 0..18s encoded out of 600s -> 0%..3%
  assert.deepEqual(compatibilityVirtualVodLoadedRange({
    durationSeconds: 600,
    focusSeconds: 2,
    encodedRanges: [{ start: 0, end: 18 }],
    bufferedRanges: [],
    encodedMediaStartSeconds: 0,
    encodedMediaEndSeconds: 18,
  }), {
    startSeconds: 0,
    endSeconds: 18,
    startPercent: 0,
    endPercent: 3,
  });

  // Disjoint encoded ranges after jumping to 300s -> picks [300, 330] (50%..55%)
  assert.deepEqual(compatibilityVirtualVodLoadedRange({
    durationSeconds: 600,
    focusSeconds: 305,
    encodedRanges: [{ start: 0, end: 90 }, { start: 300, end: 330 }],
    bufferedRanges: [{ start: 300, end: 312 }],
    encodedMediaStartSeconds: 300,
    encodedMediaEndSeconds: 330,
  }), {
    startSeconds: 300,
    endSeconds: 330,
    startPercent: 50,
    endPercent: 55,
  });

  // Jump back into previously cached [0, 90] range -> picks [0, 90] (0%..15%)
  assert.deepEqual(compatibilityVirtualVodLoadedRange({
    durationSeconds: 600,
    focusSeconds: 45,
    encodedRanges: [{ start: 0, end: 90 }, { start: 300, end: 330 }],
    bufferedRanges: [],
    encodedMediaStartSeconds: 300,
    encodedMediaEndSeconds: 330,
  }), {
    startSeconds: 0,
    endSeconds: 90,
    startPercent: 0,
    endPercent: 15,
  });

  // Native HLS demuxers (Chromium / iOS Safari) can report video.buffered = [0, duration]
  // immediately on a synthetic VOD playlist even when only 0..45s are encoded on disk.
  // Server encodedRanges must win instead of showing 100% loaded.
  assert.deepEqual(compatibilityVirtualVodLoadedRange({
    durationSeconds: 1443.094,
    focusSeconds: 2.8,
    encodedRanges: [{ start: 0, end: 45 }],
    bufferedRanges: [{ start: 0, end: 1443.094 }],
    encodedMediaStartSeconds: 0,
    encodedMediaEndSeconds: 45,
  }), {
    startSeconds: 0,
    endSeconds: 45,
    startPercent: 0,
    endPercent: Math.round((45 / 1443.094) * 100 * 1e6) / 1e6,
  });

  // Even before server encodedRanges arrive, ignore a bogus full-VOD buffered range [0, duration].
  assert.deepEqual(compatibilityVirtualVodLoadedRange({
    durationSeconds: 1443.094,
    focusSeconds: 0,
    encodedRanges: [],
    bufferedRanges: [{ start: 0, end: 1443.094 }],
    encodedMediaStartSeconds: 0,
    encodedMediaEndSeconds: 0,
  }), {
    startSeconds: 0,
    endSeconds: 0,
    startPercent: 0,
    endPercent: 0,
  });
});

test("setControlIcon skips redundant src assignments so playback timeupdate does not flood icon requests", async () => {
  const {initShared} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/shared.js");
  const ctx = { els: {}, state: {} };
  initShared(ctx);
  let srcWrites = 0;
  let currentSrc = "/assets/icons/material-icon-theme/video-pause.svg";
  const iconEl = {
    getAttribute(name) { return name === "src" ? currentSrc : ""; },
    get src() { return currentSrc; },
    set src(val) { srcWrites += 1; currentSrc = String(val); },
  };
  const buttonEl = {
    title: "Pause",
    getAttribute(name) { return name === "aria-label" ? "Pause" : ""; },
    setAttribute() {},
    querySelector(sel) { return sel === ".video-control-icon" ? iconEl : null; },
  };
  ctx.setControlButtonState(buttonEl, "Pause", "/assets/icons/material-icon-theme/video-pause.svg");
  assert.equal(srcWrites, 0);
  ctx.setControlButtonState(buttonEl, "Play", "/assets/icons/material-icon-theme/video-play.svg");
  assert.equal(srcWrites, 1);
  assert.equal(currentSrc, "/assets/icons/material-icon-theme/video-play.svg");
  ctx.setControlButtonState(buttonEl, "Play", "/assets/icons/material-icon-theme/video-play.svg");
  assert.equal(srcWrites, 1);
});

test("applySubtitlesForSeek dismisses Waiting for subtitles overlay and resumes playback after Virtual VOD in-session scrub to uncached subtitle window", async () => {
  const {initSubtitles} = await importModuleFromWorkspace("dropbox_browser/assets/js/video/subtitles.js");
  const item = { path: "anime/conan.mkv", display_name: "conan.mkv" };
  const probePayload = {
    duration_seconds: 1483,
    audio_streams: [{ index: 1, codec_name: "aac" }],
    subtitle_streams: [{ index: 2, codec_name: "ass", webvtt_compatible: true, language: "eng", title: "English" }],
    default_subtitle_stream_index: 2,
  };
  const prevDoc = global.document;
  const prevWin = global.window;
  const prevFetch = global.fetch;
  const prevURL = global.URL;

  const createdTracks = [];
  global.document = {
    createElement(tag) {
      const el = makeEl();
      el.tagName = String(tag || "").toUpperCase();
      el.isConnected = true;
      el.readyState = 2;
      el.track = { kind: "subtitles", mode: "disabled", cues: [], activeCues: [], addEventListener() {}, removeEventListener() {} };
      createdTracks.push(el);
      return el;
    },
  };
  global.window = { setTimeout, clearTimeout };
  global.URL = { createObjectURL: () => "blob:mock-vtt", revokeObjectURL() {} };
  let windowFetches = 0;
  global.fetch = async (url) => {
    if (String(url).includes("/video/endpoints/subtitles/window")) {
      windowFetches += 1;
      return {
        ok: true,
        status: 200,
        headers: { get: () => "application/json" },
        async json() {
          return {
            status: "ok",
            track: 2,
            window_start_seconds: 690.3,
            window_end_seconds: 990.3,
            coverage_complete: false,
            loaded_ranges: [{ start_seconds: 690.3, end_seconds: 990.3 }],
            gap_action: "pause-until-ready",
            window_status: "seek",
            vtt: "WEBVTT\n\n11:45.000 --> 11:47.000\nDetective Conan line\n",
          };
        },
      };
    }
    return { ok: true, status: 200, headers: { get: () => "application/json" }, async json() { return { status: "ok" }; } };
  };

  try {
    let overlayVisible = false;
    let overlayTitle = "";
    let showCount = 0;
    let playRequests = 0;
    const ctx = createCompatibilityCtx(item);
    ctx.appliedSubtitleStyleOptions = () => ({
      forceBurnIn: false,
      strokeEnabled: true,
      shadowEnabled: true,
      backgroundEnabled: false,
      fontSizePx: 28,
      offsetPx: 0,
    });
    ctx.state.probeCache[item.path] = probePayload;
    ctx.state.compatibilityVirtualVod = true;
    ctx.state.compatibilityPlaybackRevealed = true;
    ctx.state.compatibilityStartSeconds = 0;
    ctx.state.transportWantsPlay = true;
    ctx.els.videoEl.paused = true; // e.g. iOS paused during seek stall before subtitles finish
    ctx.els.videoEl.currentTime = 705.3;
    ctx.els.subtitleOverlayEl = makeEl();
    ctx.els.subtitleTrackSelectEl = Object.assign(makeEl(), { value: "2" });
    ctx.els.videoEl.textTracks = [];
    ctx.els.videoEl.appendChild = (tr) => { ctx.els.videoEl.textTracks.push(tr.track); };
    ctx.activeItemPath = () => item.path;
    ctx.selectedSubtitleStreamIndex = () => 2;
    ctx.currentGlobalPlaybackSeconds = () => 705.3;
    ctx.subtitleTrackLabel = () => "English";
    ctx.subtitleTrackLayoutKey = () => "default";
    ctx.subtitleTrackPreferenceDescriptor = () => ({ mode: "stream", index: 2 });
    ctx.setStoredSubtitleTrackPreference = () => {};
    ctx.syncTrackSummaryDisplay = () => {};
    ctx.applySubtitleStyleToOverlay = () => {};
    ctx.reportSubtitleSyncDiagnostic = (d) => {
      if (d && d.level === "error") throw new Error(d.error_message || d.message || "subtitle error");
    };
    ctx.setPlaybackSummary = () => {};
    ctx.clearSubtitleFailureState = () => {};
    ctx.showCompatibilitySubtitleWaitStage = () => {
      showCount += 1;
      ctx.state.compatibilitySubtitleWaitStageActive = true;
      overlayVisible = true;
      overlayTitle = "Waiting for subtitles";
    };
    ctx.hideLoadingOverlay = () => {
      ctx.state.compatibilitySubtitleWaitStageActive = false;
      overlayVisible = false;
      overlayTitle = "";
    };
    ctx.requestVideoPlay = () => {
      playRequests += 1;
      ctx.els.videoEl.paused = false;
    };
    ctx.playbackShouldBeRunning = () => true;

    initSubtitles(ctx);

    await ctx.applySubtitlesForSeek(item, probePayload, 0, {
      playbackSyncToken: ctx.state.playbackSyncToken,
      reloadReason: "scrub",
      coverageTargetSeconds: 705.3,
    });

    assert.equal(showCount, 1);
    assert.equal(windowFetches, 1);
    assert.equal(overlayVisible, false, `Expected overlay hidden after subtitle mount, got title=${overlayTitle}`);
    assert.equal(ctx.state.compatibilitySubtitleWaitStageActive, false);
    assert.equal(playRequests, 1);
  } finally {
    global.document = prevDoc;
    global.window = prevWin;
    global.fetch = prevFetch;
    global.URL = prevURL;
  }
});
