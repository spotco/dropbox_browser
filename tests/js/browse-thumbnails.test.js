const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href + `?t=${Date.now()}`);
}

class FakeClassList {
  constructor(initial) {
    this._values = new Set(initial || []);
  }

  add(value) {
    this._values.add(value);
  }

  contains(value) {
    return this._values.has(value);
  }
}

class FakeIcon {
  constructor(iconHref, thumbnailHref) {
    this.isConnected = true;
    this.attributes = new Map();
    this.classList = new FakeClassList(["file-icon"]);
    this.setAttribute("src", iconHref);
    this.setAttribute("data-thumbnail-state", "idle");
    if (thumbnailHref) this.setAttribute("data-thumbnail-href", thumbnailHref);
  }

  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }

  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
}

class FakeRoot {
  constructor(elements) {
    this.elements = elements || [];
  }

  querySelectorAll(selector) {
    if (selector !== ".file-icon[data-thumbnail-href]") return [];
    return this.elements.filter(function (element) {
      return !!element.getAttribute("data-thumbnail-href");
    });
  }
}

class FakeWindow {
  constructor() {
    this.listeners = new Map();
    this.ioInstances = [];
    this.imageInstances = [];
    const self = this;
    this.IntersectionObserver = class FakeIntersectionObserver {
      constructor(callback, options) {
        this.callback = callback;
        this.options = options;
        this.observed = [];
        self.ioInstances.push(this);
      }

      observe(element) {
        this.observed.push(element);
      }

      disconnect() {
        this.observed = [];
      }

      trigger(element, isIntersecting) {
        this.callback([{
          target: element,
          isIntersecting: !!isIntersecting,
          intersectionRatio: isIntersecting ? 1 : 0,
        }]);
      }
    };
    this.Image = class FakeImage {
      constructor() {
        this.decoding = "";
        this.onload = null;
        this.onerror = null;
        this._src = "";
        self.imageInstances.push(this);
      }

      set src(value) {
        this._src = String(value);
      }

      get src() {
        return this._src;
      }
    };
  }

  addEventListener(name, listener) {
    if (!this.listeners.has(name)) this.listeners.set(name, []);
    this.listeners.get(name).push(listener);
  }

  removeEventListener(name, listener) {
    const listeners = this.listeners.get(name) || [];
    this.listeners.set(name, listeners.filter(function (item) {
      return item !== listener;
    }));
  }

  dispatchEvent(event) {
    const listeners = this.listeners.get(event.type) || [];
    listeners.forEach(function (listener) {
      listener(event);
    });
  }
}

test("browse thumbnails requests only intersecting mounted rows", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const visible = new FakeIcon("/assets/icons/material-icon-theme/image.svg", "/thumbnail?path=one.png&source=remote");
  const hidden = new FakeIcon("/assets/icons/material-icon-theme/image.svg", "/thumbnail?path=two.png&source=remote");
  const root = new FakeRoot([visible, hidden]);
  const controller = mod.initBrowseThumbnails({document: {}, window: win, root: root});

  controller.refresh();

  assert.equal(win.imageInstances.length, 0);
  assert.equal(win.ioInstances.length, 1);
  win.ioInstances[0].trigger(visible, true);

  assert.equal(win.imageInstances.length, 1);
  assert.equal(win.imageInstances[0].src, "/thumbnail?path=one.png&source=remote");
  assert.equal(visible.getAttribute("src"), "/assets/icons/material-icon-theme/image.svg");
  assert.equal(visible.getAttribute("data-thumbnail-state"), "loading");

  win.imageInstances[0].onload();
  assert.equal(visible.getAttribute("src"), "/thumbnail?path=one.png&source=remote");
  assert.equal(visible.getAttribute("data-thumbnail-state"), "loaded");
  assert.equal(hidden.getAttribute("src"), "/assets/icons/material-icon-theme/image.svg");

  controller.cleanup();
});

test("browse thumbnails limits concurrent image loads", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const first = new FakeIcon("/assets/icons/material-icon-theme/image.svg", "/thumbnail?path=one.png&source=remote");
  const second = new FakeIcon("/assets/icons/material-icon-theme/image.svg", "/thumbnail?path=two.png&source=remote");
  const root = new FakeRoot([first, second]);
  const controller = mod.initBrowseThumbnails({document: {}, window: win, root: root, maxConcurrentLoads: 1});

  controller.refresh();
  win.ioInstances[0].trigger(first, true);
  win.ioInstances[0].trigger(second, true);

  assert.equal(win.imageInstances.length, 1);
  assert.equal(win.imageInstances[0].src, "/thumbnail?path=one.png&source=remote");

  win.imageInstances[0].onload();
  assert.equal(first.getAttribute("src"), "/thumbnail?path=one.png&source=remote");
  assert.equal(win.imageInstances.length, 2);
  assert.equal(win.imageInstances[1].src, "/thumbnail?path=two.png&source=remote");

  controller.cleanup();
});

