const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8075 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ timeout: 120000 });

const { startServer, stopServer } = require("./support/server");

const repoRoot = path.resolve(__dirname, "..", "..");

function resolveFfmpegExecutable() {
  const candidates = process.platform === "win32"
    ? [path.join(repoRoot, ".tools", "windows-x64", "ffmpeg.exe"), "ffmpeg.exe", "ffmpeg"]
    : [
        path.join(repoRoot, ".tools", "darwin-x64", "bin", "ffmpeg"),
        path.join(repoRoot, ".tools", "darwin-arm64", "bin", "ffmpeg"),
        path.join(repoRoot, ".tools", "linux-x64", "bin", "ffmpeg"),
        path.join(repoRoot, ".tools", "darwin-x64", "ffmpeg"),
        path.join(repoRoot, ".tools", "darwin-arm64", "ffmpeg"),
        path.join(repoRoot, ".tools", "linux-x64", "ffmpeg"),
        path.join(repoRoot, "tools", "osx-intel", "bin", "ffmpeg"),
        "ffmpeg",
      ];
  for (const candidate of candidates) {
    if (path.isAbsolute(candidate)) {
      if (fs.existsSync(candidate)) return candidate;
    } else {
      try {
        execFileSync(candidate, ["-version"], { stdio: "ignore" });
        return candidate;
      } catch (_err) {}
    }
  }
  return null;
}

function generateMkvWithSubtitleBase64(tempDir, name, color, subText) {
  const ffmpegExe = resolveFfmpegExecutable();
  if (!ffmpegExe) throw new Error("ffmpeg executable not found");
  const srtPath = path.join(tempDir, `${name}.srt`);
  fs.writeFileSync(srtPath, `1\n00:00:00,000 --> 00:00:04,000\n${subText}\n`, "utf8");
  const outPath = path.join(tempDir, name);
  execFileSync(
    ffmpegExe,
    [
      "-y",
      "-f", "lavfi", "-i", `color=c=${color}:s=160x90:r=10:d=4`,
      "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4",
      "-i", srtPath,
      "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
      "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
      "-c:a", "aac", "-b:a", "64k",
      "-c:s", "srt",
      "-metadata:s:s:0", "language=eng",
      "-metadata:s:s:0", "title=English",
      outPath,
    ],
    { stdio: "ignore", timeout: 30000 },
  );
  return fs.readFileSync(outPath).toString("base64");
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

let sharedMediaDir = null;
let mkvDbBase64 = "";
let mkvGdBase64 = "";
let mkvClip2Base64 = "";

test.beforeAll(async () => {
  sharedMediaDir = fs.mkdtempSync(path.join(os.tmpdir(), "dbb-255-vid-media-"));
  mkvDbBase64 = generateMkvWithSubtitleBase64(sharedMediaDir, "db-clip.mkv", "red", "Dropbox Subtitle Line");
  mkvGdBase64 = generateMkvWithSubtitleBase64(sharedMediaDir, "gd-clip.mkv", "green", "GDrive Subtitle Line");
  mkvClip2Base64 = generateMkvWithSubtitleBase64(sharedMediaDir, "clip2.mkv", "blue", "Clip Two Subtitle");
});

test.afterAll(async () => {
  if (sharedMediaDir) {
    fs.rmSync(sharedMediaDir, { recursive: true, force: true });
    sharedMediaDir = null;
  }
});

async function withFixtureServer(tag, fixtureObj, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `dbb-255-vid-${tag}-`));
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

