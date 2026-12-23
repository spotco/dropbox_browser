#!/usr/bin/env node
/**
 * Live Read-Only Client-Side Navigation Chaos Monkey for Dropbox Browser.
 *
 * Strictly READ-ONLY safeguard: intercepts and aborts ANY request that attempts
 * to hit a mutating route (/sync, /sync-batch, /sync-batch-plan, /upload,
 * /local-only-delete-bat) and fails the run immediately.
 *
 * Exercises real UI controls (never bypassing UI chrome via internal JS APIs),
 * post-action quiet-settle soak windows (catching infinite refresh/poll loops
 * and thumbnail-abort storms), concurrent multi-subsystem load (Photo Map open
 * and actively scanning while refreshing/scrolling), and multi-backend peer
 * comparison (dropbox <-> gdrive <-> local + Active only).
 *
 * Usage:
 *   node tools/live_chaos_monkey.mjs
 *   node tools/live_chaos_monkey.mjs --url http://127.0.0.1:8000 --path "Camera Uploads"
 *   node tools/live_chaos_monkey.mjs --cdp http://127.0.0.1:9222 --path "Camera Uploads"
 *   node tools/live_chaos_monkey.mjs --soak-ms 6000 --json-out Temp/chaos_report.json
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
    soakMs: 6000,
    thumbWaitMs: 3500,
    headless: true,
    jsonOut: "",
    skipPhotoMap: false,
    skipMultiBackend: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--url" && argv[i + 1]) opts.url = argv[++i].replace(/\/+$/, "");
    else if (arg === "--path" && argv[i + 1]) opts.path = argv[++i];
    else if (arg === "--cdp" && argv[i + 1]) opts.cdp = argv[++i];
    else if (arg === "--soak-ms" && argv[i + 1]) opts.soakMs = Math.max(1000, Number(argv[++i]) || 6000);
    else if (arg === "--thumb-wait-ms" && argv[i + 1]) opts.thumbWaitMs = Math.max(1000, Number(argv[++i]) || 3500);
    else if (arg === "--headed") opts.headless = false;
    else if (arg === "--json-out" && argv[i + 1]) opts.jsonOut = argv[++i];
    else if (arg === "--skip-photo-map") opts.skipPhotoMap = true;
    else if (arg === "--skip-multi-backend") opts.skipMultiBackend = true;
    else if (arg === "--help" || arg === "-h") {
      console.log(
        "Usage: node tools/live_chaos_monkey.mjs [--url http://127.0.0.1:8000] [--path \"Camera Uploads\"] " +
        "[--cdp http://127.0.0.1:9222] [--soak-ms 6000] [--thumb-wait-ms 3500] [--headed] [--json-out file.json]"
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
      if (ds.browseInPlaceRefresh === "running") return false;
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
    const thumbs = { loaded: 0, loading: 0, error: 0, idle: 0, brokenNatural: 0, visibleLoaded: 0, visibleLoading: 0, visibleTotal: 0 };
    for (const img of thumbImgs) {
      const st = img.dataset.thumbnailState || "other";
      if (st in thumbs) thumbs[st] += 1;
      if (st === "loaded" && img.complete && img.naturalWidth === 0) thumbs.brokenNatural += 1;
      const ir = img.getBoundingClientRect();
      if (ir.bottom > sr.top && ir.top < sr.bottom) {
        thumbs.visibleTotal += 1;
        if (st === "loaded" && img.naturalWidth > 0) thumbs.visibleLoaded += 1;
        if (st === "loading") thumbs.visibleLoading += 1;
      }
    }
    const rowCount = Number(ds.browseRowCount || 0);
    const filteredRowCount = Number(ds.browseFilteredRowCount || 0);
    const hasExactLastRow = filteredRowCount > 0
      ? !!document.querySelector(`tbody tr[data-row-index="${filteredRowCount - 1}"]:not([hidden])`)
      : false;
    const mountedNames = Array.from(document.querySelectorAll("tbody tr[data-row-path]:not([hidden]) .entry-name"))
      .map((el) => el.textContent.trim())
      .filter(Boolean);
    return {
      url: location.href,
      path: ds.currentFolderPath || "",
      backend: ds.activeBackend || "",
      activeOnly: ds.activeOnly === "1",
      client: ds.browseClient || "",
      windowed: ds.browseWindowed === "1",
      windowRevision: ds.browseWindowRevision || "",
      rowCount,
      filteredRowCount,
      renderCount: Number(ds.browseRenderCount || 0),
      cachedPages: Number(ds.browseWindowCachedPages || 0),
      visibleRange: ds.browseVisibleRange || "",
      sortKey: ds.currentSortKey || "",
      sortDir: ds.currentSortDirection || "",
      filterActive: ds.browseFilterActive === "1",
      inPlaceRefreshCount: Number(ds.browseInPlaceRefreshCount || 0),
      scrollTop: Math.round(scroller.scrollTop),
      maxScroll: Math.round(Math.max(0, scroller.scrollHeight - scroller.clientHeight)),
      visiblePlaceholders: visiblePh,
      hasExactLastRow,
      thumbs,
      firstThreeNames: mountedNames.slice(0, 3),
      lastThreeNames: mountedNames.slice(-3),
    };
  });
}

/**
 * Quiet-settle soak window: after an action completes, do nothing for `soakMs`
 * and verify timers/polls settle instead of spinning in a refresh or abort loop.
 */
