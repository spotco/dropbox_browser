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

test("Photo Map Full screen, Dark mode, and Screen saver toggles work independently and advance smoothly", async ({page}) => {
  test.setTimeout(30000);
  // Stub external tiles, geocoder, and synthetic fixture media so this E2E spec stays offline-safe and deterministic.
  const tinyPng = Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
    "base64",
  );
  await page.route("https://tile.openstreetmap.org/**", (route) =>
    route.fulfill({status: 200, contentType: "image/png", body: tinyPng}),
  );
  await page.route("https://server.arcgisonline.com/**", (route) =>
    route.fulfill({status: 200, contentType: "image/png", body: tinyPng}),
  );
  await page.route("https://nominatim.openstreetmap.org/**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        address: {suburb: "Civic Center", city: "San Francisco", state: "California", country: "United States"},
      }),
    }),
  );
  await page.route("**/photo-map/endpoints/cache?*", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        status: "ok",
        entries: [
          {
            path: "Camera Uploads/lifecycle-01.jpg",
            source_path: "Camera Uploads/lifecycle-01.jpg",
            size: Buffer.byteLength("not a real jpeg 1\n"),
            modified_time: Date.parse("2024-03-01T12:01:00Z") / 1000,
            status: "located",
            media_kind: "photo",
            latitude: 37.7749,
            longitude: -122.4194,
            capture_date: "2024:03:01 12:01:00",
            capture_date_ms: Date.parse("2024-03-01T12:01:00Z"),
            listing_date_ms: Date.parse("2024-03-01T12:01:00Z"),
          },
          {
            path: "Camera Uploads/lifecycle-02.jpg",
            source_path: "Camera Uploads/lifecycle-02.jpg",
            size: Buffer.byteLength("not a real jpeg 2\n"),
            modified_time: Date.parse("2024-03-01T12:02:00Z") / 1000,
            status: "located",
            media_kind: "photo",
            latitude: 37.785,
            longitude: -122.4094,
            capture_date: "2024:03:01 12:02:00",
            capture_date_ms: Date.parse("2024-03-01T12:02:00Z"),
            listing_date_ms: Date.parse("2024-03-01T12:02:00Z"),
          },
        ],
      }),
    }),
  );
  await page.route("**/file?*", (route) =>
    route.fulfill({status: 200, contentType: "image/png", body: tinyPng}),
  );

  await page.goto("/?path=Camera%20Uploads");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.selectOption("#bottom-pane-mode", "photo-map");
  await expect(page.locator("#photo-map-pane")).toBeVisible();
  await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false", {timeout: 15000});

  // Verify toolbar order: Group pins within -> Full screen -> Dark mode -> Screen saver.
  const order = await page.evaluate(() => ({
    group: document.getElementById("photo-map-grouping-distance")?.getBoundingClientRect().x ?? -1,
    fullscreen: document.getElementById("photo-map-fullscreen-toggle")?.getBoundingClientRect().x ?? -1,
    darkMode: document.getElementById("photo-map-dark-mode-toggle")?.getBoundingClientRect().x ?? -1,
    screensaver: document.getElementById("photo-map-screensaver-toggle")?.getBoundingClientRect().x ?? -1,
  }));
  expect(order.group).toBeGreaterThanOrEqual(0);
  expect(order.fullscreen).toBeGreaterThan(order.group);
  expect(order.darkMode).toBeGreaterThan(order.fullscreen);
  expect(order.screensaver).toBeGreaterThan(order.darkMode);

  // Full screen toggles #photo-map-map only and exposes a touch-safe Exit full screen control.
  await page.click("#photo-map-fullscreen-toggle");
  await expect.poll(() => page.evaluate(() => window.DropboxBrowserPhotoMap.isFullscreen())).toBe(true);
  await expect(page.locator("#photo-map-map [data-photo-map-exit-fullscreen]")).toBeVisible();
  await page.click("#photo-map-map [data-photo-map-exit-fullscreen]");
  await expect.poll(() => page.evaluate(() => window.DropboxBrowserPhotoMap.isFullscreen())).toBe(false);

  // Start Screen saver while Dark mode is OFF -> Dark mode must remain OFF.
  await page.click("#photo-map-screensaver-toggle");
  await expect.poll(() => page.evaluate(() => {
    const s = window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getScreensaverState();
    return Boolean(s && s.active && s.phase === "showing");
  }), {timeout: 15000}).toBe(true);

  const pin1 = await page.evaluate(() => {
    const pm = window.DropboxBrowserPhotoMap;
    const activeImg = document.querySelector(".photo-map-screensaver-slide-layer.is-active img");
    const arrow = document.querySelector("[data-ss-beacon-arrow]");
    return {
      isDarkMode: pm.isDarkMode(),
      pinPath: pm.getScreensaverState().currentPinPath,
      locationText: document.querySelector("[data-ss-location-text]")?.textContent || "",
      dateText: document.querySelector("[data-ss-date]")?.textContent || "",
      imgLoaded: Boolean(activeImg && activeImg.complete && activeImg.naturalWidth > 0),
      hasArrow: Boolean(arrow),
    };
  });
  expect(pin1.isDarkMode).toBe(false);
  expect(pin1.imgLoaded).toBe(true);
  expect(pin1.locationText).toContain("San Francisco");
  expect(pin1.dateText.length).toBeGreaterThan(0);
  expect(pin1.hasArrow).toBe(true);

  // Toggle Dark mode ON independently while Screen saver is running, then advance to the next place.
  await page.click("#photo-map-dark-mode-toggle");
  await expect.poll(() => page.evaluate(() => window.DropboxBrowserPhotoMap.isDarkMode())).toBe(true);
  await expect(page.locator("#photo-map-map")).toHaveClass(/photo-map-dark-mode/);

  await page.locator('[data-ss-action="next-pin"]').click({force: true});
  await expect.poll(() => page.evaluate((prev) => {
    const s = window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getScreensaverState();
    return Boolean(s && s.active && s.phase === "showing" && s.currentPinPath && s.currentPinPath !== prev);
  }, pin1.pinPath), {timeout: 15000}).toBe(true);

  // Exit Screen saver -> overlay is removed, and Dark mode stays ON.
  await page.locator('[data-ss-action="exit"]').click({force: true});
  await expect(page.locator(".photo-map-screensaver-overlay")).toHaveCount(0);
  expect(await page.evaluate(() => window.DropboxBrowserPhotoMap.isDarkMode())).toBe(true);

  // Reload page -> Dark mode setting persists across reloads!
  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("#photo-map-pane")).toBeVisible();
  await expect.poll(() => page.evaluate(() => Boolean(
    window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap() && window.DropboxBrowserPhotoMap.isDarkMode()
  ))).toBe(true);
  await expect(page.locator("#photo-map-dark-mode-toggle")).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator("#photo-map-map")).toHaveClass(/photo-map-dark-mode/);

  // Turn Dark mode back OFF and verify persistence clears.
  await page.click("#photo-map-dark-mode-toggle");
  expect(await page.evaluate(() => window.DropboxBrowserPhotoMap.isDarkMode())).toBe(false);
});
