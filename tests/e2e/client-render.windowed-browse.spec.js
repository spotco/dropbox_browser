const fs = require("node:fs");
const http = require("node:http");
const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8078 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL, viewport: { width: 1280, height: 500 } });

const { startServer, stopServer } = require("./support/server");

let server = null;

test.beforeAll(async () => {
  test.setTimeout(60000);
  server = await startServer({ clientRender: true, fixtureName: "windowed-huge-folder.json" });
});

test.afterAll(async () => {
  await stopServer(server);
  server = null;
});

test("50k-row folder uses server-side windowed compact-v2 with bounded DOM, wire size, and deep scroll", async ({ page }) => {
  test.setTimeout(30000);
  const listingResponses = [];
  page.on("response", async (resp) => {
    if (resp.url().includes("/browse/endpoints/listing")) {
      try {
        const buf = await resp.body();
        listingResponses.push({ url: resp.url(), status: resp.status(), bytes: buf.length });
      } catch (_err) {
        // Ignore aborted responses during rapid scroll/sort transitions.
      }
    }
  });

  await page.goto("/?path=Camera%20Uploads");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-windowed", "1");
  await expect(page.locator("body")).toHaveAttribute("data-browse-virtualized", "1");
  await expect(page.locator("body")).toHaveAttribute("data-browse-row-count", "50003");
  await expect(page.locator("body")).toHaveAttribute("data-browse-filtered-row-count", "50003");

  // Bounded DOM pool & bounded wire payload (~10-30 KB).
  const renderCount = Number(await page.locator("body").getAttribute("data-browse-render-count"));
  expect(renderCount).toBeGreaterThan(5);
  expect(renderCount).toBeLessThan(60);
  expect(listingResponses.length).toBeGreaterThanOrEqual(1);
  expect(listingResponses[0].bytes).toBeLessThan(35_000);

  // Folders appear first at top of 50k folder.
  await expect(page.locator("tr[data-row-path] .entry-name").first()).toHaveText("Album_000");

  // Scroll deep to ~row 25,000 and verify dynamic window fetch renders real rows there.
  await page.evaluate(() => {
    const main = document.querySelector("main");
    main.scrollTop = Math.floor(main.scrollHeight * 0.5);
  });
  await expect.poll(async () => {
    const texts = await page.locator("tr[data-row-path] .entry-name").allTextContents();
    return texts.some((t) => /^IMG_02\d{4}\./.test(t));
  }, { timeout: 10000 }).toBe(true);

  // Scroll to bottom (~row 50,000) and verify end-of-folder rows load cleanly with bounded LRU page cache.
  await page.evaluate(() => {
    const main = document.querySelector("main");
    main.scrollTop = main.scrollHeight;
  });
  await expect.poll(async () => {
    const texts = await page.locator("tr[data-row-path] .entry-name").allTextContents();
    return texts.some((t) => t === "LOCAL_ONLY_E2E.txt" || /^IMG_04999\d\./.test(t));
  }, { timeout: 10000 }).toBe(true);

  const cachedPages = Number(await page.locator("body").getAttribute("data-browse-window-cached-pages"));
  expect(cachedPages).toBeGreaterThanOrEqual(1);
  expect(cachedPages).toBeLessThanOrEqual(12);

  // In-place refresh preserves deep scroll offset cleanly.
  const scrollBeforeRefresh = await page.evaluate(() => document.querySelector("main").scrollTop);
  expect(scrollBeforeRefresh).toBeGreaterThan(100_000);
  const refreshed = await page.evaluate(() => window.DropboxBrowseClient.refreshCurrentFolderInPlace({ refresh: false }));
  expect(refreshed).toBe(true);
  const scrollAfterRefresh = await page.evaluate(() => document.querySelector("main").scrollTop);
  expect(Math.abs(scrollAfterRefresh - scrollBeforeRefresh)).toBeLessThan(200);
});

