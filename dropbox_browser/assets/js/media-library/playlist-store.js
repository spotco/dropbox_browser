export var DEFAULT_PLAYLIST_NAME = 'New Playlist';
export var PLAYLIST_STORAGE_KEY = 'music-playlists';
export var PLAYLIST_EXPORT_VERSION = 2;
export var SUPPORTED_PLAYLIST_EXPORT_VERSIONS = [1, 2];
var DEFAULT_KNOWN_REMOTES = ['dropbox'];
var _cachedBackendsJsonRaw = null;
var _cachedBackendsJsonParsed = null;

export function parseCachedBackendsJson(rawJson) {
  if (!rawJson) return null;
  var text = String(rawJson);
  if (text === _cachedBackendsJsonRaw) return _cachedBackendsJsonParsed;
  _cachedBackendsJsonRaw = text;
  try {
    _cachedBackendsJsonParsed = JSON.parse(text);
  } catch (_err) {
    _cachedBackendsJsonParsed = null;
  }
  return _cachedBackendsJsonParsed;
}

function normalizeM3uLine(line) {
  return String(line || '').replace(/[\r\n]/g, '');
}

function knownRemoteSet(options) {
  var names = options && options.knownRemotes ? options.knownRemotes : DEFAULT_KNOWN_REMOTES;
  var set = Object.create(null);
  (names || []).forEach(function (name) {
    var text = String(name || '').replace(/\/+$/, '').replace(/:$/, '');
    if (text && text.indexOf(':') < 0 && text.indexOf('/') < 0 && text.indexOf('\\') < 0) set[text] = true;
  });
  if (typeof document !== 'undefined' && document && document.body && document.body.dataset) {
    ['activeBackend', 'defaultBackend', 'localBackend', 'playlistSyncBackend'].forEach(function (key) {
      var id = String(document.body.dataset[key] || '').trim();
      if (id && id.indexOf(':') < 0 && id.indexOf('/') < 0 && id.indexOf('\\') < 0) set[id] = true;
    });
    if (document.body.dataset.backendsJson) {
      var parsedBackends = parseCachedBackendsJson(document.body.dataset.backendsJson);
      var list = parsedBackends && Array.isArray(parsedBackends.backends) ? parsedBackends.backends : [];
      list.forEach(function (item) {
        var id = String(item && item.id || '').trim();
        if (id && id.indexOf(':') < 0 && id.indexOf('/') < 0 && id.indexOf('\\') < 0) set[id] = true;
      });
      if (parsedBackends && parsedBackends.playlist_sync_backend) {
        var psb = String(parsedBackends.playlist_sync_backend).trim();
        if (psb && psb.indexOf(':') < 0 && psb.indexOf('/') < 0 && psb.indexOf('\\') < 0) set[psb] = true;
      }
    }
  }
  return set;
}

export function canonicalSegmentToLogical(segment) {
  var encoded = String(segment || '');
  var out = '';
  var index;
  for (index = 0; index < encoded.length; index += 1) {
    if (encoded.charAt(index) === '%' && index + 2 < encoded.length) {
      var token = encoded.slice(index + 1, index + 3);
      if (token === '25') { out += '%'; index += 2; continue; }
      if (token === '2F') { out += '/'; index += 2; continue; }
      if (token === '5C') { out += '\\'; index += 2; continue; }
    }
    out += encoded.charAt(index);
  }
  return out;
}

export function logicalBasename(canonicalPath) {
  var encoded = String(canonicalPath || '');
  var slash = encoded.lastIndexOf('/');
  return canonicalSegmentToLogical(slash >= 0 ? encoded.slice(slash + 1) : encoded);
}

