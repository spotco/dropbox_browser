import {normalizeStoredColumnWidths} from '../browse/columns.js';

export function initLayout(ctx) {
  var els = ctx.els;
  var state = ctx.state;
  var PLAYLIST_COLUMN_KEYS = ['index', 'filename', 'path', 'reorder'];
  // Same 16px drag floor as the file browser (BROWSE_COLUMN_MIN_WIDTHS): the
  // 14px column resizer stays inside the column and can still be grabbed.
  var PLAYLIST_COLUMN_MIN_WIDTHS = {
    index: 16,
    filename: 16,
    path: 16,
    reorder: 16
  };
  var PLAYLIST_COLUMN_MAX_WIDTH_PX = 2000;
  var PLAYLIST_COLUMN_AUTO_FIT_MAX_WIDTH_PX = 1200;
  // 4 columns have 3 gaps of 8px each (24px), plus 8px left + 8px right padding (16px).
  var PLAYLIST_COLUMN_GAP_PX = 24;
  var PLAYLIST_COLUMN_HORIZONTAL_PADDING_PX = 16;
  var PLAYLIST_RESIZABLE_COLUMN_KEYS = ['index', 'filename', 'path'];
  var PLAYLIST_INITIAL_TEXT_COLUMN_FLOOR_PX = 64;
  var playlistColumnWidths = completePlaylistColumnWidths(state.defaultPlaylistColumnWidths);
  var playlistColumnWidthsSeeded = false;
  var playlistMeasureCanvas = null;

  function hasSavedPlaylistColumnWidths(value) {
    if (!value || typeof value !== 'object') return false;
    return PLAYLIST_COLUMN_KEYS.some(function (key) {
      if (!Object.prototype.hasOwnProperty.call(value, key)) return false;
      var parsed = Number(value[key]);
      return Number.isFinite(parsed) && parsed >= 0;
    });
  }

  function playlistColumnAvailableWidth() {
    var listWidth;
    var tableWidth;
    if (!els.playlistTableEl) return 0;
    listWidth = els.playlistListEl ? Math.round(Number(els.playlistListEl.clientWidth) || 0) : 0;
    if (listWidth > 0) {
      return Math.max(0, listWidth - PLAYLIST_COLUMN_GAP_PX - PLAYLIST_COLUMN_HORIZONTAL_PADDING_PX);
    }
    tableWidth = typeof els.playlistTableEl.getBoundingClientRect === 'function'
      ? Math.round(Number(els.playlistTableEl.getBoundingClientRect().width) || 0)
      : 0;
    if (tableWidth <= 0) return 0;
    return Math.max(0, tableWidth - PLAYLIST_COLUMN_GAP_PX - PLAYLIST_COLUMN_HORIZONTAL_PADDING_PX);
  }

  function seedInitialPlaylistColumnWidths() {
    var availableWidth = playlistColumnAvailableWidth();
    var defaults;
    var remaining;
    var textTotal;
    var filenameWidth;
    var pathWidth;
    if (playlistColumnWidthsSeeded || availableWidth <= 0) return false;
    defaults = completePlaylistColumnWidths(state.defaultPlaylistColumnWidths);
    remaining = availableWidth - defaults.index - defaults.reorder;
    textTotal = defaults.filename + defaults.path;
    if (remaining >= PLAYLIST_INITIAL_TEXT_COLUMN_FLOOR_PX * 2 && textTotal > 0) {
      filenameWidth = Math.max(
        PLAYLIST_INITIAL_TEXT_COLUMN_FLOOR_PX,
        Math.round(remaining * (defaults.filename / textTotal))
      );
      pathWidth = Math.max(
        PLAYLIST_INITIAL_TEXT_COLUMN_FLOOR_PX,
        remaining - filenameWidth
      );
      if (filenameWidth + pathWidth > remaining) {
        filenameWidth = Math.max(PLAYLIST_INITIAL_TEXT_COLUMN_FLOOR_PX, remaining - pathWidth);
      }
    } else {
      filenameWidth = Math.max(PLAYLIST_INITIAL_TEXT_COLUMN_FLOOR_PX, Math.min(defaults.filename, Math.round(availableWidth * 0.4)));
      pathWidth = Math.max(PLAYLIST_INITIAL_TEXT_COLUMN_FLOOR_PX, Math.min(defaults.path, Math.round(availableWidth * 0.6)));
    }
    playlistColumnWidths = completePlaylistColumnWidths({
      index: defaults.index,
      filename: filenameWidth,
      path: pathWidth,
      reorder: defaults.reorder
    });
    playlistColumnWidthsSeeded = true;
    return true;
  }

  function clampPlaylistColumnWidth(key, value) {
    var minWidth = PLAYLIST_COLUMN_MIN_WIDTHS[key] || 16;
    var parsed = Number(value);
    if (!Number.isFinite(parsed)) return minWidth;
    return Math.min(PLAYLIST_COLUMN_MAX_WIDTH_PX, Math.max(minWidth, Math.round(parsed)));
  }

  function completePlaylistColumnWidths(widths) {
    // Merge saved widths with defaults so upgrades (e.g. new "index" column) keep
    // prior custom sizes and only fill missing keys with a reasonable default.
    var normalized = normalizeStoredColumnWidths(
      widths,
      PLAYLIST_COLUMN_KEYS,
      PLAYLIST_COLUMN_MIN_WIDTHS
    );
    var defaults = state.defaultPlaylistColumnWidths || {};
    var completed = {};
    PLAYLIST_COLUMN_KEYS.forEach(function (key) {
      if (typeof normalized[key] === 'number') {
        completed[key] = clampPlaylistColumnWidth(key, normalized[key]);
        return;
      }
      var fallback = Number(defaults[key]);
      if (Number.isFinite(fallback) && fallback > 0) {
        completed[key] = clampPlaylistColumnWidth(key, fallback);
        return;
      }
      completed[key] = clampPlaylistColumnWidth(key, PLAYLIST_COLUMN_MIN_WIDTHS[key] || 48);
    });
    return completed;
  }
  var activePlaylistColumnDrag = null;
  var activeNarrowMusicPaneDrag = null;
  var musicPaneRestoreFrame = null;
  var musicPaneRestorePending = false;
  var musicPaneRestoreObserver = null;
  var playlistScrollSyncObserver = null;

  function isVisible() {
    return !ctx.pane.hidden && !ctx.pane.classList.contains('hidden');
  }

  function isNarrowMusicLayout() {
    return !!(
      window.matchMedia
      && window.matchMedia('(max-width: 860px)').matches
    );
  }

  function normalizePanePercents(values, defaults) {
    var count = defaults.length;
    if (!Array.isArray(values) || values.length !== count) return defaults.slice();
    var parsed = values.map(Number);
    var total = 0;
    for (var i = 0; i < count; i += 1) {
      if (!Number.isFinite(parsed[i]) || parsed[i] <= 0) return defaults.slice();
      total += parsed[i];
    }
    if (!Number.isFinite(total) || total <= 0) return defaults.slice();
    return parsed.map(function (value) { return (value / total) * 100; });
  }

  function normalizeNarrowMusicPanePercents(values, defaults) {
    var fallback = Array.isArray(defaults) && defaults.length === 2 ? defaults : [50, 50];
    return normalizePanePercents(values, fallback);
  }

  function normalizeMusicPanePercents(values) {
    return normalizePanePercents(values, state.defaultMusicPanePercents);
  }

  function paneResizeEnabled(narrow) {
    return !!(els.playerShell && els.libraryPlaylistResizer && els.playlistPlaybackResizer &&
      isNarrowMusicLayout() === narrow &&
      window.getComputedStyle(els.libraryPlaylistResizer).display !== 'none' &&
      window.getComputedStyle(els.playlistPlaybackResizer).display !== 'none');
  }

  function musicPaneResizeEnabled() {
    return paneResizeEnabled(false);
  }

  function narrowMusicPaneResizeEnabled() {
    return paneResizeEnabled(true);
  }

  function musicPaneAvailableWidth() {
    if (!els.playerShell) return 0;
    return Math.max(
      0,
      els.playerShell.getBoundingClientRect().width - (state.musicPaneResizerWidth * 2)
    );
  }

  function narrowMusicPaneAvailableWidth() {
    if (!els.playerShell) return 0;
    return Math.max(
      0,
      (Number(els.playerShell.getBoundingClientRect().width) || 0) - state.musicPaneResizerWidth
    );
  }

  function narrowMusicPaneAvailableHeight() {
    if (!els.playerShell) return 0;
    return Math.max(
      0,
      (Number(els.playerShell.getBoundingClientRect().height) || 0) - state.musicPaneResizerWidth
    );
  }

  function adjustedPanePixels(rawValues, total, minimums, fallbackPercents) {
    var minimumTotal = minimums.reduce(function (sum, value) { return sum + value; }, 0);
    var targetTotal = Math.max(total, minimumTotal);
    var remaining = targetTotal - minimumTotal;
    var extras = rawValues.map(function (value, index) {
      return Math.max(0, value - minimums[index]);
    });
    var extraTotal = extras.reduce(function (sum, value) { return sum + value; }, 0);
    if (extraTotal <= 0 && Array.isArray(fallbackPercents)) {
      extras = fallbackPercents.map(function (percent, index) {
        return Math.max(0, (targetTotal * percent / 100) - minimums[index]);
      });
      extraTotal = extras.reduce(function (sum, value) { return sum + value; }, 0);
    }
    if (extraTotal <= 0) {
      extras = minimums.map(function () { return 1; });
      extraTotal = minimums.length;
    }
    return minimums.map(function (minimum, index) {
      return minimum + (remaining * extras[index] / extraTotal);
    });
  }

  function adjustedNarrowMusicPanePixels(rawValues, total, minimums) {
    return adjustedPanePixels(rawValues, total, minimums, null);
  }

  function syncMusicPaneResizerOrientation() {
    if (els.libraryPlaylistResizer && typeof els.libraryPlaylistResizer.setAttribute === 'function') {
      els.libraryPlaylistResizer.setAttribute('aria-orientation', 'vertical');
    }
    if (els.playlistPlaybackResizer && typeof els.playlistPlaybackResizer.setAttribute === 'function') {
      els.playlistPlaybackResizer.setAttribute(
        'aria-orientation',
        isNarrowMusicLayout() ? 'horizontal' : 'vertical'
      );
    }
  }

  function narrowMusicPaneWidthSettingKey() {
    return state.narrowMusicPaneWidthSettingKey || 'music-narrow-pane-widths';
  }

  function narrowMusicPaneHeightSettingKey() {
    return state.narrowMusicPaneHeightSettingKey || 'music-narrow-pane-heights';
  }

  function persistNarrowMusicPaneSizes() {
    Settings.set(
      narrowMusicPaneWidthSettingKey(),
      state.currentNarrowMusicPaneWidthPercents
    );
    Settings.set(
      narrowMusicPaneHeightSettingKey(),
      state.currentNarrowMusicPaneHeightPercents
    );
  }

  function applyNarrowMusicPaneSizes(widths, heights, persist) {
    var normalizedWidths = normalizeNarrowMusicPanePercents(
      widths,
      state.defaultNarrowMusicPaneWidthPercents
    );
    var normalizedHeights = normalizeNarrowMusicPanePercents(
      heights,
      state.defaultNarrowMusicPaneHeightPercents
    );
    var availableWidth;
    var availableHeight;
    var widthPixels;
    var heightPixels;
    state.currentNarrowMusicPaneWidthPercents = normalizedWidths.slice();
    state.currentNarrowMusicPaneHeightPercents = normalizedHeights.slice();
    if (!els.playerShell || !isNarrowMusicLayout()) {
      return {widths: normalizedWidths, heights: normalizedHeights};
    }
    availableWidth = narrowMusicPaneAvailableWidth();
    availableHeight = narrowMusicPaneAvailableHeight();
    widthPixels = adjustedNarrowMusicPanePixels(
      normalizedWidths.map(function (percent) { return availableWidth * percent / 100; }),
      availableWidth,
      state.minNarrowMusicPaneWidthsPx
    );
    heightPixels = adjustedNarrowMusicPanePixels(
      normalizedHeights.map(function (percent) { return availableHeight * percent / 100; }),
      availableHeight,
      state.minNarrowMusicPaneHeightsPx
    );
    state.currentNarrowMusicPaneWidthPercents = normalizeNarrowMusicPanePercents(
      widthPixels,
      state.defaultNarrowMusicPaneWidthPercents
    );
    state.currentNarrowMusicPaneHeightPercents = normalizeNarrowMusicPanePercents(
      heightPixels,
      state.defaultNarrowMusicPaneHeightPercents
    );
    els.playerShell.style.gridTemplateColumns =
      widthPixels[0] + 'px ' + state.musicPaneResizerWidth + 'px ' + widthPixels[1] + 'px';
    els.playerShell.style.gridTemplateRows =
      heightPixels[0] + 'px ' + state.musicPaneResizerWidth + 'px ' + heightPixels[1] + 'px';
    syncTinyMusicPanes([
      Math.min(widthPixels[0], heightPixels[0]),
      Math.min(widthPixels[1], heightPixels[0]),
      heightPixels[1]
    ]);
    syncMusicPaneResizerOrientation();
    if (persist !== false) persistNarrowMusicPaneSizes();
    return {
      widths: state.currentNarrowMusicPaneWidthPercents.slice(),
      heights: state.currentNarrowMusicPaneHeightPercents.slice()
    };
  }

  function readSavedNarrowMusicPaneWidthPercents() {
    return normalizeNarrowMusicPanePercents(
      Settings.get(
        narrowMusicPaneWidthSettingKey(),
        state.defaultNarrowMusicPaneWidthPercents
      ),
      state.defaultNarrowMusicPaneWidthPercents
    );
  }

  function readSavedNarrowMusicPaneHeightPercents() {
    return normalizeNarrowMusicPanePercents(
      Settings.get(
        narrowMusicPaneHeightSettingKey(),
        state.defaultNarrowMusicPaneHeightPercents
      ),
      state.defaultNarrowMusicPaneHeightPercents
    );
  }

  // Panes can be dragged down to 1px. Below this size a pane drops its own
  // padding/border (music-subpane-tiny) so it cannot spill out of its grid
  // track over the neighbouring divider; its content is clipped.
  var TINY_MUSIC_PANE_PX = 24;

  function syncTinyMusicPanes(sizes) {
    var panes;
    if (!els.playerShell || typeof els.playerShell.querySelectorAll !== 'function') return;
    panes = els.playerShell.querySelectorAll(':scope > .music-subpane');
    Array.prototype.forEach.call(panes, function (pane, index) {
      var size = Array.isArray(sizes) ? Number(sizes[index]) : NaN;
      if (!pane.classList) return;
      pane.classList.toggle('music-subpane-tiny', Number.isFinite(size) && size < TINY_MUSIC_PANE_PX);
    });
  }

  function adjustedMusicPanePixels(rawWidths, totalWidth) {
    return adjustedPanePixels(rawWidths, totalWidth, state.minMusicPaneWidthsPx, state.defaultMusicPanePercents);
  }

  function persistMusicPanePercents(widths) {
    state.currentMusicPanePercents = normalizeMusicPanePercents(widths);
    Settings.set(state.musicPaneWidthSettingKey, state.currentMusicPanePercents);
  }

  function applyMusicPanePercents(widths, persist) {
    var normalized = normalizeMusicPanePercents(widths);
    var availableWidth;
    var pixels;
    state.currentMusicPanePercents = normalized.slice();
    if (!els.playerShell) return normalized;
    if (isNarrowMusicLayout()) return normalized;
    if (!musicPaneResizeEnabled()) {
      els.playerShell.style.removeProperty('grid-template-columns');
      els.playerShell.style.removeProperty('grid-template-rows');
      syncMusicPaneResizerOrientation();
      if (persist !== false) persistMusicPanePercents(normalized);
      return normalized;
    }
    availableWidth = musicPaneAvailableWidth();
    pixels = adjustedMusicPanePixels(normalized.map(function (percent) {
      return availableWidth * percent / 100;
    }), availableWidth);
    normalized = normalizeMusicPanePercents(pixels);
    state.currentMusicPanePercents = normalized.slice();
    els.playerShell.style.gridTemplateColumns =
      pixels[0] + 'px ' + state.musicPaneResizerWidth + 'px ' +
      pixels[1] + 'px ' + state.musicPaneResizerWidth + 'px ' +
      pixels[2] + 'px';
    els.playerShell.style.removeProperty('grid-template-rows');
    syncTinyMusicPanes(pixels);
    syncMusicPaneResizerOrientation();
    if (persist !== false) persistMusicPanePercents(normalized);
    return normalized;
  }

  function readSavedMusicPanePercents() {
    return normalizeMusicPanePercents(Settings.get(state.musicPaneWidthSettingKey, state.defaultMusicPanePercents));
  }

  function restoreMusicPanePercents() {
    if (isNarrowMusicLayout()) {
      var narrowWidths = readSavedNarrowMusicPaneWidthPercents();
      var narrowHeights = readSavedNarrowMusicPaneHeightPercents();
      if (!musicPaneCanApply()) {
        musicPaneRestorePending = true;
        observeMusicPaneRestore();
        scheduleMusicPaneRestore();
        return narrowWidths;
      }
      musicPaneRestorePending = false;
      applyNarrowMusicPaneSizes(narrowWidths, narrowHeights, false);
      return narrowWidths;
    }
    var savedWidths = readSavedMusicPanePercents();
    if (!musicPaneCanApply()) {
      musicPaneRestorePending = true;
      observeMusicPaneRestore();
      scheduleMusicPaneRestore();
      return savedWidths;
    }
    musicPaneRestorePending = false;
    return applyMusicPanePercents(savedWidths, false);
  }

  function musicPaneCanApply() {
    if (isNarrowMusicLayout()) {
      return !!(
        els.playerShell
        && narrowMusicPaneResizeEnabled()
        && narrowMusicPaneAvailableWidth() > 0
        && narrowMusicPaneAvailableHeight() > 0
      );
    }
    return !!(els.playerShell && musicPaneResizeEnabled() && musicPaneAvailableWidth() > 0);
  }

  function applyPendingMusicPaneRestore() {
    if (!musicPaneRestorePending || !musicPaneCanApply()) return false;
    musicPaneRestorePending = false;
    if (isNarrowMusicLayout()) {
      applyNarrowMusicPaneSizes(
        readSavedNarrowMusicPaneWidthPercents(),
        readSavedNarrowMusicPaneHeightPercents(),
        false
      );
    } else {
      applyMusicPanePercents(readSavedMusicPanePercents(), false);
    }
    // Pane width just became measurable; re-fit playlist columns to the new list width.
    refreshPlaylistColumnWidths(false);
    return true;
  }

  function observeMusicPaneRestore() {
    if (
      musicPaneRestoreObserver !== null
      || !els.playerShell
      || typeof window.ResizeObserver !== 'function'
    ) return;
    musicPaneRestoreObserver = new window.ResizeObserver(function () {
      applyPendingMusicPaneRestore();
    });
    musicPaneRestoreObserver.observe(els.playerShell);
  }

  function scheduleMusicPaneRestore() {
    if (musicPaneRestoreFrame !== null || typeof window.requestAnimationFrame !== 'function') return;
    musicPaneRestoreFrame = window.requestAnimationFrame(function () {
      musicPaneRestoreFrame = null;
      applyPendingMusicPaneRestore();
    });
  }

  function currentMusicPanePixels() {
    return [
      els.libraryPane ? els.libraryPane.getBoundingClientRect().width : 0,
      els.playlistPane ? els.playlistPane.getBoundingClientRect().width : 0,
      els.playbackPane ? els.playbackPane.getBoundingClientRect().width : 0
    ];
  }

  function currentNarrowMusicPanePixels() {
    return [
      els.libraryPane ? els.libraryPane.getBoundingClientRect().width : 0,
      els.playlistPane ? els.playlistPane.getBoundingClientRect().width : 0
    ];
  }

  function currentNarrowMusicPaneHeights() {
    return [
      els.libraryPane ? els.libraryPane.getBoundingClientRect().height : 0,
      els.playbackPane ? els.playbackPane.getBoundingClientRect().height : 0
    ];
  }

  function playlistHeadingEl() {
    if (!els.playlistTableEl || typeof els.playlistTableEl.querySelector !== 'function') return null;
    return els.playlistTableEl.querySelector('.music-playlist-heading');
  }

  function syncPlaylistHeadingScroll() {
    var headingEl = playlistHeadingEl();
    var scrollLeft;
    if (!headingEl || !headingEl.style) return;
    scrollLeft = els.playlistListEl ? Math.round(Number(els.playlistListEl.scrollLeft) || 0) : 0;
    headingEl.style.transform = scrollLeft > 0 ? 'translateX(' + String(-scrollLeft) + 'px)' : '';
  }

  function applyPlaylistColumnWidths(widths, persist) {
    // Keep exact user-selected (or default) pixel widths independent of pane
    // width so window/panel resizes and hidden panes never jump or overwrite
    // saved proportions. Narrow panes scroll horizontally with synced headers.
    var isExplicitWidths = !!(widths && widths !== playlistColumnWidths && hasSavedPlaylistColumnWidths(widths));
    var normalized = completePlaylistColumnWidths(
      Object.assign({}, playlistColumnWidths, widths || {})
    );
    var totalWidth = PLAYLIST_COLUMN_KEYS.reduce(function (sum, key) {
      return sum + normalized[key];
    }, 0);
    playlistColumnWidths = normalized;
    if (isExplicitWidths) {
      playlistColumnWidthsSeeded = true;
    }
    if (els.playlistTableEl) {
      els.playlistTableEl.style.setProperty(
        '--music-playlist-grid-columns',
        normalized.index + 'px ' +
          normalized.filename + 'px ' +
          normalized.path + 'px ' +
          normalized.reorder + 'px'
      );
      els.playlistTableEl.style.setProperty(
        '--music-playlist-grid-min-width',
        String(totalWidth + PLAYLIST_COLUMN_GAP_PX + PLAYLIST_COLUMN_HORIZONTAL_PADDING_PX) + 'px'
      );
    }
    syncPlaylistHeadingScroll();
    if (persist !== false) {
      playlistColumnWidthsSeeded = true;
      Settings.set(state.playlistColumnWidthSettingKey, Object.assign({}, normalized));
    }
    return Object.assign({}, normalized);
  }

  function refreshPlaylistColumnWidths(persist) {
    if (!els.playlistTableEl) return {};
    if (!playlistColumnWidthsSeeded) seedInitialPlaylistColumnWidths();
    return applyPlaylistColumnWidths(playlistColumnWidths, persist);
  }

  function measureTextPixels(text, font) {
    var value = String(text || '');
    var context;
    if (!value) return 0;
    if (typeof document !== 'undefined' && typeof document.createElement === 'function') {
      if (!playlistMeasureCanvas) {
        try {
          playlistMeasureCanvas = document.createElement('canvas');
        } catch (_error) {
          playlistMeasureCanvas = null;
        }
      }
      if (playlistMeasureCanvas && typeof playlistMeasureCanvas.getContext === 'function') {
        try {
          context = playlistMeasureCanvas.getContext('2d');
          if (context && typeof context.measureText === 'function') {
            if (font) context.font = font;
            return Math.ceil(context.measureText(value).width);
          }
        } catch (_error) {}
      }
    }
    return Math.ceil(value.length * 7);
  }

  function computedFontSpec(el, fallback) {
    var style;
    if (!el || typeof window === 'undefined' || typeof window.getComputedStyle !== 'function') {
      return fallback;
    }
    try {
      style = window.getComputedStyle(el);
      if (style && style.font && style.font.trim()) return style.font;
      if (style && style.fontSize && style.fontFamily) {
        return (style.fontWeight || '400') + ' ' + style.fontSize + ' ' + style.fontFamily;
      }
    } catch (_error) {}
    return fallback;
  }

  function formatAutoFitPath(song) {
    var raw = song && typeof song.remote_path === 'string' ? song.remote_path.trim() : '';
    if (!raw) return '';
    return raw.charAt(0) === '/' ? raw : '/' + raw;
  }

  function measurePlaylistColumnAutoFitWidth(columnKey) {
    var headingEl = playlistHeadingEl();
    var headerCell = null;
    var headerSpan = null;
    var headerFont = computedFontSpec(headingEl, '700 11px Arial, Helvetica, sans-serif');
    var bodyFont = computedFontSpec(els.playlistListEl, '400 12px Arial, Helvetica, sans-serif');
    var boldBodyFont = bodyFont.replace(/^\s*(?:normal|\d+)\s+/, '700 ');
    var headerText = '';
    var maxWidth = 0;
    var cellSelector;
    var items;
    if (PLAYLIST_RESIZABLE_COLUMN_KEYS.indexOf(columnKey) < 0) {
      return playlistColumnWidths[columnKey] || PLAYLIST_COLUMN_MIN_WIDTHS[columnKey] || 56;
    }
    if (els.playlistTableEl && typeof els.playlistTableEl.querySelector === 'function') {
      var resizer = els.playlistTableEl.querySelector(
        '.music-playlist-column-resizer[data-music-playlist-column-resizer="' + columnKey + '"]'
      );
      headerCell = resizer && typeof resizer.closest === 'function'
        ? resizer.closest('.music-playlist-column-heading')
        : null;
      headerSpan = headerCell && typeof headerCell.querySelector === 'function'
        ? headerCell.querySelector('span')
        : null;
      if (headerSpan && headerSpan.textContent) {
        headerText = String(headerSpan.textContent).trim().toUpperCase();
      }
    }
    if (headerText) {
      // Reserve space for the 14px resizer handle/padding on the right of the heading.
      maxWidth = Math.max(maxWidth, measureTextPixels(headerText, headerFont) + 20);
    }
    items = Array.isArray(state.playlist) ? state.playlist : [];
    if (items.length > 0) {
      if (columnKey === 'index') {
        maxWidth = Math.max(maxWidth, measureTextPixels(String(items.length), bodyFont) + 12);
      } else {
        var playingPrefixWidth = columnKey === 'filename'
          ? measureTextPixels('Playing: ', boldBodyFont)
          : 0;
        for (var i = 0; i < items.length; i += 1) {
          var item = items[i];
          var text = columnKey === 'filename'
            ? String((item && item.display_name) || '')
            : formatAutoFitPath(item);
          var width = measureTextPixels(text, bodyFont)
            + (columnKey === 'filename' && i === state.currentPlaylistIndex ? playingPrefixWidth : 0)
            + 12;
          if (width > maxWidth) maxWidth = width;
        }
      }
    } else if (els.playlistListEl && typeof els.playlistListEl.querySelectorAll === 'function') {
      cellSelector = '.music-playlist-' + columnKey + '-cell';
      Array.prototype.forEach.call(els.playlistListEl.querySelectorAll(cellSelector), function (cell) {
        var cellText = cell && cell.textContent ? String(cell.textContent) : '';
        var measured = cellText ? measureTextPixels(cellText, bodyFont) + 12 : 0;
        var scrollW = cell && Number.isFinite(Number(cell.scrollWidth)) ? Math.ceil(Number(cell.scrollWidth)) + 4 : 0;
        maxWidth = Math.max(maxWidth, measured, scrollW);
      });
    }
    if (maxWidth <= 0) {
      maxWidth = (state.defaultPlaylistColumnWidths && state.defaultPlaylistColumnWidths[columnKey])
        || PLAYLIST_COLUMN_MIN_WIDTHS[columnKey]
        || 48;
    }
    return Math.min(PLAYLIST_COLUMN_AUTO_FIT_MAX_WIDTH_PX, clampPlaylistColumnWidth(columnKey, maxWidth));
  }

  function autoFitPlaylistColumn(columnKey) {
    var nextWidths;
    if (PLAYLIST_RESIZABLE_COLUMN_KEYS.indexOf(columnKey) < 0) return Object.assign({}, playlistColumnWidths);
    nextWidths = Object.assign({}, playlistColumnWidths);
    nextWidths[columnKey] = measurePlaylistColumnAutoFitWidth(columnKey);
    return applyPlaylistColumnWidths(nextWidths, true);
  }

  function beginPointerDrag(handle, ev, options) {
    if (typeof handle.setPointerCapture === 'function' && ev.pointerId !== undefined) {
      try {
        handle.setPointerCapture(ev.pointerId);
      } catch (_error) {}
    }
    handle.classList.add('dragging');
    function move(moveEv) {
      options.onMove(moveEv);
    }
    function stop() {
      handle.classList.remove('dragging');
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', stop);
      window.removeEventListener('pointercancel', stop);
      options.onEnd();
    }
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', stop);
    window.addEventListener('pointercancel', stop);
    return stop;
  }

  function stopPlaylistColumnResize() {
    if (activePlaylistColumnDrag) activePlaylistColumnDrag();
  }

  function startPlaylistColumnResize(columnKey, ev) {
    var handle = ev.currentTarget;
    var startX = ev.clientX;
    var startWidth;
    var moved = false;
    if (PLAYLIST_RESIZABLE_COLUMN_KEYS.indexOf(columnKey) < 0 || !handle) return;
    ev.preventDefault();
    ev.stopPropagation();
    startWidth = playlistColumnWidths[columnKey];
    stopPlaylistColumnResize();
    if (document.body) document.body.classList.add('music-playlist-column-resizing');
    activePlaylistColumnDrag = beginPointerDrag(handle, ev, {
      onMove: function (moveEv) {
        var delta = Math.round(moveEv.clientX - startX);
        var nextWidths = Object.assign({}, playlistColumnWidths);
        moved = true;
        nextWidths[columnKey] = clampPlaylistColumnWidth(columnKey, startWidth + delta);
        applyPlaylistColumnWidths(nextWidths, false);
      },
      onEnd: function () {
        if (document.body) document.body.classList.remove('music-playlist-column-resizing');
        activePlaylistColumnDrag = null;
        if (moved) {
          Settings.set(state.playlistColumnWidthSettingKey, Object.assign({}, playlistColumnWidths));
        }
      }
    });
  }

  function stopNarrowMusicPaneResize() {
    if (activeNarrowMusicPaneDrag) activeNarrowMusicPaneDrag();
  }

  function startNarrowMusicPaneResize(axis, ev) {
    var handle = ev.currentTarget;
    var startValues;
    var minimums;
    var total;
    var startPointer;
    if (!narrowMusicPaneResizeEnabled() || !handle) return;
    ev.preventDefault();
    ev.stopPropagation();
    stopNarrowMusicPaneResize();
    startValues = axis === 'width'
      ? currentNarrowMusicPanePixels()
      : currentNarrowMusicPaneHeights();
    minimums = axis === 'width'
      ? state.minNarrowMusicPaneWidthsPx
      : state.minNarrowMusicPaneHeightsPx;
    total = startValues[0] + startValues[1];
    startPointer = axis === 'width' ? ev.clientX : ev.clientY;
    if (total <= 0) return;
    activeNarrowMusicPaneDrag = beginPointerDrag(handle, ev, {
      onMove: function (moveEv) {
        var delta = (axis === 'width' ? moveEv.clientX : moveEv.clientY) - startPointer;
        var nextValue = Math.min(
          Math.max(startValues[0] + delta, minimums[0]),
          Math.max(minimums[0], total - minimums[1])
        );
        var values = [nextValue, total - nextValue];
        if (axis === 'width') {
          applyNarrowMusicPaneSizes(values, state.currentNarrowMusicPaneHeightPercents, false);
        } else {
          applyNarrowMusicPaneSizes(state.currentNarrowMusicPaneWidthPercents, values, false);
        }
        syncPlaylistHeadingScroll();
      },
      onEnd: function () {
        activeNarrowMusicPaneDrag = null;
        Settings.set(
          axis === 'width' ? narrowMusicPaneWidthSettingKey() : narrowMusicPaneHeightSettingKey(),
          axis === 'width' ? state.currentNarrowMusicPaneWidthPercents : state.currentNarrowMusicPaneHeightPercents
        );
      }
    });
  }

  function startMusicPaneResize(resizerIndex, ev) {
    if (isNarrowMusicLayout()) {
      startNarrowMusicPaneResize(resizerIndex === 0 ? 'width' : 'height', ev);
      return;
    }
    if (!musicPaneResizeEnabled()) return;
    ev.preventDefault();
    var startX = ev.clientX;
    var startWidths = currentMusicPanePixels();
    var activeResizer = resizerIndex === 0 ? els.libraryPlaylistResizer : els.playlistPlaybackResizer;
    if (!activeResizer) return;
    beginPointerDrag(activeResizer, ev, {
      onMove: function (moveEv) {
        var delta = moveEv.clientX - startX;
        var widths = startWidths.slice();
        var pairStartIndex = resizerIndex;
        var totalPairWidth = startWidths[pairStartIndex] + startWidths[pairStartIndex + 1];
        var nextWidth = Math.min(
          Math.max(startWidths[pairStartIndex] + delta, state.minMusicPaneWidthsPx[pairStartIndex]),
          totalPairWidth - state.minMusicPaneWidthsPx[pairStartIndex + 1]
        );
        widths[pairStartIndex] = nextWidth;
        widths[pairStartIndex + 1] = totalPairWidth - nextWidth;
        applyMusicPanePercents(widths, false);
        syncPlaylistHeadingScroll();
      },
      onEnd: function () {
        persistMusicPanePercents(state.currentMusicPanePercents);
      }
    });
  }

  function playbackUiMayPaint() {
    return !document.hidden && isVisible();
  }

  function clearPlaybackUiPaintTimer() {
    if (!state.playbackUiPaintTimer) return;
    window.clearTimeout(state.playbackUiPaintTimer);
    state.playbackUiPaintTimer = null;
  }

  function schedulePlaybackDisplayPaint() {
    var delay;
    if (!playbackUiMayPaint()) return;
    if (document.hasFocus()) {
      clearPlaybackUiPaintTimer();
      ctx.playbackApi.paintPlaybackDisplay();
      return;
    }
    if (state.playbackUiPaintTimer) return;
    delay = Math.max(0, state.playbackUiThrottleMs - (Date.now() - state.playbackUiLastPaintMs));
    state.playbackUiPaintTimer = window.setTimeout(function () {
      state.playbackUiPaintTimer = null;
      if (playbackUiMayPaint()) ctx.playbackApi.paintPlaybackDisplay();
    }, delay);
  }

  function flushDeferredMusicPaneUpdates() {
    var focusRemotePath;
    if (!playbackUiMayPaint()) return;
    if (state.pendingLibraryStatusText !== null) {
      ctx.setStatus(state.pendingLibraryStatusText);
      state.pendingLibraryStatusText = null;
    }
    if (state.libraryRenderDirty) ctx.libraryApi.paintLibrary();
    if (state.playlistRenderDirty) ctx.playlistApi.paintPlaylist();
    else if (state.playlistSelectionDirty) ctx.playlistApi.paintPlaylistSelection();
    focusRemotePath = state.pendingPlaylistFocusRemotePath;
    state.pendingPlaylistFocusRemotePath = null;
    if (focusRemotePath) ctx.playlistApi.focusPlaylistRemotePath(focusRemotePath);
  }

  function resumeLibraryUpdates() {
    if (!state.libraryRequested || !playbackUiMayPaint() || state.loading) return;
    ctx.libraryApi.fetchLibrary(true);
  }

  ctx.layoutApi = {
    adjustedMusicPanePixels: adjustedMusicPanePixels,
    applyMusicPanePercents: applyMusicPanePercents,
    applyNarrowMusicPaneSizes: applyNarrowMusicPaneSizes,
    applyPlaylistColumnWidths: applyPlaylistColumnWidths,
    autoFitPlaylistColumn: autoFitPlaylistColumn,
    clearPlaybackUiPaintTimer: clearPlaybackUiPaintTimer,
    currentMusicPanePixels: currentMusicPanePixels,
    currentNarrowMusicPaneHeights: currentNarrowMusicPaneHeights,
    currentNarrowMusicPanePixels: currentNarrowMusicPanePixels,
    flushDeferredMusicPaneUpdates: flushDeferredMusicPaneUpdates,
    musicPaneAvailableWidth: musicPaneAvailableWidth,
    musicPaneResizeEnabled: musicPaneResizeEnabled,
    narrowMusicPaneResizeEnabled: narrowMusicPaneResizeEnabled,
    normalizeNarrowMusicPanePercents: normalizeNarrowMusicPanePercents,
    normalizeMusicPanePercents: normalizeMusicPanePercents,
    persistMusicPanePercents: persistMusicPanePercents,
    playbackUiMayPaint: playbackUiMayPaint,
    refreshPlaylistColumnWidths: refreshPlaylistColumnWidths,
    readSavedMusicPanePercents: readSavedMusicPanePercents,
    readSavedNarrowMusicPaneHeightPercents: readSavedNarrowMusicPaneHeightPercents,
    readSavedNarrowMusicPaneWidthPercents: readSavedNarrowMusicPaneWidthPercents,
    restoreMusicPanePercents: restoreMusicPanePercents,
    resumeLibraryUpdates: resumeLibraryUpdates,
    schedulePlaybackDisplayPaint: schedulePlaybackDisplayPaint,
    startMusicPaneResize: startMusicPaneResize,
    syncPlaylistHeadingScroll: syncPlaylistHeadingScroll
  };

  if (els.libraryPlaylistResizer) {
    els.libraryPlaylistResizer.addEventListener('pointerdown', function (ev) {
      startMusicPaneResize(0, ev);
    });
  }
  if (els.playlistPlaybackResizer) {
    els.playlistPlaybackResizer.addEventListener('pointerdown', function (ev) {
      startMusicPaneResize(1, ev);
    });
  }
  document.addEventListener('DOMContentLoaded', function () {
    applyPendingMusicPaneRestore();
  });
  // Only this pane's own playlist header: a document-wide query bound the
  // hidden other player's layout to these handles too, so a music column drag
  // also persisted the video playlist widths, and vice versa.
  Array.prototype.forEach.call(
    els.playlistTableEl && typeof els.playlistTableEl.querySelectorAll === 'function'
      ? els.playlistTableEl.querySelectorAll('.music-playlist-column-resizer[data-music-playlist-column-resizer]')
      : [],
    function (handle) {
      var columnKey = handle.getAttribute('data-music-playlist-column-resizer') || '';
      handle.addEventListener('pointerdown', function (ev) {
        startPlaylistColumnResize(columnKey, ev);
      });
      handle.addEventListener('dblclick', function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        autoFitPlaylistColumn(columnKey);
      });
    }
  );
  if (els.playlistListEl && typeof els.playlistListEl.addEventListener === 'function') {
    els.playlistListEl.addEventListener('scroll', syncPlaylistHeadingScroll, {passive: true});
  }
  if (
    els.playlistListEl
    && typeof window !== 'undefined'
    && typeof window.ResizeObserver === 'function'
  ) {
    playlistScrollSyncObserver = new window.ResizeObserver(function () {
      syncPlaylistHeadingScroll();
    });
    if (typeof playlistScrollSyncObserver.observe === 'function') {
      playlistScrollSyncObserver.observe(els.playlistListEl);
    }
  }
  var storedPlaylistColumnWidths = Settings.get(state.playlistColumnWidthSettingKey, null);
  playlistColumnWidthsSeeded = hasSavedPlaylistColumnWidths(storedPlaylistColumnWidths);
  playlistColumnWidths = completePlaylistColumnWidths(
    playlistColumnWidthsSeeded ? storedPlaylistColumnWidths : state.defaultPlaylistColumnWidths
  );
  if (!playlistColumnWidthsSeeded) seedInitialPlaylistColumnWidths();
  applyPlaylistColumnWidths(playlistColumnWidths, false);
  window.addEventListener('resize', function () {
    restoreMusicPanePercents();
    syncPlaylistHeadingScroll();
  });
  syncMusicPaneResizerOrientation();
}
