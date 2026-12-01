const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

const MODULE_PATH = path.resolve(__dirname, "..", "..", "dropbox_browser/assets/js/media-library/audio-session.js");
const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");

let audioSessionModule = null;

async function loadModule() {
  if (!audioSessionModule) audioSessionModule = await import(pathToFileURL(MODULE_PATH).href);
  return audioSessionModule;
}

function installNavigator(value) {
  Object.defineProperty(globalThis, "navigator", {value, configurable: true, writable: true});
}

function createSession(options = {}) {
  const listeners = new Set();
  const session = {
    typeSets: [],
    listenerCount: 0,
    _type: options.type === undefined ? "auto" : options.type,
    _state: options.state === undefined ? "inactive" : options.state,
    get type() {
      if (options.throwOnGetType) throw new TypeError("type getter failed");
      return this._type;
    },
    set type(value) {
      if (options.throwOnSetType) throw new TypeError("type setter failed");
      this.typeSets.push(value);
      this._type = value;
    },
    get state() {
      if (options.throwOnState) throw new TypeError("state getter failed");
      if (options.omitState) return undefined;
      return this._state;
    },
    addEventListener(name, handler) {
      if (options.throwOnListen) throw new TypeError("addEventListener failed");
      if (name !== "statechange") return;
      listeners.add(handler);
      this.listenerCount += 1;
    },
    removeEventListener(name, handler) {
      if (name === "statechange") listeners.delete(handler);
    },
    setState(state) {
      this._state = state;
    },
    dispatch() {
      Array.from(listeners).forEach((handler) => handler());
    },
  };
  if (options.omitAddEventListener) delete session.addEventListener;
  return session;
}

function target(overrides = {}) {
  const calls = [];
  const api = {
    wants: true,
    playing: false,
    generationValue: 1,
    wantsPlayback() {
      return api.wants;
    },
    isPlaying() {
      return api.playing;
    },
    generation() {
      return api.generationValue;
    },
    play() {
      calls.push("play");
    },
  };
  Object.assign(api, overrides);
  return {api, calls};
}

async function setup(sessionOptions) {
  const mod = await loadModule();
  mod.resetAudioSessionForTests();
  const session = sessionOptions === null ? null : createSession(sessionOptions || {});
  installNavigator(session ? {audioSession: session} : {});
  let owner = "music";
  mod.configureAudioSession({
    getOwner() {
      return owner;
    },
  });
  return {
    mod,
    session,
    setOwner(kind) {
      owner = kind;
    },
  };
}

test.after(() => {
  if (originalNavigator) Object.defineProperty(globalThis, "navigator", originalNavigator);
  else delete globalThis.navigator;
});

test("a missing audio session leaves playback untouched", async () => {
  const {mod} = await setup(null);
  const music = target();
  assert.doesNotThrow(() => {
    mod.registerAudioSessionTarget("music", music.api);
    mod.ensurePlaybackAudioSession();
  });
  assert.equal(music.calls.length, 0);

  installNavigator(undefined);
  mod.resetAudioSessionForTests();
  assert.doesNotThrow(() => mod.ensurePlaybackAudioSession());
});

test("a throwing audioSession getter is ignored", async () => {
  const mod = await loadModule();
  mod.resetAudioSessionForTests();
  const navigatorValue = {};
  Object.defineProperty(navigatorValue, "audioSession", {
    configurable: true,
    get() {
      throw new TypeError("audioSession failed");
    },
  });
  installNavigator(navigatorValue);
  assert.doesNotThrow(() => mod.ensurePlaybackAudioSession());
  assert.doesNotThrow(() => mod.registerAudioSessionTarget("music", target().api));
});

test("a throwing type setter is attempted once and does not block the caller", async () => {
  const {mod, session} = await setup({throwOnSetType: true});
  assert.equal(mod.ensurePlaybackAudioSession(), false);
  assert.equal(mod.ensurePlaybackAudioSession(), false);
  assert.equal(session.typeSets.length, 0);
  assert.equal(session._type, "auto");
});

test("a partial session with no state and no listener still sets playback", async () => {
  const {mod, session} = await setup({omitState: true, omitAddEventListener: true});
  assert.equal(mod.ensurePlaybackAudioSession(), true);
  assert.equal(session._type, "playback");
  assert.equal(session.typeSets.length, 1);
  session.dispatch = undefined;
  assert.doesNotThrow(() => mod.ensurePlaybackAudioSession());
  assert.equal(session.typeSets.length, 1);
});

