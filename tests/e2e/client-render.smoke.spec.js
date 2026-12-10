const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8022 + workerPortOffset);
const clientRenderBaseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
test.use({ baseURL: clientRenderBaseURL });
// Shared default is 10s; several navigations need more headroom after long suites.
test.describe.configure({timeout: 30000});

const { startServer, stopServer } = require("./support/server");

let server = null;

async function browseColumnMetrics(page) {
  return page.evaluate(() => {
    const table = document.querySelector("table[data-browse-table]");
    const shell = document.querySelector(".browse-table-shell");
    const api = table && table.__browseColumnResizeApi;
    return {
      currentWidths: api && typeof api.getWidths === "function" ? api.getWidths() : {},
      preferredWidths: api && typeof api.getPreferredWidths === "function" ? api.getPreferredWidths() : {},
      shellClientWidth: shell ? shell.clientWidth : 0,
      shellScrollWidth: shell ? shell.scrollWidth : 0,
      storage: JSON.parse(window.localStorage.getItem("dropbox-browser.browse-column-widths-v1") || "null"),
    };
  });
}

// Columns are fitted to the table when their widths add up to the shell's
// width (the resize handler has run for the current viewport).
async function dragBrowseColumnResizer(page, columnKey, deltaX) {
  const handle = page.locator(`th[data-browse-column-key="${columnKey}"] .browse-column-resizer`);
  const box = await handle.boundingBox();
  expect(box).not.toBeNull();
  const startX = box.x + (box.width / 2);
  const startY = box.y + (box.height / 2);
  await page.mouse.move(startX, startY);
  await page.mouse.down();
  await page.mouse.move(startX + deltaX, startY, { steps: 10 });
  await page.mouse.up();
}

// Restored per PR review (e2e-dedup-faster follow-up): the fitted-width
// wait is used by the drag-cascade test below.
async function waitForBrowseColumnsFitted(page, minShellWidth = 0) {
  await expect.poll(async () => {
    const metrics = await browseColumnMetrics(page);
    const total = Object.values(metrics.currentWidths).reduce((sum, width) => sum + Number(width || 0), 0);
    return metrics.shellClientWidth >= minShellWidth && Math.abs(total - metrics.shellClientWidth) <= 2;
  }, { message: "browse columns refitted to the table width" }).toBe(true);
}

async function expectPlaylistDialogCoversBottomPanelContent(page, dialog) {
  const metrics = await page.locator(dialog).evaluate((dialogElement) => {
    const panel = document.getElementById("log-panel");
    const toolbar = document.getElementById("log-toolbar");
    const dialogRect = dialogElement.getBoundingClientRect();
    const panelRect = panel.getBoundingClientRect();
    const toolbarRect = toolbar.getBoundingClientRect();
    const contentTop = Math.min(toolbarRect.bottom, panelRect.bottom);
    const contentHeight = Math.max(0, panelRect.bottom - toolbarRect.bottom);
    return {
      delta: Math.max(
        Math.abs(dialogRect.left - panelRect.left),
        Math.abs(dialogRect.top - contentTop),
        Math.abs(dialogRect.width - panelRect.width),
        Math.abs(dialogRect.height - contentHeight),
      ),
      dialog: {
        x: dialogRect.left,
        y: dialogRect.top,
        width: dialogRect.width,
        height: dialogRect.height,
      },
      panel: {
        x: panelRect.left,
        y: panelRect.top,
        width: panelRect.width,
        height: panelRect.height,
      },
    };
  });
  expect(metrics.delta, JSON.stringify(metrics)).toBeLessThan(1);
}

test.beforeAll(async () => {
  server = await startServer({ clientRender: true });
});

test.afterAll(async () => {
  await stopServer(server);
  server = null;
});

