export const PHOTO_MAP_STATES = Object.freeze({
  idle: 'idle',
  loading: 'loading',
  cached: 'cached',
  progressive: 'progressive',
  ready: 'ready',
  noMedia: 'no-media',
  noGeotagged: 'no-geotagged',
  unsupported: 'unsupported',
  partialErrors: 'partial-errors',
});

function resultForItem(item, metadataResults) {
  if (metadataResults instanceof Map) return metadataResults.get(item.path) || null;
  return null;
}

function locatedResult(item, result) {
  return !!(result && result.status === 'located' &&
    Number.isFinite(result.latitude) && Number.isFinite(result.longitude));
}

export function summarizePhotoMapResults(candidates, metadataResults) {
  var summary = {
    candidateCount: 0,
    pendingCount: 0,
    locatedCount: 0,
    noLocationCount: 0,
    unsupportedCount: 0,
    errorCount: 0,
    locatedItems: [],
  };
  (Array.isArray(candidates) ? candidates : []).forEach(function (item) {
    summary.candidateCount += 1;
    var result = resultForItem(item, metadataResults);
    if (!result) {
      summary.pendingCount += 1;
      return;
    }
    if (locatedResult(item, result)) {
      summary.locatedCount += 1;
      summary.locatedItems.push(Object.assign({}, item, result, {
        path: String(item.photoMapSourcePath || item.path || ''),
      }));
    } else if (result.status === 'no-location') {
      summary.noLocationCount += 1;
    } else if (result.status === 'unsupported') {
      summary.unsupportedCount += 1;
    } else {
      summary.errorCount += 1;
    }
  });
  return summary;
}

export function photoMapStatusForSummary(summary, phase) {
  var value = summary || {};
  var candidateCount = Number(value.candidateCount) || 0;
  var pendingCount = Number(value.pendingCount) || 0;
  var locatedCount = Number(value.locatedCount) || 0;
  var noLocationCount = Number(value.noLocationCount) || 0;
  var unsupportedCount = Number(value.unsupportedCount) || 0;
  var errorCount = Number(value.errorCount) || 0;
  var phaseName = String(phase || '');

  function summaryMessage() {
    var details = [];
    if (locatedCount > 0) details.push(String(locatedCount) + ' geotagged media shown');
    if (noLocationCount > 0) details.push(String(noLocationCount) + ' media had no location');
    if (unsupportedCount > 0) {
      details.push(String(unsupportedCount) + ' recognized media use unsupported formats');
    }
    if (errorCount > 0) details.push(String(errorCount) + ' media could not be read');
    return details.join('; ') + '.';
  }

  if (phaseName === 'loading') {
    return {state: PHOTO_MAP_STATES.loading, message: 'Loading Photo Map media...'};
  }
  if (candidateCount === 0) {
    return {state: PHOTO_MAP_STATES.noMedia, message: 'No supported media in the selected date range.'};
  }
  if (phaseName === 'cached' && locatedCount > 0) {
    return {
      state: PHOTO_MAP_STATES.cached,
      message: pendingCount > 0
        ? 'Showing ' + String(locatedCount) + ' cached geotagged media; loading more...'
        : 'Showing ' + String(locatedCount) + ' cached geotagged media on the map.',
    };
  }
  if (pendingCount > 0) {
    return {
      state: PHOTO_MAP_STATES.progressive,
      message: 'Showing ' + String(locatedCount) + ' geotagged media; inspecting ' +
        String(pendingCount) + ' more...',
    };
  }
  if (errorCount > 0 || (locatedCount > 0 && (noLocationCount > 0 || unsupportedCount > 0))) {
    return {
      state: PHOTO_MAP_STATES.partialErrors,
      message: summaryMessage(),
    };
  }
  if (unsupportedCount > 0) {
    return {state: PHOTO_MAP_STATES.unsupported, message: summaryMessage()};
  }
  if (locatedCount === 0) {
    return {
      state: PHOTO_MAP_STATES.noGeotagged,
      message: 'No geotagged media in the selected date range.',
    };
  }
  return {
    state: PHOTO_MAP_STATES.ready,
    message: String(locatedCount) + ' geotagged media on the map.',
  };
}

export function createPhotoMapProgressTracker() {
  var percent = 0;
  var metadataStartPct = null;
  var mountStartPct = null;
  var phase = 'listing';

  function clampFraction(value) {
    var num = Number(value);
    if (!Number.isFinite(num) || num <= 0) return 0;
    if (num >= 1) return 1;
    return num;
  }

  function advanceTo(rawPct) {
    var rounded = Math.round(Number(rawPct));
    if (!Number.isFinite(rounded)) return percent;
    if (rounded > 99) rounded = 99;
    if (rounded < 0) rounded = 0;
    if (rounded > percent) percent = rounded;
    return percent;
  }

  return {
    getPercent: function () { return percent; },
    getPhase: function () { return phase; },
    reset: function () {
      percent = 0;
      metadataStartPct = null;
      mountStartPct = null;
      phase = 'listing';
      return percent;
    },
    setListingProgress: function (done, total) {
      phase = 'listing';
      var frac = total > 0 ? clampFraction(done / total) : 0;
      return advanceTo(frac * 15);
    },
    finishListing: function () {
      phase = 'cache';
      return advanceTo(15);
    },
    setCacheProgress: function (receivedBytes, totalBytes) {
      phase = 'cache';
      if (totalBytes > 0) {
        return advanceTo(15 + clampFraction(receivedBytes / totalBytes) * 40);
      }
      return percent;
    },
    finishCache: function (pendingCount) {
      if (pendingCount > 0) {
        phase = 'metadata';
        metadataStartPct = Math.max(percent, 15);
        mountStartPct = null;
        return percent;
      }
      phase = 'mounting';
      mountStartPct = Math.max(percent, 55);
      return advanceTo(mountStartPct);
    },
    setMetadataProgress: function (completedPending, totalPending) {
      if (!(totalPending > 0)) return percent;
      phase = 'metadata';
      if (metadataStartPct === null) metadataStartPct = Math.max(percent, 15);
      var span = Math.max(0, 95 - metadataStartPct);
      return advanceTo(metadataStartPct + clampFraction(completedPending / totalPending) * span);
    },
    setMountProgress: function (mounted, total, pendingCount) {
      if (!(total > 0)) return percent;
      phase = 'mounting';
      var base = pendingCount > 0 ? Math.max(percent, 95) : Math.max(percent, mountStartPct === null ? 55 : mountStartPct);
      if (mountStartPct === null) mountStartPct = base;
      var span = Math.max(0, 99 - mountStartPct);
      return advanceTo(mountStartPct + clampFraction(mounted / total) * span);
    },
    complete: function () {
      phase = 'complete';
      percent = 100;
      return percent;
    },
  };
}
