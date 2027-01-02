import Hls from '../vendor/hls.js';
import {
  clampCompatibilityRestartTargetSeconds,
  compatibilityInSessionSeekDecision,
  compatibilityRecoveryRequiresSessionRestart,
  formatCorruptVideoToastMessage,
  HLS_SEGMENT_DURATION_SECONDS,
  isIosPlaybackEnvironment,
  playbackDurationSeconds,
  shouldApplyDeferredCompatibilitySeek,
  shouldUseVirtualVodForPlayback,
} from '../video-core.js';
import {
  COMPATIBILITY_PROGRESS_REPORT_BURST_MS,
  COMPATIBILITY_PROGRESS_REPORT_BURST_WINDOW_MS,
  COMPATIBILITY_PROGRESS_REPORT_STARTUP_SECONDS,
  COMPATIBILITY_PROGRESS_REPORT_STEADY_MS,
  COMPATIBILITY_RECOVERY_MAX_DELAY_MS,
  COMPATIBILITY_RECOVERY_MIN_DELAY_MS,
  COMPATIBILITY_SESSION_STATUS_POLL_MS,
  COMPATIBILITY_START_BUFFER_FRAGMENTS,
  COMPATIBILITY_SUBTITLE_WAIT_META,
} from './constants.js';
import {setPlaylistPlaybackStatus} from '../media-library/shared.js';

