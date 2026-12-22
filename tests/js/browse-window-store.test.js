const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModule(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href + `?t=${Date.now()}`);
}

function makeRows(offset, count) {
  const rows = [];
  for (let i = 0; i < count; i += 1) {
    const idx = offset + i;
    rows.push({
      id: `file:Camera Uploads/IMG_${String(idx).padStart(6, "0")}.jpg`,
      path: `Camera Uploads/IMG_${String(idx).padStart(6, "0")}.jpg`,
      display_name: `IMG_${String(idx).padStart(6, "0")}.jpg`,
      kind: "file",
      is_dir: false,
      type_label: "jpg",
      status_label: "Dropbox Only",
      sort_name: `img_${String(idx).padStart(6, "0")}.jpg`,
      sort_size: 1024 + idx,
      sort_date: 1700000000 + idx,
    });
  }
  return rows;
}

function makeWindowPayload({offset = 0, limit = 200, totalCount = 500000, revision = "w-1-abc", rows = null}) {
  const actualCount = Math.max(0, Math.min(limit, totalCount - offset));
  const pageRows = rows || makeRows(offset, actualCount);
  return {
    windowed: true,
    window: {
      offset,
      limit,
      returned_count: pageRows.length,
      total_count: totalCount,
      unfiltered_total_count: totalCount,
      window_revision: revision,
      type_options: ["jpg", "mp4"],
      reveal_index: null,
    },
    rows: pageRows,
  };
}

test("browse window store enforces bounded LRU page cap when scrubbing across 500k rows", async () => {
  const {createBrowseWindowStore, buildWindowQueryKey} = await importModule(
    "dropbox_browser/assets/js/browse/window-store.js",
  );
  const store = createBrowseWindowStore({pageSize: 200, maxPages: 6, overscanRows: 0, maxConcurrent: 4});
  const qKey = buildWindowQueryKey({path: "Camera Uploads", backend: "dropbox", sort: "name", dir: "asc"}, {});
  store.configureFromPayload(makeWindowPayload({offset: 0, limit: 200, totalCount: 500000}), qKey);

  // Scrub across 50 distinct pages spanning 0..499,999.
  for (let step = 1; step <= 50; step += 1) {
    const targetIndex = Math.min(499800, step * 9800);
    const promises = store.ensureRange(
      targetIndex,
      targetIndex + 40,
      async ({offset, limit}) => makeWindowPayload({offset, limit, totalCount: 500000}),
    );
    await Promise.all(promises);
    const stats = store.getStats();
    assert.ok(stats.cachedPages <= 6, `Expected <= 6 cached pages, got ${stats.cachedPages}`);
    assert.ok(stats.cachedRows <= 1200, `Expected <= 1200 cached rows, got ${stats.cachedRows}`);
  }

  // Most recently scrubbed page is present; oldest page 0 was evicted.
  assert.equal(store.getRow(0), null);
  assert.notEqual(store.getRow(490000), null);
  assert.equal(store.getRow(490000).display_name, "IMG_490000.jpg");
});

test("browse window store deduplicates inflight requests and handles window_revision change", async () => {
  const {createBrowseWindowStore, buildWindowQueryKey} = await importModule(
    "dropbox_browser/assets/js/browse/window-store.js",
  );
  const store = createBrowseWindowStore({pageSize: 200, maxPages: 6, overscanRows: 20, maxConcurrent: 2});
  const qKey = buildWindowQueryKey({path: "Camera Uploads", backend: "dropbox", sort: "name", dir: "asc"}, {});
  store.configureFromPayload(makeWindowPayload({offset: 0, limit: 200, totalCount: 10000, revision: "w-1"}), qKey);

  const requestedOffsets = [];
  let resolveFetch = null;
  const fetchFn = ({offset, limit}) => {
    requestedOffsets.push(offset);
    return new Promise((resolve) => {
      resolveFetch = () => resolve(makeWindowPayload({offset, limit, totalCount: 10001, revision: "w-2"}));
    });
  };

  let loadedEvents = [];
  const p1 = store.ensureRange(2040, 2070, fetchFn, (ev) => loadedEvents.push(ev));
  const p2 = store.ensureRange(2040, 2070, fetchFn, (ev) => loadedEvents.push(ev));
  assert.equal(p1.length, 1);
  assert.equal(p2.length, 0); // Deduplicated!
  assert.deepEqual(requestedOffsets, [2000]);

  resolveFetch();
  await Promise.all(p1);

  assert.equal(loadedEvents.length, 1);
  assert.equal(loadedEvents[0].revisionChanged, true);
  // Stale page 0 was evicted on revision mismatch; fresh page 10 (offset 2000) retained!
  assert.equal(store.getRow(0), null);
  assert.equal(store.getRow(2000).display_name, "IMG_002000.jpg");
  assert.equal(store.getStats().totalCount, 10001);
  assert.equal(store.getStats().revision, "w-2");
});

