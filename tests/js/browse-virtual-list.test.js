const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href);
}

test("computeVirtualWindow returns an overscanned visible slice with spacer heights", async () => {
  const virtualList = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/virtual-list.js");
  const windowState = virtualList.computeVirtualWindow({
    rowCount: 100,
    rowHeight: 40,
    scrollTop: 400,
    viewportHeight: 200,
    overscan: 2,
  });

  assert.deepEqual(windowState, {
    startIndex: 8,
    endIndex: 17,
    topSpacerHeight: 320,
    bottomSpacerHeight: 3320,
    totalHeight: 4000,
  });
});

test("shouldVirtualizeRows keeps small listings on the full-render path", async () => {
  global.window = {};
  global.document = {};

  const virtualList = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/virtual-list.js");
  assert.equal(virtualList.shouldVirtualizeRows(9, { threshold: 10 }), false);
  assert.equal(virtualList.shouldVirtualizeRows(10, { threshold: 10 }), true);
});

test("createVirtualRowRecycler reuses a bounded pool as the window moves", async () => {
  const previousWindow = global.window;
  const previousDocument = global.document;
  global.window = {};
  global.document = {};

  try {
    const virtualList = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/virtual-list.js");
    const viewport = { scrollTop: 0, clientHeight: 100 };
    const createdRows = [];
    const updatedRows = [];
    const recycler = virtualList.createVirtualRowRecycler({
      rowCount: 100,
      rowHeight: 10,
      overscan: 1,
      threshold: 10,
      viewport,
      createRow() {
        const row = { hidden: false, poolId: createdRows.length };
        createdRows.push(row);
        return row;
      },
      updateRow(row, item, index) {
        row.hidden = false;
        row.item = item;
        row.index = index;
        updatedRows.push(row);
      },
    });

    recycler.setData(100, (index) => `item-${index}`);
    const firstWindow = recycler.render(true);
    const firstPool = createdRows.slice();

    assert.equal(firstWindow.startIndex, 0);
    assert.equal(firstWindow.endIndex, 12);
    assert.equal(createdRows.length, 12);
    assert.equal(recycler.getState().mountedCount, 12);

    viewport.scrollTop = 500;
    const secondWindow = recycler.render(true);

    assert.equal(secondWindow.startIndex, 49);
    assert.equal(secondWindow.endIndex, 61);
    assert.equal(createdRows.length, 12);
    assert.deepEqual(createdRows, firstPool);
    assert.deepEqual(
      createdRows.map((row) => row.index),
      Array.from({ length: 12 }, (_, offset) => 49 + offset),
    );
    assert.equal(updatedRows.length, 24);
  } finally {
    if (previousWindow === undefined) delete global.window;
    else global.window = previousWindow;
    if (previousDocument === undefined) delete global.document;
    else global.document = previousDocument;
  }
});

test("createVirtualRowRecycler publishes the measured row height to row adapters", async () => {
  const previousWindow = global.window;
  const previousDocument = global.document;
  global.window = {};
  global.document = {};

  try {
    const virtualList = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/virtual-list.js");
    const updates = [];
    const recycler = virtualList.createVirtualRowRecycler({
      rowCount: 20,
      rowHeight: 10,
      overscan: 1,
      threshold: 10,
      viewport: { scrollTop: 0, clientHeight: 100 },
      createRow() {
        return { hidden: false };
      },
      updateRow(_row, _item, _index, _slot, _windowState, recyclerState) {
        updates.push({
          rowHeight: recyclerState.rowHeight,
          rowHeightMeasured: recyclerState.rowHeightMeasured,
        });
      },
      measureRowHeight() {
        return 24;
      },
    });

    recycler.render(true);

    assert.equal(recycler.getState().rowHeight, 24);
    assert.equal(recycler.getState().rowHeightMeasured, true);
    assert.deepEqual(updates.at(-1), { rowHeight: 24, rowHeightMeasured: true });
  } finally {
    if (previousWindow === undefined) delete global.window;
    else global.window = previousWindow;
    if (previousDocument === undefined) delete global.document;
    else global.document = previousDocument;
  }
});