export function initCompatibility(ctx) {
function clearCompatibilitySessionStatusPoll() {
  if (!ctx.state.compatibilitySessionStatusTimer) return;
  window.clearTimeout(ctx.state.compatibilitySessionStatusTimer);
  ctx.state.compatibilitySessionStatusTimer = 0;
}

function scheduleCompatibilitySessionStatusPoll() {
  clearCompatibilitySessionStatusPoll();
  if (!ctx.state.paneActive || !ctx.state.compatibilitySessionId || ctx.state.playbackMode !== 'compatibility') return;
  ctx.state.compatibilitySessionStatusTimer = window.setTimeout(function () {
    ctx.state.compatibilitySessionStatusTimer = 0;
    void pollCompatibilitySessionStatus();
  }, COMPATIBILITY_SESSION_STATUS_POLL_MS);
}

async function pollCompatibilitySessionStatus() {
  var localSessionId = String(ctx.state.compatibilitySessionId || '');
  if (
    !ctx.state.paneActive
    || !localSessionId
    || ctx.state.playbackMode !== 'compatibility'
    || ctx.state.compatibilitySessionStatusRequestInFlight
  ) {
    return;
  }
  ctx.state.compatibilitySessionStatusRequestInFlight = true;
  try {
    var response = await fetch('/video/endpoints/status?id=' + encodeURIComponent(localSessionId));
    if (!response.ok) return;
    var payload = await response.json();
    var sessions = payload && Array.isArray(payload.active_sessions) ? payload.active_sessions : [];
    var localSession = sessions.length ? sessions[0] : null;
    if (
      !localSession
      && payload
      && payload.active_session
      && payload.active_session.session_id === localSessionId
    ) {
      localSession = payload.active_session;
    }
    if (
      localSession
      && localSession.session_id === localSessionId
      && localSession.path === ctx.state.compatibilitySessionPath
    ) {
      if (ctx.state.compatibilityVirtualVod || localSession.virtual_vod) {
        ctx.state.compatibilityVirtualVod = true;
        ctx.state.compatibilityEncodedMediaStartSeconds = Math.max(
          0,
          Number(localSession.encoded_media_start_seconds) || 0
        );
        ctx.state.compatibilityEncodedMediaEndSeconds = Math.max(
          0,
          Number(localSession.encoded_media_end_seconds) || 0
        );
        ctx.state.compatibilityEncodedRanges = Array.isArray(localSession.encoded_ranges)
          ? localSession.encoded_ranges
          : [];
      }
      else {
        ctx.state.compatibilityEncodedMediaEndSeconds = Math.max(
          ctx.state.compatibilityEncodedMediaEndSeconds || 0,
          Number(localSession.encoded_media_end_seconds) || 0
        );
      }
      ctx.state.compatibilitySessionServerState = String(localSession.state || '');
      ctx.syncPlaybackProgress();
      if (localSession.media_error && localSession.media_error.detected) {
        noteCompatibilitySessionMediaError(localSessionId, localSession.media_error);
      }
    }
  }
  catch (_error) {
    return;
  }
  finally {
    ctx.state.compatibilitySessionStatusRequestInFlight = false;
    scheduleCompatibilitySessionStatusPoll();
  }
}

var COMPATIBILITY_STALL_WATCHDOG_INTERVAL_MS = 1000;
var COMPATIBILITY_STALL_THRESHOLD_MS = 4500;
var COMPATIBILITY_SEEK_STALL_THRESHOLD_MS = 20000;
var COMPATIBILITY_SERVER_PROBE_GRACE_MS = 25000;
var COMPATIBILITY_MAX_MEDIA_ERROR_SKIPS = 25;
var COMPATIBILITY_FRAGMENT_LOOP_REPEAT_THRESHOLD = 4;
var COMPATIBILITY_FRAGMENT_LOOP_MAX_NUDGE_HOLE_SECONDS = 2.0;
var COMPATIBILITY_FRAGMENT_LOOP_RECOVERY_COOLDOWN_MS = 10000;

function ensureToastVisibleForVideoStage() {
  var toastEl = ctx.els && ctx.els.playlistSaveToast;
  var stageEl = ctx.els && ctx.els.playbackStageEl;
  if (!toastEl || !stageEl || typeof toastEl.parentNode === 'undefined') return;
  var isExpanded = Boolean(
    ctx.state.fullWindowActive
    || (typeof document !== 'undefined' && document.fullscreenElement === stageEl)
  );
  if (isExpanded) {
    if (!ctx.state._playlistToastOriginalParent && toastEl.parentNode && toastEl.parentNode !== stageEl) {
      ctx.state._playlistToastOriginalParent = toastEl.parentNode;
      ctx.state._playlistToastOriginalNextSibling = toastEl.nextSibling || null;
    }
    if (toastEl.parentNode !== stageEl && typeof stageEl.appendChild === 'function') {
      stageEl.appendChild(toastEl);
      toastEl.classList.add('video-stage-toast-portal');
    }
  } else if (ctx.state._playlistToastOriginalParent && toastEl.parentNode === stageEl) {
    var origParent = ctx.state._playlistToastOriginalParent;
    var origNext = ctx.state._playlistToastOriginalNextSibling;
    toastEl.classList.remove('video-stage-toast-portal');
    if (origNext && origNext.parentNode === origParent && typeof origParent.insertBefore === 'function') {
      origParent.insertBefore(toastEl, origNext);
    } else if (typeof origParent.appendChild === 'function') {
      origParent.appendChild(toastEl);
    }
  }
}

function showVideoPlaybackErrorToast(message) {
  if (!message) return;
  ensureToastVisibleForVideoStage();
  if (ctx.playlistApi && typeof ctx.playlistApi.showPlaylistErrorToast === 'function') {
    ctx.playlistApi.showPlaylistErrorToast(message);
  }
}

function activeVideoFilename(item) {
  var target = item || ctx.activeQueueItem();
  if (!target) return 'video';
  if (target.path) {
    var seg = String(target.path).split('/').pop();
    if (seg) return seg;
  }
  return ctx.activeItemTitle(target) || 'video';
}

function clearCompatibilityStallWatchdog() {
  if (ctx.state.compatibilityStallWatchdogTimer) {
    window.clearTimeout(ctx.state.compatibilityStallWatchdogTimer);
    ctx.state.compatibilityStallWatchdogTimer = 0;
  }
  ctx.state.compatibilityStallLastMediaTime = null;
  ctx.state.compatibilityStallLastAdvanceMs = 0;
  ctx.state.compatibilityStallConsecutiveCount = 0;
  ctx.state.compatibilityStallLastProbedMediaTime = null;
  ctx.state.compatibilityStallLastNudgeMediaTime = null;
  ctx.state.compatibilityLastNextPlayableResult = null;
}

function scheduleCompatibilityStallWatchdog() {
  if (ctx.state.compatibilityStallWatchdogTimer) {
    window.clearTimeout(ctx.state.compatibilityStallWatchdogTimer);
    ctx.state.compatibilityStallWatchdogTimer = 0;
  }
  if (
    !ctx.state.paneActive
    || !ctx.state.compatibilitySessionId
    || ctx.state.playbackMode !== 'compatibility'
  ) {
    return;
  }
  ctx.state.compatibilityStallWatchdogTimer = window.setTimeout(function () {
    ctx.state.compatibilityStallWatchdogTimer = 0;
    checkCompatibilityPlaybackStall();
  }, COMPATIBILITY_STALL_WATCHDOG_INTERVAL_MS);
}

function maybeRecoverFromNonCorruptCompatibilityStall(stalledMediaTime, stalledGlobalTime) {
  if (
    !ctx.state.paneActive
    || !ctx.state.compatibilitySessionId
    || ctx.state.playbackMode !== 'compatibility'
    || ctx.state.seekRestartInProgress
    || !ctx.state.compatibilityPlaybackRevealed
    || ctx.state.compatibilityRecoveryScheduled
  ) {
    return false;
  }
  var videoEl = ctx.els && ctx.els.videoEl;
  if (
    !videoEl
    || typeof ctx.playbackShouldBeRunning !== 'function'
    || !ctx.playbackShouldBeRunning()
    || videoEl.paused
    || videoEl.ended
    || videoEl.seeking
  ) {
    return false;
  }
  var currentMedia = Number(videoEl.currentTime);
  if (!Number.isFinite(currentMedia) || Math.abs(currentMedia - stalledMediaTime) > 0.05) {
    return false;
  }

  var hlsLevels = ctx.state.hlsController && Array.isArray(ctx.state.hlsController.levels)
    ? ctx.state.hlsController.levels
    : null;
  var hlsDetails = hlsLevels && hlsLevels[0] && hlsLevels[0].details ? hlsLevels[0].details : null;
  var playlistEnded = Boolean(hlsDetails && hlsDetails.live === false);
  var serverSessionStopped = ctx.state.compatibilitySessionServerState === 'stopped';
  var encodedMediaEnd = Number(ctx.state.compatibilityEncodedMediaEndSeconds) || 0;
  var encodedAheadSeconds = encodedMediaEnd - stalledMediaTime;
  var consecutiveStalls = Number(ctx.state.compatibilityStallConsecutiveCount) || 1;
  var stallShouldRecover = (
    playlistEnded
    || serverSessionStopped
    || encodedAheadSeconds >= HLS_SEGMENT_DURATION_SECONDS
    || consecutiveStalls >= 2
  );
  if (!stallShouldRecover) {
    return false;
  }

  var active = ctx.activeQueueItem();
  var probePayload = active && ctx.state.probeCache && ctx.state.probeCache[active.path || ''] || null;
  var duration = playbackDurationSeconds(
    Number(videoEl.duration),
    probePayload,
    'compatibility'
  );
  if (
    (playlistEnded || serverSessionStopped)
    && Number.isFinite(duration)
    && duration > 0
    && (duration - stalledGlobalTime) <= 1.5
  ) {
    ctx.reportVideoDiagnostic({
      level: 'warn',
      message: 'Compatibility stall watchdog finishing playback near EOF',
      media_time: stalledMediaTime,
      global_time: stalledGlobalTime,
      duration_seconds: duration,
      playlist_ended: playlistEnded ? '1' : '0',
      server_session_state: ctx.state.compatibilitySessionServerState || '',
    });
    clearCompatibilityStallWatchdog();
    clearCompatibilityRecoveryTimer();
    ctx.state.transportWantsPlay = false;
    ctx.state.pendingAutoplay = false;
    if (typeof videoEl.pause === 'function') videoEl.pause();
    if (typeof ctx.syncTransportControls === 'function') ctx.syncTransportControls();
    if (ctx.pane && typeof ctx.pane.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
      ctx.pane.dispatchEvent(new CustomEvent('video-playback-ended'));
    }
    return true;
  }

  if (scheduleCompatibilityVideoCopyFallback('hls-stall-copy-fallback', stalledGlobalTime, null)) {
    return true;
  }
  if (scheduleCompatibilityAudioCopyFallback('hls-stall-audio-copy-fallback', stalledGlobalTime, null)) {
    return true;
  }

  var bufferedRanges = compatibilityBufferedRanges();
  var nudgeRange = null;
  for (var i = 0; i < bufferedRanges.length; i += 1) {
    var range = bufferedRanges[i];
    if (!range) continue;
    var rStart = Number(range.start);
    var rEnd = Number(range.end);
    if (
      Number.isFinite(rStart)
      && Number.isFinite(rEnd)
      && rEnd > rStart + 0.1
      && rStart > stalledMediaTime + 0.05
      && (rStart - stalledMediaTime) <= 5.0
    ) {
      nudgeRange = range;
      break;
    }
  }
  var lastNudge = ctx.state.compatibilityStallLastNudgeMediaTime;
  if (
    nudgeRange
    && (lastNudge === null || lastNudge === undefined || Math.abs(stalledMediaTime - Number(lastNudge)) > 0.25)
  ) {
    var nudgeTarget = Number(nudgeRange.start) + 0.05;
    ctx.state.compatibilityStallLastNudgeMediaTime = stalledMediaTime;
    ctx.state.compatibilityStallLastMediaTime = nudgeTarget;
    ctx.state.compatibilityStallLastAdvanceMs = Date.now();
    ctx.state.compatibilityStallConsecutiveCount = 0;
    ctx.state.compatibilityStallLastProbedMediaTime = null;
    ctx.reportVideoDiagnostic({
      level: 'warn',
      message: 'Compatibility stall watchdog nudged past buffer hole',
      media_time: stalledMediaTime,
      nudge_target_media_time: nudgeTarget,
      media_buffered: bufferedRanges,
    });
    videoEl.currentTime = nudgeTarget;
    scheduleCompatibilityStallWatchdog();
    return true;
  }

  if (playlistEnded || serverSessionStopped || consecutiveStalls >= 2) {
    ctx.reportVideoDiagnostic({
      level: 'warn',
      message: 'Compatibility stall watchdog scheduling session recovery',
      media_time: stalledMediaTime,
      global_time: stalledGlobalTime,
      consecutive_stalls: consecutiveStalls,
      playlist_ended: playlistEnded ? '1' : '0',
      server_session_state: ctx.state.compatibilitySessionServerState || '',
    });
    return scheduleCompatibilityRecovery('hls-stall-watchdog-recovery', stalledGlobalTime, null, {
      forceVideoTranscode: ctx.state.compatibilitySessionVideoMode === 'video_copy',
    });
  }
  return false;
}

function checkCompatibilityPlaybackStall() {
  if (
    !ctx.state.paneActive
    || !ctx.state.compatibilitySessionId
    || ctx.state.playbackMode !== 'compatibility'
  ) {
    return;
  }
  var videoEl = ctx.els.videoEl;
  var nowMs = Date.now();
  if (
    !videoEl
    || typeof ctx.playbackShouldBeRunning !== 'function'
    || !ctx.playbackShouldBeRunning()
    || videoEl.paused
    || videoEl.ended
    || ctx.state.seekRestartInProgress
    || !ctx.state.compatibilityPlaybackRevealed
  ) {
    ctx.state.compatibilityStallLastMediaTime = videoEl ? Number(videoEl.currentTime) : null;
    ctx.state.compatibilityStallLastAdvanceMs = nowMs;
    ctx.state.compatibilityStallConsecutiveCount = 0;
    ctx.state.compatibilityStallLastProbedMediaTime = null;
    scheduleCompatibilityStallWatchdog();
    return;
  }
  var mediaNow = Number(videoEl.currentTime);
  if (!Number.isFinite(mediaNow)) {
    scheduleCompatibilityStallWatchdog();
    return;
  }
  if (
    ctx.state.compatibilityStallLastMediaTime === null
    || Math.abs(mediaNow - ctx.state.compatibilityStallLastMediaTime) > 0.05
  ) {
    ctx.state.compatibilityStallLastMediaTime = mediaNow;
    ctx.state.compatibilityStallLastAdvanceMs = nowMs;
    ctx.state.compatibilityStallConsecutiveCount = 0;
    ctx.state.compatibilityStallLastProbedMediaTime = null;
    scheduleCompatibilityStallWatchdog();
    return;
  }
  var stallThresholdMs = videoEl.seeking
    ? COMPATIBILITY_SEEK_STALL_THRESHOLD_MS
    : COMPATIBILITY_STALL_THRESHOLD_MS;
  if ((nowMs - (ctx.state.compatibilityStallLastAdvanceMs || nowMs)) >= stallThresholdMs) {
    ctx.state.compatibilityStallLastAdvanceMs = nowMs;
    ctx.state.compatibilityStallConsecutiveCount = (Number(ctx.state.compatibilityStallConsecutiveCount) || 0) + 1;
    if (maybeHandlePendingMediaError('stall-watchdog')) {
      return;
    }
    var pending = ctx.state.compatibilityPendingMediaError;
    var activeSessionId = String(ctx.state.compatibilitySessionId || '');
    if (
      pending
      && pending.sessionId === activeSessionId
      && pending.detected
      && !pending.resolved
      && (nowMs - (pending.detectedAtMs || nowMs)) < COMPATIBILITY_SERVER_PROBE_GRACE_MS
    ) {
      scheduleCompatibilityStallWatchdog();
      return;
    }
    var globalAt = ctx.currentGlobalPlaybackSeconds();
    var lastProbedMedia = ctx.state.compatibilityStallLastProbedMediaTime;
    var alreadyProbedCleanHere = (
      lastProbedMedia !== null
      && lastProbedMedia !== undefined
      && Math.abs(mediaNow - Number(lastProbedMedia)) <= 0.05
    );
    if (alreadyProbedCleanHere) {
      if (!maybeRecoverFromNonCorruptCompatibilityStall(mediaNow, globalAt)) {
        scheduleCompatibilityStallWatchdog();
      }
      return;
    }
    void probeAndRecoverFromCorruptSection('stall-watchdog', globalAt).then(function (recovered) {
      if (recovered) return;
      var lastProbe = ctx.state.compatibilityLastNextPlayableResult;
      if (
        lastProbe
        && lastProbe.sessionId === activeSessionId
        && lastProbe.reason === 'no_media_error_found'
      ) {
        ctx.state.compatibilityStallLastProbedMediaTime = mediaNow;
        if (maybeRecoverFromNonCorruptCompatibilityStall(mediaNow, globalAt)) {
          return;
        }
      }
      scheduleCompatibilityStallWatchdog();
    });
    return;
  }
  scheduleCompatibilityStallWatchdog();
}

function noteCompatibilitySessionMediaError(sessionId, mediaError) {
  if (!mediaError || !mediaError.detected) return;
  var sid = String(sessionId || '');
  if (sid !== String(ctx.state.compatibilitySessionId || '')) return;
  var prev = ctx.state.compatibilityPendingMediaError;
  var detectedAtMs = (prev && prev.sessionId === sid && Number.isFinite(prev.detectedAtMs))
    ? prev.detectedAtMs
    : Date.now();
  ctx.state.compatibilityPendingMediaError = Object.assign(
    { sessionId: sid, detectedAtMs: detectedAtMs },
    mediaError
  );
  if (mediaError.resolved) {
    maybeHandlePendingMediaError('status-poll');
  }
}

function mediaErrorActionKey(sessionId, mediaError) {
  var errAt = mediaError && mediaError.error_at_seconds != null
    ? Number(mediaError.error_at_seconds).toFixed(1)
    : 'unknown';
  return String(sessionId || '') + '|' + errAt;
}

function maybeHandlePendingMediaError(trigger) {
  var pending = ctx.state.compatibilityPendingMediaError;
  if (!pending || !pending.detected || !pending.resolved) return false;
  var sessionId = String(ctx.state.compatibilitySessionId || '');
  if (!sessionId || pending.sessionId !== sessionId) return false;
  var active = ctx.activeQueueItem();
  if (!active || ctx.state.playbackMode !== 'compatibility') return false;
  if (ctx.state.seekRestartInProgress) return false;

  if (!ctx.state.compatibilityHandledMediaErrorKeys) {
    ctx.state.compatibilityHandledMediaErrorKeys = Object.create(null);
  }
  var key = mediaErrorActionKey(sessionId, pending);
  if (ctx.state.compatibilityHandledMediaErrorKeys[key]) return false;

  var globalNow = ctx.currentGlobalPlaybackSeconds();
  var errorAt = Number(pending.error_at_seconds);
  var hasErrorAt = Number.isFinite(errorAt) && errorAt >= 0;
  var encodedEndGlobal = (Number(ctx.state.compatibilityStartSeconds) || 0)
    + (Number(ctx.state.compatibilityEncodedMediaEndSeconds) || 0);
  var forceTrigger = (
    trigger === 'stalled'
    || trigger === 'ended'
    || trigger === 'hls-error'
    || trigger === 'stall-watchdog'
  );
  var nearErrorBoundary = hasErrorAt && globalNow >= (errorAt - 1.5);
  var nearEncodedEdge = encodedEndGlobal > 0 && globalNow >= (encodedEndGlobal - 1.5);
  var blockedBeforeReveal = (
    !ctx.state.compatibilityPlaybackRevealed
    && (Number(ctx.state.compatibilityEncodedMediaEndSeconds) || 0) < (COMPATIBILITY_START_BUFFER_FRAGMENTS * HLS_SEGMENT_DURATION_SECONDS)
  );
  if (!forceTrigger && !nearErrorBoundary && !nearEncodedEdge && !blockedBeforeReveal) {
    return false;
  }

  ctx.state.compatibilityHandledMediaErrorKeys[key] = true;
  ctx.state.compatibilityPendingMediaError = null;
  var effectiveErrorAt = hasErrorAt ? errorAt : globalNow;
  return applyCorruptMediaRecovery(active, {
    errorAtSeconds: effectiveErrorAt,
    resumeAtSeconds: pending.resume_at_seconds,
    prematureEof: Boolean(pending.premature_eof),
    reason: pending.reason || 'corrupt_media_section',
    message: pending.message || '',
    trigger: trigger || 'status-poll',
  });
}

function applyCorruptMediaRecovery(active, info) {
  if (!active) return false;
  var filename = activeVideoFilename(active);
  var errorAt = Number.isFinite(Number(info.errorAtSeconds))
    ? Math.max(0, Number(info.errorAtSeconds))
    : ctx.currentGlobalPlaybackSeconds();
  var resumeAt = info.resumeAtSeconds == null ? NaN : Number(info.resumeAtSeconds);
  var duration = playbackDurationSeconds(
    ctx.els.videoEl ? Number(ctx.els.videoEl.duration) : NaN,
    ctx.state.probeCache && ctx.state.probeCache[active.path || ''] || null,
    'compatibility'
  );
  var hasActiveSession = Boolean(ctx.state.compatibilitySessionId) && info.trigger !== 'session-create-error';
  var minForwardFloor = hasActiveSession
    ? Math.max(
        errorAt,
        Number(ctx.state.compatibilityStartSeconds) || 0,
        ctx.currentGlobalPlaybackSeconds()
      )
    : Math.max(
        errorAt,
        Number.isFinite(Number(info.requestedTargetSeconds)) ? Number(info.requestedTargetSeconds) : 0
      );
  var canSkipForward = (
    !info.prematureEof
    && Number.isFinite(resumeAt)
    && resumeAt > (minForwardFloor + 0.5)
    && (!Number.isFinite(duration) || duration <= 0 || resumeAt < (duration - 0.5))
  );

  var skipCount = Number(ctx.state.compatibilityMediaErrorSkipCount) || 0;
  if (canSkipForward && skipCount >= COMPATIBILITY_MAX_MEDIA_ERROR_SKIPS) {
    canSkipForward = false;
  }

  var toastText = formatCorruptVideoToastMessage({
    filename: filename,
    path: active.path || '',
    errorAtSeconds: errorAt,
    resumeAtSeconds: canSkipForward ? resumeAt : null,
    prematureEof: !canSkipForward,
    unplayableFromStart: Boolean(info.unplayableFromStart),
    formatTime: ctx.formatPlaybackTime,
  });
  showVideoPlaybackErrorToast(toastText);
  ctx.reportVideoDiagnostic({
    level: 'warn',
    message: canSkipForward
      ? 'Skipping corrupted video section to next playable timestamp'
      : 'Video playback reached unrecoverable error section',
    error_at_seconds: errorAt,
    resume_at_seconds: canSkipForward ? resumeAt : null,
    premature_eof: !canSkipForward,
    trigger: info.trigger || '',
    reason: info.reason || '',
    error_detail: info.message || '',
  });

  if (canSkipForward) {
    ctx.state.compatibilityMediaErrorSkipCount = skipCount + 1;
    ctx.state.transportWantsPlay = true;
    ctx.state.pendingAutoplay = true;
    ctx.setStatus(toastText);
    void restartCompatibilityAt(resumeAt, 'corrupt-media-skip', {
      forceSessionRestart: true,
      forceVideoTranscode: true,
    });
    return true;
  }

  ctx.setStatus(toastText);
  clearCompatibilityStallWatchdog();
  clearCompatibilityRecoveryTimer();
  ctx.hideLoadingOverlay();
  if (ctx.els.videoEl && typeof ctx.els.videoEl.pause === 'function') {
    ctx.els.videoEl.pause();
  }
  ctx.state.pendingAutoplay = false;
  ctx.state.transportWantsPlay = false;
  ctx.syncTransportControls();
  return true;
}

async function probeAndRecoverFromCorruptSection(trigger, afterSeconds) {
  var active = ctx.activeQueueItem();
  if (!active || !active.path || ctx.state.playbackMode !== 'compatibility') return false;
  if (ctx.state.compatibilityNextPlayableProbeInFlight || ctx.state.seekRestartInProgress) return false;
  var sessionId = String(ctx.state.compatibilitySessionId || '');
  var syncToken = ctx.state.playbackSyncToken;
  var globalAt = Number.isFinite(Number(afterSeconds)) && Number(afterSeconds) >= 0
    ? Number(afterSeconds)
    : ctx.currentGlobalPlaybackSeconds();
  ctx.state.compatibilityNextPlayableProbeInFlight = true;
  try {
    var backendParts = typeof ctx.videoBackendQueryParts === 'function'
      ? ctx.videoBackendQueryParts(active)
      : ['source=remote'];
    var probePayload = ctx.state.probeCache && ctx.state.probeCache[active.path || ''] || null;
    var durParam = probePayload && Number.isFinite(Number(probePayload.duration_seconds)) && Number(probePayload.duration_seconds) > 0
      ? '&duration_seconds=' + encodeURIComponent(String(probePayload.duration_seconds))
      : '';
    var url = '/video/endpoints/next-playable?path=' + encodeURIComponent(active.path || '')
      + '&path_schema=2&' + backendParts.join('&')
      + '&after_seconds=' + encodeURIComponent(String(globalAt))
      + durParam;
    var response = await fetch(url);
    if (!response.ok) return false;
    var payload = await response.json();
    if (syncToken !== ctx.state.playbackSyncToken) return false;
    if (sessionId && String(ctx.state.compatibilitySessionId || '') !== sessionId) return false;
    var videoEl = ctx.els && ctx.els.videoEl;
    ctx.state.compatibilityLastNextPlayableResult = {
      sessionId: sessionId,
      mediaTime: videoEl ? Number(videoEl.currentTime) : NaN,
      globalTime: globalAt,
      reason: String((payload && payload.reason) || ''),
      atMs: Date.now(),
    };
    if (
      trigger === 'stall-watchdog'
      && videoEl
      && !videoEl.paused
      && !videoEl.ended
      && Number(videoEl.readyState) >= 3
      && Math.abs(ctx.currentGlobalPlaybackSeconds() - globalAt) > 0.5
    ) {
      return false;
    }
    var resumeAt = payload && payload.resume_at_seconds != null ? Number(payload.resume_at_seconds) : null;
    var prematureEof = Boolean(payload && payload.premature_eof);
    if (prematureEof || (Number.isFinite(resumeAt) && resumeAt > globalAt + 0.5)) {
      return applyCorruptMediaRecovery(active, {
        errorAtSeconds: payload && payload.error_at_seconds != null ? Number(payload.error_at_seconds) : globalAt,
        resumeAtSeconds: resumeAt,
        prematureEof: prematureEof,
        reason: payload && payload.reason || 'corrupt_media_section',
        message: payload && payload.message || '',
        trigger: trigger || 'next-playable-probe',
      });
    }
    return false;
  }
  catch (_error) {
    return false;
  }
  finally {
    ctx.state.compatibilityNextPlayableProbeInFlight = false;
  }
}

function clearCompatibilitySessionProgressReport() {
  if (!ctx.state.compatibilitySessionProgressTimer) return;
  window.clearTimeout(ctx.state.compatibilitySessionProgressTimer);
  ctx.state.compatibilitySessionProgressTimer = 0;
}

function compatibilityMediaPlaybackSeconds() {
  if (!ctx.els.videoEl) return 0;
  var mediaTime = Number(ctx.els.videoEl.currentTime);
  return Number.isFinite(mediaTime) && mediaTime >= 0 ? mediaTime : 0;
}

function compatibilityPlaybackState() {
  if (ctx.state.playbackMode !== 'compatibility' || !ctx.state.compatibilitySessionId) return 'unknown';
  if (!ctx.els.videoEl) return ctx.playbackShouldBeRunning() ? 'playing' : 'paused';
  if (ctx.els.videoEl.ended) return 'paused';
  return ctx.els.videoEl.paused ? 'paused' : 'playing';
}

function updateCompatibilityCurrentSegmentIndex() {
  var mediaSeconds = compatibilityMediaPlaybackSeconds();
  if (!Number.isFinite(mediaSeconds) || mediaSeconds < 0) {
    ctx.state.compatibilityCurrentSegmentIndex = 0;
    return;
  }
  ctx.state.compatibilityCurrentSegmentIndex = Math.floor(mediaSeconds / HLS_SEGMENT_DURATION_SECONDS) + 1;
}

function compatibilitySegmentLoadNowMs() {
  if (typeof window !== 'undefined' && window.performance && typeof window.performance.now === 'function') {
    return window.performance.now();
  }
  return Date.now();
}

function compatibilitySegmentLoadKey(data) {
  if (!data || !data.frag || data.frag.sn === 'initSegment') return '';
  if (data.part) return '';
  var segmentNumber = Number(data.frag.sn);
  if (!Number.isFinite(segmentNumber)) return '';
  return String(segmentNumber);
}

function compatibilitySegmentLoadStats(data) {
  if (!data) return null;
  if (data.part && data.part.stats) return data.part.stats;
  if (data.frag && data.frag.stats) return data.frag.stats;
  if (data.stats) return data.stats;
  return null;
}

function compatibilitySegmentLoadDurationMs(data) {
  var stats = compatibilitySegmentLoadStats(data);
  var loading = stats && stats.loading ? stats.loading : null;
  if (!loading) return null;
  var start = Number(loading.start);
  var end = Number(loading.end);
  if (Number.isFinite(start) && Number.isFinite(end) && end >= start) {
    return Math.round(end - start);
  }
  var first = Number(loading.first);
  if (Number.isFinite(start) && Number.isFinite(first) && first >= start) {
    return Math.round(first - start);
  }
  return null;
}

function compatibilitySegmentLoadedAtMs(data) {
  var stats = compatibilitySegmentLoadStats(data);
  var loading = stats && stats.loading ? stats.loading : null;
  var end = loading ? Number(loading.end) : NaN;
  if (Number.isFinite(end) && end >= 0) return end;
  return compatibilitySegmentLoadNowMs();
}

function compatibilitySegmentLoadStartedAtMs(data) {
  var stats = compatibilitySegmentLoadStats(data);
  var loading = stats && stats.loading ? stats.loading : null;
  var start = loading ? Number(loading.start) : NaN;
  if (Number.isFinite(start) && start >= 0) return start;
  var segmentKey = compatibilitySegmentLoadKey(data);
  var pendingStarts = ctx.state.compatibilityPendingSegmentLoadStartMsByKey || null;
  var pendingStartMs = segmentKey && pendingStarts ? Number(pendingStarts[segmentKey]) : NaN;
  if (Number.isFinite(pendingStartMs)) return pendingStartMs;
  return compatibilitySegmentLoadNowMs();
}

function recordCompatibilitySegmentFetchDuration(durationMs) {
  if (!Number.isFinite(durationMs) || durationMs < 0) return;
  var nextCount = (Number(ctx.state.compatibilitySegmentFetchSampleCount) || 0) + 1;
  var priorAverage = Number(ctx.state.compatibilitySegmentFetchAverageMs) || 0;
  ctx.state.compatibilitySegmentFetchAverageMs = ((priorAverage * (nextCount - 1)) + durationMs) / nextCount;
  ctx.state.compatibilitySegmentFetchSampleCount = nextCount;
}

function recordCompatibilitySegmentLoadArrival(startedAtMs, loadedAtMs) {
  if (!Number.isFinite(startedAtMs) || !Number.isFinite(loadedAtMs)) return;
  if (!Number.isFinite(Number(ctx.state.compatibilitySegmentLoadWindowStartMs))) {
    ctx.state.compatibilitySegmentLoadWindowStartMs = startedAtMs;
  }
  var nextCount = (Number(ctx.state.compatibilitySegmentLoadSampleCount) || 0) + 1;
  var windowStartMs = Number(ctx.state.compatibilitySegmentLoadWindowStartMs);
  ctx.state.compatibilitySegmentLoadAverageMs = Math.max(0, loadedAtMs - windowStartMs) / nextCount;
  ctx.state.compatibilitySegmentLoadSampleCount = nextCount;
}

function noteCompatibilityFragmentLoading(data) {
  var segmentKey = compatibilitySegmentLoadKey(data);
  if (!segmentKey) return;
  if (!ctx.state.compatibilityPendingSegmentLoadStartMsByKey) {
    ctx.state.compatibilityPendingSegmentLoadStartMsByKey = Object.create(null);
  }
  ctx.state.compatibilityPendingSegmentLoadStartMsByKey[segmentKey] = compatibilitySegmentLoadNowMs();
}

function noteCompatibilityFragmentLoaded(data) {
  if (!data || !data.frag || data.frag.sn === 'initSegment') return;
  var durationMs = compatibilitySegmentLoadDurationMs(data);
  var startedAtMs = compatibilitySegmentLoadStartedAtMs(data);
  var loadedAtMs = compatibilitySegmentLoadedAtMs(data);
  var segmentKey = compatibilitySegmentLoadKey(data);
  var pendingStarts = ctx.state.compatibilityPendingSegmentLoadStartMsByKey || null;
  var pendingStartMs = segmentKey && pendingStarts ? Number(pendingStarts[segmentKey]) : NaN;
  if (segmentKey && pendingStarts && Object.prototype.hasOwnProperty.call(pendingStarts, segmentKey)) {
    delete pendingStarts[segmentKey];
  }
  if (!Number.isFinite(durationMs)) {
    if (Number.isFinite(pendingStartMs)) {
      durationMs = compatibilitySegmentLoadNowMs() - pendingStartMs;
    }
  }
  recordCompatibilitySegmentFetchDuration(durationMs);
  recordCompatibilitySegmentLoadArrival(startedAtMs, loadedAtMs);
}

function armCompatibilityProgressBurst() {
  ctx.state.compatibilityProgressBurstUntilMs = Date.now() + COMPATIBILITY_PROGRESS_REPORT_BURST_WINDOW_MS;
}

function compatibilitySessionProgressReportDelayMs() {
  if ((ctx.state.compatibilityProgressBurstUntilMs || 0) > Date.now()) {
    return COMPATIBILITY_PROGRESS_REPORT_BURST_MS;
  }
  if (compatibilityMediaPlaybackSeconds() < COMPATIBILITY_PROGRESS_REPORT_STARTUP_SECONDS) {
    return COMPATIBILITY_PROGRESS_REPORT_BURST_MS;
  }
  return COMPATIBILITY_PROGRESS_REPORT_STEADY_MS;
}

function compatibilityProgressReportingActive(expectedSessionId, expectedSyncToken) {
  if (!ctx.state.paneActive) return false;
  if (!ctx.state.compatibilitySessionId) return false;
  if (ctx.state.playbackMode !== 'compatibility') return false;
  if (expectedSessionId && ctx.state.compatibilitySessionId !== expectedSessionId) return false;
  if (Number.isFinite(expectedSyncToken) && ctx.state.playbackSyncToken !== expectedSyncToken) return false;
  var active = ctx.activeQueueItem();
  return Boolean(active && active.path && ctx.state.compatibilitySessionPath === active.path);
}

function scheduleCompatibilitySessionProgressReport(delayMs, options) {
  clearCompatibilitySessionProgressReport();
  if (!compatibilityProgressReportingActive()) return;
  var normalizedDelay = Number.isFinite(Number(delayMs))
    ? Math.max(0, Number(delayMs))
    : compatibilitySessionProgressReportDelayMs();
  var expectedSessionId = options && options.expectedSessionId
    ? String(options.expectedSessionId)
    : String(ctx.state.compatibilitySessionId || '');
  var expectedSyncToken = Number.isFinite(Number(options && options.expectedSyncToken))
    ? Number(options.expectedSyncToken)
    : ctx.state.playbackSyncToken;
  ctx.state.compatibilitySessionProgressTimer = window.setTimeout(function () {
    ctx.state.compatibilitySessionProgressTimer = 0;
    void reportCompatibilitySessionProgress(options && options.reason ? options.reason : 'timer', {
      reschedule: options && options.reschedule !== false,
      expectedSessionId: expectedSessionId,
      expectedSyncToken: expectedSyncToken,
    });
  }, normalizedDelay);
}

function requestCompatibilitySessionProgressReport(reason, options) {
  var immediate = !options || options.immediate !== false;
  if (options && options.burst) armCompatibilityProgressBurst();
  if (!compatibilityProgressReportingActive()) return;
  if (!immediate && ctx.state.compatibilitySessionProgressTimer) return;
  if (ctx.state.compatibilitySessionProgressRequestInFlight) {
    if (immediate) {
      ctx.state.compatibilitySessionProgressPendingImmediate = true;
    }
    return;
  }
  scheduleCompatibilitySessionProgressReport(
    immediate ? 0 : compatibilitySessionProgressReportDelayMs(),
    {
      reason: reason || 'event',
      reschedule: options && options.reschedule === false ? false : true,
      expectedSessionId: ctx.state.compatibilitySessionId || '',
      expectedSyncToken: ctx.state.playbackSyncToken,
    }
  );
}

function staleProgressPayloadTargetsLocalSession(payload, expectedSessionId) {
  if (!payload || payload.updated !== false) return false;
  var localSessionId = String(ctx.state.compatibilitySessionId || '');
  var payloadSessionId = payload && payload.session_id ? String(payload.session_id) : '';
  var targetSessionId = expectedSessionId
    ? String(expectedSessionId)
    : localSessionId;
  if (!localSessionId || !payloadSessionId || payloadSessionId !== localSessionId) return false;
  if (targetSessionId && payloadSessionId !== targetSessionId) return false;
  return true;
}

async function reportCompatibilitySessionProgress(reason, options) {
  var expectedSessionId = options && options.expectedSessionId ? String(options.expectedSessionId) : '';
  var expectedSyncToken = Number.isFinite(Number(options && options.expectedSyncToken))
    ? Number(options.expectedSyncToken)
    : ctx.state.playbackSyncToken;
  if (!compatibilityProgressReportingActive(expectedSessionId, expectedSyncToken)) {
    return false;
  }
  if (ctx.state.compatibilitySessionProgressRequestInFlight) {
    if (!options || options.immediate !== false) {
      ctx.state.compatibilitySessionProgressPendingImmediate = true;
    }
    return false;
  }
  ctx.state.compatibilitySessionProgressRequestInFlight = true;
  var body = 'id=' + encodeURIComponent(ctx.state.compatibilitySessionId || '')
    + '&client_id=' + encodeURIComponent(ctx.state.videoClientId || '')
    + '&playback_seconds=' + encodeURIComponent(String(ctx.currentGlobalPlaybackSeconds()))
    + '&playback_media_seconds=' + encodeURIComponent(String(compatibilityMediaPlaybackSeconds()))
    + '&playback_state=' + encodeURIComponent(compatibilityPlaybackState())
    + '&playback_sync_token=' + encodeURIComponent(String(ctx.state.playbackSyncToken));
  try {
    var response = await fetch('/video/endpoints/session/progress', {
      method: 'POST',
      headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8'},
      body: body,
    });
    if (!response.ok) return false;
    var payload = await response.json();
    if (payload && payload.updated === false) {
      if (staleProgressPayloadTargetsLocalSession(payload, expectedSessionId)) {
        handleMissingCompatibilitySession(String(payload.session_id || ''), payload, null);
      }
      return false;
    }
    ctx.reportVideoDiagnostic({
      level: 'debug',
      message: 'Compatibility session progress reported',
      report_reason: reason || '',
      client_id: ctx.state.videoClientId || '',
      playback_seconds: ctx.currentGlobalPlaybackSeconds(),
      playback_media_seconds: compatibilityMediaPlaybackSeconds(),
      playback_state: compatibilityPlaybackState(),
      playback_sync_token: ctx.state.playbackSyncToken,
    });
    return true;
  }
  catch (_error) {
    return false;
  }
  finally {
    ctx.state.compatibilitySessionProgressRequestInFlight = false;
    if (ctx.state.compatibilitySessionProgressPendingImmediate) {
      ctx.state.compatibilitySessionProgressPendingImmediate = false;
      requestCompatibilitySessionProgressReport('pending-immediate', {burst: false});
    }
    else if (options && options.reschedule !== false) {
      scheduleCompatibilitySessionProgressReport(undefined, {
        reason: 'timer',
        reschedule: true,
        expectedSessionId: ctx.state.compatibilitySessionId || '',
        expectedSyncToken: ctx.state.playbackSyncToken,
      });
    }
  }
}

function destroyHlsController() {
  clearCompatibilityManifestStallTimer();
  if (ctx.state.hlsController && typeof ctx.state.hlsController.destroy === 'function') {
    ctx.state.hlsController.destroy();
  }
  ctx.state.hlsController = null;
}

function clearCompatibilityManifestStallTimer() {
  if (!ctx.state.compatibilityManifestStallTimer) return;
  window.clearTimeout(ctx.state.compatibilityManifestStallTimer);
  ctx.state.compatibilityManifestStallTimer = 0;
}

function clearCompatibilityRecoveryTimer() {
  ctx.state.compatibilityRecoveryScheduled = false;
  ctx.state.compatibilityRecoveryForceVideoTranscode = false;
  ctx.state.compatibilityRecoveryForceAudioTranscode = false;
  ctx.state.compatibilityRecoveryFallbackKey = '';
  if (!ctx.state.compatibilityRecoveryTimer) return;
  window.clearTimeout(ctx.state.compatibilityRecoveryTimer);
  ctx.state.compatibilityRecoveryTimer = 0;
}

function resetCompatibilityRecoveryState() {
  ctx.state.compatibilityRecoveryAttempts = 0;
  ctx.state.compatibilityForcedVideoTranscodeRetryKeys = Object.create(null);
  ctx.state.compatibilityForcedAudioTranscodeRetryKeys = Object.create(null);
  ctx.state.compatibilityRecoveryForceVideoTranscode = false;
  ctx.state.compatibilityRecoveryForceAudioTranscode = false;
  ctx.state.compatibilityRecoveryFallbackKey = '';
  clearCompatibilityRecoveryTimer();
}

function compatibilityRecoveryDelayMs() {
  var attempt = Math.max(0, Number(ctx.state.compatibilityRecoveryAttempts) || 0);
  return Math.min(
    COMPATIBILITY_RECOVERY_MAX_DELAY_MS,
    Math.round(COMPATIBILITY_RECOVERY_MIN_DELAY_MS * Math.pow(1.6, Math.min(attempt, 12)))
  );
}

function isStaleOrMissingSegmentHlsError(data) {
  if (!data) return false;
  if (
    data.details === 'fragLoadError'
    || data.details === 'fragLoadTimeOut'
    || data.details === 'levelLoadError'
    || data.details === 'levelLoadTimeOut'
    || data.details === 'manifestLoadError'
    || data.details === 'manifestLoadTimeOut'
    || data.details === 'manifestParsingError'
  ) {
    return true;
  }
  var reason = String(data.reason || (data.error && data.error.message) || '');
  return reason.indexOf('404') >= 0 || reason.indexOf('Not Found') >= 0;
}

function hlsErrorAssetUrl(data) {
  if (data && data.frag && data.frag.url) return String(data.frag.url);
  if (data && data.context && data.context.url) return String(data.context.url);
  return '';
}

function compatibilitySessionMissingMessage(statusPayload) {
  var sessionState = statusPayload && statusPayload.session_state
    ? String(statusPayload.session_state)
    : '';
  var sessionStateMessage = statusPayload && statusPayload.session_state_message
    ? String(statusPayload.session_state_message)
    : '';
  if (sessionStateMessage) return sessionStateMessage;
  if (sessionState === 'stopped') return 'Video session was stopped.';
  if (sessionState === 'expired') return 'Video session expired after being idle.';
  if (sessionState === 'evicted') return 'Video session was evicted to free server capacity.';
  return 'Video session is no longer available.';
}

function clearLocalCompatibilitySessionState() {
  var sessionId = ctx.state.compatibilitySessionId || '';
  clearCompatibilitySessionStatusPoll();
  clearCompatibilitySessionProgressReport();
  clearCompatibilityStallWatchdog();
  clearCompatibilityRecoveryTimer();
  ctx.state.compatibilityPendingMediaError = null;
  ctx.state.compatibilityNextPlayableProbeInFlight = false;
  ctx.state.compatibilitySessionProgressPendingImmediate = false;
  ctx.state.compatibilityProgressBurstUntilMs = 0;
  ctx.state.compatibilitySessionId = '';
  ctx.state.compatibilitySessionPath = '';
  ctx.state.compatibilitySessionServerState = '';
  ctx.state.compatibilityAudioStreamIndex = null;
  ctx.state.compatibilitySessionBurnedInSubtitleStreamIndex = null;
  ctx.state.compatibilitySessionVideoMode = '';
  ctx.state.compatibilitySessionVideoModeReason = '';
  ctx.state.compatibilitySessionAudioMode = '';
  ctx.state.compatibilitySessionAudioModeReason = '';
  ctx.state.compatibilitySegmentDurationSeconds = 0;
  ctx.state.compatibilityEncodedMediaStartSeconds = 0;
  ctx.state.compatibilityEncodedMediaEndSeconds = 0;
  ctx.state.compatibilityEncodedRanges = [];
  ctx.state.compatibilityVirtualVod = false;
  ctx.state.compatibilitySubtitleStreamIndex = null;
  resetCompatibilityFragmentLoopState();
  destroyHlsController();
  return sessionId;
}

async function pollMissingCompatibilitySessionStatus(sessionId) {
  var normalizedSessionId = String(sessionId || '');
  if (!normalizedSessionId) return null;
  try {
    var response = await fetch('/video/endpoints/status?id=' + encodeURIComponent(normalizedSessionId));
    if (!response.ok) return null;
    var payload = await response.json();
    var sessions = payload && Array.isArray(payload.active_sessions) ? payload.active_sessions : [];
    if (sessions.length && sessions[0] && sessions[0].session_id === normalizedSessionId) {
      return {
        missing: false,
        payload: sessions[0],
      };
    }
    return {
      missing: true,
      payload: payload || null,
    };
  }
  catch (_error) {
    return null;
  }
}

function handleMissingCompatibilitySession(sessionId, statusPayload, data) {
  var active = ctx.activeQueueItem();
  if (!active) return false;
  var message = compatibilitySessionMissingMessage(statusPayload);
  clearLocalCompatibilitySessionState();
  ctx.state.pendingAutoplay = false;
  ctx.state.transportWantsPlay = false;
  ctx.state.seekRestartInProgress = false;
  ctx.state.requestedSeekSeconds = null;
  ctx.reportVideoDiagnostic({
    level: 'warn',
    message: 'Compatibility session missing for this browser',
    session_id: sessionId || '',
    session_state: statusPayload && statusPayload.session_state ? String(statusPayload.session_state) : '',
    session_state_message: message,
    hls_details: data && data.details || '',
    hls_reason: data && (data.reason || data.error && data.error.message) || '',
    hls_url: hlsErrorAssetUrl(data),
  });
  failCompatibilityPlayback(
    active,
    message,
    'Compatibility playback stopped: ' + message
  );
  return true;
}

function compatibilityForcedTranscodeRetryKey(itemPath, targetSeconds) {
  var path = String(itemPath || '');
  var seconds = Math.max(0, Number(targetSeconds) || 0).toFixed(3);
  return path + '|' + seconds;
}

function compatibilityForcedVideoTranscodeRetryKey(itemPath, targetSeconds) {
  return compatibilityForcedTranscodeRetryKey(itemPath, targetSeconds);
}

function compatibilityForcedAudioTranscodeRetryKey(itemPath, targetSeconds) {
  return compatibilityForcedTranscodeRetryKey(itemPath, targetSeconds);
}

function scheduleCompatibilityRecovery(reason, targetSeconds, data, options) {
  var active = ctx.activeQueueItem();
  if (!active || !ctx.state.compatibilityAvailable) return false;
  if (ctx.state.compatibilityRecoveryTimer || ctx.state.compatibilityRecoveryScheduled) return false;
  if (ctx.state.seekRestartInProgress) return false;
  var maxRecoveryAttempts = 5;
  if (ctx.state.compatibilityRecoveryAttempts >= maxRecoveryAttempts) {
    failCompatibilityPlayback(
      active,
      'Compatibility playback could not be recovered after repeated attempts.',
      'Compatibility playback failed after repeated recovery attempts.'
    );
    return false;
  }

  ctx.state.compatibilityRecoveryAttempts += 1;
  ctx.state.compatibilityRecoveryScheduled = true;
  ctx.state.transportWantsPlay = true;
  ctx.state.pendingAutoplay = true;
  ctx.state.compatibilityRecoveryForceVideoTranscode = Boolean(
    options && options.forceVideoTranscode
  );
  ctx.state.compatibilityRecoveryForceAudioTranscode = Boolean(
    options && options.forceAudioTranscode
  );
  ctx.state.compatibilityRecoveryFallbackKey = options && options.fallbackKey
    ? String(options.fallbackKey)
    : '';

  var resumeSeconds = Number.isFinite(Number(targetSeconds)) && Number(targetSeconds) >= 0
    ? Number(targetSeconds)
    : ctx.currentGlobalPlaybackSeconds();
  var delayMs = compatibilityRecoveryDelayMs();

  ctx.showLoadingOverlay({
    title: ctx.activeItemTitle(active),
    meta: 'Recovering compatibility playback...',
    progress: 0.5,
  });
  ctx.setStatus('Recovering compatibility playback (attempt ' + String(ctx.state.compatibilityRecoveryAttempts) + ').');
  ctx.reportVideoDiagnostic({
    level: 'warn',
    message: 'Compatibility playback recovery scheduled',
    recovery_reason: reason || '',
    recovery_attempt: ctx.state.compatibilityRecoveryAttempts,
    recovery_delay_ms: delayMs,
    resume_time: resumeSeconds,
    force_video_transcode: ctx.state.compatibilityRecoveryForceVideoTranscode ? '1' : '0',
    force_audio_transcode: ctx.state.compatibilityRecoveryForceAudioTranscode ? '1' : '0',
    hls_details: data && data.details || '',
    hls_reason: data && (data.reason || data.error && data.error.message) || '',
    hls_url: data && data.frag && data.frag.url ? data.frag.url : (data && data.context && data.context.url ? data.context.url : ''),
  });

  ctx.state.compatibilityRecoveryTimer = window.setTimeout(function () {
    var restartForceVideoTranscode = Boolean(ctx.state.compatibilityRecoveryForceVideoTranscode);
    var restartForceAudioTranscode = Boolean(ctx.state.compatibilityRecoveryForceAudioTranscode);
    ctx.state.compatibilityRecoveryTimer = 0;
    ctx.state.compatibilityRecoveryScheduled = false;
    ctx.state.compatibilityRecoveryForceVideoTranscode = false;
    ctx.state.compatibilityRecoveryForceAudioTranscode = false;
    ctx.state.compatibilityRecoveryFallbackKey = '';
    if (!ctx.activeQueueItem() || !ctx.state.compatibilityAvailable) return;
    void restartCompatibilityAt(resumeSeconds, reason || 'auto-recovery', {
      forceVideoTranscode: restartForceVideoTranscode,
      forceAudioTranscode: restartForceAudioTranscode,
    });
  }, delayMs);
  return true;
}

function scheduleCompatibilityCopyFallback(kind, reason, targetSeconds, data) {
  var isVideo = kind === 'video';
  var active = ctx.activeQueueItem();
  if (!active || !active.path) return false;
  var modeField = isVideo ? 'compatibilitySessionVideoMode' : 'compatibilitySessionAudioMode';
  var expectedMode = isVideo ? 'video_copy' : 'audio_copy';
  if (ctx.state[modeField] !== expectedMode) return false;
  var keysField = isVideo
    ? 'compatibilityForcedVideoTranscodeRetryKeys'
    : 'compatibilityForcedAudioTranscodeRetryKeys';
  if (!ctx.state[keysField]) {
    ctx.state[keysField] = Object.create(null);
  }
  var fallbackKey = compatibilityForcedTranscodeRetryKey(active.path || '', targetSeconds);
  if (ctx.state[keysField][fallbackKey]) {
    ctx.reportVideoDiagnostic({
      level: 'warn',
      message: isVideo
        ? 'Compatibility video-copy fallback suppressed after prior forced transcode retry'
        : 'Compatibility audio-copy fallback suppressed after prior forced audio transcode retry',
      recovery_reason: reason || '',
      resume_time: Number(targetSeconds) || 0,
      fallback_key: fallbackKey,
    });
    return false;
  }
  var recoveryOpts = {fallbackKey: fallbackKey};
  recoveryOpts[isVideo ? 'forceVideoTranscode' : 'forceAudioTranscode'] = true;
  if (!scheduleCompatibilityRecovery(reason, targetSeconds, data, recoveryOpts)) return false;
  ctx.state[keysField][fallbackKey] = true;
  ctx.setStatus(
    isVideo
      ? 'Compatibility playback copy mode failed; retrying with video transcode.'
      : 'Compatibility playback audio copy mode failed; retrying with audio transcode.'
  );
  ctx.reportVideoDiagnostic({
    level: 'warn',
    message: isVideo
      ? 'Compatibility video-copy fallback scheduled'
      : 'Compatibility audio-copy fallback scheduled',
    recovery_reason: reason || '',
    resume_time: Number(targetSeconds) || 0,
    fallback_key: fallbackKey,
  });
  return true;
}

function scheduleCompatibilityVideoCopyFallback(reason, targetSeconds, data) {
  return scheduleCompatibilityCopyFallback('video', reason, targetSeconds, data);
}

function scheduleCompatibilityAudioCopyFallback(reason, targetSeconds, data) {
  return scheduleCompatibilityCopyFallback('audio', reason, targetSeconds, data);
}

function isMediaSourceEndedBufferError(data) {
  if (!data) return false;
  var details = String(data.details || '');
  if (details !== 'bufferAppendingError' && details !== 'bufferAppendError') return false;
  var reasonText = String(data.reason || (data.error && data.error.message) || '');
  return /MediaSource readyState:\s*ended/i.test(reasonText);
}

async function handleCompatibilityHlsError(data) {
  if (!data) return;
  var active = ctx.activeQueueItem();
  if (!active || ctx.state.playbackMode !== 'compatibility') return;
  if (!hlsErrorTargetsCurrentSession(data)) return;

  if (!data.fatal) {
    if (!isMediaSourceEndedBufferError(data)) return;
    if (ctx.state.seekRestartInProgress) return;
    if (typeof ctx.playbackShouldBeRunning === 'function' && !ctx.playbackShouldBeRunning()) return;
    var liveGlobalSeconds = ctx.currentGlobalPlaybackSeconds();
    var mediaNow = ctx.els && ctx.els.videoEl ? Number(ctx.els.videoEl.currentTime) : NaN;
    if (Number.isFinite(mediaNow) && mediaNow > 0 && Number.isFinite(liveGlobalSeconds) && liveGlobalSeconds >= 0) {
      ctx.state.compatibilityLastBufferErrorResumeSeconds = liveGlobalSeconds;
    }
    var resumeSeconds = (
      Number.isFinite(Number(ctx.state.compatibilityLastBufferErrorResumeSeconds))
      && Number(ctx.state.compatibilityLastBufferErrorResumeSeconds) > 0
      && (!Number.isFinite(mediaNow) || mediaNow <= 0)
    )
      ? Number(ctx.state.compatibilityLastBufferErrorResumeSeconds)
      : liveGlobalSeconds;
    if (ctx.state.compatibilityRecoveryScheduled || ctx.state.compatibilityRecoveryTimer) {
      return;
    }
    if (ctx.state.hlsController && typeof ctx.state.hlsController.stopLoad === 'function') {
      try {
        ctx.state.hlsController.stopLoad();
      }
      catch (_stopErr) {
        // Ignore stopLoad errors while tearing down a broken MediaSource.
      }
    }
    if (maybeHandlePendingMediaError('hls-error')) {
      return;
    }
    if (scheduleCompatibilityVideoCopyFallback('hls-media-copy-fallback', resumeSeconds, data)) {
      return;
    }
    if (scheduleCompatibilityAudioCopyFallback('hls-media-audio-copy-fallback', resumeSeconds, data)) {
      return;
    }
    scheduleCompatibilityRecovery('hls-buffer-append-ended', resumeSeconds, data, {
      forceVideoTranscode: ctx.state.compatibilitySessionVideoMode === 'video_copy',
    });
    return;
  }

  if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
    if (isStaleOrMissingSegmentHlsError(data)) {
      var localSessionId = String(ctx.state.compatibilitySessionId || '');
      var missingStatus = await pollMissingCompatibilitySessionStatus(localSessionId);
      if (missingStatus && missingStatus.missing) {
        handleMissingCompatibilitySession(localSessionId, missingStatus.payload, data);
        return;
      }
      var recoveryReason = (
        data.details === 'manifestLoadError'
        || data.details === 'manifestLoadTimeOut'
        || data.details === 'manifestParsingError'
      )
        ? 'hls-manifest-load-error'
        : 'hls-missing-segment';
      scheduleCompatibilityRecovery(recoveryReason, ctx.currentGlobalPlaybackSeconds(), data);
      return;
    }
    ctx.setStatus('Compatibility playback hit a network error; retrying the stream.');
    if (ctx.state.hlsController) {
      ctx.state.hlsController.startLoad();
      ctx.resyncSubtitleTrackAfterHlsRecovery('network-error', data);
    }
    return;
  }

  if (data.type === Hls.ErrorTypes.MEDIA_ERROR) {
    if (maybeHandlePendingMediaError('hls-error')) {
      return;
    }
    if (scheduleCompatibilityVideoCopyFallback('hls-media-copy-fallback', ctx.currentGlobalPlaybackSeconds(), data)) {
      return;
    }
    if (scheduleCompatibilityAudioCopyFallback('hls-media-audio-copy-fallback', ctx.currentGlobalPlaybackSeconds(), data)) {
      return;
    }
    var recoveredBySkip = await probeAndRecoverFromCorruptSection('hls-error', ctx.currentGlobalPlaybackSeconds());
    if (recoveredBySkip) return;
    ctx.setStatus('Compatibility playback hit a media error; attempting recovery.');
    if (ctx.state.hlsController) {
      ctx.state.hlsController.recoverMediaError();
      ctx.resyncSubtitleTrackAfterHlsRecovery('media-error', data);
    }
    return;
  }

  if (maybeHandlePendingMediaError('hls-error')) {
    return;
  }
  var recoveredFatalBySkip = await probeAndRecoverFromCorruptSection('hls-error', ctx.currentGlobalPlaybackSeconds());
  if (recoveredFatalBySkip) return;
  scheduleCompatibilityRecovery('hls-fatal-error', ctx.currentGlobalPlaybackSeconds(), data);
}

