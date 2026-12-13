import {logicalBasename} from './api.js';
import {setBrowseCellHtml} from './cell-scroll.js';
import {renderStatusCellHtml} from './status.js';

export function buildFolderInfoQuery(paths, currentPath, options) {
  var params = new URLSearchParams();
  (paths || []).forEach(function (path) {
    if (path) params.append('paths', path);
  });
  params.set('current', currentPath || '');
  params.set('path_schema', '2');
  if (options && options.backend) params.set('backend', String(options.backend));
  if (options && options.activeOnly) params.set('active_only', '1');
  if (options && options.clientId) params.set('client_id', String(options.clientId));
  if (options && typeof options.navSeq === 'number' && isFinite(options.navSeq)) {
    params.set('nav_seq', String(Math.max(0, Math.floor(options.navSeq))));
  }
  return '/folder-info?' + params.toString();
}

function statusClassFromLabel(label) {
  if (label === 'Synced') return 'both';
  if (label === 'Has Diffs') return 'diff';
  if (label === 'Ambiguous') return 'ambiguous';
  if (label === 'Dropbox Only') return 'remote';
  if (label === 'Local Only') return 'local';
  return 'loading';
}

function labelForDiff(status) {
  if (status === 'synced') return 'Synced';
  if (status === 'has_diffs') return 'Has Diffs';
  if (status === 'dropbox_only') return 'Dropbox Only';
  if (status === 'local_only') return 'Local Only';
  return 'Loading';
}

function classForLabel(label) {
  if (label === 'Synced') return 'status both';
  if (label === 'Has Diffs') return 'status diff';
  if (label === 'Dropbox Only') return 'status remote';
  if (label === 'Local Only') return 'status local';
  return 'status loading';
}

function applyStatusCell(cell, label) {
  if (!cell) return;
  cell.className = classForLabel(label);
  cell.textContent = label;
}

function findSyncCell(relPath) {
  var selector = '.sync[data-sync-path="' + CSS.escape(relPath) + '"]';
  return document.querySelector(selector);
}

function findStateRow(rows, relPath) {
  return (rows || []).find(function (row) { return row.path === relPath; });
}

function findMountedRow(selectorPrefix, relPath) {
  return document.querySelector(selectorPrefix + CSS.escape(relPath) + '"]');
}

function hasOpenRowSyncPopover(syncCell) {
  if (!syncCell || typeof syncCell.querySelector !== 'function') return false;
  if (syncCell.querySelector('.row-sync-menu-popover.ui-popover-open, .row-sync-menu-popover:not(.hidden)')) {
    return true;
  }
  if (typeof window !== 'undefined' && window.UIPopover && typeof window.UIPopover.getActive === 'function') {
    var active = window.UIPopover.getActive();
    if (active && active.trigger && syncCell.contains && syncCell.contains(active.trigger)) return true;
  }
  return false;
}

function patchMountedFileStatusRow(row, relPath, label, stateRow, state) {
  if (!row) return;
  var statusCell = row.querySelector('.status');
  var syncCell = findSyncCell(relPath);
  if (statusCell && statusCell.textContent !== label) {
    applyStatusCell(statusCell, label);
  }
  if (syncCell && window.SyncControls) {
    // Never clobber an open row sync menu popover during background polling.
    if (hasOpenRowSyncPopover(syncCell)) return;
    var context = state ? {
      backends: state.backends || [],
      activeBackend: state.backend || '',
      defaultBackend: state.defaultBackend || '',
      localBackend: state.localBackend || '',
    } : undefined;
    var nextHtml = window.SyncControls.renderCell(relPath, 'file', label, stateRow, context);
    setBrowseCellHtml(syncCell, nextHtml);
  }
}

export function isFolderInfoPollingPending(info) {
  if (!info) return false;
  if (info.comparison && Array.isArray(info.comparison.pending_backends)) {
    return info.comparison.pending_backends.length > 0;
  }
  return !info.complete;
}

export function isActiveFolderMetadataPending(info) {
  if (!info) return false;
  if (typeof info.active_metadata_complete === 'boolean') {
    return !info.active_metadata_complete;
  }
  if (info.comparison && Array.isArray(info.comparison.pending_backends)) {
    if (info.backend_id) {
      return info.comparison.pending_backends.indexOf(info.backend_id) !== -1;
    }
    return info.active_complete === false && info.comparison.pending_backends.length > 0;
  }
  return !info.complete;
}

