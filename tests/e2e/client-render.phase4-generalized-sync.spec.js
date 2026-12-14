const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8043 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL });
test.describe.configure({ mode: "serial", timeout: 45000 });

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
    // Wait for background GDrive comparison to finish so row sync forms know
    // cross-cloud.txt is absent on GDrive (otherwise fast CPUs click while
    // data-sync-unresolved="1" and open the confirmation planner).
    await expect(page.locator('tr[data-row-path="gdrive-keep.txt"]')).toBeVisible({ timeout: 10000 });

    // 1. All write gates default OFF.
    await expect(page.locator("#enable-to-local")).not.toBeChecked();
    await expect(page.locator("#enable-write-dropbox")).not.toBeChecked();
    await expect(page.locator("#enable-write-backend-gdrive")).not.toBeChecked();

    // Row sync menu item for Dropbox -> GDrive is disabled while GDrive gate is OFF.
    const crossRow = page.locator('tr[data-row-path="cross-cloud.txt"]');
    await crossRow.locator(".row-sync-menu-trigger").click();
    const d2gForm = crossRow.locator('form[data-sync-source="dropbox"][data-sync-dest="gdrive"]');
    const d2gBtn = d2gForm.locator('button[type="submit"]');
    await expect(d2gBtn).toBeVisible();
    await expect(d2gBtn).toBeDisabled();

    // 2. Enable GDrive gate (inside overflow menu if >2 gates) and run Dropbox -> GDrive cross-cloud copy!
    const overflowToggle = page.locator("#sync-gates-overflow-toggle");
    if (await overflowToggle.isVisible()) {
      await overflowToggle.click();
    }
    await page.locator("#enable-write-backend-gdrive").check();
    await page.keyboard.press("Escape");
    await crossRow.locator(".row-sync-menu-trigger").click();
    await expect(d2gForm).not.toHaveAttribute("data-sync-unresolved", "1");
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
    // First verify #batch-recursive lives inside #gen-batch-sync-menu and is visible when opened,
    // and Sync Folder hides self & unchecked write-gate destinations and shows empty-state hint:
    await page.locator("#gen-batch-sync-toggle").click();
    await expect(page.locator("#gen-batch-sync-menu #batch-recursive")).toBeVisible();
    await page.locator("#gen-batch-source").selectOption("gdrive");
    await expect(page.locator('[data-gen-dest-row="gdrive"]')).toBeHidden();
    await expect(page.locator('[data-gen-dest-row="local"]')).toBeHidden();
    await expect(page.locator('[data-gen-dest-row="dropbox"]')).toBeHidden();
    await expect(page.locator("[data-gen-dests-empty]")).toBeVisible();
    await expect(page.locator("[data-gen-dests-empty]")).toContainText(/Enable sync to a destination/i);

    if (!(await page.locator("#enable-to-local").isVisible())) {
      await page.locator("#sync-gates-overflow-toggle").click();
    }
    await page.locator("#enable-to-local").check();
    await page.keyboard.press("Escape");
    await page.locator("#gen-batch-sync-toggle").click();
    await page.locator("#batch-recursive").check();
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

  test("security boundaries across all 6 directions, reverse GDrive->Dropbox & complex-name Local->GDrive sync, Phase 6 content identity, and reviewable delete bat", async ({ page }) => {
    // 1. Security & write-gate boundaries (zero writes allowed when gates are OFF).
    const uploadResp = await page.request.post(`${baseURL}/upload`, { form: { path: "evil.txt" } });
    expect([404, 405]).toContain(uploadResp.status());

    for (const ep of ["/file", "/download"]) {
      const travResp = await page.request.get(`${baseURL}${ep}?backend=dropbox&path=${encodeURIComponent("../secret.txt")}&path_schema=2`);
      expect(travResp.status()).toBe(400);
    }

    const localFileOff = await page.request.post(`${baseURL}/local-file?path=blocked.txt&path_schema=2`, { data: "nope" });
    expect(localFileOff.status()).toBe(403);

    for (const [src, dst] of [
      ["local", "dropbox"],
      ["local", "gdrive"],
      ["dropbox", "gdrive"],
      ["gdrive", "dropbox"],
      ["dropbox", "local"],
      ["gdrive", "local"],
    ]) {
      const gatedResp = await page.request.post(`${baseURL}/sync`, {
        form: {
          source_backend: src,
          dest_backend: dst,
          kind: "file",
          path: "shared-diff.txt",
          path_schema: "2",
        },
      });
      expect(gatedResp.status()).toBe(403);
    }

    // 2. UI reverse cloud-to-cloud copy (GDrive -> Dropbox) and complex-name Local -> GDrive copy.
    await page.goto(baseURL + "/");
    await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
    const complexRowPath = "unicode_\u30c6\u30b9\u30c8_[1] #a%2520b.txt";
    const complexRow = page.locator(`tr[data-row-path="${complexRowPath}"]`);
    const gdriveKeepRow = page.locator('tr[data-row-path="gdrive-keep.txt"]');
    await expect(complexRow).toBeVisible();
    await expect(gdriveKeepRow).toBeVisible({ timeout: 10000 });

    // Enable Dropbox + GDrive write gates inside the Allow Sync dropdown.
    const overflowToggle = page.locator("#sync-gates-overflow-toggle");
    if (!(await page.locator("#enable-write-dropbox").isVisible()) && (await overflowToggle.isVisible())) {
      await overflowToggle.click();
    }
    await page.locator("#enable-write-dropbox").check();
    if (!(await page.locator("#enable-write-backend-gdrive").isVisible()) && (await overflowToggle.isVisible())) {
      await overflowToggle.click();
    }
    await page.locator("#enable-write-backend-gdrive").check();
    await page.keyboard.press("Escape");

    // Reverse cloud-to-cloud: GDrive -> Dropbox on gdrive-keep.txt
    await gdriveKeepRow.locator(".row-sync-menu-trigger").click();
    const g2dBtn = gdriveKeepRow.locator('form[data-sync-source="gdrive"][data-sync-dest="dropbox"] button[type="submit"]');
    await expect(g2dBtn).toBeEnabled();
    await g2dBtn.click();
    await expect(page.locator("#sync-popup-message")).toContainText(/Sync complete/i, { timeout: 15000 });
    expect((await readBackendFileText(page.request, "dropbox", "gdrive-keep.txt")).text).toBe("never-delete-gdrive");
    expect((await readBackendFileText(page.request, "local", "gdrive-keep.txt")).status).toBe(404);

    // Complex filename (Unicode + spaces + literal %20 + # + [1]): Local -> GDrive, then GDrive -> Dropbox
    await complexRow.locator(".row-sync-menu-trigger").click();
    const l2gComplexBtn = complexRow.locator('form[data-sync-source="local"][data-sync-dest="gdrive"] button[type="submit"]');
    await expect(l2gComplexBtn).toBeEnabled();
    await l2gComplexBtn.click();
    await expect(page.locator("#sync-popup-message")).toContainText(/Sync complete/i, { timeout: 15000 });
    expect((await readBackendFileText(page.request, "gdrive", complexRowPath)).text).toBe("hello-unicode-percent-hash-bytes");

    await complexRow.locator(".row-sync-menu-trigger").click();
    const g2dComplexBtn = complexRow.locator('form[data-sync-source="gdrive"][data-sync-dest="dropbox"] button[type="submit"]');
    await expect(g2dComplexBtn).toBeEnabled();
    await g2dComplexBtn.click();
    await expect(page.locator("#sync-popup-message")).toContainText(/Sync complete/i, { timeout: 15000 });
    expect((await readBackendFileText(page.request, "dropbox", complexRowPath)).text).toBe("hello-unicode-percent-hash-bytes");

    // 3. Phase 6 shared content-identity verification: HEAD /file across Local, Dropbox, and GDrive
    // returns the EXACT same strong X-Content-Identity (SHA-256 on Local & GDrive + copy provenance on Dropbox).
    const cids = {};
    for (const backendId of ["local", "dropbox", "gdrive"]) {
      const headResp = await page.request.head(
        `${baseURL}/file?backend=${backendId}&strict=1&path=${encodeURIComponent(complexRowPath)}&path_schema=2`,
      );
      expect(headResp.status()).toBe(200);
      cids[backendId] = headResp.headers()["x-content-identity"] || "";
      expect(cids[backendId]).toMatch(/^hash:sha256:/);
    }
    expect(cids.dropbox).toBe(cids.local);
    expect(cids.gdrive).toBe(cids.local);

    // 4. Reviewable /local-only-delete-bat downloads a .bat script without deleting local-only files!
    // Also verify the legacy batch buttons are removed from the toolbar and the .bat action lives at
    // the bottom of the Open dropdown and works via browser click even with write gates turned off.
    await expect(page.locator('.topbar-actions button[data-batch-action="local_to_dropbox_all"]')).toHaveCount(0);
    await expect(page.locator('.topbar-actions button[data-batch-action="dropbox_only_to_local_all"]')).toHaveCount(0);

    await page.locator("#folder-open-toggle").click();
    const openMenu = page.locator("#folder-open-menu");
    await expect(openMenu).toBeVisible();
    const lastOpenItem = openMenu.locator(".folder-open-item").last();
    await expect(lastOpenItem).toHaveAttribute("data-batch-action", "download_local_only_delete_bat");
    await expect(lastOpenItem).toHaveText("DL .bat file to delete all local-only files");

    const downloadPromise = page.waitForEvent("download");
    await lastOpenItem.click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toBe("delete-local-only-root.bat");
    const downloadPath = await download.path();
    const fs = require("node:fs");
    const batText = fs.readFileSync(downloadPath, "utf8");
    expect(batText).toContain("local-keep.txt");
    expect(batText).toContain("Are you sure you want to delete");
    expect(batText).not.toContain("cross-cloud.txt");
    await expect(page.locator("#sync-popup-message")).toContainText(/Downloaded delete-local-only-root\.bat/i);
    expect((await readBackendFileText(page.request, "local", "local-keep.txt")).text).toBe("never-delete-local");
  });
});