function encodeCanonicalSegment(segment) {
  return String(segment).replace(/%/g, '%25').replace(/\//g, '%2F').replace(/\\/g, '%5C');
}

export function canonicalFromLegacyReference(value, options) {
  var text = String(value || '').replace(/^[\r\n]+|[\r\n]+$/g, '').replace(/\\/g, '/');
  var pathInfo = splitPlaylistRemotePath(text, options);
  if (!pathInfo.stream_path) return '';
  return pathInfo.stream_path.split('/').map(encodeCanonicalSegment).join('/');
}

function epochSecondsFromMs(ms) {
  var numeric = Number(ms);
  if (!Number.isFinite(numeric) || numeric <= 0) return 0;
  return Math.floor(numeric / 1000);
}

function normalizePlaylistPath(value) {
  return String(value == null ? '' : value).replace(/\\/g, '/');
}

function splitPlaylistRemotePath(remotePath, options) {
  var normalized = normalizePlaylistPath(remotePath);
  var colonIndex = normalized.indexOf(':');
  var stripped = normalized.replace(/^\/+/, '');
  if (colonIndex <= 0) {
    return {
      remote_path: stripped,
      stream_path: stripped
    };
  }
  var prefix = normalized.slice(0, colonIndex);
  if (!knownRemoteSet(options)[prefix]) {
    return {
      remote_path: stripped,
      stream_path: stripped
    };
  }
  var suffix = normalized.slice(colonIndex + 1).replace(/^\/+/, '');
  return {
    remote_path: prefix + ':' + suffix,
    stream_path: suffix
  };
}

function cloneSong(song, options) {
  if (!song || !song.remote_path) return null;
  var pathInfo = splitPlaylistRemotePath(song.remote_path, options);
  var hasCanonicalFields = (typeof song.stream_path === 'string' && song.stream_path !== '')
    || (typeof song.rel_path === 'string' && song.rel_path !== '');
  var streamPath;
  var relPath;
  if (hasCanonicalFields) {
    streamPath = (typeof song.stream_path === 'string' && song.stream_path !== ''
      ? String(song.stream_path)
      : String(song.rel_path)).replace(/^\/+/, '');
    relPath = (typeof song.rel_path === 'string' && song.rel_path !== ''
      ? String(song.rel_path)
      : streamPath).replace(/^\/+/, '');
  }
  else {
    streamPath = canonicalFromLegacyReference(song.remote_path, options);
    relPath = streamPath;
  }
  var logicalName = logicalBasename(streamPath || pathInfo.stream_path || pathInfo.remote_path);
  var copiedSong = {
    display_name: song.display_name || song.filename || logicalName,
    extension: song.extension || '',
    filename: song.filename || song.display_name || logicalName,
    rel_path: relPath,
    remote_path: pathInfo.remote_path,
    stream_path: streamPath
  };
  // Keep the source identity attached to live library/playlist entries. Saved
  // playlist JSON intentionally remains path-only for backwards compatibility.
  if (song.size !== undefined) copiedSong.size = song.size;
  if (song.mtime !== undefined) copiedSong.mtime = song.mtime;
  return copiedSong;
}

export function playlistAbsolutePathKey(song) {
  var copiedSong = cloneSong(song);
  if (!copiedSong) return '';
  var path = normalizePlaylistPath(copiedSong.stream_path || copiedSong.rel_path || '');
  return path ? path.toLowerCase() : '';
}

function basename(remotePath) {
  var value = String(remotePath || '');
  if (!value) return '';
  value = value.replace(/\\/g, '/');
  var segments = value.split('/');
  return segments[segments.length - 1] || '';
}

export function playlistNameFromFilename(filename) {
  var baseName = basename(filename);
  if (!baseName) return DEFAULT_PLAYLIST_NAME;
  return normalizePlaylistName(baseName.replace(/\.(m3u8|json)$/i, ''));
}

export function parseM3uPlaylistText(text) {
  return String(text || '')
    .split(/\r?\n/)
    .map(normalizeM3uLine)
    .map(function (line) { return line.trim(); })
    .filter(function (line) {
      return !!line && line.charAt(0) !== '#';
    });
}

function defaultSongFromRemotePath(remotePath, options) {
  var pathInfo = splitPlaylistRemotePath(remotePath, options);
  var streamPath = canonicalFromLegacyReference(remotePath, options);
  var filename = logicalBasename(streamPath || pathInfo.stream_path || pathInfo.remote_path);
  return {
    display_name: filename,
    extension: '',
    filename: filename,
    rel_path: streamPath,
    remote_path: pathInfo.remote_path,
    stream_path: streamPath
  };
}

function songFromCanonicalReference(remotePath, options) {
  var pathInfo = splitPlaylistRemotePath(remotePath, options);
  var streamPath = pathInfo.stream_path;
  var filename = logicalBasename(streamPath || pathInfo.remote_path);
  return {
    display_name: filename,
    extension: '',
    filename: filename,
    rel_path: streamPath,
    remote_path: pathInfo.remote_path,
    stream_path: streamPath
  };
}

function normalizePlaylistName(name) {
  var value = String(name || '').trim();
  return value || DEFAULT_PLAYLIST_NAME;
}

function comparePlaylistValues(left, right) {
  if (left < right) return -1;
  if (left > right) return 1;
  return 0;
}

export class PlaylistModel {
  constructor(options) {
    var settings = options || {};
    this.name = normalizePlaylistName(settings.name);
    this.last_modified = Number(settings.last_modified || 0);
    this.knownRemotes = settings.knownRemotes || DEFAULT_KNOWN_REMOTES;
    this.songs = [];
    this.absolutePathSet = Object.create(null);
    this.replaceSongs(settings.songs || []);
  }

  rename(name) {
    this.name = normalizePlaylistName(name);
    return this.name;
  }

  touch(clockValueMs) {
    this.last_modified = epochSecondsFromMs(clockValueMs);
    return this.last_modified;
  }

  hasAbsolutePath(song) {
    var pathKey = playlistAbsolutePathKey(song);
    return !!(pathKey && this.absolutePathSet[pathKey]);
  }

  addSongs(songs) {
    var added = 0;
    (songs || []).forEach(function (song) {
      var copiedSong = cloneSong(song, {knownRemotes: this.knownRemotes});
      var pathKey = playlistAbsolutePathKey(copiedSong);
      if (!copiedSong || !pathKey || this.absolutePathSet[pathKey]) return;
      this.absolutePathSet[pathKey] = true;
      this.songs.push(copiedSong);
      added += 1;
    }, this);
    return added;
  }

  removeSongsByRemotePaths(selectedRemotePaths) {
    var nextSongs = [];
    var removed = 0;
    this.songs.forEach(function (song) {
      if (!song || !song.remote_path) return;
      if (selectedRemotePaths && selectedRemotePaths[song.remote_path]) {
        removed += 1;
        return;
      }
      nextSongs.push(song);
    });
    this.replaceSongs(nextSongs);
    return removed;
  }

  replaceSongs(songs) {
    this.songs = [];
    this.absolutePathSet = Object.create(null);
    this.addSongs(songs || []);
    return this.songs;
  }

  clone() {
    return new PlaylistModel({
      name: this.name,
      last_modified: this.last_modified,
      knownRemotes: this.knownRemotes,
      songs: this.songs
    });
  }

  toJSON() {
    return {
      name: this.name,
      last_modified: this.last_modified,
      songs: this.songs.map(function (song) {
        return song.stream_path || song.rel_path || song.remote_path;
      })
    };
  }

  static fromJSON(data, options) {
    var settings = options || {};
    var songFactory = typeof settings.songFactory === 'function'
      ? settings.songFactory
      : defaultSongFromRemotePath;
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      throw new Error('Playlist import must be an object.');
    }
    if (!Array.isArray(data.songs)) {
      throw new Error('Playlist songs must be an array.');
    }
    var schemaVersion = Number(data.path_schema || data.version || 1);
    var legacyImport = schemaVersion !== 2 && data.canonical !== true;
    return new PlaylistModel({
      name: data.name,
      last_modified: Number(data.last_modified || 0),
      songs: data.songs.map(function (remotePath) {
        if (typeof remotePath !== 'string' || !String(remotePath).trim()) {
          throw new Error('Playlist songs must contain Dropbox absolute paths.');
        }
        if (!legacyImport) return songFromCanonicalReference(remotePath, settings);
        return songFactory(remotePath, settings);
      })
    });
  }
}