test("rowIndexForScrollPosition maps the scrollbar position across the full sorted result set", async () => {
  const virtualList = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/virtual-list.js");

  assert.equal(virtualList.rowIndexForScrollPosition({
    rowCount: 40,
    rowHeight: 44,
    viewportHeight: 420,
    scrollTop: 0,
  }), 0);

  assert.equal(virtualList.rowIndexForScrollPosition({
    rowCount: 40,
    rowHeight: 44,
    viewportHeight: 420,
    scrollTop: (40 * 44 - 420) / 2,
  }), 20);

  assert.equal(virtualList.rowIndexForScrollPosition({
    rowCount: 40,
    rowHeight: 44,
    viewportHeight: 420,
    scrollTop: (40 * 44) - 420,
  }), 39);
});

test("scroll preview row mapping respects the active filtered sort order", async () => {
  const virtualList = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/virtual-list.js");
  const browseSearch = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/search.js");
  const browseSort = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/sort.js");
  const rows = [
    { id: "file:0028", display_name: "2024-03-01 0028.jpg", path: "Camera Uploads/2024-03-01 0028.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0028.jpg", sort_type: "image", sort_status: "Synced", sort_size: 28, sort_date: 28 },
    { id: "file:0003", display_name: "2024-03-01 0003.jpg", path: "Camera Uploads/2024-03-01 0003.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0003.jpg", sort_type: "image", sort_status: "Synced", sort_size: 3, sort_date: 3 },
    { id: "file:0035", display_name: "2024-03-01 0035.jpg", path: "Camera Uploads/2024-03-01 0035.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0035.jpg", sort_type: "image", sort_status: "Synced", sort_size: 35, sort_date: 35 },
    { id: "file:0031", display_name: "2024-03-01 0031.jpg", path: "Camera Uploads/2024-03-01 0031.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0031.jpg", sort_type: "image", sort_status: "Synced", sort_size: 31, sort_date: 31 },
    { id: "file:0039", display_name: "2024-03-01 0039.jpg", path: "Camera Uploads/2024-03-01 0039.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0039.jpg", sort_type: "image", sort_status: "Synced", sort_size: 39, sort_date: 39 },
    { id: "file:0033", display_name: "2024-03-01 0033.jpg", path: "Camera Uploads/2024-03-01 0033.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0033.jpg", sort_type: "image", sort_status: "Synced", sort_size: 33, sort_date: 33 },
    { id: "file:0011", display_name: "2024-03-01 0011.jpg", path: "Camera Uploads/2024-03-01 0011.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0011.jpg", sort_type: "image", sort_status: "Synced", sort_size: 11, sort_date: 11 },
    { id: "file:0038", display_name: "2024-03-01 0038.jpg", path: "Camera Uploads/2024-03-01 0038.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0038.jpg", sort_type: "image", sort_status: "Synced", sort_size: 38, sort_date: 38 },
    { id: "file:0030", display_name: "2024-03-01 0030.jpg", path: "Camera Uploads/2024-03-01 0030.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0030.jpg", sort_type: "image", sort_status: "Synced", sort_size: 30, sort_date: 30 },
    { id: "file:0032", display_name: "2024-03-01 0032.jpg", path: "Camera Uploads/2024-03-01 0032.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0032.jpg", sort_type: "image", sort_status: "Synced", sort_size: 32, sort_date: 32 },
    { id: "file:0037", display_name: "2024-03-01 0037.jpg", path: "Camera Uploads/2024-03-01 0037.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0037.jpg", sort_type: "image", sort_status: "Synced", sort_size: 37, sort_date: 37 },
    { id: "file:0036", display_name: "2024-03-01 0036.jpg", path: "Camera Uploads/2024-03-01 0036.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0036.jpg", sort_type: "image", sort_status: "Synced", sort_size: 36, sort_date: 36 },
    { id: "file:0034", display_name: "2024-03-01 0034.jpg", path: "Camera Uploads/2024-03-01 0034.jpg", kind: "file", status_label: "Synced", type_label: "image", sort_name: "2024-03-01 0034.jpg", sort_type: "image", sort_status: "Synced", sort_size: 34, sort_date: 34 },
  ];

  const filteredRows = browseSearch.filterBrowseRows(rows, { query: "003", kind: "all", status: "all", type: "all" });
  const sortedRows = browseSort.sortBrowseRows(filteredRows, "name", "asc");
  const rowIndex = virtualList.rowIndexForScrollPosition({
    rowCount: sortedRows.length,
    rowHeight: 44,
    viewportHeight: 420,
    scrollTop: (sortedRows.length * 44) - 420,
  });

  assert.equal(sortedRows.length, 11);
  assert.equal(rowIndex, 10);
  assert.equal(sortedRows[rowIndex].display_name, "2024-03-01 0039.jpg");
});

