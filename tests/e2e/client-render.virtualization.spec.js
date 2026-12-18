const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8027 + workerPortOffset);
const virtualBaseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL: virtualBaseURL, viewport: { width: 1280, height: 420 } });

const { startServer, stopServer } = require("./support/server");
const thumbnailFixture = require("./fixtures/photo-map-preview.json");
const thumbnailImage = Buffer.from(
  thumbnailFixture.entries.find((entry) => entry.path.endsWith("group-newer.jpg")).base64,
  "base64",
);

async function scrollBrowseToBottom(page) {
  await page.evaluate(() => {
    const main = document.querySelector("main");
    if (main && main.scrollHeight > main.clientHeight) {
      main.scrollTop = main.scrollHeight;
      return;
    }
    window.scrollTo(0, document.body.scrollHeight);
  });
}

let server = null;

test.beforeAll(async () => {
  server = await startServer({ clientRender: true, fixtureName: "camera-uploads-large.json" });
});

test.afterAll(async () => {
  await stopServer(server);
  server = null;
});

test("client-render virtualizes large browse listings and updates the visible window on scroll", async ({ page }) => {
  await page.goto("/?path=Camera%20Uploads");

  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("body")).toHaveAttribute("data-browse-virtualized", "1");
  await expect(page.locator("body")).toHaveAttribute("data-browse-row-count", "40");

  const initialRange = await page.locator("body").getAttribute("data-browse-visible-range");
  expect(initialRange).toMatch(/^\d+:\d+$/);

  const initialRenderCount = Number(await page.locator("body").getAttribute("data-browse-render-count"));
  expect(initialRenderCount).toBeLessThan(40);
  // Scoped to the row's entry-name span: the bottom log panel can
  // contain rclone log lines mentioning the same filename, which made
  // a bare getByText strict-mode flaky on spzeni1.
  await expect(page.locator(".entry-name", { hasText: "2024-03-01 0001.jpg" })).toBeVisible();

  // Row-height/nowrap/title invariants live in
  // client-render.row-height.spec.js (restored per PR review: the
  // equality/nowrap checks here were not a substitute for the
  // long-filename fixture's absolute 49px and title fidelity checks).
  await scrollBrowseToBottom(page);

  await expect.poll(async () => await page.locator("body").getAttribute("data-browse-visible-range")).not.toBe(initialRange);
  await expect(page.locator('tr[data-browse-row-id] .entry-name', { hasText: "2024-03-01 0040.jpg" })).toBeVisible();
});

test("client-render reloads thumbnails after recycled rows are rebound on scroll", async ({ page }) => {
  const thumbnailPaths = [];
  await page.route("**/thumbnail?*", async (route) => {
    const url = new URL(route.request().url());
    thumbnailPaths.push(url.searchParams.get("path"));
    await route.fulfill({status: 200, contentType: "image/jpeg", body: thumbnailImage});
  });

  await page.goto("/?path=Camera%20Uploads");

  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  const initialRequestCount = thumbnailPaths.length;

  await scrollBrowseToBottom(page);

  const bottomRow = page.locator('tr[data-browse-row-id]', {hasText: "2024-03-01 0040.jpg"});
  const bottomThumbnail = bottomRow.locator("img.file-icon-thumbnail");
  await expect(bottomThumbnail).toHaveAttribute("data-thumbnail-href", /0040\.jpg/);
  await expect(bottomThumbnail).toHaveAttribute("data-thumbnail-state", "loaded");
  await expect.poll(() => thumbnailPaths.length).toBeGreaterThan(initialRequestCount);
  expect(thumbnailPaths.some((path) => path && path.endsWith("0040.jpg"))).toBe(true);
});

test("client-render shows a scrollbar drag preview for the active filtered order", async ({ page }) => {
  await page.goto("/?path=Camera%20Uploads");

  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.getByRole("button", { name: "Show Filters" }).click();
  await page.locator("#browse-filter-query").fill("003");

  await expect(page.locator("body")).toHaveAttribute("data-browse-filter-active", "1");
  await expect(page.locator("body")).toHaveAttribute("data-browse-filtered-row-count", "11");
  await expect(page.locator("body")).toHaveAttribute("data-browse-virtualized", "1");

  await page.locator("body").dispatchEvent("pointerdown", {
    bubbles: true,
    button: 0,
    clientX: 1278,
    clientY: 180,
    pointerType: "mouse",
  });
  await scrollBrowseToBottom(page);

  await expect(page.locator("body")).toHaveAttribute("data-browse-scroll-preview", "visible");
  await expect.poll(async () => await page.locator("#browse-scroll-preview-index").textContent()).toBe("11 / 11");
  await expect(page.locator("#browse-scroll-preview-name")).toHaveText("2024-03-01 0039.jpg");

  await page.locator("body").dispatchEvent("pointerup", {
    bubbles: true,
    button: 0,
    clientX: 1278,
    clientY: 180,
    pointerType: "mouse",
  });
  await expect(page.locator("body")).toHaveAttribute("data-browse-scroll-preview", "hidden");
});

test("desktop hides native vertical scrollbar and uses the scripted scrollbar dragger", async ({ page }) => {
  await page.goto("/?path=Camera%20Uploads");

  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("body")).toHaveAttribute("data-browse-virtualized", "1");

  const mainScrollbar = await page.evaluate(() => {
    const main = document.querySelector("main");
    const style = main ? window.getComputedStyle(main) : null;
    return {
      scrollbarWidth: style ? style.scrollbarWidth : "",
      nativeGutterPx: main ? main.offsetWidth - main.clientWidth : -1,
      overflows: !!(main && main.scrollHeight > main.clientHeight),
    };
  });
  expect(mainScrollbar.overflows).toBe(true);
  expect(mainScrollbar.scrollbarWidth).toBe("none");
  expect(mainScrollbar.nativeGutterPx).toBe(0);

  const rail = page.locator("#browse-touch-scrollbar");
  await expect(rail).toBeVisible();
  const railBox = await rail.boundingBox();
  expect(railBox && railBox.height).toBeGreaterThanOrEqual(80);

  const dragX = railBox.x + railBox.width / 2;
  const startY = railBox.y + 12;
  const endY = railBox.y + railBox.height - 12;
  await page.mouse.move(dragX, startY);
  await page.mouse.down();
  await page.mouse.move(dragX, endY, { steps: 6 });

  await expect(page.locator("body")).toHaveAttribute("data-browse-scroll-preview", "visible");
  await expect.poll(async () => page.evaluate(() => document.querySelector("main").scrollTop)).toBeGreaterThan(200);

  await page.mouse.up();
  await expect(page.locator("body")).toHaveAttribute("data-browse-scroll-preview", "hidden", { timeout: 3000 });
});
