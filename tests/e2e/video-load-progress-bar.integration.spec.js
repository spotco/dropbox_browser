const path = require("path");
const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8081 + workerPortOffset);
process.env.DROPBOX_BROWSER_E2E_FIXTURE = path.join(
  __dirname,
  "fixtures",
  "video_player_generated_fixture.py",
);

const { startIntegrationServer, stopIntegrationServer } = require("./support/integration_server");
const { libraryRow } = require("./support/video_library");
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;

let server = null;

test.describe.configure({ mode: "serial", timeout: 90000 });
test.use({ baseURL });

test.beforeAll(async () => {
  test.setTimeout(120000);
  server = await startIntegrationServer({ port: Number(process.env.PLAYWRIGHT_PORT) });
});

test.afterAll(async () => {
  await stopIntegrationServer(server);
  server = null;
});

async function waitForCompatibilityReady(page) {
  await expect
    .poll(async () => {
      const response = await page.request.get("/video/endpoints/status");
      if (!response.ok()) return null;
      const payload = await response.json();
      return payload.compatibility_available === true;
    }, { timeout: 30000 })
    .toBe(true);
}

async function readProgressBarState(page) {
  return page.evaluate(() => {
    const slider = document.getElementById("video-progress-slider");
    const track = document.querySelector(".video-progress-track");
    const processedBar = document.getElementById("video-progress-processed-bar");
    const mediaBar = document.getElementById("video-progress-media-bar");
    const style = slider ? window.getComputedStyle(slider) : null;
    const trackRect = track ? track.getBoundingClientRect() : null;
    const barRect = processedBar ? processedBar.getBoundingClientRect() : null;
    return {
      hasTrack: Boolean(track),
      hasProcessedBar: Boolean(processedBar),
      hasMediaBar: Boolean(mediaBar),
      mediaStart: style ? Number.parseFloat(style.getPropertyValue("--video-progress-media-start")) : NaN,
      mediaEnd: style ? Number.parseFloat(style.getPropertyValue("--video-progress-media-end")) : NaN,
      processedStart: style ? Number.parseFloat(style.getPropertyValue("--video-progress-processed-start")) : NaN,
      processedEnd: style ? Number.parseFloat(style.getPropertyValue("--video-progress-processed-end")) : NaN,
      barLeftPercent: trackRect && barRect && trackRect.width > 0
        ? ((barRect.left - trackRect.left) / trackRect.width) * 100
        : NaN,
      barWidthPercent: trackRect && barRect && trackRect.width > 0
        ? (barRect.width / trackRect.width) * 100
        : NaN,
      sliderMax: slider ? Number(slider.max) : NaN,
      sliderValue: slider ? Number(slider.value) : NaN,
    };
  });
}

