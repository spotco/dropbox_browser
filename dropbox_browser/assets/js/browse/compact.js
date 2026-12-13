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
  var rawReplicas = row._cr;
  if (!rawReplicas) return undefined;
  var meta = row._cm;
  var backendSpecs = meta.backends;
  var stateTable = meta.state_table;
  var rowIsDir = (row._cf & FLAG_IS_DIR) !== 0;
  var rowName = row.display_name;
  var out = {};
  for (var i = 0; i < rawReplicas.length; i += 1) {
    var spec = backendSpecs[i];
    var tup = rawReplicas[i];
    if (!spec || !tup) continue;
    var state = stateTable[tup[0]];
    var presentLike = state === 'present' || state === 'stale';
    var rep = {
      backend_id: spec.backend_id,
      label: spec.label,
      short_label: spec.short_label,
      state: state,
      is_dir: presentLike ? rowIsDir : null,
      exact_name: presentLike ? rowName : null,
      size: tup[1],
      mtime: tup[2],
      provider_id: null,
      hashes: {},
      equality_group: tup[3],
      complete: presentLike || state === 'missing',
      partial: false,
      error: null,
      reason: null,
      cached_at: presentLike ? (spec.cached_at !== undefined ? spec.cached_at : null) : null,
      file_count: null,
      recursive_size: null,
    };
    if (tup.length > 4 && tup[4] && typeof tup[4] === 'object') {
      var extra = tup[4];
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
defineShadowableGetter(CompactRowProto, 'replicas', function () {
  return materializeReplicas(this);
});

var EMPTY_SYNC = Object.freeze({allowed: false, directions: Object.freeze([])});

function buildCompactRow(tuple, meta, relPrefix, localPathPrefix) {
  var name = tuple[0];
  var pathOverride = tuple[1];
  var flags = tuple[2];
  var isDir = (flags & FLAG_IS_DIR) !== 0;
  var thumbnailable = (flags & FLAG_THUMBNAILABLE) !== 0;
  var videoThumbnailable = (flags & FLAG_VIDEO_THUMBNAILABLE) !== 0;
  var isMulti = (flags & FLAG_IS_MULTI_ROW) !== 0;
  var syncAllowed = (flags & FLAG_SYNC_ALLOWED) !== 0;
  var path = pathOverride !== null ? pathOverride : (relPrefix ? relPrefix + name : name);
  var rawLocal = tuple[13];
  var localCopyPath = null;
  if (rawLocal !== null) {
    localCopyPath = rawLocal.charCodeAt(0) === 0 ? rawLocal.slice(1) : (localPathPrefix + rawLocal);
  }
  var thumbSrc = tuple[14] === null ? null : meta.str_table[tuple[14]];
  var syncDirs = meta.sync_dirs_table[tuple[15]];
  var row = Object.create(CompactRowProto);
  Object.defineProperties(row, {
    _cm: {value: meta, enumerable: false, configurable: true},
    _cf: {value: flags, enumerable: false, configurable: true},
    _cr: {value: tuple[19], enumerable: false, configurable: true},
  });
  row.display_name = name;
  row.path = path;
  row.kind = isDir ? 'folder' : 'file';
  row.is_dir = isDir;
  row.type_label = meta.type_table[tuple[3]];
  row.icon_name = meta.icon_table[tuple[4]];
  row.thumbnailable = thumbnailable;
  row.thumbnail_source = thumbnailable ? thumbSrc : null;
  row.video_thumbnailable = videoThumbnailable;
  row.video_thumbnail_source = videoThumbnailable ? thumbSrc : null;
  row.status_label = meta.status_table[tuple[5]];
  row.remote = (flags & FLAG_REMOTE) !== 0;
  row.local = (flags & FLAG_LOCAL) !== 0;
  row.source = isDir || tuple[6] === null ? null : meta.str_table[tuple[6]];
  row.size_display = tuple[7];
  row.count_display = tuple[8];
  row.date_display = tuple[9];
  row.metadata_complete = (flags & FLAG_METADATA_COMPLETE) !== 0;
  row.sort_name = tuple[10] !== null ? tuple[10] : name.toLowerCase();
  row.sort_size = tuple[11];
  row.sort_date = tuple[12];
  row.local_copy_path = localCopyPath;
  row.sync = (!syncAllowed && syncDirs.length === 0) ? EMPTY_SYNC : {allowed: syncAllowed, directions: syncDirs};
  if ((flags & FLAG_AMBIGUOUS) !== 0) {
    row.ambiguous = true;
  }
  if (isMulti) {
    row.comparison = tuple[16] === null ? null : meta.comparison_table[tuple[16]];
    row.metadata_source = tuple[17] === null ? null : meta.str_table[tuple[17]];
    row.readable_in_active_view = (flags & FLAG_READABLE_IN_ACTIVE_VIEW) !== 0;
    row.read_source = tuple[18] === null ? null : meta.str_table[tuple[18]];
    row.type_conflict = (flags & FLAG_TYPE_CONFLICT) !== 0;
  }
  return row;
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

export function hydrateBrowseListingPayload(payload) {
  if (!payload || payload.compact_schema !== 1 || !payload.compact_meta || !Array.isArray(payload.rows)) {
    return payload;
  }
  var meta = payload.compact_meta;
  var relPath = (payload.page && typeof payload.page.path === 'string') ? payload.page.path : '';
  var relPrefix = relPath ? relPath + '/' : '';
  var localPathPrefix = typeof meta.local_path_prefix === 'string' ? meta.local_path_prefix : '';
  var rawRows = payload.rows;
  var hydrated = new Array(rawRows.length);
  for (var i = 0; i < rawRows.length; i += 1) {
    hydrated[i] = buildCompactRow(rawRows[i], meta, relPrefix, localPathPrefix);
  }
  payload.rows = hydrated;
  return payload;
}

export {REPLICA_KNOWN_KEYS};