function resetCompatibilityFragmentLoopState() {
  ctx.state.compatibilityFragmentLoopMediaTime = null;
  ctx.state.compatibilityFragmentLoopRepeatCount = 0;
  ctx.state.compatibilityFragmentLoopSeenSns = Object.create(null);
  ctx.state.compatibilityFragmentLoopLastNudgeMediaTime = null;
}

function resetCompatibilityBufferState() {
  ctx.state.compatibilityBufferedFragmentCount = 0;
  ctx.state.compatibilityPlaylistSegmentCount = 0;
  ctx.state.compatibilityCurrentSegmentIndex = 0;
  ctx.state.compatibilityLoadedSegmentMinIndex = 0;
  ctx.state.compatibilityLoadedSegmentMaxIndex = 0;
  ctx.state.compatibilityLoadedSegmentIndicesByKey = Object.create(null);
  ctx.state.compatibilityPendingSegmentLoadStartMsByKey = Object.create(null);
  ctx.state.compatibilitySegmentLoadSampleCount = 0;
  ctx.state.compatibilitySegmentLoadAverageMs = 0;
  ctx.state.compatibilitySegmentLoadWindowStartMs = NaN;
  ctx.state.compatibilitySegmentFetchSampleCount = 0;
  ctx.state.compatibilitySegmentFetchAverageMs = 0;
  ctx.state.compatibilityPlaybackRevealed = false;
  ctx.state.compatibilityPlaybackRevealPending = false;
  ctx.state.compatibilitySubtitleWaitStageActive = false;
  ctx.state.compatibilityLastBufferErrorResumeSeconds = null;
  resetCompatibilityFragmentLoopState();
}

