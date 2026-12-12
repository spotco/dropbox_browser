const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8074 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ timeout: 90000 });

const { startServer, stopServer } = require("./support/server");

function generateWavBase64(durationSeconds, freqHz = 440) {
  const sampleRate = 8000;
  const numSamples = Math.max(800, Math.round(sampleRate * durationSeconds));
  const dataSize = numSamples * 2;
  const buf = Buffer.alloc(44 + dataSize);
  buf.write("RIFF", 0);
  buf.writeUInt32LE(36 + dataSize, 4);
  buf.write("WAVE", 8);
  buf.write("fmt ", 12);
  buf.writeUInt32LE(16, 16);
  buf.writeUInt16LE(1, 20);
  buf.writeUInt16LE(1, 22);
  buf.writeUInt32LE(sampleRate, 24);
  buf.writeUInt32LE(sampleRate * 2, 28);
  buf.writeUInt16LE(2, 32);
  buf.writeUInt16LE(16, 34);
  buf.write("data", 36);
  buf.writeUInt32LE(dataSize, 40);
  for (let i = 0; i < numSamples; i += 1) {
    const sample = Math.round(Math.sin((2 * Math.PI * freqHz * i) / sampleRate) * 6000);
    buf.writeInt16LE(sample, 44 + i * 2);
  }
  return buf.toString("base64");
}

function dualCloudConfig(includeLocal = true) {
  const backends = {};
  if (includeLocal) {
    backends.local = { Type: "local", Label: "Local", ShortLabel: "L", Root: "__LOCAL_ROOT__", Capabilities: { Readable: true, Writable: true } };
  }
  backends.dropbox = { Type: "rclone", Label: "Dropbox", ShortLabel: "D", Root: "dropbox:", Capabilities: { Readable: true, Writable: true } };
  backends.gdrive = { Type: "rclone", Label: "Google Drive", ShortLabel: "G", Root: "gdrive:", Capabilities: { Readable: true, Writable: true } };
  return {
    DefaultBackend: "dropbox",
    ...(includeLocal ? { DropboxFolder: "__LOCAL_ROOT__" } : {}),
    Backends: backends,
  };
}

async function withFixtureServer(tag, fixtureObj, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `dbb-255-music-${tag}-`));
  const fixturePath = path.join(dir, "fixture.json");
  const tempRoot = path.join(dir, "runtime");
  fs.mkdirSync(tempRoot, { recursive: true });
  fs.writeFileSync(fixturePath, JSON.stringify(fixtureObj, null, 2), "utf8");
  const server = await startServer({
    fixturePath,
    env: { DROPBOX_BROWSER_E2E_TEMP_ROOT: tempRoot },
  });
  try {
    return await fn({ tempRoot, dir });
  } finally {
    await stopServer(server);
    try {
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 6, retryDelay: 100 });
    } catch (_err) {
      // Best-effort temp cleanup on Windows file handle release race.
    }
  }
}

