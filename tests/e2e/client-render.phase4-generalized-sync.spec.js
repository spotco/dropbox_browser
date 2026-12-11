const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8043 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ timeout: 45000 });

const { startServer, stopServer } = require("./support/server");

async function readBackendFileText(request, backendId, relPath) {
  const resp = await request.get(
    `${baseURL}/file?backend=${encodeURIComponent(backendId)}&strict=1&path=${encodeURIComponent(relPath)}&path_schema=2`,
  );
  if (resp.status() !== 200) return { status: resp.status(), text: null };
  return { status: 200, text: await resp.text() };
}

test.describe("Phase 4 generalized any-to-any sync UI", () => {
  let server = null;

  test.beforeAll(async () => {
    server = await startServer({ fixtureName: "phase4-generalized-sync.json" });
  });

  test.afterAll(async () => {
    await stopServer(server);
    server = null;
  });

  test("gates default off, cross-cloud single-file copy, overwrite confirmation, and multi-target recursive batch sync", async ({ page }) => {
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(page.locator('tr[data-row-path="cross-cloud.txt"]')).toBeVisible();
    await expect(page.locator('tr[data-row-path="shared-diff.txt"]')).toBeVisible();

    // 1. All write gates default OFF.
    await expect(page.locator("#enable-to-local")).not.toBeChecked();
    await expect(page.locator("#enable-write-dropbox")).not.toBeChecked();
    await expect(page.locator("#enable-write-backend-gdrive")).not.toBeChecked();

    // Row sync menu item for Dropbox -> GDrive is disabled while GDrive gate is OFF.
    const crossRow = page.locator('tr[data-row-path="cross-cloud.txt"]');
    await crossRow.locator(".row-sync-menu-trigger").click();
    const d2gBtn = crossRow.locator('form[data-sync-source="dropbox"][data-sync-dest="gdrive"] button[type="submit"]');
    await expect(d2gBtn).toBeVisible();
    await expect(d2gBtn).toBeDisabled();

    // 2. Enable GDrive gate (inside overflow menu if >2 gates) and run Dropbox -> GDrive cross-cloud copy!
    const overflowToggle = page.locator("#sync-gates-overflow-toggle");
    if (await overflowToggle.isVisible()) {
      await overflowToggle.click();
    }
    await page.locator("#enable-write-backend-gdrive").check();
    await crossRow.locator(".row-sync-menu-trigger").click();
    await expect(d2gBtn).toBeEnabled();
    await d2gBtn.click();

    await expect(page.locator("#sync-popup-message")).toContainText(/Sync complete/i, { timeout: 15000 });
    expect((await readBackendFileText(page.request, "gdrive", "cross-cloud.txt")).text).toBe("dropbox-to-gdrive-exact-bytes");
    // Must not have staged cross-cloud.txt into local root.
    expect((await readBackendFileText(page.request, "local", "cross-cloud.txt")).status).toBe(404);

    // 3. Overwrite confirmation for differing file (Dropbox -> GDrive on shared-diff.txt):
    const diffRow = page.locator('tr[data-row-path="shared-diff.txt"]');
    await diffRow.locator(".row-sync-menu-trigger").click();
    const diffD2gBtn = diffRow.locator('form[data-sync-source="dropbox"][data-sync-dest="gdrive"] button[type="submit"]');
    await expect(diffD2gBtn).toBeEnabled();
    await diffD2gBtn.click();

    // Confirmation modal opens with explicit source, target, and OVERWRITE badge before writing!
    await expect(page.locator("#batch-confirm")).toBeVisible({ timeout: 10000 });
    await expect(page.locator("#batch-confirm-summary")).toContainText("Dropbox");
    await expect(page.locator("#batch-confirm-summary")).toContainText("1 overwrite");
    await expect(page.locator("#batch-confirm-list")).toContainText("OVERWRITE");
    // Before clicking Run, GDrive still has old bytes!
    expect((await readBackendFileText(page.request, "gdrive", "shared-diff.txt")).text).toBe("gdrive-v1-short");

    await page.locator("#batch-confirm-run").click();
    await expect(page.locator("#sync-popup-message")).toContainText(/Sync complete/i, { timeout: 15000 });
    expect((await readBackendFileText(page.request, "gdrive", "shared-diff.txt")).text).toBe("dropbox-new-content-longer");

    // 4. Multi-target recursive folder sync (Dropbox -> Local + GDrive):
    // First verify #batch-recursive is visible when ONLY a non-legacy write gate (To GDrive) is checked,
    // and Sync Folder hides self & unchecked write-gate destinations and shows empty-state hint:
    await expect(page.locator("#batch-recursive")).toBeVisible();
    await page.locator("#gen-batch-sync-toggle").click();
    await page.locator("#gen-batch-source").selectOption("gdrive");
    await expect(page.locator('[data-gen-dest-row="gdrive"]')).toBeHidden();
    await expect(page.locator('[data-gen-dest-row="local"]')).toBeHidden();
    await expect(page.locator('[data-gen-dest-row="dropbox"]')).toBeHidden();
    await expect(page.locator("[data-gen-dests-empty]")).toBeVisible();
    await expect(page.locator("[data-gen-dests-empty]")).toContainText(/Enable sync to a destination/i);

    await page.locator("#enable-to-local").check();
    await page.locator("#batch-recursive").check();
    await page.locator("#gen-batch-sync-toggle").click();
    await page.locator("#gen-batch-source").selectOption("dropbox");
    await expect(page.locator("[data-gen-dests-empty]")).toBeHidden();
    await expect(page.locator('[data-gen-dest-row="dropbox"]')).toBeHidden();
    await expect(page.locator('[data-gen-dest-row="local"]')).toBeVisible();
    await expect(page.locator('[data-gen-dest-row="gdrive"]')).toBeVisible();
    await page.locator('.gen-batch-dest-checkbox[value="local"]').check();
    await page.locator('.gen-batch-dest-checkbox[value="gdrive"]').check();
    await page.locator("#gen-batch-sync-plan-btn").click();

    await expect(page.locator("#batch-confirm")).toBeVisible({ timeout: 15000 });
    await expect(page.locator("#batch-confirm-list")).toContainText("Target: Local");
    await expect(page.locator("#batch-confirm-list")).toContainText("Target: GDrive");
    await expect(page.locator("#batch-confirm-list")).toContainText("FolderA/nested.txt");
    await page.locator("#batch-confirm-run").click();

    await expect(page.locator("#sync-popup-message")).toContainText(/Batch sync complete/i, { timeout: 15000 });
    // Verify exact bytes on BOTH targets
    expect((await readBackendFileText(page.request, "local", "shared-diff.txt")).text).toBe("dropbox-new-content-longer");
    expect((await readBackendFileText(page.request, "local", "FolderA/nested.txt")).text).toBe("nested-dropbox-bytes");
    expect((await readBackendFileText(page.request, "gdrive", "FolderA/nested.txt")).text).toBe("nested-dropbox-bytes");
    // Destination-only files MUST NOT be deleted!
    expect((await readBackendFileText(page.request, "local", "local-keep.txt")).text).toBe("never-delete-local");
    expect((await readBackendFileText(page.request, "gdrive", "gdrive-keep.txt")).text).toBe("never-delete-gdrive");
  });
});