function compatibilitySeekableRanges() {
  if (!ctx.els.videoEl || !ctx.els.videoEl.seekable) return [];
  return ctx.mediaRangesSummary(ctx.els.videoEl.seekable);
}

function compatibilityBufferedRanges() {
  if (!ctx.els.videoEl || !ctx.els.videoEl.buffered) return [];
  return ctx.mediaRangesSummary(ctx.els.videoEl.buffered);
}

function noteEncodedMediaEndFromFragment(data) {
  if (ctx.state.compatibilityVirtualVod) return;
  if (!data || !data.frag || data.frag.sn === 'initSegment') return;
  var sequence = Number(data.frag.sn);
  if (!Number.isFinite(sequence) || sequence < 0) return;
  var fragmentEnd = (sequence + 1) * HLS_SEGMENT_DURATION_SECONDS;
  if (fragmentEnd > (ctx.state.compatibilityEncodedMediaEndSeconds || 0)) {
    ctx.state.compatibilityEncodedMediaEndSeconds = fragmentEnd;
  }
}

function compatibilityStartBufferReady() {
  return ctx.state.compatibilityBufferedFragmentCount >= COMPATIBILITY_START_BUFFER_FRAGMENTS;
}

function compatibilityBufferedSecondsAhead() {
  if (!ctx.els.videoEl || !ctx.els.videoEl.buffered || ctx.els.videoEl.buffered.length === 0) return 0;
  try {
    var currentTime = Number(ctx.els.videoEl.currentTime);
    if (!Number.isFinite(currentTime) || currentTime < 0) return 0;
    return Math.max(0, ctx.els.videoEl.buffered.end(ctx.els.videoEl.buffered.length - 1) - currentTime);
  }
  catch (_error) {
    return 0;
  }
}

async function waitForCompatibilityStartupSubtitles(surfaceSyncToken, reason) {
  var active = ctx.activeQueueItem();
  if (!active || ctx.state.playbackMode !== 'compatibility') return;
  if (!ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) return;
  if (ctx.state.seekRestartInProgress) return;
  var probePayload = ctx.state.probeCache[active.path || ''] || null;
  if (!ctx.subtitlesEnabledForItem(active, probePayload)) return;
  if (ctx.selectedBurnedInSubtitleStreamIndex(active, probePayload) !== null) return;
  var fetchStartSeconds = Math.max(0, ctx.state.compatibilityStartSeconds || 0);
  var streamIndex = ctx.resolvedSubtitleStreamIndex(active, probePayload);
  if (ctx.subtitlesAreMounted(active, streamIndex, fetchStartSeconds)) return;
  showCompatibilitySubtitleWaitStage(active);
  try {
    await ctx.ensureStartupSubtitleWindowForPlayback(active, probePayload, fetchStartSeconds, {
      windowStatus: fetchStartSeconds > 0 ? 'seek' : 'startup',
      playbackSyncToken: surfaceSyncToken,
    });
  }
  catch (error) {
    ctx.reportVideoDiagnostic({
      level: 'error',
      message: 'Startup subtitle extraction failed',
      error_message: error && error.message ? String(error.message) : 'unknown',
      subtitle_stream_index: streamIndex,
      playback_sync_token: surfaceSyncToken,
    });
    if (typeof ctx.showSubtitleFailureState === 'function') {
      ctx.showSubtitleFailureState({
        title: 'Subtitle loading failed',
        meta: 'The selected subtitle track could not be extracted for the startup playback window.',
      });
    }
    ctx.setStatus('Subtitle extraction failed.');
    ctx.setPlaybackSummary(ctx.activeItemTitle(active), 'Selected subtitle track could not be converted to WebVTT.');
  }
}

