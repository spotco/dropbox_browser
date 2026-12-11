const CACHE_KEY_VERSION = 1;

function identityValue(value) {
  if (value === null || value === undefined) return '';
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '';
  return String(value);
}

export function waveformIdentityForSong(song) {
  var remotePath;
  var modified;
  var backendScope;
  if (!song || typeof song !== 'object') return null;
  remotePath = String(song.remote_path || song.stream_path || song.rel_path || '').trim();
  if (!remotePath) return null;
  modified = song.mtime;
  if (modified === undefined) modified = song.mod_time;
  if (modified === undefined) modified = song.modified_time;
  backendScope = String(
    song.pinned_backend_id
    || song.resolved_backend_id
    || song.backend_id
    || ''
  ).trim();
  var versionScope = String(song.pinned_version || song.source_version || '').trim();
  var contentIdentity = String(song.content_identity || song.contentIdentity || '').trim();
  var identity = {
    path: remotePath,
    size: identityValue(song.size),
    modified: identityValue(modified),
  };
  if (contentIdentity) {
    identity.contentIdentity = contentIdentity;
  }
  if (backendScope || versionScope) {
    identity.backend = backendScope;
    identity.version = versionScope;
  }
  return identity;
}

export function waveformCacheKey(songOrIdentity) {
  var identity = songOrIdentity && typeof songOrIdentity.path === 'string'
    ? songOrIdentity
    : waveformIdentityForSong(songOrIdentity);
  if (!identity || !identity.path) return null;
  if (identity.contentIdentity) {
    return 'music-waveform-v2:cid:' + String(identity.contentIdentity);
  }
  var tuple = [
    identity.path,
    identityValue(identity.size),
    identityValue(identity.modified),
  ];
  if (identity.backend || identity.version) {
    tuple.push(identityValue(identity.backend));
    tuple.push(identityValue(identity.version));
  }
  return 'music-waveform-v' + CACHE_KEY_VERSION + ':' + JSON.stringify(tuple);
}

export function sameWaveformIdentity(left, right) {
  if (!left || !right) return left === right;
  if (left.contentIdentity || right.contentIdentity) {
    return identityValue(left.contentIdentity) === identityValue(right.contentIdentity);
  }
  return left.path === right.path &&
    identityValue(left.size) === identityValue(right.size) &&
    identityValue(left.modified) === identityValue(right.modified) &&
    identityValue(left.backend) === identityValue(right.backend) &&
    identityValue(left.version) === identityValue(right.version);
}
