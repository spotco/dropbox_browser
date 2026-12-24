const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href);
}

test("isPreviewableImageHref accepts browser-previewable image file links", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/image-hover-preview.js");

  assert.equal(
    mod.isPreviewableImageHref("/file?path=Camera+Uploads%2F2020-04-05+12.20.39.png&source=remote", "http://127.0.0.1:8000/"),
    true,
  );
  assert.equal(
    mod.isPreviewableImageHref("/file?path=Photos%2Fcover.JPG&source=local", "http://127.0.0.1:8000/"),
    true,
  );
  assert.equal(
    mod.isPreviewableImageHref("/file?path=music%2Falpha.mp3&source=remote", "http://127.0.0.1:8000/"),
    false,
  );
  assert.equal(
    mod.isPreviewableImageHref("/download?path=Camera+Uploads%2F2020-04-05+12.20.39.png&source=remote", "http://127.0.0.1:8000/"),
    false,
  );
});

test("readLoadedThumbnailSrc returns loaded row thumbnail src only when state is loaded", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/image-hover-preview.js");
  const thumbnailHref = "/thumbnail?path=Camera+Uploads%2Fcover.jpg&source=remote";
  const iconHref = "/assets/icons/material-icon-theme/image.svg";

  function makeLink(state, src) {
    return {
      querySelector: function (selector) {
        if (selector !== ".file-icon[data-thumbnail-href]") return null;
        return {
          getAttribute: function (name) {
            if (name === "data-thumbnail-href") return thumbnailHref;
            if (name === "data-thumbnail-state") return state;
            if (name === "src") return src;
            return "";
          },
        };
      },
    };
  }

  assert.equal(mod.readLoadedThumbnailSrc(makeLink("loaded", thumbnailHref)), thumbnailHref);
  assert.equal(mod.readLoadedThumbnailSrc(makeLink("loading", thumbnailHref)), "");
  assert.equal(mod.readLoadedThumbnailSrc(makeLink("loaded", iconHref)), "");
  assert.equal(mod.readLoadedThumbnailSrc(null), "");
});

test("computeHoverPreviewPosition centers on the pointer and clamps into the viewport", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/image-hover-preview.js");

  assert.deepEqual(
    mod.computeHoverPreviewPosition(
      {x: 400, y: 300},
      {width: 200, height: 120},
      {width: 1000, height: 800},
      18,
    ),
    {left: 418, top: 162},
  );

  assert.deepEqual(
    mod.computeHoverPreviewPosition(
      {x: 25, y: 30},
      {width: 220, height: 160},
      {width: 640, height: 480},
      18,
    ),
    {left: 43, top: 48},
  );

  assert.deepEqual(
    mod.computeHoverPreviewPosition(
      {x: 630, y: 470},
      {width: 220, height: 160},
      {width: 640, height: 480},
      18,
    ),
    {left: 402, top: 292},
  );
});

test("readPathFromHref does not decode canonical percent escapes a second time", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/image-hover-preview.js");

  assert.equal(
    mod.readPathFromHref("/file?path=Music%2F100%2525.jpg&source=remote", "http://127.0.0.1:8000/"),
    "Music/100%25.jpg",
  );
  assert.equal(
    mod.isPreviewableImageHref("/file?path=Music%2F100%2525.jpg&source=remote", "http://127.0.0.1:8000/"),
    true,
  );
  assert.equal(
    mod.readPathFromHref("/file?path=notes.txt%252Ejpg&source=remote", "http://127.0.0.1:8000/"),
    "notes.txt%2Ejpg",
  );
  assert.equal(
    mod.isPreviewableImageHref("/file?path=notes.txt%252Ejpg&source=remote", "http://127.0.0.1:8000/"),
    false,
  );
});

