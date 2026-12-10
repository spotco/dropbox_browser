export var NON_CONTENT_IDENTITY_NOTE = 'Equality groups compare name, type, and size (not content hash or byte identity).';

function escapeHtml(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function backendShortLabel(backend, backendId) {
  if (backend && typeof backend.short_label === 'string' && backend.short_label.trim()) {
    return backend.short_label.trim();
  }
  var id = String(backendId || (backend && backend.id) || '?');
  return id.slice(0, 1).toUpperCase();
}

function backendDisplayName(backend, backendId) {
  if (backend && typeof backend.label === 'string' && backend.label.trim()) {
    return backend.label.trim();
  }
  if (backend && typeof backend.display_name === 'string' && backend.display_name.trim()) {
    return backend.display_name.trim();
  }
  return String(backendId || (backend && backend.id) || 'Unknown');
}

export function findBackendById(backends, backendId) {
  if (!Array.isArray(backends) || !backendId) return null;
  for (var index = 0; index < backends.length; index += 1) {
    if (backends[index] && backends[index].id === backendId) return backends[index];
  }
  return null;
}

export function orderedBackendsForRow(row, backends) {
  if (Array.isArray(backends) && backends.length > 0) return backends.slice();
  var replicas = row && row.replicas && typeof row.replicas === 'object' ? row.replicas : {};
  return Object.keys(replicas).map(function (id) {
    return {
      id: id,
      display_name: id,
      short_label: id.slice(0, 1).toUpperCase(),
      is_local: id === 'local',
    };
  });
}

function stateDescription(state, group, typeConflict) {
  if (typeConflict) return 'Type conflict';
  if (state === 'present') return group ? ('Present (group ' + group + ')') : 'Present';
  if (state === 'missing') return 'Missing';
  if (state === 'stale') return 'Stale cache';
  if (state === 'error') return 'Error';
  if (state === 'unsupported') return 'Unsupported';
  if (state === 'ambiguous') return 'Ambiguous';
  return 'Unknown / loading';
}

function equalityGroupForBackend(replica, equalityGroups, backendId) {
  if (replica && typeof replica.equality_group === 'string' && replica.equality_group) {
    return replica.equality_group;
  }
  var groups = equalityGroups && typeof equalityGroups === 'object' ? equalityGroups : {};
  if (typeof groups[backendId] === 'string' && groups[backendId]) {
    return groups[backendId];
  }
  var keys = Object.keys(groups);
  for (var i = 0; i < keys.length; i += 1) {
    var members = groups[keys[i]];
    if (Array.isArray(members) && members.indexOf(backendId) !== -1) {
      return keys[i];
    }
  }
  return '';
}

export function replicaBadgeInfo(replica, backend, equalityGroups, row) {
  var id = (backend && backend.id) || (replica && replica.backend_id) || '';
  var shortLabel = backendShortLabel(backend, id);
  var displayName = backendDisplayName(backend, id);
  var state = replica && typeof replica.state === 'string' ? replica.state : 'unknown';
  var group = equalityGroupForBackend(replica, equalityGroups, id);
  var typeConflict = !!(row && row.type_conflict && (state === 'present' || state === 'stale'));
  var marker = '';
  var badgeClass = 'replica-chip-unknown';
  if (typeConflict) {
    marker = '⇄';
    badgeClass = 'replica-chip-conflict';
  } else if (state === 'present') {
    marker = group || '';
    badgeClass = group ? ('replica-chip-present replica-group-' + group.toLowerCase().replace(/[^a-z0-9]/g, '')) : 'replica-chip-present';
  } else if (state === 'missing') {
    marker = '—';
    badgeClass = 'replica-chip-missing';
  } else if (state === 'stale') {
    marker = '~';
    badgeClass = 'replica-chip-stale';
  } else if (state === 'error') {
    marker = '!';
    badgeClass = 'replica-chip-error';
  } else if (state === 'unsupported') {
    marker = '⊘';
    badgeClass = 'replica-chip-unsupported';
  } else if (state === 'ambiguous') {
    marker = '⚠';
    badgeClass = 'replica-chip-ambiguous';
  } else {
    marker = '?';
    badgeClass = 'replica-chip-unknown';
  }
  return {
    id: id,
    shortLabel: shortLabel,
    displayName: displayName,
    state: state,
    group: group,
    typeConflict: typeConflict,
    marker: marker,
    badgeClass: badgeClass,
    text: marker ? (shortLabel + ':' + marker) : shortLabel,
    accessibleLabel: displayName + ': ' + stateDescription(state, group, typeConflict),
  };
}

export function buildStatusStripModel(row, backends, activeBackend) {
  var ordered = orderedBackendsForRow(row, backends);
  var replicas = row && row.replicas && typeof row.replicas === 'object' ? row.replicas : {};
  var comparison = row && row.comparison && typeof row.comparison === 'object' ? row.comparison : {};
  var equalityGroups = comparison.equality_groups && typeof comparison.equality_groups === 'object'
    ? comparison.equality_groups
    : {};
  var allBadges = ordered.map(function (backend) {
    return replicaBadgeInfo(replicas[backend.id], backend, equalityGroups, row);
  });

  var distinctGroups = {};
  var presentCount = 0;
  var pendingCount = 0;
  allBadges.forEach(function (badge) {
    if (badge.state === 'present') presentCount += 1;
    if (badge.state === 'unknown') pendingCount += 1;
    if (badge.group) distinctGroups[badge.group] = true;
  });
  var groupCount = Object.keys(distinctGroups).length;

  var compacted = ordered.length >= 5;
  var visibleBadges = allBadges;
  var hiddenCount = 0;
  if (compacted) {
    var picked = [];
    var pickedIds = {};
    function pickById(id) {
      if (!id || pickedIds[id]) return;
      for (var i = 0; i < allBadges.length; i += 1) {
        if (allBadges[i].id === id) {
          picked.push(allBadges[i]);
          pickedIds[id] = true;
          return;
        }
      }
    }
    pickById(activeBackend);
    for (var j = 0; j < ordered.length; j += 1) {
      if (ordered[j] && ordered[j].is_local) {
        pickById(ordered[j].id);
        break;
      }
    }
    for (var k = 0; k < allBadges.length && picked.length < 3; k += 1) {
      if (!pickedIds[allBadges[k].id]) {
        picked.push(allBadges[k]);
        pickedIds[allBadges[k].id] = true;
      }
    }
    visibleBadges = picked;
    hiddenCount = Math.max(0, allBadges.length - visibleBadges.length);
  }

  var isFolder = !!(row && (row.kind === 'folder' || row.is_dir));
  var complete = comparison.complete !== undefined ? !!comparison.complete : (row ? row.metadata_complete !== false : true);
  var aggregateText = compacted ? (String(presentCount) + '/' + String(allBadges.length) + ' (+' + String(hiddenCount) + ')') : '';
  var summaryParts = allBadges.map(function (badge) { return badge.accessibleLabel; });
  if (isFolder && !complete) summaryParts.push('Folder comparison incomplete');
  if (groupCount > 0) summaryParts.push(NON_CONTENT_IDENTITY_NOTE);

  return {
    allBadges: allBadges,
    visibleBadges: visibleBadges,
    compacted: compacted,
    hiddenCount: hiddenCount,
    presentCount: presentCount,
    totalCount: allBadges.length,
    pendingCount: pendingCount,
    groupCount: groupCount,
    aggregateText: aggregateText,
    isFolder: isFolder,
    complete: complete,
    statusLabel: row && row.status_label ? String(row.status_label) : '',
    accessibleSummary: summaryParts.join('; '),
    nonContentIdentityNote: NON_CONTENT_IDENTITY_NOTE,
  };
}

export function renderStatusCellHtml(row, backends, activeBackend) {
  if (!row || !row.replicas || typeof row.replicas !== 'object') {
    return '<span class="status ' + escapeHtml(row && row.status_class ? row.status_class : '') + '">'
      + escapeHtml(row && row.status_label ? row.status_label : '')
      + '</span>';
  }
  var model = buildStatusStripModel(row, backends, activeBackend);
  var chips = model.visibleBadges.map(function (badge) {
    var activeClass = badge.id === activeBackend ? ' is-active-backend' : '';
    return '<span class="replica-chip ' + escapeHtml(badge.badgeClass) + activeClass + '" data-backend-id="' + escapeHtml(badge.id) + '" data-replica-state="' + escapeHtml(badge.state) + '">'
      + escapeHtml(badge.text)
      + '</span>';
  }).join('');
  var aggregateHtml = model.compacted
    ? '<span class="replica-chip replica-chip-aggregate" data-replica-aggregate="1">' + escapeHtml(model.aggregateText) + '</span>'
    : '';
  var incompleteHtml = model.isFolder && !model.complete
    ? '<span class="replica-incomplete" title="Folder comparison still calculating" aria-label="Calculating">…</span>'
    : '';
  return '<button type="button" class="browse-status-trigger" data-status-popover-trigger="1" '
    + 'data-row-id="' + escapeHtml(row.id || '') + '" '
    + 'aria-expanded="false" aria-haspopup="dialog" '
    + 'aria-label="' + escapeHtml(model.accessibleSummary) + '" '
    + 'title="' + escapeHtml(model.accessibleSummary) + '">'
    + '<span class="replica-strip">' + chips + aggregateHtml + incompleteHtml + '</span>'
    + '</button>';
}

function formatBytes(size) {
  if (typeof size !== 'number' || !isFinite(size)) return '—';
  if (size < 1024) return String(size) + ' B';
  var units = ['KB', 'MB', 'GB', 'TB'];
  var value = size / 1024;
  var idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  return value.toFixed(1) + ' ' + units[idx];
}

export function buildStatusDetailModel(row, backends, activeBackend) {
  var ordered = orderedBackendsForRow(row, backends);
  var replicas = row && row.replicas && typeof row.replicas === 'object' ? row.replicas : {};
  var comparison = row && row.comparison && typeof row.comparison === 'object' ? row.comparison : {};
  var equalityGroups = comparison.equality_groups && typeof comparison.equality_groups === 'object'
    ? comparison.equality_groups
    : {};
  var metadataBackend = findBackendById(ordered, row && row.metadata_source);
  var readBackend = findBackendById(ordered, row && row.read_source);
  var items = ordered.map(function (backend) {
    var rep = replicas[backend.id] || {};
    var badge = replicaBadgeInfo(rep, backend, equalityGroups, row);
    var detailSize = typeof rep.size === 'number' ? formatBytes(rep.size) : '—';
    var detailReason = rep.error || rep.reason || '';
    return {
      id: backend.id,
      displayName: badge.displayName,
      shortLabel: badge.shortLabel,
      isActive: backend.id === activeBackend,
      state: badge.state,
      stateText: stateDescription(badge.state, badge.group, badge.typeConflict),
      group: badge.group,
      sizeText: detailSize,
      complete: rep.complete !== undefined ? !!rep.complete : true,
      detailReason: String(detailReason || ''),
    };
  });
  return {
    title: row && (row.display_name || row.path) ? String(row.display_name || row.path) : '',
    kind: row && row.kind ? String(row.kind) : 'file',
    statusLabel: row && row.status_label ? String(row.status_label) : '',
    complete: comparison.complete !== undefined ? !!comparison.complete : true,
    typeConflict: !!(row && row.type_conflict),
    ambiguous: !!(row && row.ambiguous),
    metadataSourceLabel: metadataBackend ? backendDisplayName(metadataBackend, metadataBackend.id) : (row && row.metadata_source ? String(row.metadata_source) : ''),
    readSourceLabel: row && row.readable_in_active_view === false
      ? 'Not readable in active view (inactive cloud only)'
      : (readBackend ? backendDisplayName(readBackend, readBackend.id) : (row && row.read_source ? String(row.read_source) : '')),
    nonContentIdentityNote: NON_CONTENT_IDENTITY_NOTE,
    items: items,
  };
}