test("browse thumbnails keeps fallback icon after load failure and does not retry in the same page state", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const icon = new FakeIcon(iconHref, "/thumbnail?path=broken.png&source=remote");
  const root = new FakeRoot([icon]);
  const controller = mod.initBrowseThumbnails({document: {}, window: win, root: root});

  controller.refresh();
  win.ioInstances[0].trigger(icon, true);

  assert.equal(win.imageInstances.length, 1);
  win.imageInstances[0].onerror();
  assert.equal(icon.getAttribute("src"), iconHref);
  assert.equal(icon.getAttribute("data-thumbnail-state"), "error");

  controller.refresh();
  win.ioInstances[0].trigger(icon, true);
  assert.equal(win.imageInstances.length, 1);

  controller.cleanup();
});

test("browse thumbnails restores loaded thumbnails after virtual rerender without another request", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const thumbnailHref = "/thumbnail?path=cover.png&source=remote";
  const first = new FakeIcon(iconHref, thumbnailHref);
  const root = new FakeRoot([first]);
  const controller = mod.initBrowseThumbnails({document: {}, window: win, root: root});

  controller.refresh();
  win.ioInstances[0].trigger(first, true);
  win.imageInstances[0].onload();

  first.isConnected = false;
  const replacement = new FakeIcon(iconHref, thumbnailHref);
  root.elements = [replacement];
  controller.refresh();
  win.ioInstances[0].trigger(replacement, true);

  assert.equal(win.imageInstances.length, 1);
  assert.equal(replacement.getAttribute("src"), thumbnailHref);
  assert.equal(replacement.getAttribute("data-thumbnail-state"), "loaded");

  controller.cleanup();
});

test("browse thumbnails applies in-flight success to remounted rows", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const thumbnailHref = "/thumbnail?path=cover.png&source=remote";
  const first = new FakeIcon(iconHref, thumbnailHref);
  const root = new FakeRoot([first]);
  const controller = mod.initBrowseThumbnails({document: {}, window: win, root: root});

  controller.refresh();
  win.ioInstances[0].trigger(first, true);
  assert.equal(win.imageInstances.length, 1);

  first.isConnected = false;
  const replacement = new FakeIcon(iconHref, thumbnailHref);
  root.elements = [replacement];
  controller.refresh();
  win.ioInstances[0].trigger(replacement, true);
  assert.equal(win.imageInstances.length, 1);

  win.imageInstances[0].onload();
  assert.equal(first.getAttribute("src"), iconHref);
  assert.equal(replacement.getAttribute("src"), thumbnailHref);
  assert.equal(replacement.getAttribute("data-thumbnail-state"), "loaded");

  controller.cleanup();
});

test("browse thumbnails defers scroll-one rows until remount but keeps in-flight and loaded results", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const firstHref = "/thumbnail?path=one.png&source=remote";
  const secondHref = "/thumbnail?path=two.png&source=remote";
  const thirdHref = "/thumbnail?path=three.png&source=remote";
  const scrollOneRows = [
    new FakeIcon(iconHref, firstHref),
    new FakeIcon(iconHref, secondHref),
    new FakeIcon(iconHref, thirdHref),
  ];
  const root = new FakeRoot(scrollOneRows);
  const controller = mod.initBrowseThumbnails({
    document: {},
    window: win,
    root: root,
    maxConcurrentLoads: 1,
  });

  controller.refresh();
  win.ioInstances[0].trigger(scrollOneRows[0], true);
  win.ioInstances[0].trigger(scrollOneRows[1], true);
  win.ioInstances[0].trigger(scrollOneRows[2], true);
  assert.equal(win.imageInstances.length, 1);
  assert.equal(win.imageInstances[0].src, firstHref);
  assert.equal(scrollOneRows[1].getAttribute("data-thumbnail-state"), "idle");

  scrollOneRows.forEach(function (row) {
    row.isConnected = false;
  });
  const scrollTwoRow = new FakeIcon(iconHref, "/thumbnail?path=four.png&source=remote");
  root.elements = [scrollTwoRow];
  controller.refresh();
  win.ioInstances[0].trigger(scrollTwoRow, true);
  assert.equal(win.imageInstances.length, 1);

  win.imageInstances[0].onload();
  assert.equal(scrollOneRows[0].getAttribute("src"), iconHref);
  assert.equal(scrollTwoRow.getAttribute("src"), iconHref);
  assert.equal(win.imageInstances.length, 2);
  assert.equal(win.imageInstances[1].src, scrollTwoRow.getAttribute("data-thumbnail-href"));

  scrollTwoRow.isConnected = false;
  const remounted = [firstHref, secondHref, thirdHref].map(function (href) {
    return new FakeIcon(iconHref, href);
  });
  root.elements = remounted;
  controller.refresh();
  remounted.forEach(function (row) {
    win.ioInstances[0].trigger(row, true);
  });

  assert.equal(remounted[0].getAttribute("src"), firstHref);
  assert.equal(remounted[0].getAttribute("data-thumbnail-state"), "loaded");
  assert.equal(remounted[1].getAttribute("src"), iconHref);
  assert.equal(remounted[2].getAttribute("src"), iconHref);

  win.imageInstances[1].onload();
  assert.equal(win.imageInstances.length, 3);
  assert.equal(win.imageInstances[2].src, secondHref);

  win.imageInstances[2].onload();
  assert.equal(remounted[1].getAttribute("src"), secondHref);
  assert.equal(win.imageInstances.length, 4);
  assert.equal(win.imageInstances[3].src, thirdHref);

  controller.cleanup();
});

