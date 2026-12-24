#!/usr/bin/env node
/**
 * Live Read-Only Photo Map Chaos Monkey for Dropbox Browser (PC + Mobile).
 *
 * Strictly READ-ONLY safeguard: intercepts and aborts ANY request attempting
 * to hit a mutating route (/sync, /sync-batch, /sync-batch-plan, /upload,
 * /local-only-delete-bat, /video/endpoints/playlists/sync-push,
 * /music/endpoints/playlists/sync-push) and fails the run immediately.
 *
 * Interaction Principles (Human Speed & Obvious UI Actions):
 *   - Runs at realistic human pacing (deliberate pauses between clicks, pans,
 *     zooms, and dropdown changes).
 *   - Drives only real visible UI controls (#bottom-pane-mode,
 *     #bottom-pane-full-window-toggle, #bottom-pane-minimize,
 *     #photo-map-date-range, #photo-map-grouping-distance, #photo-map-refresh,
 *     Leaflet zoom buttons, real cluster/pin clicks, group grid cells,
 *     Close preview, full preview overlay, and real pointer drags).
 *
 * Usage:
 *   node tools/live_chaos_photo_map.mjs --url http://127.0.0.1:8000 --path "Camera Uploads"
 *   node tools/live_chaos_photo_map.mjs --mode pc --url http://127.0.0.1:8000 --path "Camera Uploads"
 *   node tools/live_chaos_photo_map.mjs --mode mobile --url http://127.0.0.1:8000 --path "Camera Uploads"
 *   node tools/live_chaos_photo_map.mjs --mode both --json-out Temp/photo_map_chaos_report.json
 */

import fs from "node:fs";
import path from "node:path";
import { chromium, devices } from "playwright";

const FORBIDDEN_MUTATION_ROUTES = [
  "/sync",
  "/sync-batch",
  "/sync-batch-plan",
  "/upload",
  "/local-only-delete-bat",
  "/video/endpoints/playlists/sync-push",
  "/music/endpoints/playlists/sync-push",
];

function parseArgs(argv) {
  const opts = {
    url: "http://127.0.0.1:8000",
    path: "Camera Uploads",
    backend: "",
    mode: "both", // "pc" | "mobile" | "both"
    cdp: "",
    soakMs: 4000,
    headless: true,
    jsonOut: "",
    geolocation: { latitude: 37.7749, longitude: -122.4194 },
    useGeolocation: true,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--url" && argv[i + 1]) opts.url = argv[++i].replace(/\/+$/, "");
    else if (arg === "--path" && argv[i + 1]) opts.path = argv[++i];
    else if (arg === "--backend" && argv[i + 1]) opts.backend = argv[++i];
    else if (arg === "--mode" && argv[i + 1]) {
      const m = String(argv[++i]).toLowerCase();
      if (m === "pc" || m === "desktop") opts.mode = "pc";
      else if (m === "mobile") opts.mode = "mobile";
      else if (m === "both") opts.mode = "both";
      else throw new Error(`Invalid --mode "${m}". Expected pc, mobile, or both.`);
    } else if (arg === "--pc" || arg === "--desktop") opts.mode = "pc";
    else if (arg === "--mobile") opts.mode = "mobile";
    else if (arg === "--both") opts.mode = "both";
    else if (arg === "--cdp" && argv[i + 1]) opts.cdp = argv[++i];
    else if (arg === "--soak-ms" && argv[i + 1]) opts.soakMs = Math.max(1000, Number(argv[++i]) || 4000);
    else if (arg === "--headed") opts.headless = false;
    else if (arg === "--json-out" && argv[i + 1]) opts.jsonOut = argv[++i];
    else if (arg === "--no-geolocation") opts.useGeolocation = false;
    else if (arg === "--geolocation" && argv[i + 1]) {
      const parts = argv[++i].split(",").map((v) => Number(v.trim()));
      if (parts.length === 2 && Number.isFinite(parts[0]) && Number.isFinite(parts[1])) {
        opts.geolocation = { latitude: parts[0], longitude: parts[1] };
        opts.useGeolocation = true;
      } else {
        throw new Error("Invalid --geolocation value. Expected \"lat,lng\".");
      }
    } else if (arg === "--help" || arg === "-h") {
      console.log(
        "Usage: node tools/live_chaos_photo_map.mjs [--mode pc|mobile|both] [--pc] [--mobile] " +
        "[--url http://127.0.0.1:8000] [--path \"Camera Uploads\"] [--backend dropbox] " +
        "[--geolocation \"37.7749,-122.4194\"] [--no-geolocation] [--cdp http://127.0.0.1:9222] " +
        "[--soak-ms 4000] [--headed] [--json-out file.json]"
      );
      process.exit(0);
    }
  }
  return opts;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function isForbiddenUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    return FORBIDDEN_MUTATION_ROUTES.some(
      (route) => parsed.pathname === route || parsed.pathname.startsWith(route + "/")
    );
  } catch (_err) {
    return false;
  }
}

