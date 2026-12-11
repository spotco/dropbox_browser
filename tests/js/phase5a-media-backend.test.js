const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

function moduleUrl(relPath) {
  return pathToFileURL(path.resolve(__dirname, "..", "..", relPath)).href;
}

test("buildMediaFileUrl never combines source with backend or pinned_backend", async () => {
  const mod = await import(moduleUrl("dropbox_browser/assets/js/media-library/backend-playback.js"));

  const localUrl = mod.buildMediaFileUrl({ path: "Music/a.mp3", backend: "local" });
  assert.match(localUrl, /backend=local/);
  assert.doesNotMatch(localUrl, /source=/);

  const pinnedUrl = mod.buildMediaFileUrl({
    path: "Music/a.mp3",
    backend: "gdrive",
    pinnedBackend: "local",
    pinnedVersion: "ver123",
    strict: true,
  });
  assert.match(pinnedUrl, /backend=gdrive/);
  assert.match(pinnedUrl, /pinned_backend=local/);
  assert.match(pinnedUrl, /pinned_version=ver123/);
  assert.match(pinnedUrl, /strict=1/);
  assert.doesNotMatch(pinnedUrl, /source=/);

  const legacyUrl = mod.buildMediaFileUrl({ path: "Music/a.mp3" });
  assert.match(legacyUrl, /source=remote/);
  assert.doesNotMatch(legacyUrl, /backend=/);
});

test("resolveMediaPinViaHead captures X-Resolved-Backend and X-Source-Version and classifies errors", async () => {
  const mod = await import(moduleUrl("dropbox_browser/assets/js/media-library/backend-playback.js"));

  const okFetch = async (url, init) => {
    assert.equal(init.method, "HEAD");
    assert.match(url, /backend=gdrive/);
    return {
      status: 200,
      headers: {
        get(name) {
          const map = {
            "X-Requested-Backend": "gdrive",
            "X-Resolved-Backend": "local",
            "X-Source-Version": "v999",
            "X-Source-Fallback": "1",
          };
          return map[name] || null;
        },
      },
    };
  };
  const ok = await mod.resolveMediaPinViaHead(okFetch, { path: "Music/song.mp3", backend: "gdrive" });
  assert.equal(ok.ok, true);
  assert.equal(ok.pin.pinnedBackend, "local");
  assert.equal(ok.pin.pinnedVersion, "v999");
  assert.equal(ok.pin.fallbackUsed, true);
  assert.match(ok.pin.url, /pinned_backend=local/);
  assert.match(ok.pin.url, /pinned_version=v999/);
  assert.match(ok.pin.url, /strict=1/);

  const notFound = await mod.resolveMediaPinViaHead(async () => ({ status: 404 }), {
    path: "Music/missing.mp3",
    backend: "gdrive",
  });
  assert.equal(notFound.ok, false);
  assert.equal(notFound.kind, "unavailable");

  const down = await mod.resolveMediaPinViaHead(async () => ({ status: 502 }), {
    path: "Music/offline.mp3",
    backend: "gdrive",
  });
  assert.equal(down.ok, false);
  assert.equal(down.kind, "transient");
});

test("createBoundedSkipState prevents infinite loops and enforces cap", async () => {
  const mod = await import(moduleUrl("dropbox_browser/assets/js/media-library/backend-playback.js"));

  const tracker = mod.createBoundedSkipState(50, 3);
  assert.equal(tracker.cap, 3);
  assert.equal(tracker.canTry(0), true);
  tracker.markTried(0);
  assert.equal(tracker.canTry(0), false);
  assert.equal(tracker.canTry(1), true);
  tracker.markTried(1);
  assert.equal(tracker.canTry(2), true);
  tracker.markTried(2);
  // Cap reached -> refuses 4th attempt
  assert.equal(tracker.canTry(3), false);
});

test("waveform cache key isolates identical path/size/mtime across backends and versions", async () => {
  const mod = await import(moduleUrl("dropbox_browser/assets/js/music/waveform/cache-key.js"));

  const base = { remote_path: "Music/a.mp3", size: 1000, mtime: 1700000000 };
  const kDropbox = mod.waveformCacheKey({ ...base, pinned_backend_id: "dropbox", pinned_version: "v1" });
  const kGdrive = mod.waveformCacheKey({ ...base, pinned_backend_id: "gdrive", pinned_version: "v1" });
  const kGdriveV2 = mod.waveformCacheKey({ ...base, pinned_backend_id: "gdrive", pinned_version: "v2" });

  assert.notEqual(kDropbox, kGdrive);
  assert.notEqual(kGdrive, kGdriveV2);
});

test("buildFileSearchEndpoint includes backend and active_only cleanly", async () => {
  const mod = await import(moduleUrl("dropbox_browser/assets/js/file-search-api.js"));

  const url = mod.buildFileSearchEndpoint({
    path: "Photos",
    query: "sunset",
    backend: "local",
    activeOnly: true,
    session: true,
  });
  assert.match(url, /backend=local/);
  assert.match(url, /active_only=1/);
  assert.match(url, /query=sunset/);
});

test("selectPhotoMapCandidates accepts readable local and fallback rows and rejects unreadable ones", async () => {
  const mod = await import(moduleUrl("dropbox_browser/assets/js/photo-map/listing.js"));

  const rows = [
    { kind: "file", path: "local.jpg", remote: false, local: true, readable_in_active_view: true, sort_size: 100, sort_date: 1700000000 },
    { kind: "file", path: "gdrive.jpg", remote: true, local: false, readable_in_active_view: true, sort_size: 200, sort_date: 1700000001 },
    { kind: "file", path: "inactive-only.jpg", remote: false, local: false, readable_in_active_view: false, sort_size: 300, sort_date: 1700000002 },
  ];
  const selected = mod.selectPhotoMapCandidates(rows, "", { preset: "all" }, Date.now());
  assert.deepEqual(selected.map((r) => r.path), ["gdrive.jpg", "local.jpg"]);
});
