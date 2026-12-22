export var DEFAULT_VIRTUAL_ROW_HEIGHT = 33;
export var DEFAULT_VIRTUAL_OVERSCAN = 6;
export var DEFAULT_VIRTUAL_THRESHOLD = 10;
// Chromium/WebKit clamp single <td> spacer heights around ~1,000,000px.
// Compress virtual scroll height above 500,000px so 50k-500k row folders
// stay 100% scrollable from first row to last row on desktop and mobile Safari.
export var MAX_VIRTUAL_SPACER_HEIGHT = 500000;

export function insertBeforeChild(parent, node, reference) {
  if (!parent || !node) return node;
  if (reference && reference.parentNode === parent && typeof parent.insertBefore === 'function') {
    parent.insertBefore(node, reference);
    return node;
  }
  if (typeof parent.appendChild === 'function') parent.appendChild(node);
  return node;
}

export function shouldVirtualizeRows(rowCount, options) {
  var threshold = options && options.threshold ? options.threshold : DEFAULT_VIRTUAL_THRESHOLD;
  return rowCount >= threshold && typeof window !== 'undefined' && typeof document !== 'undefined';
}

export function compressedScrollMapping(options) {
  var rowCount = Math.max(0, Number(options && options.rowCount) || 0);
  var rowHeight = Math.max(1, Number(options && options.rowHeight) || DEFAULT_VIRTUAL_ROW_HEIGHT);
  var scrollTop = Math.max(0, Number(options && options.scrollTop) || 0);
  var viewportHeight = Math.max(rowHeight, Number(options && options.viewportHeight) || rowHeight);
  var rawTotalHeight = rowCount * rowHeight;
  if (rowCount === 0) {
    return {
      compressed: false,
      progress: 0,
      clampedScrollTop: 0,
      logicalScrollTop: 0,
      firstVisible: -1,
    };
  }
  if (rawTotalHeight <= MAX_VIRTUAL_SPACER_HEIGHT) {
    var maxNativeScroll = Math.max(0, rawTotalHeight - viewportHeight);
    var clampedNative = maxNativeScroll > 0 ? Math.min(maxNativeScroll, scrollTop) : 0;
    var nativeProgress = maxNativeScroll > 0 ? (clampedNative / maxNativeScroll) : 0;
    return {
      compressed: false,
      progress: nativeProgress,
      clampedScrollTop: clampedNative,
      logicalScrollTop: clampedNative,
      firstVisible: Math.min(rowCount - 1, Math.max(0, Math.floor(clampedNative / rowHeight))),
    };
  }
  var maxDomScroll = Math.max(1, MAX_VIRTUAL_SPACER_HEIGHT - viewportHeight);
  var maxLogicalScroll = Math.max(1, rawTotalHeight - viewportHeight);
  var clampedDom = Math.min(maxDomScroll, scrollTop);
  var progress = clampedDom / maxDomScroll;
  var logicalScrollTop = progress * maxLogicalScroll;
  var firstVisible = progress >= 0.999999
    ? (rowCount - 1)
    : Math.min(rowCount - 1, Math.max(0, Math.floor(logicalScrollTop / rowHeight)));
  return {
    compressed: true,
    progress: progress,
    clampedScrollTop: clampedDom,
    logicalScrollTop: logicalScrollTop,
    firstVisible: firstVisible,
  };
}

