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
