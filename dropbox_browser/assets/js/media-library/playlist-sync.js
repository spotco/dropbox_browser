import {
  PLAYLIST_EXPORT_VERSION,
  SUPPORTED_PLAYLIST_EXPORT_VERSIONS,
  PlaylistStore,
  playlistAbsolutePathKey,
} from './playlist-store.js';

export var PULL_HEADING = 'Replace Local Saved Playlists from Dropbox';
export var PUSH_HEADING = 'Replace Dropbox Saved Playlists from Local';
export var PULL_NOTICE = 'This replaces the saved playlists in this browser. If this active playlist is linked to a saved playlist, it reloads from Dropbox and discards unsaved changes. Otherwise it resets to New Playlist.';
export var PUSH_NOTICE = 'This replaces the Dropbox playlist file with this browser\'s saved playlists. Unsaved edits to the active playlist are not included.';
export var NO_PLAYLIST_CHANGES = 'No playlist changes.';
export var REMOTE_MISSING_MESSAGE = 'Dropbox playlist file was not found.';
export var REMOTE_READ_ERROR_MESSAGE = 'Could not read the Dropbox playlist file.';
export var LOCAL_WRITE_ERROR_MESSAGE = 'Could not write the local playlist file.';
export var UPLOAD_UNVERIFIED_MESSAGE = 'Dropbox upload failed. The remote file was not verified.';

export function resolvePlaylistSyncBackend(doc) {
  var targetDoc = doc || (typeof document !== 'undefined' ? document : null);
  var dataset = targetDoc && targetDoc.body && targetDoc.body.dataset ? targetDoc.body.dataset : {};
  var parsed = null;
  if (dataset.backendsJson) {
    try {
      parsed = JSON.parse(dataset.backendsJson);
    } catch (_err) {
      parsed = null;
    }
  }
  var backends = parsed && Array.isArray(parsed.backends) ? parsed.backends : [];
  var configuredId = String(
    (parsed && parsed.playlist_sync_backend)
    || dataset.playlistSyncBackend
    || (parsed && parsed.default_backend)
    || dataset.defaultBackend
    || 'dropbox'
  ).trim() || 'dropbox';
  var localId = String((parsed && parsed.local_backend) || dataset.localBackend || '').trim();
  var matched = null;
  var localMatch = null;
  backends.forEach(function (item) {
    if (!item || !item.id) return;
    if (item.id === configuredId) matched = item;
    if (localId && item.id === localId) localMatch = item;
    else if (!localId && item.is_local) {
      localId = String(item.id);
      localMatch = item;
    }
  });
  var label = matched
    ? String(matched.label || matched.display_name || matched.id)
    : (configuredId === 'dropbox' ? 'Dropbox' : (configuredId === 'local' ? 'Local' : configuredId));
  var localLabel = localMatch
    ? String(localMatch.label || localMatch.display_name || localMatch.id)
    : 'Local';
  var isLocal = matched ? !!matched.is_local : (configuredId === 'local' || (!!localId && configuredId === localId));
  var hasRegistry = backends.length > 0;
  return {
    id: configuredId,
    label: label,
    isLocal: isLocal,
    localId: localId,
    localLabel: localLabel,
    hasRegistry: hasRegistry,
  };
}

export function pullHeadingForBackend(label, options) {
  var opts = options || {};
  var name = String(label || 'Dropbox');
  if (opts.localFallback) {
    return 'Replace Local Saved Playlists from ' + String(opts.localLabel || 'Local') + ' (Fallback)';
  }
  return 'Replace Local Saved Playlists from ' + name;
}

export function pushHeadingForBackend(label, options) {
  var opts = options || {};
  var name = String(label || 'Dropbox');
  if (opts.localOnly) {
    return 'Save Local Playlist Copy Only (' + name + ' Unavailable)';
  }
  return 'Replace ' + name + ' Saved Playlists from Local';
}

export function pullNoticeForBackend(label, options) {
  var opts = options || {};
  var name = String(label || 'Dropbox');
  var base;
  if (opts.localFallback) {
    var reason = opts.remoteReason === 'missing'
      ? name + ' playlist file was not found'
      : name + ' is unavailable';
    base = reason + '. This replaces the saved playlists in this browser from the validated ' + String(opts.localLabel || 'Local') + ' copy. If this active playlist is linked to a saved playlist, it reloads from that copy and discards unsaved changes. Otherwise it resets to New Playlist.';
  } else {
    base = 'This replaces the saved playlists in this browser. If this active playlist is linked to a saved playlist, it reloads from ' + name + ' and discards unsaved changes. Otherwise it resets to New Playlist.';
  }
  if (opts.hasUnsyncedLocal) {
    base += ' Warning: This browser has unsynced local playlist edits that will be overwritten.';
  }
  return base;
}

