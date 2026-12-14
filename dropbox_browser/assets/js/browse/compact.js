var STATUS_CLASS_MAP = {
  'Both': 'both',
  'Dropbox only': 'remote',
  'Local only': 'local',
  'Dropbox Only': 'remote',
  'Local Only': 'local',
  'Synced': 'both',
  'Has Diffs': 'diff',
  'Loading': 'loading',
  'Unknown': 'unknown',
};

var FLAG_IS_DIR = 1;
var FLAG_REMOTE = 2;
var FLAG_LOCAL = 4;
var FLAG_THUMBNAILABLE = 8;
var FLAG_VIDEO_THUMBNAILABLE = 16;
var FLAG_METADATA_COMPLETE = 32;
var FLAG_AMBIGUOUS = 64;
var FLAG_READABLE_IN_ACTIVE_VIEW = 128;
var FLAG_TYPE_CONFLICT = 256;
var FLAG_IS_MULTI_ROW = 512;
var FLAG_SYNC_ALLOWED = 1024;

var REPLICA_KNOWN_KEYS = [
  'backend_id',
  'label',
  'short_label',
  'state',
  'is_dir',
  'exact_name',
  'size',
  'mtime',
  'provider_id',
  'hashes',
  'equality_group',
  'complete',
  'partial',
  'error',
  'reason',
  'cached_at',
  'file_count',
  'recursive_size',
];

export function pyQuotePlus(value) {
  return encodeURIComponent(String(value))
    .replace(/[!'()*]/g, function (ch) {
      return '%' + ch.charCodeAt(0).toString(16).toUpperCase();
    })
    .replace(/%20/g, '+');
}

var SIZE_UNITS = ['B', 'KB', 'MB', 'GB'];

export function formatCompactSize(size) {
  if (size === null || size === undefined || !isFinite(Number(size))) return '\u2014';
  var value = Number(size);
  for (var i = 0; i < SIZE_UNITS.length; i += 1) {
    var unit = SIZE_UNITS[i];
    if (value < 1024 || unit === 'GB') {
      return unit === 'B' ? (String(Math.trunc(value)) + ' B') : (value.toFixed(1) + ' ' + unit);
    }
    value /= 1024;
  }
  return String(Math.trunc(Number(size))) + ' B';
}

function pad2(n) {
  return n < 10 ? ('0' + String(n)) : String(n);
}

export function formatCompactDate(epochSeconds) {
  if (!epochSeconds) return '';
  var d = new Date(Number(epochSeconds) * 1000);
  if (isNaN(d.getTime())) return '';
  return (
    String(d.getFullYear()) + '-' +
    pad2(d.getMonth() + 1) + '-' +
    pad2(d.getDate()) + ' ' +
    pad2(d.getHours()) + ':' +
    pad2(d.getMinutes())
  );
}

function statusClassFromLabel(label) {
  return STATUS_CLASS_MAP[label] || '';
}

function defineShadowableGetter(proto, prop, getter) {
  Object.defineProperty(proto, prop, {
    enumerable: true,
    configurable: true,
    get: getter,
    set: function (val) {
      Object.defineProperty(this, prop, {
        value: val,
        writable: true,
        enumerable: true,
        configurable: true,
      });
    },
  });
}

function computeMultiQuery(row) {
  var meta = row._cm;
  var activeId = meta.active_backend_id;
  if (!activeId) return null;
  var q = 'backend=' + meta.quoted_active_id + '&path=' + pyQuotePlus(row.path) + '&path_schema=2';
  var localId = meta.local_backend_id;
  if (localId && row.read_source === localId && activeId !== localId) {
    q += '&pinned_backend=' + meta.quoted_local_id;
  }
  return q;
}

