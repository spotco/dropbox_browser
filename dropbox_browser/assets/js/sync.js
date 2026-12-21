(function () {
  var enableToLocal = document.getElementById('enable-to-local');
  var enableWriteDropbox = document.getElementById('enable-write-dropbox');
  var popup = document.getElementById('sync-popup');
  var hide = document.getElementById('sync-popup-hide');
  var cancelBtn = document.getElementById('sync-popup-cancel');
  var message = document.getElementById('sync-popup-message');
  var command = document.getElementById('sync-popup-command');
  var bar = document.getElementById('sync-progress-bar');
  var batchConfirm = document.getElementById('batch-confirm');
  var batchSummary = document.getElementById('batch-confirm-summary');
  var batchList = document.getElementById('batch-confirm-list');
  var batchRun = document.getElementById('batch-confirm-run');
  var batchCancel = document.getElementById('batch-confirm-cancel');
  var batchRecursive = document.getElementById('batch-recursive');
  var genBatchToggle = document.getElementById('gen-batch-sync-toggle');
  var genBatchMenu = document.getElementById('gen-batch-sync-menu');
  var folderOpenToggle = document.getElementById('folder-open-toggle');
  var folderOpenMenu = document.getElementById('folder-open-menu');
  var genBatchSource = document.getElementById('gen-batch-source');
  var genBatchPlanBtn = document.getElementById('gen-batch-sync-plan-btn');
  var pageState = document.body ? document.body.dataset : {};
  var pendingBatch = null;
  var pendingConfirmAction = null;
  var syncBusyCount = 0;
  var activeSyncForm = null;
  var activeOpId = '';
  var popupGeneration = 0;
  var hashDiffDebugEnabled = false;
  var hashDiffResultsByKey = Object.create(null);
  var POPUP_SUCCESS_HIDE_MS = 1800;
  var SERVER_RENDER_RELOAD_DELAY_MS = 700;
  var UNRESOLVED_DEST_STATES = {
    unknown: true,
    stale: true,
    error: true,
    pending: true,
    offline: true,
  };

  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function currentActiveBackend() {
    var selector = document.getElementById('browse-backend-select');
    if (selector && selector.value) return String(selector.value);
    if (document.body && document.body.dataset && document.body.dataset.activeBackend) {
      return String(document.body.dataset.activeBackend);
    }
    if (document.body && document.body.dataset && document.body.dataset.defaultBackend) {
      return String(document.body.dataset.defaultBackend);
    }
    return '';
  }

  function labelForDirection(direction) {
    if (direction === 'local_to_dropbox') return 'Copy Local -> Dropbox';
    return 'Copy Dropbox -> Local';
  }

  function directionsForStatus(status) {
    if (status === 'Local Only') return ['local_to_dropbox'];
    if (status === 'Dropbox Only') return ['dropbox_to_local'];
    if (status === 'Has Diffs') return ['local_to_dropbox', 'dropbox_to_local'];
    return [];
  }

  var gateInputCache = Object.create(null);

  function gateInputForBackend(backendId) {
    if (!backendId) return null;
    var key = String(backendId);
    var cached = gateInputCache[key];
    if (cached && cached.isConnected !== false) return cached;
    var escaped = key.replace(/"/g, '\\"');
    var input = document.querySelector('input[data-write-gate-backend="' + escaped + '"]');
    if (!input) {
      if (key === 'local' && enableToLocal) input = enableToLocal;
      else if (key === 'dropbox' && enableWriteDropbox) input = enableWriteDropbox;
    }
    if (input) gateInputCache[key] = input;
    return input || null;
  }

  function isDestinationGateEnabled(backendId) {
    var input = gateInputForBackend(backendId);
    return !!(input && input.checked);
  }

  function areAllDestinationGatesEnabled(destIds) {
    if (!Array.isArray(destIds) || destIds.length === 0) return false;
    for (var i = 0; i < destIds.length; i += 1) {
      if (!isDestinationGateEnabled(destIds[i])) return false;
    }
    return true;
  }

  function computeRowSyncActions(row, context) {
    if (!row || row.kind !== 'file' || row.ambiguous || row.type_conflict) return [];
    var replicas = row.replicas && typeof row.replicas === 'object' ? row.replicas : null;
    var backends = context && Array.isArray(context.backends) ? context.backends : [];
    if (!replicas || backends.length === 0) return [];
    var defaultBackend = context && context.defaultBackend ? String(context.defaultBackend) : '';
    var localBackend = context && context.localBackend ? String(context.localBackend) : '';
    var equalityGroups = (row.comparison && row.comparison.equality_groups) || {};
    var sources = backends.filter(function (b) {
      if (!b || (b.capabilities ? b.capabilities.readable === false : b.readable === false)) return false;
      var rep = replicas[b.id];
      return !!(rep && rep.state === 'present');
    });
    var destinations = backends.filter(function (b) {
      if (!b || !(b.capabilities ? b.capabilities.writable : b.writable)) return false;
      var rep = replicas[b.id];
      if (rep && (rep.state === 'ambiguous' || rep.state === 'unsupported')) return false;
      return true;
    });
    var actions = [];
    function groupFor(bid) {
      var rep = replicas[bid];
      if (rep && typeof rep.equality_group === 'string' && rep.equality_group) return rep.equality_group;
      if (typeof equalityGroups[bid] === 'string') return equalityGroups[bid];
      var gkeys = Object.keys(equalityGroups);
      for (var i = 0; i < gkeys.length; i += 1) {
        if (Array.isArray(equalityGroups[gkeys[i]]) && equalityGroups[gkeys[i]].indexOf(bid) !== -1) return gkeys[i];
      }
      return '';
    }
    sources.forEach(function (src) {
      var srcGroup = groupFor(src.id);
      destinations.forEach(function (dest) {
        if (src.id === dest.id) return;
        var destRep = replicas[dest.id];
        var destState = destRep && destRep.state ? String(destRep.state) : 'unknown';
        var destGroup = groupFor(dest.id);
        if (destState === 'present' && srcGroup && destGroup && srcGroup === destGroup) {
          return;
        }
        var legacyDirection = '';
        if (defaultBackend === 'dropbox' && localBackend) {
          if (src.id === localBackend && dest.id === 'dropbox') legacyDirection = 'local_to_dropbox';
          else if (src.id === 'dropbox' && dest.id === localBackend) legacyDirection = 'dropbox_to_local';
        }
        var srcName = src.label || src.display_name || src.id;
        var destName = dest.label || dest.display_name || dest.id;
        var destUnresolved = !!UNRESOLVED_DEST_STATES[destState];
        var isOverwrite = destState === 'present';
        var label = destUnresolved
          ? ('Check & Copy ' + srcName + ' -> ' + destName)
          : ('Copy ' + srcName + ' -> ' + destName);
        var destGateEnabled = isDestinationGateEnabled(dest.id);
        actions.push({
          sourceId: src.id,
          destId: dest.id,
          sourceLabel: srcName,
          destLabel: destName,
          label: label,
          legacyDirection: legacyDirection,
          executable: true,
          destState: destState,
          destUnresolved: destUnresolved,
          isOverwrite: isOverwrite,
          gateEnabled: destGateEnabled,
          disabledReason: destGateEnabled ? '' : ('Enable sync to ' + destName + ' first'),
        });
      });
    });
    return actions;
  }

  function renderLegacySyncForms(relPath, kind, directions) {
    var toLocalVal = enableToLocal && enableToLocal.checked ? '1' : '0';
    var writeDropboxVal = enableWriteDropbox && enableWriteDropbox.checked ? '1' : '0';
    return (directions || []).map(function (direction) {
      return '<form class="sync-form" data-sync-direction="' + esc(direction) + '" action="/sync" method="post">' +
        '<input type="hidden" name="path" value="' + esc(relPath) + '">' +
        '<input type="hidden" name="path_schema" value="2">' +
        '<input type="hidden" name="kind" value="' + esc(kind) + '">' +
        '<input type="hidden" name="direction" value="' + esc(direction) + '">' +
        '<input type="hidden" name="enable_to_local" value="' + toLocalVal + '">' +
        '<input type="hidden" name="enable_write_dropbox" value="' + writeDropboxVal + '">' +
        '<button type="submit">' + esc(labelForDirection(direction)) + '</button>' +
        '</form>';
    }).join('');
  }

  function renderGeneralizedFormItem(relPath, opts) {
    var disabledAttr = opts.gateOk ? '' : ' disabled data-base-disabled="1"';
    var titleText = opts.gateOk ? opts.enabledTitle : opts.disabledTitle;
    var destInputs = opts.destIds.map(function (did) {
      return '<input type="hidden" name="dest_backend" value="' + esc(did) + '">';
    }).join('');
    var singleDestAttr = opts.destIds.length === 1 ? 'data-sync-dest="' + esc(opts.destIds[0]) + '" ' : '';
    return '<form class="sync-form row-sync-menu-form' + (opts.extraFormClass || '') + '" data-sync-mode="generalized" ' +
      'data-sync-source="' + esc(opts.sourceId) + '" ' +
      singleDestAttr +
      'data-sync-dests="' + esc(opts.destIds.join(',')) + '" ' +
      'data-sync-unresolved="' + (opts.unresolved ? '1' : '0') + '" ' +
      'action="/sync" method="post">' +
      '<input type="hidden" name="path" value="' + esc(relPath) + '">' +
      '<input type="hidden" name="path_schema" value="2">' +
      '<input type="hidden" name="kind" value="file">' +
      '<input type="hidden" name="source_backend" value="' + esc(opts.sourceId) + '">' +
      destInputs +
      '<button type="submit" class="row-sync-menu-item"' + disabledAttr +
      ' data-enabled-title="' + esc(opts.enabledTitle) + '"' +
      ' data-disabled-title="' + esc(opts.disabledTitle) + '"' +
      ' title="' + esc(titleText) + '">' +
      esc(opts.label) + '</button></form>';
  }

  function renderGeneralizedMenuItem(relPath, item) {
    var gateOk = typeof item.gateEnabled === 'boolean' ? item.gateEnabled : isDestinationGateEnabled(item.destId);
    return renderGeneralizedFormItem(relPath, {
      sourceId: item.sourceId,
      destIds: [item.destId],
      unresolved: !!item.destUnresolved,
      gateOk: gateOk,
      enabledTitle: item.destUnresolved
        ? 'Destination state is ' + item.destState + '; will verify live before writing'
        : item.label,
      disabledTitle: 'Enable sync to ' + item.destLabel + ' first',
      label: item.label,
    });
  }

  function renderMultiTargetMenuItems(relPath, actions) {
    var bySource = {};
    actions.forEach(function (item) {
      if (!bySource[item.sourceId]) {
        bySource[item.sourceId] = { sourceLabel: item.sourceLabel, items: [] };
      }
      bySource[item.sourceId].items.push(item);
    });
    var html = '';
    Object.keys(bySource).forEach(function (srcId) {
      var group = bySource[srcId];
      if (group.items.length < 2) return;
      var destIds = group.items.map(function (it) { return it.destId; });
      var destLabels = group.items.map(function (it) { return it.destLabel; });
      html += renderGeneralizedFormItem(relPath, {
        extraFormClass: ' row-sync-menu-multi',
        sourceId: srcId,
        destIds: destIds,
        unresolved: group.items.some(function (it) { return it.destUnresolved; }),
        gateOk: group.items.every(function (it) {
          return typeof it.gateEnabled === 'boolean' ? it.gateEnabled : isDestinationGateEnabled(it.destId);
        }),
        enabledTitle: 'Copy ' + group.sourceLabel + ' to ' + destLabels.join(', '),
        disabledTitle: 'Enable write gates for ' + destLabels.join(' & ') + ' first',
        label: 'Copy ' + group.sourceLabel + ' -> All (' + destLabels.join(' + ') + ')',
      });
    });
    return html;
  }

  function preferredHashDiffTargetBackend(context) {
    var active = (context && context.activeBackend) ? String(context.activeBackend) : currentActiveBackend();
    var backends = context && Array.isArray(context.backends) ? context.backends : [];
    var localId = context && context.localBackend ? String(context.localBackend) : 'local';
    if (active && active !== localId) return active;
    for (var i = 0; i < backends.length; i += 1) {
      if (backends[i] && backends[i].id === 'dropbox' && !backends[i].is_local) return 'dropbox';
    }
    for (var j = 0; j < backends.length; j += 1) {
      if (backends[j] && !backends[j].is_local && backends[j].id) return String(backends[j].id);
    }
    return 'dropbox';
  }

  function hashDiffCacheKey(relPath, targetBackend) {
    return String(targetBackend || 'dropbox') + '|' + String(relPath || '');
  }

  function formatHashDiffBadge(result) {
    if (!result) return '';
    var state = String(result.diff_state || 'error');
    var cls = 'row-hash-diff-badge';
    var label = state;
    if (state === 'match') {
      cls += ' is-match';
      label = 'Match';
    } else if (state === 'hash_mismatch') {
      cls += ' is-mismatch';
      label = 'Hash Mismatch';
    } else if (state === 'size_mismatch') {
      cls += ' is-mismatch';
      label = 'Size Mismatch';
    } else if (state === 'local_missing') {
      cls += ' is-missing';
      label = 'No Local';
    } else if (state === 'remote_missing') {
      cls += ' is-missing';
      label = 'No Remote';
    } else if (state === 'unsupported') {
      cls += ' is-missing';
      label = 'No Hash';
    } else {
      cls += ' is-error';
      label = 'Error';
    }
    var tipParts = [];
    if (result.target_label || result.target_backend) tipParts.push('Target: ' + (result.target_label || result.target_backend));
    if (result.algorithm) tipParts.push('Alg: ' + result.algorithm);
    if (result.local_size != null || result.remote_size != null) {
      tipParts.push('Size L/R: ' + String(result.local_size) + ' / ' + String(result.remote_size));
    }
    if (result.local_hash) tipParts.push('Local: ' + result.local_hash);
    if (result.remote_hash) tipParts.push('Remote: ' + result.remote_hash);
    if (result.error) tipParts.push(String(result.error));
    return '<span class="' + cls + '" data-hash-diff-state="' + esc(state) + '" title="' + esc(tipParts.join(' | ')) + '">' + esc(label) + '</span>';
  }

  function renderHashDiffControl(relPath, context) {
    if (!hashDiffDebugEnabled) return '';
    var targetBackend = preferredHashDiffTargetBackend(context);
    var cached = hashDiffResultsByKey[hashDiffCacheKey(relPath, targetBackend)] || null;
    return '<span class="row-hash-diff-wrap" data-hash-diff-wrap>' +
      '<button type="button" class="row-hash-diff-btn" data-hash-diff-path="' + esc(relPath) + '" data-hash-diff-backend="' + esc(targetBackend) + '" title="Compare local file binary hash against ' + esc(targetBackend) + '">Check Diff</button>' +
      formatHashDiffBadge(cached) +
      '</span>';
  }

  function setHashDiffEnabled(enabled) {
    var next = arguments.length === 0 ? true : Boolean(enabled);
    hashDiffDebugEnabled = next;
    if (typeof document !== 'undefined' && document.body && document.body.dataset) {
      document.body.dataset.hashDiffDebug = next ? '1' : '0';
    }
    if (typeof window !== 'undefined' && window.DropboxBrowseClient && typeof window.DropboxBrowseClient.rerenderCurrentRows === 'function') {
      window.DropboxBrowseClient.rerenderCurrentRows();
    }
    return hashDiffDebugEnabled;
  }

  function isHashDiffEnabled() {
    return hashDiffDebugEnabled;
  }

  function renderCell(relPath, kind, status, row, context) {
    if (kind !== 'file') return '';
    var hashDiffHtml = renderHashDiffControl(relPath, context);
    var backends = context && Array.isArray(context.backends) ? context.backends : [];
    var hasLegacyPair = !!(context && context.defaultBackend === 'dropbox' && context.localBackend);
    var isLegacyOnly = !row || !row.replicas || (backends.length === 2 && hasLegacyPair);
    if (isLegacyOnly && (!row || !row.replicas)) {
      return renderLegacySyncForms(relPath, kind, directionsForStatus(status)) + hashDiffHtml;
    }
    var actions = computeRowSyncActions(row, context);
    if (!actions.length) return hashDiffHtml;
    if (isLegacyOnly) {
      var legacyOnlyDirs = actions
        .filter(function (item) { return item.legacyDirection; })
        .map(function (item) { return item.legacyDirection; });
      if (legacyOnlyDirs.length === actions.length) {
        return renderLegacySyncForms(relPath, kind, legacyOnlyDirs) + hashDiffHtml;
      }
    }
    var menuItems = actions.map(function (item) {
      return renderGeneralizedMenuItem(relPath, item);
    }).join('') + renderMultiTargetMenuItems(relPath, actions);
    return '<div class="row-sync-menu" data-row-sync-menu>' +
      '<button type="button" class="row-sync-menu-trigger" aria-expanded="false" aria-haspopup="menu" title="Available sync targets">Sync &#9662;</button>' +
      '<div class="ui-popover row-sync-menu-popover hidden" role="menu" hidden>' + menuItems + '</div>' +
      '</div>' + hashDiffHtml;
  }

  window.SyncControls = {
    renderCell: renderCell,
    isDestinationGateEnabled: isDestinationGateEnabled,
    computeRowSyncActions: computeRowSyncActions,
    applyToggle: applyToggle,
    setHashDiffEnabled: setHashDiffEnabled,
    isHashDiffEnabled: isHashDiffEnabled,
  };
  window.DropboxBrowseDebug = Object.assign(window.DropboxBrowseDebug || {}, {
    setHashDiffEnabled: setHashDiffEnabled,
    isHashDiffEnabled: isHashDiffEnabled,
    enableHashDiff: function () { return setHashDiffEnabled(true); },
    disableHashDiff: function () { return setHashDiffEnabled(false); },
  });
  window.enableHashDiffCheck = function (enabled) {
    return setHashDiffEnabled(arguments.length === 0 ? true : Boolean(enabled));
  };

  function applySyncBusyState() {
    var busy = syncBusyCount > 0;
    document.querySelectorAll('.sync-form button, .batch-sync, #batch-confirm-run, #batch-confirm-cancel, .batch-sync-gen').forEach(function (button) {
      var baseDisabled = button.getAttribute('data-base-disabled') === '1';
      button.disabled = busy || baseDisabled;
    });
  }

  function setSyncBusy(busy) {
    syncBusyCount = busy ? (syncBusyCount + 1) : Math.max(0, syncBusyCount - 1);
    applySyncBusyState();
  }

  function setBaseDisabled(button, disabled) {
    if (!button) return;
    button.setAttribute('data-base-disabled', disabled ? '1' : '0');
    applySyncBusyState();
  }

  function clearActiveSyncForm() {
    if (!activeSyncForm) return;
    activeSyncForm.removeAttribute('data-sync-running');
    activeSyncForm = null;
  }

  var cancellingOpId = '';

  function setActiveOpId(opId) {
    activeOpId = opId ? String(opId) : '';
    if (!activeOpId) {
      cancellingOpId = '';
    }
    if (!cancelBtn) return;
    if (activeOpId) {
      cancelBtn.hidden = false;
      cancelBtn.classList.remove('hidden');
      cancelBtn.disabled = (cancellingOpId === activeOpId);
    } else {
      cancelBtn.hidden = true;
      cancelBtn.classList.add('hidden');
      cancelBtn.disabled = true;
    }
  }

  function syncGeneralizedBatchDestStates() {
    if (!genBatchMenu) return;
    var srcId = genBatchSource ? String(genBatchSource.value || '') : '';
    var anyCheckedEnabled = false;
    var visibleCount = 0;
    genBatchMenu.querySelectorAll('.gen-batch-dest-checkbox').forEach(function (cb) {
      var bid = String(cb.value || '');
      var rowEl = cb.closest('[data-gen-dest-row]');
      var isSelf = bid === srcId;
      var gateOk = isDestinationGateEnabled(bid);
      var hideRow = isSelf || !gateOk;
      if (rowEl) {
        rowEl.hidden = hideRow;
        rowEl.classList.toggle('hidden', hideRow);
        rowEl.removeAttribute('title');
      }
      if (hideRow) {
        cb.checked = false;
        cb.disabled = true;
      } else {
        visibleCount += 1;
        cb.disabled = false;
        if (cb.checked) anyCheckedEnabled = true;
      }
    });
    var emptyEl = genBatchMenu.querySelector('[data-gen-dests-empty]');
    if (emptyEl) {
      emptyEl.hidden = visibleCount > 0;
      emptyEl.classList.toggle('hidden', visibleCount > 0);
    }
    if (genBatchPlanBtn) {
      setBaseDisabled(genBatchPlanBtn, !srcId || !anyCheckedEnabled);
    }
  }

  function applyToggle() {
    var toLocal = !!(enableToLocal && enableToLocal.checked);
    var writeDropbox = !!(enableWriteDropbox && enableWriteDropbox.checked);
    var enabledCount = 0;
    document.querySelectorAll('input[type="checkbox"][data-write-gate-backend]').forEach(function (cb) {
      if (cb.checked) enabledCount += 1;
    });
    if (overflowToggle) {
      overflowToggle.textContent = enabledCount > 0
        ? ('Allow Sync (' + enabledCount + ') \u25BE')
        : 'Allow Sync \u25BE';
      overflowToggle.classList.toggle('is-active', enabledCount > 0);
    }
    document.body.classList.toggle('sync-to-local-enabled', toLocal);
    document.body.classList.toggle('sync-to-dropbox-enabled', writeDropbox);
    document.querySelectorAll('input[name="enable_to_local"]').forEach(function (input) {
      input.value = toLocal ? '1' : '0';
    });
    document.querySelectorAll('input[name="enable_write_dropbox"]').forEach(function (input) {
      input.value = writeDropbox ? '1' : '0';
    });
    document.querySelectorAll('.row-sync-menu-form').forEach(function (form) {
      var btn = form.querySelector('button[type="submit"]');
      if (!btn) return;
      var destCsv = form.getAttribute('data-sync-dests') || form.getAttribute('data-sync-dest') || '';
      var gateOk = areAllDestinationGatesEnabled(destCsv.split(',').filter(Boolean));
      btn.setAttribute('data-base-disabled', gateOk ? '0' : '1');
      btn.disabled = syncBusyCount > 0 || !gateOk;
      var nextTitle = btn.getAttribute(gateOk ? 'data-enabled-title' : 'data-disabled-title');
      if (nextTitle) btn.setAttribute('title', nextTitle);
    });
    syncGeneralizedBatchDestStates();
  }

  // Dynamic destination write gates (all non-legacy gates start off by default).
  document.querySelectorAll('input[data-write-gate-backend]').forEach(function (input) {
    if (input === enableToLocal || input === enableWriteDropbox) return;
    input.checked = false;
    input.addEventListener('change', applyToggle);
  });

  var overflowToggle = document.getElementById('sync-gates-overflow-toggle');
  var overflowMenu = document.getElementById('sync-gates-overflow-menu');

  function closePopover(panel) {
    if (window.UIPopover && typeof window.UIPopover.close === 'function') {
      window.UIPopover.close(panel);
      return;
    }
    if (!panel) return;
    panel.hidden = true;
    panel.classList.add('hidden');
  }

  function closeAllPopovers() {
    if (window.UIPopover && typeof window.UIPopover.closeAll === 'function') {
      window.UIPopover.closeAll();
    }
  }

  function isPopoverOpen(panel) {
    if (window.UIPopover && typeof window.UIPopover.isOpen === 'function') {
      return window.UIPopover.isOpen(panel);
    }
    return !!(panel && !panel.hidden && !panel.classList.contains('hidden'));
  }

  function openPopover(options) {
    if (!options || !options.panel || !options.trigger) return;
    if (window.UIPopover && typeof window.UIPopover.open === 'function') {
      window.UIPopover.open(options);
      return;
    }
    options.panel.hidden = false;
    options.panel.classList.remove('hidden');
    options.trigger.setAttribute('aria-expanded', 'true');
  }

  function setMenuPopoverOpen(toggle, menu, open, align, focusPanel, beforeOpen) {
    if (!toggle || !menu) return;
    if (!open) {
      closePopover(menu);
      toggle.setAttribute('aria-expanded', 'false');
      return;
    }
    if (typeof beforeOpen === 'function') beforeOpen();
    openPopover({
      panel: menu,
      trigger: toggle,
      align: align || 'start',
      portal: true,
      focusPanel: !!focusPanel,
    });
  }

  function bindPopoverToggle(toggle, menu, align, beforeOpen) {
    if (!toggle || !menu) return;
    toggle.addEventListener('click', function (event) {
      event.stopPropagation();
      setMenuPopoverOpen(toggle, menu, !isPopoverOpen(menu), align, event.detail === 0, beforeOpen);
    });
  }

  bindPopoverToggle(overflowToggle, overflowMenu, 'end');

  function prepareGenBatchMenu() {
    var active = currentActiveBackend();
    if (genBatchSource && active) {
      for (var i = 0; i < genBatchSource.options.length; i += 1) {
        if (genBatchSource.options[i].value === active) {
          genBatchSource.value = active;
          break;
        }
      }
    }
    syncGeneralizedBatchDestStates();
  }
  bindPopoverToggle(genBatchToggle, genBatchMenu, 'start', prepareGenBatchMenu);
  if (genBatchToggle && genBatchMenu) {
    if (genBatchSource) {
      genBatchSource.addEventListener('change', function () {
        syncGeneralizedBatchDestStates();
        if (window.UIPopover && typeof window.UIPopover.reposition === 'function') {
          window.UIPopover.reposition();
        }
      });
    }
    genBatchMenu.addEventListener('change', function (event) {
      if (event.target && event.target.classList && event.target.classList.contains('gen-batch-dest-checkbox')) {
        syncGeneralizedBatchDestStates();
      }
    });
  }

  function closeAllRowSyncMenus() {
    if (window.UIPopover && typeof window.UIPopover.getActive === 'function') {
      var active = window.UIPopover.getActive();
      if (active && active.panel && active.panel.classList && active.panel.classList.contains('row-sync-menu-popover')) {
        window.UIPopover.close(active.panel);
      }
    }
    document.querySelectorAll('.row-sync-menu-popover:not(.hidden)').forEach(function (popover) {
      popover.hidden = true;
      popover.classList.add('hidden');
      var trigger = popover.parentElement && popover.parentElement.querySelector('.row-sync-menu-trigger');
      if (trigger) trigger.setAttribute('aria-expanded', 'false');
    });
  }

  bindPopoverToggle(folderOpenToggle, folderOpenMenu, 'start');
  if (folderOpenToggle && folderOpenMenu) {
    folderOpenMenu.addEventListener('click', function (event) {
      var linkEl = event.target && event.target.closest ? event.target.closest('a.folder-open-item') : null;
      if (linkEl) {
        setMenuPopoverOpen(folderOpenToggle, folderOpenMenu, false);
        return;
      }
      var openBtn = event.target && event.target.closest ? event.target.closest('button.open-local-explorer') : null;
      if (openBtn) {
        var rel = openBtn.getAttribute('data-open-local-rel') || '';
        setMenuPopoverOpen(folderOpenToggle, folderOpenMenu, false);
        fetch('/open-local-folder', {
          method: 'POST',
          body: formBody({ path: rel }),
        }).catch(function () {});
      }
    });
  }

  document.addEventListener('click', function (event) {
    var trigger = event.target && event.target.closest ? event.target.closest('.row-sync-menu-trigger') : null;
    if (trigger) {
      event.preventDefault();
      event.stopPropagation();
      // Check active popover by trigger first so toggling closed works even under
      // body-portal fallback where the popover is temporarily outside `.row-sync-menu`.
      if (window.UIPopover && typeof window.UIPopover.getActive === 'function') {
        var active = window.UIPopover.getActive();
        if (active && active.trigger === trigger) {
          closePopover(active.panel);
          return;
        }
      }
      var wrapper = trigger.closest('.row-sync-menu');
      var popover = wrapper && wrapper.querySelector('.row-sync-menu-popover');
      if (!popover) return;
      if (isPopoverOpen(popover)) {
        closePopover(popover);
        return;
      }
      applyToggle();
      openPopover({
        panel: popover,
        trigger: trigger,
        align: 'end',
        portal: false,
        focusPanel: event.detail === 0,
      });
      return;
    }
  });

  if (enableToLocal) {
    enableToLocal.checked = Settings.get('sync-enable-to-local', false);
    enableToLocal.addEventListener('change', function () {
      Settings.set('sync-enable-to-local', enableToLocal.checked);
      applyToggle();
    });
  }
  if (enableWriteDropbox) {
    enableWriteDropbox.checked = Settings.get('sync-enable-write-dropbox', false);
    enableWriteDropbox.addEventListener('change', function () {
      Settings.set('sync-enable-write-dropbox', enableWriteDropbox.checked);
      applyToggle();
    });
  }
  applyToggle();

  if (hide) {
    hide.addEventListener('click', function () {
      popup.classList.add('hidden');
    });
  }

  if (cancelBtn) {
    cancelBtn.addEventListener('click', function () {
      var opToCancel = activeOpId;
      if (!opToCancel || cancellingOpId === opToCancel) return;
      cancellingOpId = opToCancel;
      cancelBtn.disabled = true;
      fetch('/sync-cancel', { method: 'POST', body: formBody({ id: opToCancel }) })
        .then(function (r) {
          if (!r.ok && activeOpId === opToCancel) {
            cancellingOpId = '';
            cancelBtn.disabled = false;
          }
        })
        .catch(function () {
          if (activeOpId === opToCancel) {
            cancellingOpId = '';
            cancelBtn.disabled = false;
          }
        });
    });
  }

  function showPopup(text, cmd) {
    popupGeneration += 1;
    if (!popup) return;
    popup.classList.remove('hidden');
    message.textContent = text;
    command.textContent = cmd || '';
    bar.className = 'running';
    bar.style.background = '#174a7c';
    bar.style.marginLeft = '';
    bar.style.width = '';
  }

  function finishPopup(text, cmd, ok) {
    setActiveOpId('');
    if (!popup) return;
    popup.classList.remove('hidden');
    message.textContent = text;
    command.textContent = cmd || '';
    bar.className = '';
    bar.style.marginLeft = '0';
    bar.style.width = '100%';
    bar.style.background = ok ? '#17633a' : '#8a1f1f';
  }

  function finishPopupTemporary(text, cmd, ok) {
    finishPopup(text, cmd, ok);
    hidePopupLater(POPUP_SUCCESS_HIDE_MS);
  }

  function hidePopupLater(delayMs) {
    var generation = popupGeneration;
    setTimeout(function () {
      if (!popup || generation !== popupGeneration) return;
      popup.classList.add('hidden');
    }, delayMs);
  }

  function clientBrowseRefreshAvailable() {
    var client = window.DropboxBrowseClient;
    return !!(
      document.body &&
      document.body.dataset.clientRender === '1' &&
      client &&
      typeof client.refreshCurrentFolderInPlace === 'function'
    );
  }

  function refreshAfterSync(context, ok) {
    if (!clientBrowseRefreshAvailable()) {
      setTimeout(function () { window.location.reload(); }, SERVER_RENDER_RELOAD_DELAY_MS);
      return;
    }
    var refresh;
    try {
      refresh = window.DropboxBrowseClient.refreshCurrentFolderInPlace({
        expectedPath: context && typeof context.folderPath === 'string' ? context.folderPath : undefined,
        expectedBackend: context && typeof context.expectedBackend === 'string' && context.expectedBackend ? context.expectedBackend : undefined,
        revealPath: context && context.path ? context.path : '',
      });
    } catch (_error) {
      window.location.reload();
      return;
    }
    var generation = popupGeneration;
    Promise.resolve(refresh).then(function (refreshed) {
      if (refreshed === false) {
        if (document.body.dataset.browseInPlaceRefresh === 'error' &&
            (!context || context.folderPath === (pageState.currentFolderPath || '')) &&
            (!context || !context.expectedBackend || context.expectedBackend === currentActiveBackend())) {
          if (message && generation === popupGeneration) {
            message.textContent += ' (the folder listing could not be refreshed; statuses shown may be out of date)';
          }
          return;
        }
        if (ok) hidePopupLater(POPUP_SUCCESS_HIDE_MS);
        return;
      }
      if (ok) hidePopupLater(POPUP_SUCCESS_HIDE_MS);
    }, function () {});
  }

  function gateParams() {
    var result = {
      enable_to_local: enableToLocal && enableToLocal.checked ? '1' : '0',
      enable_write_dropbox: enableWriteDropbox && enableWriteDropbox.checked ? '1' : '0'
    };
    document.querySelectorAll('input[data-write-gate-backend]').forEach(function (input) {
      var bid = input.getAttribute('data-write-gate-backend') || '';
      if (bid) {
        result['enable_write_' + bid] = input.checked ? '1' : '0';
      }
    });
    return result;
  }

  function formBody(fields) {
    var params = new URLSearchParams();
    Object.keys(fields).forEach(function (key) {
      var val = fields[key];
      if (Array.isArray(val)) {
        val.forEach(function (entry) { params.append(key, String(entry)); });
      } else if (val !== undefined && val !== null) {
        params.set(key, String(val));
      }
    });
    if (Object.prototype.hasOwnProperty.call(fields, 'path')) params.set('path_schema', '2');
    return params;
  }

  function parseDownloadFilename(contentDisposition, fallback) {
    if (contentDisposition) {
      var quoted = /filename="([^"]+)"/i.exec(contentDisposition);
      if (quoted && quoted[1]) return quoted[1];
      var bare = /filename=([^;\s]+)/i.exec(contentDisposition);
      if (bare && bare[1]) return bare[1];
    }
    return fallback || 'delete-local-only.bat';
  }

  function downloadLocalOnlyDeleteBat() {
    if (syncBusyCount > 0) return;
    setMenuPopoverOpen(folderOpenToggle, folderOpenMenu, false);
    setSyncBusy(true);
    var relPath = pageState.currentFolderPath || '';
    var recursive = batchRecursive && batchRecursive.checked ? '1' : '0';
    showPopup('Generating delete script', relPath ? ('Scanning ' + relPath + '...') : 'Scanning current folder...');
    fetch('/local-only-delete-bat', {
      method: 'POST',
      body: formBody({
        path: relPath,
        recursive: recursive,
        enable_to_local: '1',
      }),
    })
      .then(function (r) {
        if (!r.ok) {
          return parseErrorText(r).then(function (info) {
            throw new Error(info.message || 'Could not generate delete script');
          });
        }
        var filename = parseDownloadFilename(r.headers.get('Content-Disposition'), 'delete-local-only.bat');
        var fileCount = r.headers.get('X-Local-Only-File-Count');
        return r.arrayBuffer().then(function (buf) {
          return { buf: buf, filename: filename, fileCount: fileCount };
        });
      })
      .then(function (result) {
        var blob = new Blob([result.buf], { type: 'text/plain;charset=utf-8' });
        var blobUrl = URL.createObjectURL(blob);
        var link = document.createElement('a');
        link.href = blobUrl;
        link.download = result.filename;
        link.style.display = 'none';
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        setTimeout(function () { URL.revokeObjectURL(blobUrl); }, 1500);
        setSyncBusy(false);
        var countNum = Number(result.fileCount);
        var countNote = isFinite(countNum)
          ? (' (' + countNum + ' local-only ' + (countNum === 1 ? 'file' : 'files') + ')')
          : '';
        finishPopupTemporary(
          'Downloaded ' + result.filename + countNote,
          'Review the downloaded .bat before running it.',
          true,
        );
      })
      .catch(function (err) {
        setSyncBusy(false);
        finishPopup(err && err.message ? err.message : 'Could not generate delete script', '', false);
      });
  }

  function groupTitle(key) {
    if (key === 'local_dir_to_dropbox') return 'Create Dropbox Folders';
    if (key === 'local_to_dropbox') return 'Copy Local -> Dropbox';
    if (key === 'dropbox_dir_to_local') return 'Create Local Folders';
    if (key === 'dropbox_to_local') return 'Copy Dropbox -> Local';
    return key;
  }

  function renderPlan(plan) {
    if (plan && plan.generalized) {
      var srcLabel = (plan.source_backend && plan.source_backend.label) || '';
      var destLabels = Array.isArray(plan.dest_backends)
        ? plan.dest_backends.map(function (d) { return d.label || d.id; }).join(', ')
        : '';
      var summaryParts = [
        'Source: ' + srcLabel + ' -> ' + destLabels,
        plan.total + ' item(s)',
      ];
      if (plan.overwrite_count > 0) {
        summaryParts.push(plan.overwrite_count + ' overwrite(s)');
      }
      if (plan.skipped_matches > 0) {
        summaryParts.push(plan.skipped_matches + ' matching skipped');
      }
      batchSummary.textContent = summaryParts.join(' | ');
      var html = '';
      (plan.targets || []).forEach(function (target) {
        html += '<h3>Target: ' + esc(target.label || target.dest_backend) + ' (' + esc(target.total) + ')</h3>';
        html += '<p class="batch-target-summary">' +
          esc(target.create_count) + ' new file(s), ' +
          esc(target.overwrite_count) + ' overwrite(s), ' +
          esc(target.dir_count) + ' folder(s)</p>';
        if (target.operations && target.operations.length) {
          html += '<ul>';
          target.operations.forEach(function (op) {
            var tag = op.kind === 'dir_copy'
              ? ' <span>(folder)</span>'
              : (op.overwrite ? '<span class="batch-overwrite-tag">OVERWRITE</span>' : '');
            html += '<li>' + esc(op.path) + tag + '</li>';
          });
          html += '</ul>';
        } else {
          html += '<p>No changes needed for this target.</p>';
        }
      });
      batchList.innerHTML = html || '<p>No items will be changed.</p>';
      setBaseDisabled(batchRun, !plan.total);
      return;
    }
    batchSummary.textContent = plan.total + ' item(s) will be affected.';
    var html = '';
    ['local_dir_to_dropbox', 'local_to_dropbox', 'dropbox_dir_to_local', 'dropbox_to_local'].forEach(function (key) {
      var items = (plan.groups && plan.groups[key]) || [];
      if (!items.length) return;
      html += '<h3>' + esc(groupTitle(key)) + ' (' + items.length + ')</h3><ul>';
      items.forEach(function (item) {
        html += '<li>' + esc(item.path) + '</li>';
      });
      html += '</ul>';
    });
    batchList.innerHTML = html || '<p>No items will be changed.</p>';
    setBaseDisabled(batchRun, !plan.total);
  }

  function parseErrorText(response) {
    return response.text().then(function (text) {
      var parsed = null;
      var msg = '';
      try {
        parsed = JSON.parse(text);
        msg = parsed && (parsed.error || parsed.message) ? String(parsed.error || parsed.message) : '';
      } catch (_e) {
        var trimmed = (text || '').trim();
        if (trimmed && /^<(!doctype|html)/i.test(trimmed) && typeof DOMParser === 'function') {
          var doc = new DOMParser().parseFromString(trimmed, 'text/html');
          var para = doc && doc.querySelector('p');
          msg = (para && para.textContent ? para.textContent : (doc && doc.body ? doc.body.textContent : '')).trim();
        } else {
          msg = trimmed;
        }
      }
      return { parsed: parsed, message: msg };
    });
  }

  function pollPlanStatus(id, fields, confirmEndpoint) {
    fetch('/sync-status?id=' + encodeURIComponent(id))
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var progressText = data.current && data.total ? '[' + data.current + '/' + data.total + '] ' : '';
        message.textContent = progressText + (data.message || 'Batch planning');
        command.textContent = data.command || data.label || ('Preparing scan for ' + (fields.path || '/'));
        if (data.status === 'complete') {
          if (!data.plan || !data.plan_token) throw new Error('Batch plan response was incomplete');
          pendingBatch = Object.assign({}, fields, { plan_token: data.plan_token });
          pendingConfirmAction = confirmEndpoint || '/sync-batch';
          closeAllPopovers();
          renderPlan(data.plan);
          batchConfirm.classList.remove('hidden');
          finishPopup(data.message || 'Batch plan complete', data.command || data.label || '', true);
          setSyncBusy(false);
          return;
        }
        if (data.status === 'error') {
          finishPopup(data.message || 'Batch plan failed', data.command || data.label || '', false);
          setSyncBusy(false);
          return;
        }
        setTimeout(function () { pollPlanStatus(id, fields, confirmEndpoint); }, 300);
      })
      .catch(function (err) {
        finishPopup(err.message || 'Batch plan failed', '', false);
        setSyncBusy(false);
      });
  }

  function startSyncPlan(fields, popupTitle, popupCmd, startErrMsg, failErrMsg) {
    setSyncBusy(true);
    showPopup(popupTitle, popupCmd);
    fetch('/sync-batch-plan', { method: 'POST', body: formBody(fields) })
      .then(function (r) {
        if (!r.ok) {
          return parseErrorText(r).then(function (info) {
            throw new Error(info.message || startErrMsg);
          });
        }
        return r.json();
      })
      .then(function (payload) {
        pollPlanStatus(payload.id, fields);
      })
      .catch(function (err) {
        finishPopup(err.message || failErrMsg, '', false);
        setSyncBusy(false);
      });
  }

  function openBatchConfirm(action) {
    var fields = Object.assign({}, gateParams(), {
      path: pageState.currentFolderPath || '',
      action: action,
      recursive: batchRecursive && batchRecursive.checked ? '1' : '0',
    });
    startSyncPlan(
      fields,
      'Batch planning',
      'Preparing recursive scan for ' + (fields.path || '/'),
      'Could not start batch plan',
      'Batch plan failed',
    );
  }

  function openGeneralizedPlan(fields) {
    startSyncPlan(
      fields,
      'Sync planning',
      'Resolving live state for ' + (fields.path || '/'),
      'Could not start sync plan',
      'Sync plan failed',
    );
  }

  function pollStatus(id, context) {
    setActiveOpId(id);
    fetch('/sync-status?id=' + encodeURIComponent(id))
      .then(function (r) { return r.json(); })
      .then(function (data) {
        command.textContent = data.command || data.label || '';
        if (data.status === 'complete') {
          clearActiveSyncForm();
          setSyncBusy(false);
          var msg = data.message || 'Sync complete';
          var ok = !(data.errors && data.errors.length);
          if (!ok) msg += ': ' + data.errors.join('; ');
          finishPopup(msg, data.command || data.label || '', ok);
          refreshAfterSync(context, ok);
          return;
        }
        if (data.status === 'cancelled') {
          clearActiveSyncForm();
          setSyncBusy(false);
          finishPopup(data.message || 'Sync cancelled', data.command || data.label || '', false);
          refreshAfterSync(context, false);
          return;
        }
        if (data.status === 'error') {
          clearActiveSyncForm();
          setSyncBusy(false);
          finishPopup(data.message || 'Sync failed', data.command || data.label || '', false);
          refreshAfterSync(context, false);
          return;
        }
        var progressText = data.current && data.total ? '[' + data.current + '/' + data.total + '] ' : '';
        message.textContent = progressText + (data.message || 'Sync running');
        setTimeout(function () { pollStatus(id, context); }, 800);
      })
      .catch(function () { setTimeout(function () { pollStatus(id, context); }, 1500); });
  }

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form || !form.classList || !form.classList.contains('sync-form')) return;
    event.preventDefault();
    if (syncBusyCount > 0) return;
    if (form.getAttribute('data-sync-running') === '1') return;

    var mode = form.getAttribute('data-sync-mode') || '';
    var folderPath = pageState.currentFolderPath || '';
    var activeBackend = currentActiveBackend();

    if (mode === 'generalized') {
      closeAllRowSyncMenus();
      var sourceId = form.getAttribute('data-sync-source') || '';
      var destCsv = form.getAttribute('data-sync-dests') || form.getAttribute('data-sync-dest') || '';
      var destIds = destCsv.split(',').filter(Boolean);
      if (!sourceId || !destIds.length || !areAllDestinationGatesEnabled(destIds)) return;
      var formData = new FormData(form);
      var relPath = String(formData.get('path') || '');
      var unresolved = form.getAttribute('data-sync-unresolved') === '1';
      var gates = gateParams();
      if (unresolved) {
        openGeneralizedPlan(Object.assign({}, gates, {
          path: relPath,
          action: 'copy_all',
          kind: 'file',
          recursive: '0',
          source_backend: sourceId,
          dest_backend: destIds,
          _expected_backend: activeBackend,
          _folder_path: folderPath,
        }));
        return;
      }
      activeSyncForm = form;
      activeSyncForm.setAttribute('data-sync-running', '1');
      setSyncBusy(true);
      var cmd = 'Copy ' + sourceId + ' -> ' + destIds.join(', ') + ': ' + relPath;
      var context = { folderPath: folderPath, path: relPath, expectedBackend: activeBackend };
      var reqFields = Object.assign({}, gates, {
        path: relPath,
        kind: 'file',
        source_backend: sourceId,
        dest_backend: destIds,
      });
      showPopup('Sync running', cmd);
      fetch('/sync', { method: 'POST', body: formBody(reqFields) })
        .then(function (r) {
          if (r.status === 409) {
            return parseErrorText(r).then(function (info) {
              if (info.parsed && info.parsed.code === 'overwrite_confirmation_required' && info.parsed.confirm_token && info.parsed.plan) {
                clearActiveSyncForm();
                setSyncBusy(false);
                pendingBatch = Object.assign({}, reqFields, {
                  confirm_token: info.parsed.confirm_token,
                  _expected_backend: activeBackend,
                  _folder_path: folderPath,
                });
                pendingConfirmAction = '/sync';
                closeAllPopovers();
                renderPlan(info.parsed.plan);
                batchConfirm.classList.remove('hidden');
                finishPopup('Overwrite confirmation required', cmd, true);
                return null;
              }
              throw new Error(info.message || 'Sync conflict');
            });
          }
          if (!r.ok) {
            return parseErrorText(r).then(function (info) {
              throw new Error(info.message || 'Sync request failed');
            });
          }
          return r.json();
        })
        .then(function (payload) {
          if (!payload) return;
          pollStatus(payload.id, context);
        })
        .catch(function (err) {
          clearActiveSyncForm();
          setSyncBusy(false);
          finishPopup(err.message || 'Sync failed', cmd, false);
        });
      return;
    }

    var direction = form.getAttribute('data-sync-direction') || '';
    if (direction === 'local_to_dropbox' && (!enableWriteDropbox || !enableWriteDropbox.checked)) return;
    if (direction === 'dropbox_to_local' && (!enableToLocal || !enableToLocal.checked)) return;
    applyToggle();
    activeSyncForm = form;
    activeSyncForm.setAttribute('data-sync-running', '1');
    setSyncBusy(true);
    var data = new FormData(form);
    var legacyCmd = labelForDirection(data.get('direction')) + ': ' + data.get('path');
    var legacyContext = { folderPath: folderPath, path: String(data.get('path') || ''), expectedBackend: activeBackend };
    showPopup('Sync running', legacyCmd);
    fetch('/sync', {
      method: 'POST',
      body: new URLSearchParams(data)
    })
      .then(function (r) {
        if (!r.ok) throw new Error('Sync request failed');
        return r.json();
      })
      .then(function (payload) { pollStatus(payload.id, legacyContext); })
      .catch(function (err) {
        clearActiveSyncForm();
        setSyncBusy(false);
        finishPopup(err.message || 'Sync failed', legacyCmd, false);
      });
  });

  if (genBatchPlanBtn) {
    genBatchPlanBtn.addEventListener('click', function () {
      if (syncBusyCount > 0) return;
      var srcId = genBatchSource ? String(genBatchSource.value || '') : '';
      var destIds = [];
      if (genBatchMenu) {
        genBatchMenu.querySelectorAll('.gen-batch-dest-checkbox:checked').forEach(function (cb) {
          if (!cb.disabled && cb.value) destIds.push(String(cb.value));
        });
      }
      if (!srcId || !destIds.length || !areAllDestinationGatesEnabled(destIds)) return;
      setMenuPopoverOpen(genBatchToggle, genBatchMenu, false);
      var gates = gateParams();
      openGeneralizedPlan(Object.assign({}, gates, {
        path: pageState.currentFolderPath || '',
        action: 'copy_all',
        kind: 'folder',
        recursive: batchRecursive && batchRecursive.checked ? '1' : '0',
        source_backend: srcId,
        dest_backend: destIds,
        _expected_backend: currentActiveBackend(),
        _folder_path: pageState.currentFolderPath || '',
      }));
    });
  }

  document.addEventListener('click', function (event) {
    var target = event.target;
    var deleteBatBtn = target && target.closest ? target.closest('button[data-batch-action="download_local_only_delete_bat"]') : null;
    if (deleteBatBtn) {
      if (deleteBatBtn.disabled) return;
      downloadLocalOnlyDeleteBat();
      return;
    }
    var button = target;
    if (!button || !button.classList || !button.classList.contains('batch-sync')) return;
    if (syncBusyCount > 0 || button.disabled) return;
    var action = button.getAttribute('data-batch-action') || '';
    if (action === 'local_to_dropbox_all' && (!enableWriteDropbox || !enableWriteDropbox.checked)) return;
    if (action === 'dropbox_only_to_local_all' && (!enableToLocal || !enableToLocal.checked)) return;
    openBatchConfirm(action);
  });

  if (batchCancel) {
    batchCancel.addEventListener('click', function () {
      pendingBatch = null;
      pendingConfirmAction = null;
      batchConfirm.classList.add('hidden');
    });
  }

  if (batchRun) {
    batchRun.addEventListener('click', function () {
      if (syncBusyCount > 0) return;
      if (!pendingBatch) return;
      var submittedBatch = Object.assign({}, pendingBatch, gateParams());
      var endpoint = pendingConfirmAction || '/sync-batch';
      var expectedBackend = submittedBatch._expected_backend || currentActiveBackend();
      var folderPath = typeof submittedBatch._folder_path === 'string'
        ? submittedBatch._folder_path
        : (submittedBatch.kind === 'file' ? (pageState.currentFolderPath || '') : (submittedBatch.path || ''));
      var revealPath = submittedBatch.kind === 'file' ? (submittedBatch.path || '') : '';
      delete submittedBatch._expected_backend;
      delete submittedBatch._folder_path;
      pendingBatch = null;
      pendingConfirmAction = null;
      setSyncBusy(true);
      batchConfirm.classList.add('hidden');
      showPopup('Sync starting', '');
      var batchContext = { folderPath: folderPath, path: revealPath, expectedBackend: expectedBackend };
      fetch(endpoint, { method: 'POST', body: formBody(submittedBatch) })
        .then(function (r) {
          if (!r.ok) {
            return parseErrorText(r).then(function (info) {
              throw new Error(info.message || 'Sync request failed');
            });
          }
          return r.json();
        })
        .then(function (payload) { pollStatus(payload.id, batchContext); })
        .catch(function (err) {
          setSyncBusy(false);
          finishPopup(err.message || 'Sync failed', '', false);
        });
    });
  }

  document.addEventListener('click', function (event) {
    var hashBtn = event.target && event.target.closest ? event.target.closest('.row-hash-diff-btn') : null;
    if (hashBtn) {
      event.preventDefault();
      event.stopPropagation();
      if (hashBtn.disabled) return;
      var relPath = hashBtn.getAttribute('data-hash-diff-path') || '';
      var targetBackend = hashBtn.getAttribute('data-hash-diff-backend') || 'dropbox';
      if (!relPath) return;
      var wrap = hashBtn.closest('[data-hash-diff-wrap]');
      hashBtn.disabled = true;
      hashBtn.textContent = 'Checking...';
      showPopup('Checking binary hash diff', relPath + ' (local vs ' + targetBackend + ')');
      fetch('/browse/endpoints/hash-diff', {
        method: 'POST',
        body: formBody({ path: relPath, target_backend: targetBackend }),
      })
        .then(function (r) {
          return r.json().then(function (payload) {
            if (!r.ok) {
              throw new Error((payload && (payload.error || payload.message)) || ('HTTP ' + r.status));
            }
            return payload;
          });
        })
        .then(function (payload) {
          hashDiffResultsByKey[hashDiffCacheKey(relPath, targetBackend)] = payload;
          hashBtn.disabled = false;
          hashBtn.textContent = 'Check Diff';
          if (wrap) {
            var oldBadge = wrap.querySelector('.row-hash-diff-badge');
            if (oldBadge) oldBadge.remove();
            wrap.insertAdjacentHTML('beforeend', formatHashDiffBadge(payload));
          }
          var ok = payload && payload.diff_state === 'match';
          var summary = (payload.diff_state || 'done')
            + (payload.algorithm ? (' [' + payload.algorithm + ']') : '')
            + ' — ' + relPath;
          var detail = payload.local_hash || payload.remote_hash
            ? ('local=' + (payload.local_hash || 'none') + ' | ' + targetBackend + '=' + (payload.remote_hash || 'none'))
            : ('size local=' + String(payload.local_size) + ' | ' + targetBackend + '=' + String(payload.remote_size));
          finishPopup(summary, detail, ok);
        })
        .catch(function (err) {
          var errMsg = (err && err.message) || 'Hash diff check failed';
          var errPayload = { diff_state: 'error', error: errMsg, target_backend: targetBackend };
          hashDiffResultsByKey[hashDiffCacheKey(relPath, targetBackend)] = errPayload;
          hashBtn.disabled = false;
          hashBtn.textContent = 'Check Diff';
          if (wrap) {
            var oldBadge = wrap.querySelector('.row-hash-diff-badge');
            if (oldBadge) oldBadge.remove();
            wrap.insertAdjacentHTML('beforeend', formatHashDiffBadge(errPayload));
          }
          finishPopup('Hash diff check failed: ' + errMsg, relPath, false);
        });
      return;
    }

    var button = event.target;
    if (!button || !button.classList || !button.classList.contains('copy-path')) return;
    var path = button.getAttribute('data-copy-path') || '';
    if (!path) return;

    function markCopied() {
      var original = button.textContent;
      button.textContent = 'Copied';
      button.classList.add('copied');
      setTimeout(function () {
        button.textContent = original;
        button.classList.remove('copied');
      }, 1200);
    }

    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(path).then(markCopied).catch(function () {});
    } else {
      var input = document.createElement('textarea');
      input.value = path;
      input.setAttribute('readonly', '');
      input.style.position = 'fixed';
      input.style.left = '-9999px';
      document.body.appendChild(input);
      input.select();
      try {
        document.execCommand('copy');
        markCopied();
      } catch (e) {}
      document.body.removeChild(input);
    }
  });
}());