test("resolveHoverPreviewSource uses preview thumbnail for remote raster images and keeps /file for local, gif, and svg", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/image-hover-preview.js");

  function makeLink(href, thumbHref, thumbKind = "photo") {
    return {
      href,
      getAttribute: (n) => (n === "href" ? href : ""),
      querySelector: (sel) => {
        if (sel !== ".file-icon[data-thumbnail-href]" || !thumbHref) return null;
        return {
          getAttribute: (n) => {
            if (n === "data-thumbnail-href") return thumbHref;
            if (n === "data-thumbnail-kind") return thumbKind;
            return "";
          },
        };
      },
    };
  }

  // Remote JPEG with thumbnail_href -> preview-sized /thumbnail
  const remoteJpg = mod.resolveHoverPreviewSource(
    makeLink(
      "/file?backend=dropbox&path=Camera+Uploads%2Fphoto.jpg&path_schema=2",
      "/thumbnail?backend=dropbox&path=Camera+Uploads%2Fphoto.jpg&path_schema=2",
    ),
    "http://127.0.0.1:8000/",
  );
  assert.equal(
    remoteJpg.primaryUrl,
    "/thumbnail?backend=dropbox&path=Camera+Uploads%2Fphoto.jpg&path_schema=2&size=1024&mode=preview",
  );
  assert.equal(remoteJpg.fallbackUrl, "/file?backend=dropbox&path=Camera+Uploads%2Fphoto.jpg&path_schema=2");

  // Local JPEG -> direct /file (already local and fast)
  const localJpg = mod.resolveHoverPreviewSource(
    makeLink(
      "/file?backend=local&path=Photos%2Flocal.jpg&path_schema=2",
      "/thumbnail?backend=local&path=Photos%2Flocal.jpg&path_schema=2",
    ),
    "http://127.0.0.1:8000/",
  );
  assert.equal(localJpg.primaryUrl, "/file?backend=local&path=Photos%2Flocal.jpg&path_schema=2");

  // Remote GIF and SVG -> keep /file so animation/vector quality is preserved
  const remoteGif = mod.resolveHoverPreviewSource(
    makeLink(
      "/file?backend=dropbox&path=Memes%2Fanim.gif&path_schema=2",
      "/thumbnail?backend=dropbox&path=Memes%2Fanim.gif&path_schema=2",
    ),
    "http://127.0.0.1:8000/",
  );
  assert.equal(remoteGif.primaryUrl, "/file?backend=dropbox&path=Memes%2Fanim.gif&path_schema=2");

  const remoteSvg = mod.resolveHoverPreviewSource(
    makeLink(
      "/file?backend=dropbox&path=Icons%2Flogo.svg&path_schema=2",
      "/thumbnail?backend=dropbox&path=Icons%2Flogo.svg&path_schema=2",
    ),
    "http://127.0.0.1:8000/",
  );
  assert.equal(remoteSvg.primaryUrl, "/file?backend=dropbox&path=Icons%2Flogo.svg&path_schema=2");
});

