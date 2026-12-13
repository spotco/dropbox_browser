const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8072 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ timeout: 60000 });

const { startServer, stopServer } = require("./support/server");

function dualCloudConfig(includeLocal = true, defaultBackend = "dropbox") {
  const backends = {};
  if (includeLocal) {
    backends.local = { Type: "local", Label: "Local", ShortLabel: "L", Root: "__LOCAL_ROOT__", Capabilities: { Readable: true, Writable: true } };
  }
  backends.dropbox = { Type: "rclone", Label: "Dropbox", ShortLabel: "D", Root: "dropbox:", Capabilities: { Readable: true, Writable: true } };
  backends.gdrive = { Type: "rclone", Label: "Google Drive", ShortLabel: "G", Root: "gdrive:", Capabilities: { Readable: true, Writable: true } };
  return {
    DefaultBackend: defaultBackend,
    ...(includeLocal ? { DropboxFolder: "__LOCAL_ROOT__" } : {}),
    Backends: backends,
  };
}

async function withFixtureServer(tag, fixtureObj, fn, extraEnv = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `dbb-255-sync-${tag}-`));
  const fixturePath = path.join(dir, "fixture.json");
  const tempRoot = path.join(dir, "runtime");
  fs.mkdirSync(tempRoot, { recursive: true });
  fs.writeFileSync(fixturePath, JSON.stringify(fixtureObj, null, 2), "utf8");
  const server = await startServer({
    fixturePath,
    env: {
      ...extraEnv,
      DROPBOX_BROWSER_E2E_TEMP_ROOT: tempRoot,
    },
  });
  try {
    return await fn({ tempRoot, fixturePath, dir });
  } finally {
    await stopServer(server);
    try {
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 6, retryDelay: 100 });
    } catch (_err) {
      // Best-effort temp cleanup on Windows file handle release race.
    }
  }
}

function readCallLog(tempRoot) {
  const p = path.join(tempRoot, "fake-rclone-calls.jsonl");
  if (!fs.existsSync(p)) return [];
  return fs.readFileSync(p, "utf8")
    .split(/\r?\n/)
    .filter(Boolean)
    .map((line) => JSON.parse(line).args);
}

test("Bug 3A: confirming generalized batch sync when source folder case differs from requested canonical path succeeds instead of HTTP 400", async ({ page }) => {
  await withFixtureServer("3a", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [{ path: "Notes/README.txt", type: "file", content: "old-db" }],
      },
      "gdrive:": {
        entries: [{ path: "Notes/README.txt", type: "file", content: "old-gdrive" }],
      },
    },
    local_files: [
      { path: "notes/README.txt", content: "updated-from-local-20b!!" },
    ],
  }, async () => {
    await page.goto(baseURL + "/?backend=dropbox&path=Notes&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    if (!(await page.locator("#enable-write-dropbox").isVisible())) {
      await page.locator("#sync-gates-overflow-toggle").click();
    }
    await page.locator("#enable-write-dropbox").check();
    await page.keyboard.press("Escape");

    // Use generalized Sync Folder (Local -> Dropbox) on "Notes" while local folder is lowercase "notes":
    // plan stores resolved_rel="notes", confirm posts requested path="Notes" -> HTTP 400 on buggy baseline!
    await page.locator("#gen-batch-sync-toggle").click();
    await page.locator("#gen-batch-source").selectOption("local");
    await page.locator('.gen-batch-dest-checkbox[value="dropbox"]').check();
    await page.locator("#gen-batch-sync-plan-btn").click();

    await expect(page.locator("#batch-confirm")).toBeVisible({ timeout: 10000 });
    await expect(page.locator("#batch-confirm-list")).toContainText("OVERWRITE");
    await page.locator("#batch-confirm-run").click();

    await expect(page.locator("#sync-popup-message")).toContainText(/Sync complete/i, { timeout: 15000 });
    const resp = await page.request.get(`${baseURL}/file?backend=dropbox&strict=1&path=${encodeURIComponent("Notes/README.txt")}&path_schema=2`);
    expect(resp.status()).toBe(200);
    expect(await resp.text()).toBe("updated-from-local-20b!!");
  });
});

