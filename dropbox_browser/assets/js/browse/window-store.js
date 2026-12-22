// Bounded LRU page cache and window fetcher for server-side windowed folders (> 5,000 rows).
// Keeps at most `maxPages` pages (default 12 * 200 = 2,400 rows) in browser RAM
// even when scrolling through 100k-500k row folders on mobile Safari.

export var DEFAULT_WINDOW_PAGE_SIZE = 200;
export var DEFAULT_MAX_CACHED_PAGES = 12;
export var DEFAULT_WINDOW_OVERSCAN_ROWS = 40;
export var DEFAULT_MAX_CONCURRENT_PAGE_FETCHES = 2;

export function createPlaceholderBrowseRow(index) {
  var safeIndex = Math.max(0, Math.floor(Number(index) || 0));
  return {
    __placeholder: true,
    index: safeIndex,
    id: 'placeholder:' + String(safeIndex),
    path: '',
    display_name: 'Loading\u2026',
    kind: 'file',
    is_dir: false,
    type_label: '',
    status_label: '',
    size_display: '',
    date_display: '',
    sort_name: '',
    sort_date: 0,
    sort_size: 0,
  };
}

export function buildWindowQueryKey(state, filters) {
  var s = state || {};
  var f = filters || {};
  return [
    String(s.path || ''),
    String(s.backend || ''),
    s.activeOnly ? '1' : '0',
    String(s.sort || 'name'),
    String(s.dir || 'asc'),
    String(f.query || ''),
    String(f.kind || 'all'),
    String(f.status || 'all'),
    String(f.type || 'all'),
  ].join('\x00');
}

