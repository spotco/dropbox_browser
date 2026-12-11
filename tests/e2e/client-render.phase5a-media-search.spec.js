const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8052 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ timeout: 90000 });

const { startServer, stopServer } = require("./support/server");

const repoRoot = path.resolve(__dirname, "..", "..");
const screenshotDir = process.env.PHASE5A_SCREENSHOT_DIR || "";
async function maybeScreenshot(page, name) {
  if (!screenshotDir) return;
  fs.mkdirSync(screenshotDir, { recursive: true });
  await page.screenshot({ path: path.join(screenshotDir, name), fullPage: false });
}

function resolveFfmpegExecutable() {
  const candidates = process.platform === "win32"
    ? [path.join(repoRoot, ".tools", "windows-x64", "ffmpeg.exe"), "ffmpeg.exe", "ffmpeg"]
    : [path.join(repoRoot, ".tools", "darwin-x64", "ffmpeg"), path.join(repoRoot, ".tools", "darwin-arm64", "ffmpeg"), path.join(repoRoot, ".tools", "linux-x64", "ffmpeg"), "ffmpeg"];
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
  buf.writeUInt16LE(1, 20); // PCM
  buf.writeUInt16LE(1, 22); // mono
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

function generateMp4Base64(ffmpegExe, tempDir, name, durationSeconds, color) {
  const outPath = path.join(tempDir, name);
  execFileSync(
    ffmpegExe,
    [
      "-y",
      "-f", "lavfi", "-i", `color=c=${color}:s=160x90:r=10:d=${durationSeconds}`,
      "-f", "lavfi", "-i", `sine=frequency=440:sample_rate=44100:duration=${durationSeconds}`,
      "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
      "-c:a", "aac", "-b:a", "64k",
      "-movflags", "+faststart",
      outPath,
    ],
    { stdio: "ignore", timeout: 30000 },
  );
  return fs.readFileSync(outPath).toString("base64");
}

function buildPhase5AFixture(tempDir) {
  const ffmpegExe = resolveFfmpegExecutable();
  const baseFixture = JSON.parse(
    fs.readFileSync(path.join(repoRoot, "tests", "e2e", "fixtures", "phase3-multibackend.json"), "utf8"),
  );

  // Distinct playable WAV audio fixtures per backend (distinct durations & frequencies)
  const dbSong1 = generateWavBase64(3.0, 440);
  const dbSong2 = generateWavBase64(2.0, 520);
  const gdSong1 = generateWavBase64(4.5, 660);
  const gdSong2 = generateWavBase64(5.0, 740);
  const localSong1 = generateWavBase64(1.5, 330);
  const localOnlySong = generateWavBase64(2.5, 580);

  // Tiny real JPEG with valid EXIF GPS coordinates shared across Local, Dropbox, and GDrive.
  const photoMapPreviewFixture = JSON.parse(
    fs.readFileSync(path.join(repoRoot, "tests", "e2e", "fixtures", "photo-map-preview.json"), "utf8"),
  );
  const sharedGpsPhotoBase64 = photoMapPreviewFixture.entries.find(
    (entry) => entry.path.endsWith("group-newer.jpg"),
  ).base64;

  baseFixture.local_files.push(
    { path: "Music/song1.wav", base64: localSong1 },
    { path: "Music/only-local.wav", base64: localOnlySong },
    { path: "Photos/gps-shared.jpg", base64: sharedGpsPhotoBase64 },
  );

  if (!baseFixture.remotes["dropbox:"].entries.some((e) => e.path === "Music")) {
    baseFixture.remotes["dropbox:"].entries.push({ path: "Music", type: "dir" });
  }
  baseFixture.remotes["dropbox:"].entries.push(
    { path: "Music/song1.wav", type: "file", base64: dbSong1 },
    { path: "Music/song2.wav", type: "file", base64: dbSong2 },
    { path: "Photos", type: "dir" },
    { path: "Photos/gps-shared.jpg", type: "file", base64: sharedGpsPhotoBase64 },
  );

  baseFixture.remotes["gdrive:"].delay_ms = 100;
  baseFixture.remotes["gdrive:"].entries.push(
    { path: "Music", type: "dir" },
    { path: "Music/song1.wav", type: "file", base64: gdSong1 },
    { path: "Music/song2.wav", type: "file", base64: gdSong2 },
    { path: "Photos", type: "dir" },
    { path: "Photos/gps-shared.jpg", type: "file", base64: sharedGpsPhotoBase64 },
  );

  let hasVideoFixtures = false;
  if (ffmpegExe) {
    const dbClip1 = generateMp4Base64(ffmpegExe, tempDir, "db-clip1.mp4", 3, "red");
    const dbClip2 = generateMp4Base64(ffmpegExe, tempDir, "db-clip2.mp4", 2, "blue");
    const gdClip1 = generateMp4Base64(ffmpegExe, tempDir, "gd-clip1.mp4", 5, "green");
    const gdClip2 = generateMp4Base64(ffmpegExe, tempDir, "gd-clip2.mp4", 4, "yellow");
    const localClip = generateMp4Base64(ffmpegExe, tempDir, "local-clip.mp4", 2, "white");

    baseFixture.local_files.push(
      { path: "Videos/local-clip.mp4", base64: localClip },
    );
    baseFixture.remotes["dropbox:"].entries.push(
      { path: "Videos", type: "dir" },
      { path: "Videos/clip1.mp4", type: "file", base64: dbClip1 },
      { path: "Videos/clip2.mp4", type: "file", base64: dbClip2 },
    );
    baseFixture.remotes["gdrive:"].entries.push(
      { path: "Videos", type: "dir" },
      { path: "Videos/clip1.mp4", type: "file", base64: gdClip1 },
      { path: "Videos/clip2.mp4", type: "file", base64: gdClip2 },
    );
    hasVideoFixtures = true;
  }

  const fixturePath = path.join(tempDir, "phase5a-media-fixture.json");
  fs.writeFileSync(fixturePath, JSON.stringify(baseFixture), "utf8");
  return { fixturePath, hasVideoFixtures };
}

test.describe("Phase 5A backend-aware search, media discovery, and real audio/video playback pinning", () => {
  let server = null;
  let tempDir = null;
  let hasVideoFixtures = false;

  test.beforeAll(async () => {
    tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "phase5a-e2e-"));
    const built = buildPhase5AFixture(tempDir);
    hasVideoFixtures = built.hasVideoFixtures;
    server = await startServer({ fixturePath: built.fixturePath });
  });

  test.afterAll(async () => {
    await stopServer(server);
    server = null;
    if (tempDir) {
      fs.rmSync(tempDir, { recursive: true, force: true });
      tempDir = null;
    }
  });

  test("file search and Photo Map work across Local, Dropbox, and GDrive with zero inactive-cloud reads", async ({ page }) => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator("#browse-backend-select")).toHaveValue("dropbox");

    // Switch to Local backend: all 4 Phase 5A bottom panes remain enabled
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

    // Verify Photo Map parses real GPS EXIF on GDrive, loads thumbnails from GDrive (zero Dropbox reads!),
    // writes shared Phase 6 content-ID cache, and switching to Local reuses the cached GPS location with
    // ZERO extra /file EXIF reads!
    const photoFileRequests = [];
    const photoThumbRequests = [];
    page.on("request", (req) => {
      const u = new URL(req.url());
      if (u.pathname === "/file" && (u.searchParams.get("path") || "").includes("gps-shared.jpg")) {
        photoFileRequests.push({ backend: u.searchParams.get("backend"), method: req.method() });
      } else if (u.pathname === "/thumbnail" && (u.searchParams.get("path") || "").includes("gps-shared.jpg")) {
        photoThumbRequests.push({
          backend: u.searchParams.get("backend"),
          source: u.searchParams.get("source"),
        });
      }
    });

    await page.goto(baseURL + "/?path=Photos&backend=gdrive&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "gdrive");
    await page.locator("#bottom-pane-mode").selectOption("photo-map");
    await expect(page.locator("#photo-map-pane")).toBeVisible();
    await expect.poll(() => page.evaluate(() => Boolean(
      window.DropboxBrowserPhotoMap && window.DropboxBrowserPhotoMap.getMap()
    )), { timeout: 15000 }).toBe(true);
    await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false", { timeout: 15000 });
    await expect(page.locator("#photo-map-pane .leaflet-marker-icon")).toHaveCount(1, { timeout: 10000 });
    expect(photoFileRequests.some((r) => r.backend === "gdrive")).toBe(true);
    expect(photoFileRequests.some((r) => r.backend === "dropbox")).toBe(false);
    expect(photoThumbRequests.some((r) => r.backend === "dropbox" || r.source === "remote")).toBe(false);

    // Switch active backend to Local -> Photo Map reloads from shared Phase 6 content-ID cache with 0 Local /file reads!
    const reqCountBeforeLocalMap = photoFileRequests.length;
    await page.locator("#browse-backend-select").selectOption("local");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "local");
    await expect(page.locator("#photo-map-pane")).toBeVisible();
    await expect(page.locator("#photo-map-status")).toHaveAttribute("aria-busy", "false", { timeout: 15000 });
    await expect(page.locator("#photo-map-pane .leaflet-marker-icon")).toHaveCount(1, { timeout: 10000 });
    const localPhotoReads = photoFileRequests.slice(reqCountBeforeLocalMap).filter((r) => r.backend === "local");
    expect(localPhotoReads).toHaveLength(0);
  });

  test("real audio playback preserves Dropbox pin across mid-play GDrive switch, uses GDrive for next track, supports Local fallback, bounded skip, and explicit 409 drift", async ({ page }) => {
    const fileRequests = [];
    page.on("request", (req) => {
      const u = new URL(req.url());
      if (u.pathname === "/file") {
        fileRequests.push({
          method: req.method(),
          path: u.searchParams.get("path"),
          backend: u.searchParams.get("backend"),
          pinnedBackend: u.searchParams.get("pinned_backend"),
          pinnedVersion: u.searchParams.get("pinned_version"),
          strict: u.searchParams.get("strict"),
        });
      }
    });

    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("music-player");
    await expect(page.locator("#music-player-pane")).toBeVisible();

    // Load Dropbox music library, expand Music folder, and queue song1.wav + song2.wav
    await page.locator("#music-library-load").click();
    const musicFolder = page.locator("#music-library-tree .music-tree-folder", { hasText: "Music" }).first();
    await expect(musicFolder).toBeVisible({ timeout: 15000 });
    await musicFolder.locator("button").first().click();
    const song1Row = page.locator("#music-library-tree .music-tree-row", { hasText: "song1.wav" }).first();
    const song2Row = page.locator("#music-library-tree .music-tree-row", { hasText: "song2.wav" }).first();
    await expect(song1Row).toBeVisible({ timeout: 15000 });
    await expect(song2Row).toBeVisible({ timeout: 15000 });

    // Start playing song1.wav on Dropbox
    await song1Row.dblclick();
    await song2Row.click();
    await song2Row.click({ button: "right" });
    await page.locator('#music-library-context-menu [data-action="add-selected"]').click();

    // Verify <audio> actually plays Dropbox's 3.0s WAV with pinned_backend=dropbox
    await expect.poll(async () => page.evaluate(() => {
      const a = document.getElementById("music-audio");
      return a ? { src: a.src, duration: a.duration, currentTime: a.currentTime, paused: a.paused } : null;
    }), { timeout: 15000 }).toMatchObject({ paused: false });

    await expect.poll(async () => page.evaluate(() => {
      const a = document.getElementById("music-audio");
      return a ? a.currentTime : 0;
    }), { timeout: 10000 }).toBeGreaterThan(0.15);

    const dropboxAudioState = await page.evaluate(() => {
      const a = document.getElementById("music-audio");
      const u = new URL(a.src);
      return {
        duration: a.duration,
        pinnedBackend: u.searchParams.get("pinned_backend"),
        pinnedVersion: u.searchParams.get("pinned_version"),
        strict: u.searchParams.get("strict"),
      };
    });
    expect(dropboxAudioState.pinnedBackend).toBe("dropbox");
    expect(dropboxAudioState.pinnedVersion).toBeTruthy();
    expect(dropboxAudioState.strict).toBe("1");
    expect(dropboxAudioState.duration).toBeGreaterThan(2.5);
    expect(dropboxAudioState.duration).toBeLessThan(3.6); // Dropbox song1.wav is 3.0s (GDrive is 4.5s)

    // Switch backend selector MID-PLAY to GDrive!
    const reqCountBeforeSwitch = fileRequests.length;
    await page.locator("#browse-backend-select").selectOption("gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "gdrive");

    // Current track MUST stay pinned to Dropbox through seek, pause, and resume!
    await page.evaluate(() => {
      const a = document.getElementById("music-audio");
      a.currentTime = 1.2;
      a.pause();
    });
    await expect.poll(async () => page.evaluate(() => document.getElementById("music-audio").paused)).toBe(true);
    await page.evaluate(() => document.getElementById("music-audio").play());
    await expect.poll(async () => page.evaluate(() => document.getElementById("music-audio").currentTime), { timeout: 10000 }).toBeGreaterThan(1.3);

    const afterSwitchSrc = await page.evaluate(() => {
      const u = new URL(document.getElementById("music-audio").src);
      return {
        pinnedBackend: u.searchParams.get("pinned_backend"),
        pinnedVersion: u.searchParams.get("pinned_version"),
      };
    });
    expect(afterSwitchSrc.pinnedBackend).toBe("dropbox");
    expect(afterSwitchSrc.pinnedVersion).toBe(dropboxAudioState.pinnedVersion);
    // Zero GDrive /file reads for song1.wav while pinned to Dropbox
    const gdriveSong1Reqs = fileRequests.slice(reqCountBeforeSwitch).filter(
      (r) => r.path === "Music/song1.wav" && (r.backend === "gdrive" || r.pinnedBackend === "gdrive"),
    );
    expect(gdriveSong1Reqs).toHaveLength(0);

    // Advance to NEXT track (song2.wav) -> MUST resolve against newly selected GDrive (5.0s WAV, zero Dropbox reads!)
    const reqCountBeforeNext = fileRequests.length;
    await page.locator("#music-next").click();
    await expect.poll(async () => page.evaluate(() => {
      const a = document.getElementById("music-audio");
      if (!a || !a.src) return null;
      const u = new URL(a.src);
      return {
        path: u.searchParams.get("path"),
        pinnedBackend: u.searchParams.get("pinned_backend"),
        duration: a.duration,
        currentTime: a.currentTime,
      };
    }), { timeout: 15000 }).toMatchObject({
      path: "Music/song2.wav",
      pinnedBackend: "gdrive",
    });
    await expect.poll(async () => page.evaluate(() => document.getElementById("music-audio").currentTime), { timeout: 10000 }).toBeGreaterThan(0.1);
    const gdriveSong2Duration = await page.evaluate(() => document.getElementById("music-audio").duration);
    expect(gdriveSong2Duration).toBeGreaterThan(4.5); // GDrive song2.wav is 5.0s (Dropbox is 2.0s)

    const dropboxSong2Reqs = fileRequests.slice(reqCountBeforeNext).filter(
      (r) => r.path === "Music/song2.wav" && (r.backend === "dropbox" || r.pinnedBackend === "dropbox"),
    );
    expect(dropboxSong2Reqs).toHaveLength(0);

    // Local fallback when GDrive is selected: only-local.wav resolves to pinned_backend=local (2.5s WAV)
    await page.locator("#music-library-load").click();
    const gdriveMusicFolder = page.locator("#music-library-tree .music-tree-folder", { hasText: "Music" }).first();
    await expect(gdriveMusicFolder).toBeVisible({ timeout: 15000 });
    await gdriveMusicFolder.locator("button").first().click();
    const localFallbackRow = page.locator("#music-library-tree .music-tree-row", { hasText: "only-local.wav" }).first();
    await expect(localFallbackRow).toBeVisible({ timeout: 15000 });
    await localFallbackRow.dblclick();
    await expect.poll(async () => page.evaluate(() => {
      const a = document.getElementById("music-audio");
      if (!a || !a.src) return null;
      const u = new URL(a.src);
      return {
        path: u.searchParams.get("path"),
        backend: u.searchParams.get("backend"),
        pinnedBackend: u.searchParams.get("pinned_backend"),
        duration: a.duration,
      };
    }), { timeout: 15000 }).toMatchObject({
      path: "Music/only-local.wav",
      backend: "gdrive",
      pinnedBackend: "local",
    });

    // Explicit 409 drift on current pinned song: simulate 409 on pinned HEAD + audio error -> NO silent repin!
    await page.route("**/file?*pinned_version=*", async (route) => {
      if (route.request().method() === "HEAD") {
        await route.fulfill({ status: 409, body: "Pinned source version no longer matches." });
        return;
      }
      await route.continue();
    });
    const pinnedSrcBeforeDrift = await page.evaluate(() => document.getElementById("music-audio").src);
    await page.evaluate(() => {
      document.getElementById("music-audio").dispatchEvent(new Event("error"));
    });
    await expect(page.locator("#music-player-pane")).toHaveAttribute("data-playback-status", /changed on local \(HTTP 409\)/i, { timeout: 10000 });
    await page.unroute("**/file?*pinned_version=*");
    expect(pinnedSrcBeforeDrift).toContain("pinned_backend=local");
  });

  test("real video playback preserves Dropbox pin across mid-play GDrive switch, uses GDrive for next video, and discards stale async probe races", async ({ page }) => {
    test.skip(!hasVideoFixtures, "ffmpeg not available to generate playable video fixtures");

    const videoApiRequests = [];
    page.on("request", (req) => {
      const u = new URL(req.url());
      if (u.pathname === "/video/endpoints/probe" || u.pathname === "/video/endpoints/session") {
        videoApiRequests.push({
          method: req.method(),
          pathname: u.pathname,
          query: u.search,
          postData: req.postData() || "",
        });
      }
    });

    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("video-player");
    await expect(page.locator("#video-player-pane")).toBeVisible();

    // Load Dropbox video library, expand Videos folder, and play clip1.mp4 (3s) + queue clip2.mp4
    await page.locator("#video-library-load").click();
    const videosFolder = page.locator("#video-library-tree .music-tree-folder", { hasText: "Videos" }).first();
    await expect(videosFolder).toBeVisible({ timeout: 15000 });
    await videosFolder.locator("button").first().click();
    const clip1Row = page.locator("#video-library-tree .music-tree-row", { hasText: "clip1.mp4" }).first();
    const clip2Row = page.locator("#video-library-tree .music-tree-row", { hasText: "clip2.mp4" }).first();
    await expect(clip1Row).toBeVisible({ timeout: 15000 });
    await expect(clip2Row).toBeVisible({ timeout: 15000 });

    await clip1Row.dblclick();
    await clip2Row.click();
    await clip2Row.click({ button: "right" });
    await page.locator('#video-library-context-menu [data-action="add-selected"]').click();

    // Verify HLS session created with Dropbox pin and <video> actually plays (currentTime > 0)
    await expect.poll(() => videoApiRequests.some(
      (r) => r.pathname === "/video/endpoints/session"
        && r.postData.includes("path=Videos%2Fclip1.mp4")
        && r.postData.includes("pinned_backend=dropbox"),
    ), { timeout: 30000 }).toBe(true);

    await expect.poll(async () => page.evaluate(() => {
      const v = document.getElementById("video-player-media");
      return v ? v.currentTime : 0;
    }), { timeout: 25000 }).toBeGreaterThan(0.1);

    // Switch backend selector MID-PLAY to GDrive!
    const reqCountBeforeSwitch = videoApiRequests.length;
    await page.locator("#browse-backend-select").selectOption("gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "gdrive");

    // Video continues playing on original Dropbox pin; pause & resume do not repin to GDrive
    await page.evaluate(() => {
      const v = document.getElementById("video-player-media");
      v.pause();
    });
    await expect.poll(async () => page.evaluate(() => document.getElementById("video-player-media").paused)).toBe(true);
    await page.evaluate(() => document.getElementById("video-player-media").play());
    await expect.poll(async () => page.evaluate(() => document.getElementById("video-player-media").paused)).toBe(false);

    const gdriveClip1AfterSwitch = videoApiRequests.slice(reqCountBeforeSwitch).filter(
      (r) => (r.query + r.postData).includes("clip1.mp4") && (r.query + r.postData).includes("gdrive"),
    );
    expect(gdriveClip1AfterSwitch).toHaveLength(0);

    // Advance to NEXT video (clip2.mp4) -> MUST probe & create HLS session on newly selected GDrive (zero Dropbox reads!)
    const reqCountBeforeNext = videoApiRequests.length;
    await page.locator("#video-next").click();
    await expect.poll(() => videoApiRequests.slice(reqCountBeforeNext).some(
      (r) => r.pathname === "/video/endpoints/session"
        && r.postData.includes("path=Videos%2Fclip2.mp4")
        && r.postData.includes("pinned_backend=gdrive"),
    ), { timeout: 30000 }).toBe(true);

    const dropboxClip2Reqs = videoApiRequests.slice(reqCountBeforeNext).filter(
      (r) => (r.query + r.postData).includes("clip2.mp4") && (r.query + r.postData).includes("dropbox"),
    );
    expect(dropboxClip2Reqs).toHaveLength(0);

    // Verify GDrive video poster thumbnail endpoint generates and caches a real JPEG cleanly.
    const posterResp = await page.request.get(
      `${baseURL}/video/endpoints/thumbnail?backend=gdrive&path=${encodeURIComponent("Videos/clip1.mp4")}&path_schema=2`,
    );
    expect(posterResp.status()).toBe(200);
    expect(posterResp.headers()["content-type"] || "").toContain("image/jpeg");
    expect((await posterResp.body()).length).toBeGreaterThan(200);

    // Stale async probe race in browser: delay Dropbox HEAD/probe for clip1.mp4, switch to GDrive and play clip1.mp4,
    // then release Dropbox request -> GDrive session pin must win and never be clobbered!
    let releaseSlowDropboxProbe = null;
    const dropboxProbeHeld = new Promise((resolve) => {
      releaseSlowDropboxProbe = resolve;
    });
    await page.route("**/file?*", async (route) => {
      const u = new URL(route.request().url());
      if (route.request().method() === "HEAD" && u.searchParams.get("path") === "Videos/clip1.mp4" && u.searchParams.get("backend") === "dropbox") {
        await dropboxProbeHeld;
      }
      await route.continue();
    });

    await page.locator("#browse-backend-select").selectOption("dropbox");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "dropbox");
    await page.locator("#video-previous").click(); // starts clip1.mp4 on Dropbox (HEAD held)

    // Immediately switch to GDrive and explicitly start clip1.mp4 on GDrive
    await page.locator("#browse-backend-select").selectOption("gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-active-backend", "gdrive");
    const reqCountBeforeRaceGdrive = videoApiRequests.length;
    await page.locator("#video-library-load").click();
    const gdriveVideosFolder = page.locator("#video-library-tree .music-tree-folder", { hasText: "Videos" }).first();
    await expect(gdriveVideosFolder).toBeVisible({ timeout: 15000 });
    if ((await gdriveVideosFolder.getAttribute("aria-expanded")) !== "true") {
      await gdriveVideosFolder.locator("button").first().click();
    }
    const gdriveClip1Row = page.locator("#video-library-tree .music-tree-row", { hasText: "clip1.mp4" }).first();
    await expect(gdriveClip1Row).toBeVisible({ timeout: 15000 });
    await gdriveClip1Row.dblclick();

    await expect.poll(() => videoApiRequests.slice(reqCountBeforeRaceGdrive).some(
      (r) => r.pathname === "/video/endpoints/session"
        && r.postData.includes("path=Videos%2Fclip1.mp4")
        && r.postData.includes("pinned_backend=gdrive"),
    ), { timeout: 30000 }).toBe(true);

    // Now release the stale slow Dropbox HEAD/probe and confirm no Dropbox session is created for clip1.mp4!
    releaseSlowDropboxProbe();
    await page.waitForTimeout(600);
    await page.unroute("**/file?*");
    const staleDropboxSession = videoApiRequests.slice(reqCountBeforeRaceGdrive).filter(
      (r) => r.pathname === "/video/endpoints/session"
        && r.postData.includes("path=Videos%2Fclip1.mp4")
        && r.postData.includes("pinned_backend=dropbox"),
    );
    expect(staleDropboxSession).toHaveLength(0);
  });
});
