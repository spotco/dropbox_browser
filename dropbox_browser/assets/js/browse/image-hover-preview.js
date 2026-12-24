// Keep this extension set aligned with dropbox_browser/thumbnails.py.
const PREVIEWABLE_IMAGE_EXTENSIONS = new Set([
  ".apng",
  ".avif",
  ".bmp",
  ".gif",
  ".ico",
  ".jpeg",
  ".jpg",
  ".png",
  ".svg",
  ".webp",
]);

// Animated and vector formats keep streaming the original /file so playback and
// crisp vector rendering are preserved.
const DIRECT_FILE_ONLY_IMAGE_EXTENSIONS = new Set([
  ".apng",
  ".gif",
  ".svg",
]);

const DEFAULT_MARGIN_PX = 18;
const DEFAULT_HOVER_DELAY_MS = 120;
const DEFAULT_PREVIEW_THUMBNAIL_SIZE = 1024;
const PREVIEW_BLOB_CACHE_LIMIT = 16;

function clamp(value, min, max) {
  if (value < min) return min;
  if (value > max) return max;
  return value;
}

export function readPathFromHref(href, baseHref) {
  if (!href) return "";
  try {
    const url = new URL(href, baseHref || (typeof window !== "undefined" ? window.location.href : "http://127.0.0.1/"));
    if (url.pathname !== "/file") return "";
    return url.searchParams.get("path") || "";
  } catch (_error) {
    return "";
  }
}

function fileExtensionForHref(href, baseHref) {
  const relPath = readPathFromHref(href, baseHref);
  if (!relPath) return "";
  const dotIndex = relPath.lastIndexOf(".");
  if (dotIndex < 0) return "";
  return relPath.slice(dotIndex).toLowerCase();
}

export function isPreviewableImageHref(href, baseHref) {
  return PREVIEWABLE_IMAGE_EXTENSIONS.has(fileExtensionForHref(href, baseHref));
}

function isLocalFileHref(href, baseHref) {
  if (!href) return false;
  try {
    const url = new URL(href, baseHref || (typeof window !== "undefined" ? window.location.href : "http://127.0.0.1/"));
    const source = (url.searchParams.get("source") || "").trim().toLowerCase();
    if (source === "local") return true;
    const backend = (url.searchParams.get("backend") || "").trim().toLowerCase();
    if (backend === "local") return true;
    return false;
  } catch (_error) {
    return false;
  }
}

export function resolveHoverPreviewSource(link, baseHref) {
  const rawHref = link ? (link.getAttribute && link.getAttribute("href")) || link.href || "" : "";
  if (!rawHref) {
    return {primaryUrl: "", fallbackUrl: ""};
  }
  const ext = fileExtensionForHref(rawHref, baseHref);
  if (!ext || DIRECT_FILE_ONLY_IMAGE_EXTENSIONS.has(ext) || isLocalFileHref(rawHref, baseHref)) {
    return {primaryUrl: rawHref, fallbackUrl: ""};
  }
  const icon = link && typeof link.querySelector === "function"
    ? link.querySelector(".file-icon[data-thumbnail-href]")
    : null;
  if (!icon || typeof icon.getAttribute !== "function") {
    return {primaryUrl: rawHref, fallbackUrl: ""};
  }
  if (icon.getAttribute("data-thumbnail-kind") === "video") {
    return {primaryUrl: rawHref, fallbackUrl: ""};
  }
  const thumbHref = icon.getAttribute("data-thumbnail-href") || "";
  if (!thumbHref || thumbHref.indexOf("/thumbnail?") !== 0) {
    return {primaryUrl: rawHref, fallbackUrl: ""};
  }
  const sep = thumbHref.indexOf("?") >= 0 ? "&" : "?";
  const previewThumbUrl = thumbHref + sep + "size=" + String(DEFAULT_PREVIEW_THUMBNAIL_SIZE) + "&mode=preview";
  return {
    primaryUrl: previewThumbUrl,
    fallbackUrl: rawHref,
  };
}

export function readLoadedThumbnailSrc(link) {
  if (!link || typeof link.querySelector !== "function") return "";
  const icon = link.querySelector(".file-icon[data-thumbnail-href]");
  if (!icon || typeof icon.getAttribute !== "function") return "";
  if (icon.getAttribute("data-thumbnail-kind") === "video") return "";
  const thumbnailHref = icon.getAttribute("data-thumbnail-href") || "";
  if (!thumbnailHref) return "";
  if (icon.getAttribute("data-thumbnail-state") !== "loaded") return "";
  const src = icon.getAttribute("src") || "";
  return (src === thumbnailHref || src.startsWith("blob:")) ? src : "";
}