test("non-native progress bar tracks actual encoded ranges in Virtual VOD mode instead of full VOD seekable extent", async ({ browser }) => {
  test.setTimeout(90000);
  const context = await browser.newContext({
    baseURL,
    viewport: { width: 430, height: 844 },
    userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
    hasTouch: true,
    isMobile: true,
  });
  const page = await context.newPage();

  // Emulate iOS Safari native HLS behavior where a Virtual VOD manifest immediately
  // exposes video.duration = 600 and video.seekable = [0, 600] while only a small
  // encoded/buffered window is loaded.
  await page.addInitScript(() => {
    const proto = HTMLMediaElement.prototype;
    const origCanPlayType = proto.canPlayType;
    proto.canPlayType = function (mime) {
      if (String(mime || "").toLowerCase().includes("mpegurl")) return "maybe";
      return origCanPlayType.call(this, mime);
    };
    let virtualDuration = NaN;
    let virtualCurrentTime = 0;
    let virtualPaused = true;
    const origSrcDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, "src");
    Object.defineProperty(proto, "duration", {
      configurable: true,
      get() { return virtualDuration; },
    });
    Object.defineProperty(proto, "currentTime", {
      configurable: true,
      get() { return virtualCurrentTime; },
      set(val) {
        const next = Math.max(0, Number(val) || 0);
        virtualCurrentTime = next;
        this.dispatchEvent(new Event("seeking"));
        this.dispatchEvent(new Event("seeked"));
        this.dispatchEvent(new Event("timeupdate"));
      },
    });
    Object.defineProperty(proto, "paused", {
      configurable: true,
      get() { return virtualPaused; },
    });
    Object.defineProperty(proto, "seekable", {
      configurable: true,
      get() {
        if (!Number.isFinite(virtualDuration) || virtualDuration <= 0) {
          return { length: 0, start() { return 0; }, end() { return 0; } };
        }
        return { length: 1, start() { return 0; }, end() { return virtualDuration; } };
      },
    });
    Object.defineProperty(proto, "buffered", {
      configurable: true,
      get() {
        // Real native HLS demuxers (Chromium / iOS Safari) can report buffered = [0, duration]
        // for a synthetic VOD playlist even when only a small window has been encoded on disk.
        if (!Number.isFinite(virtualDuration) || virtualDuration <= 0) {
          return { length: 0, start() { return 0; }, end() { return 0; } };
        }
        return { length: 1, start() { return 0; }, end() { return virtualDuration; } };
      },
    });
    proto.play = function () {
      virtualPaused = false;
      this.dispatchEvent(new Event("play"));
      this.dispatchEvent(new Event("playing"));
      return Promise.resolve();
    };
    proto.pause = function () {
      virtualPaused = true;
      this.dispatchEvent(new Event("pause"));
    };
    proto.load = function () {
      const el = this;
      if (el.getAttribute("src") || (origSrcDesc && origSrcDesc.get.call(el))) {
        virtualDuration = 600;
        window.setTimeout(() => {
          el.dispatchEvent(new Event("loadedmetadata"));
          el.dispatchEvent(new Event("durationchange"));
          el.dispatchEvent(new Event("loadeddata"));
          el.dispatchEvent(new Event("canplay"));
        }, 20);
      }
    };
  });

  // Control Virtual VOD session + status responses so we can verify every stage deterministically.
  let sessionPostCount = 0;
  let vodStatusState = {
    encoded_media_start_seconds: 0,
    encoded_media_end_seconds: 18,
    encoded_ranges: [{ start: 0, end: 18 }],
  };

  await page.route("**/video/endpoints/probe*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "ok",
        path: "Videos/bitmap.mkv",
        duration_seconds: 600,
        video_streams: [{ index: 0, codec_name: "h264", width: 1280, height: 720 }],
        audio_streams: [{ index: 1, codec_name: "aac", language: "eng", title: "English" }],
        subtitle_streams: [],
        default_audio_stream_index: 1,
        default_subtitle_stream_index: null,
      }),
    });
  });

  await page.route("**/video/endpoints/session", async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    sessionPostCount += 1;
    const postBody = route.request().postData() || "";
    expect(postBody).toContain("virtual_vod=1");
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "ok",
        session_id: "e2e-vod-progress-1",
        path: "Videos/bitmap.mkv",
        playlist_name: "stream.m3u8",
        playlist_url: "/video/endpoints/session/file?id=e2e-vod-progress-1&name=stream.m3u8",
        start_time_seconds: 0,
        duration_seconds: 600,
        virtual_vod: true,
        vod_segment_count: 200,
        vod_segment_duration_seconds: 3,
        encoded_media_start_seconds: vodStatusState.encoded_media_start_seconds,
        encoded_media_end_seconds: vodStatusState.encoded_media_end_seconds,
        encoded_ranges: vodStatusState.encoded_ranges,
        hls_segment_duration_seconds: 3,
        video_mode: "video_transcode",
        audio_mode: "audio_transcode",
      }),
    });
  });

  await page.route("**/video/endpoints/status*", async (route) => {
    const url = new URL(route.request().url());
    const idParam = url.searchParams.get("id");
    if (idParam === "e2e-vod-progress-1") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "ok",
          compatibility_available: true,
          session_count: 1,
          active_sessions: [{
            session_id: "e2e-vod-progress-1",
            path: "Videos/bitmap.mkv",
            virtual_vod: true,
            start_time_seconds: 0,
            duration_seconds: 600,
            encoded_media_start_seconds: vodStatusState.encoded_media_start_seconds,
            encoded_media_end_seconds: vodStatusState.encoded_media_end_seconds,
            encoded_ranges: vodStatusState.encoded_ranges,
            state: "active",
          }],
        }),
      });
      return;
    }
    await route.continue();
  });

  await page.route("**/video/endpoints/session/progress", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "ok", updated: true, stale: false, session_id: "e2e-vod-progress-1" }),
    });
  });

  await page.route("**/video/endpoints/session/stop", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ status: "ok", stopped: true }),
    });
  });

  try {
    await page.goto("/?path=Videos");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(page.locator("#video-player-pane")).toBeVisible();
    await waitForCompatibilityReady(page);

    const row = await libraryRow(page, "bitmap.mkv");
    await row.dblclick();

    // Pause so controls overlay stays visible and inspectable.
    await expect
      .poll(async () => sessionPostCount, { timeout: 15000 })
      .toBe(1);
    await expect
      .poll(async () => {
        const s = await readProgressBarState(page);
        return s.sliderMax;
      }, { timeout: 15000 })
      .toBe(600);

    // Pause video so the non-native controls overlay stays visible for geometry checks.
    await page.evaluate(() => {
      const video = document.getElementById("video-player-media");
      if (video) video.pause();
    });
    await expect(page.locator("#video-controls-overlay")).toBeVisible();

    // Stage 1: Only 0..18s encoded of 600s (3%) — MUST NOT show 100%!
    await expect
      .poll(async () => readProgressBarState(page), { timeout: 10000 })
      .toMatchObject({
        hasTrack: true,
        hasProcessedBar: true,
        processedStart: 0,
        processedEnd: 3,
      });
    const stage1 = await readProgressBarState(page);
    expect(stage1.barLeftPercent).toBeLessThan(1);
    expect(stage1.barWidthPercent).toBeGreaterThan(1.5);
    expect(stage1.barWidthPercent).toBeLessThan(5);

    // Stage 2: Server encodes further to 0..90s (15%).
    vodStatusState = {
      encoded_media_start_seconds: 0,
      encoded_media_end_seconds: 90,
      encoded_ranges: [{ start: 0, end: 90 }],
    };
    await expect
      .poll(async () => (await readProgressBarState(page)).processedEnd, { timeout: 10000 })
      .toBe(15);
    const stage2 = await readProgressBarState(page);
    expect(stage2.barWidthPercent).toBeGreaterThan(13);
    expect(stage2.barWidthPercent).toBeLessThan(17);

    // Stage 3: Scrub forward to 300s (50%), server encodes 300..330s (50%..55%) with NO session restart.
    vodStatusState = {
      encoded_media_start_seconds: 300,
      encoded_media_end_seconds: 330,
      encoded_ranges: [{ start: 0, end: 90 }, { start: 300, end: 330 }],
    };
    await page.locator("#video-progress-slider").evaluate((el) => {
      el.value = "300";
      el.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(sessionPostCount).toBe(1);
    await expect
      .poll(async () => {
        const s = await readProgressBarState(page);
        return { start: s.processedStart, end: s.processedEnd };
      }, { timeout: 10000 })
      .toEqual({ start: 50, end: 55 });
    const stage3 = await readProgressBarState(page);
    expect(stage3.barLeftPercent).toBeGreaterThan(48);
    expect(stage3.barLeftPercent).toBeLessThan(52);
    expect(stage3.barWidthPercent).toBeGreaterThan(3.5);
    expect(stage3.barWidthPercent).toBeLessThan(6.5);

    // Stage 4: Scrub backward to 120s (20%), server encodes 120..138s (20%..23%) — must NOT stay stuck at 55%!
    vodStatusState = {
      encoded_media_start_seconds: 120,
      encoded_media_end_seconds: 138,
      encoded_ranges: [{ start: 0, end: 90 }, { start: 120, end: 138 }, { start: 300, end: 330 }],
    };
    await page.locator("#video-progress-slider").evaluate((el) => {
      el.value = "120";
      el.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(sessionPostCount).toBe(1);
    await expect
      .poll(async () => {
        const s = await readProgressBarState(page);
        return { start: s.processedStart, end: s.processedEnd };
      }, { timeout: 10000 })
      .toEqual({ start: 20, end: 23 });
  } finally {
    await context.close();
  }
});

test("non-native progress bar renders crisp track bars without unloaded gradient bleed", async ({ page }) => {
  test.setTimeout(60000);
  await page.goto("/?path=Videos");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.locator("#bottom-pane-mode").selectOption("video-player");
  await expect(page.locator("#video-player-pane")).toBeVisible();

  const cssCheck = await page.evaluate(async () => {
    const resp = await fetch("/assets/css/video.css");
    const cssText = await resp.text();
    const track = document.querySelector(".video-progress-track");
    const processedBar = document.getElementById("video-progress-processed-bar");
    const mediaBar = document.getElementById("video-progress-media-bar");
    const subtitleBar = document.getElementById("video-progress-subtitle-bar");
    return {
      hasWhiteBleedStop: cssText.includes("rgba(255, 255, 255, 0.52)"),
      hasTrack: Boolean(track),
      hasProcessedBar: Boolean(processedBar),
      hasMediaBar: Boolean(mediaBar),
      hasSubtitleBar: Boolean(subtitleBar),
    };
  });

  expect(cssCheck.hasWhiteBleedStop).toBe(false);
  expect(cssCheck.hasTrack).toBe(true);
  expect(cssCheck.hasProcessedBar).toBe(true);
  expect(cssCheck.hasMediaBar).toBe(true);
  expect(cssCheck.hasSubtitleBar).toBe(true);

  // Verify loading spinner stays strictly circular even in a cramped short stage layout.
  const spinnerBox = await page.evaluate(() => {
    const stage = document.getElementById("video-playback-stage");
    const overlay = document.getElementById("video-loading-overlay");
    const spinner = overlay ? overlay.querySelector(".video-loading-spinner") : null;
    if (!stage || !overlay || !spinner) return null;
    stage.style.height = "120px";
    stage.style.minHeight = "120px";
    overlay.hidden = false;
    overlay.classList.remove("hidden");
    // Pause rotation so getBoundingClientRect measures unrotated width/height.
    spinner.style.animation = "none";
    const rect = spinner.getBoundingClientRect();
    return { width: rect.width, height: rect.height };
  });
  expect(spinnerBox).not.toBeNull();
  expect(spinnerBox.width).toBeGreaterThanOrEqual(40);
  expect(Math.abs(spinnerBox.width - spinnerBox.height)).toBeLessThanOrEqual(0.5);
});

test("Virtual VOD in-session scrub to uncached WebVTT subtitle window dismisses Waiting for subtitles overlay when window loads", async ({ browser }) => {
  test.setTimeout(90000);
  const context = await browser.newContext({
    baseURL,
    viewport: { width: 430, height: 844 },
    userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
    hasTouch: true,
    isMobile: true,
  });
  const page = await context.newPage();

  await page.addInitScript(() => {
    const proto = HTMLMediaElement.prototype;
    const origCanPlayType = proto.canPlayType;
    proto.canPlayType = function (mime) {
      if (String(mime || "").toLowerCase().includes("mpegurl")) return "maybe";
      return origCanPlayType.call(this, mime);
    };
    let virtualDuration = NaN;
    let virtualCurrentTime = 0;
    let virtualPaused = true;
    const origSrcDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, "src");
    Object.defineProperty(proto, "duration", { configurable: true, get() { return virtualDuration; } });
    Object.defineProperty(proto, "currentTime", {
      configurable: true,
      get() { return virtualCurrentTime; },
      set(val) {
        const next = Math.max(0, Number(val) || 0);
        virtualCurrentTime = next;
        // Emulate iOS stalling/pausing on a seek to an unbuffered segment so `playing`
        // does NOT auto-dismiss the loading overlay on its own!
        virtualPaused = true;
        this.dispatchEvent(new Event("seeking"));
        this.dispatchEvent(new Event("pause"));
        this.dispatchEvent(new Event("seeked"));
        this.dispatchEvent(new Event("timeupdate"));
      },
    });
    Object.defineProperty(proto, "paused", { configurable: true, get() { return virtualPaused; } });
    Object.defineProperty(proto, "seekable", {
      configurable: true,
      get() {
        if (!Number.isFinite(virtualDuration) || virtualDuration <= 0) {
          return { length: 0, start() { return 0; }, end() { return 0; } };
        }
        return { length: 1, start() { return 0; }, end() { return virtualDuration; } };
      },
    });
    Object.defineProperty(proto, "buffered", {
      configurable: true,
      get() { return { length: 0, start() { return 0; }, end() { return 0; } }; },
    });
    proto.play = function () {
      virtualPaused = false;
      this.dispatchEvent(new Event("play"));
      this.dispatchEvent(new Event("playing"));
      return Promise.resolve();
    };
    proto.pause = function () {
      virtualPaused = true;
      this.dispatchEvent(new Event("pause"));
    };
    proto.load = function () {
      const el = this;
      if (el.getAttribute("src") || (origSrcDesc && origSrcDesc.get.call(el))) {
        virtualDuration = 1483;
        window.setTimeout(() => {
          el.dispatchEvent(new Event("loadedmetadata"));
          el.dispatchEvent(new Event("durationchange"));
          el.dispatchEvent(new Event("loadeddata"));
          el.dispatchEvent(new Event("canplay"));
        }, 20);
      }
    };
  });

  let releaseSeekSubtitleWindow = null;
  let seekSubtitleRequested = false;

  await page.route("**/video/endpoints/probe*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "ok",
        path: "Videos/bitmap.mkv",
        duration_seconds: 1483,
        video_streams: [{ index: 0, codec_name: "h264", width: 1280, height: 720 }],
        audio_streams: [{ index: 1, codec_name: "aac", language: "eng", title: "English" }],
        subtitle_streams: [{ index: 2, codec_name: "ass", webvtt_compatible: true, language: "eng", title: "English" }],
        default_audio_stream_index: 1,
        default_subtitle_stream_index: 2,
      }),
    });
  });

  await page.route("**/video/endpoints/session", async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "ok",
        session_id: "e2e-vod-sub-wait-1",
        path: "Videos/bitmap.mkv",
        playlist_name: "stream.m3u8",
        playlist_url: "/video/endpoints/session/file?id=e2e-vod-sub-wait-1&name=stream.m3u8",
        start_time_seconds: 0,
        duration_seconds: 1483,
        virtual_vod: true,
        vod_segment_count: 495,
        vod_segment_duration_seconds: 3,
        encoded_media_start_seconds: 0,
        encoded_media_end_seconds: 30,
        encoded_ranges: [{ start: 0, end: 30 }],
        hls_segment_duration_seconds: 3,
        video_mode: "video_transcode",
        audio_mode: "audio_transcode",
      }),
    });
  });

  await page.route("**/video/endpoints/status*", async (route) => {
    const url = new URL(route.request().url());
    if (url.searchParams.get("id") === "e2e-vod-sub-wait-1") {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "ok",
          compatibility_available: true,
          session_count: 1,
          active_sessions: [{
            session_id: "e2e-vod-sub-wait-1",
            path: "Videos/bitmap.mkv",
            virtual_vod: true,
            start_time_seconds: 0,
            duration_seconds: 1483,
            encoded_media_start_seconds: 0,
            encoded_media_end_seconds: 30,
            encoded_ranges: [{ start: 0, end: 30 }],
            state: "active",
          }],
        }),
      });
      return;
    }
    await route.continue();
  });

  await page.route("**/video/endpoints/subtitles/window*", async (route) => {
    const url = new URL(route.request().url());
    const startSec = Number(url.searchParams.get("start") || "0");
    if (startSec >= 600) {
      seekSubtitleRequested = true;
      await new Promise((resolve) => { releaseSeekSubtitleWindow = resolve; });
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "ok",
          track: 2,
          window_start_seconds: 690,
          window_end_seconds: 990,
          coverage_complete: false,
          loaded_ranges: [{ start_seconds: 0, end_seconds: 300 }, { start_seconds: 690, end_seconds: 990 }],
          gap_action: "pause-until-ready",
          window_status: "seek",
          vtt: "WEBVTT\n\n11:45.000 --> 11:48.000\nSeeked subtitle cue\n",
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "ok",
        track: 2,
        window_start_seconds: 0,
        window_end_seconds: 300,
        coverage_complete: false,
        loaded_ranges: [{ start_seconds: 0, end_seconds: 300 }],
        gap_action: "pause-until-ready",
        window_status: "startup",
        vtt: "WEBVTT\n\n00:01.000 --> 00:04.000\nStartup subtitle cue\n",
      }),
    });
  });

  await page.route("**/video/endpoints/subtitles/all*", async (route) => {
    await route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ error: "not ready" }) });
  });

  await page.route("**/video/endpoints/session/progress", async (route) => {
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "ok", updated: true, stale: false }) });
  });

  await page.route("**/video/endpoints/session/stop", async (route) => {
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ status: "ok", stopped: true }) });
  });

  try {
    await page.goto("/?path=Videos");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(page.locator("#video-player-pane")).toBeVisible();
    await waitForCompatibilityReady(page);

    const row = await libraryRow(page, "bitmap.mkv");
    await row.dblclick();

    // Wait for initial playback to actually start, reveal, and hide the loading overlay.
    await expect
      .poll(async () => page.evaluate(() => {
        const v = document.getElementById("video-player-media");
        const sl = document.getElementById("video-progress-slider");
        const ov = document.getElementById("video-loading-overlay");
        return {
          sliderMax: sl ? Number(sl.max) : 0,
          playing: Boolean(v && !v.paused),
          overlayHidden: Boolean(ov && ov.hidden),
        };
      }), { timeout: 15000 })
      .toEqual({ sliderMax: 1483, playing: true, overlayHidden: true });

    // Pause before scrubbing (or iOS stalls/pauses on seek) so `playing` won't accidentally mask the bug.
    await page.evaluate(() => {
      const v = document.getElementById("video-player-media");
      if (v) v.pause();
    });

    // Scrub far ahead to 705s (outside 0..300s subtitle coverage) in Virtual VOD mode.
    await page.locator("#video-progress-slider").evaluate((el) => {
      el.value = "705";
      el.dispatchEvent(new Event("change", { bubbles: true }));
    });

    // Confirm "Waiting for subtitles" overlay appears while window fetch is in flight.
    await expect.poll(() => seekSubtitleRequested, { timeout: 10000 }).toBe(true);
    await expect(page.locator("#video-loading-overlay")).toBeVisible({ timeout: 5000 });
    await expect(page.locator("#video-loading-title")).toHaveText("Waiting for subtitles");

    // Release the subtitle window response; the overlay MUST dismiss automatically!
    releaseSeekSubtitleWindow();
    await expect(page.locator("#video-loading-overlay")).toBeHidden({ timeout: 10000 });
  } finally {
    if (releaseSeekSubtitleWindow) releaseSeekSubtitleWindow();
    await context.close();
  }
});