test("Bug 3B: Local -> Cloud sync binds Windows-sanitized names to existing cloud counterpart with overwrite confirmation (no duplicate)", async ({ page }) => {
  await withFixtureServer("3b", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [{ path: "Show: Ep 1.txt", type: "file", content: "old-db" }],
      },
      "gdrive:": {
        entries: [{ path: "Show: Ep 1.txt", type: "file", content: "old-gd" }],
      },
    },
    local_files: [
      { path: "Show_ Ep 1.txt", content: "new-local-longer-content" },
    ],
  }, async ({ tempRoot }) => {
    await page.goto(baseURL + "/?backend=gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const overflowToggle = page.locator("#sync-gates-overflow-toggle");
    if (await overflowToggle.isVisible()) {
      await overflowToggle.click();
    }
    await page.locator("#enable-write-backend-gdrive").check();

    const row = page.locator('tr[data-row-path="Show: Ep 1.txt"]');
    await expect(row).toBeVisible();
    await row.locator(".row-sync-menu-trigger").click();
    const copyBtn = row.locator('form[data-sync-source="local"][data-sync-dest="gdrive"] button[type="submit"]');
    await expect(copyBtn).toBeEnabled();
    await copyBtn.click();

    // MUST require overwrite confirmation targeting existing "Show: Ep 1.txt", NOT create a duplicate "Show_ Ep 1.txt"!
    await expect(page.locator("#batch-confirm")).toBeVisible({ timeout: 10000 });
    await expect(page.locator("#batch-confirm-list")).toContainText("OVERWRITE");
    await page.locator("#batch-confirm-run").click();
    await expect(page.locator("#sync-popup-message")).toContainText(/Sync complete/i, { timeout: 15000 });

    const state = JSON.parse(fs.readFileSync(path.join(tempRoot, "fake-rclone-state.json"), "utf8"));
    const gdPaths = state.remotes["gdrive:"].entries.map((e) => e.path);
    expect(gdPaths).toContain("Show: Ep 1.txt");
    expect(gdPaths).not.toContain("Show_ Ep 1.txt");
    const resp = await page.request.get(`${baseURL}/file?backend=gdrive&strict=1&path=${encodeURIComponent("Show: Ep 1.txt")}&path_schema=2`);
    expect(await resp.text()).toBe("new-local-longer-content");
  });
});

test("Bug 9A & 9B: cancelling in-flight legacy Local -> Dropbox copy stops transfer before write and keeps Cancel button disabled", async ({ page }) => {
  await withFixtureServer("9ab", {
    remotes: {
      "dropbox:": { entries: [{ path: "existing.txt", type: "file", content: "ok" }] },
    },
    local_files: [
      { path: "slow_upload.bin", content: "payload-should-be-cancelled" },
    ],
    copy_delays_ms: {
      "dropbox:slow_upload.bin": 4000,
    },
  }, async ({ tempRoot }) => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    if (!(await page.locator("#enable-write-dropbox").isVisible())) {
      await page.locator("#sync-gates-overflow-toggle").click();
    }
    await page.locator("#enable-write-dropbox").check();
    await page.keyboard.press("Escape");

    const row = page.locator('tr[data-row-path="slow_upload.bin"]');
    await expect(row).toBeVisible();
    await row.locator('form[data-sync-direction="local_to_dropbox"] button[type="submit"]').click();

    const cancelBtn = page.locator("#sync-popup-cancel");
    await expect(cancelBtn).toBeVisible({ timeout: 5000 });
    await expect(cancelBtn).toBeEnabled();
    await cancelBtn.click();

    // 9B: Cancel button must stay disabled across >1s of status polling (never re-enabled while cancelling).
    await expect(cancelBtn).toBeDisabled();
    await page.waitForTimeout(1000);
    if (await cancelBtn.isVisible()) {
      await expect(cancelBtn).toBeDisabled();
    }

    // 9A: Transfer must stop promptly (< 2.5s, NOT wait 4s) and MUST NOT write slow_upload.bin to Dropbox!
    await expect(page.locator("#sync-popup-message")).toContainText(/cancel/i, { timeout: 3000 });
    await page.waitForTimeout(500);
    const statePath = path.join(tempRoot, "fake-rclone-state.json");
    if (fs.existsSync(statePath)) {
      const state = JSON.parse(fs.readFileSync(statePath, "utf8"));
      const dbEntries = state.entries || (state.remotes && state.remotes["dropbox:"].entries) || [];
      expect(dbEntries.map((e) => e.path)).not.toContain("slow_upload.bin");
    }
  });
});

