const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href);
}

test("Photo Map cache client builds canonical reads and bounded writes", async () => {
  const cache = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/cache.js");
  const calls = [];
  const fetchImpl = async (url, options) => {
    calls.push({url, options});
    return {
      ok: true,
      json: async () => ({status: "ok", entries: [], written: 1}),
    };
  };

  await cache.readPhotoMapCache(fetchImpl, "Camera Uploads");
  await cache.writePhotoMapCache(fetchImpl, "Camera Uploads", [{path: "x.jpg"}]);

  assert.equal(calls[0].url, "/photo-map/endpoints/cache?path=Camera+Uploads&path_schema=2");
  assert.equal(calls[1].url, "/photo-map/endpoints/cache");
  assert.equal(calls[1].options.method, "POST");
  assert.equal(calls[1].options.headers["Content-Type"], "application/json");
  assert.deepEqual(JSON.parse(calls[1].options.body), {
    path: "Camera Uploads",
    path_schema: 2,
    entries: [{path: "x.jpg"}],
  });
});

test("Photo Map cache records preserve listing identity and parsed metadata", async () => {
  const cache = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/cache.js");
  const record = cache.photoMapCacheRecordForResult({
    path: "Camera Uploads/photo.jpg",
    photoMapListingSize: 123,
    photoMapListingModifiedTime: 1700000000,
    photoMapListingDateMs: 1700000000000,
    photoMapMediaKind: "photo",
  }, {
    status: "located",
    sourcePath: "Camera Uploads/photo.jpg",
    mediaKind: "photo",
    listingSize: 123,
    listingModifiedTime: 1700000000,
    listingDateMs: 1700000000000,
    latitude: 40.5,
    longitude: -74,
    captureDate: "2024:01:01 12:00:00",
    captureDateMs: 1704110400000,
  });

  assert.deepEqual(record, {
    path: "Camera Uploads/photo.jpg",
    source_path: "Camera Uploads/photo.jpg",
    size: 123,
    modified_time: 1700000000,
    status: "located",
    media_kind: "photo",
    latitude: 40.5,
    longitude: -74,
    capture_date: "2024:01:01 12:00:00",
    capture_date_ms: 1704110400000,
    listing_date_ms: 1700000000000,
    reason: null,
  });
});

test("Photo Map cache merge reuses only matching listing identities", async () => {
  const cache = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/cache.js");
  const candidates = [
    {
      path: "Camera Uploads/current.jpg",
      photoMapSourcePath: "Camera Uploads/current.jpg",
      photoMapListingSize: 10,
      photoMapListingModifiedTime: 20,
      photoMapListingDateMs: 20000,
      photoMapMediaKind: "photo",
    },
    {
      path: "Camera Uploads/changed.jpg",
      photoMapSourcePath: "Camera Uploads/changed.jpg",
      photoMapListingSize: 11,
      photoMapListingModifiedTime: 21,
      photoMapMediaKind: "photo",
    },
  ];
  const merged = cache.mergePhotoMapCacheCandidates(candidates, [
    {
      path: "Camera Uploads/current.jpg",
      size: 10,
      modified_time: 20,
      status: "located",
      media_kind: "photo",
      latitude: 40,
      longitude: -74,
      listing_date_ms: 20000,
    },
    {
      path: "Camera Uploads/changed.jpg",
      size: 10,
      modified_time: 20,
      status: "located",
      media_kind: "photo",
      latitude: 41,
      longitude: -75,
    },
  ]);

  assert.deepEqual(merged.cached.map((entry) => entry.item.path), ["Camera Uploads/current.jpg"]);
  assert.deepEqual(merged.pending.map((item) => item.path), ["Camera Uploads/changed.jpg"]);
  assert.equal(merged.cached[0].result.cached, true);
});

test("Photo Map cache merge remains correct when cache order differs from date order", async () => {
  const cache = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/cache.js");
  const candidates = Array.from({length: 240}, (_value, index) => ({
    path: `Camera Uploads/${String(index).padStart(4, "0")}.jpg`,
    photoMapSourcePath: `Camera Uploads/${String(index).padStart(4, "0")}.jpg`,
    photoMapListingSize: index + 1,
    photoMapListingModifiedTime: 1700000000 + index,
    photoMapListingDateMs: 1800000000000 - index,
    photoMapMediaKind: "photo",
  }));
  const records = candidates.slice().reverse().map((item) => ({
    path: item.path,
    size: item.photoMapListingSize,
    modified_time: item.photoMapListingModifiedTime,
    status: "no-location",
    media_kind: "photo",
  }));

  const merged = cache.mergePhotoMapCacheCandidates(candidates, records);

  assert.equal(merged.cached.length, candidates.length);
  assert.equal(merged.pending.length, 0);
  assert.deepEqual(merged.cached.map((entry) => entry.item.path), candidates.map((item) => item.path));
});