test("50k-row windowed folder supports server-side SQL sort, filter, and reveal", async ({ page }) => {
  test.setTimeout(30000);

  // Reveal jumps directly to row ~37,502 on initial load.
  await page.goto("/?path=Camera%20Uploads&reveal=Camera%20Uploads/IMG_037500.jpg&path_schema=2");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-windowed", "1");
  await expect(page.locator("tr[data-row-path] .entry-name", { hasText: "IMG_037500.jpg" })).toBeVisible({ timeout: 10000 });

  // Sort by Size descending via column header -> folders still first, largest files next.
  const sizeSortLink = page.locator('thead a[data-browse-sort="size"]');
  await sizeSortLink.click(); // asc
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-key", "size");
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-direction", "asc");
  await sizeSortLink.click(); // desc
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-direction", "desc");
  await expect.poll(async () => {
    const names = await page.locator("tr[data-row-path] .entry-name").allTextContents();
    return names.length >= 3 && names[0] === "Album_001" && names[1] === "Album_000";
  }, { timeout: 10000 }).toBe(true);

  // Open filters and filter by query + type.
  await page.getByRole("button", { name: "Show Filters" }).click();
  await page.locator("#browse-filter-type").selectOption("mp4");
  await expect(page.locator("body")).toHaveAttribute("data-browse-filtered-row-count", "12500", { timeout: 10000 });

  await page.locator("#browse-filter-query").fill("IMG_04999");
  await expect.poll(async () => Number(await page.locator("body").getAttribute("data-browse-filtered-row-count")), { timeout: 10000 }).toBeLessThan(10);
  await expect(page.locator("tr[data-row-path] .entry-name", { hasText: "IMG_049990.mp4" })).toBeVisible({ timeout: 10000 });

  // Clear filters restores full 50,003 count.
  await page.locator("#browse-filter-reset").click();
  await expect(page.locator("body")).toHaveAttribute("data-browse-filtered-row-count", "50003", { timeout: 10000 });

  // Navigating to a normal small folder switches cleanly back to non-windowed mode.
  await page.goto("/?path=Small%20Folder");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 10000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-windowed", "0");
  await expect(page.locator("tr[data-row-path] .entry-name", { hasText: "hello.txt" })).toBeVisible();
});

test("50k-row windowed folder supports keyboard navigation across virtual window boundaries", async ({ page }) => {
  test.setTimeout(30000);
  await page.goto("/?path=Camera%20Uploads");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-windowed", "1");

  // Focus the first mounted row link, then press End to jump across 50,000 rows into an unloaded window.
  const firstLink = page.locator("tr[data-row-index='0'] a.name");
  await firstLink.focus();
  await page.keyboard.press("End");

  await expect.poll(async () => {
    return page.evaluate(() => {
      const active = document.activeElement;
      const tr = active && active.closest ? active.closest("tr[data-row-index]") : null;
      return tr ? Number(tr.getAttribute("data-row-index")) : -1;
    });
  }, { timeout: 10000 }).toBe(50002);

  // Press ArrowUp to move smoothly to the previous row.
  await page.keyboard.press("ArrowUp");
  await expect.poll(async () => {
    return page.evaluate(() => {
      const active = document.activeElement;
      const tr = active && active.closest ? active.closest("tr[data-row-index]") : null;
      return tr ? Number(tr.getAttribute("data-row-index")) : -1;
    });
  }, { timeout: 5000 }).toBe(50001);

  // Press End from deep in the list, verify exact bottom row 50002 keeps focus (not lost to BODY),
  // then press Home and verify focus returns cleanly to row 0.
  await page.keyboard.press("End");
  await expect.poll(async () => {
    return page.evaluate(() => {
      const active = document.activeElement;
      const tr = active && active.closest ? active.closest("tr[data-row-index]") : null;
      return tr ? Number(tr.getAttribute("data-row-index")) : -1;
    });
  }, { timeout: 10000 }).toBe(50002);
  await expect(page.locator("body")).toHaveAttribute("data-browse-visible-range", /:50003$/);

  await page.keyboard.press("Home");
  await expect.poll(async () => {
    return page.evaluate(() => {
      const active = document.activeElement;
      const tr = active && active.closest ? active.closest("tr[data-row-index]") : null;
      return tr ? Number(tr.getAttribute("data-row-index")) : -1;
    });
  }, { timeout: 10000 }).toBe(0);
});