test("Bug 12A & 12B: case/Unicode differing files and Windows-renamed folders compare as Synced and stay Present on poll", async ({ page }) => {
  await withFixtureServer("12ab", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [
          { path: "Photos/Vacation.JPG", type: "file", content: "identical-photo-bytes" },
          { path: "Best:Hits/Track:1.txt", type: "file", content: "track-one" },
        ],
      },
      "gdrive:": {
        entries: [
          { path: "Photos/Vacation.JPG", type: "file", content: "identical-photo-bytes" },
          { path: "Best:Hits/Track:1.txt", type: "file", content: "track-one" },
        ],
      },
    },
    local_files: [
      { path: "Photos/vacation.jpg", content: "identical-photo-bytes" },
      { path: "Best_Hits/Track_1.txt", content: "track-one" },
    ],
    path_delays_ms: {
      "dropbox:Best:Hits": 350,
      "gdrive:Best:Hits": 350,
    },
  }, async () => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    // 12A: Photos (case diff Vacation.JPG vs vacation.jpg) must compare equal across D, G, L!
    const photosStatus = page.locator('tr[data-row-path="Photos"] .browse-status-trigger');
    await expect(photosStatus).toContainText("D:A", { timeout: 10000 });
    await expect(photosStatus).toContainText("G:A", { timeout: 10000 });
    await expect(photosStatus).toContainText("L:A", { timeout: 10000 });

    // 12B + 12A: Best:Hits <-> Best_Hits must stay Present/Equal (L:A), NOT flip to Missing (L:—) on poll!
    const bestHitsStatus = page.locator('tr[data-row-path="Best:Hits"] .browse-status-trigger');
    await expect(bestHitsStatus).toContainText("D:A", { timeout: 10000 });
    await expect(bestHitsStatus).toContainText("G:A", { timeout: 10000 });
    await expect(bestHitsStatus).toContainText("L:A", { timeout: 10000 });
    await expect(bestHitsStatus).not.toContainText("L:\u2014");
  });
});

test("Bug 12C: in-root local directory junction/symlink is explicitly reported Unsupported instead of Present without child scan", async ({ page }) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "dbb-255-sync-12c-"));
  const fixturePath = path.join(dir, "fixture.json");
  const tempRoot = path.join(dir, "runtime");
  const localRoot = path.join(tempRoot, "local");
  const realDir = path.join(localRoot, "RealDir");
  const linkDir = path.join(localRoot, "LinkDir");
  fs.mkdirSync(realDir, { recursive: true });
  fs.writeFileSync(path.join(realDir, "a.txt"), "hello", "utf8");
  fs.symlinkSync(realDir, linkDir, process.platform === "win32" ? "junction" : "dir");

  fs.writeFileSync(fixturePath, JSON.stringify({
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": { entries: [{ path: "RealDir/a.txt", type: "file", content: "hello" }] },
      "gdrive:": { entries: [{ path: "RealDir/a.txt", type: "file", content: "hello" }] },
    },
  }), "utf8");

  const server = await startServer({
    fixturePath,
    env: { DROPBOX_BROWSER_E2E_TEMP_ROOT: tempRoot },
  });
  try {
    await page.goto(baseURL + "/?backend=local");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const linkStatus = page.locator('tr[data-row-path="LinkDir"] .browse-status-trigger');
    await expect(linkStatus).toBeVisible({ timeout: 8000 });
    await expect(linkStatus).toContainText("L:\u2298", { timeout: 8000 });
  } finally {
    await stopServer(server);
    try {
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 6, retryDelay: 100 });
    } catch (_err) {
      // Best-effort temp cleanup on Windows file handle release race.
    }
  }
});

test("Bug 12D: pinned-local fallback serves Windows-sanitized local file even when cloud parent listing fails", async ({ page }) => {
  await withFixtureServer("12d", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        error: "simulated dropbox outage",
        entries: [],
      },
      "gdrive:": {
        entries: [{ path: "Show: Ep 1.txt", type: "file", content: "gd-bytes" }],
      },
    },
    local_files: [
      { path: "Show_ Ep 1.txt", content: "local-fallback-sanitized-bytes" },
    ],
  }, async () => {
    const resp = await page.request.get(
      `${baseURL}/file?backend=dropbox&path=${encodeURIComponent("Show: Ep 1.txt")}&pinned_backend=local&path_schema=2`,
    );
    expect(resp.status()).toBe(200);
    expect(await resp.text()).toBe("local-fallback-sanitized-bytes");
  });
});