export function computeVirtualWindow(options) {
  var rowCount = Math.max(0, Number(options && options.rowCount) || 0);
  var rowHeight = Math.max(1, Number(options && options.rowHeight) || DEFAULT_VIRTUAL_ROW_HEIGHT);
  var scrollTop = Math.max(0, Number(options && options.scrollTop) || 0);
  var viewportHeight = Math.max(rowHeight, Number(options && options.viewportHeight) || rowHeight);
  var overscan = Math.max(0, Number(options && options.overscan) || DEFAULT_VIRTUAL_OVERSCAN);
  var atBottom = Boolean(options && options.atBottom);
  if (rowCount === 0) {
    return {
      startIndex: 0,
      endIndex: 0,
      topSpacerHeight: 0,
      bottomSpacerHeight: 0,
      totalHeight: 0,
    };
  }

  var rawTotalHeight = rowCount * rowHeight;
  var visibleRowCount = Math.max(1, Math.ceil(viewportHeight / rowHeight));
  if (rawTotalHeight <= MAX_VIRTUAL_SPACER_HEIGHT) {
    var startIndex = Math.max(0, Math.floor(scrollTop / rowHeight) - overscan);
    var endIndex = Math.min(rowCount, startIndex + visibleRowCount + overscan * 2);
    if (atBottom) {
      endIndex = rowCount;
      startIndex = Math.max(0, rowCount - (visibleRowCount + overscan * 2));
    }
    var topSpacerHeight = startIndex * rowHeight;
    var bottomSpacerHeight = Math.max(0, (rowCount - endIndex) * rowHeight);
    return {
      startIndex: startIndex,
      endIndex: endIndex,
      topSpacerHeight: topSpacerHeight,
      bottomSpacerHeight: bottomSpacerHeight,
      totalHeight: rawTotalHeight,
    };
  }

  var effectiveScrollTop = atBottom ? MAX_VIRTUAL_SPACER_HEIGHT : scrollTop;
  var mapped = compressedScrollMapping({
    rowCount: rowCount,
    rowHeight: rowHeight,
    scrollTop: effectiveScrollTop,
    viewportHeight: viewportHeight,
  });
  var firstVisible = atBottom ? (rowCount - 1) : mapped.firstVisible;
  var cStartIndex = Math.max(0, firstVisible - overscan);
  var cEndIndex = Math.min(rowCount, cStartIndex + visibleRowCount + overscan * 2);
  if (atBottom || cEndIndex === rowCount) {
    cEndIndex = rowCount;
    cStartIndex = Math.max(0, rowCount - (visibleRowCount + overscan * 2));
  }
  var renderedHeight = (cEndIndex - cStartIndex) * rowHeight;
  var maxTopSpacer = Math.max(0, MAX_VIRTUAL_SPACER_HEIGHT - renderedHeight);
  var overscanAbovePx = (firstVisible - cStartIndex) * rowHeight;
  var subRowOffsetPx = mapped.logicalScrollTop - firstVisible * rowHeight;
  var cTopSpacerHeight = (atBottom || (cEndIndex === rowCount && mapped.progress >= 0.999999))
    ? maxTopSpacer
    : Math.max(0, Math.min(maxTopSpacer, Math.round(mapped.clampedScrollTop - overscanAbovePx - subRowOffsetPx)));
  var cBottomSpacerHeight = Math.max(0, MAX_VIRTUAL_SPACER_HEIGHT - cTopSpacerHeight - renderedHeight);
  return {
    startIndex: cStartIndex,
    endIndex: cEndIndex,
    topSpacerHeight: cTopSpacerHeight,
    bottomSpacerHeight: cBottomSpacerHeight,
    totalHeight: MAX_VIRTUAL_SPACER_HEIGHT,
  };
}

export function rowIndexForScrollPosition(options) {
  var rowCount = Math.max(0, Number(options && options.rowCount) || 0);
  if (rowCount === 0) return -1;
  var rowHeight = Math.max(1, Number(options && options.rowHeight) || DEFAULT_VIRTUAL_ROW_HEIGHT);
  var scrollTop = Math.max(0, Number(options && options.scrollTop) || 0);
  var viewportHeight = Math.max(rowHeight, Number(options && options.viewportHeight) || rowHeight);
  var rawTotalHeight = rowCount * rowHeight;
  if (rawTotalHeight > MAX_VIRTUAL_SPACER_HEIGHT) {
    return compressedScrollMapping({
      rowCount: rowCount,
      rowHeight: rowHeight,
      scrollTop: scrollTop,
      viewportHeight: viewportHeight,
    }).firstVisible;
  }
  var scrollableHeight = Math.max(0, rawTotalHeight - viewportHeight);
  if (scrollableHeight <= 0) return 0;
  var progress = Math.min(1, scrollTop / scrollableHeight);
  return Math.min(rowCount - 1, Math.max(0, Math.round(progress * (rowCount - 1))));
}

export function scrollOffsetForVirtualRow(options) {
  var rowCount = Math.max(0, Number(options && options.rowCount) || 0);
  var rowIndex = Math.max(0, Math.floor(Number(options && options.rowIndex) || 0));
  var rowHeight = Math.max(1, Number(options && options.rowHeight) || DEFAULT_VIRTUAL_ROW_HEIGHT);
  var viewportHeight = Math.max(rowHeight, Number(options && options.viewportHeight) || rowHeight);
  var rawTotalHeight = rowCount * rowHeight;
  if (rowCount <= 1) return 0;
  if (rawTotalHeight <= MAX_VIRTUAL_SPACER_HEIGHT) {
    return Math.max(0, rowIndex * rowHeight - Math.max(0, (viewportHeight - rowHeight) / 2));
  }
  var maxDomScroll = Math.max(0, MAX_VIRTUAL_SPACER_HEIGHT - viewportHeight);
  var maxLogicalScroll = Math.max(1, rawTotalHeight - viewportHeight);
  var desiredLogical = Math.max(0, Math.min(maxLogicalScroll, rowIndex * rowHeight - Math.max(0, (viewportHeight - rowHeight) / 2)));
  return Math.round((desiredLogical / maxLogicalScroll) * maxDomScroll);
}

