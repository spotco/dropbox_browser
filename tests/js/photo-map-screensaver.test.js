const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href);
}

function makeFakeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...names) { names.forEach((n) => set.add(n)); },
    remove(...names) { names.forEach((n) => set.delete(n)); },
    toggle(name, force) {
      if (force === undefined) {
        if (set.has(name)) { set.delete(name); return false; }
        set.add(name); return true;
      }
      if (force) set.add(name); else set.delete(name);
      return Boolean(force);
    },
    contains(name) { return set.has(name); },
    toArray() { return Array.from(set); },
  };
}

function makeFakeElement(tag = "div") {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  const el = {
    tagName: tag.toUpperCase(),
    className: "",
    classList: makeFakeClassList(),
    style: {},
    hidden: false,
    disabled: false,
    textContent: "",
    offsetWidth: 100,
    parentNode: null,
    children,
    setAttribute(name, value) { attrs.set(name, String(value)); },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    dispatch(type, event = {}) {
      (listeners.get(type) || []).slice().forEach((fn) => fn(event));
    },
    appendChild(child) {
      child.parentNode = el;
      children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = children.indexOf(child);
      if (idx >= 0) children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    querySelector(selector) {
      if (el._named && el._named[selector]) return el._named[selector];
      return null;
    },
  };
  Object.defineProperty(el, "innerHTML", {
    get() { return el._innerHTML || ""; },
    set(html) {
      el._innerHTML = String(html || "");
      // Provide lightweight queryable sub-elements for the screensaver overlay.
      if (el._innerHTML.includes("data-ss-flight-banner")) {
        const slot0Img = makeFakeElement("img");
        const slot1Img = makeFakeElement("img");
        el._named = {
          "[data-ss-flight-banner]": makeFakeElement("div"),
          "[data-ss-flight-text]": makeFakeElement("span"),
          "[data-ss-hud]": makeFakeElement("div"),
          "[data-ss-paused-pill]": makeFakeElement("span"),
          '[data-ss-action="pause"]': makeFakeElement("button"),
          '[data-ss-action="next-photo"]': makeFakeElement("button"),
          '[data-ss-action="next-pin"]': makeFakeElement("button"),
          '[data-ss-action="fullscreen"]': makeFakeElement("button"),
          '[data-ss-action="exit"]': makeFakeElement("button"),
          "[data-ss-stage]": makeFakeElement("div"),
          "[data-ss-card]": makeFakeElement("div"),
          '[data-ss-slot="0"]': makeFakeElement("div"),
          '[data-ss-slot="1"]': makeFakeElement("div"),
          '[data-ss-slot="0"] img': slot0Img,
          '[data-ss-slot="1"] img': slot1Img,
          "[data-ss-video-badge]": makeFakeElement("span"),
          "[data-ss-caption]": makeFakeElement("div"),
          "[data-ss-location-text]": makeFakeElement("span"),
          "[data-ss-date]": makeFakeElement("div"),
          "[data-ss-coords]": makeFakeElement("span"),
          "[data-ss-dots]": makeFakeElement("div"),
          "[data-ss-progress]": makeFakeElement("div"),
          "[data-ss-empty]": makeFakeElement("div"),
        };
      }
    },
  });
  return el;
}

async function waitFor(predicate, timeoutMs = 1500) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await new Promise((r) => setTimeout(r, 15));
  }
  return false;
}

test("geocoder formats Nominatim and BigDataCloud place names and caches results", async () => {
  const {
    formatPhotoMapCoordinates,
    formatNominatimPlaceName,
    formatBigDataCloudPlaceName,
    createPhotoMapGeocoder,
  } = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/geocoder.js");

  assert.equal(formatPhotoMapCoordinates(47.6062, -122.3321), "47.61° N, 122.33° W");
  assert.equal(
    formatNominatimPlaceName({
      address: {suburb: "First Hill", city: "Seattle", state: "Washington", country: "United States"},
    }),
    "First Hill, Seattle, Washington",
  );
  assert.equal(
    formatNominatimPlaceName({
      address: {national_park: "Yosemite National Park", state: "California", country: "United States"},
    }),
    "Yosemite National Park, California",
  );
  assert.equal(
    formatBigDataCloudPlaceName({
      locality: "Shibuya",
      city: "Tokyo",
      principalSubdivision: "Tokyo",
      countryName: "Japan",
    }),
    "Shibuya, Tokyo",
  );

  const storage = new Map();
  let fetchCalls = 0;
  const fakeWin = {
    localStorage: {
      getItem(k) { return storage.has(k) ? storage.get(k) : null; },
      setItem(k, v) { storage.set(k, String(v)); },
    },
  };
  const geocoder = createPhotoMapGeocoder({
    window: fakeWin,
    minIntervalMs: 0,
    fetchImpl: async (url) => {
      fetchCalls += 1;
      if (url.includes("nominatim")) {
        return {
          ok: true,
          json: async () => ({
            address: {suburb: "Capitol Hill", city: "Seattle", state: "Washington"},
          }),
        };
      }
      return {ok: false};
    },
  });

  const first = await geocoder.resolveAreaName(47.6205, -122.3212);
  assert.equal(first.label, "Capitol Hill, Seattle, Washington");
  assert.equal(first.cached, false);
  assert.equal(fetchCalls, 1);

  const second = await geocoder.resolveAreaName(47.6205, -122.3212);
  assert.equal(second.label, "Capitol Hill, Seattle, Washington");
  assert.equal(second.cached, true);
  assert.equal(fetchCalls, 1);
});