test("browse thumbnails resets failed and loaded urls on folder change", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const thumbnailHref = "/thumbnail?path=cover.png&source=remote";
  const icon = new FakeIcon(iconHref, thumbnailHref);
  const root = new FakeRoot([icon]);
  const controller = mod.initBrowseThumbnails({document: {}, window: win, root: root});

  controller.refresh();
  win.ioInstances[0].trigger(icon, true);
  win.imageInstances[0].onerror();
  assert.equal(icon.getAttribute("data-thumbnail-state"), "error");

  win.dispatchEvent({type: "browse-folder-changed"});
  controller.refresh();
  win.ioInstances[0].trigger(icon, true);
  assert.equal(win.imageInstances.length, 2);

  controller.cleanup();
});

test("browse thumbnails incremental refresh(changedRows) observes only new rows without disconnecting observer", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const row1Icon = new FakeIcon(iconHref, "/thumbnail?path=one.png&source=remote");
  const row2Icon = new FakeIcon(iconHref, "/thumbnail?path=two.png&source=remote");
  const row2Root = new FakeRoot([row2Icon]);
  const root = new FakeRoot([row1Icon]);
  const controller = mod.initBrowseThumbnails({document: {}, window: win, root: root});

  controller.refresh();
  assert.deepEqual(win.ioInstances[0].observed, [row1Icon]);

  root.elements.push(row2Icon);
  controller.refresh([row2Root]);
  assert.deepEqual(win.ioInstances[0].observed, [row1Icon, row2Icon]);

  controller.cleanup();
});

test("browse thumbnails uses fetch+AbortController to cancel off-screen requests, cache blob URLs, and pause during scrubbing", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const fetchCalls = [];
  const revokedUrls = [];
  let blobSeq = 0;
  win.AbortController = AbortController;
  win.URL = {
    createObjectURL: () => `blob:thumb-${++blobSeq}`,
    revokeObjectURL: (url) => revokedUrls.push(url),
  };
  win.fetch = (url, opts) => new Promise((resolve, reject) => {
    const entry = { url, signal: opts.signal, resolve, reject, aborted: false };
    opts.signal.addEventListener("abort", () => {
      entry.aborted = true;
      const err = new Error("Aborted");
      err.name = "AbortError";
      reject(err);
    });
    fetchCalls.push(entry);
  });

  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const a = new FakeIcon(iconHref, "/thumbnail?path=a.jpg&source=remote");
  const b = new FakeIcon(iconHref, "/thumbnail?path=b.jpg&source=remote");
  const root = new FakeRoot([a, b]);
  const controller = mod.initBrowseThumbnails({ document: {}, window: win, root });

  controller.refresh();
  win.ioInstances[0].trigger(a, true);
  assert.equal(fetchCalls.length, 1);

  // Scrolling off-screen aborts in-flight fetch without marking failed
  win.ioInstances[0].trigger(a, false);
  assert.equal(fetchCalls[0].aborted, true);
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(a.getAttribute("data-thumbnail-state"), "idle");

  // Re-entering viewport loads cleanly via blob URL and caches it without refetching
  win.ioInstances[0].trigger(a, true);
  assert.equal(fetchCalls.length, 2);
  fetchCalls[1].resolve({ ok: true, blob: async () => ({ size: 12 }) });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(a.getAttribute("src"), "blob:thumb-1");
  assert.equal(a.getAttribute("data-thumbnail-state"), "loaded");

  // Pausing during scrollbar drag aborts in-flight requests and defers new ones until unpaused
  win.ioInstances[0].trigger(b, true);
  assert.equal(fetchCalls.length, 3);
  controller.setPaused(true);
  assert.equal(fetchCalls[2].aborted, true);

  controller.cleanup();
  assert.deepEqual(revokedUrls, ["blob:thumb-1"]);
});

