const path = require("path");
const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8045 + workerPortOffset);
process.env.DROPBOX_BROWSER_E2E_FIXTURE = path.join(
  __dirname,
  "fixtures",
  "video_corrupt_generated_fixture.py",
);

const { startIntegrationServer, stopIntegrationServer } = require("./support/integration_server");
const { libraryRow, loadVideoLibrary } = require("./support/video_library");
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;

test.describe.configure({ mode: "serial", timeout: 120000 });
test.use({ baseURL });

let server = null;

test.beforeAll(async () => {
  server = await startIntegrationServer({
    port: process.env.PLAYWRIGHT_PORT,
    fixturePath: process.env.DROPBOX_BROWSER_E2E_FIXTURE,
  });
});

test.afterAll(async () => {
  await stopIntegrationServer(server);
  server = null;
});

test("video player skips past mid-file corrupt hole, shows non-blocking error toast with timestamp and filename, and continues playing", async ({ page }) => {
  const sessionStartTimes = [];
  page.on("request", (req) => {
    if (req.method() === "POST" && req.url().includes("/video/endpoints/session") && !req.url().includes("/stop") && !req.url().includes("/progress")) {
      const body = req.postData() || "";
      const match = body.match(/start_time_seconds=([^&]+)/);
      if (match) {
        sessionStartTimes.push(Number(decodeURIComponent(match[1])));
      }
    }
  });

  await page.goto("/?path=Videos");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.locator("#bottom-pane-mode").selectOption("video-player");
  await expect(page.locator("#video-player-pane")).toBeVisible();
  await loadVideoLibrary(page);

  await expect
    .poll(async () => {
      const resp = await page.request.get("/video/endpoints/status");
      if (!resp.ok()) return false;
      const payload = await resp.json();
      return payload.compatibility_available === true;
    }, { timeout: 15000 })
    .toBe(true);

  const row = await libraryRow(page, "corrupt-hole.mkv");
  await expect(row).toBeVisible({ timeout: 15000 });
  await row.dblclick();

  // Wait for playback to start and advance into the corrupt hole, triggering auto-skip
  const toast = page.locator("#video-playlist-save-toast");
  const toastText = page.locator("#video-playlist-save-toast-text");

  await expect(toast).toBeVisible({ timeout: 30000 });
  await expect(toast).toHaveAttribute("data-variant", "error");
  const message = String((await toastText.textContent()) || "");
  expect(message).toContain("corrupt-hole.mkv");
  expect(message).toMatch(/\d+:\d{2}/);
  expect(message).toMatch(/skipped to/i);

  // Verify a recovery session was created at a post-hole timestamp (> 10s)
  await expect
    .poll(() => sessionStartTimes.some((t) => Number.isFinite(t) && t > 10), { timeout: 20000 })
    .toBe(true);

  // Verify the resumed playback actually advances in the post-hole healthy portion
  await expect
    .poll(async () => page.evaluate(() => {
      const video = document.getElementById("video-player-media");
      const slider = document.getElementById("video-progress-slider");
      return {
        currentTime: video ? Number(video.currentTime) : 0,
        sliderVal: slider ? Number(slider.value) : 0,
        paused: video ? Boolean(video.paused) : true,
      };
    }), { timeout: 25000 })
    .toMatchObject({ paused: false });

  await expect
    .poll(async () => page.evaluate(() => {
      const slider = document.getElementById("video-progress-slider");
      return slider ? Number(slider.value) : 0;
    }), { timeout: 20000 })
    .toBeGreaterThan(12);
});

