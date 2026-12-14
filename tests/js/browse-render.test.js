const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href);
}

test("renderBrowseRowsBody renders canonical folder and file row markup", async () => {
  global.window = {
    SyncControls: {
      renderCell(relPath, kind, status) {
        return `<form data-sync-path="${relPath}" data-kind="${kind}" data-status="${status}"></form>`;
      },
    },
  };

  const render = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/render.js");
  const html = render.renderBrowseRowsBody([
    {
      id: "folder:folder",
      display_name: "folder",
      path: "folder",
      kind: "folder",
      remote: true,
      local: true,
      type_label: "folder",
      icon_href: "/assets/icons/material-icon-theme/folder-base.svg",
      status_label: "Loading",
      status_class: "loading",
      size_display: "—",
      count_display: "",
      date_display: "",
      metadata_complete: false,
      sort_name: "folder",
      sort_date: 0,
      local_copy_path: "C:/tmp/folder",
      folder_href: "/?path=folder",
      sync: { allowed: false, directions: [] },
    },
    {
      id: "file:remote-only.txt",
      display_name: "remote-only.txt",
      path: "remote-only.txt",
      kind: "file",
      remote: true,
      local: false,
      type_label: "txt",
      icon_href: "/assets/icons/material-icon-theme/document.svg",
      status_label: "Dropbox Only",
      status_class: "remote",
      size_display: "10 B",
      count_display: "",
      date_display: "2024-01-02 07:00",
      metadata_complete: true,
      thumbnailable: true,
      thumbnail_source: "remote",
      thumbnail_href: "/thumbnail?path=remote-only.txt&source=remote",
      sort_name: "remote-only.txt",
      sort_date: 1704196800,
      local_copy_path: null,
      preview_href: "/file?path=remote-only.txt&source=remote",
      download_href: "/download?path=remote-only.txt&source=remote",
      sync: { allowed: true, directions: ["dropbox_to_local"] },
    },
  ]);

  assert.match(html, /data-folder-path="folder"/);
  assert.match(html, /data-row-path="folder"/);
  assert.match(html, /data-row-path="remote-only\.txt"/);
  assert.match(html, /data-sync-path="remote-only\.txt"/);
  assert.match(html, /href="\/\?path=folder" title="folder"/);
  assert.match(html, /href="\/file\?path=remote-only\.txt&amp;source=remote"/);
  assert.match(html, /href="\/download\?path=remote-only\.txt&amp;source=remote"/);
  assert.match(html, /class="view-action-link view-action-preview" data-view-action="preview"[^>]*title="Preview"/);
  assert.match(html, /src="\/assets\/icons\/material-icon-theme\/browse-preview\.svg"/);
  assert.match(html, /class="view-action-link view-action-download" data-view-action="download"[^>]*title="Download"/);
  assert.match(html, /src="\/assets\/icons\/material-icon-theme\/browse-download\.svg"/);
  assert.match(html, /class="col-name"/);
  assert.match(html, /class="file-icon-slot"/);
  assert.match(html, /class="file-icon file-icon-thumbnail"/);
  assert.match(html, /data-thumbnail-href="\/thumbnail\?path=remote-only\.txt&amp;source=remote"/);
  assert.match(html, /data-thumbnail-state="idle"/);
  assert.doesNotMatch(html, /Copy Folder Path/);
  assert.doesNotMatch(html, /Copy Filepath/);
  assert.match(html, /calculating…/);
});

test("renderVirtualBrowseRowsBody renders spacer rows around the visible window", async () => {
  global.window = { SyncControls: null };

  const render = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/render.js");
  const html = render.renderVirtualBrowseRowsBody(
    [
      {
        id: "file:one",
        display_name: "one.txt",
        path: "one.txt",
        kind: "file",
        remote: true,
        local: false,
        type_label: "txt",
        icon_href: "/assets/icons/material-icon-theme/document.svg",
        status_label: "Dropbox Only",
        status_class: "remote",
        size_display: "1 B",
        count_display: "",
        date_display: "2024-01-01 00:00",
        metadata_complete: true,
        sort_name: "one.txt",
        sort_date: 1,
        preview_href: "/file?path=one.txt&source=remote",
        download_href: "/download?path=one.txt&source=remote",
        sync: { allowed: false, directions: [] },
      },
      {
        id: "file:two",
        display_name: "two.txt",
        path: "two.txt",
        kind: "file",
        remote: true,
        local: false,
        type_label: "txt",
        icon_href: "/assets/icons/material-icon-theme/document.svg",
        status_label: "Dropbox Only",
        status_class: "remote",
        size_display: "2 B",
        count_display: "",
        date_display: "2024-01-02 00:00",
        metadata_complete: true,
        sort_name: "two.txt",
        sort_date: 2,
        preview_href: "/file?path=two.txt&source=remote",
        download_href: "/download?path=two.txt&source=remote",
        sync: { allowed: false, directions: [] },
      },
      {
        id: "file:three",
        display_name: "three.txt",
        path: "three.txt",
        kind: "file",
        remote: true,
        local: false,
        type_label: "txt",
        icon_href: "/assets/icons/material-icon-theme/document.svg",
        status_label: "Dropbox Only",
        status_class: "remote",
        size_display: "3 B",
        count_display: "",
        date_display: "2024-01-03 00:00",
        metadata_complete: true,
        sort_name: "three.txt",
        sort_date: 3,
        preview_href: "/file?path=three.txt&source=remote",
        download_href: "/download?path=three.txt&source=remote",
        sync: { allowed: false, directions: [] },
      },
    ],
    { startIndex: 1, endIndex: 2, topSpacerHeight: 40, bottomSpacerHeight: 40 },
  );

  assert.match(html, /browse-virtual-spacer/);
  assert.match(html, /height:40px/);
  assert.doesNotMatch(html, /one\.txt/);
  assert.match(html, /two\.txt/);
  assert.doesNotMatch(html, /three\.txt/);
  assert.match(html, /class="browse-cell-scroll browse-cell-scroll-name" data-cell-scroll="name"/);
});

