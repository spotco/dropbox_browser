import {buildBrowseListingEndpoint, normalizeBrowsePath} from '../browse/api.js';
import {
  PHOTO_MAP_DATE_PRESETS,
  classifyPhotoMapCandidate,
} from './config.js';

export {PHOTO_MAP_DATE_PRESETS, PHOTO_MAP_MEDIA_EXTENSIONS} from './config.js';

const DAY_MS = 24 * 60 * 60 * 1000;

function normalizedPath(value) {
  try {
    return normalizeBrowsePath(String(value || ''));
  } catch (_error) {
    return null;
  }
}

function isDirectChildPath(rowPath, folderPath) {
  var normalizedRowPath = normalizedPath(rowPath);
  var normalizedFolderPath = normalizedPath(folderPath);
  if (normalizedRowPath === null || normalizedFolderPath === null) return false;
  var prefix = normalizedFolderPath ? normalizedFolderPath + '/' : '';
  if (prefix && normalizedRowPath.indexOf(prefix) !== 0) return false;
  var childPath = prefix ? normalizedRowPath.slice(prefix.length) : normalizedRowPath;
  return !!childPath && childPath.indexOf('/') < 0;
}

function rowDateMs(row) {
  var value = row && row.sort_date;
  if (typeof value === 'number' && Number.isFinite(value)) return value * 1000;
  if (typeof value === 'string' && value.trim()) {
    var parsed = Date.parse(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

function dateOnlyToUtcMs(value, endOfDay) {
  var match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ''));
  if (!match) return null;
  var timestamp = Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  if (!Number.isFinite(timestamp)) return null;
  return timestamp + (endOfDay ? DAY_MS - 1 : 0);
}

export function resolvePhotoMapDateBounds(range, nowMs) {
  var input = range && typeof range === 'object' ? range : {preset: range || 'all'};
  var preset = PHOTO_MAP_DATE_PRESETS[input.preset] ? input.preset : 'all';
  var now = Number.isFinite(Number(nowMs)) ? Number(nowMs) : Date.now();
  if (preset === 'all') return {minMs: null, maxMs: null};
  if (preset === 'custom') {
    return {
      minMs: dateOnlyToUtcMs(input.from, false),
      maxMs: dateOnlyToUtcMs(input.to, true),
    };
  }
  return {
    minMs: now - PHOTO_MAP_DATE_PRESETS[preset].days * DAY_MS,
    maxMs: now,
  };
}

export function buildPhotoMapListingEndpoint(folderPath, refresh, backend, pageOptions) {
  var opts = {
    path: normalizedPath(folderPath) || '',
    refresh: refresh === true,
  };
  if (backend) opts.backend = String(backend);
  if (pageOptions && typeof pageOptions === 'object') {
    if (pageOptions.sort) opts.sort = pageOptions.sort;
    if (pageOptions.dir) opts.dir = pageOptions.dir;
    return buildBrowseListingEndpoint(opts, {
      offset: pageOptions.offset,
      limit: pageOptions.limit,
    });
  }
  return buildBrowseListingEndpoint(opts);
}

export function selectPhotoMapCandidates(rows, folderPath, range, nowMs) {
  var bounds = resolvePhotoMapDateBounds(range, nowMs);
  var sourceRows = Array.isArray(rows) ? rows : [];
  var candidates = [];
  for (var i = 0; i < sourceRows.length; i += 1) {
    var row = sourceRows[i];
    if (!row || row.kind !== 'file') continue;
    if (row.readable_in_active_view === false) continue;
    if (row.remote !== true && row.local !== true && !row.original_file_href) continue;
    if (!isDirectChildPath(row.path, folderPath)) continue;
    var recognition = classifyPhotoMapCandidate(row);
    // Keep configured media formats that Photo Map recognizes but cannot
    // parse yet so the result state can explain why they are absent.
    if (recognition.status !== 'supported' &&
        !(recognition.status === 'unsupported' && recognition.mediaKind)) continue;
    var dateMs = rowDateMs(row);
    if (bounds.minMs !== null && (dateMs === null || dateMs < bounds.minMs)) continue;
    if (bounds.maxMs !== null && (dateMs === null || dateMs > bounds.maxMs)) continue;
    candidates.push(Object.assign({}, row, {
      photoMapMediaKind: recognition.mediaKind,
      photoMapRecognition: recognition,
      photoMapListingDateMs: dateMs,
      photoMapListingSize: Number.isFinite(Number(row.sort_size)) ? Number(row.sort_size) : null,
      photoMapListingModifiedTime: Number.isFinite(Number(row.sort_date)) ? Number(row.sort_date) : null,
      photoMapSourcePath: row.path,
    }));
  }
  return candidates.sort(function (left, right) {
    var leftDate = left.photoMapListingDateMs === null ? -Infinity : left.photoMapListingDateMs;
    var rightDate = right.photoMapListingDateMs === null ? -Infinity : right.photoMapListingDateMs;
    if (rightDate !== leftDate) return rightDate - leftDate;
    return String(left.path || '').localeCompare(String(right.path || ''));
  });
}
