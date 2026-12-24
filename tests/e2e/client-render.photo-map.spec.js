const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8026 + workerPortOffset);
test.use({baseURL: `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`});
const { startServer, stopServer } = require("./support/server");

let server = null;

test.beforeAll(async () => {
  server = await startServer({fixtureName: "camera-uploads-lifecycle.json"});
});

test.afterAll(async () => {
  await stopServer(server);
  server = null;
});

test("Photo Map starts only when selected, tears down on mode changes, and reopens from cache", async ({page}) => {
  const photoMapRequests = [];
  page.on("request", (request) => {
    const url = request.url();
    if (url.includes("/photo-map/endpoints/") || url.includes("/assets/vendor/leaflet/") || url.includes("/file?")) {
      photoMapRequests.push({method: request.method(), url});
    }
  });

  await page.goto("/?path=Camera%20Uploads");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("#bottom-pane-mode")).toBeEnabled();

  await page.selectOption("#bottom-pane-mode", "music-player");
  await expect(page.locator("#music-player-pane")).toBeVisible();
  await page.selectOption("#bottom-pane-mode", "video-player");
  await expect(page.locator("#video-player-pane")).toBeVisible();
  expect(photoMapRequests).toEqual([]);

  await page.selectOption("#bottom-pane-mode", "photo-map");
  await expect(page.locator("#photo-map-pane")).toBeVisible();
  await expect.poll(() => page.evaluate(() => Boolean(
    window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap()
  ))).toBe(true);
  await expect.poll(() => photoMapRequests.some((request) => request.url.includes("/photo-map/endpoints/cache?"))).toBe(true);
  await expect.poll(() => photoMapRequests.filter((request) => request.url.includes("/file?")).length).toBe(2);
  await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false");

  const firstRangeCount = photoMapRequests.filter((request) => request.url.includes("/file?")).length;
  expect(firstRangeCount).toBe(2);

  await page.selectOption("#bottom-pane-mode", "music-player");
  await expect(page.locator("#photo-map-pane")).toBeHidden();
  await expect.poll(() => page.evaluate(() => Boolean(
    window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap()
  ))).toBe(false);
  await page.waitForTimeout(250);
  expect(photoMapRequests.filter((request) => request.url.includes("/file?")).length).toBe(firstRangeCount);

  await page.selectOption("#bottom-pane-mode", "video-player");
  await expect(page.locator("#video-player-pane")).toBeVisible();
  await page.selectOption("#bottom-pane-mode", "photo-map");
  await expect(page.locator("#photo-map-pane")).toBeVisible();
  await expect.poll(() => page.evaluate(() => Boolean(
    window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap()
  ))).toBe(true);
  await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false");
  expect(photoMapRequests.filter((request) => request.url.includes("/file?")).length).toBe(firstRangeCount);
});

test("Photo Map requests user location only when tab is selected and open, and uses it to center the map", async ({browser}) => {
  const userLat = 37.7749;
  const userLng = -122.4194;
  const context = await browser.newContext({
    baseURL: `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`,
    permissions: ["geolocation"],
    geolocation: {latitude: userLat, longitude: userLng},
  });
  const page = await context.newPage();
  try {
    await page.addInitScript(() => {
      window.__geoRequestCount = 0;
      const origGeo = navigator.geolocation;
      if (origGeo && typeof origGeo.getCurrentPosition === "function") {
        const origGet = origGeo.getCurrentPosition.bind(origGeo);
        origGeo.getCurrentPosition = function (...args) {
          window.__geoRequestCount += 1;
          return origGet(...args);
        };
      }
    });

    // 1. Load with default server-log tab: must NOT ask for geolocation.
    await page.goto("/?path=Camera%20Uploads");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.selectOption("#bottom-pane-mode", "music-player");
    await page.waitForTimeout(200);
    expect(await page.evaluate(() => window.__geoRequestCount)).toBe(0);

    // 2. Select Photo Map tab: MUST ask for geolocation and center on user's location.
    await page.selectOption("#bottom-pane-mode", "photo-map");
    await expect.poll(() => page.evaluate(() => window.__geoRequestCount)).toBe(1);
    await expect.poll(async () => page.evaluate(() => {
      const map = window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap();
      if (!map) return null;
      const center = map.getCenter();
      return {lat: center.lat, lng: center.lng, zoom: map.getZoom()};
    })).toEqual(expect.objectContaining({
      lat: expect.closeTo(userLat, 2),
      lng: expect.closeTo(userLng, 2),
      zoom: 10,
    }));

    // 3. Reload with Photo Map already selected and open: asks on load and uses location.
    await page.reload();
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect.poll(() => page.evaluate(() => window.__geoRequestCount)).toBe(1);
    await expect.poll(async () => page.evaluate(() => {
      const map = window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap();
      if (!map) return null;
      const center = map.getCenter();
      return {lat: center.lat, lng: center.lng};
    })).toEqual({
      lat: expect.closeTo(userLat, 2),
      lng: expect.closeTo(userLng, 2),
    });

    // 4. Minimize bottom panel and reload with Photo Map selected: must NOT ask until restored.
    await page.locator("#bottom-pane-minimize").click();
    await expect(page.locator("#log-panel")).toHaveAttribute("data-minimized", "true");
    await page.reload();
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.waitForTimeout(300);
    expect(await page.evaluate(() => window.__geoRequestCount)).toBe(0);

    // Restoring the minimized Photo Map panel triggers geolocation and centers the map.
    await page.locator("#bottom-pane-minimize").click();
    await expect.poll(() => page.evaluate(() => window.__geoRequestCount)).toBe(1);
    await expect.poll(async () => page.evaluate(() => {
      const map = window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap();
      if (!map) return null;
      const center = map.getCenter();
      return {lat: center.lat, lng: center.lng};
    })).toEqual({
      lat: expect.closeTo(userLat, 2),
      lng: expect.closeTo(userLng, 2),
    });
  } finally {
    await context.close();
  }
});
