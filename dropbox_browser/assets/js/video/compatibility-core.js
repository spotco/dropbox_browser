export const HLS_SEGMENT_DURATION_SECONDS = 3;

export function isIosPlaybackEnvironment(env) {
  var info = env || {};
  var ua = String(info.userAgent || '');
  var platform = String(info.platform || '');
  var maxTouchPoints = Number(info.maxTouchPoints) || 0;
  if (/iPhone|iPad|iPod/i.test(ua)) return true;
  if (platform === 'MacIntel' && maxTouchPoints > 1) return true;
  return false;
}

export function shouldUseVirtualVodForPlayback(env) {
  var info = env || {};
  if (isIosPlaybackEnvironment(info)) return true;
  var ua = String(info.userAgent || '');
  if (/Android|Mobile/i.test(ua)) return true;
  if (Boolean(info.coarsePointer) && Boolean(info.nativeHlsSupported)) return true;
  if (!Boolean(info.hlsSupported) && Boolean(info.nativeHlsSupported)) return true;
  return false;
}

export function playbackDurationSeconds(mediaDuration, probePayload, playbackMode) {
  if (playbackMode === 'compatibility' && probePayload) {
    var probeDuration = Number(probePayload.duration_seconds);
    if (Number.isFinite(probeDuration) && probeDuration > 0) return probeDuration;
  }
  if (Number.isFinite(mediaDuration) && mediaDuration > 0) return mediaDuration;
  return 0;
}

export function clampCompatibilityRestartTargetSeconds(targetSeconds, durationSeconds) {
  var target = Math.max(0, Number(targetSeconds) || 0);
  var duration = Number(durationSeconds);
  if (!Number.isFinite(duration) || duration <= 0) return target;

  var minimumTailSeconds = Math.min(1, duration / 2);
  var maximumRestartTarget = Math.max(0, duration - minimumTailSeconds);
  return Math.min(target, maximumRestartTarget);
}

function normalizeStreamIndex(value) {
  if (value === null || value === undefined || value === '') return null;
  var numeric = Number(value);
  return Number.isFinite(numeric) ? numeric : null;
}

export function mediaTimeFromGlobalTime(sessionStartSeconds, globalTimeSeconds) {
  var sessionStart = Math.max(0, Number(sessionStartSeconds) || 0);
  var globalTime = Math.max(0, Number(globalTimeSeconds) || 0);
  return Math.max(0, globalTime - sessionStart);
}

export function compatibilityEncodedMediaEndSeconds(seekableRanges, trackedMediaEndSeconds) {
  var tracked = Number(trackedMediaEndSeconds);
  var seekableEnd = compatibilitySeekableEndSeconds(seekableRanges);
  if (seekableEnd > 0 && Number.isFinite(tracked) && tracked > 0) {
    return Math.max(seekableEnd, tracked);
  }
  if (seekableEnd > 0) return seekableEnd;
  if (Number.isFinite(tracked) && tracked > 0) return tracked;
  return 0;
}

export function compatibilitySeekableEndSeconds(seekableRanges) {
  var seekableEnd = 0;
  if (Array.isArray(seekableRanges)) {
    for (var index = 0; index < seekableRanges.length; index += 1) {
      var range = seekableRanges[index];
      var end = Number(range && range.end);
      if (Number.isFinite(end) && end > seekableEnd) seekableEnd = end;
    }
  }
  return seekableEnd;
}

export function compatibilityProcessedRange(input) {
  var duration = Number(input && input.durationSeconds);
  if (!Number.isFinite(duration) || duration <= 0) {
    return {
      startSeconds: 0,
      endSeconds: 0,
      startPercent: 0,
      endPercent: 0,
    };
  }

  var sessionStart = Math.max(0, Number(input && input.sessionStartSeconds) || 0);
  var encodedMediaEnd = Math.max(0, Number(input && input.encodedMediaEndSeconds) || 0);
  var startSeconds = Math.min(duration, sessionStart);
  var endSeconds = Math.min(duration, sessionStart + encodedMediaEnd);
  if (endSeconds < startSeconds) endSeconds = startSeconds;

  return {
    startSeconds: startSeconds,
    endSeconds: endSeconds,
    startPercent: Math.max(0, Math.min(100, (startSeconds / duration) * 100)),
    endPercent: Math.max(0, Math.min(100, (endSeconds / duration) * 100)),
  };
}

export function compatibilitySeekableRange(input) {
  var duration = Number(input && input.durationSeconds);
  if (!Number.isFinite(duration) || duration <= 0) {
    return {
      startSeconds: 0,
      endSeconds: 0,
      startPercent: 0,
      endPercent: 0,
    };
  }

  var sessionStart = Math.max(0, Number(input && input.sessionStartSeconds) || 0);
  var seekableEnd = compatibilitySeekableEndSeconds(input && input.seekableRanges);
  var startSeconds = Math.min(duration, sessionStart);
  var endSeconds = Math.min(duration, sessionStart + seekableEnd);
  if (endSeconds < startSeconds) endSeconds = startSeconds;

  return {
    startSeconds: startSeconds,
    endSeconds: endSeconds,
    startPercent: Math.max(0, Math.min(100, (startSeconds / duration) * 100)),
    endPercent: Math.max(0, Math.min(100, (endSeconds / duration) * 100)),
  };
}

