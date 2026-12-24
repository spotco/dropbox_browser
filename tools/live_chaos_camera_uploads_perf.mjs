#!/usr/bin/env node
/**
 * Live Read-Only Chaos Monkey targeting Camera Uploads Initial Load & Thumbnail Performance.
 *
 * Strictly READ-ONLY safeguard: intercepts and aborts ANY request that attempts
 * to hit a mutating route (/sync, /sync-batch, /sync-batch-plan, /upload,
 * /local-only-delete-bat) and fails the run immediately.
 *
 * Reproduces the exact user behaviors that previously triggered multi-second stalls:
 *   1. Root -> Camera Uploads initial navigation latency (no cold quick_check or
 *      synchronous 14.5s window_materialize stall).
 *   2. Deep scrolling across Camera Uploads verifying POST /thumbnails/prefetch
 *      inline delivery (include_data=true), fast thumbnail rendering, and absence
 *      of redundant GET /thumbnail round-trips or O(N^2) identity-flush stalls.
 *   3. Multi-backend switch to gdrive + Active only toggle + mid-scroll paging
 *      (reproducing the 14.58s gdrive Camera Uploads stall & testing in-memory
 *      pending-window serving while SQLite materializes in the background).
 *   4. Concurrent Photo Map (/file 206 scanning) + fresh thumbnail regions
 *      (verifying thumbnails are not starved on HTTP/1.1 6-socket pools).
 *   5. Video thumbnail loading under .mp4/.mov filter (verifying concurrent video
 *      thumbnail requests and clean rendering).
 *   6. Quiet-settle soak + global read-only / 5xx / console-error audit.
 *
 * Usage:
 *   node tools/live_chaos_camera_uploads_perf.mjs
 *   node tools/live_chaos_camera_uploads_perf.mjs --url http://127.0.0.1:8000 --path "Camera Uploads"
 *   node tools/live_chaos_camera_uploads_perf.mjs --soak-ms 5000 --json-out Temp/live_chaos_camera_uploads_report.json
 */

import fs from "node:fs";
import path from "node:path";
import { chromium } from "playwright";

const FORBIDDEN_MUTATION_ROUTES = [
  "/sync",
  "/sync-batch",
  "/sync-batch-plan",
  "/upload",
  "/local-only-delete-bat",
];

