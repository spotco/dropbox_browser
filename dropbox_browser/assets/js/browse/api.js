import {normalizeBrowseFilters} from './search.js';

export function canonicalSegmentToLogical(segment) {
  var encoded = String(segment || '');
  var out = '';
  var index;
  for (index = 0; index < encoded.length; index += 1) {
    if (encoded.charAt(index) === '%' && index + 2 < encoded.length) {
      var token = encoded.slice(index + 1, index + 3);
      if (token === '25') { out += '%'; index += 2; continue; }
      if (token === '2F') { out += '/'; index += 2; continue; }
      if (token === '5C') { out += '\\'; index += 2; continue; }
    }
    out += encoded.charAt(index);
  }
  return out;
}

export function logicalBasename(canonicalPath) {
  var encoded = String(canonicalPath || '');
  var slash = encoded.lastIndexOf('/');
  return canonicalSegmentToLogical(slash >= 0 ? encoded.slice(slash + 1) : encoded);
}

function appendStateParams(params, state, includeSort, options) {
  if (state.path) params.set('path', state.path);
  if (state.reveal) params.set('reveal', state.reveal);
  if (includeSort) {
    if (state.sort && state.sort !== 'name') params.set('sort', state.sort);
    if (state.dir && state.dir !== 'asc') params.set('dir', state.dir);
  }
  var defaultBackend = options && typeof options.defaultBackend === 'string' ? options.defaultBackend : '';
  var includeDefaultBackend = !!(options && options.includeDefaultBackend);
  if (state.backend && (includeDefaultBackend || !defaultBackend || state.backend !== defaultBackend)) {
    params.set('backend', state.backend);
  }
  if (state.activeOnly) params.set('active_only', '1');
  if (state.refresh) params.set('refresh', '1');
  params.set('path_schema', '2');
  return params;
}

function appendFilterParams(params, filters) {
  var normalized = normalizeBrowseFilters(filters);
  if (normalized.query) params.set('q', normalized.query);
  if (normalized.kind !== 'all') params.set('kind', normalized.kind);
  if (normalized.status !== 'all') params.set('status', normalized.status);
  if (normalized.type !== 'all') params.set('type', normalized.type);
  return params;
}

var CANONICAL_ESCAPE_HEX = { '25': true, '2F': true, '5C': true };

function rejectBadPathScalars(text) {
  var index;
  var code;
  var next;
  for (index = 0; index < text.length; index += 1) {
    code = text.charCodeAt(index);
    if (code === 0 || code === 0x7F) {
      throw new Error('Invalid canonical path.');
    }
    if (code >= 0xD800 && code <= 0xDBFF) {
      next = text.charCodeAt(index + 1);
      if (!(next >= 0xDC00 && next <= 0xDFFF)) {
        throw new Error('Invalid canonical path.');
      }
      index += 1;
      continue;
    }
    if (code >= 0xDC00 && code <= 0xDFFF) {
      throw new Error('Invalid canonical path.');
    }
  }
}

function isDrivePrefix(segment) {
  return segment.length === 2
    && segment.charAt(1) === ':'
    && /[A-Za-z]/.test(segment.charAt(0));
}

