import {initBrowseTableHead} from './table-head.js';

var STORAGE_KEY = 'browse-column-widths-v1';
var DEFAULT_COLUMN_MIN_WIDTH = 32;

export var BROWSE_COLUMN_KEYS = ['name', 'type', 'status', 'size', 'date', 'view', 'sync'];

// Keep each track slightly wider than its 14px resize handle so handles stay distinct.
export var BROWSE_COLUMN_MIN_WIDTHS = {
  name: 16,
  type: 16,
  status: 16,
  size: 16,
  date: 16,
  view: 16,
  sync: 16,
};

var BROWSE_COLUMN_DEFAULT_WEIGHTS = {
  name: 3.4,
  type: 0.55,
  status: 1.3,
  size: 1.1,
  date: 1.8,
  view: 0.65,
  sync: 1.4,
};

function normalizedColumnKeys(keys) {
  return Array.isArray(keys) && keys.length ? keys.slice() : BROWSE_COLUMN_KEYS.slice();
}

function minWidthsForConfig(columnMinWidths) {
  return columnMinWidths && typeof columnMinWidths === 'object'
    ? columnMinWidths
    : BROWSE_COLUMN_MIN_WIDTHS;
}

function minWidthForKey(key, columnMinWidths) {
  var minWidths = minWidthsForConfig(columnMinWidths);
  if (Object.prototype.hasOwnProperty.call(minWidths, key)) {
    var configured = Number(minWidths[key]);
    if (isFinite(configured) && configured >= 0) return configured;
  }
  return DEFAULT_COLUMN_MIN_WIDTH;
}

function readSetting(key, defaultValue, win) {
  var host = win || window;
  if (!host.Settings || typeof host.Settings.get !== 'function') return defaultValue;
  return host.Settings.get(key, defaultValue);
}

function writeSetting(key, value, win) {
  var host = win || window;
  if (!host.Settings || typeof host.Settings.set !== 'function') return;
  host.Settings.set(key, value);
}

export function clampColumnWidth(key, value, columnMinWidths) {
  var minWidth = minWidthForKey(key, columnMinWidths);
  var parsed = Number(value);
  if (!isFinite(parsed)) return minWidth;
  return Math.max(minWidth, Math.round(parsed));
}

export function normalizeStoredColumnWidths(value, columnKeys, columnMinWidths) {
  var keys = normalizedColumnKeys(columnKeys);
  if (!value || typeof value !== 'object') return {};
  var normalized = {};
  keys.forEach(function (key) {
    if (!Object.prototype.hasOwnProperty.call(value, key)) return;
    var parsed = Number(value[key]);
    if (!isFinite(parsed) || parsed < 0) return;
    normalized[key] = clampColumnWidth(key, parsed, columnMinWidths);
  });
  return normalized;
}

function minimumTotalWidth(keys, columnMinWidths) {
  var minWidths = minWidthsForConfig(columnMinWidths);
  return keys.reduce(function (sum, key) {
    return sum + minWidthForKey(key, minWidths);
  }, 0);
}

function distributeExtraWidth(keys, extraWidth, columnMinWidths) {
  var minWidths = minWidthsForConfig(columnMinWidths);
  var widths = {};
  var normalizedExtra = Math.max(0, Math.round(Number(extraWidth) || 0));
  var totalWeight = keys.reduce(function (sum, key) {
    return sum + (BROWSE_COLUMN_DEFAULT_WEIGHTS[key] || 1);
  }, 0);
  var assigned = 0;
  keys.forEach(function (key, index) {
    var minWidth = minWidthForKey(key, minWidths);
    var weight = BROWSE_COLUMN_DEFAULT_WEIGHTS[key] || 1;
    var extra = index === keys.length - 1
      ? normalizedExtra - assigned
      : Math.round((weight / totalWeight) * normalizedExtra);
    widths[key] = minWidth + extra;
    assigned += extra;
  });
  return widths;
}