test("browse window store aborts stale inflight requests when queryKey changes", async () => {
  const {createBrowseWindowStore, buildWindowQueryKey} = await importModule(
    "dropbox_browser/assets/js/browse/window-store.js",
  );
  const store = createBrowseWindowStore({pageSize: 200, maxPages: 6, overscanRows: 0, maxConcurrent: 2});
  const keyAsc = buildWindowQueryKey({path: "Camera Uploads", backend: "dropbox", sort: "name", dir: "asc"}, {});
  const keyDesc = buildWindowQueryKey({path: "Camera Uploads", backend: "dropbox", sort: "name", dir: "desc"}, {});
  store.configureFromPayload(makeWindowPayload({offset: 0, limit: 200, totalCount: 10000, revision: "w-1"}), keyAsc);

  let aborted = false;
  let resolveStale = null;
  const p = store.ensureRange(4000, 4020, ({offset, limit, signal}) => {
    if (signal) {
      signal.addEventListener("abort", () => { aborted = true; });
    }
    return new Promise((resolve) => {
      resolveStale = () => resolve(makeWindowPayload({offset, limit, totalCount: 10000, revision: "w-1"}));
    });
  });

  // Switch sort direction -> aborts inflight and clears old cache.
  store.configureFromPayload(makeWindowPayload({offset: 0, limit: 200, totalCount: 10000, revision: "w-1"}), keyDesc);
  assert.equal(aborted, true);

  resolveStale();
  await Promise.all(p);
  // Late stale response must NOT be inserted into the new sort's cache.
  assert.equal(store.getRow(4000), null);
  assert.equal(store.getStats().cachedPages, 1);
});

test("buildBrowseListingEndpoint emits offset, limit, and filter params only when requested", async () => {
  const {buildBrowseListingEndpoint} = await importModule("dropbox_browser/assets/js/browse/api.js");
  const baseUrl = buildBrowseListingEndpoint({
    path: "Camera Uploads",
    sort: "size",
    dir: "desc",
    filters: {query: "IMG", kind: "file", status: "Synced", type: "jpg"},
  });
  assert.ok(!baseUrl.includes("offset="));
  assert.ok(!baseUrl.includes("q="));

  const winUrl = buildBrowseListingEndpoint({
    path: "Camera Uploads",
    sort: "size",
    dir: "desc",
    filters: {query: "IMG", kind: "file", status: "Synced", type: "jpg"},
  }, {
    offset: 400,
    limit: 200,
    includeFilters: true,
  });
  const parsed = new URL("http://127.0.0.1" + winUrl);
  assert.equal(parsed.searchParams.get("offset"), "400");
  assert.equal(parsed.searchParams.get("limit"), "200");
  assert.equal(parsed.searchParams.get("q"), "IMG");
  assert.equal(parsed.searchParams.get("kind"), "file");
  assert.equal(parsed.searchParams.get("status"), "Synced");
  assert.equal(parsed.searchParams.get("type"), "jpg");
});

test("applyBrowseSnapshot populates and resets windowed metadata cleanly", async () => {
  const {createBrowseState, applyBrowseSnapshot} = await importModule("dropbox_browser/assets/js/browse/state.js");
  const state = createBrowseState({path: "Camera Uploads"});
  applyBrowseSnapshot(state, {
    page: {path: "Camera Uploads"},
    sort: {current_key: "date", current_direction: "desc"},
    windowed: true,
    window: {
      offset: 200,
      limit: 200,
      total_count: 50000,
      unfiltered_total_count: 60000,
      window_revision: "w-5-xyz",
      type_options: ["jpg", "mp4"],
      reveal_index: 250,
    },
    rows: makeRows(200, 200),
  });
  assert.equal(state.windowed, true);
  assert.equal(state.windowTotalCount, 50000);
  assert.equal(state.windowUnfilteredTotalCount, 60000);
  assert.equal(state.windowRevision, "w-5-xyz");
  assert.deepEqual(state.windowTypeOptions, ["jpg", "mp4"]);
  assert.equal(state.windowRevealIndex, 250);

  // Navigating to a normal non-windowed folder resets windowed flags.
  applyBrowseSnapshot(state, {
    page: {path: "Small"},
    rows: makeRows(0, 5),
  });
  assert.equal(state.windowed, false);
  assert.equal(state.windowTotalCount, 5);
  assert.equal(state.windowRevision, "");
  assert.equal(state.windowRevealIndex, null);
});