export function compatibilityVirtualVodLoadedRange(input) {
  var duration = Number(input && input.durationSeconds);
  if (!Number.isFinite(duration) || duration <= 0) {
    return {
      startSeconds: 0,
      endSeconds: 0,
      startPercent: 0,
      endPercent: 0,
    };
  }
  var rawRanges = [];
  function pushRange(rawStart, rawEnd) {
    var s = Number(rawStart);
    var e = Number(rawEnd);
    if (!Number.isFinite(s) || !Number.isFinite(e)) return;
    s = Math.max(0, Math.min(duration, s));
    e = Math.max(0, Math.min(duration, e));
    if (e > s) rawRanges.push({start: s, end: e});
  }
  if (Array.isArray(input && input.encodedRanges)) {
    for (var i = 0; i < input.encodedRanges.length; i += 1) {
      var r = input.encodedRanges[i];
      if (r) pushRange(r.start, r.end);
    }
  }
  var encStart = Number(input && input.encodedMediaStartSeconds);
  var encEnd = Number(input && input.encodedMediaEndSeconds);
  if (Number.isFinite(encStart) && Number.isFinite(encEnd) && encEnd > encStart) {
    pushRange(encStart, encEnd);
  }
  // Native HLS demuxers (iOS Safari / Chromium native HLS) can report
  // video.buffered = [0, duration] for a synthetic #EXT-X-PLAYLIST-TYPE:VOD
  // manifest even when only a few seconds are encoded on disk. Trust server-
  // reported encoded ranges whenever present, and only fall back to non-full
  // bufferedRanges before the server reports any encoded range.
  if (!rawRanges.length && Array.isArray(input && input.bufferedRanges)) {
    for (var j = 0; j < input.bufferedRanges.length; j += 1) {
      var b = input.bufferedRanges[j];
      if (!b) continue;
      var bs = Number(b.start);
      var be = Number(b.end);
      if (!Number.isFinite(bs) || !Number.isFinite(be)) continue;
      if (bs <= 0.5 && be >= duration - 0.5) continue;
      pushRange(bs, be);
    }
  }
  if (!rawRanges.length) {
    return {
      startSeconds: 0,
      endSeconds: 0,
      startPercent: 0,
      endPercent: 0,
    };
  }
  rawRanges.sort(function (a, b) {
    return a.start !== b.start ? a.start - b.start : a.end - b.end;
  });
  var merged = [rawRanges[0]];
  for (var k = 1; k < rawRanges.length; k += 1) {
    var prev = merged[merged.length - 1];
    var cur = rawRanges[k];
    if (cur.start <= prev.end + 0.5) {
      if (cur.end > prev.end) prev.end = cur.end;
    }
    else {
      merged.push({start: cur.start, end: cur.end});
    }
  }
  var focus = Number(input && input.focusSeconds);
  var chosen = null;
  if (Number.isFinite(focus) && focus >= 0) {
    for (var m = 0; m < merged.length; m += 1) {
      if (focus >= merged[m].start - 0.5 && focus <= merged[m].end + 0.5) {
        chosen = merged[m];
        break;
      }
    }
    if (!chosen) {
      for (var n = 0; n < merged.length; n += 1) {
        if (focus >= merged[n].start - 3.5 && focus <= merged[n].end + 3.5) {
          chosen = merged[n];
          break;
        }
      }
    }
  }
  if (!chosen && Number.isFinite(encStart) && encStart >= 0) {
    for (var p = 0; p < merged.length; p += 1) {
      if (encStart >= merged[p].start - 0.5 && encStart <= merged[p].end + 0.5) {
        chosen = merged[p];
        break;
      }
    }
  }
  if (!chosen) {
    chosen = merged[merged.length - 1];
  }
  return {
    startSeconds: chosen.start,
    endSeconds: chosen.end,
    startPercent: Math.round(Math.max(0, Math.min(100, (chosen.start / duration) * 100)) * 1e6) / 1e6,
    endPercent: Math.round(Math.max(0, Math.min(100, (chosen.end / duration) * 100)) * 1e6) / 1e6,
  };
}

