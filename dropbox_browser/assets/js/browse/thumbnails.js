export const DEFAULT_THUMBNAIL_ROOT_MARGIN = "88px 0px";
export const DEFAULT_MAX_CONCURRENT_THUMBNAILS = 4;
export const DEFAULT_MAX_CONCURRENT_VIDEO_THUMBNAILS = 1;
export const DEFAULT_THUMBNAIL_SETTLE_DELAY_MS = 120;
const MAX_OBJECT_URL_CACHE = 250;

function isVideoThumbnailHref(href) {
  return typeof href === "string" && href.indexOf("/video/endpoints/thumbnail") !== -1;
}

function readThumbnailHref(element) {
  if (!element || typeof element.getAttribute !== "function") return "";
  return element.getAttribute("data-thumbnail-href") || "";
}

function collectThumbnailTargets(root) {
  if (!root || typeof root.querySelectorAll !== "function") return [];
  return Array.from(root.querySelectorAll(".file-icon[data-thumbnail-href]")).filter(function (element) {
    return !!readThumbnailHref(element);
  });
}

export function initBrowseThumbnails(options) {
  const doc = options && options.document ? options.document : document;
  const win = options && options.window ? options.window : window;
  const rootNode = options && options.root ? options.root : doc;
  const rootMargin = options && options.rootMargin ? String(options.rootMargin) : DEFAULT_THUMBNAIL_ROOT_MARGIN;
  const maxConcurrent = Math.max(1, Number(options && options.maxConcurrentLoads) || DEFAULT_MAX_CONCURRENT_THUMBNAILS);
  const rawMaxVideo = options && options.maxConcurrentVideoLoads !== undefined
    ? Number(options.maxConcurrentVideoLoads)
    : DEFAULT_MAX_CONCURRENT_VIDEO_THUMBNAILS;
  const maxConcurrentVideo = Math.max(1, Math.min(maxConcurrent, rawMaxVideo || DEFAULT_MAX_CONCURRENT_VIDEO_THUMBNAILS));
  const rawSettleDelay = options && options.settleDelayMs !== undefined
    ? Number(options.settleDelayMs)
    : DEFAULT_THUMBNAIL_SETTLE_DELAY_MS;
  const settleDelayMs = Number.isFinite(rawSettleDelay) && rawSettleDelay > 0 ? rawSettleDelay : 0;
  if (!doc || !win || !rootNode) {
    return {
      refresh() {},
      setPaused() {},
      cleanup() {},
    };
  }

  const useFetchObjectUrls = (
    typeof win.fetch === "function" &&
    typeof win.AbortController === "function" &&
    win.URL &&
    typeof win.URL.createObjectURL === "function"
  );

  let observer = null;
  let generation = 0;
  let activeLoads = 0;
  let activeVideoLoads = 0;
  let paused = false;
  let scrollSettling = false;
  let scrollSettleTimer = null;
  let pending = [];
  let failedUrls = new Set();
  let loadedUrls = new Set();
  let inflightUrls = new Set();
  const inflightControllers = new Map();
  const objectUrlByHref = new Map();
  const queuedUrls = new Set();

  function revokeAllObjectUrls() {
    if (!win.URL || typeof win.URL.revokeObjectURL !== "function") {
      objectUrlByHref.clear();
      return;
    }
    objectUrlByHref.forEach(function (blobUrl) {
      try {
        win.URL.revokeObjectURL(blobUrl);
      } catch (_err) {}
    });
    objectUrlByHref.clear();
  }

  function rememberObjectUrl(href, blobUrl) {
    if (objectUrlByHref.has(href)) {
      const prev = objectUrlByHref.get(href);
      objectUrlByHref.delete(href);
      if (prev && prev !== blobUrl && win.URL && typeof win.URL.revokeObjectURL === "function") {
        try { win.URL.revokeObjectURL(prev); } catch (_err) {}
      }
    }
    objectUrlByHref.set(href, blobUrl);
    while (objectUrlByHref.size > MAX_OBJECT_URL_CACHE) {
      const oldestKey = objectUrlByHref.keys().next().value;
      const oldestUrl = objectUrlByHref.get(oldestKey);
      objectUrlByHref.delete(oldestKey);
      loadedUrls.delete(oldestKey);
      if (oldestUrl && win.URL && typeof win.URL.revokeObjectURL === "function") {
        try { win.URL.revokeObjectURL(oldestUrl); } catch (_err) {}
      }
    }
  }

  function resolvedSrcForHref(href) {
    return objectUrlByHref.get(href) || href;
  }

  function abortInflightHref(href) {
    const controller = inflightControllers.get(href);
    if (!controller) return;
    inflightControllers.delete(href);
    inflightUrls.delete(href);
    try {
      controller.abort();
    } catch (_err) {}
  }

  function abortAllInflight() {
    inflightControllers.forEach(function (controller) {
      try {
        controller.abort();
      } catch (_err) {}
    });
    inflightControllers.clear();
    inflightUrls.clear();
  }

  function pruneStalePendingAndInflight() {
    if (pending.length > 0) {
      const kept = [];
      for (let i = 0; i < pending.length; i += 1) {
        const item = pending[i];
        if (
          item &&
          item.generation === generation &&
          item.element &&
          item.element.isConnected &&
          readThumbnailHref(item.element) === item.href
        ) {
          kept.push(item);
        } else if (item) {
          queuedUrls.delete(item.href);
        }
      }
      pending = kept;
    }
    if (inflightControllers.size > 0) {
      const mountedHrefs = new Set();
      const mountedTargets = collectThumbnailTargets(rootNode);
      for (let i = 0; i < mountedTargets.length; i += 1) {
        const href = readThumbnailHref(mountedTargets[i]);
        if (href) mountedHrefs.add(href);
      }
      Array.from(inflightControllers.keys()).forEach(function (href) {
        if (!mountedHrefs.has(href)) abortInflightHref(href);
      });
    }
  }

  function removePendingHref(href) {
    if (!href || !queuedUrls.has(href)) return;
    queuedUrls.delete(href);
    pending = pending.filter(function (item) {
      return item && item.href !== href;
    });
  }

  function clearPending() {
    pending = [];
    queuedUrls.clear();
  }

  function disconnectObserver() {
    if (observer && typeof observer.disconnect === "function") observer.disconnect();
  }

  function applyLoadedThumbnail(element, href) {
    if (!element || typeof element.setAttribute !== "function") return;
    element.setAttribute("src", resolvedSrcForHref(href));
    element.setAttribute("data-thumbnail-state", "loaded");
  }

  function applyLoadedToMountedTargets(href) {
    if (!href) return;
    collectThumbnailTargets(rootNode).forEach(function (element) {
      if (readThumbnailHref(element) !== href) return;
      applyLoadedThumbnail(element, href);
    });
  }

  function finishLoadSuccess(nextItem) {
    activeLoads = Math.max(0, activeLoads - 1);
    if (nextItem.isVideo) activeVideoLoads = Math.max(0, activeVideoLoads - 1);
    inflightUrls.delete(nextItem.href);
    inflightControllers.delete(nextItem.href);
    loadedUrls.add(nextItem.href);
    if (
      nextItem.generation === generation &&
      nextItem.element &&
      nextItem.element.isConnected &&
      readThumbnailHref(nextItem.element) === nextItem.href
    ) {
      applyLoadedThumbnail(nextItem.element, nextItem.href);
    } else {
      applyLoadedToMountedTargets(nextItem.href);
    }
    processQueue();
  }

  function finishLoadFailure(nextItem, aborted, retryable) {
    activeLoads = Math.max(0, activeLoads - 1);
    if (nextItem.isVideo) activeVideoLoads = Math.max(0, activeVideoLoads - 1);
    inflightUrls.delete(nextItem.href);
    inflightControllers.delete(nextItem.href);
    if (!aborted && !retryable) {
      failedUrls.add(nextItem.href);
      if (
        nextItem.generation === generation &&
        nextItem.element &&
        nextItem.element.isConnected &&
        readThumbnailHref(nextItem.element) === nextItem.href &&
        typeof nextItem.element.setAttribute === "function"
      ) {
        nextItem.element.setAttribute("data-thumbnail-state", "error");
      }
    } else if (
      nextItem.generation === generation &&
      nextItem.element &&
      nextItem.element.isConnected &&
      readThumbnailHref(nextItem.element) === nextItem.href &&
      typeof nextItem.element.setAttribute === "function"
    ) {
      nextItem.element.setAttribute("data-thumbnail-state", "idle");
    }
    processQueue();
  }

  function dequeueNextEligibleItem() {
    // Prefer image thumbnails ahead of slower video thumbnails, and cap concurrent videos.
    let videoCandidateIndex = -1;
    for (let i = 0; i < pending.length; i += 1) {
      const candidate = pending[i];
      if (!candidate) {
        pending.splice(i, 1);
        i -= 1;
        continue;
      }
      if (!candidate.isVideo) {
        pending.splice(i, 1);
        return candidate;
      }
      if (videoCandidateIndex === -1 && activeVideoLoads < maxConcurrentVideo) {
        videoCandidateIndex = i;
      }
    }
    if (videoCandidateIndex !== -1) {
      return pending.splice(videoCandidateIndex, 1)[0];
    }
    return null;
  }

  function processQueue() {
    if (paused || scrollSettling) return;
    while (activeLoads < maxConcurrent && pending.length > 0) {
      const nextItem = dequeueNextEligibleItem();
      if (!nextItem) break;
      queuedUrls.delete(nextItem.href);
      if (nextItem.generation !== generation) continue;
      if (!nextItem.element || !nextItem.element.isConnected) continue;
      if (readThumbnailHref(nextItem.element) !== nextItem.href) continue;
      if (failedUrls.has(nextItem.href)) continue;
      if (loadedUrls.has(nextItem.href)) {
        applyLoadedThumbnail(nextItem.element, nextItem.href);
        continue;
      }
      if (inflightUrls.has(nextItem.href)) continue;
      inflightUrls.add(nextItem.href);
      if (typeof nextItem.element.setAttribute === "function") {
        nextItem.element.setAttribute("data-thumbnail-state", "loading");
      }
      activeLoads += 1;
      if (nextItem.isVideo) activeVideoLoads += 1;
      if (useFetchObjectUrls) {
        const controller = new win.AbortController();
        inflightControllers.set(nextItem.href, controller);
        win.fetch(nextItem.href, { signal: controller.signal })
          .then(function (response) {
            if (!response || !response.ok) {
              const status = response && typeof response.status === "number" ? response.status : 0;
              const err = new Error("Thumbnail request failed");
              err.status = status;
              err.retryable = status === 429 || status === 502 || status === 503 || status === 504;
              throw err;
            }
            return response.blob();
          })
          .then(function (blob) {
            if (nextItem.generation !== generation || controller.signal.aborted) {
              finishLoadFailure(nextItem, true, false);
              return;
            }
            const blobUrl = win.URL.createObjectURL(blob);
            rememberObjectUrl(nextItem.href, blobUrl);
            finishLoadSuccess(nextItem);
          })
          .catch(function (err) {
            const isAbort = !!(controller.signal.aborted || (err && err.name === "AbortError"));
            const isRetryable = !!(err && err.retryable);
            finishLoadFailure(nextItem, isAbort, isRetryable);
          });
      } else {
        const preload = new win.Image();
        preload.decoding = "async";
        preload.onload = function onload() {
          finishLoadSuccess(nextItem);
        };
        preload.onerror = function onerror() {
          finishLoadFailure(nextItem, false);
        };
        preload.src = nextItem.href;
      }
    }
  }

  function queueVisibleTarget(element) {
    const href = readThumbnailHref(element);
    if (!href || failedUrls.has(href)) return;
    if (loadedUrls.has(href)) {
      applyLoadedThumbnail(element, href);
      return;
    }
    if (inflightUrls.has(href) || queuedUrls.has(href)) return;
    pending.push({
      element: element,
      href: href,
      generation: generation,
      isVideo: isVideoThumbnailHref(href),
    });
    queuedUrls.add(href);
    processQueue();
  }

  function ensureObserver() {
    if (observer || typeof win.IntersectionObserver !== "function") return observer;
    observer = new win.IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry || !entry.target) return;
        if (entry.isIntersecting || entry.intersectionRatio > 0) {
          queueVisibleTarget(entry.target);
        } else {
          const href = readThumbnailHref(entry.target);
          removePendingHref(href);
          if (useFetchObjectUrls) abortInflightHref(href);
        }
      });
    }, {
      root: null,
      rootMargin: rootMargin,
      threshold: 0.01,
    });
    return observer;
  }

  function resetPageState() {
    generation += 1;
    clearPending();
    abortAllInflight();
    revokeAllObjectUrls();
    failedUrls = new Set();
    loadedUrls = new Set();
    inflightUrls = new Set();
  }

  function refresh(changedRoots) {
    if (Array.isArray(changedRoots)) {
      pruneStalePendingAndInflight();
      const targets = [];
      for (let i = 0; i < changedRoots.length; i += 1) {
        const subTargets = collectThumbnailTargets(changedRoots[i]);
        for (let j = 0; j < subTargets.length; j += 1) {
          targets.push(subTargets[j]);
        }
      }
      if (targets.length === 0) return;
      const activeObserver = ensureObserver();
      for (let k = 0; k < targets.length; k += 1) {
        const element = targets[k];
        const href = readThumbnailHref(element);
        if (loadedUrls.has(href)) {
          applyLoadedThumbnail(element, href);
          continue;
        }
        if (failedUrls.has(href)) continue;
        if (!activeObserver) {
          queueVisibleTarget(element);
        } else {
          activeObserver.observe(element);
        }
      }
      return;
    }
    clearPending();
    if (useFetchObjectUrls) pruneStalePendingAndInflight();
    disconnectObserver();
    const targets = collectThumbnailTargets(rootNode);
    if (targets.length === 0) return;
    const activeObserver = ensureObserver();
    targets.forEach(function (element) {
      const href = readThumbnailHref(element);
      if (loadedUrls.has(href)) {
        applyLoadedThumbnail(element, href);
        return;
      }
      if (failedUrls.has(href)) return;
      if (!activeObserver) {
        queueVisibleTarget(element);
      } else {
        activeObserver.observe(element);
      }
    });
  }

  function setPaused(nextPaused) {
    const flag = !!nextPaused;
    if (paused === flag) return;
    paused = flag;
    if (paused) {
      clearPending();
      abortAllInflight();
    } else {
      refresh();
      processQueue();
    }
  }

  function clearScrollSettleTimer() {
    if (scrollSettleTimer !== null && typeof win.clearTimeout === "function") {
      win.clearTimeout(scrollSettleTimer);
    }
    scrollSettleTimer = null;
    scrollSettling = false;
  }

  function onScrollActivity() {
    if (settleDelayMs <= 0 || typeof win.setTimeout !== "function") return;
    scrollSettling = true;
    if (scrollSettleTimer !== null && typeof win.clearTimeout === "function") {
      win.clearTimeout(scrollSettleTimer);
    }
    scrollSettleTimer = win.setTimeout(function () {
      scrollSettleTimer = null;
      scrollSettling = false;
      processQueue();
    }, settleDelayMs);
  }

  function abortInflight() {
    clearScrollSettleTimer();
    clearPending();
    abortAllInflight();
  }

  function onBrowseFolderChanged() {
    clearScrollSettleTimer();
    resetPageState();
  }

  function onBrowseNavigationStart() {
    abortInflight();
  }

  if (typeof win.addEventListener === "function") {
    win.addEventListener("browse-folder-changed", onBrowseFolderChanged);
    win.addEventListener("browse-navigation-start", onBrowseNavigationStart);
    win.addEventListener("scroll", onScrollActivity, { passive: true });
  }
  if (typeof doc.addEventListener === "function") {
    doc.addEventListener("scroll", onScrollActivity, { passive: true, capture: true });
  }

  return {
    refresh: refresh,
    setPaused: setPaused,
    abortInflight: abortInflight,
    cleanup: function cleanup() {
      paused = false;
      clearScrollSettleTimer();
      resetPageState();
      disconnectObserver();
      if (typeof win.removeEventListener === "function") {
        win.removeEventListener("browse-folder-changed", onBrowseFolderChanged);
        win.removeEventListener("browse-navigation-start", onBrowseNavigationStart);
        win.removeEventListener("scroll", onScrollActivity, { passive: true });
      }
      if (typeof doc.removeEventListener === "function") {
        doc.removeEventListener("scroll", onScrollActivity, { passive: true, capture: true });
      }
    },
  };
}
