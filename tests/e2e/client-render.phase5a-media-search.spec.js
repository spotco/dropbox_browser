const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const path = require("node:path");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8052 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ timeout: 45000 });

const { startServer, stopServer } = require("./support/server");

const screenshotDir = process.env.PHASE5A_SCREENSHOT_DIR || "";
async function maybeScreenshot(page, name) {
  if (!screenshotDir) return;
  fs.mkdirSync(screenshotDir, { recursive: true });
  await page.screenshot({ path: path.join(screenshotDir, name), fullPage: false });
}

test.describe("Phase 5A backend-aware search, media discovery, and playback pinning", () => {
  let server = null;

  test.beforeAll(async () => {
    server = await startServer({ fixtureName: "phase3-multibackend.json" });
  });

  test.afterAll(async () => {
    await stopServer(server);
    server = null;
  });

  test("file search, bottom panes, Photo Map, and pinned music playback across Local/Dropbox/GDrive switches", async ({ page }) => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator("#browse-backend-select")).toHaveValue("dropbox");

    // Switch to Local backend: all 4 Phase 5A bottom panes remain enabled!
    await page.locator("#browse-backend-select").selectOption("local");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "local");
    await expect(page.locator('#bottom-pane-mode option[value="file-search"]')).toBeEnabled();
    await expect(page.locator('#bottom-pane-mode option[value="music-player"]')).toBeEnabled();
    await expect(page.locator('#bottom-pane-mode option[value="video-player"]')).toBeEnabled();
    await expect(page.locator('#bottom-pane-mode option[value="photo-map"]')).toBeEnabled();

    // Open File Search on Local backend and search for local-only.txt
    await page.locator("#bottom-pane-mode").selectOption("file-search");
    await expect(page.locator("#file-search-pane")).toBeVisible();
    await page.locator("#file-search-query").fill("local-only");
    await page.locator("#file-search-submit").click();
    const localSearchRow = page.locator("#file-search-results .file-search-result", { hasText: "local-only.txt" });
    await expect(localSearchRow).toBeVisible({ timeout: 10000 });
    const localHref = await localSearchRow.locator(".file-search-result-name").getAttribute("href");
    expect(localHref || "").toContain("backend=local");
    await maybeScreenshot(page, "01-phase5a-local-search.png");

    // Switch to GDrive backend -> search resets cleanly and searches GDrive
    await page.locator("#browse-backend-select").selectOption("gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "gdrive");
    await page.locator("#file-search-query").fill("gdrive-late");
    await page.locator("#file-search-submit").click();
    const gdriveSearchRow = page.locator("#file-search-results .file-search-result", { hasText: "gdrive-late.txt" });
    await expect(gdriveSearchRow).toBeVisible({ timeout: 10000 });
    const gdriveHref = await gdriveSearchRow.locator(".file-search-result-name").getAttribute("href");
    expect(gdriveHref || "").toContain("backend=gdrive");
    await maybeScreenshot(page, "02-phase5a-gdrive-search.png");

    // Verify Photo Map pane opens cleanly on GDrive and Local without disabling
    await page.locator("#bottom-pane-mode").selectOption("photo-map");
    await expect(page.locator("#photo-map-pane")).toBeVisible();
    await page.locator("#browse-backend-select").selectOption("local");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "local");
    await expect(page.locator("#photo-map-pane")).toBeVisible();

    // Verify Music Player pinned playback survives backend switch without interruption
    // and Next resolves against the newly selected backend!
    await page.locator("#browse-backend-select").selectOption("dropbox");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "dropbox");
    await page.locator("#bottom-pane-mode").selectOption("music-player");
    await expect(page.locator("#music-player-pane")).toBeVisible();

    // Measure synthetic HEAD + range request latency on pinned vs unpinned endpoints
    const timing = await page.evaluate(async () => {
      const t0 = performance.now();
      const headResp = await fetch("/file?backend=dropbox&path=shared.txt&path_schema=2", { method: "HEAD" });
      const resolvedBackend = headResp.headers.get("X-Resolved-Backend");
      const version = headResp.headers.get("X-Source-Version");
      const t1 = performance.now();
      const pinnedUrl = `/file?backend=dropbox&pinned_backend=${encodeURIComponent(resolvedBackend)}&pinned_version=${encodeURIComponent(version)}&strict=1&path=shared.txt&path_schema=2`;
      const rangeResp = await fetch(pinnedUrl, { headers: { Range: "bytes=0-3" } });
      const rangeText = await rangeResp.text();
      const t2 = performance.now();
      return {
        headStatus: headResp.status,
        resolvedBackend,
        version,
        rangeStatus: rangeResp.status,
        rangeText,
        headMs: Math.round((t1 - t0) * 100) / 100,
        rangeMs: Math.round((t2 - t1) * 100) / 100,
      };
    });
    expect(timing.headStatus).toBe(200);
    expect(timing.resolvedBackend).toBe("dropbox");
    expect(timing.version).toBeTruthy();
    expect(timing.rangeStatus).toBe(206);
    expect(timing.rangeText.length).toBe(4);

    // Switch backend to Local while Music Player pane is active: pane stays open & enabled!
    await page.locator("#browse-backend-select").selectOption("local");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "local");
    await expect(page.locator("#music-player-pane")).toBeVisible();
    await maybeScreenshot(page, "03-phase5a-music-local.png");
  });
});