export function pushNoticeForBackend(label, options) {
  var opts = options || {};
  var name = String(label || 'Dropbox');
  if (opts.localOnly) {
    return 'Could not read ' + name + '. Remote state is unknown and will not be overwritten. Confirming saves these playlists to the local file only and keeps status as unsynced.';
  }
  var base = 'This replaces the ' + name + ' playlist file with this browser\'s saved playlists. Unsaved edits to the active playlist are not included.';
  if (opts.conflictDrift) {
    base += ' Warning: ' + name + ' changed since your last sync; pushing will overwrite remote changes.';
  }
  return base;
}

export function remoteMissingMessageForBackend(label) {
  var name = String(label || 'Dropbox');
  return name + ' playlist file was not found.';
}

export function remoteReadErrorMessageForBackend(label) {
  var name = String(label || 'Dropbox');
  return 'Could not read the ' + name + ' playlist file.';
}

export function uploadUnverifiedMessageForBackend(label) {
  var name = String(label || 'Dropbox');
  return name + ' upload failed. Saved locally; the remote file was not verified.';
}

export function playlistSyncStateKey(mediaKind) {
  var kind = String(mediaKind || '').toLowerCase();
  return kind === 'video' || kind === 'videos'
    ? 'video-playlist-sync-state'
    : 'music-playlist-sync-state';
}

export function readPlaylistSyncState(storage, mediaKind) {
  var fallback = {
    unsyncedLocal: false,
    lastSyncedSignature: '',
    lastSyncedBackend: '',
    lastSyncedAt: 0,
    lastLocalSaveAt: 0,
  };
  if (!storage || typeof storage.get !== 'function') return fallback;
  try {
    var raw = storage.get(playlistSyncStateKey(mediaKind), null);
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return fallback;
    return {
      unsyncedLocal: !!raw.unsyncedLocal,
      lastSyncedSignature: typeof raw.lastSyncedSignature === 'string' ? raw.lastSyncedSignature : '',
      lastSyncedBackend: typeof raw.lastSyncedBackend === 'string' ? raw.lastSyncedBackend : '',
      lastSyncedAt: Number(raw.lastSyncedAt || 0) || 0,
      lastLocalSaveAt: Number(raw.lastLocalSaveAt || 0) || 0,
    };
  } catch (_err) {
    return fallback;
  }
}

export function writePlaylistSyncState(storage, mediaKind, nextState) {
  if (!storage || typeof storage.set !== 'function') return;
  try {
    storage.set(playlistSyncStateKey(mediaKind), {
      unsyncedLocal: !!(nextState && nextState.unsyncedLocal),
      lastSyncedSignature: String(nextState && nextState.lastSyncedSignature || ''),
      lastSyncedBackend: String(nextState && nextState.lastSyncedBackend || ''),
      lastSyncedAt: Number(nextState && nextState.lastSyncedAt || 0) || 0,
      lastLocalSaveAt: Number(nextState && nextState.lastLocalSaveAt || 0) || 0,
    });
  } catch (_err) {
    // Ignore storage write errors.
  }
}

export function collectionContentSignature(playlists) {
  var map = playlistNameMap(playlists);
  return JSON.stringify(
    sortedNames(Object.keys(map)).map(function (name) {
      return [name, itemKeys(map[name])];
    })
  );
}

export function resolvePlaylistSyncPath(configuredPath, search, queryName) {
  var params = new URLSearchParams(String(search || '').replace(/^\?/, ''));
  if (params.has(queryName)) return String(params.get(queryName) || '').trim();
  return String(configuredPath || '').trim();
}

export function stringifyPlaylistExport(data) {
  return JSON.stringify(data, null, 2);
}

export function assertSupportedPlaylistExportVersion(payload) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return;
  if (!Object.prototype.hasOwnProperty.call(payload, 'version')) return;
  if (SUPPORTED_PLAYLIST_EXPORT_VERSIONS.indexOf(payload.version) === -1) {
    throw new Error('Unsupported playlist export version.');
  }
}

export function duplicatePlaylistNameError(playlists) {
  var seen = Object.create(null);
  var index;
  var name;
  for (index = 0; index < (playlists || []).length; index += 1) {
    name = playlists[index] && playlists[index].name;
    if (!name) continue;
    if (seen[name]) return 'Playlist import has more than one playlist named "' + name + '".';
    seen[name] = true;
  }
  return '';
}