export function fitColumnWidthsToTotal(keys, widths, totalWidth, columnMinWidths) {
  var columnKeys = normalizedColumnKeys(keys);
  var total = Math.max(Math.round(Number(totalWidth) || 0), minimumTotalWidth(columnKeys, columnMinWidths));
  var normalizedInput = normalizeStoredColumnWidths(widths, columnKeys, columnMinWidths);
  var allPresent = columnKeys.every(function (key) {
    return typeof normalizedInput[key] === 'number';
  });
  if (!allPresent) {
    return distributeExtraWidth(columnKeys, total - minimumTotalWidth(columnKeys, columnMinWidths), columnMinWidths);
  }
  var rawTotal = columnKeys.reduce(function (sum, key) {
    return sum + normalizedInput[key];
  }, 0);
  if (rawTotal <= 0) {
    return distributeExtraWidth(columnKeys, total - minimumTotalWidth(columnKeys, columnMinWidths), columnMinWidths);
  }
  var scaled = {};
  var assigned = 0;
  columnKeys.forEach(function (key, index) {
    var target = index === columnKeys.length - 1
      ? total - assigned
      : Math.round((normalizedInput[key] / rawTotal) * total);
    scaled[key] = clampColumnWidth(key, target, columnMinWidths);
    assigned += scaled[key];
  });
  var delta = total - columnKeys.reduce(function (sum, key) {
    return sum + scaled[key];
  }, 0);
  if (delta !== 0) {
    var adjustableKeys = delta > 0 ? columnKeys.slice() : columnKeys.slice().reverse();
    adjustableKeys.some(function (key) {
      var minWidth = minWidthForKey(key, columnMinWidths);
      if (delta < 0 && scaled[key] + delta < minWidth) {
        var reduction = scaled[key] - minWidth;
        if (reduction <= 0) return false;
        scaled[key] -= reduction;
        delta += reduction;
        return delta === 0;
      }
      scaled[key] += delta;
      delta = 0;
      return true;
    });
  }
  return scaled;
}

function availableShrink(width, key, columnMinWidths) {
  var minWidth = minWidthForKey(key, columnMinWidths);
  return Math.max(0, width - minWidth);
}

function consumeShrinkAlongKeys(widths, shrinkKeys, requestedDelta, columnMinWidths) {
  var remaining = Math.max(0, Math.round(Number(requestedDelta) || 0));
  if (!remaining) return 0;
  shrinkKeys.some(function (key) {
    if (!remaining) return true;
    var currentWidth = widths[key];
    if (!currentWidth) return false;
    var reduction = Math.min(remaining, availableShrink(currentWidth, key, columnMinWidths));
    if (reduction <= 0) return false;
    widths[key] = currentWidth - reduction;
    remaining -= reduction;
    return remaining === 0;
  });
  return Math.max(0, Math.round(Number(requestedDelta) || 0)) - remaining;
}

export function resizeColumnPair(widths, leftKey, rightKey, delta, columnKeys, columnMinWidths) {
  var normalized = normalizeStoredColumnWidths(widths, columnKeys, columnMinWidths);
  var leftWidth = normalized[leftKey];
  var rightWidth = normalized[rightKey];
  if (typeof leftWidth !== 'number' || typeof rightWidth !== 'number') return normalized;
  var keys = normalizedColumnKeys(columnKeys);
  var dividerIndex = keys.indexOf(leftKey);
  if (dividerIndex < 0 || keys[dividerIndex + 1] !== rightKey) return normalized;
  var requestedDelta = Math.round(Number(delta) || 0);
  if (!requestedDelta) return normalized;
  if (requestedDelta > 0) {
    var gainedRight = consumeShrinkAlongKeys(normalized, keys.slice(dividerIndex + 1), requestedDelta, columnMinWidths);
    normalized[leftKey] = leftWidth + gainedRight;
    return normalized;
  }
  var gainedLeft = consumeShrinkAlongKeys(normalized, keys.slice(0, dividerIndex + 1).reverse(), Math.abs(requestedDelta), columnMinWidths);
  normalized[rightKey] = rightWidth + gainedLeft;
  return normalized;
}

function measureAvailableTableWidth(table) {
  if (!table) return 0;
  if (table.parentElement) {
    if (table.parentElement.clientWidth) return Math.round(table.parentElement.clientWidth);
    if (typeof table.parentElement.getBoundingClientRect === 'function') {
      var parentRect = table.parentElement.getBoundingClientRect();
      if (parentRect && parentRect.width) return Math.round(parentRect.width);
    }
  }
  if (typeof table.getBoundingClientRect === 'function') {
    var tableRect = table.getBoundingClientRect();
    if (tableRect && tableRect.width) return Math.round(tableRect.width);
  }
  return 0;
}

