const path = require("node:path");
const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8054 + workerPortOffset);
process.env.DROPBOX_BROWSER_E2E_FIXTURE = path.join(__dirname, "fixtures", "phase4-generalized-sync.json");

const { startServer, stopServer } = require("./support/server");

const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
let server = null;

test.describe.configure({ mode: "serial", timeout: 120000 });
test.use({ baseURL });

test.beforeAll(async () => {
  test.setTimeout(60000);
  server = await startServer({ fixtureName: "phase4-generalized-sync.json" });
});

test.afterAll(async () => {
  await stopServer(server);
  server = null;
});

function playlistDoc(playlists, version = 2) {
  return {
    exported_at: 100,
    path_schema: version === 2 ? 2 : 1,
    playlists: playlists.map((p) => ({
      last_modified: 100,
      name: p.name,
      songs: p.songs,
    })),
    version,
  };
}

async function seedStorage(page, entries) {
  await page.addInitScript((map) => {
    for (const [k, v] of Object.entries(map)) {
      const fullKey = `dropbox-browser.${k}`;
      if (localStorage.getItem(fullKey) === null) {
        localStorage.setItem(fullKey, JSON.stringify(v));
      }
    }
  }, entries);
}

test("Phase 5B: playlist sync targets PlaylistSyncBackend (Dropbox) independent of active GDrive selector, exports canonical v2, and handles reorder-only same-size Push", async ({ page }) => {
  const syncPath = "Playlists/phase5b_independent.json";
  const initial = playlistDoc([
    { name: "Unicode Mix 東京", songs: ["dropbox:Music/Track A.mp3", "Music/Track B.mp3"] },
  ], 1);
  await seedStorage(page, { "music-playlists": initial });

  // Active browse backend is gdrive, while PlaylistSyncBackend defaults to dropbox.
  await page.goto(`/?backend=gdrive&music_playlist_sync_path=${encodeURIComponent(syncPath)}`);
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("#browse-backend-select")).toHaveValue("gdrive");

  await page.locator("#bottom-pane-mode").selectOption("music-player");
  await expect(page.locator("#music-player-pane")).toBeVisible();

  // Push while active backend is GDrive -> must write to Dropbox, NOT GDrive!
  await page.locator("#music-playlist-sync-push").click();
  await expect(page.locator("#music-playlist-sync-dialog")).toBeVisible({ timeout: 30000 });
  await expect(page.locator("#music-playlist-sync-title")).toHaveText("Replace Dropbox Saved Playlists from Local");
  await expect(page.locator("#music-playlist-sync-summary")).toHaveValue(/Added "Unicode Mix 東京" \(2 items\)/);
  await page.locator("#music-playlist-sync-confirm").click();
  await expect(page.locator("#music-player-status-text")).toContainText("Replaced the Dropbox playlist file");

  // Verify Dropbox has portable canonical v2 JSON (no dropbox: prefix!), and GDrive does NOT have the file.
  const dropboxResp = await page.request.get(`/file?path=${encodeURIComponent(syncPath)}&backend=dropbox&strict=1&path_schema=2`);
  expect(dropboxResp.status()).toBe(200);
  const dropboxJson = JSON.parse(await dropboxResp.text());
  expect(dropboxJson.version).toBe(2);
  expect(dropboxJson.path_schema).toBe(2);
  expect(dropboxJson.playlists[0].name).toBe("Unicode Mix 東京");
  expect(dropboxJson.playlists[0].songs).toEqual(["Music/Track A.mp3", "Music/Track B.mp3"]);

  // Pre-first-sync local saved playlists (no lastSyncedSignature yet) MUST warn on Pull!
  await page.evaluate(() => {
    localStorage.removeItem("dropbox-browser.music-playlist-sync-state");
  });
  await page.locator("#music-playlist-sync-pull").click();
  await expect(page.locator("#music-playlist-sync-dialog")).toBeVisible({ timeout: 30000 });
  await expect(page.locator("#music-playlist-sync-notice")).toContainText("unsynced local playlist edits");
  await page.locator("#music-playlist-sync-cancel").click();
  await expect(page.locator("#music-playlist-sync-dialog")).toBeHidden();

  const gdriveResp = await page.request.get(`/file?path=${encodeURIComponent(syncPath)}&backend=gdrive&strict=1&path_schema=2`);
  expect(gdriveResp.status()).toBe(404);

  // Now reorder the playlist to exact same byte length ([Track B, Track A]) and Push again!
  await page.evaluate(() => {
    const key = "dropbox-browser.music-playlists";
    const data = JSON.parse(localStorage.getItem(key));
    data.playlists[0].songs = ["Music/Track B.mp3", "Music/Track A.mp3"];
    localStorage.setItem(key, JSON.stringify(data));
  });
  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.locator("#bottom-pane-mode").selectOption("music-player");

  await page.locator("#music-playlist-sync-push").click();
  await expect(page.locator("#music-playlist-sync-dialog")).toBeVisible({ timeout: 30000 });
  await expect(page.locator("#music-playlist-sync-summary")).toHaveValue(/Changed "Unicode Mix 東京": reordered/);
  await page.locator("#music-playlist-sync-confirm").click();
  await expect(page.locator("#music-player-status-text")).toContainText("Replaced the Dropbox playlist file");

  const dropboxAfter = JSON.parse(await (await page.request.get(`/file?path=${encodeURIComponent(syncPath)}&backend=dropbox&strict=1&path_schema=2`)).text());
  expect(dropboxAfter.playlists[0].songs).toEqual(["Music/Track B.mp3", "Music/Track A.mp3"]);
});