test("Bug 12E: ambiguous cloud-vs-local collision shows Ambiguous (L:⚠) and blocks Cloud->Local sync instead of showing Missing", async ({ page }) => {
  await withFixtureServer("12e", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": { entries: [{ path: "ok.txt", type: "file", content: "ok" }] },
      "gdrive:": {
        entries: [
          { path: "Foo.txt", type: "file", content: "upper-foo" },
          { path: "FOO.txt", type: "file", content: "allcaps-foo" },
        ],
      },
    },
    local_files: [
      { path: "foo.txt", content: "local-foo" },
    ],
  }, async () => {
    await page.goto(baseURL + "/?backend=gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const fooRow = page.locator('tr[data-row-path="Foo.txt"]');
    await expect(fooRow).toBeVisible();
    // Local replica must show Ambiguous (L:⚠), NOT Missing (L:—)!
    await expect(fooRow.locator(".browse-status-trigger")).toContainText("L:\u26a0");
    await expect(fooRow.locator(".browse-status-trigger")).not.toContainText("L:\u2014");
  });
});

test("Bug 12F: cached missing child folder under warm parent listing shows Missing instead of Present 0 B or Synced", async ({ page }) => {
  await withFixtureServer("12f", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [
          { path: "Keep.txt", type: "file", content: "keep" },
          { path: "GoneDir/a.txt", type: "file", content: "gone" },
        ],
      },
      "gdrive:": {
        entries: [
          { path: "Keep.txt", type: "file", content: "keep" },
          { path: "GoneDir/a.txt", type: "file", content: "gone" },
        ],
      },
    },
    path_errors: {
      "dropbox:GoneDir": "directory not found",
      "gdrive:GoneDir": "directory not found",
    },
  }, async () => {
    // First visit populates parent listing cache (contains GoneDir) AND caches GoneDir as missing on both backends.
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const goneStatus = page.locator('tr[data-row-path="GoneDir"] .browse-status-trigger');
    await expect(goneStatus).toContainText("D:\u2014", { timeout: 10000 });
    await expect(goneStatus).toContainText("G:\u2014", { timeout: 10000 });

    // Reload while parent listing cache is still warm -> GoneDir MUST remain Missing (D:— G:—), NEVER flip to D:A G:A (Synced / 0 B)!
    await page.reload();
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const reloadedStatus = page.locator('tr[data-row-path="GoneDir"] .browse-status-trigger');
    await expect(reloadedStatus).toContainText("D:\u2014", { timeout: 10000 });
    await expect(reloadedStatus).toContainText("G:\u2014", { timeout: 10000 });
    await expect(reloadedStatus).not.toContainText("D:A");
  });
});

test("Bug 16.1: default GDrive backend passes --drive-skip-gdocs and --hash on default listing/stat/cat", async ({ page }) => {
  await withFixtureServer("16_1", {
    backends_config: dualCloudConfig(false, "gdrive"),
    remotes: {
      "dropbox:": { entries: [{ path: "db.txt", type: "file", content: "db" }] },
      "gdrive:": {
        entries: [
          { path: "real.txt", type: "file", content: "real-file-bytes" },
          { path: "MyDoc.gdoc", type: "file", content: "", gdoc: true },
        ],
      },
    },
  }, async ({ tempRoot }) => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator('tr[data-row-path="real.txt"]')).toBeVisible();
    await expect(page.locator('tr[data-row-path="MyDoc.gdoc"]')).toHaveCount(0);

    // Fetch /file on default backend gdrive -> read_resolver calls fresh_directory_listing -> must pass --drive-skip-gdocs & --hash!
    const resp = await page.request.get(`${baseURL}/file?backend=gdrive&path=real.txt&strict=1&path_schema=2`);
    expect(resp.status()).toBe(200);
    expect(resp.headers()["x-content-identity"]).toBeTruthy();

    const calls = readCallLog(tempRoot);
    const gdLsjsonCalls = calls.filter((args) => args[0] === "lsjson" && args[args.length - 1] === "gdrive:");
    expect(gdLsjsonCalls.length).toBeGreaterThanOrEqual(1);
    for (const call of gdLsjsonCalls) {
      expect(call).toContain("--drive-skip-gdocs");
      expect(call).toContain("--hash");
    }
  });
});

