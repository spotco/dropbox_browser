const GEOCODE_STORAGE_KEY = 'dropbox-browser.photo-map-geocode-cache-v1';
const GEOCODE_CACHE_LIMIT = 400;
const GEOCODE_MIN_INTERVAL_MS = 1150;
const GEOCODE_TIMEOUT_MS = 4500;

export function formatPhotoMapCoordinates(latitude, longitude) {
  var lat = Number(latitude);
  var lng = Number(longitude);
  if (!Number.isFinite(lat) || !Number.isFinite(lng)) return '';
  var latDir = lat >= 0 ? 'N' : 'S';
  var lngDir = lng >= 0 ? 'E' : 'W';
  return Math.abs(lat).toFixed(2) + '\u00B0 ' + latDir + ', ' + Math.abs(lng).toFixed(2) + '\u00B0 ' + lngDir;
}

export function geocodeCacheKey(latitude, longitude) {
  var lat = Number(latitude);
  var lng = Number(longitude);
  if (!Number.isFinite(lat) || !Number.isFinite(lng)) return '';
  return lat.toFixed(3) + ',' + lng.toFixed(3);
}

function appendUniquePart(parts, value) {
  var text = String(value || '').trim();
  if (!text) return;
  var lower = text.toLowerCase();
  for (var i = 0; i < parts.length; i += 1) {
    if (parts[i].toLowerCase() === lower) return;
  }
  parts.push(text);
}

function cleanCountryName(country) {
  var text = String(country || '').trim();
  if (!text) return '';
  if (/^United States of America$/i.test(text)) return 'United States';
  if (/^United Kingdom of Great Britain/i.test(text)) return 'United Kingdom';
  return text;
}

export function formatNominatimPlaceName(payload) {
  if (!payload || typeof payload !== 'object') return '';
  var address = payload.address && typeof payload.address === 'object' ? payload.address : {};
  var parts = [];

  var landmark = address.national_park || address.park || address.tourism || address.leisure ||
    address.natural || address.island || address.water || '';
  var local = address.neighbourhood || address.suburb || address.quarter || address.city_district ||
    address.borough || address.hamlet || address.village || address.town || '';
  var city = address.city || address.town || address.village || address.municipality || address.county || '';
  var state = address.state || address.region || address.province || '';
  var country = cleanCountryName(address.country || '');

  if (landmark) appendUniquePart(parts, landmark);
  if (local && parts.length < 2) appendUniquePart(parts, local);
  if (city && parts.length < 2) appendUniquePart(parts, city);
  if (state && parts.length < 3) appendUniquePart(parts, state);
  if (country && (parts.length < 2 || (!state && parts.length < 3))) {
    appendUniquePart(parts, country);
  }
  if (!parts.length && payload.name) appendUniquePart(parts, payload.name);
  if (!parts.length && payload.display_name) {
    var displayParts = String(payload.display_name).split(',').map(function (segment) {
      return segment.trim();
    }).filter(Boolean);
    for (var i = 0; i < displayParts.length && parts.length < 3; i += 1) {
      appendUniquePart(parts, displayParts[i]);
    }
  }
  return parts.join(', ');
}

export function formatBigDataCloudPlaceName(payload) {
  if (!payload || typeof payload !== 'object') return '';
  var parts = [];
  appendUniquePart(parts, payload.locality);
  appendUniquePart(parts, payload.city);
  if (parts.length < 3) appendUniquePart(parts, payload.principalSubdivision);
  var country = cleanCountryName(payload.countryName);
  if (parts.length < 2 || (!payload.principalSubdivision && parts.length < 3)) {
    appendUniquePart(parts, country);
  }
  return parts.join(', ');
}

function readStoredCache(win) {
  var map = new Map();
  if (!win || !win.localStorage) return map;
  try {
    var raw = win.localStorage.getItem(GEOCODE_STORAGE_KEY);
    if (!raw) return map;
    var parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return map;
    Object.keys(parsed).forEach(function (key) {
      var val = parsed[key];
      if (typeof val === 'string' && val.trim()) map.set(key, val.trim());
    });
  } catch (_error) {}
  return map;
}

function persistStoredCache(win, cache) {
  if (!win || !win.localStorage) return;
  try {
    while (cache.size > GEOCODE_CACHE_LIMIT) {
      var oldest = cache.keys().next();
      if (oldest.done) break;
      cache.delete(oldest.value);
    }
    var obj = Object.create(null);
    cache.forEach(function (value, key) { obj[key] = value; });
    win.localStorage.setItem(GEOCODE_STORAGE_KEY, JSON.stringify(obj));
  } catch (_error) {}
}

function fetchJsonWithTimeout(fetchImpl, url, headers, signal, timeoutMs, win) {
  var controller = typeof AbortController === 'function' ? new AbortController() : null;
  var setTimer = win && typeof win.setTimeout === 'function' ? win.setTimeout.bind(win) : setTimeout;
  var clearTimer = win && typeof win.clearTimeout === 'function' ? win.clearTimeout.bind(win) : clearTimeout;
  var timer = null;
  var onAbort = null;
  if (controller) {
    if (signal && signal.aborted) {
      controller.abort();
    } else if (signal && typeof signal.addEventListener === 'function') {
      onAbort = function () { controller.abort(); };
      signal.addEventListener('abort', onAbort, {once: true});
    }
    if (timeoutMs > 0) {
      timer = setTimer(function () { controller.abort(); }, timeoutMs);
    }
  }
  var opts = {headers: headers || {}};
  if (controller) opts.signal = controller.signal;
  else if (signal) opts.signal = signal;

  return Promise.resolve().then(function () {
    return fetchImpl(url, opts);
  }).then(function (response) {
    if (!response || !response.ok) return null;
    return response.json();
  }).finally(function () {
    if (timer !== null) clearTimer(timer);
    if (onAbort && signal && typeof signal.removeEventListener === 'function') {
      signal.removeEventListener('abort', onAbort);
    }
  });
}