test("50k-row windowed folder survives human-jitter scrubbing, rapid sort bursts, and deep refresh-to-top without stuck placeholders or console errors", async ({ page }) => {
  test.setTimeout(45000);
  const errors = [];
  page.on("pageerror", (err) => errors.push(String(err)));
  page.on("console", (msg) => {
    if (msg.type() !== "error") return;
    const text = msg.text();
    // Synthetic 50k SQLite fixture rows have no image bytes on disk, so thumbnail 404s are expected.
    if (text.includes("status of 404")) return;
    errors.push(text);
  });

  await page.goto("/?path=Camera%20Uploads");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-windowed", "1");

  // 1. Human-jitter scrubbing across the entire compressed 50k virtual scroll range.
  const fracs = [0.18, 0.72, 0.995, 0.41, 0.87, 1.0];
  for (const frac of fracs) {
    await page.evaluate((f) => {
      const main = document.querySelector("main");
      main.scrollTop = Math.round((main.scrollHeight - main.clientHeight) * f);
    }, frac);
    await page.waitForTimeout(140);
  }

  // At maxScroll (1.0), the very last row (index 50002) MUST be reachable and mounted (not short by 3+ rows!).
  await expect.poll(async () => {
    return page.evaluate(() => {
      const visiblePh = document.querySelectorAll("tbody tr[data-browse-placeholder='1']:not([hidden])").length;
      const lastRow = document.querySelector("tbody tr[data-row-index='50002']:not([hidden])");
      return { visiblePh, hasLastRow: !!lastRow, range: document.body.dataset.browseVisibleRange };
    });
  }, { timeout: 10000 }).toEqual({
    visiblePh: 0,
    hasLastRow: true,
    range: expect.stringMatching(/:50003$/),
  });

  // 2. Rapid burst sort switching without waiting for intermediate responses.
  for (const key of ["date", "size", "type", "name"]) {
    await page.locator(`thead a[data-browse-sort="${key}"]`).click();
    await page.waitForTimeout(90);
  }
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-key", "name", { timeout: 10000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 10000 });

  // 3. Scroll to 50%, run in-place refresh, then jump immediately to top (0) and verify 0 stuck placeholders.
  await page.evaluate(() => {
    const main = document.querySelector("main");
    main.scrollTop = Math.round((main.scrollHeight - main.clientHeight) * 0.5);
  });
  await page.waitForTimeout(350);
  const scrollBefore = await page.evaluate(() => document.querySelector("main").scrollTop);
  const ok = await page.evaluate(() => window.DropboxBrowseClient.refreshCurrentFolderInPlace({ refresh: false }));
  expect(ok).toBe(true);
  const scrollAfter = await page.evaluate(() => document.querySelector("main").scrollTop);
  expect(Math.abs(scrollAfter - scrollBefore)).toBeLessThan(250);

  await page.evaluate(() => {
    document.querySelector("main").scrollTop = 0;
  });
  await expect.poll(async () => {
    return page.evaluate(() => ({
      visiblePh: document.querySelectorAll("tbody tr[data-browse-placeholder='1']:not([hidden])").length,
      firstText: document.querySelector("tbody tr[data-row-path] .entry-name")?.textContent?.trim() || "",
      cachedPages: Number(document.body.dataset.browseWindowCachedPages || 0),
    }));
  }, { timeout: 10000 }).toMatchObject({
    visiblePh: 0,
    firstText: "Album_000",
  });

  const cachedPages = Number(await page.locator("body").getAttribute("data-browse-window-cached-pages"));
  expect(cachedPages).toBeLessThanOrEqual(12);
  expect(errors).toEqual([]);
});

test("50k-row windowed folder hover preview debounces sweeps and uses preview thumbnail instead of /file", async ({ page }) => {
  test.setTimeout(35000);
  const errors = [];
  const previewThumbRequests = [];
  const fileRequests = [];

  page.on("pageerror", (err) => errors.push(String(err)));
  page.on("console", (msg) => {
    if (msg.type() !== "error") return;
    if (msg.text().includes("status of 404")) return;
    errors.push(msg.text());
  });
  page.on("request", (req) => {
    const url = req.url();
    if (url.includes("/thumbnail") && url.includes("mode=preview")) {
      previewThumbRequests.push(url);
    }
    if (url.includes("/file?")) {
      fileRequests.push(url);
    }
  });

  const tinyPng = Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
    "base64",
  );
  await page.route("**/thumbnail*mode=preview*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "image/png",
      body: tinyPng,
    });
  });

  await page.goto("/?path=Camera%20Uploads");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-windowed", "1");

  // Hovering a remote image filename loads #browse-image-hover-preview via /thumbnail?...&size=1024&mode=preview
  // instead of downloading the full original via /file.
  const imgLinks = page.locator("tbody tr[data-row-kind='file'] a.name[href*='source=remote']").filter({ hasText: /\.(jpe?g|png)$/i });
  await expect(imgLinks.first()).toBeVisible({ timeout: 10000 });
  const fileReqsBefore = fileRequests.length;
  await imgLinks.first().hover();
  const previewBox = page.locator("#browse-image-hover-preview");
  await expect(previewBox).toHaveAttribute("data-state", "loaded", { timeout: 5000 });
  expect(previewThumbRequests.length).toBeGreaterThanOrEqual(1);
  expect(previewThumbRequests[0]).toContain("size=1024");
  expect(previewThumbRequests[0]).toContain("mode=preview");
  expect(fileRequests.length).toBe(fileReqsBefore);

  // Moving pointer away hides the preview cleanly.
  await page.mouse.move(5, 5);
  await expect(previewBox).toHaveClass(/hidden/, { timeout: 3000 });
  expect(errors).toEqual([]);
});

