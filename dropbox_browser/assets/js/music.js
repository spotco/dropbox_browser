import {initLayout} from './media-library/layout.js';
import {initPlaylist} from './media-library/playlist.js';
import {initLibrary} from './media-library/library.js';
import {PlaylistStore} from './media-library/playlist-store.js';
import {resolvePlaylistSyncPath} from './media-library/playlist-sync.js';
import {RecentStore} from './media-library/recent-store.js';
import {initPlayback} from './music/playback.js';
import {initWaveformController} from './music/waveform/controller.js';
import {contextMenuEventShouldDismiss} from './media-library/context-menu-position.js';

(function () {
  var pane = document.getElementById('music-player-pane');
  var body = document.body;
  var pollDelayAttr = body ? body.dataset.musicLibraryPollDelayMs : '';
  var parsedPollDelayMs = Number.parseInt(pollDelayAttr || '', 10);
  var defaultPollDelayMs = Number.isFinite(parsedPollDelayMs) && parsedPollDelayMs > 0
    ? parsedPollDelayMs
    : 4000;
  if (!pane) return;

  var ctx = {
    pane: pane,
    mediaLibraryConfig: {
      mediaKind: 'music',
      libraryEndpoint: '/music/endpoints/library',
      emptyLibraryText: 'Load the current folder to show cached songs.',
      emptyLibraryNoItemsText: 'No supported cached songs found in this folder yet.',
      loadingLibraryText: 'Loading cached song library...',
      libraryTitle: 'Song Library',
      playlistTitlePrefix: 'Active Playlist:',
      playlistSyncPath: resolvePlaylistSyncPath(
        'dropbox_browser_music_playlists.json',
        window.__dropboxBrowserInitialSearch || window.location.search,
        'music_playlist_sync_path'
      )
    },
    els: {
      playerShell: pane.querySelector('.music-player-shell'),
      loadButton: document.getElementById('music-library-load'),
      librarySortButtons: pane.querySelectorAll('[data-library-sort-key]'),
      statusEl: document.getElementById('music-player-status-text'),
      statusBarEl: document.getElementById('music-player-status'),
      treeEl: document.getElementById('music-library-tree'),
      libraryPane: document.getElementById('music-library-pane'),
      libraryPlaylistResizer: document.getElementById('music-resizer-library-playlist'),
      playlistListEl: document.getElementById('music-playlist-list'),
      playlistTableEl: document.getElementById('music-playlist-table'),
      playlistPane: document.getElementById('music-playlist-pane'),
      playlistPlaybackResizer: document.getElementById('music-resizer-playlist-playback'),
      activePlaylistNameEl: document.getElementById('music-active-playlist-name'),
      recentButton: document.getElementById('music-playlist-recent'),
      playlistImportButton: document.getElementById('music-playlist-import'),
      playlistExportButton: document.getElementById('music-playlist-export'),
      playlistRenameButton: document.getElementById('music-playlist-rename'),
      playlistLoadButton: document.getElementById('music-playlist-load'),
      playlistSyncPullButton: document.getElementById('music-playlist-sync-pull'),
      playlistSyncPushButton: document.getElementById('music-playlist-sync-push'),
      playlistSyncDialog: document.getElementById('music-playlist-sync-dialog'),
      playlistSyncTitleEl: document.getElementById('music-playlist-sync-title'),
      playlistSyncNoticeEl: document.getElementById('music-playlist-sync-notice'),
      playlistSyncSummaryEl: document.getElementById('music-playlist-sync-summary'),
      playlistSyncCancelButton: document.getElementById('music-playlist-sync-cancel'),
      playlistSyncConfirmButton: document.getElementById('music-playlist-sync-confirm'),
      playlistSaveButton: document.getElementById('music-playlist-save'),
      playlistImportInput: document.getElementById('music-playlist-import-input'),
      playlistSaveToast: document.getElementById('music-playlist-save-toast'),
      playlistSaveToastText: document.getElementById('music-playlist-save-toast-text'),
      playlistSaveToastCloseButton: document.getElementById('music-playlist-save-toast-close'),
      playlistRenameDialog: document.getElementById('music-playlist-rename-dialog'),
      playlistRenameTitleEl: document.getElementById('music-playlist-rename-title'),
      playlistRenameInput: document.getElementById('music-playlist-rename-input'),
      playlistRenameCancelButton: document.getElementById('music-playlist-rename-cancel'),
      playlistRenameConfirmButton: document.getElementById('music-playlist-rename-confirm'),
      playlistOverwriteDialog: document.getElementById('music-playlist-overwrite-dialog'),
      playlistOverwriteMessageEl: document.getElementById('music-playlist-overwrite-message'),
      playlistOverwriteCancelButton: document.getElementById('music-playlist-overwrite-cancel'),
      playlistOverwriteConfirmButton: document.getElementById('music-playlist-overwrite-confirm'),
      playlistLoadDialog: document.getElementById('music-playlist-load-dialog'),
      playlistLoadTitleEl: document.getElementById('music-playlist-load-title'),
      playlistLoadFilterInput: document.getElementById('music-playlist-load-filter-input'),
      playlistLoadListEl: document.getElementById('music-playlist-load-list'),
      playlistLoadNewButton: document.getElementById('music-playlist-load-new'),
      playlistLoadCancelButton: document.getElementById('music-playlist-load-cancel'),
      playlistLoadConfirmButton: document.getElementById('music-playlist-load-confirm'),
      playlistLoadSortButtons: pane.querySelectorAll('[data-playlist-sort-key]'),
      playlistLoadMenu: document.getElementById('music-playlist-load-context-menu'),
      recentDialog: document.getElementById('music-playlist-recent-dialog'),
      recentTitleEl: document.getElementById('music-playlist-recent-title'),
      recentListEl: document.getElementById('music-playlist-recent-list'),
      recentCancelButton: document.getElementById('music-playlist-recent-cancel'),
      recentConfirmButton: document.getElementById('music-playlist-recent-confirm'),
      recentSortButtons: pane.querySelectorAll('[data-recent-sort-key]'),
      libraryMenu: document.getElementById('music-library-context-menu'),
      playlistMenu: document.getElementById('music-playlist-context-menu'),
      playbackPane: document.getElementById('music-playback-pane'),
      audio: document.getElementById('music-audio'),
      currentFilenameEl: document.getElementById('music-current-filename'),
      songTitleEl: document.getElementById('music-song-title'),
      songArtistEl: document.getElementById('music-song-artist'),
      coverArtEl: document.getElementById('music-cover-art'),
      artPlaceholderEl: document.getElementById('music-art-placeholder'),
      progressSlider: document.getElementById('music-progress-slider'),
      elapsedTimeEl: document.getElementById('music-elapsed-time'),
      totalTimeEl: document.getElementById('music-total-time'),
      volumeSlider: document.getElementById('music-volume-slider'),
      playButton: document.getElementById('music-play'),
      pauseButton: document.getElementById('music-pause'),
      nextButton: document.getElementById('music-next'),
      prevButton: document.getElementById('music-prev'),
      shuffleButton: document.getElementById('music-shuffle-toggle'),
      loopButton: document.getElementById('music-loop-toggle'),
      controls: pane.querySelector('.music-player-controls'),
      waveformDetails: document.getElementById('music-waveform-panel'),
      waveformCanvas: document.getElementById('music-waveform-canvas'),
      waveformReloadButton: document.getElementById('music-waveform-reload'),
      waveformStatusEl: document.getElementById('music-waveform-status'),
      waveformLiveStatusEl: document.getElementById('music-waveform-live-status')
    },
    state: {
      currentFolder: document.body.dataset.currentFolderPath || '',
      loadButtonDefaultText: '',
      defaultPollDelayMs: defaultPollDelayMs,
      pollTimer: null,
      loadTimer: null,
      libraryPollingActive: false,
      lastLibraryPollResponseAt: 0,
      libraryPollSequence: 0,
      libraryRequested: false,
      loading: false,
      libraryRoot: '',
      librarySnapshot: null,
      expandedIds: Object.create(null),
      selectedIds: Object.create(null),
      visibleNodeIds: [],
      selectionAnchor: null,
      librarySortKey: 'name',
      librarySortDirection: 'asc',
      librarySortSettingKey: 'music-library-sort',
      contextNodeId: null,
      playlistStore: null,
      activePlaylist: null,
      persistedPlaylists: [],
      playlist: [],
      playlistRemotePaths: Object.create(null),
      selectedPlaylistRemotePaths: Object.create(null),
      playlistSelectionAnchor: null,
      playlistContextRemotePath: null,
      activePlaylistSavedName: null,
      activePlaylistSavedSignature: '',
      activePlaylistDirty: false,
      playlistRenameMode: 'rename',
      playlistLoadSortKey: 'last_modified',
      playlistLoadSortDirection: 'desc',
      playlistLoadSortSettingKey: 'music-playlist-load-sort',
      playlistLoadFilterText: '',
      playlistLoadFilterSettingKey: 'music-playlist-load-filter',
      selectedPersistedPlaylistName: null,
      playlistLoadContextName: null,
      recentSortKey: 'played_at',
      recentSortDirection: 'desc',
      recentSortSettingKey: 'music-recent-sort',
      selectedRecentId: null,
      pendingPlaylistConfirmAction: null,
      playlistSaveToastTimer: null,
      currentPlaylistIndex: -1,
      musicPaneWidthSettingKey: 'music-pane-widths',
      narrowMusicPaneWidthSettingKey: 'music-narrow-pane-widths',
      narrowMusicPaneHeightSettingKey: 'music-narrow-pane-heights',
      playlistColumnWidthSettingKey: 'music-playlist-column-widths',
      defaultPlaylistColumnWidths: {index: 52, filename: 220, path: 340, reorder: 56},
      musicPaneResizerWidth: 8,
      defaultMusicPanePercents: [35, 38.333333, 26.666667],
      // 1px minimums: the dividers can fully expand or (almost) hide a pane.
      minMusicPaneWidthsPx: [1, 1, 1],
      currentMusicPanePercents: [35, 38.333333, 26.666667],
      defaultNarrowMusicPaneWidthPercents: [50, 50],
      defaultNarrowMusicPaneHeightPercents: [50, 50],
      minNarrowMusicPaneWidthsPx: [1, 1],
      minNarrowMusicPaneHeightsPx: [1, 1],
      currentNarrowMusicPaneWidthPercents: [50, 50],
      currentNarrowMusicPaneHeightPercents: [50, 50],
      shuffleEnabled: false,
      loopPlaylist: false,
      shuffleBag: [],
      shuffleSequence: [],
      shuffleCursor: -1,
      scrubberDragging: false,
      defaultVolume: 1,
      metadataRequestId: 0,
      metadataLoadedRemotePath: null,
      metadataChunkSize: 262144,
      currentArtObjectUrl: null,
      metadataTitleLoading: 'Loading title...',
      metadataArtistLoading: 'Loading artist...',
      metadataTitleUnknown: 'Title unavailable',
      metadataArtistUnknown: 'Artist unavailable',
      marqueeRefreshToken: 0,
      defaultShuffleEnabled: false,
      defaultLoopPlaylist: false,
      playbackLoadRetryLimit: 3,
      playbackLoadRetryDelayMs: 750,
      playbackLoadRetryCount: 0,
      playbackRetryTimer: null,
      playbackRetryRemotePath: null,
      playbackUiThrottleMs: 1000,
      playbackUiPaintTimer: null,
      playbackUiLastPaintMs: 0,
      playbackDurationDirty: false,
      playbackCurrentTimeDirty: false,
      libraryRenderDirty: false,
      pendingLibraryStatusText: null,
      playlistRenderDirty: false,
      playlistSelectionDirty: false,
      pendingPlaylistFocusRemotePath: null,
      waveformCacheEntryLimit: Number.parseInt(pane.dataset.musicWaveformCacheEntryLimit || '20', 10),
      waveformMaxResolution: Number.parseInt(pane.dataset.musicWaveformMaxResolution || '256', 10)
    },
    playlistApi: null,
    playbackApi: null,
    libraryApi: null,
    layoutApi: null,
    recentApi: new RecentStore({mediaKind: 'music', storage: Settings}),
    setStatus: function (text) {
      if (!ctx.els.statusEl) return;
      ctx.els.statusEl.textContent = text;
    },
    setPlayerStatusBarVisible: function (visible) {
      if (!ctx.els.statusBarEl) return;
      ctx.els.statusBarEl.hidden = !visible;
      ctx.els.statusBarEl.classList.toggle('hidden', !visible);
      ctx.els.statusBarEl.classList.toggle('is-visible', visible);
    },
    setLibraryStatus: function (text) {
      ctx.state.pendingLibraryStatusText = text;
      if (!ctx.layoutApi || !ctx.layoutApi.playbackUiMayPaint()) return;
      ctx.setStatus(ctx.state.pendingLibraryStatusText);
      ctx.state.pendingLibraryStatusText = null;
    },
    syncPlaylistState: function () {
      ctx.state.activePlaylist = ctx.state.playlistStore.activePlaylist;
      ctx.state.persistedPlaylists = ctx.state.playlistStore.persistedPlaylists;
      ctx.state.playlist = ctx.state.activePlaylist.songs;
      ctx.state.playlistRemotePaths = ctx.state.activePlaylist.absolutePathSet;
    }
  };

  ctx.state.playlistStore = new PlaylistStore({storage: Settings});
  ctx.syncPlaylistState();
  ctx.state.loadButtonDefaultText = ctx.els.loadButton.textContent || 'Load Current Folder';
  ctx.state.libraryRoot = ctx.state.currentFolder;
  pane.setAttribute('data-player-ready', 'library');
  if (ctx.els.controls) ctx.els.controls.setAttribute('data-controls-ready', 'markup');

  initLayout(ctx);
  initPlaylist(ctx);
  initPlayback(ctx);
  ctx.waveformApi = initWaveformController(ctx);
  initLibrary(ctx);

  document.addEventListener('click', function (ev) {
    if (!contextMenuEventShouldDismiss(ev)) return;
    ctx.libraryApi.hideLibraryContextMenu();
    ctx.playlistApi.hidePlaylistContextMenu();
    ctx.playlistApi.hidePlaylistLoadContextMenu();
  });
  window.addEventListener('blur', function () {
    ctx.libraryApi.hideLibraryContextMenu();
    ctx.playlistApi.hidePlaylistContextMenu();
    ctx.playlistApi.hidePlaylistLoadContextMenu();
  });

  function syncPlayerStatusBarForPaneMode(mode) {
    var musicPlayerActive = mode === 'music-player';
    ctx.setPlayerStatusBarVisible(musicPlayerActive);
    if (musicPlayerActive && ctx.state.pendingLibraryStatusText !== null) {
      ctx.setStatus(ctx.state.pendingLibraryStatusText);
      ctx.state.pendingLibraryStatusText = null;
    }
  }

  window.addEventListener('bottom-pane-mode-changed', function (ev) {
    if (!ev.detail) return;
    syncPlayerStatusBarForPaneMode(ev.detail.mode);
    if (ev.detail.mode === 'music-player') {
      ctx.layoutApi.restoreMusicPanePercents();
      ctx.layoutApi.refreshPlaylistColumnWidths(false);
      ctx.layoutApi.flushDeferredMusicPaneUpdates();
      ctx.layoutApi.resumeLibraryUpdates();
      ctx.playbackApi.repaintPlaybackDisplay();
      if (ctx.waveformApi) ctx.waveformApi.activate();
    }
    else {
      ctx.libraryApi.stopPolling();
      ctx.layoutApi.clearPlaybackUiPaintTimer();
      if (ctx.waveformApi) ctx.waveformApi.deactivate();
    }
    ctx.playbackApi.metadata.scheduleNowPlayingMarqueeRefresh();
  });

  syncPlayerStatusBarForPaneMode(Settings.get('bottom-pane-mode', 'server-log'));

  // Cover art and an expanded waveform keep loading while the window is
  // blurred or the tab is hidden. Library polling still pauses.
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) {
      ctx.layoutApi.flushDeferredMusicPaneUpdates();
      ctx.layoutApi.resumeLibraryUpdates();
      ctx.playbackApi.repaintPlaybackDisplay();
    }
    else {
      ctx.libraryApi.stopPolling();
      ctx.layoutApi.clearPlaybackUiPaintTimer();
    }
  });
  window.addEventListener('focus', function () {
    ctx.layoutApi.flushDeferredMusicPaneUpdates();
    ctx.playbackApi.repaintPlaybackDisplay();
  });
  window.addEventListener('resize', function () {
    ctx.layoutApi.restoreMusicPanePercents();
    ctx.playbackApi.metadata.scheduleNowPlayingMarqueeRefresh();
  });
  window.addEventListener('beforeunload', function () {
    ctx.layoutApi.clearPlaybackUiPaintTimer();
    ctx.libraryApi.stopPolling();
    if (ctx.waveformApi) ctx.waveformApi.destroy();
  });

  window.addEventListener('browse-folder-changed', function (ev) {
    var detail = ev && ev.detail ? ev.detail : {};
    var nextPath = typeof detail.path === 'string' ? detail.path : '';
    if (nextPath === ctx.state.currentFolder) return;
    ctx.state.currentFolder = nextPath;
    ctx.libraryApi.resetLibraryForCurrentFolder();
  });

  window.addEventListener('browse-backend-changed', function () {
    ctx.libraryApi.resetLibraryForCurrentFolder();
  });

  if (ctx.els.coverArtEl) {
    ctx.els.coverArtEl.addEventListener('click', function () {
      if (!ctx.state.currentArtObjectUrl) return;
      window.open(ctx.state.currentArtObjectUrl, '_blank', 'noopener');
    });
  }

  ctx.libraryApi.resetLibraryForCurrentFolder();
  ctx.layoutApi.restoreMusicPanePercents();
  ctx.layoutApi.refreshPlaylistColumnWidths(false);
  ctx.playbackApi.resetProgressDisplay();
  ctx.playbackApi.metadata.showUnknownMetadata();
  ctx.playbackApi.restoreVolume();
  ctx.playbackApi.restoreShuffleEnabled();
  ctx.playbackApi.restoreLoopPlaylist();
  ctx.playbackApi.setPlayPauseVisualState(false);
  ctx.playbackApi.updateModeButtons();
  ctx.playlistApi.renderPlaylist();
  ctx.playbackApi.metadata.scheduleNowPlayingMarqueeRefresh();
  if (typeof window.markBottomPanelMediaLayoutReady === 'function') {
    window.markBottomPanelMediaLayoutReady('music');
  }
}());
