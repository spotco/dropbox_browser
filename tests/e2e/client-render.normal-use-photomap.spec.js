const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8073 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ timeout: 90000 });

const { startServer, stopServer } = require("./support/server");

const repoRoot = path.resolve(__dirname, "..", "..");
const PHOTO_MAP_FIXTURE = JSON.parse(
  fs.readFileSync(path.join(repoRoot, "tests", "e2e", "fixtures", "photo-map-preview.json"), "utf8"),
);
const GPS_JPEG_BASE64 = PHOTO_MAP_FIXTURE.entries.find((e) => e.path.endsWith("group-newer.jpg")).base64;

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

function generateMp4Base64(tempDir, name) {
  const ffmpegExe = resolveFfmpegExecutable();
  if (!ffmpegExe) throw new Error("ffmpeg executable not found for E2E video fixture");
  const outPath = path.join(tempDir, name);
  execFileSync(
    ffmpegExe,
    [
      "-y",
      "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=10:d=2",
      "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2",
      "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
      "-c:a", "aac", "-b:a", "64k",
      "-movflags", "+faststart",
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

async function withFixtureServer(tag, fixtureObj, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `dbb-255-pm-${tag}-`));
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

test("Bug 4A: Photo Map modal on Google Drive preserves backend=gdrive for image fetch and pushed URL", async ({ page }) => {
  await withFixtureServer("4a", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": { entries: [{ path: "Trips/other.txt", type: "file", content: "x" }] },
      "gdrive:": { entries: [{ path: "Trips/gd_photo.jpg", type: "file", base64: GPS_JPEG_BASE64 }] },
    },
  }, async () => {
    const fileResponses = [];
    page.on("response", (resp) => {
      const u = new URL(resp.url());
      if (u.pathname === "/file" && (u.searchParams.get("path") || "").includes("gd_photo.jpg")) {
        fileResponses.push({ status: resp.status(), backend: u.searchParams.get("backend"), source: u.searchParams.get("source") });
      }
    });

    await page.goto(baseURL + "/?backend=gdrive&path=Trips&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("photo-map");
    const isFullWin = await page.locator("body").evaluate((b) => b.classList.contains("bottom-panel-full-window-mode"));
    if (!isFullWin) {
      await page.locator("#bottom-pane-full-window-toggle").click();
      await expect(page.locator("body")).toHaveClass(/bottom-panel-full-window-mode/);
    }
    await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false", { timeout: 15000 });
    const marker = page.locator("#photo-map-pane .leaflet-marker-icon").first();
    await expect(marker).toBeVisible({ timeout: 10000 });
    await marker.click();
    const previewLink = page.locator("#photo-map-pane .leaflet-popup a.photo-map-preview-link").first();
    await expect(previewLink).toBeVisible({ timeout: 10000 });
    await previewLink.click();

    // Modal must open, load the GDrive photo with HTTP 200 (not 404 from Dropbox), and push URL with backend=gdrive!
    const modal = page.locator("#photo-map-preview-overlay");
    await expect(modal).toBeVisible({ timeout: 10000 });
    await expect(page).toHaveURL(/backend=gdrive/);
    const img = modal.locator("#photo-map-preview-poster");
    await expect(img).toBeVisible({ timeout: 10000 });
    await expect.poll(async () => img.evaluate((el) => el.complete && el.naturalWidth > 0), { timeout: 10000 }).toBe(true);
    expect(fileResponses.some((r) => r.status === 404)).toBe(false);
  });
});

test("Bug 4B: local-fallback video /preview loads poster without conflicting source=local + backend=gdrive HTTP 400", async ({ page }) => {
  const mp4Dir = fs.mkdtempSync(path.join(os.tmpdir(), "dbb-255-mp4-4b-"));
  try {
    const mp4Base64 = generateMp4Base64(mp4Dir, "local-clip.mp4");
    await withFixtureServer("4b", {
      backends_config: dualCloudConfig(true),
      remotes: {
        "dropbox:": { entries: [{ path: "other.txt", type: "file", content: "x" }] },
        "gdrive:": { entries: [{ path: "other.txt", type: "file", content: "x" }] },
      },
      local_files: [
        { path: "local-only.mp4", base64: mp4Base64 },
      ],
    }, async () => {
      const thumbStatuses = [];
      page.on("response", (resp) => {
        const u = new URL(resp.url());
        if (u.pathname === "/video/endpoints/thumbnail") {
          thumbStatuses.push({ status: resp.status(), url: resp.url() });
        }
      });

      await page.goto(baseURL + "/preview?backend=gdrive&path=local-only.mp4&pinned_backend=local&path_schema=2");
      await expect(page.locator("#photo-map-preview-poster")).toBeVisible({ timeout: 10000 });
      await expect.poll(() => thumbStatuses.length, { timeout: 10000 }).toBeGreaterThan(0);
      expect(thumbStatuses.every((t) => t.status === 200)).toBe(true);
    });
  } finally {
    fs.rmSync(mp4Dir, { recursive: true, force: true });
  }
});

test("Bug 4C: /preview video session POST includes path_schema=2 so percent-named videos play instead of HTTP 400", async ({ page }) => {
  const mp4Dir = fs.mkdtempSync(path.join(os.tmpdir(), "dbb-255-mp4-4c-"));
  try {
    const mp4Base64 = generateMp4Base64(mp4Dir, "percent-clip.mp4");
    await withFixtureServer("4c", {
      remotes: {
        "dropbox:": {
          entries: [{ path: "100% real.mp4", type: "file", base64: mp4Base64 }],
        },
      },
    }, async () => {
      const sessionResponses = [];
      page.on("response", (resp) => {
        if (new URL(resp.url()).pathname === "/video/endpoints/session") {
          sessionResponses.push(resp.status());
        }
      });

      // Canonical path for "100% real.mp4" is "100%25 real.mp4" (encoded in query string as 100%2525%20real.mp4).
      await page.goto(baseURL + "/preview?path=100%2525%20real.mp4&source=remote&path_schema=2");
      const playBtn = page.locator("#photo-map-preview-play");
      await expect(playBtn).toBeVisible({ timeout: 10000 });
      await playBtn.click();

      await expect.poll(() => sessionResponses.length, { timeout: 15000 }).toBeGreaterThan(0);
      expect(sessionResponses).not.toContain(400);
      expect(sessionResponses).toContain(200);
    });
  } finally {
    fs.rmSync(mp4Dir, { recursive: true, force: true });
  }
});

test("Bug 15A: transient read error on GDrive does not overwrite good GPS in shared by_content cache", async ({ page }) => {
  await withFixtureServer("15a", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [{ path: "Photos/shared.jpg", type: "file", base64: GPS_JPEG_BASE64 }],
      },
      "gdrive:": {
        entries: [{ path: "Photos/shared.jpg", type: "file", base64: GPS_JPEG_BASE64 }],
      },
    },
    local_files: [
      { path: "Photos/shared.jpg", base64: GPS_JPEG_BASE64 },
    ],
  }, async ({ tempRoot }) => {
    // 1. Open Photo Map on GDrive first (which has sha256 content_id) -> writes valid GPS into shared by_content/.
    await page.goto(baseURL + "/?backend=gdrive&path=Photos&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("photo-map");
    await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false", { timeout: 15000 });
    await expect(page.locator("#photo-map-pane .leaflet-marker-icon")).toHaveCount(1, { timeout: 10000 });

    // Clear per-folder cache for gdrive so it re-scans, and inject a transient 502 on /file for gdrive.
    const pmCacheDir = path.join(tempRoot, "Cache", "PhotoMap");
    for (const f of fs.readdirSync(pmCacheDir)) {
      const full = path.join(pmCacheDir, f);
      if (fs.statSync(full).isFile() && f.endsWith(".json")) fs.unlinkSync(full);
    }

    // Intercept GET /photo-map/endpoints/cache?backend=gdrive to simulate a fresh scan that hits transient 502 on /file.
    await page.route("**/file?*", async (route) => {
      const u = new URL(route.request().url());
      if (u.searchParams.get("backend") === "gdrive") {
        await route.fulfill({ status: 502, body: "transient upstream error" });
        return;
      }
      await route.continue();
    });
    await page.route("**/photo-map/endpoints/cache?*", async (route) => {
      if (route.request().method() === "GET" && new URL(route.request().url()).searchParams.get("backend") === "gdrive") {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ entries: [] }) });
        return;
      }
      await route.continue();
    });

    await page.goto(baseURL + "/?backend=gdrive&path=Photos&path_schema=2");
    await page.locator("#bottom-pane-mode").selectOption("photo-map");
    await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false", { timeout: 15000 });
    await page.waitForTimeout(600);

    // Unroute faults, then open Local Photo Map -> shared by_content/ cache MUST STILL have valid GPS (1 marker, 0 local /file reads)!
    await page.unroute("**/file?*");
    await page.unroute("**/photo-map/endpoints/cache?*");

    let localFileReads = 0;
    page.on("request", (req) => {
      const u = new URL(req.url());
      if (u.pathname === "/file" && u.searchParams.get("backend") === "local" && (u.searchParams.get("path") || "").includes("shared.jpg")) {
        localFileReads += 1;
      }
    });

    await page.goto(baseURL + "/?backend=local&path=Photos&path_schema=2");
    await page.locator("#bottom-pane-mode").selectOption("photo-map");
    await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false", { timeout: 15000 });
    await expect(page.locator("#photo-map-pane .leaflet-marker-icon")).toHaveCount(1, { timeout: 10000 });
    expect(localFileReads).toBe(0);
  });
});