function computeFileUrls(row) {
  if (row._urls) return row._urls;
  var meta = row._cm;
  var flags = row._cf;
  var isDir = (flags & FLAG_IS_DIR) !== 0;
  var readable = (flags & FLAG_READABLE_IN_ACTIVE_VIEW) !== 0;
  var isMulti = (flags & FLAG_IS_MULTI_ROW) !== 0;
  var thumbnailable = (flags & FLAG_THUMBNAILABLE) !== 0;
  var videoThumbnailable = (flags & FLAG_VIDEO_THUMBNAILABLE) !== 0;
  var urls = {
    folder_href: null,
    original_file_href: null,
    download_href: null,
    preview_href: null,
    thumbnail_href: null,
    video_thumbnail_href: null,
  };
  if (isDir) {
    urls.folder_href = '/?path=' + pyQuotePlus(row.path) + '&path_schema=2' + meta.route_extras_query;
  } else if (readable) {
    var activeId = meta.active_backend_id;
    if (isMulti || activeId) {
      var mq = computeMultiQuery(row);
      if (mq) {
        urls.original_file_href = '/file?' + mq;
        urls.download_href = '/download?' + mq;
        urls.preview_href = videoThumbnailable ? '/preview?' + mq : urls.original_file_href;
        if (thumbnailable) urls.thumbnail_href = '/thumbnail?' + mq;
        if (videoThumbnailable) urls.video_thumbnail_href = '/video/endpoints/thumbnail?' + mq;
      }
    } else {
      var encodedPath = pyQuotePlus(row.path);
      var src = row.source;
      var pq = 'path=' + encodedPath + '&source=' + src + '&path_schema=2';
      urls.original_file_href = '/file?' + pq;
      urls.download_href = '/download?' + pq;
      urls.preview_href = (videoThumbnailable && src === 'remote') ? '/preview?' + pq : urls.original_file_href;
      if (thumbnailable && row.thumbnail_source !== null) {
        urls.thumbnail_href = '/thumbnail?path=' + encodedPath + '&source=' + row.thumbnail_source + '&path_schema=2';
      }
      if (videoThumbnailable && row.video_thumbnail_source !== null) {
        urls.video_thumbnail_href = '/video/endpoints/thumbnail?path=' + encodedPath + '&source=' + row.video_thumbnail_source + '&path_schema=2';
      }
    }
  }
  Object.defineProperty(row, '_urls', {
    value: urls,
    writable: true,
    enumerable: false,
    configurable: true,
  });
  return urls;
}

function materializeReplicas(row) {
  var rawSpec = row._cr;
  if (rawSpec === null || rawSpec === undefined) return undefined;
  var meta = row._cm;
  var rawReplicas = typeof rawSpec === 'number' && Array.isArray(meta.replica_table)
    ? meta.replica_table[rawSpec]
    : rawSpec;
  if (!Array.isArray(rawReplicas)) return undefined;
  var backendSpecs = meta.backends;
  var stateTable = meta.state_table;
  var rowIsDir = (row._cf & FLAG_IS_DIR) !== 0;
  var rowName = row.display_name;
  var rowSortSize = row.sort_size;
  var rowSortDate = row.sort_date;
  var out = {};
  for (var i = 0; i < rawReplicas.length; i += 1) {
    var spec = backendSpecs[i];
    var tup = rawReplicas[i];
    if (!spec || tup === null || tup === undefined) continue;
    var stateIdx;
    var repSize;
    var repMtime;
    var repEq;
    var extra = null;
    if (typeof tup === 'number') {
      stateIdx = tup;
      repSize = null;
      repMtime = null;
      repEq = null;
    } else {
      stateIdx = tup[0];
      repSize = tup[1] === '=' ? rowSortSize : tup[1];
      repMtime = tup[2] === '=' ? rowSortDate : tup[2];
      repEq = tup[3];
      if (tup.length > 4 && tup[4] && typeof tup[4] === 'object') extra = tup[4];
    }
    var state = stateTable[stateIdx];
    var presentLike = state === 'present' || state === 'stale';
    var rep = {
      backend_id: spec.backend_id,
      label: spec.label,
      short_label: spec.short_label,
      state: state,
      is_dir: presentLike ? rowIsDir : null,
      exact_name: presentLike ? rowName : null,
      size: repSize,
      mtime: repMtime,
      provider_id: null,
      hashes: {},
      equality_group: repEq,
      complete: presentLike || state === 'missing',
      partial: false,
      error: null,
      reason: null,
      cached_at: presentLike ? (spec.cached_at !== undefined ? spec.cached_at : null) : null,
      file_count: null,
      recursive_size: null,
    };
    if (extra) {
      var extraKeys = Object.keys(extra);
      for (var k = 0; k < extraKeys.length; k += 1) {
        rep[extraKeys[k]] = extra[extraKeys[k]];
      }
    }
    out[spec.backend_id] = rep;
  }
  Object.defineProperty(row, 'replicas', {
    value: out,
    writable: true,
    enumerable: true,
    configurable: true,
  });
  return out;
}

