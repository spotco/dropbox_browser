import {hydrateBrowseListingPayload} from './browse/compact.js';
import {
  PHOTO_MAP_DATE_PRESETS,
  buildPhotoMapListingEndpoint,
  resolvePhotoMapDateBounds,
  selectPhotoMapCandidates,
} from './photo-map/listing.js';
import {readPhotoMapItemMetadata} from './photo-map/parsers.js';
import {
  isTransientPhotoMapError,
  mergePhotoMapCacheCandidates,
  photoMapCacheRecordForResult,
  readPhotoMapCache,
  writePhotoMapCache,
} from './photo-map/cache.js';
import {
  PHOTO_MAP_CACHE_BATCH_LIMIT,
  PHOTO_MAP_CACHE_FLUSH_DELAY_MS,
  PHOTO_MAP_DEFAULT_FROM_DATE,
  PHOTO_MAP_GROUPING_DISTANCE_DEFAULT_METERS,
  PHOTO_MAP_METADATA_CONCURRENCY,
} from './photo-map/config.js';
import {runPhotoMapMetadataQueue} from './photo-map/queue.js';
import {
  createPhotoMapThumbnailScheduler,
  selectPhotoMapThumbnailItems,
} from './photo-map/thumbnails.js';
import {createPhotoMapThumbnailStore} from './photo-map/thumbnail-store.js';
import {ensurePhotoMapLeaflet} from './photo-map/leaflet.js';
import {createPhotoMap, PHOTO_MAP_MARKER_BATCH_SIZE, PHOTO_MAP_USER_LOCATION_ZOOM} from './photo-map/map.js';
import {createPhotoMapDiagnostics} from './photo-map/diagnostics.js';
import {groupPhotoMapItems} from './photo-map/grouping.js';
import {createPhotoMapScreensaver} from './photo-map/screensaver.js';
import {
  createPhotoMapProgressTracker,
  photoMapStatusForSummary,
  summarizePhotoMapResults,
} from './photo-map/states.js';