function applyFolderResult(relPath, info, state) {
  var stateRow = findStateRow(state.rows, relPath);
  var row = findMountedRow('tr[data-folder-path="', relPath);
  if (!row && !stateRow) return false;
  var sizeCell = row ? row.querySelector('.col-size') : null;
  var dateCell = row ? row.querySelector('.col-date') : null;
  var statusCell = row ? row.querySelector('.status') : null;
  var statusTd = row ? row.querySelector('.col-status') : null;
  var activePending = isActiveFolderMetadataPending(info);
  var prefix = activePending ? '<span class="spinner"></span> ' : '';
  var affected = {};
  if (stateRow && info.replicas && typeof info.replicas === 'object') {
    var mergedReplicas = {};
    var prevReplicas = stateRow.replicas && typeof stateRow.replicas === 'object' ? stateRow.replicas : {};
    Object.keys(prevReplicas).forEach(function (bid) {
      if (prevReplicas[bid] && typeof prevReplicas[bid] === 'object') {
        mergedReplicas[bid] = Object.assign({}, prevReplicas[bid]);
      }
    });
    Object.keys(info.replicas).forEach(function (bid) {
      var nextRep = info.replicas[bid];
      if (!nextRep || typeof nextRep !== 'object') return;
      mergedReplicas[bid] = Object.assign({}, mergedReplicas[bid] || {}, nextRep);
    });
    stateRow.replicas = mergedReplicas;
    if (info.comparison && typeof info.comparison === 'object') {
      stateRow.comparison = Object.assign({}, stateRow.comparison || {}, info.comparison);
      if (typeof info.comparison.ambiguous === 'boolean') {
        stateRow.ambiguous = info.comparison.ambiguous;
      }
    }
    if (typeof info.status_label === 'string' && info.status_label) {
      stateRow.status_label = info.status_label;
      stateRow.status_class = (typeof info.status_class === 'string' && info.status_class)
        ? info.status_class
        : statusClassFromLabel(info.status_label);
      stateRow.sort_status = info.status_label;
    }
    if (statusTd) {
      setBrowseCellHtml(statusTd, renderStatusCellHtml(stateRow, state.backends || [], state.backend || ''));
    }
    affected.status = true;
  } else if (info.diff_complete) {
    var label = labelForDiff(info.diff_status);
    if (statusCell) {
      applyStatusCell(statusCell, label);
      var syncCell = findSyncCell(relPath);
      if (syncCell && window.SyncControls && !hasOpenRowSyncPopover(syncCell)) {
        setBrowseCellHtml(syncCell, window.SyncControls.renderCell(relPath, 'folder', label));
      }
    }
    if (stateRow) {
      stateRow.status_label = label;
      stateRow.status_class = statusClassFromLabel(label);
      stateRow.sort_status = label;
      stateRow.sync = { allowed: false, directions: [] };
      affected.status = true;
    }
  }
  if (sizeCell) {
    var sizeText = info.size_display || '—';
    if (info.count_display) sizeText += ' (' + info.count_display + ')';
    setBrowseCellHtml(sizeCell, prefix + sizeText);
  }
  if (dateCell) {
    setBrowseCellHtml(dateCell, prefix + (info.date_display || ''));
  }
  if (row) row.setAttribute('data-sort-date', String(info.date_sort_value || 0));
  if (stateRow) {
    stateRow.size_display = info.size_display || '—';
    stateRow.count_display = info.count_display || '';
    stateRow.date_display = info.date_display || '';
    stateRow.metadata_complete = !activePending;
    stateRow.sort_date = Number(info.date_sort_value || 0);
    stateRow.sort_size = Number(info.size_sort_value || 0);
    affected.date = true;
    affected.size = true;
  }
  return affected;
}

function currentFolderPollWaiting(info) {
  if (!info) return false;
  return info.status === 'calculating' || info.diff_status === 'loading';
}

function applyCurrentResult(info, state) {
  if (!info || !info.file_statuses) {
    return {waiting: currentFolderPollWaiting(info), affected: {}};
  }
  var waiting = currentFolderPollWaiting(info);
  var affected = {};
  (state.rows || []).forEach(function (stateRow) {
    if (stateRow.replicas && typeof stateRow.replicas === 'object') return;
    if (!(stateRow.kind === 'file' && stateRow.remote && stateRow.local)) return;
    var relPath = stateRow.path || '';
    var name = logicalBasename(relPath);
    var statusInfo = info.file_statuses[name];
    if (!statusInfo) return;
    var label = labelForDiff(statusInfo.diff_status);
    if (statusInfo.diff_status === 'loading') waiting = true;
    if (stateRow.status_label === label) return;
    patchMountedFileStatusRow(findMountedRow('tr[data-file-status-path="', relPath), relPath, label, stateRow, state);
    stateRow.status_label = label;
    stateRow.status_class = statusClassFromLabel(label);
    stateRow.sort_status = label;
    affected.status = true;
  });
  return {waiting: waiting, affected: affected};
}