export function applyBrowseColumnWidths(table, widths) {
  if (!table || typeof table.querySelectorAll !== 'function') return {};
  var keys = [];
  table.querySelectorAll('col[data-browse-column]').forEach(function (column) {
    var key = column.getAttribute('data-browse-column') || '';
    if (key) keys.push(key);
  });
  var totalWidth = measureAvailableTableWidth(table);
  var normalized = fitColumnWidthsToTotal(keys, widths, totalWidth);
  return writeBrowseColumnWidths(table, normalized);
}

export function writeBrowseColumnWidths(table, widths) {
  if (!table || typeof table.querySelectorAll !== 'function') return {};
  var normalized = normalizeStoredColumnWidths(widths);
  table.querySelectorAll('col[data-browse-column]').forEach(function (column) {
    var key = column.getAttribute('data-browse-column') || '';
    var width = normalized[key];
    if (typeof width === 'number') {
      column.style.width = String(width) + 'px';
    } else {
      column.style.removeProperty('width');
    }
  });
  return normalized;
}

function readPersistedBrowseColumnWidths(win) {
  var stored = readSetting(STORAGE_KEY, {}, win);
  if (!stored || typeof stored !== 'object') return {};
  if (stored.preferred && typeof stored.preferred === 'object') {
    return normalizeStoredColumnWidths(stored.preferred);
  }
  return normalizeStoredColumnWidths(stored);
}

function writePersistedBrowseColumnWidths(widths, win) {
  writeSetting(STORAGE_KEY, {preferred: normalizeStoredColumnWidths(widths)}, win);
}

function clearPersistedBrowseColumnWidths(win) {
  writePersistedBrowseColumnWidths({}, win);
}

function columnKeysFromTable(table) {
  var keys = [];
  table.querySelectorAll('col[data-browse-column]').forEach(function (column) {
    var key = column.getAttribute('data-browse-column') || '';
    if (key) keys.push(key);
  });
  return keys;
}

