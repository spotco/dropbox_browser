import {
  PHOTO_MAP_CACHE_BATCH_LIMIT,
  PHOTO_MAP_QUICKTIME_PARSER_VERSION,
} from './config.js';

export function buildPhotoMapCacheEndpoint(folderPath, backend) {
  var params = new URLSearchParams();
  if (backend) params.set('backend', String(backend));
  params.set('path', String(folderPath || ''));
  params.set('path_schema', '2');
  return '/photo-map/endpoints/cache?' + params.toString();
}

async function readJsonResponse(response, fallbackMessage, options) {
  if (!response || !response.ok) throw new Error(fallbackMessage);
  var onProgress = options && typeof options.onProgress === 'function' ? options.onProgress : null;
  var contentEncoding = '';
  if (response.headers && typeof response.headers.get === 'function') {
    contentEncoding = String(response.headers.get('content-encoding') || '').trim().toLowerCase();
  }
  var totalBytes = 0;
  if (response.headers && typeof response.headers.get === 'function') {
    var rawLength = Number(response.headers.get('content-length'));
    if (Number.isFinite(rawLength) && rawLength > 0) totalBytes = rawLength;
  }
  var canStream = Boolean(
    onProgress
    && totalBytes > 0
    && (!contentEncoding || contentEncoding === 'identity')
    && response.body
    && typeof response.body.getReader === 'function'
    && typeof TextDecoder !== 'undefined'
  );
  var payload;
  if (canStream) {
    var reader = response.body.getReader();
    var decoder = new TextDecoder('utf-8');
    var received = 0;
    var text = '';
    while (true) {
      var chunk = await reader.read();
      if (!chunk || chunk.done) break;
      var value = chunk.value;
      if (value && value.byteLength) {
        received += value.byteLength;
        text += decoder.decode(value, {stream: true});
        onProgress(received, totalBytes);
      }
    }
    text += decoder.decode();
    payload = JSON.parse(text);
  } else {
    payload = await response.json();
    if (onProgress && totalBytes > 0) onProgress(totalBytes, totalBytes);
  }
  if (!payload || payload.status !== 'ok') throw new Error(fallbackMessage);
  return payload;
}

export async function readPhotoMapCache(fetchImpl, folderPath, signal, backend, options) {
  var response = await fetchImpl(buildPhotoMapCacheEndpoint(folderPath, backend), {signal: signal});
  var payload = await readJsonResponse(response, 'Could not read Photo Map cache.', options);
  if (!Array.isArray(payload.entries)) throw new Error('Photo Map cache response is invalid.');
  return payload.entries.slice();
}

export async function writePhotoMapCache(fetchImpl, folderPath, entries, signal, backend) {
  if (!Array.isArray(entries) || entries.length === 0) return {status: 'ok', written: 0};
  if (entries.length > PHOTO_MAP_CACHE_BATCH_LIMIT) {
    throw new Error('Photo Map cache batch is too large.');
  }
  var bodyPayload = {path: String(folderPath || ''), path_schema: 2, entries: entries};
  if (backend) bodyPayload.backend = String(backend);
  var response = await fetchImpl('/photo-map/endpoints/cache', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(bodyPayload),
    signal: signal,
  });
  return readJsonResponse(response, 'Could not write Photo Map cache.');
}

export function photoMapCacheRecordForResult(item, result) {
  var sourcePath = String((result && (result.sourcePath || result.path)) || (item && item.path) || '');
  var mediaKind = (result && result.mediaKind) || (item && item.photoMapMediaKind) || null;
  var record = {
    path: sourcePath,
    source_path: sourcePath,
    size: result && Number.isFinite(result.listingSize)
      ? result.listingSize
      : (item && Number.isFinite(item.photoMapListingSize) ? item.photoMapListingSize : null),
    modified_time: result && Number.isFinite(result.listingModifiedTime)
      ? result.listingModifiedTime
      : (item && Number.isFinite(item.photoMapListingModifiedTime) ? item.photoMapListingModifiedTime : null),
    status: String((result && result.status) || 'error'),
    media_kind: mediaKind,
    latitude: result && Number.isFinite(result.latitude) ? result.latitude : null,
    longitude: result && Number.isFinite(result.longitude) ? result.longitude : null,
    capture_date: (result && result.captureDate) || null,
    capture_date_ms: result && Number.isFinite(result.captureDateMs) ? result.captureDateMs : null,
    listing_date_ms: result && Number.isFinite(result.listingDateMs)
      ? result.listingDateMs
      : (item && Number.isFinite(item.photoMapListingDateMs) ? item.photoMapListingDateMs : null),
    reason: (result && result.reason) || null,
  };
  if (mediaKind === 'video') record.quicktime_parser_version = PHOTO_MAP_QUICKTIME_PARSER_VERSION;
  return record;
}