export function readTableViewport(tbody, rowHeight, viewportHeight) {
  if (!tbody || typeof window === 'undefined') {
    return {
      scrollTop: 0,
      viewportHeight: viewportHeight || rowHeight || DEFAULT_VIRTUAL_ROW_HEIGHT,
      atBottom: false,
    };
  }
  var rect = tbody.getBoundingClientRect();
  var scrollParent = tbody.closest ? tbody.closest('main') : null;
  var scrollOffset = window.scrollY;
  var tableTop = rect.top + window.scrollY;
  var resolvedViewportHeight = viewportHeight || window.innerHeight || rowHeight || DEFAULT_VIRTUAL_ROW_HEIGHT;
  var atBottom = false;
  if (scrollParent && scrollParent.scrollHeight > scrollParent.clientHeight) {
    var parentRect = scrollParent.getBoundingClientRect();
    scrollOffset = scrollParent.scrollTop;
    tableTop = rect.top - parentRect.top + scrollParent.scrollTop;
    resolvedViewportHeight = viewportHeight || scrollParent.clientHeight || rowHeight || DEFAULT_VIRTUAL_ROW_HEIGHT;
    atBottom = scrollParent.scrollTop > 0 && scrollParent.scrollTop >= (scrollParent.scrollHeight - scrollParent.clientHeight - 2);
  } else if (typeof document !== 'undefined' && document.documentElement) {
    var docScrollHeight = document.documentElement.scrollHeight || 0;
    var winHeight = window.innerHeight || 0;
    if (docScrollHeight > winHeight) {
      atBottom = window.scrollY > 0 && window.scrollY >= (docScrollHeight - winHeight - 2);
    }
  }
  var scrollTop = Math.max(0, scrollOffset - tableTop);
  return {
    scrollTop: scrollTop,
    viewportHeight: resolvedViewportHeight,
    atBottom: atBottom,
  };
}

/*
 * Shared bounded row pool for virtualized list consumers.
 *
 * The recycler deliberately knows nothing about row markup. Consumers provide
 * a row factory, a binder, and an optional mount/render hook. This keeps the
 * window math, pool lifetime, and animation-frame scheduling identical for
 * media playlists and the file-browser table while preserving their distinct
 * DOM contracts.
 */