test("createVirtualRowRecycler recycles only entering rows on overlapping scroll and preserves DOM order", async () => {
  const previousWindow = global.window;
  const previousDocument = global.document;
  global.window = {};
  global.document = {};

  try {
    const virtualList = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/virtual-list.js");
    const viewport = { scrollTop: 0, clientHeight: 40 };
    const domOrder = [];
    let updateCalls = [];
    let nextId = 0;

    function moveInDom(row, ref) {
      const existing = domOrder.indexOf(row);
      if (existing !== -1) domOrder.splice(existing, 1);
      if (ref) {
        const refIdx = domOrder.indexOf(ref);
        if (refIdx !== -1) {
          domOrder.splice(refIdx, 0, row);
          return;
        }
      }
      domOrder.push(row);
    }

    const recycler = virtualList.createVirtualRowRecycler({
      rowCount: 100,
      rowHeight: 10,
      overscan: 1,
      threshold: 10,
      viewport,
      createRow() {
        const row = { hidden: false, id: nextId++ };
        return row;
      },
      mountRow(row) {
        moveInDom(row, null);
      },
      insertRowBefore(row, ref) {
        moveInDom(row, ref);
      },
      updateRow(row, item, index) {
        row.item = item;
        row.index = index;
        updateCalls.push({ id: row.id, index });
      },
    });

    recycler.setData(100, (index) => `item-${index}`);
    const w0 = recycler.render(true);
    // Initial window: [0, 6) -> 6 rows updated.
    assert.deepEqual([w0.startIndex, w0.endIndex], [0, 6]);
    assert.equal(updateCalls.length, 6);
    assert.deepEqual(domOrder.filter((r) => !r.hidden).map((r) => r.index), [0, 1, 2, 3, 4, 5]);

    // Scroll down by 2 rows: [0, 6) -> [1, 7) (scrollTop=20 -> start=2-1=1, end=1+4+2=7).
    updateCalls = [];
    viewport.scrollTop = 20;
    const w1 = recycler.render(false);
    assert.deepEqual([w1.startIndex, w1.endIndex], [1, 7]);
    // Only the 1 newly entering row (index 6) should be updated!
    assert.deepEqual(updateCalls.map((c) => c.index), [6]);
    assert.deepEqual(domOrder.filter((r) => !r.hidden).map((r) => r.index), [1, 2, 3, 4, 5, 6]);

    // Scroll down 2 more rows: [1, 7) -> [3, 9). Only indices 7 and 8 updated!
    updateCalls = [];
    viewport.scrollTop = 40;
    const w2 = recycler.render(false);
    assert.deepEqual([w2.startIndex, w2.endIndex], [3, 9]);
    assert.deepEqual(updateCalls.map((c) => c.index), [7, 8]);
    assert.deepEqual(domOrder.filter((r) => !r.hidden).map((r) => r.index), [3, 4, 5, 6, 7, 8]);

    // Scroll back UP 2 rows: [3, 9) -> [1, 7). Only indices 1 and 2 updated, prepended in order!
    updateCalls = [];
    viewport.scrollTop = 20;
    const w3 = recycler.render(false);
    assert.deepEqual([w3.startIndex, w3.endIndex], [1, 7]);
    assert.deepEqual(updateCalls.map((c) => c.index), [1, 2]);
    assert.deepEqual(domOrder.filter((r) => !r.hidden).map((r) => r.index), [1, 2, 3, 4, 5, 6]);

    // Shrink viewport so spare rows become hidden, then jump & force render -> DOM order remains exact.
    viewport.clientHeight = 20;
    const w4 = recycler.render(false);
    assert.deepEqual([w4.startIndex, w4.endIndex], [1, 5]);
    assert.deepEqual(domOrder.filter((r) => !r.hidden).map((r) => r.index), [1, 2, 3, 4]);

    viewport.clientHeight = 40;
    viewport.scrollTop = 500;
    const w5 = recycler.render(true);
    assert.deepEqual([w5.startIndex, w5.endIndex], [49, 55]);
    assert.deepEqual(domOrder.filter((r) => !r.hidden).map((r) => r.index), [49, 50, 51, 52, 53, 54]);
  } finally {
    if (previousWindow === undefined) delete global.window;
    else global.window = previousWindow;
    if (previousDocument === undefined) delete global.document;
    else global.document = previousDocument;
  }
});