test("client-render keeps a minimized music-mode bottom panel minimized on load and restores it from the toolbar", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  // Legacy saved state: before the minimized flag existed, minimizing stored
  // log-height = 42. Music startup must not expand (and overwrite) it.
  await page.evaluate(() => {
    Settings.set("bottom-pane-mode", "music-player");
    Settings.set("log-height", 42);
    Settings.set("bottom-panel-full-window", false);
  });
  await page.reload();

  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("body")).toHaveAttribute("data-bottom-panel-ready", "1");
  await expect
    .poll(async () => page.locator("#log-panel").evaluate((panel) => Math.round(panel.getBoundingClientRect().height)))
    .toBe(42);
  expect(await page.evaluate(() => Settings.get("log-height", null))).toBe(42);

  const minimizeButton = page.locator("#bottom-pane-minimize");
  await expect(minimizeButton).toBeEnabled();
  await expect(minimizeButton).toHaveAttribute("aria-pressed", "true");
  await minimizeButton.click();
  await expect(page.locator("#music-player-pane")).toBeVisible();
  await expect
    .poll(async () => page.locator("#log-panel").evaluate((panel) => Math.round(panel.getBoundingClientRect().height)))
    .toBeGreaterThan(42);
  await expect(minimizeButton).toHaveAttribute("aria-pressed", "false");

  await minimizeButton.click();
  await expect
    .poll(async () => page.locator("#log-panel").evaluate((panel) => Math.round(panel.getBoundingClientRect().height)))
    .toBe(42);
  await expect(minimizeButton).toBeEnabled();
  await expect(minimizeButton).toHaveAttribute("aria-pressed", "true");
});

test("music and video playlist dialogs cover bottom panel content below the toolbar", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.evaluate(() => {
    Settings.set("bottom-panel-full-window", false);
    window.DropboxBrowserLogPanel.applyHeight(420);
  });

  for (const player of [
    { mode: "music-player", prefix: "music" },
    { mode: "video-player", prefix: "video" },
  ]) {
    const selector = (name) => `#${player.prefix}-playlist-${name}`;
    const loadDialog = selector("load-dialog");
    const renameDialog = selector("rename-dialog");
    const confirmDialog = selector("overwrite-dialog");

    await page.selectOption("#bottom-pane-mode", player.mode);
    await expect(page.locator(`#${player.prefix}-player-pane`)).toBeVisible();

    await page.locator(selector("load")).click();
    await expect(page.locator(loadDialog)).toBeVisible();
    await expectPlaylistDialogCoversBottomPanelContent(page, loadDialog);
    await page.locator(selector("load-cancel")).click();

    await page.locator(selector("rename")).click();
    await expect(page.locator(renameDialog)).toBeVisible();
    await expectPlaylistDialogCoversBottomPanelContent(page, renameDialog);
    await page.locator(selector("rename-cancel")).click();

    await page.locator(selector("rename")).click();
    await page.locator(selector("rename-input")).fill(`${player.prefix} Overlay A`);
    await page.locator(selector("rename-confirm")).click();

    await page.locator(selector("load")).click();
    await expect(page.locator(loadDialog)).toBeVisible();
    await page.locator(selector("load-new")).click();
    await expect(page.locator(loadDialog)).toBeHidden();
    await page.locator(selector("rename")).click();
    await page.locator(selector("rename-input")).fill(`${player.prefix} Overlay B`);
    await page.locator(selector("rename-confirm")).click();

    await page.locator(selector("rename")).click();
    await page.locator(selector("rename-input")).fill(`${player.prefix} Overlay A`);
    await page.locator(selector("rename-confirm")).click();
    await expect(page.locator(confirmDialog)).toBeVisible();
    await expectPlaylistDialogCoversBottomPanelContent(page, confirmDialog);
    await page.locator(selector("overwrite-cancel")).click();
  }
});