test("browse thumbnails abortInflight cancels in-flight fetches immediately for navigation", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const fetchCalls = [];
  win.AbortController = AbortController;
  win.URL = {
    createObjectURL: () => "blob:thumb-nav",
    revokeObjectURL: () => {},
  };
  win.fetch = (url, opts) => new Promise((resolve, reject) => {
    const entry = { url, signal: opts.signal, resolve, reject, aborted: false };
    opts.signal.addEventListener("abort", () => {
      entry.aborted = true;
      const err = new Error("Aborted");
      err.name = "AbortError";
      reject(err);
    });
    fetchCalls.push(entry);
  });

  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const a = new FakeIcon(iconHref, "/thumbnail?path=Camera%20Uploads/a.jpg&backend=dropbox");
  const b = new FakeIcon(iconHref, "/thumbnail?path=Camera%20Uploads/b.jpg&backend=dropbox");
  const root = new FakeRoot([a, b]);
  const controller = mod.initBrowseThumbnails({ document: {}, window: win, root });

  controller.refresh();
  win.ioInstances[0].trigger(a, true);
  win.ioInstances[0].trigger(b, true);
  assert.equal(fetchCalls.length, 2);
  assert.equal(typeof controller.abortInflight, "function");

  controller.abortInflight();
  assert.equal(fetchCalls[0].aborted, true);
  assert.equal(fetchCalls[1].aborted, true);
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(a.getAttribute("data-thumbnail-state"), "idle");
  assert.equal(b.getAttribute("data-thumbnail-state"), "idle");

  // Also verify browse-navigation-start event aborts in-flight fetches immediately.
  win.ioInstances[0].trigger(a, true);
  assert.equal(fetchCalls.length, 3);
  win.dispatchEvent({ type: "browse-navigation-start" });
  assert.equal(fetchCalls[2].aborted, true);

  controller.cleanup();
});

test("browse thumbnails does not permanently cache transient 503/504 errors in failedUrls", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const fetchCalls = [];
  let blobSeq = 0;
  win.AbortController = AbortController;
  win.URL = {
    createObjectURL: () => `blob:thumb-retry-${++blobSeq}`,
    revokeObjectURL: () => {},
  };
  win.fetch = (url, opts) => new Promise((resolve, reject) => {
    fetchCalls.push({ url, signal: opts.signal, resolve, reject });
  });

  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const transientIcon = new FakeIcon(iconHref, "/thumbnail?path=transient.jpg&backend=dropbox");
  const permanentIcon = new FakeIcon(iconHref, "/thumbnail?path=missing.jpg&backend=dropbox");
  const root = new FakeRoot([transientIcon, permanentIcon]);
  const controller = mod.initBrowseThumbnails({ document: {}, window: win, root });

  controller.refresh();
  win.ioInstances[0].trigger(transientIcon, true);
  win.ioInstances[0].trigger(permanentIcon, true);
  assert.equal(fetchCalls.length, 2);

  // 504 Gateway Timeout must NOT poison failedUrls; 404 Not Found MUST still be cached as failed.
  fetchCalls[0].resolve({ ok: false, status: 504 });
  fetchCalls[1].resolve({ ok: false, status: 404 });
  await new Promise((r) => setTimeout(r, 10));

  assert.equal(transientIcon.getAttribute("data-thumbnail-state"), "idle");
  assert.equal(permanentIcon.getAttribute("data-thumbnail-state"), "error");

  // Re-triggering both: 504 retries and succeeds; 404 stays skipped in failedUrls.
  win.ioInstances[0].trigger(transientIcon, true);
  win.ioInstances[0].trigger(permanentIcon, true);
  assert.equal(fetchCalls.length, 3);
  assert.equal(fetchCalls[2].url, "/thumbnail?path=transient.jpg&backend=dropbox");

  // 503 Service Unavailable must also remain retryable.
  fetchCalls[2].resolve({ ok: false, status: 503 });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(transientIcon.getAttribute("data-thumbnail-state"), "idle");

  win.ioInstances[0].trigger(transientIcon, true);
  assert.equal(fetchCalls.length, 4);
  fetchCalls[3].resolve({ ok: true, status: 200, blob: async () => ({ size: 10 }) });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(transientIcon.getAttribute("data-thumbnail-state"), "loaded");
  assert.equal(transientIcon.getAttribute("src"), "blob:thumb-retry-1");

  controller.cleanup();
});