test("computeVirtualWindow compresses spacer height cleanly for 500k-row folders", async () => {
  const {
    MAX_VIRTUAL_SPACER_HEIGHT,
    computeVirtualWindow,
    rowIndexForScrollPosition,
    scrollOffsetForVirtualRow,
  } = await importModule("dropbox_browser/assets/js/browse/virtual-list.js");

  const rowCount = 500000;
  const rowHeight = 33;
  const viewportHeight = 500;
  const maxDomScroll = MAX_VIRTUAL_SPACER_HEIGHT - viewportHeight;

  const topWin = computeVirtualWindow({rowCount, rowHeight, scrollTop: 0, viewportHeight, overscan: 6});
  assert.equal(topWin.startIndex, 0);
  assert.equal(topWin.totalHeight, MAX_VIRTUAL_SPACER_HEIGHT);

  const midWin = computeVirtualWindow({rowCount, rowHeight, scrollTop: maxDomScroll / 2, viewportHeight, overscan: 6});
  assert.ok(midWin.startIndex > 240000 && midWin.startIndex < 260000, `Unexpected mid startIndex=${midWin.startIndex}`);
  assert.ok(midWin.topSpacerHeight + midWin.bottomSpacerHeight <= MAX_VIRTUAL_SPACER_HEIGHT);

  const botWin = computeVirtualWindow({rowCount, rowHeight, scrollTop: maxDomScroll, viewportHeight, overscan: 6});
  assert.equal(botWin.endIndex, rowCount);
  assert.equal(botWin.bottomSpacerHeight, 0);
  assert.equal(rowIndexForScrollPosition({rowCount, rowHeight, scrollTop: maxDomScroll, viewportHeight}), rowCount - 1);

  const revealScroll = scrollOffsetForVirtualRow({rowIndex: 375000, rowCount, rowHeight, viewportHeight});
  const revealWin = computeVirtualWindow({rowCount, rowHeight, scrollTop: revealScroll, viewportHeight, overscan: 6});
  assert.ok(revealWin.startIndex <= 375000 && revealWin.endIndex > 375000);

  // Verify compressed scroll mapping identity between computeVirtualWindow and rowIndexForScrollPosition
  // at both 27k and 500k rows across multiple scroll fractions.
  for (const count of [27000, 500000]) {
    const maxScroll = MAX_VIRTUAL_SPACER_HEIGHT - viewportHeight;
    for (const frac of [0, 0.25, 0.5, 0.75, 1]) {
      const sTop = Math.round(maxScroll * frac);
      const idx = rowIndexForScrollPosition({rowCount: count, rowHeight, scrollTop: sTop, viewportHeight});
      const win = computeVirtualWindow({rowCount: count, rowHeight, scrollTop: sTop, viewportHeight, overscan: 6});
      assert.ok(idx >= win.startIndex && idx < win.endIndex, `Diverged at count=${count} frac=${frac}: idx=${idx}, win=[${win.startIndex}, ${win.endIndex})`);
    }
  }
});

test("abortInflight bumps generation so late response does not repopulate cache", async () => {
  const {createBrowseWindowStore, buildWindowQueryKey} = await importModule(
    "dropbox_browser/assets/js/browse/window-store.js",
  );
  const store = createBrowseWindowStore({pageSize: 200, maxPages: 6, overscanRows: 0, maxConcurrent: 2});
  const qKey = buildWindowQueryKey({path: "Camera Uploads", backend: "dropbox", sort: "name", dir: "asc"}, {});
  store.configureFromPayload(makeWindowPayload({offset: 0, limit: 200, totalCount: 10000, revision: "w-1"}), qKey);

  let resolveLate = null;
  const p = store.ensureRange(2000, 2020, ({offset, limit}) => new Promise((resolve) => {
    resolveLate = () => resolve(makeWindowPayload({offset, limit, totalCount: 10000, revision: "w-1"}));
  }));

  // Abort without changing queryKey (like in-place refresh does).
  store.abortInflight();
  resolveLate();
  await Promise.all(p);
  assert.equal(store.getRow(2000), null);
});

test("window fetch error triggers onPageError and recovers on subsequent retry", async () => {
  const {createBrowseWindowStore, buildWindowQueryKey} = await importModule(
    "dropbox_browser/assets/js/browse/window-store.js",
  );
  const store = createBrowseWindowStore({pageSize: 200, maxPages: 6, overscanRows: 0, maxConcurrent: 2});
  const qKey = buildWindowQueryKey({path: "Camera Uploads", backend: "dropbox", sort: "name", dir: "asc"}, {});
  store.configureFromPayload(makeWindowPayload({offset: 0, limit: 200, totalCount: 10000, revision: "w-1"}), qKey);

  const errors = [];
  await Promise.all(store.ensureRange(
    2000,
    2020,
    async () => { throw new Error("HTTP 502"); },
    null,
    (err, pageIdx, attempts) => errors.push({msg: err.message, pageIdx, attempts}),
  ));
  assert.equal(errors.length, 1);
  assert.equal(errors[0].attempts, 1);
  assert.ok(store.getPageError(2000));

  // Retry succeeds and clears page error.
  await Promise.all(store.ensureRange(
    2000,
    2020,
    async ({offset, limit}) => makeWindowPayload({offset, limit, totalCount: 10000, revision: "w-1"}),
  ));
  assert.equal(store.getPageError(2000), null);
  assert.equal(store.getRow(2000).display_name, "IMG_002000.jpg");
});