test("cell-scroll helpers preserve offsets on same-row updates and reset on recycled rows", async () => {
  const cellScroll = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/cell-scroll.js");
  const scroller = {
    scrollLeft: 72,
    scrollWidth: 320,
    clientWidth: 120,
    innerHTML: "<span>old</span>",
    getAttribute(attr) {
      return attr === "data-cell-scroll" ? "name" : null;
    },
  };
  const fakeRow = {
    querySelectorAll() {
      return [scroller];
    },
  };
  const captured = cellScroll.captureRowCellScrollOffsets(fakeRow);
  assert.deepEqual(captured, { name: 72 });

  scroller.scrollLeft = 0;
  cellScroll.restoreRowCellScrollOffsets(fakeRow, captured);
  assert.equal(scroller.scrollLeft, 72);

  cellScroll.resetRowCellScrollOffsets(fakeRow);
  assert.equal(scroller.scrollLeft, 0);

  scroller.scrollLeft = 55;
  const fakeTd = {
    querySelector() {
      return scroller;
    },
  };
  assert.equal(cellScroll.setBrowseCellHtml(fakeTd, "<span>old</span>"), false);
  assert.equal(scroller.scrollLeft, 55);
  assert.equal(cellScroll.setBrowseCellHtml(fakeTd, "<span>updated</span>"), true);
  assert.equal(scroller.innerHTML, "<span>updated</span>");
  assert.equal(scroller.scrollLeft, 55);
});

test("initBrowseCellScroll suppresses click after swipe, preserves deliberate tap, ignores .ui-popover, and handles keyboard/wheel", async () => {
  const cellScroll = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/cell-scroll.js");
  const listeners = new Map();
  const root = {
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener() {},
  };
  const emit = (type, ev) => {
    (listeners.get(type) || []).forEach((fn) => fn(ev));
  };

  const scroller = {
    scrollLeft: 0,
    scrollWidth: 320,
    clientWidth: 100,
    classList: { contains: (cls) => cls === "browse-cell-scroll" },
    closest(sel) {
      if (sel === ".browse-cell-scroll") return scroller;
      return null;
    },
  };
  const linkTarget = {
    tagName: "A",
    closest(sel) {
      if (sel === ".browse-cell-scroll") return scroller;
      return null;
    },
  };
  const popoverItemTarget = {
    tagName: "BUTTON",
    closest(sel) {
      if (sel === ".ui-popover") return {};
      if (sel === ".browse-cell-scroll") return scroller;
      return null;
    },
  };

  const api = cellScroll.initBrowseCellScroll({ root });
  try {
    // 1. Horizontal swipe suppresses synthetic click.
    emit("touchstart", { target: linkTarget, touches: [{ clientX: 90, clientY: 20 }] });
    scroller.scrollLeft = 40;
    emit("touchmove", { target: linkTarget, touches: [{ clientX: 50, clientY: 20 }] });
    emit("touchend", { target: linkTarget });
    let prevented = false;
    let stopped = false;
    emit("click", {
      target: linkTarget,
      preventDefault() { prevented = true; },
      stopPropagation() { stopped = true; },
    });
    assert.equal(prevented, true);
    assert.equal(stopped, true);

    // 2. Deliberate tap right after swipe is NOT suppressed.
    emit("touchstart", { target: linkTarget, touches: [{ clientX: 50, clientY: 20 }] });
    emit("touchend", { target: linkTarget });
    prevented = false;
    emit("click", {
      target: linkTarget,
      preventDefault() { prevented = true; },
      stopPropagation() {},
    });
    assert.equal(prevented, false);

    // 3. Events inside in-DOM .ui-popover are ignored by cell-scroll even with horizontal touch drift.
    emit("touchstart", { target: popoverItemTarget, touches: [{ clientX: 90, clientY: 20 }] });
    emit("touchmove", { target: popoverItemTarget, touches: [{ clientX: 60, clientY: 20 }] });
    emit("touchend", { target: popoverItemTarget });
    prevented = false;
    emit("click", {
      target: popoverItemTarget,
      preventDefault() { prevented = true; },
      stopPropagation() {},
    });
    assert.equal(prevented, false);

    // 4. Shift+wheel and ArrowRight scroll horizontally.
    let wheelPrevented = false;
    emit("wheel", {
      target: linkTarget,
      shiftKey: true,
      deltaX: 0,
      deltaY: 30,
      preventDefault() { wheelPrevented = true; },
    });
    assert.equal(wheelPrevented, true);
    assert.equal(scroller.scrollLeft, 70);

    let keyPrevented = false;
    emit("keydown", {
      target: linkTarget,
      key: "ArrowRight",
      altKey: false,
      ctrlKey: false,
      metaKey: false,
      preventDefault() { keyPrevented = true; },
    });
    assert.equal(keyPrevented, true);
    assert.equal(scroller.scrollLeft, 118);
  } finally {
    api.destroy();
  }
});

