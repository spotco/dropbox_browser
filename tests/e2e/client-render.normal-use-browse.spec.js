const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8071 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ timeout: 60000 });

const { startServer, stopServer } = require("./support/server");

const repoRoot = path.resolve(__dirname, "..", "..");

function makeTempFixtureDir(tag) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `dbb-255-browse-${tag}-`));
  return dir;
}

async function withFixtureServer(tag, fixtureObj, fn, extraEnv = {}) {
  const dir = makeTempFixtureDir(tag);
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

function readCallLog(tempRoot) {
  const p = path.join(tempRoot, "fake-rclone-calls.jsonl");
  if (!fs.existsSync(p)) return [];
  return fs.readFileSync(p, "utf8")
    .split(/\r?\n/)
    .filter(Boolean)
    .map((line) => JSON.parse(line).args);
}

test("Bug 2A: dual-cloud Dropbox+GDrive without Local renders merged GDrive rows, replica chips, and row sync actions on /", async ({ page }) => {
  await withFixtureServer("2a", {
    backends_config: dualCloudConfig(false),
    remotes: {
      "dropbox:": {
        entries: [
          { path: "db_only.txt", type: "file", content: "dropbox-only" },
          { path: "shared.txt", type: "file", content: "db-version-123" },
        ],
      },
      "gdrive:": {
        entries: [
          { path: "gd_only.txt", type: "file", content: "gdrive-only" },
          { path: "shared.txt", type: "file", content: "gd-v2" },
        ],
      },
    },
  }, async () => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    // GDrive-only row must be visible on default / view.
    await expect(page.locator('tr[data-row-path="gd_only.txt"]')).toBeVisible({ timeout: 8000 });
    // Shared row must display multi-backend replica chips (not legacy "Dropbox Only").
    const sharedStatus = page.locator('tr[data-row-path="shared.txt"] .browse-status-trigger');
    await expect(sharedStatus).toBeVisible();
    await expect(sharedStatus).toContainText("D:A");
    await expect(sharedStatus).toContainText("G:B");
    // Row sync menu must offer Dropbox -> GDrive action.
    const dbRow = page.locator('tr[data-row-path="db_only.txt"]');
    await expect(dbRow.locator(".row-sync-menu-trigger")).toBeVisible();
  });
});

test("Bug 2B: single-cloud Dropbox+Local active_only=1 updates folder replica chips from /folder-info and keeps toggle visible on reload", async ({ page }) => {
  await withFixtureServer("2b", {
    remotes: {
      "dropbox:": {
        entries: [
          { path: "Sub/a.txt", type: "file", content: "hello-world" },
        ],
      },
    },
    local_files: [
      { path: "Sub/a.txt", content: "hello-world" },
    ],
  }, async () => {
    await page.goto(baseURL + "/?active_only=1");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    // Active-only checkbox must remain visible so user can turn it off after reload.
    await expect(page.locator("#browse-active-only")).toBeVisible();
    await expect(page.locator("#browse-active-only")).toBeChecked();
    // Subfolder replica chips must resolve to D:A (not stay stuck on pending ?).
    const subStatus = page.locator('tr[data-row-path="Sub"] .browse-status-trigger');
    await expect(subStatus).toBeVisible();
    await expect(subStatus).toContainText("D:A", { timeout: 10000 });
    await expect(subStatus).not.toContainText("?");
  });
});