function showCompatibilitySubtitleWaitStage(item) {
  if (!item) return;
  if (typeof ctx.clearSubtitleFailureState === 'function') ctx.clearSubtitleFailureState();
  ctx.state.compatibilitySubtitleWaitStageActive = true;
  var overlay = ctx.loadingOverlayCopy(
    item,
    COMPATIBILITY_SUBTITLE_WAIT_META,
    0.84
  );
  overlay.title = 'Waiting for subtitles';
  overlay.reason = 'subtitle-wait';
  ctx.showLoadingOverlay(overlay);
  ctx.setPlaybackSummary(
    ctx.activeItemTitle(item),
    COMPATIBILITY_SUBTITLE_WAIT_META
  );
  ctx.setStatus('Waiting for subtitles to finish loading.');
}

async function revealCompatibilityPlaybackWhenReady(title, surfaceSyncToken, reason) {
  try {
    await waitForCompatibilityStartupSubtitles(surfaceSyncToken, reason || 'hls-buffer-ready');
  }
  finally {
    if (ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) {
      ctx.state.compatibilityPlaybackRevealPending = false;
    }
  }
  if (ctx.state.playbackMode !== 'compatibility' || !ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) return;
  if (ctx.state.compatibilityPlaybackRevealed) return;
  ctx.state.compatibilityPlaybackRevealed = true;
  ctx.hideLoadingOverlay();
  if (typeof ctx.syncTransportControls === 'function') {
    ctx.syncTransportControls();
  }
  ctx.setStatus('Compatibility playback session is ready.');
  if (ctx.state.compatibilityStartSeconds > 0) {
    ctx.setStatus('Compatibility playback session is ready at ' + ctx.formatPlaybackTime(ctx.state.compatibilityStartSeconds) + '.');
  }
  ctx.reportVideoDiagnostic({
    level: 'info',
    message: 'Compatibility playback buffer ready',
    reveal_reason: reason || '',
    buffered_fragments: ctx.state.compatibilityBufferedFragmentCount,
    buffered_seconds_ahead: compatibilityBufferedSecondsAhead(),
    source_start_seconds: ctx.state.compatibilityStartSeconds,
  });
  ctx.reportPlaybackTiming('buffer_ready', {
    reveal_reason: reason || '',
    buffered_fragments: ctx.state.compatibilityBufferedFragmentCount,
    buffered_seconds_ahead: compatibilityBufferedSecondsAhead(),
  });
  if (ctx.state.pendingAutoplay) ctx.requestVideoPlay();
  ctx.ensureSubtitlesAfterPlaybackReady(reason || 'hls-buffer-ready');
}

function maybeRevealCompatibilityPlayback(title, surfaceSyncToken, reason) {
  if (ctx.state.playbackMode !== 'compatibility' || !ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) return;
  if (ctx.state.compatibilityPlaybackRevealed || ctx.state.compatibilityPlaybackRevealPending) return;
  if (!compatibilityStartBufferReady()) return;
  ctx.state.compatibilityPlaybackRevealPending = true;
  void revealCompatibilityPlaybackWhenReady(title, surfaceSyncToken, reason);
}

function maybeRecoverFromCompatibilityFragmentLoop(data) {
  var videoEl = ctx.els && ctx.els.videoEl;
  if (
    !videoEl
    || typeof ctx.playbackShouldBeRunning !== 'function'
    || !ctx.playbackShouldBeRunning()
    || videoEl.paused
    || videoEl.ended
    || ctx.state.seekRestartInProgress
    || !ctx.state.compatibilityPlaybackRevealed
    || ctx.state.compatibilityRecoveryScheduled
  ) {
    resetCompatibilityFragmentLoopState();
    return false;
  }
  var readyState = Number(videoEl.readyState);
  if (Number.isFinite(readyState) && readyState >= 3) {
    resetCompatibilityFragmentLoopState();
    return false;
  }
  if (!data || !data.frag || data.frag.sn === 'initSegment') return false;
  var sn = Number(data.frag.sn);
  if (!Number.isFinite(sn) || sn < 0) return false;
  var mediaNow = Number(videoEl.currentTime);
  if (!Number.isFinite(mediaNow) || mediaNow < 0) return false;

  if (
    ctx.state.compatibilityFragmentLoopMediaTime === null
    || ctx.state.compatibilityFragmentLoopMediaTime === undefined
    || Math.abs(mediaNow - Number(ctx.state.compatibilityFragmentLoopMediaTime)) > 0.05
  ) {
    ctx.state.compatibilityFragmentLoopMediaTime = mediaNow;
    ctx.state.compatibilityFragmentLoopRepeatCount = 0;
    ctx.state.compatibilityFragmentLoopSeenSns = Object.create(null);
    ctx.state.compatibilityFragmentLoopSeenSns[String(sn)] = true;
    return false;
  }

  if (!ctx.state.compatibilityFragmentLoopSeenSns) {
    ctx.state.compatibilityFragmentLoopSeenSns = Object.create(null);
  }
  if (!ctx.state.compatibilityFragmentLoopSeenSns[String(sn)]) {
    ctx.state.compatibilityFragmentLoopSeenSns[String(sn)] = true;
    return false;
  }

  ctx.state.compatibilityFragmentLoopRepeatCount = (Number(ctx.state.compatibilityFragmentLoopRepeatCount) || 0) + 1;
  if (ctx.state.compatibilityFragmentLoopRepeatCount < COMPATIBILITY_FRAGMENT_LOOP_REPEAT_THRESHOLD) {
    return false;
  }

  var bufferedRanges = compatibilityBufferedRanges();
  var nudgeRange = null;
  for (var i = 0; i < bufferedRanges.length; i += 1) {
    var range = bufferedRanges[i];
    if (!range) continue;
    var rStart = Number(range.start);
    var rEnd = Number(range.end);
    if (
      Number.isFinite(rStart)
      && Number.isFinite(rEnd)
      && rEnd > rStart + 0.1
      && rStart > mediaNow + 0.05
      && (rStart - mediaNow) <= COMPATIBILITY_FRAGMENT_LOOP_MAX_NUDGE_HOLE_SECONDS
    ) {
      nudgeRange = range;
      break;
    }
  }
  var lastNudge = ctx.state.compatibilityFragmentLoopLastNudgeMediaTime;
  if (
    nudgeRange
    && (lastNudge === null || lastNudge === undefined || Math.abs(mediaNow - Number(lastNudge)) > 0.25)
  ) {
    var nudgeTarget = Number(nudgeRange.start) + 0.05;
    ctx.state.compatibilityFragmentLoopLastNudgeMediaTime = mediaNow;
    ctx.state.compatibilityFragmentLoopMediaTime = nudgeTarget;
    ctx.state.compatibilityFragmentLoopRepeatCount = 0;
    ctx.state.compatibilityFragmentLoopSeenSns = Object.create(null);
    ctx.reportVideoDiagnostic({
      level: 'warn',
      message: 'Compatibility fragment-reload stall nudged past buffer hole',
      media_time: mediaNow,
      nudge_target_media_time: nudgeTarget,
      repeated_sn: sn,
      ready_state: readyState,
      media_buffered: bufferedRanges,
    });
    videoEl.currentTime = nudgeTarget;
    return true;
  }

  var nowMs = Date.now();
  var globalNow = ctx.currentGlobalPlaybackSeconds();
  var lastRecoveryMs = Number(ctx.state.compatibilityFragmentLoopLastRecoveryMs) || 0;
  var lastRecoveryGlobal = ctx.state.compatibilityFragmentLoopLastRecoveryGlobalTime;
  if (
    lastRecoveryMs > 0
    && (nowMs - lastRecoveryMs) < COMPATIBILITY_FRAGMENT_LOOP_RECOVERY_COOLDOWN_MS
    && lastRecoveryGlobal !== null
    && lastRecoveryGlobal !== undefined
    && Math.abs(globalNow - Number(lastRecoveryGlobal)) < 1.0
  ) {
    return false;
  }

  ctx.state.compatibilityFragmentLoopLastRecoveryMs = nowMs;
  ctx.state.compatibilityFragmentLoopLastRecoveryGlobalTime = globalNow;
  resetCompatibilityFragmentLoopState();
  if (ctx.state.hlsController && typeof ctx.state.hlsController.stopLoad === 'function') {
    ctx.state.hlsController.stopLoad();
  }
  ctx.reportVideoDiagnostic({
    level: 'warn',
    message: 'Compatibility fragment-reload stall loop detected; restarting session',
    media_time: mediaNow,
    global_time: globalNow,
    repeated_sn: sn,
    repeat_count: COMPATIBILITY_FRAGMENT_LOOP_REPEAT_THRESHOLD,
    ready_state: readyState,
    media_buffered: bufferedRanges,
  });
  return scheduleCompatibilityRecovery('hls-stall-loop-recovery', globalNow, data, {
    forceVideoTranscode: ctx.state.compatibilitySessionVideoMode === 'video_copy',
  });
}

function noteCompatibilityFragmentBuffered(data, title, surfaceSyncToken) {
  if (ctx.state.playbackMode !== 'compatibility' || !ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) return;
  noteEncodedMediaEndFromFragment(data);
  var segmentKey = compatibilitySegmentLoadKey(data);
  var pendingStarts = ctx.state.compatibilityPendingSegmentLoadStartMsByKey || null;
  if (segmentKey && pendingStarts && Object.prototype.hasOwnProperty.call(pendingStarts, segmentKey)) {
    delete pendingStarts[segmentKey];
  }
  if (data && data.frag && data.frag.sn !== 'initSegment') {
    var segmentIndex = Number(data.frag.sn) + 1;
    if (Number.isFinite(segmentIndex) && segmentIndex > 0) {
      if (!ctx.state.compatibilityLoadedSegmentIndicesByKey) {
        ctx.state.compatibilityLoadedSegmentIndicesByKey = Object.create(null);
      }
      ctx.state.compatibilityLoadedSegmentIndicesByKey[String(segmentIndex)] = true;
      if (!ctx.state.compatibilityLoadedSegmentMinIndex || segmentIndex < ctx.state.compatibilityLoadedSegmentMinIndex) {
        ctx.state.compatibilityLoadedSegmentMinIndex = segmentIndex;
      }
      if (!ctx.state.compatibilityLoadedSegmentMaxIndex || segmentIndex > ctx.state.compatibilityLoadedSegmentMaxIndex) {
        ctx.state.compatibilityLoadedSegmentMaxIndex = segmentIndex;
      }
    }
  }
  ctx.state.compatibilityBufferedFragmentCount += 1;
  if (
    ctx.state.compatibilityBufferedFragmentCount < COMPATIBILITY_START_BUFFER_FRAGMENTS
    && ctx.state.hlsController
    && Array.isArray(ctx.state.hlsController.levels)
    && ctx.state.hlsController.levels[0]
    && ctx.state.hlsController.levels[0].details
    && data
    && data.frag
  ) {
    var details = ctx.state.hlsController.levels[0].details;
    if (details.live === false && details.endSN === data.frag.sn) {
      ctx.state.compatibilityBufferedFragmentCount = COMPATIBILITY_START_BUFFER_FRAGMENTS;
    }
  }
  if (typeof ctx.syncPlaybackProgress === 'function') {
    ctx.syncPlaybackProgress();
  }
  if (typeof ctx.syncSubtitleDebugDisplay === 'function') {
    ctx.syncSubtitleDebugDisplay();
  }
  maybeRevealCompatibilityPlayback(title, surfaceSyncToken, 'hls-fragment-buffered');
  maybeRecoverFromCompatibilityFragmentLoop(data);
}

function failCompatibilityPlayback(item, meta, status) {
  ctx.clearVideoSource();
  ctx.showPlaybackPlaceholder(ctx.activeItemTitle(item), meta || 'Compatibility playback failed for this file.');
  ctx.setStatus(status || 'Compatibility playback failed.');
  ctx.hideLoadingOverlay();
  ctx.resetPlaybackProgress();
}

function hlsErrorTargetsCurrentSession(data) {
  var sessionId = ctx.state.compatibilitySessionId || '';
  if (!sessionId) return true;
  var url = '';
  if (data && data.frag && data.frag.url) url = String(data.frag.url);
  else if (data && data.context && data.context.url) url = String(data.context.url);
  if (!url) return true;
  var match = url.match(/[?&]id=([^&]+)/);
  if (!match) return true;
  return match[1] === sessionId;
}

async function postStopCompatibilitySession(sessionId, options) {
  var clientId = ctx.state.videoClientId || '';
  var normalizedSessionId = String(sessionId || '');
  var unloadSafe = Boolean(options && options.unloadSafe);
  var clientOwned = Boolean(options && options.clientOwned);
  if ((!normalizedSessionId && !unloadSafe && !clientOwned) || (!normalizedSessionId && !clientId)) return;
  var body = (normalizedSessionId && !clientOwned ? 'id=' + encodeURIComponent(normalizedSessionId) + '&' : '')
    + 'client_id=' + encodeURIComponent(clientId);
  var transitionToken = options && options.transitionToken;
  if (transitionToken != null && Number.isFinite(Number(transitionToken))) {
    body += '&transition_token=' + encodeURIComponent(String(Math.max(0, Math.trunc(Number(transitionToken)))));
  }
  var alsoKeepaliveFetch = Boolean(options && options.alsoKeepaliveFetch);
  var beaconQueued = false;
  if (unloadSafe && typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
    try {
      // Prefer URLSearchParams (or plain string) over Blob: Blob-backed beacons
      // depend on renderer BlobRegistry IPC surviving teardown during pagehide/unload.
      var beaconBody = typeof URLSearchParams === 'function'
        ? new URLSearchParams(body)
        : body;
      beaconQueued = Boolean(navigator.sendBeacon('/video/endpoints/session/stop', beaconBody));
      if (beaconQueued && !alsoKeepaliveFetch) {
        return;
      }
    }
    catch (_beaconError) {
      // Fall through to keepalive fetch when sendBeacon fails.
    }
  }
  if (typeof fetch !== 'function') return;
  try {
    await fetch('/video/endpoints/session/stop', {
      method: 'POST',
      headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8'},
      body: body,
      ...(unloadSafe ? {keepalive: true} : {}),
    });
  }
  catch (_error) {
    return;
  }
}

async function stopCompatibilitySession(sessionIdOverride, options) {
  var explicitSessionId = sessionIdOverride == null
    ? ''
    : String(sessionIdOverride || '');
  var sessionId = explicitSessionId || String(ctx.state.compatibilitySessionId || '');
  var unloadSafe = Boolean(options && options.unloadSafe);
  var clientOwned = Boolean(options && options.clientOwned);
  if (!sessionId && !unloadSafe && !clientOwned) return;
  var clearLocalFirst = Boolean(options && options.clearLocalFirst);
  if (clearLocalFirst && String(ctx.state.compatibilitySessionId || '') === sessionId) {
    clearLocalCompatibilitySessionState();
  }
  await postStopCompatibilitySession(sessionId, options);
  if (String(ctx.state.compatibilitySessionId || '') === sessionId) {
    clearLocalCompatibilitySessionState();
  }
}

function currentPlaybackEnvironment() {
  var nav = typeof navigator !== 'undefined' && navigator ? navigator : {};
  var coarsePointer = false;
  if (typeof window !== 'undefined' && window && typeof window.matchMedia === 'function') {
    try {
      coarsePointer = Boolean(window.matchMedia('(pointer: coarse)').matches);
    }
    catch (_error) {
      coarsePointer = false;
    }
  }
  var hlsSupported = Boolean(Hls && typeof Hls.isSupported === 'function' && Hls.isSupported());
  var nativeHlsSupported = Boolean(
    ctx.els.videoEl
    && typeof ctx.els.videoEl.canPlayType === 'function'
    && ctx.els.videoEl.canPlayType('application/vnd.apple.mpegurl')
  );
  return {
    userAgent: String(nav.userAgent || ''),
    platform: String(nav.platform || ''),
    maxTouchPoints: Number(nav.maxTouchPoints) || 0,
    hlsSupported: hlsSupported,
    nativeHlsSupported: nativeHlsSupported,
    coarsePointer: coarsePointer,
  };
}