test("recent dialogs stay below panel controls, track resizing, and keep the scroll list visible when short", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 420 });
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  const recentRecords = Array.from({ length: 36 }, (_, index) => {
    const filename = `Recent Track ${String(index + 1).padStart(2, "0")}.mp3`;
    const path = `music/recent-track-${index + 1}.mp3`;
    return {
      id: index + 1,
      item: {
        display_name: filename,
        extension: ".mp3",
        filename,
        rel_path: path,
        remote_path: `dropbox:${path}`,
        stream_path: path,
      },
      playlist_name: "Recent Test Playlist",
      played_at: 1780000000000 + (index * 1000),
    };
  });
  await page.evaluate((records) => {
    const history = { version: 1, records };
    Settings.set("music-recent-history", history);
    Settings.set("video-recent-history", history);
  }, recentRecords);
  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-bottom-panel-ready", "1");

  for (const player of [
    { mode: "music-player", prefix: "music" },
    { mode: "video-player", prefix: "video" },
  ]) {
    const dialog = `#${player.prefix}-playlist-recent-dialog`;
    const list = `#${player.prefix}-playlist-recent-list`;

    await page.selectOption("#bottom-pane-mode", player.mode);
    await expect(page.locator(`#${player.prefix}-player-pane`)).toBeVisible();
    await page.evaluate(() => window.DropboxBrowserLogPanel.applyHeight(250));
    await page.locator(`#${player.prefix}-playlist-recent`).click();
    await expect(page.locator(dialog)).toBeVisible();
    await expectPlaylistDialogCoversBottomPanelContent(page, dialog);

    const scrollMetrics = await page.locator(list).evaluate((listElement) => {
      const dialogElement = listElement.closest(".music-playlist-modal");
      const card = dialogElement.querySelector(".music-playlist-modal-card");
      const table = listElement.parentElement;
      const listRect = listElement.getBoundingClientRect();
      const tableRect = table.getBoundingClientRect();
      const cardRect = card.getBoundingClientRect();
      const dialogRect = dialogElement.getBoundingClientRect();
      return {
        scrollable: listElement.scrollHeight > listElement.clientHeight,
        listHeight: listRect.height,
        listInsideTable: listRect.top >= tableRect.top - 1 && listRect.bottom <= tableRect.bottom + 1,
        cardInsideDialog: cardRect.top >= dialogRect.top - 1 && cardRect.bottom <= dialogRect.bottom + 1,
      };
    });
    expect(scrollMetrics.scrollable).toBe(true);
    expect(scrollMetrics.listHeight).toBeGreaterThan(0);
    expect(scrollMetrics.listInsideTable).toBe(true);
    expect(scrollMetrics.cardInsideDialog).toBe(true);

    const initialHeight = await page.locator("#log-panel").evaluate((panel) => panel.getBoundingClientRect().height);
    const resizerBox = await page.locator("#log-resizer").boundingBox();
    expect(resizerBox).not.toBeNull();
    const resizerX = resizerBox.x + (resizerBox.width / 2);
    const resizerY = resizerBox.y + (resizerBox.height / 2);
    await page.mouse.move(resizerX, resizerY);
    await page.mouse.down();
    await page.mouse.move(resizerX, resizerY - 32, { steps: 6 });
    await page.mouse.up();
    await expect
      .poll(async () => page.locator("#log-panel").evaluate((panel) => panel.getBoundingClientRect().height))
      .toBeGreaterThan(initialHeight + 20);
    await expectPlaylistDialogCoversBottomPanelContent(page, dialog);

    await page.locator("#bottom-pane-minimize").click();
    await expect
      .poll(async () => page.locator("#log-panel").evaluate((panel) => Math.round(panel.getBoundingClientRect().height)))
      .toBe(42);
    await expect(page.locator("#log-panel")).toHaveAttribute("data-playlist-modal-content-collapsed", "true");
    await expect(page.locator(dialog)).toBeHidden();

    await page.locator("#bottom-pane-full-window-toggle").click();
    await expect(page.locator("body")).toHaveClass(/bottom-panel-full-window-mode/);
    await expect(page.locator(dialog)).toBeVisible();
    await expectPlaylistDialogCoversBottomPanelContent(page, dialog);
    await page.locator("#bottom-pane-minimize").click();
    await expect(page.locator("body")).not.toHaveClass(/bottom-panel-full-window-mode/);
    await expect(page.locator(dialog)).toBeHidden();
    await page.evaluate(() => window.DropboxBrowserLogPanel.applyHeight(250));
    await expect(page.locator(dialog)).toBeVisible();
    await expectPlaylistDialogCoversBottomPanelContent(page, dialog);
    await page.locator(`#${player.prefix}-playlist-recent-cancel`).click();
  }
});

test("client-render filter bar toggles from the top action row and persists", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  await expect(page.locator("#browse-filter-toggle")).toHaveText("Show Filters");
  await expect(page.locator("#browse-filter-bar")).toBeHidden();

  await page.locator("#browse-filter-toggle").click();
  await expect(page.locator("#browse-filter-toggle")).toHaveText("Hide Filters");
  await expect(page.locator("#browse-filter-bar")).toBeVisible();

  await page.reload();
  await expect(page.locator("#browse-filter-toggle")).toHaveText("Hide Filters");
  await expect(page.locator("#browse-filter-bar")).toBeVisible();

  // Folded in (e2e-dedup-faster pass 2): the former standalone
  // "hiding the filter bar clears active filters and restores all
  // rows" test continues from this same visible state — apply a
  // filter, then hide the bar and expect the filter cleared.
  await page.locator("#browse-filter-query").fill("remote");
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(1);
  await expect.poll(async () => (await page.url()).includes("q=remote")).toBe(true);

  await page.locator("#browse-filter-toggle").click();
  await expect(page.locator("#browse-filter-toggle")).toHaveText("Show Filters");
  await expect(page.locator("#browse-filter-bar")).toBeHidden();
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(3);
  await expect(page.locator("body")).toHaveAttribute("data-browse-filter-active", "0");
  await expect(page).not.toHaveURL(/(?:\?|&)q=/);

  await page.reload();
  await expect(page.locator("#browse-filter-toggle")).toHaveText("Show Filters");
  await expect(page.locator("#browse-filter-bar")).toBeHidden();
});

