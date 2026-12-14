const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8041 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ timeout: 45000 });

const { startServer, stopServer } = require("./support/server");

const screenshotDir = process.env.PHASE3_SCREENSHOT_DIR || "";
async function maybeScreenshot(page, name) {
  if (!screenshotDir) return;
  fs.mkdirSync(screenshotDir, { recursive: true });
  await page.screenshot({ path: path.join(screenshotDir, name), fullPage: false });
}

test.describe("Phase 3 multi-backend merged UI (4 backends + delayed/offline + conflicts)", () => {
  let server = null;

  test.beforeAll(async () => {
    server = await startServer({ fixtureName: "phase3-multibackend.json" });
  });

  test.afterAll(async () => {
    await stopServer(server);
    server = null;
  });

  test("direct deep-link to nested folder missing on inactive cloud settles size/date without reload loop", async ({ browser }) => {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const page = await ctx.newPage();
    let listingRequests = 0;
    page.on("request", (req) => {
      if (req.url().includes("/browse/endpoints/listing")) {
        listingRequests += 1;
      }
    });

    try {
      // Cold deep-link to a 2-level nested folder present on local + dropbox, missing on gdrive, offline on archive.
      await page.goto(baseURL + "/?path=Music%2FMisc_2026&path_schema=2");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(page.locator('tr[data-row-path="Music/Misc_2026/track.mp3"]')).toBeVisible();
      await expect(page.locator('tr[data-row-path="Music/Misc_2026/Bonus"]')).toBeVisible();

      // Wait for background comparison & subfolder size calculation to settle.
      const trackStatus = page.locator('tr[data-row-path="Music/Misc_2026/track.mp3"] .browse-status-trigger');
      await expect(trackStatus).toContainText("L:A", { timeout: 10000 });
      await expect(trackStatus).toContainText("D:A", { timeout: 10000 });
      await expect(trackStatus).toContainText("G:\u2014", { timeout: 10000 });
      await expect(trackStatus).toContainText("A:!", { timeout: 12000 });

      const bonusSizeCell = page.locator('tr[data-row-path="Music/Misc_2026/Bonus"] td.col-size');
      await expect(bonusSizeCell).not.toContainText(/Calculating/i, { timeout: 10000 });
      await expect(bonusSizeCell).toContainText("16 B", { timeout: 10000 });

      // After settling, wait 1.5s and assert ZERO extra listing reloads (no infinite pending-comparison loop).
      const countAtSettle = listingRequests;
      expect(countAtSettle).toBeLessThanOrEqual(4);
      await page.waitForTimeout(1500);
      expect(listingRequests).toBe(countAtSettle);

      // Re-visiting the same deep-linked URL directly must settle in 1 listing request with zero reload loop.
      const beforeRevisit = listingRequests;
      await page.goto(baseURL + "/?path=Music%2FMisc_2026&path_schema=2");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(page.locator('tr[data-row-path="Music/Misc_2026/track.mp3"]')).toBeVisible();
      await page.waitForTimeout(1500);
      expect(listingRequests - beforeRevisit).toBe(1);
    } finally {
      await ctx.close();
    }
  });

  test("backend selector, progressive late rows, status popover, active-only, history, two clients, and write gates", async ({ browser }) => {
    const contextA = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const contextB = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const pageA = await contextA.newPage();
    const pageB = await contextB.newPage();

    try {
      await pageA.goto(baseURL + "/");
      await expect(pageA.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(pageA.locator("#browse-backend-select")).toHaveValue("dropbox");
      expect(await pageA.title()).toContain("(dropbox:");

      // All write gates MUST be off by default.
      await expect(pageA.locator("#enable-to-local")).not.toBeChecked();
      await expect(pageA.locator("#enable-write-dropbox")).not.toBeChecked();
      await expect(pageA.locator("#enable-write-backend-gdrive")).not.toBeChecked();

      // Active Dropbox rows render immediately; late delayed GDrive row reconciles progressively in place!
      await expect(pageA.locator('tr[data-row-path="shared.txt"]')).toBeVisible();
      await expect(pageA.locator('tr[data-row-path="dropbox-only.txt"]')).toBeVisible();
      await expect(pageA.locator('tr[data-row-path="gdrive-late.txt"]')).toBeVisible({ timeout: 10000 });
      // No duplicate rows after progressive reconciliation.
      await expect(pageA.locator('tr[data-row-path="shared.txt"]')).toHaveCount(1);

      // Inactive-cloud-only row (gdrive-late.txt while Dropbox is active) has NO Preview/Download links.
      const inactiveRow = pageA.locator('tr[data-row-path="gdrive-late.txt"]');
      await expect(inactiveRow.locator("a", { hasText: "Preview" })).toHaveCount(0);
      await expect(inactiveRow.locator("a", { hasText: "Download" })).toHaveCount(0);
      await expect(inactiveRow.locator(".view-inactive-note")).toContainText("On GDrive");

      // Status strip anchors active Dropbox as green baseline (D:A), matching Local as green (L:A),
      // differing GDrive as yellow (G:B), and offline Archive as crimson error (A:!).
      const sharedStatusTrigger = pageA.locator('tr[data-row-path="shared.txt"] .browse-status-trigger');
      await expect(sharedStatusTrigger).toContainText("L:A", { timeout: 10000 });
      await expect(sharedStatusTrigger).toContainText("D:A");
      await expect(sharedStatusTrigger).toContainText("G:B");
      await expect(sharedStatusTrigger).toContainText("A:!", { timeout: 12000 });
      await expect(sharedStatusTrigger.locator('[data-backend-id="dropbox"]')).toHaveAttribute("data-replica-relation", "baseline");
      await expect(sharedStatusTrigger.locator('[data-backend-id="local"]')).toHaveAttribute("data-replica-relation", "match");
      await expect(sharedStatusTrigger.locator('[data-backend-id="gdrive"]')).toHaveAttribute("data-replica-relation", "diff");
      await expect(sharedStatusTrigger.locator('[data-backend-id="archive"]')).toHaveAttribute("data-replica-relation", "error");

      // Dropbox-only file while browsing Dropbox keeps Dropbox green baseline and missing peers red missing.
      const dbOnlyStatus = pageA.locator('tr[data-row-path="dropbox-only.txt"] .browse-status-trigger');
      await expect(dbOnlyStatus.locator('[data-backend-id="dropbox"]')).toHaveText("D:A");
      await expect(dbOnlyStatus.locator('[data-backend-id="dropbox"]')).toHaveAttribute("data-replica-relation", "baseline");
      await expect(dbOnlyStatus.locator('[data-backend-id="local"]')).toHaveAttribute("data-replica-relation", "missing");
      await expect(dbOnlyStatus.locator('[data-backend-id="gdrive"]')).toHaveAttribute("data-replica-relation", "missing");

      // Clicking status trigger opens accessible detail popover with non-content-identity wording.
      await sharedStatusTrigger.click();
      const popover = pageA.locator("#browse-status-popover");
      await expect(popover).toBeVisible();
      await expect(popover).toContainText("not content");
      await expect(popover).toContainText("archive provider offline");
      await maybeScreenshot(pageA, "01-desktop-4backend-popover.png");
      await pageA.keyboard.press("Escape");
      await expect(popover).toBeHidden();

      // Row sync menu keeps actions disabled while destination write gates are off (default off).
      const sharedSyncTrigger = pageA.locator('tr[data-row-path="shared.txt"] .row-sync-menu-trigger');
      await sharedSyncTrigger.click();
      const disabledSyncBtn = pageA.locator('tr[data-row-path="shared.txt"] .row-sync-menu-item').first();
      await expect(disabledSyncBtn).toBeVisible();
      await expect(disabledSyncBtn).toBeDisabled();
      await pageA.keyboard.press("Escape");

      // Navigate into Projects folder, then switch backend to GDrive -> keeps canonical folder Projects!
      await pageA.locator('tr[data-row-path="Projects"] a.name').click();
      await expect(pageA).toHaveURL(/path=Projects/);
      await expect(pageA.locator('tr[data-row-path="Projects/plan.txt"]')).toBeVisible();

      await pageA.locator("#browse-backend-select").selectOption("gdrive");
      await expect(pageA).toHaveURL(/path=Projects/);
      await expect(pageA).toHaveURL(/backend=gdrive/);
      await expect(pageA.locator("body")).toHaveAttribute("data-active-backend", "gdrive");
      expect(await pageA.title()).toContain("SDB: Projects (gdrive:Projects)");
      await expect(pageA.locator('tr[data-row-path="Projects/gdrive-nested.txt"]')).toBeVisible();
      // Combined Open dropdown includes Local (Copy + Open in Explorer), Dropbox, and GDrive links.
      await expect(pageA.locator("#folder-open-toggle")).toBeVisible();
      await pageA.locator("#folder-open-toggle").click();
      await expect(pageA.locator("#folder-open-menu")).toBeVisible();
      await expect(pageA.locator('#folder-open-menu [data-backend-id="local"].copy-path')).toHaveText("Copy Folder Path");
      await expect(pageA.locator('#folder-open-menu [data-backend-id="local"].open-local-explorer')).toBeVisible();
      await expect(pageA.locator('#folder-open-menu [data-backend-id="dropbox"]')).toHaveText("Go to Dropbox");
      await expect(pageA.locator('#folder-open-menu [data-backend-id="gdrive"]')).toHaveText("Go to GDrive");
      await expect(pageA.locator('#folder-open-menu [data-backend-id="gdrive"]')).toHaveAttribute("href", /^https:\/\/drive\.google\.com\/drive\//);
      await pageA.keyboard.press("Escape");
      await expect(pageA.locator("#folder-open-menu")).toBeHidden();

      // Recursive checkbox lives inside the Sync Folder popup (not a standalone topbar toggle).
      await expect(pageA.locator("#batch-recursive")).toBeHidden();
      await pageA.locator("#gen-batch-sync-toggle").click();
      await expect(pageA.locator("#gen-batch-sync-menu #batch-recursive")).toBeVisible();
      await pageA.keyboard.press("Escape");

      // Native Google Doc entry is skipped by --drive-skip-gdocs and never shown in the listing.
      await expect(pageA.locator('tr[data-row-path="Projects/Native Notes.docx"]')).toHaveCount(0);

      // Ambiguous duplicate sibling on active GDrive shows explicit reason (not "switch backend to open"),
      // suppresses Preview/Download links, and /file fails closed with HTTP 409.
      const dupRow = pageA.locator('tr[data-row-path="Projects/dup-report.pptx"]');
      await expect(dupRow).toBeVisible();
      await expect(dupRow.locator("a", { hasText: "Preview" })).toHaveCount(0);
      await expect(dupRow.locator("a", { hasText: "Download" })).toHaveCount(0);
      await expect(dupRow.locator(".view-inactive-note")).toContainText("Ambiguous duplicate on GDrive");
      await expect(dupRow.locator(".view-inactive-note")).not.toContainText("switch backend to open");
      const dupFileResp = await pageA.request.get(
        `${baseURL}/file?backend=gdrive&path=${encodeURIComponent("Projects/dup-report.pptx")}&path_schema=2`,
      );
      expect(dupFileResp.status()).toBe(409);

      // Clicking Refresh while browsing GDrive MUST send backend=gdrive to POST /refresh-cache
      // so GDrive's cache (and its ancestors) are invalidated instead of defaulting to Dropbox.
      const refreshPostPromise = pageA.waitForRequest(
        (req) => req.method() === "POST" && req.url().includes("/refresh-cache"),
      );
      await pageA.locator("#refresh-cache").click();
      const refreshPost = await refreshPostPromise;
      const refreshParams = new URLSearchParams(refreshPost.postData() || "");
      expect(refreshParams.get("backend")).toBe("gdrive");
      expect(refreshParams.get("path")).toBe("Projects");
      await expect(pageA.locator("#refresh-blocker")).toBeHidden({ timeout: 10000 });

      // Switching read backend MUST NOT enable any write gate!
      await expect(pageA.locator("#enable-to-local")).not.toBeChecked();
      await expect(pageA.locator("#enable-write-dropbox")).not.toBeChecked();
      await expect(pageA.locator("#enable-write-backend-gdrive")).not.toBeChecked();

      // Legacy Dropbox toolbar batch buttons are retired; Phase 5A bottom panes are enabled.
      await expect(pageA.locator('button[data-batch-action="local_to_dropbox_all"]')).toHaveCount(0);
      await expect(pageA.locator('button[data-batch-action="dropbox_only_to_local_all"]')).toHaveCount(0);
      await expect(pageA.locator('#bottom-pane-mode option[value="file-search"]')).toBeEnabled();
      await expect(pageA.locator('#bottom-pane-mode option[value="music-player"]')).toBeEnabled();
      await expect(pageA.locator('#bottom-pane-mode option[value="video-player"]')).toBeEnabled();
      await expect(pageA.locator('#bottom-pane-mode option[value="photo-map"]')).toBeEnabled();

      // Active-only filter excludes local-only and inactive-cloud-only rows.
      await pageA.goto(baseURL + "/?backend=gdrive");
      await expect(pageA.locator("body")).toHaveAttribute("data-browse-client", "ready");
      expect(await pageA.title()).toContain("SDB: GDrive (gdrive:)");
      // On GDrive, shared.txt re-anchors GDrive as green baseline (G:A), while Local & Dropbox share yellow diff (L:B, D:B)!
      const sharedOnGdrive = pageA.locator('tr[data-row-path="shared.txt"] .browse-status-trigger');
      await expect(sharedOnGdrive.locator('[data-backend-id="gdrive"]')).toHaveText("G:A", { timeout: 10000 });
      await expect(sharedOnGdrive.locator('[data-backend-id="gdrive"]')).toHaveAttribute("data-replica-relation", "baseline");
      await expect(sharedOnGdrive.locator('[data-backend-id="local"]')).toHaveText("L:B");
      await expect(sharedOnGdrive.locator('[data-backend-id="local"]')).toHaveAttribute("data-replica-relation", "diff");
      await expect(sharedOnGdrive.locator('[data-backend-id="dropbox"]')).toHaveText("D:B");
      await expect(sharedOnGdrive.locator('[data-backend-id="dropbox"]')).toHaveAttribute("data-replica-relation", "diff");
      // Local-only file viewed from GDrive: Local is sky-blue other-present, GDrive is red missing (active).
      const localOnlyOnGdrive = pageA.locator('tr[data-row-path="local-only.txt"] .browse-status-trigger');
      await expect(localOnlyOnGdrive.locator('[data-backend-id="local"]')).toHaveAttribute("data-replica-relation", "other-present");
      await expect(localOnlyOnGdrive.locator('[data-backend-id="gdrive"]')).toHaveAttribute("data-replica-relation", "missing");
      await expect(pageA.locator('tr[data-row-path="local-only.txt"]')).toBeVisible();
      await expect(pageA.locator('tr[data-row-path="dropbox-only.txt"]')).toBeVisible({ timeout: 10000 });
      await pageA.locator("#browse-active-only").check();
      await expect(pageA).toHaveURL(/active_only=1/);
      await expect(pageA.locator('tr[data-row-path="gdrive-late.txt"]')).toBeVisible();
      await expect(pageA.locator('tr[data-row-path="local-only.txt"]')).toHaveCount(0);
      await expect(pageA.locator('tr[data-row-path="dropbox-only.txt"]')).toHaveCount(0);
      await maybeScreenshot(pageA, "02-desktop-gdrive-active-only.png");

      // Browser Back restores previous state cleanly.
      await pageA.goBack();
      await expect(pageA).not.toHaveURL(/active_only=1/);
      await expect(pageA.locator("#browse-active-only")).not.toBeChecked();

      // Direct deep-link to Local backend reflects Local in document title and renders local-only.txt.
      await pageA.goto(baseURL + "/?backend=local&path_schema=2");
      await expect(pageA.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(pageA.locator("body")).toHaveAttribute("data-active-backend", "local");
      expect(await pageA.title()).toContain("SDB: Local (local:");
      await expect(pageA.locator('tr[data-row-path="local-only.txt"]')).toBeVisible();

      // Independent second client (pageB) defaults to Dropbox and is unaffected by pageA's GDrive selection.
      await pageB.goto(baseURL + "/");
      await expect(pageB.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(pageB.locator("#browse-backend-select")).toHaveValue("dropbox");
    } finally {
      await contextA.close();
      await contextB.close();
    }
  });
});

test.describe("Phase 3 many-backend compaction and mobile viewport (6 backends)", () => {
  let server = null;

  test.beforeAll(async () => {
    server = await startServer({ fixtureName: "phase3-many-backends.json" });
  });

  test.afterAll(async () => {
    await stopServer(server);
    server = null;
  });

  test("6 backends compact status strip with aggregate chip, overflow sync gates, and clean mobile layout", async ({ browser }) => {
    const desktopCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const mobileCtx = await browser.newContext({ viewport: { width: 390, height: 844 } });
    const desktopPage = await desktopCtx.newPage();
    const mobilePage = await mobileCtx.newPage();

    try {
      await desktopPage.goto(baseURL + "/");
      await expect(desktopPage.locator("body")).toHaveAttribute("data-browse-client", "ready");

      // Wait for all 6 backends to settle and verify compact aggregate chip + overflow write-gate button.
      const commonRow = desktopPage.locator('tr[data-row-path="common.txt"]');
      await expect(commonRow).toBeVisible();
      await expect(commonRow.locator('[data-replica-aggregate="1"]')).toContainText("(+3)", { timeout: 10000 });
      await expect(desktopPage.locator("#sync-gates-overflow-toggle")).toBeVisible();
      await desktopPage.locator("#sync-gates-overflow-toggle").click();
      await expect(desktopPage.locator("#sync-gates-overflow-menu")).toBeVisible();
      await expect(desktopPage.locator("#enable-write-backend-gdrive")).not.toBeChecked();
      await expect(desktopPage.locator("#enable-write-backend-onedrive")).not.toBeChecked();
      await maybeScreenshot(desktopPage, "03-desktop-6backend-overflow.png");

      // Mobile viewport: topbar stays within viewport width with no horizontal overflow.
      await mobilePage.goto(baseURL + "/");
      await expect(mobilePage.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(mobilePage.locator("#browse-backend-select")).toBeVisible();
      const topbarOverflow = await mobilePage.evaluate(() => {
        const header = document.querySelector("header.browse-topbar");
        return header ? (header.scrollWidth - header.clientWidth) : 0;
      });
      expect(topbarOverflow).toBeLessThanOrEqual(2);
      await maybeScreenshot(mobilePage, "04-mobile-6backend.png");
    } finally {
      await desktopCtx.close();
      await mobileCtx.close();
    }
  });
});

test.describe("Dropbox view GDrive status stability after ListingCache TTL expiry", () => {
  let server = null;
  let tempFixturePath = null;

  test.beforeAll(async () => {
    // Model real production TTL asymmetry (ListingCache 30m vs FolderCache 14d)
    // scaled down to ListingCacheTTLSeconds=2 vs FolderCacheTTLSeconds=86400.
    const fixture = {
      backends_config: {
        DefaultBackend: "dropbox",
        ListingCacheTTLSeconds: 2,
        FolderCacheTTLSeconds: 86400,
        Backends: {
          local: {
            Type: "local",
            Label: "Local",
            ShortLabel: "L",
            Root: "__LOCAL_ROOT__",
            Capabilities: { Readable: true, Writable: true },
          },
          dropbox: {
            Type: "rclone",
            Label: "Dropbox",
            ShortLabel: "D",
            Root: "dropbox:",
            Capabilities: { Readable: true, Writable: true },
          },
          gdrive: {
            Type: "rclone",
            Label: "GDrive",
            ShortLabel: "G",
            Root: "gdrive:",
            Capabilities: { Readable: true, Writable: true },
          },
        },
      },
      local_files: [
        { path: "music/AlbumShared/song1.mp3", content: "same-bytes-12345" },
      ],
      remotes: {
        "dropbox:": {
          entries: [
            { path: "music", type: "dir" },
            { path: "music/AlbumShared", type: "dir" },
            { path: "music/AlbumShared/song1.mp3", type: "file", content: "same-bytes-12345" },
            { path: "music/AlbumDropboxOnly", type: "dir" },
            { path: "music/AlbumDropboxOnly/only.mp3", type: "file", content: "db-only-track" },
            { path: "music/AlbumDiff", type: "dir" },
            { path: "music/AlbumDiff/track.mp3", type: "file", content: "dropbox-version" },
          ],
        },
        "gdrive:": {
          delay_ms: 100,
          entries: [
            { path: "music", type: "dir" },
            { path: "music/AlbumShared", type: "dir" },
            { path: "music/AlbumShared/song1.mp3", type: "file", content: "same-bytes-12345" },
            { path: "music/AlbumDiff", type: "dir" },
            { path: "music/AlbumDiff/track.mp3", type: "file", content: "gdrive-different-length-version" },
          ],
        },
      },
    };
    const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "dbb-ttl-e2e-"));
    tempFixturePath = path.join(tempDir, "ttl-asymmetry.json");
    fs.writeFileSync(tempFixturePath, JSON.stringify(fixture, null, 2), "utf8");
    server = await startServer({ fixturePath: tempFixturePath });
  });

  test.afterAll(async () => {
    await stopServer(server);
    server = null;
    if (tempFixturePath) {
      fs.rmSync(path.dirname(tempFixturePath), { recursive: true, force: true });
      tempFixturePath = null;
    }
  });

  test("gdrive status icons on dropbox music folder stay stable and never flash unknown after ListingCache expires", async ({ browser }) => {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const page = await ctx.newPage();

    try {
      // 1. Initial load warms BOTH ListingCache (2s TTL) and FolderCache (86400s TTL) for dropbox + gdrive.
      await page.goto(baseURL + "/?path=music&path_schema=2");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

      const sharedChip = page.locator('tr[data-row-path="music/AlbumShared"] .browse-status-trigger [data-backend-id="gdrive"]');
      const missingChip = page.locator('tr[data-row-path="music/AlbumDropboxOnly"] .browse-status-trigger [data-backend-id="gdrive"]');
      const diffChip = page.locator('tr[data-row-path="music/AlbumDiff"] .browse-status-trigger [data-backend-id="gdrive"]');

      await expect(sharedChip).toContainText("G:A", { timeout: 10000 });
      await expect(missingChip).toContainText("G:\u2014", { timeout: 10000 });
      await expect(diffChip).toContainText("G:B", { timeout: 10000 });

      // 2. Wait for ListingCache TTL (2s) to naturally expire while FolderCache remains complete & valid.
      await page.waitForTimeout(2600);

      // 3. Re-open /?path=music&path_schema=2 on Dropbox and monitor listing reloads + GDrive chip transitions.
      let listingRequests = 0;
      const listingResponses = [];
      page.on("request", (req) => {
        if (req.url().includes("/browse/endpoints/listing")) {
          listingRequests += 1;
        }
      });
      page.on("response", async (res) => {
        if (res.url().includes("/browse/endpoints/listing")) {
          try {
            const payload = await res.json();
            listingResponses.push({
              gdrivePresence: payload?.selection?.backend_states?.gdrive?.presence,
              pending: payload?.selection?.pending_comparison_backends || [],
            });
          } catch (_err) {}
        }
      });

      await page.goto(baseURL + "/?path=music&path_schema=2");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(page.locator('tr[data-row-path="music/AlbumShared"]')).toBeVisible();

      // Observe GDrive status chip mutations for 2.5 seconds to catch any unknown <-> real flashing loop.
      const observedStates = await page.evaluate(async () => {
        const samples = [];
        const record = () => {
          const el = document.querySelector('tr[data-row-path="music/AlbumShared"] .browse-status-trigger [data-backend-id="gdrive"]');
          if (!el) return;
          const val = (el.getAttribute("data-replica-relation") || "") + ":" + (el.textContent || "").trim();
          if (samples[samples.length - 1] !== val) {
            samples.push(val);
          }
        };
        record();
        const tbody = document.querySelector("tbody");
        const observer = new MutationObserver(record);
        if (tbody) {
          observer.observe(tbody, { childList: true, subtree: true, attributes: true, characterData: true });
        }
        await new Promise((r) => setTimeout(r, 2500));
        observer.disconnect();
        record();
        return samples;
      });

      // Must NOT flash between unknown (G:?) and real status (G:A), and must NOT loop /browse/endpoints/listing!
      expect(listingResponses.length).toBeGreaterThanOrEqual(1);
      expect(listingResponses[0].gdrivePresence).toBe("present");
      expect(listingResponses[0].pending).not.toContain("gdrive");
      expect(listingRequests).toBe(1);
      expect(observedStates.some((s) => s.includes("unknown") || s.includes("G:?"))).toBe(false);
      await expect(sharedChip).toContainText("G:A");
      await expect(missingChip).toContainText("G:\u2014");
      await expect(diffChip).toContainText("G:B");
    } finally {
      await ctx.close();
    }
  });
});