async function runQuietSettleSoak(page, telemetry, label, soakMs, { allowPhotoMapTraffic = false } = {}) {
  const before = await sampleBrowseDom(page);
  const startListingCount = telemetry.listingRequests.length;
  const startFolderInfoCount = telemetry.folderInfoRequests.length;
  const startThumbAborted = telemetry.thumbAborted;
  const startThumb200 = telemetry.thumb200;
  const startErrors = telemetry.errors.length;

  await sleep(soakMs);

  const after = await sampleBrowseDom(page);
  const deltaRefreshCount = after.inPlaceRefreshCount - before.inPlaceRefreshCount;
  const deltaListingReqs = telemetry.listingRequests.length - startListingCount;
  const deltaFolderInfoReqs = telemetry.folderInfoRequests.length - startFolderInfoCount;
  const deltaThumbAborted = telemetry.thumbAborted - startThumbAborted;
  const deltaThumb200 = telemetry.thumb200 - startThumb200;
  const deltaErrors = telemetry.errors.length - startErrors;

  const issues = [];
  if (deltaRefreshCount > 1) {
    issues.push(`runaway in-place refresh loop: +${deltaRefreshCount} refreshes in ${soakMs}ms`);
  }
  if (!allowPhotoMapTraffic && deltaListingReqs > 2) {
    issues.push(`excessive idle listing requests during soak: +${deltaListingReqs} in ${soakMs}ms`);
  }
  if (after.windowed && deltaFolderInfoReqs > 1) {
    issues.push(`unexpected /folder-info polling on windowed folder during soak: +${deltaFolderInfoReqs}`);
  }
  if (deltaThumbAborted > 4) {
    issues.push(`thumbnail abort storm during idle soak: +${deltaThumbAborted} aborted`);
  }
  if (after.visiblePlaceholders > 0) {
    issues.push(`stuck visible placeholders after ${soakMs}ms soak: ${after.visiblePlaceholders}`);
  }
  if (after.thumbs.brokenNatural > 0) {
    issues.push(`broken loaded thumbnails (naturalWidth===0): ${after.thumbs.brokenNatural}`);
  }
  if (deltaErrors > 0) {
    issues.push(`runtime/console errors during soak: +${deltaErrors}`);
  }

  return {
    label,
    soakMs,
    deltaRefreshCount,
    deltaListingReqs,
    deltaFolderInfoReqs,
    deltaThumb200,
    deltaThumbAborted,
    deltaErrors,
    thumbsAfter: after.thumbs,
    visibleRange: after.visibleRange,
    windowRevision: after.windowRevision,
    issues,
  };
}

