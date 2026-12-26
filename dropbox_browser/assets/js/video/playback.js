import {
  activeBrowseBackendId,
  createBoundedSkipState,
  resolveMediaPinViaHead,
} from '../media-library/backend-playback.js';
import {formatCorruptVideoToastMessage} from '../video-core.js';

export function initPlayback(ctx) {
function exitExpandedLayoutWhenPlaybackIsUnavailable() {
  if (typeof ctx.activeQueueItem !== 'function' || ctx.activeQueueItem()) return;
  if (typeof ctx.exitToEmbeddedPlaybackLayout === 'function') {
    void ctx.exitToEmbeddedPlaybackLayout();
  }
}

function resetPlaybackSurface(preservePendingProgress) {
  if (!ctx.els.videoEl) return;
  exitExpandedLayoutWhenPlaybackIsUnavailable();
  ctx.clearCompatibilityRecoveryTimer();
  ctx.clearCompatibilitySessionStatusPoll();
  ctx.clearCompatibilitySessionProgressReport();
  if (typeof ctx.clearCompatibilityStallWatchdog === 'function') {
    ctx.clearCompatibilityStallWatchdog();
  }
  ctx.state.compatibilityPendingMediaError = null;
  ctx.state.compatibilityHandledMediaErrorKeys = Object.create(null);
  ctx.state.compatibilityMediaErrorSkipCount = 0;
  ctx.state.compatibilityNextPlayableProbeInFlight = false;
  ctx.hideLoadingOverlay();
  ctx.flushNativeSubtitleRenderSurface();
  ctx.resetCompatibilityRecoveryState();
  ctx.state.lastPlaybackPath = '';
  ctx.state.compatibilityStartSeconds = 0;
  ctx.state.compatibilitySubtitleStreamIndex = null;
  ctx.state.compatibilitySessionVideoMode = '';
  ctx.state.compatibilitySessionVideoModeReason = '';
  ctx.state.compatibilitySessionAudioMode = '';
  ctx.state.compatibilitySessionAudioModeReason = '';
  ctx.state.requestedSeekSeconds = null;
  ctx.state.seekRestartInProgress = false;
  ctx.state.itemTransitionInProgress = false;
  if (!preservePendingProgress) ctx.state.pendingProgressPercent = null;
  ctx.state.pendingSubtitleTrackChange = false;
  ctx.state.compatibilitySessionProgressPendingImmediate = false;
  ctx.state.compatibilityProgressBurstUntilMs = 0;
  ctx.resetPlaybackProgress();
}

function clearVideoSource() {
  resetPlaybackSurface(true);
}

function trySkipUnavailablePlaylistVideo(active, effectiveRequestedBackend, skipState) {
  if (!Array.isArray(ctx.state.playlist) || ctx.state.playlist.length <= 1) return false;
  var tracker = skipState || createBoundedSkipState(ctx.state.playlist.length);
  tracker.markTried(ctx.state.currentPlaylistIndex);
  var nextIdx = (ctx.state.currentPlaylistIndex + 1) % ctx.state.playlist.length;
  if (!tracker.canTry(nextIdx)) return false;
  if (ctx.playlistApi && typeof ctx.playlistApi.showPlaylistErrorToast === 'function') {
    ctx.playlistApi.showPlaylistErrorToast(
      '"' + ctx.activeItemTitle(active) + '" is unavailable on ' + effectiveRequestedBackend + ' or Local. Skipping.'
    );
  }
  ctx.state.currentPlaylistIndex = nextIdx;
  ctx.state.activeQueueIndex = nextIdx;
  ctx.state.selectedQueueIndex = nextIdx;
  if (ctx.playlistApi && typeof ctx.playlistApi.renderPlaylist === 'function') {
    ctx.playlistApi.renderPlaylist();
  }
  void syncPlaybackForActiveItem({skipState: tracker});
  return true;
}

async function syncPlaybackForActiveItem(options) {
  var opts = options || {};
  var active = ctx.activeQueueItem();
  ctx.clearCompatibilityRecoveryTimer();
  var syncToken = ++ctx.state.playbackSyncToken;
  if (!active) {
    ctx.state.activeVideoPin = null;
    var localSessionId = String(ctx.state.compatibilitySessionId || '');
    ctx.state.playbackMode = 'none';
    ctx.state.pendingAutoplay = false;
    ctx.state.transportWantsPlay = false;
    ctx.renderAudioTrackSelector(null, null);
    ctx.renderSubtitleTrackSelector(null, null);
    await ctx.stopCompatibilitySession(localSessionId, {clearLocalFirst: true});
    resetPlaybackSurface();
    ctx.showPlaybackPlaceholder(
      'No video selected',
      'Queue a video to start compatibility playback.'
    );
    return;
  }

  var activePath = String(active.path || '');
  var requestedBackend = activeBrowseBackendId();
  var shouldPreservePin = Boolean(
    opts.preservePin
    && ctx.state.activeVideoPin
    && ctx.state.activeVideoPin.path === activePath
  );
  if (!shouldPreservePin) {
    ctx.state.activeVideoPin = {
      generation: syncToken,
      path: activePath,
      requestedBackend: requestedBackend,
      pinnedBackend: '',
      pinnedVersion: '',
    };
    if (ctx.state.probeCache && activePath) {
      delete ctx.state.probeCache[activePath];
    }
    if (ctx.state.probeFailures && activePath) {
      delete ctx.state.probeFailures[activePath];
      var failureSuffix = '|' + activePath;
      Object.keys(ctx.state.probeFailures).forEach(function (failureKey) {
        if (failureKey === activePath || failureKey.endsWith(failureSuffix)) {
          delete ctx.state.probeFailures[failureKey];
        }
      });
    }
  }
  var activePin = ctx.state.activeVideoPin;
  var effectiveRequestedBackend = (activePin && activePin.requestedBackend) || requestedBackend;
  var previousSessionId = String(ctx.state.compatibilitySessionId || '');
  var previousSessionPath = String(ctx.state.compatibilitySessionPath || '');
  resetPlaybackSurface();
  ctx.resetSubtitlesForActiveItemChange(active);
  if (previousSessionPath !== activePath) {
    ctx.state.itemTransitionInProgress = true;
    ctx.showLoadingOverlay(ctx.loadingOverlayCopy(
      active,
      'Preparing compatibility playback.',
      0.1
    ));
    try {
      await ctx.stopCompatibilitySession(previousSessionId, {
        clearLocalFirst: true,
        transitionToken: syncToken,
      });
    }
    finally {
      if (syncToken === ctx.state.playbackSyncToken) {
        ctx.state.itemTransitionInProgress = false;
      }
    }
    if (syncToken !== ctx.state.playbackSyncToken) return;
  }

  if (!ctx.state.playbackStatusLoaded) {
    if (!ctx.state.loadingPlaybackStatus) void ctx.loadPlaybackStatus();
    ctx.state.playbackMode = 'loading';
    ctx.renderAudioTrackSelector(active, null);
    ctx.showPlaybackPlaceholder(ctx.activeItemTitle(active), 'Loading video playback capabilities.');
    ctx.showLoadingOverlay(ctx.loadingOverlayCopy(active, 'Loading video playback capabilities.', 0.08));
    ctx.setStatus('Loading video playback capabilities.');
    return;
  }

  ctx.showPlaybackPlaceholder(ctx.activeItemTitle(active), '');

  if (!ctx.state.compatibilityAvailable) {
    var unavailableSessionId = String(ctx.state.compatibilitySessionId || '');
    ctx.state.pendingAutoplay = false;
    ctx.state.transportWantsPlay = false;
    ctx.state.playbackMode = 'compatibility-unavailable';
    ctx.renderAudioTrackSelector(active, null);
    ctx.renderSubtitleTrackSelector(active, null);
    await ctx.stopCompatibilitySession(unavailableSessionId, {clearLocalFirst: true});
    if (syncToken !== ctx.state.playbackSyncToken) return;
    ctx.showPlaybackPlaceholder(ctx.activeItemTitle(active), ctx.compatibilityNeededMeta(active));
    ctx.setStatus(ctx.compatibilityNeededStatus());
    return;
  }

  ctx.setPlaybackSummary(ctx.activeItemTitle(active), ctx.compatibilityNeededMeta(active));
  ctx.resetPlaybackTiming(active.path || '', 'initial-playback');
  ctx.showLoadingOverlay(ctx.loadingOverlayCopy(
    active,
    'Inspecting video tracks and preparing compatibility playback.',
    0.22
  ));
  ctx.setStatus(ctx.compatibilityNeededStatus());
  // Only issue HEAD /file to verify (pinnedBackend, pinnedVersion) when a
  // client sessionStorage probe entry already exists for this backend+path.
  // On cold starts (no client cache entry), skip HEAD /file completely so
  // /video/endpoints/probe resolves the pin + metadata in one round-trip.
  if (
    effectiveRequestedBackend
    && activePin
    && !activePin.pinnedVersion
    && typeof fetch === 'function'
    && typeof ctx.hasCachedProbeForBackendPath === 'function'
    && ctx.hasCachedProbeForBackendPath(effectiveRequestedBackend, activePath)
  ) {
    var headPin = await resolveMediaPinViaHead(fetch, {
      path: activePath,
      backend: effectiveRequestedBackend,
    });
    if (syncToken !== ctx.state.playbackSyncToken || ctx.state.activeVideoPin !== activePin) return;
    if (headPin.ok && headPin.pin) {
      activePin.requestedBackend = headPin.pin.requestedBackend || effectiveRequestedBackend;
      activePin.pinnedBackend = headPin.pin.pinnedBackend;
      activePin.pinnedVersion = headPin.pin.pinnedVersion;
    }
  }
  ctx.reportPlaybackTiming('probe_start', {probe_cache_hit: Boolean(ctx.state.probeCache[active.path || ''])});
  var probePayload = await ctx.ensureAudioTracksForItem(active);
  ctx.reportPlaybackTiming('probe_complete', {probe_cache_hit: Boolean(ctx.state.probeCache[active.path || ''])});
  ctx.renderSubtitleTrackSelector(active, probePayload);
  if (syncToken !== ctx.state.playbackSyncToken || ctx.state.activeVideoPin !== activePin) return;
  if (!probePayload) {
    var probeErr = ctx.state.lastProbeError;
    if (
      effectiveRequestedBackend
      && probeErr
      && probeErr.path === activePath
      && probeErr.kind === 'unavailable'
      && trySkipUnavailablePlaylistVideo(active, effectiveRequestedBackend, opts.skipState)
    ) {
      return;
    }
    ctx.state.pendingAutoplay = false;
    ctx.state.transportWantsPlay = false;
    ctx.state.playbackMode = 'compatibility-error';
    var unavailableMsg = effectiveRequestedBackend && probeErr && probeErr.kind === 'unavailable'
      ? 'No playable videos available on ' + effectiveRequestedBackend + ' or Local.'
      : 'Could not inspect video tracks for compatibility playback.';
    if (!(effectiveRequestedBackend && probeErr && probeErr.kind === 'unavailable')) {
      var probeFailToast = formatCorruptVideoToastMessage({
        filename: ctx.activeItemTitle(active),
        path: activePath,
        errorAtSeconds: 0,
        resumeAtSeconds: null,
        prematureEof: true,
        unplayableFromStart: true,
        formatTime: ctx.formatPlaybackTime,
      });
      if (typeof ctx.showVideoPlaybackErrorToast === 'function') {
        ctx.showVideoPlaybackErrorToast(probeFailToast);
      } else if (ctx.playlistApi && typeof ctx.playlistApi.showPlaylistErrorToast === 'function') {
        ctx.playlistApi.showPlaylistErrorToast(probeFailToast);
      }
    }
    ctx.showPlaybackPlaceholder(ctx.activeItemTitle(active), unavailableMsg);
    ctx.setStatus(unavailableMsg);
    ctx.resetPlaybackProgress();
    return;
  }
  if (
    activePin
    && activePin.pinnedBackend
    && ctx.recentApi
    && typeof ctx.recentApi.recordPlaybackStart === 'function'
  ) {
    var activePlaylistItem = ctx.state.playlist && ctx.state.playlist[ctx.state.currentPlaylistIndex];
    if (activePlaylistItem) {
      ctx.recentApi.recordPlaybackStart(
        activePlaylistItem,
        ctx.state.activePlaylist && ctx.state.activePlaylist.name ? ctx.state.activePlaylist.name : 'New Playlist',
        undefined,
        {backend: activePin.pinnedBackend, updateResolvedBackend: true}
      );
    }
  }
  var audioStreamIndex = ctx.selectedAudioStreamIndex(active, probePayload);
  var burnedInSubtitleStreamIndex = ctx.selectedBurnedInSubtitleStreamIndex(active, probePayload);
  var waitingForSelectedSubtitles = ctx.subtitlesEnabledForItem(active, probePayload)
    && burnedInSubtitleStreamIndex === null;
  try {
    ctx.showLoadingOverlay(ctx.loadingOverlayCopy(active, 'Creating the local HLS compatibility session.', 0.48));
    ctx.reportPlaybackTiming('session_create_requested');
    var session = await ctx.createCompatibilitySession(
      active,
      audioStreamIndex,
      0,
      burnedInSubtitleStreamIndex,
      {transitionToken: syncToken},
    );
    if (syncToken !== ctx.state.playbackSyncToken) {
      await ctx.postStopCompatibilitySession(session.session_id || '', {transitionToken: syncToken});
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
      server_session_create_elapsed_ms: session.session_create_elapsed_ms,
      video_mode: session.video_mode || '',
      audio_mode: session.audio_mode || '',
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
    ctx.state.itemTransitionInProgress = true;
    try {
      ctx.attachCompatibilityVideo(
        session.playlist_url,
        ctx.activeItemTitle(active),
        'Playing through a local HLS compatibility session.',
        Number(session.start_time_seconds) || 0,
        syncToken,
        {virtualVod: Boolean(session.virtual_vod)}
      );
    }
    finally {
      if (syncToken === ctx.state.playbackSyncToken) {
        ctx.state.itemTransitionInProgress = false;
      }
    }
    ctx.state.compatibilitySubtitleStreamIndex = ctx.normalizeSubtitleStreamIndex(session.subtitle_stream_index);
    if (waitingForSelectedSubtitles) ctx.showCompatibilitySubtitleWaitStage(active);
    ctx.scheduleSubtitlesAfterPlaybackReady(
      active,
      probePayload,
      Number(session.start_time_seconds) || 0,
      syncToken,
      'initial-playback'
    );
  }
  catch (error) {
    if (syncToken !== ctx.state.playbackSyncToken) return;
    ctx.state.compatibilitySessionId = '';
    ctx.state.compatibilitySubtitleStreamIndex = null;
    ctx.state.playbackMode = 'compatibility';
    if (error && (error.videoErrorCode === 'session_cap_reached' || error.nonRetryable)) {
      var errMsg = error && error.message ? String(error.message) : 'Failed to start compatibility playback.';
      ctx.reportVideoDiagnostic({
        level: 'warn',
        message: 'Compatibility playback start rejected without recovery',
        http_status: Number(error.httpStatus) || 0,
        error_code: error.videoErrorCode || '',
        error_message: errMsg,
      });
      if (typeof ctx.failCompatibilityPlayback === 'function') {
        ctx.failCompatibilityPlayback(active, errMsg, 'Compatibility playback could not start: ' + errMsg);
      }
      return;
    }
    ctx.reportVideoDiagnostic({
      level: 'warn',
      message: 'Compatibility playback start failed; scheduling recovery',
    });
    ctx.scheduleCompatibilityRecovery('initial-start-failed', 0, null);
  }
}

  ctx.resetPlaybackSurface = resetPlaybackSurface;
  ctx.clearVideoSource = clearVideoSource;
  ctx.syncPlaybackForActiveItem = syncPlaybackForActiveItem;
  ctx.playbackApi = {
    syncForActiveItem: syncPlaybackForActiveItem,
  };
}