export function computeHoverPreviewPosition(pointer, previewSize, viewportSize, marginPx) {
  const safeMargin = Number.isFinite(marginPx) ? marginPx : DEFAULT_MARGIN_PX;
  const width = Math.max(0, Number(previewSize && previewSize.width) || 0);
  const height = Math.max(0, Number(previewSize && previewSize.height) || 0);
  const viewportWidth = Math.max(width + safeMargin * 2, Number(viewportSize && viewportSize.width) || 0);
  const viewportHeight = Math.max(height + safeMargin * 2, Number(viewportSize && viewportSize.height) || 0);
  const pointerX = Number(pointer && pointer.x) || 0;
  const pointerY = Number(pointer && pointer.y) || 0;
  const preferredLeft = pointerX + safeMargin;
  const preferredTop = pointerY - height - safeMargin;
  const fallbackTop = pointerY + safeMargin;
  return {
    left: clamp(preferredLeft, safeMargin, viewportWidth - width - safeMargin),
    top: preferredTop >= safeMargin
      ? preferredTop
      : clamp(fallbackTop, safeMargin, viewportHeight - height - safeMargin),
  };
}

function ensurePreviewElements(doc) {
  let root = doc.getElementById("browse-image-hover-preview");
  if (!root) {
    root = doc.createElement("div");
    root.id = "browse-image-hover-preview";
    root.className = "browse-image-hover-preview hidden";
    root.setAttribute("aria-hidden", "true");
    root.innerHTML =
      '<img class="browse-image-hover-preview-thumbnail" alt="" aria-hidden="true">' +
      '<div class="browse-image-hover-preview-shade"></div>' +
      '<div class="browse-image-hover-preview-loading">' +
        '<span class="spinner"></span>' +
        '<span>Loading preview…</span>' +
      "</div>" +
      '<img class="browse-image-hover-preview-image" alt="">' +
      '<div class="browse-image-hover-preview-caption"></div>';
    doc.body.appendChild(root);
  }
  return {
    root: root,
    thumbnail: root.querySelector(".browse-image-hover-preview-thumbnail"),
    shade: root.querySelector(".browse-image-hover-preview-shade"),
    loading: root.querySelector(".browse-image-hover-preview-loading"),
    image: root.querySelector(".browse-image-hover-preview-image"),
    caption: root.querySelector(".browse-image-hover-preview-caption"),
  };
}

