import {buildBrowseListingEndpoint, buildBrowsePageHref, createBrowseClientId} from './api.js';
import {initBrowseCellScroll} from './cell-scroll.js';
import {initBrowseColumnResizing} from './columns.js';
import {hydrateBrowseListingPayload, materializeBrowseRow} from './compact.js';
import {startFolderInfoPolling} from './folder-info.js';
import {initBrowseHorizontalScrollbar} from './horizontal-scrollbar.js';
import {initImageHoverPreview} from './image-hover-preview.js';
import {createBrowseListingCache, listingCacheKeyForRequest} from './listing-cache.js';
import {listingWarningMessage} from './listing-warning.js';
import {readBrowseHref, readBrowseLocation, shouldInterceptBrowseLink} from './navigation.js';
import {
  createBrowseRow,
  emptyRowHtml,
  errorRowHtml,
  loadingRowHtml,
  renderBreadcrumbs,
  renderBrowseRowsBody,
  updateBrowseRow,
} from './render.js';
import {collectBrowseTypeOptions, filterBrowseRows, hasActiveBrowseFilters, normalizeBrowseFilters} from './search.js';
import {applyBrowseSnapshot, createBrowseState, setBrowseError, setBrowseLoading} from './state.js';
import {nextBrowseSortState, sortBrowseRows} from './sort.js';
import {
  BROWSE_SORT_SETTING_KEY,
  readBrowseSortState,
  writeBrowseSortState,
} from './sort-settings.js';
import {buildStatusDetailModel} from './status.js';
import {initBrowseThumbnails} from './thumbnails.js';
import {createTouchScrollbarController} from './touch-scrollbar.js';
import {
  DEFAULT_VIRTUAL_OVERSCAN,
  DEFAULT_VIRTUAL_ROW_HEIGHT,
  DEFAULT_VIRTUAL_THRESHOLD,
  createVirtualRowRecycler,
  insertBeforeChild,
  readTableViewport,
  rowIndexForScrollPosition,
  scrollOffsetForVirtualRow,
  shouldVirtualizeRows,
} from './virtual-list.js';
import {
  buildWindowQueryKey,
  createBrowseWindowStore,
  createPlaceholderBrowseRow,
} from './window-store.js';

