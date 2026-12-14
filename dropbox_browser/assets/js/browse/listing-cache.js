// Bounded in-tab LRU cache for ETag-validated browse listing payloads.
// Sends If-None-Match on revisits so unchanged large folders (e.g. Camera Uploads)
// return 304 Not Modified (0 wire bytes, 0 JSON.parse/hydration cost) on slow links.

export var DEFAULT_LISTING_CACHE_LIMIT = 4;

export function listingCacheKeyForRequest(normalized) {
  if (!normalized || typeof normalized !== 'object') return '';
  return [
    normalized.path || '',
    normalized.backend || '',
    normalized.activeOnly ? '1' : '0',
    normalized.sort || 'name',
    normalized.dir || 'asc',
  ].join('\x00');
}

export function createBrowseListingCache(options) {
  var limit = Math.max(1, Number(options && options.limit) || DEFAULT_LISTING_CACHE_LIMIT);
  var entries = new Map();

  return {
    get: function (key) {
      if (!key || !entries.has(key)) return null;
      var entry = entries.get(key);
      // Refresh LRU order.
      entries.delete(key);
      entries.set(key, entry);
      return entry;
    },
    set: function (key, etag, payload) {
      if (!key || !etag || !payload) return;
      if (entries.has(key)) entries.delete(key);
      entries.set(key, {etag: etag, payload: payload});
      while (entries.size > limit) {
        var oldestKey = entries.keys().next().value;
        entries.delete(oldestKey);
      }
    },
    invalidatePath: function (path) {
      var prefix = (path || '') + '\x00';
      entries.forEach(function (_val, key) {
        if (key.indexOf(prefix) === 0) entries.delete(key);
      });
    },
    clear: function () {
      entries.clear();
    },
    size: function () {
      return entries.size;
    },
  };
}
