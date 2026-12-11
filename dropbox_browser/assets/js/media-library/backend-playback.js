/**
 * Shared Phase 5A backend-aware media URL, HEAD preflight pinning, and
 * bounded unavailable-track traversal helpers.
 */

export var MAX_UNAVAILABLE_SKIP_ATTEMPTS = 25;

export function activeBrowseBackendId(doc) {
  var targetDoc = doc || (typeof document !== 'undefined' ? document : null);
  if (!targetDoc || !targetDoc.body || !targetDoc.body.dataset) return '';
  return String(targetDoc.body.dataset.activeBackend || '').trim();
}

export function activeBrowseOnlyFlag(doc) {
  var targetDoc = doc || (typeof document !== 'undefined' ? document : null);
  if (!targetDoc || !targetDoc.body || !targetDoc.body.dataset) return false;
  return targetDoc.body.dataset.activeOnly === '1';
}

export function buildMediaFileUrl(options) {
  var opts = options || {};
  var path = String(opts.path || '');
  var backend = String(opts.backend || '').trim();
  var pinnedBackend = String(opts.pinnedBackend || '').trim();
  var pinnedVersion = String(opts.pinnedVersion || '').trim();
  var legacySource = String(opts.legacySource || '').trim();
  var params = new URLSearchParams();
  params.set('path', path);
  if (pinnedBackend) {
    if (backend) params.set('backend', backend);
    params.set('pinned_backend', pinnedBackend);
    if (pinnedVersion) params.set('pinned_version', pinnedVersion);
    params.set('strict', '1');
  } else if (backend) {
    params.set('backend', backend);
    if (opts.strict) params.set('strict', '1');
  } else {
    params.set('source', legacySource || 'remote');
  }
  params.set('path_schema', '2');
  return '/file?' + params.toString();
}

export function classifyMediaHttpStatus(status) {
  var code = Number(status) || 0;
  if (code === 200 || code === 206) return 'ok';
  if (code === 404 || code === 403 || code === 409 || code === 400 || code === 410) {
    return 'unavailable';
  }
  return 'transient';
}

export async function resolveMediaPinViaHead(fetchImpl, options) {
  var opts = options || {};
  var path = String(opts.path || '');
  var backend = String(opts.backend || '').trim();
  var url = buildMediaFileUrl({path: path, backend: backend});
  var fetchFn = fetchImpl || (typeof fetch === 'function' ? fetch : null);
  if (typeof fetchFn !== 'function') {
    return {
      ok: true,
      status: 200,
      kind: 'ok',
      pin: {
        path: path,
        requestedBackend: backend,
        pinnedBackend: backend,
        pinnedVersion: '',
        fallbackUsed: false,
        url: url,
      },
    };
  }
  var response;
  try {
    response = await fetchFn(url, {
      method: 'HEAD',
      signal: opts.signal,
    });
  } catch (error) {
    if (error && error.name === 'AbortError') {
      return {ok: false, aborted: true, status: 0, kind: 'aborted', error: error};
    }
    return {ok: false, aborted: false, status: 0, kind: 'transient', error: error};
  }
  var status = response ? Number(response.status) || 0 : 0;
  var kind = classifyMediaHttpStatus(status);
  if (kind !== 'ok') {
    return {ok: false, aborted: false, status: status, kind: kind};
  }
  var headers = response && response.headers && typeof response.headers.get === 'function'
    ? response.headers
    : null;
  var resolvedBackend = headers ? String(headers.get('X-Resolved-Backend') || '').trim() : '';
  var requestedBackend = headers ? String(headers.get('X-Requested-Backend') || backend).trim() : backend;
  var sourceVersion = headers ? String(headers.get('X-Source-Version') || '').trim() : '';
  var contentIdentity = headers ? String(headers.get('X-Content-Identity') || '').trim() : '';
  var fallbackUsed = headers ? headers.get('X-Source-Fallback') === '1' : false;
  if (backend && (!resolvedBackend || !sourceVersion)) {
    return {
      ok: false,
      aborted: false,
      status: status,
      kind: 'unavailable',
      reason: 'missing_identity_headers',
    };
  }
  var pinnedUrl = resolvedBackend
    ? buildMediaFileUrl({
      path: path,
      backend: requestedBackend || backend || resolvedBackend,
      pinnedBackend: resolvedBackend,
      pinnedVersion: sourceVersion,
      strict: true,
    })
    : url;
  return {
    ok: true,
    aborted: false,
    status: status,
    kind: 'ok',
    pin: {
      path: path,
      requestedBackend: requestedBackend || backend || resolvedBackend,
      pinnedBackend: resolvedBackend || backend,
      pinnedVersion: sourceVersion,
      contentIdentity: contentIdentity,
      fallbackUsed: fallbackUsed,
      url: pinnedUrl,
    },
  };
}

export async function verifyPinnedMediaViaHead(fetchImpl, pin, options) {
  var opts = options || {};
  var fetchFn = fetchImpl || (typeof fetch === 'function' ? fetch : null);
  if (!pin || !pin.url || typeof fetchFn !== 'function') {
    return {ok: false, aborted: false, status: 0, kind: 'transient'};
  }
  var response;
  try {
    response = await fetchFn(pin.url, {
      method: 'HEAD',
      signal: opts.signal,
    });
  } catch (error) {
    if (error && error.name === 'AbortError') {
      return {ok: false, aborted: true, status: 0, kind: 'aborted', error: error};
    }
    return {ok: false, aborted: false, status: 0, kind: 'transient', error: error};
  }
  var status = response ? Number(response.status) || 0 : 0;
  if (status === 409) {
    return {ok: false, aborted: false, status: 409, kind: 'drift'};
  }
  var kind = classifyMediaHttpStatus(status);
  if (kind !== 'ok') {
    return {ok: false, aborted: false, status: status, kind: kind};
  }
  var headers = response && response.headers && typeof response.headers.get === 'function'
    ? response.headers
    : null;
  var resolvedBackend = headers ? String(headers.get('X-Resolved-Backend') || '').trim() : '';
  var sourceVersion = headers ? String(headers.get('X-Source-Version') || '').trim() : '';
  if (
    !resolvedBackend ||
    !sourceVersion ||
    (pin.pinnedBackend && resolvedBackend !== pin.pinnedBackend) ||
    (pin.pinnedVersion && sourceVersion !== pin.pinnedVersion)
  ) {
    return {ok: false, aborted: false, status: 409, kind: 'drift', reason: 'identity_mismatch'};
  }
  return {ok: true, aborted: false, status: status, kind: 'ok'};
}

export function createBoundedSkipState(playlistLength, maxAttempts) {
  var total = Math.max(0, Number(playlistLength) || 0);
  var cap = Math.min(total, Math.max(1, Number(maxAttempts) || MAX_UNAVAILABLE_SKIP_ATTEMPTS));
  var visited = new Set();
  return {
    cap: cap,
    canTry: function (index) {
      if (!Number.isInteger(index) || index < 0 || index >= total) return false;
      if (visited.has(index)) return false;
      return visited.size < cap;
    },
    markTried: function (index) {
      visited.add(index);
    },
    triedCount: function () {
      return visited.size;
    },
  };
}
