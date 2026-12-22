import {
  captureRowCellScrollOffsets,
  restoreRowCellScrollOffsets,
} from './cell-scroll.js';
import {findBackendById, renderStatusCellHtml} from './status.js';
import {resolveTypeIcon} from './type-icons.js';

function esc(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function backendLabel(context, backendId) {
  if (!backendId) return '';
  var backends = context && Array.isArray(context.backends) ? context.backends : [];
  var found = findBackendById(backends, backendId);
  if (found && (found.label || found.display_name)) return String(found.label || found.display_name);
  return String(backendId);
}

function renderCellScrollWrap(key, innerHtml) {
  return '<div class="browse-cell-scroll browse-cell-scroll-' + esc(key) + '" data-cell-scroll="' + esc(key) + '">' + innerHtml + '</div>';
}

function renderSyncCell(row, context) {
  var attrs = ' data-sync-path="' + esc(row.path) + '" data-sync-kind="' + esc(row.kind) + '"';
  var html = '';
  var hashDiffEnabled = (
    typeof window !== 'undefined'
    && window.SyncControls
    && typeof window.SyncControls.isHashDiffEnabled === 'function'
    && window.SyncControls.isHashDiffEnabled()
  );
  var canRender = (row.sync && row.sync.allowed) || (row.replicas && row.kind === 'file') || (hashDiffEnabled && row.kind === 'file');
  if (canRender && typeof window !== 'undefined' && window.SyncControls && typeof window.SyncControls.renderCell === 'function') {
    html = window.SyncControls.renderCell(row.path, row.kind, row.status_label, row, context);
  }
  return '<td class="sync"' + attrs + '>' + renderCellScrollWrap('sync', html) + '</td>';
}

function unreadableFileReason(row, context) {
  var activeBackend = context && context.activeBackend ? String(context.activeBackend) : '';
  var activeLabel = backendLabel(context, activeBackend) || activeBackend;
  var activeReplica = (row && row.replicas && activeBackend) ? row.replicas[activeBackend] : null;
  if (activeReplica && activeReplica.state === 'ambiguous') {
    return activeLabel ? ('Ambiguous duplicate on ' + activeLabel) : 'Ambiguous duplicate';
  }
  if (row && row.type_conflict) {
    return 'Type conflict across backends';
  }
  if (activeReplica && activeReplica.state === 'unsupported') {
    return activeLabel ? ('Unsupported on ' + activeLabel) : 'Unsupported in active view';
  }
  var ownerLabel = backendLabel(context, row && row.metadata_source);
  if (ownerLabel && (!activeBackend || String(row.metadata_source || '') !== activeBackend)) {
    return 'On ' + ownerLabel + ' (switch backend to open)';
  }
  return 'Inactive backend only';
}

function renderNameCell(row, context) {
  var unreadableFile = row.kind === 'file' && row.readable_in_active_view === false;
  var href = row.kind === 'folder' ? row.folder_href : row.preview_href;
  var iconClasses = 'file-icon';
  var thumbnailAttrs = '';
  var thumbnailHref = row.video_thumbnailable && row.video_thumbnail_href
    ? row.video_thumbnail_href
    : row.thumbnailable && row.thumbnail_href ? row.thumbnail_href : '';
  var thumbnailKind = row.video_thumbnailable && row.video_thumbnail_href ? 'video' : 'photo';
  if (thumbnailHref && !unreadableFile) {
    iconClasses += ' file-icon-thumbnail';
    if (thumbnailKind === 'video') iconClasses += ' file-icon-video-thumbnail';
    thumbnailAttrs =
      ' data-thumbnail-href="' + esc(thumbnailHref) + '"' +
      ' data-thumbnail-kind="' + esc(thumbnailKind) + '"' +
      ' data-thumbnail-source="' + esc(thumbnailKind === 'video' ? (row.video_thumbnail_source || '') : (row.thumbnail_source || '')) + '"' +
      ' data-thumbnail-state="idle"';
  }
  var inner =
    '<span class="file-icon-slot">' +
    '<img class="' + esc(iconClasses) + '" src="' + esc(row.icon_href) + '"' + thumbnailAttrs + ' alt="" aria-hidden="true" loading="lazy">' +
    '</span>' +
    '<span class="entry-name">' + esc(row.display_name) + '</span>';
  if (unreadableFile || !href) {
    var reason = unreadableFileReason(row, context);
    var titleText = reason ? (row.display_name + ' (' + reason + ')') : row.display_name;
    return '<span class="name name-unreadable" title="' + esc(titleText) + '">' + inner + '</span>';
  }
  return '<a class="name" href="' + esc(href) + '" title="' + esc(row.display_name) + '">' + inner + '</a>';
}

function renderViewCell(row, context) {
  if (row.kind === 'folder') {
    return '<td class="view-actions">' + renderCellScrollWrap('view', '') + '</td>';
  }
  if (row.readable_in_active_view === false || !row.preview_href || !row.download_href) {
    var noteText = unreadableFileReason(row, context);
    return '<td class="view-actions">' + renderCellScrollWrap(
      'view',
      '<span class="view-inactive-note" data-inactive-read-guard="1">' + esc(noteText) + '</span>',
    ) + '</td>';
  }
  var activeBackend = context && context.activeBackend ? String(context.activeBackend) : '';
  var readSource = row.read_source ? String(row.read_source) : '';
  var readLabel = backendLabel(context, readSource);
  var previewTitle = readLabel ? ('Preview (Read from ' + readLabel + ')') : 'Preview';
  var downloadTitle = readLabel ? ('Download (Read from ' + readLabel + ')') : 'Download';
  var readBadge = '';
  if (readSource && activeBackend && readSource !== activeBackend) {
    readBadge = ' <span class="read-source-badge" data-read-source="' + esc(readSource) + '" title="Fallback read from ' + esc(readLabel || readSource) + '">via ' + esc(readLabel || readSource) + '</span>';
  }
  var preview =
    '<a class="view-action-link view-action-preview" data-view-action="preview" href="' + esc(row.preview_href) + '" title="' + esc(previewTitle) + '">' +
    '<img class="view-action-icon" src="/assets/icons/material-icon-theme/browse-preview.svg" alt="" aria-hidden="true" loading="lazy" decoding="async">' +
    '<span class="sr-only">Preview</span>' +
    '</a>';
  var download =
    '<a class="view-action-link view-action-download" data-view-action="download" href="' + esc(row.download_href) + '" title="' + esc(downloadTitle) + '">' +
    '<img class="view-action-icon" src="/assets/icons/material-icon-theme/browse-download.svg" alt="" aria-hidden="true" loading="lazy" decoding="async">' +
    '<span class="sr-only">Download</span>' +
    '</a>';
  return '<td class="view-actions">' + renderCellScrollWrap('view', preview + download + readBadge) + '</td>';
}

function metadataSourceAttr(row, context) {
  if (!row || !row.metadata_source) return '';
  var label = backendLabel(context, row.metadata_source);
  if (!label) return '';
  return ' title="Metadata from ' + esc(label) + '" data-metadata-source="' + esc(row.metadata_source) + '"';
}

function renderFolderMetadataCell(row, kind) {
  if (row.kind !== 'folder') {
    return kind === 'size' ? esc(row.size_display) : esc(row.date_display || '');
  }
  if ((row.remote || row.replicas) && !row.metadata_complete && row.size_display === '—' && !row.date_display) {
    return '<span class="folder-pending"><span class="spinner"></span> calculating…</span>';
  }
  var prefix = row.metadata_complete ? '' : '<span class="spinner"></span> ';
  if (kind === 'size') {
    var sizeText = esc(row.size_display);
    if (row.count_display) {
      sizeText += ' <span style="color:#607080">(' + esc(row.count_display) + ')</span>';
    }
    return prefix + sizeText;
  }
  return prefix + esc(row.date_display || '');
}

function browseRowAttrMap(row) {
  return {
    'data-browse-row-id': row.id,
    'data-row-path': row.path,
    'data-row-kind': row.kind,
    'data-sort-name': row.sort_name,
    'data-sort-date': row.sort_date,
    'data-readable-in-active-view': row.readable_in_active_view === false ? '0' : null,
    'data-folder-path': (row.kind === 'folder' && (row.remote || row.replicas)) ? row.path : null,
    'data-file-status-path': (row.kind === 'file' && row.remote && row.local && !row.replicas) ? row.path : null,
  };
}

function browseRowAttributes(row) {
  var map = browseRowAttrMap(row);
  var attrs = [];
  Object.keys(map).forEach(function (key) {
    if (map[key] !== null) attrs.push(' ' + key + '="' + esc(map[key]) + '"');
  });
  return attrs;
}

function renderTypeCell(row) {
  var info = resolveTypeIcon(row);
  var generatedAttr = info.isGenerated ? ' data-type-icon-generated="1"' : '';
  return (
    '<span class="type-icon-wrap" title="' + esc(info.tooltip) + '" data-type-label="' + esc(row.type_label || info.label) + '"' + generatedAttr + '>' +
    '<img class="type-icon" src="' + esc(info.src) + '" alt="' + esc(info.tooltip) + '" title="' + esc(info.tooltip) + '" loading="lazy" decoding="async">' +
    '</span>'
  );
}

function renderBrowseRowCells(row, context) {
  var backends = context && Array.isArray(context.backends) ? context.backends : [];
  var activeBackend = context && context.activeBackend ? String(context.activeBackend) : '';
  var metaAttr = metadataSourceAttr(row, context);
  var statusHtml = renderStatusCellHtml(row, backends, activeBackend);
  return '<td class="col-name">' + renderCellScrollWrap('name', renderNameCell(row, context)) + '</td>' +
    '<td class="col-type">' + renderCellScrollWrap('type', renderTypeCell(row)) + '</td>' +
    '<td class="col-status">' + renderCellScrollWrap('status', statusHtml) + '</td>' +
    '<td class="col-size"' + metaAttr + '>' + renderCellScrollWrap('size', renderFolderMetadataCell(row, 'size')) + '</td>' +
    '<td class="col-date"' + metaAttr + '>' + renderCellScrollWrap('date', renderFolderMetadataCell(row, 'date')) + '</td>' +
    renderViewCell(row, context) +
    renderSyncCell(row, context);
}

function renderPlaceholderRowCells() {
  return '<td class="col-name"><div class="browse-cell-scroll browse-cell-scroll-name"><span class="browse-placeholder-bar browse-placeholder-name">Loading\u2026</span></div></td>' +
    '<td class="col-type"><div class="browse-cell-scroll browse-cell-scroll-type"><span class="browse-placeholder-bar browse-placeholder-short"></span></div></td>' +
    '<td class="col-status"><div class="browse-cell-scroll browse-cell-scroll-status"><span class="browse-placeholder-bar browse-placeholder-short"></span></div></td>' +
    '<td class="col-size"><div class="browse-cell-scroll browse-cell-scroll-size"><span class="browse-placeholder-bar browse-placeholder-short"></span></div></td>' +
    '<td class="col-date"><div class="browse-cell-scroll browse-cell-scroll-date"><span class="browse-placeholder-bar browse-placeholder-med"></span></div></td>' +
    '<td class="view-actions"><div class="browse-cell-scroll browse-cell-scroll-view"></div></td>' +
    '<td class="sync"><div class="browse-cell-scroll browse-cell-scroll-sync"></div></td>';
}

function renderBrowseRow(row, context) {
  if (row && row.__placeholder) {
    return '<tr class="browse-row-placeholder" data-browse-placeholder="1" data-browse-row-id="' + esc(row.id) + '" data-row-index="' + esc(row.index) + '">' +
      renderPlaceholderRowCells() +
      '</tr>';
  }
  var rowClass = row && row.readable_in_active_view === false ? ' class="browse-row-inactive-only"' : '';
  return '<tr' + rowClass + browseRowAttributes(row).join('') + '>' +
    renderBrowseRowCells(row, context) +
    '</tr>';
}

export function createBrowseRow() {
  return document.createElement('tr');
}

export function updateBrowseRow(element, row, context) {
  if (!element || !row) return element;
  if (row.__placeholder) {
    if (typeof window !== 'undefined' && window.UIPopover && typeof window.UIPopover.closeIfInside === 'function') {
      window.UIPopover.closeIfInside(element);
    }
    element.className = 'browse-row-placeholder';
    element.setAttribute('data-browse-placeholder', '1');
    element.setAttribute('data-browse-row-id', String(row.id || ''));
    element.setAttribute('data-row-index', String(row.index != null ? row.index : ''));
    element.removeAttribute('data-row-path');
    element.removeAttribute('data-row-kind');
    element.removeAttribute('data-sort-name');
    element.removeAttribute('data-sort-date');
    element.removeAttribute('data-readable-in-active-view');
    element.removeAttribute('data-folder-path');
    element.removeAttribute('data-file-status-path');
    element.innerHTML = renderPlaceholderRowCells();
    return element;
  }
  element.removeAttribute('data-browse-placeholder');
  element.removeAttribute('data-row-index');
  var prevId = typeof element.getAttribute === 'function' ? element.getAttribute('data-browse-row-id') : '';
  var sameRow = !!(prevId && prevId === row.id);
  var savedScrollOffsets = sameRow ? captureRowCellScrollOffsets(element) : null;
  var focusedSelector = null;
  if (
    sameRow
    && typeof document !== 'undefined'
    && document.activeElement
    && typeof element.contains === 'function'
    && element.contains(document.activeElement)
  ) {
    if (document.activeElement.classList && document.activeElement.classList.contains('browse-status-trigger')) {
      focusedSelector = '.browse-status-trigger';
    } else if (document.activeElement.classList && document.activeElement.classList.contains('name')) {
      focusedSelector = 'a.name';
    }
  }
  if (typeof window !== 'undefined' && window.UIPopover && typeof window.UIPopover.closeIfInside === 'function') {
    window.UIPopover.closeIfInside(element);
  }
  element.className = row.readable_in_active_view === false ? 'browse-row-inactive-only' : '';
  var attrMap = browseRowAttrMap(row);
  Object.keys(attrMap).forEach(function (key) {
    if (attrMap[key] !== null) element.setAttribute(key, attrMap[key]);
    else element.removeAttribute(key);
  });
  element.innerHTML = renderBrowseRowCells(row, context);
  // element.innerHTML replaces all child .browse-cell-scroll nodes with fresh
  // elements whose scrollLeft is already 0, so reading/resetting scrollLeft
  // here would force a synchronous layout on every recycled row for no effect.
  if (sameRow && savedScrollOffsets) {
    restoreRowCellScrollOffsets(element, savedScrollOffsets);
  }
  if (focusedSelector && typeof element.querySelector === 'function') {
    var restoreFocusEl = element.querySelector(focusedSelector);
    if (restoreFocusEl && typeof restoreFocusEl.focus === 'function') {
      try {
        restoreFocusEl.focus({preventScroll: true});
      } catch (_err) {
        restoreFocusEl.focus();
      }
    }
  }
  return element;
}

function renderSpacerRow(height) {
  if (!height) return '';
  return '<tr class="browse-virtual-spacer" aria-hidden="true">' +
    '<td colspan="7" style="height:' + esc(height) + 'px"></td>' +
    '</tr>';
}

export function loadingRowHtml(message) {
  return '<tr><td colspan="7" class="empty">' + esc(message || 'Loading folder listing...') + '</td></tr>';
}

export function errorRowHtml(message) {
  return '<tr><td colspan="7" class="empty">' + esc(message || 'Could not load folder listing.') + '</td></tr>';
}

export function emptyRowHtml(message) {
  return '<tr><td colspan="7" class="empty">' + esc(message || 'This folder is empty.') + '</td></tr>';
}

export function renderBrowseRowsBody(rows, context) {
  if (!rows || rows.length === 0) {
    return emptyRowHtml('This folder is empty.');
  }
  return rows.map(function (row) {
    return renderBrowseRow(row, context);
  }).join('');
}

export function renderVirtualBrowseRowsBody(rows, windowState, context) {
  if (!rows || rows.length === 0) {
    return renderBrowseRowsBody(rows, context);
  }
  var startIndex = Math.max(0, Number(windowState && windowState.startIndex) || 0);
  var endIndex = Math.min(rows.length, Number(windowState && windowState.endIndex) || rows.length);
  var slice = rows.slice(startIndex, endIndex);
  return renderSpacerRow(windowState && windowState.topSpacerHeight) +
    slice.map(function (row) { return renderBrowseRow(row, context); }).join('') +
    renderSpacerRow(windowState && windowState.bottomSpacerHeight);
}

export function renderBreadcrumbs(items) {
  if (!Array.isArray(items) || items.length === 0) return '<a href="/">Dropbox</a>';
  return items.map(function (item) {
    return '<a href="' + esc(item.href) + '">' + esc(item.name) + '</a>';
  }).join(' / ');
}