export class PlaylistStore {
  constructor(options) {
    var settings = options || {};
    this.storage = settings.storage || null;
    this.storageKey = settings.storageKey || PLAYLIST_STORAGE_KEY;
    this.clock = typeof settings.clock === 'function' ? settings.clock : function () { return Date.now(); };
    this.songFactory = typeof settings.songFactory === 'function'
      ? settings.songFactory
      : defaultSongFromRemotePath;
    this.persistedPlaylists = [];
    this.activePlaylist = new PlaylistModel({name: DEFAULT_PLAYLIST_NAME});
    this.loadPersistedPlaylists();
  }

  createPlaylist(options) {
    return new PlaylistModel(options);
  }

  createPlaylistFromSerialized(data, bundle) {
    var payload = data;
    if (payload && typeof payload === 'object' && !Array.isArray(payload) && bundle && typeof bundle === 'object') {
      var hasExplicitSchema = payload.path_schema != null || payload.version != null || payload.canonical === true;
      if (!hasExplicitSchema && (bundle.path_schema != null || bundle.version != null)) {
        payload = Object.assign({}, payload);
        if (bundle.path_schema != null) payload.path_schema = bundle.path_schema;
        if (bundle.version != null && payload.path_schema == null) payload.version = bundle.version;
      }
    }
    return PlaylistModel.fromJSON(payload, {
      songFactory: this.songFactory
    });
  }

  replaceActivePlaylist(playlist) {
    this.activePlaylist = playlist instanceof PlaylistModel ? playlist : this.createPlaylist(playlist);
    return this.activePlaylist;
  }

  renameActivePlaylist(name) {
    return this.activePlaylist.rename(name);
  }

