export const DEFAULT_THUMBNAIL_ROOT_MARGIN = "88px 0px";
export const DEFAULT_MAX_CONCURRENT_THUMBNAILS = 6;
export const DEFAULT_MAX_CONCURRENT_VIDEO_THUMBNAILS = 3;
export const DEFAULT_THUMBNAIL_SETTLE_DELAY_MS = 120;
export const DEFAULT_THUMBNAIL_PREFETCH_ENDPOINT = "/thumbnails/prefetch";
export const DEFAULT_THUMBNAIL_PREFETCH_MIN_BATCH = 2;
export const DEFAULT_THUMBNAIL_PREFETCH_MAX_BATCH = 25;
const MAX_OBJECT_URL_CACHE = 250;
const MAX_PREFETCHED_URL_CACHE = 1000;

function isVideoThumbnailHref(href) {
  return typeof href === "string" && href.indexOf("/video/endpoints/thumbnail") !== -1;
}

function parsePrefetchTarget(href, element) {
  if (typeof href !== "string" || !href || isVideoThumbnailHref(href)) return null;
  const queryStart = href.indexOf("?");
  if (queryStart === -1) return null;
  const pathPart = href.slice(0, queryStart);
  if (pathPart !== "/thumbnail" && !pathPart.endsWith("/thumbnail")) return null;
  if (element && typeof element.getAttribute === "function") {
    const attrSource = element.getAttribute("data-thumbnail-source");
    if (attrSource === "local") return null;
  }
  if (typeof URLSearchParams !== "function") return null;
  let params;
  try {
    params = new URLSearchParams(href.slice(queryStart + 1));
  } catch (_err) {
    return null;
  }
  const relPath = params.get("path") || "";
  if (!relPath) return null;
  const source = params.get("source") || "";
  if (source === "local") return null;
  const backend = params.get("backend") || "";
  if (backend === "local" || backend === "gdrive") return null;
  const pinnedBackend = params.get("pinned_backend") || "";
  if (pinnedBackend === "local") return null;

  const item = { path: relPath };
  const pathSchema = params.get("path_schema");
  if (pathSchema) item.path_schema = pathSchema;
  if (backend) item.backend = backend;
  if (source) item.source = source;
  if (pinnedBackend) item.pinned_backend = pinnedBackend;
  const pinnedVersion = params.get("pinned_version");
  if (pinnedVersion) item.pinned_version = pinnedVersion;
  const strict = params.get("strict");
  if (strict) item.strict = strict;
  return {
    backendKey: backend || "__default__",
    item: item,
  };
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
  const batchPrefetchEnabled = options && options.batchPrefetchEnabled !== undefined
    ? !!options.batchPrefetchEnabled
    : true;
  const prefetchEndpoint = options && options.prefetchEndpoint
    ? String(options.prefetchEndpoint)
    : DEFAULT_THUMBNAIL_PREFETCH_ENDPOINT;
  const minPrefetchBatch = Math.max(
    2,
    Number(options && options.minPrefetchBatch) || DEFAULT_THUMBNAIL_PREFETCH_MIN_BATCH
  );
  const maxPrefetchBatch = Math.max(
    minPrefetchBatch,
    Math.min(
      DEFAULT_THUMBNAIL_PREFETCH_MAX_BATCH,
      Number(options && options.maxPrefetchBatch) || DEFAULT_THUMBNAIL_PREFETCH_MAX_BATCH
    )
  );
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
  let prefetchedUrls = new Set();
  let activePrefetch = null;
  const unsupportedPrefetchBackends = new Set();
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

  function rememberPrefetchedUrl(href) {
    if (!href) return;
    if (prefetchedUrls.has(href)) prefetchedUrls.delete(href);
    prefetchedUrls.add(href);
    while (prefetchedUrls.size > MAX_PREFETCHED_URL_CACHE) {
      const oldest = prefetchedUrls.values().next().value;
      prefetchedUrls.delete(oldest);
    }
  }

  function abortActivePrefetch() {
    if (!activePrefetch) return;
    const current = activePrefetch;
    activePrefetch = null;
    try {
      current.controller.abort();
    } catch (_err) {}
  }

  function abortActivePrefetchIfOrphaned() {
    if (!activePrefetch) return;
    let hasRemaining = false;
    activePrefetch.hrefs.forEach(function (href) {
      if (queuedUrls.has(href)) hasRemaining = true;
    });
    if (!hasRemaining) abortActivePrefetch();
  }

  function abortAllInflight() {
    abortActivePrefetch();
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
    abortActivePrefetchIfOrphaned();
  }

  function removePendingHref(href) {
    if (!href || !queuedUrls.has(href)) return;
    queuedUrls.delete(href);
    pending = pending.filter(function (item) {
      return item && item.href !== href;
    });
    abortActivePrefetchIfOrphaned();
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

  function maybeStartBatchPrefetch() {
    if (!batchPrefetchEnabled || !useFetchObjectUrls || paused || scrollSettling || activePrefetch) {
      return false;
    }
    if (pending.length < minPrefetchBatch) return false;
    const groups = new Map();
    for (let i = 0; i < pending.length; i += 1) {
      const candidate = pending[i];
      if (!candidate || candidate.isVideo) continue;
      if (candidate.generation !== generation) continue;
      if (!candidate.element || !candidate.element.isConnected) continue;
      if (readThumbnailHref(candidate.element) !== candidate.href) continue;
      if (
        loadedUrls.has(candidate.href) ||
        failedUrls.has(candidate.href) ||
        inflightUrls.has(candidate.href) ||
        prefetchedUrls.has(candidate.href)
      ) {
        continue;
      }
      const parsed = parsePrefetchTarget(candidate.href, candidate.element);
      if (!parsed || unsupportedPrefetchBackends.has(parsed.backendKey)) continue;
      let group = groups.get(parsed.backendKey);
      if (!group) {
        group = [];
        groups.set(parsed.backendKey, group);
      }
      if (group.length < maxPrefetchBatch) {
        group.push({ href: candidate.href, item: parsed.item });
      }
    }
    let chosenBackendKey = null;
    let chosenBatch = null;
    groups.forEach(function (group, key) {
      if (chosenBatch === null && group.length >= minPrefetchBatch) {
        chosenBackendKey = key;
        chosenBatch = group;
      }
    });
    if (!chosenBatch || chosenBatch.length < minPrefetchBatch) return false;

    const controller = new win.AbortController();
    const hrefSet = new Set();
    const hrefsByPath = new Map();
    const payloadItems = [];
    for (let j = 0; j < chosenBatch.length; j += 1) {
      hrefSet.add(chosenBatch[j].href);
      if (chosenBatch[j].item && chosenBatch[j].item.path) {
        let list = hrefsByPath.get(chosenBatch[j].item.path);
        if (!list) {
          list = [];
          hrefsByPath.set(chosenBatch[j].item.path, list);
        }
        list.push(chosenBatch[j].href);
      }
      payloadItems.push(chosenBatch[j].item);
    }
    const prefetchGen = generation;
    const backendKey = chosenBackendKey;
    activePrefetch = {
      controller: controller,
      hrefs: hrefSet,
      backendKey: backendKey,
      generation: prefetchGen,
    };

    function createInlineThumbnailUrl(entry) {
      if (!entry || typeof entry.data !== "string" || !entry.data) return "";
      const mime = typeof entry.content_type === "string" && entry.content_type ? entry.content_type : "image/jpeg";
      try {
        if (typeof win.atob === "function" && typeof win.Blob === "function" && win.URL && typeof win.URL.createObjectURL === "function") {
          const bin = win.atob(entry.data);
          const bytes = new Uint8Array(bin.length);
          for (let bi = 0; bi < bin.length; bi += 1) {
            bytes[bi] = bin.charCodeAt(bi);
          }
          const blob = new win.Blob([bytes], { type: mime });
          return win.URL.createObjectURL(blob);
        }
      } catch (_err) {
        return "";
      }
      return "";
    }

    win.fetch(prefetchEndpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items: payloadItems, include_data: true }),
      signal: controller.signal,
    })
      .then(function (response) {
        if (!response || !response.ok) {
          const status = response && typeof response.status === "number" ? response.status : 0;
          if (status === 404 || status === 405 || status === 501) {
            unsupportedPrefetchBackends.add(backendKey);
          }
          return null;
        }
        if (typeof response.json !== "function") return null;
        return response.json().catch(function () {
          return null;
        });
      })
      .then(function (payload) {
        if (payload && payload.supported === false) {
          unsupportedPrefetchBackends.add(backendKey);
        }
        if (activePrefetch && activePrefetch.controller === controller) {
          activePrefetch = null;
        }
        if (prefetchGen === generation && !controller.signal.aborted) {
          const inlineMap = payload && payload.thumbnails && typeof payload.thumbnails === "object"
            ? payload.thumbnails
            : null;
          if (inlineMap) {
            hrefsByPath.forEach(function (hrefs, relPath) {
              const inlineEntry = inlineMap[relPath];
              if (!inlineEntry) return;
              const blobUrl = createInlineThumbnailUrl(inlineEntry);
              if (!blobUrl) return;
              for (let hi = 0; hi < hrefs.length; hi += 1) {
                const href = hrefs[hi];
                rememberObjectUrl(href, blobUrl);
                loadedUrls.add(href);
                if (queuedUrls.has(href)) {
                  queuedUrls.delete(href);
                  pending = pending.filter(function (item) {
                    return item && item.href !== href;
                  });
                }
                applyLoadedToMountedTargets(href);
              }
            });
          }
          hrefSet.forEach(function (href) {
            rememberPrefetchedUrl(href);
          });
        }
        processQueue();
      })
      .catch(function (err) {
        if (activePrefetch && activePrefetch.controller === controller) {
          activePrefetch = null;
        }
        const isAbort = !!(controller.signal.aborted || (err && err.name === "AbortError"));
        if (!isAbort && prefetchGen === generation) {
          hrefSet.forEach(function (href) {
            rememberPrefetchedUrl(href);
          });
        }
        processQueue();
      });
    return true;
  }

  function isDeferredForActivePrefetch(candidate) {
    if (!activePrefetch || !candidate || candidate.isVideo) return false;
    if (activePrefetch.hrefs.has(candidate.href)) return true;
    if (prefetchedUrls.has(candidate.href)) return false;
    const parsed = parsePrefetchTarget(candidate.href, candidate.element);
    return !!(parsed && parsed.backendKey === activePrefetch.backendKey);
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
      if (isDeferredForActivePrefetch(candidate)) {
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
    maybeStartBatchPrefetch();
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

  function queueVisibleTarget(element, deferProcess) {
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
    if (!deferProcess) processQueue();
  }

  function ensureObserver() {
    if (observer || typeof win.IntersectionObserver !== "function") return observer;
    observer = new win.IntersectionObserver(function (entries) {
      let queuedAny = false;
      entries.forEach(function (entry) {
        if (!entry || !entry.target) return;
        if (entry.isIntersecting || entry.intersectionRatio > 0) {
          queueVisibleTarget(entry.target, true);
          queuedAny = true;
        } else {
          const href = readThumbnailHref(entry.target);
          removePendingHref(href);
          if (useFetchObjectUrls) abortInflightHref(href);
        }
      });
      if (queuedAny) processQueue();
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
    prefetchedUrls = new Set();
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
      let queuedAny = false;
      for (let k = 0; k < targets.length; k += 1) {
        const element = targets[k];
        const href = readThumbnailHref(element);
        if (loadedUrls.has(href)) {
          applyLoadedThumbnail(element, href);
          continue;
        }
        if (failedUrls.has(href)) continue;
        if (!activeObserver) {
          queueVisibleTarget(element, true);
          queuedAny = true;
        } else {
          activeObserver.observe(element);
        }
      }
      if (queuedAny) processQueue();
      return;
    }
    clearPending();
    abortActivePrefetch();
    if (useFetchObjectUrls) pruneStalePendingAndInflight();
    disconnectObserver();
    const targets = collectThumbnailTargets(rootNode);
    if (targets.length === 0) return;
    const activeObserver = ensureObserver();
    let queuedAny = false;
    targets.forEach(function (element) {
      const href = readThumbnailHref(element);
      if (loadedUrls.has(href)) {
        applyLoadedThumbnail(element, href);
        return;
      }
      if (failedUrls.has(href)) return;
      if (!activeObserver) {
        queueVisibleTarget(element, true);
        queuedAny = true;
      } else {
        activeObserver.observe(element);
      }
    });
    if (queuedAny) processQueue();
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