test("Bug 5A: long remote /file stream does not starve tier 1/2 folder metadata and GDrive comparisons until EOF", async ({ page }) => {
  await withFixtureServer("5a", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [
          { path: "movie.bin", type: "file", content: "X".repeat(65536) },
          { path: "Area/Sub/Nested/inside.txt", type: "file", content: "hello-16-bytes!!" },
        ],
      },
      "gdrive:": {
        entries: [
          { path: "Area/Sub/Nested/inside.txt", type: "file", content: "hello-16-bytes!!" },
        ],
      },
    },
    local_files: [
      { path: "Area/Sub/Nested/inside.txt", content: "hello-16-bytes!!" },
    ],
    cat_delays_ms: {
      "dropbox:movie.bin": 8000,
    },
  }, async () => {
    const streamController = new AbortController();
    // Fire the slow remote stream WITHOUT waiting for EOF; give it 350ms so handlers.py is mid-stream.
    const streamPromise = fetch(`${baseURL}/file?path=movie.bin&backend=dropbox&strict=1&path_schema=2`, {
      signal: streamController.signal,
    }).catch(() => {});

    try {
      await page.waitForTimeout(350);
      // While movie.bin stream is still open (7+ seconds before EOF), browse Area and expect tier-1 Nested + GDrive comparison to settle quickly (< 3.5s).
      await page.goto(baseURL + "/?path=Area&path_schema=2");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      const subSize = page.locator('tr[data-row-path="Area/Sub"] td.col-size');
      await expect(subSize).toContainText("16 B", { timeout: 5500 });
      const subStatus = page.locator('tr[data-row-path="Area/Sub"] .browse-status-trigger');
      await expect(subStatus).toContainText("G:A", { timeout: 5500 });
    } finally {
      streamController.abort();
      await streamPromise;
    }
  });
});

test("Bug 7A & 7B: multi-backend file with GDrive diff stays Has Diffs under Status filter, and 2s polling does not slam open Sync menu shut", async ({ page }) => {
  await withFixtureServer("7ab", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [
          { path: "report.pdf", type: "file", content: "same-1000-bytes" },
          { path: "synced.pdf", type: "file", content: "all-three-equal" },
          { path: "SlowSub/a.txt", type: "file", content: "slow" },
        ],
      },
      "gdrive:": {
        entries: [
          { path: "synced.pdf", type: "file", content: "all-three-equal" },
          { path: "SlowSub/a.txt", type: "file", content: "slow" },
        ],
      },
    },
    local_files: [
      { path: "report.pdf", content: "same-1000-bytes" },
      { path: "synced.pdf", content: "all-three-equal" },
      { path: "SlowSub/a.txt", content: "slow" },
    ],
    path_delays_ms: {
      "dropbox:SlowSub": 4500,
      "gdrive:SlowSub": 4500,
    },
  }, async () => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const reportRow = page.locator('tr[data-row-path="report.pdf"]');
    await expect(reportRow).toBeVisible();

    // 7B: Open the row Sync popover while SlowSub is still polling every 2s -> popover must stay open > 2.6s!
    await reportRow.locator(".row-sync-menu-trigger").click();
    const popover = reportRow.locator(".row-sync-menu-popover");
    await expect(popover).toBeVisible();
    await page.waitForTimeout(2600);
    await expect(popover).toBeVisible();
    // Close popover before testing filter.
    await page.keyboard.press("Escape");

    // 7A: Wait for SlowSub to settle so legacy file_statuses poll has definitely run.
    await expect(page.locator('tr[data-row-path="SlowSub"] td.col-size')).toContainText("4 B", { timeout: 10000 });
    // Open filter bar, then filter by Has Diffs -> report.pdf MUST remain visible (missing on GDrive!), synced.pdf hidden.
    await page.locator("#browse-filter-toggle").click();
    await page.locator("#browse-filter-status").selectOption("Has Diffs");
    await expect(reportRow).toBeVisible();
    await expect(page.locator('tr[data-row-path="synced.pdf"]')).toHaveCount(0);
    // Filter by Synced -> report.pdf MUST NOT appear!
    await page.locator("#browse-filter-status").selectOption("Synced");
    await expect(reportRow).toHaveCount(0);
    await expect(page.locator('tr[data-row-path="synced.pdf"]')).toBeVisible();
  });
});