test("updateBrowseRow skips layout-forcing scrollLeft reads on recycled rows", async () => {
  global.window = { SyncControls: null };
  const render = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/render.js");
  let queryCalls = 0;
  const attrs = new Map([["data-browse-row-id", "file:old"]]);
  const fakeRow = {
    className: "",
    innerHTML: "",
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    setAttribute(name, value) { attrs.set(name, String(value)); },
    removeAttribute(name) { attrs.delete(name); },
    querySelectorAll() {
      queryCalls += 1;
      return [];
    },
  };
  render.updateBrowseRow(fakeRow, {
    id: "file:new",
    display_name: "new.txt",
    path: "new.txt",
    kind: "file",
    remote: true,
    local: false,
    type_label: "txt",
    icon_href: "/assets/icons/material-icon-theme/document.svg",
    status_label: "Dropbox Only",
    status_class: "remote",
    size_display: "5 B",
    count_display: "",
    date_display: "2024-01-01 00:00",
    metadata_complete: true,
    sort_name: "new.txt",
    sort_date: 1,
    preview_href: "/file?path=new.txt&source=remote",
    download_href: "/download?path=new.txt&source=remote",
    sync: { allowed: false, directions: [] },
  });
  assert.equal(queryCalls, 0);
  assert.equal(attrs.get("data-browse-row-id"), "file:new");
});

test("initBrowseCellScroll toggles is-scroll-active on demand and short-circuits vertical swipes", async () => {
  const cellScroll = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/cell-scroll.js");
  const listeners = new Map();
  const root = {
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener() {},
  };
  const emit = (type, ev) => (listeners.get(type) || []).forEach((fn) => fn(ev));
  const classes = new Set(["browse-cell-scroll"]);
  let scrollLeftReads = 0;
  let scrollLeftVal = 0;
  const scroller = {
    scrollWidth: 320,
    clientWidth: 100,
    get scrollLeft() {
      scrollLeftReads += 1;
      return scrollLeftVal;
    },
    set scrollLeft(v) {
      scrollLeftVal = Math.max(0, v);
    },
    classList: {
      contains: (c) => classes.has(c),
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
    },
    closest: (sel) => (sel === ".browse-cell-scroll" ? scroller : null),
  };

  const api = cellScroll.initBrowseCellScroll({ root });
  try {
    // Vertical swipe activates on touchstart, deactivates on first vertical touchmove,
    // and performs zero scrollLeft reads on subsequent vertical touchmove events.
    emit("touchstart", { target: scroller, touches: [{ clientX: 50, clientY: 100 }] });
    assert.equal(classes.has("is-scroll-active"), true);
    const readsAfterStart = scrollLeftReads;
    emit("touchmove", { target: scroller, touches: [{ clientX: 51, clientY: 130 }] });
    assert.equal(classes.has("is-scroll-active"), false);
    emit("touchmove", { target: scroller, touches: [{ clientX: 52, clientY: 170 }] });
    emit("touchmove", { target: scroller, touches: [{ clientX: 52, clientY: 220 }] });
    emit("touchend", { target: scroller });
    assert.equal(scrollLeftReads, readsAfterStart);

    // Horizontal swipe activates jsPan fallback if native scroll hasn't moved yet and keeps is-scroll-active.
    emit("touchstart", { target: scroller, touches: [{ clientX: 90, clientY: 20 }] });
    emit("touchmove", { target: scroller, touches: [{ clientX: 60, clientY: 21 }] });
    assert.equal(scrollLeftVal, 30);
    emit("touchend", { target: scroller });
    assert.equal(classes.has("is-scroll-active"), true);
  } finally {
    api.destroy();
  }
});