function escapeHtml(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function renderHeaderMetaHtml(page, breadcrumbs) {
  var items = Array.isArray(breadcrumbs) ? breadcrumbs : [];
  var rootHref = items.length > 0 && items[0] && items[0].href ? items[0].href : '/';
  if (!page || !page.local_root_name) {
    return escapeHtml(page.remote) + ' / ' + renderBreadcrumbs(items);
  }
  var parts = [];
  parts.push(escapeHtml((page.local_root_prefix || '') + ' ') + '<a href="' + escapeHtml(rootHref) + '">' + escapeHtml(page.local_root_name) + '</a>');
  items.slice(1).forEach(function (item) {
    parts.push('<a href="' + escapeHtml(item.href) + '">' + escapeHtml(item.name) + '</a>');
  });
  return parts.join(' \\ ');
}

function updateUpLevelLink(breadcrumbs) {
  var link = document.getElementById('browse-up-level');
  if (!link) return;
  var items = breadcrumbs || [];
  if (items.length >= 2) {
    var parent = items[items.length - 2] || {};
    link.setAttribute('href', parent.href || '/');
    link.removeAttribute('aria-disabled');
    link.removeAttribute('tabindex');
    return;
  }
  link.setAttribute('href', '/');
  link.setAttribute('aria-disabled', 'true');
  link.setAttribute('tabindex', '-1');
}

function scrollBreadcrumbToCurrentFolder(meta) {
  var nav = meta && meta.parentElement;
  if (!nav || nav.scrollWidth <= nav.clientWidth + 1) return;
  nav.scrollLeft = nav.scrollWidth;
}

function contentWidth(node) {
  if (!node) return 0;
  var style = window.getComputedStyle(node);
  var gap = parseFloat(style.columnGap || style.gap) || 0;
  var width = 0;
  var count = 0;
  Array.prototype.forEach.call(node.children, function (child) {
    width += child.getBoundingClientRect().width;
    count += 1;
  });
  if (count > 1) width += gap * (count - 1);
  return width;
}

function pathTextWidth(meta) {
  // The breadcrumb is direction:rtl. A DOM range inside that box reports the
  // stretched flex width in some browsers, which makes a short path look
  // clipped and wraps the top bar. Measure the text on its own instead.
  if (!meta || !document.body) return 0;
  var probe = document.createElement('span');
  var style = window.getComputedStyle(meta);
  probe.style.position = 'absolute';
  probe.style.left = '-9999px';
  probe.style.top = '0';
  probe.style.visibility = 'hidden';
  probe.style.whiteSpace = 'nowrap';
  probe.style.direction = 'ltr';
  probe.style.font = style.font;
  probe.style.letterSpacing = style.letterSpacing;
  probe.style.fontWeight = style.fontWeight;
  probe.style.fontSize = style.fontSize;
  probe.style.fontFamily = style.fontFamily;
  probe.textContent = meta.textContent || '';
  document.body.appendChild(probe);
  var width = probe.getBoundingClientRect().width;
  probe.remove();
  return width;
}

function syncTopbarFit() {
  var header = document.querySelector('header.browse-topbar');
  var row = document.querySelector('.browse-topbar-title-row');
  var crumb = document.querySelector('.browse-topbar-breadcrumb');
  var meta = crumb && crumb.querySelector('.meta');
  if (!header || !row || !crumb || !meta) return;
  if (row.clientWidth <= 0) return false;
  var rowStyle = window.getComputedStyle(row);
  var pad = (parseFloat(rowStyle.paddingLeft) || 0) + (parseFloat(rowStyle.paddingRight) || 0);
  var rowGap = parseFloat(rowStyle.columnGap || rowStyle.gap) || 0;
  var path = row.querySelector('.browse-topbar-path');
  var pathGap = path ? (parseFloat(window.getComputedStyle(path).columnGap || window.getComputedStyle(path).gap) || 0) : 0;
  var backendControls = row.querySelector('.browse-backend-controls');
  var toggles = row.querySelector('.sync-toggles');
  var up = row.querySelector('.browse-up-level');
  var backendWidth = backendControls ? backendControls.getBoundingClientRect().width : 0;
  var toggleWidth = contentWidth(toggles);
  var upWidth = up ? up.getBoundingClientRect().width : 0;
  var available = row.clientWidth - pad - backendWidth - toggleWidth - upWidth - pathGap - (backendControls ? rowGap : 0) - (toggles ? rowGap : 0);
  var tight = pathTextWidth(meta) > available + 1;
  var changed = header.classList.contains('is-tight') !== tight;
  header.classList.toggle('is-tight', tight);
  row.classList.toggle('is-tight', tight);
  if (tight) scrollBreadcrumbToCurrentFolder(meta);
  return changed;
}

function installTopbarFit() {
  var row = document.querySelector('.browse-topbar-title-row');
  if (!row || row.dataset.topbarFit === '1') return;
  row.dataset.topbarFit = '1';
  var frame = 0;
  function schedule() {
    if (frame) return;
    frame = window.requestAnimationFrame(function () {
      frame = 0;
      syncTopbarFit();
    });
  }
  schedule();
  if (document.fonts && typeof document.fonts.ready === 'object' && typeof document.fonts.ready.then === 'function') {
    document.fonts.ready.then(schedule);
  }
  if (typeof ResizeObserver === 'function') {
    var observer = new ResizeObserver(schedule);
    observer.observe(row);
    return;
  }
  window.addEventListener('resize', schedule);
}

function updatePageShell(payload) {
  var page = payload.page || {};
  var meta = document.querySelector('header .meta');
  var breadcrumbNav = document.querySelector('.breadcrumbs');
  var refreshLink = document.getElementById('refresh-cache');
  var folderOpenWrap = document.querySelector('[data-folder-open-menu]');
  var folderOpenMenu = document.getElementById('folder-open-menu');
  if (page.title) {
    document.title = page.title;
  }
  if (meta) {
    meta.innerHTML = renderHeaderMetaHtml(page, payload.breadcrumbs || []);
  }
  updateUpLevelLink(payload.breadcrumbs || []);
  syncTopbarFit();
  if (refreshLink) {
    refreshLink.setAttribute('href', page.refresh_href || refreshLink.getAttribute('href') || '/');
    refreshLink.setAttribute('title', 'Refresh cached metadata for this folder');
  }
  if (breadcrumbNav && refreshLink && refreshLink.parentElement !== breadcrumbNav) {
    breadcrumbNav.textContent = '';
    breadcrumbNav.appendChild(refreshLink);
  }
  if (folderOpenMenu && Array.isArray(page.backend_links)) {
    var links = page.backend_links;
    folderOpenMenu.textContent = '';
    for (var li = 0; li < links.length; li++) {
      var entry = links[li] || {};
      if (entry.kind === 'copy_local') {
        var copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'folder-open-item copy-path';
        copyBtn.setAttribute('role', 'menuitem');
        copyBtn.setAttribute('data-backend-id', entry.backend_id || 'local');
        copyBtn.setAttribute('data-copy-path', entry.path || '');
        copyBtn.textContent = entry.label || 'Copy Folder Path';
        folderOpenMenu.appendChild(copyBtn);
      } else if (entry.kind === 'open_local') {
        var openBtn = document.createElement('button');
        openBtn.type = 'button';
        openBtn.className = 'folder-open-item open-local-explorer';
        openBtn.setAttribute('role', 'menuitem');
        openBtn.setAttribute('data-backend-id', entry.backend_id || 'local');
        openBtn.setAttribute('data-open-local-rel', entry.rel_path || '');
        if (entry.path) openBtn.title = entry.path;
        openBtn.textContent = entry.label || 'Open in Explorer';
        folderOpenMenu.appendChild(openBtn);
      } else if (entry.kind === 'remote_web' && entry.url) {
        var linkEl = document.createElement('a');
        linkEl.className = 'folder-open-item' + (entry.backend_id === 'dropbox' ? ' dropbox-link' : '');
        linkEl.setAttribute('role', 'menuitem');
        linkEl.setAttribute('data-backend-id', entry.backend_id || '');
        linkEl.setAttribute('href', entry.url);
        linkEl.setAttribute('target', '_blank');
        linkEl.setAttribute('rel', 'noopener noreferrer');
        linkEl.textContent = entry.label || 'Go to Remote';
        folderOpenMenu.appendChild(linkEl);
      } else if (entry.kind === 'delete_local_only_bat') {
        var delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'folder-open-item folder-open-item-danger batch-delete-command';
        delBtn.setAttribute('role', 'menuitem');
        delBtn.setAttribute('data-batch-action', 'download_local_only_delete_bat');
        delBtn.textContent = entry.label || 'DL .bat file to delete all local-only files';
        folderOpenMenu.appendChild(delBtn);
      }
    }
    if (folderOpenWrap) {
      folderOpenWrap.hidden = folderOpenMenu.children.length === 0;
    }
  }
  updateListingWarning(payload);
}

var LISTING_WARNING_ID = 'browse-listing-warning';

function listingWarningElement(create) {
  var existing = document.getElementById(LISTING_WARNING_ID);
  if (existing || !create) return existing;
  var shell = document.querySelector('.browse-table-shell');
  if (!shell || !shell.parentNode) return null;
  var banner = document.createElement('div');
  banner.id = LISTING_WARNING_ID;
  banner.className = 'browse-listing-warning';
  banner.setAttribute('role', 'status');
  banner.hidden = true;
  var text = document.createElement('span');
  text.className = 'browse-listing-warning-text';
  var button = document.createElement('button');
  button.type = 'button';
  button.className = 'browse-listing-warning-refresh';
  button.textContent = 'Refresh';
  button.addEventListener('click', function () {
    var client = window.DropboxBrowseClient;
    if (!client || typeof client.reloadCurrentFolder !== 'function') {
      window.location.reload();
      return;
    }
    button.disabled = true;
    button.textContent = 'Refreshing...';
    // The failed listing was never cached, so a normal reload asks Dropbox
    // again without discarding the folder metadata caches. Refresh in place
    // (keeping the rows and scroll position) when the client supports it.
    var reload = typeof client.refreshCurrentFolderInPlace === 'function'
      ? client.refreshCurrentFolderInPlace({refresh: false})
      : client.reloadCurrentFolder({refresh: false, history: 'replace'});
    Promise.resolve(reload).then(
      function () { resetListingWarningButton(button); },
      function () { resetListingWarningButton(button); },
    );
  });
  banner.appendChild(text);
  banner.appendChild(button);
  shell.parentNode.insertBefore(banner, shell);
  return banner;
}

function resetListingWarningButton(button) {
  button.disabled = false;
  button.textContent = 'Refresh';
}


function updateListingWarning(payload) {
  var listing = (payload && payload.listing) || {};
  var message = listingWarningMessage(listing);
  var banner = listingWarningElement(!!message);
  if (!banner) return;
  if (!message) {
    banner.hidden = true;
    banner.removeAttribute('data-listing-state');
    return;
  }
  banner.querySelector('.browse-listing-warning-text').textContent = message;
  banner.setAttribute('title', 'Dropbox error: ' + String(listing.remote_error));
  banner.setAttribute('data-listing-state', listing.stale ? 'stale' : 'local-only');
  banner.hidden = false;
}

function hideListingWarning() {
  var banner = listingWarningElement(false);
  if (banner) banner.hidden = true;
}

// Banner for a failed in-place refresh: the rows shown are kept but may be
// out of date; its Refresh button retries.
function showListingRefreshFailedWarning(errorMessage) {
  var banner = listingWarningElement(true);
  if (!banner) return;
  banner.querySelector('.browse-listing-warning-text').textContent =
    'Could not refresh the folder listing. The rows shown may be out of date.';
  banner.setAttribute('title', String(errorMessage || 'Could not load folder listing.'));
  banner.setAttribute('data-listing-state', 'refresh-failed');
  banner.hidden = false;
}

function readSetting(key, defaultValue) {
  if (!window.Settings || typeof window.Settings.get !== 'function') return defaultValue;
  return window.Settings.get(key, defaultValue);
}

function writeSetting(key, value) {
  if (!window.Settings || typeof window.Settings.set !== 'function') return;
  window.Settings.set(key, value);
}

function persistedBrowseSortState(path) {
  return readBrowseSortState(path, readSetting(BROWSE_SORT_SETTING_KEY, {}));
}

function persistBrowseSortState(path, sortKey, direction) {
  var entries = readSetting(BROWSE_SORT_SETTING_KEY, {});
  writeSetting(
    BROWSE_SORT_SETTING_KEY,
    writeBrowseSortState(path, sortKey, direction, entries),
  );
}

function browseFilterStorageKey(path) {
  return path || '/';
}

function emptyBrowseFilters() {
  return normalizeBrowseFilters({});
}

function defaultBrowseFilterState() {
  return {
    visible: false,
    filters: emptyBrowseFilters(),
  };
}

function normalizeStoredBrowseFilterState(value) {
  if (!value || typeof value !== 'object') return defaultBrowseFilterState();
  return {
    visible: value.visible !== false,
    filters: normalizeBrowseFilters(value.filters || {}),
  };
}

function readPersistedBrowseFilterState(path) {
  var entries = readSetting('browse-filters-by-path', {});
  if (!entries || typeof entries !== 'object') return defaultBrowseFilterState();
  var entry = entries[browseFilterStorageKey(path)];
  if (!entry) return defaultBrowseFilterState();
  return normalizeStoredBrowseFilterState(entry);
}

function writePersistedBrowseFilterState(path, state) {
  var entries = readSetting('browse-filters-by-path', {});
  var nextEntries = entries && typeof entries === 'object' ? Object.assign({}, entries) : {};
  var key = browseFilterStorageKey(path);
  if (!state || state.visible === false) {
    delete nextEntries[key];
  } else {
    nextEntries[key] = {
      visible: true,
      filters: normalizeBrowseFilters(state.filters || {}),
    };
  }
  writeSetting('browse-filters-by-path', nextEntries);
}

function resolveBrowseFilterState(path, filters) {
  var normalized = normalizeBrowseFilters(filters);
  if (hasActiveBrowseFilters(normalized)) {
    return {
      visible: true,
      filters: normalized,
    };
  }
  return readPersistedBrowseFilterState(path);
}

function getEffectiveBrowseFilters(state) {
  if (!state || !state.filterBarVisible) return emptyBrowseFilters();
  return normalizeBrowseFilters(state.filters);
}

function browseRenderContext(state) {
  return {
    backends: Array.isArray(state && state.backends) ? state.backends : [],
    activeBackend: state && state.backend ? String(state.backend) : '',
    defaultBackend: state && state.defaultBackend ? String(state.defaultBackend) : '',
    localBackend: state && state.localBackend ? String(state.localBackend) : '',
  };
}

function updateBackendControlsAndGuards(state) {
  var body = document.body;
  var select = document.getElementById('browse-backend-select');
  var activeOnlyInput = document.getElementById('browse-active-only');
  var activeBackend = state && state.backend ? String(state.backend) : '';
  var defaultBackend = state && state.defaultBackend ? String(state.defaultBackend) : '';
  var localBackend = state && state.localBackend ? String(state.localBackend) : '';
  if (select && activeBackend && select.value !== activeBackend) {
    select.value = activeBackend;
  }
  if (activeOnlyInput) {
    activeOnlyInput.checked = !!(state && state.activeOnly);
  }
  var previousActiveBackend = body ? String(body.dataset.activeBackend || '') : '';
  if (body) {
    body.dataset.activeBackend = activeBackend;
    body.dataset.defaultBackend = defaultBackend;
    body.dataset.localBackend = localBackend;
    body.dataset.activeOnly = state && state.activeOnly ? '1' : '0';
  }
  // Phase 5A: all bottom panes (File Search, Music Player, Video Player, Photo Map)
  // are supported on every readable backend without interrupting active playback.
  if (previousActiveBackend && activeBackend && previousActiveBackend !== activeBackend) {
    window.dispatchEvent(new CustomEvent('browse-backend-changed', {
      detail: {
        previousBackend: previousActiveBackend,
        backend: activeBackend,
        defaultBackend: defaultBackend,
        activeOnly: Boolean(state && state.activeOnly),
        path: state && state.path ? String(state.path) : '',
      },
    }));
  }
}

function updateBodyDataset(state) {
  var body = document.body;
  if (!body) return;
  var effectiveFilters = getEffectiveBrowseFilters(state);
  body.dataset.currentFolderPath = state.path;
  body.dataset.currentSortKey = state.sort;
  body.dataset.currentSortDirection = state.dir;
  body.dataset.browseEndpoint = buildBrowseListingEndpoint(state);
  body.dataset.browseRowCount = String(
    state.windowed ? state.windowUnfilteredTotalCount : (state.rows || []).length,
  );
  body.dataset.browseFilterActive = hasActiveBrowseFilters(effectiveFilters) ? '1' : '0';
  body.dataset.browseWindowed = state.windowed ? '1' : '0';
  body.dataset.browseWindowRevision = state.windowed ? String(state.windowRevision || '') : '';
  body.dataset.browseWindowCachedPages = (state.windowed && state.windowStore)
    ? String(state.windowStore.getStats().cachedPages)
    : '0';
  updateBackendControlsAndGuards(state);
}

function updateRefreshHref(state) {
  var refreshLink = document.getElementById('refresh-cache');
  if (!refreshLink) return;
  refreshLink.setAttribute('href', buildBrowsePageHref({
    path: state.path,
    backend: state.backend,
    defaultBackend: state.defaultBackend,
    activeOnly: state.activeOnly,
    sort: state.sort,
    dir: state.dir,
    filters: getEffectiveBrowseFilters(state),
    refresh: true,
  }));
}

function updateSortControls(state) {
  document.querySelectorAll('thead a[data-browse-sort]').forEach(function (link) {
    var key = link.getAttribute('data-browse-sort') || 'name';
    var label = link.getAttribute('data-browse-sort-label') || link.textContent || key;
    var nextState = nextBrowseSortState(state.sort, state.dir, key);
    link.setAttribute('href', buildBrowsePageHref({
      path: state.path,
      backend: state.backend,
      defaultBackend: state.defaultBackend,
      activeOnly: state.activeOnly,
      sort: nextState.sort,
      dir: nextState.dir,
      filters: getEffectiveBrowseFilters(state),
    }));
    var indicator = '';
    if (state.sort === key) indicator = state.dir === 'asc' ? ' ^' : ' v';
    link.textContent = label + indicator;
  });
}

function currentBrowsePageHref(state) {
  return buildBrowsePageHref({
    path: state.path,
    reveal: state.reveal,
    backend: state.backend,
    defaultBackend: state.defaultBackend,
    activeOnly: state.activeOnly,
    sort: state.sort,
    dir: state.dir,
    filters: getEffectiveBrowseFilters(state),
  }, window.location.search);
}

function createVirtualState() {
  return {
    rowHeight: DEFAULT_VIRTUAL_ROW_HEIGHT,
    rowHeightMeasured: false,
    overscan: DEFAULT_VIRTUAL_OVERSCAN,
    threshold: DEFAULT_VIRTUAL_THRESHOLD,
    enabled: false,
    windowKey: '',
    recycler: null,
    createRecycler: null,
    topSpacer: null,
    bottomSpacer: null,
  };
}

function resetVirtualMeasurement(virtualState) {
  virtualState.rowHeight = DEFAULT_VIRTUAL_ROW_HEIGHT;
  virtualState.rowHeightMeasured = false;
  virtualState.windowKey = '';
  if (virtualState.recycler) virtualState.recycler.setRowHeight(virtualState.rowHeight);
}

function setVirtualizationDataset(body, virtualState, windowState, renderCount) {
  if (!body) return;
  body.dataset.browseVirtualized = virtualState.enabled ? '1' : '0';
  body.dataset.browseRenderCount = String(renderCount || 0);
  if (!virtualState.enabled || !windowState) {
    body.dataset.browseVisibleRange = '';
    return;
  }
  body.dataset.browseVisibleRange = String(windowState.startIndex) + ':' + String(windowState.endIndex);
}

function getFilteredRows(state) {
  return filterBrowseRows(state.rows, getEffectiveBrowseFilters(state), {
    activeOnly: !!(state && state.activeOnly),
    activeBackend: state && state.backend ? state.backend : '',
  });
}

function getSortedFilteredRows(state) {
  if (!state) return [];
  var filters = getEffectiveBrowseFilters(state);
  var cacheKey = String(state.sort || '') + '\x00' + String(state.dir || '') + '\x00'
    + (state.activeOnly ? '1' : '0') + '\x00' + String(state.backend || '') + '\x00'
    + String(filters.query || '') + '\x00' + String(filters.kind || '') + '\x00'
    + String(filters.status || '') + '\x00' + String(filters.type || '');
  if (
    state._sortedCacheRows === state.rows &&
    state._sortedCacheLen === (Array.isArray(state.rows) ? state.rows.length : -1) &&
    state._sortedCacheKey === cacheKey &&
    Array.isArray(state._sortedCacheResult)
  ) {
    return state._sortedCacheResult;
  }
  var computed = sortBrowseRows(getFilteredRows(state), state.sort, state.dir);
  state._sortedCacheRows = state.rows;
  state._sortedCacheLen = Array.isArray(state.rows) ? state.rows.length : -1;
  state._sortedCacheKey = cacheKey;
  state._sortedCacheResult = computed;
  return computed;
}

function browsePreviewMetaText(row) {
  var kindLabel = row.kind === 'folder' ? 'Folder' : (row.type_label || 'File');
  return kindLabel + ' - ' + (row.status_label || '');
}

function browsePreviewDetailText(row, sortKey) {
  if (sortKey === 'size') {
    if (row.count_display && row.size_display && row.size_display !== '—') return row.size_display + ' (' + row.count_display + ')';
    if (row.count_display) return row.count_display;
    if (row.size_display && row.size_display !== '—') return row.size_display;
  }
  if (sortKey === 'date' && row.date_display) return row.date_display;
  if (sortKey === 'type' && row.type_label) return 'Type: ' + row.type_label;
  if (sortKey === 'status' && row.status_label) return 'Status: ' + row.status_label;
  if (row.kind === 'folder' && row.count_display) return row.count_display;
  if (row.date_display) return row.date_display;
  if (row.size_display && row.size_display !== '—') return row.size_display;
  return '';
}

function renderSelectOptions(select, values, activeValue) {
  if (!select) return;
  var safeActiveValue = activeValue && activeValue !== 'all' ? String(activeValue) : 'all';
  var options = ['all'].concat(values || []);
  if (safeActiveValue !== 'all' && options.indexOf(safeActiveValue) === -1) options.push(safeActiveValue);
  var key = options.join('\x00');
  if (select._browseOptionsKey !== key) {
    select._browseOptionsKey = key;
    select.innerHTML = options.map(function (value) {
      var label = value === 'all' ? 'All' : value;
      return '<option value="' + escapeHtml(value) + '">' + escapeHtml(label) + '</option>';
    }).join('');
  }
  if (select.value !== safeActiveValue) select.value = safeActiveValue;
}

function closePopoverIfInside(container) {
  if (typeof window !== 'undefined' && window.UIPopover && typeof window.UIPopover.closeIfInside === 'function') {
    window.UIPopover.closeIfInside(container);
  }
}

function updateFilterControls(state, visibleCountOverride) {
  var bar = document.getElementById('browse-filter-bar');
  var toggle = document.getElementById('browse-filter-toggle');
  var query = document.getElementById('browse-filter-query');
  var kind = document.getElementById('browse-filter-kind');
  var status = document.getElementById('browse-filter-status');
  var type = document.getElementById('browse-filter-type');
  var count = document.getElementById('browse-filter-count');
  var reset = document.getElementById('browse-filter-reset');
  if (!bar || !toggle || !query || !kind || !status || !type || !count || !reset) return;
  var visibleCount = typeof visibleCountOverride === 'number'
    ? visibleCountOverride
    : (state.windowed ? state.windowTotalCount : getFilteredRows(state).length);
  var totalRows = state.windowed
    ? state.windowUnfilteredTotalCount
    : (Array.isArray(state.rows) ? state.rows.length : 0);
  var typeOptions = state.windowed
    ? (Array.isArray(state.windowTypeOptions) ? state.windowTypeOptions : [])
    : collectBrowseTypeOptions(state.rows);
  bar.hidden = !state.filterBarVisible;
  bar.classList.toggle('hidden', !state.filterBarVisible);
  toggle.textContent = state.filterBarVisible ? 'Hide Filters' : 'Show Filters';
  if (query.value !== state.filters.query) query.value = state.filters.query;
  kind.value = state.filters.kind;
  status.value = state.filters.status;
  renderSelectOptions(type, typeOptions, state.filters.type);
  count.textContent = 'Showing ' + String(visibleCount) + ' of ' + String(totalRows) + ' items';
  reset.disabled = !hasActiveBrowseFilters(state.filters);
}

function destroyBrowseVirtualRecycler(virtualState) {
  if (virtualState.recycler) virtualState.recycler.destroy();
  virtualState.recycler = null;
  virtualState.topSpacer = null;
  virtualState.bottomSpacer = null;
}

function setBrowseSpacerHeight(spacer, height) {
  var cell;
  var numericHeight = Math.max(0, Number(height) || 0);
  var shouldHide = !(numericHeight > 0);
  if (!spacer) return;
  if (spacer.hidden !== shouldHide) spacer.hidden = shouldHide;
  cell = spacer.firstElementChild;
  if (cell) {
    var heightText = String(numericHeight) + 'px';
    if (cell.style.height !== heightText) cell.style.height = heightText;
  }
}

function renderRows(mount, state, virtualState, options) {
  var body = document.body;
  var force = !!(options && options.force);
  var skipWindowFetch = !!(options && options.skipWindowFetch);
  if (state.windowed && state.windowStore) {
    var totalCount = Math.max(0, Number(state.windowTotalCount) || 0);
    var unfilteredCount = Math.max(0, Number(state.windowUnfilteredTotalCount) || 0);
    updateFilterControls(state, totalCount);
    if (totalCount === 0) {
      closePopoverIfInside(mount);
      destroyBrowseVirtualRecycler(virtualState);
      mount.innerHTML = emptyRowHtml(
        unfilteredCount > 0
          ? 'No rows match the current filters.'
          : 'This folder is empty.',
      );
      virtualState.enabled = false;
      virtualState.windowKey = 'empty:0:' + String(unfilteredCount);
      setVirtualizationDataset(body, virtualState, null, 0);
      updateBodyDataset(state);
      updateRefreshHref(state);
      updateSortControls(state);
      body.dataset.browseFilteredRowCount = '0';
      return;
    }
    if (shouldVirtualizeRows(totalCount, {threshold: virtualState.threshold})) {
      virtualState.enabled = true;
      if (virtualState.recycler && virtualState.bottomSpacer && virtualState.bottomSpacer.parentNode !== mount) {
        destroyBrowseVirtualRecycler(virtualState);
      }
      if (!virtualState.recycler) {
        if (typeof virtualState.createRecycler !== 'function') {
          throw new Error('browse virtual recycler factory is not installed');
        }
        closePopoverIfInside(mount);
        mount.innerHTML = '';
        virtualState.recycler = virtualState.createRecycler(mount);
      }
      virtualState.recycler.setData(totalCount, function (index) {
        return state.windowStore.getRow(index) || createPlaceholderBrowseRow(index);
      });
      var winWindowState = virtualState.recycler.render(force);
      setVirtualizationDataset(body, virtualState, winWindowState, winWindowState ? (winWindowState.endIndex - winWindowState.startIndex) : 0);
      if (!skipWindowFetch && winWindowState && typeof virtualState.onWindowRange === 'function') {
        virtualState.onWindowRange(winWindowState.startIndex, winWindowState.endIndex);
      }
    } else {
      closePopoverIfInside(mount);
      destroyBrowseVirtualRecycler(virtualState);
      var smallRows = [];
      var hasPlaceholder = false;
      for (var si = 0; si < totalCount; si += 1) {
        var cachedRow = state.windowStore.getRow(si);
        if (!cachedRow) {
          hasPlaceholder = true;
          cachedRow = createPlaceholderBrowseRow(si);
        }
        smallRows.push(cachedRow);
      }
      mount.innerHTML = renderBrowseRowsBody(smallRows, browseRenderContext(state));
      virtualState.enabled = false;
      virtualState.windowKey = 'window-small:' + String(totalCount);
      setVirtualizationDataset(body, virtualState, null, totalCount);
      if (!skipWindowFetch && hasPlaceholder && typeof virtualState.onWindowRange === 'function') {
        virtualState.onWindowRange(0, totalCount);
      }
    }
    body.dataset.browseFilteredRowCount = String(totalCount);
    updateBodyDataset(state);
    updateRefreshHref(state);
    updateSortControls(state);
    return;
  }

  var sortedRows = getSortedFilteredRows(state);
  updateFilterControls(state, sortedRows.length);
  if (sortedRows.length === 0) {
    closePopoverIfInside(mount);
    destroyBrowseVirtualRecycler(virtualState);
    mount.innerHTML = emptyRowHtml(
      Array.isArray(state.rows) && state.rows.length > 0
        ? 'No rows match the current filters.'
        : 'This folder is empty.',
    );
    virtualState.enabled = false;
    virtualState.windowKey = 'empty:0:' + String((state.rows || []).length);
    setVirtualizationDataset(body, virtualState, null, 0);
    updateBodyDataset(state);
    updateRefreshHref(state);
    updateSortControls(state);
    body.dataset.browseFilteredRowCount = '0';
    return;
  }
  if (shouldVirtualizeRows(sortedRows.length, {threshold: virtualState.threshold})) {
    virtualState.enabled = true;
    if (virtualState.recycler && virtualState.bottomSpacer && virtualState.bottomSpacer.parentNode !== mount) {
      destroyBrowseVirtualRecycler(virtualState);
    }
    if (!virtualState.recycler) {
      if (typeof virtualState.createRecycler !== 'function') {
        throw new Error('browse virtual recycler factory is not installed');
      }
      closePopoverIfInside(mount);
      mount.innerHTML = '';
      virtualState.recycler = virtualState.createRecycler(mount);
    }
    virtualState.recycler.setData(sortedRows.length, function (index) {
      return sortedRows[index];
    });
    var windowState = virtualState.recycler.render(force);
    setVirtualizationDataset(body, virtualState, windowState, windowState.endIndex - windowState.startIndex);
  } else {
    closePopoverIfInside(mount);
    destroyBrowseVirtualRecycler(virtualState);
    mount.innerHTML = renderBrowseRowsBody(sortedRows, browseRenderContext(state));
    virtualState.enabled = false;
    virtualState.windowKey = 'full:' + String(sortedRows.length);
    setVirtualizationDataset(body, virtualState, null, sortedRows.length);
  }
  body.dataset.browseFilteredRowCount = String(sortedRows.length);
  updateBodyDataset(state);
  updateRefreshHref(state);
  updateSortControls(state);
}

function renderSnapshot(mount, state, payload, virtualState, onRendered, options) {
  applyBrowseSnapshot(state, payload);
  if (state.windowStore) {
    if (state.windowed) {
      state.windowStore.configureFromPayload(
        payload,
        buildWindowQueryKey(state, getEffectiveBrowseFilters(state)),
        {forceClear: !!(options && options.forceClearWindowStore)},
      );
    } else {
      state.windowStore.reset();
    }
  }
  updatePageShell(payload);
  // An in-place refresh keeps the measured row height: resetting it to the
  // default would shift the virtual spacers and with them the visible rows.
  if (!(options && options.keepMeasurement)) resetVirtualMeasurement(virtualState);
  renderRows(mount, state, virtualState, {force: true, reason: 'snapshot'});
  if (typeof onRendered === 'function') onRendered();
  return startFolderInfoPolling(state, {
    onRowsChanged: function (affectedKeys) {
      var filters = normalizeBrowseFilters(state.filters);
      var filterSensitive =
        (filters.status !== 'all' && affectedKeys.status) ||
        (filters.type !== 'all' && affectedKeys.type) ||
        filters.kind !== 'all';
      if (!affectedKeys[state.sort] && !filterSensitive) return;
      state._sortedCacheResult = null;
      renderRows(mount, state, virtualState, {force: true, reason: 'folder-info'});
      if (typeof onRendered === 'function') onRendered();
    },
    onCurrentComparisonProgressed: options && typeof options.onCurrentComparisonProgressed === 'function'
      ? options.onCurrentComparisonProgressed
      : null,
  });
}

function isModifiedClick(event) {
  return event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
}

function initBrowse() {
  installTopbarFit();
  var body = document.body;
  if (!body || body.dataset.clientRender !== '1') return;
  var mount = document.getElementById('browse-rows');
  if (!mount) return;
  var horizontalScrollbar = initBrowseHorizontalScrollbar({
    document: document,
    window: window,
    shell: document.querySelector('.browse-table-shell'),
    scrollContainer: document.querySelector('main'),
    logPanel: document.getElementById('log-panel'),
  });
  var browseColumns = initBrowseColumnResizing({
    document: document,
    window: window,
    onWidthsChanged: function () {
      horizontalScrollbar.refresh();
    },
  });
  initImageHoverPreview({document: document, window: window, root: mount});
  initBrowseCellScroll({document: document, root: mount});
  var thumbnailLoader = initBrowseThumbnails({document: document, window: window, root: mount});
  var scrollPreview = document.getElementById('browse-scroll-preview');
  var scrollPreviewIndex = document.getElementById('browse-scroll-preview-index');
  var scrollPreviewName = document.getElementById('browse-scroll-preview-name');
  var scrollPreviewMeta = document.getElementById('browse-scroll-preview-meta');
  var scrollPreviewDetail = document.getElementById('browse-scroll-preview-detail');
  var touchScrollbar = document.getElementById('browse-touch-scrollbar');
  var touchScrollbarThumb = document.getElementById('browse-touch-scrollbar-thumb');
  var pageScrollEl = document.querySelector('main');

  var initialBackendsPayload = null;
  try {
    initialBackendsPayload = body.dataset.backendsJson ? JSON.parse(body.dataset.backendsJson) : null;
  } catch (_err) {
    initialBackendsPayload = null;
  }
  var initialBackends = initialBackendsPayload && Array.isArray(initialBackendsPayload.backends)
    ? initialBackendsPayload.backends
    : [];
  var initialDefaultBackend = (initialBackendsPayload && initialBackendsPayload.default_backend)
    || body.dataset.defaultBackend
    || '';
  var initialLocalBackend = (initialBackendsPayload && initialBackendsPayload.local_backend)
    || body.dataset.localBackend
    || '';
  function isSelectableReadableBackend(backendId) {
    if (!backendId) return false;
    if (!initialBackends.length) return true;
    return initialBackends.some(function (b) {
      if (!b || b.id !== backendId) return false;
      if (b.capabilities && typeof b.capabilities.readable === 'boolean') return b.capabilities.readable;
      return b.readable !== false;
    });
  }

  var locationState = readBrowseLocation(window.location.search);
  var urlHadExplicitBackend = new URLSearchParams(window.location.search || '').has('backend');
  var hasBackendPickerInDom = !!document.getElementById('browse-backend-select');
  var persistedBackend = hasBackendPickerInDom ? readSetting('browse-active-backend', '') : '';
  var initialBackend = locationState.backend
    || (!urlHadExplicitBackend && hasBackendPickerInDom && isSelectableReadableBackend(persistedBackend) ? persistedBackend : '')
    || body.dataset.activeBackend
    || initialDefaultBackend;
  var state = createBrowseState(Object.assign({}, locationState, {
    backend: initialBackend,
    defaultBackend: initialDefaultBackend,
    localBackend: initialLocalBackend,
    backends: initialBackends,
  }));
  var initialSortState = persistedBrowseSortState(state.path);
  state.sort = initialSortState.key;
  state.dir = initialSortState.direction;
  var browseListingCache = createBrowseListingCache();
  var browseWindowStore = createBrowseWindowStore();
  state.windowStore = browseWindowStore;
  var requestVersion = 0;
  var currentController = null;
  var currentListingPromise = null;
  var stopFolderPolling = function () {};
  var virtualState = createVirtualState();
  var windowFetchTimer = null;
  var windowFilterFetchTimer = null;
  var windowRetryTimer = null;
  var lastRequestedRange = null;
  var pendingKeyboardFocusIndex = null;
  var WINDOW_SCRUB_FETCH_DEBOUNCE_MS = 40;
  var WINDOW_QUERY_DEBOUNCE_MS = 160;
  var WINDOW_MAX_AUTO_RETRIES = 2;
  var revealFrameRequested = false;
  var revealAttemptCount = 0;
  var filterUrlTimer = null;
  var FILTER_URL_DEBOUNCE_MS = 300;
  var previewHideTimer = null;
  var previewScrollbarDragActive = false;
  var PREVIEW_HIDE_DELAY_MS = 360;
  var PREVIEW_DRAG_RELEASE_DELAY_MS = 140;
  var SCROLLBAR_GUTTER_PX = 30;
  var BROWSE_ENTRY_STATE_KEY = 'browseEntryId';
  var BROWSE_SCROLL_STORAGE_KEY = 'dropbox-browser.browse-scroll-positions';
  var BROWSE_SCROLL_STORAGE_LIMIT = 100;
  // Last scroll offset per folder path, so a forward navigation into a folder
  // visited earlier in this tab (breadcrumb, folder row, any folder link)
  // comes back where the user left it. Same cap and LRU order as above.
  var BROWSE_PATH_SCROLL_STORAGE_KEY = 'dropbox-browser.browse-scroll-positions-by-path';
  var currentBrowseEntryId = '';
  var browseScrollPositions = null;
  var browsePathScrollPositions = null;
  var initialFilterState = resolveBrowseFilterState(state.path, state.filters);
  state.filters = initialFilterState.filters;
  state.filterBarVisible = initialFilterState.visible;
  body.dataset.browseScrollPreview = 'hidden';
  body.dataset.browseScrollPreviewIndex = '';

  function logRevealDebug(level, message, extra) {
    if (!window.ClientLogger) return;
    window.ClientLogger.log('browse-reveal', level, message, extra || {});
  }

  function scrollPageToTop() {
    if (pageScrollEl && pageScrollEl.scrollHeight > pageScrollEl.clientHeight) {
      pageScrollEl.scrollTop = 0;
      return;
    }
    window.scrollTo(0, 0);
  }

  // Scroll restoration for same-document history entries.
  //
  // The browse page scrolls <main> (body.has-log-panel), which the browser's
  // native history scroll restoration does not track, and every navigation
  // swaps the listing for a loading row before the new listing arrives. Each
  // history entry therefore carries a browseEntryId in history.state; the
  // offset of the entry being left is recorded (while its listing is still
  // mounted) under that id in sessionStorage, and is re-applied after the
  // listing for the destination entry has rendered. New entries start at the
  // top. sessionStorage keeps offsets across reload and cross-document Back.
  function readBrowseScrollTop() {
    if (pageScrollEl && pageScrollEl.scrollHeight > pageScrollEl.clientHeight) {
      return pageScrollEl.scrollTop;
    }
    return typeof window.scrollY === 'number' ? window.scrollY : 0;
  }

  function historyStateWith(patch) {
    var current = window.history.state;
    var base = current && typeof current === 'object' ? current : {};
    return Object.assign({}, base, patch || {});
  }

  function createBrowseEntryId() {
    return String(Date.now().toString(36)) + '-' + Math.random().toString(36).slice(2, 10);
  }

  function browseEntryState(entryId) {
    var value = {};
    value[BROWSE_ENTRY_STATE_KEY] = entryId;
    return value;
  }

  function browseEntryIdFromHistoryState(historyState) {
    if (!historyState || typeof historyState !== 'object') return '';
    var value = historyState[BROWSE_ENTRY_STATE_KEY];
    return typeof value === 'string' ? value : '';
  }

  function readScrollPositionStore(storageKey) {
    var positions = {order: [], offsets: {}};
    try {
      var parsed = JSON.parse(window.sessionStorage.getItem(storageKey) || 'null');
      if (parsed && Array.isArray(parsed.order) && parsed.offsets && typeof parsed.offsets === 'object') {
        positions = {order: parsed.order.slice(), offsets: Object.assign({}, parsed.offsets)};
      }
    } catch (_error) {
      // Storage may be unavailable or corrupt; fall back to in-memory only.
    }
    return positions;
  }

  function writeScrollPositionStore(storageKey, positions, key, value) {
    positions.order = positions.order.filter(function (id) { return id !== key; });
    positions.order.push(key);
    positions.offsets[key] = value;
    while (positions.order.length > BROWSE_SCROLL_STORAGE_LIMIT) {
      delete positions.offsets[positions.order.shift()];
    }
    try {
      window.sessionStorage.setItem(storageKey, JSON.stringify(positions));
    } catch (_error) {
      // Best effort; the in-memory copy still serves this document.
    }
  }

  function loadBrowseScrollPositions() {
    if (!browseScrollPositions) browseScrollPositions = readScrollPositionStore(BROWSE_SCROLL_STORAGE_KEY);
    return browseScrollPositions;
  }

  function loadBrowsePathScrollPositions() {
    if (!browsePathScrollPositions) browsePathScrollPositions = readScrollPositionStore(BROWSE_PATH_SCROLL_STORAGE_KEY);
    return browsePathScrollPositions;
  }

  function validScrollOffset(value) {
    var number = Number(value);
    return value !== undefined && value !== null && isFinite(number) && number >= 0 ? number : null;
  }

  function savedBrowseScrollTop(entryId) {
    if (!entryId) return null;
    return validScrollOffset(loadBrowseScrollPositions().offsets[entryId]);
  }

  // Keyed by the normalized folder path ('' is the Dropbox root).
  function savedBrowsePathScrollTop(path) {
    if (typeof path !== 'string') return null;
    var offsets = loadBrowsePathScrollPositions().offsets;
    if (!Object.prototype.hasOwnProperty.call(offsets, path)) return null;
    return validScrollOffset(offsets[path]);
  }

  function rememberBrowseScrollPosition() {
    // While a listing is loading the table is collapsed to a loading row, so
    // the live offset no longer describes the current entry.
    if (!currentBrowseEntryId || state.loading) return;
    var offset = Math.round(readBrowseScrollTop());
    writeScrollPositionStore(BROWSE_SCROLL_STORAGE_KEY, loadBrowseScrollPositions(), currentBrowseEntryId, offset);
    writeScrollPositionStore(BROWSE_PATH_SCROLL_STORAGE_KEY, loadBrowsePathScrollPositions(), state.path || '', offset);
  }

  function pushBrowseHistoryEntry(href) {
    currentBrowseEntryId = createBrowseEntryId();
    window.history.pushState(browseEntryState(currentBrowseEntryId), '', href);
  }

  function replaceBrowseHistoryEntry(href) {
    window.history.replaceState(historyStateWith(browseEntryState(currentBrowseEntryId)), '', href);
  }

  function adoptBrowseHistoryEntry(historyState) {
    var entryId = browseEntryIdFromHistoryState(historyState);
    // An entry without its own record (new tab, typed URL, an entry pushed by
    // another script) falls back to the folder's last offset in this tab.
    var path = readBrowseLocation(window.location.search).path;
    if (!entryId) {
      entryId = createBrowseEntryId();
      currentBrowseEntryId = entryId;
      replaceBrowseHistoryEntry(window.location.href);
      return {entryId: entryId, restoreScrollTop: savedBrowsePathScrollTop(path)};
    }
    currentBrowseEntryId = entryId;
    var entryScrollTop = savedBrowseScrollTop(entryId);
    return {
      entryId: entryId,
      restoreScrollTop: entryScrollTop !== null ? entryScrollTop : savedBrowsePathScrollTop(path),
    };
  }

  function restoreBrowseScrollTop(value) {
    setBrowseScrollTop(value);
    // Re-window virtual rows for the restored offset right away instead of
    // waiting for the async scroll event.
    renderAndRefresh({force: false});
  }

  function notifyBrowseFolderChanged(previousPath, nextPath) {
    if (previousPath === nextPath) return;
    window.dispatchEvent(new CustomEvent('browse-folder-changed', {
      detail: {
        previousPath: previousPath,
        path: nextPath,
      },
    }));
  }

  function cancelFilterUrlTimer() {
    if (filterUrlTimer !== null) {
      window.clearTimeout(filterUrlTimer);
      filterUrlTimer = null;
    }
  }

  function cancelWindowTimers() {
    if (windowFetchTimer !== null) {
      window.clearTimeout(windowFetchTimer);
      windowFetchTimer = null;
    }
    if (windowFilterFetchTimer !== null) {
      window.clearTimeout(windowFilterFetchTimer);
      windowFilterFetchTimer = null;
    }
    if (windowRetryTimer !== null) {
      window.clearTimeout(windowRetryTimer);
      windowRetryTimer = null;
    }
  }

  function focusMountedRowByIndex(targetIndex) {
    if (targetIndex === null || targetIndex === undefined || !mount) return false;
    var rowEl = mount.querySelector('tr[data-row-index="' + String(targetIndex) + '"]:not([data-browse-placeholder="1"]):not([hidden])');
    if (!rowEl) return false;
    var targetLink = rowEl.querySelector('a.name, .browse-status-trigger');
    if (targetLink && typeof targetLink.focus === 'function') {
      targetLink.focus();
    }
    if (typeof rowEl.scrollIntoView === 'function') {
      rowEl.scrollIntoView({block: 'nearest'});
    }
    return true;
  }

  function mergeWindowPendingMetadataPaths(payload) {
    var incoming = payload && Array.isArray(payload.pending_metadata_paths) ? payload.pending_metadata_paths : [];
    if (incoming.length === 0) return;
    var existing = Array.isArray(state.pendingMetadataPaths) ? state.pendingMetadataPaths : [];
    var seen = {};
    existing.forEach(function (p) { seen[p] = true; });
    var added = false;
    incoming.forEach(function (p) {
      if (p && !seen[p]) {
        seen[p] = true;
        existing.push(p);
        added = true;
      }
    });
    if (!added) return;
    state.pendingMetadataPaths = existing;
    stopFolderPolling();
    stopFolderPolling = startFolderInfoPolling(state, {
      onRowsChanged: function (affectedKeys) {
        var filters = normalizeBrowseFilters(state.filters);
        var filterSensitive =
          (filters.status !== 'all' && affectedKeys.status) ||
          (filters.type !== 'all' && affectedKeys.type) ||
          filters.kind !== 'all';
        if (!affectedKeys[state.sort] && !filterSensitive) return;
        renderAndRefresh({force: true, reason: 'folder-info'});
      },
      onCurrentComparisonProgressed: function (progress) {
        if (!progress || progress.path !== state.path || progress.backend !== state.backend) return;
        if (window.DropboxBrowseClient && typeof window.DropboxBrowseClient.refreshCurrentFolderInPlace === 'function') {
          window.DropboxBrowseClient.refreshCurrentFolderInPlace({
            expectedPath: progress.path,
            expectedBackend: progress.backend,
            refresh: false,
          });
        }
      },
    });
  }

  function handleWindowPageError(err, _pageIndex, attempts) {
    if (!state.windowed || state.loading) return;
    var attemptNum = Number(attempts) || 1;
    if (attemptNum <= WINDOW_MAX_AUTO_RETRIES) {
      var delayMs = attemptNum === 1 ? 500 : 1500;
      if (windowRetryTimer !== null) window.clearTimeout(windowRetryTimer);
      windowRetryTimer = window.setTimeout(function () {
        windowRetryTimer = null;
        if (!state.windowed || state.loading || !lastRequestedRange) return;
        executeWindowRangeFetch(lastRequestedRange.startIndex, lastRequestedRange.endIndex);
      }, delayMs);
      return;
    }
    showListingRefreshFailedWarning(err && err.message ? err.message : 'Could not load folder window.');
  }

  function fetchWindowPageFromServer(req) {
    var effectiveFilters = getEffectiveBrowseFilters(state);
    var endpoint = buildBrowseListingEndpoint({
      path: state.path,
      backend: state.backend,
      defaultBackend: state.defaultBackend,
      activeOnly: state.activeOnly,
      sort: state.sort,
      dir: state.dir,
      filters: effectiveFilters,
    }, {
      offset: req.offset,
      limit: req.limit,
      includeFilters: true,
      filters: effectiveFilters,
      clientId: state.clientId,
      navSeq: state.navSeq,
    });
    var fetchOpts = {headers: {'X-Browse-Compact': '2'}};
    if (req.signal) fetchOpts.signal = req.signal;
    return fetch(endpoint, fetchOpts).then(function (response) {
      if (!response.ok) throw new Error('Could not load folder window.');
      return response.json().then(function (rawPayload) {
        return hydrateBrowseListingPayload(rawPayload);
      });
    });
  }

  function handleWindowPageLoaded(result) {
    if (!state.windowed || state.loading) return;
    if (result && result.payload && result.payload.window) {
      var win = result.payload.window;
      state.windowTotalCount = Math.max(0, Number(win.total_count) || 0);
      state.windowUnfilteredTotalCount = Math.max(0, Number(win.unfiltered_total_count) || state.windowTotalCount);
      state.windowRevision = String(win.window_revision || '');
      if (Array.isArray(win.type_options)) {
        state.windowTypeOptions = win.type_options.slice();
      }
      mergeWindowPendingMetadataPaths(result.payload);
    }
    renderAndRefresh({force: true, keepMeasurement: true, skipWindowFetch: !(result && result.revisionChanged)});
    if (pendingKeyboardFocusIndex !== null && focusMountedRowByIndex(pendingKeyboardFocusIndex)) {
      pendingKeyboardFocusIndex = null;
    }
    if (body && state.windowStore) {
      body.dataset.browseWindowCachedPages = String(state.windowStore.getStats().cachedPages);
      body.dataset.browseWindowRevision = String(state.windowRevision || '');
    }
  }

  function executeWindowRangeFetch(startIndex, endIndex) {
    if (!state.windowed || state.loading || !state.windowStore || state.windowTotalCount <= 0) return;
    state.windowStore.ensureRange(
      startIndex,
      endIndex,
      fetchWindowPageFromServer,
      handleWindowPageLoaded,
      handleWindowPageError,
    );
  }

  function requestWindowPagesForRange(startIndex, endIndex) {
    if (!state.windowed || state.loading || !state.windowStore || state.windowTotalCount <= 0) return;
    lastRequestedRange = {startIndex: startIndex, endIndex: endIndex};
    var isScrubbing = previewScrollbarDragActive || touchScrollbarController.isDragging();
    if (isScrubbing) {
      if (windowFetchTimer !== null) window.clearTimeout(windowFetchTimer);
      windowFetchTimer = window.setTimeout(function () {
        windowFetchTimer = null;
        if (lastRequestedRange) {
          executeWindowRangeFetch(lastRequestedRange.startIndex, lastRequestedRange.endIndex);
        }
      }, WINDOW_SCRUB_FETCH_DEBOUNCE_MS);
      return;
    }
    if (windowFetchTimer !== null) {
      window.clearTimeout(windowFetchTimer);
      windowFetchTimer = null;
    }
    executeWindowRangeFetch(startIndex, endIndex);
  }

  function flushPendingWindowRangeFetch() {
    if (windowFetchTimer !== null) {
      window.clearTimeout(windowFetchTimer);
      windowFetchTimer = null;
    }
    if (lastRequestedRange) {
      executeWindowRangeFetch(lastRequestedRange.startIndex, lastRequestedRange.endIndex);
    }
  }

  function reloadWindowedCurrentView(opts) {
    var settings = opts || {};
    var effectiveFilters = getEffectiveBrowseFilters(state);
    return loadBrowseState({
      path: state.path,
      backend: state.backend,
      activeOnly: state.activeOnly,
      sort: state.sort,
      dir: state.dir,
      filters: effectiveFilters,
      refresh: !!settings.refresh,
    }, {
      history: 'none',
      inPlace: true,
      resetScrollToTop: settings.resetScrollToTop !== false,
      explicitOffset: typeof settings.explicitOffset === 'number' ? settings.explicitOffset : 0,
      includeFilters: true,
    });
  }

  function cancelPreviewHideTimer() {
    if (previewHideTimer !== null) {
      window.clearTimeout(previewHideTimer);
      previewHideTimer = null;
    }
  }

  var touchScrollbarController = createTouchScrollbarController({
    railEl: touchScrollbar,
    thumbEl: touchScrollbarThumb,
    scrollEl: pageScrollEl,
    body: body,
    isEnabled: function () {
      return !state.loading;
    },
    onDragStart: function () {
      previewScrollbarDragActive = true;
      if (thumbnailLoader && typeof thumbnailLoader.setPaused === 'function') {
        thumbnailLoader.setPaused(true);
      }
    },
    onScrub: function () {
      if (virtualState.enabled && virtualState.recycler) virtualState.recycler.schedule(false);
      updateScrollPreview({persistent: true});
    },
    onDragEnd: function (cancelled) {
      previewScrollbarDragActive = false;
      if (thumbnailLoader && typeof thumbnailLoader.setPaused === 'function') {
        thumbnailLoader.setPaused(false);
      }
      flushPendingWindowRangeFetch();
      if (cancelled) {
        hideScrollPreview();
      } else if (body.dataset.browseScrollPreview === 'visible') {
        scheduleScrollPreviewHide(PREVIEW_DRAG_RELEASE_DELAY_MS);
      }
    },
  });

  function syncTouchScrollbar() {
    touchScrollbarController.sync();
  }

  function endTouchScrollbarDrag(cancelled) {
    touchScrollbarController.endDrag(cancelled);
  }

  function hideScrollPreview() {
    cancelPreviewHideTimer();
    body.dataset.browseScrollPreview = 'hidden';
    body.dataset.browseScrollPreviewIndex = '';
    if (!scrollPreview) return;
    scrollPreview.classList.add('hidden');
    scrollPreview.setAttribute('aria-hidden', 'true');
  }

  function scheduleScrollPreviewHide(delay) {
    cancelPreviewHideTimer();
    previewHideTimer = window.setTimeout(function () {
      previewHideTimer = null;
      if (previewScrollbarDragActive) return;
      hideScrollPreview();
    }, delay);
  }

  function updateScrollPreview(options) {
    if (!scrollPreview || state.loading || !virtualState.enabled) {
      hideScrollPreview();
      return;
    }
    var rows = state.windowed ? null : getSortedFilteredRows(state);
    var totalCount = state.windowed ? state.windowTotalCount : (Array.isArray(rows) ? rows.length : 0);
    if (totalCount <= 0) {
      hideScrollPreview();
      return;
    }
    var viewport = readTableViewport(mount, virtualState.rowHeight);
    var rowIndex = rowIndexForScrollPosition({
      rowCount: totalCount,
      rowHeight: virtualState.rowHeight,
      scrollTop: viewport.scrollTop,
      viewportHeight: viewport.viewportHeight,
    });
    if (rowIndex < 0 || rowIndex >= totalCount) {
      hideScrollPreview();
      return;
    }
    var row = state.windowed ? (state.windowStore ? state.windowStore.getRow(rowIndex) : null) : rows[rowIndex];
    body.dataset.browseScrollPreview = 'visible';
    body.dataset.browseScrollPreviewIndex = String(rowIndex);
    scrollPreviewIndex.textContent = String(rowIndex + 1) + ' / ' + String(totalCount);
    if (row) {
      var detailText = browsePreviewDetailText(row, state.sort);
      scrollPreviewName.textContent = row.display_name || row.path || '';
      scrollPreviewMeta.textContent = browsePreviewMetaText(row);
      scrollPreviewDetail.textContent = detailText;
      scrollPreviewDetail.hidden = !detailText;
    } else {
      scrollPreviewName.textContent = 'Loading\u2026';
      scrollPreviewMeta.textContent = '';
      scrollPreviewDetail.textContent = '';
      scrollPreviewDetail.hidden = true;
    }
    scrollPreview.classList.remove('hidden');
    scrollPreview.setAttribute('aria-hidden', 'false');
    if (options && options.persistent) {
      cancelPreviewHideTimer();
      return;
    }
    scheduleScrollPreviewHide(PREVIEW_HIDE_DELAY_MS);
  }

  // Nested with updateScrollPreview so afterRender cannot ReferenceError.
  function createBrowseVirtualRecycler(mount) {
    var topSpacer = document.createElement('tr');
    var bottomSpacer = document.createElement('tr');
    [topSpacer, bottomSpacer].forEach(function (spacer) {
      var cell = document.createElement('td');
      spacer.className = 'browse-virtual-spacer';
      spacer.setAttribute('aria-hidden', 'true');
      cell.colSpan = 7;
      spacer.appendChild(cell);
      mount.appendChild(spacer);
    });
    virtualState.topSpacer = topSpacer;
    virtualState.bottomSpacer = bottomSpacer;
    return createVirtualRowRecycler({
      viewport: mount,
      rowCount: 0,
      rowHeight: virtualState.rowHeight,
      overscan: virtualState.overscan,
      threshold: virtualState.threshold,
      getViewport: function () { return readTableViewport(mount, virtualState.rowHeight); },
      createRow: createBrowseRow,
      mountRow: function (row) { insertBeforeChild(mount, row, bottomSpacer); },
      insertRowBefore: function (row, reference) { insertBeforeChild(mount, row, reference || bottomSpacer); },
      hideRow: function (row, hidden) {
        if (hidden) {
          if (window.UIPopover && typeof window.UIPopover.closeIfInside === 'function') {
            window.UIPopover.closeIfInside(row);
          }
          if (!row.hidden) {
            row.hidden = true;
            row.removeAttribute('data-browse-row-id');
            row.removeAttribute('data-row-path');
            row.removeAttribute('data-row-kind');
            row.removeAttribute('data-folder-path');
            row.removeAttribute('data-file-status-path');
            row.innerHTML = '';
          }
          return;
        }
        if (row.hidden) row.hidden = false;
      },
      updateRow: function (element, row, itemIndex) {
        var updated = updateBrowseRow(element, row, browseRenderContext(state));
        if (updated && typeof updated.setAttribute === 'function' && typeof itemIndex === 'number') {
          updated.setAttribute('data-row-index', String(itemIndex));
        }
        return updated;
      },
      measureRowHeight: function (row) {
        if (!row || typeof row.getBoundingClientRect !== 'function') return 0;
        return Number(row.getBoundingClientRect().height) || 0;
      },
      renderWindow: function (windowState, _mountedCount, _pool, recyclerState) {
        virtualState.rowHeight = recyclerState.rowHeight;
        virtualState.rowHeightMeasured = recyclerState.rowHeightMeasured;
        virtualState.windowKey = recyclerState.windowKey;
        setBrowseSpacerHeight(topSpacer, windowState.topSpacerHeight);
        setBrowseSpacerHeight(bottomSpacer, windowState.bottomSpacerHeight);
        setVirtualizationDataset(document.body, virtualState, windowState, _mountedCount);
      },
      afterRender: function (windowState, _mountedCount, _pool, recyclerState) {
        if (recyclerState && Array.isArray(recyclerState.changedRows)) {
          if (recyclerState.changedRows.length > 0) {
            thumbnailLoader.refresh(recyclerState.changedRows);
          }
        } else {
          thumbnailLoader.refresh();
        }
        if (state.windowed && windowState) {
          requestWindowPagesForRange(windowState.startIndex, windowState.endIndex);
        }
        if (pendingKeyboardFocusIndex !== null && focusMountedRowByIndex(pendingKeyboardFocusIndex)) {
          pendingKeyboardFocusIndex = null;
        }
        if (body.dataset.browseScrollPreview === 'visible') {
          updateScrollPreview({persistent: previewScrollbarDragActive});
        }
        syncTouchScrollbar();
      },
    });
  }

  virtualState.createRecycler = createBrowseVirtualRecycler;
  virtualState.onWindowRange = requestWindowPagesForRange;

  function renderAndRefresh(options) {
    var nextOptions = Object.assign({reason: 'render-refresh'}, options || {});
    if (nextOptions.force && !nextOptions.keepMeasurement) resetVirtualMeasurement(virtualState);
    renderRows(mount, state, virtualState, nextOptions);
    if (!virtualState.enabled || !nextOptions.force) {
      thumbnailLoader.refresh();
      syncTouchScrollbar();
    }
    horizontalScrollbar.refresh();
    if (state.reveal) scheduleRevealAttempt();
    if (!virtualState.enabled) {
      hideScrollPreview();
      return;
    }
    if (body.dataset.browseScrollPreview === 'visible') {
      updateScrollPreview({persistent: previewScrollbarDragActive});
    }
  }

  function consumeRevealTarget() {
    if (!state.reveal) return;
    logRevealDebug('debug', 'consume reveal target', {
      path: state.path,
      reveal: state.reveal,
      attempts: revealAttemptCount,
    });
    revealAttemptCount = 0;
    revealFrameRequested = false;
    state.reveal = '';
    replaceBrowseHistoryEntry(currentBrowsePageHref(state));
  }

  function findMountedRowByPath(relPath) {
    if (!mount || typeof mount.querySelectorAll !== 'function' || !relPath) return null;
    var rows = mount.querySelectorAll('tr[data-row-path]');
    for (var index = 0; index < rows.length; index += 1) {
      var row = rows[index];
      if (!row) continue;
      var rowPath = row.dataset && typeof row.dataset.rowPath === 'string'
        ? row.dataset.rowPath
        : row.getAttribute('data-row-path');
      if (rowPath === relPath) return row;
    }
    return null;
  }

  function setBrowseScrollTop(value) {
    var nextValue = Math.max(0, Number(value) || 0);
    logRevealDebug('debug', 'set scroll top', {
      nextValue: nextValue,
      usingMainScroller: !!(pageScrollEl && pageScrollEl.scrollHeight > pageScrollEl.clientHeight),
      mainScrollTop: pageScrollEl ? pageScrollEl.scrollTop : null,
      windowScrollY: typeof window.scrollY === 'number' ? window.scrollY : null,
    });
    if (pageScrollEl && pageScrollEl.scrollHeight > pageScrollEl.clientHeight) {
      pageScrollEl.scrollTop = nextValue;
      return;
    }
    window.scrollTo(0, nextValue);
  }

  function scrollVirtualRowIntoViewport(rowIndex) {
    var tableRect = mount.getBoundingClientRect();
    var totalRows = state.windowed ? state.windowTotalCount : getSortedFilteredRows(state).length;
    var usingMain = !!(pageScrollEl && pageScrollEl.scrollHeight > pageScrollEl.clientHeight);
    var viewportHeight = usingMain
      ? (pageScrollEl.clientHeight || virtualState.rowHeight)
      : (window.innerHeight || virtualState.rowHeight);
    var targetOffset = scrollOffsetForVirtualRow({
      rowIndex: rowIndex,
      rowCount: totalRows,
      rowHeight: virtualState.rowHeight,
      viewportHeight: viewportHeight,
    });
    logRevealDebug('debug', 'scroll virtual row into viewport', {
      rowIndex: rowIndex,
      totalRows: totalRows,
      rowHeight: virtualState.rowHeight,
      targetOffset: targetOffset,
      tableRectTop: tableRect.top,
      tableRectHeight: tableRect.height,
      mainClientHeight: pageScrollEl ? pageScrollEl.clientHeight : null,
      mainScrollHeight: pageScrollEl ? pageScrollEl.scrollHeight : null,
      mainScrollTop: pageScrollEl ? pageScrollEl.scrollTop : null,
      windowInnerHeight: window.innerHeight || null,
      windowScrollY: typeof window.scrollY === 'number' ? window.scrollY : null,
    });
    if (usingMain) {
      if (totalRows > 0 && rowIndex >= totalRows - 1) {
        setBrowseScrollTop(Math.max(0, pageScrollEl.scrollHeight - pageScrollEl.clientHeight));
        return;
      }
      var parentRect = pageScrollEl.getBoundingClientRect();
      var tableTop = tableRect.top - parentRect.top + pageScrollEl.scrollTop;
      setBrowseScrollTop(tableTop + targetOffset);
      return;
    }
    if (totalRows > 0 && rowIndex >= totalRows - 1 && typeof document !== 'undefined' && document.documentElement) {
      setBrowseScrollTop(Math.max(0, document.documentElement.scrollHeight - (window.innerHeight || 0)));
      return;
    }
    var absoluteTableTop = tableRect.top + window.scrollY;
    setBrowseScrollTop(absoluteTableTop + targetOffset);
  }

  function attemptRevealBrowsePath(relPath) {
    if (!relPath) return true;
    var mountedRow = findMountedRowByPath(relPath);
    if (mountedRow && typeof mountedRow.scrollIntoView === 'function') {
      logRevealDebug('debug', 'scroll mounted row into view', {
        reveal: relPath,
      });
      mountedRow.scrollIntoView({block: 'nearest'});
      consumeRevealTarget();
      return true;
    }
    if (state.windowed) {
      var winIdx = state.windowRevealIndex;
      if (typeof winIdx !== 'number' || winIdx < 0 || winIdx >= state.windowTotalCount) {
        consumeRevealTarget();
        return true;
      }
      if (virtualState.enabled) {
        scrollVirtualRowIntoViewport(winIdx);
        renderAndRefresh({force: false});
        return false;
      }
      return false;
    }
    var rows = getSortedFilteredRows(state);
    var rowIndex = rows.findIndex(function (row) {
      return row && row.path === relPath;
    });
    logRevealDebug('debug', 'attempt reveal browse path', {
      browsePath: state.path,
      reveal: relPath,
      rowIndex: rowIndex,
      rowCount: rows.length,
      virtualEnabled: virtualState.enabled,
      virtualWindowKey: virtualState.windowKey,
      filteredRowCount: body.dataset.browseFilteredRowCount || null,
      renderCount: body.dataset.browseRenderCount || null,
      visibleRange: body.dataset.browseVisibleRange || null,
      currentUrl: window.location.href,
    });
    if (rowIndex < 0) {
      logRevealDebug('warn', 'reveal target row not found in loaded rows', {
        browsePath: state.path,
        reveal: relPath,
        rowCount: rows.length,
      });
      consumeRevealTarget();
      return true;
    }
    if (virtualState.enabled) {
      scrollVirtualRowIntoViewport(rowIndex);
      renderAndRefresh({force: false});
      return false;
    }
    return false;
  }

  function scheduleRevealAttempt() {
    if (!state.reveal || revealFrameRequested) return;
    logRevealDebug('debug', 'schedule reveal attempt', {
      reveal: state.reveal,
      attemptCount: revealAttemptCount,
      currentUrl: window.location.href,
    });
    revealFrameRequested = true;
    window.requestAnimationFrame(function () {
      revealFrameRequested = false;
      if (!state.reveal) return;
      revealAttemptCount += 1;
      if (attemptRevealBrowsePath(state.reveal)) return;
      var maxAttempts = state.windowed ? 24 : 8;
      if (revealAttemptCount < maxAttempts) {
        scheduleRevealAttempt();
        return;
      }
      consumeRevealTarget();
    });
  }

  function isScrollbarGesture(event) {
    if (!event || typeof event.clientX !== 'number') return false;
    if (event.pointerType === 'touch') return false;
    if (pageScrollEl && pageScrollEl.scrollHeight > pageScrollEl.clientHeight) {
      var rect = pageScrollEl.getBoundingClientRect();
      return event.clientX >= rect.right - SCROLLBAR_GUTTER_PX && event.clientX <= rect.right + 2;
    }
    return (window.innerWidth - event.clientX) <= SCROLLBAR_GUTTER_PX;
  }

  function syncBrowseUrl(historyMode) {
    var href = currentBrowsePageHref(state);
    if (historyMode === 'push') {
      rememberBrowseScrollPosition();
      pushBrowseHistoryEntry(href);
    } else if (historyMode === 'replace') {
      replaceBrowseHistoryEntry(href);
    }
  }

  function scheduleFilterUrlReplace() {
    cancelFilterUrlTimer();
    filterUrlTimer = window.setTimeout(function () {
      filterUrlTimer = null;
      var currentParams = new URL(window.location.href).searchParams;
      var nextFilters = getEffectiveBrowseFilters(state);
      var nextQuery = typeof nextFilters.query === 'string' ? nextFilters.query.trim() : '';
      var historyMode = 'replace';
      if (state.path && nextQuery && !currentParams.has('q')) {
        historyMode = 'push';
      }
      syncBrowseUrl(historyMode);
    }, FILTER_URL_DEBOUNCE_MS);
  }

  var statusPopoverEl = null;
  var statusPopoverTrigger = null;

  function ensureStatusPopover() {
    if (statusPopoverEl) return statusPopoverEl;
    statusPopoverEl = document.createElement('div');
    statusPopoverEl.id = 'browse-status-popover';
    statusPopoverEl.className = 'ui-popover browse-status-popover hidden';
    statusPopoverEl.setAttribute('role', 'dialog');
    statusPopoverEl.setAttribute('aria-modal', 'false');
    statusPopoverEl.hidden = true;
    document.body.appendChild(statusPopoverEl);
    return statusPopoverEl;
  }

  function clearStatusPopoverContent() {
    statusPopoverTrigger = null;
    if (statusPopoverEl) {
      statusPopoverEl.textContent = '';
    }
  }

  function closeStatusPopover() {
    if (window.UIPopover && typeof window.UIPopover.close === 'function' && statusPopoverEl && window.UIPopover.isOpen(statusPopoverEl)) {
      window.UIPopover.close(statusPopoverEl);
      return;
    }
    if (statusPopoverTrigger) {
      statusPopoverTrigger.setAttribute('aria-expanded', 'false');
      statusPopoverTrigger = null;
    }
    if (statusPopoverEl) {
      statusPopoverEl.hidden = true;
      statusPopoverEl.classList.add('hidden');
      statusPopoverEl.textContent = '';
    }
  }

  function openStatusPopover(trigger, row, focusPanel) {
    var popover = ensureStatusPopover();
    var alreadyOpenForTrigger = statusPopoverTrigger === trigger && (
      (window.UIPopover && typeof window.UIPopover.isOpen === 'function')
        ? window.UIPopover.isOpen(popover)
        : !popover.hidden
    );
    if (alreadyOpenForTrigger) {
      closeStatusPopover();
      return;
    }
    closeStatusPopover();
    var model = buildStatusDetailModel(row, state.backends, state.backend);
    popover.textContent = '';

    var header = document.createElement('div');
    header.className = 'browse-status-popover-header';
    var titleEl = document.createElement('strong');
    titleEl.textContent = model.title || 'Replica details';
    var closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'browse-status-popover-close';
    closeBtn.setAttribute('aria-label', 'Close status details');
    closeBtn.textContent = '×';
    closeBtn.addEventListener('click', closeStatusPopover);
    header.appendChild(titleEl);
    header.appendChild(closeBtn);
    popover.appendChild(header);

    var metaLine = document.createElement('div');
    metaLine.className = 'browse-status-popover-meta';
    var metaParts = [];
    if (model.metadataSourceLabel) metaParts.push('Metadata: ' + model.metadataSourceLabel);
    if (model.readSourceLabel) metaParts.push('Read: ' + model.readSourceLabel);
    if (model.kind === 'folder') metaParts.push(model.complete ? 'Folder scan complete' : 'Folder scan in progress');
    metaLine.textContent = metaParts.join(' · ');
    popover.appendChild(metaLine);

    var list = document.createElement('ul');
    list.className = 'browse-status-popover-list';
    model.items.forEach(function (item) {
      var li = document.createElement('li');
      li.className = 'browse-status-popover-item' + (item.isActive ? ' is-active' : '');
      var nameSpan = document.createElement('span');
      nameSpan.className = 'browse-status-popover-backend';
      if (item.badgeText) {
        var chipSpan = document.createElement('span');
        chipSpan.className = 'replica-chip ' + (item.badgeClass || '') + (item.isActive ? ' is-active-backend' : '');
        chipSpan.textContent = item.badgeText;
        nameSpan.appendChild(chipSpan);
        nameSpan.appendChild(document.createTextNode(' '));
      }
      nameSpan.appendChild(document.createTextNode(item.displayName + (item.isActive ? ' (Active)' : '')));
      var stateSpan = document.createElement('span');
      stateSpan.className = 'browse-status-popover-state';
      stateSpan.textContent = item.stateText + (item.sizeText && item.sizeText !== '—' ? (' · ' + item.sizeText) : '');
      li.appendChild(nameSpan);
      li.appendChild(stateSpan);
      if (item.detailReason) {
        var reasonEl = document.createElement('div');
        reasonEl.className = 'browse-status-popover-reason';
        reasonEl.textContent = item.detailReason;
        li.appendChild(reasonEl);
      }
      list.appendChild(li);
    });
    popover.appendChild(list);

    if (model.colorLegend) {
      var legend = document.createElement('div');
      legend.className = 'browse-status-popover-legend';
      legend.textContent = model.colorLegend;
      popover.appendChild(legend);
    }

    var note = document.createElement('div');
    note.className = 'browse-status-popover-note';
    note.textContent = model.nonContentIdentityNote;
    popover.appendChild(note);

    statusPopoverTrigger = trigger;
    if (window.UIPopover && typeof window.UIPopover.open === 'function') {
      window.UIPopover.open({
        panel: popover,
        trigger: trigger,
        align: 'start',
        gap: 6,
        margin: 8,
        portal: true,
        restoreOnClose: false,
        focusPanel: !!focusPanel,
        onClose: clearStatusPopoverContent,
      });
    } else {
      popover.hidden = false;
      popover.classList.remove('hidden');
      trigger.setAttribute('aria-expanded', 'true');
    }
  }

  function stopActiveWork() {
    closeStatusPopover();
    if (window.UIPopover && typeof window.UIPopover.closeAll === 'function') {
      window.UIPopover.closeAll();
    }
    cancelFilterUrlTimer();
    cancelWindowTimers();
    if (state.windowStore) state.windowStore.abortInflight();
    previewScrollbarDragActive = false;
    endTouchScrollbarDrag(true);
    hideScrollPreview();
    syncTouchScrollbar();
    if (currentController) {
      currentController.abort();
      currentController = null;
    }
    if (thumbnailLoader && typeof thumbnailLoader.abortInflight === 'function') {
      thumbnailLoader.abortInflight();
    }
    stopFolderPolling();
    stopFolderPolling = function () {};
  }

  function renderLoading(nextState) {
    setBrowseLoading(state, true);
    destroyBrowseVirtualRecycler(virtualState);
    mount.innerHTML = loadingRowHtml('Loading folder listing...');
    thumbnailLoader.refresh();
    horizontalScrollbar.refresh();
    body.dataset.browseClient = 'loading';
    setVirtualizationDataset(body, virtualState, null, 0);
    hideScrollPreview();
    syncTouchScrollbar();
    if (nextState) {
      var filterState = resolveBrowseFilterState(nextState.path, nextState.filters || state.filters);
      state.path = nextState.path;
      state.reveal = nextState.reveal || '';
      state.backend = typeof nextState.backend === 'string' && nextState.backend ? nextState.backend : state.backend;
      state.activeOnly = typeof nextState.activeOnly === 'boolean' ? nextState.activeOnly : state.activeOnly;
      state.sort = nextState.sort;
      state.dir = nextState.dir;
      state.filters = filterState.filters;
      state.filterBarVisible = filterState.visible;
      updateBodyDataset(state);
    } else {
      updateBodyDataset(state);
    }
    updateFilterControls(state);
  }

  function loadBrowseState(nextState, options) {
    var nextSortState = persistedBrowseSortState(nextState.path);
    var resolvedBackend = typeof nextState.backend === 'string' && nextState.backend
      ? nextState.backend
      : (options && options.useDefaultBackendIfEmpty ? state.defaultBackend : state.backend);
    var resolvedActiveOnly = typeof nextState.activeOnly === 'boolean'
      ? nextState.activeOnly
      : (options && options.useDefaultActiveOnlyIfEmpty ? false : state.activeOnly);
    var normalized = {
      path: nextState.path,
      reveal: nextState.reveal || '',
      backend: resolvedBackend,
      defaultBackend: state.defaultBackend,
      activeOnly: resolvedActiveOnly,
      sort: nextSortState.key,
      dir: nextSortState.direction,
      refresh: !!nextState.refresh,
      filters: normalizeBrowseFilters(nextState.filters || state.filters),
    };
    var historyMode = options && options.history ? options.history : 'none';
    var scrollToTop = !options || options.scroll !== false;
    var restoreScrollTop = options && typeof options.restoreScrollTop === 'number' ? options.restoreScrollTop : null;
    // In-place refresh (after a sync, cache refresh or banner Refresh): keep
    // the current rows on screen while the listing is re-fetched, then
    // re-render them at the same scroll offset. Nothing outside the table is
    // rebuilt, so the bottom panel and its media players are untouched.
    var inPlace = !!(options && options.inPlace);
    var resetScrollToTop = !!(options && options.resetScrollToTop);
    var explicitOffset = (options && typeof options.explicitOffset === 'number' && isFinite(options.explicitOffset))
      ? Math.max(0, Math.floor(options.explicitOffset))
      : null;
    var includeFilters = !!(
      (options && options.includeFilters)
      || hasActiveBrowseFilters(normalized.filters)
      || (inPlace && state.windowed)
    );
    var revealPath = inPlace && options && typeof options.revealPath === 'string' ? options.revealPath : '';
    var preservedScrollTop = (inPlace && !resetScrollToTop) ? readBrowseScrollTop() : null;
    var scrollAnchor = null;
    var version = requestVersion + 1;
    logRevealDebug('debug', 'load browse state', {
      nextPath: normalized.path,
      nextReveal: normalized.reveal || '',
      historyMode: historyMode,
      scrollToTop: scrollToTop,
      currentUrl: window.location.href,
    });
    requestVersion = version;
    if (!state.clientId) {
      state.clientId = createBrowseClientId();
      window.__dropboxBrowseClientId = state.clientId;
    }
    state.navSeq = version;
    window.__dropboxBrowseNavSeq = version;
    var previousPath = state.path;
    var previousBackend = state.backend;
    if (normalized.path !== previousPath || normalized.backend !== previousBackend) hideListingWarning();
    if (inPlace) {
      // Supersede any in-flight load, but keep folder-info polling for the
      // rows still shown until the new listing arrives.
      cancelWindowTimers();
      if (state.windowStore) state.windowStore.abortInflight();
      if (currentController) {
        currentController.abort();
        currentController = null;
      }
      if (thumbnailLoader && typeof thumbnailLoader.abortInflight === 'function') {
        thumbnailLoader.abortInflight();
      }
      body.dataset.browseInPlaceRefresh = 'running';
    } else {
      stopActiveWork();
      if (state.windowStore) state.windowStore.reset();
      renderLoading(normalized);
    }
    currentController = typeof AbortController === 'function' ? new AbortController() : null;
    var cacheKey = listingCacheKeyForRequest(normalized);
    if (normalized.refresh || inPlace) {
      browseListingCache.invalidatePath(normalized.path);
    }
    var useResponseCache = !normalized.refresh && !inPlace && !includeFilters && explicitOffset === null && !normalized.reveal;
    var cachedListing = useResponseCache ? browseListingCache.get(cacheKey) : null;
    var reqHeaders = {'X-Browse-Compact': '2'};
    if (cachedListing && cachedListing.etag) {
      reqHeaders['If-None-Match'] = cachedListing.etag;
    }
    var fetchOptions = {headers: reqHeaders};
    if (currentController) fetchOptions.signal = currentController.signal;
    var endpointOpts = {clientId: state.clientId, navSeq: version};
    if (includeFilters) {
      endpointOpts.includeFilters = true;
      endpointOpts.filters = normalized.filters;
    }
    if (explicitOffset !== null) {
      endpointOpts.offset = explicitOffset;
      endpointOpts.limit = state.windowPageSize || 200;
    }
    var listingPromise = fetch(
      buildBrowseListingEndpoint(normalized, endpointOpts),
      fetchOptions,
    )
      .then(function (response) {
        if (response.status === 304 && cachedListing && cachedListing.payload) {
          return {payload: cachedListing.payload, etag: cachedListing.etag, fromCache: true};
        }
        if (!response.ok) throw new Error('Could not load folder listing.');
        var responseEtag = response.headers && typeof response.headers.get === 'function'
          ? (response.headers.get('ETag') || '')
          : '';
        return response.json().then(function (rawPayload) {
          return {payload: rawPayload, etag: responseEtag, fromCache: false};
        });
      })
      .then(function (fetched) {
        if (version !== requestVersion) return false;
        var payload = fetched.fromCache ? fetched.payload : hydrateBrowseListingPayload(fetched.payload);
        if (!fetched.fromCache && fetched.etag && cacheKey && useResponseCache && payload.windowed !== true) {
          browseListingCache.set(cacheKey, fetched.etag, payload);
        }
        currentController = null;
        var openRowSyncMenuPath = null;
        if (inPlace) {
          stopFolderPolling();
          stopFolderPolling = function () {};
          if (!resetScrollToTop) {
            // Measured right before the re-render so scrolling during the fetch
            // counts.
            preservedScrollTop = readBrowseScrollTop();
            scrollAnchor = captureBrowseScrollAnchor(revealPath);
          }
          var openTrigger = mount.querySelector('.row-sync-menu-trigger[aria-expanded="true"]');
          var openTr = openTrigger && typeof openTrigger.closest === 'function' ? openTrigger.closest('tr[data-row-path]') : null;
          if (openTr) {
            openRowSyncMenuPath = openTr.getAttribute('data-row-path');
          } else {
            var openPop = mount.querySelector('.row-sync-menu-popover:not(.hidden)');
            var openPopTr = openPop && typeof openPop.closest === 'function' ? openPop.closest('tr[data-row-path]') : null;
            if (openPopTr) openRowSyncMenuPath = openPopTr.getAttribute('data-row-path');
          }
          if (openRowSyncMenuPath && window.UIPopover && typeof window.UIPopover.close === 'function') {
            window.UIPopover.close();
          }
        }
        notifyBrowseFolderChanged(previousPath, payload && payload.page && typeof payload.page.path === 'string' ? payload.page.path : state.path);
        stopFolderPolling = renderSnapshot(mount, state, payload, virtualState, function () {
          if (!virtualState.enabled) {
            thumbnailLoader.refresh();
            syncTouchScrollbar();
          }
          horizontalScrollbar.refresh();
          if (state.reveal) scheduleRevealAttempt();
          if (!virtualState.enabled) {
            hideScrollPreview();
            return;
          }
          if (previewScrollbarDragActive || body.dataset.browseScrollPreview === 'visible') {
            updateScrollPreview({persistent: previewScrollbarDragActive});
            return;
          }
          hideScrollPreview();
        }, {
          keepMeasurement: inPlace,
          forceClearWindowStore: !!(inPlace && normalized.refresh),
          onCurrentComparisonProgressed: function (progress) {
            if (version !== requestVersion) return;
            if (!progress || progress.path !== state.path || progress.backend !== state.backend) return;
            if (window.DropboxBrowseClient && typeof window.DropboxBrowseClient.refreshCurrentFolderInPlace === 'function') {
              window.DropboxBrowseClient.refreshCurrentFolderInPlace({
                expectedPath: progress.path,
                expectedBackend: progress.backend,
                refresh: false,
              });
            }
          },
        });
        body.dataset.browseClient = 'ready';
        if (inPlace) {
          if (resetScrollToTop) {
            scrollPageToTop();
            renderAndRefresh({force: false});
          } else {
            restoreBrowseScrollTop(preservedScrollTop);
            restoreBrowseScrollAnchor(scrollAnchor);
            if (revealPath) keepBrowseRowVisible(revealPath);
          }
          if (openRowSyncMenuPath) {
            var restoredRow = findMountedRowByPath(openRowSyncMenuPath);
            var restoredTrigger = restoredRow ? restoredRow.querySelector('.row-sync-menu-trigger') : null;
            if (restoredTrigger) restoredTrigger.click();
          }
          body.dataset.browseInPlaceRefresh = 'done';
          body.dataset.browseInPlaceRefreshCount = String((Number(body.dataset.browseInPlaceRefreshCount) || 0) + 1);
        } else if (state.reveal) scheduleRevealAttempt();
        else if (restoreScrollTop !== null) restoreBrowseScrollTop(restoreScrollTop);
        else if (scrollToTop) scrollPageToTop();
        var href = currentBrowsePageHref(state);
        if (historyMode === 'push') {
          pushBrowseHistoryEntry(href);
        } else if (historyMode === 'replace') {
          replaceBrowseHistoryEntry(href);
        }
        return true;
      })
      .catch(function (error) {
        if (error && error.name === 'AbortError') return false;
        if (version !== requestVersion) return false;
        currentController = null;
        if (inPlace) {
          // Keep the rows already on screen and say they may be stale.
          showListingRefreshFailedWarning(error && error.message ? error.message : '');
          body.dataset.browseInPlaceRefresh = 'error';
          return false;
        }
        setBrowseError(state, error && error.message ? error.message : 'Could not load folder listing.');
        destroyBrowseVirtualRecycler(virtualState);
        mount.innerHTML = errorRowHtml(state.error);
        thumbnailLoader.refresh();
        horizontalScrollbar.refresh();
        body.dataset.browseClient = 'error';
        setVirtualizationDataset(body, virtualState, null, 0);
        hideScrollPreview();
        return false;
      });
    currentListingPromise = listingPromise;
    return listingPromise;
  }

  window.DropboxBrowseClient = {
    isActive: function () {
      return !!(body && body.dataset.clientRender === '1');
    },
    getCurrentListing: function () {
      var sourceRows = state.windowed && state.windowStore
        ? state.windowStore.getCachedRowsSnapshot()
        : (Array.isArray(state.rows) ? state.rows : []);
      return {
        path: state.path,
        backend: state.backend,
        defaultBackend: state.defaultBackend,
        activeOnly: !!state.activeOnly,
        backends: Array.isArray(state.backends) ? state.backends.slice() : [],
        rows: sourceRows.map(materializeBrowseRow),
        windowed: !!state.windowed,
        totalCount: state.windowed ? state.windowTotalCount : sourceRows.length,
        unfilteredTotalCount: state.windowed ? state.windowUnfilteredTotalCount : sourceRows.length,
        windowRevision: state.windowed ? state.windowRevision : '',
        windowStats: state.windowStore ? state.windowStore.getStats() : null,
        loading: !!state.loading,
        error: state.error || null,
      };
    },
    getCurrentListingPromise: function () {
      return currentListingPromise;
    },
    rerenderCurrentRows: function () {
      renderAndRefresh({scroll: false});
    },
    reloadCurrentFolder: function (options) {
      var settings = options || {};
      var nextState = readBrowseLocation(window.location.search);
      if (!nextState.backend) nextState.backend = state.backend;
      if (settings.refresh !== false) nextState.refresh = true;
      return loadBrowseState(nextState, {
        history: settings.history || 'replace',
        scroll: settings.scroll === true,
      });
    },
    // Re-fetch the current folder and update its rows without a page reload
    // and without clearing the table: scroll position, filters, sort, column
    // widths and everything outside the table stay as they are.
    //   expectedPath: only refresh if the browser still shows this folder
    //                 (resolves false when the user navigated elsewhere).
    //   revealPath:   keep this row visible after the re-render.
    //   refresh:      true to bypass the server listing cache (?refresh=1).
    // Resolves true on success; false when skipped or when the listing could
    // not be loaded (the old rows stay and a warning banner is shown).
    refreshCurrentFolderInPlace: function (options) {
      var settings = options || {};
      if (typeof settings.expectedPath === 'string' && settings.expectedPath !== state.path) {
        return Promise.resolve(false);
      }
      if (typeof settings.expectedBackend === 'string' && settings.expectedBackend !== state.backend) {
        return Promise.resolve(false);
      }
      // A folder navigation (click, Back/Forward) is still loading: never
      // supersede it. Aborting it would drop its history push (the URL would
      // keep the old folder and Back would skip it, losing its saved scroll
      // offset). The navigation fetches a fresh listing anyway, so its result
      // stands in for this refresh.
      if (state.loading && currentListingPromise) {
        return Promise.resolve(currentListingPromise).then(function (loaded) { return !!loaded; });
      }
      var refreshOpts = {
        history: 'none',
        inPlace: true,
        revealPath: typeof settings.revealPath === 'string' ? settings.revealPath : '',
      };
      if (state.windowed) {
        var viewport = readTableViewport(mount, virtualState.rowHeight);
        var visibleIdx = Math.max(0, rowIndexForScrollPosition({
          rowCount: state.windowTotalCount,
          rowHeight: virtualState.rowHeight,
          scrollTop: viewport.scrollTop,
          viewportHeight: viewport.viewportHeight,
        }));
        var pageSize = Math.max(1, Number(state.windowPageSize) || 200);
        refreshOpts.explicitOffset = Math.floor(visibleIdx / pageSize) * pageSize;
        refreshOpts.includeFilters = true;
      }
      return loadBrowseState({
        path: state.path,
        reveal: (state.windowed && refreshOpts.revealPath) ? refreshOpts.revealPath : '',
        backend: state.backend,
        activeOnly: state.activeOnly,
        filters: getEffectiveBrowseFilters(state),
        refresh: settings.refresh === true,
      }, refreshOpts);
    },
  };

  // The row the user is looking at (the synced row when given, else the
  // first row at the top of the viewport) and its offset from the top of the
  // scroll viewport, so a re-render can put it back at the same place even if
  // rows above it were added or removed.
  function captureBrowseScrollAnchor(preferredPath) {
    if (!pageScrollEl || typeof mount.querySelectorAll !== 'function') return null;
    var viewTop = pageScrollEl.getBoundingClientRect().top;
    var viewBottom = viewTop + pageScrollEl.clientHeight;
    var preferred = preferredPath ? findMountedRowByPath(preferredPath) : null;
    if (preferred) {
      var preferredRect = preferred.getBoundingClientRect();
      if (preferredRect.bottom > viewTop && preferredRect.top < viewBottom) {
        return {path: preferredPath, offset: preferredRect.top - viewTop};
      }
    }
    var rows = mount.querySelectorAll('tr[data-row-path]');
    for (var index = 0; index < rows.length; index += 1) {
      var rect = rows[index].getBoundingClientRect();
      if (rect.bottom > viewTop && rect.top < viewBottom) {
        return {path: rows[index].getAttribute('data-row-path'), offset: rect.top - viewTop};
      }
    }
    return null;
  }

  function restoreBrowseScrollAnchor(anchor) {
    if (!anchor || !pageScrollEl) return;
    var row = findMountedRowByPath(anchor.path);
    if (!row) return;
    var delta = (row.getBoundingClientRect().top - pageScrollEl.getBoundingClientRect().top) - anchor.offset;
    if (Math.abs(delta) < 1) return;
    setBrowseScrollTop(readBrowseScrollTop() + delta);
    renderAndRefresh({force: false});
  }

  function keepBrowseRowVisible(relPath) {
    var mountedRow = findMountedRowByPath(relPath);
    if (mountedRow && typeof mountedRow.scrollIntoView === 'function') {
      // 'nearest' does nothing when the row is already fully visible.
      mountedRow.scrollIntoView({block: 'nearest'});
      return;
    }
    if (!virtualState.enabled) return;
    if (state.windowed) {
      var winIdx = state.windowRevealIndex;
      if (typeof winIdx === 'number' && winIdx >= 0 && winIdx < state.windowTotalCount) {
        scrollVirtualRowIntoViewport(winIdx);
        renderAndRefresh({force: false});
      }
      return;
    }
    var rows = getSortedFilteredRows(state);
    var rowIndex = rows.findIndex(function (row) {
      return row && row.path === relPath;
    });
    if (rowIndex < 0) return;
    scrollVirtualRowIntoViewport(rowIndex);
    renderAndRefresh({force: false});
  }

  function scheduleViewportRender() {
    if (state.loading) return;
    syncTouchScrollbar();
    if (!virtualState.enabled || !virtualState.recycler) return;
    virtualState.recycler.schedule(false);
    if (body.dataset.browseScrollPreview === 'visible') {
      window.requestAnimationFrame(function () {
        if (!state.loading && virtualState.enabled && body.dataset.browseScrollPreview === 'visible') {
          updateScrollPreview({persistent: previewScrollbarDragActive});
        }
      });
    }
  }

  function applyFilterChange(nextFilters, historyMode) {
    if (historyMode === 'push') rememberBrowseScrollPosition();
    state.filters = normalizeBrowseFilters(nextFilters);
    if (hasActiveBrowseFilters(state.filters)) state.filterBarVisible = true;
    writePersistedBrowseFilterState(state.path, {
      visible: state.filterBarVisible,
      filters: state.filters,
    });
    if (state.windowed) {
      updateFilterControls(state);
      if (windowFilterFetchTimer !== null) {
        window.clearTimeout(windowFilterFetchTimer);
        windowFilterFetchTimer = null;
      }
      if (historyMode === 'debounced-replace') {
        windowFilterFetchTimer = window.setTimeout(function () {
          windowFilterFetchTimer = null;
          reloadWindowedCurrentView({resetScrollToTop: true});
        }, WINDOW_QUERY_DEBOUNCE_MS);
      } else {
        reloadWindowedCurrentView({resetScrollToTop: true});
      }
    } else {
      renderAndRefresh({force: true});
    }
    if (historyMode === 'push') {
      cancelFilterUrlTimer();
      syncBrowseUrl('push');
    } else if (historyMode === 'replace') {
      cancelFilterUrlTimer();
      syncBrowseUrl('replace');
    } else if (historyMode === 'debounced-replace') {
      scheduleFilterUrlReplace();
    }
  }

  function applyFilterBarVisibility(visible) {
    cancelFilterUrlTimer();
    rememberBrowseScrollPosition();
    state.filterBarVisible = !!visible;
    if (!state.filterBarVisible) {
      var hadFilters = hasActiveBrowseFilters(state.filters);
      state.filters = emptyBrowseFilters();
      writePersistedBrowseFilterState(state.path, {visible: false});
      if (state.windowed) {
        updateFilterControls(state);
        if (hadFilters) reloadWindowedCurrentView({resetScrollToTop: true});
      } else {
        renderAndRefresh({force: true});
      }
      syncBrowseUrl('push');
      return;
    }
    writePersistedBrowseFilterState(state.path, {
      visible: true,
      filters: state.filters,
    });
    updateFilterControls(state);
  }

  document.addEventListener('input', function (event) {
    if (!event.target) return;
    if (event.target.id === 'browse-filter-query') {
      applyFilterChange({
        query: event.target.value,
        kind: state.filters.kind,
        status: state.filters.status,
        type: state.filters.type,
      }, 'debounced-replace');
    }
  });

  document.addEventListener('change', function (event) {
    if (!event.target) return;
    if (event.target.id === 'browse-backend-select') {
      var nextBackend = String(event.target.value || '').trim();
      if (!nextBackend || nextBackend === state.backend) return;
      rememberBrowseScrollPosition();
      writeSetting('browse-active-backend', nextBackend);
      loadBrowseState({
        path: state.path,
        backend: nextBackend,
        activeOnly: state.activeOnly,
        filters: state.filters,
      }, {
        history: 'push',
        scroll: false,
      });
      return;
    }
    if (event.target.id === 'browse-active-only') {
      var nextActiveOnly = !!event.target.checked;
      rememberBrowseScrollPosition();
      loadBrowseState({
        path: state.path,
        backend: state.backend,
        activeOnly: nextActiveOnly,
        filters: state.filters,
      }, {
        history: 'push',
        scroll: false,
      });
      return;
    }
    if (event.target.id === 'browse-filter-kind') {
      applyFilterChange({
        query: state.filters.query,
        kind: event.target.value,
        status: state.filters.status,
        type: state.filters.type,
      }, 'push');
      return;
    }
    if (event.target.id === 'browse-filter-status') {
      applyFilterChange({
        query: state.filters.query,
        kind: state.filters.kind,
        status: event.target.value,
        type: state.filters.type,
      }, 'push');
      return;
    }
    if (event.target.id === 'browse-filter-type') {
      applyFilterChange({
        query: state.filters.query,
        kind: state.filters.kind,
        status: state.filters.status,
        type: event.target.value,
      }, 'push');
    }
  });

  document.addEventListener('click', function (event) {
    var statusTrigger = event.target && event.target.closest ? event.target.closest('.browse-status-trigger') : null;
    if (statusTrigger) {
      event.preventDefault();
      event.stopPropagation();
      var rowId = statusTrigger.getAttribute('data-row-id') || '';
      var matchedRow = (state.windowed && state.windowStore)
        ? state.windowStore.findRowById(rowId)
        : (state.rows || []).find(function (r) { return r && r.id === rowId; });
      if (matchedRow) openStatusPopover(statusTrigger, matchedRow, event.detail === 0);
      return;
    }
    if (!window.UIPopover && statusPopoverEl && !statusPopoverEl.hidden && (!event.target || !event.target.closest || !event.target.closest('#browse-status-popover'))) {
      closeStatusPopover();
    }
    var toggleButton = event.target && event.target.closest ? event.target.closest('#browse-filter-toggle') : null;
    if (toggleButton) {
      event.preventDefault();
      applyFilterBarVisibility(!state.filterBarVisible);
      return;
    }
    var resetButton = event.target && event.target.closest ? event.target.closest('#browse-filter-reset') : null;
    if (resetButton) {
      event.preventDefault();
      applyFilterChange({ query: '', kind: 'all', status: 'all', type: 'all' }, 'push');
      return;
    }
    var resetColumnsButton = event.target && event.target.closest ? event.target.closest('#browse-column-reset') : null;
    if (resetColumnsButton) {
      event.preventDefault();
      if (browseColumns && typeof browseColumns.reset === 'function') browseColumns.reset();
      return;
    }
    var sortLink = event.target && event.target.closest ? event.target.closest('thead a[data-browse-sort]') : null;
    if (sortLink) {
      if (state.loading) return;
      event.preventDefault();
      rememberBrowseScrollPosition();
      var clickedSort = sortLink.getAttribute('data-browse-sort') || 'name';
      var nextSortState = nextBrowseSortState(state.sort, state.dir, clickedSort);
      state.sort = nextSortState.sort;
      state.dir = nextSortState.dir;
      persistBrowseSortState(state.path, state.sort, state.dir);
      pushBrowseHistoryEntry(currentBrowsePageHref(state));
      if (state.windowed) {
        reloadWindowedCurrentView({resetScrollToTop: true});
      } else {
        renderAndRefresh({force: true});
      }
      return;
    }

    var link = event.target && event.target.closest ? event.target.closest('a') : null;
    if (!link || state.loading) return;
    if (link.getAttribute('aria-disabled') === 'true') {
      event.preventDefault();
      return;
    }
    if (isModifiedClick(event) || !shouldInterceptBrowseLink(link)) return;
    var nextState = readBrowseHref(link.href || link.getAttribute('href') || '');
    if (!nextState) return;
    if (!nextState.backend) nextState.backend = state.backend;
    event.preventDefault();
    rememberBrowseScrollPosition();
    // A folder visited before in this tab comes back at its last offset
    // (reveal targets still take precedence in loadBrowseState); a folder
    // never visited starts at the top.
    var pathScrollTop = savedBrowsePathScrollTop(nextState.path);
    loadBrowseState(nextState, pathScrollTop !== null
      ? {history: 'push', scroll: true, restoreScrollTop: pathScrollTop}
      : {history: 'push', scroll: true});
  });

  document.addEventListener('keydown', function (event) {
    if (!window.UIPopover && event.key === 'Escape') closeStatusPopover();
    if (state.loading) return;
    if (
      event.key !== 'ArrowDown'
      && event.key !== 'ArrowUp'
      && event.key !== 'Home'
      && event.key !== 'End'
      && event.key !== 'PageDown'
      && event.key !== 'PageUp'
    ) return;
    var active = document.activeElement;
    if (!active || !mount || !mount.contains(active)) return;
    var currentTr = active.closest ? active.closest('tr[data-row-path]') : null;
    if (!currentTr) return;
    var totalCount = state.windowed ? state.windowTotalCount : getSortedFilteredRows(state).length;
    if (totalCount <= 0) return;
    var rawIdx = currentTr.getAttribute('data-row-index');
    var currentIndex = rawIdx !== null && rawIdx !== '' ? Number(rawIdx) : -1;
    if (!isFinite(currentIndex) || currentIndex < 0) {
      var visibleRows = Array.prototype.slice.call(mount.querySelectorAll('tr[data-row-path]:not([hidden])'));
      var pos = visibleRows.indexOf(currentTr);
      if (pos < 0) return;
      var fallbackDelta = event.key === 'ArrowDown' ? 1 : (event.key === 'ArrowUp' ? -1 : 0);
      var nextEl = visibleRows[pos + fallbackDelta];
      if (!nextEl) return;
      var fallbackLink = nextEl.querySelector('a.name, .browse-status-trigger');
      if (fallbackLink && typeof fallbackLink.focus === 'function') {
        event.preventDefault();
        fallbackLink.focus();
        if (typeof nextEl.scrollIntoView === 'function') nextEl.scrollIntoView({block: 'nearest'});
      }
      return;
    }
    var pageStep = 10;
    var nextIndex = currentIndex;
    if (event.key === 'ArrowDown') nextIndex = Math.min(totalCount - 1, currentIndex + 1);
    else if (event.key === 'ArrowUp') nextIndex = Math.max(0, currentIndex - 1);
    else if (event.key === 'PageDown') nextIndex = Math.min(totalCount - 1, currentIndex + pageStep);
    else if (event.key === 'PageUp') nextIndex = Math.max(0, currentIndex - pageStep);
    else if (event.key === 'Home') nextIndex = 0;
    else if (event.key === 'End') nextIndex = totalCount - 1;
    if (nextIndex === currentIndex) return;
    event.preventDefault();
    if (focusMountedRowByIndex(nextIndex)) {
      pendingKeyboardFocusIndex = null;
      return;
    }
    if (virtualState.enabled) {
      pendingKeyboardFocusIndex = nextIndex;
      scrollVirtualRowIntoViewport(nextIndex);
      renderAndRefresh({force: false});
      if (focusMountedRowByIndex(nextIndex)) {
        pendingKeyboardFocusIndex = null;
      }
    }
  });

  window.addEventListener('popstate', function (event) {
    // history.state already describes the destination entry, but the DOM
    // (and its scroll offset) still belongs to the entry being left.
    rememberBrowseScrollPosition();
    var entry = adoptBrowseHistoryEntry(event.state);
    var poppedLocation = readBrowseLocation(window.location.search);
    var poppedBackend = poppedLocation.backend || state.defaultBackend || '';
    if (poppedBackend && document.getElementById('browse-backend-select')) {
      writeSetting('browse-active-backend', poppedBackend);
    }
    loadBrowseState(poppedLocation, {
      history: 'none',
      scroll: true,
      restoreScrollTop: entry.restoreScrollTop,
      useDefaultBackendIfEmpty: true,
      useDefaultActiveOnlyIfEmpty: true,
    });
  });
  window.addEventListener('pagehide', rememberBrowseScrollPosition);
  window.addEventListener('pointerdown', function (event) {
    if (touchScrollbarController.containsTarget(event.target)) return;
    previewScrollbarDragActive = isScrollbarGesture(event);
    if (previewScrollbarDragActive) {
      if (thumbnailLoader && typeof thumbnailLoader.setPaused === 'function') {
        thumbnailLoader.setPaused(true);
      }
      updateScrollPreview({persistent: true});
    }
  }, {passive: true});
  window.addEventListener('pointerup', function () {
    if (touchScrollbarController.isDragging()) {
      endTouchScrollbarDrag(false);
      return;
    }
    if (!previewScrollbarDragActive) return;
    previewScrollbarDragActive = false;
    if (thumbnailLoader && typeof thumbnailLoader.setPaused === 'function') {
      thumbnailLoader.setPaused(false);
    }
    flushPendingWindowRangeFetch();
    if (body.dataset.browseScrollPreview === 'visible') scheduleScrollPreviewHide(PREVIEW_DRAG_RELEASE_DELAY_MS);
  }, {passive: true});
  window.addEventListener('pointercancel', function () {
    if (touchScrollbarController.isDragging()) {
      endTouchScrollbarDrag(true);
      return;
    }
    previewScrollbarDragActive = false;
    if (thumbnailLoader && typeof thumbnailLoader.setPaused === 'function') {
      thumbnailLoader.setPaused(false);
    }
    hideScrollPreview();
  }, {passive: true});
  window.addEventListener('blur', function () {
    endTouchScrollbarDrag(true);
    previewScrollbarDragActive = false;
    if (thumbnailLoader && typeof thumbnailLoader.setPaused === 'function') {
      thumbnailLoader.setPaused(false);
    }
    hideScrollPreview();
  });
  window.addEventListener('scroll', scheduleViewportRender, {passive: true});
  if (pageScrollEl) pageScrollEl.addEventListener('scroll', scheduleViewportRender, {passive: true});
  window.addEventListener('resize', scheduleViewportRender);

  if ('scrollRestoration' in window.history) window.history.scrollRestoration = 'manual';
  // Reload or a cross-document Back into this entry keeps history.state.
  var initialBrowseEntry = adoptBrowseHistoryEntry(window.history.state);
  loadBrowseState(state, {
    history: 'replace',
    scroll: false,
    restoreScrollTop: initialBrowseEntry.restoreScrollTop,
  });
  if (typeof window.Event === 'function' && typeof window.dispatchEvent === 'function') {
    window.dispatchEvent(new window.Event('dropbox-browser-browse-client-ready'));
  }
}

initBrowse();
