const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8079 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL, viewport: { width: 1280, height: 960 } });

const { startServer, stopServer } = require("./support/server");

function readRcloneCalls(tempRoot) {
  const logPath = path.join(tempRoot, "fake-rclone-calls.jsonl");
  if (!fs.existsSync(logPath)) return [];
  return fs
    .readFileSync(logPath, "utf8")
    .split(/\r?\n/)
    .filter(Boolean)
    .map((line) => JSON.parse(line).args);
}

async function withFixtureServer(name, fixture, fn) {
  const workDir = fs.mkdtempSync(path.join(os.tmpdir(), `dbx-thumb-batch-${name}-`));
  const tempRoot = path.join(workDir, "runtime");
  fs.mkdirSync(tempRoot, { recursive: true });
  const fixturePath = path.join(workDir, `${name}.json`);
  fs.writeFileSync(fixturePath, JSON.stringify(fixture), "utf8");
  const server = await startServer({
    fixturePath,
    env: { DROPBOX_BROWSER_E2E_TEMP_ROOT: tempRoot },
  });
  try {
    await fn({ tempRoot });
  } finally {
    await stopServer(server);
    fs.rmSync(workDir, { recursive: true, force: true });
  }
}

test("browse viewport prefetches Dropbox images in batch RPCs (mixed JPEG+PNG) without individual backend thumbnail calls", async ({ page }) => {
  test.setTimeout(30000);
  const entries = [];
  for (let i = 1; i <= 12; i += 1) {
    const ext = i <= 8 ? "jpg" : "png";
    entries.push({
      path: `Photos/IMG_${String(i).padStart(2, "0")}.${ext}`,
      type: "file",
      content: `fake-image-${i}`,
      id: `id:img-${i}`,
    });
  }
  const fixture = {
    remotes: {
      "dropbox:": {
        entries,
        backend_thumbnails: { enabled: true },
      },
    },
  };

  await withFixtureServer("batch-hit", fixture, async ({ tempRoot }) => {
    const prefetchResponses = [];
    const thumbnailGets = [];
    page.on("response", async (resp) => {
      const u = new URL(resp.url());
      if (u.pathname === "/thumbnails/prefetch" && resp.request().method() === "POST") {
        try {
          prefetchResponses.push({ status: resp.status(), body: await resp.json() });
        } catch (_err) {}
      } else if (u.pathname === "/thumbnail" && resp.request().method() === "GET") {
        thumbnailGets.push({ status: resp.status(), contentType: resp.headers()["content-type"] || "" });
      }
    });

    await page.goto("/?path=Photos&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
    await expect.poll(
      async () => page.locator('img.file-icon-thumbnail[data-thumbnail-state="loaded"]').count(),
      { timeout: 15000 },
    ).toBe(12);

    expect(prefetchResponses.length).toBeGreaterThanOrEqual(1);
    expect(prefetchResponses[0].status).toBe(200);
    expect(prefetchResponses[0].body.supported).toBe(true);
    expect(prefetchResponses[0].body.generated).toBe(12);
    // Inline thumbnail data in POST /thumbnails/prefetch eliminates redundant follow-up GET /thumbnail round-trips.
    const inlineThumbs = prefetchResponses[0].body.thumbnails || {};
    expect(Object.keys(inlineThumbs).length).toBe(12);
    expect(
      Object.values(inlineThumbs).every(
        (entry) => entry && typeof entry.data === "string" && entry.data.length > 0 && typeof entry.content_type === "string",
      ),
    ).toBe(true);
    expect(thumbnailGets.length).toBe(0);
    const loadedSrcs = await page.locator('img.file-icon-thumbnail[data-thumbnail-state="loaded"]').evaluateAll(
      (els) => els.map((el) => el.getAttribute("src") || ""),
    );
    expect(loadedSrcs.length).toBe(12);
    expect(loadedSrcs.every((src) => src.startsWith("blob:"))).toBe(true);

    const calls = readRcloneCalls(tempRoot);
    const batchCalls = calls.filter((args) => args[0] === "backend" && args[1] === "thumbnails-batch");
    const singleCalls = calls.filter((args) => args[0] === "backend" && args[1] === "thumbnail");
    expect(batchCalls.length).toBe(2);
    expect(singleCalls.length).toBe(0);
  });
});

test("navigation mid-prefetch aborts in-flight thumbnails-batch cleanly with no console errors", async ({ page }) => {
  test.setTimeout(30000);
  const entries = [
    { path: "Other", type: "dir" },
    { path: "Other/readme.txt", type: "file", content: "hi" },
  ];
  for (let i = 1; i <= 6; i += 1) {
    entries.push({
      path: `SlowPhotos/IMG_${String(i).padStart(2, "0")}.jpg`,
      type: "file",
      content: `slow-img-${i}`,
      id: `id:slow-${i}`,
    });
  }
  const fixture = {
    remotes: {
      "dropbox:": {
        entries,
        backend_thumbnails: { enabled: true, delay_ms: 4000 },
      },
    },
  };

  await withFixtureServer("batch-cancel", fixture, async ({ tempRoot }) => {
    const pageErrors = [];
    page.on("pageerror", (err) => pageErrors.push(String(err)));
    let prefetchStartedResolve = null;
    const prefetchStarted = new Promise((resolve) => {
      prefetchStartedResolve = resolve;
    });
    page.on("request", (req) => {
      if (new URL(req.url()).pathname === "/thumbnails/prefetch" && req.method() === "POST") {
        if (prefetchStartedResolve) prefetchStartedResolve();
      }
    });

    await page.goto("/?path=SlowPhotos&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
    await prefetchStarted;

    // Navigate away immediately while POST /thumbnails/prefetch is in flight.
    await page.goto("/?path=Other&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
    await expect(page.locator('tr[data-row-path="Other/readme.txt"]')).toBeVisible();

    const tempDir = path.join(tempRoot, "Temp");
    await expect.poll(() => {
      if (!fs.existsSync(tempDir)) return 0;
      return fs.readdirSync(tempDir).filter((name) => name.startsWith("thumbnail-batch-")).length;
    }, { timeout: 5000 }).toBe(0);
    expect(pageErrors).toEqual([]);
  });
});

test("stock rclone without thumbnails-batch falls back cleanly and caches supported=false", async ({ page }) => {
  test.setTimeout(30000);
  const fixture = {
    remotes: {
      "dropbox:": {
        entries: [
          { path: "StockA/a.jpg", type: "file", content: "raw-a" },
          { path: "StockA/b.jpg", type: "file", content: "raw-b" },
          { path: "StockB/c.jpg", type: "file", content: "raw-c" },
          { path: "StockB/d.jpg", type: "file", content: "raw-d" },
        ],
        backend_thumbnails: { mode: "stock" },
      },
    },
  };

  await withFixtureServer("batch-stock", fixture, async ({ tempRoot }) => {
    const prefetchResponses = [];
    const prefetchRequests = [];
    await page.route("**/thumbnail?*", async (route) => {
      // Fulfill fallback GET /thumbnail with a valid 1x1 PNG so we isolate the batch fallback contract.
      const png1x1 = Buffer.from(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
        "base64",
      );
      await route.fulfill({ status: 200, contentType: "image/png", body: png1x1 });
    });
    page.on("request", (req) => {
      if (new URL(req.url()).pathname === "/thumbnails/prefetch" && req.method() === "POST") {
        prefetchRequests.push(req.url());
      }
    });
    page.on("response", async (resp) => {
      if (new URL(resp.url()).pathname === "/thumbnails/prefetch" && resp.request().method() === "POST") {
        try {
          prefetchResponses.push(await resp.json());
        } catch (_err) {}
      }
    });

    await page.goto("/?path=StockA&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
    await expect.poll(
      async () => page.locator('img.file-icon-thumbnail[data-thumbnail-state="loaded"]').count(),
      { timeout: 10000 },
    ).toBe(2);

    expect(prefetchRequests.length).toBe(1);
    expect(prefetchResponses.length).toBe(1);
    expect(prefetchResponses[0].supported).toBe(false);

    // Navigate via in-app client navigation to StockB -> client remembers supported=false and sends 0 new POSTs.
    await page.evaluate(() => {
      window.history.pushState({}, "", "/?path=StockB&path_schema=2");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.locator('tr[data-row-path="StockB/c.jpg"]')).toBeVisible({ timeout: 10000 });
    await expect.poll(
      async () => page.locator('img.file-icon-thumbnail[data-thumbnail-state="loaded"]').count(),
      { timeout: 10000 },
    ).toBe(2);

    expect(prefetchRequests.length).toBe(1);
    const calls = readRcloneCalls(tempRoot);
    const batchCalls = calls.filter((args) => args[0] === "backend" && args[1] === "thumbnails-batch");
    expect(batchCalls.length).toBe(1);
  });
});