test("Photo Map pages through all windows of a huge folder instead of stopping at the first 200 rows", async () => {
  const host = await importModule("dropbox_browser/assets/js/photo-map.js");
  const {createPhotoMapDocument, popupText} = require("./photo-map-test-fixtures");
  const popupDoc = createPhotoMapDocument();
  const makeEl = (init = {}) => Object.assign({
    hidden: false,
    value: "",
    textContent: "",
    dataset: {},
    classList: {toggle() {}},
    addEventListener() {},
    setAttribute(k, v) { this[k] = v; },
  }, init);
  const elements = {
    "photo-map-pane": makeEl(),
    "photo-map-date-range": makeEl({value: "all"}),
    "photo-map-custom-range": makeEl(),
    "photo-map-date-from": makeEl(),
    "photo-map-date-to": makeEl(),
    "photo-map-grouping-distance": makeEl({value: "20"}),
    "photo-map-refresh": makeEl(),
    "photo-map-status": makeEl(),
    "photo-map-map": makeEl(),
  };
  const win = {
    L: {
      map() { return {setView() {}, invalidateSize() {}, remove() {}, on() {}, off() {}}; },
      tileLayer() { return {addTo() {}}; },
      markerClusterGroup() { return {addTo() {}, addLayer() {}, removeLayer() {}}; },
      marker() { return {bindPopup(c) { this.p = popupText(c); }, setPopupContent() {}, on() {}}; },
    },
    addEventListener() {},
    Settings: {get() { return "server-log"; }},
    // Browse client reports windowed=true with only 200 cached rows out of 2500 total.
    DropboxBrowseClient: {
      getCurrentListing() {
        return {path: "Camera Uploads", windowed: true, loading: false, rows: makeRows(0, 200)};
      },
    },
  };
  const doc = {
    body: {dataset: {currentFolderPath: "Camera Uploads", clientRender: "1"}},
    getElementById(id) { return elements[id] || null; },
    createElement: popupDoc.createElement,
    querySelector() { return null; },
    addEventListener() {},
  };

  const fetchedUrls = [];
  const totalPhotos = 2500;
  const fetchImpl = async (url) => {
    const u = String(url);
    fetchedUrls.push(u);
    if (u.startsWith("/photo-map/endpoints/cache")) {
      return {ok: true, json: async () => ({entries: {}})};
    }
    if (u.startsWith("/browse/endpoints/listing")) {
      const parsed = new URL("http://127.0.0.1" + u);
      const offset = Number(parsed.searchParams.get("offset") || 0);
      const limit = Number(parsed.searchParams.get("limit") || 200);
      const rows = makeRows(offset, Math.min(limit, Math.max(0, totalPhotos - offset)));
      return {
        ok: true,
        json: async () => ({
          page: {path: "Camera Uploads"},
          windowed: true,
          window: {
            offset,
            limit,
            returned_count: rows.length,
            total_count: totalPhotos,
            unfiltered_total_count: totalPhotos,
            window_revision: "w-pm-1",
          },
          rows,
        }),
      };
    }
    return {ok: true, arrayBuffer: async () => new Uint8Array([0xff, 0xd8]).buffer, headers: {get() { return ""; }}};
  };

  const api = host.initPhotoMap({document: doc, window: win, fetchImpl});
  await api.activate();

  // Wait until Photo Map finishes paging all 3 windows (0, 1000, 2000).
  const deadline = Date.now() + 2000;
  while (Date.now() < deadline) {
    if (fetchedUrls.some((u) => u.includes("offset=2000"))) break;
    await new Promise((r) => setTimeout(r, 10));
  }
  const listingFetches = fetchedUrls.filter((u) => u.startsWith("/browse/endpoints/listing"));
  assert.ok(listingFetches.some((u) => u.includes("offset=0&limit=1000")));
  assert.ok(listingFetches.some((u) => u.includes("offset=1000&limit=1000")));
  assert.ok(listingFetches.some((u) => u.includes("offset=2000&limit=1000")));
  api.deactivate();
});
