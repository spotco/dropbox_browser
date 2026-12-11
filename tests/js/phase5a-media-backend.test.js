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

  // Fail closed when a backend-aware 200 HEAD lacks required identity headers
  const missingVersion = await mod.resolveMediaPinViaHead(async () => ({
    status: 200,
    headers: {
      get(name) {
        return name === "X-Resolved-Backend" ? "gdrive" : null;
      },
    },
  }), {
    path: "Music/no-version.mp3",
    backend: "gdrive",
  });
  assert.equal(missingVersion.ok, false);
  assert.equal(missingVersion.kind, "unavailable");
  assert.equal(missingVersion.reason, "missing_identity_headers");

  const missingBackend = await mod.resolveMediaPinViaHead(async () => ({
    status: 200,
    headers: {
      get(name) {
        return name === "X-Source-Version" ? "v1" : null;
      },
    },
  }), {
    path: "Music/no-backend.mp3",
    backend: "gdrive",
  });
  assert.equal(missingBackend.ok, false);
  assert.equal(missingBackend.kind, "unavailable");
  assert.equal(missingBackend.reason, "missing_identity_headers");

  // verifyPinnedMediaViaHead detects 409 drift and header mismatch
  const pin = ok.pin;
  const drift409 = await mod.verifyPinnedMediaViaHead(async () => ({ status: 409 }), pin);
  assert.equal(drift409.ok, false);
  assert.equal(drift409.kind, "drift");

  const driftHeader = await mod.verifyPinnedMediaViaHead(async () => ({
    status: 200,
    headers: {
      get(name) {
        if (name === "X-Resolved-Backend") return "local";
        if (name === "X-Source-Version") return "v-different";
        return null;
      },
    },
  }), pin);
  assert.equal(driftHeader.ok, false);
  assert.equal(driftHeader.kind, "drift");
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

test("video probe cache scopes by backend+version and discards stale async responses for same path across backends", async () => {
  const probeMod = await import(moduleUrl("dropbox_browser/assets/js/video/probe.js"));
  const originalDocument = global.document;
  const originalSessionStorage = global.sessionStorage;
  const originalFetch = global.fetch;
  const store = new Map();

  global.sessionStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
  global.document = {
    body: {
      dataset: {
        activeBackend: "dropbox",
      },
    },
  };

  let resolveSlowDropbox;
  const fetchCalls = [];
  global.fetch = (url) => {
    fetchCalls.push(String(url));
    if (String(url).includes("backend=dropbox")) {
      return new Promise((resolve) => {
        resolveSlowDropbox = () => resolve({
          ok: true,
          status: 200,
          json: async () => ({
            resolved_backend_id: "dropbox",
            source_version: "db-v1",
            duration_seconds: 10,
            audio_streams: [{ index: 1 }],
            subtitle_streams: [],
          }),
        });
      });
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({
        resolved_backend_id: "gdrive",
        source_version: "gd-v1",
        duration_seconds: 25,
        audio_streams: [{ index: 2 }],
        subtitle_streams: [],
      }),
    });
  };

  try {
    const ctx = {
      state: {
        playbackSyncToken: 1,
        activeVideoPin: {
          generation: 1,
          path: "Videos/shared.mp4",
          requestedBackend: "dropbox",
          pinnedBackend: "",
          pinnedVersion: "",
        },
        probeCache: Object.create(null),
        probeFailures: Object.create(null),
        lastProbeError: null,
      },
      activeItemPath: () => "Videos/shared.mp4",
      syncPlaybackProgress: () => {},
      renderAudioTrackSelector: () => {},
      renderSubtitleTrackSelector: () => {},
    };
    probeMod.initProbe(ctx);

    // Pre-seed an unversioned/old-version sessionStorage entry; unpinned selection MUST NOT reuse it.
    ctx.setProbeInSessionStorage("dropbox|db-v0|Videos/shared.mp4", {
      resolved_backend_id: "dropbox",
      source_version: "db-v0",
      duration_seconds: 999,
    });

    // 1. Start slow Dropbox probe for Videos/shared.mp4 (gen 1)
    const dropboxPromise = ctx.loadProbeMetadata({ path: "Videos/shared.mp4" });
    assert.equal(fetchCalls.length, 1);
    assert.match(fetchCalls[0], /backend=dropbox/);

    // 2. User switches to gdrive and starts Videos/shared.mp4 (gen 2, same path!)
    global.document.body.dataset.activeBackend = "gdrive";
    ctx.state.playbackSyncToken = 2;
    const gdrivePin = {
      generation: 2,
      path: "Videos/shared.mp4",
      requestedBackend: "gdrive",
      pinnedBackend: "gdrive",
      pinnedVersion: "gd-v1",
    };
    ctx.state.activeVideoPin = gdrivePin;
    const gdrivePayload = await ctx.loadProbeMetadata({ path: "Videos/shared.mp4" });
    assert.equal(gdrivePayload.resolved_backend_id, "gdrive");
    assert.equal(gdrivePayload.duration_seconds, 25);
    assert.equal(ctx.state.activeVideoPin, gdrivePin);
    assert.equal(ctx.state.probeCache["Videos/shared.mp4"].duration_seconds, 25);

    // 3. Now the stale slow Dropbox probe finally resolves -> MUST NOT clobber gdrive pin or active probeCache!
    resolveSlowDropbox();
    const staleResult = await dropboxPromise;
    assert.equal(staleResult, null);
    assert.equal(ctx.state.activeVideoPin, gdrivePin);
    assert.equal(ctx.state.activeVideoPin.pinnedBackend, "gdrive");
    assert.equal(ctx.state.activeVideoPin.pinnedVersion, "gd-v1");
    assert.equal(ctx.state.probeCache["Videos/shared.mp4"].duration_seconds, 25);

    // 4. Versioned cache hit for exact (gdrive, gd-v1, Videos/shared.mp4) avoids redundant fetch,
    // while a new version (gd-v2) misses and fetches fresh!
    const cachedHit = await ctx.loadProbeMetadata({ path: "Videos/shared.mp4" });
    assert.equal(cachedHit.duration_seconds, 25);
    assert.equal(fetchCalls.length, 2);

    ctx.state.playbackSyncToken = 3;
    ctx.state.activeVideoPin = {
      generation: 3,
      path: "Videos/shared.mp4",
      requestedBackend: "gdrive",
      pinnedBackend: "gdrive",
      pinnedVersion: "gd-v2",
    };
    await ctx.loadProbeMetadata({ path: "Videos/shared.mp4" });
    assert.equal(fetchCalls.length, 3);
    assert.match(fetchCalls[2], /pinned_version=gd-v2/);
  } finally {
    global.document = originalDocument;
    global.sessionStorage = originalSessionStorage;
    global.fetch = originalFetch;
  }
});