test("Bug 8: switching to GDrive or Local keeps legacy Dropbox batch buttons disabled across write-gate toggles", async ({ page }) => {
  await withFixtureServer("8", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [{ path: "db_only.txt", type: "file", content: "from-dropbox" }],
      },
      "gdrive:": {
        entries: [{ path: "gd_only.txt", type: "file", content: "from-gdrive" }],
      },
    },
    local_files: [{ path: "local_only.txt", content: "from-local" }],
  }, async () => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

    // Switch to Google Drive.
    await page.locator("#browse-backend-select").selectOption("gdrive");
    await expect(page.locator('tr[data-row-path="gd_only.txt"]')).toBeVisible({ timeout: 8000 });

    // Enable "Enable sync to local" (triggers applyToggle -> applySyncBusyState).
    if (!(await page.locator("#enable-to-local").isVisible())) {
      await page.locator("#sync-gates-overflow-toggle").click();
    }
    await page.locator("#enable-to-local").check();
    // Legacy Dropbox toolbar batch buttons are retired (replaced by Sync Folder dropdown).
    await expect(page.locator('.topbar-actions button.batch-sync[data-batch-action="dropbox_only_to_local_all"]')).toHaveCount(0);
    await expect(page.locator('.topbar-actions button.batch-sync[data-batch-action="local_to_dropbox_all"]')).toHaveCount(0);
    await expect(page.locator("#gen-batch-sync-toggle")).toBeVisible();
  });
});

test("Bug 10B: Shift+Refresh (recursive=1) invalidates child folder caches on ALL backends including inactive GDrive", async ({ page }) => {
  await withFixtureServer("10b", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [{ path: "Album/track1.txt", type: "file", content: "1234567890" }],
      },
      "gdrive:": {
        entries: [{ path: "Album/track1.txt", type: "file", content: "1234567890" }],
      },
    },
    local_files: [{ path: "Album/track1.txt", content: "1234567890" }],
  }, async ({ tempRoot }) => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const albumStatus = page.locator('tr[data-row-path="Album"] .browse-status-trigger');
    await expect(albumStatus).toContainText("D:A", { timeout: 10000 });
    await expect(albumStatus).toContainText("G:A", { timeout: 10000 });

    // Externally add a new file inside Album/ ONLY on Google Drive.
    const statePath = path.join(tempRoot, "fake-rclone-state.json");
    const state = JSON.parse(fs.readFileSync(statePath, "utf8"));
    state.remotes["gdrive:"].entries.push({
      path: "Album/extra_on_gdrive.txt",
      type: "file",
      mod_time: "2024-01-02T12:00:00Z",
      base64: Buffer.from("brand-new-gdrive-file").toString("base64"),
    });
    fs.writeFileSync(statePath, JSON.stringify(state, null, 2), "utf8");

    // Shift+Click Refresh while still on Dropbox -> must deeply invalidate GDrive child cache too!
    await page.locator("#refresh-cache").click({ modifiers: ["Shift"] });
    await expect(albumStatus).toContainText("G:B", { timeout: 12000 });
  });
});