test("MPEG-4 B-frame AVI playlist autoplays to next episode even after a >4.5s Virtual VOD seek or HLS stall", async ({ browser }) => {
  // Phase 1: Mobile Virtual VOD — a >5s Virtual VOD seek on MPEG-4 B-frame AVI must NOT trigger
  // false premature_eof and must autoplay avi-ep1.avi -> avi-ep2.avi.
  const mobileContext = await browser.newContext({
    baseURL,
    userAgent: "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
    viewport: { width: 412, height: 915 },
    hasTouch: true,
    isMobile: true,
  });
  const mobilePage = await mobileContext.newPage();
  const nextPlayableStatuses = [];
  let releaseVodSeekGate = null;
  let vodSeekGatePromise = new Promise((resolve) => {
    releaseVodSeekGate = resolve;
  });
  let delayedVodSeekSeg = false;
  try {
    await mobilePage.route("**/video/endpoints/session/file**", async (route) => {
      const url = route.request().url();
      // Hold segment_00003.ts (~9s) until the seek starts, then wait 6.0s (> 4.5s stall watchdog)
      // so the browser is genuinely waiting on a slow Virtual VOD seek (like remote Dropbox).
      if (!delayedVodSeekSeg && /name=segment_00003\.ts(?:&|$)/.test(url)) {
        delayedVodSeekSeg = true;
        await vodSeekGatePromise;
        await new Promise((r) => setTimeout(r, 6000));
      }
      await route.continue();
    });
    mobilePage.on("response", async (res) => {
      if (res.url().includes("/video/endpoints/next-playable")) {
        try {
          nextPlayableStatuses.push(await res.json());
        } catch {}
      }
    });

    await mobilePage.goto("/?path=Videos");
    await expect(mobilePage.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await mobilePage.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(mobilePage.locator("#video-player-pane")).toBeVisible();
    await loadVideoLibrary(mobilePage);

    const ep1Lib = await libraryRow(mobilePage, "avi-ep1.avi");
    const ep2Lib = await libraryRow(mobilePage, "avi-ep2.avi");
    await expect(ep1Lib).toBeVisible({ timeout: 15000 });
    await expect(ep2Lib).toBeVisible({ timeout: 15000 });

    await ep1Lib.click({ button: "right" });
    await mobilePage.locator("#video-library-context-menu").getByRole("button", { name: "Add to Playlist" }).click();
    await ep2Lib.click({ button: "right" });
    await mobilePage.locator("#video-library-context-menu").getByRole("button", { name: "Add to Playlist" }).click();

    const ep1Pl = mobilePage.locator("#video-playlist-list .music-playlist-entry").filter({ hasText: "avi-ep1.avi" }).first();
    await expect(ep1Pl).toBeVisible({ timeout: 10000 });
    await ep1Pl.tap();
    await mobilePage.waitForTimeout(120);
    await ep1Pl.tap();

    await expect
      .poll(async () => mobilePage.evaluate(() => {
        const v = document.getElementById("video-player-media");
        const title = document.getElementById("video-current-title")?.textContent || "";
        return title.includes("avi-ep1.avi") && v && !v.paused && v.currentTime > 0.1;
      }), { timeout: 30000 })
      .toBe(true);

    // Seek directly to 9.5s (inside held segment_00003.ts) and release the 6.0s delay timer
    await mobilePage.evaluate(() => {
      const slider = document.getElementById("video-progress-slider");
      slider.value = "9.5";
      slider.dispatchEvent(new Event("input", { bubbles: true }));
      slider.dispatchEvent(new Event("change", { bubbles: true }));
    });
    releaseVodSeekGate();

    // Must NOT pause with "no playable video remaining", and must transition to avi-ep2.avi and play it
    await expect
      .poll(async () => mobilePage.evaluate(() => {
        const v = document.getElementById("video-player-media");
        const title = document.getElementById("video-current-title")?.textContent || "";
        const status = document.getElementById("video-player-status")?.textContent || "";
        return {
          title,
          status,
          paused: v ? Boolean(v.paused) : true,
          currentTime: v ? Number(v.currentTime) : 0,
        };
      }), { timeout: 45000 })
      .toMatchObject({
        title: expect.stringContaining("avi-ep2.avi"),
        paused: false,
      });

    expect(delayedVodSeekSeg).toBe(true);
    const ep1StatusText = await mobilePage.locator("#video-player-status").textContent();
    expect(String(ep1StatusText || "")).not.toMatch(/no playable video remaining|Video error at/i);
    for (const np of nextPlayableStatuses) {
      expect(np.premature_eof).toBe(false);
    }
  } finally {
    releaseVodSeekGate();
    await mobileContext.close();
  }

  // Phase 2: Desktop hls.js — a genuine >5s mid-playback stall on MPEG-4 B-frame AVI forces
  // /video/endpoints/next-playable and must NOT false-EOF or block autoplay avi-ep1.avi -> avi-ep2.avi.
  const desktopContext = await browser.newContext({
    baseURL,
    viewport: { width: 1366, height: 860 },
  });
  const desktopPage = await desktopContext.newPage();
  const desktopNextPlayable = [];
  let delayedDesktopSeg = false;
  try {
    await desktopPage.route("**/video/endpoints/session/file**", async (route) => {
      const url = route.request().url();
      // Delay segment_00001.m4s (3..6s) by 9.0s: after segment_00000.m4s (3s) plays out,
      // playback genuinely stalls for ~6s (> 4.5s stall watchdog), firing /video/endpoints/next-playable.
      if (!delayedDesktopSeg && /name=segment_00001\.m4s(?:&|$)/.test(url)) {
        delayedDesktopSeg = true;
        await new Promise((r) => setTimeout(r, 9000));
      }
      await route.continue();
    });
    desktopPage.on("response", async (res) => {
      if (res.url().includes("/video/endpoints/next-playable")) {
        try {
          desktopNextPlayable.push(await res.json());
        } catch {}
      }
    });

    await desktopPage.goto("/?path=Videos");
    await expect(desktopPage.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await desktopPage.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(desktopPage.locator("#video-player-pane")).toBeVisible();
    await loadVideoLibrary(desktopPage);

    const ep1Lib = await libraryRow(desktopPage, "avi-ep1.avi");
    const ep2Lib = await libraryRow(desktopPage, "avi-ep2.avi");
    await ep1Lib.click({ button: "right" });
    await desktopPage.locator("#video-library-context-menu").getByRole("button", { name: "Add to Playlist" }).click();
    await ep2Lib.click({ button: "right" });
    await desktopPage.locator("#video-library-context-menu").getByRole("button", { name: "Add to Playlist" }).click();

    const ep1Pl = desktopPage.locator("#video-playlist-list .music-playlist-entry").filter({ hasText: "avi-ep1.avi" }).first();
    await ep1Pl.dblclick();

    // Wait for avi-ep1.avi to recover from the 6s stall, finish, and autoplay into avi-ep2.avi
    await expect
      .poll(async () => desktopPage.evaluate(() => {
        const v = document.getElementById("video-player-media");
        const title = document.getElementById("video-current-title")?.textContent || "";
        return {
          title,
          paused: v ? Boolean(v.paused) : true,
          currentTime: v ? Number(v.currentTime) : 0,
        };
      }), { timeout: 60000 })
      .toMatchObject({
        title: expect.stringContaining("avi-ep2.avi"),
        paused: false,
      });

    expect(delayedDesktopSeg).toBe(true);
    expect(desktopNextPlayable.length).toBeGreaterThan(0);
    for (const np of desktopNextPlayable) {
      expect(np.premature_eof).toBe(false);
    }
  } finally {
    await desktopContext.close();
  }
});