function parseArgs(argv) {
  const opts = {
    url: "http://127.0.0.1:8000",
    path: "Camera Uploads",
    cdp: "",
    soakMs: 5000,
    thumbTimeoutMs: 12000,
    initialLoadBudgetMs: 5000,
    gdriveSwitchBudgetMs: 6000,
    headless: true,
    jsonOut: "",
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--url" && argv[i + 1]) opts.url = argv[++i].replace(/\/+$/, "");
    else if (arg === "--path" && argv[i + 1]) opts.path = argv[++i];
    else if (arg === "--cdp" && argv[i + 1]) opts.cdp = argv[++i];
    else if (arg === "--soak-ms" && argv[i + 1]) opts.soakMs = Math.max(1000, Number(argv[++i]) || 5000);
    else if (arg === "--thumb-timeout-ms" && argv[i + 1]) opts.thumbTimeoutMs = Math.max(2000, Number(argv[++i]) || 12000);
    else if (arg === "--initial-load-budget-ms" && argv[i + 1]) opts.initialLoadBudgetMs = Math.max(1000, Number(argv[++i]) || 5000);
    else if (arg === "--gdrive-switch-budget-ms" && argv[i + 1]) opts.gdriveSwitchBudgetMs = Math.max(1000, Number(argv[++i]) || 6000);
    else if (arg === "--headed") opts.headless = false;
    else if (arg === "--json-out" && argv[i + 1]) opts.jsonOut = argv[++i];
    else if (arg === "--help" || arg === "-h") {
      console.log(
        "Usage: node tools/live_chaos_camera_uploads_perf.mjs [--url http://127.0.0.1:8000] " +
        "[--path \"Camera Uploads\"] [--cdp http://127.0.0.1:9222] [--soak-ms 5000] " +
        "[--thumb-timeout-ms 12000] [--initial-load-budget-ms 5000] [--gdrive-switch-budget-ms 6000] " +
        "[--headed] [--json-out file.json]"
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

async function waitBrowseReady(page, { expectedPath = null, expectedBackend = null, timeoutMs = 30000 } = {}) {
  const started = Date.now();
  await page.waitForFunction(
    ({ expPath, expBackend }) => {
      const ds = document.body && document.body.dataset ? document.body.dataset : {};
      if (ds.browseClient !== "ready") return false;
      if (expPath !== null && ds.currentFolderPath !== expPath) return false;
      if (expBackend !== null && ds.activeBackend !== expBackend) return false;
      return true;
    },
    { expPath: expectedPath, expBackend: expectedBackend },
    { timeout: timeoutMs }
  );
  return Date.now() - started;
}

async function sampleBrowseDom(page) {
  return page.evaluate(() => {
    const ds = document.body.dataset;
    const scroller = document.querySelector("main") || document.scrollingElement;
    const sr = scroller.getBoundingClientRect();
    const visiblePh = document.querySelectorAll('tbody tr[data-browse-placeholder="1"]:not([hidden])').length;
    const thumbImgs = Array.from(document.querySelectorAll("tbody tr:not([hidden]) img[data-thumbnail-state]"));
    const thumbs = {
      loaded: 0,
      loading: 0,
      error: 0,
      idle: 0,
      brokenNatural: 0,
      blobSrcCount: 0,
      visibleTotal: 0,
      visibleLoaded: 0,
      visibleLoading: 0,
      visibleError: 0,
      visibleBlobLoaded: 0,
    };
    for (const img of thumbImgs) {
      const st = img.dataset.thumbnailState || "other";
      const src = img.getAttribute("src") || "";
      if (st in thumbs) thumbs[st] += 1;
      if (st === "loaded" && src.startsWith("blob:")) thumbs.blobSrcCount += 1;
      if (st === "loaded" && img.complete && img.naturalWidth === 0) thumbs.brokenNatural += 1;
      const ir = img.getBoundingClientRect();
      if (ir.bottom > sr.top && ir.top < sr.bottom) {
        thumbs.visibleTotal += 1;
        if (st === "loaded" && img.naturalWidth > 0) {
          thumbs.visibleLoaded += 1;
          if (src.startsWith("blob:")) thumbs.visibleBlobLoaded += 1;
        }
        if (st === "loading") thumbs.visibleLoading += 1;
        if (st === "error") thumbs.visibleError += 1;
      }
    }
    return {
      path: ds.currentFolderPath || "",
      backend: ds.activeBackend || "",
      activeOnly: ds.activeOnly === "1",
      client: ds.browseClient || "",
      windowed: ds.browseWindowed === "1",
      windowRevision: ds.browseWindowRevision || "",
      rowCount: Number(ds.browseRowCount || 0),
      filteredRowCount: Number(ds.browseFilteredRowCount || 0),
      renderCount: Number(ds.browseRenderCount || 0),
      cachedPages: Number(ds.browseWindowCachedPages || 0),
      visibleRange: ds.browseVisibleRange || "",
      inPlaceRefreshCount: Number(ds.browseInPlaceRefreshCount || 0),
      scrollTop: Math.round(scroller.scrollTop),
      visiblePlaceholders: visiblePh,
      thumbs,
    };
  });
}

async function waitForVisibleThumbnails(page, { timeoutMs = 12000, minFraction = 0.7 } = {}) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    const snap = await sampleBrowseDom(page);
    if (snap.visiblePlaceholders === 0) {
      if (snap.thumbs.visibleTotal === 0) {
        return { elapsedMs: Date.now() - started, snap };
      }
      const target = Math.max(1, Math.ceil(snap.thumbs.visibleTotal * minFraction));
      const settled = snap.thumbs.visibleLoaded + snap.thumbs.visibleError;
      if (snap.thumbs.visibleLoaded >= target && settled >= snap.thumbs.visibleTotal) {
        return { elapsedMs: Date.now() - started, snap };
      }
    }
    await sleep(150);
  }
  const finalSnap = await sampleBrowseDom(page);
  return { elapsedMs: Date.now() - started, snap: finalSnap, timedOut: true };
}

async function runCameraUploadsPerfChaos(opts) {
  let browser = null;
  let context = null;
  let page = null;
  let ownBrowser = false;
  let ownPage = false;

  const report = {
    startedAt: new Date().toISOString(),
    options: {
      url: opts.url,
      path: opts.path,
      soakMs: opts.soakMs,
      initialLoadBudgetMs: opts.initialLoadBudgetMs,
      gdriveSwitchBudgetMs: opts.gdriveSwitchBudgetMs,
    },
    scenarios: [],
    failures: [],
    readOnlyViolations: [],
    summary: {},
  };

  const telemetry = {
    listingResponses: [],
    prefetchCalls: [],
    imageThumbGets: [],
    previewThumbGets: [],
    videoThumbGets: [],
    refreshCachePosts: [],
    hoverFileGets: [],
    fileRangeRequests: 0,
    inflightVideoThumbs: 0,
    maxConcurrentVideoThumbs: 0,
    thumbAborted: 0,
    http5xx: [],
    errors: [],
    readOnlyViolations: [],
    reqStartTimes: new WeakMap(),
  };

  function recordScenario(name, data, failures = []) {
    const status = failures.length === 0 ? "PASS" : "FAIL";
    report.scenarios.push({ name, status, failures, data });
    for (const f of failures) {
      report.failures.push(`[${name}] ${f}`);
    }
    console.log(`[${status}] ${name}${failures.length ? " -> " + failures.join(" | ") : ""}`);
  }

  try {
    if (opts.cdp) {
      browser = await chromium.connectOverCDP(opts.cdp);
      context = browser.contexts()[0] || (await browser.newContext({ viewport: { width: 1280, height: 800 } }));
      page = await context.newPage();
      ownPage = true;
    } else {
      browser = await chromium.launch({ headless: opts.headless });
      ownBrowser = true;
      context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
      page = await context.newPage();
      ownPage = true;
    }

    // Hard read-only network safeguard.
    await page.route("**/*", async (route) => {
      const reqUrl = route.request().url();
      if (isForbiddenUrl(reqUrl)) {
        const msg = `READ-ONLY SAFEGUARD BLOCKED ${route.request().method()} ${reqUrl}`;
        telemetry.readOnlyViolations.push(msg);
        report.readOnlyViolations.push(msg);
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
      telemetry.errors.push(`console.error: ${text}`);
    });

    page.on("request", (req) => {
      telemetry.reqStartTimes.set(req, Date.now());
      const url = req.url();
      if (url.includes("/video/endpoints/thumbnail")) {
        telemetry.inflightVideoThumbs += 1;
        if (telemetry.inflightVideoThumbs > telemetry.maxConcurrentVideoThumbs) {
          telemetry.maxConcurrentVideoThumbs = telemetry.inflightVideoThumbs;
        }
      } else if (url.includes("/file?") && (req.headers()["range"] || "").startsWith("bytes=")) {
        telemetry.fileRangeRequests += 1;
      }
    });

    page.on("response", async (resp) => {
      const req = resp.request();
      const startedAt = telemetry.reqStartTimes.get(req) || Date.now();
      const elapsedMs = Date.now() - startedAt;
      const url = resp.url();
      const status = resp.status();

      if (status >= 500) {
        telemetry.http5xx.push({ status, url, elapsedMs });
      }

      let pathname = "";
      try {
        pathname = new URL(url).pathname;
      } catch (_err) {
        return;
      }

      if (pathname === "/browse/endpoints/listing") {
        let decodedBytes = 0;
        try {
          decodedBytes = (await resp.body()).length;
        } catch (_err) {}
        telemetry.listingResponses.push({
          url,
          status,
          elapsedMs,
          wireBytes: Number(resp.headers()["content-length"] || 0),
          decodedBytes,
          ts: Date.now(),
        });
      } else if (pathname === "/thumbnails/prefetch" && req.method() === "POST") {
        let reqBody = null;
        let respBody = null;
        try {
          reqBody = req.postDataJSON();
        } catch (_err) {}
        try {
          respBody = await resp.json();
        } catch (_err) {}
        telemetry.prefetchCalls.push({
          status,
          elapsedMs,
          includeData: !!(reqBody && reqBody.include_data),
          requestedCount: Array.isArray(reqBody?.paths) ? reqBody.paths.length : 0,
          supported: !!(respBody && respBody.supported),
          cached: Number(respBody?.cached || 0),
          generated: Number(respBody?.generated || 0),
          inlineCount: respBody && respBody.thumbnails ? Object.keys(respBody.thumbnails).length : 0,
          ts: Date.now(),
        });
      } else if (pathname === "/thumbnail" && req.method() === "GET") {
        if (url.includes("mode=preview")) {
          telemetry.previewThumbGets.push({ status, elapsedMs, url, ts: Date.now() });
        } else {
          telemetry.imageThumbGets.push({ status, elapsedMs, url, ts: Date.now() });
        }
      } else if (pathname === "/refresh-cache" && req.method() === "POST") {
        telemetry.refreshCachePosts.push({
          status,
          elapsedMs,
          body: req.postData() || "",
          ts: Date.now(),
        });
      } else if (pathname === "/file" && req.method() === "GET" && !(req.headers()["range"] || "").startsWith("bytes=")) {
        telemetry.hoverFileGets.push({ status, elapsedMs, url, ts: Date.now() });
      } else if (pathname === "/video/endpoints/thumbnail" && req.method() === "GET") {
        telemetry.inflightVideoThumbs = Math.max(0, telemetry.inflightVideoThumbs - 1);
        telemetry.videoThumbGets.push({ status, elapsedMs, url, ts: Date.now() });
      }
    });

    page.on("requestfailed", (req) => {
      const url = req.url();
      if (url.includes("/video/endpoints/thumbnail")) {
        telemetry.inflightVideoThumbs = Math.max(0, telemetry.inflightVideoThumbs - 1);
      }
      if (url.includes("/thumbnail") || url.includes("/video/endpoints/thumbnail")) {
        const errText = req.failure()?.errorText || "";
        if (errText.includes("ERR_ABORTED")) telemetry.thumbAborted += 1;
      }
    });

    // =========================================================================
    // Scenario 1: Root -> Camera Uploads Initial Navigation Latency
    // =========================================================================
    {
      const fails = [];
      const tRoot0 = Date.now();
      await page.goto(`${opts.url}/?path_schema=2`, { waitUntil: "domcontentloaded", timeout: 30000 });
      const rootReadyMs = await waitBrowseReady(page, { expectedPath: "", timeoutMs: 20000 });
      const rootTotalMs = Date.now() - tRoot0;

      // Navigate into Camera Uploads via actual UI folder link (matching real user flow).
      const listingCountBefore = telemetry.listingResponses.length;
      const folderLink = page.locator("tbody tr[data-row-kind='folder'] a.name").filter({ hasText: opts.path }).first();
      const tNav0 = Date.now();
      if (await folderLink.count()) {
        await folderLink.click();
      } else {
        await page.goto(`${opts.url}/?path=${encodeURIComponent(opts.path)}&path_schema=2`, {
          waitUntil: "domcontentloaded",
          timeout: 30000,
        });
      }
      const navReadyMs = await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 30000 });
      const navTotalMs = Date.now() - tNav0;

      const { elapsedMs: initialThumbsMs, snap: initSnap } = await waitForVisibleThumbnails(page, {
        timeoutMs: opts.thumbTimeoutMs,
      });

      const navListings = telemetry.listingResponses.slice(listingCountBefore);
      const firstListingMs = navListings.length ? navListings[0].elapsedMs : navReadyMs;

      if (navReadyMs > opts.initialLoadBudgetMs) {
        fails.push(`Camera Uploads initial ready took ${navReadyMs}ms (budget ${opts.initialLoadBudgetMs}ms)`);
      }
      if (!initSnap.windowed && initSnap.rowCount > 5000) {
        fails.push(`expected windowed=1 for ${initSnap.rowCount} rows`);
      }
      if (initSnap.visiblePlaceholders > 0) {
        fails.push(`stuck visible placeholders after initial load: ${initSnap.visiblePlaceholders}`);
      }
      if (initSnap.thumbs.visibleTotal > 0 && initSnap.thumbs.visibleLoaded === 0) {
        fails.push(`0/${initSnap.thumbs.visibleTotal} visible thumbnails loaded`);
      }
      if (initSnap.thumbs.brokenNatural > 0) {
        fails.push(`broken thumbnails on initial screen: ${initSnap.thumbs.brokenNatural}`);
      }

      recordScenario("1_root_to_camera_uploads_initial_load", {
        rootReadyMs,
        rootTotalMs,
        navReadyMs,
        navTotalMs,
        firstListingMs,
        initialThumbsMs,
        rowCount: initSnap.rowCount,
        windowed: initSnap.windowed,
        thumbs: initSnap.thumbs,
      }, fails);
    }

    // =========================================================================
    // Scenario 2: Inline Batch Prefetch & Deep Thumbnail Scroll Stops (Dropbox)
    // =========================================================================
    {
      const fails = [];
      const prefetchBefore = telemetry.prefetchCalls.length;
      const thumbGetsBefore = telemetry.imageThumbGets.length;
      const stops = [0.17, 0.43, 0.69, 0.91];
      const stopMetrics = [];

      for (const frac of stops) {
        const prevRange = (await sampleBrowseDom(page)).visibleRange;
        const stopPrefetchIdx = telemetry.prefetchCalls.length;
        const stopGetsIdx = telemetry.imageThumbGets.length;
        await page.evaluate((f) => {
          const m = document.querySelector("main");
          m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * f);
        }, frac);
        await page.waitForFunction(
          (prev) => (document.body.dataset.browseVisibleRange || "") !== prev,
          prevRange,
          { timeout: 5000 }
        ).catch(() => {});
        const { elapsedMs, snap, timedOut } = await waitForVisibleThumbnails(page, {
          timeoutMs: opts.thumbTimeoutMs,
        });
        const stopPrefetches = telemetry.prefetchCalls.slice(stopPrefetchIdx);
        const stopGets = telemetry.imageThumbGets.slice(stopGetsIdx);
        const inlineDelivered = stopPrefetches.reduce((acc, p) => acc + p.inlineCount, 0);
        const maxPrefetchMs = stopPrefetches.reduce((acc, p) => Math.max(acc, p.elapsedMs), 0);
        stopMetrics.push({
          frac,
          elapsedMs,
          timedOut: !!timedOut,
          visibleRange: snap.visibleRange,
          visibleTotal: snap.thumbs.visibleTotal,
          visibleLoaded: snap.thumbs.visibleLoaded,
          visibleBlobLoaded: snap.thumbs.visibleBlobLoaded,
          brokenNatural: snap.thumbs.brokenNatural,
          prefetchCount: stopPrefetches.length,
          inlineDelivered,
          maxPrefetchMs,
          imageThumbGets: stopGets.length,
        });
        if (snap.visiblePlaceholders > 0) {
          fails.push(`stop ${frac}: ${snap.visiblePlaceholders} stuck placeholders`);
        }
        if (snap.thumbs.visibleTotal > 0 && snap.thumbs.visibleLoaded === 0) {
          fails.push(`stop ${frac}: 0/${snap.thumbs.visibleTotal} visible thumbnails loaded`);
        }
        if (snap.thumbs.brokenNatural > 0) {
          fails.push(`stop ${frac}: ${snap.thumbs.brokenNatural} broken thumbnails`);
        }
        if (maxPrefetchMs > 10000) {
          fails.push(`stop ${frac}: POST /thumbnails/prefetch took ${maxPrefetchMs}ms (>10s stall)`);
        }
      }

      const allPrefetches = telemetry.prefetchCalls.slice(prefetchBefore);
      const totalInline = allPrefetches.reduce((acc, p) => acc + p.inlineCount, 0);
      const totalThumbGets = telemetry.imageThumbGets.length - thumbGetsBefore;
      const allUsedIncludeData = allPrefetches.every((p) => p.includeData);

      if (allPrefetches.length > 0 && !allUsedIncludeData) {
        fails.push("one or more POST /thumbnails/prefetch requests omitted include_data=true");
      }
      if (allPrefetches.some((p) => p.supported) && totalInline === 0) {
        fails.push("supported POST /thumbnails/prefetch returned 0 inline thumbnails");
      }
      if (totalInline > 0 && totalThumbGets > Math.max(4, Math.ceil(totalInline * 0.25))) {
        fails.push(`excessive follow-up GET /thumbnail requests (${totalThumbGets}) despite ${totalInline} inline thumbnails`);
      }

      recordScenario("2_inline_batch_prefetch_and_deep_thumbnail_scroll", {
        prefetchCount: allPrefetches.length,
        allUsedIncludeData,
        totalInline,
        totalImageThumbGets: totalThumbGets,
        stops: stopMetrics,
      }, fails);
    }

    // =========================================================================
    // Scenario 3: GDrive Switch + Active Only Toggle + Mid-Scroll Paging
    // =========================================================================
    {
      const fails = [];
      const backendSelect = page.locator("#browse-backend-select");
      const availableBackends = (await backendSelect.count())
        ? await backendSelect.locator("option").evaluateAll((els) => els.map((e) => e.value))
        : [];
      const gdData = { availableBackends };

      if (availableBackends.includes("gdrive")) {
        const listingIdx0 = telemetry.listingResponses.length;
        const tGd0 = Date.now();
        await backendSelect.selectOption("gdrive");
        const gdReadyMs = await waitBrowseReady(page, { expectedBackend: "gdrive", timeoutMs: 30000 });
        const gdListingMs = telemetry.listingResponses.slice(listingIdx0).reduce((m, r) => Math.max(m, r.elapsedMs), 0);
        gdData.gdriveSwitchReadyMs = gdReadyMs;
        gdData.gdriveSwitchListingMs = gdListingMs;
        if (gdReadyMs > opts.gdriveSwitchBudgetMs) {
          fails.push(`gdrive switch took ${gdReadyMs}ms (budget ${opts.gdriveSwitchBudgetMs}ms; old stall was 14.58s)`);
        }

        const activeOnlyCb = page.locator('input[type="checkbox"][data-active-only], #browse-active-only, header input[type="checkbox"]').first();
        if (await activeOnlyCb.count()) {
          const listingIdx1 = telemetry.listingResponses.length;
          if (!(await activeOnlyCb.isChecked())) {
            await activeOnlyCb.click();
          }
          const activeOnlyReadyMs = await waitBrowseReady(page, { expectedBackend: "gdrive", timeoutMs: 30000 });
          const activeOnlyListingMs = telemetry.listingResponses.slice(listingIdx1).reduce((m, r) => Math.max(m, r.elapsedMs), 0);
          const { elapsedMs: gdThumbMs, snap: gdTopSnap } = await waitForVisibleThumbnails(page, {
            timeoutMs: opts.thumbTimeoutMs,
          });
          gdData.activeOnlyReadyMs = activeOnlyReadyMs;
          gdData.activeOnlyListingMs = activeOnlyListingMs;
          gdData.activeOnlyTopThumbsMs = gdThumbMs;
          gdData.activeOnlyRowCount = gdTopSnap.rowCount;
          gdData.activeOnlyWindowed = gdTopSnap.windowed;
          gdData.activeOnlyTopThumbs = gdTopSnap.thumbs;

          if (activeOnlyReadyMs > opts.gdriveSwitchBudgetMs) {
            fails.push(`gdrive Active-only toggle took ${activeOnlyReadyMs}ms (budget ${opts.gdriveSwitchBudgetMs}ms)`);
          }
          if (gdTopSnap.visiblePlaceholders > 0) {
            fails.push(`gdrive Active-only stuck placeholders at top: ${gdTopSnap.visiblePlaceholders}`);
          }
          if (gdTopSnap.thumbs.visibleTotal > 0 && gdTopSnap.thumbs.visibleLoaded === 0) {
            fails.push(`0/${gdTopSnap.thumbs.visibleTotal} GDrive Active-only thumbnails loaded`);
          }
          if (gdTopSnap.thumbs.brokenNatural > 0) {
            fails.push(`broken GDrive thumbnails at top: ${gdTopSnap.thumbs.brokenNatural}`);
          }

          // Immediately scrub to 40% while background SQLite materialization may still be running!
          await page.evaluate(() => {
            const m = document.querySelector("main");
            m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.40);
          });
          const { elapsedMs: gdMidMs, snap: gdMidSnap } = await waitForVisibleThumbnails(page, {
            timeoutMs: opts.thumbTimeoutMs,
          });
          gdData.activeOnlyMidScroll = {
            elapsedMs: gdMidMs,
            visibleRange: gdMidSnap.visibleRange,
            visiblePlaceholders: gdMidSnap.visiblePlaceholders,
            thumbs: gdMidSnap.thumbs,
          };
          if (gdMidSnap.visiblePlaceholders > 0) {
            fails.push(`gdrive Active-only stuck placeholders at 40% scroll: ${gdMidSnap.visiblePlaceholders}`);
          }
          if (gdMidSnap.thumbs.brokenNatural > 0) {
            fails.push(`broken GDrive thumbnails at 40%: ${gdMidSnap.thumbs.brokenNatural}`);
          }

          // Restore Active only OFF and switch back to dropbox.
          await activeOnlyCb.click();
          await waitBrowseReady(page, { expectedBackend: "gdrive", timeoutMs: 20000 });
        }

        const tDbx0 = Date.now();
        await backendSelect.selectOption("dropbox");
        await waitBrowseReady(page, { expectedBackend: "dropbox", timeoutMs: 25000 });
        gdData.backToDropboxMs = Date.now() - tDbx0;
      }

      recordScenario("3_gdrive_switch_active_only_and_midscroll", gdData, fails);
    }

    // =========================================================================
    // Scenario 4: Concurrent Photo Map + Fresh Uncached Thumbnail Regions
    // =========================================================================
    {
      const fails = [];
      const paneSelect = page.locator("#bottom-pane-mode");
      const pmData = { found: (await paneSelect.count()) > 0 };
      if (pmData.found) {
        const rangeBefore = telemetry.fileRangeRequests;
        await paneSelect.selectOption("photo-map");
        const minimized = await page.evaluate(() => {
          const p = document.querySelector("#bottom-pane, .bottom-pane");
          return !!(p && (p.classList.contains("is-minimized") || p.dataset.minimized === "1"));
        });
        if (minimized) {
          const restoreBtn = page.locator("#bottom-pane button[aria-label*='Restore'], #bottom-pane button[title*='Restore'], .bottom-pane-minimize").first();
          if (await restoreBtn.count()) await restoreBtn.click();
        }
        await sleep(1500);

        const regions = [];
        for (const frac of [0.29, 0.64]) {
          const pfIdx = telemetry.prefetchCalls.length;
          await page.evaluate((f) => {
            const m = document.querySelector("main");
            m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * f);
          }, frac);
          const { elapsedMs, snap, timedOut } = await waitForVisibleThumbnails(page, {
            timeoutMs: opts.thumbTimeoutMs,
          });
          const pfs = telemetry.prefetchCalls.slice(pfIdx);
          regions.push({
            frac,
            elapsedMs,
            timedOut: !!timedOut,
            visibleLoaded: snap.thumbs.visibleLoaded,
            visibleTotal: snap.thumbs.visibleTotal,
            brokenNatural: snap.thumbs.brokenNatural,
            inlineCount: pfs.reduce((a, p) => a + p.inlineCount, 0),
          });
          if (snap.visiblePlaceholders > 0) {
            fails.push(`Photo Map concurrent stop ${frac}: ${snap.visiblePlaceholders} stuck placeholders`);
          }
          if (snap.thumbs.visibleTotal > 0 && snap.thumbs.visibleLoaded === 0) {
            fails.push(`Photo Map concurrent stop ${frac}: 0/${snap.thumbs.visibleTotal} thumbnails loaded (socket starvation)`);
          }
          if (snap.thumbs.brokenNatural > 0) {
            fails.push(`Photo Map concurrent stop ${frac}: ${snap.thumbs.brokenNatural} broken thumbnails`);
          }
        }

        pmData.fileRangeRequestsDuringTest = telemetry.fileRangeRequests - rangeBefore;
        pmData.regions = regions;

        await paneSelect.selectOption("video-player");
        await sleep(350);
      }

      recordScenario("4_concurrent_photo_map_and_thumbnails", pmData, fails);
    }

    // =========================================================================
    // Scenario 5: Video Thumbnails Filter (.mp4 / .mov) Concurrency Check
    // =========================================================================
    {
      const fails = [];
      const toggleBtn = page.locator("#browse-filter-toggle, button:has-text('Show Filters')").first();
      const typeSelect = page.locator("#browse-filter-type");
      if (!(await typeSelect.isVisible()) && (await toggleBtn.count())) {
        await toggleBtn.click();
        await sleep(200);
      }

      const vidData = { exercised: false };
      if (await typeSelect.isVisible()) {
        const chosenExt = (await typeSelect.locator('option[value="mp4"]').count())
          ? "mp4"
          : (await typeSelect.locator('option[value="mov"]').count())
            ? "mov"
            : "";
        if (chosenExt) {
          vidData.exercised = true;
          vidData.ext = chosenExt;
          const vGetsBefore = telemetry.videoThumbGets.length;
          await typeSelect.selectOption(chosenExt);
          await page.waitForFunction(
            () => document.body.dataset.browseFilterActive === "1" && document.body.dataset.browseClient === "ready",
            null,
            { timeout: 15000 }
          );
          const { elapsedMs, snap } = await waitForVisibleThumbnails(page, {
            timeoutMs: Math.max(opts.thumbTimeoutMs, 15000),
            minFraction: 0.5,
          });
          const vGets = telemetry.videoThumbGets.slice(vGetsBefore);
          vidData.filteredRowCount = snap.filteredRowCount;
          vidData.elapsedMs = elapsedMs;
          vidData.videoThumbRequests = vGets.length;
          vidData.maxConcurrentVideoThumbs = telemetry.maxConcurrentVideoThumbs;
          vidData.thumbs = snap.thumbs;

          if (snap.visiblePlaceholders > 0) {
            fails.push(`video filter stuck placeholders: ${snap.visiblePlaceholders}`);
          }
          if (snap.thumbs.visibleTotal > 0 && snap.thumbs.visibleLoaded === 0) {
            fails.push(`0/${snap.thumbs.visibleTotal} visible .${chosenExt} video thumbnails loaded`);
          }
          if (snap.thumbs.brokenNatural > 0) {
            fails.push(`broken .${chosenExt} video thumbnails: ${snap.thumbs.brokenNatural}`);
          }

          const resetBtn = page.locator("#browse-filter-reset");
          if (await resetBtn.count()) {
            await resetBtn.click();
            await sleep(450);
            await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 20000 });
          }
        }
        const hideBtn = page.locator("#browse-filter-toggle, button:has-text('Hide Filters')").first();
        if (await hideBtn.count()) await hideBtn.click();
      }

      recordScenario("5_video_thumbnails_concurrency_and_render", vidData, fails);
    }

    // =========================================================================
    // Scenario 6: Shift+Refresh (`recursive=1`) Latency & Zero-Rebuild Check
    // =========================================================================
    {
      const fails = [];
      await page.evaluate(() => { document.querySelector("main").scrollTop = 0; });
      await sleep(450);
      const beforeShift = await sampleBrowseDom(page);
      const postsBefore = telemetry.refreshCachePosts.length;
      const tShift0 = Date.now();
      await page.locator("#refresh-cache").click({ modifiers: ["Shift"] });
      await page.waitForFunction(
        () => {
          const blocker = document.getElementById("refresh-blocker");
          const hidden = !blocker || blocker.classList.contains("hidden");
          return hidden && document.body.dataset.browseClient === "ready" && document.body.dataset.browseInPlaceRefresh !== "running";
        },
        null,
        { timeout: 30000 }
      );
      const shiftRefreshMs = Date.now() - tShift0;
      const afterShift = await sampleBrowseDom(page);
      const shiftPosts = telemetry.refreshCachePosts.slice(postsBefore);
      const sentRecursive = shiftPosts.some((p) => p.body.includes("recursive=1"));

      if (!sentRecursive) {
        fails.push("Shift+Click #refresh-cache did not send recursive=1 in POST /refresh-cache");
      }
      if (shiftRefreshMs > 8000) {
        fails.push(`Shift+Refresh took ${shiftRefreshMs}ms (>8000ms budget; old GIL-thrash stall was 54.7s)`);
      }
      if (afterShift.visiblePlaceholders > 0) {
        fails.push(`stuck placeholders after Shift+Refresh: ${afterShift.visiblePlaceholders}`);
      }

      recordScenario("6_shift_refresh_recursive_latency_and_reuse", {
        shiftRefreshMs,
        sentRecursive,
        revBefore: beforeShift.windowRevision,
        revAfter: afterShift.windowRevision,
        revPreserved: beforeShift.windowRevision === afterShift.windowRevision,
      }, fails);
    }

    // =========================================================================
    // Scenario 7: Mouse-Over Filename Hover Preview Latency & Rapid Sweep Check
    // =========================================================================
    {
      const fails = [];
      // Scroll to a deep uncached region (~22%) so hover previews hit real cold Dropbox thumbnails.
      await page.evaluate(() => {
        const m = document.querySelector("main");
        m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.22);
      });
      await sleep(700);
      await waitForVisibleThumbnails(page, { timeoutMs: opts.thumbTimeoutMs });

      const visibleImgLinks = await page.evaluate(() => {
        const m = document.querySelector("main");
        const mr = m.getBoundingClientRect();
        const links = Array.from(document.querySelectorAll("tbody tr[data-row-kind='file']:not([hidden]) a.name"));
        const out = [];
        for (const a of links) {
          const href = a.getAttribute("href") || "";
          if (!/\.(jpe?g|png|webp)\b/i.test(a.textContent || "")) continue;
          if (href.includes("source=local") || href.includes("backend=local")) continue;
          const r = a.getBoundingClientRect();
          if (r.top >= mr.top + 48 && r.bottom <= mr.bottom - 20) {
            out.push({
              name: (a.textContent || "").trim(),
              x: Math.round(r.left + Math.min(80, r.width * 0.4)),
              y: Math.round(r.top + r.height * 0.5),
            });
          }
          if (out.length >= 5) break;
        }
        return out;
      });

      const hoverData = { candidateCount: visibleImgLinks.length };
      if (visibleImgLinks.length >= 2) {
        const previewBefore = telemetry.previewThumbGets.length;
        const fileGetsBefore = telemetry.hoverFileGets.length;

        // 1) Sweep across intermediate rows faster than the 120ms hover debounce, then dwell on the target row.
        const sweepRows = visibleImgLinks.slice(0, -1);
        const targetRow = visibleImgLinks[visibleImgLinks.length - 1];
        for (const pt of sweepRows) {
          await page.mouse.move(pt.x, pt.y);
          await sleep(45);
        }
        const tHover0 = Date.now();
        await page.mouse.move(targetRow.x, targetRow.y);
        await page.waitForFunction(
          () => {
            const el = document.getElementById("browse-image-hover-preview");
            return !!el && !el.classList.contains("hidden") && el.dataset.state === "loaded";
          },
          null,
          { timeout: 10000 }
        );
        const coldHoverMs = Date.now() - tHover0;

        // Move away and verify preview hides.
        await page.mouse.move(5, 5);
        await page.waitForFunction(
          () => {
            const el = document.getElementById("browse-image-hover-preview");
            return !el || el.classList.contains("hidden");
          },
          null,
          { timeout: 3000 }
        );
        await sleep(250);

        // 2) Re-hover the exact same row -> should hit browser LRU blob cache near-instantly!
        const tRehover0 = Date.now();
        await page.mouse.move(targetRow.x, targetRow.y);
        await page.waitForFunction(
          () => {
            const el = document.getElementById("browse-image-hover-preview");
            return !!el && !el.classList.contains("hidden") && el.dataset.state === "loaded";
          },
          null,
          { timeout: 4000 }
        );
        const warmRehoverMs = Date.now() - tRehover0;
        await page.mouse.move(5, 5);

        const newPreviewGets = telemetry.previewThumbGets.slice(previewBefore);
        const newFileGets = telemetry.hoverFileGets.slice(fileGetsBefore);
        hoverData.targetName = targetRow.name;
        hoverData.sweptCount = sweepRows.length;
        hoverData.coldHoverMs = coldHoverMs;
        hoverData.warmRehoverMs = warmRehoverMs;
        hoverData.previewThumbGets = newPreviewGets.length;
        hoverData.fullFileGetsDuringHover = newFileGets.length;

        if (newPreviewGets.length === 0) {
          fails.push("hover preview did not request /thumbnail?...&mode=preview");
        }
        if (newPreviewGets.length > 2) {
          fails.push(`rapid sweep across ${sweepRows.length} rows fired ${newPreviewGets.length} preview requests (debounce failed)`);
        }
        if (newFileGets.length > 0) {
          fails.push(`hover preview fell back to ${newFileGets.length} full-size /file downloads`);
        }
        if (coldHoverMs > 6000) {
          fails.push(`cold hover preview took ${coldHoverMs}ms (>6000ms budget; old VFS dir-list stall was 16.7s)`);
        }
        if (warmRehoverMs > 1200) {
          fails.push(`re-hover preview took ${warmRehoverMs}ms (>1200ms budget; expected LRU cache hit)`);
        }
      } else {
        fails.push("insufficient visible remote raster image links to test hover preview");
      }

      recordScenario("7_hover_preview_latency_and_sweep_debounce", hoverData, fails);
    }

    // =========================================================================
    // Scenario 8: Post-Stress Quiet-Settle Soak & Global Safety/Error Audit
    // =========================================================================
    {
      const fails = [];
      const before = await sampleBrowseDom(page);
      const abortsBefore = telemetry.thumbAborted;
      const listingsBefore = telemetry.listingResponses.length;
      const errsBefore = telemetry.errors.length;

      await sleep(opts.soakMs);

      const after = await sampleBrowseDom(page);
      const deltaRefreshes = after.inPlaceRefreshCount - before.inPlaceRefreshCount;
      const deltaListings = telemetry.listingResponses.length - listingsBefore;
      const deltaAborts = telemetry.thumbAborted - abortsBefore;
      const deltaErrs = telemetry.errors.length - errsBefore;

      if (deltaRefreshes > 1) fails.push(`runaway in-place refresh loop: +${deltaRefreshes}`);
      if (deltaListings > 2) fails.push(`excessive idle listing requests during soak: +${deltaListings}`);
      if (deltaAborts > 4) fails.push(`thumbnail abort storm during soak: +${deltaAborts}`);
      if (after.visiblePlaceholders > 0) fails.push(`stuck visible placeholders after soak: ${after.visiblePlaceholders}`);
      if (after.thumbs.brokenNatural > 0) fails.push(`broken thumbnails after soak: ${after.thumbs.brokenNatural}`);
      if (deltaErrs > 0) fails.push(`errors during soak: +${deltaErrs}`);
      if (telemetry.readOnlyViolations.length > 0) fails.push(...telemetry.readOnlyViolations);
      if (telemetry.http5xx.length > 0) fails.push(`HTTP 5xx observed: ${JSON.stringify(telemetry.http5xx.slice(0, 5))}`);
      if (telemetry.errors.length > 0) fails.push(`JS/console errors (${telemetry.errors.length}): ${telemetry.errors.slice(0, 5).join("; ")}`);

      recordScenario("8_quiet_soak_and_global_audit", {
        soakMs: opts.soakMs,
        deltaRefreshes,
        deltaListings,
        deltaAborts,
        totalListingResponses: telemetry.listingResponses.length,
        totalPrefetchCalls: telemetry.prefetchCalls.length,
        totalImageThumbGets: telemetry.imageThumbGets.length,
        totalPreviewThumbGets: telemetry.previewThumbGets.length,
        totalVideoThumbGets: telemetry.videoThumbGets.length,
        maxConcurrentVideoThumbs: telemetry.maxConcurrentVideoThumbs,
        http5xxCount: telemetry.http5xx.length,
        errorCount: telemetry.errors.length,
        readOnlyViolations: telemetry.readOnlyViolations.length,
      }, fails);
    }
  } finally {
    if (ownPage && page) await page.close().catch(() => {});
    if (ownBrowser && browser) await browser.close().catch(() => {});
  }

  report.finishedAt = new Date().toISOString();
  report.summary = {
    totalScenarios: report.scenarios.length,
    passed: report.scenarios.filter((s) => s.status === "PASS").length,
    failed: report.scenarios.filter((s) => s.status === "FAIL").length,
    totalFailures: report.failures.length,
  };

  if (opts.jsonOut) {
    const outPath = path.resolve(opts.jsonOut);
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    fs.writeFileSync(outPath, JSON.stringify(report, null, 2), "utf8");
    console.log(`Saved JSON report to ${outPath}`);
  }

  console.log(`\nSummary: ${report.summary.passed}/${report.summary.totalScenarios} scenarios passed.`);
  if (report.failures.length > 0) {
    console.error("Failures:\n - " + report.failures.join("\n - "));
    process.exitCode = 1;
  }
}

runCameraUploadsPerfChaos(parseArgs(process.argv.slice(2))).catch((err) => {
  console.error("Fatal Camera Uploads perf chaos error:", err);
  process.exit(1);
});