test("Bug 11A & 11B: /folder-info preserves popover file count and updates status_label/sort_status for filter and sort", async ({ page }) => {
  await withFixtureServer("11ab", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [
          { path: "EqualDir/a.txt", type: "file", content: "11111" },
          { path: "EqualDir/b.txt", type: "file", content: "22222" },
          { path: "DiffDir/x.txt", type: "file", content: "aaaaa" },
        ],
      },
      "gdrive:": {
        entries: [
          { path: "EqualDir/a.txt", type: "file", content: "11111" },
          { path: "EqualDir/b.txt", type: "file", content: "22222" },
          { path: "DiffDir/x.txt", type: "file", content: "bbbbbbbbbb" },
        ],
      },
    },
    local_files: [
      { path: "EqualDir/a.txt", content: "11111" },
      { path: "EqualDir/b.txt", content: "22222" },
      { path: "DiffDir/x.txt", content: "aaaaa" },
    ],
    path_delays_ms: {
      "dropbox:EqualDir": 450,
      "gdrive:EqualDir": 450,
      "dropbox:DiffDir": 450,
      "gdrive:DiffDir": 450,
    },
  }, async () => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    // Wait for /folder-info polling to complete both folders.
    await expect(page.locator('tr[data-row-path="EqualDir"] .browse-status-trigger')).toContainText("G:A", { timeout: 10000 });
    await expect(page.locator('tr[data-row-path="DiffDir"] .browse-status-trigger')).toContainText("G:B", { timeout: 10000 });

    // 11A: Open Status popover on EqualDir -> must show "(2 files)" from preserved is_dir/recursive_size!
    await page.locator('tr[data-row-path="EqualDir"] .browse-status-trigger').click();
    const popover = page.locator("#browse-status-popover");
    await expect(popover).toBeVisible();
    await expect(popover).toContainText("2 files");
    await page.keyboard.press("Escape");

    // 11B: Open filter bar, then filter by Synced -> EqualDir must appear, DiffDir must not!
    await page.locator("#browse-filter-toggle").click();
    await page.locator("#browse-filter-status").selectOption("Synced");
    await expect(page.locator('tr[data-row-path="EqualDir"]')).toBeVisible();
    await expect(page.locator('tr[data-row-path="DiffDir"]')).toHaveCount(0);

    // Filter by Has Diffs -> DiffDir must appear!
    await page.locator("#browse-filter-status").selectOption("Has Diffs");
    await expect(page.locator('tr[data-row-path="DiffDir"]')).toBeVisible();
    await expect(page.locator('tr[data-row-path="EqualDir"]')).toHaveCount(0);

    // Reset filter and sort by Status -> EqualDir and DiffDir must not both be stuck at "Loading".
    await page.locator("#browse-filter-status").selectOption("all");
    await page.locator('a[data-browse-sort="status"]').click();
    const firstRowPath = await page.locator("tbody tr[data-row-path]").first().getAttribute("data-row-path");
    expect(firstRowPath).toBe("DiffDir");
  });
});

test("Bug 11C: single-cloud legacy virtualized offscreen folders update status before removal from pending", async ({ page }) => {
  const dropboxEntries = [];
  const localFiles = [];
  for (let i = 1; i <= 80; i += 1) {
    const name = `Many/Folder_${String(i).padStart(3, "0")}`;
    dropboxEntries.push({ path: `${name}/item.txt`, type: "file", content: "same" });
    localFiles.push({ path: `${name}/item.txt`, content: "same" });
  }
  await withFixtureServer("11c", {
    remotes: { "dropbox:": { entries: dropboxEntries } },
    local_files: localFiles,
    path_delays_ms: { "dropbox:Many/Folder_080": 200 },
  }, async () => {
    await page.setViewportSize({ width: 1280, height: 420 });
    await page.goto(baseURL + "/?path=Many&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator("body")).toHaveAttribute("data-browse-virtualized", "1");
    // Wait while scrolled at top so Folder_080 finishes /folder-info while virtualized offscreen.
    await expect(page.locator('tr[data-row-path="Many/Folder_001"] .status')).toContainText("Synced", { timeout: 15000 });
    await page.waitForTimeout(4500);
    // Scroll down to bottom of <main> so Folder_080 mounts.
    await page.evaluate(() => {
      const main = document.querySelector("main");
      if (main && main.scrollHeight > main.clientHeight) {
        main.scrollTop = main.scrollHeight;
      } else {
        window.scrollTo(0, document.body.scrollHeight);
      }
    });
    const lastRow = page.locator('tr[data-row-path="Many/Folder_080"]');
    await expect(lastRow).toBeVisible({ timeout: 8000 });
    await expect(lastRow.locator(".status")).toContainText("Synced", { timeout: 12000 });
  });
});

test("Bug 16.2: browsing Google Drive does not synchronously call rclone lsjson on inactive Dropbox", async ({ page }) => {
  await withFixtureServer("16_2", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": { entries: [{ path: "GDriveSub/db.txt", type: "file", content: "db" }] },
      "gdrive:": { entries: [{ path: "GDriveSub/gd.txt", type: "file", content: "gd" }] },
    },
    local_files: [{ path: "GDriveSub/local.txt", content: "loc" }],
  }, async ({ tempRoot }) => {
    // Allow server startup readiness GET / background work to settle, then snapshot call count.
    let stableCount = readCallLog(tempRoot).length;
    await expect.poll(async () => {
      await page.waitForTimeout(250);
      const next = readCallLog(tempRoot).length;
      const settled = next === stableCount;
      stableCount = next;
      return settled;
    }, { timeout: 5000 }).toBe(true);
    const callsBefore = stableCount;
    // Navigate directly to GDrive with active_only=1 (so no background comparison crawl of Dropbox is queued).
    await page.goto(baseURL + "/?backend=gdrive&active_only=1&path=GDriveSub&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator('tr[data-row-path="GDriveSub/gd.txt"]')).toBeVisible({ timeout: 8000 });
    const calls = readCallLog(tempRoot).slice(callsBefore);
    const dropboxCalls = calls.filter((args) => args.some((a) => String(a).startsWith("dropbox:")));
    expect(dropboxCalls).toEqual([]);
  });
});