test("geocoder falls back to BigDataCloud then coordinates when Nominatim fails", async () => {
  const {createPhotoMapGeocoder} = await importModuleFromWorkspace(
    "dropbox_browser/assets/js/photo-map/geocoder.js",
  );

  const bdcGeocoder = createPhotoMapGeocoder({
    window: {},
    minIntervalMs: 0,
    fetchImpl: async (url) => {
      if (url.includes("nominatim")) return {ok: false, status: 429};
      return {
        ok: true,
        json: async () => ({locality: "Kyoto", city: "Kyoto", principalSubdivision: "Kyoto Prefecture", countryName: "Japan"}),
      };
    },
  });
  const bdcResult = await bdcGeocoder.resolveAreaName(35.0116, 135.7681);
  assert.equal(bdcResult.label, "Kyoto, Kyoto Prefecture");
  assert.equal(bdcResult.fallback, false);

  const offlineGeocoder = createPhotoMapGeocoder({
    window: {},
    minIntervalMs: 0,
    fetchImpl: async () => { throw new Error("offline"); },
  });
  const offlineResult = await offlineGeocoder.resolveAreaName(-33.8688, 151.2093);
  assert.equal(offlineResult.label, "33.87° S, 151.21° E");
  assert.equal(offlineResult.fallback, true);
});

test("screensaver helpers format dates, build curved arcs, and stratify group slides", async () => {
  const {
    formatScreensaverDate,
    buildFlightArcPoints,
    haversineDistanceKm,
    formatFlightDistance,
    selectSlidesForPin,
  } = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/screensaver.js");

  assert.equal(formatScreensaverDate({captureDate: "2024:10:12 19:38:21"}).primary, "October 12, 2024");
  assert.equal(formatScreensaverDate({listingDateMs: Date.UTC(2025, 2, 15)}).primary, "March 15, 2025");

  const arc = buildFlightArcPoints({lat: 47.6, lng: -122.3}, {lat: 35.68, lng: 139.69}, 20);
  assert.equal(arc.length, 21);
  assert.ok(Math.abs(arc[0][0] - 47.6) < 1e-6);
  assert.ok(Math.abs(arc[20][0] - 35.68) < 1e-6);

  const km = haversineDistanceKm({lat: 47.6062, lng: -122.3321}, {lat: 37.7749, lng: -122.4194});
  assert.ok(km > 1000 && km < 1200);
  assert.equal(formatFlightDistance(0.42), "420 m");
  assert.equal(formatFlightDistance(3.45), "3.5 km");
  assert.equal(formatFlightDistance(1420), "1,420 km");

  const members = Array.from({length: 12}, (_, i) => ({
    path: `Camera Uploads/IMG_${i}.jpg`,
    mediaKind: "photo",
    latitude: 47.6,
    longitude: -122.3,
  }));
  const groupPin = {
    path: "photo-map-group:Camera Uploads/IMG_0.jpg",
    photoMapGrouped: true,
    photoMapGroupCount: 12,
    photoMapGroupMembers: members,
    latitude: 47.6,
    longitude: -122.3,
  };
  const chosen = selectSlidesForPin(groupPin, 4, () => 0);
  assert.deepEqual(
    chosen.map((m) => m.path),
    [
      "Camera Uploads/IMG_0.jpg",
      "Camera Uploads/IMG_3.jpg",
      "Camera Uploads/IMG_6.jpg",
      "Camera Uploads/IMG_9.jpg",
    ],
  );
});