test("client-render persists sort per folder without sort or direction URL parameters", async ({ page }) => {
  const listingUrls = [];
  page.on("request", (request) => {
    if (request.url().includes("/browse/endpoints/listing")) listingUrls.push(request.url());
  });

  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect.poll(() => listingUrls.length).toBe(1);

  await page.getByRole("link", { name: "Date" }).click();

  await expect(page.locator("body")).toHaveAttribute("data-current-sort-key", "date");
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-direction", "asc");
  await expect(page).not.toHaveURL(/(?:\?|&)(?:sort|dir)=/);
  await expect.poll(() => listingUrls.length).toBe(1);

  await page.getByRole("link", { name: "folder" }).click();
  await expect(page).toHaveURL(/\?path=folder/);
  await expect(page).not.toHaveURL(/(?:\?|&)(?:sort|dir)=/);
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-key", "name");
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-direction", "asc");
  await expect.poll(() => listingUrls.length).toBe(2);

  await page.locator("header .meta a[href='/']").click();
  await expect(page).toHaveURL(/\/(?:\?(?:path_schema=2)?)?$/);
  await expect(page).not.toHaveURL(/(?:\?|&)(?:sort|dir)=/);
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-key", "date");
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-direction", "asc");
  await expect.poll(() => listingUrls.length).toBe(3);
  expect(listingUrls[2]).toContain("sort=date");
});

test("client-render refresh reloads listing in place without a full page reload", async ({ page }) => {
  const listingUrls = [];
  let refreshPostCount = 0;
  page.on("request", (request) => {
    if (request.url().includes("/browse/endpoints/listing")) {
      listingUrls.push(request.url());
    }
    if (request.method() === "POST" && request.url().includes("/refresh-cache")) {
      refreshPostCount += 1;
    }
  });

  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect.poll(() => listingUrls.length).toBe(1);

  await page.evaluate(() => {
    window.__clientRenderRefreshMarker = "stay";
  });

  await page.getByRole("link", { name: /refresh/i }).click();
  await expect(page.locator("#refresh-blocker")).toBeVisible();
  await expect.poll(() => refreshPostCount).toBe(1);
  await expect.poll(() => listingUrls.length).toBe(2);
  await expect(listingUrls[1]).toContain("refresh=1");
  await expect(page.locator("#refresh-blocker")).toBeHidden();
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page).not.toHaveURL(/(?:\?|&)refresh=1/);
  expect(await page.evaluate(() => window.__clientRenderRefreshMarker)).toBe("stay");
});

