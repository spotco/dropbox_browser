import {
  activeBrowseBackendId,
  buildMediaFileUrl,
  createBoundedSkipState,
  resolveMediaPinViaHead,
  verifyPinnedMediaViaHead,
} from '../media-library/backend-playback.js';
import {formatPlaybackTime, setPlaylistPlaybackStatus} from '../media-library/shared.js';
import {registerAudioSessionTarget} from '../media-library/audio-session.js';
import {
  bindMediaSession,
  claimMediaSession,

  releaseMediaSession,
  updateMediaSession
} from '../media-library/media-session.js';
import {createMetadataController} from './metadata.js';
import {
  ensureShuffleState,
  rebuildShuffleSequence as rebuildShuffleSequenceState,
  resolveNextPlaylistIndex,
  resolvePreviousPlaylistIndex
} from './shuffle-helpers.js';

export function initPlayback(ctx) {
  var els = ctx.els;
  var state = ctx.state;
  var metadata = createMetadataController(ctx);

  function playbackLoadRetryLimit() {
    var limit = Number(state.playbackLoadRetryLimit);
    if (!Number.isFinite(limit) || limit < 0) return 3;
    return Math.floor(limit);
  }

  function playbackLoadRetryDelayMs() {
    var delayMs = Number(state.playbackLoadRetryDelayMs);
    if (!Number.isFinite(delayMs) || delayMs < 0) return 750;
    return delayMs;
  }

  function currentSong() {
    return state.playlist[state.currentPlaylistIndex] || null;
  }

  function currentSongWithPin() {
    var song = currentSong();
    if (!song) return null;
    var path = String(song.stream_path || song.rel_path || '');
    if (state.activePlaybackPin && path && path === state.activePlaybackPin.path) {
      return songWithPinMetadata(song, state.activePlaybackPin);
    }
    return song;
  }

  function currentSongFailureLabel(song) {
    if (!song) return 'Unknown file';
    return song.remote_path || song.stream_path || song.rel_path || song.filename || song.display_name || 'Unknown file';
  }

  function setPlaybackStatus(message) {
    ctx.pane.dataset.playbackStatus = message || '';
    if (message) ctx.setStatus(message);
  }

  function clearPlaybackRetryTimer() {
    if (!state.playbackRetryTimer) return;
    window.clearTimeout(state.playbackRetryTimer);
    state.playbackRetryTimer = null;
  }

  function resetPlaybackLoadRetries(remotePath) {
    clearPlaybackRetryTimer();
    state.playbackLoadRetryCount = 0;
    state.playbackRetryRemotePath = remotePath || null;
  }

  function setButtonLabel(button, text) {
    var label;
    if (!button) return;
    label = button.querySelector('.music-button-label');
    if (label) label.textContent = text;
    else button.textContent = text;
  }

  function setButtonIcon(button, iconUrl) {
    var icon;
    if (!button) return;
    icon = button.querySelector('.music-button-icon');
    if (icon) icon.src = iconUrl;
  }

  function setPlayPauseVisualState(isPlaying) {
    if (els.playButton) {
      els.playButton.setAttribute('aria-label', isPlaying ? 'Pause' : 'Play');
      els.playButton.title = isPlaying ? 'Pause' : 'Play';
      setButtonLabel(els.playButton, isPlaying ? 'Pause' : 'Play');
      setButtonIcon(
        els.playButton,
        isPlaying
          ? '/assets/icons/material-icon-theme/music-pause.svg'
          : '/assets/icons/material-icon-theme/music-play.svg'
      );
      els.playButton.setAttribute('data-state', isPlaying ? 'pause' : 'play');
    }
    if (els.pauseButton) {
      els.pauseButton.hidden = true;
      els.pauseButton.classList.add('hidden');
    }
  }

  function setTimeLabel(el, seconds) {
    if (el) el.textContent = formatPlaybackTime(seconds);
  }

  function finiteDuration() {
    if (!els.audio) return null;
    if (!Number.isFinite(els.audio.duration) || els.audio.duration < 0) return null;
    return els.audio.duration;
  }

  function finiteCurrentTime() {
    if (!els.audio) return 0;
    if (!Number.isFinite(els.audio.currentTime) || els.audio.currentTime < 0) return 0;
    return els.audio.currentTime;
  }

  function resetProgressDisplay() {
    if (els.progressSlider) {
      els.progressSlider.min = '0';
      els.progressSlider.max = '0';
      els.progressSlider.value = '0';
    }
    setTimeLabel(els.elapsedTimeEl, 0);
    setTimeLabel(els.totalTimeEl, 0);
  }

  function paintDurationDisplay() {
    var duration = finiteDuration();
    if (els.progressSlider) {
      els.progressSlider.min = '0';
      els.progressSlider.max = duration === null ? '0' : String(duration);
      if (!state.scrubberDragging) {
        els.progressSlider.value = String(Math.min(finiteCurrentTime(), duration === null ? 0 : duration));
      }
    }
    setTimeLabel(els.totalTimeEl, duration === null ? 0 : duration);
  }

  function paintCurrentTimeDisplay() {
    var duration = finiteDuration();
    var currentTime = finiteCurrentTime();
    if (els.progressSlider && !state.scrubberDragging) {
      els.progressSlider.value = String(Math.min(currentTime, duration === null ? currentTime : duration));
    }
    setTimeLabel(els.elapsedTimeEl, currentTime);
  }

  function paintPlaybackDisplay() {
    var shouldPaintDuration = state.playbackDurationDirty;
    var shouldPaintCurrentTime = state.playbackCurrentTimeDirty;
    state.playbackDurationDirty = false;
    state.playbackCurrentTimeDirty = false;
    if (shouldPaintDuration) paintDurationDisplay();
    if (shouldPaintCurrentTime) paintCurrentTimeDisplay();
    state.playbackUiLastPaintMs = Date.now();
  }

  function syncDurationDisplay() {
    state.playbackDurationDirty = true;
    ctx.layoutApi.schedulePlaybackDisplayPaint();
  }

  function syncCurrentTimeDisplay() {
    state.playbackCurrentTimeDirty = true;
    ctx.layoutApi.schedulePlaybackDisplayPaint();
  }

  function repaintPlaybackDisplay() {
    state.playbackDurationDirty = true;
    state.playbackCurrentTimeDirty = true;
    if (!ctx.layoutApi.playbackUiMayPaint()) return;
    ctx.layoutApi.clearPlaybackUiPaintTimer();
    paintPlaybackDisplay();
  }

  function applySeekFromSlider() {
    var duration;
    var targetTime;
    if (!els.audio || !els.progressSlider) return;
    duration = finiteDuration();
    if (duration === null) return;
    targetTime = Number(els.progressSlider.value);
    if (!Number.isFinite(targetTime)) targetTime = 0;
    targetTime = Math.max(0, Math.min(targetTime, duration));
    els.audio.currentTime = targetTime;
    syncCurrentTimeDisplay();
    claimMusicMediaSession();
  }

  // System media controls (navigator.mediaSession via the shared owner in
  // media-library/media-session.js). Publishing rides on the existing audio
  // events; there is no media-session timer.
  function audioIsPlaying() {
    return !!(els.audio && !els.audio.paused && !els.audio.ended);
  }

  function musicMediaSessionSnapshot() {
    var song = currentSong();
    var duration = finiteDuration();
    var artworkUrl = state.currentArtObjectUrl || '';
    return {
      title: state.mediaSessionTitle || (song ? (song.display_name || song.filename || '') : ''),
      artist: state.mediaSessionArtist || '',
      album: '',
      artworkUrl: artworkUrl,
      artworkType: artworkUrl ? (state.currentArtMime || '') : '',
      position: finiteCurrentTime(),
      duration: duration,
      playbackRate: 1,
      canSeek: duration !== null && duration > 0
    };
  }

  function publishMusicMediaSession(playbackState, flush) {
    var snapshot;
    if (!currentSong()) return;
    snapshot = musicMediaSessionSnapshot();
    if (playbackState) snapshot.playbackState = playbackState;
    updateMediaSession('music', snapshot, {flush: !!flush});
  }

  function publishMusicMediaSessionPosition(flush) {
    // The slider drag and the element's own seeking flag share this state;
    // the final position is flushed from 'seeked'.
    if (state.scrubberDragging) return;
    publishMusicMediaSession(null, flush);
  }

  function refreshMediaSessionMetadata() {
    publishMusicMediaSession(null, true);
  }

  // A user play/pause/seek/skip in this player takes the session back even
  // when the video pane currently owns it.
  function claimMusicMediaSession() {
    if (!currentSong()) return;
    publishMusicMediaSession(audioIsPlaying() ? 'playing' : 'paused', true);
    claimMediaSession('music');
  }

  function releaseMusicMediaSession() {
    releaseMediaSession('music');
  }

  function seekMusicTo(seconds) {
    var duration;
    var targetTime;
    if (!els.audio) return;
    duration = finiteDuration();
    if (duration === null) return;
    targetTime = Number(seconds);
    if (!Number.isFinite(targetTime)) return;
    targetTime = Math.max(0, Math.min(targetTime, duration));
    els.audio.currentTime = targetTime;
    syncCurrentTimeDisplay();
    claimMusicMediaSession();
  }


  function clampVolume(value) {
    if (!Number.isFinite(value)) return state.defaultVolume;
    return Math.max(0, Math.min(value, 1));
  }

  function setVolumeUi(volume) {
    if (els.volumeSlider) els.volumeSlider.value = String(volume);
  }

  function restoreVolume() {
    var storedVolume = Settings.get('music-volume', state.defaultVolume);
    var volume = clampVolume(Number(storedVolume));
    if (els.audio) els.audio.volume = volume;
    setVolumeUi(volume);
    return volume;
  }

  function persistVolume(volume) {
    Settings.set('music-volume', volume);
  }

  function applyVolumeFromSlider() {
    var volume;
    if (!els.volumeSlider) return;
    volume = clampVolume(Number(els.volumeSlider.value));
    if (els.audio) els.audio.volume = volume;
    setVolumeUi(volume);
    persistVolume(volume);
  }

  function restoreShuffleEnabled() {
    state.shuffleEnabled = !!Settings.get('music-shuffle-enabled', state.defaultShuffleEnabled);
    if (!state.shuffleEnabled) ctx.playlistApi.resetShuffleBag();
  }

  function persistShuffleEnabled() {
    Settings.set('music-shuffle-enabled', state.shuffleEnabled);
  }

  function restoreLoopPlaylist() {
    state.loopPlaylist = !!Settings.get('music-loop-playlist', state.defaultLoopPlaylist);
  }

  function persistLoopPlaylist() {
    Settings.set('music-loop-playlist', state.loopPlaylist);
  }

  function resetShuffleSequence() {
    state.shuffleSequence = [];
    state.shuffleCursor = -1;
  }

  function shuffleNavigationInput() {
    return {
      playlistLength: state.playlist.length,
      currentPlaylistIndex: state.currentPlaylistIndex,
      shuffleEnabled: state.shuffleEnabled,
      loopPlaylist: state.loopPlaylist,
      shuffleSequence: state.shuffleSequence,
      shuffleCursor: state.shuffleCursor
    };
  }

  function applyShuffleNavigationResult(result) {
    state.shuffleSequence = result.shuffleSequence;
    state.shuffleCursor = result.shuffleCursor;
    return result.index;
  }

  function rebuildShuffleSequence(currentIndex) {
    var index = Number.isInteger(currentIndex) ? currentIndex : state.currentPlaylistIndex;
    var rebuilt = rebuildShuffleSequenceState(state.playlist.length, index);
    state.shuffleSequence = rebuilt.shuffleSequence;
    state.shuffleCursor = rebuilt.shuffleCursor;
  }

  function ensureShuffleSequence() {
    var ensured = ensureShuffleState(shuffleNavigationInput());
    state.shuffleSequence = ensured.shuffleSequence;
    state.shuffleCursor = ensured.shuffleCursor;
  }

  function syncShuffleCursorForIndex(index) {
    var sequenceIndex;
    if (!state.shuffleEnabled) return;
    ensureShuffleSequence();
    sequenceIndex = state.shuffleSequence.indexOf(index);
    if (sequenceIndex === -1) {
      rebuildShuffleSequence(index);
      return;
    }
    state.shuffleCursor = sequenceIndex;
  }

  var activePinResolveController = null;
  var activePinResolveGeneration = 0;

  function abortActivePinResolve() {
    activePinResolveGeneration += 1;
    if (activePinResolveController) {
      try { activePinResolveController.abort(); } catch (_err) {}
      activePinResolveController = null;
    }
  }

  function clearCurrentSong() {
    abortActivePinResolve();
    musicPlayRequestToken += 1;
    state.activePlaybackPin = null;
    markMusicStopped();
    resetPlaybackLoadRetries(null);
    metadata.clearMetadataRequest();
    metadata.revokeCurrentArtObjectUrl();
    if (ctx.waveformApi) ctx.waveformApi.setActiveSong(null);
    state.currentPlaylistIndex = -1;
    if (els.audio) {
      els.audio.pause();
      els.audio.removeAttribute('src');
      els.audio.load();
    }
    metadata.resetNowPlayingForSong(null);
    setPlayPauseVisualState(false);
    setPlaybackStatus('');
    releaseMusicMediaSession();
  }

  function streamUrl(song) {
    if (!song) return '';
    var path = String(song.stream_path || song.rel_path || '');
    var pin = state.activePlaybackPin;
    if (pin && pin.url && pin.path === path) {
      return pin.url;
    }
    var backend = activeBrowseBackendId();
    if (backend) {
      // Never build an unpinned /file?backend=... URL in backend-aware mode;
      // audio loads must always carry an established pin from HEAD resolution.
      return '';
    }
    return '/file?path=' + encodeURIComponent(path) + '&source=remote&path_schema=2';
  }

  var musicPlayRequestToken = 0;
  // User intent, separate from the element paused flag. An interruption pauses
  // the element and fires 'pause' without going through pausePlayback().
  var musicWantsPlayback = false;
  var musicPlaybackGeneration = 0;

  function markMusicPlaying() {
    musicWantsPlayback = true;
  }

  function markMusicPaused() {
    musicWantsPlayback = false;
  }

  function markMusicItem() {
    musicPlaybackGeneration += 1;
    musicWantsPlayback = true;
  }

  function markMusicStopped() {
    musicWantsPlayback = false;
    musicPlaybackGeneration += 1;
  }

  function handlePlayPromise(playPromise) {
    var playRequestToken = ++musicPlayRequestToken;
    var requestedSong = currentSong();
    var requestedRemotePath = requestedSong ? requestedSong.remote_path : null;
    if (playPromise && typeof playPromise.catch === 'function') {
      playPromise.catch(function (err) {
        var song;
        // Ignore rejections from superseded play requests or cleared/changed
        // tracks (e.g. AbortError when clearCurrentSong() or a track switch
        // interrupts a pending play()) so stale promises cannot clobber the
        // current playback state or drift/unavailable status message.
        if (playRequestToken !== musicPlayRequestToken) return;
        song = currentSong();
        if (!song || song.remote_path !== requestedRemotePath) return;
        if (audioIsPlaying()) return;
        setPlayPauseVisualState(false);
        setPlaybackStatus((err && err.message) || 'Browser blocked playback until user interaction.');
        // A blocked play() is not permission to start later without a gesture.
        markMusicPaused();
        publishMusicMediaSession('paused', true);
      });
    }
  }

  function songWithPinMetadata(song, pin) {
    if (!song) return null;
    if (!pin || !pin.pinnedBackend) return song;
    return Object.assign({}, song, {
      pinned_backend_id: pin.pinnedBackend,
      pinned_version: pin.pinnedVersion || '',
      resolved_backend_id: pin.pinnedBackend,
      source_version: pin.pinnedVersion || '',
      content_identity: pin.contentIdentity || '',
    });
  }

  function loadSongIntoAudio(song, forceReload) {
    if (!els.audio) return;
    if (!streamUrl(song)) return;
    if (forceReload) {
      els.audio.pause();
      els.audio.removeAttribute('src');
      els.audio.load();
    }
    els.audio.src = streamUrl(song);
    handlePlayPromise(els.audio.play());
  }

  function clearAudioElementSource() {
    if (!els.audio) return;
    els.audio.pause();
    els.audio.removeAttribute('src');
    els.audio.load();
  }

  function startPinnedOrLegacyLoad(song, index, skipState, direction) {
    var requestedBackend = activeBrowseBackendId();
    var path = String((song && (song.stream_path || song.rel_path)) || '');
    state.activePlaybackPin = null;
    if (!requestedBackend || typeof fetch !== 'function') {
      if (ctx.waveformApi) ctx.waveformApi.setActiveSong(song);
      loadSongIntoAudio(song, false);
      return;
    }
    // Stop and clear any previous track immediately so old audio never keeps
    // playing while HEAD is pending or after a transient HEAD failure.
    clearAudioElementSource();
    abortActivePinResolve();
    var gen = activePinResolveGeneration;
    activePinResolveController = typeof AbortController === 'function' ? new AbortController() : null;
    resolveMediaPinViaHead(fetch, {
      path: path,
      backend: requestedBackend,
      signal: activePinResolveController ? activePinResolveController.signal : undefined,
    }).then(function (result) {
      if (gen !== activePinResolveGeneration) return;
      activePinResolveController = null;
      if (result.aborted) return;
      if (result.ok && result.pin) {
        state.activePlaybackPin = result.pin;
        if (ctx.recentApi && typeof ctx.recentApi.recordPlaybackStart === 'function' && result.pin.pinnedBackend) {
          ctx.recentApi.recordPlaybackStart(
            song,
            state.activePlaylist && state.activePlaylist.name ? state.activePlaylist.name : 'New Playlist',
            undefined,
            {backend: result.pin.pinnedBackend, updateResolvedBackend: true}
          );
        }
        if (ctx.waveformApi) ctx.waveformApi.setActiveSong(songWithPinMetadata(song, result.pin));
        loadSongIntoAudio(song, false);
        return;
      }
      if (result.kind === 'transient') {
        clearAudioElementSource();
        setPlayPauseVisualState(false);
        markMusicPaused();
        var errMsg = 'Backend "' + requestedBackend + '" is temporarily unavailable (HTTP ' + (result.status || 'network') + ').';
        setPlaybackStatus(errMsg);
        if (ctx.playlistApi && typeof ctx.playlistApi.showPlaylistErrorToast === 'function') {
          ctx.playlistApi.showPlaylistErrorToast(errMsg);
        }
        return;
      }
      var unavailableReason = result.reason === 'missing_identity_headers'
        ? '"' + currentSongFailureLabel(song) + '" returned incomplete source identity from ' + requestedBackend + '. Skipping.'
        : '"' + currentSongFailureLabel(song) + '" is unavailable on ' + requestedBackend + ' or Local. Skipping.';
      // Unavailable (404/403/409 or missing identity headers): skip with bounded traversal.
      var tracker = skipState || createBoundedSkipState(state.playlist.length);
      tracker.markTried(index);
      var nextIdx = direction === 'prev' ? previousPlaylistIndex() : nextPlaylistIndex();
      if (nextIdx !== -1 && tracker.canTry(nextIdx)) {
        if (ctx.playlistApi && typeof ctx.playlistApi.showPlaylistErrorToast === 'function') {
          ctx.playlistApi.showPlaylistErrorToast(unavailableReason);
        }
        playPlaylistIndex(nextIdx, {skipState: tracker, direction: direction || 'next'});
        return;
      }
      var noneMsg = result.reason === 'missing_identity_headers'
        ? 'Could not verify source identity on ' + requestedBackend + '.'
        : 'No playable tracks found on ' + requestedBackend + ' or Local.';
      clearCurrentSong();
      setPlaybackStatus(noneMsg);
      if (ctx.playlistApi && typeof ctx.playlistApi.showPlaylistErrorToast === 'function') {
        ctx.playlistApi.showPlaylistErrorToast(noneMsg);
      }
    });
  }

  function scheduleExactSongLoadRetry(song) {
    var retryCount;
    var retryLimit = playbackLoadRetryLimit();
    if (!song) return false;
    if (state.playbackRetryRemotePath !== song.remote_path) {
      state.playbackRetryRemotePath = song.remote_path;
      state.playbackLoadRetryCount = 0;
    }
    if (state.playbackLoadRetryCount >= retryLimit) return false;
    state.playbackLoadRetryCount += 1;
    retryCount = state.playbackLoadRetryCount;
    clearPlaybackRetryTimer();
    state.playbackRetryTimer = window.setTimeout(function () {
      var current = currentSong();
      state.playbackRetryTimer = null;
      if (!current || current.remote_path !== song.remote_path) return;
      loadSongIntoAudio(current, true);
    }, playbackLoadRetryDelayMs());
    setPlaybackStatus(
      'Retrying "' + currentSongFailureLabel(song) + '" (' + retryCount + '/' + retryLimit + ')...'
    );
    return true;
  }

  function handlePinnedIdentityFailure(song, pin, result) {
    var label = currentSongFailureLabel(song);
    var backendLabel = (pin && (pin.pinnedBackend || pin.requestedBackend)) || 'active backend';
    var nextIndex = nextPlaylistIndex();
    var detail = result.kind === 'drift'
      ? '"' + label + '" changed on ' + backendLabel + ' (HTTP ' + (result.status || 409) + ').'
      : '"' + label + '" is no longer available on ' + backendLabel + ' (HTTP ' + (result.status || 404) + ').';
    resetPlaybackLoadRetries(null);
    if (nextIndex === -1) {
      clearCurrentSong();
      setPlaybackStatus(detail + ' Replay explicitly to load the updated file.');
      if (ctx.playlistApi && typeof ctx.playlistApi.showPlaylistErrorToast === 'function') {
        ctx.playlistApi.showPlaylistErrorToast(detail + ' Replay explicitly to load the updated file.');
      }
      return;
    }
    if (ctx.playlistApi && typeof ctx.playlistApi.showPlaylistErrorToast === 'function') {
      ctx.playlistApi.showPlaylistErrorToast(detail + ' Skipping to next song.');
    }
    var tracker = createBoundedSkipState(state.playlist.length);
    tracker.markTried(state.currentPlaylistIndex);
    if (tracker.canTry(nextIndex)) {
      playPlaylistIndex(nextIndex, {skipState: tracker, direction: 'next'});
      return;
    }
    clearCurrentSong();
    setPlaybackStatus(detail);
  }

  function queueSongLoadRetry(song) {
    if (!song) return false;
    if (state.playbackRetryRemotePath !== song.remote_path) {
      state.playbackRetryRemotePath = song.remote_path;
      state.playbackLoadRetryCount = 0;
    }
    // Preserve exact pinned identity (resolved backend + version) on retries.
    // Never silently re-resolve or replace a pinned track with a new version or
    // fallback backend. Check the exact pinned URL via HEAD to distinguish
    // identity drift / unavailable (explicit report + stop/skip) from transient
    // failures (retry the exact same pinned URL).
    if (state.activePlaybackPin && typeof fetch === 'function') {
      var pinnedSnapshot = state.activePlaybackPin;
      abortActivePinResolve();
      var gen = activePinResolveGeneration;
      activePinResolveController = typeof AbortController === 'function' ? new AbortController() : null;
      verifyPinnedMediaViaHead(fetch, pinnedSnapshot, {
        signal: activePinResolveController ? activePinResolveController.signal : undefined,
      }).then(function (result) {
        if (gen !== activePinResolveGeneration) return;
        activePinResolveController = null;
        if (result.aborted) return;
        var current = currentSong();
        if (!current || current.remote_path !== song.remote_path) return;
        if (state.activePlaybackPin !== pinnedSnapshot) return;
        if (result.kind === 'drift' || result.kind === 'unavailable') {
          handlePinnedIdentityFailure(current, pinnedSnapshot, result);
          return;
        }
        if (!scheduleExactSongLoadRetry(current)) {
          skipFailedSong(current);
        }
      });
      return true;
    }
    if (activeBrowseBackendId()) {
      // Refuse unpinned retries in backend-aware mode.
      return false;
    }
    return scheduleExactSongLoadRetry(song);
  }

  function skipFailedSong(song) {
    var retryLimit = playbackLoadRetryLimit();
    var failedLabel = currentSongFailureLabel(song);
    var nextIndex;
    resetPlaybackLoadRetries(null);
    nextIndex = nextPlaylistIndex();
    if (ctx.playlistApi && typeof ctx.playlistApi.showPlaylistErrorToast === 'function') {
      ctx.playlistApi.showPlaylistErrorToast(
        nextIndex === -1
          ? 'Could not load "' + failedLabel + '" after ' + retryLimit + ' retries. No next song was available.'
          : 'Could not load "' + failedLabel + '" after ' + retryLimit + ' retries. Skipping to next song.'
      );
    }
    if (nextIndex === -1) {
      clearCurrentSong();
      return;
    }
    playPlaylistIndex(nextIndex);
  }

  function playPlaylistIndex(index, options) {
    var opts = options || {};
    var song = state.playlist[index];
    if (!song) {
      clearCurrentSong();
      ctx.playlistApi.renderPlaylist();
      return;
    }
    markMusicItem();
    if (ctx.recentApi && typeof ctx.recentApi.recordPlaybackStart === 'function') {
      ctx.recentApi.recordPlaybackStart(
        song,
        state.activePlaylist && state.activePlaylist.name ? state.activePlaylist.name : 'New Playlist',
        undefined,
        {backend: activeBrowseBackendId() || ''}
      );
    }
    state.currentPlaylistIndex = index;
    resetPlaybackLoadRetries(song.remote_path || null);
    syncShuffleCursorForIndex(index);
    metadata.resetNowPlayingForSong(song);
    setPlaybackStatus('');
    setPlayPauseVisualState(true);
    setPlaylistPlaybackStatus(ctx, song);
    state.metadataLoadedRemotePath = null;
    restoreVolume();
    startPinnedOrLegacyLoad(song, index, opts.skipState || null, opts.direction || 'next');
    ctx.playlistApi.renderPlaylist();
    // Claim with the playlist display name; metadata replaces it later.
    publishMusicMediaSession('playing', true);
  }

  function playCurrentOrFirst() {
    markMusicPlaying();
    var song = currentSong();
    if (song) {
      if (activeBrowseBackendId() && !state.activePlaybackPin) {
        clearPlaybackRetryTimer();
        setPlayPauseVisualState(true);
        startPinnedOrLegacyLoad(song, state.currentPlaylistIndex, null, 'next');
        return;
      }
      if (els.audio) {
        clearPlaybackRetryTimer();
        setPlayPauseVisualState(true);
        handlePlayPromise(els.audio.play());
      }
      return;
    }
    if (state.playlist.length > 0) playPlaylistIndex(0);
  }

  function pausePlayback() {
    markMusicPaused();
    clearPlaybackRetryTimer();
    if (els.audio) els.audio.pause();
    else setPlayPauseVisualState(false);
    claimMusicMediaSession();
  }

  function togglePlayPause() {
    if (els.audio && !els.audio.paused && !els.audio.ended) {
      pausePlayback();
      return;
    }
    playCurrentOrFirst();
  }

  function nextPlaylistIndex() {
    return applyShuffleNavigationResult(resolveNextPlaylistIndex(shuffleNavigationInput()));
  }

  function previousPlaylistIndex() {
    return applyShuffleNavigationResult(resolvePreviousPlaylistIndex(shuffleNavigationInput()));
  }

  function playNextSong() {
    var index = nextPlaylistIndex();
    if (index === -1) {
      clearCurrentSong();
      return;
    }
    playPlaylistIndex(index, {direction: 'next'});
  }

  function playPreviousSong() {
    var index = previousPlaylistIndex();
    if (index !== -1) playPlaylistIndex(index, {direction: 'prev'});
  }

  function playPlaylistRemotePath(remotePath) {
    var index = ctx.playlistApi.playlistIndexByRemotePath(remotePath);
    if (index !== -1) playPlaylistIndex(index);
  }

  function updateModeButtons() {
    if (els.shuffleButton) {
      els.shuffleButton.setAttribute('aria-pressed', state.shuffleEnabled ? 'true' : 'false');
      setButtonLabel(els.shuffleButton, state.shuffleEnabled ? 'Shuffle' : 'Order');
    }
    if (els.loopButton) {
      els.loopButton.setAttribute('aria-pressed', state.loopPlaylist ? 'true' : 'false');
      setButtonLabel(els.loopButton, state.loopPlaylist ? 'Loop On' : 'Loop');
    }
  }

  function toggleShuffle() {
    state.shuffleEnabled = !state.shuffleEnabled;
    ctx.playlistApi.resetShuffleBag();
    if (state.shuffleEnabled) syncShuffleCursorForIndex(state.currentPlaylistIndex);
    else resetShuffleSequence();
    persistShuffleEnabled();
    updateModeButtons();
  }

  function toggleLoopPlaylist() {
    state.loopPlaylist = !state.loopPlaylist;
    persistLoopPlaylist();
    updateModeButtons();
  }

  ctx.playbackApi = {
    applySeekFromSlider: applySeekFromSlider,
    applyVolumeFromSlider: applyVolumeFromSlider,
    clearCurrentSong: clearCurrentSong,
    currentSong: currentSong,
    currentSongWithPin: currentSongWithPin,
    metadata: metadata,
    nextPlaylistIndex: nextPlaylistIndex,
    paintPlaybackDisplay: paintPlaybackDisplay,
    pausePlayback: pausePlayback,
    playCurrentOrFirst: playCurrentOrFirst,
    playNextSong: playNextSong,
    playPlaylistIndex: playPlaylistIndex,
    playPlaylistRemotePath: playPlaylistRemotePath,
    playPreviousSong: playPreviousSong,
    refreshMediaSessionMetadata: refreshMediaSessionMetadata,
    repaintPlaybackDisplay: repaintPlaybackDisplay,
    resetShuffleSequence: resetShuffleSequence,
    resetProgressDisplay: resetProgressDisplay,
    restoreLoopPlaylist: restoreLoopPlaylist,
    restoreShuffleEnabled: restoreShuffleEnabled,
    restoreVolume: restoreVolume,
    setButtonIcon: setButtonIcon,
    setButtonLabel: setButtonLabel,
    setPlayPauseVisualState: setPlayPauseVisualState,
    setPlaybackStatus: setPlaybackStatus,
    streamUrl: streamUrl,
    syncCurrentTimeDisplay: syncCurrentTimeDisplay,
    syncDurationDisplay: syncDurationDisplay,
    toggleLoopPlaylist: toggleLoopPlaylist,
    togglePlayPause: togglePlayPause,
    toggleShuffle: toggleShuffle,
    updateModeButtons: updateModeButtons
  };

  bindMediaSession('music', {
    play: playCurrentOrFirst,
    pause: pausePlayback,
    next: playNextSong,
    previous: playPreviousSong,
    seekTo: seekMusicTo
  });
  registerAudioSessionTarget('music', {
    wantsPlayback: function () {
      return musicWantsPlayback;
    },
    isPlaying: audioIsPlaying,
    generation: function () {
      return musicPlaybackGeneration;
    },
    play: function () {
      playCurrentOrFirst();
    }
  });
  if (typeof window !== 'undefined' && window && typeof window.addEventListener === 'function') {
    // Hiding the pane, blurring the window or pausing library polling keep the
    // session; only leaving the page releases it.
    window.addEventListener('pagehide', releaseMusicMediaSession);
    window.addEventListener('beforeunload', releaseMusicMediaSession);
  }
  if (els.playButton) els.playButton.addEventListener('click', togglePlayPause);
  if (els.pauseButton) els.pauseButton.addEventListener('click', pausePlayback);
  if (els.nextButton) els.nextButton.addEventListener('click', playNextSong);
  if (els.prevButton) els.prevButton.addEventListener('click', playPreviousSong);
  if (els.shuffleButton) els.shuffleButton.addEventListener('click', toggleShuffle);
  if (els.loopButton) els.loopButton.addEventListener('click', toggleLoopPlaylist);
  if (els.volumeSlider) {
    els.volumeSlider.addEventListener('input', applyVolumeFromSlider);
    els.volumeSlider.addEventListener('change', applyVolumeFromSlider);
  }
  if (els.progressSlider) {
    els.progressSlider.min = '0';
    els.progressSlider.addEventListener('pointerdown', function () {
      state.scrubberDragging = true;
    });
    els.progressSlider.addEventListener('pointerup', function () {
      state.scrubberDragging = false;
      applySeekFromSlider();
    });
    els.progressSlider.addEventListener('input', function () {
      state.scrubberDragging = true;
      setTimeLabel(els.elapsedTimeEl, Number(els.progressSlider.value));
    });
    els.progressSlider.addEventListener('change', function () {
      state.scrubberDragging = false;
      applySeekFromSlider();
    });
  }
  if (els.audio) {
    els.audio.addEventListener('loadedmetadata', function () {
      resetPlaybackLoadRetries(currentSong() && currentSong().remote_path);
      syncDurationDisplay();
      syncCurrentTimeDisplay();
      publishMusicMediaSessionPosition(true);
    });
    els.audio.addEventListener('durationchange', function () {
      syncDurationDisplay();
      syncCurrentTimeDisplay();
      publishMusicMediaSessionPosition(true);
    });
    els.audio.addEventListener('timeupdate', function () {
      syncCurrentTimeDisplay();
      publishMusicMediaSessionPosition(false);
    });
    els.audio.addEventListener('seeking', function () {
      state.scrubberDragging = true;
      syncCurrentTimeDisplay();
    });
    els.audio.addEventListener('seeked', function () {
      state.scrubberDragging = false;
      syncCurrentTimeDisplay();
      publishMusicMediaSessionPosition(true);
    });
    els.audio.addEventListener('play', function () {
      setPlayPauseVisualState(true);
      syncDurationDisplay();
      syncCurrentTimeDisplay();
      publishMusicMediaSession('playing', true);
    });
    els.audio.addEventListener('playing', function () {
      var song = currentSong();
      resetPlaybackLoadRetries(currentSong() && currentSong().remote_path);
      metadata.maybeStartCurrentSongMetadataLoad();
      if (song) setPlaylistPlaybackStatus(ctx, song);
      publishMusicMediaSession('playing', true);
    });
    els.audio.addEventListener('pause', function () {
      setPlayPauseVisualState(false);
      syncCurrentTimeDisplay();
      publishMusicMediaSession('paused', true);
    });
    els.audio.addEventListener('ended', playNextSong);
    els.audio.addEventListener('ended', function () {
      state.scrubberDragging = false;
      syncCurrentTimeDisplay();
      if (!currentSong()) setPlayPauseVisualState(false);
    });
    els.audio.addEventListener('emptied', function () {
      metadata.revokeCurrentArtObjectUrl();
    });
    els.audio.addEventListener('error', function () {
      var song = currentSong();
      state.scrubberDragging = false;
      syncCurrentTimeDisplay();
      setPlayPauseVisualState(false);
      if (activeBrowseBackendId() && !state.activePlaybackPin) {
        // Ignore stray audio errors while HEAD is pending or after a transient
        // HEAD failure; never issue an unpinned retry or skip.
        return;
      }
      if (queueSongLoadRetry(song)) return;
      if (!song) {
        setPlaybackStatus('Could not play this audio file.');
        return;
      }
      skipFailedSong(song);
    });
  }
}