function attachCompatibilityVideo(playlistUrl, title, meta, startSeconds, surfaceSyncToken, options) {
  if (!ctx.els.videoEl) return;
  ctx.clearVideoSource();
  resetCompatibilityBufferState();
  armCompatibilityProgressBurst();
  var normalizedStartSeconds = Math.max(0, Number(startSeconds) || 0);
  var isVirtualVod = Boolean(
    (options && options.virtualVod !== undefined)
      ? options.virtualVod
      : ctx.state.compatibilityVirtualVod
  );
  ctx.state.compatibilityVirtualVod = isVirtualVod;
  ctx.reportCompatibilitySeekTiming('hls_attach_started', {
    playlist_url: playlistUrl || '',
    source_start_seconds: normalizedStartSeconds,
    virtual_vod: isVirtualVod ? '1' : '0',
    encoded_media_end_seconds: ctx.state.compatibilityEncodedMediaEndSeconds || 0,
    seek_restart_in_progress: ctx.state.seekRestartInProgress,
    playback_sync_token: surfaceSyncToken,
  });
  ctx.reportPlaybackTiming('hls_attached');
  ctx.state.compatibilityStartSeconds = isVirtualVod ? 0 : normalizedStartSeconds;
  ctx.els.videoEl.controls = false;
  ctx.els.videoEl.removeAttribute('controls');
  ctx.els.videoEl.playsInline = true;
  if (typeof ctx.els.videoEl.setAttribute === 'function') {
    ctx.els.videoEl.setAttribute('playsinline', '');
    ctx.els.videoEl.setAttribute('webkit-playsinline', '');
  }
  resetCompatibilityRecoveryState();
  ctx.state.playbackMode = 'compatibility';
  scheduleCompatibilitySessionStatusPoll();
  var env = currentPlaybackEnvironment();
  var preferNativeHls = isVirtualVod && env.nativeHlsSupported && (isIosPlaybackEnvironment(env) || !env.hlsSupported);
  if (!preferNativeHls && env.hlsSupported) {
    ctx.state.hlsController = new Hls({
      autoStartLoad: false,
      enableWorker: true,
      liveDurationInfinity: !isVirtualVod,
      lowLatencyMode: false,
      maxLiveSyncPlaybackRate: 1,
      startFragPrefetch: true,
      maxBufferLength: 60,
      maxMaxBufferLength: 120,
    });
    ctx.state.hlsController.on(Hls.Events.MANIFEST_LOADING, function (_eventName, data) {
      if (!ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) return;
      ctx.showLoadingOverlay({
        title: title,
        meta: 'Loading the HLS playlist.',
        progress: 0.84,
      });
      ctx.reportVideoDiagnostic({
        level: 'debug',
        message: 'HLS manifest loading',
        hls_url: data && data.url ? data.url : '',
      });
      ctx.reportPlaybackTiming('hls_manifest_loading');
    });
    ctx.state.hlsController.on(Hls.Events.MANIFEST_LOADED, function (_eventName, data) {
      if (!ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) return;
      var hlsLevelCount = data && Array.isArray(data.levels) ? data.levels.length : 0;
      var firstLevel = data && Array.isArray(data.levels) && data.levels.length ? data.levels[0] : null;
      var details = firstLevel && firstLevel.details ? firstLevel.details : null;
      if (details && Number.isFinite(Number(details.startSN)) && Number.isFinite(Number(details.endSN))) {
        ctx.state.compatibilityPlaylistSegmentCount = Math.max(0, (Number(details.endSN) - Number(details.startSN)) + 1);
      }
      ctx.showLoadingOverlay({
        title: title,
        meta: 'Playlist is ready. Attaching the stream.',
        progress: 0.9,
      });
      ctx.reportVideoDiagnostic({
        level: 'debug',
        message: 'HLS manifest loaded',
        hls_level_count: hlsLevelCount,
      });
      ctx.reportPlaybackTiming('hls_manifest_loaded', {
        hls_level_count: hlsLevelCount,
        playlist_url: playlistUrl || '',
        source_start_seconds: ctx.state.compatibilityStartSeconds || 0,
        encoded_media_end_seconds: ctx.state.compatibilityEncodedMediaEndSeconds || 0,
      });
      clearCompatibilityManifestStallTimer();
      ctx.state.compatibilityManifestStallTimer = window.setTimeout(function () {
        if (!ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) return;
        if (ctx.state.playbackMode !== 'compatibility') return;
        ctx.reportCompatibilitySeekTiming('hls_manifest_parse_stall', {
          stall_ms: 5000,
          loading_overlay_meta: ctx.state.loadingOverlayMeta || '',
          playlist_url: playlistUrl || '',
          hls_level_count: hlsLevelCount,
          playback_sync_token: surfaceSyncToken,
          current_playback_sync_token: ctx.state.playbackSyncToken,
        });
      }, 5000);
    });
    ctx.state.hlsController.on(Hls.Events.MANIFEST_PARSED, function () {
      clearCompatibilityManifestStallTimer();
      if (ctx.state.playbackMode !== 'compatibility' || !ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) return;
      ctx.showLoadingOverlay({
        title: title,
        meta: 'Buffering the first frame.',
        progress: 0.96,
      });
      ctx.reportVideoDiagnostic({
        level: 'debug',
        message: 'HLS manifest parsed',
        hls_start_position: 0,
        hls_live_sync_mode: 'file-start',
        source_start_seconds: ctx.state.compatibilityStartSeconds,
      });
      ctx.reportPlaybackTiming('hls_manifest_parsed', {
        source_start_seconds: ctx.state.compatibilityStartSeconds,
      });
      if (ctx.state.hlsController && typeof ctx.state.hlsController.startLoad === 'function') {
        ctx.state.hlsController.startLoad(isVirtualVod && normalizedStartSeconds > 0 ? normalizedStartSeconds : 0);
      }
      if ((ctx.state.compatibilityEncodedMediaEndSeconds || 0) >= HLS_SEGMENT_DURATION_SECONDS) {
        ctx.state.compatibilityBufferedFragmentCount = Math.max(
          ctx.state.compatibilityBufferedFragmentCount,
          COMPATIBILITY_START_BUFFER_FRAGMENTS
        );
        maybeRevealCompatibilityPlayback(title, surfaceSyncToken, 'hls-encoded-range-known');
      }
      ctx.setStatus('Buffering compatibility playback before starting.');
    });
    ctx.state.hlsController.on(Hls.Events.FRAG_LOADING, function (_eventName, data) {
      noteCompatibilityFragmentLoading(data);
      if (data && data.frag && data.frag.sn !== 'initSegment') {
        var segmentIndex = Number(data.frag.sn) + 1;
        if (Number.isFinite(segmentIndex) && segmentIndex > 0) {
          ctx.state.compatibilityCurrentSegmentIndex = segmentIndex;
        }
      }
      ctx.reportVideoDiagnostic({
        level: 'debug',
        message: 'HLS fragment loading',
        frag_sn: data && data.frag ? data.frag.sn : '',
        frag_url: data && data.frag ? data.frag.url : '',
      });
    });
    ctx.state.hlsController.on(Hls.Events.FRAG_LOADED, function (_eventName, data) {
      var stats = compatibilitySegmentLoadStats(data);
      var loadingMs = compatibilitySegmentLoadDurationMs(data);
      noteCompatibilityFragmentLoaded(data);
      ctx.reportVideoDiagnostic({
        level: 'debug',
        message: 'HLS fragment loaded',
        frag_sn: data && data.frag ? data.frag.sn : '',
        frag_url: data && data.frag ? data.frag.url : '',
        loaded_bytes: stats ? stats.loaded : '',
        loading_ms: Number.isFinite(loadingMs) ? loadingMs : '',
        average_load_ms: Number(ctx.state.compatibilitySegmentLoadAverageMs) || '',
        load_sample_count: Number(ctx.state.compatibilitySegmentLoadSampleCount) || '',
        average_fetch_ms: Number(ctx.state.compatibilitySegmentFetchAverageMs) || '',
        fetch_sample_count: Number(ctx.state.compatibilitySegmentFetchSampleCount) || '',
      });
      if (
        data && data.frag && data.frag.sn !== 'initSegment'
        && ctx.state.playbackTiming
        && !ctx.state.playbackTiming.milestones.hls_first_fragment_loaded
      ) {
        ctx.reportPlaybackTiming('hls_first_fragment_loaded', {
          frag_sn: data.frag.sn,
          loading_ms: Number.isFinite(loadingMs) ? loadingMs : '',
        });
      }
    });
    ctx.state.hlsController.on(Hls.Events.FRAG_BUFFERED, function (_eventName, data) {
      ctx.reportVideoDiagnostic({
        level: 'debug',
        message: 'HLS fragment buffered',
        frag_sn: data && data.frag ? data.frag.sn : '',
        frag_url: data && data.frag ? data.frag.url : '',
      });
      noteCompatibilityFragmentBuffered(data, title, surfaceSyncToken);
    });
    ctx.state.hlsController.on(Hls.Events.ERROR, function (_eventName, data) {
      ctx.reportVideoDiagnostic({
        level: data && data.fatal ? 'error' : 'warn',
        message: data && data.fatal ? 'Fatal HLS error' : 'Recoverable HLS error',
        hls_type: data && data.type || '',
        hls_details: data && data.details || '',
        hls_fatal: data && data.fatal ? '1' : '0',
        hls_reason: data && (data.reason || data.error && data.error.message) || '',
        hls_url: data && data.frag && data.frag.url ? data.frag.url : (data && data.context && data.context.url ? data.context.url : ''),
      });
      if (data && !data.fatal && (data.details === 'bufferStalledError' || data.details === 'bufferNudgeOnStall')) {
        maybeHandlePendingMediaError('stalled');
      }
      void handleCompatibilityHlsError(data);
    });
    ctx.state.hlsController.attachMedia(ctx.els.videoEl);
    ctx.state.hlsController.loadSource(playlistUrl);
    if (ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) {
      ctx.showLoadingOverlay({
        title: title,
        meta: 'Connecting the video player to the HLS session.',
        progress: 0.78,
      });
    }
    ctx.setStatus('Compatibility playback session is loading.');
  }
  else if (ctx.els.videoEl.canPlayType('application/vnd.apple.mpegurl')) {
    if (ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) {
      ctx.showLoadingOverlay({
        title: title,
        meta: 'Loading the HLS playlist.',
        progress: 0.84,
      });
    }
    ctx.setStatus('Compatibility playback session is loading.');
    ctx.els.videoEl.preload = 'auto';
    ctx.els.videoEl.src = playlistUrl;
    ctx.els.videoEl.load();
    ctx.els.videoEl.addEventListener('loadedmetadata', function onLoadedMetadata() {
      ctx.els.videoEl.removeEventListener('loadedmetadata', onLoadedMetadata);
      if (ctx.state.playbackMode !== 'compatibility' || !ctx.playbackSyncTokenIsCurrent(surfaceSyncToken)) return;
      if (isVirtualVod && normalizedStartSeconds > 0) {
        try {
          ctx.els.videoEl.currentTime = normalizedStartSeconds;
        }
        catch (_seekError) {
          // Ignore seek failures before native player becomes seekable.
        }
      }
      ctx.setStatus('Buffering compatibility playback before starting.');
      if (ctx.state.pendingAutoplay && !ctx.state.compatibilityPlaybackRevealed) {
        ctx.state.compatibilityBufferedFragmentCount = Math.max(
          ctx.state.compatibilityBufferedFragmentCount,
          COMPATIBILITY_START_BUFFER_FRAGMENTS
        );
        maybeRevealCompatibilityPlayback(title, surfaceSyncToken, 'native-loadedmetadata');
      }
    });
  }
  else {
    throw new Error('HLS playback is not supported in this browser.');
  }
  ctx.clearSubtitleTrack();
  ctx.showPlaybackVideo(title, meta);
  updateCompatibilityCurrentSegmentIndex();
  ctx.syncPlaybackProgress();
  ctx.syncTransportControls();
  scheduleCompatibilityStallWatchdog();
  requestCompatibilitySessionProgressReport('session-attach', {burst: true});
}

async function createCompatibilitySession(item, audioStreamIndex, startSeconds, subtitleStreamIndex, options) {
  var backendParts = typeof ctx.videoBackendQueryParts === 'function'
    ? ctx.videoBackendQueryParts(item)
    : ['source=remote'];
  var body = 'path=' + encodeURIComponent(item.path || '')
    + '&path_schema=2'
    + '&' + backendParts.join('&')
    + '&client_id=' + encodeURIComponent(ctx.state.videoClientId || '')
    + '&start_time_seconds=' + encodeURIComponent(String(Math.max(0, Number(startSeconds) || 0)));
  var subtitleStyleOptions = typeof ctx.appliedSubtitleStyleOptions === 'function'
    ? ctx.appliedSubtitleStyleOptions()
    : null;
  if (typeof audioStreamIndex === 'number') {
    body += '&audio_stream_index=' + encodeURIComponent(String(audioStreamIndex));
  }
  if (typeof subtitleStreamIndex === 'number') {
    body += '&subtitle_stream_index=' + encodeURIComponent(String(subtitleStreamIndex));
    if (subtitleStyleOptions) {
      body += '&subtitle_stroke_enabled=' + (subtitleStyleOptions.strokeEnabled ? '1' : '0');
      body += '&subtitle_shadow_enabled=' + (subtitleStyleOptions.shadowEnabled ? '1' : '0');
      // Forced text burn-in maps the overlay size/offset onto ffmpeg
      // force_style args. Only WebVTT-capable (text) tracks can take it;
      // bitmap streams keep the legacy overlay graph.
      var selectedStream = typeof ctx.selectedSubtitleStream === 'function'
        ? ctx.selectedSubtitleStream(item, ctx.state.probeCache[item.path || ''] || null)
        : null;
      var streamIsTextCapable = Boolean(selectedStream)
        && typeof ctx.subtitleStreamRequiresBurnIn === 'function'
        && !ctx.subtitleStreamRequiresBurnIn(selectedStream);
      if (subtitleStyleOptions.forceBurnIn && streamIsTextCapable) {
        // Use the overlay element's COMPUTED font size (embedded pane layout
        // applies a CSS scale) so burned-in text matches the overlay's
        // rendered size; scale the offset by the same factor.
        var videoEl = ctx.els.videoEl;
        var displayHeight = videoEl ? Math.round(Number(videoEl.clientHeight) || 0) : 0;
        if (!displayHeight && ctx.els.playbackStageEl) {
          // Before the first frame attaches, the video box is zero-sized;
          // the stage shares the video's displayed area (object-fit contain
          // with matching aspect), so its height is the right reference.
          displayHeight = Math.round(Number(ctx.els.playbackStageEl.clientHeight) || 0);
        }
        var effectiveFontSize = 0;
        var effectiveOffset = subtitleStyleOptions.offsetPx;
        if (ctx.els.subtitleOverlayEl && ctx.els.subtitleOverlayEl.textContent !== undefined) {
          var computedSize = Number(
            parseFloat(window.getComputedStyle(ctx.els.subtitleOverlayEl).fontSize)
          );
          if (Number.isFinite(computedSize) && computedSize > 0
            && subtitleStyleOptions.fontSizePx > 0) {
            effectiveFontSize = Math.round(computedSize);
            var factor = computedSize / subtitleStyleOptions.fontSizePx;
            if (Number.isFinite(factor)) {
              effectiveOffset = Math.round(subtitleStyleOptions.offsetPx * factor);
            }
          }
        }
        if (!effectiveFontSize) {
          effectiveFontSize = subtitleStyleOptions.fontSizePx;
        }
        body += '&force_subtitle_burn_in=1';
        body += '&subtitle_background_enabled=' + (subtitleStyleOptions.backgroundEnabled ? '1' : '0');
        body += '&subtitle_font_size_px=' + encodeURIComponent(String(effectiveFontSize));
        body += '&subtitle_offset_px=' + encodeURIComponent(String(effectiveOffset));
        if (displayHeight > 0) {
          body += '&subtitle_display_height_px=' + encodeURIComponent(String(displayHeight));
        }
      }
    }
  }
  if (options && options.forceVideoTranscode) {
    body += '&force_video_transcode=1';
  }
  if (options && options.forceAudioTranscode) {
    body += '&force_audio_transcode=1';
  }
  var useVirtualVod = options && options.virtualVod !== undefined
    ? Boolean(options.virtualVod)
    : shouldUseVirtualVodForPlayback(currentPlaybackEnvironment());
  if (useVirtualVod) {
    body += '&virtual_vod=1';
  }
  if (options && options.transitionToken != null && Number.isFinite(Number(options.transitionToken))) {
    body += '&transition_token=' + encodeURIComponent(String(Math.max(0, Math.trunc(Number(options.transitionToken)))));
  }
  var response = await fetch('/video/endpoints/session', {
    method: 'POST',
    headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8'},
    body: body,
  });
  if (!response.ok) {
    var errorPayload = null;
    var errorText = '';
    try {
      if (response.headers && typeof response.headers.get === 'function') {
        var contentType = String(response.headers.get('content-type') || '');
        if (contentType.indexOf('application/json') >= 0) {
          errorPayload = await response.json();
        }
        else {
          errorText = await response.text();
        }
      }
      else {
        errorText = await response.text();
      }
    }
    catch (_error) {
      errorText = '';
    }
    var message = errorPayload && (errorPayload.message || errorPayload.error)
      ? String(errorPayload.message || errorPayload.error)
      : (errorText || 'Failed to start compatibility playback.');
    var error = new Error(message);
    error.httpStatus = Number(response.status) || 0;
    error.nonRetryable = (
      error.httpStatus === 400
      || error.httpStatus === 403
      || error.httpStatus === 404
      || error.httpStatus === 409
    );
    if (errorPayload && errorPayload.error_code) {
      error.videoErrorCode = String(errorPayload.error_code);
    }
    if (errorPayload && errorPayload.session_error_reason) {
      error.videoSessionErrorReason = String(errorPayload.session_error_reason);
    }
    if (errorPayload && errorPayload.media_error && typeof errorPayload.media_error === 'object') {
      error.mediaError = errorPayload.media_error;
    }
    if (errorPayload && errorPayload.error_at_seconds != null) {
      error.errorAtSeconds = Number(errorPayload.error_at_seconds);
    }
    if (errorPayload && errorPayload.resume_at_seconds != null) {
      error.resumeAtSeconds = Number(errorPayload.resume_at_seconds);
    }
    if (errorPayload && errorPayload.premature_eof != null) {
      error.prematureEof = Boolean(errorPayload.premature_eof);
    }
    throw error;
  }
  return response.json();
}