export function initBrowseColumnResizing(options) {
  var doc = options && options.document ? options.document : document;
  var win = options && options.window ? options.window : window;
  var table = options && options.table ? options.table : (doc ? doc.querySelector('table[data-browse-table]') : null);
  // The column header row lives in a separate table in the fixed top bar; it
  // shares the column widths and hosts the resize handles.
  var headTable = options && options.headTable
    ? options.headTable
    : (!(options && options.table) && doc ? doc.querySelector('table[data-browse-head-table]') : null);
  var onWidthsChanged = options && typeof options.onWidthsChanged === 'function' ? options.onWidthsChanged : function () {};
  if (!doc || !win || !table) return null;
  if (table.__browseColumnResizeApi) return table.__browseColumnResizeApi;
  if (headTable && typeof headTable.querySelectorAll !== 'function') headTable = null;

  var columnKeys = columnKeysFromTable(table);
  var preferredWidths = readPersistedBrowseColumnWidths(win);
  var widths = applyBrowseColumnWidths(table, preferredWidths);
  // Full-window mode hides the browse shell, so this first measurement can be
  // 0 and every column sits on its minimum. Record it so a later real width
  // (minimizing the pane does not fire window resize) can refit.
  var lastAvailableWidth = measureAvailableTableWidth(table);
  var activeDrag = null;
  var tableHead = headTable
    ? initBrowseTableHead({document: doc, window: win, headTable: headTable, bodyTable: table})
    : null;

  function syncHeadTable() {
    if (!headTable) return;
    writeBrowseColumnWidths(headTable, widths);
    if (tableHead) tableHead.sync();
  }
  syncHeadTable();

  function fitWidthsToTable() {
    widths = applyBrowseColumnWidths(table, preferredWidths);
    lastAvailableWidth = measureAvailableTableWidth(table);
    syncHeadTable();
    onWidthsChanged(widths);
    return widths;
  }

  function requestFitWidthsToTable() {
    if (activeDrag) {
      fitPendingAfterDrag = true;
      return;
    }
    fitWidthsToTable();
  }

  function writeCurrentWidths() {
    widths = writeBrowseColumnWidths(table, widths);
    syncHeadTable();
    onWidthsChanged(widths);
    return widths;
  }

  function stopDrag() {
    if (!activeDrag) return;
    activeDrag.handle.classList.remove('dragging');
    if (doc.body) doc.body.classList.remove('browse-column-resizing');
    win.removeEventListener('pointermove', activeDrag.move);
    win.removeEventListener('pointerup', activeDrag.end);
    win.removeEventListener('pointercancel', activeDrag.end);
    preferredWidths = normalizeStoredColumnWidths(widths, columnKeys);
    writePersistedBrowseColumnWidths(preferredWidths, win);
    activeDrag = null;
    if (fitPendingAfterDrag) {
      fitPendingAfterDrag = false;
      fitWidthsToTable();
    }
  }

  function onPointerDown(event) {
    var host = event.currentTarget || table;
    var handle = event.target && typeof event.target.closest === 'function'
      ? event.target.closest('.browse-column-resizer[data-browse-column-resizer]')
      : null;
    if (!handle) {
      var closestDistance = Infinity;
      host.querySelectorAll('.browse-column-resizer[data-browse-column-resizer]').forEach(function (candidate) {
        var rect = candidate.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) return;
        var distance = Math.abs(event.clientX - (rect.left + rect.width / 2));
        if (distance < closestDistance) {
          handle = candidate;
          closestDistance = distance;
        }
      });
    }
    if (!handle) return;
    var leftKey = handle.getAttribute('data-browse-column-resizer') || '';
    var index = columnKeys.indexOf(leftKey);
    var rightKey = index >= 0 ? columnKeys[index + 1] : '';
    if (!leftKey || !rightKey) return;
    event.preventDefault();
    var startX = event.clientX;
    var startWidths = Object.assign({}, widths);
    stopDrag();
    if (typeof handle.setPointerCapture === 'function' && event.pointerId !== undefined) {
      try {
        handle.setPointerCapture(event.pointerId);
      } catch (_error) {}
    }
    handle.classList.add('dragging');
    if (doc.body) doc.body.classList.add('browse-column-resizing');
    activeDrag = {
      handle: handle,
      move: function (moveEvent) {
        widths = resizeColumnPair(startWidths, leftKey, rightKey, moveEvent.clientX - startX);
        writeCurrentWidths();
      },
      end: function () {
        stopDrag();
      },
    };
    win.addEventListener('pointermove', activeDrag.move);
    win.addEventListener('pointerup', activeDrag.end);
    win.addEventListener('pointercancel', activeDrag.end);
  }

  if (headTable && typeof headTable.addEventListener === 'function') {
    headTable.addEventListener('pointerdown', onPointerDown, true);
  } else {
    table.addEventListener('pointerdown', onPointerDown, true);
  }

  // A resize that lands mid-drag must not refit from the pre-drag preferred
  // widths (that would snap the columns back under the pointer); refit once
  // the drag has committed its widths instead.
  var fitPendingAfterDrag = false;
  win.addEventListener('resize', requestFitWidthsToTable);
  if (typeof win.ResizeObserver === 'function') {
    var shell = table.parentElement || table;
    var shellObserver = new win.ResizeObserver(function () {
      var next = measureAvailableTableWidth(table);
      if (next === lastAvailableWidth) return;
      // A hidden shell is not a real layout. Keep the last fitted widths and
      // refit once it is measurable again.
      if (!next) {
        lastAvailableWidth = 0;
        return;
      }
      requestFitWidthsToTable();
    });
    if (shell && typeof shellObserver.observe === 'function') shellObserver.observe(shell);
  }

  var api = {
    getWidths: function () {
      return Object.assign({}, widths);
    },
    getPreferredWidths: function () {
      return Object.assign({}, preferredWidths);
    },
    refresh: function () {
      fitWidthsToTable();
      return Object.assign({}, widths);
    },
    reset: function () {
      preferredWidths = {};
      clearPersistedBrowseColumnWidths(win);
      fitWidthsToTable();
      return Object.assign({}, widths);
    },
  };
  table.__browseColumnResizeApi = api;
  return api;
}
