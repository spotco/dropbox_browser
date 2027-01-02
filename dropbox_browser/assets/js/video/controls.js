import {
  clampCompatibilityRestartTargetSeconds,
  nextQueueIndex,
  playbackDurationSeconds,
  previousQueueIndex,
} from '../video-core.js';
import {
  CONTROLS_IDLE_HIDE_MS,
  VIDEO_ICONS,
} from './constants.js';
import {registerAudioSessionTarget} from '../media-library/audio-session.js';
import {
  bindMediaSession,
  claimMediaSession,

  releaseMediaSession,
  updateMediaSession,
} from '../media-library/media-session.js';

export function initControls(ctx) {
function clearControlsIdleTimer() {
  if (!ctx.state.controlsIdleTimer) return;
  window.clearTimeout(ctx.state.controlsIdleTimer);
  ctx.state.controlsIdleTimer = 0;
}

function setControlsOverlayIdle(isIdle) {
  if (!ctx.els.controlsOverlayEl) return;
  if (isIdle) ctx.els.controlsOverlayEl.classList.add('is-idle');
  else ctx.els.controlsOverlayEl.classList.remove('is-idle');
}

function controlsOverlayShouldPersist() {
  if (ctx.state.loadingOverlayVisible || ctx.state.seekRestartInProgress) return true;
  if (ctx.state.controlsPointerInside) return true;
  if (!videoControlsAvailable()) return true;
  if (!playbackShouldBeRunning()) return true;
  return false;
}

function showControlsOverlay() {
  if (!ctx.els.controlsOverlayEl) return;
  ctx.els.controlsOverlayEl.hidden = false;
  ctx.els.controlsOverlayEl.classList.remove('is-hidden');
  ctx.state.controlsOverlayVisible = true;
  setControlsOverlayIdle(false);
}

function hideControlsOverlay() {
  if (!ctx.els.controlsOverlayEl) return;
  clearControlsIdleTimer();
  ctx.els.controlsOverlayEl.hidden = true;
  ctx.els.controlsOverlayEl.classList.add('is-hidden');
  ctx.els.controlsOverlayEl.classList.remove('is-idle');
  ctx.state.controlsOverlayVisible = false;
  ctx.state.controlsScrubReveal = false;
}

function scheduleControlsIdleHide() {
  clearControlsIdleTimer();
  if (controlsOverlayShouldPersist()) {
    showControlsOverlay();
    return;
  }
  ctx.state.controlsIdleTimer = window.setTimeout(function () {
    ctx.state.controlsIdleTimer = 0;
    if (controlsOverlayShouldPersist()) {
      showControlsOverlay();
      return;
    }
    hideControlsOverlay();
  }, CONTROLS_IDLE_HIDE_MS);
}

function scheduleControlsIdleHideIfNotActive() {
  if (controlsOverlayShouldPersist()) {
    clearControlsIdleTimer();
    showControlsOverlay();
    return;
  }
  if (ctx.state.controlsIdleTimer) return;
  scheduleControlsIdleHide();
}

function controlsPointerMoveIsSignificant(event) {
  var movementX, movementY, clientX, clientY, pointerKey;
  if (!event) return true;
  movementX = Math.round(Number(event.movementX) || 0);
  movementY = Math.round(Number(event.movementY) || 0);
  if (movementX !== 0 || movementY !== 0) {
    clientX = Math.round(Number(event.clientX) || 0);
    clientY = Math.round(Number(event.clientY) || 0);
    ctx.state.lastControlsRevealPointerKey = clientX + '|' + clientY;
    return true;
  }
  clientX = Math.round(Number(event.clientX) || 0);
  clientY = Math.round(Number(event.clientY) || 0);
  pointerKey = clientX + '|' + clientY;
  if (pointerKey === ctx.state.lastControlsRevealPointerKey) return false;
  ctx.state.lastControlsRevealPointerKey = pointerKey;
  return true;
}

function revealControlsOverlay(event) {
  if (event && event.type === 'mousemove' && !controlsPointerMoveIsSignificant(event)) return;
  showControlsOverlay();
  if (controlsOverlayShouldPersist()) {
    clearControlsIdleTimer();
    return;
  }
  scheduleControlsIdleHide();
}

function syncAudioButtons() {
  if (!ctx.els.videoEl) return;
  if (ctx.els.muteToggleButton) {
    var isMuted = ctx.els.videoEl.muted || ctx.els.videoEl.volume === 0;
    var volumeLevel = ctx.els.videoEl.muted ? 0 : ctx.els.videoEl.volume;
    ctx.els.muteToggleButton.disabled = false;
    ctx.setControlButtonState(
      ctx.els.muteToggleButton,
      isMuted ? 'Unmute' : 'Mute',
      ctx.volumeIconForLevel(volumeLevel, isMuted)
    );
  }
  if (ctx.els.volumeSliderEl) {
    ctx.els.volumeSliderEl.disabled = false;
    ctx.els.volumeSliderEl.value = String(ctx.els.videoEl.muted ? 0 : ctx.els.videoEl.volume);
  }
}

function syncLayoutButtons() {
  if (ctx.els.fullscreenButton) {
    var isFullscreen = isNativeFullscreenActive();
    ctx.els.fullscreenButton.disabled = !isFullscreen && !canEnterVideoNativeFullscreen();
    ctx.setControlButtonState(
      ctx.els.fullscreenButton,
      isFullscreen ? 'Exit fullscreen' : 'Fullscreen',
      isFullscreen ? VIDEO_ICONS.fullscreenExit : VIDEO_ICONS.fullscreen
    );
  }
  if (ctx.els.fullWindowButton) {
    var isFullWindow = isFullWindowActive();
    ctx.els.fullWindowButton.disabled = false;
    ctx.els.fullWindowButton.setAttribute('aria-pressed', isFullWindow ? 'true' : 'false');
    ctx.els.fullWindowButton.classList.toggle('is-active', isFullWindow);
    ctx.setControlButtonState(
      ctx.els.fullWindowButton,
      isFullWindow ? 'Exit full window' : 'Full window',
      isFullWindow ? VIDEO_ICONS.fullWindowExit : VIDEO_ICONS.fullWindowEnter
    );
  }
}

function canToggleVideoPlayback() {
  if (!ctx.els.videoEl) return false;
  if (ctx.activeQueueItem()) return true;
  return Array.isArray(ctx.state.queue) && ctx.state.queue.length > 0;
}

function canScrubVideoProgress() {
  return Boolean(ctx.els.videoEl && ctx.activeQueueItem());
}

function resetPlaybackProgress() {
  var canControl = videoControlsAvailable();
  var canScrub = canControl || canScrubVideoProgress();
  var progressSliderActive = Boolean(ctx.state.progressSliderActive);
  var pendingProgressPercent = ctx.state.pendingProgressPercent == null
    ? Number.NaN
    : Number(ctx.state.pendingProgressPercent);
  if (!Number.isFinite(pendingProgressPercent) || pendingProgressPercent < 0 || pendingProgressPercent > 1) {
    pendingProgressPercent = 0;
  }
  if (ctx.els.playToggleButton) {
    var isPaused = !playbackShouldBeRunning();
    ctx.setControlButtonState(
      ctx.els.playToggleButton,
      isPaused ? 'Play' : 'Pause',
      isPaused ? VIDEO_ICONS.play : VIDEO_ICONS.pause
    );
    ctx.els.playToggleButton.disabled = !canToggleVideoPlayback();
  }
  syncAudioButtons();
  syncLayoutButtons();
  syncLoopQueueButton();
  syncQueueNavigationButtons();
  syncSeekStepButtons(false, 0);
  if (ctx.els.progressSliderEl) {
    ctx.els.progressSliderEl.min = '0';
    ctx.els.progressSliderEl.max = canScrub ? '100' : '0';
    ctx.els.progressSliderEl.value = canScrub ? String(pendingProgressPercent * 100) : '0';
    ctx.els.progressSliderEl.disabled = !canScrub;
  }
  ctx.resetProcessedProgressTrack();
  if (ctx.els.elapsedTimeEl) ctx.els.elapsedTimeEl.textContent = '0:00';
  if (ctx.els.totalTimeEl) ctx.els.totalTimeEl.textContent = '0:00';
  ctx.state.progressSliderActive = progressSliderActive;
  if (controlsOverlayShouldPersist() || ctx.state.controlsScrubReveal) {
    showControlsOverlay();
    if (controlsOverlayShouldPersist()) clearControlsIdleTimer();
  }
  else {
    hideControlsOverlay();
  }
  syncTransportControls();
}

function videoControlsAvailable() {
  if (!ctx.els.videoEl) return false;
  var active = ctx.activeQueueItem();
  if (!active || !ctx.state.compatibilityAvailable) return false;
  if (ctx.state.loadingOverlayVisible) return true;
  return ctx.state.playbackMode === 'compatibility' && !ctx.els.videoEl.hidden;
}

function playbackShouldBeRunning() {
  return Boolean(ctx.state.transportWantsPlay);
}

function syncTransportControls() {
  if (!ctx.els.videoEl) return;
  var canControl = videoControlsAvailable();
  var canScrub = canControl || canScrubVideoProgress();
  var duration = currentPlaybackDurationSeconds();
  if (controlsOverlayShouldPersist() || ctx.state.controlsScrubReveal) {
    showControlsOverlay();
    if (controlsOverlayShouldPersist()) {
      clearControlsIdleTimer();
      setControlsOverlayIdle(false);
    }
    else scheduleControlsIdleHideIfNotActive();
  }
  else if (ctx.state.controlsOverlayVisible) scheduleControlsIdleHideIfNotActive();
  if (ctx.els.playToggleButton) {
    var isPaused = !playbackShouldBeRunning();
    ctx.els.playToggleButton.disabled = !canToggleVideoPlayback();
    ctx.setControlButtonState(
      ctx.els.playToggleButton,
      isPaused ? 'Play' : 'Pause',
      isPaused ? VIDEO_ICONS.play : VIDEO_ICONS.pause
    );
  }
  syncAudioButtons();
  syncLayoutButtons();
  syncLoopQueueButton();
  syncQueueNavigationButtons();
  syncUnknownDurationProgress(canScrub, duration);
  syncSeekStepButtons(canScrub, duration);
}

function syncUnknownDurationProgress(canControl, duration) {
  if (
    !ctx.els.progressSliderEl
    || !canControl
    || (Number.isFinite(Number(duration)) && Number(duration) > 0)
  ) return;
  var pendingProgressPercent = ctx.state.pendingProgressPercent == null
    ? Number.NaN
    : Number(ctx.state.pendingProgressPercent);
  if (!Number.isFinite(pendingProgressPercent) || pendingProgressPercent < 0 || pendingProgressPercent > 1) {
    pendingProgressPercent = 0;
  }
  ctx.els.progressSliderEl.min = '0';
  ctx.els.progressSliderEl.max = '100';
  ctx.els.progressSliderEl.disabled = false;
  if (!ctx.state.progressSliderActive) {
    ctx.els.progressSliderEl.value = String(pendingProgressPercent * 100);
  }
}

function syncLoopQueueButton() {
  if (!ctx.els.loopButton) return;
  var enabled = Boolean(ctx.state.loopQueue);
  ctx.els.loopButton.disabled = false;
  ctx.els.loopButton.setAttribute('aria-pressed', enabled ? 'true' : 'false');
  ctx.els.loopButton.classList.toggle('is-active', enabled);
  ctx.setControlButtonState(
    ctx.els.loopButton,
    enabled ? 'Loop queue on' : 'Loop queue',
    VIDEO_ICONS.loop
  );
}

function restoreVideoLoopQueue() {
  var key = ctx.state.loopQueueSettingKey || 'video-loop-queue';
  var stored = typeof ctx.readVideoSetting === 'function'
    ? ctx.readVideoSetting(key, false)
    : false;
  ctx.state.loopQueue = Boolean(stored);
  ctx.state.loopPlaylist = Boolean(stored);
  syncLoopQueueButton();
}

function persistVideoLoopQueue() {
  var key = ctx.state.loopQueueSettingKey || 'video-loop-queue';
  if (typeof ctx.writeVideoSetting === 'function') {
    ctx.writeVideoSetting(key, Boolean(ctx.state.loopQueue));
  }
}

function toggleVideoLoopQueue() {
  ctx.state.loopQueue = !ctx.state.loopQueue;
  ctx.state.loopPlaylist = !!ctx.state.loopQueue;
  persistVideoLoopQueue();
  syncLoopQueueButton();
  syncTransportControls();
}

function currentPlaybackDurationSeconds() {
  var active = ctx.activeQueueItem();
  var probePayload = active ? ctx.state.probeCache[active.path || ''] || null : null;
  return playbackDurationSeconds(
    ctx.els.videoEl ? Number(ctx.els.videoEl.duration) : NaN,
    probePayload,
    ctx.state.playbackMode
  );
}

function syncQueueNavigationButtons() {
  var queueLength = Array.isArray(ctx.state.queue) ? ctx.state.queue.length : 0;
  var activeIndex = ctx.state.activeQueueIndex;
  var hasPrevious = previousQueueIndex(queueLength, activeIndex, ctx.state.loopQueue) >= 0;
  var hasNext = nextQueueIndex(queueLength, activeIndex, ctx.state.loopQueue) >= 0;
  if (ctx.state.shuffleEnabled && queueLength > 1 && activeIndex >= 0) {
    var seq = Array.isArray(ctx.state.shuffleSequence) ? ctx.state.shuffleSequence : [];
    var cursor = Number.isInteger(ctx.state.shuffleCursor) ? ctx.state.shuffleCursor : -1;
    hasPrevious = Boolean(ctx.state.loopQueue || cursor > 0);
    hasNext = Boolean(ctx.state.loopQueue || seq.length === 0 || cursor + 1 < seq.length);
  }
  if (ctx.els.previousButton) {
    ctx.els.previousButton.disabled = !hasPrevious;
    ctx.setControlButtonState(ctx.els.previousButton, 'Previous video', VIDEO_ICONS.previous);
  }
  if (ctx.els.nextButton) {
    ctx.els.nextButton.disabled = !hasNext;
    ctx.setControlButtonState(ctx.els.nextButton, 'Next video', VIDEO_ICONS.next);
  }
}

function syncSeekStepButtons(canControl, duration) {
  var canSeek = canControl && Number.isFinite(Number(duration)) && Number(duration) > 0;
  if (ctx.els.back15Button) {
    ctx.els.back15Button.disabled = !canSeek;
    ctx.setControlButtonState(ctx.els.back15Button, 'Back 15 seconds', VIDEO_ICONS.back15);
  }
  if (ctx.els.forward15Button) {
    ctx.els.forward15Button.disabled = !canSeek;
    ctx.setControlButtonState(ctx.els.forward15Button, 'Forward 15 seconds', VIDEO_ICONS.forward15);
  }
}

function playQueueIndexFromControls(index) {
  if (index < 0 || index >= ctx.state.queue.length) return;
  ctx.state.activeQueueIndex = index;
  ctx.state.selectedQueueIndex = index;
  ctx.state.currentPlaylistIndex = index;
  ctx.state.pendingAutoplay = true;
  ctx.state.transportWantsPlay = true;
  ctx.renderQueue();
  revealControlsOverlay();
}

function playPreviousVideo() {
  if (typeof ctx.playPreviousFromPlaylist === 'function' && (ctx.state.playlist || []).length) {
    ctx.playPreviousFromPlaylist();
    revealControlsOverlay();
    return;
  }
  playQueueIndexFromControls(previousQueueIndex(
    ctx.state.queue.length,
    ctx.state.activeQueueIndex,
    ctx.state.loopQueue
  ));
}

function playNextVideo() {
  if (typeof ctx.playNextFromPlaylist === 'function' && (ctx.state.playlist || []).length) {
    ctx.playNextFromPlaylist();
    revealControlsOverlay();
    return;
  }
  playQueueIndexFromControls(nextQueueIndex(
    ctx.state.queue.length,
    ctx.state.activeQueueIndex,
    ctx.state.loopQueue
  ));
}

// In-page 15 s steps and system media control scrubs share the progress slider's restart
// queue: while a compatibility restart is in flight only the latest target is
// kept in requestedSeekSeconds, and the completing restart replays it
// ('scrub-deferred'). Rapid seeks never stack HLS sessions or sync tokens.
function requestVideoSeekRestart(target, reason) {
  if (ctx.state.seekRestartInProgress) {
    ctx.reportCompatibilitySeekTiming('seek_queued_during_restart', {
      queued_requested_time: target,
      prior_requested_time: ctx.state.requestedSeekSeconds,
      seek_reason: reason,
    });
    ctx.state.requestedSeekSeconds = target;
    if (ctx.els.elapsedTimeEl) {
      ctx.els.elapsedTimeEl.textContent = ctx.formatNativePlaybackTime(target);
    }
    syncPlaybackProgress();
    return;
  }
  void ctx.restartCompatibilityAt(target, reason);
}

function seekBySeconds(deltaSeconds) {
  if (!ctx.els.videoEl || !canScrubVideoProgress()) return;
  var duration = currentPlaybackDurationSeconds();
  if (!Number.isFinite(duration) || duration <= 0) return;
  // During a restart, step from the queued target so repeated presses add up.
  var currentSeconds = videoMediaSessionPosition();
  var target = Math.max(0, Math.min(duration, currentSeconds + deltaSeconds));
  if (deltaSeconds > 0) {
    target = clampCompatibilityRestartTargetSeconds(target, duration);
  }
  ctx.state.controlsScrubReveal = true;
  revealControlsOverlay();
  requestVideoSeekRestart(target, deltaSeconds < 0 ? 'step-back-15' : 'step-forward-15');
  publishVideoMediaSessionSeek(target);
}

// System media control scrub: same duration clamp and forward-seek restart
// clamp as seekBySeconds, then the compatibility restart (never a direct
// videoEl.currentTime write, which would seek inside the current HLS window).
function seekVideoTo(seconds) {
  if (!ctx.els.videoEl || !videoControlsAvailable()) return;
  var duration = currentPlaybackDurationSeconds();
  if (!Number.isFinite(duration) || duration <= 0) return;
  var requested = Number(seconds);
  if (!Number.isFinite(requested)) return;
  var currentSeconds = videoMediaSessionPosition();
  var target = Math.max(0, Math.min(duration, requested));
  if (target > currentSeconds) {
    target = clampCompatibilityRestartTargetSeconds(target, duration);
  }
  ctx.state.controlsScrubReveal = true;
  revealControlsOverlay();
  requestVideoSeekRestart(target, 'media-session-seek');
  publishVideoMediaSessionSeek(target);
}

// ---- System media controls (shared owner in media-library/media-session.js)
var VIDEO_ARTWORK_MAX_EDGE_PX = 512;
var VIDEO_ARTWORK_MAX_ATTEMPTS = 2;
var videoArtwork = {path: '', url: '', attempts: 0, pending: false, token: 0};
var videoPlayRequestToken = 0;

// Only a loaded item on the real element of the active video pane publishes;
// probe, placeholder and "preparing HLS" states (no metadata yet) never touch
// the session, and neither do late events from an element left behind when
// the pane was deactivated.
function videoMediaSessionReady() {
  if (!ctx.state.paneActive) return false;
  if (!ctx.els.videoEl || !ctx.activeQueueItem()) return false;
  if (ctx.state.playbackMode !== 'compatibility') return false;
  return Number(ctx.els.videoEl.readyState) >= 1;
}

function activeVideoArtworkKey() {
  var active = ctx.activeQueueItem();
  return active ? String(active.path || '') : '';
}

function videoMediaSessionPosition() {
  if (ctx.state.seekRestartInProgress && Number.isFinite(Number(ctx.state.requestedSeekSeconds))) {
    // Hold the requested target so the system bar does not jump backward
    // while the HLS session restarts.
    return Number(ctx.state.requestedSeekSeconds);
  }
  return ctx.currentGlobalPlaybackSeconds();
}

function videoMediaSessionSnapshot() {
  var active = ctx.activeQueueItem();
  var duration = currentPlaybackDurationSeconds();
  var hasDuration = Number.isFinite(duration) && duration > 0;
  var artworkUrl = videoArtwork.path && videoArtwork.path === activeVideoArtworkKey() ? videoArtwork.url : '';
  return {
    title: ctx.activeItemTitle(active),
    artist: '',
    album: '',
    artworkUrl: artworkUrl,
    artworkType: artworkUrl ? 'image/jpeg' : '',
    position: videoMediaSessionPosition(),
    duration: hasDuration ? duration : null,
    playbackRate: 1,
    canSeek: hasDuration,
  };
}

function publishVideoMediaSession(playbackState, flush) {
  if (!videoMediaSessionReady()) return;
  var snapshot = videoMediaSessionSnapshot();
  if (playbackState) snapshot.playbackState = playbackState;
  updateMediaSession('video', snapshot, {flush: Boolean(flush)});
}

// A user play/pause/seek/skip in the video pane takes the session back even
// when music currently owns it.
function claimVideoMediaSession() {
  if (!videoMediaSessionReady()) return;
  publishVideoMediaSession(playbackShouldBeRunning() ? 'playing' : 'paused', true);
  claimMediaSession('video');
}

function publishVideoMediaSessionSeek(target) {
  if (!videoMediaSessionReady()) return;
  var snapshot = videoMediaSessionSnapshot();
  snapshot.position = target;
  snapshot.playbackState = playbackShouldBeRunning() ? 'playing' : 'paused';
  updateMediaSession('video', snapshot, {flush: true});
  claimMediaSession('video');
}

function revokeArtworkObjectUrl(url) {
  if (!url || typeof URL === 'undefined' || typeof URL.revokeObjectURL !== 'function') return;
  try {
    URL.revokeObjectURL(url);
  } catch (_error) {}
}

function revokeVideoArtwork() {
  revokeArtworkObjectUrl(videoArtwork.url);
  videoArtwork = {path: '', url: '', attempts: 0, pending: false, token: videoArtwork.token + 1};
}

function videoFrameReady(videoEl) {
  return Boolean(videoEl)
    && Number(videoEl.videoWidth) > 0
    && Number(videoEl.videoHeight) > 0
    && Number(videoEl.readyState) >= 2;
}

// Ends the in-flight capture of the current item; a stale capture (the item
// changed and videoArtwork was replaced) leaves the new state alone.
function finishVideoArtworkCapture(token) {
  if (token === videoArtwork.token) videoArtwork.pending = false;
}

// Artwork is one frame from the element that is already playing, drawn once
// per item. It never requests the video thumbnail endpoint (a poster miss there
// is a remote FFmpeg run); if the capture fails the card has no artwork.
// pending stays true until toBlob settles, so one capture per item is in
// flight; an attempt is only spent once a decodable frame exists.
function captureVideoArtworkFrame(key, token) {
  var videoEl = ctx.els.videoEl;
  if (token !== videoArtwork.token || activeVideoArtworkKey() !== key || !videoFrameReady(videoEl)) {
    finishVideoArtworkCapture(token);
    return;
  }
  videoArtwork.attempts += 1;
  if (typeof document === 'undefined' || typeof document.createElement !== 'function') {
    finishVideoArtworkCapture(token);
    return;
  }
  try {
    var width = Number(videoEl.videoWidth);
    var height = Number(videoEl.videoHeight);
    var scale = Math.min(1, VIDEO_ARTWORK_MAX_EDGE_PX / Math.max(width, height));
    var canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    var context2d = canvas.getContext && canvas.getContext('2d');
    if (!context2d || typeof canvas.toBlob !== 'function') {
      finishVideoArtworkCapture(token);
      return;
    }
    context2d.drawImage(videoEl, 0, 0, canvas.width, canvas.height);
    canvas.toBlob(function (blob) {
      // A callback for an item that is no longer current creates no URL.
      if (token !== videoArtwork.token || activeVideoArtworkKey() !== key) return;
      videoArtwork.pending = false;
      if (!blob || typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return;
      var url = URL.createObjectURL(blob);
      if (videoArtwork.url && videoArtwork.url !== url) revokeArtworkObjectUrl(videoArtwork.url);
      videoArtwork.url = url;
      publishVideoMediaSession(null, true);
    }, 'image/jpeg', 0.85);
  } catch (_error) {
    // Tainted canvas or no decodable frame yet: keep publishing without artwork.
    finishVideoArtworkCapture(token);
  }
}

function maybeCaptureVideoArtwork() {
  var key = activeVideoArtworkKey();
  var videoEl = ctx.els.videoEl;
  if (!key || !videoEl || !videoMediaSessionReady()) return;
  if (videoArtwork.path !== key) {
    // New item: drop the previous frame before anything else publishes.
    revokeVideoArtwork();
    videoArtwork.path = key;
    publishVideoMediaSession(null, true);
  }
  if (videoArtwork.url || videoArtwork.pending || videoArtwork.attempts >= VIDEO_ARTWORK_MAX_ATTEMPTS) return;
  var token = videoArtwork.token;
  if (typeof videoEl.requestVideoFrameCallback === 'function') {
    videoArtwork.pending = true;
    try {
      videoEl.requestVideoFrameCallback(function () {
        if (token !== videoArtwork.token) return;
        captureVideoArtworkFrame(key, token);
      });
      return;
    } catch (_error) {
      videoArtwork.pending = false;
    }
  }
  // Without frame callbacks, wait for a later progress tick that has a frame
  // instead of spending an attempt.
  if (!videoFrameReady(videoEl)) return;
  videoArtwork.pending = true;
  captureVideoArtworkFrame(key, token);
}

function releaseVideoMediaSession() {
  // No-op when music owns the session; never touches the music element.
  releaseMediaSession('video');
  revokeVideoArtwork();
}

function playVideoFromTransport() {
  if (!ctx.els.videoEl) return;
  if (ctx.state.loadingOverlayVisible || ctx.state.seekRestartInProgress) {
    // Same as the space bar during loading: remember the intent; the session
    // that is already starting autoplays. Never start a second HLS session.
    ctx.state.transportWantsPlay = true;
    ctx.state.pendingAutoplay = true;
    syncTransportControls();
    return;
  }
  var active = ctx.activeQueueItem();
  if (!active) {
    if (Array.isArray(ctx.state.queue) && ctx.state.queue.length > 0) {
      if (ctx.playbackApi && typeof ctx.playbackApi.playPlaylistIndex === 'function') {
        ctx.playbackApi.playPlaylistIndex(0);
      }
      else {
        playQueueIndexFromControls(0);
      }
    }
    return;
  }
  if (ctx.els.videoEl.hidden || ctx.state.playbackMode !== 'compatibility') {
    ctx.state.transportWantsPlay = true;
    ctx.state.pendingAutoplay = true;
    syncTransportControls();
    if (!ctx.state.compatibilityAvailable && typeof ctx.loadPlaybackStatus === 'function') {
      void ctx.loadPlaybackStatus();
    }
    else if (ctx.playbackApi && typeof ctx.playbackApi.syncForActiveItem === 'function') {
      void ctx.playbackApi.syncForActiveItem({preservePin: false});
    }
    return;
  }
  if (playbackShouldBeRunning() && !ctx.els.videoEl.paused) return;
  requestVideoPlay();
}

function pauseVideoFromTransport() {
  if (!ctx.els.videoEl) return;
  videoPlayRequestToken += 1;
  ctx.state.transportWantsPlay = false;
  ctx.state.pendingAutoplay = false;
  if (typeof ctx.els.videoEl.pause === 'function') {
    try {
      ctx.els.videoEl.pause();
    }
    catch (_error) {}
  }
  syncTransportControls();
  claimVideoMediaSession();
}

function eventTargetIsTextEntry(target) {
  if (!target) return false;
  var tagName = String(target.tagName || '').toLowerCase();
  if (tagName === 'input' || tagName === 'textarea' || tagName === 'select') return true;
  return Boolean(target.isContentEditable);
}

function canEnterVideoNativeFullscreen() {
  var fullscreenHost = ctx.fullscreenHostElement();
  if (
    fullscreenHost
    && (typeof fullscreenHost.requestFullscreen === 'function'
      || typeof fullscreenHost.webkitRequestFullscreen === 'function')
  ) {
    return true;
  }
  return Boolean(ctx.els.videoEl && typeof ctx.els.videoEl.webkitEnterFullscreen === 'function');
}

function isNativeFullscreenActive() {
  var fullscreenHost = ctx.fullscreenHostElement();
  if (typeof document !== 'undefined') {
    var fsEl = document.fullscreenElement || document.webkitFullscreenElement || null;
    if (
      fsEl
      && (
        !fullscreenHost
        || fsEl === fullscreenHost
        || (typeof fullscreenHost.contains === 'function' && fullscreenHost.contains(fsEl))
      )
    ) {
      return true;
    }
  }
  return Boolean(ctx.els.videoEl && ctx.els.videoEl.webkitDisplayingFullscreen);
}

function isFullWindowActive() {
  return Boolean(ctx.state.fullWindowActive);
}

function videoKeyboardShortcutAllowed(event) {
  if (!event) return false;
  // Allow shortcuts while the video pane is active, or while either expanded
  // layout owns the viewport (native fullscreen or CSS full window).
  if (!isNativeFullscreenActive() && !isFullWindowActive() && !ctx.state.paneActive) return false;
  if (eventTargetIsTextEntry(event.target)) return false;
  return true;
}

function handleVideoKeyboardShortcut(event) {
  if (!event || !videoKeyboardShortcutAllowed(event)) return;
  if (event.key === 'Escape' && isFullWindowActive()) {
    event.preventDefault();
    void exitFullWindow();
    return;
  }
  if (event.key === ' ') {
    if (!canToggleVideoPlayback()) return;
    event.preventDefault();
    toggleVideoPlayPause();
    revealControlsOverlay();
    return;
  }
  if (event.key === 'ArrowLeft') {
    if (!videoControlsAvailable()) return;
    event.preventDefault();
    seekBySeconds(-15);
    return;
  }
  if (event.key === 'ArrowRight') {
    if (!videoControlsAvailable()) return;
    event.preventDefault();
    seekBySeconds(15);
    return;
  }
}

function syncPlaybackProgress() {
  if (!ctx.els.videoEl || !ctx.els.progressSliderEl) return;
  var active = ctx.activeQueueItem();
  var probePayload = active ? ctx.state.probeCache[active.path || ''] || null : null;
  var duration = playbackDurationSeconds(
    Number(ctx.els.videoEl.duration),
    probePayload,
    ctx.state.playbackMode
  );
  var currentTime = ctx.currentGlobalPlaybackSeconds();
  if (ctx.state.seekRestartInProgress && Number.isFinite(Number(ctx.state.requestedSeekSeconds))) {
    currentTime = Number(ctx.state.requestedSeekSeconds);
  }
  if (!Number.isFinite(duration) || duration <= 0) {
    resetPlaybackProgress();
    return;
  }
  var pendingProgressPercent = ctx.state.pendingProgressPercent == null
    ? Number.NaN
    : Number(ctx.state.pendingProgressPercent);
  var pendingProgressTarget = Number.NaN;
  if (Number.isFinite(pendingProgressPercent) && pendingProgressPercent >= 0 && pendingProgressPercent <= 1) {
    pendingProgressTarget = Math.min(duration, duration * pendingProgressPercent);
  }
  syncTransportControls();
  ctx.els.progressSliderEl.max = String(duration);
  ctx.els.progressSliderEl.disabled = false;
  if (Number.isFinite(pendingProgressTarget)) {
    ctx.els.progressSliderEl.value = String(pendingProgressTarget);
    if (ctx.els.elapsedTimeEl) {
      ctx.els.elapsedTimeEl.textContent = ctx.formatNativePlaybackTime(pendingProgressTarget);
    }
    if (!ctx.state.loadingOverlayVisible && !ctx.state.seekRestartInProgress) {
      ctx.state.pendingProgressPercent = null;
      ctx.state.progressSliderActive = false;
      ctx.reportCompatibilitySeekTiming('scrub_deferred_until_duration', {
        target_seconds: pendingProgressTarget,
        duration_seconds: duration,
        percent: pendingProgressPercent * 100,
      });
      void ctx.restartCompatibilityAt(pendingProgressTarget, 'scrub-deferred');
    }
  }
  else if (!ctx.state.progressSliderActive) {
    var value = Number.isFinite(currentTime) && currentTime >= 0 ? currentTime : 0;
    ctx.els.progressSliderEl.value = String(Math.min(duration, value));
  }
  if (ctx.els.elapsedTimeEl) {
    var elapsedValue = Number.isFinite(pendingProgressTarget)
      ? pendingProgressTarget
      : ctx.state.progressSliderActive
      ? Number(ctx.els.progressSliderEl.value)
      : currentTime;
    ctx.els.elapsedTimeEl.textContent = ctx.formatNativePlaybackTime(elapsedValue);
  }
  if (ctx.els.totalTimeEl) ctx.els.totalTimeEl.textContent = ctx.formatNativePlaybackTime(duration);
  ctx.syncProcessedProgressTrack(duration);
  // Owner-only, throttled position update (requestedSeekSeconds during a restart).
  publishVideoMediaSession(null, false);
  maybeCaptureVideoArtwork();
}

function requestVideoPlay() {
  if (!ctx.els.videoEl || typeof ctx.els.videoEl.play !== 'function') {
    ctx.state.pendingAutoplay = false;
    ctx.state.transportWantsPlay = false;
    return;
  }
  ctx.reportPlaybackTiming('play_requested');
  var requestedSyncToken = ctx.state.playbackSyncToken;
  var playRequestToken = ++videoPlayRequestToken;
  var requestedItemKey = activeVideoArtworkKey();
  ctx.state.transportWantsPlay = true;
  ctx.state.pendingAutoplay = true;
  var playPromise = ctx.els.videoEl.play();
  if (playPromise && typeof playPromise.catch === 'function') {
    playPromise.catch(function () {
      if (requestedSyncToken !== ctx.state.playbackSyncToken) return;
      if (playRequestToken !== videoPlayRequestToken) return;
      ctx.state.pendingAutoplay = false;
      ctx.state.transportWantsPlay = false;
      ctx.setStatus('Playback is ready. Press play if the browser blocked autoplay.');
      syncTransportControls();
      // The card went to "playing" optimistically; a rejected play() (autoplay
      // block) puts it back to "paused" unless a newer play request or item
      // has taken over since.
      if (activeVideoArtworkKey() !== requestedItemKey) return;
      if (ctx.els.videoEl && !ctx.els.videoEl.paused) return;
      publishVideoMediaSession('paused', true);
    });
  }
  syncTransportControls();
  publishVideoMediaSession('playing', true);
}

function toggleVideoPlayPause() {
  if (!ctx.els.videoEl) return;
  if (!playbackShouldBeRunning()) {
    playVideoFromTransport();
    return;
  }
  pauseVideoFromTransport();
}

function toggleVideoMute() {
  if (!ctx.els.videoEl) return;
  if (ctx.els.videoEl.muted || ctx.els.videoEl.volume === 0) {
    if (ctx.els.videoEl.volume === 0) ctx.els.videoEl.volume = 1;
    ctx.els.videoEl.muted = false;
  }
  else {
    ctx.els.videoEl.muted = true;
  }
  syncTransportControls();
}

function setVideoVolumeFromSlider() {
  if (!ctx.els.videoEl || !ctx.els.volumeSliderEl) return;
  var nextVolume = Number(ctx.els.volumeSliderEl.value);
  if (!Number.isFinite(nextVolume)) return;
  nextVolume = Math.max(0, Math.min(1, nextVolume));
  ctx.els.videoEl.volume = nextVolume;
  ctx.els.videoEl.muted = nextVolume === 0;
  syncTransportControls();
}

function logPanelApi() {
  if (typeof window === 'undefined') return null;
  return window.DropboxBrowserLogPanel || null;
}

function clearShellInlineGridTemplate() {
  if (ctx.els.playerShell && ctx.els.playerShell.style) {
    ctx.els.playerShell.style.removeProperty('grid-template-columns');
    ctx.els.playerShell.style.removeProperty('grid-template-rows');
  }
}

function restoreShellPaneLayoutAfterFullWindow() {
  if (ctx.layoutApi && typeof ctx.layoutApi.restoreMusicPanePercents === 'function') {
    ctx.layoutApi.restoreMusicPanePercents();
    return;
  }
  if (
    ctx.layoutApi
    && typeof ctx.layoutApi.applyMusicPanePercents === 'function'
    && typeof ctx.layoutApi.readSavedMusicPanePercents === 'function'
  ) {
    ctx.layoutApi.applyMusicPanePercents(ctx.layoutApi.readSavedMusicPanePercents(), false);
    return;
  }
  if (
    ctx.layoutApi
    && typeof ctx.layoutApi.applyMusicPanePercents === 'function'
    && ctx.state
    && Array.isArray(ctx.state.currentMusicPanePercents)
  ) {
    ctx.layoutApi.applyMusicPanePercents(ctx.state.currentMusicPanePercents, false);
  }
}

function applyFullWindowLayoutClasses(active) {
  var isActive = Boolean(active);
  ctx.state.fullWindowActive = isActive;
  if (ctx.pane) {
    ctx.pane.classList.toggle('video-full-window', isActive);
  }
  if (ctx.els.playbackStageEl) {
    ctx.els.playbackStageEl.classList.toggle('video-full-window', isActive);
  }
  // Drop layout.js inline multi-column grid while full-window is active so
  // playback can occupy the only remaining track.
  if (isActive) clearShellInlineGridTemplate();
}

function enterFullWindowLayout() {
  if (ctx.state.fullWindowActive) {
    clearShellInlineGridTemplate();
    return;
  }
  var api = logPanelApi();
  ctx.state.bottomPanelFullWindowOwned = false;
  if (
    api
    && typeof api.isFullWindowActive === 'function'
    && typeof api.enterFullWindow === 'function'
    && !api.isFullWindowActive()
  ) {
    api.enterFullWindow({source: 'video'});
    ctx.state.bottomPanelFullWindowOwned = true;
  }
  applyFullWindowLayoutClasses(true);
}

function exitFullWindowLayout() {
  var wasActive = Boolean(ctx.state.fullWindowActive);
  var shouldExitBottomPanel = Boolean(ctx.state.bottomPanelFullWindowOwned);
  var api = logPanelApi();
  applyFullWindowLayoutClasses(false);
  ctx.state.bottomPanelFullWindowOwned = false;
  if (wasActive) restoreShellPaneLayoutAfterFullWindow();
  if (shouldExitBottomPanel && api && typeof api.exitFullWindow === 'function') {
    api.exitFullWindow({source: 'video'});
  }
}

function handleBottomPanelFullWindowChange(event) {
  if (!event || !event.detail || event.detail.active || !ctx.state.fullWindowActive) return;
  // A generic minimize/exit action owns the shell transition. Clean up only
  // the video-focused layer and leave the generic controller in charge.
  ctx.state.bottomPanelFullWindowOwned = false;
  applyFullWindowLayoutClasses(false);
  restoreShellPaneLayoutAfterFullWindow();
  syncTransportControls();
}

async function awaitBoundedPromise(promise, timeoutMs) {
  if (!promise || typeof promise.then !== 'function') return;
  var timedOut = false;
  var timeoutId = 0;
  try {
    await Promise.race([
      promise,
      new Promise(function (resolve) {
        timeoutId = window.setTimeout(function () {
          timedOut = true;
          resolve();
        }, timeoutMs);
      }),
    ]);
  }
  finally {
    if (timeoutId) window.clearTimeout(timeoutId);
  }
  if (timedOut && typeof promise.catch === 'function') {
    promise.catch(function () {});
  }
}

async function exitNativeFullscreenIfNeeded() {
  var fullscreenHost = ctx.fullscreenHostElement();
  if (typeof document !== 'undefined') {
    var fsEl = document.fullscreenElement || document.webkitFullscreenElement || null;
    var matchesHost = Boolean(
      fsEl && (
        !fullscreenHost
        || fsEl === fullscreenHost
        || (typeof fullscreenHost.contains === 'function' && fullscreenHost.contains(fsEl))
      )
    );
    if (matchesHost) {
      var exitFn = typeof document.exitFullscreen === 'function'
        ? document.exitFullscreen.bind(document)
        : (typeof document.webkitExitFullscreen === 'function'
          ? document.webkitExitFullscreen.bind(document)
          : null);
      if (exitFn) {
        try {
          await awaitBoundedPromise(exitFn(), 400);
        }
        catch (_error) {
          // Browser may reject exitFullscreen outside a user gesture; ignore.
        }
        return;
      }
    }
  }
  if (
    ctx.els.videoEl
    && ctx.els.videoEl.webkitDisplayingFullscreen
    && typeof ctx.els.videoEl.webkitExitFullscreen === 'function'
  ) {
    try {
      ctx.els.videoEl.webkitExitFullscreen();
    }
    catch (_error) {
      // Ignore WebKit fullscreen exit errors.
    }
  }
}

async function enterFullWindow() {
  var exitPromise = exitNativeFullscreenIfNeeded();
  enterFullWindowLayout();
  ctx.state.preferredExpandedMode = 'full-window';
  syncTransportControls();
  await exitPromise;
}

async function exitFullWindow() {
  if (!isFullWindowActive()) return;
  exitFullWindowLayout();
}

async function enterNativeFullscreen() {
  var fullscreenHost = ctx.fullscreenHostElement();
  if (!canEnterVideoNativeFullscreen()) {
    return;
  }
  // Mutual exclusion: leave CSS full-window layout before native fullscreen.
  if (isFullWindowActive()) {
    exitFullWindowLayout();
  }
  if (fullscreenHost) {
    var requestFn = typeof fullscreenHost.requestFullscreen === 'function'
      ? fullscreenHost.requestFullscreen.bind(fullscreenHost)
      : (typeof fullscreenHost.webkitRequestFullscreen === 'function'
        ? fullscreenHost.webkitRequestFullscreen.bind(fullscreenHost)
        : null);
    if (requestFn) {
      if (isNativeFullscreenActive()) {
        ctx.state.preferredExpandedMode = 'fullscreen';
        return;
      }
      ctx.state.preferredExpandedMode = 'fullscreen';
      await awaitBoundedPromise(requestFn(), 1000);
      return;
    }
  }
  if (ctx.els.videoEl && typeof ctx.els.videoEl.webkitEnterFullscreen === 'function') {
    ctx.els.videoEl.webkitEnterFullscreen();
    ctx.state.preferredExpandedMode = 'fullscreen';
  }
}

async function exitToEmbeddedPlaybackLayout() {
  if (isFullWindowActive()) {
    exitFullWindowLayout();
  }
  await exitNativeFullscreenIfNeeded();
}

async function enterPreferredExpandedMode() {
  var preferred = ctx.state.preferredExpandedMode === 'full-window' ? 'full-window' : 'fullscreen';
  if (preferred === 'full-window') {
    await enterFullWindow();
    return;
  }
  await enterNativeFullscreen();
}

async function handlePlaybackSurfaceDoubleClick() {
  if (isFullWindowActive() || isNativeFullscreenActive()) {
    await exitToEmbeddedPlaybackLayout();
    syncTransportControls();
    return;
  }
  try {
    await enterPreferredExpandedMode();
  }
  catch (_error) {
    ctx.setStatus('Fullscreen is unavailable in this browser context.');
  }
  finally {
    syncTransportControls();
  }
}

function handleFullscreenChange() {
  // Esc / browser UI exit from native fullscreen lands in embedded layout.
  // Do not auto-enter full window here; full window is only entered explicitly
  // (toolbar or double-click preferred mode). Mutual exclusion already clears
  // full window before requestFullscreen, so both modes should not co-exist.
  syncTransportControls();
}

async function toggleVideoFullscreen() {
  if (!isNativeFullscreenActive() && !canEnterVideoNativeFullscreen()) return;
  try {
    if (isNativeFullscreenActive()) {
      await exitNativeFullscreenIfNeeded();
      return;
    }
    await enterNativeFullscreen();
  }
  catch (_error) {
    ctx.setStatus('Fullscreen is unavailable in this browser context.');
  }
  finally {
    syncTransportControls();
  }
}

async function toggleFullWindowMode() {
  try {
    if (isFullWindowActive()) {
      await exitFullWindow();
      return;
    }
    await enterFullWindow();
  }
  catch (_error) {
    ctx.setStatus('Full window mode is unavailable in this browser context.');
    exitFullWindowLayout();
  }
  finally {
    syncTransportControls();
  }
}

  ctx.clearControlsIdleTimer = clearControlsIdleTimer;
  ctx.setControlsOverlayIdle = setControlsOverlayIdle;
  ctx.showControlsOverlay = showControlsOverlay;
  ctx.hideControlsOverlay = hideControlsOverlay;
  ctx.scheduleControlsIdleHide = scheduleControlsIdleHide;
  ctx.scheduleControlsIdleHideIfNotActive = scheduleControlsIdleHideIfNotActive;
  ctx.controlsPointerMoveIsSignificant = controlsPointerMoveIsSignificant;
  ctx.revealControlsOverlay = revealControlsOverlay;
  ctx.resetPlaybackProgress = resetPlaybackProgress;
  ctx.videoControlsAvailable = videoControlsAvailable;
  ctx.playbackShouldBeRunning = playbackShouldBeRunning;
  ctx.syncTransportControls = syncTransportControls;
  ctx.syncLoopQueueButton = syncLoopQueueButton;
  ctx.restoreVideoLoopQueue = restoreVideoLoopQueue;
  ctx.persistVideoLoopQueue = persistVideoLoopQueue;
  ctx.toggleVideoLoopQueue = toggleVideoLoopQueue;
  ctx.syncQueueNavigationButtons = syncQueueNavigationButtons;
  ctx.syncSeekStepButtons = syncSeekStepButtons;
  ctx.playPreviousVideo = playPreviousVideo;
  ctx.playNextVideo = playNextVideo;
  ctx.seekVideoBySeconds = seekBySeconds;
  ctx.syncPlaybackProgress = syncPlaybackProgress;
  ctx.requestVideoPlay = requestVideoPlay;
  ctx.toggleVideoPlayPause = toggleVideoPlayPause;
  ctx.seekVideoTo = seekVideoTo;
  ctx.releaseVideoMediaSession = releaseVideoMediaSession;
  ctx.publishVideoMediaSession = publishVideoMediaSession;

  bindMediaSession('video', {
    play: playVideoFromTransport,
    pause: pauseVideoFromTransport,
    next: playNextVideo,
    previous: playPreviousVideo,
    seekTo: seekVideoTo,
  });
  // The element 'pause' listener clears transportWantsPlay for every pause,
  // including a platform interruption, so the in-page button stays Play.
  // Recovery therefore will not call play() for video after that pause. The
  // shared playback category is still set. Music keeps its own intent flag
  // and is not resumed while video owns the media session.
  registerAudioSessionTarget('video', {
    wantsPlayback: function () {
      return Boolean(ctx.state.transportWantsPlay);
    },
    isPlaying: function () {
      return Boolean(ctx.els.videoEl && !ctx.els.videoEl.paused && !ctx.els.videoEl.ended);
    },
    generation: function () {
      var active = typeof ctx.activeQueueItem === 'function' ? ctx.activeQueueItem() : null;
      return active ? String(active.path || '') : '';
    },
    play: function () {
      playVideoFromTransport();
    }
  });
  if (typeof window !== 'undefined' && window && typeof window.addEventListener === 'function') {
    window.addEventListener('pagehide', releaseVideoMediaSession);
    window.addEventListener('beforeunload', releaseVideoMediaSession);
  }
  ctx.toggleVideoMute = toggleVideoMute;
  ctx.setVideoVolumeFromSlider = setVideoVolumeFromSlider;
  ctx.toggleVideoFullscreen = toggleVideoFullscreen;
  ctx.applyFullWindowLayoutClasses = applyFullWindowLayoutClasses;
  ctx.enterFullWindowLayout = enterFullWindowLayout;
  ctx.exitFullWindowLayout = exitFullWindowLayout;
  ctx.isFullWindowActive = isFullWindowActive;
  ctx.isNativeFullscreenActive = isNativeFullscreenActive;
  ctx.enterFullWindow = enterFullWindow;
  ctx.exitFullWindow = exitFullWindow;
  ctx.enterNativeFullscreen = enterNativeFullscreen;
  ctx.enterPreferredExpandedMode = enterPreferredExpandedMode;
  ctx.exitToEmbeddedPlaybackLayout = exitToEmbeddedPlaybackLayout;
  ctx.toggleFullWindowMode = toggleFullWindowMode;

  function handlePlaybackSurfaceMouseLeave() {
    ctx.state.controlsPointerInside = false;
    if (controlsOverlayShouldPersist()) {
      showControlsOverlay();
      clearControlsIdleTimer();
      return;
    }
    hideControlsOverlay();
  }

  if (ctx.els.playbackSurfaceEl) {
    ctx.els.playbackSurfaceEl.addEventListener('mousemove', function (event) {
      revealControlsOverlay(event);
    });
    ctx.els.playbackSurfaceEl.addEventListener('mouseenter', function () {
      revealControlsOverlay();
    });
    ctx.els.playbackSurfaceEl.addEventListener('mouseleave', handlePlaybackSurfaceMouseLeave);
    ctx.els.playbackSurfaceEl.addEventListener('click', function (event) {
      if (event.target && event.target.closest && event.target.closest('#video-controls-overlay')) return;
      if (canToggleVideoPlayback()) {
        toggleVideoPlayPause();
      }
      revealControlsOverlay();
    });
    ctx.els.playbackSurfaceEl.addEventListener('dblclick', function (event) {
      if (event.target && event.target.closest && event.target.closest('#video-controls-overlay')) return;
      void handlePlaybackSurfaceDoubleClick();
      revealControlsOverlay();
    });
  }
  if (ctx.els.playbackStageEl) {
    ctx.els.playbackStageEl.addEventListener('mousemove', function (event) {
      revealControlsOverlay(event);
    });
    ctx.els.playbackStageEl.addEventListener('mouseenter', function () {
      revealControlsOverlay();
    });
  }
  if (ctx.els.controlsOverlayEl) {
    function markControlsPointerInside() {
      ctx.state.controlsPointerInside = true;
      showControlsOverlay();
      clearControlsIdleTimer();
    }
    function markControlsPointerOutside() {
      ctx.state.controlsPointerInside = false;
      if (!controlsOverlayShouldPersist()) {
        scheduleControlsIdleHide();
      }
    }
    ctx.els.controlsOverlayEl.addEventListener('pointerenter', markControlsPointerInside);
    ctx.els.controlsOverlayEl.addEventListener('pointerleave', markControlsPointerOutside);
    ctx.els.controlsOverlayEl.addEventListener('mouseenter', markControlsPointerInside);
    ctx.els.controlsOverlayEl.addEventListener('mouseleave', markControlsPointerOutside);
    ctx.els.controlsOverlayEl.addEventListener('mousemove', function (event) {
      revealControlsOverlay(event);
    });
    ctx.els.controlsOverlayEl.addEventListener('focusin', function () {
      revealControlsOverlay();
    });
  }
  if (ctx.els.playToggleButton) {
    ctx.els.playToggleButton.addEventListener('click', function (event) {
      event.stopPropagation();
      toggleVideoPlayPause();
      revealControlsOverlay();
    });
  }
  if (ctx.els.muteToggleButton) {
    ctx.els.muteToggleButton.addEventListener('click', function (event) {
      event.stopPropagation();
      toggleVideoMute();
      revealControlsOverlay();
    });
  }
  if (ctx.els.volumeSliderEl) {
    ctx.els.volumeSliderEl.addEventListener('input', function () {
      setVideoVolumeFromSlider();
      revealControlsOverlay();
    });
    ctx.els.volumeSliderEl.addEventListener('change', function () {
      setVideoVolumeFromSlider();
      revealControlsOverlay();
    });
  }
  if (ctx.els.fullscreenButton) {
    ctx.els.fullscreenButton.addEventListener('click', function (event) {
      event.stopPropagation();
      void toggleVideoFullscreen();
      revealControlsOverlay();
    });
  }
  if (ctx.els.fullWindowButton) {
    ctx.els.fullWindowButton.addEventListener('click', function (event) {
      event.stopPropagation();
      void toggleFullWindowMode();
      revealControlsOverlay();
    });
  }
  if (ctx.els.loopButton) {
    ctx.els.loopButton.addEventListener('click', function (event) {
      event.stopPropagation();
      toggleVideoLoopQueue();
      revealControlsOverlay();
    });
  }
  if (ctx.els.previousButton) {
    ctx.els.previousButton.addEventListener('click', function (event) {
      event.stopPropagation();
      playPreviousVideo();
    });
  }
  if (ctx.els.nextButton) {
    ctx.els.nextButton.addEventListener('click', function (event) {
      event.stopPropagation();
      playNextVideo();
    });
  }
  if (ctx.els.back15Button) {
    ctx.els.back15Button.addEventListener('click', function (event) {
      event.stopPropagation();
      seekBySeconds(-15);
    });
  }
  if (ctx.els.forward15Button) {
    ctx.els.forward15Button.addEventListener('click', function (event) {
      event.stopPropagation();
      seekBySeconds(15);
    });
  }
  if (ctx.els.progressSliderEl) {
    ctx.els.progressSliderEl.addEventListener('input', function () {
      ctx.state.progressSliderActive = true;
      ctx.state.controlsScrubReveal = true;
      var duration = currentPlaybackDurationSeconds();
      if (!Number.isFinite(duration) || duration <= 0) {
        var percentValue = Number(ctx.els.progressSliderEl.value);
        var percentMax = Number(ctx.els.progressSliderEl.max);
        if (Number.isFinite(percentValue) && Number.isFinite(percentMax) && percentMax > 0) {
          ctx.state.pendingProgressPercent = Math.max(0, Math.min(1, percentValue / percentMax));
        }
      }
      syncPlaybackProgress();
      revealControlsOverlay();
    });
    ctx.els.progressSliderEl.addEventListener('change', function () {
      if (!ctx.els.videoEl || ctx.els.progressSliderEl.disabled) {
        ctx.state.progressSliderActive = false;
        return;
      }
      var nextTime = Number(ctx.els.progressSliderEl.value);
      if (Number.isFinite(nextTime) && nextTime >= 0) {
        var duration = currentPlaybackDurationSeconds();
        if (!Number.isFinite(duration) || duration <= 0) {
          var percentMax = Number(ctx.els.progressSliderEl.max);
          var percent = Number.isFinite(percentMax) && percentMax > 0
            ? Math.max(0, Math.min(1, nextTime / percentMax))
            : 0;
          ctx.state.pendingProgressPercent = percent;
          ctx.state.progressSliderActive = false;
          ctx.state.controlsScrubReveal = true;
          revealControlsOverlay();
          syncPlaybackProgress();
          return;
        }
        ctx.state.progressSliderActive = false;
        ctx.state.controlsScrubReveal = true;
        revealControlsOverlay();
        if (!ctx.state.seekRestartInProgress) {
          ctx.reportCompatibilitySeekTiming('scrub_restart_requested', {
            target_seconds: nextTime,
          });
        }
        requestVideoSeekRestart(nextTime, 'scrub');
        return;
      }
      ctx.state.progressSliderActive = false;
      syncPlaybackProgress();
    });
  }
  if (ctx.els.videoEl) {
    ctx.els.videoEl.addEventListener('loadedmetadata', syncPlaybackProgress);
    ctx.els.videoEl.addEventListener('durationchange', syncPlaybackProgress);
    ctx.els.videoEl.addEventListener('progress', syncPlaybackProgress);
    ctx.els.videoEl.addEventListener('timeupdate', function () {
      syncPlaybackProgress();
      ctx.syncSubtitlesForCurrentPlaybackTime('timeupdate');
      ctx.syncSubtitleOverlayDisplay();
      ctx.syncSubtitleDebugDisplay();
    });
    ctx.els.videoEl.addEventListener('play', function () {
      ctx.state.transportWantsPlay = true;
      ctx.state.pendingAutoplay = false;
      syncTransportControls();
      publishVideoMediaSession('playing', true);
    });
    ctx.els.videoEl.addEventListener('pause', function () {
      if (
        !ctx.state.seekRestartInProgress
        && !ctx.state.itemTransitionInProgress
        && !ctx.state.compatibilityRecoveryScheduled
      ) {
        ctx.state.pendingAutoplay = false;
        ctx.state.transportWantsPlay = false;
        // A restart pauses the element internally; the card stays "playing".
        publishVideoMediaSession('paused', true);
      }
      syncTransportControls();
    });
    ctx.els.videoEl.addEventListener('volumechange', syncTransportControls);
    ctx.els.videoEl.addEventListener('webkitbeginfullscreen', handleFullscreenChange);
    ctx.els.videoEl.addEventListener('webkitendfullscreen', handleFullscreenChange);
    if (typeof document !== 'undefined') {
      document.addEventListener('fullscreenchange', handleFullscreenChange);
      document.addEventListener('webkitfullscreenchange', handleFullscreenChange);
      document.addEventListener('fullscreenerror', handleFullscreenChange);
      document.addEventListener('keydown', handleVideoKeyboardShortcut);
      document.addEventListener('bottom-panel-full-window-changed', handleBottomPanelFullWindowChange);
    }
    ctx.els.videoEl.addEventListener('emptied', resetPlaybackProgress);
    ctx.els.videoEl.addEventListener('playing', function () {
      ctx.state.transportWantsPlay = true;
      ctx.state.pendingAutoplay = false;
      ctx.resetCompatibilityRecoveryState();
      ctx.hideLoadingOverlay();
      syncTransportControls();
      syncPlaybackProgress();
      publishVideoMediaSession('playing', true);
      maybeCaptureVideoArtwork();
    });
    ctx.els.videoEl.addEventListener('ended', function () {
      ctx.state.transportWantsPlay = false;
      ctx.state.pendingAutoplay = false;
      syncTransportControls();
      var event = new CustomEvent('video-playback-ended');
      ctx.pane.dispatchEvent(event);
    });
    ctx.els.videoEl.addEventListener('error', function () {
      var active = ctx.activeQueueItem();
      if (!active) return;
      if (ctx.state.playbackMode === 'compatibility') return;
      ctx.clearVideoSource();
      ctx.showPlaybackPlaceholder(ctx.activeItemTitle(active), 'Video playback failed.');
      ctx.setStatus('Video playback failed.');
    });
  }
}
