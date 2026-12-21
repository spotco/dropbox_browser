import Hls from './vendor/hls.js';
import {formatCorruptVideoToastMessage} from './video-core.js';

function previewUrl(path, source, backend, pinnedBackend, pinnedVersion) {
  return '/preview?' + buildMediaParams(path, source, backend, pinnedBackend, pinnedVersion).toString();
}

function buildMediaParams(path, source, backend, pinnedBackend, pinnedVersion) {
  var params = new URLSearchParams();
  params.set('path', path || '');
  params.set('path_schema', '2');
  if (backend || pinnedBackend) {
    if (backend) params.set('backend', backend);
    if (pinnedBackend) {
      params.set('pinned_backend', pinnedBackend);
      params.set('strict', '1');
    }
    if (pinnedVersion) params.set('pinned_version', pinnedVersion);
  } else {
    params.set('source', source || 'remote');
  }
  return params;
}

function posterUrl(path, source, backend, pinnedBackend, pinnedVersion) {
  return '/video/endpoints/thumbnail?' + buildMediaParams(path, source, backend, pinnedBackend, pinnedVersion).toString();
}

function createClientId(win) {
  if (win && win.crypto && typeof win.crypto.randomUUID === 'function') {
    return 'photo-map-preview-' + win.crypto.randomUUID();
  }
  return 'photo-map-preview-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
}

function encodedForm(values) {
  return Object.keys(values).map(function (key) {
    return encodeURIComponent(key) + '=' + encodeURIComponent(String(values[key] == null ? '' : values[key]));
  }).join('&');
}