test("browse thumbnails debounces uncached fetches during scroll settle while restoring cached immediately", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const fetchCalls = [];
  let blobSeq = 0;
  win.AbortController = AbortController;
  win.setTimeout = setTimeout;
  win.clearTimeout = clearTimeout;
  win.URL = {
    createObjectURL: () => `blob:settle-${++blobSeq}`,
    revokeObjectURL: () => {},
  };
  win.fetch = (url, opts) => new Promise((resolve, reject) => {
    const entry = { url, signal: opts.signal, resolve, reject, aborted: false };
    opts.signal.addEventListener("abort", () => {
      entry.aborted = true;
      const err = new Error("Aborted");
      err.name = "AbortError";
      reject(err);
    });
    fetchCalls.push(entry);
  });

  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const cachedIcon = new FakeIcon(iconHref, "/thumbnail?path=cached.jpg&backend=dropbox");
  const uncachedIcon = new FakeIcon(iconHref, "/thumbnail?path=uncached.jpg&backend=dropbox");
  const root = new FakeRoot([cachedIcon, uncachedIcon]);
  const controller = mod.initBrowseThumbnails({ document: {}, window: win, root, settleDelayMs: 40 });

  // Pre-load cachedIcon when not scrolling (starts immediately at 0ms).
  controller.refresh();
  win.ioInstances[0].trigger(cachedIcon, true);
  assert.equal(fetchCalls.length, 1);
  fetchCalls[0].resolve({ ok: true, status: 200, blob: async () => ({ size: 8 }) });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(cachedIcon.getAttribute("src"), "blob:settle-1");

  // Simulate active scrolling: cachedIcon restores immediately on remount, uncachedIcon waits for settle.
  cachedIcon.setAttribute("src", iconHref);
  cachedIcon.setAttribute("data-thumbnail-state", "idle");
  win.dispatchEvent({ type: "scroll" });
  win.ioInstances[0].trigger(cachedIcon, true);
  win.ioInstances[0].trigger(uncachedIcon, true);

  assert.equal(cachedIcon.getAttribute("src"), "blob:settle-1");
  assert.equal(fetchCalls.length, 1, "uncached fetch must wait for scroll settle");

  // After settleDelayMs, uncachedIcon starts fetching.
  await new Promise((r) => setTimeout(r, 65));
  assert.equal(fetchCalls.length, 2);
  assert.equal(fetchCalls[1].url, "/thumbnail?path=uncached.jpg&backend=dropbox");

  controller.cleanup();
});

test("browse thumbnails prioritizes images ahead of videos and caps concurrent video thumbnails", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const fetchCalls = [];
  let blobSeq = 0;
  win.AbortController = AbortController;
  win.URL = {
    createObjectURL: () => `blob:prio-${++blobSeq}`,
    revokeObjectURL: () => {},
  };
  win.fetch = (url, opts) => new Promise((resolve, reject) => {
    fetchCalls.push({ url, signal: opts.signal, resolve, reject });
  });

  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const v1 = new FakeIcon(iconHref, "/video/endpoints/thumbnail?path=v1.mov&backend=dropbox");
  const v2 = new FakeIcon(iconHref, "/video/endpoints/thumbnail?path=v2.mov&backend=dropbox");
  const v3 = new FakeIcon(iconHref, "/video/endpoints/thumbnail?path=v3.mov&backend=dropbox");
  const img1 = new FakeIcon(iconHref, "/thumbnail?path=img1.jpg&backend=dropbox");
  const img2 = new FakeIcon(iconHref, "/thumbnail?path=img2.jpg&backend=dropbox");
  const root = new FakeRoot([v1, v2, v3, img1, img2]);
  const controller = mod.initBrowseThumbnails({
    document: {},
    window: win,
    root,
    maxConcurrentLoads: 4,
    maxConcurrentVideoLoads: 1,
  });

  controller.refresh();
  // Queue 3 videos first, then 2 images.
  win.ioInstances[0].trigger(v1, true);
  win.ioInstances[0].trigger(v2, true);
  win.ioInstances[0].trigger(v3, true);
  win.ioInstances[0].trigger(img1, true);
  win.ioInstances[0].trigger(img2, true);

  // Only 1 video may be in flight at once, so v1 + img1 + img2 start immediately (3 active, v2 & v3 queued).
  assert.deepEqual(
    fetchCalls.map((c) => c.url),
    [
      "/video/endpoints/thumbnail?path=v1.mov&backend=dropbox",
      "/thumbnail?path=img1.jpg&backend=dropbox",
      "/thumbnail?path=img2.jpg&backend=dropbox",
    ],
  );

  // Once v1 finishes, v2 starts (still at most 1 video active).
  fetchCalls[0].resolve({ ok: true, status: 200, blob: async () => ({ size: 10 }) });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(fetchCalls.length, 4);
  assert.equal(fetchCalls[3].url, "/video/endpoints/thumbnail?path=v2.mov&backend=dropbox");

  controller.cleanup();
});

