(function () {
  var enableToLocal = document.getElementById('enable-to-local');
  var enableWriteDropbox = document.getElementById('enable-write-dropbox');
  var popup = document.getElementById('sync-popup');
  var hide = document.getElementById('sync-popup-hide');
  var message = document.getElementById('sync-popup-message');
  var command = document.getElementById('sync-popup-command');
  var bar = document.getElementById('sync-progress-bar');
  var batchConfirm = document.getElementById('batch-confirm');
  var batchSummary = document.getElementById('batch-confirm-summary');
  var batchList = document.getElementById('batch-confirm-list');
  var batchRun = document.getElementById('batch-confirm-run');
  var batchCancel = document.getElementById('batch-confirm-cancel');
  var batchRecursive = document.getElementById('batch-recursive');
  var pageState = document.body ? document.body.dataset : {};
  var pendingBatch = null;
  var syncBusyCount = 0;
  var activeSyncForm = null;
  var popupGeneration = 0;
  var POPUP_SUCCESS_HIDE_MS = 1800;
  var SERVER_RENDER_RELOAD_DELAY_MS = 700;

  function esc(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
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

  function isDestinationGateEnabled(backendId) {
    if (!backendId) return false;
    if (backendId === 'local' && enableToLocal) return !!enableToLocal.checked;
    if (backendId === 'dropbox' && enableWriteDropbox) return !!enableWriteDropbox.checked;
    var input = document.querySelector('input[data-write-gate-backend="' + String(backendId).replace(/"/g, '\\"') + '"]');
    return !!(input && input.checked);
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
        var destGroup = groupFor(dest.id);
        if (destRep && destRep.state === 'present' && srcGroup && destGroup && srcGroup === destGroup) {
          return;
        }
        var legacyDirection = '';
        if (defaultBackend === 'dropbox' && localBackend) {
          if (src.id === localBackend && dest.id === 'dropbox') legacyDirection = 'local_to_dropbox';
          else if (src.id === 'dropbox' && dest.id === localBackend) legacyDirection = 'dropbox_to_local';
        }
        var executable = !!legacyDirection;
        var srcName = src.label || src.display_name || src.id;
        var destName = dest.label || dest.display_name || dest.id;
        actions.push({
          sourceId: src.id,
          destId: dest.id,
          sourceLabel: srcName,
          destLabel: destName,
          label: 'Copy ' + srcName + ' -> ' + destName,
          legacyDirection: legacyDirection,
          executable: executable,
          gateEnabled: isDestinationGateEnabled(dest.id),
          disabledReason: executable ? '' : 'Not yet enabled (Phase 4)',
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

  function renderCell(relPath, kind, status, row, context) {
    if (kind !== 'file') return '';
    var backends = context && Array.isArray(context.backends) ? context.backends : [];
    var isMulti = !!(row && row.replicas && (backends.length > 2 || (context && context.defaultBackend && context.defaultBackend !== 'dropbox')));
    if (!isMulti) {
      return renderLegacySyncForms(relPath, kind, directionsForStatus(status));
    }
    var actions = computeRowSyncActions(row, context);
    if (!actions.length) return '';
    var legacyDirs = actions
      .filter(function (item) { return item.executable && item.legacyDirection; })
      .map(function (item) { return item.legacyDirection; });
    var legacyHtml = renderLegacySyncForms(relPath, kind, legacyDirs);
    var nonLegacyActions = actions.filter(function (item) { return !item.executable; });
    if (!nonLegacyActions.length) return legacyHtml;
    var menuSource = legacyHtml ? nonLegacyActions : actions;
    var menuItems = menuSource.map(function (item) {
      if (item.executable && item.legacyDirection) {
        var gateOk = isDestinationGateEnabled(item.destId);
        var toLocalVal = enableToLocal && enableToLocal.checked ? '1' : '0';
        var writeDropboxVal = enableWriteDropbox && enableWriteDropbox.checked ? '1' : '0';
        return '<form class="sync-form row-sync-menu-form" data-sync-direction="' + esc(item.legacyDirection) + '" action="/sync" method="post">' +
          '<input type="hidden" name="path" value="' + esc(relPath) + '">' +
          '<input type="hidden" name="path_schema" value="2">' +
          '<input type="hidden" name="kind" value="file">' +
          '<input type="hidden" name="direction" value="' + esc(item.legacyDirection) + '">' +
          '<input type="hidden" name="enable_to_local" value="' + toLocalVal + '">' +
          '<input type="hidden" name="enable_write_dropbox" value="' + writeDropboxVal + '">' +
          '<button type="submit" class="row-sync-menu-item"' + (gateOk ? '' : ' disabled title="Enable destination write gate first"') + '>' +
          esc(item.label) + '</button></form>';
      }
      return '<button type="button" class="row-sync-menu-item row-sync-menu-item-disabled" disabled ' +
        'data-sync-source="' + esc(item.sourceId) + '" data-sync-dest="' + esc(item.destId) + '" ' +
        'title="' + esc(item.disabledReason) + '">' +
        esc(item.label) + ' <span class="row-sync-phase-tag">(Phase 4)</span></button>';
    }).join('');
    return legacyHtml +
      '<div class="row-sync-menu" data-row-sync-menu>' +
      '<button type="button" class="row-sync-menu-trigger" aria-expanded="false" aria-haspopup="menu" title="Available sync targets">Sync &#9662;</button>' +
      '<div class="row-sync-menu-popover hidden" role="menu" hidden>' + menuItems + '</div>' +
      '</div>';
  }

  window.SyncControls = {
    renderCell: renderCell,
    isDestinationGateEnabled: isDestinationGateEnabled,
    computeRowSyncActions: computeRowSyncActions,
    applyToggle: applyToggle,
  };

  function applySyncBusyState() {
    var busy = syncBusyCount > 0;
    document.querySelectorAll('.sync-form button, .batch-sync, #batch-confirm-run, #batch-confirm-cancel').forEach(function (button) {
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

  function applyToggle() {
    var toLocal = !!(enableToLocal && enableToLocal.checked);
    var writeDropbox = !!(enableWriteDropbox && enableWriteDropbox.checked);
    document.body.classList.toggle('sync-to-local-enabled', toLocal);
    document.body.classList.toggle('sync-to-dropbox-enabled', writeDropbox);
    document.querySelectorAll('input[name="enable_to_local"]').forEach(function (input) {
      input.value = toLocal ? '1' : '0';
    });
    document.querySelectorAll('input[name="enable_write_dropbox"]').forEach(function (input) {
      input.value = writeDropbox ? '1' : '0';
    });
    document.querySelectorAll('.row-sync-menu-form').forEach(function (form) {
      var direction = form.getAttribute('data-sync-direction') || '';
      var btn = form.querySelector('button[type="submit"]');
      if (!btn) return;
      var gateOk = direction === 'local_to_dropbox' ? writeDropbox : direction === 'dropbox_to_local' ? toLocal : false;
      btn.disabled = syncBusyCount > 0 || !gateOk;
    });
  }

  // Dynamic destination write gates (all non-legacy gates start off by default).
  document.querySelectorAll('input[data-write-gate-backend]').forEach(function (input) {
    var bid = input.getAttribute('data-write-gate-backend') || '';
    if (input === enableToLocal || input === enableWriteDropbox) return;
    input.checked = false;
    input.addEventListener('change', function () {
      document.body.setAttribute('data-write-gate-' + bid, input.checked ? '1' : '0');
      applyToggle();
    });
  });

  var overflowToggle = document.getElementById('sync-gates-overflow-toggle');
  var overflowMenu = document.getElementById('sync-gates-overflow-menu');
  function setOverflowMenuOpen(open) {
    if (!overflowToggle || !overflowMenu) return;
    overflowToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    overflowMenu.hidden = !open;
    overflowMenu.classList.toggle('hidden', !open);
  }
  if (overflowToggle && overflowMenu) {
    overflowToggle.addEventListener('click', function (event) {
      event.stopPropagation();
      setOverflowMenuOpen(overflowMenu.hidden);
    });
  }

  function closeAllRowSyncMenus() {
    document.querySelectorAll('.row-sync-menu-popover:not(.hidden)').forEach(function (popover) {
      popover.hidden = true;
      popover.classList.add('hidden');
      var trigger = popover.parentElement && popover.parentElement.querySelector('.row-sync-menu-trigger');
      if (trigger) trigger.setAttribute('aria-expanded', 'false');
    });
  }

  document.addEventListener('click', function (event) {
    var trigger = event.target && event.target.closest ? event.target.closest('.row-sync-menu-trigger') : null;
    if (trigger) {
      event.preventDefault();
      event.stopPropagation();
      var wrapper = trigger.closest('.row-sync-menu');
      var popover = wrapper && wrapper.querySelector('.row-sync-menu-popover');
      if (!popover) return;
      var willOpen = popover.hidden;
      closeAllRowSyncMenus();
      if (willOpen) {
        popover.hidden = false;
        popover.classList.remove('hidden');
        trigger.setAttribute('aria-expanded', 'true');
        applyToggle();
      }
      return;
    }
    if (!event.target || !event.target.closest || !event.target.closest('.row-sync-menu')) {
      closeAllRowSyncMenus();
    }
    if (overflowMenu && !overflowMenu.hidden && (!event.target || !event.target.closest || !event.target.closest('[data-sync-gates-overflow]'))) {
      setOverflowMenuOpen(false);
    }
  });

  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
      closeAllRowSyncMenus();
      setOverflowMenuOpen(false);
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
    setTimeout(function () {
      if (!popup) return;
      popup.classList.add('hidden');
    }, 1800);
  }

  // Hide a finished popup after a moment unless another sync reused it.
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

  // After a sync finishes, show the new statuses. The client-rendered browse
  // view re-fetches the current folder in place (rows, scroll position,
  // filters, sort, column widths, sync toggles and the bottom panel with any
  // playing music/video stay as they are). The server already invalidated
  // the listing/folder caches of the synced paths' parents, so a normal
  // (non-?refresh=1) listing returns fresh statuses. Server-rendered pages
  // have no client-side listing to update, so they still reload.
  //   context.folderPath: folder shown when the sync started; if the user has
  //                       navigated elsewhere since, that view is left alone.
  //   context.path:       the synced row, kept visible after the re-render.
  function refreshAfterSync(context, ok) {
    if (!clientBrowseRefreshAvailable()) {
      setTimeout(function () { window.location.reload(); }, SERVER_RENDER_RELOAD_DELAY_MS);
      return;
    }
    var refresh;
    try {
      refresh = window.DropboxBrowseClient.refreshCurrentFolderInPlace({
        expectedPath: context && typeof context.folderPath === 'string' ? context.folderPath : undefined,
        revealPath: context && context.path ? context.path : '',
      });
    } catch (_error) {
      // Last resort: the client refresh is broken, fall back to a reload.
      window.location.reload();
      return;
    }
    // A failed refresh keeps the old rows and shows the listing warning
    // banner above the table (handled by the browse client). That banner may
    // be scrolled out of view, so the popup says so too and stays open.
    var generation = popupGeneration;
    Promise.resolve(refresh).then(function () {
      if (document.body.dataset.browseInPlaceRefresh === 'error') {
        if (message && generation === popupGeneration) {
          message.textContent += ' (the folder listing could not be refreshed; statuses shown may be out of date)';
        }
        return;
      }
      if (ok) hidePopupLater(POPUP_SUCCESS_HIDE_MS);
    }, function () {});
  }

  function gateParams() {
    return {
      enable_to_local: enableToLocal && enableToLocal.checked ? '1' : '0',
      enable_write_dropbox: enableWriteDropbox && enableWriteDropbox.checked ? '1' : '0'
    };
  }

  function formBody(fields) {
    var params = new URLSearchParams();
    Object.keys(fields).forEach(function (key) { params.set(key, fields[key]); });
    if (Object.prototype.hasOwnProperty.call(fields, 'path')) params.set('path_schema', '2');
    return params;
  }

  function submitDownload(url, fields) {
    var form = document.createElement('form');
    form.method = 'post';
    form.action = url;
    form.style.display = 'none';
    Object.keys(fields).forEach(function (key) {
      var input = document.createElement('input');
      input.type = 'hidden';
      input.name = key;
      input.value = fields[key];
      form.appendChild(input);
    });
    if (Object.prototype.hasOwnProperty.call(fields, 'path')) {
      var schema = document.createElement('input');
      schema.type = 'hidden';
      schema.name = 'path_schema';
      schema.value = '2';
      form.appendChild(schema);
    }
    document.body.appendChild(form);
    form.submit();
    document.body.removeChild(form);
  }

  function groupTitle(key) {
    if (key === 'local_dir_to_dropbox') return 'Create Dropbox Folders';
    if (key === 'local_to_dropbox') return 'Copy Local -> Dropbox';
    if (key === 'dropbox_dir_to_local') return 'Create Local Folders';
    if (key === 'dropbox_to_local') return 'Copy Dropbox -> Local';
    return key;
  }

  function renderPlan(plan) {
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

  function pollPlanStatus(id, fields) {
    fetch('/sync-status?id=' + encodeURIComponent(id))
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var progressText = data.current && data.total ? '[' + data.current + '/' + data.total + '] ' : '';
        message.textContent = progressText + (data.message || 'Batch planning');
        command.textContent = data.command || data.label || ('Preparing recursive scan for ' + (fields.path || '/'));
        if (data.status === 'complete') {
          if (!data.plan || !data.plan_token) throw new Error('Batch plan response was incomplete');
          pendingBatch = Object.assign({}, fields, { plan_token: data.plan_token });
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
        setTimeout(function () { pollPlanStatus(id, fields); }, 300);
      })
      .catch(function (err) {
        finishPopup(err.message || 'Batch plan failed', '', false);
        setSyncBusy(false);
      });
  }

  function openBatchConfirm(action) {
    var gates = gateParams();
    var fields = {
      path: pageState.currentFolderPath || '',
      action: action,
      recursive: batchRecursive && batchRecursive.checked ? '1' : '0',
      enable_to_local: gates.enable_to_local,
      enable_write_dropbox: gates.enable_write_dropbox
    };
    setSyncBusy(true);
    showPopup('Batch planning', 'Preparing recursive scan for ' + (fields.path || '/'));
    fetch('/sync-batch-plan', { method: 'POST', body: formBody(fields) })
      .then(function (r) {
        if (!r.ok) throw new Error('Could not start batch plan');
        return r.json();
      })
      .then(function (payload) {
        pollPlanStatus(payload.id, fields);
      })
      .catch(function (err) {
        finishPopup(err.message || 'Batch plan failed', '', false);
        setSyncBusy(false);
      });
  }

  function pollStatus(id, context) {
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
        if (data.status === 'error') {
          clearActiveSyncForm();
          setSyncBusy(false);
          finishPopup(data.message || 'Sync failed', data.command || data.label || '', false);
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
    var direction = form.getAttribute('data-sync-direction') || '';
    if (direction === 'local_to_dropbox' && (!enableWriteDropbox || !enableWriteDropbox.checked)) return;
    if (direction === 'dropbox_to_local' && (!enableToLocal || !enableToLocal.checked)) return;
    if (syncBusyCount > 0) return;
    if (form.getAttribute('data-sync-running') === '1') return;
    applyToggle();
    activeSyncForm = form;
    activeSyncForm.setAttribute('data-sync-running', '1');
    setSyncBusy(true);
    var data = new FormData(form);
    var cmd = labelForDirection(data.get('direction')) + ': ' + data.get('path');
    var context = {folderPath: pageState.currentFolderPath || '', path: String(data.get('path') || '')};
    showPopup('Sync running', cmd);
    fetch('/sync', {
      method: 'POST',
      body: new URLSearchParams(data)
    })
      .then(function (r) {
        if (!r.ok) throw new Error('Sync request failed');
        return r.json();
      })
      .then(function (payload) { pollStatus(payload.id, context); })
      .catch(function (err) {
        clearActiveSyncForm();
        setSyncBusy(false);
        finishPopup(err.message || 'Sync failed', cmd, false);
      });
  });

  document.addEventListener('click', function (event) {
    var button = event.target;
    if (!button || !button.classList || !button.classList.contains('batch-sync')) return;
    if (syncBusyCount > 0) return;
    var action = button.getAttribute('data-batch-action') || '';
    if (action === 'local_to_dropbox_all' && (!enableWriteDropbox || !enableWriteDropbox.checked)) return;
    if (action === 'dropbox_only_to_local_all' && (!enableToLocal || !enableToLocal.checked)) return;
    if (action === 'download_local_only_delete_bat') {
      if (!enableToLocal || !enableToLocal.checked) return;
      submitDownload('/local-only-delete-bat', {
        path: pageState.currentFolderPath || '',
        recursive: batchRecursive && batchRecursive.checked ? '1' : '0',
        enable_to_local: '1'
      });
      finishPopupTemporary('Batch file download started', 'Review the downloaded .bat before running it.', true);
      return;
    }
    openBatchConfirm(action);
  });

  if (batchCancel) {
    batchCancel.addEventListener('click', function () {
      pendingBatch = null;
      batchConfirm.classList.add('hidden');
    });
  }

  if (batchRun) {
    batchRun.addEventListener('click', function () {
      if (syncBusyCount > 0) return;
      if (!pendingBatch) return;
      var submittedBatch = pendingBatch;
      pendingBatch = null;
      setSyncBusy(true);
      batchConfirm.classList.add('hidden');
      showPopup('Batch sync starting', '');
      var batchContext = {folderPath: submittedBatch.path || '', path: ''};
      fetch('/sync-batch', { method: 'POST', body: formBody(submittedBatch) })
        .then(function (r) {
          if (!r.ok) {
            return r.text().then(function (text) {
              var msg = '';
              try {
                var parsed = JSON.parse(text);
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
              throw new Error(msg || 'Batch sync request failed');
            });
          }
          return r.json();
        })
        .then(function (payload) { pollStatus(payload.id, batchContext); })
        .catch(function (err) {
          setSyncBusy(false);
          finishPopup(err.message || 'Batch sync failed', '', false);
        });
    });
  }

  document.addEventListener('click', function (event) {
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