export function initPhotoMap(options) {
  var config = options || {};
  var doc = config.document || (typeof document !== 'undefined' ? document : null);
  var win = config.window || (typeof window !== 'undefined' ? window : null);
  var fetchImpl = config.fetchImpl || (win && typeof win.fetch === 'function' ? win.fetch.bind(win) : null);
  if (!doc || !win || typeof fetchImpl !== 'function') return null;

  var pane = doc.getElementById('photo-map-pane');
  var body = doc.body;
  if (!pane || !body) return null;

  var dateRangeEl = doc.getElementById('photo-map-date-range');
  var customRangeEl = doc.getElementById('photo-map-custom-range');
  var dateFromEl = doc.getElementById('photo-map-date-from');
  var dateToEl = doc.getElementById('photo-map-date-to');
  var groupingDistanceEl = doc.getElementById('photo-map-grouping-distance');
  var fullscreenToggleEl = doc.getElementById('photo-map-fullscreen-toggle');
  var darkModeToggleEl = doc.getElementById('photo-map-dark-mode-toggle');
  var screensaverToggleEl = doc.getElementById('photo-map-screensaver-toggle');
  var refreshEl = doc.getElementById('photo-map-refresh');
  var statusEl = doc.getElementById('photo-map-status');
  var statusTextEl = doc.getElementById('photo-map-status-text');
  var statusCloseEl = doc.getElementById('photo-map-status-close');
  var statusProgressBarEl = doc.getElementById('photo-map-status-progress-bar');
  var progressTracker = createPhotoMapProgressTracker();
  var activePendingTotal = 0;
  var lastStatusMessage = statusTextEl
    ? String(statusTextEl.textContent || '').trim()
    : (statusEl ? String(statusEl.textContent || '').trim() : '');
  var dismissedStatusMessage = null;
  var active = false;
  var runId = 0;
  var candidates = [];
  var metadataResults = new Map();
  var thumbnailStore = createPhotoMapThumbnailStore();
  var abortController = null;
  var thumbnailScheduler = null;
  var mapController = null;
  var mapResizeObserver = null;
  var activeCacheWriter = null;
  var cacheWriteTail = Promise.resolve();
  var clientLogger = win.ClientLogger || null;
  var clientPhotoMapLogging = Boolean(clientLogger && typeof clientLogger.enabledFor === 'function' &&
    clientLogger.enabledFor('photo-map'));
  var debugEnabled = config.photoMapDebug === undefined ? clientPhotoMapLogging : Boolean(config.photoMapDebug);
  var diagnostics = createPhotoMapDiagnostics(win);
  var mapUserInteracted = false;
  var mapFittedToResults = false;
  var fittingMap = false;
  var mapInteractionHandler = null;
  var userLocationRequested = false;
  var userLocationCoords = null;
  var userLocationCentered = false;
  var geolocationGenerationId = 0;
  var thumbnailGenerationId = 0;
  var selectedThumbnailPath = '';
  var activeGroupedPopup = null;
  var groupedDemandPaths = new Set();
  var dateInputDefaultsInitialized = false;
  var darkModeSettingKey = 'photo-map-dark-mode';

  function loadPersistedDarkMode() {
    if (win.Settings && typeof win.Settings.get === 'function') {
      return win.Settings.get(darkModeSettingKey, false) === true;
    }
    try {
      if (win.localStorage && typeof win.localStorage.getItem === 'function') {
        return win.localStorage.getItem('dropbox-browser.' + darkModeSettingKey) === 'true';
      }
    } catch (_err) {}
    return false;
  }

  function savePersistedDarkMode(enabled) {
    if (win.Settings && typeof win.Settings.set === 'function') {
      win.Settings.set(darkModeSettingKey, Boolean(enabled));
      return;
    }
    try {
      if (win.localStorage && typeof win.localStorage.setItem === 'function') {
        win.localStorage.setItem('dropbox-browser.' + darkModeSettingKey, Boolean(enabled) ? 'true' : 'false');
      }
    } catch (_err) {}
  }

  var darkModeEnabled = loadPersistedDarkMode();
  var fallbackFullscreenActive = false;
  var mapExitFullscreenBtn = null;
  var screensaver = null;

  function mapContainerEl() {
    return doc.getElementById('photo-map-map');
  }

  function ensureMapExitFullscreenButton() {
    var mapEl = mapContainerEl();
    if (!mapEl || !doc || typeof doc.createElement !== 'function') return null;
    if (mapExitFullscreenBtn && mapExitFullscreenBtn.parentNode === mapEl) return mapExitFullscreenBtn;
    if (mapExitFullscreenBtn && mapExitFullscreenBtn.parentNode) {
      mapExitFullscreenBtn.parentNode.removeChild(mapExitFullscreenBtn);
    }
    var btn = doc.createElement('button');
    btn.type = 'button';
    btn.className = 'photo-map-exit-fullscreen-floating';
    btn.setAttribute('data-photo-map-exit-fullscreen', 'true');
    btn.setAttribute('aria-label', 'Exit full screen');
    btn.textContent = 'Exit full screen';
    btn.hidden = true;
    btn.addEventListener('click', function (event) {
      if (event && typeof event.stopPropagation === 'function') event.stopPropagation();
      exitMapFullscreen();
    });
    mapEl.appendChild(btn);
    mapExitFullscreenBtn = btn;
    return mapExitFullscreenBtn;
  }

  function syncMapExitFullscreenButton() {
    var showFloating = isMapFullscreen() && !isScreensaverActive();
    if (!showFloating) {
      if (mapExitFullscreenBtn) mapExitFullscreenBtn.hidden = true;
      return;
    }
    var btn = ensureMapExitFullscreenButton();
    if (btn) btn.hidden = false;
  }

  function isMapFullscreen() {
    var mapEl = mapContainerEl();
    if (!mapEl) return false;
    var fsEl = doc && (doc.fullscreenElement || doc.webkitFullscreenElement) || null;
    if (fsEl && fsEl === mapEl) return true;
    return fallbackFullscreenActive;
  }

  function syncFullscreenToggleButton() {
    var on = isMapFullscreen();
    if (fullscreenToggleEl) {
      if (typeof fullscreenToggleEl.setAttribute === 'function') {
        fullscreenToggleEl.setAttribute('aria-pressed', on ? 'true' : 'false');
        fullscreenToggleEl.setAttribute('title', on ? 'Exit full screen (Esc)' : 'View map full screen (Esc to exit)');
      }
      if (fullscreenToggleEl.classList && typeof fullscreenToggleEl.classList.toggle === 'function') {
        fullscreenToggleEl.classList.toggle('is-active', on);
      }
      var labelEl = typeof fullscreenToggleEl.querySelector === 'function'
        ? fullscreenToggleEl.querySelector('.photo-map-fullscreen-toggle-label') : null;
      if (labelEl) labelEl.textContent = on ? 'Exit full screen' : 'Full screen';
    }
    if (screensaver && typeof screensaver.syncFullscreenUi === 'function') {
      screensaver.syncFullscreenUi();
    }
    syncMapExitFullscreenButton();
  }

  function setFallbackFullscreen(enabled) {
    var mapEl = mapContainerEl();
    fallbackFullscreenActive = Boolean(enabled);
    if (mapEl && mapEl.classList && typeof mapEl.classList.toggle === 'function') {
      mapEl.classList.toggle('photo-map-map-fullscreen-fallback', fallbackFullscreenActive);
    }
    if (body && body.classList && typeof body.classList.toggle === 'function') {
      body.classList.toggle('photo-map-fullscreen-fallback-open', fallbackFullscreenActive);
    }
    syncFullscreenToggleButton();
    invalidateMapSize();
  }

  function exitMapFullscreen() {
    var mapEl = mapContainerEl();
    var fsEl = doc && (doc.fullscreenElement || doc.webkitFullscreenElement) || null;
    if (fsEl && (!mapEl || fsEl === mapEl)) {
      try {
        if (typeof doc.exitFullscreen === 'function') void doc.exitFullscreen();
        else if (typeof doc.webkitExitFullscreen === 'function') void doc.webkitExitFullscreen();
      } catch (_err) {}
    }
    if (fallbackFullscreenActive) setFallbackFullscreen(false);
    return false;
  }

  function toggleMapFullscreen() {
    if (!active) return false;
    var mapEl = mapContainerEl();
    if (!mapEl) return false;
    if (isMapFullscreen()) return exitMapFullscreen();
    try {
      if (typeof mapEl.requestFullscreen === 'function') {
        var req = mapEl.requestFullscreen();
        if (req && typeof req.catch === 'function') {
          req.catch(function () { setFallbackFullscreen(true); });
        }
        return true;
      }
      if (typeof mapEl.webkitRequestFullscreen === 'function') {
        mapEl.webkitRequestFullscreen();
        return true;
      }
    } catch (_err) {}
    setFallbackFullscreen(true);
    return true;
  }

  function syncDarkModeToggleButton() {
    if (pane && pane.classList && typeof pane.classList.toggle === 'function') {
      pane.classList.toggle('photo-map-pane-dark-mode', darkModeEnabled);
    }
    if (!darkModeToggleEl) return;
    if (typeof darkModeToggleEl.setAttribute === 'function') {
      darkModeToggleEl.setAttribute('aria-pressed', darkModeEnabled ? 'true' : 'false');
      darkModeToggleEl.setAttribute(
        'title',
        darkModeEnabled ? 'Switch Photo Map to light mode' : 'Toggle Photo Map dark mode',
      );
    }
    if (darkModeToggleEl.classList && typeof darkModeToggleEl.classList.toggle === 'function') {
      darkModeToggleEl.classList.toggle('is-active', darkModeEnabled);
    }
  }

  function setDarkMode(enabled) {
    darkModeEnabled = Boolean(enabled);
    savePersistedDarkMode(darkModeEnabled);
    if (mapController && typeof mapController.setDarkMode === 'function') {
      mapController.setDarkMode(darkModeEnabled);
    }
    syncDarkModeToggleButton();
    return darkModeEnabled;
  }

  function toggleDarkMode() {
    return setDarkMode(!darkModeEnabled);
  }

  function isScreensaverActive() {
    return Boolean(screensaver && screensaver.isActive());
  }

  function syncScreensaverToggleButton() {
    if (!screensaverToggleEl) return;
    var on = isScreensaverActive();
    if (typeof screensaverToggleEl.setAttribute === 'function') {
      screensaverToggleEl.setAttribute('aria-pressed', on ? 'true' : 'false');
      screensaverToggleEl.setAttribute(
        'title',
        on ? 'Exit Photo Map screen saver mode' : 'Start Photo Map screen saver mode',
      );
    }
    if (screensaverToggleEl.classList && typeof screensaverToggleEl.classList.toggle === 'function') {
      screensaverToggleEl.classList.toggle('is-active', on);
    }
    var labelEl = typeof screensaverToggleEl.querySelector === 'function'
      ? screensaverToggleEl.querySelector('.photo-map-screensaver-toggle-label') : null;
    if (labelEl) labelEl.textContent = on ? 'Exit screen saver' : 'Screen saver';
  }

  function ensureScreensaver() {
    if (screensaver) return screensaver;
    screensaver = createPhotoMapScreensaver({
      document: doc,
      window: win,
      fetchImpl: fetchImpl,
      getMapController: function () { return mapController; },
      getPaneElement: function () { return pane; },
      getMapElement: mapContainerEl,
      isFullscreen: isMapFullscreen,
      toggleFullscreen: toggleMapFullscreen,
      onProgrammaticMove: function (moving) { fittingMap = Boolean(moving); },
      onStateChange: function () {
        syncScreensaverToggleButton();
        syncMapExitFullscreenButton();
      },
    });
    return screensaver;
  }

  function toggleScreensaver() {
    if (!active) return false;
    var controller = ensureScreensaver();
    if (controller.isActive()) {
      controller.stop();
      return false;
    }
    if (!mapController) {
      initializeMap().then(function (ready) {
        if (active && ready) controller.start();
      });
      return true;
    }
    return controller.start();
  }

  function newAbortController() {
    if (typeof AbortController === 'function') return new AbortController();
    return {signal: undefined, abort: function () {}};
  }

  function activeBackendId() {
    return String((body && body.dataset && body.dataset.activeBackend) || '').trim();
  }

  function scheduleCacheWrite(folderPath, entries, backend) {
    var operation = cacheWriteTail.then(function () {
      diagnostics.increment('cacheWriteBatches');
      diagnostics.increment('cacheWriteEntries', entries.length);
      return writePhotoMapCache(fetchImpl, folderPath, entries, undefined, backend);
    });
    cacheWriteTail = operation.catch(function () {});
    return operation;
  }

  function createCacheWriter(folderPath, generation, backend) {
    var pending = [];
    var flushTimer = null;
    var writeChain = Promise.resolve();
    var firstError = null;
    var accepting = true;

    function clearFlushTimer() {
      if (flushTimer === null) return;
      if (win && typeof win.clearTimeout === 'function') win.clearTimeout(flushTimer);
      else clearTimeout(flushTimer);
      flushTimer = null;
    }

    function appendBatch() {
      if (!pending.length) return;
      var batch = pending.splice(0, PHOTO_MAP_CACHE_BATCH_LIMIT);
      writeChain = writeChain.then(function () {
        return scheduleCacheWrite(folderPath, batch, backend);
      }).catch(function (error) {
        if (!firstError) firstError = error;
        diagnostics.increment('cacheWriteErrors');
      });
    }

    function scheduleFlush() {
      if (flushTimer !== null || !pending.length) return;
      var setTimer = win && typeof win.setTimeout === 'function' ? win.setTimeout : setTimeout;
      flushTimer = setTimer(function () {
        flushTimer = null;
        appendBatch();
      }, PHOTO_MAP_CACHE_FLUSH_DELAY_MS);
    }

    function flushNow() {
      clearFlushTimer();
      appendBatch();
      return writeChain;
    }

    function enqueue(item, result) {
      if (!accepting || !generationIsCurrent(generation)) return false;
      if (isTransientPhotoMapError(result)) return false;
      pending.push(photoMapCacheRecordForResult(item, result));
      if (pending.length >= PHOTO_MAP_CACHE_BATCH_LIMIT) flushNow();
      else scheduleFlush();
      return true;
    }

    async function finish() {
      accepting = false;
      await flushNow();
      if (firstError) throw firstError;
    }

    function cancel() {
      accepting = false;
      // Records accepted before cancellation remain valid persistence work.
      // Late queue callbacks are rejected by both `accepting` and the
      // generation check above.
      flushNow();
    }

    return {enqueue: enqueue, finish: finish, cancel: cancel};
  }

  function cancelGeneration() {
    if (activeCacheWriter) activeCacheWriter.cancel();
    activeCacheWriter = null;
    runId += 1;
    if (abortController) abortController.abort();
    abortController = null;
    metadataResults.clear();
    thumbnailStore.clear();
    activeGroupedPopup = null;
    if (thumbnailScheduler) {
      var groupedInFlight = new Set(
        thumbnailScheduler.getActivePaths().concat(thumbnailScheduler.getPendingPaths()),
      );
      groupedInFlight.forEach(function (path) {
        if (groupedDemandPaths.has(path)) diagnostics.increment('groupedThumbnailCancelled');
      });
      thumbnailScheduler.reset({clearCache: true});
    }
    groupedDemandPaths.clear();
  }

  function generationIsCurrent(generation) {
    return active && generation.id === runId && abortController === generation.controller &&
      !(generation.signal && generation.signal.aborted);
  }

  function ensureThumbnailScheduler() {
    if (thumbnailScheduler) return thumbnailScheduler;
    thumbnailScheduler = createPhotoMapThumbnailScheduler({
      imageFactory: function () { return new win.Image(); },
      isCurrent: function () {
        return active && thumbnailGenerationId === runId;
      },
      onState: function (item, state, details) {
        var path = itemSourcePath(item);
        var previous = thumbnailStore.get(path);
        var stored = thumbnailStore.setState(item, state, {
          reason: details && details.reason || 'scheduler-state-update',
          generation: runId,
        });
        if (!stored || (previous && previous.state === stored.state && previous.url === stored.url)) return;
        if (!mapController) return;
        var itemPath = item.path || item.photoMapSourcePath;
        var grouped = typeof mapController.setGroupedMemberThumbnailState === 'function' &&
          mapController.setGroupedMemberThumbnailState(itemPath, state);
        if (!grouped && typeof mapController.setMarkerThumbnailState === 'function') {
          mapController.setMarkerThumbnailState(itemPath, state);
        }
      },
      onResult: function (item, result) {
        if (result && result.status === 'loaded') {
          diagnostics.increment('thumbnailCompleted');
          if (isActiveGroupedMemberPath(item)) diagnostics.increment('groupedThumbnailCompleted');
          applyThumbnailResult(item, result);
        } else if (result && result.reason === 'thumbnail-load-failure') {
          diagnostics.increment('thumbnailErrors');
          if (isActiveGroupedMemberPath(item)) diagnostics.increment('groupedThumbnailErrors');
        }
      },
    });
    return thumbnailScheduler;
  }

  function itemSourcePath(item) {
    return String((item && (item.photoMapSourcePath || item.path)) || '');
  }

  function activeGroupedPopupPath() {
    return activeGroupedPopup ? String(activeGroupedPopup.groupPath || '') : '';
  }

  function activeGroupedPopupGroup() {
    if (!activeGroupedPopup || !mapController || typeof mapController.getMarkerItem !== 'function') return null;
    return mapController.getMarkerItem(activeGroupedPopupPath());
  }

  function activeGroupedPopupMembers() {
    var group = activeGroupedPopupGroup();
    return group && Array.isArray(group.photoMapGroupMembers) ? group.photoMapGroupMembers : [];
  }

  function selectedGroupedPath() {
    return activeGroupedPopup ? String(activeGroupedPopup.selectedMemberPath || '') : '';
  }

  function setSelectedGroupedPath(path) {
    if (activeGroupedPopup) activeGroupedPopup.selectedMemberPath = String(path || '');
  }

  function isActiveGroupedMemberPath(item) {
    if (!activeGroupedPopup || !item) return false;
    var path = itemSourcePath(item);
    return activeGroupedPopupMembers().some(function (member) {
      return itemSourcePath(member) === path;
    });
  }

  function groupedPopupIsVisible() {
    if (!activeGroupedPopup || !mapController || typeof mapController.getVisibleMarkerItems !== 'function') return false;
    var visibleItems = mapController.getVisibleMarkerItems();
    return visibleItems.some(function (item) {
      return itemSourcePath(item) === activeGroupedPopupPath();
    });
  }

  function groupedPopupIsDemandSource() {
    if (!activeGroupedPopup || !mapController) return false;
    // A mounted Leaflet popup is authoritative while its marker is being
    // restored. Map bounds/cluster visibility can lag behind the popup DOM for
    // one or more move frames; dropping the group demand in that interval is
    // what previously left the selected grid rendered with an empty scheduler.
    if (typeof mapController.getActivePopupPath === 'function' &&
        activeGroupedPopupPath() === mapController.getActivePopupPath()) {
      return true;
    }
    return groupedPopupIsVisible();
  }

  function groupedPopupItems(group, visibleMembers) {
    var members = Array.isArray(group && group.photoMapGroupMembers) ? group.photoMapGroupMembers : [];
    var paths = new Set((Array.isArray(visibleMembers) ? visibleMembers : []).map(function (member) {
      return typeof member === 'string' ? member : itemSourcePath(member);
    }));
    return members.filter(function (member) { return paths.has(itemSourcePath(member)); });
  }

  function groupedPinThumbnailItems(items) {
    return (Array.isArray(items) ? items : []).map(function (group) {
      var wanted = itemSourcePath({path: group && group.photoMapGroupThumbnailPath});
      var members = Array.isArray(group && group.photoMapGroupMembers) ? group.photoMapGroupMembers : [];
      return members.find(function (member) { return itemSourcePath(member) === wanted; }) || null;
    }).filter(Boolean);
  }

  function prioritizeGroupedPopupThumbnails(items) {
    return (Array.isArray(items) ? items : []).map(function (item, index) {
      var selected = itemSourcePath(item) === selectedGroupedPath();
      // Group-grid cells are what the user is actively reading. Give them a
      // dedicated priority band ahead of ordinary map pins, with the selected
      // cell first, while continuing to use the one shared browser scheduler.
      return Object.assign({}, item, {
        photoMapThumbnailPriority: selected ? -2000000 : -1000000 + index,
      });
    });
  }

  function refreshThumbnailDemand(visibleMarkerItemsOverride, reason) {
    if (!active) return;
    var scheduler = ensureThumbnailScheduler();
    var visibleMarkerItems = Array.isArray(visibleMarkerItemsOverride)
      ? visibleMarkerItemsOverride
      : (mapController && typeof mapController.getVisibleMarkerItems === 'function'
        ? mapController.getVisibleMarkerItems() : []);
    if (!Array.isArray(visibleMarkerItems)) visibleMarkerItems = [];
    var visibleIndividualItems = visibleMarkerItems.filter(function (item) { return !item.photoMapGrouped; });
    var visibleGroupThumbnailItems = groupedPinThumbnailItems(visibleMarkerItems.filter(function (item) {
      return item.photoMapGrouped;
    }));
    var visiblePinThumbnailItems = visibleIndividualItems.concat(visibleGroupThumbnailItems);
    var visibleItems = selectPhotoMapThumbnailItems(visiblePinThumbnailItems, {
      metadataResults: metadataResults,
      visiblePaths: visiblePinThumbnailItems.map(itemSourcePath),
      selectedPath: selectedThumbnailPath,
    });
    var groupedItems = [];
    if (activeGroupedPopup && groupedPopupIsDemandSource()) {
      groupedItems = selectPhotoMapThumbnailItems(
        prioritizeGroupedPopupThumbnails(
          groupedPopupItems(activeGroupedPopupGroup(), activeGroupedPopup.visibleMemberPaths),
        ),
        {
          metadataResults: metadataResults,
          visiblePaths: activeGroupedPopup.visibleMemberPaths,
          selectedPath: selectedGroupedPath(),
        },
      );
      visibleItems = visibleItems.concat(groupedItems);
    }
    var inFlightBeforeUpdate = new Set(
      scheduler.getActivePaths().concat(scheduler.getPendingPaths()),
    );
    var nextGroupedPaths = new Set(groupedItems.map(itemSourcePath));
    inFlightBeforeUpdate.forEach(function (path) {
      if (groupedDemandPaths.has(path) && !nextGroupedPaths.has(path)) {
        diagnostics.increment('groupedThumbnailCancelled');
      }
    });
    groupedDemandPaths = nextGroupedPaths;
    diagnostics.increment('thumbnailQueued', visibleItems.length);
    diagnostics.increment('groupedThumbnailQueued', groupedItems.length);
    scheduler.update(visibleItems, {
      selectedPath: selectedGroupedPath() || selectedThumbnailPath,
      reason: reason || 'viewport-refresh',
    });
  }

  function syncVisiblePinThumbnails(items) {
    if (!active) return;
    // Group members get their own demand-driven popup queue in the grouped
    // preview step. Do not eagerly request hundreds of hidden members merely
    // because their aggregate pin is visible.
    // The current map visibility is authoritative for an open grouped popup;
    // refreshThumbnailDemand re-evaluates it before combining the two queues.
    refreshThumbnailDemand(items, 'map-visibility-refresh');
  }

  function invalidateMapSize() {
    if (!active || !mapController) return;
    mapController.invalidateSize();
  }

  function clearMapMarkers() {
    if (mapController && typeof mapController.setMarkerItems === 'function') {
      mapController.setMarkerItems([]);
    }
  }

  function mapResultsSummary() {
    return summarizePhotoMapResults(candidates, metadataResults);
  }

  function renderMapResults(phase) {
    var summary = mapResultsSummary();
    if (mapController && typeof mapController.setMarkerItems === 'function') {
      var locatedItems = summary.locatedItems.map(function (item) {
        var thumbnail = thumbnailStore.getResult(item.path);
        return thumbnail && thumbnail.url
          ? Object.assign({}, item, {photoMapThumbnailUrl: thumbnail.url})
          : item;
      });
      var markerItems = groupPhotoMapItems(locatedItems, currentGroupingDistance());
      var groupedItems = markerItems.filter(function (item) { return item.photoMapGrouped; });
      diagnostics.setGroupedState({
        groupCount: groupedItems.length,
        groupedMemberCount: groupedItems.reduce(function (total, item) {
          return total + Number(item.photoMapGroupCount || 0);
        }, 0),
        groupingDistanceMeters: currentGroupingDistance(),
      });
      var status = photoMapStatusForSummary(summary, phase);
      var progressiveMarkerRendering = markerItems.length > PHOTO_MAP_MARKER_BATCH_SIZE;
      var pctForRender = summary.pendingCount > 0 && activePendingTotal > 0
        ? progressTracker.setMetadataProgress(activePendingTotal - summary.pendingCount, activePendingTotal)
        : progressTracker.getPercent();
      if (progressiveMarkerRendering) {
        setStatus(
          summary.pendingCount > 0
            ? status.message + ' (' + String(pctForRender) + '%)'
            : 'Placing pins... ' + String(pctForRender) + '%',
          'progressive',
          pctForRender,
        );
      }
      mapController.setMarkerItems(markerItems, {
        progressive: progressiveMarkerRendering,
        onProgressiveProgress: function (mounted, total) {
          var mountPct = progressTracker.setMountProgress(mounted, total, summary.pendingCount);
          setStatus('Placing pins... ' + String(mountPct) + '%', 'progressive', mountPct);
        },
        onProgressiveComplete: function () {
          if (summary.pendingCount === 0 && (phase === 'complete' || phase === 'cached')) {
            progressTracker.complete();
            setStatus(status.message, status.state, 100);
            return;
          }
          if (summary.pendingCount > 0) {
            var curPct = activePendingTotal > 0
              ? progressTracker.setMetadataProgress(activePendingTotal - summary.pendingCount, activePendingTotal)
              : progressTracker.getPercent();
            setStatus(status.message + ' (' + String(curPct) + '%)', 'progressive', curPct);
            return;
          }
          setStatus(status.message, status.state, progressTracker.getPercent());
        },
      });
      if (activeGroupedPopup) {
        var activePath = activeGroupedPopupPath();
        var currentGroup = markerItems.find(function (item) {
          return item.photoMapGrouped && itemSourcePath(item) === activePath;
        });
        if (!currentGroup) {
          activeGroupedPopup = null;
          groupedDemandPaths.clear();
        } else {
          var currentMembers = new Set((currentGroup.photoMapGroupMembers || []).map(itemSourcePath));
          activeGroupedPopup.memberPaths = activeGroupedPopup.memberPaths.filter(function (path) {
            return currentMembers.has(path);
          });
          activeGroupedPopup.visibleMemberPaths = activeGroupedPopup.visibleMemberPaths.filter(function (path) {
            return currentMembers.has(path);
          });
          if (!currentMembers.has(selectedGroupedPath())) setSelectedGroupedPath('');
        }
        refreshThumbnailDemand(undefined, 'data-generation-changed');
      }
      if (markerItems.length > 0 && !mapFittedToResults && !mapUserInteracted && !userLocationCentered &&
          !isScreensaverActive() && typeof mapController.fitToItems === 'function') {
        fittingMap = true;
        mapFittedToResults = mapController.fitToItems(markerItems);
        fittingMap = false;
      }
      if (screensaver && screensaver.isActive()) screensaver.onPinsUpdated();
    }
    if (!mapController || markerItems.length === 0) {
      var status = photoMapStatusForSummary(summary, phase);
      if (summary.pendingCount === 0 && (phase === 'complete' || phase === 'cached')) {
        progressTracker.complete();
        setStatus(status.message, status.state, 100);
      } else if (summary.pendingCount > 0 && activePendingTotal > 0) {
        var curPct = progressTracker.setMetadataProgress(activePendingTotal - summary.pendingCount, activePendingTotal);
        setStatus(status.message + ' (' + String(curPct) + '%)', status.state, curPct);
      } else {
        setStatus(status.message, status.state, progressTracker.getPercent());
      }
    }
    return summary;
  }

  function markMapUserInteracted() {
    if (!fittingMap && !isScreensaverActive()) mapUserInteracted = true;
  }

  function attachMapInteractionGuards() {
    var map = mapController && mapController.map;
    if (!map || typeof map.on !== 'function') return;
    mapInteractionHandler = markMapUserInteracted;
    map.on('dragstart', mapInteractionHandler);
    map.on('zoomstart', mapInteractionHandler);
  }

  function detachMapInteractionGuards() {
    var map = mapController && mapController.map;
    if (map && mapInteractionHandler && typeof map.off === 'function') {
      map.off('dragstart', mapInteractionHandler);
      map.off('zoomstart', mapInteractionHandler);
    }
    mapInteractionHandler = null;
  }

  function isBottomPanelOpen() {
    var bottomPanel = win && win.BottomPanel;
    if (bottomPanel && typeof bottomPanel.isMinimized === 'function') {
      return !bottomPanel.isMinimized();
    }
    var panelEl = doc && typeof doc.getElementById === 'function' ? doc.getElementById('log-panel') : null;
    if (panelEl && typeof panelEl.getAttribute === 'function' &&
        panelEl.getAttribute('data-minimized') === 'true') {
      return false;
    }
    return true;
  }

  function applyUserLocationCenter() {
    if (!active || !mapController || !userLocationCoords || mapUserInteracted) return false;
    if (typeof mapController.centerOnLocation !== 'function') return false;
    fittingMap = true;
    var centered = mapController.centerOnLocation(
      userLocationCoords.latitude,
      userLocationCoords.longitude,
      PHOTO_MAP_USER_LOCATION_ZOOM,
    );
    fittingMap = false;
    if (centered) userLocationCentered = true;
    return centered;
  }

  function maybeRequestUserLocation() {
    if (!active || userLocationRequested || !isBottomPanelOpen()) return false;
    var nav = config.navigator || (win && win.navigator) || null;
    var geo = nav && nav.geolocation;
    if (!geo || typeof geo.getCurrentPosition !== 'function') return false;
    userLocationRequested = true;
    var expectedGeoGen = geolocationGenerationId;
    try {
      geo.getCurrentPosition(
        function (position) {
          if (!active || expectedGeoGen !== geolocationGenerationId) return;
          var coords = position && position.coords;
          var lat = coords ? Number(coords.latitude) : NaN;
          var lng = coords ? Number(coords.longitude) : NaN;
          if (!Number.isFinite(lat) || !Number.isFinite(lng) ||
              lat < -90 || lat > 90 || lng < -180 || lng > 180) {
            return;
          }
          userLocationCoords = {latitude: lat, longitude: lng};
          applyUserLocationCenter();
        },
        function () {
          // Location denied or unavailable; fall back to marker-bounds fit or default view.
        },
        {enableHighAccuracy: false, timeout: 10000, maximumAge: 300000},
      );
      return true;
    } catch (_geoError) {
      return false;
    }
  }

  function destroyMap() {
    if (screensaver && screensaver.isActive()) screensaver.stop();
    if (isMapFullscreen()) exitMapFullscreen();
    if (mapExitFullscreenBtn && mapExitFullscreenBtn.parentNode) {
      mapExitFullscreenBtn.parentNode.removeChild(mapExitFullscreenBtn);
    }
    mapExitFullscreenBtn = null;
    if (mapResizeObserver) mapResizeObserver.disconnect();
    mapResizeObserver = null;
    detachMapInteractionGuards();
    if (mapController) mapController.destroy();
    mapController = null;
    mapUserInteracted = false;
    mapFittedToResults = false;
    userLocationCentered = false;
  }

  function initializeMap() {
    if (mapController || !active) return Promise.resolve(mapController);
    var expectedRunId = runId;
    return ensurePhotoMapLeaflet(doc, win).then(function (leaflet) {
      if (!active || expectedRunId !== runId) return null;
      mapController = createPhotoMap(leaflet, doc.getElementById('photo-map-map'), {
        document: doc,
        window: win,
        getThumbnailForPath: function (path) {
          var result = thumbnailStore.getResult(path);
          var state = thumbnailStore.get(path);
          if (!result && !state) return null;
          return {url: result && result.url || '', state: state && state.state || 'idle'};
        },
        onMarkerSelect: handleMarkerSelection,
        onVisibleMarkers: syncVisiblePinThumbnails,
        onGroupedPopupOpen: openGroupedPopup,
        onGroupedPopupScroll: updateGroupedPopupViewport,
        onGroupedPopupClose: closeGroupedPopup,
        onGroupedMemberSelect: selectGroupedMember,
        debug: debugEnabled,
        clientLogger: clientLogger,
        console: config.console || win.console,
      });
      attachMapInteractionGuards();
      if (typeof win.ResizeObserver === 'function') {
        mapResizeObserver = new win.ResizeObserver(function () { invalidateMapSize(); });
        mapResizeObserver.observe(pane);
      }
      if (darkModeEnabled && typeof mapController.setDarkMode === 'function') {
        mapController.setDarkMode(true);
      }
      invalidateMapSize();
      if (userLocationCoords && !mapUserInteracted) applyUserLocationCenter();
      if (candidates.length > 0 || metadataResults.size > 0) renderMapResults('progressive');
      return mapController;
    }).catch(function (error) {
      if (active && expectedRunId === runId) {
        setStatus(error && error.message ? error.message : 'Could not initialize Photo Map.', 'partial-errors');
      }
      return null;
    });
  }

  function currentFolderPath() {
    return body.dataset.currentFolderPath || '';
  }

  function currentRange() {
    var preset = dateRangeEl && PHOTO_MAP_DATE_PRESETS[dateRangeEl.value]
      ? dateRangeEl.value
      : 'all';
    return {
      preset: preset,
      from: dateFromEl ? dateFromEl.value : '',
      to: dateToEl ? dateToEl.value : '',
    };
  }

  function currentGroupingDistance() {
    var value = groupingDistanceEl
      ? Number(groupingDistanceEl.value)
      : PHOTO_MAP_GROUPING_DISTANCE_DEFAULT_METERS;
    return Number.isFinite(value) && value >= 0
      ? value
      : PHOTO_MAP_GROUPING_DISTANCE_DEFAULT_METERS;
  }

  function updateCustomRangeVisibility() {
    var preset = currentRange().preset;
    var visible = !!(PHOTO_MAP_DATE_PRESETS[preset] && PHOTO_MAP_DATE_PRESETS[preset].usesFromTo);
    if (!dateInputDefaultsInitialized) {
      var today = new Date();
      var todayValue = today.getFullYear() + '-' + String(today.getMonth() + 1).padStart(2, '0') +
        '-' + String(today.getDate()).padStart(2, '0');
      if (dateFromEl && !dateFromEl.value) dateFromEl.value = PHOTO_MAP_DEFAULT_FROM_DATE;
      if (dateToEl && !dateToEl.value) dateToEl.value = todayValue;
      if (dateFromEl) dateFromEl.max = todayValue;
      if (dateToEl) dateToEl.max = todayValue;
      dateInputDefaultsInitialized = true;
    }
    if (customRangeEl) {
      customRangeEl.hidden = !visible;
      customRangeEl.classList.toggle('hidden', !visible);
    }
  }

  function setStatusVisible(visible) {
    if (!statusEl) return;
    var wasHidden = Boolean(statusEl.hidden);
    statusEl.hidden = !visible;
    if (statusEl.classList && typeof statusEl.classList.toggle === 'function') {
      statusEl.classList.toggle('hidden', !visible);
    }
    if (wasHidden === visible && mapController && typeof mapController.invalidateSize === 'function') {
      mapController.invalidateSize();
    }
  }

  function setStatus(message, state, progressPct) {
    if (!statusEl) return;
    var nextMessage = String(message == null ? '' : message);
    if (statusTextEl) statusTextEl.textContent = nextMessage;
    else statusEl.textContent = nextMessage;
    if (state) statusEl.dataset.state = state;
    if (typeof progressPct === 'number' && Number.isFinite(progressPct)) {
      var clamped = Math.max(0, Math.min(100, Math.round(progressPct)));
      statusEl.dataset.progress = String(clamped);
      if (statusProgressBarEl && statusProgressBarEl.style) {
        statusProgressBarEl.style.width = String(clamped) + '%';
      }
    } else if (state !== 'loading' && state !== 'progressive') {
      delete statusEl.dataset.progress;
      if (statusProgressBarEl && statusProgressBarEl.style) {
        statusProgressBarEl.style.width = '0%';
      }
    }
    statusEl.setAttribute('aria-busy', state === 'loading' || state === 'progressive' ? 'true' : 'false');
    if (dismissedStatusMessage !== null && nextMessage !== dismissedStatusMessage) {
      dismissedStatusMessage = null;
    }
    lastStatusMessage = nextMessage;
    setStatusVisible(dismissedStatusMessage === null);
  }

  if (statusCloseEl && typeof statusCloseEl.addEventListener === 'function') {
    statusCloseEl.addEventListener('click', function () {
      dismissedStatusMessage = lastStatusMessage;
      setStatusVisible(false);
    });
  }

  function waitForBrowseClient(signal) {
    return new Promise(function (resolve) {
      var settled = false;
      var setTimer = win && typeof win.setTimeout === 'function' ? win.setTimeout.bind(win) : setTimeout;
      var clearTimer = win && typeof win.clearTimeout === 'function' ? win.clearTimeout.bind(win) : clearTimeout;
      var timer = null;
      function finish() {
        if (settled) return;
        settled = true;
        if (timer !== null) clearTimer(timer);
        if (win && typeof win.removeEventListener === 'function') {
          win.removeEventListener('dropbox-browser-browse-client-ready', finish);
        }
        resolve();
      }
      if (win && typeof win.addEventListener === 'function') {
        win.addEventListener('dropbox-browser-browse-client-ready', finish, {once: true});
      }
      timer = setTimer(finish, 250);
      if (signal && typeof signal.addEventListener === 'function') {
        signal.addEventListener('abort', finish, {once: true});
      }
    });
  }

  function readCurrentListing(signal, allowBrowseBootstrapWait, onProgress) {
    var browseClient = win.DropboxBrowseClient;
    var expectedPath = currentFolderPath();
    if (!browseClient && allowBrowseBootstrapWait !== false && body.dataset.clientRender === '1') {
      return waitForBrowseClient(signal).then(function () {
        return readCurrentListing(signal, false);
      });
    }
    function fetchListingSnapshot() {
      var pageLimit = 1000;
      var activeBackend = activeBackendId();
      var rangeBounds = resolvePhotoMapDateBounds(currentRange(), Date.now());
      function fetchPage(offset, useWindowParams) {
        var endpoint = useWindowParams
          ? buildPhotoMapListingEndpoint(expectedPath, false, activeBackend, {
              offset: offset,
              limit: pageLimit,
              sort: 'date',
              dir: 'desc',
            })
          : buildPhotoMapListingEndpoint(expectedPath, false, activeBackend);
        var opts = {signal: signal};
        if (useWindowParams) opts.headers = {'X-Browse-Compact': '2'};
        return fetchImpl(endpoint, opts)
          .then(function (response) {
            if (!response.ok) throw new Error('Could not load the current folder listing.');
            return response.json();
          })
          .then(function (rawPayload) {
            return hydrateBrowseListingPayload(rawPayload);
          });
      }
      function collectWindowedPages(firstPayload) {
        var page = firstPayload && firstPayload.page ? firstPayload.page : {};
        var resolvedPath = typeof page.path === 'string' ? page.path : expectedPath;
        var allRows = Array.isArray(firstPayload && firstPayload.rows) ? firstPayload.rows.slice() : [];
        if (!firstPayload || firstPayload.windowed !== true || !firstPayload.window) {
          return Promise.resolve({
            path: resolvedPath,
            rows: allRows,
            loading: false,
            error: null,
          });
        }
        var win = firstPayload.window;
        var total = Math.max(0, Number(win.total_count) || 0);
        var nextOffset = (Number(win.offset) || 0) + allRows.length;
        function reachedDateCutoff(rowsBatch) {
          if (rangeBounds.minMs === null || !rowsBatch || rowsBatch.length === 0) return false;
          var lastRow = rowsBatch[rowsBatch.length - 1];
          if (!lastRow || lastRow.kind !== 'file') return false;
          var d = Number(lastRow.sort_date);
          return Number.isFinite(d) && d > 0 && (d * 1000) < rangeBounds.minMs;
        }
        function loop() {
          if ((signal && signal.aborted) || nextOffset >= total || reachedDateCutoff(allRows)) {
            return Promise.resolve({
              path: resolvedPath,
              rows: allRows,
              loading: false,
              error: null,
            });
          }
          return fetchPage(nextOffset, true).then(function (nextPayload) {
            var batch = Array.isArray(nextPayload && nextPayload.rows) ? nextPayload.rows : [];
            if (batch.length === 0) {
              return {path: resolvedPath, rows: allRows, loading: false, error: null};
            }
            for (var i = 0; i < batch.length; i += 1) allRows.push(batch[i]);
            nextOffset += batch.length;
            if (typeof onProgress === 'function' && total > 0) {
              onProgress(Math.min(nextOffset, total), total);
            }
            if (reachedDateCutoff(batch)) {
              return {path: resolvedPath, rows: allRows, loading: false, error: null};
            }
            return loop();
          });
        }
        return loop();
      }
      return fetchPage(0, false).then(function (firstPayload) {
        if (firstPayload && firstPayload.windowed === true) {
          return fetchPage(0, true).then(collectWindowedPages);
        }
        return collectWindowedPages(firstPayload);
      });
    }
    if (browseClient && typeof browseClient.getCurrentListing === 'function') {
      var snapshot = browseClient.getCurrentListing();
      if (snapshot && snapshot.path === expectedPath && !snapshot.loading && !snapshot.windowed && Array.isArray(snapshot.rows)) {
        return Promise.resolve(snapshot);
      }
      if (snapshot && snapshot.path === expectedPath && snapshot.loading &&
          typeof browseClient.getCurrentListingPromise === 'function') {
        var listingPromise = browseClient.getCurrentListingPromise();
        if (listingPromise && typeof listingPromise.then === 'function') {
          return listingPromise.then(function () {
            var readySnapshot = browseClient.getCurrentListing();
            if (readySnapshot && readySnapshot.path === expectedPath && !readySnapshot.loading &&
                !readySnapshot.windowed && Array.isArray(readySnapshot.rows)) return readySnapshot;
            return fetchListingSnapshot();
          });
        }
      }
    }
    return fetchListingSnapshot();
  }

  function paintCandidates(snapshot) {
    candidates = selectPhotoMapCandidates(
      snapshot.rows,
      snapshot.path,
      currentRange(),
      Date.now(),
    );
    if (candidates.length === 0) renderMapResults('complete');
    return candidates.slice();
  }

  async function loadCandidates() {
    cancelGeneration();
    var capturedBackend = activeBackendId();
    var generation = {id: runId, controller: newAbortController(), backend: capturedBackend};
    thumbnailGenerationId = generation.id;
    abortController = generation.controller;
    generation.signal = generation.controller.signal;
    diagnostics.beginGeneration(generation.id);
    candidates = [];
    metadataResults.clear();
    mapFittedToResults = false;
    activePendingTotal = 0;
    progressTracker.reset();
    clearMapMarkers();
    setStatus('Loading folder listing... 0%', 'loading', 0);
    try {
      var lastListingPct = 0;
      var snapshot = await readCurrentListing(generation.signal, undefined, function (done, total) {
        if (!generationIsCurrent(generation)) return;
        var pct = progressTracker.setListingProgress(done, total);
        if (pct !== lastListingPct) {
          lastListingPct = pct;
          setStatus('Loading folder listing... ' + String(pct) + '%', 'loading', pct);
        }
      });
      if (!generationIsCurrent(generation)) return [];
      paintCandidates(snapshot);
      if (capturedBackend) {
        candidates.forEach(function (item) { item.photoMapBackend = capturedBackend; });
      }
      var afterListingPct = progressTracker.finishListing();
      setStatus('Loading cached map data... ' + String(afterListingPct) + '%', 'loading', afterListingPct);

      var cachedEntries = [];
      try {
        // A previous generation may have accepted records just before a
        // refresh or folder change. Let those persistence writes settle
        // before reading the cache for the new generation.
        await cacheWriteTail;
        if (!generationIsCurrent(generation)) return [];
        diagnostics.increment('cacheReads');
        var lastCachePct = afterListingPct;
        cachedEntries = await readPhotoMapCache(
          fetchImpl,
          snapshot.path,
          generation.signal,
          capturedBackend,
          {
            onProgress: function (received, total) {
              if (!generationIsCurrent(generation)) return;
              var pct = progressTracker.setCacheProgress(received, total);
              if (pct !== lastCachePct) {
                lastCachePct = pct;
                setStatus('Loading cached map data... ' + String(pct) + '%', 'loading', pct);
              }
            },
          },
        );
        if (!generationIsCurrent(generation)) return [];
        diagnostics.increment('cacheEntries', cachedEntries.length);
      } catch (cacheError) {
        if (!generationIsCurrent(generation)) return [];
        diagnostics.increment('cacheReadErrors');
      }
      if (!generationIsCurrent(generation)) return [];
      var merged = mergePhotoMapCacheCandidates(candidates, cachedEntries);
      activePendingTotal = merged.pending.length;
      progressTracker.finishCache(activePendingTotal);
      diagnostics.increment('cacheHits', merged.cached.length);
      diagnostics.increment('cacheMisses', merged.pending.length);
      diagnostics.logSummary('Photo Map cache summary', {
        candidates: candidates.length,
        cached: merged.cached.length,
        pending: merged.pending.length,
      });
      merged.cached.forEach(function (entry) { metadataResults.set(entry.item.path, entry.result); });
      renderMapResults(merged.cached.length > 0 ? 'cached' : 'progressive');

      var cacheWriter = createCacheWriter(snapshot.path, generation, capturedBackend);
      activeCacheWriter = cacheWriter;
      diagnostics.increment('metadataQueued', merged.pending.length);
      var queueReport = await runPhotoMapMetadataQueue(
        merged.pending,
        function (item, signal) {
          return readPhotoMapItemMetadata(item, {fetchImpl: fetchImpl, signal: signal, backend: capturedBackend});
        },
        {
          concurrency: PHOTO_MAP_METADATA_CONCURRENCY,
          signal: generation.signal,
          isCurrent: function () { return generationIsCurrent(generation); },
          onResult: function (item, result) {
            if (!generationIsCurrent(generation)) return;
            diagnostics.increment('metadataCompleted');
            if (result && result.status === 'located') diagnostics.increment('metadataLocated');
            else if (result && result.status === 'no-location') diagnostics.increment('metadataNoLocation');
            else if (result && result.status === 'unsupported') diagnostics.increment('metadataUnsupported');
            else diagnostics.increment('metadataErrors');
            metadataResults.set(item.path, result);
            cacheWriter.enqueue(item, result);
            renderMapResults('progressive');
          },
        },
      );
      if (!generationIsCurrent(generation)) return [];
      diagnostics.logSummary('Photo Map metadata queue summary', {
        queued: merged.pending.length,
        completed: queueReport.results.length,
        aborted: queueReport.aborted,
      });
      if (queueReport.aborted) {
        diagnostics.increment('metadataAborted');
        return [];
      }
      await cacheWriter.finish();
      if (activeCacheWriter === cacheWriter) activeCacheWriter = null;
      if (!generationIsCurrent(generation)) return [];
      renderMapResults('complete');
      diagnostics.logSummary('Photo Map generation complete', {
        candidates: candidates.length,
        metadataResults: metadataResults.size,
      });
      return candidates.slice();
    } catch (error) {
      if (!generationIsCurrent(generation)) return [];
      if (activeCacheWriter) activeCacheWriter.cancel();
      activeCacheWriter = null;
      candidates = [];
      metadataResults.clear();
      clearMapMarkers();
      diagnostics.logSummary('Photo Map generation failed', {
        error: error && error.message ? error.message : 'unknown-error',
      });
      setStatus(error && error.message ? error.message : 'Could not load Photo Map candidates.', 'partial-errors');
      return [];
    }
  }

  function activate() {
    active = true;
    geolocationGenerationId += 1;
    userLocationRequested = false;
    userLocationCoords = null;
    userLocationCentered = false;
    updateCustomRangeVisibility();
    maybeRequestUserLocation();
    var loading = loadCandidates();
    initializeMap();
    return loading;
  }

  function deactivate() {
    active = false;
    geolocationGenerationId += 1;
    userLocationRequested = false;
    userLocationCoords = null;
    userLocationCentered = false;
    destroyMap();
    cancelGeneration();
    candidates = [];
  }

  function applyDateRange() {
    updateCustomRangeVisibility();
    if (active) loadCandidates();
  }

  function applyGroupingDistance() {
    if (active) renderMapResults('progressive');
  }

  function refresh() {
    if (active) loadCandidates();
  }

  function setDebugEnabled(value) {
    debugEnabled = Boolean(value);
    if (mapController && typeof mapController.setDebugEnabled === 'function') {
      mapController.setDebugEnabled(debugEnabled);
    }
    return debugEnabled;
  }

  function applyThumbnailResult(item, result) {
    if (!item || !result || result.status !== 'loaded' || !result.url) return;
    var path = String(item.path || item.photoMapSourcePath || '');
    var storedResult = thumbnailStore.setResult(item, result);
    if (!storedResult) return;
    if (mapController) {
      var grouped = typeof mapController.setGroupedMemberThumbnail === 'function' &&
        mapController.setGroupedMemberThumbnail(path, storedResult);
      if (!grouped && typeof mapController.setMarkerThumbnail === 'function') {
        mapController.setMarkerThumbnail(path, storedResult);
      }
    }
  }

  function openGroupedPopup(group, visibleMembers) {
    if (!active || !group || !group.photoMapGrouped) return;
    var groupPath = itemSourcePath(group);
    var memberPaths = (Array.isArray(group.photoMapGroupMembers) ? group.photoMapGroupMembers : [])
      .map(itemSourcePath);
    var visibleMemberPaths = Array.isArray(visibleMembers) && visibleMembers.length
      ? visibleMembers.map(itemSourcePath) : memberPaths.slice(0, 16);
    activeGroupedPopup = {
      groupPath: groupPath,
      memberPaths: memberPaths,
      visibleMemberPaths: visibleMemberPaths,
      selectedMemberPath: '',
      scrollTop: null,
      popupLayoutVersion: 0,
    };
    refreshThumbnailDemand(undefined, 'group-popup-open');
  }

  function updateGroupedPopupViewport(group, visibleMembers) {
    if (!activeGroupedPopup || activeGroupedPopupPath() !== itemSourcePath(group)) return;
    activeGroupedPopup.visibleMemberPaths = Array.isArray(visibleMembers)
      ? visibleMembers.map(itemSourcePath) : [];
    activeGroupedPopup.scrollTop = mapController && typeof mapController.getDebugState === 'function'
      ? mapController.getDebugState().gridScrollTop : activeGroupedPopup.scrollTop;
    refreshThumbnailDemand(undefined, 'group-popup-scroll');
  }

  function closeGroupedPopup(group) {
    if (!activeGroupedPopup || !group || activeGroupedPopupPath() !== itemSourcePath(group)) return;
    activeGroupedPopup = null;
    refreshThumbnailDemand(undefined, 'popup-closed');
  }

  function selectGroupedMember(group, member) {
    if (!activeGroupedPopup || activeGroupedPopupPath() !== itemSourcePath(group)) {
      openGroupedPopup(group, [member].filter(Boolean));
    }
    setSelectedGroupedPath(member ? itemSourcePath(member) : '');
    refreshThumbnailDemand(undefined, 'group-member-selection');
  }

  function handleMarkerSelection(item) {
    if (!active || !item) return;
    if (item.photoMapGrouped) {
      openGroupedPopup(item);
      return;
    }
    var path = String(item.path || item.photoMapSourcePath || '');
    selectedThumbnailPath = path;
    var cachedThumbnail = thumbnailStore.getResult(path);
    if (cachedThumbnail) {
      if (mapController && typeof mapController.setMarkerThumbnail === 'function') {
        mapController.setMarkerThumbnail(path, cachedThumbnail);
      }
      return;
    }
    requestThumbnails([item], {selectedPath: path});
  }

  function capturePreviewContext() {
    var map = mapController && mapController.map;
    var center = map && typeof map.getCenter === 'function' ? map.getCenter() : null;
    var popupGrid = doc.querySelector('.photo-map-group-grid');
    return {
      center: center && Number.isFinite(Number(center.lat)) && Number.isFinite(Number(center.lng))
        ? {lat: Number(center.lat), lng: Number(center.lng)} : null,
      zoom: map && typeof map.getZoom === 'function' ? map.getZoom() : null,
      popupPath: mapController && typeof mapController.getActivePopupPath === 'function'
        ? mapController.getActivePopupPath() : null,
      selectedThumbnailPath: selectedThumbnailPath,
      selectedGroupedMemberPath: selectedGroupedPath(),
      groupScrollTop: popupGrid ? popupGrid.scrollTop : null,
    };
  }

  function restorePreviewContext(context) {
    if (!context) return;
    var map = mapController && mapController.map;
    var currentCenter = map && typeof map.getCenter === 'function' ? map.getCenter() : null;
    var restoreZoom = map && typeof map.getZoom === 'function' ? map.getZoom() : null;
    var centerMatches = !!(currentCenter && context.center &&
      Math.abs(Number(currentCenter.lat) - Number(context.center.lat)) < 1e-7 &&
      Math.abs(Number(currentCenter.lng) - Number(context.center.lng)) < 1e-7);
    var zoomMatches = context.zoom == null || restoreZoom == null ||
      Number(context.zoom) === Number(restoreZoom);
    if (map && context.center && typeof map.setView === 'function' && (!centerMatches || !zoomMatches)) {
      var targetZoom = Number.isFinite(Number(context.zoom)) ? Number(context.zoom) : restoreZoom;
      map.setView([context.center.lat, context.center.lng], targetZoom, {animate: false});
    }
    var contextGroupedMemberPath = String(context.selectedGroupedMemberPath || '');
    // Closing the overlay is asynchronous. A user can select another group
    // member while that close is waiting, before this restore function runs.
    // Preserve that newer selection instead of replacing it with the stale
    // preview context (including an intentional return to the group grid).
    var groupedMemberPathBeforeRestore = selectedGroupedPath();
    var hasNewerGroupedSelection = !!activeGroupedPopup &&
      groupedMemberPathBeforeRestore !== contextGroupedMemberPath;
    selectedThumbnailPath = String(context.selectedThumbnailPath || '');
    if (!hasNewerGroupedSelection) setSelectedGroupedPath(contextGroupedMemberPath);
    if (context.popupPath && mapController && typeof mapController.openPopupForPath === 'function') {
      var popupIsMounted = false;
      if (typeof mapController.getActivePopupPath === 'function' &&
          mapController.getActivePopupPath() === context.popupPath &&
          typeof mapController.getDebugState === 'function') {
        popupIsMounted = !!mapController.getDebugState().popupMounted;
      }
      var restoreGroupedMember = function (path) {
        if (!path) return false;
        // The map owns the mounted popup DOM and its selected-cell state.
        // Restoring only this host's selected path leaves the popup's grid in
        // its initial state after a full-screen preview is dismissed.
        if (typeof mapController.showGroupedMemberForPath === 'function' &&
            mapController.showGroupedMemberForPath(context.popupPath, path)) return true;
        var currentGroup = activeGroupedPopupGroup();
        if (!currentGroup || !Array.isArray(currentGroup.photoMapGroupMembers)) return false;
        var selectedMember = currentGroup.photoMapGroupMembers.find(function (member) {
          return itemSourcePath(member) === path;
        });
        if (!selectedMember) return false;
        selectGroupedMember(currentGroup, selectedMember);
        return true;
      };
      var restorePopupState = function () {
        var restorePath = hasNewerGroupedSelection
          ? groupedMemberPathBeforeRestore : contextGroupedMemberPath;
        if (restorePath && activeGroupedPopup) setSelectedGroupedPath(restorePath);
        // The popup can be clicked before this animation-frame callback runs.
        // In that case the user's newer selection has already updated the
        // host path and must win over the stale preview context.
        if (restorePath && activeGroupedPopup && activeGroupedPopup.memberPaths.indexOf(restorePath) !== -1) {
          restoreGroupedMember(restorePath);
        }
        var popupGrid = doc.querySelector('.photo-map-group-grid');
        if (popupGrid && Number.isFinite(Number(context.groupScrollTop))) {
          popupGrid.scrollTop = Number(context.groupScrollTop);
        }
        if (typeof mapController.fitOpenPopupIntoView === 'function') {
          mapController.fitOpenPopupIntoView(context.popupPath);
        }
      };
      if (!popupIsMounted) mapController.openPopupForPath(context.popupPath);
      if (typeof win.requestAnimationFrame === 'function') win.requestAnimationFrame(restorePopupState);
      else win.setTimeout(restorePopupState, 0);
    }
  }

  function requestThumbnails(items, options) {
    var config = options || {};
    if (!active) return Promise.resolve({results: [], aborted: true, queued: false});
    var scheduler = ensureThumbnailScheduler();
    var requestItems = selectPhotoMapThumbnailItems(items, Object.assign({}, config, {
      metadataResults: metadataResults,
    }));
    diagnostics.increment('thumbnailQueued', requestItems.length);
    scheduler.promote(requestItems[0] || (Array.isArray(items) ? items[0] : null));
    if (typeof config.onResult === 'function') {
      // Preserve the old extension point for callers that used the explicit
      // click queue. Results from the persistent scheduler still flow through
      // the shared host callback above.
      requestItems.forEach(function (item) {
        if (thumbnailStore.hasReady(item.path)) config.onResult(item, thumbnailStore.getResult(item.path));
      });
    }
    return Promise.resolve({results: [], aborted: false, queued: requestItems.length > 0});
  }

  function initialPaneMode() {
    if (!win.Settings || typeof win.Settings.get !== 'function') return 'server-log';
    return win.Settings.get('bottom-pane-mode', 'server-log');
  }

  if (dateRangeEl) dateRangeEl.addEventListener('change', applyDateRange);
  if (dateFromEl) dateFromEl.addEventListener('change', applyDateRange);
  if (dateToEl) dateToEl.addEventListener('change', applyDateRange);
  if (groupingDistanceEl) groupingDistanceEl.addEventListener('change', applyGroupingDistance);
  if (fullscreenToggleEl) fullscreenToggleEl.addEventListener('click', toggleMapFullscreen);
  if (darkModeToggleEl) darkModeToggleEl.addEventListener('click', toggleDarkMode);
  if (screensaverToggleEl) screensaverToggleEl.addEventListener('click', toggleScreensaver);
  if (refreshEl) refreshEl.addEventListener('click', refresh);
  doc.addEventListener('fullscreenchange', function () {
    syncFullscreenToggleButton();
    invalidateMapSize();
    if (win && typeof win.setTimeout === 'function') win.setTimeout(invalidateMapSize, 120);
  });
  doc.addEventListener('keydown', function (event) {
    if (event && event.key === 'Escape' && isMapFullscreen()) {
      event.preventDefault();
      exitMapFullscreen();
    }
  });
  win.addEventListener('resize', invalidateMapSize);
  win.addEventListener('beforeunload', deactivate);
  doc.addEventListener('bottom-panel-full-window-changed', function () {
    invalidateMapSize();
    maybeRequestUserLocation();
  });
  doc.addEventListener('bottom-panel-minimized-changed', function () {
    invalidateMapSize();
    maybeRequestUserLocation();
  });
  win.addEventListener('bottom-pane-mode-changed', function (event) {
    var mode = event && event.detail ? event.detail.mode : '';
    if (mode === 'photo-map') activate();
    else deactivate();
  });
  win.addEventListener('browse-folder-changed', function () {
    if (screensaver && screensaver.isActive()) screensaver.stop();
    if (active) loadCandidates();
  });
  win.addEventListener('browse-backend-changed', function () {
    if (screensaver && screensaver.isActive()) screensaver.stop();
    if (active) loadCandidates();
  });

  updateCustomRangeVisibility();
  syncDarkModeToggleButton();
  if (typeof win.DropboxBrowserPhotoMap === 'undefined') win.DropboxBrowserPhotoMap = {};
  win.DropboxBrowserPhotoMap.getCandidates = function () { return candidates.slice(); };
  win.DropboxBrowserPhotoMap.getGroupingDistance = currentGroupingDistance;
  win.DropboxBrowserPhotoMap.setGroupingDistance = function (value) {
    if (!groupingDistanceEl) return currentGroupingDistance();
    groupingDistanceEl.value = String(value);
    applyGroupingDistance();
    return currentGroupingDistance();
  };
  win.DropboxBrowserPhotoMap.getMetadataResults = function () {
    return Array.from(metadataResults.values());
  };
  win.DropboxBrowserPhotoMap.readMetadata = function (item, options) {
    return readPhotoMapItemMetadata(item, Object.assign({fetchImpl: fetchImpl}, options || {}));
  };
  win.DropboxBrowserPhotoMap.readCache = function (folderPath, signal) {
    return readPhotoMapCache(fetchImpl, folderPath, signal);
  };
  win.DropboxBrowserPhotoMap.writeCache = function (folderPath, entries, signal) {
    return writePhotoMapCache(fetchImpl, folderPath, entries, signal);
  };
  win.DropboxBrowserPhotoMap.cacheRecordForResult = photoMapCacheRecordForResult;
  win.DropboxBrowserPhotoMap.selectThumbnailItems = selectPhotoMapThumbnailItems;
  win.DropboxBrowserPhotoMap.requestThumbnails = requestThumbnails;
  win.DropboxBrowserPhotoMap.getDiagnostics = function () { return diagnostics.snapshot(); };
  win.DropboxBrowserPhotoMap.getDebugState = function () {
    return {
      active: active,
      selectedThumbnailPath: selectedThumbnailPath,
      selectedGroupedMemberPath: selectedGroupedPath(),
      activeGroupedPopupPath: activeGroupedPopupPath(),
      groupedDemandPaths: Array.from(groupedDemandPaths),
      thumbnailResultPaths: thumbnailStore.readyPaths(),
      thumbnailStore: thumbnailStore.snapshot(),
      thumbnailScheduler: thumbnailScheduler && typeof thumbnailScheduler.getDebugState === 'function'
        ? thumbnailScheduler.getDebugState() : null,
      diagnostics: diagnostics.snapshot(),
      map: mapController && typeof mapController.getDebugState === 'function'
        ? mapController.getDebugState() : null,
    };
  };
  win.DropboxBrowserPhotoMap.setDebugEnabled = setDebugEnabled;
  win.DropboxBrowserPhotoMap.isDebugEnabled = function () { return debugEnabled; };
  win.DropboxBrowserPhotoMap.getMap = function () { return mapController ? mapController.map : null; };
  win.DropboxBrowserPhotoMap.isDarkMode = function () {
    return Boolean(mapController && typeof mapController.isDarkMode === 'function'
      ? mapController.isDarkMode() : darkModeEnabled);
  };
  win.DropboxBrowserPhotoMap.setDarkMode = setDarkMode;
  win.DropboxBrowserPhotoMap.toggleDarkMode = toggleDarkMode;
  win.DropboxBrowserPhotoMap.isFullscreen = isMapFullscreen;
  win.DropboxBrowserPhotoMap.toggleFullscreen = toggleMapFullscreen;
  win.DropboxBrowserPhotoMap.toggleScreensaver = toggleScreensaver;
  win.DropboxBrowserPhotoMap.getScreensaverState = function () {
    return screensaver ? screensaver.getState() : {active: false, paused: false, phase: 'idle'};
  };
  win.DropboxBrowserPhotoMap.getScreensaver = function () { return ensureScreensaver(); };
  win.DropboxBrowserPhotoMap.capturePreviewContext = capturePreviewContext;
  win.DropboxBrowserPhotoMap.restorePreviewContext = restorePreviewContext;
  win.DropboxBrowserPhotoMap.invalidateSize = invalidateMapSize;
  win.DropboxBrowserPhotoMap.destroyMap = destroyMap;
  win.DropboxBrowserPhotoMap.activate = activate;
  win.DropboxBrowserPhotoMap.deactivate = deactivate;
  if (initialPaneMode() === 'photo-map') activate();
  return {activate: activate, deactivate: deactivate, getCandidates: function () { return candidates.slice(); }};
}

if (typeof document !== 'undefined' && typeof window !== 'undefined') {
  initPhotoMap({document: document, window: window});
}