test("a throwing state getter or addEventListener still keeps the playback type", async () => {
  const throwingState = await setup({throwOnState: true});
  assert.equal(throwingState.mod.ensurePlaybackAudioSession(), true);
  assert.equal(throwingState.session._type, "playback");
  assert.equal(throwingState.session.listenerCount, 0);

  const throwingListen = await setup({throwOnListen: true});
  assert.equal(throwingListen.mod.ensurePlaybackAudioSession(), true);
  assert.equal(throwingListen.session._type, "playback");
  assert.equal(throwingListen.session.listenerCount, 0);
});

test("an unreadable type is not written", async () => {
  const {mod, session} = await setup({throwOnGetType: true});
  assert.equal(mod.ensurePlaybackAudioSession(), false);
  assert.equal(session.typeSets.length, 0);
});

test("playback type is set once when a player registers", async () => {
  const {mod, session} = await setup();
  const music = target();
  mod.registerAudioSessionTarget("music", music.api);
  assert.deepEqual(session.typeSets, ["playback"]);
  assert.equal(session._type, "playback");
  mod.ensurePlaybackAudioSession();
  mod.registerAudioSessionTarget("video", target().api);
  assert.deepEqual(session.typeSets, ["playback"]);
  assert.equal(session.listenerCount, 1);
});

test("an already-playback session is left alone and still listens", async () => {
  const {mod, session} = await setup({type: "playback", state: "active"});
  mod.registerAudioSessionTarget("music", target().api);
  assert.equal(session.typeSets.length, 0);
  assert.equal(session.listenerCount, 1);
});

test("interrupted to active resumes the owner once when it still wants playback", async () => {
  const {mod, session} = await setup({state: "active"});
  const music = target();
  mod.registerAudioSessionTarget("music", music.api);
  session.setState("interrupted");
  session.dispatch();
  music.api.playing = false;
  session.setState("active");
  session.dispatch();
  session.dispatch();
  assert.deepEqual(music.calls, ["play"]);
});

test("an already-playing owner is not told to play again", async () => {
  const {mod, session} = await setup({state: "active"});
  const music = target();
  music.api.playing = true;
  mod.registerAudioSessionTarget("music", music.api);
  session.setState("interrupted");
  session.dispatch();
  session.setState("active");
  session.dispatch();
  assert.deepEqual(music.calls, []);
});

test("inactive to active is a normal start and does not resume", async () => {
  const {mod, session} = await setup({state: "inactive"});
  const music = target();
  mod.registerAudioSessionTarget("music", music.api);
  session.setState("active");
  session.dispatch();
  assert.deepEqual(music.calls, []);
});

test("an explicit pause is not resumed", async () => {
  const {mod, session} = await setup({state: "active"});
  const music = target();
  mod.registerAudioSessionTarget("music", music.api);
  session.setState("interrupted");
  session.dispatch();
  music.api.wants = false;
  music.api.playing = false;
  session.setState("active");
  session.dispatch();
  assert.deepEqual(music.calls, []);
});

test("a stopped item is not resumed", async () => {
  const {mod, session} = await setup({state: "active"});
  const music = target();
  mod.registerAudioSessionTarget("music", music.api);
  session.setState("interrupted");
  session.dispatch();
  music.api.wants = false;
  music.api.generationValue = 2;
  session.setState("active");
  session.dispatch();
  assert.deepEqual(music.calls, []);
});

test("a replaced item is not resumed by the interruption handler", async () => {
  const {mod, session} = await setup({state: "active"});
  const music = target();
  mod.registerAudioSessionTarget("music", music.api);
  session.setState("interrupted");
  session.dispatch();
  music.api.generationValue = 2;
  music.api.playing = false;
  session.setState("active");
  session.dispatch();
  assert.deepEqual(music.calls, []);
});

test("an ownership change does not start the incoming player", async () => {
  const {mod, session, setOwner} = await setup({state: "active"});
  const music = target();
  const video = target();
  video.api.generationValue = "video-a";
  mod.registerAudioSessionTarget("music", music.api);
  mod.registerAudioSessionTarget("video", video.api);
  session.setState("interrupted");
  session.dispatch();
  setOwner("video");
  music.api.playing = false;
  video.api.wants = true;
  video.api.playing = false;
  session.setState("active");
  session.dispatch();
  assert.deepEqual(music.calls, []);
  assert.deepEqual(video.calls, []);
});