test("Bug 1A: recursive Music library discovers uncached descendant AlbumB/Deep under cached parent Music", async ({ page }) => {
  const wav1 = generateWavBase64(1.0, 440);
  const wav2 = generateWavBase64(1.0, 550);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "dbb-255-music-1a-"));
  const fixturePath = path.join(dir, "fixture.json");
  const tempRoot = path.join(dir, "runtime");
  fs.mkdirSync(tempRoot, { recursive: true });
  fs.writeFileSync(fixturePath, JSON.stringify({
    remotes: {
      "dropbox:": {
        entries: [
          { path: "Music/AlbumA/song1.wav", type: "file", base64: wav1 },
          { path: "Music/AlbumB/Deep/song2.wav", type: "file", base64: wav2 },
        ],
      },
    },
  }), "utf8");

  let server1 = await startServer({ fixturePath, env: { DROPBOX_BROWSER_E2E_TEMP_ROOT: tempRoot } });
  try {
    // 1. Browse Music so Music, AlbumA, AlbumB, and Deep are all cached on disk.
    await page.goto(baseURL + "/?path=Music&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator('tr[data-row-path="Music/AlbumA"] td.col-size')).not.toContainText(/Calculating|\u2014/, { timeout: 10000 });
    await expect(page.locator('tr[data-row-path="Music/AlbumB"] td.col-size')).not.toContainText(/Calculating|\u2014/, { timeout: 10000 });
    // Ensure Music itself is flushed to disk before stopping.
    await page.waitForTimeout(500);
  } finally {
    await stopServer(server1);
    server1 = null;
  }

  // 2. Delete ONLY Deep's cache file (leaving Music, AlbumA, AlbumB cached on disk with matching local_root!).
  const folderCacheDir = path.join(tempRoot, "Cache", "FolderInfo");
  let removedDeep = 0;
  for (const file of fs.readdirSync(folderCacheDir)) {
    if (!file.endsWith(".json")) continue;
    const full = path.join(folderCacheDir, file);
    const data = JSON.parse(fs.readFileSync(full, "utf8"));
    const rel = String(data.rel_path || data.remote_path || "");
    if (rel.endsWith("Deep")) {
      fs.unlinkSync(full);
      removedDeep += 1;
    }
  }
  expect(removedDeep).toBeGreaterThan(0);

  // 3. Restart server against the SAME tempRoot so Music & AlbumB load from disk cache while Deep is uncached!
  let server2 = await startServer({ fixturePath, env: { DROPBOX_BROWSER_E2E_TEMP_ROOT: tempRoot } });
  try {
    await page.goto(baseURL + "/?path=Music&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("music-player");
    await expect(page.locator("#music-player-pane")).toBeVisible();
    await page.locator("#music-library-load").click();
    // Wait for tree to populate, then expand AlbumB -> Deep to verify song2.wav was discovered!
    const albumBFolder = page.locator("#music-library-tree .music-tree-folder", { hasText: "AlbumB" }).first();
    await expect(albumBFolder).toBeVisible({ timeout: 15000 });
    await albumBFolder.locator("button").first().click();
    const deepFolder = page.locator("#music-library-tree .music-tree-folder", { hasText: "Deep" }).first();
    await expect(deepFolder).toBeVisible({ timeout: 10000 });
    await expect(deepFolder.locator("button").first()).toBeEnabled({ timeout: 10000 });
    await deepFolder.locator("button").first().click();
    await expect(page.locator("#music-library-tree")).toContainText("song2.wav", { timeout: 10000 });
  } finally {
    await stopServer(server2);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("Bug 14A: waveform retains pinned/content-ID v2 cache key on playing instead of falling back to unpinned v1 key", async ({ page }) => {
  const wavA = generateWavBase64(2.0, 440);
  const wavB = generateWavBase64(2.0, 880);
  await withFixtureServer("14a", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": { entries: [{ path: "Music/tone.wav", type: "file", base64: wavA }] },
      "gdrive:": { entries: [{ path: "Music/tone.wav", type: "file", base64: wavB }] },
    },
  }, async () => {
    await page.goto(baseURL + "/?backend=gdrive&path=Music&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("music-player");
    await expect(page.locator("#music-player-pane")).toBeVisible();
    await page.locator("#music-library-load").click();
    const songRow = page.locator("#music-library-tree .music-tree-row", { hasText: "tone.wav" }).first();
    await expect(songRow).toBeVisible({ timeout: 15000 });

    // Ensure Audio Visualization is open before playback starts so waveform decodes and caches.
    const waveformPanel = page.locator("#music-waveform-panel");
    if (!(await waveformPanel.evaluate((el) => Boolean(el.open)))) {
      await page.locator("#music-waveform-panel summary").click();
    }
    await songRow.dblclick();

    // Wait for a waveform cache entry inside dropbox-browser.music-waveform-cache -> MUST be v2 (pinned/cid), NOT legacy unpinned v1!
    await expect.poll(async () => {
      return page.evaluate(() => {
        const raw = localStorage.getItem("dropbox-browser.music-waveform-cache");
        if (!raw) return [];
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) {
          return parsed.map((e) => String((e && e.key) || ""));
        }
        if (parsed && Array.isArray(parsed.entries)) {
          return parsed.entries.map((e) => String((e && e.key) || ""));
        }
        return Object.keys(parsed || {});
      });
    }, { timeout: 15000 }).toEqual(expect.arrayContaining([expect.stringContaining("music-waveform-v2:")]));
  });
});

test("Bug 14B: recursive Music library keeps polling for incomplete Local-only subfolders when Dropbox is already complete", async ({ page }) => {
  const wav = generateWavBase64(1.0, 520);
  await withFixtureServer("14b", {
    remotes: {
      "dropbox:": {
        entries: [{ path: "EmptyNote.txt", type: "file", content: "nothing-here" }],
      },
    },
    local_files: [
      { path: "LocalMusic/Sub1/Sub2/local_track.wav", base64: wav },
    ],
  }, async () => {
    // Visit root so Dropbox root cache completes immediately while LocalMusic/Sub1/Sub2 has not been cached yet.
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.waitForTimeout(400);

    await page.locator("#bottom-pane-mode").selectOption("music-player");
    await expect(page.locator("#music-player-pane")).toBeVisible();
    await page.locator("#music-library-load").click();

    // Local subfolder track MUST appear without needing a manual second Load click!
    const localMusicFolder = page.locator("#music-library-tree .music-tree-folder", { hasText: "LocalMusic" }).first();
    await expect(localMusicFolder).toBeVisible({ timeout: 15000 });
    await expect(localMusicFolder.locator("button").first()).toBeEnabled({ timeout: 15000 });
    await localMusicFolder.locator("button").first().click();
    const sub1Folder = page.locator("#music-library-tree .music-tree-folder", { hasText: "Sub1" }).first();
    await expect(sub1Folder).toBeVisible({ timeout: 10000 });
    await sub1Folder.locator("button").first().click();
    const sub2Folder = page.locator("#music-library-tree .music-tree-folder", { hasText: "Sub2" }).first();
    await expect(sub2Folder).toBeVisible({ timeout: 10000 });
    await sub2Folder.locator("button").first().click();
    await expect(page.locator("#music-library-tree")).toContainText("local_track.wav", { timeout: 10000 });
  });
});

test("Bug 14C: switching backend at the same folder path resets Music library and keeps Load button usable", async ({ page }) => {
  const wavDb = generateWavBase64(1.0, 440);
  const wavGd = generateWavBase64(1.0, 660);
  await withFixtureServer("14c", {
    backends_config: dualCloudConfig(false),
    remotes: {
      "dropbox:": { entries: [{ path: "db_song.wav", type: "file", base64: wavDb }] },
      "gdrive:": { entries: [{ path: "gd_song.wav", type: "file", base64: wavGd }] },
    },
  }, async () => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("music-player");
    await expect(page.locator("#music-player-pane")).toBeVisible();
    await page.locator("#music-library-load").click();
    await expect(page.locator("#music-library-tree")).toContainText("db_song.wav", { timeout: 15000 });

    // Switch backend to Google Drive at the SAME path "" -> stale Dropbox tree must clear and Load must work for GDrive!
    await page.locator("#browse-backend-select").selectOption("gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "gdrive");
    await expect(page.locator("#music-library-tree")).not.toContainText("db_song.wav", { timeout: 5000 });
    await expect(page.locator("#music-library-load")).toBeEnabled();
    await page.locator("#music-library-load").click();
    await expect(page.locator("#music-library-tree")).toContainText("gd_song.wav", { timeout: 15000 });
  });
});

test("Bug 14D: double-clicking an already-queued canonical v2 track works when backend root has a subpath prefix", async ({ page }) => {
  const wav1 = generateWavBase64(1.5, 440);
  const wav2 = generateWavBase64(1.5, 660);
  await withFixtureServer("14d", {
    backends_config: {
      DefaultBackend: "dropbox",
      Backends: {
        dropbox: { Type: "rclone", Label: "Dropbox", ShortLabel: "D", Root: "dropbox:Subroot", Capabilities: { Readable: true, Writable: true } },
      },
    },
    remotes: {
      "dropbox:": {
        entries: [
          { path: "Subroot/Album/track1.wav", type: "file", base64: wav1 },
          { path: "Subroot/Album/track2.wav", type: "file", base64: wav2 },
        ],
      },
    },
  }, async () => {
    // Seed a saved v2 portable playlist containing canonical "Album/track1.wav" and "Album/track2.wav" and load it via UI.
    await page.addInitScript(() => {
      const key = "dropbox-browser.music-playlists";
      if (!localStorage.getItem(key)) {
        localStorage.setItem(key, JSON.stringify({
          version: 2,
          path_schema: 2,
          exported_at: 100,
          playlists: [
            {
              name: "PortableV2",
              last_modified: 100,
              songs: ["Album/track1.wav", "Album/track2.wav"],
            },
          ],
        }));
      }
    });

    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("music-player");
    await expect(page.locator("#music-player-pane")).toBeVisible();
    // Load the saved v2 playlist so both canonical tracks are already in the active playlist.
    await page.locator("#music-playlist-load").click();
    await page.locator("#music-playlist-load-list .music-playlist-load-entry", { hasText: "PortableV2" }).click();
    await page.locator("#music-playlist-load-confirm").click();
    await expect(page.locator("#music-playlist-list")).toContainText("track2.wav", { timeout: 10000 });

    await page.locator("#music-library-load").click();
    const albumFolder = page.locator("#music-library-tree .music-tree-folder", { hasText: "Album" }).first();
    await expect(albumFolder).toBeVisible({ timeout: 15000 });
    await albumFolder.locator("button").first().click();
    const track2Node = page.locator("#music-library-tree .music-tree-row", { hasText: "track2.wav" }).first();
    await expect(track2Node).toBeVisible({ timeout: 15000 });
    await track2Node.dblclick();

    // Active playing track MUST switch to track2.wav (not silently do nothing because remote_path has dropbox:Subroot/ prefix)!
    await expect(page.locator("#music-current-filename")).toContainText("track2.wav", { timeout: 10000 });
  });
});