test("Bug 15B: one ambiguous sibling in a local folder does not abort shared content_id GPS lookup for valid photos", async ({ page }) => {
  await withFixtureServer("15b", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [
          { path: "Photos/shared.jpg", type: "file", base64: GPS_JPEG_BASE64 },
        ],
      },
      "gdrive:": {
        entries: [
          { path: "Photos/shared.jpg", type: "file", base64: GPS_JPEG_BASE64 },
          { path: "Photos/Foo.txt", type: "file", content: "upper-foo" },
          { path: "Photos/FOO.txt", type: "file", content: "allcaps-foo" },
        ],
      },
    },
    local_files: [
      { path: "Photos/shared.jpg", base64: GPS_JPEG_BASE64 },
      { path: "Photos/foo.txt", content: "local-foo" },
    ],
  }, async () => {
    // 1. Prime shared by_content/ GPS cache via GDrive.
    await page.goto(baseURL + "/?backend=gdrive&path=Photos&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("photo-map");
    await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false", { timeout: 15000 });
    await expect(page.locator("#photo-map-pane .leaflet-marker-icon")).toHaveCount(1, { timeout: 10000 });

    // 2. Switch to Local -> despite ambiguous a:b.txt vs (a_b.txt, a\uf03ab.txt), shared.jpg MUST still hit by_content/ cache with 0 local /file reads!
    let localFileReads = 0;
    page.on("request", (req) => {
      const u = new URL(req.url());
      if (u.pathname === "/file" && u.searchParams.get("backend") === "local" && (u.searchParams.get("path") || "").includes("shared.jpg")) {
        localFileReads += 1;
      }
    });

    await page.locator("#browse-backend-select").selectOption("local");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "local");
    await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false", { timeout: 15000 });
    await expect(page.locator("#photo-map-pane .leaflet-marker-icon")).toHaveCount(1, { timeout: 10000 });
    expect(localFileReads).toBe(0);
  });
});
