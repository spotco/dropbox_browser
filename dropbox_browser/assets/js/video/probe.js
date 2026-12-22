import {
  PROBE_STORAGE_KEY,
  PROBE_STORAGE_MAX_BYTES,
  PROBE_STORAGE_TTL_MS,
} from './constants.js';

import {activeBrowseBackendId, classifyMediaHttpStatus} from '../media-library/backend-playback.js';

export function initProbe(ctx) {
function probeStorageEntrySize(path, entry) {
  if (!entry || !entry.payload) return path.length + 32;
  if (Number.isFinite(entry.size) && entry.size > 0) return entry.size;
  entry.size = path.length + JSON.stringify(entry.payload).length + 32;
  return entry.size;
}

function readProbeStorageIndex() {
  try {
    var raw = sessionStorage.getItem(PROBE_STORAGE_KEY);
    if (!raw) return {entries: Object.create(null), totalBytes: 0};
    var parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || !parsed.entries || typeof parsed.entries !== 'object') {
      return {entries: Object.create(null), totalBytes: 0};
    }
    return parsed;
  }
  catch (_error) {
    return {entries: Object.create(null), totalBytes: 0};
  }
}

function writeProbeStorageIndex(index) {
  try {
    sessionStorage.setItem(PROBE_STORAGE_KEY, JSON.stringify(index));
  }
  catch (_error) {
    return;
  }
}

function evictProbeStorageForSize(index) {
  var paths = Object.keys(index.entries || {});
  var totalBytes = 0;
  var rows = paths.map(function (path) {
    var entry = index.entries[path];
    var size = probeStorageEntrySize(path, entry);
    totalBytes += size;
    return {
      path: path,
      accessedAt: entry && entry.accessedAt ? entry.accessedAt : 0,
      size: size,
    };
  });
  var evicted = false;
  if (totalBytes > PROBE_STORAGE_MAX_BYTES) {
    rows.sort(function (left, right) { return left.accessedAt - right.accessedAt; });
    while (totalBytes > PROBE_STORAGE_MAX_BYTES && rows.length) {
      var oldest = rows.shift();
      if (!oldest) break;
      delete index.entries[oldest.path];
      totalBytes -= oldest.size;
      evicted = true;
    }
  }
  index.totalBytes = totalBytes;
  return evicted;
}

function pruneExpiredProbeStorage(index) {
  var now = Date.now();
  var changed = false;
  Object.keys(index.entries || {}).forEach(function (path) {
    var entry = index.entries[path];
    if (!entry || !entry.cachedAt || now - entry.cachedAt > PROBE_STORAGE_TTL_MS) {
      delete index.entries[path];
      changed = true;
    }
  });
  if (evictProbeStorageForSize(index)) changed = true;
  return changed;
}

function getProbeFromSessionStorage(path) {
  var index = readProbeStorageIndex();
  var pruned = pruneExpiredProbeStorage(index);
  var entry = index.entries[path];
  if (!entry || !entry.payload) {
    if (pruned) writeProbeStorageIndex(index);
    return null;
  }
  entry.accessedAt = Date.now();
  writeProbeStorageIndex(index);
  return entry.payload;
}

function setProbeInSessionStorage(path, payload) {
  var serialized = JSON.stringify(payload);
  if (typeof serialized !== 'string') return;
  var index = readProbeStorageIndex();
  pruneExpiredProbeStorage(index);
  var now = Date.now();
  var entry = {
    payload: payload,
    cachedAt: now,
    accessedAt: now,
    size: path.length + serialized.length + 32,
  };
  index.entries[path] = entry;
  evictProbeStorageForSize(index);
  writeProbeStorageIndex(index);
}

function hasCachedProbeForBackendPath(backend, path) {
  if (!backend || !path) return false;
  var prefix = backend + '|';
  var suffix = '|' + path;
  var index = readProbeStorageIndex();
  var pruned = pruneExpiredProbeStorage(index);
  var found = Object.keys(index.entries).some(function (key) {
    if (key.indexOf(prefix) !== 0 || key.slice(-suffix.length) !== suffix) return false;
    var version = key.slice(prefix.length, key.length - suffix.length);
    if (!version || version === 'unpinned') return false;
    var entry = index.entries[key];
    return Boolean(entry && entry.payload);
  });
  if (pruned) writeProbeStorageIndex(index);
  return found;
}

function removeProbeStorageEntry(path) {
  var index = readProbeStorageIndex();
  if (index.entries[path]) {
    index.totalBytes = Math.max(
      0,
      (index.totalBytes || 0) - probeStorageEntrySize(path, index.entries[path])
    );
    delete index.entries[path];
    writeProbeStorageIndex(index);
  }
}

function removeProbeStorageEntriesForPath(path) {
  if (!path) return;
  var suffix = '|' + path;
  var index = readProbeStorageIndex();
  var changed = false;
  Object.keys(index.entries).forEach(function (key) {
    if (key === path || key.slice(-suffix.length) === suffix) {
      index.totalBytes = Math.max(
        0,
        (index.totalBytes || 0) - probeStorageEntrySize(key, index.entries[key])
      );
      delete index.entries[key];
      changed = true;
    }
  });
  if (changed) writeProbeStorageIndex(index);
}