test("browse thumbnails batches >=2 settled Dropbox images into one POST /thumbnails/prefetch before GETs", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const fetchCalls = [];
  let blobSeq = 0;
  win.AbortController = AbortController;
  win.setTimeout = setTimeout;
  win.clearTimeout = clearTimeout;
  win.URL = {
    createObjectURL: () => `blob:batch-${++blobSeq}`,
    revokeObjectURL: () => {},
  };
  win.fetch = (url, opts) => new Promise((resolve, reject) => {
    const entry = { url, opts: opts || {}, signal: opts && opts.signal, resolve, reject, aborted: false };
    if (opts && opts.signal) {
      opts.signal.addEventListener("abort", () => {
        entry.aborted = true;
        const err = new Error("Aborted");
        err.name = "AbortError";
        reject(err);
      });
    }
    fetchCalls.push(entry);
  });

  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const d1 = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=Camera%20Uploads%2F1.jpg&path_schema=2");
  const d2 = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=Camera%20Uploads%2F2.png&path_schema=2");
  const d3 = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=Camera%20Uploads%2F3.jpg&path_schema=2");
  const localIcon = new FakeIcon(iconHref, "/thumbnail?path=local.jpg&source=local&path_schema=2");
  const gdriveIcon = new FakeIcon(iconHref, "/thumbnail?backend=gdrive&path=gd.jpg&path_schema=2");
  const videoIcon = new FakeIcon(iconHref, "/video/endpoints/thumbnail?backend=dropbox&path=v.mp4&path_schema=2");
  const root = new FakeRoot([d1, d2, d3, localIcon, gdriveIcon, videoIcon]);
  const controller = mod.initBrowseThumbnails({ document: {}, window: win, root, settleDelayMs: 30 });

  controller.refresh();
  win.dispatchEvent({ type: "scroll" });
  win.ioInstances[0].callback([
    { target: d1, isIntersecting: true, intersectionRatio: 1 },
    { target: d2, isIntersecting: true, intersectionRatio: 1 },
    { target: d3, isIntersecting: true, intersectionRatio: 1 },
    { target: localIcon, isIntersecting: true, intersectionRatio: 1 },
    { target: gdriveIcon, isIntersecting: true, intersectionRatio: 1 },
    { target: videoIcon, isIntersecting: true, intersectionRatio: 1 },
  ]);
  assert.equal(fetchCalls.length, 0, "must wait for scroll settle");

  await new Promise((r) => setTimeout(r, 50));
  // First fetch is one POST /thumbnails/prefetch containing ONLY the 3 Dropbox images;
  // local, gdrive, and video proceed immediately via GET without waiting for the Dropbox batch.
  const prefetchCall = fetchCalls.find((c) => c.url === "/thumbnails/prefetch");
  assert.ok(prefetchCall, "expected POST /thumbnails/prefetch");
  assert.equal(prefetchCall.opts.method, "POST");
  const body = JSON.parse(prefetchCall.opts.body);
  assert.deepEqual(
    body.items.map((item) => item.path),
    ["Camera Uploads/1.jpg", "Camera Uploads/2.png", "Camera Uploads/3.jpg"],
  );
  const immediateGets = fetchCalls.filter((c) => c.url !== "/thumbnails/prefetch").map((c) => c.url);
  assert.deepEqual(immediateGets, [
    "/thumbnail?path=local.jpg&source=local&path_schema=2",
    "/thumbnail?backend=gdrive&path=gd.jpg&path_schema=2",
    "/video/endpoints/thumbnail?backend=dropbox&path=v.mp4&path_schema=2",
  ]);

  // Resolve immediate non-batch GETs and prefetch POST -> now all 3 Dropbox GETs fire immediately (hitting disk cache).
  fetchCalls.filter((c) => c.url !== "/thumbnails/prefetch").forEach((c) => {
    c.resolve({ ok: true, status: 200, blob: async () => ({ size: 10 }) });
  });
  prefetchCall.resolve({
    ok: true,
    status: 200,
    json: async () => ({ prefetched: body.items.map((i) => i.path), cache_hits: 0, generated: 3, supported: true }),
  });
  await new Promise((r) => setTimeout(r, 15));
  const dropboxGets = fetchCalls.filter((c) => c.url.indexOf("Camera%20Uploads") !== -1);
  assert.equal(dropboxGets.length, 3);

  controller.cleanup();
});