export function createPhotoMapGeocoder(options) {
  var config = options || {};
  var win = config.window || (typeof window !== 'undefined' ? window : null);
  var fetchImpl = config.fetchImpl || (win && typeof win.fetch === 'function' ? win.fetch.bind(win) : null);
  var minIntervalMs = Number.isFinite(Number(config.minIntervalMs))
    ? Math.max(0, Number(config.minIntervalMs)) : GEOCODE_MIN_INTERVAL_MS;
  var timeoutMs = Number.isFinite(Number(config.timeoutMs))
    ? Math.max(200, Number(config.timeoutMs)) : GEOCODE_TIMEOUT_MS;
  var cache = readStoredCache(win);
  var inFlight = new Map();
  var queueTail = Promise.resolve();
  var lastNetworkRequestAt = 0;

  function setCacheEntry(key, label) {
    if (!key || !label) return;
    if (cache.has(key)) cache.delete(key);
    cache.set(key, label);
    persistStoredCache(win, cache);
  }

  function scheduleNetwork(task, signal) {
    var setTimer = win && typeof win.setTimeout === 'function' ? win.setTimeout.bind(win) : setTimeout;
    var clearTimer = win && typeof win.clearTimeout === 'function' ? win.clearTimeout.bind(win) : clearTimeout;
    var run = queueTail.then(function () {
      if (signal && signal.aborted) return null;
      var wait = Math.max(0, (lastNetworkRequestAt + minIntervalMs) - Date.now());
      if (wait <= 0) {
        lastNetworkRequestAt = Date.now();
        return task();
      }
      return new Promise(function (resolve) {
        var settled = false;
        var timer = null;
        var onAbort = null;
        function done() {
          if (settled) return;
          settled = true;
          if (timer !== null) clearTimer(timer);
          if (onAbort && signal && typeof signal.removeEventListener === 'function') {
            signal.removeEventListener('abort', onAbort);
          }
          resolve();
        }
        timer = setTimer(done, wait);
        if (signal && typeof signal.addEventListener === 'function') {
          onAbort = done;
          signal.addEventListener('abort', onAbort, {once: true});
        }
      }).then(function () {
        if (signal && signal.aborted) return null;
        lastNetworkRequestAt = Date.now();
        return task();
      });
    });
    queueTail = run.catch(function () {});
    return run;
  }

  async function lookupRemote(lat, lng, signal) {
    if (typeof fetchImpl !== 'function') return '';
    var nominatimUrl = 'https://nominatim.openstreetmap.org/reverse?format=jsonv2&lat=' +
      encodeURIComponent(lat.toFixed(5)) + '&lon=' + encodeURIComponent(lng.toFixed(5)) +
      '&zoom=14&addressdetails=1';
    try {
      var nominatimPayload = await fetchJsonWithTimeout(
        fetchImpl,
        nominatimUrl,
        {'Accept': 'application/json', 'Accept-Language': 'en'},
        signal,
        timeoutMs,
        win,
      );
      var nominatimLabel = formatNominatimPlaceName(nominatimPayload);
      if (nominatimLabel) return nominatimLabel;
    } catch (_nominatimError) {
      if (signal && signal.aborted) return '';
    }

    var bdcUrl = 'https://api.bigdatacloud.net/data/reverse-geocode-client?latitude=' +
      encodeURIComponent(lat.toFixed(5)) + '&longitude=' + encodeURIComponent(lng.toFixed(5)) +
      '&localityLanguage=en';
    try {
      var bdcPayload = await fetchJsonWithTimeout(
        fetchImpl,
        bdcUrl,
        {'Accept': 'application/json'},
        signal,
        timeoutMs,
        win,
      );
      var bdcLabel = formatBigDataCloudPlaceName(bdcPayload);
      if (bdcLabel) return bdcLabel;
    } catch (_bdcError) {}
    return '';
  }

  function resolveAreaName(latitude, longitude, signal) {
    var lat = Number(latitude);
    var lng = Number(longitude);
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
      return Promise.resolve({label: '', coordinates: '', cached: false, fallback: true});
    }
    var coordinates = formatPhotoMapCoordinates(lat, lng);
    var key = geocodeCacheKey(lat, lng);
    if (cache.has(key)) {
      return Promise.resolve({
        label: cache.get(key),
        coordinates: coordinates,
        cached: true,
        fallback: false,
      });
    }
    if (inFlight.has(key)) return inFlight.get(key);
    var promise = scheduleNetwork(function () {
      return lookupRemote(lat, lng, signal);
    }, signal).then(function (label) {
      inFlight.delete(key);
      if (label) {
        setCacheEntry(key, label);
        return {label: label, coordinates: coordinates, cached: false, fallback: false};
      }
      return {label: coordinates, coordinates: coordinates, cached: false, fallback: true};
    }).catch(function () {
      inFlight.delete(key);
      return {label: coordinates, coordinates: coordinates, cached: false, fallback: true};
    });
    inFlight.set(key, promise);
    return promise;
  }

  return {
    resolveAreaName: resolveAreaName,
    getCachedAreaName: function (latitude, longitude) {
      var key = geocodeCacheKey(latitude, longitude);
      return key && cache.has(key) ? cache.get(key) : '';
    },
    size: function () { return cache.size; },
  };
}