test("Bug 16.6: File Search on GDrive omits Dropbox-only labels/links, and File Search on Local shows cached folder size", async ({ page }) => {
  await withFixtureServer("16_6", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": { entries: [{ path: "db_doc.txt", type: "file", content: "db" }] },
      "gdrive:": { entries: [{ path: "gd_report.txt", type: "file", content: "gd-report-bytes" }] },
    },
    local_files: [{ path: "LocalAlbum/track.txt", content: "12345678" }],
  }, async () => {
    // 1. Search on GDrive.
    await page.goto(baseURL + "/?backend=gdrive");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator("#bottom-pane-mode").selectOption("file-search");
    await expect(page.locator("#file-search-pane")).toBeVisible();
    await page.locator("#file-search-query").fill("gd_report");
    await page.locator("#file-search-submit").click();
    const gdResult = page.locator("#file-search-results .file-search-result", { hasText: "gd_report.txt" });
    await expect(gdResult).toBeVisible({ timeout: 10000 });
    await expect(gdResult).not.toContainText("Dropbox Only");
    await expect(gdResult.locator('a[href*="dropbox.com"]')).toHaveCount(0);

    // 2. Switch to Local, let LocalAlbum cache complete, then search for LocalAlbum.
    await page.locator("#browse-backend-select").selectOption("local");
    await expect(page.locator('tr[data-row-path="LocalAlbum"] td.col-size')).toContainText("8 B", { timeout: 10000 });
    await page.locator("#file-search-query").fill("LocalAlbum");
    await page.locator("#file-search-submit").click();
    const localDirResult = page.locator('#file-search-results .file-search-result[data-file-search-result-id="LocalAlbum"]');
    await expect(localDirResult).toBeVisible({ timeout: 10000 });
    await expect(localDirResult).toContainText("8 B");
  });
});

test("Bug 16.7: default backend Google Drive renders Google Drive title instead of hardcoded Dropbox", async ({ page }) => {
  await withFixtureServer("16_7", {
    backends_config: dualCloudConfig(false, "gdrive"),
    remotes: {
      "dropbox:": { entries: [{ path: "a.txt", type: "file", content: "a" }] },
      "gdrive:": { entries: [{ path: "b.txt", type: "file", content: "b" }] },
    },
  }, async () => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const title = await page.title();
    expect(title).toContain("Google Drive");
    expect(title).not.toContain("SDB: Dropbox");
  });
});

test("Bug 16.8: case-sensitive Google Drive does not resolve wrong-case folder Photos to lowercase photos", async ({ page }) => {
  await withFixtureServer("16_8", {
    backends_config: dualCloudConfig(false),
    remotes: {
      "dropbox:": { entries: [{ path: "Photos/db.jpg", type: "file", content: "db" }] },
      "gdrive:": { entries: [{ path: "photos/gd.jpg", type: "file", content: "gd" }] },
    },
  }, async () => {
    await page.goto(baseURL + "/?backend=gdrive&path=Photos&path_schema=2");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    // Must NOT list lowercase photos/gd.jpg under uppercase Photos on case-sensitive GDrive!
    await expect(page.locator('tr[data-row-path="Photos/gd.jpg"]')).toHaveCount(0);
    await expect(page.locator('tr[data-row-path="photos/gd.jpg"]')).toHaveCount(0);
  });
});