test("leaving the interrupted owner and coming back does not resume", async () => {
  const {mod, session, setOwner} = await setup({state: "active"});
  const music = target();
  mod.registerAudioSessionTarget("music", music.api);
  session.setState("interrupted");
  session.dispatch();
  mod.noteAudioSessionOwner("video");
  setOwner("video");
  mod.noteAudioSessionOwner("music");
  setOwner("music");
  music.api.playing = false;
  session.setState("active");
  session.dispatch();
  assert.deepEqual(music.calls, []);
});

test("a media-session handoff invalidates the saved interruption", async () => {
  const media = await import(pathToFileURL(path.resolve(__dirname, "..", "..", "dropbox_browser/assets/js/media-library/media-session.js")).href);
  const mod = await loadModule();
  media.resetMediaSessionForTests();
  mod.configureAudioSession({
    getOwner() {
      return media.mediaSessionOwner();
    },
  });
  const session = createSession({state: "active"});
  const mediaSession = {
    metadata: null,
    playbackState: "none",
    setActionHandler() {},
    setPositionState() {},
  };
  installNavigator({audioSession: session, mediaSession});
  const music = target();
  const video = target();
  video.api.generationValue = "video-a";
  mod.registerAudioSessionTarget("music", music.api);
  mod.registerAudioSessionTarget("video", video.api);
  media.bindMediaSession("music", {});
  media.bindMediaSession("video", {});
  assert.equal(media.claimMediaSession("music"), true);
  session.setState("interrupted");
  session.dispatch();
  assert.equal(media.claimMediaSession("video"), true);
  music.api.playing = false;
  video.api.wants = true;
  video.api.playing = false;
  session.setState("active");
  session.dispatch();
  assert.deepEqual(music.calls, []);
  assert.deepEqual(video.calls, []);

  media.resetMediaSessionForTests();
  mod.configureAudioSession({
    getOwner() {
      return media.mediaSessionOwner();
    },
  });
  const later = target();
  mod.registerAudioSessionTarget("music", later.api);
  media.bindMediaSession("music", {});
  session.setState("inactive");
  session.dispatch();
  session.setState("interrupted");
  session.dispatch();
  assert.equal(media.claimMediaSession("music"), true);
  later.api.playing = false;
  session.setState("active");
  session.dispatch();
  assert.deepEqual(later.calls, []);
});
test("an interruption with no owner does not start a later owner", async () => {
  const {mod, session, setOwner} = await setup({state: "active"});
  const music = target();
  mod.registerAudioSessionTarget("music", music.api);
  setOwner(null);
  session.setState("interrupted");
  session.dispatch();
  setOwner("music");
  music.api.wants = true;
  music.api.playing = false;
  session.setState("active");
  session.dispatch();
  assert.deepEqual(music.calls, []);
});

test("a play callback that throws does not retry on the same transition", async () => {
  const {mod, session} = await setup({state: "active"});
  const calls = [];
  mod.registerAudioSessionTarget("music", {
    wantsPlayback() {
      return true;
    },
    isPlaying() {
      return false;
    },
    generation() {
      return 1;
    },
    play() {
      calls.push("play");
      throw new Error("play failed");
    },
  });
  session.setState("interrupted");
  session.dispatch();
  session.setState("active");
  assert.doesNotThrow(() => session.dispatch());
  assert.doesNotThrow(() => session.dispatch());
  assert.deepEqual(calls, ["play"]);
});

test("opt-in client diagnostics record support and the resume decision", async () => {
  const logs = [];
  const originalWindow = global.window;
  global.window = {
    ClientLogger: {
      debug(subsystem, message, details) {
        logs.push({subsystem, message, details});
      },
    },
  };
  try {
    const {mod, session} = await setup({state: "active"});
    mod.registerAudioSessionTarget("music", target().api);
    session.setState("interrupted");
    session.dispatch();
    session.setState("active");
    session.dispatch();
    assert.equal(logs.length >= 2, true);
    assert.equal(logs.every((entry) => entry.subsystem === "audio-session"), true);
    assert.equal(logs[0].message, "support");
    assert.equal(logs[0].details.type, "playback");
    assert.equal(logs[0].details.statechange, true);
    assert.equal(logs.at(-1).message, "state");
    assert.equal(logs.at(-1).details.decision, "play");
  } finally {
    global.window = originalWindow;
  }
});