test("Phase 5B: offline outage permits explicit local-only save with unsynced status, validated Local pull fallback, and no reconnect auto-sync", async ({ page }) => {
  const syncPath = "Playlists/phase5b_offline.json";
  const localOnlyData = playlistDoc([{ name: "Offline Mix", songs: ["Music/offline-1.mp3"] }], 2);
  await seedStorage(page, { "music-playlists": localOnlyData });

  await page.goto(`/?backend=dropbox&music_playlist_sync_path=${encodeURIComponent(syncPath)}`);
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.locator("#bottom-pane-mode").selectOption("music-player");

  // Simulate Dropbox outage (502) on GET /file for backend=dropbox only; Local stays reachable.
  let dropboxOffline = true;
  await page.route("**/file?*", async (route) => {
    const url = new URL(route.request().url());
    if (dropboxOffline && url.searchParams.get("backend") === "dropbox") {
      await route.fulfill({ status: 502, body: "Simulated Dropbox outage" });
      return;
    }
    await route.continue();
  });

  // Push during outage -> offers explicit local-only save, does NOT call /sync!
  let syncPostCount = 0;
  await page.route("**/sync", async (route) => {
    if (route.request().method() === "POST") syncPostCount += 1;
    await route.continue();
  });

  await page.locator("#music-playlist-sync-push").click();
  await expect(page.locator("#music-playlist-sync-dialog")).toBeVisible({ timeout: 30000 });
  await expect(page.locator("#music-playlist-sync-title")).toHaveText("Save Local Playlist Copy Only (Dropbox Unavailable)");
  await expect(page.locator("#music-playlist-sync-notice")).toContainText("local file only");
  await expect(page.locator("#music-playlist-sync-summary")).toHaveValue(/Added "Offline Mix" \(1 items\)/);
  await page.locator("#music-playlist-sync-confirm").click();
  await expect(page.locator("#music-player-status-text")).toContainText("Saved playlists locally; Dropbox is not synced.");
  expect(syncPostCount).toBe(0);

  // Confirm Local has the saved bytes and Dropbox does NOT.
  const localFile = await page.request.get(`/file?path=${encodeURIComponent(syncPath)}&backend=local&strict=1&path_schema=2`);
  expect(localFile.status()).toBe(200);
  expect(await localFile.text()).toContain("Offline Mix");

  // Reconnect Dropbox: verify NO automatic push or pull occurs!
  dropboxOffline = false;
  await page.waitForTimeout(400);
  expect(syncPostCount).toBe(0);
  const dropboxCheck = await page.request.get(`/file?path=${encodeURIComponent(syncPath)}&backend=dropbox&strict=1&path_schema=2`);
  expect(dropboxCheck.status()).toBe(404);

  // Clear browser store and Pull while Dropbox is missing (404) -> falls back to validated Local copy!
  await page.evaluate(() => {
    localStorage.setItem("dropbox-browser.music-playlists", JSON.stringify({ version: 2, playlists: [] }));
  });
  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.locator("#bottom-pane-mode").selectOption("music-player");

  await page.locator("#music-playlist-sync-pull").click();
  await expect(page.locator("#music-playlist-sync-dialog")).toBeVisible({ timeout: 30000 });
  await expect(page.locator("#music-playlist-sync-title")).toHaveText("Replace Local Saved Playlists from Local (Fallback)");
  await expect(page.locator("#music-playlist-sync-notice")).toContainText("unsynced local playlist edits");
  await expect(page.locator("#music-playlist-sync-summary")).toHaveValue(/Added "Offline Mix" \(1 items\)/);
  await page.locator("#music-playlist-sync-confirm").click();
  await expect(page.locator("#music-player-status-text")).toContainText("Replaced local saved playlists from Local fallback");
});