export function compatibilityInSessionSeekDecision(input) {
  var target = Math.max(0, Number(input && input.targetSeconds) || 0);
  var sessionStart = Math.max(0, Number(input && input.sessionStartSeconds) || 0);
  var tolerance = Number(input && input.toleranceSeconds);
  if (!Number.isFinite(tolerance) || tolerance < 0) tolerance = 0.25;

  if (!input || input.playbackMode !== 'compatibility') {
    return {action: 'restart', reason: 'playback-mode'};
  }
  if (!input.hasActiveSession || !input.sessionId) {
    return {action: 'restart', reason: 'no-session'};
  }
  if ((input.itemPath || '') !== (input.sessionPath || '')) {
    return {action: 'restart', reason: 'path-changed'};
  }

  var selectedAudio = normalizeStreamIndex(input.selectedAudioStreamIndex);
  var sessionAudio = normalizeStreamIndex(input.sessionAudioStreamIndex);
  var selectedSubtitle = normalizeStreamIndex(input.selectedBurnedInSubtitleStreamIndex);
  var sessionSubtitle = normalizeStreamIndex(input.sessionSubtitleStreamIndex);
  if (selectedAudio !== sessionAudio || selectedSubtitle !== sessionSubtitle) {
    return {action: 'restart', reason: 'track-selection'};
  }

  if (input.virtualVod) {
    return {
      action: 'in-session',
      reason: 'virtual-vod',
      mediaTargetSeconds: target,
    };
  }

  var trackedEncodedEnd = Number(input.encodedMediaEndSeconds);
  var encodedMediaEnd = Number.isFinite(trackedEncodedEnd) && trackedEncodedEnd > 0
    ? trackedEncodedEnd
    : 0;
  var seekableMediaEnd = compatibilitySeekableEndSeconds(input.seekableRanges);
  if (!(encodedMediaEnd > 0)) {
    encodedMediaEnd = seekableMediaEnd;
  }
  if (target < sessionStart - tolerance) {
    return {action: 'restart', reason: 'before-session-start'};
  }
  if (seekableMediaEnd > 0 && target > sessionStart + seekableMediaEnd + tolerance) {
    return {action: 'restart', reason: 'beyond-seekable-range'};
  }
  if (target > sessionStart + encodedMediaEnd + tolerance) {
    return {action: 'restart', reason: 'beyond-encoded-range'};
  }

  return {
    action: 'in-session',
    reason: 'encoded-range',
    mediaTargetSeconds: mediaTimeFromGlobalTime(sessionStart, target),
  };
}

export function compatibilityRecoveryRequiresSessionRestart(reason) {
  var normalized = String(reason || '');
  return normalized === 'hls-missing-segment'
    || normalized === 'hls-fatal-error'
    || normalized === 'hls-buffer-append-ended'
    || normalized === 'hls-stall-loop-recovery'
    || normalized === 'hls-stall-copy-fallback'
    || normalized === 'hls-stall-audio-copy-fallback'
    || normalized === 'hls-stall-watchdog-recovery'
    || normalized === 'hls-media-copy-fallback'
    || normalized === 'hls-media-audio-copy-fallback'
    || normalized === 'media-element-error'
    || normalized === 'media-element-copy-fallback'
    || normalized === 'media-element-audio-copy-fallback'
    || normalized === 'corrupt-media-skip'
    || normalized === 'restart-failed'
    || normalized === 'initial-start-failed';
}

export function formatVideoErrorTimestamp(seconds) {
  var numeric = Number(seconds);
  if (!Number.isFinite(numeric) || numeric < 0) numeric = 0;
  var totalSeconds = Math.floor(numeric);
  var hours = Math.floor(totalSeconds / 3600);
  var minutes = Math.floor((totalSeconds % 3600) / 60);
  var secs = totalSeconds % 60;
  if (hours > 0) {
    return String(hours) + ':' + String(minutes).padStart(2, '0') + ':' + String(secs).padStart(2, '0');
  }
  return String(minutes) + ':' + String(secs).padStart(2, '0');
}

export function formatCorruptVideoToastMessage(options) {
  var opts = options || {};
  var rawName = String(opts.filename || '').trim();
  if (!rawName && opts.path) {
    rawName = String(opts.path).split('/').pop() || String(opts.path);
  }
  var filename = rawName || 'video';
  var formatFn = typeof opts.formatTime === 'function' ? opts.formatTime : formatVideoErrorTimestamp;
  var errorTimeText = formatFn(Number.isFinite(Number(opts.errorAtSeconds)) ? Number(opts.errorAtSeconds) : 0);
  var resumeNum = opts.resumeAtSeconds == null ? NaN : Number(opts.resumeAtSeconds);
  if (!opts.prematureEof && Number.isFinite(resumeNum) && resumeNum >= 0) {
    return 'Video error at ' + errorTimeText + ' in ' + filename + ' — skipped to ' + formatFn(resumeNum) + '.';
  }
  if (opts.unplayableFromStart) {
    return 'Video error at ' + errorTimeText + ' in ' + filename + ' — file could not be decoded.';
  }
  return 'Video error at ' + errorTimeText + ' in ' + filename + ' — no playable video remaining.';
}

export function shouldApplyDeferredCompatibilitySeek(
  deferredSeekSeconds,
  completedSeekSeconds,
  toleranceSeconds,
) {
  if (deferredSeekSeconds === null || deferredSeekSeconds === undefined || deferredSeekSeconds === '') {
    return false;
  }
  var deferred = Number(deferredSeekSeconds);
  var completed = Number(completedSeekSeconds);
  if (!Number.isFinite(deferred) || deferred < 0) return false;
  if (!Number.isFinite(completed)) return false;
  var tolerance = Number(toleranceSeconds);
  if (!Number.isFinite(tolerance) || tolerance < 0) tolerance = 0.05;
  return Math.abs(deferred - completed) > tolerance;
}