function encodeCanonicalSegment(logical) {
  if (logical === '' || logical === '.' || logical === '..') {
    throw new Error('Invalid canonical path.');
  }
  rejectBadPathScalars(logical);
  return logical.replace(/%/g, '%25').replace(/\//g, '%2F').replace(/\\/g, '%5C');
}

function decodeCanonicalSegment(encoded) {
  if (encoded === '' || encoded === '.' || encoded === '..') {
    throw new Error('Invalid canonical path.');
  }
  rejectBadPathScalars(encoded);
  var decoded = '';
  var index = 0;
  while (index < encoded.length) {
    if (encoded.charAt(index) !== '%') {
      decoded += encoded.charAt(index);
      index += 1;
      continue;
    }
    var token = encoded.slice(index + 1, index + 3);
    if (!CANONICAL_ESCAPE_HEX[token]) {
      throw new Error('Invalid canonical path.');
    }
    decoded += token === '25' ? '%' : token === '2F' ? '/' : '\\';
    index += 3;
  }
  if (decoded === '' || decoded === '.' || decoded === '..') {
    throw new Error('Invalid canonical path.');
  }
  rejectBadPathScalars(decoded);
  if (encodeCanonicalSegment(decoded) !== encoded) {
    throw new Error('Invalid canonical path.');
  }
  return decoded;
}

function canonicalizeHttpEscapes(value) {
  if (value.indexOf('\\') >= 0) {
    throw new Error('Invalid canonical path.');
  }
  var rewritten = '';
  var index = 0;
  while (index < value.length) {
    if (value.charAt(index) !== '%') {
      rewritten += value.charAt(index);
      index += 1;
      continue;
    }
    var token = value.slice(index + 1, index + 3);
    if (!/^[0-9A-Fa-f]{2}$/.test(token) || !CANONICAL_ESCAPE_HEX[token.toUpperCase()]) {
      throw new Error('Invalid canonical path.');
    }
    rewritten += '%' + token.toUpperCase();
    index += 3;
  }
  return rewritten;
}

export function normalizeBrowsePath(rawPath) {
  if (!rawPath) return '';
  var canonical = canonicalizeHttpEscapes(String(rawPath));
  if (
    canonical.charAt(0) === '/'
    || canonical.charAt(canonical.length - 1) === '/'
    || canonical.indexOf('//') >= 0
  ) {
    throw new Error('Invalid canonical path.');
  }
  var logical = canonical.split('/').map(decodeCanonicalSegment);
  if (logical.length && isDrivePrefix(logical[0])) {
    throw new Error('Invalid canonical path.');
  }
  return canonical;
}

export function normalizeSortKey(sortKey) {
  return ['name', 'type', 'status', 'size', 'date'].indexOf(sortKey) >= 0 ? sortKey : 'name';
}

export function normalizeSortDirection(direction) {
  return direction === 'desc' ? 'desc' : 'asc';
}

export function normalizeBrowseState(state) {
  var input = state || {};
  var rawBackend = typeof input.backend === 'string' ? input.backend.trim() : '';
  return {
    path: normalizeBrowsePath(input.path || ''),
    reveal: normalizeBrowsePath(input.reveal || ''),
    sort: normalizeSortKey(input.sort || 'name'),
    dir: normalizeSortDirection(input.dir || 'asc'),
    backend: rawBackend,
    activeOnly: input.activeOnly === true || input.active_only === true || input.active_only === '1',
    refresh: input.refresh === true || input.refresh === '1',
    filters: normalizeBrowseFilters(input.filters || {
      query: input.q || '',
      kind: input.kind || 'all',
      status: input.status || 'all',
      type: input.type || 'all',
    }),
  };
}

export function createBrowseClientId() {
  if (typeof crypto !== 'undefined' && crypto && typeof crypto.randomUUID === 'function') {
    return 'tab-' + crypto.randomUUID();
  }
  return 'tab-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
}

export function buildBrowseListingEndpoint(state, options) {
  var normalized = normalizeBrowseState(state);
  var defaultBackend = (state && typeof state.defaultBackend === 'string')
    ? state.defaultBackend
    : (options && typeof options.defaultBackend === 'string' ? options.defaultBackend : '');
  var params = appendStateParams(new URLSearchParams(), normalized, true, {
    defaultBackend: defaultBackend,
    includeDefaultBackend: false,
  });
  if (options && options.includeFilters) {
    appendFilterParams(params, options.filters || normalized.filters);
  }
  if (options && typeof options.offset === 'number' && isFinite(options.offset)) {
    params.set('offset', String(Math.max(0, Math.floor(options.offset))));
  }
  if (options && typeof options.limit === 'number' && isFinite(options.limit)) {
    params.set('limit', String(Math.max(1, Math.floor(options.limit))));
  }
  if (options && options.clientId) params.set('client_id', String(options.clientId));
  if (options && typeof options.navSeq === 'number' && isFinite(options.navSeq)) {
    params.set('nav_seq', String(Math.max(0, Math.floor(options.navSeq))));
  }
  var query = params.toString();
  return '/browse/endpoints/listing' + (query ? '?' + query : '');
}

var BROWSE_OWNED_QUERY_KEYS = {
  path: true,
  reveal: true,
  sort: true,
  dir: true,
  backend: true,
  active_only: true,
  refresh: true,
  q: true,
  kind: true,
  status: true,
  type: true,
  path_schema: true,
};

function appendUnmanagedQueryParams(params, currentSearch) {
  var current = new URLSearchParams(String(currentSearch || '').replace(/^\?/, ''));
  current.forEach(function (value, key) {
    if (BROWSE_OWNED_QUERY_KEYS[key] || params.has(key)) return;
    params.append(key, value);
  });
  return params;
}

export function buildBrowsePageHref(state, currentSearch) {
  var normalized = normalizeBrowseState(state);
  var defaultBackend = state && typeof state.defaultBackend === 'string' ? state.defaultBackend : '';
  var params = appendStateParams(new URLSearchParams(), normalized, false, {
    defaultBackend: defaultBackend,
    includeDefaultBackend: false,
  });
  appendFilterParams(params, normalized.filters);
  appendUnmanagedQueryParams(params, currentSearch);
  return '/?' + params.toString();
}