function videoBackendQueryParts(item) {
  var path = String((item && item.path) || '');
  var pin = ctx.state.activeVideoPin;
  if (pin && pin.path === path) {
    if (pin.pinnedBackend) {
      var pinnedParts = [];
      if (pin.requestedBackend) pinnedParts.push('backend=' + encodeURIComponent(pin.requestedBackend));
      pinnedParts.push('pinned_backend=' + encodeURIComponent(pin.pinnedBackend));
      if (pin.pinnedVersion) pinnedParts.push('pinned_version=' + encodeURIComponent(pin.pinnedVersion));
      pinnedParts.push('strict=1');
      return pinnedParts;
    }
    if (pin.requestedBackend) {
      return ['backend=' + encodeURIComponent(pin.requestedBackend)];
    }
  }
  var activeBackend = activeBrowseBackendId();
  if (activeBackend) {
    return ['backend=' + encodeURIComponent(activeBackend)];
  }
  return ['source=remote'];
}

function activePinForPath(path) {
  var pin = ctx.state.activeVideoPin;
  if (pin && pin.path === path) return pin;
  return null;
}

function isPinStillCurrent(expectedPin, path, expectedSyncToken) {
  if (expectedPin) {
    return ctx.state.activeVideoPin === expectedPin
      && ctx.state.activeVideoPin.generation === expectedPin.generation
      && ctx.state.activeVideoPin.path === path;
  }
  return ctx.activeItemPath() === path && ctx.state.playbackSyncToken === expectedSyncToken;
}

function probeStorageKeyFor(path, pinOverride) {
  var pin = pinOverride || activePinForPath(path);
  if (pin && pin.pinnedBackend && pin.pinnedVersion) {
    return pin.pinnedBackend + '|' + pin.pinnedVersion + '|' + path;
  }
  var backend = (pin && (pin.pinnedBackend || pin.requestedBackend)) || activeBrowseBackendId();
  if (backend) {
    return backend + '|unpinned|' + path;
  }
  return path;
}

function canReadCachedProbeFor(path, pin) {
  // In backend-aware mode, ONLY read cached probe metadata when exact
  // (pinnedBackend, pinnedVersion) identity has already been established for
  // the current playback item. Never restore backend/version from an
  // unversioned cache entry.
  if (pin && pin.pinnedBackend && pin.pinnedVersion) return true;
  if (activeBrowseBackendId()) return false;
  return true;
}

async function fetchProbeMetadata(path, options) {
  var forceReload = Boolean(options && options.forceReload);
  var expectedPin = (options && options.expectedPin) || activePinForPath(path);
  var expectedSyncToken = ctx.state.playbackSyncToken;
  var backendParts = videoBackendQueryParts({path: path});
  var url = '/video/endpoints/probe?path=' + encodeURIComponent(path)
    + '&' + backendParts.join('&')
    + '&path_schema=2';
  if (forceReload) {
    url += '&reload=' + String(Date.now());
  }
  var response = await fetch(url);
  if (!response.ok) {
    var err = new Error('Failed to probe video metadata (HTTP ' + response.status + ').');
    err.httpStatus = response.status;
    err.errorKind = classifyMediaHttpStatus(response.status);
    throw err;
  }
  var payload = await response.json();
  var resolvedBackend = String(
    (payload && payload.resolved_backend_id)
    || (expectedPin && expectedPin.pinnedBackend)
    || ''
  ).trim();
  var resolvedVersion = String(
    (payload && payload.source_version)
    || (expectedPin && expectedPin.pinnedVersion)
    || ''
  ).trim();
  var versionedKey = (resolvedBackend && resolvedVersion)
    ? (resolvedBackend + '|' + resolvedVersion + '|' + path)
    : probeStorageKeyFor(path, expectedPin);
  ctx.state.probeCache[versionedKey] = payload;
  setProbeInSessionStorage(versionedKey, payload);
  delete ctx.state.probeFailures[versionedKey];

  // Guard active-pin / active-item mutations against stale async responses
  // (including same path across different backends or playback generations).
  if (!isPinStillCurrent(expectedPin, path, expectedSyncToken)) {
    return null;
  }
  ctx.state.lastProbeError = null;
  ctx.state.probeCache[path] = payload;
  delete ctx.state.probeFailures[path];
  if (expectedPin) {
    if (!expectedPin.pinnedBackend && resolvedBackend) {
      expectedPin.pinnedBackend = resolvedBackend;
    }
    if (!expectedPin.pinnedVersion && resolvedVersion) {
      expectedPin.pinnedVersion = resolvedVersion;
    }
  }
  ctx.syncPlaybackProgress();
  return payload;
}