test("client-render folder navigation uses history without a full page reload", async ({ page }) => {
  let listingRequestCount = 0;
  page.on("request", (request) => {
    if (request.url().includes("/browse/endpoints/listing")) listingRequestCount += 1;
  });
  const pageErrors = [];
  page.on("pageerror", (error) => {
    pageErrors.push(String(error));
  });

  await page.goto("/");

  // Phase 1 (folded from "mode fetches and renders browse rows from
  // the listing endpoint", e2e-dedup-faster pass 2): the initial load
  // is fully checked before any navigation happens.
  await expect(page).toHaveTitle(/SDB: Dropbox/);
  await expect(page.locator("body")).toHaveAttribute("data-client-render", "1");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("body")).toHaveAttribute("data-browse-endpoint", /^\/browse\/endpoints\/listing(?:\?path_schema=2)?$/);
  await expect(page.locator("#browse-rows .empty")).toHaveCount(0);
  await expect.poll(async () => await page.locator("#browse-rows tr").count()).toBeGreaterThan(0);
  await expect(page.locator("#browse-rows .entry-name").first()).toBeVisible();
  await expect(page.locator('#browse-rows a[href^="/file?"]').first()).toBeVisible();
  await expect(page.locator('#browse-rows a[href^="/download?"]').first()).toBeVisible();
  expect(pageErrors).toEqual([]);
  await expect.poll(() => listingRequestCount).toBe(1);

  await page.getByRole("link", { name: "folder" }).click();
  await expect(page).toHaveURL(/\?path=folder/);
  await expect(page.locator("body")).toHaveAttribute("data-current-folder-path", "folder");
  await expect(page.getByText("nested.txt")).toBeVisible();
  await expect.poll(() => listingRequestCount).toBe(2);

  await page.goBack();
  await expect(page).toHaveURL(/\/(?:\?.*)?$/);
  await expect(page.locator("body")).toHaveAttribute("data-current-folder-path", "");
  await expect(page.getByText("remote-only.txt")).toBeVisible();
  await expect.poll(() => listingRequestCount).toBe(3);

  await page.goForward();
  await expect(page).toHaveURL(/\?path=folder/);
  await expect(page.locator("body")).toHaveAttribute("data-current-folder-path", "folder");
  await expect(page.getByText("nested.txt")).toBeVisible();
  await expect.poll(() => listingRequestCount).toBe(4);

  // Phase 2 (folded from "deep link loads the requested folder"): a
  // genuinely fresh cold goto of the folder deep link — not warm
  // in-app navigation — with the same URL/path/content assertions.
  await page.goto("/?path=folder");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("body")).toHaveAttribute("data-current-folder-path", "folder");
  await expect(page).toHaveURL(/\?path=folder/);
  await expect(page.getByText("nested.txt")).toBeVisible();
  await expect.poll(() => listingRequestCount).toBe(5);

  // Phase 3 (folded from "ignores legacy sort and direction URL
  // parameters"): a cold goto carrying the legacy parameters; they
  // must be stripped and the default name/asc sort applied. No sort
  // was changed earlier in this test, so no persisted per-folder sort
  // interferes.
  await page.goto("/?sort=date&dir=desc");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready", {timeout: 15000});
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-key", "name");
  await expect(page.locator("body")).toHaveAttribute("data-current-sort-direction", "asc");
  await expect(page).not.toHaveURL(/(?:\?|&)(?:sort|dir)=/);
});

test("client-render leaves preview and download links on normal navigation", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  const previewHref = await page.locator('#browse-rows a[href^="/file?"]').first().getAttribute("href");
  expect(previewHref).toMatch(/^\/file\?/);

  await page.locator('#browse-rows a[href^="/file?"]').first().click();
  await expect(page).toHaveURL(new RegExp(previewHref.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
});

test("client-render filters rows locally without refetching the listing endpoint", async ({ page }) => {
  let listingRequestCount = 0;
  page.on("request", (request) => {
    if (request.url().includes("/browse/endpoints/listing")) listingRequestCount += 1;
  });

  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.locator("#browse-filter-toggle").click();
  await expect(page.locator("#browse-filter-bar")).toBeVisible();
  await expect(page.locator("#browse-filter-count")).toContainText("Showing 3 of 3 items");
  await expect.poll(() => listingRequestCount).toBe(1);

  await page.locator("#browse-filter-query").fill("remote");
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(1);
  await expect(page.locator("#browse-rows .entry-name").first()).toHaveText("remote-only.txt");
  await expect(page.locator("#browse-filter-count")).toContainText("Showing 1 of 3 items");
  await expect.poll(async () => (await page.url()).includes("q=remote")).toBe(true);
  await expect.poll(() => listingRequestCount).toBe(1);

  await page.locator("#browse-filter-kind").selectOption("folder");
  await expect(page.locator("#browse-rows .empty")).toContainText("No rows match the current filters.");
  await expect(page).toHaveURL(/kind=folder/);

  await page.reload();
  await expect(page.locator("#browse-filter-query")).toHaveValue("remote");
  await expect(page.locator("#browse-filter-kind")).toHaveValue("folder");
  await expect(page.locator("#browse-rows .empty")).toContainText("No rows match the current filters.");

  await page.locator("#browse-filter-reset").click();
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(3);
  await expect(page.locator("#browse-filter-count")).toContainText("Showing 3 of 3 items");
  await expect(page.locator("body")).toHaveAttribute("data-browse-filter-active", "0");
  await expect(page).not.toHaveURL(/(?:\?|&)q=/);
});

test("client-render active filter deep links auto-show the filter bar and stay applied", async ({ page }) => {
  await page.goto("/?q=folder");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("#browse-filter-bar")).toBeVisible();
  await expect(page.locator("#browse-filter-query")).toHaveValue("folder");
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(1);
  await expect(page.locator("#browse-rows .entry-name").first()).toHaveText("folder");

  await page.getByRole("link", { name: "folder" }).click();
  await expect(page).toHaveURL(/\?path=folder/);
  await expect(page.locator("#browse-filter-bar")).toBeHidden();
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(1);
  await expect(page.locator("#browse-rows .entry-name").first()).toHaveText("nested.txt");
});