export function createVirtualRowRecycler(options) {
  var settings = options || {};
  var viewport = settings.viewport || null;
  var rowCount = Math.max(0, Number(settings.rowCount) || 0);
  var getItem = typeof settings.getItem === 'function' ? settings.getItem : function () { return null; };
  var rowHeight = Math.max(1, Number(settings.rowHeight) || DEFAULT_VIRTUAL_ROW_HEIGHT);
  var overscan = Math.max(0, Number(settings.overscan) || DEFAULT_VIRTUAL_OVERSCAN);
  var threshold = Math.max(1, Number(settings.threshold) || DEFAULT_VIRTUAL_THRESHOLD);
  var pool = [];
  var windowKey = '';
  var lastWindow = null;
  var activeStart = -1;
  var activeEnd = -1;
  var dataVersion = 0;
  var activeDataVersion = -1;
  var domOrderDirty = false;
  var renderFrame = null;
  var destroyed = false;
  var rowHeightMeasured = false;

  function readViewport() {
    var value;
    if (typeof settings.getViewport === 'function') {
      value = settings.getViewport() || {};
    } else {
      value = {
        scrollTop: viewport && Number(viewport.scrollTop) || 0,
        viewportHeight: viewport && Number(viewport.clientHeight) || rowHeight
      };
    }
    return {
      scrollTop: Math.max(0, Number(value.scrollTop) || 0),
      viewportHeight: Math.max(rowHeight, Number(value.viewportHeight) || rowHeight),
      atBottom: Boolean(value.atBottom)
    };
  }

  function currentWindow() {
    var visible = readViewport();
    return computeVirtualWindow({
      rowCount: rowCount,
      rowHeight: rowHeight,
      scrollTop: visible.scrollTop,
      viewportHeight: visible.viewportHeight,
      overscan: overscan,
      atBottom: visible.atBottom
    });
  }

  function poolSizeFor(windowState) {
    return Math.max(0, windowState.endIndex - windowState.startIndex);
  }

  function ensurePool(size) {
    var row;
    while (pool.length < size) {
      if (typeof settings.createRow !== 'function') break;
      row = settings.createRow(pool.length);
      if (!row) break;
      pool.push(row);
      if (typeof settings.mountRow === 'function') settings.mountRow(row, pool.length - 1);
    }
  }

  function hideRow(row, hidden) {
    if (!row) return;
    if (typeof settings.hideRow === 'function') {
      settings.hideRow(row, hidden);
      return;
    }
    row.hidden = !!hidden;
  }

  function render(force) {
    var windowState;
    var nextWindowKey;
    var activeCount;
    var index;
    var row;
    var measuredHeight;
    var measuredDiff;
    var meta;
    var canIncremental;
    var overlapStart;
    var overlapEnd;
    var changedRows = null;
    if (destroyed) return lastWindow;
    if (!shouldVirtualizeRows(rowCount, {threshold: threshold})) {
      pool.forEach(function (pooledRow) { hideRow(pooledRow, true); });
      activeStart = -1;
      activeEnd = -1;
      activeDataVersion = -1;
      lastWindow = null;
      return null;
    }
    windowState = currentWindow();
    nextWindowKey = [
      rowCount,
      rowHeight,
      windowState.startIndex,
      windowState.endIndex,
      windowState.topSpacerHeight,
      windowState.bottomSpacerHeight
    ].join(':');
    if (!force && windowKey === nextWindowKey) return lastWindow;

    activeCount = poolSizeFor(windowState);
    meta = {
      rowHeight: rowHeight,
      rowHeightMeasured: rowHeightMeasured,
      rowCount: rowCount,
    };
    canIncremental = !force && activeDataVersion === dataVersion && activeStart >= 0 && activeEnd > activeStart;
    overlapStart = canIncremental ? Math.max(activeStart, windowState.startIndex) : 0;
    overlapEnd = canIncremental ? Math.min(activeEnd, windowState.endIndex) : 0;

    if (canIncremental && overlapStart < overlapEnd) {
      var keepFrom = overlapStart - activeStart;
      var keepTo = overlapEnd - activeStart;
      var keptRows = pool.slice(keepFrom, keepTo);
      var reusable = pool.slice(0, keepFrom).concat(pool.slice(keepTo));
      var prefixCount = overlapStart - windowState.startIndex;
      var suffixCount = windowState.endIndex - overlapEnd;
      var prefixRows = [];
      var suffixRows = [];
      var hasInsertBefore = typeof settings.insertRowBefore === 'function';
      var hasMountRow = typeof settings.mountRow === 'function';
      var firstKept = keptRows[0] || null;
      var i;
      var isNew;
      var itemIndex;
      changedRows = [];

      for (i = 0; i < prefixCount; i += 1) {
        isNew = reusable.length === 0;
        row = isNew
          ? (typeof settings.createRow === 'function' ? settings.createRow(pool.length + prefixRows.length) : null)
          : reusable.shift();
        if (!row) continue;
        if (hasInsertBefore) settings.insertRowBefore(row, firstKept);
        else if (isNew && hasMountRow) settings.mountRow(row, i);
        hideRow(row, false);
        itemIndex = windowState.startIndex + i;
        if (typeof settings.updateRow === 'function') {
          settings.updateRow(row, getItem(itemIndex), itemIndex, i, windowState, meta);
        }
        prefixRows.push(row);
        changedRows.push(row);
      }

      for (i = 0; i < suffixCount; i += 1) {
        isNew = reusable.length === 0;
        row = isNew
          ? (typeof settings.createRow === 'function' ? settings.createRow(pool.length + prefixRows.length + suffixRows.length) : null)
          : reusable.shift();
        if (!row) continue;
        if (hasInsertBefore && hasMountRow) settings.mountRow(row, prefixCount + keptRows.length + i);
        else if (isNew && hasMountRow) settings.mountRow(row, prefixCount + keptRows.length + i);
        hideRow(row, false);
        itemIndex = overlapEnd + i;
        if (typeof settings.updateRow === 'function') {
          settings.updateRow(row, getItem(itemIndex), itemIndex, prefixCount + keptRows.length + i, windowState, meta);
        }
        suffixRows.push(row);
        changedRows.push(row);
      }

      for (i = 0; i < reusable.length; i += 1) {
        hideRow(reusable[i], true);
      }
      if (reusable.length > 0) {
        domOrderDirty = true;
      }
      pool = prefixRows.concat(keptRows, suffixRows, reusable);
    } else {
      ensurePool(activeCount);
      var syncDomOrder = domOrderDirty && typeof settings.insertRowBefore === 'function' && typeof settings.mountRow === 'function';
      for (index = 0; index < pool.length; index += 1) {
        row = pool[index];
        if (index >= activeCount) {
          hideRow(row, true);
          continue;
        }
        if (syncDomOrder) settings.mountRow(row, index);
        hideRow(row, false);
        if (typeof settings.updateRow === 'function') {
          settings.updateRow(
            row,
            getItem(windowState.startIndex + index),
            windowState.startIndex + index,
            index,
            windowState,
            meta,
          );
        }
      }
      if (syncDomOrder) domOrderDirty = false;
    }

    activeStart = windowState.startIndex;
    activeEnd = windowState.endIndex;
    activeDataVersion = dataVersion;
    windowKey = nextWindowKey;
    lastWindow = windowState;
    if (typeof settings.renderWindow === 'function') {
      settings.renderWindow(windowState, activeCount, pool, {
        rowHeight: rowHeight,
        rowHeightMeasured: rowHeightMeasured,
        rowCount: rowCount,
        windowKey: windowKey,
        changedRows: changedRows,
      });
    }

    if (!rowHeightMeasured && pool.length > 0 && typeof settings.measureRowHeight === 'function') {
      measuredHeight = Number(settings.measureRowHeight(pool[0], rowHeight));
      if (measuredHeight > 0) {
        rowHeightMeasured = true;
        measuredDiff = Math.abs(measuredHeight - rowHeight);
        if (measuredDiff > 0.5) {
          rowHeight = measuredHeight;
          windowKey = '';
          activeStart = -1;
          activeEnd = -1;
          return render(true);
        }
      }
    }
    if (typeof settings.afterRender === 'function') {
      settings.afterRender(windowState, activeCount, pool, {
        rowHeight: rowHeight,
        rowHeightMeasured: rowHeightMeasured,
        rowCount: rowCount,
        windowKey: windowKey,
        changedRows: changedRows,
      });
    }
    return lastWindow;
  }

  function schedule(force) {
    if (destroyed || renderFrame !== null) return;
    if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
      renderFrame = window.requestAnimationFrame(function () {
        renderFrame = null;
        render(!!force);
      });
      return;
    }
    render(!!force);
  }

  function cancel() {
    if (renderFrame === null) return;
    if (typeof window !== 'undefined' && typeof window.cancelAnimationFrame === 'function') {
      window.cancelAnimationFrame(renderFrame);
    }
    renderFrame = null;
  }

  function setData(nextRowCount, nextGetItem) {
    rowCount = Math.max(0, Number(nextRowCount) || 0);
    if (typeof nextGetItem === 'function') getItem = nextGetItem;
    dataVersion += 1;
    windowKey = '';
    lastWindow = null;
    return api;
  }

  function setRowHeight(nextRowHeight) {
    rowHeight = Math.max(1, Number(nextRowHeight) || DEFAULT_VIRTUAL_ROW_HEIGHT);
    rowHeightMeasured = false;
    dataVersion += 1;
    windowKey = '';
    lastWindow = null;
    return api;
  }

  function stateSnapshot() {
    return {
      enabled: shouldVirtualizeRows(rowCount, {threshold: threshold}),
      rowCount: rowCount,
      rowHeight: rowHeight,
      rowHeightMeasured: rowHeightMeasured,
      overscan: overscan,
      threshold: threshold,
      windowKey: windowKey,
      window: lastWindow,
      mountedCount: pool.filter(function (row) { return row && !row.hidden; }).length,
      poolSize: pool.length,
    };
  }

  function destroy() {
    cancel();
    pool.forEach(function (row) {
      if (typeof settings.unmountRow === 'function') settings.unmountRow(row);
      else if (row && row.parentNode && typeof row.parentNode.removeChild === 'function') row.parentNode.removeChild(row);
    });
    pool = [];
    activeStart = -1;
    activeEnd = -1;
    activeDataVersion = -1;
    domOrderDirty = false;
    destroyed = true;
    lastWindow = null;
  }

  var api = {
    cancel: cancel,
    destroy: destroy,
    getState: stateSnapshot,
    render: render,
    schedule: schedule,
    setData: setData,
    setRowHeight: setRowHeight,
  };
  return api;
}