async function loadProbeMetadata(item) {
  if (!item || !item.path) return null;
  var path = item.path;
  var expectedPin = activePinForPath(path);
  var expectedSyncToken = ctx.state.playbackSyncToken;
  var storageKey = probeStorageKeyFor(path, expectedPin);
  if (canReadCachedProbeFor(path, expectedPin)) {
    if (ctx.state.probeCache[storageKey]) {
      var cachedMem = ctx.state.probeCache[storageKey];
      if (isPinStillCurrent(expectedPin, path, expectedSyncToken)) {
        ctx.state.probeCache[path] = cachedMem;
      }
      return cachedMem;
    }
    var storedPayload = getProbeFromSessionStorage(storageKey);
    if (storedPayload) {
      ctx.state.probeCache[storageKey] = storedPayload;
      if (isPinStillCurrent(expectedPin, path, expectedSyncToken)) {
        ctx.state.probeCache[path] = storedPayload;
      }
      return storedPayload;
    }
  }
  if (ctx.state.probeFailures[storageKey]) return null;
  try {
    return await fetchProbeMetadata(path, {expectedPin: expectedPin});
  }
  catch (error) {
    if (isPinStillCurrent(expectedPin, path, expectedSyncToken)) {
      var errKind = (error && error.errorKind) || 'transient';
      ctx.state.lastProbeError = {
        path: path,
        status: Number(error && error.httpStatus) || 0,
        kind: errKind,
      };
      if (errKind !== 'transient') {
        ctx.state.probeFailures[storageKey] = true;
        ctx.state.probeFailures[path] = true;
      }
    }
    return null;
  }
}

async function reloadProbeMetadata(item) {
  if (!item || !item.path) return null;
  var path = item.path;
  var expectedPin = activePinForPath(path);
  var expectedSyncToken = ctx.state.playbackSyncToken;
  var storageKey = probeStorageKeyFor(path, expectedPin);
  delete ctx.state.probeCache[storageKey];
  delete ctx.state.probeCache[path];
  delete ctx.state.probeFailures[storageKey];
  delete ctx.state.probeFailures[path];
  removeProbeStorageEntry(storageKey);
  removeProbeStorageEntriesForPath(path);
  try {
    return await fetchProbeMetadata(path, {forceReload: true, expectedPin: expectedPin});
  }
  catch (error) {
    if (isPinStillCurrent(expectedPin, path, expectedSyncToken)) {
      var reloadErrKind = (error && error.errorKind) || 'transient';
      ctx.state.lastProbeError = {
        path: path,
        status: Number(error && error.httpStatus) || 0,
        kind: reloadErrKind,
      };
      if (reloadErrKind !== 'transient') {
        ctx.state.probeFailures[storageKey] = true;
        ctx.state.probeFailures[path] = true;
      }
    }
    return null;
  }
}

async function ensureAudioTracksForItem(item) {
  if (!item) {
    ctx.renderAudioTrackSelector(null, null);
    return null;
  }
  var expectedPin = activePinForPath(item.path || '');
  var expectedSyncToken = ctx.state.playbackSyncToken;
  ctx.renderAudioTrackSelector(item, ctx.state.probeCache[item.path || ''] || null);
  var payload = await loadProbeMetadata(item);
  if (!isPinStillCurrent(expectedPin, item.path || '', expectedSyncToken)) return payload;
  ctx.renderAudioTrackSelector(item, payload);
  return payload;
}

async function ensureSubtitleTracksForItem(item) {
  if (!item) {
    ctx.renderSubtitleTrackSelector(null, null);
    return null;
  }
  var expectedPin = activePinForPath(item.path || '');
  var expectedSyncToken = ctx.state.playbackSyncToken;
  ctx.renderSubtitleTrackSelector(item, ctx.state.probeCache[item.path || ''] || null);
  var payload = await loadProbeMetadata(item);
  if (!isPinStillCurrent(expectedPin, item.path || '', expectedSyncToken)) return payload;
  ctx.renderSubtitleTrackSelector(item, payload);
  return payload;
}

  ctx.probeStorageEntrySize = probeStorageEntrySize;
  ctx.readProbeStorageIndex = readProbeStorageIndex;
  ctx.writeProbeStorageIndex = writeProbeStorageIndex;
  ctx.evictProbeStorageForSize = evictProbeStorageForSize;
  ctx.pruneExpiredProbeStorage = pruneExpiredProbeStorage;
  ctx.getProbeFromSessionStorage = getProbeFromSessionStorage;
  ctx.hasCachedProbeForBackendPath = hasCachedProbeForBackendPath;
  ctx.setProbeInSessionStorage = setProbeInSessionStorage;
  ctx.removeProbeStorageEntry = removeProbeStorageEntry;
  ctx.fetchProbeMetadata = fetchProbeMetadata;
  ctx.videoBackendQueryParts = videoBackendQueryParts;
  ctx.loadProbeMetadata = loadProbeMetadata;
  ctx.reloadProbeMetadata = reloadProbeMetadata;
  ctx.ensureAudioTracksForItem = ensureAudioTracksForItem;
  ctx.ensureSubtitleTracksForItem = ensureSubtitleTracksForItem;
}