test("Bug 13A: transient /video/endpoints/probe failure can be retried without a full page reload", async ({ page }) => {
  await withFixtureServer("13a", {
    backends_config: dualCloudConfig(false),
    remotes: {
      "dropbox:": { entries: [{ path: "Videos/clip.mkv", type: "file", base64: mkvDbBase64 }] },
      "gdrive:": { entries: [{ path: "Videos/clip.mkv", type: "file", base64: mkvGdBase64 }] },
    },
  }, async () => {
    let probeCalls = 0;
    let failFirstProbe = true;
    await page.route("**/video/endpoints/probe?*", async (route) => {
      probeCalls += 1;
      if (failFirstProbe) {
        failFirstProbe = false;
        await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ error: "transient probe failure" }) });
        return;
      }
      await route.continue();
    });

    await page.goto(baseURL + "/?path=Videos&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(page.locator("#video-player-pane")).toBeVisible();
    await page.locator("#video-library-load").click();
    const row = page.locator("#video-library-tree .music-tree-row", { hasText: "clip.mkv" }).first();
    await expect(row).toBeVisible({ timeout: 15000 });

    // First attempt hits transient 503 probe failure.
    await row.dblclick();
    await expect.poll(() => probeCalls, { timeout: 10000 }).toBe(1);
    await expect(page.locator("#video-playback-placeholder")).toContainText(/Could not inspect|unavailable|failed/i, { timeout: 10000 });

    // Retry double-clicking the same video -> MUST fire a 2nd /video/endpoints/probe request and succeed!
    await row.dblclick();
    await expect.poll(() => probeCalls, { timeout: 10000 }).toBeGreaterThanOrEqual(2);
    await expect(page.locator("#video-audio-track")).toBeEnabled({ timeout: 15000 });
  });
});

test("Bug 13B: probe-stage 404/409 failure auto-skips to the next video in playlist", async ({ page }) => {
  await withFixtureServer("13b", {
    backends_config: dualCloudConfig(false),
    remotes: {
      "dropbox:": {
        entries: [
          { path: "Videos/clip1.mkv", type: "file", base64: mkvDbBase64 },
          { path: "Videos/clip2.mkv", type: "file", base64: mkvClip2Base64 },
        ],
      },
      "gdrive:": { entries: [] },
    },
  }, async () => {
    await page.route("**/video/endpoints/probe?*", async (route) => {
      const u = new URL(route.request().url());
      if ((u.searchParams.get("path") || "").includes("clip1.mkv")) {
        await route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ error: "missing on probe" }) });
        return;
      }
      await route.continue();
    });

    await page.goto(baseURL + "/?path=Videos&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(page.locator("#video-player-pane")).toBeVisible();
    await page.locator("#video-library-load").click();

    // Add both clips to playlist via context menu and start clip1.
    const row1 = page.locator("#video-library-tree .music-tree-row", { hasText: "clip1.mkv" }).first();
    const row2 = page.locator("#video-library-tree .music-tree-row", { hasText: "clip2.mkv" }).first();
    await expect(row1).toBeVisible({ timeout: 15000 });
    await expect(row2).toBeVisible({ timeout: 15000 });
    await row1.click();
    await row1.click({ button: "right" });
    await page.locator('#video-library-context-menu [data-action="add-selected"]').click();
    await row2.click();
    await row2.click({ button: "right" });
    await page.locator('#video-library-context-menu [data-action="add-selected"]').click();

    // Start clip1 -> HEAD succeeds, probe returns 404 -> MUST auto-skip to clip2!
    const plItem1 = page.locator("#video-playlist-list .music-playlist-row", { hasText: "clip1.mkv" }).first();
    await expect(plItem1).toBeVisible({ timeout: 10000 });
    await plItem1.dblclick();

    await expect(page.locator("#video-current-title")).toContainText("clip2.mkv", { timeout: 15000 });
  });
});