test("Photo Map cache does not reuse video metadata from an older QuickTime parser", async () => {
  const cache = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/cache.js");
  const config = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/config.js");
  const candidates = [{
    path: "Camera Uploads/video.mov",
    photoMapSourcePath: "Camera Uploads/video.mov",
    photoMapListingSize: 10,
    photoMapListingModifiedTime: 20,
    photoMapMediaKind: "video",
  }];
  const old = cache.mergePhotoMapCacheCandidates(candidates, [{
    path: "Camera Uploads/video.mov", size: 10, modified_time: 20,
    media_kind: "video", status: "located", latitude: -5, longitude: -5,
  }]);
  assert.equal(old.cached.length, 0);
  assert.equal(old.pending.length, 1);

  const current = cache.photoMapCacheRecordForResult(candidates[0], {
    sourcePath: candidates[0].path, mediaKind: "video", status: "located",
    latitude: 38.8763, longitude: -77.1918, listingSize: 10, listingModifiedTime: 20,
  });
  assert.equal(current.quicktime_parser_version, config.PHOTO_MAP_QUICKTIME_PARSER_VERSION);
});

test("Photo Map cache client rejects oversized writes and bad responses", async () => {
  const cache = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/cache.js");
  const config = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/config.js");
  const entries = Array.from({length: config.PHOTO_MAP_CACHE_BATCH_LIMIT + 1}, () => ({}));

  await assert.rejects(
    cache.writePhotoMapCache(async () => ({ok: true, json: async () => ({status: "ok"})}), "", entries),
    /batch is too large/,
  );
  await assert.rejects(
    cache.readPhotoMapCache(async () => ({ok: true, json: async () => ({status: "ok"})}), ""),
    /cache response is invalid/,
  );
});

test("Photo Map cache treats transient errors as retryable while keeping permanent errors cached", async () => {
  const cache = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/cache.js");
  assert.equal(cache.isTransientPhotoMapError({status: "error", reason: "range-or-parser-failure"}), true);
  assert.equal(cache.isTransientPhotoMapError({status: "error", reason: "aborted"}), true);
  assert.equal(cache.isTransientPhotoMapError({status: "error", reason: "queue-worker-failure"}), true);
  assert.equal(cache.isTransientPhotoMapError({status: "error", reason: "not-jpeg"}), false);
  assert.equal(cache.isTransientPhotoMapError({status: "error", reason: "truncated-jpeg-segment"}), false);
  assert.equal(cache.isTransientPhotoMapError({status: "located", reason: null}), false);

  const candidates = [
    {path: "Camera Uploads/a.jpg", photoMapSourcePath: "Camera Uploads/a.jpg", photoMapListingSize: 10, photoMapListingModifiedTime: 100, photoMapMediaKind: "photo"},
    {path: "Camera Uploads/b.jpg", photoMapSourcePath: "Camera Uploads/b.jpg", photoMapListingSize: 20, photoMapListingModifiedTime: 200, photoMapMediaKind: "photo"},
    {path: "Camera Uploads/c.jpg", photoMapSourcePath: "Camera Uploads/c.jpg", photoMapListingSize: 30, photoMapListingModifiedTime: 300, photoMapMediaKind: "photo"},
  ];
  const merged = cache.mergePhotoMapCacheCandidates(candidates, [
    {path: "Camera Uploads/a.jpg", size: 10, modified_time: 100, status: "error", reason: "range-or-parser-failure"},
    {path: "Camera Uploads/b.jpg", size: 20, modified_time: 200, status: "error", reason: "queue-worker-failure"},
    {path: "Camera Uploads/c.jpg", size: 30, modified_time: 300, status: "error", reason: "not-jpeg"},
  ]);
  assert.deepEqual(merged.cached.map((e) => e.item.path), ["Camera Uploads/c.jpg"]);
  assert.deepEqual(merged.pending.map((i) => i.path), ["Camera Uploads/a.jpg", "Camera Uploads/b.jpg"]);
});

test("readPhotoMapCache streams byte progress with Content-Length and falls back when compressed", async () => {
  const cache = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/cache.js");
  const encoded = new TextEncoder().encode(JSON.stringify({status: "ok", entries: [{path: "a.jpg"}]}));
  const mid = Math.floor(encoded.byteLength / 2);
  const events = [];
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(encoded.slice(0, mid));
      controller.enqueue(encoded.slice(mid));
      controller.close();
    },
  });
  const entries = await cache.readPhotoMapCache(
    async () => ({
      ok: true,
      headers: new Headers({"content-length": String(encoded.byteLength)}),
      body: stream,
      async json() { throw new Error("should stream instead of calling json()"); },
    }),
    "Camera Uploads",
    undefined,
    "gdrive",
    {onProgress: (done, total) => events.push([done, total])},
  );
  assert.deepEqual(entries, [{path: "a.jpg"}]);
  assert.deepEqual(events, [[mid, encoded.byteLength], [encoded.byteLength, encoded.byteLength]]);

  // Gzip-encoded response falls back cleanly to response.json().
  const gzEntries = await cache.readPhotoMapCache(
    async () => ({
      ok: true,
      headers: new Headers({"content-length": "12", "content-encoding": "gzip"}),
      body: null,
      async json() { return {status: "ok", entries: [{path: "b.jpg"}]}; },
    }),
    "Camera Uploads",
    undefined,
    "gdrive",
    {onProgress: () => {}},
  );
  assert.deepEqual(gzEntries, [{path: "b.jpg"}]);
});