async function waitBrowseReady(page, timeoutMs = 30000) {
  await page.waitForFunction(
    () => {
      const ds = document.body && document.body.dataset ? document.body.dataset : {};
      return ds.browseClient === "ready" && ds.browseInPlaceRefresh !== "running";
    },
    null,
    { timeout: timeoutMs }
  );
}

async function waitPhotoMapLoaded(page, timeoutMs = 45000) {
  await page.waitForFunction(
    () => {
      const pm = window.DropboxBrowserPhotoMap;
      if (!pm || !pm.getMap()) return false;
      const statusEl = document.getElementById("photo-map-status");
      const hasPins = document.querySelectorAll(".photo-map-group-icon, .photo-map-marker-icon, .marker-cluster").length > 0;
      const settled = statusEl && statusEl.getAttribute("aria-busy") === "false";
      return hasPins || settled;
    },
    null,
    { timeout: timeoutMs }
  );
}

async function ensureFullWindow(page) {
  const isFull = await page.evaluate(() => document.body.classList.contains("bottom-panel-full-window-mode"));
  if (!isFull) {
    const btn = page.locator("#bottom-pane-full-window-toggle");
    if (await btn.isVisible()) {
      await btn.click();
      await sleep(700);
    }
  }
}

async function findVisiblePinsAndClusters(page) {
  return page.evaluate(() => {
    const mapEl = document.getElementById("photo-map-map");
    const map = window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap();
    if (!mapEl || !map) return { zoom: null, center: null, mapRect: null, groups: [], singles: [], clusters: [] };
    const mr = mapEl.getBoundingClientRect();
    const pad = 8;
    const inView = (r) =>
      r.width > 0 && r.height > 0 &&
      r.left >= mr.left + pad && r.right <= mr.right - pad &&
      r.top >= mr.top + pad && r.bottom <= mr.bottom - pad;

    const groups = Array.from(document.querySelectorAll(".photo-map-group-icon")).map((el) => {
      const badge = el.querySelector(".photo-map-group-marker-badge");
      const count = Number(badge ? badge.textContent : 0);
      const r = el.getBoundingClientRect();
      return { count, x: r.left + r.width / 2, y: r.top + r.height / 2, visible: inView(r) };
    }).filter((g) => g.visible).sort((a, b) => b.count - a.count);

    const singles = Array.from(document.querySelectorAll(".photo-map-marker-icon")).map((el) => {
      const r = el.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2, visible: inView(r) };
    }).filter((s) => s.visible);

    const clusters = Array.from(document.querySelectorAll(".marker-cluster")).map((el) => {
      const count = Number(el.textContent.trim() || 0);
      const r = el.getBoundingClientRect();
      return { count, x: r.left + r.width / 2, y: r.top + r.height / 2, visible: inView(r) };
    }).filter((c) => c.visible).sort((a, b) => b.count - a.count);

    const center = map.getCenter();
    return {
      zoom: map.getZoom(),
      center: { lat: Number(center.lat.toFixed(5)), lng: Number(center.lng.toFixed(5)) },
      mapRect: { top: mr.top, left: mr.left, right: mr.right, bottom: mr.bottom, width: mr.width, height: mr.height },
      groups,
      singles,
      clusters,
    };
  });
}

async function drillDownToLargeGroupPin(page, { minGroupCount = 10, maxSteps = 14 } = {}) {
  let bestSeen = null;
  for (let step = 0; step < maxSteps; step += 1) {
    const view = await findVisiblePinsAndClusters(page);
    if (view.groups.length > 0 && view.groups[0].count >= minGroupCount) {
      return { target: view.groups[0], zoom: view.zoom, steps: step };
    }
    if (view.groups.length > 0 && (!bestSeen || view.groups[0].count > bestSeen.count)) {
      bestSeen = view.groups[0];
    }
    if (view.clusters.length > 0) {
      const cluster = view.clusters[0];
      await page.mouse.click(cluster.x, cluster.y);
      await sleep(950);
      continue;
    }
    // No clusters in current view (e.g. user location has no photos nearby):
    // zoom out via the real '-' button until clusters appear!
    const zoomOutBtn = page.locator(".leaflet-control-zoom-out");
    if (view.zoom !== null && view.zoom > 2 && await zoomOutBtn.isVisible()) {
      await zoomOutBtn.click();
      await sleep(750);
    } else if (view.groups.length > 0) {
      return { target: view.groups[0], zoom: view.zoom, steps: step };
    } else {
      break;
    }
  }
  const finalView = await findVisiblePinsAndClusters(page);
  return { target: finalView.groups[0] || bestSeen, zoom: finalView.zoom, steps: maxSteps };
}