test("50k-row windowed folder survives real UI refresh button and Shift+Refresh (POST /refresh-cache) and stays quiet during post-action soak", async ({ page }) => {
  test.setTimeout(35000);
  const errors = [];
  const refreshBodies = [];
  let listingReqsDuringSoak = 0;
  let inSoak = false;

  page.on("pageerror", (err) => errors.push(String(err)));
  page.on("console", (msg) => {
    if (msg.type() !== "error") return;
    if (msg.text().includes("status of 404")) return;
    errors.push(msg.text());
  });
  page.on("request", (req) => {
    if (req.url().includes("/refresh-cache") && req.method() === "POST") {
      refreshBodies.push(req.postData() || "");
    }
    if (inSoak && req.url().includes("/browse/endpoints/listing")) listingReqsDuringSoak += 1;
  });

  await page.goto("/?path=Camera%20Uploads");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-windowed", "1");

  // Click the actual UI #refresh-cache button (which fires POST /refresh-cache -> refresh=1).
  await page.locator("#refresh-cache").click();
  await expect(page.locator("#refresh-blocker")).toHaveClass(/hidden/, { timeout: 15000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
  expect(refreshBodies.length).toBe(1);
  expect(refreshBodies[0]).toContain("recursive=0");

  // Also exercise Shift+Click Refresh (`recursive=1`) cleanly without hanging.
  await page.locator("#refresh-cache").click({ modifiers: ["Shift"] });
  await expect(page.locator("#refresh-blocker")).toHaveClass(/hidden/, { timeout: 15000 });
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", { timeout: 15000 });
  expect(refreshBodies.length).toBe(2);
  expect(refreshBodies[1]).toContain("recursive=1");

  // Quiet-settle soak (3.5s): verify no runaway in-place refresh loop or listing storm.
  const refCountBeforeSoak = Number(await page.locator("body").getAttribute("data-browse-in-place-refresh-count") || "0");
  inSoak = true;
  await page.waitForTimeout(3500);
  inSoak = false;
  const refCountAfterSoak = Number(await page.locator("body").getAttribute("data-browse-in-place-refresh-count") || "0");
  const visiblePh = await page.locator("tbody tr[data-browse-placeholder='1']:not([hidden])").count();

  expect(refCountAfterSoak - refCountBeforeSoak).toBeLessThanOrEqual(1);
  expect(listingReqsDuringSoak).toBeLessThanOrEqual(1);
  expect(visiblePh).toBe(0);
  expect(errors).toEqual([]);
});

function countIndexDbFds(pid) {
  const fdDir = `/proc/${pid}/fd`;
  let count = 0;
  for (const name of fs.readdirSync(fdDir)) {
    try {
      const target = fs.readlinkSync(`${fdDir}/${name}`);
      if (target.includes("index_v1.sqlite3")) count += 1;
    } catch (_err) {
      // FD may close concurrently between readdir and readlink.
    }
  }
  return count;
}

function getWithNewConnection(url) {
  return new Promise((resolve, reject) => {
    const req = http.get(url, { agent: false, headers: { Connection: "close" } }, (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => resolve({ status: res.statusCode, bytes: Buffer.concat(chunks).length }));
      res.on("error", reject);
    });
    req.on("error", reject);
  });
}

test("windowed SQLite-backed browse requests do not leak index_v1.sqlite3 file descriptors across closed HTTP connections", async () => {
  test.setTimeout(30000);
  test.skip(process.platform !== "linux" || !server || !server.child || !fs.existsSync(`/proc/${server.child.pid}/fd`), "Requires Linux /proc/<pid>/fd");

  const pid = server.child.pid;
  const makeUrl = (offset) =>
    `${baseURL}/browse/endpoints/listing?path=Camera%20Uploads&path_schema=2&offset=${offset}&limit=10&format=compact-v2`;

  // Warm up so index_v1.sqlite3 and its WAL are initialized and at least one reader exists.
  const warm = await getWithNewConnection(makeUrl(0));
  expect(warm.status).toBe(200);
  await new Promise((r) => setTimeout(r, 150));

  const fdsBefore = countIndexDbFds(pid);
  expect(fdsBefore).toBeGreaterThanOrEqual(2);

  // Each closed HTTP connection spawns and exits a ThreadingHTTPServer handler thread.
  for (let i = 1; i <= 40; i += 1) {
    const res = await getWithNewConnection(makeUrl(i * 10));
    expect(res.status).toBe(200);
  }
  await new Promise((r) => setTimeout(r, 200));

  const fdsAfter = countIndexDbFds(pid);
  // Bounded pool allows a small handful of concurrent WAL readers (2-3 FDs each);
  // pre-fix leak opened 80 FDs across 40 closed connections.
  expect(fdsAfter - fdsBefore).toBeLessThanOrEqual(12);
});