test("client-render restores each folder's persisted filter state on navigation and popstate", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.locator("#browse-filter-toggle").click();

  await page.locator("#browse-filter-query").fill("folder");
  await expect.poll(async () => (await page.url()).includes("q=folder")).toBe(true);

  await page.getByRole("link", { name: "folder" }).click();
  await expect.poll(async () => await page.url()).toMatch(/\?path=folder/);
  await expect.poll(async () => await page.url()).not.toMatch(/(?:\?|&)q=/);
  await expect(page.locator("#browse-filter-query")).toHaveValue("");
  await expect(page.locator("#browse-filter-kind")).toHaveValue("all");
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(1);
  await expect(page.locator("#browse-rows .entry-name").first()).toHaveText("nested.txt");

  await page.locator("#browse-filter-toggle").click();
  await page.locator("#browse-filter-query").fill("nested");
  await expect.poll(async () => (await page.url()).includes("path=folder") && (await page.url()).includes("q=nested")).toBe(true);

  await page.goBack();
  await expect.poll(async () => await page.url()).toMatch(/\?path=folder(?:&path_schema=2)?$/);
  await expect.poll(async () => await page.locator("#browse-filter-query").inputValue()).toBe("nested");
  await expect(page.locator("#browse-filter-kind")).toHaveValue("all");
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(1);
  await expect(page.locator("#browse-rows .entry-name").first()).toHaveText("nested.txt");

  await page.goBack();
  await expect.poll(async () => await page.url()).not.toMatch(/path=folder/);
  await expect.poll(async () => await page.url()).toMatch(/q=folder/);
  await expect.poll(async () => await page.locator("#browse-filter-query").inputValue()).toBe("folder");
  await expect(page.locator("#browse-filter-kind")).toHaveValue("all");
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(1);
  await expect(page.locator("#browse-rows .entry-name").first()).toHaveText("folder");

  await page.goForward();
  await expect.poll(async () => await page.url()).toMatch(/\?path=folder(?:&path_schema=2)?$/);
  await expect.poll(async () => await page.locator("#browse-filter-query").inputValue()).toBe("nested");
  await expect(page.locator("#browse-filter-kind")).toHaveValue("all");
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(1);
  await expect(page.locator("#browse-rows .entry-name").first()).toHaveText("nested.txt");
});

test("client-render text filter only matches names from the current folder, not parent path segments", async ({ page }) => {
  await page.goto("/?path=folder&q=folder");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(page.locator("#browse-filter-bar")).toBeVisible();
  await expect(page.locator("#browse-filter-query")).toHaveValue("folder");
  await expect(page.locator("#browse-rows .entry-name")).toHaveCount(0);
  await expect(page.locator("#browse-rows .empty")).toContainText("No rows match the current filters.");
});

test("client-render music library load follows the current folder and resets on page change", async ({ page }) => {
  const libraryRequests = [];
  page.on("request", (request) => {
    if (request.url().includes("/music/endpoints/library?")) libraryRequests.push(request.url());
  });

  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  await page.selectOption("#bottom-pane-mode", "music-player");
  await expect(page.locator("#music-player-pane")).toBeVisible();
  await expect(page.locator("#music-player-status")).toContainText("Library not loaded.");

  await page.getByRole("link", { name: "folder" }).click();
  await expect(page.locator("body")).toHaveAttribute("data-current-folder-path", "folder");

  await page.getByRole("button", { name: "Load Current Folder" }).click();
  await expect.poll(() => libraryRequests.some((url) => url.includes("/music/endpoints/library?path=folder"))).toBe(true);

  await page.goBack();
  await expect(page.locator("body")).toHaveAttribute("data-current-folder-path", "");
  await expect(page.locator("#music-player-status")).toContainText("Library not loaded.");
  await expect(page.getByRole("button", { name: "Load Current Folder" })).toBeEnabled();
});