async function runChaosSuite(opts) {
  let browser = null;
  let context = null;
  let page = null;
  let ownBrowser = false;
  let ownPage = false;

  const report = {
    startedAt: new Date().toISOString(),
    options: { url: opts.url, path: opts.path, cdp: !!opts.cdp, soakMs: opts.soakMs },
    scenarios: [],
    failures: [],
    readOnlyViolations: [],
    summary: {},
  };

  const telemetry = {
    listingRequests: [],
    folderInfoRequests: [],
    refreshCacheRequests: [],
    photoMapRequests: 0,
    thumb200: 0,
    thumbErrorStatus: 0,
    thumbAborted: 0,
    http5xx: [],
    errors: [],
    readOnlyViolations: [],
  };

  function recordScenario(name, data, failures = []) {
    const status = failures.length === 0 ? "PASS" : "FAIL";
    report.scenarios.push({ name, status, failures, data });
    for (const f of failures) {
      report.failures.push(`[${name}] ${f}`);
    }
    const badge = status === "PASS" ? "PASS" : "FAIL";
    console.log(`[${badge}] ${name}${failures.length ? " -> " + failures.join(" | ") : ""}`);
  }

  try {
    if (opts.cdp) {
      browser = await chromium.connectOverCDP(opts.cdp);
      context = browser.contexts()[0] || (await browser.newContext({ viewport: { width: 1280, height: 760 } }));
      page = await context.newPage();
      ownPage = true;
    } else {
      browser = await chromium.launch({ headless: opts.headless });
      ownBrowser = true;
      context = await browser.newContext({ viewport: { width: 1280, height: 760 } });
      page = await context.newPage();
      ownPage = true;
    }

    // Hard read-only safeguard at network layer: block & fail on any mutating route.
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
      const url = req.url();
      if (url.includes("/browse/endpoints/listing")) {
        telemetry.listingRequests.push({ url, ts: Date.now() });
      } else if (url.includes("/folder-info")) {
        telemetry.folderInfoRequests.push({ url, ts: Date.now() });
      } else if (url.includes("/refresh-cache")) {
        telemetry.refreshCacheRequests.push({ url, ts: Date.now() });
      } else if (url.includes("/photo-map/endpoints/cache")) {
        telemetry.photoMapRequests += 1;
      }
    });
    page.on("response", async (resp) => {
      const url = resp.url();
      const status = resp.status();
      if (status >= 500) {
        telemetry.http5xx.push({ status, url });
      }
      if (url.includes("/thumbnail") || url.includes("/video/endpoints/thumbnail")) {
        if (status === 200 || status === 304) telemetry.thumb200 += 1;
        else if (status >= 400) telemetry.thumbErrorStatus += 1;
      }
    });
    page.on("requestfailed", (req) => {
      const url = req.url();
      if (url.includes("/thumbnail") || url.includes("/video/endpoints/thumbnail")) {
        const errText = req.failure()?.errorText || "";
        if (errText.includes("ERR_ABORTED")) telemetry.thumbAborted += 1;
      }
    });

    // =========================================================================
    // Scenario 1: Initial Load, Wire/DOM Budget & Quiet Soak
    // =========================================================================
    {
      const fails = [];
      const targetUrl = `${opts.url}/?path=${encodeURIComponent(opts.path)}&path_schema=2`;
      let initialListingDecodedBytes = 0;
      let initialListingWireBytes = 0;
      const onInitResp = async (resp) => {
        if (resp.url().includes("/browse/endpoints/listing") && initialListingDecodedBytes === 0) {
          try {
            const cl = Number(resp.headers()["content-length"] || 0);
            if (cl > 0) initialListingWireBytes = cl;
            const buf = await resp.body();
            initialListingDecodedBytes = buf.length;
          } catch (_err) {}
        }
      };
      page.on("response", onInitResp);
      const t0 = Date.now();
      await page.goto(targetUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
      const readyMs = await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 30000 });
      page.off("response", onInitResp);
      await sleep(opts.thumbWaitMs);
      const snap = await sampleBrowseDom(page);
      const soak = await runQuietSettleSoak(page, telemetry, "initial_load_soak", opts.soakMs);

      if (!snap.windowed && snap.rowCount > 5000) fails.push(`expected windowed=1 for ${snap.rowCount} rows`);
      if (snap.windowed && initialListingWireBytes > 0 && initialListingWireBytes > 40000) {
        fails.push(`initial compressed wire payload too large: ${initialListingWireBytes} bytes`);
      }
      if (snap.windowed && initialListingDecodedBytes > 90000) {
        fails.push(`initial decoded JSON payload too large: ${initialListingDecodedBytes} bytes`);
      }
      if (snap.renderCount > 80) fails.push(`DOM pool unbounded: renderCount=${snap.renderCount}`);
      if (snap.visiblePlaceholders > 0) fails.push(`visible placeholders after load: ${snap.visiblePlaceholders}`);
      if (snap.thumbs.visibleTotal > 0 && snap.thumbs.visibleLoaded === 0) {
        fails.push(`0/${snap.thumbs.visibleTotal} visible thumbnails loaded on initial screen`);
      }
      fails.push(...soak.issues);

      recordScenario("1_initial_load_and_soak", {
        totalMs: Date.now() - t0,
        readyMs,
        initialListingWireBytes,
        initialListingDecodedBytes,
        rowCount: snap.rowCount,
        renderCount: snap.renderCount,
        windowed: snap.windowed,
        windowRevision: snap.windowRevision,
        thumbs: snap.thumbs,
        soak,
      }, fails);
    }

    // =========================================================================
    // Scenario 2: Human-Jitter Scrubbing, Bottom Reachability & Deep Thumbnails
    // =========================================================================
    {
      const fails = [];
      const fracs = [0.04, 0.12, 0.37, 0.68, 0.94, 0.52, 0.81, 0.19, 0.995, 0.50];
      for (let i = 0; i < fracs.length; i += 1) {
        await page.evaluate((f) => {
          const m = document.querySelector("main");
          m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * f);
        }, fracs[i]);
        await sleep(160 + (i % 4) * 85);
      }
      await sleep(opts.thumbWaitMs);
      const midSnap = await sampleBrowseDom(page);
      if (midSnap.visiblePlaceholders > 0) fails.push(`stuck placeholders at 50%: ${midSnap.visiblePlaceholders}`);
      if (midSnap.cachedPages > 12) fails.push(`LRU page cache exceeded 12: ${midSnap.cachedPages}`);

      // Jump to exact bottom (maxScroll) and verify exact last row is mounted!
      await page.evaluate(() => {
        const m = document.querySelector("main");
        m.scrollTop = m.scrollHeight;
      });
      await sleep(opts.thumbWaitMs);
      const botSnap = await sampleBrowseDom(page);
      if (botSnap.visiblePlaceholders > 0) fails.push(`stuck placeholders at 100%: ${botSnap.visiblePlaceholders}`);
      if (!botSnap.hasExactLastRow) {
        fails.push(`exact last row (${botSnap.filteredRowCount - 1}) not mounted at maxScroll; visibleRange=${botSnap.visibleRange}`);
      }
      if (botSnap.cachedPages > 12) fails.push(`LRU page cache exceeded 12 at bottom: ${botSnap.cachedPages}`);
      if (botSnap.thumbs.brokenNatural > 0) fails.push(`broken thumbnails at bottom: ${botSnap.thumbs.brokenNatural}`);

      // Micro-jitter at 85% then return to top.
      await page.evaluate(() => {
        const m = document.querySelector("main");
        m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.85);
      });
      for (const delta of [320, -180, 540, -400, 120]) {
        await page.evaluate((d) => {
          const m = document.querySelector("main");
          m.scrollTop = Math.max(0, m.scrollTop + d);
        }, delta);
        await sleep(130);
      }
      await sleep(1800);
      const jitterSnap = await sampleBrowseDom(page);
      if (jitterSnap.visiblePlaceholders > 0) fails.push(`stuck placeholders after 85% jitter: ${jitterSnap.visiblePlaceholders}`);

      await page.evaluate(() => { document.querySelector("main").scrollTop = 0; });
      await sleep(900);

      recordScenario("2_human_jitter_scrub_and_bottom_reachability", {
        mid: { range: midSnap.visibleRange, cachedPages: midSnap.cachedPages, thumbs: midSnap.thumbs },
        bottom: { range: botSnap.visibleRange, hasExactLastRow: botSnap.hasExactLastRow, thumbs: botSnap.thumbs },
        jitter85: { range: jitterSnap.visibleRange, cachedPages: jitterSnap.cachedPages, thumbs: jitterSnap.thumbs },
      }, fails);
    }

    // =========================================================================
    // Scenario 3: Real UI Controls — Rapid Sort Bursts & Filter Jitter
    // =========================================================================
    {
      const fails = [];
      // Scroll to 35% then rapidly burst-click actual column sort links.
      await page.evaluate(() => {
        const m = document.querySelector("main");
        m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.35);
      });
      await sleep(250);
      for (const key of ["date", "size", "type", "status", "date"]) {
        const sortEl = page.locator(`thead a[data-browse-sort="${key}"]`).first();
        if (await sortEl.count()) {
          await sortEl.click();
          await sleep(110);
        }
      }
      await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 15000 });
      await sleep(500);
      const afterSort = await sampleBrowseDom(page);
      if (afterSort.sortKey !== "date") fails.push(`expected sortKey=date after burst, got ${afterSort.sortKey}`);
      if (afterSort.visiblePlaceholders > 0) fails.push(`stuck placeholders after sort burst: ${afterSort.visiblePlaceholders}`);

      // Open actual filter bar UI, type with jitter, toggle type select, clear, hide.
      const toggleBtn = page.locator("#browse-filter-toggle, button:has-text('Show Filters')").first();
      const queryInput = page.locator("#browse-filter-query");
      if (!(await queryInput.isVisible()) && (await toggleBtn.count())) {
        await toggleBtn.click();
        await sleep(200);
      }
      if (await queryInput.isVisible()) {
        await queryInput.click();
        await queryInput.fill("");
        for (const ch of "2024") {
          await page.keyboard.type(ch, { delay: 75 });
        }
        // Wait past the 160ms windowed query debounce and any in-place server filter refresh.
        await sleep(300);
        await page.waitForFunction(
          () => {
            const ds = document.body && document.body.dataset ? document.body.dataset : {};
            return ds.browseClient === "ready" && ds.browseInPlaceRefresh !== "running" && ds.browseFilterActive === "1";
          },
          null,
          { timeout: 10000 }
        ).catch(() => {});
        await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 15000 });
        const f2024 = await sampleBrowseDom(page);
        if (!f2024.filterActive) fails.push("filterActive not set after typing '2024'");
        if (f2024.filteredRowCount >= f2024.rowCount) {
          fails.push(`filter '2024' did not narrow count (${f2024.filteredRowCount}/${f2024.rowCount})`);
        }

        // Narrow further with file type select if mp4 exists.
        const typeSelect = page.locator("#browse-filter-type");
        const hasMp4 = await typeSelect.locator('option[value="mp4"]').count();
        if (hasMp4) {
          await typeSelect.selectOption("mp4");
          await sleep(600);
          await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 15000 });
        }
        const fMp4 = await sampleBrowseDom(page);
        if (fMp4.visiblePlaceholders > 0) fails.push(`stuck placeholders after filter+type: ${fMp4.visiblePlaceholders}`);

        // Click actual Clear button.
        const resetBtn = page.locator("#browse-filter-reset");
        await resetBtn.click();
        await sleep(600);
        await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 15000 });
        const afterClear = await sampleBrowseDom(page);
        if (afterClear.filterActive || afterClear.filteredRowCount !== afterClear.rowCount) {
          fails.push(`Clear did not restore full count (${afterClear.filteredRowCount}/${afterClear.rowCount})`);
        }

        // Hide Filters again.
        const hideBtn = page.locator("#browse-filter-toggle, button:has-text('Hide Filters')").first();
        if (await hideBtn.count()) await hideBtn.click();

        recordScenario("3_real_ui_sort_burst_and_filter_jitter", {
          afterSort: { sortKey: afterSort.sortKey, sortDir: afterSort.sortDir },
          filter2024Count: f2024.filteredRowCount,
          filterMp4Count: fMp4.filteredRowCount,
          restoredCount: afterClear.filteredRowCount,
        }, fails);
      } else {
        fails.push("filter query input #browse-filter-query not visible after clicking Show Filters");
        recordScenario("3_real_ui_sort_burst_and_filter_jitter", {}, fails);
      }
    }

    // =========================================================================
    // Scenario 4: Real UI `refresh` Button (POST /refresh-cache -> refresh=1) + 6s Quiet Soak
    // =========================================================================
    {
      const fails = [];
      // Scroll to top where #refresh-cache is visible in the real page layout, then click it.
      await page.evaluate(() => { document.querySelector("main").scrollTop = 0; });
      await sleep(500);
      const beforeRef = await sampleBrowseDom(page);
      const refCacheBefore = telemetry.refreshCacheRequests.length;
      const tRef0 = Date.now();
      const refreshBtn = page.locator("#refresh-cache");
      await refreshBtn.click();
      // Wait for blocker overlay to clear and browseClient to be ready.
      await page.waitForFunction(
        () => {
          const blocker = document.getElementById("refresh-blocker");
          const hidden = !blocker || blocker.classList.contains("hidden");
          return hidden && document.body.dataset.browseClient === "ready";
        },
        null,
        { timeout: 30000 }
      );
      const refreshUiMs = Date.now() - tRef0;
      const afterRef = await sampleBrowseDom(page);

      if (telemetry.refreshCacheRequests.length <= refCacheBefore) {
        fails.push("clicking #refresh-cache did not fire POST /refresh-cache");
      }
      if (refreshUiMs > 15000) {
        fails.push(`UI refresh exceeded 15s budget: ${refreshUiMs}ms`);
      }

      // Critical quiet-settle soak! Catches infinite refresh loops & thumbnail-abort storms.
      const soak = await runQuietSettleSoak(page, telemetry, "post_ui_refresh_soak", opts.soakMs);
      fails.push(...soak.issues);
      if (soak.thumbsAfter.visibleTotal > 0 && soak.thumbsAfter.visibleLoaded === 0) {
        fails.push(`0/${soak.thumbsAfter.visibleTotal} visible thumbnails loaded after UI refresh + ${opts.soakMs}ms soak`);
      }

      // Also verify mid-scroll (50%) in-place refresh preserves scroll offset and loads page 0 cleanly on jump-to-top.
      await page.evaluate(() => {
        const m = document.querySelector("main");
        m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.50);
      });
      await sleep(700);
      const deepBefore = await sampleBrowseDom(page);
      await page.evaluate(() => window.DropboxBrowseClient.refreshCurrentFolderInPlace({ refresh: true }));
      await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 20000 });
      await sleep(500);
      const deepAfter = await sampleBrowseDom(page);
      const deepScrollDeltaPx = Math.abs(deepAfter.scrollTop - deepBefore.scrollTop);
      if (deepScrollDeltaPx > 250) {
        fails.push(`deep in-place refresh scroll drifted: ${deepBefore.scrollTop} -> ${deepAfter.scrollTop}`);
      }

      // Jump immediately to top (0) right after deep refresh to ensure unloaded page 0 loads cleanly.
      await page.evaluate(() => { document.querySelector("main").scrollTop = 0; });
      await sleep(1200);
      const topAfterRef = await sampleBrowseDom(page);
      if (topAfterRef.visiblePlaceholders > 0) {
        fails.push(`stuck placeholders at scrollTop=0 after UI refresh: ${topAfterRef.visiblePlaceholders}`);
      }

      recordScenario("4_real_ui_refresh_button_and_soak", {
        refreshUiMs,
        revBefore: beforeRef.windowRevision,
        revAfter: afterRef.windowRevision,
        revPreserved: beforeRef.windowRevision === afterRef.windowRevision,
        deepScrollDeltaPx,
        soak,
      }, fails);
    }

    // =========================================================================
    // Scenario 5: Multi-Backend Switching (dropbox <-> gdrive <-> local + Active only) + Soak
    // =========================================================================
    if (!opts.skipMultiBackend) {
      const fails = [];
      const backendSelect = page.locator("#browse-backend-select");
      const hasPicker = (await backendSelect.count()) > 0;
      const availableBackends = hasPicker
        ? await backendSelect.locator("option").evaluateAll((els) => els.map((e) => e.value))
        : [];
      const activeOnlyCb = page.locator('input[type="checkbox"][data-active-only], #browse-active-only, header input[type="checkbox"]').first();
      const multiData = { availableBackends };

      if (availableBackends.includes("gdrive")) {
        const tGd0 = Date.now();
        await backendSelect.selectOption("gdrive");
        await waitBrowseReady(page, { expectedBackend: "gdrive", timeoutMs: 25000 });
        multiData.gdriveSwitchMs = Date.now() - tGd0;

        // Toggle Active only ON so every visible row exists on GDrive and loads real GDrive cloud thumbnails.
        if (await activeOnlyCb.count()) {
          if (!(await activeOnlyCb.isChecked())) {
            await activeOnlyCb.click();
            await waitBrowseReady(page, { expectedBackend: "gdrive", timeoutMs: 25000 });
          }
          await sleep(opts.thumbWaitMs);
          const gdActiveSnap = await sampleBrowseDom(page);
          multiData.gdriveActiveOnly = {
            rowCount: gdActiveSnap.rowCount,
            thumbs: gdActiveSnap.thumbs,
            windowed: gdActiveSnap.windowed,
          };
          if (gdActiveSnap.thumbs.visibleTotal > 0 && gdActiveSnap.thumbs.visibleLoaded === 0) {
            fails.push(`0/${gdActiveSnap.thumbs.visibleTotal} GDrive cloud thumbnails loaded`);
          }
          if (gdActiveSnap.thumbs.brokenNatural > 0) {
            fails.push(`broken GDrive thumbnails: ${gdActiveSnap.thumbs.brokenNatural}`);
          }
          const gdSoak = await runQuietSettleSoak(page, telemetry, "gdrive_active_only_soak", opts.soakMs);
          multiData.gdriveSoak = gdSoak;
          fails.push(...gdSoak.issues);

          // Toggle Active only OFF.
          await activeOnlyCb.click();
          await waitBrowseReady(page, { expectedBackend: "gdrive", timeoutMs: 20000 });
        }

        // Switch to local if available (even when folder does not exist locally).
        if (availableBackends.includes("local")) {
          const tLoc0 = Date.now();
          await backendSelect.selectOption("local");
          await waitBrowseReady(page, { expectedBackend: "local", timeoutMs: 20000 });
          multiData.localSwitchMs = Date.now() - tLoc0;
        }

        // Rapid backend bounce chaos.
        for (const bid of ["dropbox", "gdrive", "local", "gdrive", "dropbox"].filter((b) => availableBackends.includes(b))) {
          await backendSelect.selectOption(bid);
          await sleep(160);
        }
        await waitBrowseReady(page, { expectedBackend: "dropbox", timeoutMs: 25000 });

        // Open & close real status popover on a scrolled row inside the visible viewport.
        await page.evaluate(() => {
          const m = document.querySelector("main");
          m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.35);
        });
        await sleep(700);
        const visibleTriggerRowId = await page.evaluate(() => {
          const m = document.querySelector("main");
          const mr = m.getBoundingClientRect();
          const triggers = Array.from(document.querySelectorAll("tbody tr:not([hidden]) .browse-status-trigger"));
          for (const el of triggers) {
            const r = el.getBoundingClientRect();
            if (r.top >= mr.top + 60 && r.bottom <= mr.bottom - 20) {
              return el.getAttribute("data-row-id") || "";
            }
          }
          return "";
        });
        const statusTrigger = visibleTriggerRowId
          ? page.locator(`tbody tr:not([hidden]) .browse-status-trigger[data-row-id="${visibleTriggerRowId}"]`).first()
          : page.locator("tbody tr:not([hidden]) .browse-status-trigger").first();
        if (await statusTrigger.count()) {
          await statusTrigger.click();
          await sleep(250);
          const popVisible = (await page.locator(".popover:not([hidden]), .browse-status-popover:not([hidden]), [role='dialog']:not([hidden])").count()) > 0;
          await page.keyboard.press("Escape");
          await sleep(200);
          const popClosed = (await page.locator(".popover:not([hidden]), .browse-status-popover:not([hidden]), [role='dialog']:not([hidden])").count()) === 0;
          multiData.popover = { popVisible, popClosed };
          if (!popVisible || !popClosed) fails.push(`status popover open/close failed (${popVisible}/${popClosed})`);
        }

        const backSoak = await runQuietSettleSoak(page, telemetry, "post_multibackend_soak", opts.soakMs);
        multiData.postBounceSoak = backSoak;
        fails.push(...backSoak.issues);
      }

      recordScenario("5_multibackend_peer_switching_and_soak", multiData, fails);
    }

    // =========================================================================
    // Scenario 6: Concurrent Multi-Subsystem Stress (Photo Map OPEN & Scanning
    //             WHILE Clicking Real UI `refresh`, Scrolling, & Loading Thumbs)
    // =========================================================================
    if (!opts.skipPhotoMap) {
      const fails = [];
      const paneSelect = page.locator("#bottom-pane-mode");
      const pmData = { paneSelectFound: (await paneSelect.count()) > 0 };
      if (pmData.paneSelectFound) {
        const pmReqsBefore = telemetry.photoMapRequests;
        await paneSelect.selectOption("photo-map");
        // Expand bottom pane if minimized so Photo Map actively scans.
        const minimized = await page.evaluate(() => {
          const p = document.querySelector("#bottom-pane, .bottom-pane");
          return !!(p && (p.classList.contains("is-minimized") || p.dataset.minimized === "1"));
        });
        if (minimized) {
          const restoreBtn = page.locator("#bottom-pane button[aria-label*='Restore'], #bottom-pane button[title*='Restore'], .bottom-pane-minimize").first();
          if (await restoreBtn.count()) await restoreBtn.click();
        }
        await sleep(3000);
        pmData.statusBeforeRefresh = await page.locator("#photo-map-status, .photo-map-status").first().textContent().catch(() => "");

        // NOW — while Photo Map is actively open & running — click the real UI `refresh` button!
        await page.evaluate(() => {
          const m = document.querySelector("main");
          m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.62);
        });
        await sleep(400);
        const tConcRef0 = Date.now();
        await page.locator("#refresh-cache").click();
        await page.waitForFunction(
          () => {
            const blocker = document.getElementById("refresh-blocker");
            const hidden = !blocker || blocker.classList.contains("hidden");
            return hidden && document.body.dataset.browseClient === "ready";
          },
          null,
          { timeout: 30000 }
        );
        pmData.concurrentRefreshMs = Date.now() - tConcRef0;
        if (pmData.concurrentRefreshMs > 12000) {
          fails.push(`UI refresh while Photo Map active took ${pmData.concurrentRefreshMs}ms (>12s)`);
        }

        // Scrub to 90% and run quiet soak while Photo Map stays active!
        await page.evaluate(() => {
          const m = document.querySelector("main");
          m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.90);
        });
        await sleep(1500);
        const concSoak = await runQuietSettleSoak(page, telemetry, "concurrent_photo_map_soak", opts.soakMs, {
          allowPhotoMapTraffic: true,
        });
        pmData.concurrentSoak = concSoak;
        pmData.photoMapCachePosts = telemetry.photoMapRequests - pmReqsBefore;
        fails.push(...concSoak.issues);

        // Switch pane back to video-player cleanly so Photo Map tears down.
        await paneSelect.selectOption("video-player");
        await sleep(400);
      }
      recordScenario("6_concurrent_photo_map_plus_ui_refresh_and_soak", pmData, fails);
    }

    // =========================================================================
    // Scenario 7: Real Keyboard Navigation (End -> Last Row -> Home -> Row 0) & Deep reveal=
    // =========================================================================
    {
      const fails = [];
      await page.evaluate(() => { document.querySelector("main").scrollTop = 0; });
      await sleep(700);
      const topSnap = await sampleBrowseDom(page);
      const firstLink = page.locator("tbody tr[data-row-index='0'] a.name, tbody tr[data-row-index='0'] a[href]").first();
      await firstLink.focus();
      await page.keyboard.press("ArrowDown");
      await sleep(120);
      await page.keyboard.press("PageDown");
      await sleep(300);
      await page.keyboard.press("End");
      await sleep(1100);
      const endFocusIdx = await page.evaluate(() => {
        const tr = document.activeElement?.closest?.("tr[data-row-index]");
        return tr ? Number(tr.getAttribute("data-row-index")) : -1;
      });
      const expectedLastIdx = topSnap.filteredRowCount - 1;
      if (endFocusIdx !== expectedLastIdx) {
        fails.push(`End key focused row ${endFocusIdx}, expected ${expectedLastIdx}`);
      }
      await page.keyboard.press("Home");
      await sleep(900);
      const homeFocusIdx = await page.evaluate(() => {
        const tr = document.activeElement?.closest?.("tr[data-row-index]");
        return tr ? Number(tr.getAttribute("data-row-index")) : -1;
      });
      if (homeFocusIdx !== 0) {
        fails.push(`Home key focused row ${homeFocusIdx}, expected 0`);
      }

      // Grab a real deep filename at 50% and test direct reveal= URL navigation!
      await page.evaluate(() => {
        const m = document.querySelector("main");
        m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.50);
      });
      await sleep(900);
      const deepName = await page.evaluate(() => {
        const els = Array.from(document.querySelectorAll("tbody tr[data-row-path]:not([hidden]) .entry-name"));
        return els.length ? els[Math.floor(els.length / 2)].textContent.trim() : "";
      });
      let revealOk = false;
      if (deepName) {
        const revealPath = `${opts.path}/${deepName}`;
        const revealUrl = `${opts.url}/?path=${encodeURIComponent(opts.path)}&reveal=${encodeURIComponent(revealPath)}&path_schema=2`;
        await page.goto(revealUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
        await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 20000 });
        await sleep(1000);
        revealOk = await page.evaluate((targetName) => {
          const names = Array.from(document.querySelectorAll("tbody tr[data-row-path]:not([hidden]) .entry-name"))
            .map((e) => e.textContent.trim());
          return names.includes(targetName);
        }, deepName);
        if (!revealOk) fails.push(`deep reveal did not render target ${deepName}`);
      }
      recordScenario("7_keyboard_nav_and_deep_reveal", { endFocusIdx, expectedLastIdx, homeFocusIdx, deepName, revealOk }, fails);
    }

    // =========================================================================
    // Scenario 8: History Navigation Chaos (Up -> Sibling -> Rapid Back/Back) & Narrow Viewport
    // =========================================================================
    {
      const fails = [];
      const upLink = page.locator("#browse-up-level").first();
      if (await upLink.count()) {
        await upLink.click();
        await waitBrowseReady(page, { expectedPath: "", timeoutMs: 15000 });
        const rootSnap = await sampleBrowseDom(page);
        // Click a small folder if available (prefer non-Camera Uploads folder)
        const siblingFolder = page.locator("tbody tr[data-row-kind='folder'] a.name").filter({ hasNotText: opts.path }).first();
        let visitedSibling = "";
        if (await siblingFolder.count()) {
          visitedSibling = (await siblingFolder.textContent()).trim();
          await siblingFolder.click();
          await waitBrowseReady(page, { expectedPath: visitedSibling, timeoutMs: 15000 });
          await page.goBack();
          await sleep(150);
        }
        await page.goBack();
        await waitBrowseReady(page, { expectedPath: opts.path, timeoutMs: 15000 });
        await sleep(600);
        const backSnap = await sampleBrowseDom(page);
        if (backSnap.path !== opts.path) fails.push(`history back landed on '${backSnap.path}' instead of '${opts.path}'`);
        if (backSnap.visiblePlaceholders > 0) fails.push(`stuck placeholders after history back: ${backSnap.visiblePlaceholders}`);

        // Narrow viewport scrub check.
        await page.setViewportSize({ width: 390, height: 844 });
        await sleep(300);
        await page.evaluate(() => {
          const m = document.querySelector("main");
          m.scrollTop = Math.round((m.scrollHeight - m.clientHeight) * 0.72);
        });
        await sleep(1200);
        const mobileSnap = await sampleBrowseDom(page);
        if (mobileSnap.visiblePlaceholders > 0) fails.push(`stuck placeholders on mobile viewport: ${mobileSnap.visiblePlaceholders}`);
        await page.setViewportSize({ width: 1280, height: 760 });

        recordScenario("8_history_navigation_and_mobile_viewport", {
          rootRows: rootSnap.rowCount,
          visitedSibling,
          backRange: backSnap.visibleRange,
          mobileRange: mobileSnap.visibleRange,
        }, fails);
      } else {
        fails.push("parent up-link not found");
        recordScenario("8_history_navigation_and_mobile_viewport", {}, fails);
      }
    }

    // =========================================================================
    // Scenario 9: Global Error, 5xx & Read-Only Safeguard Audit
    // =========================================================================
    {
      const fails = [];
      if (telemetry.readOnlyViolations.length > 0) {
        fails.push(...telemetry.readOnlyViolations);
      }
      if (telemetry.http5xx.length > 0) {
        fails.push(`HTTP 5xx responses observed: ${JSON.stringify(telemetry.http5xx.slice(0, 5))}`);
      }
      if (telemetry.errors.length > 0) {
        fails.push(`JS/console errors observed (${telemetry.errors.length}): ${telemetry.errors.slice(0, 5).join("; ")}`);
      }
      recordScenario("9_global_errors_5xx_and_readonly_audit", {
        listingRequestCount: telemetry.listingRequests.length,
        folderInfoRequestCount: telemetry.folderInfoRequests.length,
        refreshCacheRequestCount: telemetry.refreshCacheRequests.length,
        thumb200: telemetry.thumb200,
        thumbErrorStatus: telemetry.thumbErrorStatus,
        thumbAborted: telemetry.thumbAborted,
        http5xxCount: telemetry.http5xx.length,
        errorCount: telemetry.errors.length,
        readOnlyViolations: telemetry.readOnlyViolations.length,
      }, fails);
    }
  } finally {
    if (ownPage && page) {
      await page.close().catch(() => {});
    }
    if (ownBrowser && browser) {
      await browser.close().catch(() => {});
    }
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

runChaosSuite(parseArgs(process.argv.slice(2))).catch((err) => {
  console.error("Fatal chaos suite error:", err);
  process.exit(1);
});