function createPhotoMapPreviewController(options) {
  var config = options || {};
  var doc = config.document || (typeof document !== 'undefined' ? document : null);
  var win = config.window || (typeof window !== 'undefined' ? window : null);
  var fetchImpl = config.fetchImpl || (win && typeof win.fetch === 'function' ? win.fetch.bind(win) : null);
  if (!doc || !win || typeof fetchImpl !== 'function') return null;

  var overlay = config.overlay || null;
  var standalone = Boolean(config.standalone);
  var els = {};
  var state = {active: false, path: '', source: 'remote', backend: '', pinnedBackend: '', pinnedVersion: '', mediaKind: 'video', sessionId: '', sessionStartSeconds: 0, pushed: false, generation: 0, previewOpenToken: 0, progressTimer: null, toastTimer: null, lastMediaTime: null, lastAdvanceMs: 0, corruptSkipInFlight: false, corruptSkipCount: 0, handledMediaErrors: Object.create(null), pendingMediaError: null, previewContext: null, fallbackAttempted: false};
  var clientId = createClientId(win);
  var lastFocus = null;

  function log(event, details) {
    var logger = win && win.ClientLogger;
    if (!logger || typeof logger.enabledFor !== 'function' || !logger.enabledFor('photo-map') ||
        typeof logger.debug !== 'function') return false;
    return logger.debug('photo-map', event, Object.assign({
      path: state.path,
      mediaKind: state.mediaKind,
      generation: state.generation,
      active: state.active,
      standalone: standalone,
    }, details || {}));
  }

  function posterSnapshot(requestedPath, token) {
    return {
      requestedPath: String(requestedPath || ''),
      previewOpenToken: token == null ? state.previewOpenToken : token,
      priorSrc: els.poster && els.poster.src || '',
      currentSrc: els.poster && els.poster.currentSrc || '',
      statePath: state.path,
      stateGeneration: state.generation,
      hidden: !!(els.poster && els.poster.hidden),
      complete: !!(els.poster && els.poster.complete),
      naturalWidth: els.poster && Number(els.poster.naturalWidth) || 0,
    };
  }

  function setStatus(message, isError) {
    if (!els.status) return;
    els.status.textContent = message || '';
    els.status.dataset.state = isError ? 'error' : 'idle';
  }

  function hidePreviewToast() {
    if (state.toastTimer !== null) {
      if (win && typeof win.clearTimeout === 'function') win.clearTimeout(state.toastTimer);
      else clearTimeout(state.toastTimer);
      state.toastTimer = null;
    }
    if (!els.toast) return;
    els.toast.hidden = true;
    els.toast.classList.add('hidden');
  }

  function showPreviewErrorToast(message) {
    if (!message || !doc) return;
    var host = els.surface || els.root || doc.body;
    if (!host) return;
    if (!els.toast) {
      var toast = doc.createElement('div');
      toast.id = 'photo-map-preview-error-toast';
      toast.className = 'music-playlist-save-toast photo-map-preview-error-toast hidden';
      toast.dataset.variant = 'error';
      toast.setAttribute('role', 'status');
      toast.setAttribute('aria-live', 'assertive');
      toast.hidden = true;
      var textEl = doc.createElement('div');
      textEl.className = 'music-playlist-save-toast-text';
      var closeBtn = doc.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'music-playlist-save-toast-close';
      closeBtn.setAttribute('aria-label', 'Close playback error notification');
      closeBtn.textContent = 'Close';
      closeBtn.addEventListener('click', hidePreviewToast);
      toast.appendChild(textEl);
      toast.appendChild(closeBtn);
      host.appendChild(toast);
      els.toast = toast;
      els.toastText = textEl;
    }
    if (els.toast.parentNode !== host) host.appendChild(els.toast);
    if (els.toastText) els.toastText.textContent = message;
    els.toast.dataset.variant = 'error';
    els.toast.hidden = false;
    els.toast.classList.remove('hidden');
    if (state.toastTimer !== null) {
      if (win && typeof win.clearTimeout === 'function') win.clearTimeout(state.toastTimer);
      else clearTimeout(state.toastTimer);
    }
    state.toastTimer = (win && typeof win.setTimeout === 'function' ? win.setTimeout : setTimeout)(hidePreviewToast, 6500);
  }

  function currentGlobalTime() {
    var mediaNow = els.video && Number.isFinite(els.video.currentTime) ? Math.max(0, els.video.currentTime) : 0;
    return (Number(state.sessionStartSeconds) || 0) + mediaNow;
  }

  function previewFilename() {
    var seg = String(state.path || '').split('/').pop();
    return seg || 'video';
  }

  function handlePreviewCorruptRecovery(info) {
    if (!state.active || state.mediaKind !== 'video') return false;
    var errorAt = Number.isFinite(Number(info && info.errorAtSeconds)) ? Math.max(0, Number(info.errorAtSeconds)) : currentGlobalTime();
    var resumeAt = info && info.resumeAtSeconds != null ? Number(info.resumeAtSeconds) : NaN;
    var minForwardFloor = (state.sessionId && info.trigger !== 'session-create-error')
      ? Math.max(errorAt, Number(state.sessionStartSeconds) || 0, currentGlobalTime())
      : Math.max(errorAt, Number.isFinite(Number(info.requestedTargetSeconds)) ? Number(info.requestedTargetSeconds) : 0);
    var canSkip = !info.prematureEof && Number.isFinite(resumeAt) && resumeAt > (minForwardFloor + 0.5) && state.corruptSkipCount < 25;
    var toastMsg = formatCorruptVideoToastMessage({
      filename: previewFilename(),
      path: state.path,
      errorAtSeconds: errorAt,
      resumeAtSeconds: canSkip ? resumeAt : null,
      prematureEof: !canSkip,
      unplayableFromStart: Boolean(info && info.unplayableFromStart),
    });
    showPreviewErrorToast(toastMsg);
    if (canSkip) {
      state.corruptSkipCount += 1;
      setStatus(toastMsg);
      var oldSession = state.sessionId;
      state.sessionId = '';
      void stopSession(oldSession, false).then(function () {
        return start({startTimeSeconds: resumeAt, skipResetCorruptState: true});
      });
      return true;
    }
    setStatus(toastMsg, true);
    if (els.video && typeof els.video.pause === 'function') els.video.pause();
    return true;
  }

  function maybeHandlePreviewPendingError(trigger) {
    var pending = state.pendingMediaError;
    if (!pending || !pending.detected || !pending.resolved || !state.sessionId) return false;
    if (pending.sessionId !== state.sessionId) return false;
    var key = state.sessionId + '|' + (pending.error_at_seconds != null ? Number(pending.error_at_seconds).toFixed(1) : 'unknown');
    if (state.handledMediaErrors[key]) return false;
    var globalNow = currentGlobalTime();
    var errorAt = Number(pending.error_at_seconds);
    var force = trigger === 'stalled' || trigger === 'ended' || trigger === 'hls-error' || trigger === 'stall-watchdog';
    if (!force && Number.isFinite(errorAt) && globalNow < (errorAt - 1.5)) return false;
    state.handledMediaErrors[key] = true;
    state.pendingMediaError = null;
    return handlePreviewCorruptRecovery({
      errorAtSeconds: Number.isFinite(errorAt) ? errorAt : globalNow,
      resumeAtSeconds: pending.resume_at_seconds,
      prematureEof: Boolean(pending.premature_eof),
    });
  }

  async function probePreviewNextPlayable(afterSeconds) {
    if (!state.active || !state.path || state.corruptSkipInFlight) return false;
    state.corruptSkipInFlight = true;
    var gen = state.generation;
    try {
      var params = buildMediaParams(state.path, state.source, state.backend, state.pinnedBackend, state.pinnedVersion);
      params.set('after_seconds', String(Math.max(0, Number(afterSeconds) || 0)));
      var resp = await fetchImpl('/video/endpoints/next-playable?' + params.toString());
      if (!resp.ok || !state.active || gen !== state.generation) return false;
      var payload = await resp.json();
      if (!state.active || gen !== state.generation) return false;
      var resumeAt = payload && payload.resume_at_seconds != null ? Number(payload.resume_at_seconds) : null;
      var prematureEof = Boolean(payload && payload.premature_eof);
      if (prematureEof || (Number.isFinite(resumeAt) && resumeAt > (Number(afterSeconds) || 0) + 0.5)) {
        return handlePreviewCorruptRecovery({
          errorAtSeconds: payload && payload.error_at_seconds != null ? Number(payload.error_at_seconds) : afterSeconds,
          resumeAtSeconds: resumeAt,
          prematureEof: prematureEof,
        });
      }
      return false;
    } catch (_err) {
      return false;
    } finally {
      state.corruptSkipInFlight = false;
    }
  }

  async function pollPreviewSessionStatus() {
    var sid = String(state.sessionId || '');
    if (!sid || !state.active) return;
    try {
      var resp = await fetchImpl('/video/endpoints/status?id=' + encodeURIComponent(sid));
      if (!resp.ok || state.sessionId !== sid) return;
      var payload = await resp.json();
      var sessions = payload && Array.isArray(payload.active_sessions) ? payload.active_sessions : [];
      var sess = sessions.length ? sessions[0] : payload && payload.active_session;
      if (sess && sess.session_id === sid && sess.media_error && sess.media_error.detected) {
        var prevPending = state.pendingMediaError;
        var detectedAtMs = (prevPending && prevPending.sessionId === sid && Number.isFinite(prevPending.detectedAtMs))
          ? prevPending.detectedAtMs
          : Date.now();
        state.pendingMediaError = Object.assign({sessionId: sid, detectedAtMs: detectedAtMs}, sess.media_error);
        if (sess.media_error.resolved) maybeHandlePreviewPendingError('status-poll');
      }
    } catch (_err) {}
  }

  function bindElements(root) {
    els.root = root;
    els.poster = root.querySelector('#photo-map-preview-poster');
    els.video = root.querySelector('#photo-map-preview-video');
    els.play = root.querySelector('#photo-map-preview-play');
    els.mute = root.querySelector('#photo-map-preview-mute');
    els.status = root.querySelector('#photo-map-preview-status');
    els.close = root.querySelector('#photo-map-preview-close');
    els.download = root.querySelector('#photo-map-preview-download');
    els.surface = root.querySelector('.photo-map-preview-surface');
  }

  function ensureOverlay() {
    if (overlay) return overlay;
    overlay = doc.createElement('div');
    overlay.id = 'photo-map-preview-overlay';
    overlay.className = 'photo-map-preview-overlay';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-labelledby', 'photo-map-preview-overlay-title');
    overlay.hidden = true;
    overlay.innerHTML = '<div class="photo-map-preview-backdrop" data-photo-map-preview-close="true"></div>' +
      '<section class="photo-map-preview-dialog" role="document">' +
      '<div class="photo-map-preview-page-header"><h2 id="photo-map-preview-overlay-title"></h2>' +
      '<button type="button" id="photo-map-preview-close" class="photo-map-preview-close" aria-label="Close media preview">&times;</button></div>' +
      '<div id="photo-map-preview-status" class="photo-map-preview-status" role="status" aria-live="polite"></div>' +
      '<div class="photo-map-preview-surface" aria-label="Media preview">' +
      '<img id="photo-map-preview-poster" class="photo-map-preview-page-poster" alt="Media preview" loading="eager">' +
      '<video id="photo-map-preview-video" class="photo-map-preview-page-video" controls playsinline preload="metadata" muted></video>' +
      '<button type="button" id="photo-map-preview-play" class="photo-map-preview-play-button" aria-label="Play video">&#9654; <span>Play</span></button>' +
      '<button type="button" id="photo-map-preview-mute" class="photo-map-preview-mute-button" aria-label="Unmute video" title="Unmute video">&#128263;</button>' +
      '</div><a id="photo-map-preview-download" class="photo-map-preview-download" href="#">Download Original</a>' +
      '</section>';
    (doc.body || doc.documentElement).appendChild(overlay);
    return overlay;
  }

  function resetMedia() {
    if (state.progressTimer !== null) {
      if (win && typeof win.clearInterval === 'function') win.clearInterval(state.progressTimer);
      else clearInterval(state.progressTimer);
      state.progressTimer = null;
    }
    if (els.hls) {
      try { els.hls.destroy(); } catch (_error) {}
      els.hls = null;
    }
    if (els.video) {
      log('preview-media-reset', {sessionId: state.sessionId || ''});
      els.video.pause();
      els.video.removeAttribute('src');
      try { els.video.load(); } catch (_error) {}
    }
  }

  function reportProgress(playbackState) {
    if (!state.sessionId || !els.video) return;
    var mediaTime = Number.isFinite(els.video.currentTime) ? Math.max(0, els.video.currentTime) : 0;
    var body = encodedForm({
      id: state.sessionId,
      client_id: clientId,
      playback_seconds: (Number(state.sessionStartSeconds) || 0) + mediaTime,
      playback_media_seconds: mediaTime,
      playback_state: playbackState || (els.video.paused ? 'paused' : 'playing'),
    });
    void fetchImpl('/video/endpoints/session/progress', {
      method: 'POST',
      headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8'},
      body: body,
    }).catch(function () {});
    void pollPreviewSessionStatus();
    if (!els.video.paused && !els.video.ended) {
      var nowMs = Date.now();
      if (state.lastMediaTime === null || Math.abs(mediaTime - state.lastMediaTime) > 0.05) {
        state.lastMediaTime = mediaTime;
        state.lastAdvanceMs = nowMs;
      } else if ((nowMs - (state.lastAdvanceMs || nowMs)) >= 4500) {
        state.lastAdvanceMs = nowMs;
        if (!maybeHandlePreviewPendingError('stall-watchdog')) {
          var pendingErr = state.pendingMediaError;
          var serverProbeInFlight = Boolean(
            pendingErr
            && pendingErr.sessionId === state.sessionId
            && pendingErr.detected
            && !pendingErr.resolved
            && (nowMs - (pendingErr.detectedAtMs || nowMs)) < 25000
          );
          if (!serverProbeInFlight) {
            void probePreviewNextPlayable(currentGlobalTime());
          }
        }
      }
    }
  }

  async function stopSession(id, unloadSafe) {
    var sessionId = String(id || '');
    if (!sessionId) return;
    log('preview-video-session-stop', {sessionId: sessionId, unloadSafe: !!unloadSafe});
    var body = encodedForm({id: sessionId, client_id: clientId});
    try {
      await fetchImpl('/video/endpoints/session/stop', {
        method: 'POST',
        headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8'},
        body: body,
        ...(unloadSafe ? {keepalive: true} : {}),
      });
    } catch (_error) {
      if (unloadSafe && win.navigator && typeof win.navigator.sendBeacon === 'function') {
        try { win.navigator.sendBeacon('/video/endpoints/session/stop', new Blob([body], {type: 'application/x-www-form-urlencoded; charset=UTF-8'})); } catch (_beaconError) {}
      }
    }
  }

  async function start(options) {
    var startOptions = options || {};
    if (!state.active || state.mediaKind !== 'video' || !els.video || !state.path) return;
    var generation = ++state.generation;
    var requestedStart = Number.isFinite(Number(startOptions.startTimeSeconds)) && Number(startOptions.startTimeSeconds) > 0
      ? Number(startOptions.startTimeSeconds)
      : 0;
    if (!startOptions.skipResetCorruptState) {
      state.corruptSkipCount = 0;
      state.handledMediaErrors = Object.create(null);
    }
    state.pendingMediaError = null;
    state.lastMediaTime = null;
    state.lastAdvanceMs = Date.now();
    state.sessionStartSeconds = requestedStart;
    log('preview-video-start', {startOptions: startOptions, startGeneration: generation});
    setStatus('Preparing compatible video…');
    els.play.hidden = true;
    els.video.muted = true;
    resetMedia();
    try {
      var sessionFields = {path: state.path, path_schema: '2', client_id: clientId, start_time_seconds: requestedStart};
      if (state.backend || state.pinnedBackend) {
        if (state.backend) sessionFields.backend = state.backend;
        if (state.pinnedBackend) sessionFields.pinned_backend = state.pinnedBackend;
        if (state.pinnedVersion) sessionFields.pinned_version = state.pinnedVersion;
      } else {
        sessionFields.source = state.source || 'remote';
      }
      var response = await fetchImpl('/video/endpoints/session', {
        method: 'POST',
        headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8'},
        body: encodedForm(Object.assign(sessionFields,
          startOptions.forceFallback ? {force_video_transcode: 1, force_audio_transcode: 1} : {})),
      });
      if (!response.ok) {
        var errJson = null;
        try {
          if (response.headers && String(response.headers.get('content-type') || '').indexOf('application/json') >= 0) {
            errJson = await response.json();
          }
        } catch (_parseErr) {}
        if (
          errJson
          && (
            errJson.error_code === 'premature_eof'
            || errJson.error_code === 'corrupt_container_data'
            || errJson.error_code === 'corrupt_decode_error'
            || errJson.error_code === 'corrupt_media_section'
            || (errJson.media_error && errJson.media_error.detected)
          )
        ) {
          var me = errJson.media_error && errJson.media_error.resolved ? errJson.media_error : null;
          var directResume = me && me.resume_at_seconds != null
            ? Number(me.resume_at_seconds)
            : (errJson.resume_at_seconds != null ? Number(errJson.resume_at_seconds) : null);
          var directEof = me ? Boolean(me.premature_eof) : Boolean(errJson.premature_eof);
          if (me || (directResume != null && Number.isFinite(directResume))) {
            handlePreviewCorruptRecovery({
              errorAtSeconds: me && me.error_at_seconds != null ? Number(me.error_at_seconds) : (errJson.error_at_seconds != null ? Number(errJson.error_at_seconds) : requestedStart),
              resumeAtSeconds: directResume,
              prematureEof: directEof,
              requestedTargetSeconds: requestedStart,
              unplayableFromStart: requestedStart <= 0.5 && (directEof || directResume == null),
              trigger: 'session-create-error',
            });
            return;
          }
          var probed = await probePreviewNextPlayable(requestedStart);
          if (probed) return;
        }
        throw new Error((errJson && (errJson.message || errJson.error)) || 'The compatible video session could not be created.');
      }
      var payload = await response.json();
      if (!state.active || generation !== state.generation) {
        await stopSession(payload && payload.session_id, false);
        return;
      }
      state.sessionId = String(payload.session_id || payload.id || '');
      var playlistUrl = String(payload.playlist_url || '');
      if (!playlistUrl) throw new Error('The video session did not return a playlist.');
      log('preview-video-session-ready', {
        sessionId: state.sessionId,
        hasPlaylist: !!playlistUrl,
        fallbackAttempted: state.fallbackAttempted,
      });
      state.progressTimer = (win && typeof win.setInterval === 'function' ? win.setInterval : setInterval)(function () { reportProgress(); }, 2000);
      els.video.addEventListener('playing', function () { log('preview-video-playing', {eventGeneration: generation}); reportProgress('playing'); });
      els.video.addEventListener('pause', function () { log('preview-video-paused', {eventGeneration: generation}); reportProgress('paused'); });
      els.video.addEventListener('loadeddata', function () { log('preview-video-loadeddata', {eventGeneration: generation}); if (state.active && generation === state.generation) { els.poster.hidden = true; setStatus(''); } }, {once: true});
      els.video.addEventListener('canplay', function () { log('preview-video-canplay', {eventGeneration: generation}); if (state.active && generation === state.generation) els.poster.hidden = true; }, {once: true});
      els.video.addEventListener('ended', function () {
        log('preview-video-ended', {eventGeneration: generation});
        if (state.active && generation === state.generation) {
          if (maybeHandlePreviewPendingError('ended')) return;
          setStatus('Playback ended.');
          reportProgress('paused');
        }
      });
      els.video.addEventListener('timeupdate', function () {
        if (state.active && generation === state.generation) maybeHandlePreviewPendingError('timeupdate');
      });
      els.video.addEventListener('stalled', function () {
        if (state.active && generation === state.generation) maybeHandlePreviewPendingError('stalled');
      });
      if (Hls && typeof Hls.isSupported === 'function' && Hls.isSupported()) {
        els.hls = new Hls({enableWorker: true, lowLatencyMode: false});
        els.hls.on(Hls.Events.MANIFEST_PARSED, function () {
          if (!state.active || generation !== state.generation) return;
          log('preview-video-manifest-parsed', {eventGeneration: generation});
          els.poster.hidden = true;
          setStatus('');
          var playPromise = els.video.play();
          if (playPromise && typeof playPromise.catch === 'function') playPromise.catch(function () {});
        });
        els.hls.on(Hls.Events.ERROR, function (_event, data) {
          log('preview-video-hls-error', {
            eventGeneration: generation,
            fatal: !!(data && data.fatal),
            type: data && data.type || '',
            details: data && data.details || '',
          });
          if (data && data.fatal && state.active && generation === state.generation) {
            if (maybeHandlePreviewPendingError('hls-error')) return;
            if (!state.fallbackAttempted) {
              state.fallbackAttempted = true;
              var failedSession = state.sessionId;
              state.sessionId = '';
              void stopSession(failedSession, false).then(function () { return start({forceFallback: true, startTimeSeconds: currentGlobalTime(), skipResetCorruptState: true}); });
            } else {
              void probePreviewNextPlayable(currentGlobalTime()).then(function (recovered) {
                if (recovered || !state.active || generation !== state.generation) return;
                showPreviewErrorToast(formatCorruptVideoToastMessage({
                  filename: previewFilename(),
                  path: state.path,
                  errorAtSeconds: currentGlobalTime(),
                  resumeAtSeconds: null,
                  prematureEof: true,
                }));
                setStatus('Compatible playback failed. Use Download Original.', true);
                els.play.hidden = false;
              });
            }
          }
        });
        els.hls.loadSource(playlistUrl);
        els.hls.attachMedia(els.video);
      } else if (els.video.canPlayType('application/vnd.apple.mpegurl')) {
        els.video.src = playlistUrl;
        await els.video.play();
      } else {
        throw new Error('This browser cannot play the compatible preview stream.');
      }
    } catch (error) {
      log('preview-video-start-error', {
        eventGeneration: generation,
        message: error && error.message ? error.message : String(error || ''),
        fallbackAttempted: state.fallbackAttempted,
      });
      if (generation !== state.generation || !state.active) return;
      if (!state.fallbackAttempted) {
        state.fallbackAttempted = true;
        var failedSession = state.sessionId;
        state.sessionId = '';
        void stopSession(failedSession, false).then(function () { return start({forceFallback: true, startTimeSeconds: requestedStart, skipResetCorruptState: true}); });
      } else {
        showPreviewErrorToast(formatCorruptVideoToastMessage({
          filename: previewFilename(),
          path: state.path,
          errorAtSeconds: requestedStart,
          resumeAtSeconds: null,
          prematureEof: true,
          unplayableFromStart: requestedStart <= 0.5,
        }));
        setStatus(error && error.message ? error.message : 'Unable to prepare video playback.', true);
        els.play.hidden = false;
      }
    }
  }

  function updateMute() {
    if (!els.video || !els.mute) return;
    var muted = Boolean(els.video.muted);
    els.mute.textContent = muted ? '\u{1F50A}' : '\u{1F507}';
    els.mute.setAttribute('aria-label', muted ? 'Unmute video' : 'Mute video');
    els.mute.title = muted ? 'Unmute video' : 'Mute video';
  }

  function handleOverlayKeydown(event) {
    if (!state.active) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      void close();
      return;
    }
    if (event.key !== 'Tab' || standalone || !overlay) return;
    var focusable = Array.from(overlay.querySelectorAll('button, a[href], video'))
      .filter(function (element) { return !element.hidden && !element.disabled; });
    if (!focusable.length) return;
    var index = focusable.indexOf(doc.activeElement);
    var next = event.shiftKey
      ? (index <= 0 ? focusable.length - 1 : index - 1)
      : (index < 0 || index === focusable.length - 1 ? 0 : index + 1);
    event.preventDefault();
    focusable[next].focus();
  }

  async function close(options) {
    var shouldRestoreHistory = !options || options.restoreHistory !== false;
    if (!state.active) return;
    var hadPreviewContext = !!state.previewContext;
    log('preview-close-start', {
      sessionId: state.sessionId || '',
      shouldRestoreHistory: shouldRestoreHistory,
      hasPreviewContext: !!state.previewContext,
    });
    state.active = false;
    state.generation += 1;
    state.previewOpenToken += 1;
    var oldSession = state.sessionId;
    state.sessionId = '';
    resetMedia();
    await stopSession(oldSession, false);
    if (els.root && !standalone) els.root.hidden = true;
    if (doc.body) doc.body.classList.remove('photo-map-preview-open');
    if (!standalone && state.previewContext && win.DropboxBrowserPhotoMap &&
        typeof win.DropboxBrowserPhotoMap.restorePreviewContext === 'function') {
      win.DropboxBrowserPhotoMap.restorePreviewContext(state.previewContext);
    }
    state.previewContext = null;
    if (shouldRestoreHistory && state.pushed && win.history && win.history.state && win.history.state.photoMapPreview) win.history.back();
    state.pushed = false;
    if (lastFocus && typeof lastFocus.focus === 'function') {
      try { lastFocus.focus(); } catch (_error) {}
    }
    log('preview-close-complete', {restoredContext: !standalone && hadPreviewContext});
  }

  function open(item) {
    item = item || {};
    var path = String(item.photoMapSourcePath || item.path || '');
    if (!path) {
      log('preview-open-rejected', {reason: 'missing-path'});
      return false;
    }
    var source = String(item.source || 'remote');
    var backend = String(item.backend || '');
    var pinnedBackend = String(item.pinnedBackend || '');
    var pinnedVersion = String(item.pinnedVersion || '');
    if (source !== 'remote' && !backend && !pinnedBackend) {
      log('preview-open-rejected', {reason: 'unsupported-source', requestedSource: source});
      return false;
    }
    var mediaKind = String(item.mediaKind || item.kind || '').toLowerCase();
    if (mediaKind !== 'photo' && mediaKind !== 'video') {
      mediaKind = /\.(?:avi|m2ts|m4v|mkv|mov|mp4|ts|webm|wmv)$/i.test(path) ? 'video' : 'photo';
    }
    if (!standalone) ensureOverlay();
    bindElements(overlay || doc.body);
    state.path = path; state.source = source; state.backend = backend; state.pinnedBackend = pinnedBackend; state.pinnedVersion = pinnedVersion; state.mediaKind = mediaKind; state.active = true; state.generation += 1; state.previewOpenToken += 1; state.fallbackAttempted = false;
    var previewOpenToken = state.previewOpenToken;
    if (!standalone && win.DropboxBrowserPhotoMap &&
        typeof win.DropboxBrowserPhotoMap.capturePreviewContext === 'function') {
      state.previewContext = win.DropboxBrowserPhotoMap.capturePreviewContext();
    }
    log('preview-open', {
      requestedMediaKind: item.mediaKind || item.kind || '',
      posterProvided: !!(item.photoMapThumbnailUrl || item.posterUrl),
      hasPreviewContext: !!state.previewContext,
      selectedGroupedMemberPath: state.previewContext && state.previewContext.selectedGroupedMemberPath || '',
      previewOpenToken: previewOpenToken,
    });
    lastFocus = doc.activeElement;
    if (els.root) els.root.hidden = false;
    if (doc.body) doc.body.classList.add('photo-map-preview-open');
    var title = String(item.display_name || item.name || path.split('/').pop() || 'Media Preview');
    var titleEl = els.root && els.root.querySelector('#photo-map-preview-overlay-title');
    if (titleEl) titleEl.textContent = title;
    var isVideo = mediaKind === 'video';
    if (els.close) els.close.setAttribute('aria-label', isVideo ? 'Close video preview' : 'Close photo preview');
    if (els.surface) els.surface.setAttribute('aria-label', isVideo ? 'Video preview' : 'Photo preview');
    if (els.poster) {
      var mediaQuery = buildMediaParams(path, source, backend, pinnedBackend, pinnedVersion).toString();
      var requestedPosterUrl = mediaKind === 'photo'
        ? '/file?' + mediaQuery
        : String(item.photoMapThumbnailUrl || item.posterUrl || posterUrl(path, source, backend, pinnedBackend, pinnedVersion));
      log('preview-poster-before-assign', Object.assign(posterSnapshot(path, previewOpenToken), {
        posterKind: mediaKind,
        requestedPosterUrl: requestedPosterUrl,
      }));
      els.poster.hidden = true;
      els.poster.onload = function () {
        log('preview-poster-loaded', Object.assign(posterSnapshot(path, previewOpenToken), {
          posterKind: mediaKind,
          activeToken: state.previewOpenToken === previewOpenToken,
          activePath: state.path === path,
        }));
        if (!state.active || state.previewOpenToken !== previewOpenToken || state.path !== path) return;
        els.poster.hidden = false;
        log('preview-poster-revealed', posterSnapshot(path, previewOpenToken));
      };
      els.poster.onerror = function () {
        log('preview-poster-error', Object.assign(posterSnapshot(path, previewOpenToken), {
          posterKind: mediaKind,
          activeToken: state.previewOpenToken === previewOpenToken,
          activePath: state.path === path,
        }));
        if (!state.active || state.previewOpenToken !== previewOpenToken || state.path !== path) return;
        els.poster.hidden = true;
      };
      els.poster.removeAttribute('src');
      log('preview-poster-load-start', Object.assign(posterSnapshot(path, previewOpenToken), {
        posterKind: mediaKind,
        requestedPosterUrl: requestedPosterUrl,
      }));
      els.poster.src = requestedPosterUrl;
      log('preview-poster-assigned', Object.assign(posterSnapshot(path, previewOpenToken), {
        posterKind: mediaKind,
        requestedPosterUrl: requestedPosterUrl,
      }));
      els.poster.alt = isVideo ? 'Video poster' : 'Photo preview';
    }
    if (els.video) { els.video.muted = true; els.video.hidden = mediaKind !== 'video'; }
    if (els.mute) els.mute.hidden = mediaKind !== 'video';
    updateMute();
    if (els.play) { els.play.hidden = mediaKind !== 'video'; if (mediaKind === 'video') els.play.focus(); }
    if (els.download) els.download.href = '/download?' + buildMediaParams(path, source, backend, pinnedBackend, pinnedVersion).toString();
    setStatus(mediaKind === 'video' ? 'Click Play to prepare compatible playback.' : '');
    if (!standalone && win.history && typeof win.history.pushState === 'function') {
      var canonical = previewUrl(path, source, backend, pinnedBackend, pinnedVersion) + '&kind=' + encodeURIComponent(mediaKind);
      win.history.pushState({
        photoMapPreview: true,
        path: path,
        mediaKind: mediaKind,
        backend: backend || '',
        pinnedBackend: pinnedBackend || '',
        pinnedVersion: pinnedVersion || '',
      }, '', canonical);
      state.pushed = true;
    }
    return true;
  }

  function destroy() {
    void close({restoreHistory: false});
    if (overlay && !standalone && overlay.parentNode) overlay.parentNode.removeChild(overlay);
  }

  function bind() {
    if (standalone) {
      bindElements(doc.body);
    } else {
      ensureOverlay();
      bindElements(overlay);
    }
    if (els.play) els.play.addEventListener('click', start);
    if (els.mute) {
      els.mute.addEventListener('click', function () {
        els.video.muted = !els.video.muted;
        updateMute();
        log('preview-video-mute-toggle', {muted: !!els.video.muted});
      });
    }
    if (els.video) els.video.addEventListener('volumechange', updateMute);
    if (standalone) {
      var body = doc.body;
      if (body && body.dataset.previewPath) open({
        path: body.dataset.previewPath,
        source: body.dataset.previewSource || 'remote',
        backend: body.dataset.previewBackend || '',
        pinnedBackend: body.dataset.previewPinnedBackend || '',
        pinnedVersion: body.dataset.previewPinnedVersion || '',
        mediaKind: body.dataset.previewKind || 'video',
        display_name: body.dataset.previewPath.split('/').pop(),
      });
    } else {
      els.close.addEventListener('click', function () { void close(); });
      doc.addEventListener('keydown', handleOverlayKeydown);
      overlay.addEventListener('click', function (event) { if (event.target && event.target.dataset && event.target.dataset.photoMapPreviewClose) void close(); });
      doc.addEventListener('click', function (event) {
        var link = event.target && event.target.closest ? event.target.closest('a.photo-map-preview-link') : null;
        var trigger = event.target && event.target.closest ? event.target.closest('[data-photo-map-preview-path]') : null;
        if (!link && !trigger) return;
        event.preventDefault();
        if (trigger) {
          log('preview-trigger-click', {
            triggerPath: trigger.getAttribute('data-photo-map-preview-path') || '',
            triggerKind: trigger.getAttribute('data-photo-map-preview-kind') || '',
          });
          open({
            path: trigger.getAttribute('data-photo-map-preview-path') || '',
            source: trigger.getAttribute('data-photo-map-preview-source') || 'remote',
            backend: trigger.getAttribute('data-photo-map-preview-backend') || '',
            pinnedBackend: trigger.getAttribute('data-photo-map-preview-pinned-backend') || '',
            pinnedVersion: trigger.getAttribute('data-photo-map-preview-pinned-version') || '',
            mediaKind: trigger.getAttribute('data-photo-map-preview-kind') || 'video',
          });
          return;
        }
        var parsed = new URL(link.href, win.location.origin);
        var mediaPath = parsed.searchParams.get('path') || '';
        var mediaKind = /\.(?:avi|m2ts|m4v|mkv|mov|mp4|ts|webm|wmv)$/i.test(mediaPath) ? 'video' : 'photo';
        log('preview-link-click', {linkPath: mediaPath, linkKind: mediaKind});
        open({
          path: mediaPath,
          source: parsed.searchParams.get('source') || 'remote',
          backend: parsed.searchParams.get('backend') || '',
          pinnedBackend: parsed.searchParams.get('pinned_backend') || '',
          pinnedVersion: parsed.searchParams.get('pinned_version') || '',
          mediaKind: mediaKind,
          posterUrl: link.querySelector('img') && link.querySelector('img').src,
        });
      });
      win.addEventListener('popstate', function () { if (state.active && (!win.history.state || !win.history.state.photoMapPreview)) void close({restoreHistory: false}); });
      win.addEventListener('beforeunload', function () { if (state.sessionId) void stopSession(state.sessionId, true); });
    }
    return controller;
  }

  var controller = {open: open, close: close, start: start, destroy: destroy, isOpen: function () { return state.active; }, canonicalUrl: previewUrl};
  return {controller: controller, bind: bind};
}

export function initPhotoMapPreviewPage(options) {
  var config = options || {};
  var doc = config.document || (typeof document !== 'undefined' ? document : null);
  if (!doc) return null;
  var standalone = Boolean(doc.body && doc.body.dataset && doc.body.dataset.previewPath);
  var instance = createPhotoMapPreviewController({...config, standalone: standalone});
  return instance ? instance.bind() : null;
}

if (typeof document !== 'undefined') initPhotoMapPreviewPage();

export {createPhotoMapPreviewController, posterUrl, previewUrl};
