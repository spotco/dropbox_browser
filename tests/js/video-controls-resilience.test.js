"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const CONTROLS_PATH = path.resolve(__dirname, "..", "..", "dropbox_browser/assets/js/video/controls.js");

function makeClassList() {
  const classes = new Set();
  return {
    add(...names) { names.forEach((n) => classes.add(n)); },
    remove(...names) { names.forEach((n) => classes.delete(n)); },
    toggle(name, force) {
      if (force === undefined) {
        if (classes.has(name)) { classes.delete(name); return false; }
        classes.add(name); return true;
      }
      if (force) { classes.add(name); return true; }
      classes.delete(name); return false;
    },
    contains(name) { return classes.has(name); },
  };
}

function makeEl(id = "") {
  const attrs = new Map();
  const listeners = new Map();
  const styleProps = new Map();
  return {
    id,
    hidden: false,
    disabled: false,
    value: "0",
    min: "0",
    max: "100",
    title: "",
    textContent: "",
    classList: makeClassList(),
    style: {
      setProperty(k, v) { styleProps.set(k, v); },
      removeProperty(k) { styleProps.delete(k); },
      getPropertyValue(k) { return styleProps.get(k) || ""; },
      get gridTemplateColumns() { return styleProps.get("grid-template-columns") || ""; },
      set gridTemplateColumns(v) { styleProps.set("grid-template-columns", v); },
      get gridTemplateRows() { return styleProps.get("grid-template-rows") || ""; },
      set gridTemplateRows(v) { styleProps.set("grid-template-rows", v); },
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    removeAttribute(k) { attrs.delete(k); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, event = {}) {
      const ev = Object.assign({
        type,
        stopPropagation() {},
        preventDefault() {},
        target: null,
      }, event);
      (listeners.get(type) || []).forEach((fn) => fn(ev));
    },
    querySelector() { return null; },
    contains(other) { return other === this; },
  };
}

async function createControlsHarness(overrides = {}) {
  const { initControls } = await import(pathToFileURL(CONTROLS_PATH).href);
  const timers = new Map();
  let nextTimerId = 1;
  const docListeners = new Map();
  const logPanelCalls = [];
  let logPanelFullWindow = false;

  const stageEl = makeEl("video-playback-stage");
  const videoEl = Object.assign(makeEl("video-player-media"), {
    hidden: true,
    paused: true,
    ended: false,
    muted: false,
    volume: 1,
    duration: NaN,
    currentTime: 0,
    readyState: 0,
    playCalls: 0,
    pauseCalls: 0,
    play() {
      this.playCalls += 1;
      this.paused = false;
      return Promise.resolve();
    },
    pause() {
      this.pauseCalls += 1;
      this.paused = true;
    },
  });
  stageEl.contains = (other) => other === stageEl || other === videoEl;

  let fullscreenRequests = 0;
  let fullscreenExits = 0;
  const doc = {
    fullscreenElement: null,
    webkitFullscreenElement: null,
    body: { classList: makeClassList() },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    removeEventListener() {},
    dispatch(type, event = {}) {
      (docListeners.get(type) || []).forEach((fn) => fn(event));
    },
    exitFullscreen() {
      fullscreenExits += 1;
      if (overrides.hangExitFullscreen) {
        return new Promise(() => {});
      }
      doc.fullscreenElement = null;
      return Promise.resolve();
    },
  };
  stageEl.requestFullscreen = () => {
    fullscreenRequests += 1;
    doc.fullscreenElement = stageEl;
    return Promise.resolve();
  };

  const win = {
    setTimeout(fn, delay) {
      const id = nextTimerId++;
      timers.set(id, { fn, delay });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    addEventListener() {},
    removeEventListener() {},
    DropboxBrowserLogPanel: {
      isFullWindowActive() { return logPanelFullWindow; },
      enterFullWindow(opts) {
        logPanelFullWindow = true;
        logPanelCalls.push(["enter", opts]);
      },
      exitFullWindow(opts) {
        logPanelFullWindow = false;
        logPanelCalls.push(["exit", opts]);
      },
    },
  };

  const prevDoc = global.document;
  const prevWin = global.window;
  global.document = doc;
  global.window = win;

  const syncForActiveItemCalls = [];
  const loadPlaybackStatusCalls = [];
  const restoreLayoutCalls = [];
  const playPlaylistCalls = [];
  const statusMessages = [];

  const controlsOverlayEl = makeEl("video-controls-overlay");
  const playbackSurfaceEl = makeEl("video-playback-surface");
  const playerShell = makeEl("video-player-shell");
  const pane = makeEl("video-player-pane");

  const ctx = {
    pane,
    els: {
      videoEl,
      playbackStageEl: stageEl,
      playbackSurfaceEl,
      controlsOverlayEl,
      playerShell,
      playToggleButton: makeEl("video-play-toggle"),
      muteToggleButton: makeEl("video-mute-toggle"),
      volumeSliderEl: makeEl("video-volume-slider"),
      fullscreenButton: makeEl("video-fullscreen-toggle"),
      fullWindowButton: makeEl("video-full-window-toggle"),
      loopButton: makeEl("video-loop-toggle"),
      previousButton: makeEl("video-previous"),
      nextButton: makeEl("video-next"),
      back15Button: makeEl("video-back-15"),
      forward15Button: makeEl("video-forward-15"),
      progressSliderEl: makeEl("video-progress-slider"),
      elapsedTimeEl: makeEl("video-elapsed-time"),
      totalTimeEl: makeEl("video-total-time"),
    },
    state: Object.assign({
      paneActive: true,
      compatibilityAvailable: false,
      queue: [],
      playlist: [],
      activeQueueIndex: -1,
      selectedQueueIndex: -1,
      currentPlaylistIndex: -1,
      playbackMode: "none",
      transportWantsPlay: false,
      pendingAutoplay: false,
      loadingOverlayVisible: false,
      seekRestartInProgress: false,
      controlsOverlayVisible: false,
      controlsPointerInside: false,
      controlsIdleTimer: 0,
      controlsScrubReveal: false,
      lastControlsRevealPointerKey: "",
      fullWindowActive: false,
      bottomPanelFullWindowOwned: false,
      preferredExpandedMode: "fullscreen",
      loopQueue: false,
      shuffleEnabled: false,
      shuffleSequence: [],
      shuffleCursor: -1,
      probeCache: Object.create(null),
      compatibilityStartSeconds: 0,
      playbackSyncToken: 1,
      requestedSeekSeconds: null,
      pendingProgressPercent: null,
      progressSliderActive: false,
    }, overrides.state || {}),
    activeQueueItem() {
      const idx = this.state.activeQueueIndex;
      return idx >= 0 && idx < this.state.queue.length ? this.state.queue[idx] : null;
    },
    activeItemPath() {
      const active = this.activeQueueItem();
      return active ? active.path || "" : "";
    },
    activeItemTitle(item) {
      return item ? item.display_name || item.path : "Selected video";
    },
    fullscreenHostElement() { return stageEl; },
    setControlButtonState(button, label) {
      if (!button) return;
      button.setAttribute("aria-label", label);
      button.title = label;
    },
    volumeIconForLevel() { return "vol.svg"; },
    setStatus(msg) { statusMessages.push(msg); },
    readVideoSetting(_k, def) { return def; },
    writeVideoSetting() {},
    resetProcessedProgressTrack() {},
    syncProcessedProgressTrack() {},
    formatNativePlaybackTime(s) { return String(Math.floor(Number(s) || 0)); },
    currentGlobalPlaybackSeconds() { return this.state.compatibilityStartSeconds + Number(videoEl.currentTime || 0); },
    reportPlaybackTiming() {},
    reportCompatibilitySeekTiming() {},
    resetCompatibilityRecoveryState() {},
    hideLoadingOverlay() { this.state.loadingOverlayVisible = false; },
    syncSubtitlesForCurrentPlaybackTime() {},
    syncSubtitleOverlayDisplay() {},
    syncSubtitleDebugDisplay() {},
    renderQueue() {},
    restartCompatibilityAt() { return Promise.resolve(); },
    loadPlaybackStatus() {
      loadPlaybackStatusCalls.push(true);
      return Promise.resolve();
    },
    playbackApi: {
      syncForActiveItem(opts) {
        syncForActiveItemCalls.push(opts || {});
        return Promise.resolve();
      },
      playPlaylistIndex(idx) {
        playPlaylistCalls.push(idx);
      },
    },
    layoutApi: {
      restoreMusicPanePercents() {
        restoreLayoutCalls.push("restore");
      },
    },
  };

  initControls(ctx);

  return {
    ctx,
    doc,
    win,
    timers,
    videoEl,
    stageEl,
    playbackSurfaceEl,
    controlsOverlayEl,
    playerShell,
    pane,
    syncForActiveItemCalls,
    loadPlaybackStatusCalls,
    restoreLayoutCalls,
    playPlaylistCalls,
    logPanelCalls,
    statusMessages,
    get fullscreenRequests() { return fullscreenRequests; },
    get fullscreenExits() { return fullscreenExits; },
    flushTimers() {
      const snapshot = Array.from(timers.entries());
      timers.clear();
      for (const [, entry] of snapshot) entry.fn();
    },
    restoreGlobals() {
      global.document = prevDoc;
      global.window = prevWin;
    },
  };
}

test("layout and audio buttons stay visible and functional in placeholder state (no video loaded)", async () => {
  const h = await createControlsHarness();
  try {
    h.ctx.resetPlaybackProgress();
    assert.equal(h.controlsOverlayEl.hidden, false);
    assert.equal(h.ctx.els.fullWindowButton.disabled, false);
    assert.equal(h.ctx.els.fullscreenButton.disabled, false);
    assert.equal(h.ctx.els.muteToggleButton.disabled, false);
    assert.equal(h.ctx.els.volumeSliderEl.disabled, false);

    // Full window toggle works even with no active video
    await h.ctx.toggleFullWindowMode();
    assert.equal(h.ctx.state.fullWindowActive, true);
    assert.equal(h.pane.classList.contains("video-full-window"), true);
    assert.equal(h.ctx.els.fullWindowButton.getAttribute("aria-pressed"), "true");

    // Native fullscreen toggle works and leaves full-window mutually exclusive
    await h.ctx.toggleVideoFullscreen();
    assert.equal(h.ctx.state.fullWindowActive, false);
    assert.equal(h.doc.fullscreenElement, h.stageEl);
    assert.equal(h.ctx.els.fullscreenButton.getAttribute("aria-label"), "Exit fullscreen");

    // Mute works even with no active video
    h.ctx.toggleVideoMute();
    assert.equal(h.videoEl.muted, true);
  } finally {
    h.restoreGlobals();
  }
});

test("play/pause works during initial load/probe when videoEl is hidden and controls do not auto-hide", async () => {
  const h = await createControlsHarness({
    state: {
      compatibilityAvailable: true,
      queue: [{ path: "anime/ep01.mkv" }, { path: "anime/ep02.mkv" }],
      activeQueueIndex: 0,
      playbackMode: "none",
      loadingOverlayVisible: true,
      transportWantsPlay: true,
      pendingAutoplay: true,
    },
  });
  try {
    h.videoEl.hidden = true;
    h.ctx.syncTransportControls();
    assert.equal(h.controlsOverlayEl.hidden, false);
    assert.equal(h.ctx.els.playToggleButton.disabled, false);
    assert.equal(h.ctx.els.playToggleButton.getAttribute("aria-label"), "Pause");
    assert.equal(h.ctx.els.fullWindowButton.disabled, false);
    assert.equal(h.ctx.els.fullscreenButton.disabled, false);
    assert.equal(h.ctx.els.nextButton.disabled, false);

    // Clicking Pause during probe/load toggles transport intent even with videoEl.hidden === true
    h.ctx.els.playToggleButton.dispatch("click");
    assert.equal(h.ctx.state.transportWantsPlay, false);
    assert.equal(h.ctx.state.pendingAutoplay, false);
    assert.equal(h.ctx.els.playToggleButton.getAttribute("aria-label"), "Play");

    // Moving mouse & firing timers during loading must NEVER hide controls
    h.playbackSurfaceEl.dispatch("mousemove", { clientX: 100, clientY: 100, movementX: 5, movementY: 5 });
    h.flushTimers();
    assert.equal(h.controlsOverlayEl.hidden, false);

    // Mouseleave during loading must NEVER hide controls
    h.playbackSurfaceEl.dispatch("mouseleave");
    assert.equal(h.controlsOverlayEl.hidden, false);
  } finally {
    h.restoreGlobals();
  }
});

test("resetPlaybackProgress and emptied during load transition preserve active full-window/fullscreen state and buttons", async () => {
  const h = await createControlsHarness({
    state: {
      compatibilityAvailable: true,
      queue: [{ path: "anime/ep01.mkv" }, { path: "anime/ep02.mkv" }],
      activeQueueIndex: 1,
      playbackMode: "compatibility",
      transportWantsPlay: true,
      loadingOverlayVisible: false,
    },
  });
  try {
    h.videoEl.hidden = false;
    await h.ctx.toggleFullWindowMode();
    assert.equal(h.ctx.state.fullWindowActive, true);
    assert.equal(h.ctx.els.fullWindowButton.classList.contains("is-active"), true);

    // Simulate item-switch / attachCompatibilityVideo reset (video hidden, loading false, emptied fires)
    h.videoEl.hidden = true;
    h.ctx.state.loadingOverlayVisible = false;
    h.videoEl.dispatch("emptied");

    assert.equal(h.controlsOverlayEl.hidden, false);
    assert.equal(h.ctx.els.fullWindowButton.disabled, false);
    assert.equal(h.ctx.els.fullWindowButton.classList.contains("is-active"), true);
    assert.equal(h.ctx.els.fullWindowButton.getAttribute("aria-pressed"), "true");
    assert.equal(h.ctx.els.fullWindowButton.getAttribute("aria-label"), "Exit full window");
    assert.equal(h.ctx.els.fullscreenButton.disabled, false);
    assert.equal(h.ctx.els.previousButton.disabled, false);
    assert.equal(h.ctx.els.playToggleButton.disabled, false);
  } finally {
    h.restoreGlobals();
  }
});

test("session missing/expired in full-window never traps user; full-window exit, fullscreen, dblclick, next, and play recovery all work", async () => {
  const h = await createControlsHarness({
    state: {
      compatibilityAvailable: true,
      queue: [{ path: "anime/ep01.mkv" }, { path: "anime/ep02.mkv" }],
      activeQueueIndex: 0,
      playbackMode: "compatibility",
      transportWantsPlay: true,
    },
  });
  try {
    h.videoEl.hidden = false;
    await h.ctx.toggleFullWindowMode();
    assert.equal(h.ctx.state.fullWindowActive, true);

    // Simulate handleMissingCompatibilitySession -> failCompatibilityPlayback
    h.videoEl.hidden = true;
    h.ctx.state.loadingOverlayVisible = false;
    h.ctx.state.transportWantsPlay = false;
    h.ctx.state.pendingAutoplay = false;
    h.ctx.resetPlaybackProgress();

    // Controls MUST remain visible and enabled
    assert.equal(h.controlsOverlayEl.hidden, false);
    assert.equal(h.ctx.els.fullWindowButton.disabled, false);
    assert.equal(h.ctx.els.fullscreenButton.disabled, false);
    assert.equal(h.ctx.els.playToggleButton.disabled, false);
    assert.equal(h.ctx.els.nextButton.disabled, false);

    // Clicking Play recovers playback via syncForActiveItem
    h.ctx.els.playToggleButton.dispatch("click");
    assert.equal(h.syncForActiveItemCalls.length, 1);
    assert.equal(h.ctx.state.transportWantsPlay, true);

    // Clicking Full Window exits full-window cleanly
    await h.ctx.toggleFullWindowMode();
    assert.equal(h.ctx.state.fullWindowActive, false);
    assert.equal(h.pane.classList.contains("video-full-window"), false);

    // Double-click on surface still enters & exits even while videoEl is hidden
    h.ctx.state.preferredExpandedMode = "full-window";
    h.playbackSurfaceEl.dispatch("dblclick", { target: h.playbackSurfaceEl });
    await Promise.resolve();
    assert.equal(h.ctx.state.fullWindowActive, true);
    h.playbackSurfaceEl.dispatch("dblclick", { target: h.playbackSurfaceEl });
    await Promise.resolve();
    assert.equal(h.ctx.state.fullWindowActive, false);
  } finally {
    h.restoreGlobals();
  }
});

test("hovering controls bar during steady playback keeps controls visible; leaving resumes auto-hide", async () => {
  const h = await createControlsHarness({
    state: {
      compatibilityAvailable: true,
      queue: [{ path: "anime/ep01.mkv" }],
      activeQueueIndex: 0,
      playbackMode: "compatibility",
      transportWantsPlay: true,
      loadingOverlayVisible: false,
      seekRestartInProgress: false,
    },
  });
  try {
    h.videoEl.hidden = false;
    h.videoEl.paused = false;
    h.ctx.syncTransportControls();

    // Hovering over the controls overlay keeps it visible even when timers fire
    h.controlsOverlayEl.dispatch("pointerenter");
    h.controlsOverlayEl.dispatch("mousemove", { clientX: 50, clientY: 500, movementX: 2, movementY: 2 });
    h.flushTimers();
    assert.equal(h.controlsOverlayEl.hidden, false);

    // Leaving controls overlay resumes idle auto-hide during active playback
    h.controlsOverlayEl.dispatch("pointerleave");
    h.flushTimers();
    assert.equal(h.controlsOverlayEl.hidden, true);
  } finally {
    h.restoreGlobals();
  }
});

test("full-window clears both grid-template-columns and grid-template-rows and restores via restoreMusicPanePercents", async () => {
  const h = await createControlsHarness({ hangExitFullscreen: true });
  try {
    h.playerShell.style.gridTemplateColumns = "280px 8px 280px";
    h.playerShell.style.gridTemplateRows = "135px 8px 135px";
    h.doc.fullscreenElement = h.stageEl;

    // Entering full-window while exitFullscreen hangs still activates full-window immediately!
    const enterPromise = h.ctx.toggleFullWindowMode();
    assert.equal(h.ctx.state.fullWindowActive, true);
    assert.equal(h.playerShell.style.gridTemplateColumns, "");
    assert.equal(h.playerShell.style.gridTemplateRows, "");
    h.flushTimers();
    await enterPromise;

    // Bottom panel exit updates fullWindowButton state immediately
    h.doc.dispatch("bottom-panel-full-window-changed", { detail: { active: false } });
    assert.equal(h.ctx.state.fullWindowActive, false);
    assert.equal(h.ctx.els.fullWindowButton.getAttribute("aria-pressed"), "false");
    assert.equal(h.ctx.els.fullWindowButton.classList.contains("is-active"), false);
    assert.deepEqual(h.restoreLayoutCalls, ["restore"]);
  } finally {
    h.restoreGlobals();
  }
});

test("shuffle mode keeps next/previous buttons enabled based on shuffle cursor even at linear queue boundaries", async () => {
  const h = await createControlsHarness({
    state: {
      compatibilityAvailable: true,
      queue: [{ path: "a.mkv" }, { path: "b.mkv" }, { path: "c.mkv" }],
      activeQueueIndex: 2, // Last linear index, but middle of shuffle!
      shuffleEnabled: true,
      shuffleSequence: [1, 2, 0],
      shuffleCursor: 1,
      loopQueue: false,
    },
  });
  try {
    h.ctx.syncTransportControls();
    assert.equal(h.ctx.els.nextButton.disabled, false);
    assert.equal(h.ctx.els.previousButton.disabled, false);
  } finally {
    h.restoreGlobals();
  }
});

test("superseded video.play() rejection does not clobber pause status or a newer play request", async () => {
  const h = await createControlsHarness({
    state: {
      compatibilityAvailable: true,
      queue: [{ path: "a.mkv" }],
      activeQueueIndex: 0,
      playbackMode: "compatibility",
      transportWantsPlay: false,
    },
  });
  try {
    h.videoEl.hidden = false;
    h.videoEl.paused = true;
    let rejectFirstPlay = null;
    let callCount = 0;
    h.videoEl.play = () => {
      callCount += 1;
      if (callCount === 1) {
        return new Promise((_resolve, reject) => {
          rejectFirstPlay = reject;
        });
      }
      h.videoEl.paused = false;
      return Promise.resolve();
    };

    // Start play -> pause -> resume before first play() promise rejects with AbortError
    h.ctx.els.playToggleButton.dispatch("click");
    assert.equal(h.ctx.state.transportWantsPlay, true);
    h.ctx.els.playToggleButton.dispatch("click");
    assert.equal(h.ctx.state.transportWantsPlay, false);
    h.ctx.els.playToggleButton.dispatch("click");
    assert.equal(h.ctx.state.transportWantsPlay, true);

    rejectFirstPlay(new Error("AbortError"));
    await Promise.resolve();
    await Promise.resolve();

    assert.equal(h.ctx.state.transportWantsPlay, true);
    assert.equal(h.ctx.els.playToggleButton.getAttribute("aria-label"), "Pause");
  } finally {
    h.restoreGlobals();
  }
});