export function initImageHoverPreview(options) {
  const doc = options && options.document ? options.document : document;
  const win = options && options.window ? options.window : window;
  const rootNode = options && options.root ? options.root : doc;
  if (!doc || !win || !doc.body || !rootNode || typeof rootNode.addEventListener !== "function") {
    return function cleanup() {};
  }

  const hoverDelayMs = (options && Number.isFinite(options.hoverDelayMs))
    ? Math.max(0, Number(options.hoverDelayMs))
    : DEFAULT_HOVER_DELAY_MS;
  const elements = ensurePreviewElements(doc);
  const previewBlobCache = new Map();
  const state = {
    pendingLink: null,
    activeLink: null,
    hoverTimer: null,
    abortController: null,
    activePreload: null,
    requestToken: 0,
    pointerX: 0,
    pointerY: 0,
  };

  function urlApi() {
    return win.URL || (typeof URL !== "undefined" ? URL : null);
  }

  function revokeBlobUrl(blobUrl) {
    const api = urlApi();
    if (!blobUrl || !api || typeof api.revokeObjectURL !== "function") return;
    try {
      api.revokeObjectURL(blobUrl);
    } catch (_error) {}
  }

  function getCachedPreview(cacheKey) {
    if (!cacheKey || !previewBlobCache.has(cacheKey)) return "";
    const val = previewBlobCache.get(cacheKey);
    previewBlobCache.delete(cacheKey);
    previewBlobCache.set(cacheKey, val);
    return val;
  }

  function rememberCachedPreview(cacheKey, blobUrl) {
    if (!cacheKey || !blobUrl) return;
    if (previewBlobCache.has(cacheKey)) {
      const old = previewBlobCache.get(cacheKey);
      if (old !== blobUrl) revokeBlobUrl(old);
      previewBlobCache.delete(cacheKey);
    }
    previewBlobCache.set(cacheKey, blobUrl);
    while (previewBlobCache.size > PREVIEW_BLOB_CACHE_LIMIT) {
      const oldestKey = previewBlobCache.keys().next().value;
      const oldestUrl = previewBlobCache.get(oldestKey);
      previewBlobCache.delete(oldestKey);
      if (elements.image && elements.image.src === oldestUrl) {
        continue;
      }
      revokeBlobUrl(oldestUrl);
    }
  }

  function clearAllCachedPreviews() {
    for (const blobUrl of previewBlobCache.values()) {
      revokeBlobUrl(blobUrl);
    }
    previewBlobCache.clear();
  }

  function clearHoverTimer() {
    if (state.hoverTimer !== null) {
      if (typeof win.clearTimeout === "function") {
        win.clearTimeout(state.hoverTimer);
      } else {
        clearTimeout(state.hoverTimer);
      }
      state.hoverTimer = null;
    }
  }

  function abortInFlight() {
    if (state.abortController) {
      try {
        state.abortController.abort();
      } catch (_error) {}
      state.abortController = null;
    }
    if (state.activePreload) {
      try {
        state.activePreload.onload = null;
        state.activePreload.onerror = null;
        state.activePreload.src = "";
      } catch (_error) {}
      state.activePreload = null;
    }
  }

  function updatePosition() {
    if (!state.activeLink || elements.root.classList.contains("hidden")) return;
    const rect = elements.root.getBoundingClientRect();
    const position = computeHoverPreviewPosition(
      {x: state.pointerX, y: state.pointerY},
      {width: rect.width, height: rect.height},
      {width: win.innerWidth, height: win.innerHeight},
      DEFAULT_MARGIN_PX,
    );
    elements.root.style.left = String(Math.round(position.left)) + "px";
    elements.root.style.top = String(Math.round(position.top)) + "px";
  }

  function setLoadingThumbnail(link) {
    const thumbnailSrc = readLoadedThumbnailSrc(link);
    if (thumbnailSrc && elements.thumbnail) {
      elements.thumbnail.setAttribute("src", thumbnailSrc);
      elements.root.dataset.hasThumbnail = "1";
      return;
    }
    if (elements.thumbnail) elements.thumbnail.removeAttribute("src");
    elements.root.dataset.hasThumbnail = "0";
  }

  let moveFrame = 0;

  function schedulePositionUpdate() {
    if (moveFrame) return;
    if (typeof win.requestAnimationFrame === "function") {
      moveFrame = win.requestAnimationFrame(function () {
        moveFrame = 0;
        updatePosition();
      });
    } else {
      updatePosition();
    }
  }

  function hidePreview() {
    clearHoverTimer();
    abortInFlight();
    if (moveFrame && typeof win.cancelAnimationFrame === "function") {
      win.cancelAnimationFrame(moveFrame);
      moveFrame = 0;
    }
    state.pendingLink = null;
    state.activeLink = null;
    state.requestToken += 1;
    elements.root.classList.add("hidden");
    elements.root.dataset.state = "hidden";
    elements.root.dataset.hasThumbnail = "0";
    elements.root.setAttribute("aria-hidden", "true");
    if (elements.thumbnail) elements.thumbnail.removeAttribute("src");
    elements.image.removeAttribute("src");
    elements.caption.textContent = "";
  }

  function showLoading(link) {
    elements.root.classList.remove("hidden");
    elements.root.dataset.state = "loading";
    elements.root.setAttribute("aria-hidden", "false");
    setLoadingThumbnail(link);
    elements.caption.textContent = link.textContent || "";
    updatePosition();
  }

  function showImage(link, src) {
    if (state.activeLink !== link) return;
    elements.root.classList.remove("hidden");
    elements.root.setAttribute("aria-hidden", "false");
    elements.image.src = src;
    elements.caption.textContent = link.textContent || "";
    elements.root.dataset.state = "loaded";
    updatePosition();
  }

  function loadWithImageFallback(link, token, primaryUrl, fallbackUrl) {
    const ImageCtor = win.Image;
    if (typeof ImageCtor !== "function") {
      hidePreview();
      return;
    }
    function attempt(url, nextFallback) {
      const preload = new ImageCtor();
      state.activePreload = preload;
      preload.decoding = "async";
      preload.onload = function onload() {
        if (state.activePreload === preload) state.activePreload = null;
        if (token !== state.requestToken || state.activeLink !== link) return;
        showImage(link, url);
      };
      preload.onerror = function onerror() {
        if (state.activePreload === preload) state.activePreload = null;
        if (token !== state.requestToken || state.activeLink !== link) return;
        if (nextFallback && nextFallback !== url) {
          attempt(nextFallback, "");
          return;
        }
        hidePreview();
      };
      preload.src = url;
    }
    attempt(primaryUrl, fallbackUrl);
  }

  function loadPreview(link) {
    clearHoverTimer();
    abortInFlight();
    state.pendingLink = link;
    state.activeLink = link;
    state.requestToken += 1;
    const token = state.requestToken;
    const baseHref = win.location && win.location.href;
    const resolved = resolveHoverPreviewSource(link, baseHref);
    const primaryUrl = resolved.primaryUrl;
    const fallbackUrl = resolved.fallbackUrl;
    if (!primaryUrl) {
      hidePreview();
      return;
    }

    const cachedBlobUrl = getCachedPreview(primaryUrl) || (fallbackUrl ? getCachedPreview(fallbackUrl) : "");
    if (cachedBlobUrl) {
      showImage(link, cachedBlobUrl);
      return;
    }

    showLoading(link);

    const AbortControllerCtor = win.AbortController || (typeof AbortController !== "undefined" ? AbortController : null);
    const api = urlApi();
    if (
      typeof win.fetch === "function" &&
      typeof AbortControllerCtor === "function" &&
      api &&
      typeof api.createObjectURL === "function"
    ) {
      const controller = new AbortControllerCtor();
      state.abortController = controller;

      function fetchPreviewUrl(url, nextFallback) {
        let reqPromise;
        try {
          reqPromise = Promise.resolve(win.fetch(url, {signal: controller.signal}));
        } catch (syncErr) {
          reqPromise = Promise.reject(syncErr);
        }
        return reqPromise
          .then(function (resp) {
            if (token !== state.requestToken || state.activeLink !== link) return;
            if (!resp || !resp.ok) {
              if (nextFallback && nextFallback !== url) {
                return fetchPreviewUrl(nextFallback, "");
              }
              hidePreview();
              return;
            }
            return resp.blob().then(function (blob) {
              if (token !== state.requestToken || state.activeLink !== link) return;
              if (state.abortController === controller) state.abortController = null;
              const blobUrl = api.createObjectURL(blob);
              rememberCachedPreview(url, blobUrl);
              showImage(link, blobUrl);
            });
          })
          .catch(function (err) {
            if (err && err.name === "AbortError") return;
            if (token !== state.requestToken || state.activeLink !== link) return;
            if (nextFallback && nextFallback !== url) {
              return fetchPreviewUrl(nextFallback, "");
            }
            if (state.abortController === controller) state.abortController = null;
            hidePreview();
          });
      }

      fetchPreviewUrl(primaryUrl, fallbackUrl);
      return;
    }

    loadWithImageFallback(link, token, primaryUrl, fallbackUrl);
  }

  function scheduleLoadPreview(link) {
    clearHoverTimer();
    abortInFlight();
    state.pendingLink = link;
    if (hoverDelayMs <= 0) {
      loadPreview(link);
      return;
    }
    const setTimer = typeof win.setTimeout === "function" ? win.setTimeout.bind(win) : setTimeout;
    state.hoverTimer = setTimer(function () {
      state.hoverTimer = null;
      if (state.pendingLink !== link) return;
      loadPreview(link);
    }, hoverDelayMs);
  }

  function previewLinkForTarget(target) {
    if (!target || !target.closest) return null;
    const link = target.closest("a.name");
    if (!link || !rootNode.contains(link)) return null;
    const href = (link.getAttribute && link.getAttribute("href")) || link.href || "";
    if (!isPreviewableImageHref(href, win.location && win.location.href)) return null;
    return link;
  }

  function onPointerOver(event) {
    const link = previewLinkForTarget(event.target);
    if (!link) return;
    state.pointerX = event.clientX;
    state.pointerY = event.clientY;
    if (state.activeLink === link) {
      updatePosition();
      return;
    }
    if (state.pendingLink === link && state.hoverTimer !== null) {
      return;
    }
    scheduleLoadPreview(link);
  }

  function onPointerMove(event) {
    if (!state.activeLink && !state.pendingLink) return;
    state.pointerX = event.clientX;
    state.pointerY = event.clientY;
    if (state.activeLink) {
      schedulePositionUpdate();
    }
  }

  function onPointerOut(event) {
    const link = previewLinkForTarget(event.target);
    if (!link || (link !== state.activeLink && link !== state.pendingLink)) return;
    if (event.relatedTarget && link.contains(event.relatedTarget)) return;
    hidePreview();
  }

  function onWindowBlur() {
    hidePreview();
  }

  rootNode.addEventListener("pointerover", onPointerOver);
  rootNode.addEventListener("pointermove", onPointerMove);
  rootNode.addEventListener("pointerout", onPointerOut);
  win.addEventListener("scroll", updatePosition, {passive: true});
  win.addEventListener("resize", updatePosition);
  win.addEventListener("blur", onWindowBlur);

  return function cleanup() {
    hidePreview();
    clearAllCachedPreviews();
    rootNode.removeEventListener("pointerover", onPointerOver);
    rootNode.removeEventListener("pointermove", onPointerMove);
    rootNode.removeEventListener("pointerout", onPointerOut);
    win.removeEventListener("scroll", updatePosition);
    win.removeEventListener("resize", updatePosition);
    win.removeEventListener("blur", onWindowBlur);
    if (elements.root.parentNode) elements.root.parentNode.removeChild(elements.root);
  };
}