var CompactRowProto = {};

defineShadowableGetter(CompactRowProto, 'id', function () {
  return (this.is_dir ? 'folder:' : 'file:') + this.path;
});
defineShadowableGetter(CompactRowProto, 'icon_href', function () {
  return '/assets/icons/material-icon-theme/' + this.icon_name;
});
defineShadowableGetter(CompactRowProto, 'status_class', function () {
  return statusClassFromLabel(this.status_label);
});
defineShadowableGetter(CompactRowProto, 'sort_type', function () {
  return this.type_label;
});
defineShadowableGetter(CompactRowProto, 'sort_status', function () {
  return this.status_label;
});
defineShadowableGetter(CompactRowProto, 'media_kind', function () {
  return this.video_thumbnailable ? 'video' : (this.thumbnailable ? 'photo' : null);
});
defineShadowableGetter(CompactRowProto, 'folder_href', function () {
  return computeFileUrls(this).folder_href;
});
defineShadowableGetter(CompactRowProto, 'original_file_href', function () {
  return computeFileUrls(this).original_file_href;
});
defineShadowableGetter(CompactRowProto, 'download_href', function () {
  return computeFileUrls(this).download_href;
});
defineShadowableGetter(CompactRowProto, 'preview_href', function () {
  return computeFileUrls(this).preview_href;
});
defineShadowableGetter(CompactRowProto, 'thumbnail_href', function () {
  return computeFileUrls(this).thumbnail_href;
});
defineShadowableGetter(CompactRowProto, 'video_thumbnail_href', function () {
  return computeFileUrls(this).video_thumbnail_href;
});
defineShadowableGetter(CompactRowProto, 'size_display', function () {
  var val = this._csd !== null && this._csd !== undefined ? this._csd : formatCompactSize(this.sort_size);
  Object.defineProperty(this, 'size_display', {
    value: val,
    writable: true,
    enumerable: true,
    configurable: true,
  });
  return val;
});
defineShadowableGetter(CompactRowProto, 'date_display', function () {
  var val = this._cdd !== null && this._cdd !== undefined ? this._cdd : formatCompactDate(this.sort_date);
  Object.defineProperty(this, 'date_display', {
    value: val,
    writable: true,
    enumerable: true,
    configurable: true,
  });
  return val;
});
defineShadowableGetter(CompactRowProto, 'replicas', function () {
  return materializeReplicas(this);
});

var EMPTY_SYNC = Object.freeze({allowed: false, directions: Object.freeze([])});