  listPersistedPlaylists(sortKey, sortDirection) {
    var key = sortKey === 'last_modified' ? 'last_modified' : 'name';
    var direction = sortDirection === 'desc' ? -1 : 1;
    return this.persistedPlaylists.slice().sort(function (left, right) {
      var leftValue;
      var rightValue;
      var comparison;
      if (key === 'last_modified') {
        leftValue = Number(left.last_modified || 0);
        rightValue = Number(right.last_modified || 0);
        comparison = comparePlaylistValues(leftValue, rightValue);
        if (comparison !== 0) return comparison * direction;
        return comparePlaylistValues(String(left.name || '').toLowerCase(), String(right.name || '').toLowerCase());
      }
      leftValue = String(left.name || '').toLowerCase();
      rightValue = String(right.name || '').toLowerCase();
      comparison = comparePlaylistValues(leftValue, rightValue);
      if (comparison !== 0) return comparison * direction;
      return comparePlaylistValues(Number(left.last_modified || 0), Number(right.last_modified || 0));
    });
  }

  findPersistedPlaylistByName(name) {
    var normalizedName = normalizePlaylistName(name);
    for (var i = 0; i < this.persistedPlaylists.length; i += 1) {
      if (this.persistedPlaylists[i].name === normalizedName) return this.persistedPlaylists[i];
    }
    return null;
  }

  deletePersistedPlaylistByName(name) {
    var normalizedName = normalizePlaylistName(name);
    for (var i = 0; i < this.persistedPlaylists.length; i += 1) {
      if (this.persistedPlaylists[i].name !== normalizedName) continue;
      return this.persistedPlaylists.splice(i, 1)[0] || null;
    }
    return null;
  }

  upsertPersistedPlaylist(playlist, options) {
    var settings = options || {};
    var nextPlaylist = playlist instanceof PlaylistModel ? playlist.clone() : this.createPlaylist(playlist);
    var replaceName = typeof settings.replaceName === 'string' && settings.replaceName.trim()
      ? normalizePlaylistName(settings.replaceName)
      : '';
    var existing = this.findPersistedPlaylistByName(nextPlaylist.name);
    if (settings.touch !== false) nextPlaylist.touch(this.clock());
    if (replaceName && replaceName !== nextPlaylist.name) {
      this.deletePersistedPlaylistByName(replaceName);
      existing = this.findPersistedPlaylistByName(nextPlaylist.name);
    }
    if (existing) {
      existing.last_modified = nextPlaylist.last_modified;
      existing.replaceSongs(nextPlaylist.songs);
    }
    else {
      this.persistedPlaylists.push(nextPlaylist);
    }
    return this.findPersistedPlaylistByName(nextPlaylist.name);
  }

  saveActivePlaylist(options) {
    var settings = options || {};
    var name = settings.name;
    if (typeof name === 'string' && name.trim()) this.activePlaylist.rename(name);
    return this.upsertPersistedPlaylist(this.activePlaylist, settings);
  }

  exportPersistedPlaylists() {
    return {
      exported_at: epochSecondsFromMs(this.clock()),
      path_schema: 2,
      playlists: this.persistedPlaylists.map(function (playlist) {
        return playlist.toJSON();
      }),
      version: PLAYLIST_EXPORT_VERSION
    };
  }

  importPersistedPlaylists(data) {
    var payload = typeof data === 'string' ? JSON.parse(data) : data;
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
      throw new Error('Playlist import must be an object.');
    }
    if (!Array.isArray(payload.playlists)) {
      throw new Error('Playlist import must include a playlists array.');
    }
    this.persistedPlaylists = payload.playlists.map(function (playlistData) {
      return this.createPlaylistFromSerialized(playlistData, payload);
    }, this);
    return this.persistedPlaylists;
  }

  mergePersistedPlaylists(data) {
    var payload = typeof data === 'string' ? JSON.parse(data) : data;
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
      throw new Error('Playlist import must be an object.');
    }
    if (!Array.isArray(payload.playlists)) {
      throw new Error('Playlist import must include a playlists array.');
    }
    payload.playlists.forEach(function (playlistData) {
      this.upsertPersistedPlaylist(this.createPlaylistFromSerialized(playlistData, payload), {touch: false});
    }, this);
    return this.persistedPlaylists;
  }

  loadPersistedPlaylists() {
    var storedValue;
    if (!this.storage || typeof this.storage.get !== 'function') return this.persistedPlaylists;
    storedValue = this.storage.get(this.storageKey, null);
    if (!storedValue || typeof storedValue !== 'object' || Array.isArray(storedValue)) return this.persistedPlaylists;
    try {
      this.importPersistedPlaylists(storedValue);
    } catch (_err) {
      this.persistedPlaylists = [];
    }
    return this.persistedPlaylists;
  }

  persist() {
    if (!this.storage || typeof this.storage.set !== 'function') return;
    this.storage.set(this.storageKey, this.exportPersistedPlaylists());
  }
}