test("Bug 13C: subtitle VTT cache is scoped by backend/version so GDrive does not display Dropbox subtitles for same path", async ({ page }) => {
  await withFixtureServer("13c", {
    backends_config: dualCloudConfig(false),
    remotes: {
      "dropbox:": { entries: [{ path: "Videos/shared.mkv", type: "file", base64: mkvDbBase64 }] },
      "gdrive:": { entries: [{ path: "Videos/shared.mkv", type: "file", base64: mkvGdBase64 }] },
    },
  }, async () => {
    const subRequests = [];
    page.on("response", async (resp) => {
      const u = new URL(resp.url());
      if (u.pathname.startsWith("/video/endpoints/subtitles")) {
        const body = await resp.text().catch(() => "");
        subRequests.push({ pathname: u.pathname, backend: u.searchParams.get("backend"), pinnedBackend: u.searchParams.get("pinned_backend"), body });
      }
    });

    await page.goto(baseURL + "/?backend=dropbox&path=Videos&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(page.locator("#video-player-pane")).toBeVisible();
    await page.locator("#video-library-load").click();
    const dbRow = page.locator("#video-library-tree .music-tree-row", { hasText: "shared.mkv" }).first();
    await expect(dbRow).toBeVisible({ timeout: 15000 });
    await dbRow.dblclick();

    // Open Tracks panel, select English subtitle track on Dropbox and verify Dropbox Subtitle Line is fetched.
    await page.locator("#video-track-panel summary").click();
    const subSelect = page.locator("#video-subtitle-track");
    await expect(subSelect).toBeEnabled({ timeout: 15000 });
    await expect.poll(async () => subSelect.locator("option").count(), { timeout: 15000 }).toBeGreaterThan(1);
    const subVal = await subSelect.locator("option").nth(1).getAttribute("value");
    await subSelect.selectOption(subVal);
    await expect.poll(() => subRequests.some((r) => r.body.includes("Dropbox Subtitle Line")), { timeout: 15000 }).toBe(true);

    // Switch backend to Google Drive and play Videos/shared.mkv -> MUST fetch GDrive's subtitle (NOT reuse Dropbox's cached VTT)!
    const countBeforeSwitch = subRequests.length;
    await page.locator("#browse-backend-select").selectOption("gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "gdrive");
    const plRow = page.locator("#video-playlist-list .music-playlist-row", { hasText: "shared.mkv" }).first();
    await plRow.dblclick();

    await expect.poll(() => subRequests.slice(countBeforeSwitch).some((r) => r.body.includes("GDrive Subtitle Line")), { timeout: 15000 }).toBe(true);
  });
});

test("Bug 13D: compatibility session HTTP 409 stops recovery immediately instead of looping infinitely", async ({ page }) => {
  await withFixtureServer("13d", {
    backends_config: dualCloudConfig(false),
    remotes: {
      "dropbox:": { entries: [{ path: "Videos/clip.mkv", type: "file", base64: mkvDbBase64 }] },
      "gdrive:": { entries: [] },
    },
  }, async () => {
    let sessionAttempts = 0;
    await page.route("**/video/endpoints/session", async (route) => {
      sessionAttempts += 1;
      await route.fulfill({
        status: 409,
        contentType: "application/json",
        body: JSON.stringify({ error: "Pinned source version no longer matches current file." }),
      });
    });

    await page.goto(baseURL + "/?path=Videos&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(page.locator("#video-player-pane")).toBeVisible();
    await page.locator("#video-library-load").click();
    const row = page.locator("#video-library-tree .music-tree-row", { hasText: "clip.mkv" }).first();
    await expect(row).toBeVisible({ timeout: 15000 });
    await row.dblclick();

    await expect.poll(() => sessionAttempts, { timeout: 10000 }).toBeGreaterThanOrEqual(1);
    // Wait 3.5s -> HTTP 409 is non-retryable, so recovery must NOT fire a 2nd session request!
    await page.waitForTimeout(3500);
    expect(sessionAttempts).toBe(1);
  });
});

test("Bug 14C (Video): switching backend at the same folder resets Video library and keeps Load button enabled", async ({ page }) => {
  await withFixtureServer("14c-vid", {
    backends_config: dualCloudConfig(false),
    remotes: {
      "dropbox:": { entries: [{ path: "db_clip.mkv", type: "file", base64: mkvDbBase64 }] },
      "gdrive:": { entries: [{ path: "gd_clip.mkv", type: "file", base64: mkvGdBase64 }] },
    },
  }, async () => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(page.locator("#video-player-pane")).toBeVisible();
    await page.locator("#video-library-load").click();
    await expect(page.locator("#video-library-tree")).toContainText("db_clip.mkv", { timeout: 15000 });

    await page.locator("#browse-backend-select").selectOption("gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "gdrive");
    await expect(page.locator("#video-library-tree")).not.toContainText("db_clip.mkv", { timeout: 5000 });
    await expect(page.locator("#video-library-load")).toBeEnabled();
    await page.locator("#video-library-load").click();
    await expect(page.locator("#video-library-tree")).toContainText("gd_clip.mkv", { timeout: 15000 });
  });
});