test("screensaver controller leaves dark mode untouched, shows directional arrow, cycles slides across pins, and restores view on stop", async () => {
  const {createPhotoMapScreensaver} = await importModuleFromWorkspace(
    "dropbox_browser/assets/js/photo-map/screensaver.js",
  );

  const pane = makeFakeElement("div");
  const mapEl = makeFakeElement("div");
  const docListeners = new Map();
  const doc = {
    hidden: false,
    fullscreenElement: null,
    createElement: makeFakeElement,
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = docListeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
  };

  let darkMode = false;
  const flyCalls = [];
  const setViewCalls = [];
  const addedLayers = [];
  const removedLayers = [];
  const mapListeners = new Map();

  const fakeMap = {
    getCenter() { return {lat: 20, lng: 0}; },
    getZoom() { return 2; },
    getSize() { return {x: 1200, y: 800}; },
    project([lat, lng]) { return {x: lng * 10, y: lat * 10}; },
    unproject([x, y]) { return {lat: y / 10, lng: x / 10}; },
    closePopup() {},
    stop() {},
    on(ev, fn) {
      if (!mapListeners.has(ev)) mapListeners.set(ev, []);
      mapListeners.get(ev).push(fn);
    },
    off(ev, fn) {
      const list = mapListeners.get(ev);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    flyTo(target, zoom) {
      flyCalls.push({target, zoom});
      setTimeout(() => {
        (mapListeners.get("moveend") || []).slice().forEach((fn) => fn());
      }, 5);
    },
    setView(target, zoom) { setViewCalls.push({target, zoom}); },
    removeLayer(layer) { removedLayers.push(layer); },
  };

  const fakeL = {
    divIcon(opts) { return opts; },
    marker(latLng, opts) {
      return {
        kind: "beacon",
        latLng,
        opts,
        addTo() { addedLayers.push(this); return this; },
      };
    },
    polyline(points, opts) {
      return {
        kind: "arc",
        points,
        opts,
        setStyle() {},
        addTo() { addedLayers.push(this); return this; },
      };
    },
  };

  const pins = [
    {
      path: "photo-map-group:Camera Uploads/A1.jpg",
      photoMapGrouped: true,
      photoMapGroupCount: 2,
      photoMapGroupPhotoCount: 2,
      latitude: 47.6062,
      longitude: -122.3321,
      photoMapGroupMembers: [
        {path: "Camera Uploads/A1.jpg", mediaKind: "photo", latitude: 47.6062, longitude: -122.3321, captureDate: "2024:06:01 12:00:00"},
        {path: "Camera Uploads/A2.jpg", mediaKind: "photo", latitude: 47.6062, longitude: -122.3321, captureDate: "2024:06:02 12:00:00"},
      ],
    },
    {
      path: "Camera Uploads/B1.jpg",
      mediaKind: "photo",
      latitude: 35.6762,
      longitude: 139.6503,
      captureDate: "2025:01:10 09:00:00",
    },
  ];

  const fakeMapController = {
    map: fakeMap,
    getLeaflet() { return fakeL; },
    getMarkerItems() { return pins; },
    setDarkMode(enabled) { darkMode = Boolean(enabled); return darkMode; },
    isDarkMode() { return darkMode; },
    invalidateSize() {},
  };

  const win = {
    L: fakeL,
    setTimeout,
    clearTimeout,
    Image: function () {
      const img = this;
      Object.defineProperty(img, "src", {
        get() { return img._src || ""; },
        set(v) {
          img._src = v;
          if (v) setTimeout(() => { if (img.onload) img.onload(); }, 5);
        },
      });
    },
  };

  const screensaver = createPhotoMapScreensaver({
    document: doc,
    window: win,
    getMapController: () => fakeMapController,
    getPaneElement: () => pane,
    getMapElement: () => mapEl,
    rng: () => 0,
    timing: {
      slideDurationMs: 45,
      fadeOutBeforeFlightMs: 15,
      flightMinDurationSec: 0.05,
      flightMaxDurationSec: 0.05,
      hudIdleHideMs: 5000,
    },
    geocoder: {
      getCachedAreaName: () => "",
      resolveAreaName: async (lat) => ({
        label: lat > 40 ? "Seattle, Washington" : "Shibuya, Tokyo",
        coordinates: `${lat.toFixed(2)}° N`,
        cached: false,
        fallback: false,
      }),
    },
  });

  assert.equal(screensaver.start(), true);
  // Screen saver must NOT mutate dark mode setting (keeps whatever user chose).
  assert.equal(darkMode, false);
  assert.equal(pane.classList.contains("photo-map-screensaver-active"), true);

  // Wait for first slide to show and directional arrow to be populated
  assert.equal(await waitFor(() => screensaver.getState().phase === "showing"), true);
  const firstState = screensaver.getState();
  assert.ok(firstState.currentSlidePath.includes("Camera Uploads/"));
  assert.ok(firstState.currentDateLabel.length > 0);
  assert.ok(firstState.currentAreaLabel.length > 0);
  assert.ok(Number.isFinite(firstState.nextDirectionDeg));
  const beaconLayer = addedLayers.find((l) => l.kind === "beacon");
  assert.ok(beaconLayer && beaconLayer.opts.icon.html.includes("photo-map-screensaver-beacon-arrow-svg"));

  // Wait for it to fly to the second pin and add an unclipped flight arc
  assert.equal(await waitFor(() => flyCalls.length >= 2 && addedLayers.some((l) => l.kind === "arc")), true);
  const arcLayer = addedLayers.find((l) => l.kind === "arc");
  assert.equal(arcLayer.opts.noClip, true);
  assert.equal(arcLayer.opts.smoothFactor, 0);

  // Pause and resume
  assert.equal(screensaver.pause(), true);
  assert.equal(screensaver.getState().paused, true);
  assert.equal(screensaver.resume(), false);
  assert.equal(screensaver.getState().paused, false);

  // Stop cleans everything up, still leaves darkMode untouched, and restores saved view
  assert.equal(screensaver.stop(), true);
  assert.equal(darkMode, false);
  assert.equal(pane.classList.contains("photo-map-screensaver-active"), false);
  assert.equal(mapEl.children.length, 0);
  assert.equal(setViewCalls.length, 1);
  assert.deepEqual(setViewCalls[0], {target: [20, 0], zoom: 2});
  assert.ok(removedLayers.length >= 2);
});

test("createPhotoMap dark mode toggles tile layers and falls back to CSS filter on dark tile errors", async () => {
  const {createPhotoMap, PHOTO_MAP_DARK_TILE_URL} = await importModuleFromWorkspace(
    "dropbox_browser/assets/js/photo-map/map.js",
  );

  const mapContainer = makeFakeElement("div");
  mapContainer.getBoundingClientRect = () => ({left: 0, right: 800, top: 0, bottom: 600});
  const layersOnMap = new Set();
  const createdTileLayers = [];

  const fakeMap = {
    setView() {},
    getContainer() { return mapContainer; },
    on() {},
    remove() {},
    hasLayer(layer) { return layersOnMap.has(layer); },
    removeLayer(layer) { layersOnMap.delete(layer); },
  };
  const fakeL = {
    map() { return fakeMap; },
    tileLayer(url, opts) {
      const handlers = {};
      const layer = {
        url,
        opts,
        on(ev, fn) { handlers[ev] = fn; },
        emit(ev) { if (handlers[ev]) handlers[ev](); },
        addTo() { layersOnMap.add(layer); return layer; },
      };
      createdTileLayers.push(layer);
      return layer;
    },
    markerClusterGroup() {
      return {addTo() {}, on() {}, addLayer() {}, removeLayer() {}};
    },
  };

  const controller = createPhotoMap(fakeL, mapContainer, {window: {setTimeout, clearTimeout}});
  assert.equal(controller.isDarkMode(), false);
  assert.equal(createdTileLayers.length, 1);

  assert.equal(controller.setDarkMode(true), true);
  assert.equal(controller.isDarkMode(), true);
  assert.equal(createdTileLayers.length, 3);
  assert.equal(createdTileLayers[1].url, PHOTO_MAP_DARK_TILE_URL);
  assert.equal(layersOnMap.has(createdTileLayers[1]), true);
  assert.equal(layersOnMap.has(createdTileLayers[2]), true);
  assert.equal(layersOnMap.has(createdTileLayers[0]), false);
  assert.equal(mapContainer.classList.contains("photo-map-dark-mode"), true);

  // Simulate repeated dark tile errors -> automatic CSS filter fallback on OSM layer
  createdTileLayers[1].emit("tileerror");
  createdTileLayers[1].emit("tileerror");
  createdTileLayers[1].emit("tileerror");
  assert.equal(mapContainer.classList.contains("photo-map-dark-filter-fallback"), true);
  assert.equal(layersOnMap.has(createdTileLayers[0]), true);

  // Leaving dark mode restores clean light state
  assert.equal(controller.setDarkMode(false), false);
  assert.equal(mapContainer.classList.contains("photo-map-dark-mode"), false);
  assert.equal(mapContainer.classList.contains("photo-map-dark-filter-fallback"), false);
  assert.equal(layersOnMap.has(createdTileLayers[0]), true);
});

test("directional roaming prefers nearby pins in current heading, avoids repeats, and only jumps far when nearby pins are exhausted", async () => {
  const {
    SCREENSAVER_DEFAULTS,
    pickNextDirectionalPin,
  } = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/screensaver.js");

  assert.equal(SCREENSAVER_DEFAULTS.slideDurationMs, 30000);

  const origin = {path: "p0.jpg", mediaKind: "photo", latitude: 37.77, longitude: -122.42};
  const nearEast1 = {path: "p1.jpg", mediaKind: "photo", latitude: 37.77, longitude: -122.38}; // ~3.5 km East
  const nearEast2 = {path: "p2.jpg", mediaKind: "photo", latitude: 37.78, longitude: -122.30}; // ~10.6 km East
  const nearWest = {path: "pW.jpg", mediaKind: "photo", latitude: 37.77, longitude: -122.47}; // ~4.4 km West (behind)
  const farEast = {path: "pFarE.jpg", mediaKind: "photo", latitude: 40.71, longitude: -74.00}; // ~4130 km East (NYC)
  const farWest = {path: "pFarW.jpg", mediaKind: "photo", latitude: 35.68, longitude: 139.65}; // Tokyo
  const allPins = [origin, nearEast1, nearEast2, nearWest, farEast, farWest];

  // Heading East (90°): picks nearest forward pin (~3.5 km East), not far East or behind West
  const recent = new Set(["p0.jpg"]);
  const step1 = pickNextDirectionalPin(allPins, {
    currentCoords: {lat: origin.latitude, lng: origin.longitude},
    currentPinPath: "p0.jpg",
    headingDeg: 90,
    recentPaths: recent,
    rng: () => 0,
  });
  assert.equal(step1.pin.path, "p1.jpg");
  assert.equal(step1.tier, "nearby-forward");
  recent.add(step1.pin.path);

  // Next hop continuing East picks next nearby East pin (~7 km East)
  const step2 = pickNextDirectionalPin(allPins, {
    currentCoords: {lat: nearEast1.latitude, lng: nearEast1.longitude},
    currentPinPath: "p1.jpg",
    headingDeg: step1.headingDeg,
    recentPaths: recent,
    rng: () => 0,
  });
  assert.equal(step2.pin.path, "p2.jpg");
  assert.equal(step2.tier, "nearby-forward");
  recent.add(step2.pin.path);

  // Once all local nearby pins (including nearWest) are visited, jumps far in the general East direction (NYC, not Tokyo)
  recent.add("pW.jpg");
  const step3 = pickNextDirectionalPin(allPins, {
    currentCoords: {lat: nearEast2.latitude, lng: nearEast2.longitude},
    currentPinPath: "p2.jpg",
    headingDeg: step2.headingDeg,
    recentPaths: recent,
    rng: () => 0,
  });
  assert.equal(step3.pin.path, "pFarE.jpg");
  assert.equal(step3.tier, "far-forward");
});

test("screensaver does not start the slide timer until both map tiles and photo preview finish loading", async () => {
  const {createPhotoMapScreensaver} = await importModuleFromWorkspace(
    "dropbox_browser/assets/js/photo-map/screensaver.js",
  );

  const pane = makeFakeElement("div");
  const mapEl = makeFakeElement("div");
  const doc = {
    hidden: false,
    fullscreenElement: null,
    createElement: makeFakeElement,
    addEventListener() {},
    removeEventListener() {},
  };

  let resolveTiles = null;
  let releaseImage = null;
  const mapListeners = new Map();
  const fakeMap = {
    getCenter() { return {lat: 37.77, lng: -122.42}; },
    getZoom() { return 12; },
    getSize() { return {x: 1400, y: 900}; },
    project([lat, lng]) { return {x: lng * 10, y: lat * 10}; },
    unproject([x, y]) { return {lat: y / 10, lng: x / 10}; },
    closePopup() {},
    stop() {},
    on(ev, fn) {
      if (!mapListeners.has(ev)) mapListeners.set(ev, []);
      mapListeners.get(ev).push(fn);
    },
    off(ev, fn) {
      const list = mapListeners.get(ev);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    flyTo() {
      setTimeout(() => {
        (mapListeners.get("moveend") || []).slice().forEach((fn) => fn());
      }, 5);
    },
    setView() {},
    removeLayer() {},
  };
  const fakeL = {
    divIcon(o) { return o; },
    marker() { return {addTo() { return this; }}; },
    polyline() { return {setStyle() {}, addTo() { return this; }}; },
  };
  let tilesDone = false;
  let flyCount = 0;
  const origFlyTo = fakeMap.flyTo;
  fakeMap.flyTo = function (...args) {
    flyCount += 1;
    return origFlyTo.apply(this, args);
  };
  const fakeMapController = {
    map: fakeMap,
    getLeaflet() { return fakeL; },
    getMarkerItems() {
      return [
        {path: "Camera Uploads/slow.jpg", mediaKind: "photo", latitude: 37.77, longitude: -122.42, captureDate: "2026:01:02 10:00:00"},
      ];
    },
    setDarkMode() { return true; },
    isDarkMode() { return true; },
    invalidateSize() {},
    waitForTilesIdle() {
      if (tilesDone) return Promise.resolve(true);
      return new Promise((resolve) => {
        resolveTiles = () => { tilesDone = true; resolve(true); };
      });
    },
  };
  const win = {
    L: fakeL,
    setTimeout,
    clearTimeout,
    Image: function () {
      const img = this;
      Object.defineProperty(img, "src", {
        get() { return img._src || ""; },
        set(v) {
          img._src = v;
          if (v) releaseImage = () => { if (img.onload) img.onload(); };
        },
      });
    },
  };

  const ss = createPhotoMapScreensaver({
    document: doc,
    window: win,
    getMapController: () => fakeMapController,
    getPaneElement: () => pane,
    getMapElement: () => mapEl,
    timing: {
      slideDurationMs: 200,
      flightMinDurationSec: 0.02,
      flightMaxDurationSec: 0.02,
      tileLoadTimeoutMs: 5000,
      imagePreloadTimeoutMs: 5000,
    },
    geocoder: {
      getCachedAreaName: () => "San Francisco, California",
      resolveAreaName: async () => ({label: "San Francisco, California", coordinates: "37.77° N, 122.42° W", cached: true, fallback: false}),
    },
  });

  ss.start();
  // Target photo has not loaded yet -> must NOT jump/fly yet!
  assert.equal(await waitFor(() => Boolean(releaseImage)), true);
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(flyCount, 0);
  assert.equal(ss.getState().phase, "loading");

  // Release photo -> NOW it jumps/flies, lands, and waits for map tiles before showing!
  releaseImage();
  assert.equal(await waitFor(() => flyCount === 1 && Boolean(resolveTiles)), true);
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(ss.getState().phase, "loading");

  // Finish map tiles -> transitions cleanly to 'showing' and starts the timer
  resolveTiles();
  assert.equal(await waitFor(() => ss.getState().phase === "showing"), true);
  ss.stop();
});

test("computeTargetZoomForPin zooms in tightly for nearby pins and tight groups", async () => {
  const {computeTargetZoomForPin} = await importModuleFromWorkspace(
    "dropbox_browser/assets/js/photo-map/screensaver.js",
  );

  const pinA = {path: "a.jpg", latitude: 37.7749, longitude: -122.4194};
  const pinBClose = {path: "b.jpg", latitude: 37.7755, longitude: -122.4188}; // ~85m away
  const pinCFar = {path: "c.jpg", latitude: 40.7128, longitude: -74.0060};

  // Very close hop -> zoom 17
  assert.equal(computeTargetZoomForPin(pinA, {distanceKm: 0.09, allPins: [pinA, pinBClose]}), 17);
  // Neighborhood hop (~0.4km) -> zoom 16
  assert.equal(computeTargetZoomForPin(pinA, {distanceKm: 0.4, allPins: [pinA, pinCFar]}), 16);
  // District hop (~1.2km) -> zoom 15
  assert.equal(computeTargetZoomForPin(pinA, {distanceKm: 1.2, allPins: [pinA, pinCFar]}), 15);
  // Isolated far pin -> zoom 12
  assert.equal(computeTargetZoomForPin(pinCFar, {distanceKm: 4000, allPins: [pinA, pinCFar]}), 12);
});

test("screensaver clears slots to empty black zone on hard image failure and never shows stale photos", async () => {
  const {createPhotoMapScreensaver} = await importModuleFromWorkspace(
    "dropbox_browser/assets/js/photo-map/screensaver.js",
  );

  const pane = makeFakeElement("div");
  const mapEl = makeFakeElement("div");
  const doc = {
    hidden: false,
    fullscreenElement: null,
    createElement: makeFakeElement,
    addEventListener() {},
    removeEventListener() {},
  };
  const fakeMap = {
    getCenter() { return {lat: 37.77, lng: -122.42}; },
    getZoom() { return 12; },
    getSize() { return {x: 1200, y: 800}; },
    project([lat, lng]) { return {x: lng * 10, y: lat * 10}; },
    unproject([x, y]) { return {lat: y / 10, lng: x / 10}; },
    closePopup() {},
    stop() {},
    on() {},
    off() {},
    flyTo() {},
    setView() {},
    removeLayer() {},
  };
  const fakeL = {
    divIcon(o) { return o; },
    marker() { return {addTo() { return this; }}; },
    polyline() { return {setStyle() {}, addTo() { return this; }}; },
  };
  const fakeMapController = {
    map: fakeMap,
    getLeaflet() { return fakeL; },
    getMarkerItems() {
      return [{path: "Camera Uploads/broken.jpg", mediaKind: "photo", latitude: 37.77, longitude: -122.42}];
    },
    isDarkMode() { return true; },
    invalidateSize() {},
    waitForTilesIdle() { return Promise.resolve(true); },
  };
  const win = {
    L: fakeL,
    setTimeout,
    clearTimeout,
    Image: function () {
      const img = this;
      Object.defineProperty(img, "src", {
        get() { return img._src || ""; },
        set(v) {
          img._src = v;
          if (v) setTimeout(() => { if (img.onerror) img.onerror(); }, 5);
        },
      });
    },
  };

  const ss = createPhotoMapScreensaver({
    document: doc,
    window: win,
    getMapController: () => fakeMapController,
    getPaneElement: () => pane,
    getMapElement: () => mapEl,
    timing: {slideDurationMs: 200, imagePreloadTimeoutMs: 500},
    geocoder: {
      getCachedAreaName: () => "San Francisco",
      resolveAreaName: async () => ({label: "San Francisco", coordinates: "37.77° N, 122.42° W", cached: true, fallback: false}),
    },
  });

  ss.start();
  await new Promise((r) => setTimeout(r, 140));
  const overlay = mapEl.children[0];
  const slot0 = overlay.querySelector('[data-ss-slot="0"]');
  const slot1 = overlay.querySelector('[data-ss-slot="1"]');
  assert.equal(slot0.children.length, 0);
  assert.equal(slot1.children.length, 0);
  assert.equal(slot0.classList.contains("is-active"), false);
  assert.equal(slot1.classList.contains("is-active"), false);
  ss.stop();
});

test("computeBeaconArrowState always points at current pin from previous location (or random fallback)", async () => {
  const {computeBeaconArrowState, sampleFlightArcPoint} = await importModuleFromWorkspace(
    "dropbox_browser/assets/js/photo-map/screensaver.js",
  );

  const current = {lat: 37.78, lng: -122.42};
  const prevSouth = {lat: 37.75, lng: -122.42}; // due South (~180 deg from current)
  const nextEast = {lat: 37.78, lng: -122.38};  // due East (~90 deg from current)

  // No previous pin -> arrive mode using random fallback direction
  const first = computeBeaconArrowState({
    currentCoords: current,
    previousDifferentCoords: null,
    nextPinCoords: nextEast,
    remainingMs: 30000,
    fallbackAngleDeg: 135,
  });
  assert.equal(first.mode, "arrive");
  assert.equal(first.angleDeg, 135);

  // Previous pin to the South -> arrive mode from South (~180 deg, pointing North AT current pin)
  const midDwell = computeBeaconArrowState({
    currentCoords: current,
    previousDifferentCoords: prevSouth,
    nextPinCoords: nextEast,
    remainingMs: 15000,
    fallbackAngleDeg: 45,
  });
  assert.equal(midDwell.mode, "arrive");
  assert.ok(Math.abs(midDwell.angleDeg - 180) < 1);

  // Even under 5s remaining -> STILL stays in arrive mode pointing AT current pin (no flip)
  const nearEnd = computeBeaconArrowState({
    currentCoords: current,
    previousDifferentCoords: prevSouth,
    nextPinCoords: nextEast,
    remainingMs: 2000,
    fallbackAngleDeg: 45,
  });
  assert.equal(nearEnd.mode, "arrive");
  assert.ok(Math.abs(nearEnd.angleDeg - 180) < 1);

  // Flight arc sampling starts at origin, curves smoothly mid-flight, and ends at exact destination
  const p0 = sampleFlightArcPoint(prevSouth, nextEast, 0);
  const pMid = sampleFlightArcPoint(prevSouth, nextEast, 0.5);
  const p1 = sampleFlightArcPoint(prevSouth, nextEast, 1);
  assert.ok(Math.abs(p0[0] - prevSouth.lat) < 1e-6 && Math.abs(p0[1] - prevSouth.lng) < 1e-6);
  assert.ok(Number.isFinite(pMid[0]) && Number.isFinite(pMid[1]));
  assert.ok(Math.abs(p1[0] - nextEast.lat) < 1e-6 && Math.abs(p1[1] - nextEast.lng) < 1e-6);
});

test("screensaver arrow always stays in arrive mode and smoothly moves beacon along arc when transitioning pins", async () => {
  const {createPhotoMapScreensaver} = await importModuleFromWorkspace(
    "dropbox_browser/assets/js/photo-map/screensaver.js",
  );

  const pane = makeFakeElement("div");
  const mapEl = makeFakeElement("div");
  const doc = {
    hidden: false,
    fullscreenElement: null,
    createElement: makeFakeElement,
    addEventListener() {},
    removeEventListener() {},
  };
  const mapListeners = new Map();
  const fakeMap = {
    getCenter() { return {lat: 37.78, lng: -122.42}; },
    getZoom() { return 14; },
    getSize() { return {x: 1200, y: 800}; },
    project([lat, lng]) { return {x: lng * 10, y: lat * 10}; },
    unproject([x, y]) { return {lat: y / 10, lng: x / 10}; },
    closePopup() {},
    stop() {},
    on(ev, fn) {
      if (!mapListeners.has(ev)) mapListeners.set(ev, []);
      mapListeners.get(ev).push(fn);
    },
    off(ev, fn) {
      const list = mapListeners.get(ev);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    flyTo() {
      setTimeout(() => {
        (mapListeners.get("moveend") || []).slice().forEach((fn) => fn());
      }, 45);
    },
    setView() {},
    removeLayer() {},
  };
  const setLatLngPositions = [];
  let markerCreateCount = 0;
  const fakeL = {
    divIcon(o) { return o; },
    marker(latLng) {
      markerCreateCount += 1;
      return {
        latLng,
        addTo() { return this; },
        getElement() { return null; },
        setLatLng(pos) { setLatLngPositions.push(pos); this.latLng = pos; },
      };
    },
    polyline() { return {setStyle() {}, addTo() { return this; }}; },
  };
  const pins = [
    {
      path: "Camera Uploads/P1.jpg",
      mediaKind: "photo",
      latitude: 37.78,
      longitude: -122.42,
      captureDate: "2025:01:01 10:00:00",
    },
    {
      path: "Camera Uploads/P2.jpg",
      mediaKind: "photo",
      latitude: 37.78,
      longitude: -122.38,
      captureDate: "2025:01:02 10:00:00",
    },
  ];
  const fakeMapController = {
    map: fakeMap,
    getLeaflet() { return fakeL; },
    getMarkerItems() { return pins; },
    isDarkMode() { return true; },
    invalidateSize() {},
    waitForTilesIdle() { return Promise.resolve(true); },
  };
  let rafId = 0;
  const rafTimers = new Map();
  const win = {
    L: fakeL,
    setTimeout,
    clearTimeout,
    requestAnimationFrame(cb) {
      const id = ++rafId;
      rafTimers.set(id, setTimeout(() => { rafTimers.delete(id); cb(); }, 8));
      return id;
    },
    cancelAnimationFrame(id) {
      const t = rafTimers.get(id);
      if (t) { clearTimeout(t); rafTimers.delete(id); }
    },
    Image: function () {
      const img = this;
      Object.defineProperty(img, "src", {
        get() { return img._src || ""; },
        set(v) {
          img._src = v;
          if (v) setTimeout(() => { if (img.onload) img.onload(); }, 5);
        },
      });
    },
  };

  const ss = createPhotoMapScreensaver({
    document: doc,
    window: win,
    getMapController: () => fakeMapController,
    getPaneElement: () => pane,
    getMapElement: () => mapEl,
    rng: () => 0,
    timing: {
      slideDurationMs: 120,
      fadeOutBeforeFlightMs: 10,
      flightMinDurationSec: 0.04,
      flightMaxDurationSec: 0.04,
    },
    geocoder: {
      getCachedAreaName: () => "San Francisco",
      resolveAreaName: async () => ({label: "San Francisco", coordinates: "37.78° N, 122.42° W", cached: true, fallback: false}),
    },
  });

  try {
    ss.start();
    // Pin 1 showing -> arrive mode
    assert.equal(await waitFor(() => ss.getState().phase === "showing" && ss.getState().currentPinPath === "Camera Uploads/P1.jpg"), true);
    assert.equal(ss.getState().beaconArrowMode, "arrive");
    assert.equal(markerCreateCount, 1);

    // Wait for smooth transition to Pin 2 -> reuses the SAME beacon marker and animates setLatLng along the arc!
    assert.equal(await waitFor(() => ss.getState().phase === "showing" && ss.getState().currentPinPath === "Camera Uploads/P2.jpg"), true);
    assert.equal(markerCreateCount, 1);
    assert.ok(setLatLngPositions.length >= 2);
    const finalPos = setLatLngPositions[setLatLngPositions.length - 1];
    assert.ok(Math.abs(finalPos[0] - 37.78) < 1e-6 && Math.abs(finalPos[1] - (-122.38)) < 1e-6);
    // Still arrive mode pointing AT Pin 2 from Pin 1 (due West ~270 deg)
    assert.equal(ss.getState().beaconArrowMode, "arrive");
    assert.ok(Math.abs(ss.getState().nextDirectionDeg - 270) < 2);
  } finally {
    ss.stop();
  }
});

test("temporal de-bursting treats same-time trail photos as one stop while still visiting same spot at different times", async () => {
  const {
    pickNextDirectionalPin,
    selectSlidesForPin,
    itemTimestampMs,
    SCREENSAVER_DEFAULTS,
  } = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/screensaver.js");

  assert.equal(SCREENSAVER_DEFAULTS.temporalBurstWindowMs, 45 * 60 * 1000);

  // Airplane trail: 5 consecutive pins spaced 400m apart East, all taken within 10 minutes
  const plane1 = {path: "plane1.jpg", mediaKind: "photo", latitude: 35.55, longitude: 139.80, captureDate: "2024:12:30 03:15:00"};
  const plane2 = {path: "plane2.jpg", mediaKind: "photo", latitude: 35.55, longitude: 139.804, captureDate: "2024:12:30 03:15:30"};
  const plane3 = {path: "plane3.jpg", mediaKind: "photo", latitude: 35.55, longitude: 139.808, captureDate: "2024:12:30 03:16:00"};
  const plane4 = {path: "plane4.jpg", mediaKind: "photo", latitude: 35.55, longitude: 139.812, captureDate: "2024:12:30 03:18:00"};
  // Different-time pin in the EXACT SAME neighborhood (~1.2km East, taken on a different year)
  const sameSpotOtherYear = {path: "tokyo2019.jpg", mediaKind: "photo", latitude: 35.55, longitude: 139.814, captureDate: "2019:05:10 14:00:00"};
  // Another different-time pin right beside sameSpotOtherYear (same spot, different day!)
  const sameSpotOtherDay = {path: "tokyo2023.jpg", mediaKind: "photo", latitude: 35.5502, longitude: 139.8142, captureDate: "2023:11:02 18:30:00"};

  const allPins = [plane1, plane2, plane3, plane4, sameSpotOtherYear, sameSpotOtherDay];
  const recentPaths = new Set(["plane1.jpg"]);
  const recentBursts = [itemTimestampMs(plane1)];

  // After visiting plane1, pickNextDirectionalPin skips plane2/3/4 (same 45m burst) and picks sameSpotOtherYear!
  const hop1 = pickNextDirectionalPin(allPins, {
    currentCoords: {lat: plane1.latitude, lng: plane1.longitude},
    currentPinPath: "plane1.jpg",
    headingDeg: 90,
    recentPaths,
    recentBurstTimestamps: recentBursts,
    rng: () => 0,
  });
  assert.equal(hop1.pin.path, "tokyo2019.jpg");

  // Same spot on a different date (tokyo2023.jpg, only ~30m away!) is STILL visited (no spatial de-bursting!)
  recentPaths.add("tokyo2019.jpg");
  recentBursts.push(itemTimestampMs(sameSpotOtherYear));
  const hop2 = pickNextDirectionalPin(allPins, {
    currentCoords: {lat: sameSpotOtherYear.latitude, lng: sameSpotOtherYear.longitude},
    currentPinPath: "tokyo2019.jpg",
    headingDeg: hop1.headingDeg,
    recentPaths,
    recentBurstTimestamps: recentBursts,
    rng: () => 0,
  });
  assert.equal(hop2.pin.path, "tokyo2023.jpg");

  // Inside a single grouped pin: 4 burst shots from one outing collapse to 1 slide,
  // while 2 photos from a different year are preserved as distinct slides!
  const groupedPin = {
    path: "photo-map-group:m1.jpg",
    photoMapGrouped: true,
    photoMapGroupCount: 6,
    latitude: 35.55,
    longitude: 139.81,
    photoMapGroupMembers: [
      {path: "m1.jpg", mediaKind: "photo", captureDate: "2024:12:30 03:15:05"},
      {path: "m2.jpg", mediaKind: "photo", captureDate: "2024:12:30 03:15:10"},
      {path: "m3.jpg", mediaKind: "photo", captureDate: "2024:12:30 03:15:20"},
      {path: "m4.jpg", mediaKind: "photo", captureDate: "2024:12:30 03:15:40"},
      {path: "m5.jpg", mediaKind: "photo", captureDate: "2022:07:04 11:00:00"},
      {path: "m6.jpg", mediaKind: "photo", captureDate: "2020:03:15 09:00:00"},
    ],
  };
  const slidesNoHistory = selectSlidesForPin(groupedPin, 4, () => 0);
  assert.deepEqual(slidesNoHistory.map((m) => m.path), ["m1.jpg", "m5.jpg", "m6.jpg"]);

  // If the 2024-12-30 03:15 burst was already seen recently, selectSlidesForPin skips m1..m4 and shows m5, m6!
  const slidesAfterPlane = selectSlidesForPin(groupedPin, 4, () => 0, {
    recentBurstTimestamps: [itemTimestampMs(plane1)],
  });
  assert.deepEqual(slidesAfterPlane.map((m) => m.path), ["m5.jpg", "m6.jpg"]);

  // Mid-flight timezone switch: EXIF local clock jumps 14h (EST -> JST) while UTC listingDateMs is 3s apart -> same burst!
  const tzBefore = {
    path: "tz-est.jpg",
    mediaKind: "photo",
    captureDate: "2024:12:30 03:23:33",
    captureDateMs: Date.UTC(2024, 11, 30, 3, 23, 33),
    listingDateMs: Date.UTC(2024, 11, 30, 8, 23, 34), // UTC-5
  };
  const tzAfter = {
    path: "tz-jst.jpg",
    mediaKind: "photo",
    captureDate: "2024:12:30 17:23:37",
    captureDateMs: Date.UTC(2024, 11, 30, 17, 23, 37),
    listingDateMs: Date.UTC(2024, 11, 30, 8, 23, 37), // UTC+9, 3s later!
  };
  assert.equal(Math.abs(itemTimestampMs(tzAfter) - itemTimestampMs(tzBefore)), 3000);

  // Bulk-copied old photo (2018 EXIF, 2024 file mtime) still trusts EXIF captureDateMs
  const oldCopied = {
    path: "old-copied.jpg",
    mediaKind: "photo",
    captureDate: "2018:06:15 12:00:00",
    captureDateMs: Date.UTC(2018, 5, 15, 12, 0, 0),
    listingDateMs: Date.UTC(2024, 11, 30, 8, 23, 40),
  };
  assert.equal(itemTimestampMs(oldCopied), Date.UTC(2018, 5, 15, 12, 0, 0));

  // Mixed photo+video grouped pin where only the video is outside the burst counts as in-burst
  // (since screensaver prefers photos over videos for that pin).
  const {pinHasNonBurstMedia} = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/screensaver.js");
  const mixedPin = {
    path: "photo-map-group:mixed.jpg",
    photoMapGrouped: true,
    photoMapGroupMembers: [
      {path: "mixed-photo.jpg", mediaKind: "photo", captureDate: "2024:12:30 03:16:00"},
      {path: "old-video.mov", mediaKind: "video", captureDate: "2019:01:01 10:00:00"},
    ],
  };
  assert.equal(pinHasNonBurstMedia(mixedPin, [itemTimestampMs(plane1)]), false);
});