test("client-render shrinks saved browse columns to the viewport without overwriting the user's preferred widths", async ({ page }) => {
  await page.setViewportSize({ width: 1400, height: 820 });
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  const savedWideColumns = {
    name: 560,
    type: 90,
    status: 130,
    size: 120,
    date: 220,
    view: 80,
    sync: 160,
  };
  await page.evaluate((preferred) => {
    window.localStorage.setItem(
      "dropbox-browser.browse-column-widths-v1",
      JSON.stringify({ preferred }),
    );
  }, savedWideColumns);
  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  const widenedMetrics = await browseColumnMetrics(page);
  expect(widenedMetrics.storage).toEqual({ preferred: widenedMetrics.preferredWidths });
  expect(widenedMetrics.preferredWidths).toEqual(savedWideColumns);
  expect(widenedMetrics.currentWidths.name).toBeGreaterThan(500);

  await page.setViewportSize({ width: 820, height: 820 });
  await expect.poll(async () => {
    const metrics = await browseColumnMetrics(page);
    return {
      preferredName: metrics.preferredWidths.name,
      currentName: metrics.currentWidths.name,
      shellClientWidth: metrics.shellClientWidth,
      shellScrollWidth: metrics.shellScrollWidth,
    };
  }).toEqual({
    preferredName: widenedMetrics.preferredWidths.name,
    currentName: expect.any(Number),
    shellClientWidth: expect.any(Number),
    shellScrollWidth: expect.any(Number),
  });

  await expect.poll(async () => {
    const metrics = await browseColumnMetrics(page);
    return metrics.currentWidths.name < widenedMetrics.currentWidths.name
      && metrics.shellScrollWidth <= metrics.shellClientWidth + 1;
  }).toBe(true);
  const settledSmallMetrics = await browseColumnMetrics(page);
  expect(settledSmallMetrics.currentWidths.name).toBeLessThan(widenedMetrics.currentWidths.name);
  expect(settledSmallMetrics.preferredWidths).toEqual(widenedMetrics.preferredWidths);
  expect(settledSmallMetrics.storage).toEqual({ preferred: widenedMetrics.preferredWidths });
  expect(settledSmallMetrics.shellScrollWidth).toBeLessThanOrEqual(settledSmallMetrics.shellClientWidth + 1);

  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  const reloadedSmallMetrics = await browseColumnMetrics(page);
  expect(reloadedSmallMetrics.preferredWidths).toEqual(widenedMetrics.preferredWidths);
  expect(reloadedSmallMetrics.currentWidths.name).toBeLessThan(widenedMetrics.currentWidths.name);
  expect(reloadedSmallMetrics.shellScrollWidth).toBeLessThanOrEqual(reloadedSmallMetrics.shellClientWidth + 1);

  await page.setViewportSize({ width: 1400, height: 820 });
  await expect.poll(async () => {
    const metrics = await browseColumnMetrics(page);
    return metrics.currentWidths.name;
  }).toBeGreaterThan(reloadedSmallMetrics.currentWidths.name + 20);

  await page.locator("#browse-column-reset").click();
  const resetMetrics = await browseColumnMetrics(page);
  expect(resetMetrics.preferredWidths).toEqual({});
  expect(resetMetrics.storage).toEqual({ preferred: {} });
  expect(resetMetrics.currentWidths.name).toBeLessThan(widenedMetrics.currentWidths.name);
});