test("browse thumbnails aborts active batch prefetch on scroll-away and remembers supported=false fallback", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const fetchCalls = [];
  let blobSeq = 0;
  win.AbortController = AbortController;
  win.URL = {
    createObjectURL: () => `blob:abort-${++blobSeq}`,
    revokeObjectURL: () => {},
  };
  win.fetch = (url, opts) => new Promise((resolve, reject) => {
    const entry = { url, opts: opts || {}, signal: opts && opts.signal, resolve, reject, aborted: false };
    if (opts && opts.signal) {
      opts.signal.addEventListener("abort", () => {
        entry.aborted = true;
        const err = new Error("Aborted");
        err.name = "AbortError";
        reject(err);
      });
    }
    fetchCalls.push(entry);
  });

  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const a = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=a.jpg&path_schema=2");
  const b = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=b.jpg&path_schema=2");
  const root = new FakeRoot([a, b]);
  const controller = mod.initBrowseThumbnails({ document: {}, window: win, root, settleDelayMs: 0 });

  controller.refresh();
  win.ioInstances[0].callback([
    { target: a, isIntersecting: true, intersectionRatio: 1 },
    { target: b, isIntersecting: true, intersectionRatio: 1 },
  ]);
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, "/thumbnails/prefetch");

  // Scroll both rows out of viewport -> active prefetch aborts immediately.
  win.ioInstances[0].callback([
    { target: a, isIntersecting: false, intersectionRatio: 0 },
    { target: b, isIntersecting: false, intersectionRatio: 0 },
  ]);
  assert.equal(fetchCalls[0].aborted, true);
  await new Promise((r) => setTimeout(r, 10));

  // Scrolling back triggers prefetch again (aborted batch was not marked prefetched).
  win.ioInstances[0].callback([
    { target: a, isIntersecting: true, intersectionRatio: 1 },
    { target: b, isIntersecting: true, intersectionRatio: 1 },
  ]);
  assert.equal(fetchCalls.length, 2);
  assert.equal(fetchCalls[1].url, "/thumbnails/prefetch");

  // Server responds with supported=false -> falls back immediately to GETs and never POSTs again.
  fetchCalls[1].resolve({
    ok: true,
    status: 200,
    json: async () => ({ prefetched: [], cache_hits: 0, generated: 0, supported: false }),
  });
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(fetchCalls.length, 4);
  assert.equal(fetchCalls[2].url, "/thumbnail?backend=dropbox&path=a.jpg&path_schema=2");
  assert.equal(fetchCalls[3].url, "/thumbnail?backend=dropbox&path=b.jpg&path_schema=2");

  // Even after folder change, dropbox stays remembered as unsupported for this session.
  win.dispatchEvent({ type: "browse-folder-changed" });
  const c = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=c.jpg&path_schema=2");
  const d = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=d.jpg&path_schema=2");
  root.elements = [c, d];
  controller.refresh();
  win.ioInstances[0].callback([
    { target: c, isIntersecting: true, intersectionRatio: 1 },
    { target: d, isIntersecting: true, intersectionRatio: 1 },
  ]);
  assert.equal(fetchCalls.length, 6);
  assert.equal(fetchCalls[4].url, "/thumbnail?backend=dropbox&path=c.jpg&path_schema=2");
  assert.equal(fetchCalls[5].url, "/thumbnail?backend=dropbox&path=d.jpg&path_schema=2");

  controller.cleanup();
});

