/**
 * Shared Audio Session helper for the music and video panes.
 *
 * One document has one `navigator.audioSession`. This module is its only
 * writer. It does not write `navigator.mediaSession`.
 *
 * `type = "playback"` is set once, when the first player binds, before a user
 * gesture, and left there. That is the workaround for video freezing after a
 * short background (WebKit bug 323022). Missing, partial, and throwing
 * implementations are ignored. The type is not cycled: WebKit bug 323104
 * describes silent playback under the Ring/Silent switch after a media-process
 * restart, and Safari exposes no signal that sound dropped. That failure is
 * not reproduced here. If a device A/B shows only this pin going silent, the
 * follow-up is an opt-in override with "auto" left as the default.
 *
 * `state` and `statechange` are optional. Safari on iOS exposes `type` and,
 * as of Safari 27 / iOS 27, does not fire `statechange`. Where both a readable
 * state and `statechange` exist, one interrupted -> active transition may
 * call play() once, and only for the owner and track recorded when the
 * interruption began. A handoff clears that record. It does not retry, poll,
 * or resume an intentional pause, a stopped item, a replaced item, or a
 * different owner. Going active from inactive (a normal play) is not a resume.
 *
 * The playback pin is what current iPhone Safari applies. The silent-output
 * check is the physical-iPhone A/B in docs/music-player.md. This module does
 * not cycle the category.
 */

var targets = Object.create(null);
var getOwner = function () {
  return null;
};
var playbackTypeAttempted = false;
var supportLogged = false;
var listenerAttached = false;
var boundSession = null;
var lastState = null;
var interruption = null;

function audioSession() {
  try {
    if (typeof navigator === 'undefined' || !navigator) return null;
    var session = navigator.audioSession;
    if (!session || typeof session !== 'object') return null;
    return session;
  } catch (_error) {
    return null;
  }
}

function logAudioSession(message, details) {
  try {
    var host = typeof globalThis !== 'undefined' ? globalThis : null;
    var logger = host && (host.ClientLogger || (host.window && host.window.ClientLogger));
    if (!logger || typeof logger.debug !== 'function') return;
    logger.debug('audio-session', message, details || {});
  } catch (_error) {}
}

function readType(session) {
  try {
    return session.type;
  } catch (_error) {
    return undefined;
  }
}

function readState(session) {
  try {
    var state = session.state;
    if (state === 'active' || state === 'interrupted' || state === 'inactive') return state;
  } catch (_error) {}
  return null;
}

function safeOwner() {
  try {
    return getOwner() || null;
  } catch (_error) {
    return null;
  }
}

function safeCall(fn) {
  try {
    return fn();
  } catch (_error) {
    return undefined;
  }
}

function readGeneration(target) {
  if (!target || typeof target.generation !== 'function') return 0;
  var value = safeCall(function () {
    return target.generation();
  });
  if (value === undefined || value === null) return 0;
  return value;
}

function wantsPlayback(target) {
  if (!target || typeof target.wantsPlayback !== 'function') return false;
  return Boolean(safeCall(function () {
    return target.wantsPlayback();
  }));
}

function isPlaying(target) {
  if (!target || typeof target.isPlaying !== 'function') return false;
  return Boolean(safeCall(function () {
    return target.isPlaying();
  }));
}

function rememberInterruption() {
  var kind = safeOwner();
  var target = kind && targets[kind];
  if (!target || !wantsPlayback(target)) {
    interruption = null;
    return;
  }
  interruption = {kind: kind, generation: readGeneration(target)};
}

function maybeResume(kind) {
  var saved = interruption;
  var target = kind && targets[kind];
  if (!saved) return 'no-interruption';
  if (!kind || !target || saved.kind !== kind) {
    interruption = null;
    return 'owner-changed';
  }
  if (!wantsPlayback(target)) return 'not-wanted';
  if (!Object.is(readGeneration(target), saved.generation)) return 'replaced';
  if (isPlaying(target)) return 'already-playing';
  if (typeof target.play !== 'function') return 'no-play';
  try {
    target.play();
  } catch (_error) {
    return 'play-threw';
  }
  return 'play';
}

function onStateChange() {
  var session = audioSession();
  var next = session ? readState(session) : null;
  var previous = lastState;
  if (next) lastState = next;
  var decision = 'none';
  if (next === 'interrupted') rememberInterruption();
  else if (previous === 'interrupted' && next === 'active') decision = maybeResume(safeOwner());
  logAudioSession('state', {
    previous: previous,
    next: next,
    owner: safeOwner(),
    decision: decision
  });
}

function attachStateListener(session) {
  if (listenerAttached || !session || typeof session.addEventListener !== 'function') return;
  if (!readState(session)) return;
  try {
    session.addEventListener('statechange', onStateChange);
  } catch (_error) {
    return;
  }
  listenerAttached = true;
  boundSession = session;
  lastState = readState(session);
}

function ensurePlaybackAudioSession() {
  var session = audioSession();
  attachStateListener(session);
  if (!session) {
    if (!supportLogged) {
      supportLogged = true;
      logAudioSession('support', {supported: false});
    }
    return false;
  }
  if (playbackTypeAttempted) return readType(session) === 'playback';
  playbackTypeAttempted = true;
  var previous = readType(session);
  if (previous === undefined) {
    logAudioSession('support', {supported: true, typeReadable: false, state: readState(session)});
    return false;
  }
  if (previous === 'playback') {
    logAudioSession('support', {
      supported: true,
      type: 'playback',
      already: true,
      state: readState(session),
      statechange: listenerAttached
    });
    return true;
  }
  try {
    session.type = 'playback';
  } catch (error) {
    logAudioSession('support', {
      supported: true,
      typeError: error && error.name ? String(error.name) : 'Error',
      state: readState(session)
    });
    return false;
  }
  logAudioSession('support', {
    supported: true,
    previous: previous,
    type: 'playback',
    state: readState(session),
    statechange: listenerAttached
  });
  return true;
}

/** Media Session owner, read at event time. Called once from media-session.js. */
export function configureAudioSession(options) {
  if (options && typeof options.getOwner === 'function') getOwner = options.getOwner;
}

/**
 * Register one player's resume target. `wantsPlayback` is user intent, not
 * the element paused flag: an interruption pauses the element without the
 * user asking. `generation` changes when the current item is replaced.
 */
export function registerAudioSessionTarget(kind, target) {
  if (!kind || !target) return;
  targets[kind] = target;
  ensurePlaybackAudioSession();
}

/**
 * Drop a saved interruption when the media-session owner changes. Called from
 * claim and release. The same owner may claim again without forgetting the track.
 */
export function noteAudioSessionOwner(kind) {
  var next = kind || null;
  if (!interruption) return;
  if (interruption.kind !== next) interruption = null;
}

export {ensurePlaybackAudioSession};

/** Test hook: drop targets, the type attempt, and the state listener. */
export function resetAudioSessionForTests() {
  if (boundSession && typeof boundSession.removeEventListener === 'function') {
    try {
      boundSession.removeEventListener('statechange', onStateChange);
    } catch (_error) {}
  }
  targets = Object.create(null);
  playbackTypeAttempted = false;
  supportLogged = false;
  listenerAttached = false;
  boundSession = null;
  lastState = null;
  interruption = null;
}
