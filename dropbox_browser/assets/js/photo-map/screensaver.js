import {createPhotoMapGeocoder, formatPhotoMapCoordinates} from './geocoder.js';
import {buildPhotoMapThumbnailUrl} from './thumbnails.js';

export const SCREENSAVER_DEFAULTS = Object.freeze({
  slideDurationMs: 30000,
  nextDirectionLeadMs: 10000,
  fadeOutBeforeFlightMs: 750,
  flightMinDurationSec: 1.8,
  flightMaxDurationSec: 3.4,
  postFlightSettleMs: 320,
  tileLoadTimeoutMs: 10000,
  imagePreloadTimeoutMs: 12000,
  maxSlidesPerPin: 4,
  maxTrailArcs: 4,
  hudIdleHideMs: 3200,
  pinFocusZoomMin: 12,
  pinFocusZoomMax: 17,
  nearbyForwardKm: 25,
  regionalForwardKm: 150,
  localFallbackKm: 50,
  forwardConeHalfDeg: 75,
  recentHistoryLimit: 250,
  temporalBurstWindowMs: 45 * 60 * 1000,
});

const EARTH_RADIUS_KM = 6371;
const DIFFERENT_LOCATION_THRESHOLD_KM = 0.015;
const MONTH_NAMES = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
];

function itemSourcePath(item) {
  return String((item && (item.photoMapSourcePath || item.path)) || '');
}

function itemMediaKind(item) {
  return String((item && (item.mediaKind || item.photoMapMediaKind)) || 'photo').toLowerCase();
}

function itemCoordinates(item) {
  var lat = Number(item && item.latitude);
  var lng = Number(item && item.longitude);
  if (!Number.isFinite(lat) || !Number.isFinite(lng) || lat < -90 || lat > 90 || lng < -180 || lng > 180) {
    return null;
  }
  return {lat: lat, lng: lng};
}

export function haversineDistanceKm(from, to) {
  if (!from || !to) return 0;
  var rad = Math.PI / 180;
  var dLat = (to.lat - from.lat) * rad;
  var dLng = (to.lng - from.lng) * rad;
  var lat1 = from.lat * rad;
  var lat2 = to.lat * rad;
  var a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
    Math.cos(lat1) * Math.cos(lat2) * Math.sin(dLng / 2) * Math.sin(dLng / 2);
  return 2 * EARTH_RADIUS_KM * Math.asin(Math.min(1, Math.sqrt(a)));
}

export function initialBearingDeg(from, to) {
  if (!from || !to) return 0;
  var rad = Math.PI / 180;
  var lat1 = Number(from.lat) * rad;
  var lat2 = Number(to.lat) * rad;
  var dLng = (Number(to.lng) - Number(from.lng)) * rad;
  var y = Math.sin(dLng) * Math.cos(lat2);
  var x = Math.cos(lat1) * Math.sin(lat2) - Math.sin(lat1) * Math.cos(lat2) * Math.cos(dLng);
  if (Math.abs(x) < 1e-12 && Math.abs(y) < 1e-12) return 0;
  var deg = Math.atan2(y, x) * (180 / Math.PI);
  return (deg + 360) % 360;
}

export function angularDifferenceDeg(a, b) {
  var diff = Math.abs((((Number(a) || 0) - (Number(b) || 0)) % 360 + 540) % 360 - 180);
  return diff;
}

export function blendBearingDeg(currentDeg, nextDeg, weight) {
  var w = Math.max(0, Math.min(1, Number(weight)));
  var rad = Math.PI / 180;
  var x = (1 - w) * Math.cos((Number(currentDeg) || 0) * rad) + w * Math.cos((Number(nextDeg) || 0) * rad);
  var y = (1 - w) * Math.sin((Number(currentDeg) || 0) * rad) + w * Math.sin((Number(nextDeg) || 0) * rad);
  if (Math.abs(x) < 1e-9 && Math.abs(y) < 1e-9) return ((Number(nextDeg) || 0) % 360 + 360) % 360;
  return (Math.atan2(y, x) * (180 / Math.PI) + 360) % 360;
}

export function formatFlightDistance(km) {
  var value = Number(km);
  if (!Number.isFinite(value) || value < 0.05) return '';
  if (value < 1) return Math.round(value * 1000) + ' m';
  if (value < 10) return value.toFixed(1) + ' km';
  return Math.round(value).toLocaleString('en-US') + ' km';
}

function flightArcControlPoint(from, to) {
  var lat1 = Number(from.lat);
  var lng1 = Number(from.lng);
  var lat2 = Number(to.lat);
  var lng2 = Number(to.lng);
  if (!Number.isFinite(lat1) || !Number.isFinite(lng1) || !Number.isFinite(lat2) || !Number.isFinite(lng2)) {
    return null;
  }
  var dLat = lat2 - lat1;
  var dLng = lng2 - lng1;
  if (dLng > 180) dLng -= 360;
  else if (dLng < -180) dLng += 360;
  var span = Math.hypot(dLat, dLng);
  var curveFactor = 0.16;
  var midLat = lat1 + dLat * 0.5;
  var midLng = lng1 + dLng * 0.5;
  var perpLat = -dLng * curveFactor;
  var perpLng = dLat * curveFactor;
  if (perpLat < 0 && Math.abs(dLng) > Math.abs(dLat)) {
    perpLat = -perpLat;
    perpLng = -perpLng;
  }
  return {
    lat1: lat1,
    lng1: lng1,
    lat2: lat2,
    lng2End: lng1 + dLng,
    ctrlLat: Math.max(-84, Math.min(84, midLat + perpLat)),
    ctrlLng: midLng + perpLng,
    degenerate: span < 1e-6,
  };
}

export function sampleFlightArcPoint(from, to, progress) {
  if (!from || !to) return null;
  var arc = flightArcControlPoint(from, to);
  if (!arc) return null;
  var t = Math.max(0, Math.min(1, Number(progress) || 0));
  if (arc.degenerate) {
    return [arc.lat1 + (arc.lat2 - arc.lat1) * t, arc.lng1 + (arc.lng2End - arc.lng1) * t];
  }
  var inv = 1 - t;
  var lat = inv * inv * arc.lat1 + 2 * inv * t * arc.ctrlLat + t * t * arc.lat2;
  var lng = inv * inv * arc.lng1 + 2 * inv * t * arc.ctrlLng + t * t * arc.lng2End;
  return [lat, lng];
}

export function buildFlightArcPoints(from, to, steps) {
  if (!from || !to) return [];
  var count = Math.max(8, Number(steps) || 28);
  var arc = flightArcControlPoint(from, to);
  if (!arc) return [];
  if (arc.degenerate) return [[arc.lat1, arc.lng1], [arc.lat2, arc.lng2End]];

  var points = [];
  for (var i = 0; i <= count; i += 1) {
    var t = i / count;
    var inv = 1 - t;
    var lat = inv * inv * arc.lat1 + 2 * inv * t * arc.ctrlLat + t * t * arc.lat2;
    var lng = inv * inv * arc.lng1 + 2 * inv * t * arc.ctrlLng + t * t * arc.lng2End;
    points.push([lat, lng]);
  }
  return points;
}

export function formatScreensaverDate(item) {
  if (!item) return {primary: '', year: '', timestampMs: null};
  var rawCapture = String(item.captureDate || item.capture_date || '').trim();
  var exifMatch = /^(\d{4})[:\-](\d{2})[:\-](\d{2})(?:[ T](\d{2}):(\d{2}))?/.exec(rawCapture);
  if (exifMatch) {
    var exifYear = Number(exifMatch[1]);
    var exifMonth = Number(exifMatch[2]);
    var exifDay = Number(exifMatch[3]);
    if (exifYear >= 1900 && exifMonth >= 1 && exifMonth <= 12 && exifDay >= 1 && exifDay <= 31) {
      return {
        primary: MONTH_NAMES[exifMonth - 1] + ' ' + exifDay + ', ' + exifYear,
        year: String(exifYear),
        timestampMs: Date.UTC(exifYear, exifMonth - 1, exifDay),
      };
    }
  }
  var ms = Number(item.captureDateMs);
  if (!Number.isFinite(ms)) ms = Number(item.capture_date_ms);
  if (!Number.isFinite(ms)) ms = Number(item.listingDateMs);
  if (!Number.isFinite(ms)) ms = Number(item.photoMapListingDateMs);
  if (!Number.isFinite(ms) || ms <= 0) return {primary: '', year: '', timestampMs: null};
  var date = new Date(ms);
  if (Number.isNaN(date.getTime())) return {primary: '', year: '', timestampMs: null};
  var year = date.getUTCFullYear();
  var month = date.getUTCMonth();
  var day = date.getUTCDate();
  return {
    primary: MONTH_NAMES[month] + ' ' + day + ', ' + year,
    year: String(year),
    timestampMs: ms,
  };
}

export function buildScreensaverSlideUrls(item) {
  var path = itemSourcePath(item);
  if (!path) return {primaryUrl: '', fallbackUrl: '', mediaKind: 'photo'};
  var kind = itemMediaKind(item);
  var backend = String((item && (item.photoMapBackend || item.active_backend_id)) || '').trim();
  var params = new URLSearchParams();
  params.set('path', path);
  if (backend) params.set('backend', backend);
  else params.set('source', 'remote');
  params.set('path_schema', '2');
  var thumbUrl = buildPhotoMapThumbnailUrl(path, kind, backend);
  if (kind === 'video') {
    return {
      primaryUrl: thumbUrl,
      fallbackUrl: '',
      mediaKind: 'video',
    };
  }
  return {
    primaryUrl: '/file?' + params.toString(),
    fallbackUrl: thumbUrl,
    mediaKind: 'photo',
  };
}

