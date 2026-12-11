import {
  PROBE_STORAGE_KEY,
  PROBE_STORAGE_MAX_BYTES,
  PROBE_STORAGE_TTL_MS,
} from './constants.js';

import {activeBrowseBackendId, classifyMediaHttpStatus} from '../media-library/backend-playback.js';

export function initProbe(ctx) {
function probeStorageEntrySize(path, entry) {
  if (!entry || !entry.payload) return path.length + 32;
  return path.length + JSON.stringify(entry.payload).length + 32;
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
  var rows = paths.map(function (path) {
    var entry = index.entries[path];
    return {
      path: path,
      accessedAt: entry && entry.accessedAt ? entry.accessedAt : 0,
      size: probeStorageEntrySize(path, entry),
    };
  });
  rows.sort(function (left, right) {
    return left.accessedAt - right.accessedAt;
  });
  var totalBytes = rows.reduce(function (sum, row) { return sum + row.size; }, 0);
  while (totalBytes > PROBE_STORAGE_MAX_BYTES && rows.length) {
    var oldest = rows.shift();
    if (!oldest) break;
    delete index.entries[oldest.path];
    totalBytes -= oldest.size;
  }
  index.totalBytes = totalBytes;
}

function pruneExpiredProbeStorage(index) {
  var now = Date.now();
  var totalBytes = 0;
  Object.keys(index.entries || {}).forEach(function (path) {
    var entry = index.entries[path];
    if (!entry || !entry.cachedAt || now - entry.cachedAt > PROBE_STORAGE_TTL_MS) {
      delete index.entries[path];
      return;
    }
    totalBytes += probeStorageEntrySize(path, entry);
  });
  index.totalBytes = totalBytes;
  evictProbeStorageForSize(index);
}

function getProbeFromSessionStorage(path) {
  var index = readProbeStorageIndex();
  pruneExpiredProbeStorage(index);
  var entry = index.entries[path];
  if (!entry || !entry.payload) {
    writeProbeStorageIndex(index);
    return null;
  }
  entry.accessedAt = Date.now();
  writeProbeStorageIndex(index);
  return entry.payload;
}

function setProbeInSessionStorage(path, payload) {
  var index = readProbeStorageIndex();
  pruneExpiredProbeStorage(index);
  if (index.entries[path]) {
    index.totalBytes = Math.max(
      0,
      (index.totalBytes || 0) - probeStorageEntrySize(path, index.entries[path])
    );
  }
  var entry = {
    payload: payload,
    cachedAt: Date.now(),
    accessedAt: Date.now(),
  };
  index.entries[path] = entry;
  index.totalBytes = (index.totalBytes || 0) + probeStorageEntrySize(path, entry);
  evictProbeStorageForSize(index);
  writeProbeStorageIndex(index);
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

function probeStorageKeyFor(path) {
  var pin = ctx.state.activeVideoPin;
  var backend = (pin && pin.path === path && (pin.pinnedBackend || pin.requestedBackend))
    || activeBrowseBackendId();
  return backend ? (backend + ':' + path) : path;
}

async function fetchProbeMetadata(path, options) {
  var forceReload = Boolean(options && options.forceReload);
  var storageKey = probeStorageKeyFor(path);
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
  ctx.state.lastProbeError = null;
  ctx.state.probeCache[storageKey] = payload;
  ctx.state.probeCache[path] = payload;
  setProbeInSessionStorage(storageKey, payload);
  delete ctx.state.probeFailures[storageKey];
  delete ctx.state.probeFailures[path];
  if (ctx.state.activeVideoPin && ctx.state.activeVideoPin.path === path) {
    if (payload && payload.resolved_backend_id) {
      ctx.state.activeVideoPin.pinnedBackend = String(payload.resolved_backend_id);
    }
    if (payload && payload.source_version) {
      ctx.state.activeVideoPin.pinnedVersion = String(payload.source_version);
    }
  }
  ctx.syncPlaybackProgress();
  return payload;
}

async function loadProbeMetadata(item) {
  if (!item || !item.path) return null;
  var path = item.path;
  var storageKey = probeStorageKeyFor(path);
  if (ctx.state.probeCache[storageKey]) {
    var cachedMem = ctx.state.probeCache[storageKey];
    ctx.state.probeCache[path] = cachedMem;
    if (ctx.state.activeVideoPin && ctx.state.activeVideoPin.path === path) {
      if (cachedMem.resolved_backend_id) ctx.state.activeVideoPin.pinnedBackend = String(cachedMem.resolved_backend_id);
      if (cachedMem.source_version) ctx.state.activeVideoPin.pinnedVersion = String(cachedMem.source_version);
    }
    return cachedMem;
  }
  var storedPayload = getProbeFromSessionStorage(storageKey);
  if (storedPayload) {
    ctx.state.probeCache[storageKey] = storedPayload;
    ctx.state.probeCache[path] = storedPayload;
    if (ctx.state.activeVideoPin && ctx.state.activeVideoPin.path === path) {
      if (storedPayload.resolved_backend_id) ctx.state.activeVideoPin.pinnedBackend = String(storedPayload.resolved_backend_id);
      if (storedPayload.source_version) ctx.state.activeVideoPin.pinnedVersion = String(storedPayload.source_version);
    }
    return storedPayload;
  }
  if (ctx.state.probeFailures[storageKey]) return null;
  try {
    return await fetchProbeMetadata(path);
  }
  catch (error) {
    ctx.state.lastProbeError = {
      path: path,
      status: Number(error && error.httpStatus) || 0,
      kind: (error && error.errorKind) || 'transient',
    };
    ctx.state.probeFailures[storageKey] = true;
    return null;
  }
}

async function reloadProbeMetadata(item) {
  if (!item || !item.path) return null;
  var path = item.path;
  var storageKey = probeStorageKeyFor(path);
  delete ctx.state.probeCache[storageKey];
  delete ctx.state.probeCache[path];
  delete ctx.state.probeFailures[storageKey];
  delete ctx.state.probeFailures[path];
  removeProbeStorageEntry(storageKey);
  removeProbeStorageEntry(path);
  try {
    return await fetchProbeMetadata(path, {forceReload: true});
  }
  catch (error) {
    ctx.state.lastProbeError = {
      path: path,
      status: Number(error && error.httpStatus) || 0,
      kind: (error && error.errorKind) || 'transient',
    };
    ctx.state.probeFailures[storageKey] = true;
    return null;
  }
}

async function ensureAudioTracksForItem(item) {
  if (!item) {
    ctx.renderAudioTrackSelector(null, null);
    return null;
  }
  ctx.renderAudioTrackSelector(item, ctx.state.probeCache[item.path || ''] || null);
  var payload = await loadProbeMetadata(item);
  if (item.path !== ctx.activeItemPath()) return payload;
  ctx.renderAudioTrackSelector(item, payload);
  return payload;
}

async function ensureSubtitleTracksForItem(item) {
  if (!item) {
    ctx.renderSubtitleTrackSelector(null, null);
    return null;
  }
  ctx.renderSubtitleTrackSelector(item, ctx.state.probeCache[item.path || ''] || null);
  var payload = await loadProbeMetadata(item);
  if (item.path !== ctx.activeItemPath()) return payload;
  ctx.renderSubtitleTrackSelector(item, payload);
  return payload;
}

  ctx.probeStorageEntrySize = probeStorageEntrySize;
  ctx.readProbeStorageIndex = readProbeStorageIndex;
  ctx.writeProbeStorageIndex = writeProbeStorageIndex;
  ctx.evictProbeStorageForSize = evictProbeStorageForSize;
  ctx.pruneExpiredProbeStorage = pruneExpiredProbeStorage;
  ctx.getProbeFromSessionStorage = getProbeFromSessionStorage;
  ctx.setProbeInSessionStorage = setProbeInSessionStorage;
  ctx.removeProbeStorageEntry = removeProbeStorageEntry;
  ctx.fetchProbeMetadata = fetchProbeMetadata;
  ctx.videoBackendQueryParts = videoBackendQueryParts;
  ctx.loadProbeMetadata = loadProbeMetadata;
  ctx.reloadProbeMetadata = reloadProbeMetadata;
  ctx.ensureAudioTracksForItem = ensureAudioTracksForItem;
  ctx.ensureSubtitleTracksForItem = ensureSubtitleTracksForItem;
}