export function startFolderInfoPolling(state, options) {
  var onRowsChanged = options && typeof options.onRowsChanged === 'function' ? options.onRowsChanged : null;
  var onCurrentComparisonProgressed = options && typeof options.onCurrentComparisonProgressed === 'function'
    ? options.onCurrentComparisonProgressed
    : null;
  var pending = Array.isArray(state.pendingMetadataPaths) ? state.pendingMetadataPaths.slice() : [];
  var pendingComparison = Array.isArray(state.pendingComparisonBackends)
    ? state.pendingComparisonBackends.slice()
    : [];
  var pollCurrent = !!(state.pollCurrentFileStatuses || pendingComparison.length > 0);
  var expectedPath = state.path;
  var expectedBackend = state.backend || '';
  var expectedNavSeq = state.navSeq;
  var stopped = false;
  var timeoutId = null;
  if (pending.length === 0 && !pollCurrent) return function () {};

  function isStaleContext() {
    if (stopped) return true;
    if (state.path !== expectedPath) return true;
    if ((state.backend || '') !== expectedBackend) return true;
    if (typeof expectedNavSeq === 'number' && state.navSeq !== expectedNavSeq) return true;
    return false;
  }

  function scheduleNext(delayMs) {
    if (isStaleContext()) return;
    timeoutId = window.setTimeout(poll, delayMs);
  }

  function poll() {
    if (isStaleContext()) return;
    if (pending.length === 0 && !pollCurrent) return;
    fetch(buildFolderInfoQuery(pending, expectedPath, {
      backend: (expectedBackend && expectedBackend !== state.defaultBackend) ? expectedBackend : null,
      activeOnly: !!state.activeOnly,
      clientId: (options && options.clientId) || state.clientId || null,
      navSeq: (options && typeof options.navSeq === 'number') ? options.navSeq : expectedNavSeq,
    }))
      .then(function (response) { return response.json(); })
      .then(function (data) {
        if (isStaleContext()) return;
        var results = data.results || {};
        var nextPending = [];
        var affected = {};
        pending.forEach(function (relPath) {
          var info = results[relPath];
          if (!info || info.status === 'unavailable') return;
          if (info.status === 'calculating' && isFolderInfoPollingPending(info)) {
            nextPending.push(relPath);
            return;
          }
          var folderAffected = applyFolderResult(relPath, info, state) || {};
          Object.keys(folderAffected).forEach(function (key) { affected[key] = true; });
          if (isFolderInfoPollingPending(info)) nextPending.push(relPath);
        });
        pending = nextPending;
        var progressedBackends = [];
        if (pollCurrent) {
          var currentInfo = results[expectedPath];
          var currentUpdate = applyCurrentResult(currentInfo, state);
          var nextDirectPending = [];
          if (currentInfo && currentInfo.comparison && Array.isArray(currentInfo.comparison.direct_pending_backends)) {
            nextDirectPending = currentInfo.comparison.direct_pending_backends.slice();
            if (pendingComparison.length > 0) {
              var nextSet = {};
              nextDirectPending.forEach(function (bid) { nextSet[bid] = true; });
              progressedBackends = pendingComparison.filter(function (bid) { return !nextSet[bid]; });
            }
            pendingComparison = nextDirectPending;
            state.pendingComparisonBackends = nextDirectPending.slice();
          } else {
            if (pendingComparison.length > 0 && currentInfo) {
              progressedBackends = pendingComparison.slice();
              pendingComparison = [];
              state.pendingComparisonBackends = [];
            }
          }
          pollCurrent = currentUpdate.waiting || pendingComparison.length > 0;
          Object.keys(currentUpdate.affected || {}).forEach(function (key) { affected[key] = true; });
        }
        if (onRowsChanged && Object.keys(affected).length) {
          onRowsChanged(affected);
        }
        if (progressedBackends.length > 0 && onCurrentComparisonProgressed) {
          onCurrentComparisonProgressed({
            completedBackends: progressedBackends,
            remainingBackends: pendingComparison.slice(),
            path: expectedPath,
            backend: expectedBackend,
          });
          return;
        }
        if (pending.length > 0 || pollCurrent) {
          scheduleNext(pendingComparison.length > 0 ? 600 : 2000);
        }
      })
      .catch(function () {
        if (isStaleContext()) return;
        if (pending.length > 0 || pollCurrent) {
          scheduleNext(5000);
        }
      });
  }

  scheduleNext(pendingComparison.length > 0 ? 350 : 500);
  return function stopFolderInfoPolling() {
    stopped = true;
    if (timeoutId !== null) {
      window.clearTimeout(timeoutId);
      timeoutId = null;
    }
  };
}