export function itemTimestampMs(item) {
  if (!item) return null;
  var captureMs = null;
  var direct = Number(item.captureDateMs);
  if (Number.isFinite(direct) && direct > 0) {
    captureMs = direct;
  } else {
    direct = Number(item.capture_date_ms);
    if (Number.isFinite(direct) && direct > 0) captureMs = direct;
  }
  if (captureMs === null) {
    var rawCapture = String(item.captureDate || item.capture_date || '').trim();
    var match = /^(\d{4})[:\-](\d{2})[:\-](\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?/.exec(rawCapture);
    if (match) {
      var parsed = Date.UTC(
        Number(match[1]),
        Number(match[2]) - 1,
        Number(match[3]),
        match[4] ? Number(match[4]) : 0,
        match[5] ? Number(match[5]) : 0,
        match[6] ? Number(match[6]) : 0,
      );
      if (Number.isFinite(parsed) && parsed > 0) captureMs = parsed;
    }
  }
  var listingMs = Number(item.listingDateMs);
  if (!Number.isFinite(listingMs) || listingMs <= 0) listingMs = Number(item.photoMapListingDateMs);
  if (!Number.isFinite(listingMs) || listingMs <= 0) listingMs = Number(item.listing_date_ms);
  if (!Number.isFinite(listingMs) || listingMs <= 0) {
    var sortDate = Number(item.sort_date);
    if (Number.isFinite(sortDate) && sortDate > 0) listingMs = sortDate * 1000;
  }
  if (!Number.isFinite(listingMs) || listingMs <= 0) listingMs = null;

  // EXIF capture dates are local wall-clock times without timezone offsets, so
  // a phone crossing timezones mid-flight can jump by 14h between consecutive
  // shots. When the file's UTC listing timestamp agrees with EXIF up to a
  // standard timezone offset (<= 15h and within 2m of a 15m increment), prefer
  // the UTC listing timestamp; otherwise trust EXIF (e.g. bulk-copied old photos).
  if (captureMs !== null && listingMs !== null) {
    var diffMs = Math.abs(captureMs - listingMs);
    var quarterHourMs = 15 * 60 * 1000;
    var rem = diffMs % quarterHourMs;
    if (diffMs <= 15 * 60 * 60 * 1000 && (rem <= 120000 || rem >= quarterHourMs - 120000)) {
      return listingMs;
    }
  }
  return captureMs !== null ? captureMs : listingMs;
}

export function isTimestampInTemporalBurst(timestampMs, recentTimestamps, windowMs) {
  if (!Number.isFinite(timestampMs) || timestampMs <= 0) return false;
  var windowSpan = Number.isFinite(Number(windowMs))
    ? Math.max(0, Number(windowMs)) : SCREENSAVER_DEFAULTS.temporalBurstWindowMs;
  if (windowSpan <= 0 || !Array.isArray(recentTimestamps) || !recentTimestamps.length) return false;
  for (var i = 0; i < recentTimestamps.length; i += 1) {
    var recent = Number(recentTimestamps[i]);
    if (Number.isFinite(recent) && Math.abs(timestampMs - recent) <= windowSpan) {
      return true;
    }
  }
  return false;
}

export function pinHasNonBurstMedia(pin, recentTimestamps, windowMs) {
  if (!pin) return false;
  if (!Array.isArray(recentTimestamps) || !recentTimestamps.length) return true;
  var members = pin.photoMapGrouped && Array.isArray(pin.photoMapGroupMembers) && pin.photoMapGroupMembers.length
    ? pin.photoMapGroupMembers
    : [pin];
  var photos = members.filter(function (m) { return itemMediaKind(m) === 'photo'; });
  var videos = members.filter(function (m) { return itemMediaKind(m) === 'video'; });
  var pool = photos.length > 0 ? photos : videos;
  if (!pool.length) return false;
  for (var i = 0; i < pool.length; i += 1) {
    var ts = itemTimestampMs(pool[i]);
    if (ts === null || !isTimestampInTemporalBurst(ts, recentTimestamps, windowMs)) {
      return true;
    }
  }
  return false;
}

function collapseTemporalBurstsInPool(pool, windowMs) {
  var windowSpan = Number.isFinite(Number(windowMs))
    ? Math.max(0, Number(windowMs)) : SCREENSAVER_DEFAULTS.temporalBurstWindowMs;
  if (windowSpan <= 0 || pool.length <= 1) return pool.slice();
  var distinct = [];
  var keptTimestamps = [];
  for (var i = 0; i < pool.length; i += 1) {
    var item = pool[i];
    var ts = itemTimestampMs(item);
    if (ts === null) {
      distinct.push(item);
      continue;
    }
    if (!isTimestampInTemporalBurst(ts, keptTimestamps, windowSpan)) {
      distinct.push(item);
      keptTimestamps.push(ts);
    }
  }
  return distinct.length ? distinct : [pool[0]];
}

export function selectSlidesForPin(pin, maxSlides, rng, options) {
  if (!pin) return [];
  var opts = options || {};
  var limit = Math.max(1, Number(maxSlides) || SCREENSAVER_DEFAULTS.maxSlidesPerPin);
  var burstWindowMs = Number.isFinite(Number(opts.temporalBurstWindowMs))
    ? Math.max(0, Number(opts.temporalBurstWindowMs)) : SCREENSAVER_DEFAULTS.temporalBurstWindowMs;
  var recentTimestamps = Array.isArray(opts.recentBurstTimestamps) ? opts.recentBurstTimestamps : [];
  var members = pin.photoMapGrouped && Array.isArray(pin.photoMapGroupMembers) && pin.photoMapGroupMembers.length
    ? pin.photoMapGroupMembers.slice()
    : [pin];
  var photos = members.filter(function (m) { return itemMediaKind(m) === 'photo'; });
  var videos = members.filter(function (m) { return itemMediaKind(m) === 'video'; });
  var pool = photos.length > 0 ? photos : videos;
  if (!pool.length) return [];

  // Prefer photos outside recently viewed temporal bursts so multi-visit pins
  // showcase different outings/years instead of repeating a just-seen burst.
  if (recentTimestamps.length && burstWindowMs > 0) {
    var freshPool = pool.filter(function (item) {
      var ts = itemTimestampMs(item);
      return ts === null || !isTimestampInTemporalBurst(ts, recentTimestamps, burstWindowMs);
    });
    if (freshPool.length) pool = freshPool;
  }

  // Collapse same-time bursts within the pin so a cluster of photos taken
  // together counts as one moment while different times at the same spot stay distinct.
  pool = collapseTemporalBurstsInPool(pool, burstWindowMs);
  if (pool.length <= limit) return pool.slice();

  // Sample evenly spaced strata across the pin's distinct temporal visits.
  var random = typeof rng === 'function' ? rng : Math.random;
  var selected = [];
  var used = new Set();
  var stride = pool.length / limit;
  for (var i = 0; i < limit; i += 1) {
    var start = Math.floor(i * stride);
    var end = Math.max(start + 1, Math.min(pool.length, Math.floor((i + 1) * stride)));
    var pickIndex = start + Math.floor(random() * (end - start));
    if (used.has(pickIndex)) pickIndex = start;
    used.add(pickIndex);
    selected.push(pool[pickIndex]);
  }
  return selected;
}

function pickClosestCandidate(candidates, rng) {
  if (!candidates.length) return null;
  var sorted = candidates.slice().sort(function (a, b) {
    return a.distanceKm - b.distanceKm;
  });
  var nearest = sorted[0];
  // Slight organic variety among nearly equidistant neighbors (within 25% of nearest).
  var band = sorted.filter(function (c, idx) {
    return idx < 3 && c.distanceKm <= Math.max(nearest.distanceKm * 1.25, nearest.distanceKm + 0.15);
  });
  if (band.length <= 1) return nearest;
  var random = typeof rng === 'function' ? rng : Math.random;
  return band[Math.floor(random() * band.length)];
}

export function pickNextDirectionalPin(pins, options) {
  var opts = options || {};
  var random = typeof opts.rng === 'function' ? opts.rng : Math.random;
  var nearbyForwardKm = Number.isFinite(Number(opts.nearbyForwardKm))
    ? Number(opts.nearbyForwardKm) : SCREENSAVER_DEFAULTS.nearbyForwardKm;
  var regionalForwardKm = Number.isFinite(Number(opts.regionalForwardKm))
    ? Number(opts.regionalForwardKm) : SCREENSAVER_DEFAULTS.regionalForwardKm;
  var localFallbackKm = Number.isFinite(Number(opts.localFallbackKm))
    ? Number(opts.localFallbackKm) : SCREENSAVER_DEFAULTS.localFallbackKm;
  var forwardConeHalfDeg = Number.isFinite(Number(opts.forwardConeHalfDeg))
    ? Number(opts.forwardConeHalfDeg) : SCREENSAVER_DEFAULTS.forwardConeHalfDeg;
  var currentCoords = opts.currentCoords || null;
  var currentPinPath = String(opts.currentPinPath || '');
  var recentPaths = opts.recentPaths instanceof Set ? opts.recentPaths : new Set();
  var recentBurstTimestamps = Array.isArray(opts.recentBurstTimestamps) ? opts.recentBurstTimestamps : [];
  var burstWindowMs = Number.isFinite(Number(opts.temporalBurstWindowMs))
    ? Math.max(0, Number(opts.temporalBurstWindowMs)) : SCREENSAVER_DEFAULTS.temporalBurstWindowMs;

  var eligible = (Array.isArray(pins) ? pins : []).filter(function (pin) {
    return !!itemCoordinates(pin) && !!itemSourcePath(pin);
  });
  if (!eligible.length) {
    return {pin: null, headingDeg: Number(opts.headingDeg) || 0, distanceKm: 0, tier: 'empty', resetRecent: false};
  }
  if (eligible.length === 1) {
    return {pin: eligible[0], headingDeg: Number(opts.headingDeg) || 0, distanceKm: 0, tier: 'single', resetRecent: false};
  }

  var resetRecent = false;
  var unvisited = eligible.filter(function (pin) {
    var path = itemSourcePath(pin);
    return path !== currentPinPath && !recentPaths.has(path);
  });
  if (!unvisited.length) {
    resetRecent = true;
    unvisited = eligible.filter(function (pin) {
      return itemSourcePath(pin) !== currentPinPath;
    });
    if (!unvisited.length) unvisited = eligible.slice();
  }

  // Temporal de-bursting: treat a cluster of photos taken around the same time
  // (e.g. a 30-minute airplane takeoff trail) as one stop. Never suppress spots
  // that have photos from different times; fall back only if every remaining
  // unvisited pin belongs to a recently seen temporal burst.
  if (recentBurstTimestamps.length && burstWindowMs > 0) {
    var nonBurst = unvisited.filter(function (pin) {
      return pinHasNonBurstMedia(pin, recentBurstTimestamps, burstWindowMs);
    });
    if (nonBurst.length) unvisited = nonBurst;
  }

  // Starting pin: choose randomly (preferring photo pins) and establish a random heading.
  if (!currentCoords) {
    var photoPins = unvisited.filter(function (pin) {
      return pin.photoMapGrouped
        ? Number(pin.photoMapGroupPhotoCount || 0) > 0
        : itemMediaKind(pin) === 'photo';
    });
    var startPool = photoPins.length ? photoPins : unvisited;
    var startPin = startPool[Math.floor(random() * startPool.length)];
    var initialHeading = Number.isFinite(Number(opts.headingDeg))
      ? ((Number(opts.headingDeg) % 360) + 360) % 360
      : Math.floor(random() * 360);
    return {pin: startPin, headingDeg: initialHeading, distanceKm: 0, tier: 'start', resetRecent: resetRecent};
  }

  var heading = Number.isFinite(Number(opts.headingDeg))
    ? ((Number(opts.headingDeg) % 360) + 360) % 360
    : Math.floor(random() * 360);

  var scored = unvisited.map(function (pin) {
    var coords = itemCoordinates(pin);
    var dist = haversineDistanceKm(currentCoords, coords);
    var bearing = initialBearingDeg(currentCoords, coords);
    var angleDiff = angularDifferenceDeg(heading, bearing);
    return {pin: pin, coords: coords, distanceKm: dist, bearingDeg: bearing, angleDiff: angleDiff};
  });

  // Tier 1: Nearby pin in the general travel direction (local road-trip hop).
  var tier1 = scored.filter(function (c) {
    return c.angleDiff <= forwardConeHalfDeg && c.distanceKm <= nearbyForwardKm;
  });
  if (tier1.length) {
    var pick1 = pickClosestCandidate(tier1, random);
    return {
      pin: pick1.pin,
      headingDeg: blendBearingDeg(heading, pick1.bearingDeg, 0.35),
      distanceKm: pick1.distanceKm,
      tier: 'nearby-forward',
      resetRecent: resetRecent,
    };
  }

  // Tier 2: Regional pin in the general travel direction.
  var tier2 = scored.filter(function (c) {
    return c.angleDiff <= forwardConeHalfDeg && c.distanceKm <= regionalForwardKm;
  });
  if (tier2.length) {
    var pick2 = pickClosestCandidate(tier2, random);
    return {
      pin: pick2.pin,
      headingDeg: blendBearingDeg(heading, pick2.bearingDeg, 0.45),
      distanceKm: pick2.distanceKm,
      tier: 'regional-forward',
      resetRecent: resetRecent,
    };
  }

  // Tier 3: Still nearby locally (any direction) so we gently curve around a local area
  // before making a long-distance jump.
  var tier3 = scored.filter(function (c) {
    return c.distanceKm <= localFallbackKm;
  });
  if (tier3.length) {
    var pick3 = pickClosestCandidate(tier3, random);
    return {
      pin: pick3.pin,
      headingDeg: blendBearingDeg(heading, pick3.bearingDeg, 0.7),
      distanceKm: pick3.distanceKm,
      tier: 'nearby-turn',
      resetRecent: resetRecent,
    };
  }

  // Tier 4: No nearby pins left — jump farther in the general forward direction.
  var tier4 = scored.filter(function (c) {
    return c.angleDiff <= Math.min(90, forwardConeHalfDeg + 10);
  });
  if (tier4.length) {
    var pick4 = pickClosestCandidate(tier4, random);
    return {
      pin: pick4.pin,
      headingDeg: blendBearingDeg(heading, pick4.bearingDeg, 0.4),
      distanceKm: pick4.distanceKm,
      tier: 'far-forward',
      resetRecent: resetRecent,
    };
  }

  // Tier 5: Nothing left in that direction — pivot toward the nearest remaining unvisited area.
  var pick5 = pickClosestCandidate(scored, random);
  return {
    pin: pick5.pin,
    headingDeg: pick5.bearingDeg,
    distanceKm: pick5.distanceKm,
    tier: 'far-pivot',
    resetRecent: resetRecent,
  };
}

export function buildShuffledPinDeck(pins, rng) {
  var random = typeof rng === 'function' ? rng : Math.random;
  var eligible = (Array.isArray(pins) ? pins : []).filter(function (pin) {
    return !!itemCoordinates(pin) && !!itemSourcePath(pin);
  });
  var copy = eligible.slice();
  for (var i = copy.length - 1; i > 0; i -= 1) {
    var j = Math.floor(random() * (i + 1));
    var tmp = copy[i];
    copy[i] = copy[j];
    copy[j] = tmp;
  }
  return copy;
}

export function pickNextPinFromDeck(deck, previousCoords) {
  if (!Array.isArray(deck) || !deck.length) return null;
  if (!previousCoords || deck.length === 1) return deck.shift();
  var result = pickNextDirectionalPin(deck, {currentCoords: previousCoords});
  if (!result || !result.pin) return deck.shift();
  var idx = deck.indexOf(result.pin);
  return idx >= 0 ? deck.splice(idx, 1)[0] : deck.shift();
}

function flightMotionOptions(distanceKm) {
  if (!Number.isFinite(distanceKm) || distanceKm <= 0) {
    return {durationSec: SCREENSAVER_DEFAULTS.flightMinDurationSec, easeLinearity: 0.3};
  }
  if (distanceKm <= 3) {
    return {durationSec: 2.1, easeLinearity: 0.48};
  }
  if (distanceKm <= 50) {
    return {durationSec: 2.6, easeLinearity: 0.30};
  }
  var ratio = Math.min(1, Math.log10(1 + distanceKm) / 4.2);
  var durationSec = SCREENSAVER_DEFAULTS.flightMinDurationSec +
    ratio * (SCREENSAVER_DEFAULTS.flightMaxDurationSec - SCREENSAVER_DEFAULTS.flightMinDurationSec);
  return {durationSec: durationSec, easeLinearity: 0.22};
}

export function computeTargetZoomForPin(pin, options) {
  var opts = options || {};
  var coords = itemCoordinates(pin);
  var distanceKm = Number(opts.distanceKm);
  var allPins = Array.isArray(opts.allPins) ? opts.allPins : [];
  var minZoom = Number.isFinite(Number(opts.pinFocusZoomMin))
    ? Number(opts.pinFocusZoomMin) : SCREENSAVER_DEFAULTS.pinFocusZoomMin;
  var maxZoom = Number.isFinite(Number(opts.pinFocusZoomMax))
    ? Number(opts.pinFocusZoomMax) : SCREENSAVER_DEFAULTS.pinFocusZoomMax;

  var nearestNeighborKm = Infinity;
  if (coords && allPins.length > 1) {
    var pinPath = itemSourcePath(pin);
    for (var i = 0; i < allPins.length; i += 1) {
      var other = allPins[i];
      if (!other || itemSourcePath(other) === pinPath) continue;
      var otherCoords = itemCoordinates(other);
      if (!otherCoords) continue;
      var d = haversineDistanceKm(coords, otherCoords);
      if (d > 0.002 && d < nearestNeighborKm) nearestNeighborKm = d;
    }
  }

  // Also inspect internal spread for grouped pins so tight groups zoom in to
  // Photo Map street-level detail while wider groups show their local neighborhood.
  var internalSpreadKm = Infinity;
  if (pin && pin.photoMapGrouped && Array.isArray(pin.photoMapGroupMembers) && pin.photoMapGroupMembers.length > 1 && coords) {
    var maxMemberDist = 0;
    for (var m = 0; m < pin.photoMapGroupMembers.length; m += 1) {
      var mc = itemCoordinates(pin.photoMapGroupMembers[m]);
      if (!mc) continue;
      var md = haversineDistanceKm(coords, mc);
      if (md > maxMemberDist) maxMemberDist = md;
    }
    if (maxMemberDist > 0) internalSpreadKm = maxMemberDist * 2;
  }

  var scaleKm = Infinity;
  if (Number.isFinite(distanceKm) && distanceKm > 0.002) scaleKm = Math.min(scaleKm, distanceKm);
  if (Number.isFinite(nearestNeighborKm)) scaleKm = Math.min(scaleKm, nearestNeighborKm);
  if (Number.isFinite(internalSpreadKm)) scaleKm = Math.min(scaleKm, internalSpreadKm);

  var zoom;
  if (scaleKm <= 0.18) zoom = 17;
  else if (scaleKm <= 0.55) zoom = 16;
  else if (scaleKm <= 1.6) zoom = 15;
  else if (scaleKm <= 5.5) zoom = 14;
  else if (scaleKm <= 22) zoom = 13;
  else zoom = 12;

  return Math.max(minZoom, Math.min(maxZoom, zoom));
}

function computeOffsetTargetLatLng(map, coords, targetZoom) {
  if (!map || typeof map.project !== 'function' || typeof map.unproject !== 'function' ||
      typeof map.getSize !== 'function') {
    return [coords.lat, coords.lng];
  }
  var size = map.getSize();
  if (!size || !(size.x > 0) || !(size.y > 0)) return [coords.lat, coords.lng];
  var projected = map.project([coords.lat, coords.lng], targetZoom);
  // Shift the map center to the right of the pin on wide screens so the focused
  // pin sits comfortably in the left third while the floating photo frame fills
  // the right area without obscuring the pin. On narrow/portrait screens, shift
  // the map center DOWN (positive Y in screen pixels) so the focused pin and its
  // directional arrow sit squarely in the upper visible map strip above the card.
  var offsetX = size.x >= 720 ? Math.round(size.x * 0.27) : 0;
  var offsetY = size.x >= 720 ? Math.round(size.y * 0.02) : Math.round(size.y * 0.30);
  var shifted = map.unproject([projected.x + offsetX, projected.y + offsetY], targetZoom);
  if (!shifted || !Number.isFinite(shifted.lat) || !Number.isFinite(shifted.lng)) {
    return [coords.lat, coords.lng];
  }
  return [shifted.lat, shifted.lng];
}

export function computeBeaconArrowState(options) {
  var opts = options || {};
  var currentCoords = opts.currentCoords || null;
  var previousDifferentCoords = opts.previousDifferentCoords || null;
  var fallbackAngleDeg = Number.isFinite(Number(opts.fallbackAngleDeg))
    ? ((Number(opts.fallbackAngleDeg) % 360) + 360) % 360 : 0;

  // Always point inward AT the current pin, coming from the direction of the
  // previous pin (of a different location), or a random fallback direction if
  // there was no previous pin yet.
  var fromPrevAngle = (
    currentCoords && previousDifferentCoords &&
    haversineDistanceKm(currentCoords, previousDifferentCoords) > DIFFERENT_LOCATION_THRESHOLD_KM
  ) ? initialBearingDeg(currentCoords, previousDifferentCoords) : fallbackAngleDeg;
  return {
    mode: 'arrive',
    angleDeg: fromPrevAngle,
  };
}

function createBeaconHtml(directionDeg, mode) {
  var hasDir = Number.isFinite(Number(directionDeg));
  var angle = hasDir ? Math.round(Number(directionDeg) * 10) / 10 : 0;
  var arrowMode = mode === 'depart' ? 'depart' : 'arrive';
  return '<span class="photo-map-screensaver-beacon">' +
    '<span class="photo-map-screensaver-beacon-ring photo-map-screensaver-beacon-ring-1"></span>' +
    '<span class="photo-map-screensaver-beacon-ring photo-map-screensaver-beacon-ring-2"></span>' +
    '<span class="photo-map-screensaver-beacon-arrow-wrap photo-map-screensaver-beacon-mode-' + arrowMode +
      (hasDir ? ' is-visible' : '') +
      '" data-ss-beacon-arrow="true" data-ss-beacon-mode="' + arrowMode +
      '" style="transform: rotate(' + angle + 'deg)">' +
      '<span class="photo-map-screensaver-beacon-arrow-rotator">' +
        '<svg class="photo-map-screensaver-beacon-arrow-svg" viewBox="0 0 48 64" width="48" height="64" aria-hidden="true">' +
          '<path class="photo-map-screensaver-beacon-arrow-halo" d="M24 2 L41 30 L30 26.5 L30 58 L18 58 L18 26.5 L7 30 Z"/>' +
          '<path class="photo-map-screensaver-beacon-arrow-fill" d="M24 6 L37 27.5 L27.5 24.5 L27.5 54 L20.5 54 L20.5 24.5 L11 27.5 Z"/>' +
        '</svg>' +
      '</span>' +
    '</span>' +
    '<span class="photo-map-screensaver-beacon-core"></span>' +
    '</span>';
}

export function createPhotoMapScreensaver(options) {
  var config = options || {};
  var doc = config.document || (typeof document !== 'undefined' ? document : null);
  var win = config.window || (typeof window !== 'undefined' ? window : null);
  var getMapController = typeof config.getMapController === 'function' ? config.getMapController : function () { return null; };
  var getPaneElement = typeof config.getPaneElement === 'function' ? config.getPaneElement : function () { return null; };
  var getMapElement = typeof config.getMapElement === 'function' ? config.getMapElement : function () { return null; };
  var isFullscreenCallback = typeof config.isFullscreen === 'function' ? config.isFullscreen : null;
  var toggleFullscreenCallback = typeof config.toggleFullscreen === 'function' ? config.toggleFullscreen : null;
  var onProgrammaticMove = typeof config.onProgrammaticMove === 'function' ? config.onProgrammaticMove : function () {};
  var onStateChange = typeof config.onStateChange === 'function' ? config.onStateChange : function () {};
  var timing = Object.assign({}, SCREENSAVER_DEFAULTS, config.timing || {});
  var rng = typeof config.rng === 'function' ? config.rng : Math.random;
  var geocoder = config.geocoder || createPhotoMapGeocoder({
    window: win,
    fetchImpl: config.fetchImpl || (win && typeof win.fetch === 'function' ? win.fetch.bind(win) : null),
  });

  var setTimer = win && typeof win.setTimeout === 'function' ? win.setTimeout.bind(win) : setTimeout;
  var clearTimer = win && typeof win.clearTimeout === 'function' ? win.clearTimeout.bind(win) : clearTimeout;

  var active = false;
  var paused = false;
  var hiddenPaused = false;
  var runToken = 0;
  var stepTimer = null;
  var hudTimer = null;
  var outgoingCleanupTimer = null;
  var beaconAnimFrame = null;
  var beaconAnimGeneration = 0;
  var abortController = null;

  var recentPinOrder = [];
  var recentPinSet = new Set();
  var recentBurstTimestamps = [];
  var travelHeadingDeg = null;
  var nextDirectionDeg = null;
  var beaconArrowMode = 'arrive';
  var initialRandomArriveAngleDeg = null;
  var previousDifferentCoords = null;
  var slideStartedAtMs = 0;
  var slideRemainingMs = 0;
  var currentPin = null;
  var currentPinCoords = null;
  var currentSlides = [];
  var currentSlideIndex = -1;
  var currentAreaLabel = '';
  var nextPinPrefetch = null;
  var preloadedSlide = null;
  var activeSlot = 0;
  var kbPresetIndex = 0;
  var cardVisible = false;
  var currentZoomLevel = SCREENSAVER_DEFAULTS.pinFocusZoomMin;
  var phase = 'idle'; // idle | flying | loading | showing | paused | empty
  var savedView = null;

  // Map overlay references
  var beaconMarker = null;
  var trailArcs = [];
  var overlayEl = null;
  var els = {};
  var boundListeners = [];

  function newAbort() {
    if (typeof AbortController === 'function') return new AbortController();
    return {signal: {aborted: false}, abort: function () { this.signal.aborted = true; }};
  }

  function clearStepTimer() {
    if (stepTimer !== null) {
      clearTimer(stepTimer);
      stepTimer = null;
    }
  }

  function cancelBeaconAnimation() {
    beaconAnimGeneration += 1;
    if (beaconAnimFrame !== null) {
      if (win && typeof win.cancelAnimationFrame === 'function') {
        win.cancelAnimationFrame(beaconAnimFrame);
      }
      beaconAnimFrame = null;
    }
  }

  function clearHudTimer() {
    if (hudTimer !== null) {
      clearTimer(hudTimer);
      hudTimer = null;
    }
  }

  function clearOutgoingCleanupTimer() {
    if (outgoingCleanupTimer !== null) {
      clearTimer(outgoingCleanupTimer);
      outgoingCleanupTimer = null;
    }
  }

  function scheduleStep(fn, delayMs) {
    clearStepTimer();
    var token = runToken;
    stepTimer = setTimer(function () {
      stepTimer = null;
      if (!active || paused || hiddenPaused || token !== runToken) return;
      fn();
    }, Math.max(0, Number(delayMs) || 0));
  }

  function notifyState() {
    onStateChange(getState());
  }

  function createImageInstance() {
    if (typeof config.imageFactory === 'function') return config.imageFactory();
    // Create a real DOM <img> element so the exact decoded node can be mounted
    // directly into the showcase slot without triggering a second HTTP fetch or
    // briefly flashing a stale image from a reused <img> element.
    if (doc && typeof doc.createElement === 'function' && win && typeof win.HTMLImageElement === 'function') {
      var imgEl = doc.createElement('img');
      if (imgEl instanceof win.HTMLImageElement) return imgEl;
    }
    if (win && typeof win.Image === 'function') return new win.Image();
    if (doc && typeof doc.createElement === 'function') return doc.createElement('img');
    return null;
  }

  function preloadImageUrl(url, signal, timeoutMs) {
    if (!url) return Promise.resolve({ok: false, url: '', img: null});
    var image = createImageInstance();
    if (!image) return Promise.resolve({ok: true, url: url, img: null});
    if (image.className !== undefined) image.className = 'photo-map-screensaver-slide-img';
    if (image.decoding !== undefined) image.decoding = 'async';
    return new Promise(function (resolve) {
      var settled = false;
      var timer = null;
      var onAbort = null;
      function finish(ok) {
        if (settled) return;
        settled = true;
        if (timer !== null) clearTimer(timer);
        if (onAbort && signal && typeof signal.removeEventListener === 'function') {
          signal.removeEventListener('abort', onAbort);
        }
        image.onload = null;
        image.onerror = null;
        if (!ok) {
          try { image.src = ''; } catch (_e) {}
          resolve({ok: false, url: '', img: null});
          return;
        }
        resolve({ok: true, url: url, img: image});
      }
      function verifyAndFinish() {
        if (typeof image.naturalWidth === 'number' && image.naturalWidth <= 0) {
          finish(false);
          return;
        }
        finish(true);
      }
      image.onload = function () {
        if (typeof image.decode === 'function') {
          image.decode().then(verifyAndFinish, verifyAndFinish);
        } else {
          verifyAndFinish();
        }
      };
      image.onerror = function () { finish(false); };
      if (signal) {
        if (signal.aborted) return finish(false);
        if (typeof signal.addEventListener === 'function') {
          onAbort = function () { finish(false); };
          signal.addEventListener('abort', onAbort, {once: true});
        }
      }
      if (timeoutMs > 0) {
        timer = setTimer(function () { finish(false); }, timeoutMs);
      }
      image.src = url;
    });
  }

  async function preloadSlideMedia(item, signal) {
    var urls = buildScreensaverSlideUrls(item);
    if (!urls.primaryUrl) return {ok: false, url: '', img: null, mediaKind: urls.mediaKind};
    var primary = await preloadImageUrl(urls.primaryUrl, signal, timing.imagePreloadTimeoutMs);
    if (primary.ok) return {ok: true, url: urls.primaryUrl, img: primary.img, mediaKind: urls.mediaKind};
    if (signal && signal.aborted) return {ok: false, url: '', img: null, mediaKind: urls.mediaKind};
    if (urls.fallbackUrl) {
      var fallback = await preloadImageUrl(urls.fallbackUrl, signal, timing.imagePreloadTimeoutMs);
      if (fallback.ok) return {ok: true, url: urls.fallbackUrl, img: fallback.img, mediaKind: urls.mediaKind};
    }
    return {ok: false, url: '', img: null, mediaKind: urls.mediaKind};
  }

  function ensureOverlay() {
    var host = getMapElement();
    if (!host || !doc || typeof doc.createElement !== 'function') return null;
    if (overlayEl && overlayEl.parentNode === host) return overlayEl;
    if (overlayEl && overlayEl.parentNode) overlayEl.parentNode.removeChild(overlayEl);

    var root = doc.createElement('div');
    root.className = 'photo-map-screensaver-overlay';
    root.setAttribute('aria-label', 'Photo Map screen saver');
    root.innerHTML =
      '<div class="photo-map-screensaver-vignette" aria-hidden="true"></div>' +
      '<div class="photo-map-screensaver-flight-banner" data-ss-flight-banner="true" aria-live="polite">' +
        '<span class="photo-map-screensaver-flight-icon" aria-hidden="true">&#9992;</span>' +
        '<span class="photo-map-screensaver-flight-text" data-ss-flight-text="true"></span>' +
      '</div>' +
      '<div class="photo-map-screensaver-hud" data-ss-hud="true">' +
        '<span class="photo-map-screensaver-paused-pill" data-ss-paused-pill="true" hidden>Paused</span>' +
        '<button type="button" class="photo-map-screensaver-hud-btn" data-ss-action="pause" aria-label="Pause screen saver">Pause</button>' +
        '<button type="button" class="photo-map-screensaver-hud-btn" data-ss-action="next-photo" aria-label="Next photo">Next photo</button>' +
        '<button type="button" class="photo-map-screensaver-hud-btn" data-ss-action="next-pin" aria-label="Next location">Next place</button>' +
        '<button type="button" class="photo-map-screensaver-hud-btn" data-ss-action="fullscreen" aria-label="Toggle fullscreen">Fullscreen</button>' +
        '<button type="button" class="photo-map-screensaver-hud-btn photo-map-screensaver-hud-exit" data-ss-action="exit" aria-label="Exit screen saver">Exit</button>' +
      '</div>' +
      '<div class="photo-map-screensaver-stage" data-ss-stage="true">' +
        '<div class="photo-map-screensaver-card" data-ss-card="true">' +
          '<div class="photo-map-screensaver-media" data-ss-media="true">' +
            '<div class="photo-map-screensaver-slide-layer" data-ss-slot="0"></div>' +
            '<div class="photo-map-screensaver-slide-layer" data-ss-slot="1"></div>' +
            '<span class="photo-map-screensaver-video-badge" data-ss-video-badge="true" hidden>&#9654; Video poster</span>' +
          '</div>' +
          '<div class="photo-map-screensaver-caption" data-ss-caption="true">' +
            '<div class="photo-map-screensaver-caption-main">' +
              '<div class="photo-map-screensaver-location" data-ss-location="true">' +
                '<span class="photo-map-screensaver-location-pin" aria-hidden="true">&#9679;</span>' +
                '<span class="photo-map-screensaver-location-text" data-ss-location-text="true"></span>' +
              '</div>' +
              '<div class="photo-map-screensaver-date" data-ss-date="true"></div>' +
            '</div>' +
            '<div class="photo-map-screensaver-caption-meta">' +
              '<span class="photo-map-screensaver-coords" data-ss-coords="true"></span>' +
              '<div class="photo-map-screensaver-dots" data-ss-dots="true" aria-hidden="true"></div>' +
            '</div>' +
          '</div>' +
          '<div class="photo-map-screensaver-progress-track" aria-hidden="true">' +
            '<div class="photo-map-screensaver-progress-bar" data-ss-progress="true"></div>' +
          '</div>' +
        '</div>' +
      '</div>' +
      '<div class="photo-map-screensaver-empty" data-ss-empty="true" hidden>' +
        'Waiting for geotagged photos on the map&hellip;' +
      '</div>';

    host.appendChild(root);
    overlayEl = root;
    els = {
      root: root,
      flightBanner: root.querySelector('[data-ss-flight-banner]'),
      flightText: root.querySelector('[data-ss-flight-text]'),
      hud: root.querySelector('[data-ss-hud]'),
      pausedPill: root.querySelector('[data-ss-paused-pill]'),
      pauseBtn: root.querySelector('[data-ss-action="pause"]'),
      nextPhotoBtn: root.querySelector('[data-ss-action="next-photo"]'),
      nextPinBtn: root.querySelector('[data-ss-action="next-pin"]'),
      fullscreenBtn: root.querySelector('[data-ss-action="fullscreen"]'),
      exitBtn: root.querySelector('[data-ss-action="exit"]'),
      stage: root.querySelector('[data-ss-stage]'),
      card: root.querySelector('[data-ss-card]'),
      slots: [
        root.querySelector('[data-ss-slot="0"]'),
        root.querySelector('[data-ss-slot="1"]'),
      ],
      videoBadge: root.querySelector('[data-ss-video-badge]'),
      caption: root.querySelector('[data-ss-caption]'),
      locationText: root.querySelector('[data-ss-location-text]'),
      date: root.querySelector('[data-ss-date]'),
      coords: root.querySelector('[data-ss-coords]'),
      dots: root.querySelector('[data-ss-dots]'),
      progress: root.querySelector('[data-ss-progress]'),
      empty: root.querySelector('[data-ss-empty]'),
    };
    bindHudActions();
    return overlayEl;
  }

  function removeOverlay() {
    if (overlayEl && overlayEl.parentNode) {
      overlayEl.parentNode.removeChild(overlayEl);
    }
    overlayEl = null;
    els = {};
  }

  function showHudBriefly() {
    if (!els.hud) return;
    els.hud.classList.add('is-visible');
    clearHudTimer();
    if (paused) return;
    hudTimer = setTimer(function () {
      hudTimer = null;
      if (els.hud && !paused) els.hud.classList.remove('is-visible');
    }, timing.hudIdleHideMs);
  }

  function updateHudButtons() {
    if (els.pauseBtn) {
      els.pauseBtn.textContent = paused ? 'Resume' : 'Pause';
      els.pauseBtn.setAttribute('aria-label', paused ? 'Resume screen saver' : 'Pause screen saver');
    }
    if (els.pausedPill) {
      els.pausedPill.hidden = !paused;
    }
    if (els.nextPhotoBtn) {
      els.nextPhotoBtn.disabled = currentSlides.length <= 1;
    }
    if (els.fullscreenBtn) {
      var isFs = isFullscreenCallback
        ? Boolean(isFullscreenCallback())
        : Boolean(doc && (doc.fullscreenElement || doc.webkitFullscreenElement));
      els.fullscreenBtn.textContent = isFs ? 'Exit full screen' : 'Full screen';
      els.fullscreenBtn.setAttribute('aria-label', isFs ? 'Exit full screen' : 'Enter full screen');
    }
  }

  function toggleFullscreen() {
    if (toggleFullscreenCallback) {
      toggleFullscreenCallback();
      updateHudButtons();
      return;
    }
    var mapEl = getMapElement() || getPaneElement();
    if (!doc || !mapEl) return;
    try {
      if (doc.fullscreenElement && typeof doc.exitFullscreen === 'function') {
        void doc.exitFullscreen();
      } else if (typeof mapEl.requestFullscreen === 'function') {
        void mapEl.requestFullscreen();
      }
    } catch (_error) {}
  }

  function bindHudActions() {
    if (!els.hud) return;
    els.hud.addEventListener('click', function (event) {
      var btn = event.target && typeof event.target.closest === 'function'
        ? event.target.closest('[data-ss-action]') : null;
      if (!btn) return;
      event.stopPropagation();
      var action = btn.getAttribute('data-ss-action');
      showHudBriefly();
      if (action === 'pause') togglePause();
      else if (action === 'next-photo') skipToNextSlide();
      else if (action === 'next-pin') skipToNextPin();
      else if (action === 'fullscreen') toggleFullscreen();
      else if (action === 'exit') stop();
    });
  }

  function addListener(target, type, handler, opts) {
    if (!target || typeof target.addEventListener !== 'function') return;
    target.addEventListener(type, handler, opts);
    boundListeners.push({target: target, type: type, handler: handler, opts: opts});
  }

  function clearListeners() {
    boundListeners.forEach(function (entry) {
      if (entry.target && typeof entry.target.removeEventListener === 'function') {
        entry.target.removeEventListener(entry.type, entry.handler, entry.opts);
      }
    });
    boundListeners = [];
  }

  function clearMapDecorations() {
    cancelBeaconAnimation();
    var ctrl = getMapController();
    var map = ctrl && ctrl.map;
    if (beaconMarker && map && typeof map.removeLayer === 'function') {
      try { map.removeLayer(beaconMarker); } catch (_e) {}
    }
    beaconMarker = null;
    trailArcs.forEach(function (arc) {
      if (map && typeof map.removeLayer === 'function') {
        try { map.removeLayer(arc); } catch (_e) {}
      }
    });
    trailArcs = [];
  }

  function updateBeaconDirection(directionDeg, mode) {
    nextDirectionDeg = Number.isFinite(Number(directionDeg))
      ? ((Number(directionDeg) % 360) + 360) % 360 : null;
    beaconArrowMode = mode === 'depart' ? 'depart' : 'arrive';
    if (!beaconMarker) return;
    var markerEl = typeof beaconMarker.getElement === 'function' ? beaconMarker.getElement() : null;
    var arrowWrap = markerEl && typeof markerEl.querySelector === 'function'
      ? markerEl.querySelector('[data-ss-beacon-arrow]') : null;
    if (arrowWrap) {
      if (typeof arrowWrap.setAttribute === 'function') {
        arrowWrap.setAttribute('data-ss-beacon-mode', beaconArrowMode);
      }
      if (arrowWrap.classList) {
        arrowWrap.classList.toggle('photo-map-screensaver-beacon-mode-arrive', beaconArrowMode === 'arrive');
        arrowWrap.classList.toggle('photo-map-screensaver-beacon-mode-depart', beaconArrowMode === 'depart');
      }
      if (nextDirectionDeg !== null) {
        arrowWrap.style.transform = 'rotate(' + (Math.round(nextDirectionDeg * 10) / 10) + 'deg)';
        if (arrowWrap.classList) arrowWrap.classList.add('is-visible');
      } else if (arrowWrap.classList) {
        arrowWrap.classList.remove('is-visible');
      }
    }
  }

  function updateBeacon(coords, directionDeg, mode) {
    cancelBeaconAnimation();
    var ctrl = getMapController();
    var map = ctrl && ctrl.map;
    var L = ctrl && typeof ctrl.getLeaflet === 'function' ? ctrl.getLeaflet() : (win && win.L);
    if (!map || !L || typeof L.marker !== 'function' || typeof L.divIcon !== 'function') return;
    if (beaconMarker && typeof map.removeLayer === 'function') {
      try { map.removeLayer(beaconMarker); } catch (_e) {}
      beaconMarker = null;
    }
    if (!coords) return;
    var angle = Number.isFinite(Number(directionDeg))
      ? ((Number(directionDeg) % 360) + 360) % 360 : nextDirectionDeg;
    nextDirectionDeg = Number.isFinite(Number(angle)) ? Number(angle) : null;
    beaconArrowMode = mode === 'depart' ? 'depart' : 'arrive';
    beaconMarker = L.marker([coords.lat, coords.lng], {
      interactive: false,
      keyboard: false,
      zIndexOffset: 5000,
      icon: L.divIcon({
        className: 'photo-map-screensaver-beacon-icon',
        html: createBeaconHtml(nextDirectionDeg, beaconArrowMode),
        iconSize: [164, 164],
        iconAnchor: [82, 82],
      }),
    });
    if (typeof beaconMarker.addTo === 'function') beaconMarker.addTo(map);
  }

  function animateBeaconTo(fromCoords, toCoords, durationMs, arriveAngleDeg, token) {
    if (!toCoords) return;
    if (!beaconMarker || !fromCoords || typeof beaconMarker.setLatLng !== 'function') {
      updateBeacon(toCoords, arriveAngleDeg, 'arrive');
      return;
    }
    cancelBeaconAnimation();
    updateBeaconDirection(arriveAngleDeg, 'arrive');
    var totalMs = Math.max(0, Number(durationMs) || 0);
    if (totalMs <= 0 || !win || typeof win.requestAnimationFrame !== 'function') {
      beaconMarker.setLatLng([toCoords.lat, toCoords.lng]);
      return;
    }
    var animGen = beaconAnimGeneration;
    var nowFn = win.performance && typeof win.performance.now === 'function'
      ? function () { return win.performance.now(); }
      : function () { return Date.now(); };
    var startTime = nowFn();

    function step() {
      if (!active || token !== runToken || animGen !== beaconAnimGeneration || !beaconMarker) {
        beaconAnimFrame = null;
        return;
      }
      var elapsed = nowFn() - startTime;
      var rawT = Math.max(0, Math.min(1, elapsed / totalMs));
      // Smooth cubic ease-in-out matching Leaflet flyTo feel.
      var easedT = rawT < 0.5
        ? 4 * rawT * rawT * rawT
        : 1 - Math.pow(-2 * rawT + 2, 3) / 2;
      var pos = sampleFlightArcPoint(fromCoords, toCoords, easedT);
      if (pos) {
        beaconMarker.setLatLng(pos);
      }
      if (rawT < 1) {
        beaconAnimFrame = win.requestAnimationFrame(step);
      } else {
        beaconAnimFrame = null;
        beaconMarker.setLatLng([toCoords.lat, toCoords.lng]);
      }
    }
    beaconAnimFrame = win.requestAnimationFrame(step);
  }

  function resolveFallbackArriveAngle() {
    if (!Number.isFinite(initialRandomArriveAngleDeg)) {
      initialRandomArriveAngleDeg = Math.floor(rng() * 360);
    }
    return initialRandomArriveAngleDeg;
  }

  function applyBeaconArrowForSlide() {
    var arrowState = computeBeaconArrowState({
      currentCoords: currentPinCoords,
      previousDifferentCoords: previousDifferentCoords,
      fallbackAngleDeg: resolveFallbackArriveAngle(),
    });
    updateBeaconDirection(arrowState.angleDeg, arrowState.mode);
    return arrowState;
  }

  function armSlideDwellTimers(dwellMs) {
    clearStepTimer();
    var duration = Math.max(0, Number(dwellMs) || 0);
    slideStartedAtMs = Date.now();
    slideRemainingMs = duration;

    applyBeaconArrowForSlide();

    scheduleStep(function () {
      if (currentSlideIndex + 1 < currentSlides.length) {
        void showSlideAtIndex(currentSlideIndex + 1, runToken);
      } else {
        void visitNextPin(0);
      }
    }, duration);
  }

  function addFlightArc(fromCoords, toCoords) {
    var ctrl = getMapController();
    var map = ctrl && ctrl.map;
    var L = ctrl && typeof ctrl.getLeaflet === 'function' ? ctrl.getLeaflet() : (win && win.L);
    if (!fromCoords || !toCoords || !map || !L || typeof L.polyline !== 'function') return;
    var points = buildFlightArcPoints(fromCoords, toCoords, 28);
    if (points.length < 2) return;
    var isDark = Boolean(ctrl && typeof ctrl.isDarkMode === 'function' && ctrl.isDarkMode());
    var arcColor = isDark ? '#5cc8ff' : '#1565d8';
    // Fade older arcs to subtle history traces.
    trailArcs.forEach(function (arc) {
      if (typeof arc.setStyle === 'function') {
        arc.setStyle({opacity: isDark ? 0.22 : 0.30, weight: 1.8, dashArray: '4 8', color: arcColor});
      }
    });
    var arc = L.polyline(points, {
      color: arcColor,
      weight: 2.6,
      opacity: isDark ? 0.78 : 0.85,
      dashArray: '6 8',
      interactive: false,
      noClip: true,
      smoothFactor: 0,
      className: 'photo-map-screensaver-flight-arc',
    });
    if (typeof arc.addTo === 'function') arc.addTo(map);
    trailArcs.push(arc);
    while (trailArcs.length > timing.maxTrailArcs) {
      var oldest = trailArcs.shift();
      if (oldest && typeof map.removeLayer === 'function') {
        try { map.removeLayer(oldest); } catch (_e) {}
      }
    }
  }

  function setFlightBanner(text) {
    if (!els.flightBanner || !els.flightText) return;
    if (text) {
      els.flightText.textContent = text;
      els.flightBanner.classList.add('is-visible');
    } else {
      els.flightBanner.classList.remove('is-visible');
    }
  }

  function setCardVisible(visible) {
    cardVisible = Boolean(visible);
    if (!els.card) return;
    els.card.classList.toggle('is-visible', cardVisible);
  }

  function clearSlotChildren(slot) {
    if (!slot) return;
    if (typeof slot.replaceChildren === 'function') {
      slot.replaceChildren();
      return;
    }
    while (slot.firstChild && typeof slot.removeChild === 'function') {
      slot.removeChild(slot.firstChild);
    }
    if (Array.isArray(slot.children)) slot.children.length = 0;
  }

  function clearActiveSlides() {
    clearOutgoingCleanupTimer();
    if (!els.slots) return;
    els.slots.forEach(function (slot) {
      if (!slot) return;
      if (slot.classList) slot.classList.remove('is-active');
      clearSlotChildren(slot);
    });
  }

  function sleepMs(ms, token) {
    return new Promise(function (resolve) {
      var delay = Math.max(0, Number(ms) || 0);
      if (delay <= 0) return resolve();
      var timer = setTimer(function () {
        resolve();
      }, delay);
      var signal = abortController && abortController.signal;
      if (signal && typeof signal.addEventListener === 'function') {
        signal.addEventListener('abort', function () {
          clearTimer(timer);
          resolve();
        }, {once: true});
      }
      if (!active || token !== runToken) {
        clearTimer(timer);
        resolve();
      }
    });
  }

  function updateCaption(item, areaLabel, slideIndex, totalSlides) {
    var dateInfo = formatScreensaverDate(item);
    var coords = itemCoordinates(item) || currentPinCoords;
    var coordsText = coords ? formatPhotoMapCoordinates(coords.lat, coords.lng) : '';
    var resolvedArea = areaLabel || coordsText;
    if (els.locationText) {
      els.locationText.textContent = resolvedArea;
    }
    if (els.date) {
      els.date.textContent = dateInfo.primary || '';
      els.date.hidden = !dateInfo.primary;
    }
    if (els.coords) {
      // Avoid repeating coordinates verbatim when area fell back to coordinates.
      els.coords.textContent = resolvedArea && resolvedArea === coordsText ? '' : coordsText;
    }
    if (els.videoBadge) {
      els.videoBadge.hidden = itemMediaKind(item) !== 'video';
    }
    if (els.dots) {
      if (totalSlides > 1) {
        var dotsHtml = '';
        for (var i = 0; i < totalSlides; i += 1) {
          dotsHtml += '<span class="photo-map-screensaver-dot-pill' +
            (i === slideIndex ? ' is-active' : '') + '"></span>';
        }
        els.dots.innerHTML = dotsHtml;
        els.dots.hidden = false;
      } else {
        els.dots.innerHTML = '';
        els.dots.hidden = true;
      }
    }
    if (els.caption) {
      els.caption.classList.remove('is-revealed');
      void els.caption.offsetWidth;
      els.caption.classList.add('is-revealed');
    }
  }

  function restartProgressBar(durationMs) {
    if (!els.progress) return;
    els.progress.style.transition = 'none';
    els.progress.style.transform = 'scaleX(0)';
    void els.progress.offsetWidth;
    els.progress.style.transition = 'transform ' + Math.max(200, durationMs) + 'ms linear';
    els.progress.style.transform = 'scaleX(1)';
  }

  function pauseProgressBar() {
    if (!els.progress) return;
    els.progress.style.transition = 'none';
  }

  function swapSlideImage(loadedImg, url, altText) {
    if (!els.slots) return;
    clearOutgoingCleanupTimer();
    var nextSlot = activeSlot === 0 ? 1 : 0;
    var incomingSlot = els.slots[nextSlot];
    var outgoingSlot = els.slots[activeSlot];
    if (!incomingSlot) return;

    // Remove any prior child from the incoming slot and mount the exact
    // already-decoded <img> element so a stale photo can NEVER appear and the
    // browser does not issue a duplicate network fetch for no-store /file URLs.
    clearSlotChildren(incomingSlot);
    var imgNode = null;
    if (loadedImg && typeof incomingSlot.appendChild === 'function' &&
        (loadedImg.nodeType === 1 || typeof loadedImg.tagName === 'string')) {
      imgNode = loadedImg;
      imgNode.className = 'photo-map-screensaver-slide-img';
      imgNode.alt = altText || 'Photo Map memory';
    } else if (doc && typeof doc.createElement === 'function') {
      imgNode = doc.createElement('img');
      imgNode.className = 'photo-map-screensaver-slide-img';
      imgNode.alt = altText || 'Photo Map memory';
      imgNode.src = url || '';
    }
    if (imgNode && typeof incomingSlot.appendChild === 'function') {
      incomingSlot.appendChild(imgNode);
    }

    kbPresetIndex = (kbPresetIndex + 1) % 4;
    incomingSlot.className = 'photo-map-screensaver-slide-layer photo-map-screensaver-kb-' + (kbPresetIndex + 1);
    void incomingSlot.offsetWidth;
    incomingSlot.classList.add('is-active');
    if (outgoingSlot) {
      outgoingSlot.classList.remove('is-active');
      var slotToClean = outgoingSlot;
      var tokenAtSwap = runToken;
      outgoingCleanupTimer = setTimer(function () {
        outgoingCleanupTimer = null;
        if (tokenAtSwap === runToken && !slotToClean.classList.contains('is-active')) {
          clearSlotChildren(slotToClean);
        }
      }, 1300);
    }
    activeSlot = nextSlot;
  }

  function readCurrentPins() {
    var ctrl = getMapController();
    if (!ctrl || typeof ctrl.getMarkerItems !== 'function') return [];
    return ctrl.getMarkerItems() || [];
  }

  function recordVisitedPin(pin) {
    var path = itemSourcePath(pin);
    if (!path) return;
    if (recentPinSet.has(path)) return;
    recentPinSet.add(path);
    recentPinOrder.push(path);
    var limit = Math.max(1, Number(timing.recentHistoryLimit) || SCREENSAVER_DEFAULTS.recentHistoryLimit);
    while (recentPinOrder.length > limit) {
      var evicted = recentPinOrder.shift();
      recentPinSet.delete(evicted);
    }
  }

  function recordBurstTimestamp(item) {
    var ts = itemTimestampMs(item);
    if (ts === null) return;
    var burstWindowMs = Number.isFinite(Number(timing.temporalBurstWindowMs))
      ? Math.max(0, Number(timing.temporalBurstWindowMs)) : SCREENSAVER_DEFAULTS.temporalBurstWindowMs;
    if (isTimestampInTemporalBurst(ts, recentBurstTimestamps, burstWindowMs)) return;
    recentBurstTimestamps.push(ts);
    var limit = Math.max(1, Number(timing.recentHistoryLimit) || SCREENSAVER_DEFAULTS.recentHistoryLimit);
    while (recentBurstTimestamps.length > limit) recentBurstTimestamps.shift();
  }

  function chooseNextPin() {
    var pins = readCurrentPins();
    if (!pins.length) return null;
    var pick = pickNextDirectionalPin(pins, {
      currentCoords: currentPinCoords,
      currentPinPath: currentPin ? itemSourcePath(currentPin) : '',
      headingDeg: travelHeadingDeg,
      recentPaths: recentPinSet,
      recentBurstTimestamps: recentBurstTimestamps,
      temporalBurstWindowMs: timing.temporalBurstWindowMs,
      rng: rng,
      nearbyForwardKm: timing.nearbyForwardKm,
      regionalForwardKm: timing.regionalForwardKm,
      localFallbackKm: timing.localFallbackKm,
      forwardConeHalfDeg: timing.forwardConeHalfDeg,
    });
    if (!pick || !pick.pin) return null;
    if (pick.resetRecent) {
      recentPinOrder = [];
      recentPinSet.clear();
      recentBurstTimestamps = [];
      if (currentPin) recordVisitedPin(currentPin);
    }
    travelHeadingDeg = pick.headingDeg;
    recordVisitedPin(pick.pin);
    return pick.pin;
  }

  function waitForMapTilesReady(signal) {
    var ctrl = getMapController();
    if (!ctrl || typeof ctrl.waitForTilesIdle !== 'function') return Promise.resolve(true);
    return ctrl.waitForTilesIdle(signal, timing.tileLoadTimeoutMs);
  }

  function raceWithGrace(promise, graceMs) {
    return new Promise(function (resolve) {
      var settled = false;
      var timer = setTimer(function () {
        if (!settled) { settled = true; resolve(null); }
      }, graceMs);
      Promise.resolve(promise).then(function (val) {
        if (!settled) { settled = true; clearTimer(timer); resolve(val); }
      }, function () {
        if (!settled) { settled = true; clearTimer(timer); resolve(null); }
      });
    });
  }

  function preparePinPrefetch(pin, signal) {
    if (!pin) return null;
    var coords = itemCoordinates(pin);
    var slides = selectSlidesForPin(pin, timing.maxSlidesPerPin, rng, {
      recentBurstTimestamps: recentBurstTimestamps,
      temporalBurstWindowMs: timing.temporalBurstWindowMs,
    });
    var firstSlide = slides[0] || null;
    var areaPromise = coords
      ? geocoder.resolveAreaName(coords.lat, coords.lng, signal)
      : Promise.resolve({label: '', coordinates: '', fallback: true});
    var firstMediaPromise = firstSlide
      ? preloadSlideMedia(firstSlide, signal)
      : Promise.resolve({ok: false, url: '', mediaKind: 'photo'});
    return {
      pin: pin,
      coords: coords,
      slides: slides,
      areaPromise: areaPromise,
      firstMediaPromise: firstMediaPromise,
    };
  }

  function waitForMapFlight(map, targetLatLng, targetZoom, durationSec, easeLinearity, token) {
    return new Promise(function (resolve) {
      var settled = false;
      var fallbackTimer = null;
      function done() {
        if (settled) return;
        settled = true;
        if (fallbackTimer !== null) clearTimer(fallbackTimer);
        if (map && typeof map.off === 'function') map.off('moveend', done);
        resolve();
      }
      if (!map || token !== runToken || !active) return resolve();
      onProgrammaticMove(true);
      try {
        if (typeof map.on === 'function') map.on('moveend', done);
        if (typeof map.flyTo === 'function') {
          map.flyTo(targetLatLng, targetZoom, {
            duration: durationSec,
            easeLinearity: Number.isFinite(Number(easeLinearity)) ? Number(easeLinearity) : 0.25,
            animate: true,
          });
        } else if (typeof map.setView === 'function') {
          map.setView(targetLatLng, targetZoom, {animate: false});
          done();
        } else {
          done();
        }
      } catch (_err) {
        done();
      } finally {
        onProgrammaticMove(false);
      }
      fallbackTimer = setTimer(done, Math.round(durationSec * 1000) + 900);
    });
  }

  async function resolvePreparedTargetMedia(prepared, signal, token) {
    if (!prepared || !prepared.slides || !prepared.slides.length) {
      return {ok: false, slideIndex: -1, loaded: null, resolvedArea: null};
    }
    var firstOutcome = await Promise.all([
      prepared.firstMediaPromise,
      raceWithGrace(prepared.areaPromise, 1200),
    ]);
    if (!active || paused || hiddenPaused || token !== runToken) {
      return {ok: false, slideIndex: -1, loaded: null, resolvedArea: null};
    }
    var firstLoaded = firstOutcome[0];
    var resolvedArea = firstOutcome[1];
    if (firstLoaded && firstLoaded.ok && firstLoaded.url) {
      return {ok: true, slideIndex: 0, loaded: firstLoaded, resolvedArea: resolvedArea};
    }
    for (var i = 1; i < prepared.slides.length; i += 1) {
      var candidateLoaded = await preloadSlideMedia(prepared.slides[i], signal);
      if (!active || paused || hiddenPaused || token !== runToken) {
        return {ok: false, slideIndex: -1, loaded: null, resolvedArea: null};
      }
      if (candidateLoaded && candidateLoaded.ok && candidateLoaded.url) {
        return {ok: true, slideIndex: i, loaded: candidateLoaded, resolvedArea: resolvedArea};
      }
    }
    return {ok: false, slideIndex: -1, loaded: null, resolvedArea: resolvedArea};
  }

  async function visitNextPin(attemptDepth) {
    var depth = Number(attemptDepth) || 0;
    var token = runToken;
    if (!active || paused || hiddenPaused) return;
    clearStepTimer();

    var signal = abortController && abortController.signal;
    var prepared = nextPinPrefetch;
    nextPinPrefetch = null;
    if (!prepared) {
      var nextPin = chooseNextPin();
      if (!nextPin) {
        phase = 'empty';
        setCardVisible(false);
        setFlightBanner('');
        if (els.empty) els.empty.hidden = false;
        notifyState();
        return;
      }
      prepared = preparePinPrefetch(nextPin, signal);
    }
    if (!prepared || !prepared.coords || !prepared.slides.length) {
      if (depth < 5) {
        await visitNextPin(depth + 1);
      } else {
        scheduleStep(function () { void visitNextPin(0); }, 600);
      }
      return;
    }

    if (els.empty) els.empty.hidden = true;

    // Wait until the target pin's photo is completely loaded & decoded BEFORE
    // leaving the current pin so we never jump with an unloaded image or show
    // the previous photo at the new pin.
    phase = 'loading';
    notifyState();
    var targetReady = await resolvePreparedTargetMedia(prepared, signal, token);
    if (!active || paused || hiddenPaused || token !== runToken) return;
    if (!targetReady.ok) {
      if (depth < 5) {
        await visitNextPin(depth + 1);
      } else {
        // Hard failure: never show a stale photo; leave an empty black frame.
        clearActiveSlides();
        setCardVisible(true);
        setFlightBanner('');
        scheduleStep(function () { void visitNextPin(0); }, 2500);
      }
      return;
    }

    var prevCoords = currentPinCoords;
    var firstSlideCoords = itemCoordinates(prepared.slides[targetReady.slideIndex]) || prepared.coords;
    var nextCoords = firstSlideCoords;
    var distanceKm = prevCoords ? haversineDistanceKm(prevCoords, nextCoords) : 0;
    var motion = prevCoords
      ? flightMotionOptions(distanceKm)
      : {durationSec: 1.6, easeLinearity: 0.28};
    var targetZoom = computeTargetZoomForPin(prepared.pin, {
      distanceKm: distanceKm,
      allPins: readCurrentPins(),
      pinFocusZoomMin: timing.pinFocusZoomMin,
      pinFocusZoomMax: timing.pinFocusZoomMax,
    });
    currentZoomLevel = targetZoom;

    // Smoothly fade out and clear the old photo card before flying to the new pin.
    if (cardVisible) {
      setCardVisible(false);
      await sleepMs(timing.fadeOutBeforeFlightMs, token);
      if (!active || paused || hiddenPaused || token !== runToken) return;
    }
    clearActiveSlides();

    phase = 'flying';
    notifyState();

    var resolvedAreaLabel = (targetReady.resolvedArea && targetReady.resolvedArea.label) ||
      geocoder.getCachedAreaName(nextCoords.lat, nextCoords.lng) || '';
    var distanceLabel = prevCoords ? formatFlightDistance(distanceKm) : '';
    if (resolvedAreaLabel && (!targetReady.resolvedArea || !targetReady.resolvedArea.fallback)) {
      setFlightBanner(distanceLabel ? (resolvedAreaLabel + ' \u00B7 ' + distanceLabel) : resolvedAreaLabel);
    } else if (distanceLabel) {
      setFlightBanner('Gliding ' + distanceLabel + '\u2026');
    } else {
      setFlightBanner('Exploring Photo Map\u2026');
    }

    if (prevCoords && haversineDistanceKm(prevCoords, nextCoords) > DIFFERENT_LOCATION_THRESHOLD_KM) {
      previousDifferentCoords = prevCoords;
    }
    if (prevCoords) addFlightArc(prevCoords, nextCoords);
    var arriveAngle = (
      previousDifferentCoords &&
      haversineDistanceKm(nextCoords, previousDifferentCoords) > DIFFERENT_LOCATION_THRESHOLD_KM
    ) ? initialBearingDeg(nextCoords, previousDifferentCoords) : resolveFallbackArriveAngle();
    animateBeaconTo(prevCoords, nextCoords, Math.round(motion.durationSec * 1000), arriveAngle, token);

    var ctrl = getMapController();
    var map = ctrl && ctrl.map;
    var offsetTarget = computeOffsetTargetLatLng(map, nextCoords, targetZoom);

    await waitForMapFlight(map, offsetTarget, targetZoom, motion.durationSec, motion.easeLinearity, token);
    if (!active || paused || hiddenPaused || token !== runToken) return;
    // Ensure beacon settles cleanly on exact destination coordinates once flight finishes.
    if (beaconMarker && typeof beaconMarker.setLatLng === 'function') {
      cancelBeaconAnimation();
      beaconMarker.setLatLng([nextCoords.lat, nextCoords.lng]);
    }

    currentPin = prepared.pin;
    currentPinCoords = nextCoords;
    currentSlides = prepared.slides;
    currentSlideIndex = targetReady.slideIndex;

    // Wait for destination map tiles to finish loading before revealing the
    // new photo and starting the 30-second countdown timer.
    phase = 'loading';
    notifyState();
    await waitForMapTilesReady(signal);
    if (!active || paused || hiddenPaused || token !== runToken) return;

    currentAreaLabel = resolvedAreaLabel ||
      geocoder.getCachedAreaName(nextCoords.lat, nextCoords.lng) ||
      formatPhotoMapCoordinates(nextCoords.lat, nextCoords.lng);

    if (!targetReady.resolvedArea) {
      prepared.areaPromise.then(function (result) {
        if (!active || token !== runToken || currentPin !== prepared.pin) return;
        if (result && result.label) {
          currentAreaLabel = result.label;
          if (els.locationText) els.locationText.textContent = result.label;
          if (els.coords && result.coordinates && result.label !== result.coordinates) {
            els.coords.textContent = result.coordinates;
          }
        }
      });
    }

    setFlightBanner('');
    preloadedSlide = {index: targetReady.slideIndex, loaded: targetReady.loaded};
    await showSlideAtIndex(targetReady.slideIndex, token);
  }

  async function showSlideAtIndex(index, token) {
    if (!active || paused || hiddenPaused || token !== runToken) return;
    if (!currentSlides.length || index < 0 || index >= currentSlides.length) {
      void visitNextPin(0);
      return;
    }

    var item = currentSlides[index];
    var signal = abortController && abortController.signal;
    var loaded = null;
    if (preloadedSlide && preloadedSlide.index === index) {
      var cachedPreload = preloadedSlide;
      preloadedSlide = null;
      if (cachedPreload.loaded) {
        loaded = cachedPreload.loaded;
      } else if (cachedPreload.promise) {
        phase = 'loading';
        notifyState();
        loaded = await cachedPreload.promise;
      }
    } else {
      phase = 'loading';
      notifyState();
      loaded = await preloadSlideMedia(item, signal);
    }
    if (!active || paused || hiddenPaused || token !== runToken) return;

    if (!loaded || !loaded.ok || !loaded.url) {
      // Gracefully skip unreadable media without flashing a broken frame.
      if (index + 1 < currentSlides.length) {
        await showSlideAtIndex(index + 1, token);
      } else {
        void visitNextPin(0);
      }
      return;
    }

    // If cycling to another photo within a grouped pin whose coordinates differ
    // slightly, smoothly glide the beacon and map to that photo's exact spot.
    var slideCoords = itemCoordinates(item);
    if (slideCoords && currentPinCoords) {
      var intraDistKm = haversineDistanceKm(currentPinCoords, slideCoords);
      if (intraDistKm > DIFFERENT_LOCATION_THRESHOLD_KM) {
        previousDifferentCoords = currentPinCoords;
        var ctrl = getMapController();
        var map = ctrl && ctrl.map;
        var intraZoom = computeTargetZoomForPin(currentPin, {
          distanceKm: intraDistKm,
          allPins: readCurrentPins(),
          pinFocusZoomMin: timing.pinFocusZoomMin,
          pinFocusZoomMax: timing.pinFocusZoomMax,
        });
        currentZoomLevel = Math.max(currentZoomLevel, intraZoom);
        animateBeaconTo(currentPinCoords, slideCoords, 1400, initialBearingDeg(slideCoords, previousDifferentCoords), token);
        var intraTarget = computeOffsetTargetLatLng(map, slideCoords, currentZoomLevel);
        await waitForMapFlight(map, intraTarget, currentZoomLevel, 1.4, 0.5, token);
        if (!active || paused || hiddenPaused || token !== runToken) return;
        if (beaconMarker && typeof beaconMarker.setLatLng === 'function') {
          cancelBeaconAnimation();
          beaconMarker.setLatLng([slideCoords.lat, slideCoords.lng]);
        }
        currentPinCoords = slideCoords;
      }
    }

    // Ensure map tiles are settled before revealing and starting the dwell timer.
    await waitForMapTilesReady(signal);
    if (!active || paused || hiddenPaused || token !== runToken) return;

    currentSlideIndex = index;
    phase = 'showing';
    recordBurstTimestamp(item);
    updateHudButtons();
    swapSlideImage(loaded.img, loaded.url, item.display_name || item.name || 'Photo Map memory');
    updateCaption(item, currentAreaLabel, index, currentSlides.length);
    setCardVisible(true);
    restartProgressBar(timing.slideDurationMs);

    // Pick and warm up the next pin immediately on arrival so we already know
    // the upcoming destination and its photo/area name are preloaded before we move.
    if (!nextPinPrefetch) {
      var upcomingPin = chooseNextPin();
      if (upcomingPin) {
        nextPinPrefetch = preparePinPrefetch(upcomingPin, signal);
      }
    }

    // Also warm up the next slide within the current grouped pin.
    if (index + 1 < currentSlides.length) {
      var nextIdx = index + 1;
      var slidePromise = preloadSlideMedia(currentSlides[nextIdx], signal);
      preloadedSlide = {index: nextIdx, promise: slidePromise, loaded: null};
      slidePromise.then(function (result) {
        if (!active || !preloadedSlide || preloadedSlide.promise !== slidePromise) return;
        preloadedSlide.loaded = result;
      });
    }

    armSlideDwellTimers(timing.slideDurationMs);
    notifyState();
  }

  function transitionToNextPin() {
    if (!active || paused || hiddenPaused) return;
    void visitNextPin(0);
  }

  function skipToNextSlide() {
    if (!active || !currentSlides.length) return;
    if (paused) setPaused(false);
    clearStepTimer();
    var targetIndex = currentSlideIndex + 1;
    runToken += 1;
    if (targetIndex < currentSlides.length) {
      void showSlideAtIndex(targetIndex, runToken);
    } else {
      void visitNextPin(0);
    }
  }

  function skipToNextPin() {
    if (!active) return;
    if (paused) setPaused(false);
    clearStepTimer();
    runToken += 1;
    void visitNextPin();
  }

  function setPaused(value) {
    if (!active) return false;
    var nextPaused = Boolean(value);
    if (paused === nextPaused) return paused;
    paused = nextPaused;
    if (paused) {
      if (slideStartedAtMs > 0) {
        slideRemainingMs = Math.max(0, slideRemainingMs - (Date.now() - slideStartedAtMs));
      }
      clearStepTimer();
      pauseProgressBar();
      phase = 'paused';
      if (els.hud) els.hud.classList.add('is-visible');
    } else {
      showHudBriefly();
      if (currentSlides.length && currentSlideIndex >= 0) {
        phase = 'showing';
        var resumeMs = slideRemainingMs > 0 ? slideRemainingMs : timing.slideDurationMs;
        restartProgressBar(resumeMs);
        armSlideDwellTimers(resumeMs);
      } else {
        void visitNextPin();
      }
    }
    updateHudButtons();
    notifyState();
    return paused;
  }

  function togglePause() {
    return setPaused(!paused);
  }

  function bindActiveListeners() {
    clearListeners();
    var host = getMapElement();
    if (host) {
      addListener(host, 'mousemove', showHudBriefly, {passive: true});
      addListener(host, 'touchstart', showHudBriefly, {passive: true});
    }
    if (doc) {
      addListener(doc, 'keydown', function (event) {
        if (!active) return;
        var target = event.target;
        var tag = target && target.tagName ? String(target.tagName).toUpperCase() : '';
        if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
        if (event.key === 'Escape') {
          var inFs = isFullscreenCallback
            ? Boolean(isFullscreenCallback())
            : Boolean(doc && (doc.fullscreenElement || doc.webkitFullscreenElement));
          if (inFs) return;
          event.preventDefault();
          stop();
        } else if (event.key === ' ') {
          event.preventDefault();
          togglePause();
        } else if (event.key === 'ArrowRight') {
          event.preventDefault();
          skipToNextSlide();
        } else if (event.key === 'ArrowDown' || event.key === 'n' || event.key === 'N') {
          event.preventDefault();
          skipToNextPin();
        }
      });
      addListener(doc, 'visibilitychange', function () {
        if (!active) return;
        if (doc.hidden) {
          hiddenPaused = true;
          if (slideStartedAtMs > 0) {
            slideRemainingMs = Math.max(0, slideRemainingMs - (Date.now() - slideStartedAtMs));
          }
          clearStepTimer();
          pauseProgressBar();
        } else if (hiddenPaused) {
          hiddenPaused = false;
          if (!paused) {
            if (currentSlides.length && currentSlideIndex >= 0) {
              var resumeMs = slideRemainingMs > 0 ? slideRemainingMs : timing.slideDurationMs;
              restartProgressBar(resumeMs);
              armSlideDwellTimers(resumeMs);
            } else {
              void visitNextPin();
            }
          }
        }
      });
      addListener(doc, 'fullscreenchange', function () {
        updateHudButtons();
        var ctrl = getMapController();
        if (ctrl && typeof ctrl.invalidateSize === 'function') ctrl.invalidateSize();
      });
    }
  }

  function start() {
    if (active) return true;
    var ctrl = getMapController();
    var map = ctrl && ctrl.map;
    if (!ctrl || !map) return false;

    active = true;
    paused = false;
    hiddenPaused = Boolean(doc && doc.hidden);
    runToken += 1;
    abortController = newAbort();
    recentPinOrder = [];
    recentPinSet.clear();
    recentBurstTimestamps = [];
    travelHeadingDeg = null;
    nextDirectionDeg = null;
    beaconArrowMode = 'arrive';
    initialRandomArriveAngleDeg = null;
    previousDifferentCoords = null;
    slideStartedAtMs = 0;
    slideRemainingMs = 0;
    currentPin = null;
    currentPinCoords = null;
    currentSlides = [];
    currentSlideIndex = -1;
    currentAreaLabel = '';
    nextPinPrefetch = null;
    preloadedSlide = null;

    if (typeof map.getCenter === 'function' && typeof map.getZoom === 'function') {
      var c = map.getCenter();
      savedView = c && Number.isFinite(c.lat) && Number.isFinite(c.lng)
        ? {lat: c.lat, lng: c.lng, zoom: map.getZoom()} : null;
    } else {
      savedView = null;
    }
    if (typeof map.closePopup === 'function') {
      try { map.closePopup(); } catch (_e) {}
    }

    var pane = getPaneElement();
    if (pane && pane.classList) pane.classList.add('photo-map-screensaver-active');

    ensureOverlay();
    bindActiveListeners();
    updateHudButtons();
    showHudBriefly();
    if (typeof ctrl.invalidateSize === 'function') ctrl.invalidateSize();

    notifyState();
    if (!hiddenPaused) void visitNextPin();
    return true;
  }

  function stop() {
    if (!active) return false;
    active = false;
    paused = false;
    hiddenPaused = false;
    phase = 'idle';
    runToken += 1;
    clearStepTimer();
    clearHudTimer();
    clearOutgoingCleanupTimer();
    if (abortController) abortController.abort();
    abortController = null;
    clearListeners();
    clearMapDecorations();
    removeOverlay();

    var pane = getPaneElement();
    if (pane && pane.classList) pane.classList.remove('photo-map-screensaver-active');

    var ctrl = getMapController();
    if (ctrl) {
      var map = ctrl.map;
      if (map && typeof map.stop === 'function') {
        try { map.stop(); } catch (_e) {}
      }
      if (savedView && map && typeof map.setView === 'function') {
        onProgrammaticMove(true);
        try {
          map.setView([savedView.lat, savedView.lng], savedView.zoom, {animate: false});
        } finally {
          onProgrammaticMove(false);
        }
      }
      if (typeof ctrl.invalidateSize === 'function') ctrl.invalidateSize();
    }

    savedView = null;
    cardVisible = false;
    currentZoomLevel = SCREENSAVER_DEFAULTS.pinFocusZoomMin;
    recentPinOrder = [];
    recentPinSet.clear();
    recentBurstTimestamps = [];
    travelHeadingDeg = null;
    nextDirectionDeg = null;
    beaconArrowMode = 'arrive';
    initialRandomArriveAngleDeg = null;
    previousDifferentCoords = null;
    slideStartedAtMs = 0;
    slideRemainingMs = 0;
    currentPin = null;
    currentPinCoords = null;
    currentSlides = [];
    currentSlideIndex = -1;
    currentAreaLabel = '';
    nextPinPrefetch = null;
    preloadedSlide = null;

    notifyState();
    return true;
  }

  function onPinsUpdated() {
    if (!active) return;
    nextPinPrefetch = null;
    if (phase === 'empty' && readCurrentPins().length > 0 && !paused && !hiddenPaused) {
      void visitNextPin();
    }
  }

  function getState() {
    var currentSlide = currentSlideIndex >= 0 && currentSlideIndex < currentSlides.length
      ? currentSlides[currentSlideIndex] : null;
    return {
      active: active,
      paused: paused,
      phase: phase,
      pinCount: readCurrentPins().length,
      travelHeadingDeg: travelHeadingDeg,
      nextDirectionDeg: nextDirectionDeg,
      beaconArrowMode: beaconArrowMode,
      visitedCount: recentPinSet.size,
      currentPinPath: currentPin ? itemSourcePath(currentPin) : '',
      currentSlidePath: currentSlide ? itemSourcePath(currentSlide) : '',
      currentSlideIndex: currentSlideIndex,
      currentSlideCount: currentSlides.length,
      currentAreaLabel: currentAreaLabel,
      currentDateLabel: currentSlide ? formatScreensaverDate(currentSlide).primary : '',
    };
  }

  return {
    start: start,
    stop: stop,
    toggle: function () { return active ? stop() : start(); },
    pause: function () { return setPaused(true); },
    resume: function () { return setPaused(false); },
    togglePause: togglePause,
    nextSlide: skipToNextSlide,
    nextPin: skipToNextPin,
    onPinsUpdated: onPinsUpdated,
    syncFullscreenUi: updateHudButtons,
    isActive: function () { return active; },
    isPaused: function () { return paused; },
    getState: getState,
  };
}
