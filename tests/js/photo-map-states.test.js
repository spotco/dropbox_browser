const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href);
}

test("Photo Map state summary distinguishes located, pending, no-location, unsupported, and errors", async () => {
  const states = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/states.js");
  const candidates = [
    {path: "located.jpg", photoMapSourcePath: "located.jpg"},
    {path: "pending.jpg", photoMapSourcePath: "pending.jpg"},
    {path: "no-location.jpg", photoMapSourcePath: "no-location.jpg"},
    {path: "unsupported.heic", photoMapSourcePath: "unsupported.heic"},
    {path: "broken.jpg", photoMapSourcePath: "broken.jpg"},
  ];
  const results = new Map([
    ["located.jpg", {status: "located", latitude: 40, longitude: -74}],
    ["no-location.jpg", {status: "no-location"}],
    ["unsupported.heic", {status: "unsupported"}],
    ["broken.jpg", {status: "error"}],
  ]);

  assert.deepEqual(states.summarizePhotoMapResults(candidates, results), {
    candidateCount: 5,
    pendingCount: 1,
    locatedCount: 1,
    noLocationCount: 1,
    unsupportedCount: 1,
    errorCount: 1,
    locatedItems: [{
      path: "located.jpg",
      photoMapSourcePath: "located.jpg",
      status: "located",
      latitude: 40,
      longitude: -74,
    }],
  });
});

test("Photo Map status messages cover loading, cached, empty, and partial states", async () => {
  const states = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/states.js");

  assert.equal(states.photoMapStatusForSummary({}, "loading").state, "loading");
  assert.equal(states.photoMapStatusForSummary({candidateCount: 0}, "complete").state, "no-media");
  assert.equal(states.photoMapStatusForSummary({candidateCount: 2, locatedCount: 1, pendingCount: 1}, "cached").state, "cached");
  assert.equal(states.photoMapStatusForSummary({candidateCount: 2, locatedCount: 0, noLocationCount: 2}, "complete").state, "no-geotagged");
  const unsupported = states.photoMapStatusForSummary({candidateCount: 2, locatedCount: 0, unsupportedCount: 2}, "complete");
  assert.equal(unsupported.state, "unsupported");
  assert.match(unsupported.message, /2 recognized media use unsupported formats/);
  const mixed = states.photoMapStatusForSummary({candidateCount: 2, locatedCount: 0, noLocationCount: 1, unsupportedCount: 1}, "complete");
  assert.equal(mixed.state, "unsupported");
  assert.match(mixed.message, /1 media had no location/);
  assert.match(mixed.message, /1 recognized media use unsupported formats/);
  assert.equal(states.photoMapStatusForSummary({candidateCount: 2, locatedCount: 1, errorCount: 1}, "complete").state, "partial-errors");
  assert.equal(states.photoMapStatusForSummary({candidateCount: 2, locatedCount: 2}, "complete").state, "ready");
});

test("createPhotoMapProgressTracker is strictly monotonic across warm and cold 3-phase loads", async () => {
  const states = await importModuleFromWorkspace("dropbox_browser/assets/js/photo-map/states.js");

  // Warm load (pending === 0): listing -> cache bytes -> pin mount -> complete (100%).
  const warm = states.createPhotoMapProgressTracker();
  assert.equal(warm.getPercent(), 0);
  assert.equal(warm.setListingProgress(1, 2), 8);
  assert.equal(warm.finishListing(), 15);
  assert.equal(warm.setCacheProgress(50, 100), 35);
  assert.equal(warm.setCacheProgress(10, 100), 35); // never regresses
  assert.equal(warm.setCacheProgress(100, 100), 55);
  assert.equal(warm.finishCache(0), 55);
  assert.equal(warm.setMountProgress(1, 2, 0), 77);
  assert.equal(warm.setMountProgress(2, 2, 0), 99); // never 100% before complete()
  assert.equal(warm.complete(), 100);

  // Cold/partial load (pending > 0): listing -> cache -> metadata -> mount -> complete (100%).
  const cold = states.createPhotoMapProgressTracker();
  assert.equal(cold.finishListing(), 15);
  assert.equal(cold.finishCache(10), 15);
  assert.equal(cold.setMetadataProgress(5, 10), 55);
  assert.equal(cold.setMetadataProgress(10, 10), 95);
  assert.equal(cold.setMountProgress(1, 2, 0), 97);
  assert.equal(cold.setMountProgress(2, 2, 0), 99);
  assert.equal(cold.complete(), 100);

  cold.reset();
  assert.equal(cold.getPercent(), 0);
});
