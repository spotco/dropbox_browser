#!/usr/bin/env node
/**
 * Live Read-Only Video Player Chaos Monkey for Dropbox Browser.
 *
 * Strictly READ-ONLY safeguard: intercepts and aborts ANY request attempting
 * to hit a mutating route (/sync, /sync-batch, /sync-batch-plan, /upload,
 * /local-only-delete-bat, /playlists/sync-push) and fails the run immediately.
 *
 * Interaction Principles (Human Speed & Obvious UI Actions):
 *   - All interactions run at realistic human pacing (deliberate pauses between
 *     clicks, human keystroke typing cadence, and real watch windows between
 *     track/seek actions).
 *   - Every action drives visible UI controls the way a human does: hovering
 *     #video-playback-stage to reveal controls before normal clicks (no force
 *     hit-test bypasses), clicking real pointer coordinates on
 *     #video-progress-slider (no synthetic slider DOM event dispatch), typing
 *     into visible inputs, and selecting dropdowns.
 *
 * Documents and verifies real-world user video player workflows:
 *   1. Open Video Player on gdrive anime folder, load recursive library, expand
 *      folders, and queue a multi-episode playlist via real context-menu clicks.
 *   2. Enable Force ASS Burn-In (target default path), start cold playback,
 *      watch 5s of real video decoding, verify trimmed probe waterfall (no
 *      redundant HEAD /file before /probe), and verify zero WebVTT storm.
 *   3. Human-speed transport (+15s / -15s) and real pointer scrubbing on the
 *      progress slider (OP skip + mid-episode jumps), verifying clean session
 *      teardown, cached burn-in seek speed, and smooth playback recovery.
 *   4. Dual-audio switching, subtitle track switching (Off -> PGS -> ASS), and
 *      live Subtitle Style typing/apply/reset (font size, background box).
 *   5. Human-paced Next/Previous episode browsing (Next -> Next -> Prev),
 *      verifying clean transitions and final-track consistency.
 *   6. Space play/pause shortcut (with text-input exemption), full-window
 *      toggle, and mobile portrait viewport (390x844) layout + real pointer seek.
 *   7. WebVTT sidecar opt-out path toggle + restore to forced burn-in.
 *   8. Mobile/iPhone Virtual VOD (virtual_vod=1) with WebVTT sidecar subtitles:
 *      verifies playsInline, circular loading spinner, non-native progress bar
 *      reflects real encoded window (not 100% VOD seekable), human pointer scrub
 *      far past the 0–300s subtitle window (paused + playing) dismisses "Waiting
 *      for subtitles" cleanly without hanging, backward scrub updates progress
 *      bar, and zero session leak on close.
 *   9. Debug Clear Cache, bottom-pane switching teardown, quiet-settle soak,
 *      recovery playback, and server session leak audit (session_count === 0).
 *  10. Global audit: zero JS errors, zero HTTP 5xx, zero read-only violations.
 *
 * Usage:
 *   node tools/live_chaos_video_player.mjs --url http://127.0.0.1:8000 --backend gdrive --path "anime/[bonkai77] Eureka Seven [BD-1080p] [DUAL-AUDIO] [x265] [HEVC] [AAC] [10bit] {FILTERED}"
 *   node tools/live_chaos_video_player.mjs --url http://127.0.0.1:8000 --backend gdrive --path "anime" --soak-ms 5000 --json-out Temp/video_chaos_report.json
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
  "/video/endpoints/playlists/sync-push",
  "/music/endpoints/playlists/sync-push",
];

function parseArgs(argv) {
  const opts = {
    url: "http://127.0.0.1:8000",
    backend: "gdrive",
    path: "anime/[bonkai77] Eureka Seven [BD-1080p] [DUAL-AUDIO] [x265] [HEVC] [AAC] [10bit] {FILTERED}",
    cdp: "",
    soakMs: 5000,
    playTimeoutMs: 45000,
    headless: true,
    jsonOut: "",
    maxEpisodes: 4,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--url" && argv[i + 1]) opts.url = argv[++i].replace(/\/+$/, "");
    else if (arg === "--backend" && argv[i + 1]) opts.backend = argv[++i];
    else if (arg === "--path" && argv[i + 1]) opts.path = argv[++i];
    else if (arg === "--cdp" && argv[i + 1]) opts.cdp = argv[++i];
    else if (arg === "--soak-ms" && argv[i + 1]) opts.soakMs = Math.max(1000, Number(argv[++i]) || 5000);
    else if (arg === "--play-timeout-ms" && argv[i + 1]) opts.playTimeoutMs = Math.max(5000, Number(argv[++i]) || 45000);
    else if (arg === "--max-episodes" && argv[i + 1]) opts.maxEpisodes = Math.max(2, Number(argv[++i]) || 4);
    else if (arg === "--headed") opts.headless = false;
    else if (arg === "--json-out" && argv[i + 1]) opts.jsonOut = argv[++i];
    else if (arg === "--help" || arg === "-h") {
      console.log(
        "Usage: node tools/live_chaos_video_player.mjs [--url http://127.0.0.1:8000] " +
        "[--backend gdrive] [--path \"anime/...\"] [--cdp http://127.0.0.1:9222] " +
        "[--soak-ms 5000] [--play-timeout-ms 45000] [--headed] [--json-out file.json]"
      );
      process.exit(0);
    }
  }
  return opts;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// Human interaction pacing constants (all actions run at realistic human speed).
const HUMAN_BRIEF_MS = 650;
const HUMAN_THINK_MS = 1100;
const HUMAN_SKIP_PACE_MS = 1600;
const HUMAN_WATCH_MS = 2500;
const HUMAN_TYPE_DELAY_MS = 95;

async function humanPause(ms = HUMAN_THINK_MS) {
  await sleep(ms);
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

async function waitBrowseReady(page, { timeoutMs = 30000 } = {}) {
  const started = Date.now();
  await page.waitForFunction(
    () => (document.body?.dataset?.browseClient || "") === "ready",
    null,
    { timeout: timeoutMs }
  );
  return Date.now() - started;
}

async function revealVideoControls(page) {
  const stage = page.locator("#video-playback-stage");
  // Align the bottom of #video-playback-stage into view so #video-controls-overlay is 100% inside the visible pane/viewport.
  await stage.evaluate((el) => {
    el.scrollIntoView({ block: "end", inline: "nearest" });
  });
  await sleep(150);
  const vp = page.viewportSize() || { width: 1280, height: 800 };
  const box = await stage.boundingBox();
  if (box) {
    const visTop = Math.max(0, box.y);
    const visBottom = Math.min(vp.height - 2, box.y + box.height);
    const visLeft = Math.max(0, box.x);
    const visRight = Math.min(vp.width - 2, box.x + box.width);
    const midY = visTop + Math.max(10, (visBottom - visTop) * 0.55);
    const x1 = visLeft + (visRight - visLeft) * 0.42;
    const x2 = visLeft + (visRight - visLeft) * 0.52;
    // Two distinct points inside the visible portion of the stage so controlsPointerMoveIsSignificant always triggers.
    await page.mouse.move(x1, midY, { steps: 4 });
    await page.mouse.move(x2, midY + 4, { steps: 4 });
  } else {
    await stage.hover({ timeout: 5000 });
  }
  await page.locator("#video-controls-overlay").waitFor({ state: "visible", timeout: 5000 });
  await sleep(200);
}

async function clickVideoControl(page, selector) {
  await revealVideoControls(page);
  const loc = page.locator(selector);
  await loc.waitFor({ state: "visible", timeout: 8000 });
  const box = await loc.boundingBox();
  if (box && box.width > 0 && box.height > 0) {
    await page.mouse.move(box.x + box.width * 0.5, box.y + box.height * 0.5, { steps: 4 });
    await sleep(80);
  }
  // Real Playwright click verifies hit-target & visibility without force bypasses.
  await loc.click({ timeout: 10000 });
}

async function typeIntoInputHuman(page, selector, text) {
  const input = page.locator(selector);
  await input.scrollIntoViewIfNeeded();
  await input.click();
  await sleep(200);
  await page.keyboard.press("ControlOrMeta+a");
  await page.keyboard.press("Backspace");
  await sleep(150);
  await page.keyboard.type(String(text), { delay: HUMAN_TYPE_DELAY_MS });
  await sleep(250);
}

async function clickProgressSliderAtSeconds(page, targetSeconds) {
  await revealVideoControls(page);
  const slider = page.locator("#video-progress-slider");
  await slider.waitFor({ state: "visible", timeout: 8000 });
  const sliderInfo = await slider.evaluate((el) => ({
    disabled: Boolean(el.disabled),
    min: Number(el.min) || 0,
    max: Number(el.max) || 0,
  }));
  if (sliderInfo.disabled || sliderInfo.max <= sliderInfo.min) {
    return null;
  }
  const clamped = Math.max(sliderInfo.min, Math.min(sliderInfo.max - 5, targetSeconds));
  const frac = Math.max(0.02, Math.min(0.98, (clamped - sliderInfo.min) / (sliderInfo.max - sliderInfo.min)));
  const box = await slider.boundingBox();
  if (!box || box.width <= 4) {
    throw new Error("video progress slider bounding box unavailable for human pointer click");
  }
  // Account for standard range input thumb inset (~7px on each side)
  const inset = Math.min(8, box.width * 0.03);
  const usableWidth = Math.max(1, box.width - inset * 2);
  const clickX = box.x + inset + usableWidth * frac;
  const clickY = box.y + box.height * 0.5;
  await page.mouse.move(clickX, clickY, { steps: 6 });
  await sleep(120);
  await page.mouse.click(clickX, clickY);
  return clamped;
}

async function sampleVideoState(page) {
  return page.evaluate(() => {
    const video = document.getElementById("video-player-media");
    const stage = document.getElementById("video-playback-stage");
    const loading = document.getElementById("video-loading-overlay");
    const subBanner = document.getElementById("video-subtitle-status-banner");
    const titleEl = document.getElementById("video-current-title");
    const statusEl = document.getElementById("video-player-status");
    const elapsedEl = document.getElementById("video-elapsed-time");
    const totalEl = document.getElementById("video-total-time");
    const slider = document.getElementById("video-progress-slider");
    const audioSel = document.getElementById("video-audio-track");
    const subSel = document.getElementById("video-subtitle-track");
    const forceBurnEl = document.getElementById("video-subtitle-force-burnin");
    const subOverlay = document.getElementById("video-subtitle-overlay");
    const debugMeta = document.getElementById("video-debug-meta");
    const playlistRows = Array.from(document.querySelectorAll("#video-playlist-list .music-playlist-row"));
    const activeRow = document.querySelector("#video-playlist-list .music-playlist-row.is-active, #video-playlist-list .music-playlist-row[aria-current='true']");
    return {
      title: (titleEl?.textContent || "").trim(),
      status: (statusEl?.textContent || "").trim(),
      elapsedText: (elapsedEl?.textContent || "").trim(),
      totalText: (totalEl?.textContent || "").trim(),
      sliderValue: slider ? Number(slider.value) : 0,
      sliderMax: slider ? Number(slider.max) : 0,
      sliderDisabled: slider ? Boolean(slider.disabled) : true,
      loadingState: stage?.dataset?.loadingState || "",
      loadingVisible: Boolean(loading && !loading.hidden && !loading.classList.contains("hidden")),
      subBannerVisible: Boolean(subBanner && !subBanner.hidden && !subBanner.classList.contains("hidden")),
      subOverlayVisible: Boolean(subOverlay && !subOverlay.hidden && !subOverlay.classList.contains("hidden")),
      videoHidden: Boolean(!video || video.hidden || video.classList.contains("hidden")),
      readyState: video ? video.readyState : 0,
      paused: video ? video.paused : true,
      ended: video ? video.ended : false,
      currentTime: video ? Number(video.currentTime || 0) : 0,
      bufferedEnd: (video && video.buffered && video.buffered.length > 0)
        ? Number(video.buffered.end(video.buffered.length - 1))
        : 0,
      duration: video && Number.isFinite(video.duration) ? Number(video.duration) : 0,
      videoWidth: video ? video.videoWidth : 0,
      videoHeight: video ? video.videoHeight : 0,
      mediaError: video && video.error ? { code: video.error.code, message: video.error.message } : null,
      audioOptions: audioSel ? Array.from(audioSel.options).map((o) => ({ value: o.value, label: o.textContent.trim(), selected: o.selected })) : [],
      subOptions: subSel ? Array.from(subSel.options).map((o) => ({ value: o.value, label: o.textContent.trim(), selected: o.selected })) : [],
      forceBurnChecked: Boolean(forceBurnEl && forceBurnEl.checked),
      debugMeta: (debugMeta?.textContent || "").trim(),
      playlistCount: playlistRows.length,
      activeRowText: (activeRow?.textContent || "").trim(),
      horizontalOverflowPx: Math.max(0, document.documentElement.scrollWidth - window.innerWidth),
    };
  });
}

async function waitForVideoDecoding(page, { timeoutMs = 45000, minAdvanceSec = 0.6 } = {}) {
  const started = Date.now();
  // First wait until readyState >= 2 and videoWidth > 0 and loading overlay hides
  await page.waitForFunction(
    () => {
      const v = document.getElementById("video-player-media");
      const loading = document.getElementById("video-loading-overlay");
      const loadingHidden = !loading || loading.hidden || loading.classList.contains("hidden");
      return Boolean(v && !v.hidden && v.readyState >= 2 && v.videoWidth > 0 && loadingHidden);
    },
    null,
    { timeout: timeoutMs }
  );
  const readyMs = Date.now() - started;

  // Ensure playback is running (click real play button if autoplay was paused)
  const initialState = await sampleVideoState(page);
  if (initialState.paused) {
    const playBtn = page.locator("#video-play-toggle");
    if (await playBtn.isEnabled()) {
      await clickVideoControl(page, "#video-play-toggle");
    }
  }
  const baseTime = (await sampleVideoState(page)).currentTime;
  const remainingMs = Math.max(5000, timeoutMs - (Date.now() - started));
  await page.waitForFunction(
    ({ base, minAdv }) => {
      const v = document.getElementById("video-player-media");
      return Boolean(v && !v.paused && Number(v.currentTime || 0) >= base + minAdv);
    },
    { base: baseTime, minAdv: minAdvanceSec },
    { timeout: remainingMs }
  );
  const state = await sampleVideoState(page);
  return { readyMs, totalMs: Date.now() - started, state };
}

async function fetchServerVideoStatus(url) {
  const resp = await fetch(`${url}/video/endpoints/status`);
  if (!resp.ok) throw new Error(`status HTTP ${resp.status}`);
  return resp.json();
}

async function runVideoChaosSuite(opts) {
  let browser = null;
  let context = null;
  let page = null;
  let ownBrowser = false;
  let ownPage = false;

  const report = {
    startedAt: new Date().toISOString(),
    options: { url: opts.url, backend: opts.backend, path: opts.path, soakMs: opts.soakMs },
    scenarios: [],
    failures: [],
    readOnlyViolations: [],
    summary: {},
  };

  const telemetry = {
    headFileRequests: [],
    probeRequests: [],
    sessionCreateRequests: [],
    sessionStopRequests: [],
    subtitleSidecarRequests: [],
    playlistRequests: 0,
    segmentRequests: 0,
    http5xx: [],
    http4xxUnexpected: [],
    consoleErrors409: 0,
    errors: [],
    readOnlyViolations: [],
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
      browser = await chromium.launch({
        headless: opts.headless,
        args: ["--autoplay-policy=no-user-gesture-required"],
      });
      ownBrowser = true;
      context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
      page = await context.newPage();
      ownPage = true;
    }

    // Hard READ-ONLY safeguard: abort and fail on any mutating route.
    // Use targeted route patterns so Chromium does not pause streaming HLS segments
    // or pagehide/beforeunload navigator.sendBeacon() cleanups on CDP IPC.
    for (const forbiddenRoute of FORBIDDEN_MUTATION_ROUTES) {
      const patterns = [`**${forbiddenRoute}`, `**${forbiddenRoute}?*`, `**${forbiddenRoute}/*`];
      for (const pattern of patterns) {
        await page.route(pattern, async (route) => {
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
      }
    }

    page.on("pageerror", (err) => telemetry.errors.push(`pageerror: ${String(err)}`));
    page.on("console", (msg) => {
      if (msg.type() !== "error") return;
      const text = msg.text();
      if (text.includes("hls.light.mjs.map")) return;
      if (text.includes("status of 409 (Conflict)")) {
        telemetry.consoleErrors409 += 1;
        return;
      }
      telemetry.errors.push(`console.error: ${text}`);
    });
    page.on("request", (req) => {
      const rawUrl = req.url();
      const method = req.method();
      let pathname = "";
      try {
        pathname = new URL(rawUrl).pathname;
      } catch (_err) {
        return;
      }
      if (pathname === "/file" && method === "HEAD") {
        telemetry.headFileRequests.push({ url: rawUrl, ts: Date.now() });
      } else if (pathname === "/video/endpoints/probe") {
        telemetry.probeRequests.push({ url: rawUrl, ts: Date.now() });
      } else if (pathname === "/video/endpoints/session" && method === "POST") {
        telemetry.sessionCreateRequests.push({ url: rawUrl, body: req.postData() || "", ts: Date.now() });
      } else if (pathname === "/video/endpoints/session/stop" && method === "POST") {
        telemetry.sessionStopRequests.push({ url: rawUrl, body: req.postData() || "", ts: Date.now() });
      } else if (pathname.startsWith("/video/endpoints/subtitles")) {
        telemetry.subtitleSidecarRequests.push({ url: rawUrl, pathname, ts: Date.now() });
      } else if (pathname === "/video/endpoints/session/file") {
        if (rawUrl.includes("stream.m3u8")) telemetry.playlistRequests += 1;
        else telemetry.segmentRequests += 1;
      }
    });
    page.on("response", (resp) => {
      const status = resp.status();
      const url = resp.url();
      if (status >= 500) {
        telemetry.http5xx.push({ status, url });
      } else if (status >= 400 && status !== 404 && status !== 409) {
        // 404 on intentionally stopped/evicted old session assets during rapid switching is benign;
        // 409 on superseded pending session create is benign. Flag 400/403/429/etc.
        telemetry.http4xxUnexpected.push({ status, url });
      }
    });

    // =========================================================================
    // Scenario 1: Open Video Player on gdrive anime folder & build playlist
    // =========================================================================
    let queuedTitles = [];
    {
      const fails = [];
      const targetUrl = `${opts.url}/?backend=${encodeURIComponent(opts.backend)}&path=${encodeURIComponent(opts.path)}&path_schema=2`;
      const t0 = Date.now();
      await page.goto(targetUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
      await waitBrowseReady(page, { timeoutMs: 30000 });

      await page.locator("#bottom-pane-mode").selectOption("video-player");
      await page.locator("#video-player-pane").waitFor({ state: "visible", timeout: 10000 });
      await humanPause(HUMAN_BRIEF_MS);

      // Click real "Load Current Folder" button
      await page.locator("#video-library-load").click();
      await page.waitForFunction(
        () => document.querySelectorAll("#video-library-tree .music-tree-row.music-tree-song, #video-library-tree .music-tree-row.music-tree-folder").length > 0,
        null,
        { timeout: 30000 }
      );
      await humanPause(HUMAN_BRIEF_MS);

      // Expand any collapsed folders at human speed and wait for song/video rows
      for (let pass = 0; pass < 4; pass += 1) {
        const toggles = page.locator("#video-library-tree .music-tree-row.music-tree-folder[aria-expanded='false'] .music-tree-toggle:not([disabled])");
        const count = await toggles.count();
        if (count === 0) break;
        for (let i = 0; i < Math.min(count, 5); i += 1) {
          await toggles.nth(i).click().catch(() => {});
          await humanPause(HUMAN_BRIEF_MS);
        }
      }
      await page.waitForFunction(
        () => document.querySelectorAll("#video-library-tree .music-tree-row.music-tree-song").length > 0,
        null,
        { timeout: 30000 }
      );

      const fileRows = page.locator("#video-library-tree .music-tree-row.music-tree-song");
      const availableCount = await fileRows.count();
      if (availableCount === 0) {
        fails.push("no video file rows found in #video-library-tree after Load Current Folder");
      } else {
        const toQueue = Math.min(opts.maxEpisodes, availableCount);
        for (let i = 0; i < toQueue; i += 1) {
          const row = fileRows.nth(i);
          const txt = (await row.textContent() || "").trim();
          queuedTitles.push(txt);
          await row.click();
          await sleep(300);
          await row.click({ button: "right" });
          const addBtn = page.locator('#video-library-context-menu [data-action="add-selected"]');
          await addBtn.waitFor({ state: "visible", timeout: 5000 });
          await sleep(250);
          await addBtn.click();
          await humanPause(HUMAN_BRIEF_MS);
        }
      }
      const st = await sampleVideoState(page);
      if (st.playlistCount < Math.min(2, availableCount)) {
        fails.push(`expected playlist rows queued, got playlistCount=${st.playlistCount}`);
      }
      recordScenario("1_open_video_player_and_queue_playlist", {
        elapsedMs: Date.now() - t0,
        availableCount,
        queuedCount: st.playlistCount,
        queuedTitles: queuedTitles.slice(0, 4),
      }, fails);
    }

    // =========================================================================
    // Scenario 2: Force ASS Burn-In Cold Start + Real Decoding + Zero WebVTT Storm
    // =========================================================================
    {
      const fails = [];
      // Open Tracks panel & enable Force Subtitle Burn-in BEFORE starting playback
      const trackPanel = page.locator("#video-track-panel");
      if (!(await trackPanel.evaluate((el) => el.open))) {
        await page.locator("#video-track-panel summary").click();
        await humanPause(HUMAN_BRIEF_MS);
      }
      const forceBox = page.locator("#video-subtitle-force-burnin");
      if (!(await forceBox.isChecked())) {
        await forceBox.check();
        await humanPause(HUMAN_BRIEF_MS);
      }
      await page.locator("#video-subtitle-style-apply").click();
      await humanPause(HUMAN_BRIEF_MS);

      const headBefore = telemetry.headFileRequests.length;
      const subSidecarBefore = telemetry.subtitleSidecarRequests.length;
      const sessBefore = telemetry.sessionCreateRequests.length;

      // Double-click first playlist item via real UI
      const firstRow = page.locator("#video-playlist-list .music-playlist-row").first();
      const tStart = Date.now();
      await firstRow.dblclick();

      const dec = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.8 });
      const headDelta = telemetry.headFileRequests.length - headBefore;
      const newSessions = telemetry.sessionCreateRequests.slice(sessBefore);
      const forcedSent = newSessions.some((s) => s.body.includes("force_subtitle_burn_in=1"));

      // Let video play for 5s, sampling every 1s so we can distinguish buffer starvation from decode jitter
      const playSamples = [];
      const tBeforePlay = dec.state.currentTime;
      for (let s = 0; s < 5; s += 1) {
        await sleep(1000);
        const cur = await sampleVideoState(page);
        playSamples.push({
          t: Number(cur.currentTime.toFixed(2)),
          bufEnd: Number(cur.bufferedEnd.toFixed(2)),
          rs: cur.readyState,
          paused: cur.paused,
        });
      }
      const afterPlay = await sampleVideoState(page);
      const advancedSec = Number((afterPlay.currentTime - tBeforePlay).toFixed(2));
      const subSidecarDelta = telemetry.subtitleSidecarRequests.length - subSidecarBefore;

      if (headDelta > 0) fails.push(`unexpected blocking HEAD /file before probe (count=${headDelta})`);
      if (!forcedSent && afterPlay.subOptions.some((o) => o.value !== "")) {
        fails.push("expected force_subtitle_burn_in=1 in POST /video/endpoints/session when text subtitles exist");
      }
      if (subSidecarDelta > 0 && forcedSent) {
        fails.push(`WebVTT sidecar requests fired while force burn-in active: +${subSidecarDelta}`);
      }
      if (afterPlay.mediaError) fails.push(`media error during playback: ${JSON.stringify(afterPlay.mediaError)}`);
      if (advancedSec < 2.5) fails.push(`playback stalled during 5s soak: advanced only ${advancedSec}s (samples=${JSON.stringify(playSamples)})`);
      if (afterPlay.videoWidth <= 0 || afterPlay.videoHeight <= 0) fails.push("decoded video dimensions are 0x0");

      recordScenario("2_force_ass_burnin_cold_start_and_play", {
        ttffReadyMs: dec.readyMs,
        totalToAdvanceMs: Date.now() - tStart,
        advancedIn5s: advancedSec,
        playSamples,
        videoDims: `${afterPlay.videoWidth}x${afterPlay.videoHeight}`,
        forcedSent,
        headDelta,
        subSidecarDelta,
        title: afterPlay.title,
        audioTrackCount: afterPlay.audioOptions.length,
        subTrackCount: afterPlay.subOptions.length,
      }, fails);
    }

    // =========================================================================
    // Scenario 3: Human-Speed +15/-15 Buttons & Real Pointer Scrubbing on Slider
    // =========================================================================
    {
      const fails = [];
      const st0 = await sampleVideoState(page);
      const dur = st0.sliderMax || 1200;

      // Human taps Forward 15s, watches briefly, taps Forward 15s again, then Back 15s
      await clickVideoControl(page, "#video-forward-15");
      await humanPause(HUMAN_THINK_MS);
      await clickVideoControl(page, "#video-forward-15");
      await humanPause(HUMAN_THINK_MS);
      await clickVideoControl(page, "#video-back-15");
      await humanPause(HUMAN_SKIP_PACE_MS);

      // Human clicks directly along the visible progress slider to skip OP and jump mid-episode
      const targets = [
        Math.min(95, dur * 0.08),
        Math.min(350, dur * 0.28),
        Math.min(600, dur * 0.42),
      ];
      for (let i = 0; i < targets.length - 1; i += 1) {
        await clickProgressSliderAtSeconds(page, targets[i]);
        await humanPause(HUMAN_SKIP_PACE_MS);
      }
      const finalTarget = Math.round(targets[targets.length - 1]);
      const tSeekStart = Date.now();
      await clickProgressSliderAtSeconds(page, finalTarget);

      const dec = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
      const seekMs = Date.now() - tSeekStart;
      await humanPause(HUMAN_WATCH_MS);
      const stAfter = await sampleVideoState(page);
      const srvStatus = await fetchServerVideoStatus(opts.url);

      if (stAfter.mediaError) fails.push(`media error after human scrub: ${JSON.stringify(stAfter.mediaError)}`);
      if (stAfter.loadingVisible) fails.push("loading overlay stuck visible after human scrub");
      // Allow reasonable pointer-click tolerance (~5% of duration or 45s) since human clicks hit pixel coordinates on the bar
      const sliderTolerance = Math.max(45, Math.round(dur * 0.06));
      if (Math.abs(stAfter.sliderValue - finalTarget) > sliderTolerance) {
        fails.push(`slider landed far from target ${finalTarget}s: got ${stAfter.sliderValue}s (tolerance ${sliderTolerance}s)`);
      }
      if ((srvStatus.session_count || 0) > 2) {
        fails.push(`leaked sessions on server after human scrub: session_count=${srvStatus.session_count}`);
      }

      recordScenario("3_human_scrub_and_skip_buttons", {
        finalTargetSec: finalTarget,
        landedSliderSec: stAfter.sliderValue,
        seekRecoveryMs: seekMs,
        serverSessionCount: srvStatus.session_count,
        paused: stAfter.paused,
      }, fails);
    }

    // =========================================================================
    // Scenario 4: Audio Track Switch, Subtitle Track Switch (Off->PGS->ASS) & Style Apply
    // =========================================================================
    {
      const fails = [];
      const st0 = await sampleVideoState(page);
      const switched = { audio: false, subOff: false, subPgs: false, subBackAss: false, styleApplied: false };

      // Switch audio track if >= 2 tracks exist
      if (st0.audioOptions.length >= 2) {
        const otherAudio = st0.audioOptions.find((o) => !o.selected && o.value !== "");
        if (otherAudio) {
          await page.locator("#video-audio-track").selectOption(otherAudio.value);
          await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
          await humanPause(HUMAN_WATCH_MS);
          switched.audio = true;
        }
      }

      // Switch subtitle to Off (verify smooth playback without subtitles)
      const offOpt = st0.subOptions.find((o) => o.value === "");
      const pgsOpt = st0.subOptions.find((o) => /pgs|bitmap|hdmv/i.test(o.label));
      const assOpt = st0.subOptions.find((o) => o.value !== "" && !/pgs|bitmap|hdmv/i.test(o.label));

      if (offOpt) {
        await page.locator("#video-subtitle-track").selectOption("");
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_WATCH_MS);
        switched.subOff = true;
      }

      // Switch to PGS bitmap track if available on this file
      if (pgsOpt) {
        await page.locator("#video-subtitle-track").selectOption(pgsOpt.value);
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_WATCH_MS);
        switched.subPgs = true;
      }

      // Switch back to ASS text track and apply style change (human typing font size 34 + background box)
      if (assOpt) {
        await page.locator("#video-subtitle-track").selectOption(assOpt.value);
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_WATCH_MS);
        switched.subBackAss = true;

        const sessBefore = telemetry.sessionCreateRequests.length;
        await typeIntoInputHuman(page, "#video-subtitle-font-size", "34");
        await page.locator("#video-subtitle-background-enabled").check();
        await humanPause(HUMAN_BRIEF_MS);
        await page.locator("#video-subtitle-style-apply").click();
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_WATCH_MS);
        const styleSess = telemetry.sessionCreateRequests.slice(sessBefore);
        const sawStyle = styleSess.some(
          (s) => s.body.includes("subtitle_background_enabled=1") && s.body.includes("force_subtitle_burn_in=1")
        );
        if (!sawStyle) fails.push("style Apply did not restart forced burn-in session with subtitle_background_enabled=1");
        switched.styleApplied = sawStyle;

        // Restore clean defaults (keeping Force Burn-In checked)
        await typeIntoInputHuman(page, "#video-subtitle-font-size", "28");
        await page.locator("#video-subtitle-background-enabled").uncheck();
        await humanPause(HUMAN_BRIEF_MS);
        await page.locator("#video-subtitle-style-apply").click();
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.4 });
        await humanPause(HUMAN_THINK_MS);
      }

      const stEnd = await sampleVideoState(page);
      if (stEnd.mediaError) fails.push(`media error after track/style switches: ${JSON.stringify(stEnd.mediaError)}`);
      recordScenario("4_audio_subtitle_track_and_style_switches", { switched, finalStatus: stEnd.status }, fails);
    }

    // =========================================================================
    // Scenario 5: Human-Paced Next / Previous Episode Browsing
    // =========================================================================
    {
      const fails = [];
      const stBefore = await sampleVideoState(page);
      if (stBefore.playlistCount >= 2) {
        const nextBtn = page.locator("#video-next");
        const prevBtn = page.locator("#video-previous");
        // Human browses episodes: Next -> pauses to see episode title -> Next -> Previous
        if (await nextBtn.isEnabled()) {
          await clickVideoControl(page, "#video-next");
          await humanPause(HUMAN_SKIP_PACE_MS);
          if (stBefore.playlistCount >= 3 && (await nextBtn.isEnabled())) {
            await clickVideoControl(page, "#video-next");
            await humanPause(HUMAN_SKIP_PACE_MS);
          }
          if (await prevBtn.isEnabled()) {
            await clickVideoControl(page, "#video-previous");
          }
        }
        const dec = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
        await humanPause(HUMAN_WATCH_MS);
        const srvStatus = await fetchServerVideoStatus(opts.url);
        if (stBefore.playlistCount >= 3 && dec.state.title === stBefore.title) {
          fails.push(`episode did not advance after Next->Next->Prev (still "${dec.state.title}")`);
        }
        if (dec.state.mediaError) fails.push(`media error after episode navigation: ${JSON.stringify(dec.state.mediaError)}`);
        if ((srvStatus.session_count || 0) > 2) {
          fails.push(`leaked sessions after episode switching: session_count=${srvStatus.session_count}`);
        }
        recordScenario("5_human_next_previous_episode_browsing", {
          finalTitle: dec.state.title,
          readyMs: dec.readyMs,
          serverSessionCount: srvStatus.session_count,
        }, fails);
      } else {
        recordScenario("5_human_next_previous_episode_browsing", { skipped: true, reason: "fewer than 2 episodes queued" }, []);
      }
    }

    // =========================================================================
    // Scenario 6: Space Shortcut, Full-Window Toggle & Mobile Viewport (390x844)
    // =========================================================================
    {
      const fails = [];
      // Click video stage (human click-to-pause), then Space to resume, then Space to pause
      const beforeClick = await sampleVideoState(page);
      await page.locator("#video-playback-stage").click({ position: { x: 40, y: 40 } });
      await humanPause(HUMAN_THINK_MS);
      const afterStageClick = await sampleVideoState(page);
      if (!beforeClick.paused && !afterStageClick.paused) {
        fails.push("Clicking video playback stage did not pause active playback");
      }
      await page.keyboard.press("Space");
      await humanPause(HUMAN_THINK_MS);
      const afterSpaceResume = await sampleVideoState(page);
      if (afterStageClick.paused && afterSpaceResume.paused) {
        fails.push("Space shortcut did not resume paused playback");
      }
      await page.keyboard.press("Space");
      await humanPause(HUMAN_THINK_MS);
      const afterPause = await sampleVideoState(page);
      if (!afterSpaceResume.paused && !afterPause.paused) {
        fails.push("Space shortcut did not pause active playback");
      }
      // Typing in text input must NOT toggle playback
      const fontInput = page.locator("#video-subtitle-font-size");
      if (await fontInput.isVisible()) {
        await fontInput.click();
        await sleep(250);
        await page.keyboard.press("Space");
        await humanPause(HUMAN_BRIEF_MS);
        const afterInputSpace = await sampleVideoState(page);
        if (afterInputSpace.paused !== afterPause.paused) {
          fails.push("Space inside subtitle font size input hijacked video playback");
        }
        await typeIntoInputHuman(page, "#video-subtitle-font-size", "28");
      }
      // Resume via real play button click
      if ((await sampleVideoState(page)).paused) {
        await clickVideoControl(page, "#video-play-toggle");
        await humanPause(HUMAN_THINK_MS);
      }

      // Full-window toggle enter & exit
      const fwBtn = page.locator("#video-full-window-toggle");
      if (await fwBtn.isEnabled()) {
        await clickVideoControl(page, "#video-full-window-toggle");
        await humanPause(HUMAN_THINK_MS);
        const pressedEnter = await fwBtn.getAttribute("aria-pressed");
        if (pressedEnter !== "true") fails.push(`full-window toggle did not set aria-pressed=true (got ${pressedEnter})`);
        await clickVideoControl(page, "#video-full-window-toggle");
        await humanPause(HUMAN_THINK_MS);
      }

      // Mobile portrait viewport (390x844) check + real pointer tap on progress slider
      await page.setViewportSize({ width: 390, height: 844 });
      await humanPause(HUMAN_THINK_MS);
      const sessBeforeMob = telemetry.sessionCreateRequests.length;
      const mobStateBefore = await sampleVideoState(page);
      const mobTarget = Math.min(240, Math.max(45, Math.round((mobStateBefore.sliderMax || 300) * 0.2)));
      await clickProgressSliderAtSeconds(page, mobTarget);
      const mobDec = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
      await humanPause(HUMAN_WATCH_MS);
      const mobSessions = telemetry.sessionCreateRequests.slice(sessBeforeMob);
      const sawDisplayHeight = mobSessions.some((s) => s.body.includes("subtitle_display_height_px="));
      if (mobDec.state.horizontalOverflowPx > 8) {
        fails.push(`mobile 390x844 horizontal overflow: ${mobDec.state.horizontalOverflowPx}px`);
      }
      if (mobSessions.length > 0 && mobDec.state.forceBurnChecked && mobDec.state.subOptions.some((o) => o.selected && o.value !== "") && !sawDisplayHeight) {
        fails.push("mobile burn-in seek missing subtitle_display_height_px");
      }

      await page.setViewportSize({ width: 1280, height: 800 });
      await humanPause(HUMAN_BRIEF_MS);
      recordScenario("6_shortcuts_fullwindow_and_mobile_viewport", {
        mobileOverflowPx: mobDec.state.horizontalOverflowPx,
        mobileReadyMs: mobDec.readyMs,
        mobileSessionRestarted: mobSessions.length > 0,
        sawDisplayHeight,
      }, fails);
    }

    // =========================================================================
    // Scenario 7: WebVTT Sidecar Opt-Out Toggle & Clean Backfill Hygiene
    // =========================================================================
    {
      const fails = [];
      const trackPanel = page.locator("#video-track-panel");
      if (!(await trackPanel.evaluate((el) => el.open))) {
        await page.locator("#video-track-panel summary").click();
        await humanPause(HUMAN_BRIEF_MS);
      }
      const forceBox = page.locator("#video-subtitle-force-burnin");
      await forceBox.uncheck();
      await humanPause(HUMAN_BRIEF_MS);
      await page.locator("#video-subtitle-style-apply").click();
      const dec = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
      await humanPause(HUMAN_WATCH_MS);
      const stVtt = await sampleVideoState(page);
      if (stVtt.subBannerVisible) fails.push("subtitle failure banner appeared in WebVTT opt-out mode");
      if (stVtt.mediaError) fails.push(`media error in WebVTT opt-out mode: ${JSON.stringify(stVtt.mediaError)}`);

      // Re-enable Force Burn-In so default target state is restored
      await forceBox.check();
      await humanPause(HUMAN_BRIEF_MS);
      await page.locator("#video-subtitle-style-apply").click();
      await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.4 });
      await humanPause(HUMAN_THINK_MS);

      recordScenario("7_webvtt_optout_and_restore_burnin", {
        vttReadyMs: dec.readyMs,
        vttSubBannerVisible: stVtt.subBannerVisible,
      }, fails);
    }

    // =========================================================================
    // Scenario 8: Mobile/iPhone Virtual VOD + WebVTT Uncached Scrub + Progress Bar
    //   Reproduces the real-phone workflow where Virtual VOD (virtual_vod=1)
    //   with WebVTT sidecar subtitles (Force Burn-in OFF) scrubs far past the
    //   0–300s startup subtitle window while stalled/paused, verifying:
    //   - virtual_vod=1 is sent and playsInline stays true
    //   - non-native progress bar tracks actual encoded window (not 100%)
    //   - "Waiting for subtitles" overlay dismisses cleanly after window loads
    //   - backward scrub updates progress bar without freezing
    //   - .video-loading-spinner stays circular at 390x844 mobile viewport
    // =========================================================================
    if (!opts.cdp) {
      const fails = [];
      let mobCtx = null;
      let mobPage = null;
      const mobTelemetry = {
        sessionCreates: [],
        sessionIds: [],
        sessionStops: [],
        subtitleWindowRequests: [],
        errors: [],
        http5xx: [],
      };
      try {
        mobCtx = await browser.newContext({
          viewport: { width: 390, height: 844 },
          userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
          hasTouch: true,
          isMobile: true,
        });
        mobPage = await mobCtx.newPage();
        for (const forbiddenRoute of FORBIDDEN_MUTATION_ROUTES) {
          const patterns = [`**${forbiddenRoute}`, `**${forbiddenRoute}?*`, `**${forbiddenRoute}/*`];
          for (const pattern of patterns) {
            await mobPage.route(pattern, async (route) => {
              const reqUrl = route.request().url();
              if (isForbiddenUrl(reqUrl)) {
                const msg = `READ-ONLY SAFEGUARD BLOCKED (mobile) ${route.request().method()} ${reqUrl}`;
                telemetry.readOnlyViolations.push(msg);
                report.readOnlyViolations.push(msg);
                await route.abort("blockedbyclient");
                return;
              }
              await route.continue();
            });
          }
        }
        mobPage.on("pageerror", (err) => mobTelemetry.errors.push(`pageerror: ${String(err)}`));
        mobPage.on("console", (msg) => {
          if (msg.type() !== "error") return;
          const text = msg.text();
          if (text.includes("hls.light.mjs.map") || text.includes("status of 409 (Conflict)")) return;
          mobTelemetry.errors.push(`console.error: ${text}`);
        });
        mobPage.on("request", (req) => {
          let pathname = "";
          try { pathname = new URL(req.url()).pathname; } catch (_err) { return; }
          if (pathname === "/video/endpoints/session" && req.method() === "POST") {
            mobTelemetry.sessionCreates.push({ url: req.url(), body: req.postData() || "", ts: Date.now() });
          } else if (pathname === "/video/endpoints/session/stop" && req.method() === "POST") {
            mobTelemetry.sessionStops.push({ url: req.url(), body: req.postData() || "", ts: Date.now() });
          } else if (pathname === "/video/endpoints/subtitles/window") {
            mobTelemetry.subtitleWindowRequests.push({ url: req.url(), ts: Date.now() });
          }
        });
        mobPage.on("response", async (resp) => {
          if (resp.status() >= 500) mobTelemetry.http5xx.push({ status: resp.status(), url: resp.url() });
          try {
            const p = new URL(resp.url()).pathname;
            if (p === "/video/endpoints/session" && resp.request().method() === "POST" && resp.status() === 200) {
              const j = await resp.json().catch(() => null);
              if (j && j.session_id) mobTelemetry.sessionIds.push(j.session_id);
            }
          } catch (_err) {}
        });

        const targetUrl = `${opts.url}/?backend=${encodeURIComponent(opts.backend)}&path=${encodeURIComponent(opts.path)}&path_schema=2`;
        await mobPage.goto(targetUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
        await waitBrowseReady(mobPage, { timeoutMs: 30000 });
        await mobPage.locator("#bottom-pane-mode").selectOption("video-player");
        await mobPage.locator("#video-player-pane").waitFor({ state: "visible", timeout: 10000 });
        await humanPause(HUMAN_BRIEF_MS);

        await mobPage.locator("#video-library-load").click();
        await mobPage.waitForFunction(
          () => document.querySelectorAll("#video-library-tree .music-tree-row.music-tree-song, #video-library-tree .music-tree-row.music-tree-folder").length > 0,
          null,
          { timeout: 30000 }
        );
        for (let pass = 0; pass < 4; pass += 1) {
          const toggles = mobPage.locator("#video-library-tree .music-tree-row.music-tree-folder[aria-expanded='false'] .music-tree-toggle:not([disabled])");
          const count = await toggles.count();
          if (count === 0) break;
          for (let i = 0; i < Math.min(count, 4); i += 1) {
            await toggles.nth(i).click().catch(() => {});
            await humanPause(HUMAN_BRIEF_MS);
          }
        }
        await mobPage.waitForFunction(
          () => document.querySelectorAll("#video-library-tree .music-tree-row.music-tree-song").length > 0,
          null,
          { timeout: 30000 }
        );

        // Ensure Force Subtitle Burn-in is OFF so WebVTT sidecar waiting path is exercised.
        const mobTrackPanel = mobPage.locator("#video-track-panel");
        if (!(await mobTrackPanel.evaluate((el) => el.open))) {
          await mobPage.locator("#video-track-panel summary").click();
          await humanPause(HUMAN_BRIEF_MS);
        }
        const mobForceBox = mobPage.locator("#video-subtitle-force-burnin");
        if (await mobForceBox.isChecked()) {
          await mobForceBox.uncheck();
          await humanPause(HUMAN_BRIEF_MS);
          await mobPage.locator("#video-subtitle-style-apply").click();
          await humanPause(HUMAN_BRIEF_MS);
        }

        // Start playback of the first episode by double-clicking it.
        const firstLibRow = mobPage.locator("#video-library-tree .music-tree-row.music-tree-song").first();
        await firstLibRow.dblclick();

        // Check spinner circularity while overlay is active (or measure geometry directly).
        const spinnerDims = await mobPage.evaluate(() => {
          const spinner = document.querySelector("#video-loading-overlay .video-loading-spinner");
          if (!spinner) return null;
          const prevAnim = spinner.style.animation;
          spinner.style.animation = "none";
          const rect = spinner.getBoundingClientRect();
          spinner.style.animation = prevAnim;
          return { width: rect.width, height: rect.height };
        });

        const mobInit = await waitForVideoDecoding(mobPage, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
        await humanPause(HUMAN_WATCH_MS);

        const sawVirtualVodParam = mobTelemetry.sessionCreates.some((s) => s.body.includes("virtual_vod=1"));
        if (!sawVirtualVodParam) {
          fails.push("mobile iPhone session did not send virtual_vod=1");
        }
        const initChecks = await mobPage.evaluate(() => {
          const v = document.getElementById("video-player-media");
          const sl = document.getElementById("video-progress-slider");
          const style = sl ? window.getComputedStyle(sl) : null;
          return {
            playsInline: Boolean(v && v.playsInline),
            hasPlaysInlineAttr: Boolean(v && v.hasAttribute("playsinline")),
            processedStart: style ? Number.parseFloat(style.getPropertyValue("--video-progress-processed-start")) : NaN,
            processedEnd: style ? Number.parseFloat(style.getPropertyValue("--video-progress-processed-end")) : NaN,
            sliderMax: sl ? Number(sl.max) : 0,
          };
        });
        if (!initChecks.playsInline || !initChecks.hasPlaysInlineAttr) {
          fails.push(`mobile video missing playsInline (${JSON.stringify(initChecks)})`);
        }
        if (initChecks.sliderMax >= 300 && initChecks.processedEnd >= 95) {
          fails.push(`mobile Virtual VOD progress bar falsely showed ${initChecks.processedEnd}% loaded immediately`);
        }
        if (spinnerDims && spinnerDims.width > 0 && Math.abs(spinnerDims.width - spinnerDims.height) > 1.0) {
          fails.push(`mobile loading spinner squished: ${spinnerDims.width.toFixed(1)}x${spinnerDims.height.toFixed(1)}`);
        }

        // Pause first (emulating iOS stall/pause during scrub so `playing` cannot mask a stuck overlay),
        // then human-click the progress slider far past the 0–300s startup subtitle window (~55% of episode).
        const dur = initChecks.sliderMax || 1200;
        const farTarget = Math.min(dur - 60, Math.max(420, Math.round(dur * 0.55)));
        const sessCountBeforeScrub = mobTelemetry.sessionCreates.length;
        await clickVideoControl(mobPage, "#video-play-toggle");
        await humanPause(HUMAN_BRIEF_MS);
        await clickProgressSliderAtSeconds(mobPage, farTarget);

        // Wait for loading overlay ("Waiting for subtitles") to dismiss cleanly (must NOT hang!)
        await mobPage.waitForFunction(
          () => {
            const loading = document.getElementById("video-loading-overlay");
            return !loading || loading.hidden || loading.classList.contains("hidden");
          },
          null,
          { timeout: opts.playTimeoutMs }
        );
        await humanPause(HUMAN_THINK_MS);
        // Resume playback and confirm video decodes smoothly at the seeked position.
        const mobAfterFar = await waitForVideoDecoding(mobPage, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        const farBar = await mobPage.evaluate(() => {
          const sl = document.getElementById("video-progress-slider");
          const style = sl ? window.getComputedStyle(sl) : null;
          return {
            processedStart: style ? Number.parseFloat(style.getPropertyValue("--video-progress-processed-start")) : NaN,
            processedEnd: style ? Number.parseFloat(style.getPropertyValue("--video-progress-processed-end")) : NaN,
            loadingVisible: (() => {
              const l = document.getElementById("video-loading-overlay");
              return Boolean(l && !l.hidden && !l.classList.contains("hidden"));
            })(),
          };
        });
        if (mobTelemetry.sessionCreates.length !== sessCountBeforeScrub) {
          fails.push(`mobile Virtual VOD scrub unexpectedly recreated session (${sessCountBeforeScrub} -> ${mobTelemetry.sessionCreates.length})`);
        }
        if (farBar.loadingVisible) {
          fails.push("Waiting for subtitles / loading overlay stuck visible after Virtual VOD scrub");
        }
        if (mobAfterFar.state.mediaError) {
          fails.push(`mobile Virtual VOD media error after scrub: ${JSON.stringify(mobAfterFar.state.mediaError)}`);
        }

        // Backward scrub to ~20% to verify progress bar tracks backward seek cleanly.
        const backTarget = Math.max(60, Math.round(dur * 0.2));
        await clickProgressSliderAtSeconds(mobPage, backTarget);
        const mobAfterBack = await waitForVideoDecoding(mobPage, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        const backBar = await mobPage.evaluate(() => {
          const sl = document.getElementById("video-progress-slider");
          const style = sl ? window.getComputedStyle(sl) : null;
          return {
            processedStart: style ? Number.parseFloat(style.getPropertyValue("--video-progress-processed-start")) : NaN,
            processedEnd: style ? Number.parseFloat(style.getPropertyValue("--video-progress-processed-end")) : NaN,
          };
        });
        if (mobAfterBack.state.mediaError) {
          fails.push(`mobile Virtual VOD media error after backward scrub: ${JSON.stringify(mobAfterBack.state.mediaError)}`);
        }
        if (mobTelemetry.http5xx.length > 0) {
          fails.push(`mobile HTTP 5xx: ${mobTelemetry.http5xx.map((e) => `${e.status} ${e.url}`).join("; ")}`);
        }
        if (mobTelemetry.errors.length > 0) {
          fails.push(`mobile browser errors: ${mobTelemetry.errors.slice(0, 3).join("; ")}`);
        }

        // Cleanly close mobile page to verify session teardown.
        await mobPage.goto("about:blank");
        await sleep(1500);
        await mobCtx.close();
        mobCtx = null;
        mobPage = null;

        const postMobStatus = await fetchServerVideoStatus(opts.url);
        const leakedMobSessions = (postMobStatus.active_sessions || []).filter((s) =>
          mobTelemetry.sessionIds.includes(s.session_id)
        );
        if (leakedMobSessions.length > 0) {
          fails.push(`mobile Virtual VOD session leaked after page unload: ${leakedMobSessions.map((s) => s.session_id).join(",")} (stops=${mobTelemetry.sessionStops.length})`);
        }

        recordScenario("8_mobile_virtual_vod_webvtt_scrub_and_progress_bar", {
          sawVirtualVodParam,
          initProcessedRange: [initChecks.processedStart, initChecks.processedEnd],
          farTargetSec: farTarget,
          farProcessedRange: [farBar.processedStart, farBar.processedEnd],
          backTargetSec: backTarget,
          backProcessedRange: [backBar.processedStart, backBar.processedEnd],
          subtitleWindowRequests: mobTelemetry.subtitleWindowRequests.length,
          mobileUnloadStops: mobTelemetry.sessionStops.length,
          mobileReadyMs: mobInit.readyMs,
        }, fails);
      } catch (mobErr) {
        fails.push(`mobile scenario error: ${mobErr && mobErr.message ? mobErr.message : String(mobErr)}`);
        recordScenario("8_mobile_virtual_vod_webvtt_scrub_and_progress_bar", { error: String(mobErr) }, fails);
      } finally {
        if (mobPage) await mobPage.close().catch(() => {});
        if (mobCtx) await mobCtx.close().catch(() => {});
      }
    }

    // =========================================================================
    // Scenario 9: Clear Cache, Bottom-Pane Switch Teardown & Quiet Soak Audit
    // =========================================================================
    {
      const fails = [];
      // Open Debug Info and click Clear Cache at human pace
      const dbgPanel = page.locator("#video-debug-panel");
      if (!(await dbgPanel.evaluate((el) => el.open))) {
        await page.locator("#video-debug-panel summary").click();
        await humanPause(HUMAN_BRIEF_MS);
      }
      await page.locator("#video-clear-cache-button").click();
      await humanPause(HUMAN_THINK_MS);

      // Switch pane away to server-log (should cleanly stop active playback / not leak)
      await page.locator("#bottom-pane-mode").selectOption("server-log");
      await humanPause(HUMAN_THINK_MS);
      const reqsBeforeSoak = telemetry.sessionCreateRequests.length + telemetry.probeRequests.length;
      await sleep(opts.soakMs);
      const reqsAfterSoak = telemetry.sessionCreateRequests.length + telemetry.probeRequests.length;
      if (reqsAfterSoak > reqsBeforeSoak) {
        fails.push(`video requests fired while pane hidden during ${opts.soakMs}ms soak: +${reqsAfterSoak - reqsBeforeSoak}`);
      }

      // Switch back to video-player and verify playback recovers cleanly after Clear Cache
      await page.locator("#bottom-pane-mode").selectOption("video-player");
      await page.locator("#video-player-pane").waitFor({ state: "visible", timeout: 10000 });
      await humanPause(HUMAN_BRIEF_MS);
      await page.locator("#video-playlist-list .music-playlist-row").first().dblclick();
      const decAfterClear = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
      await humanPause(HUMAN_THINK_MS);

      // Close page / navigate away to trigger pagehide session cleanup and check server session count
      const stopsBeforeUnload = telemetry.sessionStopRequests.length;
      await page.goto("about:blank");
      await sleep(1500);
      const finalSrvStatus = await fetchServerVideoStatus(opts.url);
      if ((finalSrvStatus.session_count || 0) > 0) {
        fails.push(`server sessions leaked after page unload: session_count=${finalSrvStatus.session_count} (stopsSent=${telemetry.sessionStopRequests.length - stopsBeforeUnload})`);
      }

      recordScenario("9_clear_cache_pane_switch_and_leak_audit", {
        recoveryAfterClearMs: decAfterClear.readyMs,
        soakRequestDelta: reqsAfterSoak - reqsBeforeSoak,
        unloadStopsObserved: telemetry.sessionStopRequests.length - stopsBeforeUnload,
        finalServerSessionCount: finalSrvStatus.session_count,
      }, fails);
    }

    // =========================================================================
    // Scenario 10: Global Error, 5xx & Read-Only Safeguard Audit
    // =========================================================================
    {
      const fails = [];
      if (telemetry.readOnlyViolations.length > 0) {
        fails.push(`READ-ONLY VIOLATIONS: ${telemetry.readOnlyViolations.join("; ")}`);
      }
      if (telemetry.http5xx.length > 0) {
        fails.push(`HTTP 5xx responses: ${telemetry.http5xx.slice(0, 5).map((e) => `${e.status} ${e.url}`).join("; ")}`);
      }
      if (telemetry.http4xxUnexpected.length > 0) {
        fails.push(`Unexpected HTTP 4xx responses: ${telemetry.http4xxUnexpected.slice(0, 5).map((e) => `${e.status} ${e.url}`).join("; ")}`);
      }
      if (telemetry.errors.length > 0) {
        fails.push(`Browser console/page errors: ${telemetry.errors.slice(0, 5).join("; ")}`);
      }
      recordScenario("10_global_audit", {
        probes: telemetry.probeRequests.length,
        sessionCreates: telemetry.sessionCreateRequests.length,
        sessionStops: telemetry.sessionStopRequests.length,
        playlists: telemetry.playlistRequests,
        segments: telemetry.segmentRequests,
        headFileRequests: telemetry.headFileRequests.length,
        http5xxCount: telemetry.http5xx.length,
        http4xxUnexpectedCount: telemetry.http4xxUnexpected.length,
        superseded409ConsoleCount: telemetry.consoleErrors409,
        browserErrorsCount: telemetry.errors.length,
        readOnlyViolationsCount: telemetry.readOnlyViolations.length,
      }, fails);
    }
  } catch (err) {
    report.failures.push(`FATAL: ${err && err.stack ? err.stack : String(err)}`);
    console.error("FATAL:", err);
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
    fs.mkdirSync(path.dirname(path.resolve(opts.jsonOut)), { recursive: true });
    fs.writeFileSync(opts.jsonOut, JSON.stringify(report, null, 2), "utf-8");
  }
  console.log(`\nSummary: ${report.summary.passed}/${report.summary.totalScenarios} scenarios passed.`);
  process.exit(report.failures.length === 0 ? 0 : 1);
}

runVideoChaosSuite(parseArgs(process.argv.slice(2)));