async function runModeSuite(browser, mode, opts, sharedReport) {
  const isMobile = mode === "mobile";
  const prefix = isMobile ? "mobile" : "pc";
  console.log(`\n==================== PHOTO MAP CHAOS (${prefix.toUpperCase()}) ====================`);

  let context = null;
  let page = null;
  const telemetry = {
    photoMapCacheReqs: 0,
    photoMapRangeReqs: 0,
    thumb200: 0,
    thumbErrors: 0,
    http5xx: [],
    errors: [],
    readOnlyViolations: [],
  };

  function recordScenario(name, data, failures = []) {
    const fullName = `${prefix}_${name}`;
    const status = failures.length === 0 ? "PASS" : "FAIL";
    sharedReport.scenarios.push({ mode: prefix, name: fullName, status, failures, data });
    for (const f of failures) sharedReport.failures.push(`[${fullName}] ${f}`);
    console.log(`[${status}] ${fullName}${failures.length ? " -> " + failures.join(" | ") : ""}`);
  }

  try {
    const contextOpts = isMobile
      ? {
          ...(devices["iPhone 13"] || {}),
          viewport: { width: 390, height: 844 },
          hasTouch: true,
          isMobile: true,
        }
      : {
          viewport: { width: 1280, height: 820 },
        };

    if (opts.useGeolocation) {
      contextOpts.permissions = ["geolocation"];
      contextOpts.geolocation = opts.geolocation;
    }

    if (opts.cdp) {
      context = browser.contexts()[0] || (await browser.newContext(contextOpts));
      page = await context.newPage();
      await page.setViewportSize(contextOpts.viewport);
    } else {
      context = await browser.newContext(contextOpts);
      page = await context.newPage();
    }

    await page.addInitScript(() => {
      try {
        window.localStorage.clear();
      } catch (_err) {}
      window.__chaosGeoCalls = 0;
      const geo = navigator.geolocation;
      if (geo && typeof geo.getCurrentPosition === "function") {
        const orig = geo.getCurrentPosition.bind(geo);
        geo.getCurrentPosition = function (...args) {
          window.__chaosGeoCalls += 1;
          return orig(...args);
        };
      }
    });

    // Hard read-only safeguard at network layer.
    await page.route("**/*", async (route) => {
      const reqUrl = route.request().url();
      if (isForbiddenUrl(reqUrl)) {
        const msg = `READ-ONLY SAFEGUARD BLOCKED ${route.request().method()} ${reqUrl}`;
        telemetry.readOnlyViolations.push(msg);
        sharedReport.readOnlyViolations.push(msg);
        await route.abort("blockedbyclient");
        return;
      }
      await route.continue();
    });

    page.on("pageerror", (err) => telemetry.errors.push(`pageerror: ${String(err)}`));
    page.on("console", (msg) => {
      if (msg.type() !== "error") return;
      const text = msg.text();
      if (text.includes("hls.light.mjs.map")) return;
      // Ignore third-party map tile / geocoder transient network issues if offline.
      if (
        text.includes("tile.openstreetmap.org") ||
        text.includes("server.arcgisonline.com") ||
        text.includes("nominatim.openstreetmap.org") ||
        text.includes("api.bigdatacloud.net")
      ) return;
      telemetry.errors.push(`console.error: ${text}`);
    });
    page.on("request", (req) => {
      const url = req.url();
      if (url.includes("/photo-map/endpoints/cache")) telemetry.photoMapCacheReqs += 1;
      else if (url.includes("/file?") && req.headers().range) telemetry.photoMapRangeReqs += 1;
    });
    page.on("response", (resp) => {
      const url = resp.url();
      const status = resp.status();
      if (status >= 500) telemetry.http5xx.push({ status, url });
      if (url.includes("/thumbnail") || url.includes("/video/endpoints/thumbnail")) {
        if (status === 200 || status === 304) telemetry.thumb200 += 1;
        else if (status >= 400) telemetry.thumbErrors += 1;
      }
    });

    // =========================================================================
    // Scenario 1: Lazy Load Guard + Open Photo Map + User Location Centering
    // =========================================================================
    {
      const fails = [];
      const params = new URLSearchParams();
      params.set("path", opts.path);
      params.set("path_schema", "2");
      if (opts.backend) params.set("backend", opts.backend);
      await page.goto(`${opts.url}/?${params.toString()}`, { waitUntil: "domcontentloaded", timeout: 30000 });
      await waitBrowseReady(page, 30000);
      await sleep(700);

      const geoBeforePhotoMap = await page.evaluate(() => window.__chaosGeoCalls || 0);
      const cacheReqsBefore = telemetry.photoMapCacheReqs;
      if (geoBeforePhotoMap !== 0) {
        fails.push(`geolocation was requested before Photo Map was opened (${geoBeforePhotoMap} calls)`);
      }
      if (cacheReqsBefore !== 0) {
        fails.push(`Photo Map cache requested before tab selected (${cacheReqsBefore})`);
      }

      // Open Photo Map via real UI controls.
      await ensureFullWindow(page);
      await page.locator("#bottom-pane-mode").selectOption("photo-map");
      await waitPhotoMapLoaded(page, 45000);
      await sleep(1400);

      const state = await page.evaluate(() => {
        const pm = window.DropboxBrowserPhotoMap;
        const map = pm && pm.getMap();
        const center = map ? map.getCenter() : null;
        return {
          geoCalls: window.__chaosGeoCalls || 0,
          zoom: map ? map.getZoom() : null,
          center: center ? { lat: Number(center.lat.toFixed(4)), lng: Number(center.lng.toFixed(4)) } : null,
          status: document.getElementById("photo-map-status")?.textContent || "",
          mobileLeaflet: Boolean(window.L && window.L.Browser && window.L.Browser.mobile),
        };
      });

      if (isMobile && !state.mobileLeaflet) {
        fails.push("expected Leaflet L.Browser.mobile === true in mobile mode");
      }
      if (opts.useGeolocation && !opts.cdp) {
        if (state.geoCalls < 1) {
          fails.push("geolocation was not requested when Photo Map opened");
        } else if (state.center) {
          const dLat = Math.abs(state.center.lat - opts.geolocation.latitude);
          const dLng = Math.abs(state.center.lng - opts.geolocation.longitude);
          if (dLat > 0.25 || dLng > 0.25) {
            fails.push(`map did not center on user location: got (${state.center.lat}, ${state.center.lng}), expected ~(${opts.geolocation.latitude}, ${opts.geolocation.longitude})`);
          }
        }
      }

      recordScenario("1_lazy_load_and_geolocation_center", state, fails);
    }

    // =========================================================================
    // Scenario 2: Human Pan/Zoom Exploration & Cluster Drill-Down
    // =========================================================================
    let drilledGroup = null;
    {
      const fails = [];
      // Perform a real pointer drag on the map canvas.
      const mapBox = await page.locator("#photo-map-map").boundingBox();
      if (mapBox) {
        const cx = mapBox.x + mapBox.width * 0.5;
        const cy = mapBox.y + mapBox.height * 0.5;
        await page.mouse.move(cx, cy);
        await page.mouse.down();
        await page.mouse.move(cx - 45, cy - 30, { steps: 8 });
        await page.mouse.up();
        await sleep(650);
      }

      const drilled = await drillDownToLargeGroupPin(page, { minGroupCount: 10, maxSteps: 16 });
      drilledGroup = drilled.target;
      if (!drilledGroup) {
        fails.push("could not locate any grouped pin after cluster drill-down");
      }
      recordScenario("2_cluster_drilldown_and_pan", {
        foundGroup: drilledGroup,
        zoom: drilled.zoom,
        steps: drilled.steps,
      }, fails);
    }

    // =========================================================================
    // Scenario 3: Large Group Popup, Member Selection, Bounds & Full Preview
    // =========================================================================
    if (drilledGroup) {
      const fails = [];
      // Click the real group pin on screen.
      await page.mouse.click(drilledGroup.x, drilledGroup.y);
      await sleep(1000);

      const gridLoc = page.locator(".photo-map-group-grid");
      if (!(await gridLoc.isVisible())) {
        // Retry once if cluster/pan animation shifted pin slightly.
        const retryView = await findVisiblePinsAndClusters(page);
        if (retryView.groups.length > 0) {
          await page.mouse.click(retryView.groups[0].x, retryView.groups[0].y);
          await sleep(1000);
        }
      }

      const openInfo = await page.evaluate(() => {
        const grid = document.querySelector(".photo-map-group-grid");
        const popup = document.querySelector(".leaflet-popup");
        const members = document.querySelectorAll("[data-photo-map-group-member-path]");
        return {
          popupVisible: !!popup,
          gridVisible: !!grid,
          memberCount: members.length,
        };
      });
      if (!openInfo.popupVisible || !openInfo.gridVisible || openInfo.memberCount < 2) {
        fails.push(`grouped popup did not open cleanly: ${JSON.stringify(openInfo)}`);
      }

      let member1BoxCheck = null;
      let shortViewportCheck = null;
      if (openInfo.gridVisible && openInfo.memberCount >= 2) {
        // Scroll the member grid slightly to exercise demand-driven thumbnails.
        await gridLoc.evaluate((el) => { el.scrollTop = Math.min(120, el.scrollHeight); });
        await sleep(700);
        await gridLoc.evaluate((el) => { el.scrollTop = 0; });
        await sleep(500);

        // Click first member photo in the group grid!
        const firstMember = page.locator("[data-photo-map-group-member-path]").first();
        await firstMember.click();
        await sleep(1500);

        member1BoxCheck = await page.evaluate(() => {
          const mapEl = document.getElementById("photo-map-map");
          const popupEl = document.querySelector(".leaflet-popup");
          const detailsEl = document.querySelector(".photo-map-group-selection-details");
          const selectedBtn = document.querySelector('[data-photo-map-group-member-path][aria-pressed="true"]');
          const mr = mapEl ? mapEl.getBoundingClientRect().toJSON() : null;
          const pr = popupEl ? popupEl.getBoundingClientRect().toJSON() : null;
          const inBounds = !!(mr && pr &&
            pr.top >= mr.top - 2 && pr.bottom <= mr.bottom + 2 &&
            pr.left >= mr.left - 2 && pr.right <= mr.right + 2);
          return {
            popupVisible: !!popupEl,
            detailsVisible: !!detailsEl,
            selectedPath: selectedBtn ? selectedBtn.getAttribute("data-photo-map-group-member-path") : "",
            inBounds,
            mapHeight: mr ? Math.round(mr.height) : null,
            popupHeight: pr ? Math.round(pr.height) : null,
          };
        });
        if (!member1BoxCheck.popupVisible) {
          fails.push("REGRESSION: selecting photo closed the grouped popup!");
        } else {
          if (!member1BoxCheck.detailsVisible) fails.push("selected member details not visible after click");
          if (!member1BoxCheck.inBounds) {
            fails.push(`expanded popup escaped map viewport (popupH=${member1BoxCheck.popupHeight}, mapH=${member1BoxCheck.mapHeight})`);
          }
        }

        // Select second member to verify repeated selections stay open.
        if (member1BoxCheck.popupVisible) {
          const secondMember = page.locator("[data-photo-map-group-member-path]").nth(1);
          await secondMember.click();
          await sleep(900);
          const secondVisible = await page.locator(".photo-map-group-selection-details").isVisible();
          if (!secondVisible) fails.push("selecting second member closed popup or hid details");

          // Open full preview overlay via real link click, then close via real close button!
          const previewLink = page.locator(".photo-map-group-selection a.photo-map-preview-link");
          if (await previewLink.isVisible()) {
            await previewLink.click();
            await sleep(900);
            const overlayVisible = await page.locator("#photo-map-preview-overlay").isVisible();
            if (!overlayVisible) {
              fails.push("clicking preview link did not open #photo-map-preview-overlay");
            } else {
              await page.locator("#photo-map-preview-close").click();
              await sleep(900);
              const restored = await page.locator(".photo-map-group-selection-details").isVisible();
              if (!restored) fails.push("closing full preview did not restore selected grouped member details");
            }
          }

          // Mobile-only extra check: shrink height to iPhone Safari with bars (390x664)
          // and verify popup stays open and adapts cleanly!
          if (isMobile) {
            await page.setViewportSize({ width: 390, height: 664 });
            await sleep(900);
            const thirdMember = page.locator("[data-photo-map-group-member-path]").nth(0);
            if (await thirdMember.isVisible()) {
              await thirdMember.click();
              await sleep(1000);
            }
            shortViewportCheck = await page.evaluate(() => {
              const mapEl = document.getElementById("photo-map-map");
              const popupEl = document.querySelector(".leaflet-popup");
              const detailsEl = document.querySelector(".photo-map-group-selection-details");
              const mr = mapEl ? mapEl.getBoundingClientRect() : null;
              const pr = popupEl ? popupEl.getBoundingClientRect() : null;
              return {
                popupVisible: !!popupEl,
                detailsVisible: !!detailsEl,
                inBounds: !!(mr && pr && pr.top >= mr.top - 2 && pr.bottom <= mr.bottom + 2),
                mapHeight: mr ? Math.round(mr.height) : null,
                popupHeight: pr ? Math.round(pr.height) : null,
              };
            });
            if (!shortViewportCheck.popupVisible || !shortViewportCheck.detailsVisible) {
              fails.push(`short mobile viewport (390x664) lost popup/details: ${JSON.stringify(shortViewportCheck)}`);
            } else if (!shortViewportCheck.inBounds) {
              fails.push(`short mobile viewport (390x664) popup overflowed map: ${JSON.stringify(shortViewportCheck)}`);
            }
            await page.setViewportSize({ width: 390, height: 844 });
            await sleep(700);
          }

          // Click "Close preview" button inside details -> returns to grid-only state.
          const closeDetailsBtn = page.locator(".photo-map-group-selection-back");
          if (await closeDetailsBtn.isVisible()) {
            await closeDetailsBtn.click();
            await sleep(600);
            const stillHasDetails = await page.locator(".photo-map-group-selection-details").count();
            if (stillHasDetails !== 0) fails.push("Close preview button did not clear member details");
          }
        }
      }

      recordScenario("3_grouped_popup_selection_and_preview", {
        openInfo,
        member1BoxCheck,
        shortViewportCheck,
      }, fails);
    }

    // =========================================================================
    // Scenario 4: Toolbar Controls (Grouping Distance, Date Range, Reload)
    // =========================================================================
    {
      const fails = [];
      const groupSelect = page.locator("#photo-map-grouping-distance");
      const dateSelect = page.locator("#photo-map-date-range");
      const refreshBtn = page.locator("#photo-map-refresh");

      for (const dist of ["500", "50", "100"]) {
        await groupSelect.selectOption(dist);
        await sleep(800);
      }
      const distValue = await groupSelect.inputValue();
      if (distValue !== "100") fails.push(`grouping distance did not restore to 100 (got ${distValue})`);

      for (const range of ["90-days", "1-year", "all"]) {
        await dateSelect.selectOption(range);
        await sleep(1100);
        await waitPhotoMapLoaded(page, 30000);
      }
      const rangeValue = await dateSelect.inputValue();
      if (rangeValue !== "all") fails.push(`date range did not restore to all (got ${rangeValue})`);

      await refreshBtn.click();
      await sleep(1000);
      await waitPhotoMapLoaded(page, 30000);
      const statusText = await page.locator("#photo-map-status").textContent();

      recordScenario("4_toolbar_grouping_daterange_and_reload", {
        distValue,
        rangeValue,
        statusText,
      }, fails);
    }

    // =========================================================================
    // Scenario 5: Full Screen, Dark Mode & Screen Saver Mode
    // =========================================================================
    {
      const fails = [];
      const fsBtn = page.locator("#photo-map-fullscreen-toggle");
      const darkBtn = page.locator("#photo-map-dark-mode-toggle");
      const ssBtn = page.locator("#photo-map-screensaver-toggle");

      if (!(await fsBtn.isVisible())) fails.push("#photo-map-fullscreen-toggle not visible");
      if (!(await darkBtn.isVisible())) fails.push("#photo-map-dark-mode-toggle not visible");
      if (!(await ssBtn.isVisible())) fails.push("#photo-map-screensaver-toggle not visible");

      let ssPin1 = null;
      let ssPin2 = null;
      let fsCheck = null;

      if (fails.length === 0) {
        // 1. Start Screen saver in current (light) mode; dark mode must stay OFF.
        await ssBtn.click();
        await page.waitForFunction(() => {
          const s = window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getScreensaverState();
          return Boolean(s && s.active && s.phase === "showing");
        }, null, { timeout: 25000 }).catch(() => {});
        await sleep(1100);

        ssPin1 = await page.evaluate((mobile) => {
          const pm = window.DropboxBrowserPhotoMap;
          const s = pm && pm.getScreensaverState();
          const activeImg = document.querySelector(".photo-map-screensaver-slide-layer.is-active img");
          const arrow = document.querySelector("[data-ss-beacon-arrow]");
          const card = document.querySelector(".photo-map-screensaver-card");
          const beacon = document.querySelector(".photo-map-screensaver-beacon");
          const cr = card ? card.getBoundingClientRect() : null;
          const br = beacon ? beacon.getBoundingClientRect() : null;
          const beaconCy = br ? br.top + br.height / 2 : null;
          const beaconCovered = Boolean(mobile && cr && beaconCy !== null && beaconCy >= cr.top && beaconCy <= cr.bottom);
          return {
            active: Boolean(s && s.active),
            phase: s ? s.phase : "",
            isDarkMode: Boolean(pm && pm.isDarkMode()),
            pinPath: s ? s.currentPinPath : "",
            locationText: document.querySelector("[data-ss-location-text]")?.textContent || "",
            dateText: document.querySelector("[data-ss-date]")?.textContent || "",
            imgLoaded: Boolean(activeImg && activeImg.complete && activeImg.naturalWidth > 0),
            hasArrow: Boolean(arrow && arrow.classList.contains("is-visible")),
            beaconCovered,
          };
        }, isMobile);

        if (!ssPin1.active || ssPin1.phase !== "showing") {
          fails.push(`screensaver did not reach showing phase: ${JSON.stringify(ssPin1)}`);
        }
        if (ssPin1.isDarkMode) fails.push("screensaver unexpectedly enabled dark mode");
        if (!ssPin1.imgLoaded) fails.push("screensaver first photo did not load cleanly");
        if (!ssPin1.hasArrow) fails.push("screensaver directional arrow not visible on map");
        if (ssPin1.beaconCovered) fails.push("mobile portrait screensaver beacon was covered by photo card");

        // 2. Enable Dark mode independently and hop to the next place.
        await darkBtn.click();
        await sleep(400);
        const nextPinBtn = page.locator('[data-ss-action="next-pin"]');
        if (await nextPinBtn.count()) {
          await nextPinBtn.click({ force: true });
          await page.waitForFunction((prev) => {
            const s = window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getScreensaverState();
            return Boolean(s && s.active && s.phase === "showing" && s.currentPinPath && s.currentPinPath !== prev);
          }, ssPin1.pinPath, { timeout: 25000 }).catch(() => {});
          await sleep(1100);
        }

        ssPin2 = await page.evaluate(() => {
          const pm = window.DropboxBrowserPhotoMap;
          const s = pm && pm.getScreensaverState();
          const activeImg = document.querySelector(".photo-map-screensaver-slide-layer.is-active img");
          return {
            isDarkMode: Boolean(pm && pm.isDarkMode()),
            pinPath: s ? s.currentPinPath : "",
            imgLoaded: Boolean(activeImg && activeImg.complete && activeImg.naturalWidth > 0),
            arcCount: document.querySelectorAll(".photo-map-screensaver-flight-arc").length,
          };
        });
        if (!ssPin2.isDarkMode) fails.push("dark mode toggle did not enable dark mode during screensaver");
        if (ssPin1.pinPath && ssPin2.pinPath === ssPin1.pinPath) {
          fails.push("screensaver Next place did not advance to a different pin");
        }
        if (!ssPin2.imgLoaded) fails.push("screensaver second pin photo did not load cleanly");

        // 3. Exit Screen saver -> dark mode must remain ON.
        await ssBtn.click();
        await sleep(500);
        const afterExitDark = await page.evaluate(() => ({
          ssActive: Boolean(window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getScreensaverState().active),
          isDarkMode: Boolean(window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.isDarkMode()),
        }));
        if (afterExitDark.ssActive) fails.push("screensaver did not stop after clicking toggle");
        if (!afterExitDark.isDarkMode) fails.push("exiting screensaver unexpectedly turned off dark mode");

        // 4. Exercise Full screen button (without screensaver) and exit cleanly via floating button.
        await fsBtn.click();
        await sleep(450);
        const floatingExit = page.locator("#photo-map-map [data-photo-map-exit-fullscreen]");
        fsCheck = {
          entered: await page.evaluate(() => Boolean(window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.isFullscreen())),
          floatingExitVisible: await floatingExit.isVisible(),
        };
        if (!fsCheck.entered) fails.push("clicking Full screen button did not enter map fullscreen");
        if (!fsCheck.floatingExitVisible) fails.push("floating Exit full screen button not visible in fullscreen");
        if (fsCheck.floatingExitVisible) {
          await floatingExit.click();
          await sleep(400);
        } else {
          await page.keyboard.press("Escape");
          await sleep(400);
        }
        fsCheck.exited = !(await page.evaluate(() => Boolean(window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.isFullscreen())));
        if (!fsCheck.exited) fails.push("exiting fullscreen did not restore normal map view");

        // Restore light mode for teardown scenario.
        await darkBtn.click();
        await sleep(300);
      }

      recordScenario("5_fullscreen_darkmode_and_screensaver", {
        ssPin1,
        ssPin2,
        fsCheck,
      }, fails);
    }

    // =========================================================================
    // Scenario 6: Tab Teardown, Quiet Soak & Fast Cache Reopen
    // =========================================================================
    {
      const fails = [];
      await page.locator("#bottom-pane-mode").selectOption("server-log");
      await sleep(700);
      const mapAfterSwitch = await page.evaluate(() => Boolean(
        window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap()
      ));
      if (mapAfterSwitch) fails.push("Leaflet map was not destroyed after switching away from Photo Map");

      const cacheBeforeSoak = telemetry.photoMapCacheReqs;
      const rangeBeforeSoak = telemetry.photoMapRangeReqs;
      await sleep(opts.soakMs);
      const cacheDelta = telemetry.photoMapCacheReqs - cacheBeforeSoak;
      const rangeDelta = telemetry.photoMapRangeReqs - rangeBeforeSoak;
      if (cacheDelta > 1 || rangeDelta > 0) {
        fails.push(`Photo Map kept issuing requests while inactive during soak (cache+${cacheDelta}, range+${rangeDelta})`);
      }

      // Reopen Photo Map and verify it comes back cleanly.
      await page.locator("#bottom-pane-mode").selectOption("photo-map");
      await waitPhotoMapLoaded(page, 30000);
      await sleep(800);
      const mapAfterReopen = await page.evaluate(() => Boolean(
        window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap()
      ));
      if (!mapAfterReopen) fails.push("Leaflet map did not reinitialize on Photo Map reopen");

      recordScenario("6_teardown_soak_and_reopen", {
        mapAfterSwitch,
        cacheDelta,
        rangeDelta,
        mapAfterReopen,
      }, fails);
    }

    // =========================================================================
    // Scenario 7: Mode Global Audit
    // =========================================================================
    {
      const fails = [];
      if (telemetry.errors.length > 0) fails.push(`JS/console errors: ${telemetry.errors.slice(0, 5).join("; ")}`);
      if (telemetry.http5xx.length > 0) fails.push(`HTTP 5xx responses: ${JSON.stringify(telemetry.http5xx.slice(0, 5))}`);
      if (telemetry.readOnlyViolations.length > 0) fails.push(`read-only violations: ${telemetry.readOnlyViolations.join("; ")}`);
      recordScenario("7_global_audit", {
        thumb200: telemetry.thumb200,
        thumbErrors: telemetry.thumbErrors,
        errorCount: telemetry.errors.length,
        http5xxCount: telemetry.http5xx.length,
        readOnlyViolationCount: telemetry.readOnlyViolations.length,
      }, fails);
    }
  } finally {
    if (page) await page.close().catch(() => {});
    if (context && !opts.cdp) await context.close().catch(() => {});
  }
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const modes = opts.mode === "both" ? ["pc", "mobile"] : [opts.mode];
  const report = {
    startedAt: new Date().toISOString(),
    options: {
      url: opts.url,
      path: opts.path,
      backend: opts.backend,
      mode: opts.mode,
      modes,
      cdp: Boolean(opts.cdp),
      soakMs: opts.soakMs,
      useGeolocation: opts.useGeolocation,
      geolocation: opts.useGeolocation ? opts.geolocation : null,
    },
    scenarios: [],
    failures: [],
    readOnlyViolations: [],
    summary: {},
  };

  let browser = null;
  const ownBrowser = !opts.cdp;
  try {
    browser = opts.cdp
      ? await chromium.connectOverCDP(opts.cdp)
      : await chromium.launch({ headless: opts.headless });

    for (const mode of modes) {
      await runModeSuite(browser, mode, opts, report);
    }
  } finally {
    if (browser && ownBrowser) await browser.close().catch(() => {});
  }

  const passed = report.scenarios.filter((s) => s.status === "PASS").length;
  const total = report.scenarios.length;
  report.finishedAt = new Date().toISOString();
  report.summary = { passed, failed: total - passed, total, ok: report.failures.length === 0 };

  if (opts.jsonOut) {
    fs.mkdirSync(path.dirname(path.resolve(opts.jsonOut)), { recursive: true });
    fs.writeFileSync(opts.jsonOut, JSON.stringify(report, null, 2), "utf8");
  }

  console.log(`\nSummary: ${passed}/${total} scenarios passed (${report.failures.length} failures).`);
  if (report.failures.length > 0) {
    for (const f of report.failures) console.error("  FAIL:", f);
    process.exitCode = 1;
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