test("Bug 16.9b: persistently failing subfolder settles terminally with bounded retries", async ({ page }) => {
  // Persistently failing subfolder settles into error without retrying rclone lsjson indefinitely after cooldown.
  await withFixtureServer("16_9b", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": {
        entries: [{ path: "Broken/file.txt", type: "file", content: "x" }],
      },
      "gdrive:": {
        entries: [{ path: "Broken/file.txt", type: "file", content: "x" }],
      },
    },
    path_errors: {
      "gdrive:Broken": "permission denied",
    },
  }, async ({ tempRoot }) => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const brokenStatus = page.locator('tr[data-row-path="Broken"] .browse-status-trigger');
    await expect(brokenStatus).toContainText("G:!", { timeout: 10000 });
    const callsInitial = readCallLog(tempRoot).filter(
      (args) => args[0] === "lsjson" && args[args.length - 1] === "gdrive:Broken",
    ).length;
    // Wait past the old 10s failure cooldown and re-poll /folder-info -> must settle terminally (0 extra retries after settling)!
    await page.waitForTimeout(11500);
    await page.request.get(`${baseURL}/folder-info?backend=dropbox&paths=Broken&current=&path_schema=2`);
    await page.waitForTimeout(500);
    const callsAfterCooldown = readCallLog(tempRoot).filter(
      (args) => args[0] === "lsjson" && args[args.length - 1] === "gdrive:Broken",
    ).length;
    expect(callsAfterCooldown).toBe(callsInitial);
  });
});

test("Bug 16.10a & 16.10b: localStorage does not hijack Back+Reload to GDrive and never traps Single-cloud+Local without backend picker", async ({ page }) => {
  // 16.10a: Dual-cloud Back -> Reload must keep Dropbox instead of hijacking to GDrive.
  await withFixtureServer("16_10a", {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": { entries: [{ path: "Sub/db.txt", type: "file", content: "db" }] },
      "gdrive:": { entries: [{ path: "Sub/gd.txt", type: "file", content: "gd" }] },
    },
  }, async () => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await page.locator('tr[data-row-path="Sub"] a.name').click();
    await expect(page).toHaveURL(/path=Sub/);
    await page.locator("#browse-backend-select").selectOption("gdrive");
    await expect(page.locator("#browse-backend-select")).toHaveValue("gdrive");
    // Go Back to Sub on Dropbox (no backend= query param).
    await page.goBack();
    await expect(page.locator("#browse-backend-select")).toHaveValue("dropbox", { timeout: 8000 });
    // Reload -> must stay on Dropbox!
    await page.reload();
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator("#browse-backend-select")).toHaveValue("dropbox");
    expect(page.url()).not.toContain("backend=gdrive");
  });

  // 16.10b: Single-cloud Dropbox+Local with localStorage="local" visiting / must NOT trap user without a picker.
  await withFixtureServer("16_10b", {
    remotes: { "dropbox:": { entries: [{ path: "db.txt", type: "file", content: "db" }] } },
    local_files: [{ path: "local.txt", content: "loc" }],
  }, async () => {
    await page.goto(baseURL + "/?backend=local");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator("#browse-backend-select")).toHaveValue("local");
    // Ensure localStorage now holds "local", then navigate directly to /.
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    // Either stayed on Dropbox (default), OR if on Local then #browse-backend-select MUST be visible!
    const currentBackend = await page.evaluate(() => document.body.dataset.activeBackend || "dropbox");
    if (currentBackend === "local") {
      await expect(page.locator("#browse-backend-select")).toBeVisible();
    } else {
      expect(currentBackend).toBe("dropbox");
      await expect(page.locator('tr[data-row-path="db.txt"]')).toBeVisible();
    }
  });
});