function trySeekCompatibilityInSession(active, probePayload, clampedTarget, reason, phase) {
  if (!active || !ctx.els.videoEl) return false;
  var decision = compatibilityInSessionSeekDecision({
    targetSeconds: clampedTarget,
    sessionStartSeconds: ctx.state.compatibilityStartSeconds,
    seekableRanges: compatibilitySeekableRanges(),
    encodedMediaEndSeconds: ctx.state.compatibilityEncodedMediaEndSeconds,
    hasActiveSession: Boolean(ctx.state.compatibilitySessionId),
    sessionId: ctx.state.compatibilitySessionId,
    playbackMode: ctx.state.playbackMode,
    itemPath: active.path || '',
    sessionPath: ctx.state.compatibilitySessionPath || '',
    selectedAudioStreamIndex: ctx.selectedAudioStreamIndex(active, probePayload),
    sessionAudioStreamIndex: ctx.state.compatibilityAudioStreamIndex,
    selectedBurnedInSubtitleStreamIndex: ctx.selectedBurnedInSubtitleStreamIndex(active, probePayload),
    sessionSubtitleStreamIndex: ctx.state.compatibilitySessionBurnedInSubtitleStreamIndex,
    virtualVod: Boolean(ctx.state.compatibilityVirtualVod),
  });
  ctx.reportCompatibilitySeekTiming('compatibility_seek_evaluated', {
    seek_reason: reason || '',
    evaluation_phase: phase || '',
    decision_action: decision.action || '',
    decision_reason: decision.reason || '',
    target_seconds: clampedTarget,
    decision_media_target_seconds: Number.isFinite(Number(decision.mediaTargetSeconds))
      ? Number(decision.mediaTargetSeconds)
      : '',
  });
  if (decision.action !== 'in-session' || !Number.isFinite(Number(decision.mediaTargetSeconds))) {
    return false;
  }

  var wasPlaying = ctx.playbackShouldBeRunning();
  ctx.reportPlaybackTiming('in_session_seek_requested', {
    requested_time: clampedTarget,
    seek_reason: reason || '',
    encoded_media_end_seconds: ctx.state.compatibilityEncodedMediaEndSeconds || 0,
  });
  ctx.reportVideoDiagnostic(Object.assign(
    {
      level: 'info',
      message: 'Compatibility in-session seek',
      seek_reason: reason || '',
      requested_time: clampedTarget,
      media_target_seconds: decision.mediaTargetSeconds,
      session_id: ctx.state.compatibilitySessionId || '',
    },
    typeof ctx.currentProcessedRangeSnapshot === 'function' ? ctx.currentProcessedRangeSnapshot(clampedTarget) : {}
  ));
  ctx.state.requestedSeekSeconds = clampedTarget;
  if (ctx.els.progressSliderEl) ctx.els.progressSliderEl.value = String(clampedTarget);
  if (ctx.els.elapsedTimeEl && typeof ctx.formatNativePlaybackTime === 'function') {
    ctx.els.elapsedTimeEl.textContent = ctx.formatNativePlaybackTime(clampedTarget);
  }
  ctx.els.videoEl.currentTime = decision.mediaTargetSeconds;
  ctx.state.requestedSeekSeconds = null;
  if (typeof ctx.setPlaybackSummary === 'function' && typeof ctx.formatPlaybackTime === 'function') {
    ctx.setPlaybackSummary(
      ctx.activeItemTitle(active),
      'Playing through a local HLS compatibility session from '
        + ctx.formatPlaybackTime(ctx.state.compatibilityStartSeconds) + '.'
    );
  }
  if (typeof ctx.formatPlaybackTime === 'function') {
    ctx.setStatus('Compatibility playback at ' + ctx.formatPlaybackTime(clampedTarget) + '.');
  }
  if (probePayload && typeof ctx.applySubtitlesForSeek === 'function') {
    void ctx.applySubtitlesForSeek(active, probePayload, ctx.state.compatibilityStartSeconds, {
      playbackSyncToken: ctx.state.playbackSyncToken,
      reloadReason: reason || 'scrub-in-session',
      coverageTargetSeconds: clampedTarget,
      resumePlaybackAfterSubtitleWait: wasPlaying,
    });
  }
  if (wasPlaying && typeof ctx.requestVideoPlay === 'function') ctx.requestVideoPlay();
  ctx.reportPlaybackTiming('in_session_seek_complete', {
    requested_time: clampedTarget,
    seek_reason: reason || '',
  });
  return true;
}