function sameIdentity(item, record) {
  if (!item || !record || String(record.path || '') !== String(item.photoMapSourcePath || item.path || '')) {
    return false;
  }
  var itemSize = Number.isFinite(item.photoMapListingSize) ? item.photoMapListingSize : null;
  var recordSize = Number.isFinite(record.size) ? record.size : null;
  var itemModified = Number.isFinite(item.photoMapListingModifiedTime) ? item.photoMapListingModifiedTime : null;
  var recordModified = Number.isFinite(record.modified_time) ? record.modified_time : null;
  if (item.photoMapMediaKind === 'video' && record.quicktime_parser_version !== PHOTO_MAP_QUICKTIME_PARSER_VERSION) {
    return false;
  }
  return itemSize === recordSize && itemModified === recordModified;
}

function identityKey(path, size, modifiedTime) {
  return JSON.stringify([
    String(path || ''),
    Number.isFinite(size) ? size : null,
    Number.isFinite(modifiedTime) ? modifiedTime : null,
  ]);
}

function identityKeyForItem(item) {
  return identityKey(
    item && (item.photoMapSourcePath || item.path),
    item && item.photoMapListingSize,
    item && item.photoMapListingModifiedTime,
  );
}

function identityKeyForRecord(record) {
  return identityKey(record && record.path, record && record.size, record && record.modified_time);
}

function cachedResultForItem(item, record) {
  return {
    path: String(item.photoMapSourcePath || item.path || ''),
    sourcePath: String(item.photoMapSourcePath || item.path || ''),
    mediaKind: record.media_kind || item.photoMapMediaKind || null,
    listingDateMs: Number.isFinite(record.listing_date_ms)
      ? record.listing_date_ms
      : (Number.isFinite(item.photoMapListingDateMs) ? item.photoMapListingDateMs : null),
    listingSize: item.photoMapListingSize,
    listingModifiedTime: item.photoMapListingModifiedTime,
    captureDate: record.capture_date || null,
    captureDateMs: Number.isFinite(record.capture_date_ms) ? record.capture_date_ms : null,
    latitude: Number.isFinite(record.latitude) ? record.latitude : null,
    longitude: Number.isFinite(record.longitude) ? record.longitude : null,
    status: record.status,
    reason: record.reason || null,
    cached: true,
  };
}

export function isTransientPhotoMapError(record) {
  if (!record || String(record.status || '') !== 'error') return false;
  var reason = String(record.reason || '');
  return (
    reason === 'range-or-parser-failure'
    || reason === 'aborted'
    || reason === 'queue-worker-failure'
  );
}

export function mergePhotoMapCacheCandidates(candidates, entries) {
  var records = Array.isArray(entries) ? entries : [];
  var recordsByIdentity = new Map();
  records.forEach(function (record) {
    if (isTransientPhotoMapError(record)) return;
    var key = identityKeyForRecord(record);
    var matches = recordsByIdentity.get(key);
    if (matches) matches.push(record);
    else recordsByIdentity.set(key, [record]);
  });
  var cached = [];
  var pending = [];
  (Array.isArray(candidates) ? candidates : []).forEach(function (item) {
    var matches = recordsByIdentity.get(identityKeyForItem(item)) || [];
    var record = matches.find(function (candidate) { return sameIdentity(item, candidate); });
    if (record) cached.push({item: item, result: cachedResultForItem(item, record)});
    else pending.push(item);
  });
  return {cached: cached, pending: pending};
}
