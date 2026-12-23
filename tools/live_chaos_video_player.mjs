#!/usr/bin/env node
/**
 * Live Read-Only Video Player Chaos Monkey for Dropbox Browser (Real Playlists).
 *
 * Strictly READ-ONLY safeguard: intercepts and aborts ANY request attempting
 * to hit a mutating route (/sync, /sync-batch, /sync-batch-plan, /upload,
 * /local-only-delete-bat, /video/endpoints/playlists/sync-push,
 * /music/endpoints/playlists/sync-push) and fails the run immediately.
 * Never clicks Sync Push or mutates any remote backend.
 *
 * Interaction Principles (Human Speed & Obvious UI Actions):
 *   - All interactions run at realistic human pacing (deliberate pauses between
 *     clicks, human keystroke typing cadence, and real watch windows between
 *     track/seek/layout actions).
 *   - Every action drives visible UI controls the way a human does: pulling
 *     real synced playlists via Sync Pull, opening Playlists modal, double-
 *     clicking real episodes, hovering #video-playback-stage to reveal controls
 *     before clicking (no force hit-test bypasses), clicking real pointer
 *     coordinates on #video-progress-slider and #video-volume-slider, typing
 *     into visible inputs, selecting dropdowns, and toggling fullscreen,
 *     full-window, bottom-pane full-window, and minimize/restore.
 *
 * Scenarios exercised across REAL synced playlists & diverse codecs:
 *   1. Open Video Player, run read-only Sync Pull to load real playlists from
 *      Dropbox, search/sort in Playlists modal, and open primary real playlist
 *      (default: "eureka seven").
 *   2. Enable Force ASS Burn-In (target default path), cold-start Episode 1,
 *      watch 5s of real decoding, verify no blocking HEAD /file and zero WebVTT
 *      storm.
 *   3. Jump around in video at human speed: +15s / -15s transport buttons,
 *      pointer clicks across OP/mid-episode, wait for seek-started session to
 *      buffer ahead, then perform an IN-SESSION forward jump inside the
 *      seek-started session (guard against audio_copy / long-GOP tfdt skew &
 *      fragment-reload loops), plus backward jump, far jump, and pause->seek->
 *      resume.
 *   4. Subtitle settings & audio track switching: audio switch, Off -> PGS ->
 *      ASS track switching, drop-shadow / stroke / background-box checkboxes,
 *      font-size & height-offset human typing + Apply, style Reset while paused
 *      + resume, and WebVTT sidecar opt-out + uncached scrub + restore burn-in.
 *   5. Full screen, window full screen, bottom-pane full window, minimize &
 *      restore, pause/play (button, stage click, Space shortcut + text-input
 *      exemption), and mute/volume slider — verifying playback survives every
 *      layout/viewport transition cleanly.
 *   5b. Button resilience across all states & load transitions: hover-idle over
 *      controls bar (>2.8s), Full Window across Next-episode transition, paused
 *      mouseleave persistence, external session stop/expiry while in Full
 *      Window (button exit, dblclick exit, and Play recovery), and narrow
 *      700x700 viewport Full Window stage geometry.
 *   6. Forward & next video, previous video, rapid human double-skip (mid-load
 *      next -> next), shuffle & loop toggles, and direct episode jump in the
 *      active real playlist.
 *   7. Multi-playlist diverse-codec tour across additional real playlists
 *      (defaults: "fruits basket s1" [AV1 1080p], "shirayukihime" [1080p MP4],
 *      "violet evergarden s1" [HEVC 10bit + AC3 5.1]): load each playlist, play
 *      multiple episodes, jump around, pause/play, toggle subtitle/layout, and
 *      next-video transition.
 *   8. Large real playlist ("conan_all", 982 items) load/play/seek + Recent
 *      Videos modal reopen & playback verification.
 *   9. Mobile/iPhone Virtual VOD (virtual_vod=1) on a real synced playlist with
 *      WebVTT sidecar subtitles: playsInline, circular loading spinner, non-
 *      native progress bar accuracy, paused far scrub past 300s dismissing
 *      "Waiting for subtitles" cleanly, backward scrub, next video, and clean
 *      unload teardown.
 *  10. Clear Cache, bottom-pane switch to server-log + quiet soak audit,
 *      recovery playback, and server session leak audit (session_count === 0).
 *  11. Global audit: zero JS errors, zero HTTP 5xx, zero unexpected 4xx, zero
 *      read-only violations.
 *
 * Usage:
 *   node tools/live_chaos_video_player.mjs --url http://127.0.0.1:8000
 *   node tools/live_chaos_video_player.mjs --url http://127.0.0.1:8000 --playlists "eureka seven,fruits basket s1,shirayukihime,violet evergarden s1" --json-out Temp/video_chaos_real_playlists.json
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

const DEFAULT_PLAYLISTS = [
  "eureka seven",
  "fruits basket s1",
  "shirayukihime",
  "violet evergarden s1",
];

function parseArgs(argv) {
  const opts = {
    url: "http://127.0.0.1:8000",
    backend: "dropbox",
    path: "",
    playlists: [...DEFAULT_PLAYLISTS],
    largePlaylist: "conan_all",
    includeLargePlaylist: true,
    skipMobile: false,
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
    else if (arg === "--playlists" && argv[i + 1]) {
      opts.playlists = argv[++i].split(",").map((s) => s.trim()).filter(Boolean);
    } else if (arg === "--large-playlist" && argv[i + 1]) opts.largePlaylist = argv[++i].trim();
    else if (arg === "--skip-large-playlist") opts.includeLargePlaylist = false;
    else if (arg === "--skip-mobile") opts.skipMobile = true;
    else if (arg === "--cdp" && argv[i + 1]) opts.cdp = argv[++i];
    else if (arg === "--soak-ms" && argv[i + 1]) opts.soakMs = Math.max(1000, Number(argv[++i]) || 5000);
    else if (arg === "--play-timeout-ms" && argv[i + 1]) opts.playTimeoutMs = Math.max(5000, Number(argv[++i]) || 45000);
    else if (arg === "--max-episodes" && argv[i + 1]) opts.maxEpisodes = Math.max(2, Number(argv[++i]) || 4);
    else if (arg === "--headed") opts.headless = false;
    else if (arg === "--json-out" && argv[i + 1]) opts.jsonOut = argv[++i];
    else if (arg === "--help" || arg === "-h") {
      console.log(
        "Usage: node tools/live_chaos_video_player.mjs [--url http://127.0.0.1:8000] " +
        "[--backend dropbox] [--playlists \"eureka seven,fruits basket s1,shirayukihime,violet evergarden s1\"] " +
        "[--large-playlist conan_all] [--skip-large-playlist] [--skip-mobile] " +
        "[--cdp http://127.0.0.1:9222] [--soak-ms 5000] [--play-timeout-ms 45000] [--headed] [--json-out file.json]"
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
const HUMAN_TYPE_DELAY_MS = 90;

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

async function installReadOnlyGuard(page, telemetry, report, label = "") {
  for (const forbiddenRoute of FORBIDDEN_MUTATION_ROUTES) {
    const patterns = [`**${forbiddenRoute}`, `**${forbiddenRoute}?*`, `**${forbiddenRoute}/*`];
    for (const pattern of patterns) {
      await page.route(pattern, async (route) => {
        const reqUrl = route.request().url();
        if (isForbiddenUrl(reqUrl)) {
          const prefix = label ? `(${label}) ` : "";
          const msg = `READ-ONLY SAFEGUARD BLOCKED ${prefix}${route.request().method()} ${reqUrl}`;
          telemetry.readOnlyViolations.push(msg);
          report.readOnlyViolations.push(msg);
          await route.abort("blockedbyclient");
          return;
        }
        await route.continue();
      });
    }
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
  await stage.evaluate((el) => {
    el.scrollIntoView({ block: "end", inline: "nearest" });
  });
  await sleep(150);
  const vp = page.viewportSize() || { width: 1280, height: 800 };
  const box = await stage.boundingBox();
  const paneBox = await page.locator("#video-playback-pane").boundingBox();
  if (box) {
    const visTop = Math.max(0, box.y, paneBox ? paneBox.y : 0);
    const visBottom = Math.min(vp.height - 2, box.y + box.height, paneBox ? paneBox.y + paneBox.height - 2 : vp.height - 2);
    const visLeft = Math.max(0, box.x, paneBox ? paneBox.x : 0);
    const visRight = Math.min(vp.width - 2, box.x + box.width, paneBox ? paneBox.x + paneBox.width - 2 : vp.width - 2);
    const midY = visTop + Math.max(6, (visBottom - visTop) * 0.55);
    const x1 = visLeft + (visRight - visLeft) * 0.42;
    const x2 = visLeft + (visRight - visLeft) * 0.52;
    await page.mouse.move(x1, midY, { steps: 4 });
    await page.mouse.move(x2, Math.min(visBottom - 2, midY + 4), { steps: 4 });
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
  await loc.click({ timeout: 10000 });
}

async function typeIntoInputHuman(page, selector, text) {
  const input = page.locator(selector);
  await input.scrollIntoViewIfNeeded();
  await input.click();
  await sleep(180);
  await page.keyboard.press("ControlOrMeta+a");
  await page.keyboard.press("Backspace");
  await sleep(120);
  await page.keyboard.type(String(text), { delay: HUMAN_TYPE_DELAY_MS });
  await sleep(220);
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
  const inset = Math.min(8, box.width * 0.03);
  const usableWidth = Math.max(1, box.width - inset * 2);
  const clickX = box.x + inset + usableWidth * frac;
  const clickY = box.y + box.height * 0.5;
  await page.mouse.move(clickX, clickY, { steps: 6 });
  await sleep(120);
  await page.mouse.click(clickX, clickY);
  return clamped;
}

async function clickVolumeSliderAtFraction(page, fraction) {
  await revealVideoControls(page);
  const slider = page.locator("#video-volume-slider");
  await slider.waitFor({ state: "visible", timeout: 8000 });
  const disabled = await slider.isDisabled();
  if (disabled) return false;
  const box = await slider.boundingBox();
  if (!box || box.width <= 4) return false;
  const frac = Math.max(0.08, Math.min(0.95, Number(fraction) || 0.5));
  const clickX = box.x + box.width * frac;
  const clickY = box.y + box.height * 0.5;
  await page.mouse.move(clickX, clickY, { steps: 5 });
  await sleep(100);
  await page.mouse.click(clickX, clickY);
  return true;
}

async function sampleVideoControlsUi(page) {
  return page.evaluate(() => {
    const el = (id) => document.getElementById(id);
    const overlay = el("video-controls-overlay");
    const loading = el("video-loading-overlay");
    const placeholder = el("video-playback-placeholder");
    const video = el("video-player-media");
    const pane = el("video-player-pane");
    const stage = el("video-playback-stage");
    const overlayStyle = overlay ? window.getComputedStyle(overlay) : null;
    const overlayVisible = Boolean(
      overlay
      && !overlay.hidden
      && !overlay.classList.contains("is-hidden")
      && overlayStyle
      && overlayStyle.display !== "none"
      && Number(overlayStyle.opacity) > 0
    );
    const btn = (id) => {
      const node = el(id);
      if (!node) return null;
      return {
        disabled: Boolean(node.disabled),
        ariaPressed: node.getAttribute("aria-pressed"),
        ariaLabel: node.getAttribute("aria-label"),
        isActive: node.classList.contains("is-active"),
      };
    };
    const stageRect = stage ? stage.getBoundingClientRect() : null;
    return {
      overlayVisible,
      loadingVisible: Boolean(loading && !loading.hidden && !loading.classList.contains("hidden")),
      placeholderVisible: Boolean(placeholder && !placeholder.hidden && !placeholder.classList.contains("hidden")),
      videoHidden: Boolean(!video || video.hidden || video.classList.contains("hidden")),
      paneFullWindow: Boolean(pane && pane.classList.contains("video-full-window")),
      fullscreenActive: Boolean(document.fullscreenElement),
      stageHeight: stageRect ? Math.round(stageRect.height) : 0,
      viewportHeight: window.innerHeight || 0,
      statusText: (el("video-player-status")?.textContent || "").trim(),
      buttons: {
        play: btn("video-play-toggle"),
        fullWindow: btn("video-full-window-toggle"),
        fullscreen: btn("video-fullscreen-toggle"),
        mute: btn("video-mute-toggle"),
        volume: btn("video-volume-slider"),
        prev: btn("video-previous"),
        next: btn("video-next"),
      },
    };
  });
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
    const activePlName = document.getElementById("video-active-playlist-name");
    const logPanel = document.getElementById("log-panel");
    const playlistRows = Array.from(document.querySelectorAll("#video-playlist-list .music-playlist-row"));
    const activeRow = document.querySelector("#video-playlist-list .music-playlist-row.is-active, #video-playlist-list .music-playlist-row[aria-current='true']");
    return {
      title: (titleEl?.textContent || "").trim(),
      activePlaylistName: (activePlName?.textContent || "").trim(),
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
      muted: video ? Boolean(video.muted) : false,
      volume: video ? Number(video.volume) : 1,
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
      fullscreenActive: Boolean(document.fullscreenElement),
      logPanelHeight: logPanel ? Math.round(logPanel.getBoundingClientRect().height) : 0,
      horizontalOverflowPx: Math.max(0, document.documentElement.scrollWidth - window.innerWidth),
    };
  });
}

async function waitForVideoDecoding(page, { timeoutMs = 45000, minAdvanceSec = 0.6 } = {}) {
  const started = Date.now();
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

  const initialState = await sampleVideoState(page);
  if (initialState.paused) {
    const playBtn = page.locator("#video-play-toggle");
    if (await playBtn.isEnabled()) {
      await clickVideoControl(page, "#video-play-toggle");
    }
  }
  const baseTime = (await sampleVideoState(page)).currentTime;
  const remainingMs = Math.max(6000, timeoutMs - (Date.now() - started));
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

async function syncPullRealPlaylists(page) {
  const pullBtn = page.locator("#video-playlist-sync-pull");
  await pullBtn.waitFor({ state: "visible", timeout: 10000 });
  await page.waitForFunction(
    () => {
      const btn = document.getElementById("video-playlist-sync-pull");
      return Boolean(btn && !btn.disabled);
    },
    null,
    { timeout: 15000 }
  );
  await pullBtn.click();
  const dialog = page.locator("#video-playlist-sync-dialog");
  await dialog.waitFor({ state: "visible", timeout: 20000 });
  await humanPause(HUMAN_BRIEF_MS);
  const confirmBtn = page.locator("#video-playlist-sync-confirm");
  const canConfirm = await confirmBtn.isEnabled();
  if (canConfirm) {
    await confirmBtn.click();
  } else {
    await page.locator("#video-playlist-sync-cancel").click();
  }
  await dialog.waitFor({ state: "hidden", timeout: 15000 });
  await humanPause(HUMAN_BRIEF_MS);
  return { confirmed: canConfirm };
}

async function listAvailableRealPlaylists(page) {
  await page.locator("#video-playlist-load").click();
  const dialog = page.locator("#video-playlist-load-dialog");
  await dialog.waitFor({ state: "visible", timeout: 10000 });
  await humanPause(350);
  const names = await page.evaluate(() =>
    Array.from(document.querySelectorAll("#video-playlist-load-list .music-playlist-load-entry"))
      .map((el) => el.dataset.playlistName || "")
      .filter(Boolean)
  );
  await page.locator("#video-playlist-load-cancel").click();
  await dialog.waitFor({ state: "hidden", timeout: 8000 });
  return names;
}

async function openRealPlaylistByName(page, playlistName, { exerciseFilterAndSort = false } = {}) {
  await page.locator("#video-playlist-load").click();
  const dialog = page.locator("#video-playlist-load-dialog");
  await dialog.waitFor({ state: "visible", timeout: 10000 });
  await humanPause(350);

  if (exerciseFilterAndSort) {
    await page.locator("#video-playlist-sort-last-modified").click();
    await humanPause(350);
    await page.locator("#video-playlist-sort-name").click();
    await humanPause(350);
    const searchQuery = playlistName.slice(0, Math.min(6, playlistName.length));
    await typeIntoInputHuman(page, "#video-playlist-load-filter-input", searchQuery);
    await humanPause(400);
  } else {
    // Clear any lingering filter text
    const filterInput = page.locator("#video-playlist-load-filter-input");
    const curVal = await filterInput.inputValue();
    if (curVal) {
      await typeIntoInputHuman(page, "#video-playlist-load-filter-input", "");
      await humanPause(250);
    }
  }

  const row = page.locator("#video-playlist-load-list .music-playlist-load-entry").filter({
    has: page.locator(`[role="cell"]`),
  });
  const matched = await page.evaluate((target) => {
    const entries = Array.from(document.querySelectorAll("#video-playlist-load-list .music-playlist-load-entry"));
    const exact = entries.find((el) => (el.dataset.playlistName || "").toLowerCase() === target.toLowerCase());
    return exact ? exact.dataset.playlistName : null;
  }, playlistName);
  if (!matched) {
    await page.locator("#video-playlist-load-cancel").click();
    await dialog.waitFor({ state: "hidden", timeout: 8000 });
    return { loaded: false, count: 0 };
  }

  const targetRow = page.locator(`#video-playlist-load-list .music-playlist-load-entry[data-playlist-name="${matched.replace(/"/g, '\\"')}"]`).first();
  await targetRow.scrollIntoViewIfNeeded();
  await targetRow.click();
  await humanPause(350);
  await page.locator("#video-playlist-load-confirm").click();
  await dialog.waitFor({ state: "hidden", timeout: 10000 });
  await page.waitForFunction(
    () => document.querySelectorAll("#video-playlist-list .music-playlist-row").length > 0,
    null,
    { timeout: 15000 }
  );
  await humanPause(HUMAN_BRIEF_MS);
  const count = await page.locator("#video-playlist-list .music-playlist-row").count();
  return { loaded: true, name: matched, count };
}

async function ensureTrackPanelOpen(page) {
  const trackPanel = page.locator("#video-track-panel");
  if (!(await trackPanel.evaluate((el) => el.open))) {
    await page.locator("#video-track-panel summary").click();
    await humanPause(HUMAN_BRIEF_MS);
  }
}

async function runVideoChaosSuite(opts) {
  let browser = null;
  let context = null;
  let page = null;
  let ownBrowser = false;
  let ownPage = false;

  const report = {
    startedAt: new Date().toISOString(),
    options: {
      url: opts.url,
      backend: opts.backend,
      playlists: opts.playlists,
      largePlaylist: opts.largePlaylist,
      soakMs: opts.soakMs,
    },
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
    http404s: [],
    http4xxUnexpected: [],
    consoleErrors409: 0,
    expectedInducedStop404s: 0,
    errors: [],
    readOnlyViolations: [],
  };
  let expectingInducedSessionStop404 = false;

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

    await installReadOnlyGuard(page, telemetry, report);

    page.on("pageerror", (err) => telemetry.errors.push(`pageerror: ${String(err)}`));
    page.on("console", (msg) => {
      if (msg.type() !== "error") return;
      const text = msg.text();
      if (text.includes("hls.light.mjs.map")) return;
      if (text.includes("status of 409 (Conflict)")) {
        telemetry.consoleErrors409 += 1;
        return;
      }
      if (expectingInducedSessionStop404 && text.includes("status of 404 (Not Found)")) {
        telemetry.expectedInducedStop404s += 1;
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
      } else if (status === 404) {
        telemetry.http404s.push({ status, url, ts: Date.now() });
      } else if (status >= 400 && status !== 409) {
        telemetry.http4xxUnexpected.push({ status, url });
      }
    });

    // =========================================================================
    // Scenario 1: Open Video Player, Sync Pull Real Playlists & Load Primary
    // =========================================================================
    let availablePlaylists = [];
    let primaryPlaylistName = "";
    let extraPlaylists = [];
    {
      const fails = [];
      const t0 = Date.now();
      const targetUrl = opts.path
        ? `${opts.url}/?backend=${encodeURIComponent(opts.backend)}&path=${encodeURIComponent(opts.path)}&path_schema=2`
        : `${opts.url}/?backend=${encodeURIComponent(opts.backend)}&path_schema=2`;
      await page.goto(targetUrl, { waitUntil: "domcontentloaded", timeout: 30000 });
      await waitBrowseReady(page, { timeoutMs: 30000 });

      await page.locator("#bottom-pane-mode").selectOption("video-player");
      await page.locator("#video-player-pane").waitFor({ state: "visible", timeout: 10000 });
      await humanPause(HUMAN_BRIEF_MS);

      // Verify controls remain visible and layout/audio buttons work on placeholder before any video loads
      const placeholderControls = await sampleVideoControlsUi(page);
      let placeholderFullWindowWorked = false;
      if (!placeholderControls.overlayVisible) {
        fails.push("controls overlay was hidden in placeholder state before any video was loaded");
      }
      if (placeholderControls.buttons.fullWindow?.disabled) {
        fails.push("#video-full-window-toggle was disabled in placeholder state");
      }
      if (placeholderControls.buttons.fullscreen?.disabled) {
        fails.push("#video-fullscreen-toggle was disabled in placeholder state");
      }
      if (placeholderControls.buttons.mute?.disabled || placeholderControls.buttons.volume?.disabled) {
        fails.push("mute/volume controls were disabled in placeholder state");
      }
      if (placeholderControls.overlayVisible && !placeholderControls.buttons.fullWindow?.disabled) {
        await page.locator("#video-full-window-toggle").click();
        await sleep(250);
        const phEntered = await sampleVideoControlsUi(page);
        await page.locator("#video-full-window-toggle").click();
        await sleep(250);
        const phExited = await sampleVideoControlsUi(page);
        placeholderFullWindowWorked = Boolean(phEntered.paneFullWindow && !phExited.paneFullWindow);
        if (!placeholderFullWindowWorked) {
          fails.push("Full Window toggle did not enter/exit cleanly in placeholder state");
        }
      }

      const pullRes = await syncPullRealPlaylists(page);
      availablePlaylists = await listAvailableRealPlaylists(page);
      if (availablePlaylists.length === 0) {
        fails.push("Sync Pull returned 0 real saved playlists");
      }

      const lowerMap = new Map(availablePlaylists.map((n) => [n.toLowerCase(), n]));
      const resolvedTargets = [];
      for (const wanted of opts.playlists) {
        const hit = lowerMap.get(wanted.toLowerCase());
        if (hit && !resolvedTargets.includes(hit)) resolvedTargets.push(hit);
      }
      if (resolvedTargets.length === 0 && availablePlaylists.length > 0) {
        resolvedTargets.push(...availablePlaylists.slice(0, 3));
      }
      primaryPlaylistName = resolvedTargets[0] || "";
      extraPlaylists = resolvedTargets.slice(1);

      let loadedInfo = { loaded: false, count: 0 };
      if (primaryPlaylistName) {
        loadedInfo = await openRealPlaylistByName(page, primaryPlaylistName, { exerciseFilterAndSort: true });
        if (!loadedInfo.loaded || loadedInfo.count === 0) {
          fails.push(`failed to load primary real playlist "${primaryPlaylistName}"`);
        }
      }

      const st = await sampleVideoState(page);
      recordScenario("1_sync_pull_real_playlists", {
        elapsedMs: Date.now() - t0,
        syncPullConfirmed: pullRes.confirmed,
        availablePlaylistCount: availablePlaylists.length,
        primaryPlaylistName,
        primaryEpisodeCount: loadedInfo.count,
        activePlaylistNameUi: st.activePlaylistName,
        extraPlaylistsPlanned: extraPlaylists,
      }, fails);
    }

    // =========================================================================
    // Scenario 2: Force ASS Burn-In Cold Start & 5s Real Watch Soak
    // =========================================================================
    {
      const fails = [];
      await ensureTrackPanelOpen(page);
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

      const firstRow = page.locator("#video-playlist-list .music-playlist-row").first();
      const tStart = Date.now();
      await firstRow.dblclick();

      // Verify controls stay visible & functional mid-load (probe/session create, while videoEl is hidden)
      let loadSamplesCount = 0;
      let loadBrokenSamples = 0;
      let playToggleDuringLoadWorked = false;
      let fullWindowDuringLoadWorked = false;
      for (let i = 0; i < 40; i += 1) {
        const ui = await sampleVideoControlsUi(page);
        if (!ui.loadingVisible) {
          if (i > 4 && !ui.videoHidden) break;
          await sleep(80);
          continue;
        }
        loadSamplesCount += 1;
        if (!ui.overlayVisible || ui.buttons.fullWindow?.disabled || ui.buttons.fullscreen?.disabled || ui.buttons.play?.disabled) {
          loadBrokenSamples += 1;
        }
        if (!playToggleDuringLoadWorked && ui.videoHidden && ui.overlayVisible && !ui.buttons.play?.disabled) {
          const beforeLabel = ui.buttons.play.ariaLabel;
          await page.locator("#video-play-toggle").click();
          await sleep(100);
          const afterPause = await sampleVideoControlsUi(page);
          await page.locator("#video-play-toggle").click();
          await sleep(100);
          const afterResume = await sampleVideoControlsUi(page);
          playToggleDuringLoadWorked = Boolean(
            beforeLabel !== afterPause.buttons.play?.ariaLabel
            && afterPause.buttons.play?.ariaLabel !== afterResume.buttons.play?.ariaLabel
          );
          if (!playToggleDuringLoadWorked) {
            fails.push(`Play/Pause button did not toggle during initial load while videoEl.hidden (${beforeLabel} -> ${afterPause.buttons.play?.ariaLabel} -> ${afterResume.buttons.play?.ariaLabel})`);
          }
        }
        if (!fullWindowDuringLoadWorked && ui.overlayVisible && !ui.buttons.fullWindow?.disabled) {
          await page.locator("#video-full-window-toggle").click();
          await sleep(120);
          const fwIn = await sampleVideoControlsUi(page);
          await page.locator("#video-full-window-toggle").click();
          await sleep(120);
          const fwOut = await sampleVideoControlsUi(page);
          fullWindowDuringLoadWorked = Boolean(fwIn.paneFullWindow && !fwOut.paneFullWindow);
          if (!fullWindowDuringLoadWorked) {
            fails.push("Full Window button did not toggle cleanly during initial load");
          }
        }
        await sleep(100);
      }
      if (loadBrokenSamples > 0) {
        fails.push(`controls vanished or buttons disabled during initial load (${loadBrokenSamples}/${loadSamplesCount} samples)`);
      }

      const dec = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.8 });
      const headDelta = telemetry.headFileRequests.length - headBefore;
      const newSessions = telemetry.sessionCreateRequests.slice(sessBefore);
      const forcedSent = newSessions.some((s) => s.body.includes("force_subtitle_burn_in=1"));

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

      recordScenario("2_real_playlist_burnin_cold_start_and_play", {
        playlist: primaryPlaylistName,
        title: afterPlay.title,
        ttffReadyMs: dec.readyMs,
        totalToAdvanceMs: Date.now() - tStart,
        advancedIn5s: advancedSec,
        playSamples,
        videoDims: `${afterPlay.videoWidth}x${afterPlay.videoHeight}`,
        forcedSent,
        headDelta,
        subSidecarDelta,
        audioTrackCount: afterPlay.audioOptions.length,
        subTrackCount: afterPlay.subOptions.length,
        loadSamplesCount,
        loadBrokenSamples,
        playToggleDuringLoadWorked,
        fullWindowDuringLoadWorked,
      }, fails);
    }

    // =========================================================================
    // Scenario 3: Jump Around in Video (+15/-15, Pointer Scrubs, In-Session
    //             Forward Jump inside Seek-Started Session, Back/Far & Paused Seek)
    // =========================================================================
    {
      const fails = [];
      const st0 = await sampleVideoState(page);
      const dur = st0.sliderMax || 1200;

      // +15s / +15s / -15s transport jumps at human pace
      await clickVideoControl(page, "#video-forward-15");
      await humanPause(HUMAN_THINK_MS);
      await clickVideoControl(page, "#video-forward-15");
      await humanPause(HUMAN_THINK_MS);
      await clickVideoControl(page, "#video-back-15");
      await humanPause(HUMAN_SKIP_PACE_MS);

      // Jump around with real pointer clicks: OP skip -> mid-episode -> seek-started session (~42%)
      const targets = [
        Math.min(100, dur * 0.08),
        Math.min(360, dur * 0.28),
        Math.min(600, dur * 0.42),
      ];
      for (let i = 0; i < targets.length - 1; i += 1) {
        await clickProgressSliderAtSeconds(page, targets[i]);
        await humanPause(HUMAN_SKIP_PACE_MS);
      }
      const midTarget = Math.round(targets[targets.length - 1]);
      const tSeekStart = Date.now();
      await clickProgressSliderAtSeconds(page, midTarget);
      await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
      const seekMs = Date.now() - tSeekStart;
      await humanPause(HUMAN_WATCH_MS);
      const stMid = await sampleVideoState(page);
      if (stMid.mediaError) fails.push(`media error after mid-episode scrub: ${JSON.stringify(stMid.mediaError)}`);
      if (stMid.loadingVisible) fails.push("loading overlay stuck visible after mid-episode scrub");

      // Wait for seek-started session to buffer >= 70s ahead, then jump IN-SESSION (+40..45s)
      let inSessionJumpInfo = { attempted: false };
      let activeSessionEncodedEnd = 0;
      const waitBufDeadline = Date.now() + 20000;
      while (Date.now() < waitBufDeadline) {
        const s = await fetchServerVideoStatus(opts.url);
        const sess = Array.isArray(s.active_sessions) && s.active_sessions.length ? s.active_sessions[0] : null;
        activeSessionEncodedEnd = Number(sess && sess.encoded_media_end_seconds) || 0;
        if (activeSessionEncodedEnd >= 70) break;
        await sleep(800);
      }
      const stBeforeInSession = await sampleVideoState(page);
      const jumpAheadSec = Math.min(45, Math.max(24, Math.floor(activeSessionEncodedEnd * 0.52)));
      const inSessionTarget = Math.min(Math.max(0, dur - 20), Math.round(stBeforeInSession.sliderValue + jumpAheadSec));
      if (activeSessionEncodedEnd >= 45 && inSessionTarget > stBeforeInSession.sliderValue + 15) {
        const createsBefore = telemetry.sessionCreateRequests.length;
        const segmentsBefore = telemetry.segmentRequests;
        const tInStart = Date.now();
        await clickProgressSliderAtSeconds(page, inSessionTarget);
        let inDec = null;
        try {
          inDec = await waitForVideoDecoding(page, { timeoutMs: 18000, minAdvanceSec: 1.0 });
        } catch (err) {
          fails.push(`in-session forward jump (+${jumpAheadSec}s inside seek-started session) hung: ${String(err)}`);
        }
        const inMs = Date.now() - tInStart;
        await humanPause(HUMAN_WATCH_MS);
        const stInAfter = await sampleVideoState(page);
        const createsDelta = telemetry.sessionCreateRequests.length - createsBefore;
        const segmentsDelta = telemetry.segmentRequests - segmentsBefore;
        inSessionJumpInfo = {
          attempted: true,
          encodedMediaEndBeforeSec: Math.round(activeSessionEncodedEnd * 10) / 10,
          jumpAheadSec,
          targetSec: inSessionTarget,
          landedSliderSec: stInAfter.sliderValue,
          recoveryMs: inMs,
          sessionCreatesDelta: createsDelta,
          segmentRequestsDelta: segmentsDelta,
          readyState: stInAfter.readyState,
        };
        if (stInAfter.mediaError) fails.push(`media error after in-session forward jump: ${JSON.stringify(stInAfter.mediaError)}`);
        if (stInAfter.loadingVisible) fails.push("loading overlay stuck after in-session forward jump");
        if (stInAfter.readyState < 3) fails.push(`stuck at readyState=${stInAfter.readyState} after in-session forward jump`);
        if (segmentsDelta > 35) fails.push(`segment reload storm after in-session forward jump: ${segmentsDelta} requests`);
        if (inDec && createsDelta > 1) fails.push(`session restart churn during in-session jump: ${createsDelta}`);
      }

      // Backward jump (~22%) then far forward jump (~78%)
      const backTarget = Math.max(40, Math.round(dur * 0.22));
      await clickProgressSliderAtSeconds(page, backTarget);
      await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
      await humanPause(HUMAN_THINK_MS);

      const farTarget = Math.min(dur - 45, Math.round(dur * 0.78));
      await clickProgressSliderAtSeconds(page, farTarget);
      await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
      await humanPause(HUMAN_THINK_MS);

      // Pause -> seek while paused (~35%) -> wait for overlay hide -> resume
      await clickVideoControl(page, "#video-play-toggle");
      await humanPause(HUMAN_BRIEF_MS);
      const pausedTarget = Math.max(60, Math.round(dur * 0.35));
      await clickProgressSliderAtSeconds(page, pausedTarget);
      await page.waitForFunction(
        () => {
          const loading = document.getElementById("video-loading-overlay");
          return !loading || loading.hidden || loading.classList.contains("hidden");
        },
        null,
        { timeout: opts.playTimeoutMs }
      );
      await humanPause(HUMAN_BRIEF_MS);
      const decAfterPausedSeek = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
      const srvStatus = await fetchServerVideoStatus(opts.url);

      if (decAfterPausedSeek.state.mediaError) fails.push(`media error after paused seek: ${JSON.stringify(decAfterPausedSeek.state.mediaError)}`);
      if ((srvStatus.session_count || 0) > 2) fails.push(`leaked sessions after jumping around: session_count=${srvStatus.session_count}`);

      recordScenario("3_jump_around_and_in_session_seek", {
        midTargetSec: midTarget,
        seekRecoveryMs: seekMs,
        inSessionJump: inSessionJumpInfo,
        backTargetSec: backTarget,
        farTargetSec: farTarget,
        pausedSeekTargetSec: pausedTarget,
        finalSliderSec: decAfterPausedSeek.state.sliderValue,
        serverSessionCount: srvStatus.session_count,
      }, fails);
    }

    // =========================================================================
    // Scenario 4: Subtitle Settings (Burn-in, Shadow, Stroke, Background Box,
    //             Size, Height Offset, Reset While Paused, WebVTT Opt-Out) & Audio
    // =========================================================================
    {
      const fails = [];
      await ensureTrackPanelOpen(page);
      const st0 = await sampleVideoState(page);
      const switched = {
        audio: false,
        subOff: false,
        subPgs: false,
        subBackAss: false,
        styleApplied: false,
        resetWhilePaused: false,
        webvttOptOutScrub: false,
      };

      if (st0.audioOptions.length >= 2) {
        const otherAudio = st0.audioOptions.find((o) => !o.selected && o.value !== "");
        if (otherAudio) {
          await page.locator("#video-audio-track").selectOption(otherAudio.value);
          await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
          await humanPause(HUMAN_WATCH_MS);
          switched.audio = true;
        }
      }

      const offOpt = st0.subOptions.find((o) => o.value === "");
      const pgsOpt = st0.subOptions.find((o) => /pgs|bitmap|hdmv/i.test(o.label));
      const assOpt = st0.subOptions.find((o) => o.value !== "" && !/pgs|bitmap|hdmv/i.test(o.label));

      if (offOpt) {
        await page.locator("#video-subtitle-track").selectOption("");
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_THINK_MS);
        switched.subOff = true;
      }

      if (pgsOpt) {
        await page.locator("#video-subtitle-track").selectOption(pgsOpt.value);
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_THINK_MS);
        switched.subPgs = true;
      }

      if (assOpt) {
        await page.locator("#video-subtitle-track").selectOption(assOpt.value);
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_THINK_MS);
        switched.subBackAss = true;

        // Exercise ALL subtitle style controls at human speed:
        // drop shadow OFF, text stroke OFF, background box ON, font size 36, height offset 24 -> Apply
        const sessBefore = telemetry.sessionCreateRequests.length;
        await page.locator("#video-subtitle-shadow-enabled").uncheck();
        await humanPause(300);
        await page.locator("#video-subtitle-stroke-enabled").uncheck();
        await humanPause(300);
        await page.locator("#video-subtitle-background-enabled").check();
        await humanPause(300);
        await typeIntoInputHuman(page, "#video-subtitle-font-size", "36");
        await typeIntoInputHuman(page, "#video-subtitle-offset", "24");
        await humanPause(HUMAN_BRIEF_MS);
        await page.locator("#video-subtitle-style-apply").click();
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_WATCH_MS);
        const styleSess = telemetry.sessionCreateRequests.slice(sessBefore);
        const sawStyle = styleSess.some(
          (s) =>
            s.body.includes("subtitle_background_enabled=1") &&
            s.body.includes("force_subtitle_burn_in=1")
        );
        if (!sawStyle) fails.push("style Apply did not restart forced burn-in session with subtitle_background_enabled=1");
        switched.styleApplied = sawStyle;

        // Pause -> click Reset Default Style -> verify defaults restored -> resume cleanly
        await clickVideoControl(page, "#video-play-toggle");
        await humanPause(HUMAN_BRIEF_MS);
        await page.locator("#video-subtitle-style-reset").click();
        await humanPause(HUMAN_THINK_MS);
        const afterResetVals = await page.evaluate(() => ({
          shadow: Boolean(document.getElementById("video-subtitle-shadow-enabled")?.checked),
          stroke: Boolean(document.getElementById("video-subtitle-stroke-enabled")?.checked),
          bg: Boolean(document.getElementById("video-subtitle-background-enabled")?.checked),
          fontSize: String(document.getElementById("video-subtitle-font-size")?.value || ""),
          offset: String(document.getElementById("video-subtitle-offset")?.value || ""),
        }));
        if (!afterResetVals.shadow || !afterResetVals.stroke || afterResetVals.bg) {
          fails.push(`Reset Default Style did not restore checkbox defaults: ${JSON.stringify(afterResetVals)}`);
        }
        // Wait for overlay to settle and resume playback
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        switched.resetWhilePaused = true;

        // WebVTT sidecar opt-out + scrub past 300s + restore Force Burn-in ON
        const forceBox = page.locator("#video-subtitle-force-burnin");
        if (await forceBox.isChecked()) {
          await forceBox.uncheck();
          await humanPause(HUMAN_BRIEF_MS);
          await page.locator("#video-subtitle-style-apply").click();
        }
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        const stVtt0 = await sampleVideoState(page);
        const vttJumpTarget = Math.min(Math.max(420, (stVtt0.sliderMax || 1000) * 0.62), (stVtt0.sliderMax || 1000) - 40);
        await clickProgressSliderAtSeconds(page, vttJumpTarget);
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_WATCH_MS);
        const stVttAfter = await sampleVideoState(page);
        if (stVttAfter.subBannerVisible) fails.push("subtitle failure banner appeared in WebVTT opt-out mode");
        if (stVttAfter.loadingVisible) fails.push("Waiting for subtitles stuck in WebVTT opt-out mode");
        if (stVttAfter.mediaError) fails.push(`media error in WebVTT opt-out mode: ${JSON.stringify(stVttAfter.mediaError)}`);
        switched.webvttOptOutScrub = true;

        // Restore Force Burn-in ON for subsequent tests
        await forceBox.check();
        await humanPause(HUMAN_BRIEF_MS);
        await page.locator("#video-subtitle-style-apply").click();
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_THINK_MS);
      }

      const stEnd = await sampleVideoState(page);
      if (stEnd.mediaError) fails.push(`media error after subtitle/audio settings: ${JSON.stringify(stEnd.mediaError)}`);
      recordScenario("4_subtitle_settings_and_audio_tracks", { switched, finalStatus: stEnd.status }, fails);
    }

    // =========================================================================
    // Scenario 5: Fullscreen, Window Fullscreen, Bottom-Pane Full Window,
    //             Minimize & Restore, Pause/Play, Space Shortcut & Volume/Mute
    // =========================================================================
    {
      const fails = [];
      const checks = {
        pausePlayButton: false,
        stageClickAndSpace: false,
        volumeAndMute: false,
        videoFullWindow: false,
        browserFullscreenRequested: false,
        browserFullscreenActive: false,
        bottomPaneFullWindow: false,
        bottomPaneMinimizeRestore: false,
      };

      // 5a. Pause / Play via transport button
      await clickVideoControl(page, "#video-play-toggle");
      await humanPause(HUMAN_THINK_MS);
      const stPaused1 = await sampleVideoState(page);
      if (!stPaused1.paused) fails.push("Play/Pause button did not pause active video");
      const tPaused = stPaused1.currentTime;
      await sleep(800);
      const stPaused2 = await sampleVideoState(page);
      if (Math.abs(stPaused2.currentTime - tPaused) > 0.35) {
        fails.push(`video kept advancing while paused (${tPaused} -> ${stPaused2.currentTime})`);
      }
      await clickVideoControl(page, "#video-play-toggle");
      await waitForVideoDecoding(page, { timeoutMs: 12000, minAdvanceSec: 0.5 });
      checks.pausePlayButton = true;

      // 5b. Stage click to pause -> Space resume -> Space pause -> Space inside input ignored -> Play
      await page.locator("#video-playback-stage").click({ position: { x: 40, y: 40 } });
      await humanPause(HUMAN_THINK_MS);
      const afterStageClick = await sampleVideoState(page);
      if (!afterStageClick.paused) fails.push("Clicking video playback stage did not pause active playback");
      await page.keyboard.press("Space");
      await humanPause(HUMAN_THINK_MS);
      const afterSpaceResume = await sampleVideoState(page);
      if (afterStageClick.paused && afterSpaceResume.paused) fails.push("Space shortcut did not resume paused playback");
      await page.keyboard.press("Space");
      await humanPause(HUMAN_THINK_MS);
      const afterSpacePause = await sampleVideoState(page);
      if (!afterSpaceResume.paused && !afterSpacePause.paused) fails.push("Space shortcut did not pause active playback");

      const fontInput = page.locator("#video-subtitle-font-size");
      if (await fontInput.isVisible()) {
        await fontInput.click();
        await sleep(200);
        await page.keyboard.press("Space");
        await humanPause(HUMAN_BRIEF_MS);
        const afterInputSpace = await sampleVideoState(page);
        if (afterInputSpace.paused !== afterSpacePause.paused) {
          fails.push("Space inside subtitle font size input hijacked video playback");
        }
        await typeIntoInputHuman(page, "#video-subtitle-font-size", "28");
      }
      if ((await sampleVideoState(page)).paused) {
        await clickVideoControl(page, "#video-play-toggle");
        await waitForVideoDecoding(page, { timeoutMs: 12000, minAdvanceSec: 0.4 });
      }
      checks.stageClickAndSpace = true;

      // 5c. Mute & Volume slider
      const muteBtn = page.locator("#video-mute-toggle");
      if (await muteBtn.isEnabled()) {
        await clickVideoControl(page, "#video-mute-toggle");
        await humanPause(HUMAN_BRIEF_MS);
        const stMuted = await sampleVideoState(page);
        if (!stMuted.muted) fails.push("Mute button did not mute video");
        await clickVolumeSliderAtFraction(page, 0.45);
        await humanPause(HUMAN_BRIEF_MS);
        const stVol = await sampleVideoState(page);
        if (stVol.muted) {
          await clickVideoControl(page, "#video-mute-toggle");
          await humanPause(HUMAN_BRIEF_MS);
        }
        checks.volumeAndMute = true;
      }

      // 5d. Video Full Window enter -> +15s & pause/play inside full window -> exit
      const fwBtn = page.locator("#video-full-window-toggle");
      if (await fwBtn.isEnabled()) {
        await clickVideoControl(page, "#video-full-window-toggle");
        await humanPause(HUMAN_THINK_MS);
        const pressedEnter = await fwBtn.getAttribute("aria-pressed");
        if (pressedEnter !== "true") fails.push(`video full-window did not set aria-pressed=true (got ${pressedEnter})`);
        await clickVideoControl(page, "#video-forward-15");
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await clickVideoControl(page, "#video-play-toggle");
        await humanPause(HUMAN_BRIEF_MS);
        await clickVideoControl(page, "#video-play-toggle");
        await waitForVideoDecoding(page, { timeoutMs: 12000, minAdvanceSec: 0.4 });
        await clickVideoControl(page, "#video-full-window-toggle");
        await humanPause(HUMAN_THINK_MS);
        const pressedExit = await fwBtn.getAttribute("aria-pressed");
        if (pressedExit !== "false") fails.push(`video full-window did not exit cleanly (aria-pressed=${pressedExit})`);
        checks.videoFullWindow = true;
      }

      // 5e. Browser Fullscreen enter -> watch -> exit
      const fsBtn = page.locator("#video-fullscreen-toggle");
      if (await fsBtn.isEnabled()) {
        await clickVideoControl(page, "#video-fullscreen-toggle");
        await humanPause(HUMAN_THINK_MS);
        checks.browserFullscreenRequested = true;
        const stFs = await sampleVideoState(page);
        checks.browserFullscreenActive = stFs.fullscreenActive;
        if (stFs.fullscreenActive) {
          await humanPause(HUMAN_BRIEF_MS);
          await clickVideoControl(page, "#video-fullscreen-toggle");
          await humanPause(HUMAN_THINK_MS);
          // Fallback exit if button didn't exit
          if ((await sampleVideoState(page)).fullscreenActive) {
            await page.evaluate(() => document.exitFullscreen && document.exitFullscreen()).catch(() => {});
            await humanPause(HUMAN_BRIEF_MS);
          }
          if ((await sampleVideoState(page)).fullscreenActive) {
            fails.push("browser fullscreen did not exit cleanly");
          }
        }
        await waitForVideoDecoding(page, { timeoutMs: 12000, minAdvanceSec: 0.4 });
      }

      // 5f. Bottom-pane Full Window expand -> verify playback continues
      const bpFullBtn = page.locator("#bottom-pane-full-window-toggle");
      const bpMinBtn = page.locator("#bottom-pane-minimize");
      if (await bpFullBtn.isVisible() && (await bpFullBtn.isEnabled())) {
        const hBefore = (await sampleVideoState(page)).logPanelHeight;
        await bpFullBtn.click();
        await humanPause(HUMAN_THINK_MS);
        const stBpFull = await sampleVideoState(page);
        if (stBpFull.logPanelHeight < 650) {
          fails.push(`bottom-pane full-window did not expand panel (height=${stBpFull.logPanelHeight}px, before=${hBefore}px)`);
        }
        await waitForVideoDecoding(page, { timeoutMs: 12000, minAdvanceSec: 0.5 });
        checks.bottomPaneFullWindow = true;
      }

      // 5g. Bottom-pane Minimize -> wait 1.5s while minimized -> Restore -> verify video healthy
      if (await bpMinBtn.isVisible()) {
        await bpMinBtn.click();
        await humanPause(1500);
        const stMin = await sampleVideoState(page);
        if (stMin.logPanelHeight > 90) {
          fails.push(`bottom-pane minimize did not collapse panel (height=${stMin.logPanelHeight}px)`);
        }
        if (stMin.mediaError) {
          fails.push(`media error while bottom panel minimized: ${JSON.stringify(stMin.mediaError)}`);
        }
        // Click minimize button again (now in Restore mode) to restore panel
        await bpMinBtn.click();
        await humanPause(HUMAN_THINK_MS);
        const stRestored = await sampleVideoState(page);
        if (stRestored.logPanelHeight < 200) {
          fails.push(`bottom-pane restore did not restore height (height=${stRestored.logPanelHeight}px)`);
        }
        await waitForVideoDecoding(page, { timeoutMs: 15000, minAdvanceSec: 0.5 });
        checks.bottomPaneMinimizeRestore = true;
      }

      const stEnd = await sampleVideoState(page);
      if (stEnd.mediaError) fails.push(`media error after layout/control tests: ${JSON.stringify(stEnd.mediaError)}`);
      recordScenario("5_fullscreen_fullwindow_minimize_pause_play_volume", {
        checks,
        finalLogPanelHeight: stEnd.logPanelHeight,
        paused: stEnd.paused,
      }, fails);
    }

    // =========================================================================
    // Scenario 5b: Button Resilience Across Hover-Idle, Full-Window Next
    //              Transition, Paused Mouseleave, Session Expiry & Narrow Layout
    // =========================================================================
    {
      const fails = [];
      const resChecks = {
        hoverIdleKeptControlsVisible: false,
        fullWindowNextTransitionBrokenSamples: 0,
        pausedMouseLeaveKeptControlsVisible: false,
        sessionStopDetectedInFullWindow: false,
        sessionStopControlsAndExitWorked: false,
        sessionStopDblClickExitWorked: false,
        sessionStopPlayRecoveryWorked: false,
        narrowFullWindowStageHeight: 0,
      };

      // 5b-1. Hover over #video-full-window-toggle during active playback for > 2.8s idle timeout
      await revealVideoControls(page);
      const fwLoc = page.locator("#video-full-window-toggle");
      const fwBox = await fwLoc.boundingBox();
      if (fwBox && fwBox.width > 0 && fwBox.height > 0) {
        await page.mouse.move(fwBox.x + fwBox.width / 2, fwBox.y + fwBox.height / 2, { steps: 4 });
        await sleep(3300);
        const afterIdleHover = await sampleVideoControlsUi(page);
        resChecks.hoverIdleKeptControlsVisible = afterIdleHover.overlayVisible;
        if (!afterIdleHover.overlayVisible) {
          fails.push("controls overlay vanished under cursor while hovering #video-full-window-toggle for 3.3s");
        }
        // Enter Full Window right from hovered button
        if (afterIdleHover.overlayVisible) {
          await fwLoc.click();
          await sleep(300);
        } else {
          await clickVideoControl(page, "#video-full-window-toggle");
          await sleep(300);
        }
      } else {
        await clickVideoControl(page, "#video-full-window-toggle");
        await sleep(300);
      }

      // 5b-2. Click #video-next while IN Full Window and sample throughout load transition
      const stBeforeNext = await sampleVideoState(page);
      if (stBeforeNext.playlistCount >= 2) {
        await clickVideoControl(page, "#video-next");
        let transitionSamples = 0;
        let brokenTransitionSamples = 0;
        for (let i = 0; i < 45; i += 1) {
          const ui = await sampleVideoControlsUi(page);
          transitionSamples += 1;
          if (
            !ui.overlayVisible
            || !ui.paneFullWindow
            || ui.buttons.fullWindow?.disabled
            || !ui.buttons.fullWindow?.isActive
            || ui.buttons.fullWindow?.ariaPressed !== "true"
            || ui.buttons.fullscreen?.disabled
            || ui.buttons.play?.disabled
          ) {
            brokenTransitionSamples += 1;
          }
          if (!ui.loadingVisible && !ui.videoHidden && i >= 10) break;
          await sleep(100);
        }
        resChecks.fullWindowNextTransitionBrokenSamples = brokenTransitionSamples;
        if (brokenTransitionSamples > 0) {
          fails.push(`buttons disabled/hidden or lost active state during Full Window #video-next transition (${brokenTransitionSamples}/${transitionSamples} samples)`);
        }
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
      }

      // 5b-3. Pause & move mouse off stage -> controls must stay visible while paused
      await clickVideoControl(page, "#video-play-toggle");
      await sleep(250);
      await page.mouse.move(4, 4, { steps: 3 });
      await sleep(400);
      const pausedLeaveUi = await sampleVideoControlsUi(page);
      resChecks.pausedMouseLeaveKeptControlsVisible = pausedLeaveUi.overlayVisible;
      if (!pausedLeaveUi.overlayVisible) {
        fails.push("controls overlay hid on mouseleave while playback was paused");
      }
      await clickVideoControl(page, "#video-play-toggle");
      await waitForVideoDecoding(page, { timeoutMs: 12000, minAdvanceSec: 0.4 });

      // 5b-4. Simulate long-playback session expiry/stop externally while IN Full Window
      //       (stops ONLY the active HLS session created by this browser via /video/endpoints/session/stop)
      expectingInducedSessionStop404 = true;
      try {
        const srvBeforeStop = await fetchServerVideoStatus(opts.url);
        const activeSessions = Array.isArray(srvBeforeStop.active_sessions) ? srvBeforeStop.active_sessions : [];
        for (const sess of activeSessions) {
          if (!sess || !sess.session_id) continue;
          await page.request.post(`${opts.url}/video/endpoints/session/stop`, {
            form: { id: String(sess.session_id) },
          });
        }
        // Wait for client progress report or HLS error to detect missing session
        for (let i = 0; i < 60; i += 1) {
          const ui = await sampleVideoControlsUi(page);
          if (
            ui.placeholderVisible
            || /stopped|not found|longer available|expired|evicted/i.test(ui.statusText)
          ) {
            resChecks.sessionStopDetectedInFullWindow = true;
            break;
          }
          await sleep(250);
        }
        if (!resChecks.sessionStopDetectedInFullWindow) {
          fails.push("client did not detect externally stopped HLS session within 15s");
        } else {
          await sleep(300);
          const missingUi = await sampleVideoControlsUi(page);
          if (
            !missingUi.overlayVisible
            || missingUi.buttons.fullWindow?.disabled
            || missingUi.buttons.fullscreen?.disabled
            || missingUi.buttons.play?.disabled
            || (stBeforeNext.playlistCount >= 2 && missingUi.buttons.prev?.disabled && missingUi.buttons.next?.disabled)
          ) {
            fails.push(`user trapped after session missing in Full Window: ${JSON.stringify(missingUi)}`);
          } else {
            // Test button exit from Full Window
            await page.locator("#video-full-window-toggle").click();
            await sleep(300);
            const afterBtnExit = await sampleVideoControlsUi(page);
            resChecks.sessionStopControlsAndExitWorked = !afterBtnExit.paneFullWindow;
            if (!resChecks.sessionStopControlsAndExitWorked) {
              fails.push("#video-full-window-toggle failed to exit Full Window after session stopped");
            }
            // Re-enter Full Window and verify surface double-click exits cleanly with no session
            await page.locator("#video-full-window-toggle").click();
            await sleep(250);
            const stageBox = await page.locator("#video-playback-stage").boundingBox();
            if (stageBox) {
              await page.mouse.dblclick(stageBox.x + stageBox.width / 2, stageBox.y + stageBox.height / 2);
              await sleep(300);
            }
            const afterDblExit = await sampleVideoControlsUi(page);
            resChecks.sessionStopDblClickExitWorked = !afterDblExit.paneFullWindow;
            if (!resChecks.sessionStopDblClickExitWorked) {
              fails.push("stage double-click failed to exit Full Window after session stopped");
            }
            // Ensure exited from Full Window before testing Play recovery
            if (afterDblExit.paneFullWindow) {
              await page.keyboard.press("Escape");
              await sleep(250);
            }
            // Test Play button recovery starts a fresh session & resumes decoding
            await page.locator("#video-play-toggle").click();
            await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
            resChecks.sessionStopPlayRecoveryWorked = true;
          }
        }
      } finally {
        expectingInducedSessionStop404 = false;
      }

      // 5b-5. Narrow viewport (700x700) Full Window fills viewport height instead of collapsing to row 3
      const prevViewport = page.viewportSize() || { width: 1280, height: 800 };
      try {
        await page.setViewportSize({ width: 700, height: 700 });
        await sleep(400);
        await clickVideoControl(page, "#video-full-window-toggle");
        await sleep(350);
        const narrowFw = await sampleVideoControlsUi(page);
        resChecks.narrowFullWindowStageHeight = narrowFw.stageHeight;
        if (!narrowFw.paneFullWindow || narrowFw.stageHeight < 520) {
          fails.push(`narrow viewport Full Window stage collapsed (paneFullWindow=${narrowFw.paneFullWindow}, stageHeight=${narrowFw.stageHeight}px / 700px)`);
        }
        await clickVideoControl(page, "#video-full-window-toggle");
        await sleep(350);
      } finally {
        await page.setViewportSize(prevViewport);
        await sleep(400);
      }

      // Return to Episode 1 (if we advanced to Episode 2) so Scenario 6 starts cleanly
      if (stBeforeNext.playlistCount >= 2) {
        await clickVideoControl(page, "#video-previous");
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
      }

      recordScenario("5b_controls_resilience_transitions_expiry_and_narrow", resChecks, fails);
    }

    // =========================================================================
    // Scenario 6: Forward/Next Video, Previous Video, Rapid Double-Skip,
    //             Shuffle & Loop Toggles in Real Playlist
    // =========================================================================
    {
      const fails = [];
      const stBefore = await sampleVideoState(page);
      if (stBefore.playlistCount >= 2) {
        // Next video (Ep 2) + jump around in Ep 2
        await clickVideoControl(page, "#video-next");
        const decEp2 = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
        if (decEp2.state.title === stBefore.title) {
          fails.push(`#video-next did not change episode (still "${decEp2.state.title}")`);
        }
        await humanPause(HUMAN_THINK_MS);
        await clickVideoControl(page, "#video-forward-15");
        await humanPause(HUMAN_THINK_MS);
        const ep2Dur = decEp2.state.sliderMax || 1200;
        await clickProgressSliderAtSeconds(page, Math.round(ep2Dur * 0.35));
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_THINK_MS);

        // Rapid human double-skip: Next -> pause 1.1s mid-load -> Next again
        let titleAfterDoubleSkip = "";
        if (stBefore.playlistCount >= 4) {
          await clickVideoControl(page, "#video-next");
          await humanPause(HUMAN_THINK_MS);
          await clickVideoControl(page, "#video-next");
          const decSkip = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
          titleAfterDoubleSkip = decSkip.state.title;
          await humanPause(HUMAN_WATCH_MS);
          if (decSkip.state.mediaError) fails.push(`media error after rapid double-skip: ${JSON.stringify(decSkip.state.mediaError)}`);

          // Previous video
          await clickVideoControl(page, "#video-previous");
          const decPrev = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
          if (decPrev.state.title === titleAfterDoubleSkip) {
            fails.push(`#video-previous did not step back from "${titleAfterDoubleSkip}"`);
          }
          await humanPause(HUMAN_THINK_MS);
        }

        // Toggle Shuffle + Loop ON -> Next video -> verify decode -> toggle OFF
        await clickVideoControl(page, "#video-shuffle-toggle");
        await humanPause(350);
        await clickVideoControl(page, "#video-loop-toggle");
        await humanPause(350);
        await clickVideoControl(page, "#video-next");
        const decShuf = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
        await humanPause(HUMAN_THINK_MS);
        await clickVideoControl(page, "#video-shuffle-toggle");
        await humanPause(300);
        await clickVideoControl(page, "#video-loop-toggle");
        await humanPause(300);

        const srvStatus = await fetchServerVideoStatus(opts.url);
        if (decShuf.state.mediaError) fails.push(`media error after shuffle/next: ${JSON.stringify(decShuf.state.mediaError)}`);
        if ((srvStatus.session_count || 0) > 2) {
          fails.push(`leaked sessions after episode switching: session_count=${srvStatus.session_count}`);
        }
        recordScenario("6_forward_next_prev_shuffle_loop_and_rapid_skip", {
          ep2Title: decEp2.state.title,
          titleAfterDoubleSkip,
          shuffledTitle: decShuf.state.title,
          serverSessionCount: srvStatus.session_count,
        }, fails);
      } else {
        recordScenario("6_forward_next_prev_shuffle_loop_and_rapid_skip", { skipped: true, reason: "fewer than 2 episodes" }, []);
      }
    }

    // =========================================================================
    // Scenario 7: Multi-Playlist Diverse-Codec Tour (AV1 MKV, 1080p MP4,
    //             HEVC+AC3 5.1 MKV, etc.) — Play, Jump, Pause/Play, Layout, Next
    // =========================================================================
    {
      const fails = [];
      const toured = [];
      for (const plName of extraPlaylists) {
        const entry = {
          playlist: plName,
          loaded: false,
          episodesPlayed: [],
          jumpsOk: false,
          nextOk: false,
        };
        try {
          const loaded = await openRealPlaylistByName(page, plName);
          entry.loaded = loaded.loaded;
          entry.episodeCount = loaded.count;
          if (!loaded.loaded || loaded.count === 0) {
            fails.push(`could not load playlist "${plName}"`);
            toured.push(entry);
            continue;
          }

          // Double-click Episode 1
          await page.locator("#video-playlist-list .music-playlist-row").first().dblclick();
          const dec1 = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.8 });
          entry.episodesPlayed.push({
            title: dec1.state.title,
            readyMs: dec1.readyMs,
            dims: `${dec1.state.videoWidth}x${dec1.state.videoHeight}`,
            subCount: dec1.state.subOptions.length,
          });
          await humanPause(HUMAN_WATCH_MS);

          // Jump around: ~25%, +15s, ~58%, pause & resume
          const dur = dec1.state.sliderMax || 1200;
          const segsBefore = telemetry.segmentRequests;
          await clickProgressSliderAtSeconds(page, Math.max(45, Math.round(dur * 0.25)));
          await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
          await humanPause(HUMAN_THINK_MS);

          await clickVideoControl(page, "#video-forward-15");
          await humanPause(HUMAN_THINK_MS);

          await clickProgressSliderAtSeconds(page, Math.min(dur - 45, Math.round(dur * 0.58)));
          const decJump = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
          await humanPause(HUMAN_THINK_MS);

          // Pause & resume
          await clickVideoControl(page, "#video-play-toggle");
          await humanPause(HUMAN_BRIEF_MS);
          await clickVideoControl(page, "#video-play-toggle");
          await waitForVideoDecoding(page, { timeoutMs: 12000, minAdvanceSec: 0.4 });
          entry.jumpsOk = true;
          entry.segmentsDuringJumps = telemetry.segmentRequests - segsBefore;

          // Toggle video full-window briefly on every other playlist
          const fwBtn = page.locator("#video-full-window-toggle");
          if (await fwBtn.isEnabled()) {
            await clickVideoControl(page, "#video-full-window-toggle");
            await humanPause(HUMAN_BRIEF_MS);
            await clickVideoControl(page, "#video-full-window-toggle");
            await humanPause(HUMAN_BRIEF_MS);
          }

          if (decJump.state.mediaError) {
            fails.push(`[${plName}] media error after jumps: ${JSON.stringify(decJump.state.mediaError)}`);
          }

          // Advance to Episode 2 via #video-next and jump to ~30%
          if (loaded.count >= 2 && (await page.locator("#video-next").isEnabled())) {
            await clickVideoControl(page, "#video-next");
            const dec2 = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
            if (dec2.state.title === dec1.state.title) {
              fails.push(`[${plName}] #video-next kept same episode "${dec2.state.title}"`);
            }
            const dur2 = dec2.state.sliderMax || 1200;
            await clickProgressSliderAtSeconds(page, Math.max(45, Math.round(dur2 * 0.30)));
            const dec2Jump = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
            await humanPause(HUMAN_THINK_MS);
            entry.episodesPlayed.push({
              title: dec2.state.title,
              readyMs: dec2.readyMs,
              dims: `${dec2Jump.state.videoWidth}x${dec2Jump.state.videoHeight}`,
            });
            entry.nextOk = true;
          }

          const srv = await fetchServerVideoStatus(opts.url);
          entry.serverSessionCount = srv.session_count;
          if ((srv.session_count || 0) > 2) {
            fails.push(`[${plName}] leaked sessions: session_count=${srv.session_count}`);
          }
        } catch (err) {
          fails.push(`[${plName}] error: ${err && err.message ? err.message : String(err)}`);
        }
        toured.push(entry);
      }
      recordScenario("7_multi_playlist_diverse_codecs_tour", {
        playlistsToured: toured.length,
        details: toured,
      }, fails);
    }

    // =========================================================================
    // Scenario 8: Large Real Playlist (conan_all, 982 items) + Recent Videos
    // =========================================================================
    {
      const fails = [];
      let largeInfo = { skipped: true };
      const hasLarge = opts.includeLargePlaylist &&
        availablePlaylists.some((n) => n.toLowerCase() === opts.largePlaylist.toLowerCase());
      if (hasLarge) {
        const tLoad = Date.now();
        const loaded = await openRealPlaylistByName(page, opts.largePlaylist);
        const renderMs = Date.now() - tLoad;
        if (!loaded.loaded || loaded.count < 10) {
          fails.push(`large playlist "${opts.largePlaylist}" failed to load (count=${loaded.count})`);
        } else {
          // Play an episode, jump to ~40%
          await page.locator("#video-playlist-list .music-playlist-row").first().dblclick();
          const decLarge = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.6 });
          const durL = decLarge.state.sliderMax || 1200;
          await clickProgressSliderAtSeconds(page, Math.max(45, Math.round(durL * 0.40)));
          await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
          await humanPause(HUMAN_THINK_MS);
          largeInfo = {
            skipped: false,
            name: loaded.name,
            episodeCount: loaded.count,
            renderMs,
            title: decLarge.state.title,
            readyMs: decLarge.readyMs,
          };
        }
      }

      // Open Recent Videos modal, verify entries exist, pick a recent video and play it
      await page.locator("#video-playlist-recent").click();
      const recentDialog = page.locator("#video-playlist-recent-dialog");
      await recentDialog.waitFor({ state: "visible", timeout: 10000 });
      await humanPause(HUMAN_BRIEF_MS);
      const recentRows = page.locator("#video-playlist-recent-list .music-playlist-row");
      const recentCount = await recentRows.count();
      let reopenedRecent = false;
      if (recentCount === 0) {
        fails.push("Recent Videos dialog showed 0 entries after playing multiple episodes");
        await page.locator("#video-playlist-recent-cancel").click();
      } else {
        // Click a previous recent item (index 1 if available, else 0) and confirm OK
        const pickIdx = recentCount >= 2 ? 1 : 0;
        await recentRows.nth(pickIdx).click();
        await humanPause(350);
        await page.locator("#video-playlist-recent-confirm").click();
        await recentDialog.waitFor({ state: "hidden", timeout: 10000 });
        await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_THINK_MS);
        reopenedRecent = true;
      }

      recordScenario("8_large_playlist_and_recent_videos", {
        largePlaylist: largeInfo,
        recentCount,
        reopenedRecent,
      }, fails);
    }

    // =========================================================================
    // Scenario 9: Mobile/iPhone Virtual VOD on Real Synced Playlist + WebVTT
    // =========================================================================
    if (!opts.cdp && !opts.skipMobile) {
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
        await installReadOnlyGuard(mobPage, telemetry, report, "mobile");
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

        await mobPage.goto(`${opts.url}/?backend=${encodeURIComponent(opts.backend)}&path_schema=2`, { waitUntil: "domcontentloaded", timeout: 30000 });
        await waitBrowseReady(mobPage, { timeoutMs: 30000 });
        await mobPage.locator("#bottom-pane-mode").selectOption("video-player");
        await mobPage.locator("#video-player-pane").waitFor({ state: "visible", timeout: 10000 });
        await humanPause(HUMAN_BRIEF_MS);

        // Sync Pull real playlists on mobile and open primary playlist
        await syncPullRealPlaylists(mobPage);
        const mobLoaded = await openRealPlaylistByName(mobPage, primaryPlaylistName || "eureka seven");
        if (!mobLoaded.loaded || mobLoaded.count === 0) {
          fails.push(`mobile failed to load real playlist "${primaryPlaylistName}"`);
        }

        // Force Burn-in OFF to test WebVTT sidecar waiting path on mobile Virtual VOD
        await ensureTrackPanelOpen(mobPage);
        const mobForceBox = mobPage.locator("#video-subtitle-force-burnin");
        if (await mobForceBox.isChecked()) {
          await mobForceBox.uncheck();
          await humanPause(HUMAN_BRIEF_MS);
          await mobPage.locator("#video-subtitle-style-apply").click();
          await humanPause(HUMAN_BRIEF_MS);
        }

        await mobPage.locator("#video-playlist-list .music-playlist-row").first().dblclick();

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
        if (!sawVirtualVodParam) fails.push("mobile iPhone session did not send virtual_vod=1");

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
        if (mobInit.state.horizontalOverflowPx > 8) {
          fails.push(`mobile 390x844 horizontal overflow: ${mobInit.state.horizontalOverflowPx}px`);
        }

        // Pause -> scrub far past 300s (~55%) -> overlay must dismiss -> resume & decode
        const dur = initChecks.sliderMax || 1200;
        const farTarget = Math.min(dur - 60, Math.max(420, Math.round(dur * 0.55)));
        const sessCountBeforeScrub = mobTelemetry.sessionCreates.length;
        await clickVideoControl(mobPage, "#video-play-toggle");
        await humanPause(HUMAN_BRIEF_MS);
        await clickProgressSliderAtSeconds(mobPage, farTarget);
        await mobPage.waitForFunction(
          () => {
            const loading = document.getElementById("video-loading-overlay");
            return !loading || loading.hidden || loading.classList.contains("hidden");
          },
          null,
          { timeout: opts.playTimeoutMs }
        );
        await humanPause(HUMAN_THINK_MS);
        const mobAfterFar = await waitForVideoDecoding(mobPage, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        if (mobTelemetry.sessionCreates.length !== sessCountBeforeScrub) {
          fails.push(`mobile Virtual VOD scrub recreated session (${sessCountBeforeScrub} -> ${mobTelemetry.sessionCreates.length})`);
        }
        if (mobAfterFar.state.mediaError) fails.push(`mobile media error after far scrub: ${JSON.stringify(mobAfterFar.state.mediaError)}`);

        // Backward scrub (~20%) + Next video on mobile
        const backTarget = Math.max(60, Math.round(dur * 0.2));
        await clickProgressSliderAtSeconds(mobPage, backTarget);
        await waitForVideoDecoding(mobPage, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
        await humanPause(HUMAN_THINK_MS);

        if (mobLoaded.count >= 2 && (await mobPage.locator("#video-next").isEnabled())) {
          await clickVideoControl(mobPage, "#video-next");
          await waitForVideoDecoding(mobPage, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
          await humanPause(HUMAN_THINK_MS);
        }

        if (mobTelemetry.http5xx.length > 0) {
          fails.push(`mobile HTTP 5xx: ${mobTelemetry.http5xx.map((e) => `${e.status} ${e.url}`).join("; ")}`);
        }
        if (mobTelemetry.errors.length > 0) {
          fails.push(`mobile browser errors: ${mobTelemetry.errors.slice(0, 3).join("; ")}`);
        }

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
          fails.push(`mobile Virtual VOD session leaked after unload: ${leakedMobSessions.map((s) => s.session_id).join(",")}`);
        }

        recordScenario("9_mobile_virtual_vod_real_playlist", {
          playlist: primaryPlaylistName,
          sawVirtualVodParam,
          initProcessedRange: [initChecks.processedStart, initChecks.processedEnd],
          farTargetSec: farTarget,
          backTargetSec: backTarget,
          subtitleWindowRequests: mobTelemetry.subtitleWindowRequests.length,
          mobileUnloadStops: mobTelemetry.sessionStops.length,
          mobileReadyMs: mobInit.readyMs,
        }, fails);
      } catch (mobErr) {
        fails.push(`mobile scenario error: ${mobErr && mobErr.message ? mobErr.message : String(mobErr)}`);
        recordScenario("9_mobile_virtual_vod_real_playlist", { error: String(mobErr) }, fails);
      } finally {
        if (mobPage) await mobPage.close().catch(() => {});
        if (mobCtx) await mobCtx.close().catch(() => {});
      }
    }

    // =========================================================================
    // Scenario 10: Clear Cache, Bottom-Pane Switch Soak & Server Leak Audit
    // =========================================================================
    {
      const fails = [];
      const dbgPanel = page.locator("#video-debug-panel");
      if (!(await dbgPanel.evaluate((el) => el.open))) {
        await page.locator("#video-debug-panel summary").click();
        await humanPause(HUMAN_BRIEF_MS);
      }
      await page.locator("#video-clear-cache-button").click();
      await humanPause(HUMAN_THINK_MS);

      await page.locator("#bottom-pane-mode").selectOption("server-log");
      await humanPause(HUMAN_THINK_MS);
      const reqsBeforeSoak = telemetry.sessionCreateRequests.length + telemetry.probeRequests.length;
      await sleep(opts.soakMs);
      const reqsAfterSoak = telemetry.sessionCreateRequests.length + telemetry.probeRequests.length;
      if (reqsAfterSoak > reqsBeforeSoak) {
        fails.push(`video requests fired while pane hidden during ${opts.soakMs}ms soak: +${reqsAfterSoak - reqsBeforeSoak}`);
      }

      await page.locator("#bottom-pane-mode").selectOption("video-player");
      await page.locator("#video-player-pane").waitFor({ state: "visible", timeout: 10000 });
      await humanPause(HUMAN_BRIEF_MS);
      await page.locator("#video-playlist-list .music-playlist-row").first().dblclick();
      const decAfterClear = await waitForVideoDecoding(page, { timeoutMs: opts.playTimeoutMs, minAdvanceSec: 0.5 });
      await humanPause(HUMAN_THINK_MS);

      const stopsBeforeUnload = telemetry.sessionStopRequests.length;
      await page.goto("about:blank");
      await sleep(1500);
      const finalSrvStatus = await fetchServerVideoStatus(opts.url);
      if ((finalSrvStatus.session_count || 0) > 0) {
        fails.push(`server sessions leaked after page unload: session_count=${finalSrvStatus.session_count} (stopsSent=${telemetry.sessionStopRequests.length - stopsBeforeUnload})`);
      }

      recordScenario("10_clear_cache_pane_switch_soak_and_leak_audit", {
        recoveryAfterClearMs: decAfterClear.readyMs,
        soakRequestDelta: reqsAfterSoak - reqsBeforeSoak,
        unloadStopsObserved: telemetry.sessionStopRequests.length - stopsBeforeUnload,
        finalServerSessionCount: finalSrvStatus.session_count,
      }, fails);
    }

    // =========================================================================
    // Scenario 11: Global Error, 5xx & Read-Only Safeguard Audit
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
      recordScenario("11_global_audit", {
        probes: telemetry.probeRequests.length,
        sessionCreates: telemetry.sessionCreateRequests.length,
        sessionStops: telemetry.sessionStopRequests.length,
        playlists: telemetry.playlistRequests,
        segments: telemetry.segmentRequests,
        headFileRequests: telemetry.headFileRequests.length,
        http5xxCount: telemetry.http5xx.length,
        http404Count: telemetry.http404s.length,
        http404Urls: telemetry.http404s.slice(0, 10).map((e) => e.url),
        http4xxUnexpectedCount: telemetry.http4xxUnexpected.length,
        superseded409ConsoleCount: telemetry.consoleErrors409,
        expectedInducedStop404s: telemetry.expectedInducedStop404s,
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