test("initImageHoverPreview debounces rapid sweeps, aborts in-flight fetch on pointerout, and falls back to /file on thumbnail error", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/image-hover-preview.js");

  // Minimal fake DOM + window harness for unit-testing lifecycle without browser overhead.
  const listeners = new Map();
  const winListeners = new Map();
  const timers = [];
  let nextTimerId = 1;
  const revokedUrls = [];
  let blobUrlSeq = 0;

  function makeEl(tag) {
    const attrs = new Map();
    const classes = new Set();
    return {
      tagName: tag,
      id: "",
      className: "",
      dataset: {},
      style: {},
      textContent: "",
      parentNode: null,
      classList: {
        add: (c) => classes.add(c),
        remove: (c) => classes.delete(c),
        contains: (c) => classes.has(c),
      },
      setAttribute: (k, v) => attrs.set(k, String(v)),
      getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
      removeAttribute: (k) => attrs.delete(k),
      getBoundingClientRect: () => ({ width: 240, height: 180 }),
      querySelector: function (sel) {
        if (!this._children) {
          this._children = {
            ".browse-image-hover-preview-thumbnail": makeEl("IMG"),
            ".browse-image-hover-preview-shade": makeEl("DIV"),
            ".browse-image-hover-preview-loading": makeEl("DIV"),
            ".browse-image-hover-preview-image": makeEl("IMG"),
            ".browse-image-hover-preview-caption": makeEl("DIV"),
          };
        }
        return this._children[sel] || null;
      },
    };
  }

  let previewRoot = null;
  const fakeDoc = {
    body: {
      appendChild: (el) => {
        previewRoot = el;
        el.parentNode = fakeDoc.body;
      },
      removeChild: (el) => {
        if (previewRoot === el) previewRoot = null;
        el.parentNode = null;
      },
    },
    getElementById: (id) => (previewRoot && previewRoot.id === id ? previewRoot : null),
    createElement: (tag) => makeEl(tag),
  };

  const fetchCalls = [];
  const fakeWin = {
    location: { href: "http://127.0.0.1:8000/?path=Camera+Uploads" },
    innerWidth: 1280,
    innerHeight: 800,
    URL: {
      createObjectURL: () => `blob:preview-${++blobUrlSeq}`,
      revokeObjectURL: (u) => revokedUrls.push(u),
    },
    AbortController,
    setTimeout: (fn, ms) => {
      const entry = { id: nextTimerId++, fn, ms, cleared: false };
      timers.push(entry);
      return entry.id;
    },
    clearTimeout: (id) => {
      const entry = timers.find((t) => t.id === id);
      if (entry) entry.cleared = true;
    },
    addEventListener: (ev, fn) => winListeners.set(ev, fn),
    removeEventListener: (ev) => winListeners.delete(ev),
    fetch: (url, opts) => {
      const record = { url, signal: opts && opts.signal, aborted: false };
      if (record.signal) {
        record.signal.addEventListener("abort", () => {
          record.aborted = true;
        });
      }
      fetchCalls.push(record);
      return new Promise((resolve, reject) => {
        record.resolve = resolve;
        record.reject = reject;
      });
    },
  };

  const fakeRoot = {
    contains: () => true,
    addEventListener: (ev, fn) => listeners.set(ev, fn),
    removeEventListener: (ev) => listeners.delete(ev),
  };

  function makeLink(name, path) {
    const href = `/file?backend=dropbox&path=${encodeURIComponent(path)}&path_schema=2`;
    const thumbHref = `/thumbnail?backend=dropbox&path=${encodeURIComponent(path)}&path_schema=2`;
    const link = {
      href,
      textContent: name,
      getAttribute: (k) => (k === "href" ? href : null),
      closest: (sel) => (sel === "a.name" ? link : null),
      contains: () => false,
      querySelector: (sel) => {
        if (sel !== ".file-icon[data-thumbnail-href]") return null;
        return {
          getAttribute: (k) => {
            if (k === "data-thumbnail-href") return thumbHref;
            if (k === "data-thumbnail-kind") return "photo";
            if (k === "data-thumbnail-state") return "loaded";
            if (k === "src") return thumbHref;
            return "";
          },
        };
      },
    };
    return link;
  }

  const cleanup = mod.initImageHoverPreview({
    document: fakeDoc,
    window: fakeWin,
    root: fakeRoot,
    hoverDelayMs: 120,
  });

  try {
    const linkA = makeLink("a.jpg", "Camera Uploads/a.jpg");
    const linkB = makeLink("b.jpg", "Camera Uploads/b.jpg");

    // 1) Rapid sweep across linkA (pointerover then pointerout before 120ms debounce) -> ZERO fetches!
    listeners.get("pointerover")({ target: linkA, clientX: 100, clientY: 200 });
    assert.equal(fetchCalls.length, 0, "must debounce before firing network request");
    listeners.get("pointerout")({ target: linkA, relatedTarget: null });
    for (const t of timers.filter((e) => !e.cleared)) t.fn();
    assert.equal(fetchCalls.length, 0, "cancelled debounce timer must not fire fetch");

    // 2) Dwell on linkA -> fires preview thumbnail fetch; pointerout immediately aborts it!
    listeners.get("pointerover")({ target: linkA, clientX: 100, clientY: 200 });
    for (const t of timers.filter((e) => !e.cleared)) {
      t.cleared = true;
      t.fn();
    }
    assert.equal(fetchCalls.length, 1);
    assert.match(fetchCalls[0].url, /^\/thumbnail\?.*size=1024&mode=preview$/);
    assert.equal(fetchCalls[0].aborted, false);
    listeners.get("pointerout")({ target: linkA, relatedTarget: null });
    assert.equal(fetchCalls[0].aborted, true, "pointerout must abort in-flight hover preview fetch");

    // 3) Dwell on linkB where /thumbnail fails (404) -> falls back to original /file URL!
    listeners.get("pointerover")({ target: linkB, clientX: 120, clientY: 240 });
    for (const t of timers.filter((e) => !e.cleared)) {
      t.cleared = true;
      t.fn();
    }
    assert.equal(fetchCalls.length, 2);
    assert.match(fetchCalls[1].url, /^\/thumbnail\?.*size=1024&mode=preview$/);
    fetchCalls[1].resolve({ ok: false, status: 404 });
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(fetchCalls.length, 3, "should fall back to /file when preview thumbnail fails");
    assert.equal(fetchCalls[2].url, linkB.href);
    fetchCalls[2].resolve({ ok: true, status: 200, blob: async () => ({ size: 123 }) });
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(previewRoot.dataset.state, "loaded");
  } finally {
    cleanup();
  }
});