function buildCompactRowFromFields(
  name,
  pathOverride,
  flags,
  typeIdx,
  iconIdx,
  statusIdx,
  sourceIdx,
  sizeDisplay,
  countDisplay,
  dateDisplay,
  sortNameOverride,
  sortSize,
  sortDate,
  rawLocal,
  thumbSrcIdx,
  syncDirsIdx,
  compIdx,
  metaSrcIdx,
  readSrcIdx,
  replicasSpec,
  meta,
  relPrefix,
  localPathPrefix,
) {
  var isDir = (flags & FLAG_IS_DIR) !== 0;
  var thumbnailable = (flags & FLAG_THUMBNAILABLE) !== 0;
  var videoThumbnailable = (flags & FLAG_VIDEO_THUMBNAILABLE) !== 0;
  var isMulti = (flags & FLAG_IS_MULTI_ROW) !== 0;
  var syncAllowed = (flags & FLAG_SYNC_ALLOWED) !== 0;
  var path = pathOverride !== null ? pathOverride : (relPrefix ? relPrefix + name : name);
  var localCopyPath = null;
  if (rawLocal !== null) {
    localCopyPath = rawLocal.charCodeAt(0) === 0 ? rawLocal.slice(1) : (localPathPrefix + rawLocal);
  }
  var thumbSrc = thumbSrcIdx === null ? null : meta.str_table[thumbSrcIdx];
  var syncDirs = meta.sync_dirs_table[syncDirsIdx];
  var row = Object.create(CompactRowProto);
  Object.defineProperties(row, {
    _cm: {value: meta, enumerable: false, configurable: true},
    _cf: {value: flags, enumerable: false, configurable: true},
    _cr: {value: replicasSpec, enumerable: false, configurable: true},
    _csd: {value: sizeDisplay, enumerable: false, configurable: true},
    _cdd: {value: dateDisplay, enumerable: false, configurable: true},
  });
  row.display_name = name;
  row.path = path;
  row.kind = isDir ? 'folder' : 'file';
  row.is_dir = isDir;
  row.type_label = meta.type_table[typeIdx];
  row.icon_name = meta.icon_table[iconIdx];
  row.thumbnailable = thumbnailable;
  row.thumbnail_source = thumbnailable ? thumbSrc : null;
  row.video_thumbnailable = videoThumbnailable;
  row.video_thumbnail_source = videoThumbnailable ? thumbSrc : null;
  row.status_label = meta.status_table[statusIdx];
  row.remote = (flags & FLAG_REMOTE) !== 0;
  row.local = (flags & FLAG_LOCAL) !== 0;
  row.source = isDir || sourceIdx === null ? null : meta.str_table[sourceIdx];
  if (sizeDisplay !== null && sizeDisplay !== undefined) row.size_display = sizeDisplay;
  row.count_display = countDisplay;
  if (dateDisplay !== null && dateDisplay !== undefined) row.date_display = dateDisplay;
  row.metadata_complete = (flags & FLAG_METADATA_COMPLETE) !== 0;
  row.sort_name = sortNameOverride !== null ? sortNameOverride : name.toLowerCase();
  row.sort_size = sortSize;
  row.sort_date = sortDate;
  row.local_copy_path = localCopyPath;
  row.sync = (!syncAllowed && syncDirs.length === 0) ? EMPTY_SYNC : {allowed: syncAllowed, directions: syncDirs};
  if ((flags & FLAG_AMBIGUOUS) !== 0) {
    row.ambiguous = true;
  }
  if (isMulti) {
    row.comparison = compIdx === null ? null : meta.comparison_table[compIdx];
    row.metadata_source = metaSrcIdx === null ? null : meta.str_table[metaSrcIdx];
    row.readable_in_active_view = (flags & FLAG_READABLE_IN_ACTIVE_VIEW) !== 0;
    row.read_source = readSrcIdx === null ? null : meta.str_table[readSrcIdx];
    row.type_conflict = (flags & FLAG_TYPE_CONFLICT) !== 0;
  }
  return row;
}

function buildCompactRow(tuple, meta, relPrefix, localPathPrefix) {
  return buildCompactRowFromFields(
    tuple[0], tuple[1], tuple[2], tuple[3], tuple[4],
    tuple[5], tuple[6], tuple[7], tuple[8], tuple[9],
    tuple[10], tuple[11], tuple[12], tuple[13], tuple[14],
    tuple[15], tuple[16], tuple[17], tuple[18], tuple[19],
    meta, relPrefix, localPathPrefix,
  );
}