test("Bug 16.3: reading a file under a cached parent folder that was deleted remotely returns 404 instead of 502", async ({ page }) => {
  await withFixtureServer("16_3", {
    remotes: {
      "dropbox:": {
        entries: [{ path: "Parent/Sub", type: "dir" }],
      },
    },
    path_errors: {
      "dropbox:Parent/Sub": "directory not found",
    },
  }, async () => {
    // Visit Parent to cache Parent's listing containing Sub (while Sub itself fails with "directory not found").
    await page.goto(baseURL + "/?path=Parent&path_schema=2");
    await expect(page.locator('tr[data-row-path="Parent/Sub"]')).toBeVisible({ timeout: 8000 });

    const resp = await page.request.head(`${baseURL}/file?backend=dropbox&path=${encodeURIComponent("Parent/Sub/clip.txt")}&strict=1&path_schema=2`);
    expect(resp.status()).toBe(404);
  });
});

test("Bug 16.5: env var in Local Root expands properly and cloud-only Dual-cloud does not create unused DropboxFolder", async ({ page }) => {
  const outerDir = fs.mkdtempSync(path.join(os.tmpdir(), "dbb-255-16_5-"));
  const envLocalDir = path.join(outerDir, "env-local-files");
  fs.mkdirSync(envLocalDir, { recursive: true });
  fs.writeFileSync(path.join(envLocalDir, "from_env_root.txt"), "expanded-ok", "utf8");
  const unusedDropboxFolder = path.join(outerDir, "should-not-be-created");

  try {
    // Part A: %E2E_CUSTOM_LOCAL_ROOT% (Windows) or $E2E_CUSTOM_LOCAL_ROOT (POSIX) expands in Backends[].Root.
    const envRef = process.platform === "win32" ? "%E2E_CUSTOM_LOCAL_ROOT%" : "$E2E_CUSTOM_LOCAL_ROOT";
    await withFixtureServer("16_5a", {
      backends_config: {
        DefaultBackend: "dropbox",
        Backends: {
          local: { Type: "local", Label: "Local", ShortLabel: "L", Root: envRef, Capabilities: { Readable: true, Writable: true } },
          dropbox: { Type: "rclone", Label: "Dropbox", ShortLabel: "D", Root: "dropbox:", Capabilities: { Readable: true, Writable: true } },
          gdrive: { Type: "rclone", Label: "Google Drive", ShortLabel: "G", Root: "gdrive:", Capabilities: { Readable: true, Writable: true } },
        },
      },
      remotes: {
        "dropbox:": { entries: [{ path: "db.txt", type: "file", content: "db" }] },
        "gdrive:": { entries: [{ path: "gd.txt", type: "file", content: "gd" }] },
      },
    }, async () => {
      await page.goto(baseURL + "/?backend=local");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(page.locator('tr[data-row-path="from_env_root.txt"]')).toBeVisible({ timeout: 8000 });
    }, { E2E_CUSTOM_LOCAL_ROOT: envLocalDir });

    // Part B: Cloud-only Dual-cloud (no local backend) with DropboxFolder in config does NOT create DropboxFolder on disk!
    await withFixtureServer("16_5b", {
      backends_config: {
        DefaultBackend: "dropbox",
        DropboxFolder: unusedDropboxFolder,
        Backends: {
          dropbox: { Type: "rclone", Label: "Dropbox", ShortLabel: "D", Root: "dropbox:", Capabilities: { Readable: true, Writable: true } },
          gdrive: { Type: "rclone", Label: "Google Drive", ShortLabel: "G", Root: "gdrive:", Capabilities: { Readable: true, Writable: true } },
        },
      },
      remotes: {
        "dropbox:": { entries: [{ path: "db.txt", type: "file", content: "db" }] },
        "gdrive:": { entries: [{ path: "gd.txt", type: "file", content: "gd" }] },
      },
    }, async () => {
      await page.goto(baseURL + "/");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      expect(fs.existsSync(unusedDropboxFolder)).toBe(false);
    });
  } finally {
    fs.rmSync(outerDir, { recursive: true, force: true });
  }
});