test("browse thumbnails caps each POST /thumbnails/prefetch batch at 25 items in viewport order", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const fetchCalls = [];
  win.AbortController = AbortController;
  win.URL = {
    createObjectURL: () => "blob:cap",
    revokeObjectURL: () => {},
  };
  win.fetch = (url, opts) => new Promise((resolve, reject) => {
    fetchCalls.push({ url, opts: opts || {}, resolve, reject });
  });

  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const icons = [];
  for (let i = 1; i <= 30; i += 1) {
    icons.push(new FakeIcon(iconHref, `/thumbnail?backend=dropbox&path=img_${i}.jpg&path_schema=2`));
  }
  const root = new FakeRoot(icons);
  const controller = mod.initBrowseThumbnails({ document: {}, window: win, root, settleDelayMs: 0 });

  controller.refresh();
  win.ioInstances[0].callback(icons.map((el) => ({ target: el, isIntersecting: true, intersectionRatio: 1 })));
  const prefetchCall = fetchCalls.find((c) => c.url === "/thumbnails/prefetch");
  assert.ok(prefetchCall);
  const body = JSON.parse(prefetchCall.opts.body);
  assert.equal(body.items.length, 25);
  assert.equal(body.items[0].path, "img_1.jpg");
  assert.equal(body.items[24].path, "img_25.jpg");
  // Overflow items 26..30 must NOT spawn individual GET /thumbnail calls while batch 1 is in flight!
  assert.equal(fetchCalls.length, 1, "overflow Dropbox items must wait for batch 2 instead of firing individual GETs");

  // Once batch 1 resolves, items 26..30 immediately batch into a 2nd POST /thumbnails/prefetch of 5 items.
  prefetchCall.resolve({
    ok: true,
    status: 200,
    json: async () => ({ prefetched: body.items.map((i) => i.path), cache_hits: 0, generated: 25, supported: true }),
  });
  await new Promise((r) => setTimeout(r, 15));
  const secondPrefetch = fetchCalls.filter((c) => c.url === "/thumbnails/prefetch")[1];
  assert.ok(secondPrefetch, "expected 2nd POST /thumbnails/prefetch for overflow items 26..30");
  const body2 = JSON.parse(secondPrefetch.opts.body);
  assert.deepEqual(
    body2.items.map((i) => i.path),
    ["img_26.jpg", "img_27.jpg", "img_28.jpg", "img_29.jpg", "img_30.jpg"],
  );

  controller.cleanup();
});

test("browse thumbnails applies inline prefetch thumbnails without follow-up GETs and falls back for missing items", async () => {
  const mod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/thumbnails.js");
  const win = new FakeWindow();
  const fetchCalls = [];
  let blobSeq = 0;
  win.AbortController = AbortController;
  win.atob = (b64) => Buffer.from(b64, "base64").toString("binary");
  win.Blob = Blob;
  win.URL = {
    createObjectURL: () => `blob:inline-${++blobSeq}`,
    revokeObjectURL: () => {},
  };
  win.fetch = (url, opts) => new Promise((resolve, reject) => {
    fetchCalls.push({ url, opts: opts || {}, resolve, reject });
  });

  const iconHref = "/assets/icons/material-icon-theme/image.svg";
  const a = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=Camera%20Uploads%2Fa.jpg&path_schema=2");
  const b = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=Camera%20Uploads%2Fb.png&path_schema=2");
  const c = new FakeIcon(iconHref, "/thumbnail?backend=dropbox&path=Camera%20Uploads%2Fc.jpg&path_schema=2");
  const root = new FakeRoot([a, b, c]);
  const controller = mod.initBrowseThumbnails({ document: {}, window: win, root, settleDelayMs: 0 });

  controller.refresh();
  win.ioInstances[0].callback([
    { target: a, isIntersecting: true, intersectionRatio: 1 },
    { target: b, isIntersecting: true, intersectionRatio: 1 },
    { target: c, isIntersecting: true, intersectionRatio: 1 },
  ]);
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, "/thumbnails/prefetch");
  const reqBody = JSON.parse(fetchCalls[0].opts.body);
  assert.equal(reqBody.include_data, true, "prefetch request should ask for inline thumbnail data");

  // Respond with inline base64 data for a and b, leaving c absent so c falls back to GET /thumbnail.
  const b64 = Buffer.from("fake-thumb").toString("base64");
  fetchCalls[0].resolve({
    ok: true,
    status: 200,
    json: async () => ({
      prefetched: ["Camera Uploads/a.jpg", "Camera Uploads/b.png"],
      cache_hits: 0,
      generated: 2,
      supported: true,
      thumbnails: {
        "Camera Uploads/a.jpg": { content_type: "image/jpeg", data: b64 },
        "Camera Uploads/b.png": { content_type: "image/png", data: b64 },
      },
    }),
  });
  await new Promise((r) => setTimeout(r, 20));

  // a and b must already be loaded with zero follow-up GET /thumbnail requests; only c triggers GET!
  assert.equal(a.getAttribute("data-thumbnail-state"), "loaded");
  assert.equal(b.getAttribute("data-thumbnail-state"), "loaded");
  assert.ok(a.getAttribute("src").startsWith("blob:inline-"));
  assert.ok(b.getAttribute("src").startsWith("blob:inline-"));
  const getCalls = fetchCalls.filter((call) => call.url !== "/thumbnails/prefetch");
  assert.deepEqual(
    getCalls.map((call) => call.url),
    ["/thumbnail?backend=dropbox&path=Camera%20Uploads%2Fc.jpg&path_schema=2"],
  );

  controller.cleanup();
});
