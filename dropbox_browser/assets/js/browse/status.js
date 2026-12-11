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

var GROUP_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';

function displayGroupLabel(index) {
  if (index >= 0 && index < GROUP_ALPHABET.length) {
    return GROUP_ALPHABET.charAt(index);
  }
  return 'G' + String(index + 1);
}

function groupSlug(group) {
  return String(group || '').toLowerCase().replace(/[^a-z0-9]/g, '');
}

function stateDescription(state, group, typeConflict, relation, activeDisplayName) {
  if (typeConflict) return 'Type conflict';
  if (state === 'present') {
    if (relation === 'baseline') {
      return group ? ('Active baseline (group ' + group + ')') : 'Active baseline (calculating)';
    }
    if (relation === 'match') {
      return activeDisplayName
        ? ('Matches ' + activeDisplayName + (group ? ' (group ' + group + ')' : ''))
        : (group ? ('Present (group ' + group + ')') : 'Present');
    }
    if (relation === 'diff') {
      return activeDisplayName
        ? ('Differs from ' + activeDisplayName + (group ? ' (group ' + group + ')' : ''))
        : (group ? ('Differs (group ' + group + ')') : 'Differs');
    }
    if (relation === 'calculating') {
      return 'Present (calculating)';
    }
    if (relation === 'other-present') {
      var suffix = group ? (' (group ' + group + ')') : '';
      return activeDisplayName
        ? ('Present elsewhere; absent on ' + activeDisplayName + suffix)
        : ('Present' + suffix);
    }
    return group ? ('Present (group ' + group + ')') : 'Present';
  }
  if (state === 'missing') return 'Missing';
  if (state === 'stale') return 'Stale cache';
  if (state === 'error') return 'Error / offline';
  if (state === 'unsupported') return 'Unsupported';
  if (state === 'ambiguous') return 'Ambiguous duplicate';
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

function buildBaselineContext(ordered, replicas, equalityGroups, activeBackend) {
  var activeId = activeBackend ? String(activeBackend) : '';
  var activeBackendObj = activeId ? findBackendById(ordered, activeId) : null;
  var activeDisplayName = activeId ? backendDisplayName(activeBackendObj, activeId) : '';
  var activeReplica = activeId && replicas && typeof replicas === 'object' ? replicas[activeId] : null;
  var activeState = activeReplica && typeof activeReplica.state === 'string' ? activeReplica.state : '';
  var activeIsPresent = activeState === 'present';

  var rawGroupByBackend = {};
  ordered.forEach(function (backend) {
    if (!backend || !backend.id) return;
    rawGroupByBackend[backend.id] = equalityGroupForBackend(replicas[backend.id], equalityGroups, backend.id);
  });

  // Anchor display group 'A' to the active backend whenever it is present with a resolved group.
  // Any matching peers also receive 'A' (green); differing peers receive 'B', 'C', ... (yellow/amber)
  // while preserving peer-to-peer equality (two peers that match each other share the same letter).
  var rawToDisplay = {};
  var nextIndex = 0;
  var activeRawGroup = activeIsPresent ? (rawGroupByBackend[activeId] || '') : '';
  if (activeRawGroup) {
    rawToDisplay[activeRawGroup] = displayGroupLabel(nextIndex);
    nextIndex += 1;
  }
  ordered.forEach(function (backend) {
    if (!backend || !backend.id) return;
    var raw = rawGroupByBackend[backend.id];
    if (raw && !rawToDisplay[raw]) {
      rawToDisplay[raw] = displayGroupLabel(nextIndex);
      nextIndex += 1;
    }
  });

  var displayGroupByBackend = {};
  ordered.forEach(function (backend) {
    if (!backend || !backend.id) return;
    var raw = rawGroupByBackend[backend.id];
    displayGroupByBackend[backend.id] = raw ? (rawToDisplay[raw] || raw) : '';
  });

  return {
    activeBackendId: activeId,
    activeDisplayName: activeDisplayName,
    activeState: activeState,
    activeIsPresent: activeIsPresent,
    activeDisplayGroup: activeIsPresent ? (displayGroupByBackend[activeId] || '') : '',
    displayGroupByBackend: displayGroupByBackend,
  };
}

export function replicaBadgeInfo(replica, backend, equalityGroups, row, baselineContext) {
  var id = (backend && backend.id) || (replica && replica.backend_id) || '';
  var shortLabel = backendShortLabel(backend, id);
  var displayName = backendDisplayName(backend, id);
  var state = replica && typeof replica.state === 'string' ? replica.state : 'unknown';
  var hasContext = !!(baselineContext && typeof baselineContext === 'object' && baselineContext.activeBackendId);
  var group = hasContext && baselineContext.displayGroupByBackend && Object.prototype.hasOwnProperty.call(baselineContext.displayGroupByBackend, id)
    ? baselineContext.displayGroupByBackend[id]
    : equalityGroupForBackend(replica, equalityGroups, id);
  var typeConflict = !!(row && row.type_conflict && (state === 'present' || state === 'stale'));
  var isFolder = !!(row && (row.kind === 'folder' || row.is_dir));
  var repComplete = replica && replica.complete !== undefined ? !!replica.complete : true;
  var isActive = !!(hasContext && id && baselineContext.activeBackendId === id);
  var activeIsPresent = hasContext ? !!baselineContext.activeIsPresent : false;
  var activeDisplayGroup = hasContext ? (baselineContext.activeDisplayGroup || '') : '';
  var activeDisplayName = hasContext ? (baselineContext.activeDisplayName || '') : '';
  var slug = groupSlug(group);
  var marker = '';
  var relation = 'unknown';
  var badgeClass = 'replica-chip-unknown';

  if (typeConflict) {
    marker = '⇄';
    relation = 'conflict';
    badgeClass = 'replica-chip-conflict';
  } else if (state === 'ambiguous') {
    marker = '⚠';
    relation = 'ambiguous';
    badgeClass = 'replica-chip-ambiguous';
  } else if (state === 'present') {
    if (isActive) {
      relation = 'baseline';
      marker = group || (isFolder && !repComplete ? '…' : '');
      badgeClass = 'replica-chip-present replica-chip-baseline' + (slug ? (' replica-group-' + slug) : '');
    } else if (!hasContext) {
      // Legacy 4-arg fallback without active backend context.
      marker = group || (isFolder && !repComplete ? '…' : '');
      if (!group || group === 'A') {
        relation = 'match';
        badgeClass = 'replica-chip-present replica-chip-match' + (slug ? (' replica-group-' + slug) : '');
      } else {
        relation = 'diff';
        badgeClass = 'replica-chip-present replica-chip-diff replica-group-' + slug;
      }
    } else if (activeIsPresent) {
      if (group && activeDisplayGroup && group === activeDisplayGroup) {
        relation = 'match';
        marker = group;
        badgeClass = 'replica-chip-present replica-chip-match replica-group-' + slug;
      } else if (group && activeDisplayGroup && group !== activeDisplayGroup) {
        relation = 'diff';
        marker = group;
        badgeClass = 'replica-chip-present replica-chip-diff replica-group-' + slug;
      } else {
        relation = 'calculating';
        marker = '…';
        badgeClass = 'replica-chip-calculating';
      }
    } else {
      relation = 'other-present';
      marker = group || (isFolder && !repComplete ? '…' : '');
      badgeClass = 'replica-chip-other-present' + (slug ? (' replica-group-' + slug) : '');
    }
  } else if (state === 'missing') {
    marker = '—';
    relation = 'missing';
    badgeClass = 'replica-chip-missing';
  } else if (state === 'stale') {
    marker = '~';
    relation = 'stale';
    badgeClass = 'replica-chip-stale';
  } else if (state === 'error') {
    marker = '!';
    relation = 'error';
    badgeClass = 'replica-chip-error';
  } else if (state === 'unsupported') {
    marker = '⊘';
    relation = 'unsupported';
    badgeClass = 'replica-chip-unsupported';
  } else {
    marker = '?';
    relation = 'unknown';
    badgeClass = 'replica-chip-unknown';
  }
  return {
    id: id,
    shortLabel: shortLabel,
    displayName: displayName,
    state: state,
    relation: relation,
    group: group,
    typeConflict: typeConflict,
    marker: marker,
    badgeClass: badgeClass,
    text: marker ? (shortLabel + ':' + marker) : shortLabel,
    accessibleLabel: displayName + ': ' + stateDescription(state, group, typeConflict, relation, activeDisplayName),
  };
}

export function buildStatusStripModel(row, backends, activeBackend) {
  var ordered = orderedBackendsForRow(row, backends);
  var replicas = row && row.replicas && typeof row.replicas === 'object' ? row.replicas : {};
  var comparison = row && row.comparison && typeof row.comparison === 'object' ? row.comparison : {};
  var equalityGroups = comparison.equality_groups && typeof comparison.equality_groups === 'object'
    ? comparison.equality_groups
    : {};
  var baselineContext = buildBaselineContext(ordered, replicas, equalityGroups, activeBackend);
  var allBadges = ordered.map(function (backend) {
    return replicaBadgeInfo(replicas[backend.id], backend, equalityGroups, row, baselineContext);
  });

  var distinctGroups = {};
  var presentCount = 0;
  var pendingCount = 0;
  allBadges.forEach(function (badge) {
    if (badge.state === 'present') presentCount += 1;
    if (badge.state === 'unknown' || badge.relation === 'calculating') pendingCount += 1;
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
    return '<span class="replica-chip ' + escapeHtml(badge.badgeClass) + activeClass
      + '" data-backend-id="' + escapeHtml(badge.id)
      + '" data-replica-state="' + escapeHtml(badge.state)
      + '" data-replica-relation="' + escapeHtml(badge.relation) + '">'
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

function formatReplicaSizeDetail(rep) {
  if (!rep || typeof rep !== 'object') return '—';
  if (rep.is_dir && typeof rep.recursive_size === 'number' && isFinite(rep.recursive_size)) {
    var base = formatBytes(rep.recursive_size);
    if (typeof rep.file_count === 'number' && isFinite(rep.file_count)) {
      return base + ' (' + String(rep.file_count) + (rep.file_count === 1 ? ' file' : ' files') + ')';
    }
    return base;
  }
  return typeof rep.size === 'number' ? formatBytes(rep.size) : '—';
}

export function buildStatusDetailModel(row, backends, activeBackend) {
  var ordered = orderedBackendsForRow(row, backends);
  var replicas = row && row.replicas && typeof row.replicas === 'object' ? row.replicas : {};
  var comparison = row && row.comparison && typeof row.comparison === 'object' ? row.comparison : {};
  var equalityGroups = comparison.equality_groups && typeof comparison.equality_groups === 'object'
    ? comparison.equality_groups
    : {};
  var baselineContext = buildBaselineContext(ordered, replicas, equalityGroups, activeBackend);
  var metadataBackend = findBackendById(ordered, row && row.metadata_source);
  var readBackend = findBackendById(ordered, row && row.read_source);
  var items = ordered.map(function (backend) {
    var rep = replicas[backend.id] || {};
    var badge = replicaBadgeInfo(rep, backend, equalityGroups, row, baselineContext);
    var detailSize = formatReplicaSizeDetail(rep);
    var detailReason = rep.error || rep.reason || '';
    return {
      id: backend.id,
      displayName: badge.displayName,
      shortLabel: badge.shortLabel,
      isActive: backend.id === activeBackend,
      state: badge.state,
      relation: badge.relation,
      badgeText: badge.text,
      badgeClass: badge.badgeClass,
      stateText: stateDescription(badge.state, badge.group, badge.typeConflict, badge.relation, baselineContext.activeDisplayName),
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
    colorLegend: 'Green: baseline/match · Yellow: diff · Red: missing · Blue: elsewhere · Purple: conflict/dup · Dark red: error · Orange: stale',
    items: items,
  };
}