export function materializeBrowseRow(row) {
  if (!row || typeof row !== 'object' || !row._cm) return row;
  var out = {
    id: row.id,
    display_name: row.display_name,
    path: row.path,
    kind: row.kind,
    is_dir: row.is_dir,
    type_label: row.type_label,
    icon_name: row.icon_name,
    icon_href: row.icon_href,
    thumbnailable: row.thumbnailable,
    thumbnail_source: row.thumbnail_source,
    thumbnail_href: row.thumbnail_href,
    video_thumbnailable: row.video_thumbnailable,
    video_thumbnail_source: row.video_thumbnail_source,
    video_thumbnail_href: row.video_thumbnail_href,
    media_kind: row.media_kind,
    status_label: row.status_label,
    status_class: row.status_class,
    remote: row.remote,
    local: row.local,
    source: row.source,
    size_display: row.size_display,
    count_display: row.count_display,
    date_display: row.date_display,
    metadata_complete: row.metadata_complete,
    sort_name: row.sort_name,
    sort_type: row.sort_type,
    sort_status: row.sort_status,
    sort_size: row.sort_size,
    sort_date: row.sort_date,
    local_copy_path: row.local_copy_path,
    preview_href: row.preview_href,
    original_file_href: row.original_file_href,
    download_href: row.download_href,
    folder_href: row.folder_href,
    sync: row.sync,
  };
  if (row.ambiguous) out.ambiguous = true;
  if ((row._cf & FLAG_IS_MULTI_ROW) !== 0) {
    out.replicas = row.replicas;
    out.comparison = row.comparison;
    out.metadata_source = row.metadata_source;
    out.readable_in_active_view = row.readable_in_active_view;
    out.read_source = row.read_source;
    out.type_conflict = row.type_conflict;
  }
  return out;
}

function colValue(col, index) {
  return Array.isArray(col) ? col[index] : col;
}

export function hydrateBrowseListingPayload(payload) {
  if (!payload || !payload.compact_meta) return payload;
  var meta = payload.compact_meta;
  var relPath = (payload.page && typeof payload.page.path === 'string') ? payload.page.path : '';
  var relPrefix = relPath ? relPath + '/' : '';
  var localPathPrefix = typeof meta.local_path_prefix === 'string' ? meta.local_path_prefix : '';

  if (payload.compact_schema === 1 && Array.isArray(payload.rows)) {
    var rawRows = payload.rows;
    var hydrated = new Array(rawRows.length);
    for (var i = 0; i < rawRows.length; i += 1) {
      hydrated[i] = buildCompactRow(rawRows[i], meta, relPrefix, localPathPrefix);
    }
    payload.rows = hydrated;
    return payload;
  }

  if (payload.compact_schema === 2 && Array.isArray(payload.compact_columns)) {
    var cols = payload.compact_columns;
    var count = Number(payload.row_count) || 0;
    var hydratedV2 = new Array(count);
    var prevDate = 0;
    var c0 = cols[0], c1 = cols[1], c2 = cols[2], c3 = cols[3], c4 = cols[4];
    var c5 = cols[5], c6 = cols[6], c7 = cols[7], c8 = cols[8], c9 = cols[9];
    var c10 = cols[10], c11 = cols[11], c12 = cols[12], c13 = cols[13], c14 = cols[14];
    var c15 = cols[15], c16 = cols[16], c17 = cols[17], c18 = cols[18], c19 = cols[19];
    for (var idx = 0; idx < count; idx += 1) {
      var rawDate = colValue(c12, idx);
      var sortDate = 0;
      if (rawDate !== null && rawDate !== undefined) {
        if (Array.isArray(rawDate)) {
          sortDate = Number(rawDate[0]) || 0;
        } else {
          prevDate += Number(rawDate) || 0;
          sortDate = prevDate;
        }
      }
      hydratedV2[idx] = buildCompactRowFromFields(
        colValue(c0, idx),
        colValue(c1, idx),
        colValue(c2, idx),
        colValue(c3, idx),
        colValue(c4, idx),
        colValue(c5, idx),
        colValue(c6, idx),
        colValue(c7, idx),
        colValue(c8, idx),
        colValue(c9, idx),
        colValue(c10, idx),
        colValue(c11, idx),
        sortDate,
        colValue(c13, idx),
        colValue(c14, idx),
        colValue(c15, idx),
        colValue(c16, idx),
        colValue(c17, idx),
        colValue(c18, idx),
        colValue(c19, idx),
        meta,
        relPrefix,
        localPathPrefix,
      );
    }
    payload.rows = hydratedV2;
    delete payload.compact_columns;
    return payload;
  }

  return payload;
}

export {REPLICA_KNOWN_KEYS};