export function createBrowseWindowStore(options) {
  var opts = options || {};
  var pageSize = Math.max(1, Number(opts.pageSize) || DEFAULT_WINDOW_PAGE_SIZE);
  var maxPages = Math.max(2, Number(opts.maxPages) || DEFAULT_MAX_CACHED_PAGES);
  var overscanRows = Math.max(0, Number(opts.overscanRows != null ? opts.overscanRows : DEFAULT_WINDOW_OVERSCAN_ROWS));
  var maxConcurrent = Math.max(1, Number(opts.maxConcurrent) || DEFAULT_MAX_CONCURRENT_PAGE_FETCHES);

  var pages = new Map(); // pageIndex -> Array<Row> (Map iteration order = LRU order)
  var inflight = new Map(); // pageIndex -> {controller, promise}
  var failedPages = new Map(); // pageIndex -> {error, attempts}
  var totalCount = 0;
  var unfilteredTotalCount = 0;
  var revision = '';
  var queryKey = '';
  var generation = 0;

  function abortInflight() {
    generation += 1;
    inflight.forEach(function (entry) {
      if (entry && entry.controller && typeof entry.controller.abort === 'function') {
        try {
          entry.controller.abort();
        } catch (_err) {
          // Ignore abort errors on already-settled controllers.
        }
      }
    });
    inflight.clear();
  }

  function evictIfNeeded() {
    while (pages.size > maxPages) {
      var oldestKey = pages.keys().next().value;
      pages.delete(oldestKey);
    }
  }

  function putSlice(offset, rows) {
    if (!Array.isArray(rows) || rows.length === 0) return;
    var startOffset = Math.max(0, Math.floor(Number(offset) || 0));
    var idx = 0;
    while (idx < rows.length) {
      var absIndex = startOffset + idx;
      var pageIndex = Math.floor(absIndex / pageSize);
      var pageStart = pageIndex * pageSize;
      var slotStart = absIndex - pageStart;
      var take = Math.min(rows.length - idx, pageSize - slotStart);
      var existing = pages.get(pageIndex);
      if (existing) {
        pages.delete(pageIndex);
      } else {
        existing = new Array(pageSize);
      }
      for (var k = 0; k < take; k += 1) {
        existing[slotStart + k] = rows[idx + k];
      }
      pages.set(pageIndex, existing);
      idx += take;
    }
    evictIfNeeded();
  }

  function reset() {
    abortInflight();
    pages.clear();
    failedPages.clear();
    totalCount = 0;
    unfilteredTotalCount = 0;
    revision = '';
    queryKey = '';
  }

  function configureFromPayload(payload, nextQueryKey, cfgOptions) {
    var win = (payload && payload.window) || {};
    var nextLimit = Math.max(1, Number(win.limit) || pageSize);
    var nextTotal = Math.max(0, Number(win.total_count) || 0);
    var nextUnfiltered = Math.max(0, Number(win.unfiltered_total_count) || nextTotal);
    var nextRev = String(win.window_revision || '');
    var nextKey = String(nextQueryKey || '');
    var forceClear = !!(cfgOptions && cfgOptions.forceClear);
    var mustClear = (
      forceClear
      || nextKey !== queryKey
      || nextRev !== revision
      || nextLimit !== pageSize
    );
    if (mustClear) {
      abortInflight();
      pages.clear();
      failedPages.clear();
      pageSize = nextLimit;
      queryKey = nextKey;
      revision = nextRev;
    }
    totalCount = nextTotal;
    unfilteredTotalCount = nextUnfiltered;
    putSlice(win.offset || 0, Array.isArray(payload && payload.rows) ? payload.rows : []);
    return {cleared: mustClear, revision: revision, totalCount: totalCount};
  }

  function getRow(index) {
    var idx = Math.floor(Number(index));
    if (!isFinite(idx) || idx < 0 || idx >= totalCount) return null;
    var pageIndex = Math.floor(idx / pageSize);
    var page = pages.get(pageIndex);
    if (!page) return null;
    // Promote LRU on hit.
    pages.delete(pageIndex);
    pages.set(pageIndex, page);
    var row = page[idx - pageIndex * pageSize];
    return row || null;
  }

  function hasRow(index) {
    return getRow(index) !== null;
  }

  function findRowById(rowId) {
    if (!rowId) return null;
    var found = null;
    pages.forEach(function (page) {
      if (found || !Array.isArray(page)) return;
      for (var i = 0; i < page.length; i += 1) {
        var row = page[i];
        if (row && row.id === rowId) {
          found = row;
          return;
        }
      }
    });
    return found;
  }

  function findRowByPath(relPath) {
    if (!relPath) return null;
    var found = null;
    pages.forEach(function (page) {
      if (found || !Array.isArray(page)) return;
      for (var i = 0; i < page.length; i += 1) {
        var row = page[i];
        if (row && row.path === relPath) {
          found = row;
          return;
        }
      }
    });
    return found;
  }

  function patchRowByPath(relPath, patchFn) {
    if (!relPath || typeof patchFn !== 'function') return false;
    var row = findRowByPath(relPath);
    if (!row) return false;
    patchFn(row);
    return true;
  }

  function clearFailedPages() {
    failedPages.clear();
  }

  function getPageError(index) {
    var idx = Math.floor(Number(index));
    if (!isFinite(idx) || idx < 0) return null;
    var pageIndex = Math.floor(idx / pageSize);
    return failedPages.get(pageIndex) || null;
  }

  function getCachedRowsSnapshot() {
    var out = [];
    var sortedIndices = Array.from(pages.keys()).sort(function (a, b) { return a - b; });
    for (var p = 0; p < sortedIndices.length; p += 1) {
      var page = pages.get(sortedIndices[p]);
      if (!Array.isArray(page)) continue;
      for (var i = 0; i < page.length; i += 1) {
        if (page[i]) out.push(page[i]);
      }
    }
    return out;
  }

  function pageHasMissingSlot(pageIndex, rangeStart, rangeEnd) {
    var page = pages.get(pageIndex);
    if (!page) return true;
    var pageStart = pageIndex * pageSize;
    var checkFrom = Math.max(pageStart, rangeStart);
    var checkTo = Math.min(pageStart + pageSize, rangeEnd, totalCount);
    for (var i = checkFrom; i < checkTo; i += 1) {
      if (!page[i - pageStart]) return true;
    }
    return false;
  }

  function missingPagesForRange(startIndex, endIndex) {
    if (totalCount <= 0) return [];
    var safeStart = Math.max(0, Math.floor(Number(startIndex) || 0));
    var safeEnd = Math.min(totalCount, Math.max(safeStart, Math.ceil(Number(endIndex) || 0)));
    var fetchStart = Math.max(0, safeStart - overscanRows);
    var fetchEnd = Math.min(totalCount, safeEnd + overscanRows);
    if (fetchEnd <= fetchStart) return [];

    // Prioritize pages actually intersecting the visible viewport before overscan pages.
    var visibleFirst = Math.floor(safeStart / pageSize);
    var visibleLast = Math.floor(Math.max(safeStart, safeEnd - 1) / pageSize);
    var scanFirst = Math.floor(fetchStart / pageSize);
    var scanLast = Math.floor(Math.max(fetchStart, fetchEnd - 1) / pageSize);
    var ordered = [];
    var seen = {};
    var p;
    for (p = visibleFirst; p <= visibleLast; p += 1) {
      if (!seen[p] && !inflight.has(p) && pageHasMissingSlot(p, safeStart, safeEnd)) {
        seen[p] = true;
        ordered.push(p);
      }
    }
    for (p = scanFirst; p <= scanLast; p += 1) {
      if (!seen[p] && !inflight.has(p) && pageHasMissingSlot(p, fetchStart, fetchEnd)) {
        seen[p] = true;
        ordered.push(p);
      }
    }
    return ordered;
  }

  function ensureRange(startIndex, endIndex, fetchPageFn, onPageLoaded, onPageError) {
    if (typeof fetchPageFn !== 'function' || totalCount <= 0) return [];
    var missing = missingPagesForRange(startIndex, endIndex);
    if (missing.length === 0) return [];

    var started = [];
    var gen = generation;
    var expectedKey = queryKey;
    var availableSlots = Math.max(0, maxConcurrent - inflight.size);
    var toFetch = missing.slice(0, availableSlots);

    toFetch.forEach(function (pageIndex) {
      var offset = pageIndex * pageSize;
      var controller = typeof AbortController === 'function' ? new AbortController() : null;
      var rawPromise;
      try {
        rawPromise = Promise.resolve(fetchPageFn({
          offset: offset,
          limit: pageSize,
          pageIndex: pageIndex,
          signal: controller ? controller.signal : undefined,
        }));
      } catch (syncErr) {
        rawPromise = Promise.reject(syncErr);
      }
      var promise = rawPromise
        .then(function (payload) {
          inflight.delete(pageIndex);
          if (gen !== generation || expectedKey !== queryKey) return null;
          if (!payload || payload.windowed !== true || !payload.window) return null;
          var win = payload.window;
          var nextRev = String(win.window_revision || '');
          var nextTotal = Math.max(0, Number(win.total_count) || 0);
          var nextUnfiltered = Math.max(0, Number(win.unfiltered_total_count) || nextTotal);
          var revisionChanged = !!(revision && nextRev && nextRev !== revision);
          if (revisionChanged) {
            // Underlying folder mutated; discard stale pages and keep only this fresh page.
            abortInflight();
            pages.clear();
            failedPages.clear();
            revision = nextRev;
          } else if (nextRev) {
            revision = nextRev;
          }
          failedPages.delete(pageIndex);
          totalCount = nextTotal;
          unfilteredTotalCount = nextUnfiltered;
          putSlice(win.offset != null ? win.offset : offset, Array.isArray(payload.rows) ? payload.rows : []);
          var result = {
            pageIndex: pageIndex,
            offset: win.offset != null ? win.offset : offset,
            revisionChanged: revisionChanged,
            payload: payload,
          };
          if (typeof onPageLoaded === 'function') onPageLoaded(result);
          return result;
        })
        .catch(function (err) {
          inflight.delete(pageIndex);
          if (err && err.name === 'AbortError') return null;
          if (gen !== generation) return null;
          var prevFail = failedPages.get(pageIndex);
          var attempts = prevFail ? (prevFail.attempts + 1) : 1;
          failedPages.set(pageIndex, {error: err, attempts: attempts});
          if (typeof onPageError === 'function') onPageError(err, pageIndex, attempts);
          return null;
        });

      inflight.set(pageIndex, {controller: controller, promise: promise});
      started.push(promise);
    });
    return started;
  }

  function getStats() {
    var cachedRows = 0;
    pages.forEach(function (page) {
      if (!Array.isArray(page)) return;
      for (var i = 0; i < page.length; i += 1) {
        if (page[i]) cachedRows += 1;
      }
    });
    return {
      pageSize: pageSize,
      maxPages: maxPages,
      cachedPages: pages.size,
      cachedRows: cachedRows,
      inflightCount: inflight.size,
      totalCount: totalCount,
      unfilteredTotalCount: unfilteredTotalCount,
      revision: revision,
      queryKey: queryKey,
    };
  }

  return {
    reset: reset,
    abortInflight: abortInflight,
    configureFromPayload: configureFromPayload,
    getRow: getRow,
    hasRow: hasRow,
    findRowById: findRowById,
    findRowByPath: findRowByPath,
    getCachedRowsSnapshot: getCachedRowsSnapshot,
    missingPagesForRange: missingPagesForRange,
    ensureRange: ensureRange,
    getStats: getStats,
    patchRowByPath: patchRowByPath,
    clearFailedPages: clearFailedPages,
    getPageError: getPageError,
  };
}