async function restartCompatibilityAt(targetSeconds, reason, options) {
  var active = ctx.activeQueueItem();
  if (!active || !ctx.state.compatibilityAvailable) return;
  clearCompatibilityRecoveryTimer();
  var forceVideoTranscode = Boolean(options && options.forceVideoTranscode);
  var forceAudioTranscode = Boolean(options && options.forceAudioTranscode);
  var forceSessionRestart = Boolean(options && options.forceSessionRestart);
  var rawTargetSeconds = Math.max(0, Number(targetSeconds) || 0);
  var cachedProbePayload = ctx.state.probeCache[active.path || ''] || null;
  var duration = 0;
  function computeClampedRestartTarget(payload, evaluationPhase) {
    duration = playbackDurationSeconds(
      ctx.els.videoEl ? Number(ctx.els.videoEl.duration) : NaN,
      payload,
      'compatibility'
    );
    var target = rawTargetSeconds;
    if (Number.isFinite(duration) && duration > 0) {
      target = Math.min(duration, target);
      var preClamp = target;
      target = clampCompatibilityRestartTargetSeconds(target, duration);
      if (target !== preClamp || rawTargetSeconds !== target) {
        var details = {
          raw_target_seconds: rawTargetSeconds,
          pre_clamp_target_seconds: preClamp,
          clamped_target_seconds: target,
          duration_seconds: duration,
          seek_reason: reason || '',
        };
        if (evaluationPhase) details.evaluation_phase = evaluationPhase;
        ctx.reportCompatibilitySeekTiming('restart_target_clamped', details);
      }
    }
    return target;
  }
  var clampedTarget = computeClampedRestartTarget(cachedProbePayload, '');
  forceSessionRestart = forceSessionRestart || (
    forceVideoTranscode
    || forceAudioTranscode
    || compatibilityRecoveryRequiresSessionRestart(reason || '')
  );
  // Check in-session seek BEFORE incrementing playbackSyncToken so an in-session
  // scrub does not invalidate the active HLS session's surfaceSyncToken listeners
  // (MANIFEST_PARSED / FRAG_BUFFERED / revealCompatibilityPlaybackWhenReady).
  if (!forceSessionRestart && trySeekCompatibilityInSession(active, cachedProbePayload, clampedTarget, reason, 'before-probe')) {
    return;
  }
  var syncToken = ++ctx.state.playbackSyncToken;
  ctx.reportCompatibilitySeekTiming('restart_seek_started', {
    raw_target_seconds: rawTargetSeconds,
    seek_reason: reason || '',
    playback_sync_token: syncToken,
  });
  ctx.resetPlaybackTiming(active.path || '', reason || 'seek-restart');
  ctx.reportPlaybackTiming('probe_start', {probe_cache_hit: Boolean(ctx.state.probeCache[active.path || ''])});
  var probePayload = cachedProbePayload || await ctx.ensureAudioTracksForItem(active);
  ctx.reportPlaybackTiming('probe_complete', {probe_cache_hit: Boolean(ctx.state.probeCache[active.path || ''])});
  if (syncToken !== ctx.state.playbackSyncToken) return;
  clampedTarget = computeClampedRestartTarget(probePayload, 'after-probe');
  if (!forceSessionRestart && trySeekCompatibilityInSession(active, probePayload, clampedTarget, reason, 'after-probe')) {
    return;
  }
  var wasPlaying = ctx.playbackShouldBeRunning();
  ctx.state.requestedSeekSeconds = clampedTarget;
  ctx.state.seekRestartInProgress = true;
  ctx.clearSubtitleTrack();
  ctx.state.pendingAutoplay = wasPlaying || reason === 'scrub';
  if (ctx.els.videoEl && typeof ctx.els.videoEl.pause === 'function') {
    ctx.els.videoEl.pause();
  }
  if (ctx.els.progressSliderEl) ctx.els.progressSliderEl.value = String(clampedTarget);
  if (ctx.els.elapsedTimeEl) ctx.els.elapsedTimeEl.textContent = ctx.formatNativePlaybackTime(clampedTarget);
  ctx.setPlaybackSummary(ctx.activeItemTitle(active), 'Loading compatibility playback at ' + ctx.formatPlaybackTime(clampedTarget) + '.');
  ctx.showLoadingOverlay(ctx.loadingOverlayCopy(
    active,
    'Creating a compatibility stream at ' + ctx.formatPlaybackTime(clampedTarget) + '.',
    0.48
  ));
  ctx.setStatus('Loading compatibility playback at ' + ctx.formatPlaybackTime(clampedTarget) + '.');
  ctx.reportVideoDiagnostic(Object.assign(
    {
      level: 'info',
      message: 'Compatibility seek restart requested',
      seek_reason: reason || '',
      actual_global_time_before: ctx.currentGlobalPlaybackSeconds(),
      media_current_time_before: ctx.els.videoEl ? ctx.els.videoEl.currentTime || 0 : '',
    },
    ctx.currentProcessedRangeSnapshot(clampedTarget, duration)
  ));
  ctx.renderSubtitleTrackSelector(active, probePayload);
  ctx.persistSubtitleSelectionFromUi(active);
  if (!probePayload) {
    ctx.state.pendingAutoplay = false;
    ctx.state.transportWantsPlay = false;
    ctx.state.seekRestartInProgress = false;
    ctx.hideLoadingOverlay();
    ctx.setStatus('Could not inspect video tracks.');
    if (typeof ctx.syncTransportControls === 'function') {
      ctx.syncTransportControls();
    }
    return;
  }
  await stopCompatibilitySession('', {
    clearLocalFirst: true,
    transitionToken: syncToken,
  });
  if (syncToken !== ctx.state.playbackSyncToken) return;
  var audioStreamIndex = ctx.selectedAudioStreamIndex(active, probePayload);
  var burnedInSubtitleStreamIndex = ctx.selectedBurnedInSubtitleStreamIndex(active, probePayload);
  var waitingForSelectedSubtitles = ctx.subtitlesEnabledForItem(active, probePayload)
    && burnedInSubtitleStreamIndex === null;
  try {
    ctx.reportPlaybackTiming('session_create_requested', {requested_time: clampedTarget});
    var session = await createCompatibilitySession(
      active,
      audioStreamIndex,
      clampedTarget,
      burnedInSubtitleStreamIndex,
      {
        forceVideoTranscode,
        forceAudioTranscode,
        transitionToken: syncToken,
      }
    );
    if (syncToken !== ctx.state.playbackSyncToken) {
      await postStopCompatibilitySession(session.session_id || '', {transitionToken: syncToken});
      return;
    }
    ctx.state.compatibilitySessionId = session.session_id || '';
    ctx.state.compatibilitySessionPath = active.path || '';
    ctx.state.compatibilityAudioStreamIndex = audioStreamIndex;
    ctx.state.compatibilitySessionBurnedInSubtitleStreamIndex = burnedInSubtitleStreamIndex;
    ctx.state.compatibilitySessionVideoMode = session.video_mode || '';
    ctx.state.compatibilitySessionVideoModeReason = session.video_mode_reason || '';
    ctx.state.compatibilitySessionAudioMode = session.audio_mode || '';
    ctx.state.compatibilitySessionAudioModeReason = session.audio_mode_reason || '';
    ctx.state.compatibilityVirtualVod = Boolean(session.virtual_vod);
    ctx.reportPlaybackTiming('session_create_complete', {
      requested_time: clampedTarget,
      server_session_create_elapsed_ms: session.session_create_elapsed_ms,
      force_video_transcode: forceVideoTranscode ? '1' : '0',
      force_audio_transcode: forceAudioTranscode ? '1' : '0',
    });
    ctx.reportCompatibilitySeekTiming('session_create_response', {
      requested_time: clampedTarget,
      server_start_time_seconds: Number(session.start_time_seconds) || 0,
      encoded_media_end_seconds: Number(session.encoded_media_end_seconds) || 0,
      session_id: session.session_id || '',
      seek_reason: reason || '',
      video_mode: session.video_mode || '',
      force_video_transcode: forceVideoTranscode ? '1' : '0',
      audio_mode: session.audio_mode || '',
      force_audio_transcode: forceAudioTranscode ? '1' : '0',
    });
    ctx.showLoadingOverlay(ctx.loadingOverlayCopy(
      active,
      'Compatibility session is ready. Starting the video player.',
      0.72
    ));
    ctx.state.compatibilityEncodedMediaStartSeconds = Math.max(
      0,
      Number(session.encoded_media_start_seconds) || 0
    );
    ctx.state.compatibilityEncodedMediaEndSeconds = Math.max(
      0,
      Number(session.encoded_media_end_seconds) || 0
    );
    ctx.state.compatibilityEncodedRanges = Array.isArray(session.encoded_ranges)
      ? session.encoded_ranges
      : [];
    ctx.state.compatibilitySegmentDurationSeconds = Math.max(
      0,
      Number(session.hls_segment_duration_seconds) || 0
    );
    var deferredSeekSeconds = ctx.state.requestedSeekSeconds;
    attachCompatibilityVideo(
      session.playlist_url,
      ctx.activeItemTitle(active),
      'Playing through a local HLS compatibility session from ' + ctx.formatPlaybackTime(Number(session.start_time_seconds) || 0) + '.',
      Number(session.start_time_seconds) || clampedTarget,
      syncToken,
      {virtualVod: Boolean(session.virtual_vod)}
    );
    ctx.state.compatibilitySubtitleStreamIndex = ctx.normalizeSubtitleStreamIndex(session.subtitle_stream_index);
    ctx.state.seekRestartInProgress = false;
    ctx.state.requestedSeekSeconds = null;
    if (ctx.state.pendingSubtitleStyleApply) {
      ctx.state.pendingSubtitleStyleApply = false;
      void restartCompatibilityAt(ctx.currentGlobalPlaybackSeconds(), 'subtitle-style-apply-pending', {
        forceSessionRestart: true,
      });
      return;
    }
    if (shouldApplyDeferredCompatibilitySeek(deferredSeekSeconds, clampedTarget, 0.05)) {
      ctx.state.pendingSubtitleTrackChange = false;
      ctx.reportVideoDiagnostic({
        level: 'info',
        message: 'Compatibility deferred seek requested after restart',
        seek_reason: reason || '',
        completed_requested_time: clampedTarget,
        deferred_requested_time: Number(deferredSeekSeconds),
        restart_session_start_seconds: Number(session.start_time_seconds) || clampedTarget,
      });
      void restartCompatibilityAt(Number(deferredSeekSeconds), 'scrub-deferred');
      return;
    }
    if (ctx.state.pendingSubtitleTrackChange) {
      ctx.state.pendingSubtitleTrackChange = false;
      ctx.reportVideoDiagnostic({
        level: 'info',
        message: 'Replaying deferred subtitle track change after compatibility restart',
        seek_reason: reason || '',
        requested_time: clampedTarget,
        session_id: session.session_id || '',
        subtitle_stream_index: session.subtitle_stream_index,
      });
      void ctx.handleSubtitleTrackChange();
    }
    ctx.reportVideoDiagnostic(Object.assign(
      {
        level: 'info',
        message: 'Compatibility seek restart ready',
        seek_reason: reason || '',
        requested_time: clampedTarget,
        session_id: session.session_id || '',
        subtitle_stream_index: session.subtitle_stream_index,
      },
      ctx.currentProcessedRangeSnapshot(clampedTarget, duration)
    ));
    if (waitingForSelectedSubtitles) showCompatibilitySubtitleWaitStage(active);
    ctx.scheduleSubtitlesAfterPlaybackReady(
      active,
      probePayload,
      Number(session.start_time_seconds) || clampedTarget,
      syncToken,
      reason || 'restart'
    );
  }
  catch (error) {
    if (syncToken !== ctx.state.playbackSyncToken) return;
    ctx.state.compatibilitySessionId = '';
    ctx.state.compatibilitySubtitleStreamIndex = null;
    ctx.state.seekRestartInProgress = false;
    ctx.state.requestedSeekSeconds = null;
    ctx.state.playbackMode = 'compatibility';
    if (
      error
      && (
        error.videoErrorCode === 'premature_eof'
        || error.videoErrorCode === 'corrupt_container_data'
        || error.videoErrorCode === 'corrupt_decode_error'
        || error.videoErrorCode === 'corrupt_media_section'
        || (error.mediaError && error.mediaError.detected)
      )
    ) {
      var resolvedMediaErr = error.mediaError && error.mediaError.resolved ? error.mediaError : null;
      var directResumeAt = resolvedMediaErr && resolvedMediaErr.resume_at_seconds != null
        ? Number(resolvedMediaErr.resume_at_seconds)
        : (error.resumeAtSeconds != null ? Number(error.resumeAtSeconds) : null);
      var directPrematureEof = resolvedMediaErr
        ? Boolean(resolvedMediaErr.premature_eof)
        : Boolean(error.prematureEof);
      if (resolvedMediaErr || (directResumeAt != null && Number.isFinite(directResumeAt))) {
        var directErrorAt = resolvedMediaErr && resolvedMediaErr.error_at_seconds != null
          ? Number(resolvedMediaErr.error_at_seconds)
          : (error.errorAtSeconds != null && Number.isFinite(Number(error.errorAtSeconds))
            ? Number(error.errorAtSeconds)
            : clampedTarget);
        applyCorruptMediaRecovery(active, {
          errorAtSeconds: directErrorAt,
          resumeAtSeconds: directResumeAt,
          prematureEof: directPrematureEof,
          requestedTargetSeconds: clampedTarget,
          unplayableFromStart: clampedTarget <= 0.5 && (directPrematureEof || directResumeAt == null),
          reason: (resolvedMediaErr && resolvedMediaErr.reason) || error.videoErrorCode || 'corrupt_media_section',
          message: (resolvedMediaErr && resolvedMediaErr.message) || error.message || '',
          trigger: 'session-create-error',
        });
        return;
      }
      var probeRecovered = await probeAndRecoverFromCorruptSection('session-create-error', clampedTarget);
      if (probeRecovered) return;
      applyCorruptMediaRecovery(active, {
        errorAtSeconds: clampedTarget,
        resumeAtSeconds: null,
        prematureEof: true,
        requestedTargetSeconds: clampedTarget,
        unplayableFromStart: clampedTarget <= 0.5,
        reason: error.videoErrorCode || 'corrupt_media_section',
        message: error.message || '',
        trigger: 'session-create-error',
      });
      return;
    }
    if (error && (error.videoErrorCode === 'session_cap_reached' || error.nonRetryable)) {
      var errorMessage = error && error.message
        ? String(error.message)
        : (error.videoErrorCode === 'session_cap_reached' ? 'Video session limit reached.' : 'Failed to start compatibility playback.');
      ctx.reportVideoDiagnostic({
        level: 'warn',
        message: 'Compatibility seek restart rejected without recovery',
        seek_reason: reason || '',
        requested_time: clampedTarget,
        http_status: Number(error.httpStatus) || 0,
        error_message: errorMessage,
        error_code: error.videoErrorCode || '',
        session_error_reason: error.videoSessionErrorReason || '',
      });
      failCompatibilityPlayback(
        active,
        errorMessage,
        'Compatibility playback could not start: ' + errorMessage
      );
      return;
    }
    ctx.reportVideoDiagnostic({
      level: 'warn',
      message: 'Compatibility seek restart failed; scheduling recovery',
      seek_reason: reason || '',
      requested_time: clampedTarget,
      error_message: error && error.message ? String(error.message) : '',
    });
    scheduleCompatibilityRecovery(reason || 'restart-failed', clampedTarget, null);
  }
}

  ctx.destroyHlsController = destroyHlsController;
  ctx.clearCompatibilityManifestStallTimer = clearCompatibilityManifestStallTimer;
  ctx.clearCompatibilityRecoveryTimer = clearCompatibilityRecoveryTimer;
  ctx.resetCompatibilityRecoveryState = resetCompatibilityRecoveryState;
  ctx.compatibilityRecoveryDelayMs = compatibilityRecoveryDelayMs;
  ctx.isStaleOrMissingSegmentHlsError = isStaleOrMissingSegmentHlsError;
  ctx.scheduleCompatibilityRecovery = scheduleCompatibilityRecovery;
  ctx.scheduleCompatibilityVideoCopyFallback = scheduleCompatibilityVideoCopyFallback;
  ctx.scheduleCompatibilityAudioCopyFallback = scheduleCompatibilityAudioCopyFallback;
  ctx.compatibilityForcedVideoTranscodeRetryKey = compatibilityForcedVideoTranscodeRetryKey;
  ctx.compatibilityForcedAudioTranscodeRetryKey = compatibilityForcedAudioTranscodeRetryKey;
  ctx.handleCompatibilityHlsError = handleCompatibilityHlsError;
  ctx.resetCompatibilityBufferState = resetCompatibilityBufferState;
  ctx.compatibilitySeekableRanges = compatibilitySeekableRanges;
  ctx.compatibilityBufferedRanges = compatibilityBufferedRanges;
  ctx.noteEncodedMediaEndFromFragment = noteEncodedMediaEndFromFragment;
  ctx.compatibilityStartBufferReady = compatibilityStartBufferReady;
  ctx.compatibilityBufferedSecondsAhead = compatibilityBufferedSecondsAhead;
  ctx.waitForCompatibilityStartupSubtitles = waitForCompatibilityStartupSubtitles;
  ctx.showCompatibilitySubtitleWaitStage = showCompatibilitySubtitleWaitStage;
  ctx.revealCompatibilityPlaybackWhenReady = revealCompatibilityPlaybackWhenReady;
  ctx.maybeRevealCompatibilityPlayback = maybeRevealCompatibilityPlayback;
  ctx.noteCompatibilityFragmentLoading = noteCompatibilityFragmentLoading;
  ctx.noteCompatibilityFragmentLoaded = noteCompatibilityFragmentLoaded;
  ctx.noteCompatibilityFragmentBuffered = noteCompatibilityFragmentBuffered;
  ctx.failCompatibilityPlayback = failCompatibilityPlayback;
  ctx.clearCompatibilitySessionStatusPoll = clearCompatibilitySessionStatusPoll;
  ctx.scheduleCompatibilitySessionStatusPoll = scheduleCompatibilitySessionStatusPoll;
  ctx.pollCompatibilitySessionStatus = pollCompatibilitySessionStatus;
  ctx.clearCompatibilitySessionProgressReport = clearCompatibilitySessionProgressReport;
  ctx.compatibilityMediaPlaybackSeconds = compatibilityMediaPlaybackSeconds;
  ctx.compatibilityPlaybackState = compatibilityPlaybackState;
  ctx.armCompatibilityProgressBurst = armCompatibilityProgressBurst;
  ctx.compatibilitySessionProgressReportDelayMs = compatibilitySessionProgressReportDelayMs;
  ctx.scheduleCompatibilitySessionProgressReport = scheduleCompatibilitySessionProgressReport;
  ctx.requestCompatibilitySessionProgressReport = requestCompatibilitySessionProgressReport;
  ctx.reportCompatibilitySessionProgress = reportCompatibilitySessionProgress;
  ctx.attachCompatibilityVideo = attachCompatibilityVideo;
  ctx.createCompatibilitySession = createCompatibilitySession;
  ctx.postStopCompatibilitySession = postStopCompatibilitySession;
  ctx.trySeekCompatibilityInSession = trySeekCompatibilityInSession;
  ctx.restartCompatibilityAt = restartCompatibilityAt;
  ctx.stopCompatibilitySession = stopCompatibilitySession;
  ctx.hlsErrorTargetsCurrentSession = hlsErrorTargetsCurrentSession;
  ctx.showVideoPlaybackErrorToast = showVideoPlaybackErrorToast;
  ctx.applyCorruptMediaRecovery = applyCorruptMediaRecovery;
  ctx.probeAndRecoverFromCorruptSection = probeAndRecoverFromCorruptSection;
  ctx.maybeHandlePendingMediaError = maybeHandlePendingMediaError;
  ctx.clearCompatibilityStallWatchdog = clearCompatibilityStallWatchdog;
  ctx.noteCompatibilityFragmentBuffered = noteCompatibilityFragmentBuffered;
  ctx.compatibilityApi = {
    restartAt: restartCompatibilityAt,
    stopSession: stopCompatibilitySession,
  };

  if (ctx.els.videoEl) {
    ctx.els.videoEl.addEventListener('loadeddata', function () {
      if (ctx.state.playbackMode !== 'compatibility') return;
      if (!ctx.state.hlsController) {
        ctx.state.compatibilityBufferedFragmentCount = Math.max(
          ctx.state.compatibilityBufferedFragmentCount,
          COMPATIBILITY_START_BUFFER_FRAGMENTS
        );
        maybeRevealCompatibilityPlayback(ctx.activeItemTitle(ctx.activeQueueItem()), ctx.state.playbackSyncToken, 'native-loadeddata');
        return;
      }
      if (compatibilityBufferedSecondsAhead() >= 6) {
        maybeRevealCompatibilityPlayback(ctx.activeItemTitle(ctx.activeQueueItem()), ctx.state.playbackSyncToken, 'media-loadeddata');
      }
    });
    ctx.els.videoEl.addEventListener('canplay', function () {
      if (ctx.state.playbackMode !== 'compatibility') return;
      if (!ctx.state.hlsController) {
        ctx.state.compatibilityBufferedFragmentCount = Math.max(
          ctx.state.compatibilityBufferedFragmentCount,
          COMPATIBILITY_START_BUFFER_FRAGMENTS
        );
        maybeRevealCompatibilityPlayback(ctx.activeItemTitle(ctx.activeQueueItem()), ctx.state.playbackSyncToken, 'native-canplay');
        return;
      }
      if (compatibilityBufferedSecondsAhead() >= 6) {
        maybeRevealCompatibilityPlayback(ctx.activeItemTitle(ctx.activeQueueItem()), ctx.state.playbackSyncToken, 'media-canplay');
      }
    });
    ctx.els.videoEl.addEventListener('waiting', function () {
      if (ctx.state.playbackMode !== 'compatibility') return;
      ctx.reportVideoDiagnostic({level: 'debug', message: 'Video element waiting'});
      if (!ctx.playbackShouldBeRunning() || ctx.state.seekRestartInProgress) return;
      if (ctx.state.compatibilityPlaybackRevealed) return;
      var active = ctx.activeQueueItem();
      ctx.showLoadingOverlay({
        title: ctx.activeItemTitle(active),
        meta: 'Buffering compatibility playback.',
        progress: 0.96,
      });
    });
    ctx.els.videoEl.addEventListener('stalled', function () {
      if (ctx.state.playbackMode !== 'compatibility') return;
      ctx.reportVideoDiagnostic({level: 'warn', message: 'Video element stalled'});
      maybeHandlePendingMediaError('stalled');
    });
    ctx.els.videoEl.addEventListener('seeking', function () {
      if (ctx.state.playbackMode === 'compatibility') {
        armCompatibilityProgressBurst();
        requestCompatibilitySessionProgressReport('seeking', {burst: true});
        ctx.reportVideoDiagnostic({
          level: 'debug',
          message: 'Video element seeking',
          requested_time: ctx.state.requestedSeekSeconds,
          actual_global_time: ctx.currentGlobalPlaybackSeconds(),
          source_start_seconds: ctx.state.compatibilityStartSeconds,
          media_seekable: ctx.mediaRangesSummary(ctx.els.videoEl.seekable),
          media_buffered: ctx.mediaRangesSummary(ctx.els.videoEl.buffered),
        });
      }
      ctx.syncPlaybackProgress();
    });
    ctx.els.videoEl.addEventListener('seeked', function () {
      if (ctx.state.playbackMode === 'compatibility') {
        armCompatibilityProgressBurst();
        requestCompatibilitySessionProgressReport('seeked', {burst: true});
        if (ctx.state.compatibilityVirtualVod) {
          void pollCompatibilitySessionStatus();
        }
        var requestedTime = ctx.state.requestedSeekSeconds;
        var actualTime = ctx.currentGlobalPlaybackSeconds();
        ctx.reportVideoDiagnostic({
          level: 'debug',
          message: 'Video element seeked',
          requested_time: requestedTime,
          actual_global_time: actualTime,
          seek_delta: Number.isFinite(Number(requestedTime)) ? actualTime - Number(requestedTime) : '',
          source_start_seconds: ctx.state.compatibilityStartSeconds,
          media_seekable: ctx.mediaRangesSummary(ctx.els.videoEl.seekable),
          media_buffered: ctx.mediaRangesSummary(ctx.els.videoEl.buffered),
        });
      }
      ctx.state.progressSliderActive = false;
      ctx.syncPlaybackProgress();
    });
    ctx.els.videoEl.addEventListener('timeupdate', function () {
      if (ctx.state.playbackMode !== 'compatibility') return;
      requestCompatibilitySessionProgressReport('timeupdate', {immediate: false});
      maybeHandlePendingMediaError('timeupdate');
    });
    ctx.els.videoEl.addEventListener('ended', function () {
      if (ctx.state.playbackMode !== 'compatibility') return;
      maybeHandlePendingMediaError('ended');
    });
    ctx.els.videoEl.addEventListener('pause', function () {
      if (ctx.state.playbackMode !== 'compatibility') return;
      requestCompatibilitySessionProgressReport('pause', {burst: false});
    });
    ctx.els.videoEl.addEventListener('playing', function () {
      if (ctx.state.playbackMode !== 'compatibility') return;
      armCompatibilityProgressBurst();
      requestCompatibilitySessionProgressReport('playing', {burst: true});
      ctx.reportPlaybackTiming('playing');
      ctx.emitPlaybackTimingSummary({
        buffered_seconds_ahead: compatibilityBufferedSecondsAhead(),
      });
      ctx.reportVideoDiagnostic({
        level: 'info',
        message: 'Compatibility playback playing',
      });
      setPlaylistPlaybackStatus(ctx, ctx.activeQueueItem());
    });
    ctx.els.videoEl.addEventListener('error', function () {
      var active = ctx.activeQueueItem();
      if (!active) return;
      if (ctx.state.playbackMode !== 'compatibility') return;
      ctx.reportVideoDiagnostic({
        level: 'error',
        message: 'Video element error during compatibility playback',
        media_error_code: ctx.els.videoEl.error ? ctx.els.videoEl.error.code : '',
        media_error_message: ctx.els.videoEl.error ? ctx.els.videoEl.error.message : '',
      });
      if (scheduleCompatibilityVideoCopyFallback('media-element-copy-fallback', ctx.currentGlobalPlaybackSeconds(), null)) {
        return;
      }
      if (scheduleCompatibilityAudioCopyFallback('media-element-audio-copy-fallback', ctx.currentGlobalPlaybackSeconds(), null)) {
        return;
      }
      scheduleCompatibilityRecovery('media-element-error', ctx.currentGlobalPlaybackSeconds(), null);
    });
  }
}