// Restored per PR review: successive 16px floors, repeated dragging past
// full exhaustion as a no-op, and unchanged current/preferred widths
// through real browser handles after a viewport refit are DOM/persistence
// interactions the JS algorithm unit tests do not cover.
test("client-render column dragging cascades through successive columns until they reach the handle minimum", async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 820 });
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  const seededColumns = {
    name: 260,
    type: 120,
    status: 140,
    size: 120,
    date: 220,
    view: 80,
    sync: 160,
  };
  await page.evaluate((preferred) => {
    window.localStorage.setItem(
      "dropbox-browser.browse-column-widths-v1",
      JSON.stringify({ preferred }),
    );
  }, seededColumns);
  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  const beforeDrag = await browseColumnMetrics(page);
  await dragBrowseColumnResizer(page, "name", 220);
  const afterCascade = await browseColumnMetrics(page);

  expect(afterCascade.currentWidths.name).toBeGreaterThan(beforeDrag.currentWidths.name);
  expect(afterCascade.currentWidths.type).toBeLessThan(beforeDrag.currentWidths.type);
  expect(afterCascade.currentWidths.status).toBeLessThan(beforeDrag.currentWidths.status);
  expect(afterCascade.currentWidths.type).toBe(16);
  expect(afterCascade.currentWidths.status).toBeLessThan(beforeDrag.currentWidths.status);
  expect(afterCascade.currentWidths.size).toBe(beforeDrag.currentWidths.size);

  // Leave enough pointer travel to reach the full width on a wide desktop.
  // The window 'resize' event (which refits the columns to the wider table)
  // fires asynchronously after setViewportSize; wait for that refit before
  // dragging, otherwise a late refit spreads the extra width back over the
  // squeezed columns (16px -> ~40px) after the drag.
  await page.setViewportSize({ width: 4000, height: 820 });
  await waitForBrowseColumnsFitted(page, 3000);
  await dragBrowseColumnResizer(page, "name", 5000);
  const fullyExhausted = await browseColumnMetrics(page);

  expect(fullyExhausted.currentWidths.type).toBe(16);
  expect(fullyExhausted.currentWidths.status).toBe(16);
  expect(fullyExhausted.currentWidths.size).toBe(16);
  expect(fullyExhausted.currentWidths.date).toBe(16);
  expect(fullyExhausted.currentWidths.view).toBe(16);
  expect(fullyExhausted.currentWidths.sync).toBe(16);

  await dragBrowseColumnResizer(page, "name", 400);
  const beyondExhausted = await browseColumnMetrics(page);
  expect(beyondExhausted.currentWidths).toEqual(fullyExhausted.currentWidths);
  expect(beyondExhausted.preferredWidths).toEqual(fullyExhausted.preferredWidths);
});

test("client-render can transfer most of the table width between Date and Name while minimum-width draggers stay usable", async ({ page }) => {
  await page.setViewportSize({ width: 680, height: 820 });
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");

  const initial = await browseColumnMetrics(page);
  expect(initial.shellClientWidth).toBeGreaterThan(0);
  expect(initial.shellScrollWidth).toBeLessThanOrEqual(initial.shellClientWidth + 1);

  // Move the space from Name through each adjacent divider into Date.
  for (const key of ["name", "type", "status", "size"]) {
    await dragBrowseColumnResizer(page, key, -5000);
  }
  await dragBrowseColumnResizer(page, "date", 5000);

  const dateFullWidth = await browseColumnMetrics(page);
  expect(dateFullWidth.currentWidths.date).toBeGreaterThanOrEqual(dateFullWidth.shellClientWidth - (6 * 16) - 2);
  for (const key of ["name", "type", "status", "size", "view", "sync"]) {
    expect(dateFullWidth.currentWidths[key]).toBe(16);
  }
  expect(dateFullWidth.preferredWidths).toEqual(dateFullWidth.currentWidths);
  expect(dateFullWidth.storage).toEqual({ preferred: dateFullWidth.currentWidths });
  expect(dateFullWidth.shellScrollWidth).toBeLessThanOrEqual(dateFullWidth.shellClientWidth + 1);

  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  const restoredDateWidth = await browseColumnMetrics(page);
  expect(restoredDateWidth.currentWidths).toEqual(dateFullWidth.currentWidths);
  expect(restoredDateWidth.preferredWidths).toEqual(dateFullWidth.currentWidths);

  // Type is at its minimum; its own divider remains a usable drag target.
  await dragBrowseColumnResizer(page, "type", 20);
  const typeGrownFromMinimum = await browseColumnMetrics(page);
  expect(typeGrownFromMinimum.currentWidths.type).toBe(36);
  expect(typeGrownFromMinimum.currentWidths.date).toBe(restoredDateWidth.currentWidths.date - 20);

  // The Name divider remains usable while its track is at the minimum width.
  await dragBrowseColumnResizer(page, "name", 5000);
  const nameFullWidth = await browseColumnMetrics(page);
  expect(nameFullWidth.currentWidths.name).toBeGreaterThanOrEqual(nameFullWidth.shellClientWidth - (6 * 16) - 2);
  for (const key of ["type", "status", "size", "date", "view", "sync"]) {
    expect(nameFullWidth.currentWidths[key]).toBe(16);
  }
  expect(nameFullWidth.preferredWidths).toEqual(nameFullWidth.currentWidths);
  expect(nameFullWidth.storage).toEqual({ preferred: nameFullWidth.currentWidths });

  await page.reload();
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  const restoredNameWidth = await browseColumnMetrics(page);
  expect(restoredNameWidth.currentWidths).toEqual(nameFullWidth.currentWidths);
  expect(restoredNameWidth.preferredWidths).toEqual(nameFullWidth.currentWidths);
});