export function parsePlaylistExport(data, songFactory) {
  var payload = typeof data === 'string' ? JSON.parse(data) : data;
  var store;
  var duplicateError;
  assertSupportedPlaylistExportVersion(payload);
  store = new PlaylistStore({
    songFactory: songFactory,
    storage: null
  });
  store.importPersistedPlaylists(payload);
  duplicateError = duplicatePlaylistNameError(store.persistedPlaylists);
  if (duplicateError) throw new Error(duplicateError);
  return store;
}

export function pullActivePlaylistAction(savedName, playlists) {
  var name = typeof savedName === 'string' ? savedName.trim() : '';
  var index;
  if (!name) return 'reset';
  for (index = 0; index < (playlists || []).length; index += 1) {
    if (playlists[index] && playlists[index].name === name) return 'reload';
  }
  return 'reset';
}

function playlistNameMap(playlists) {
  var map = Object.create(null);
  (playlists || []).forEach(function (playlist) {
    if (!playlist || !playlist.name || map[playlist.name]) return;
    map[playlist.name] = playlist;
  });
  return map;
}

function itemKeys(playlist) {
  var keys = [];
  (playlist && playlist.songs || []).forEach(function (song) {
    var key = playlistAbsolutePathKey(song);
    if (key) keys.push(key);
  });
  return keys;
}

function keySet(keys) {
  var set = Object.create(null);
  keys.forEach(function (key) {
    set[key] = true;
  });
  return set;
}

function sharedOrderChanged(beforeKeys, afterKeys) {
  var beforeSet = keySet(beforeKeys);
  var afterSet = keySet(afterKeys);
  var beforeShared = beforeKeys.filter(function (key) { return afterSet[key]; });
  var afterShared = afterKeys.filter(function (key) { return beforeSet[key]; });
  var index;
  if (beforeShared.length !== afterShared.length) return false;
  for (index = 0; index < beforeShared.length; index += 1) {
    if (beforeShared[index] !== afterShared[index]) return true;
  }
  return false;
}

function itemCount(playlist) {
  return (playlist && playlist.songs && playlist.songs.length) || 0;
}

function sortedNames(names) {
  return names.slice().sort(function (left, right) {
    return left < right ? -1 : left > right ? 1 : 0;
  });
}

export function summarizePlaylistChanges(beforePlaylists, afterPlaylists) {
  var beforeMap = playlistNameMap(beforePlaylists);
  var afterMap = playlistNameMap(afterPlaylists);
  var lines = [];
  sortedNames(Object.keys(afterMap)).forEach(function (name) {
    if (!beforeMap[name]) lines.push('Added "' + name + '" (' + itemCount(afterMap[name]) + ' items)');
  });
  sortedNames(Object.keys(beforeMap)).forEach(function (name) {
    if (!afterMap[name]) lines.push('Removed "' + name + '" (' + itemCount(beforeMap[name]) + ' items)');
  });
  sortedNames(Object.keys(beforeMap)).forEach(function (name) {
    var beforeKeys;
    var afterKeys;
    var beforeSet;
    var afterSet;
    var added = 0;
    var removed = 0;
    var parts;
    if (!afterMap[name]) return;
    beforeKeys = itemKeys(beforeMap[name]);
    afterKeys = itemKeys(afterMap[name]);
    beforeSet = keySet(beforeKeys);
    afterSet = keySet(afterKeys);
    afterKeys.forEach(function (key) {
      if (!beforeSet[key]) added += 1;
    });
    beforeKeys.forEach(function (key) {
      if (!afterSet[key]) removed += 1;
    });
    if (added === 0 && removed === 0 && !sharedOrderChanged(beforeKeys, afterKeys)) return;
    parts = [];
    if (added !== 0 || removed !== 0) parts.push('added ' + added + ', removed ' + removed);
    if (sharedOrderChanged(beforeKeys, afterKeys)) parts.push('reordered');
    lines.push('Changed "' + name + '": ' + parts.join(', '));
  });
  if (!lines.length) lines.push(NO_PLAYLIST_CHANGES);
  return {
    hasChanges: lines[0] !== NO_PLAYLIST_CHANGES,
    text: lines.join('\n')
  };
}

export function syncConfirmationText(notice, summaryText) {
  return String(notice || '') + '\n\n' + String(summaryText || '');
}
