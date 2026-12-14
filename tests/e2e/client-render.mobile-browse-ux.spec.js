const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8076 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;

const { startServer, stopServer } = require("./support/server");
const thumbnailFixture = require("./fixtures/photo-map-preview.json");
const thumbnailImage = Buffer.from(
  thumbnailFixture.entries.find((entry) => entry.path.endsWith("group-newer.jpg")).base64,
  "base64",
);

test.describe.configure({ timeout: 60000 });

const LONG_KOREAN_FILENAME =
  "04_2026-12-12_대한민국_서울_가족여행_긴파일이름_테스트_최종본_v2.mp4";
const SHARED_DIFF_FILENAME = "01_shared-diff.txt";
const SHORT_FILENAME = "02.txt";
const THUMB_FILENAME = "03_photo_sample.jpg";
const LAST_FILENAME = "zzz_last_row.txt";

function dualCloudConfig(includeLocal = true) {
  const backends = {};
  if (includeLocal) {
    backends.local = {
      Type: "local",
      Label: "Local",
      ShortLabel: "L",
      Root: "__LOCAL_ROOT__",
      Capabilities: { Readable: true, Writable: true },
    };
  }
  backends.dropbox = {
    Type: "rclone",
    Label: "Dropbox",
    ShortLabel: "D",
    Root: "dropbox:",
    Capabilities: { Readable: true, Writable: true },
  };
  backends.gdrive = {
    Type: "rclone",
    Label: "Google Drive",
    ShortLabel: "G",
    Root: "gdrive:",
    Capabilities: { Readable: true, Writable: true },
  };
  return {
    DefaultBackend: "dropbox",
    ...(includeLocal ? { DropboxFolder: "__LOCAL_ROOT__" } : {}),
    Backends: backends,
  };
}

function buildDualCloudFixture() {
  const dropboxEntries = [
    { path: "Projects/alpha.txt", type: "file", content: "alpha-in-projects" },
    { path: "SlowFolder/nested.txt", type: "file", content: "slow-folder-file" },
    { path: SHARED_DIFF_FILENAME, type: "file", content: "dropbox-version-longer-bytes" },
    { path: SHORT_FILENAME, type: "file", content: "short" },
    { path: THUMB_FILENAME, type: "file", content: "fake-jpg-bytes-1234" },
    { path: LONG_KOREAN_FILENAME, type: "file", content: "korean-video-payload-123456" },
    { path: "dropbox-only.txt", type: "file", content: "only-on-dropbox" },
    { path: LAST_FILENAME, type: "file", content: "very-last-row" },
  ];
  // Add folders sorting after Projects so Projects stays row 0 while a folder
  // also exists past scrollTop=200 for non-zero virtual scroll-restore testing.
  for (let f = 1; f <= 12; f += 1) {
    const fpad = String(f).padStart(2, "0");
    dropboxEntries.push({ path: `Sub_${fpad}/child.txt`, type: "file", content: `folder-${fpad}` });
  }
  const gdriveEntries = [
    { path: "Projects/alpha.txt", type: "file", content: "alpha-in-projects" },
    { path: "SlowFolder/nested.txt", type: "file", content: "slow-folder-file" },
    { path: SHARED_DIFF_FILENAME, type: "file", content: "gd-short" },
    { path: SHORT_FILENAME, type: "file", content: "short" },
    { path: LONG_KOREAN_FILENAME, type: "file", content: "korean-video-payload-123456" },
    { path: "gdrive-only.txt", type: "file", content: "only-on-gdrive" },
    { path: LAST_FILENAME, type: "file", content: "very-last-row" },
  ];
  const localFiles = [
    { path: "Projects/alpha.txt", content: "alpha-in-projects" },
    { path: "SlowFolder/nested.txt", content: "slow-folder-file" },
    { path: SHARED_DIFF_FILENAME, content: "dropbox-version-longer-bytes" },
    { path: SHORT_FILENAME, content: "short" },
    { path: THUMB_FILENAME, content: "fake-jpg-bytes-1234" },
    { path: LONG_KOREAN_FILENAME, content: "korean-video-payload-123456" },
    { path: LAST_FILENAME, content: "very-last-row" },
  ];

  // Add enough files to cross the virtualization threshold cleanly (total > 40 rows).
  for (let i = 1; i <= 36; i += 1) {
    const pad = String(i).padStart(2, "0");
    const isPhoto = i % 5 === 0;
    const name = isPhoto ? `gallery_${pad}.jpg` : `item_${pad}_document.txt`;
    dropboxEntries.push({ path: name, type: "file", content: `dropbox-item-${pad}` });
    if (i <= 20) {
      gdriveEntries.push({ path: name, type: "file", content: `dropbox-item-${pad}` });
    }
    if (i <= 15) {
      localFiles.push({ path: name, content: `dropbox-item-${pad}` });
    }
  }

  return {
    backends_config: dualCloudConfig(true),
    remotes: {
      "dropbox:": { entries: dropboxEntries },
      "gdrive:": { entries: gdriveEntries },
    },
    local_files: localFiles,
    path_delays_ms: {
      "dropbox:SlowFolder": 2200,
      "gdrive:SlowFolder": 2200,
    },
  };
}

function buildSingleCloudFixture() {
  return {
    remotes: {
      "dropbox:": {
        entries: [
          { path: "Docs/notes.txt", type: "file", content: "single-cloud-notes" },
          { path: LONG_KOREAN_FILENAME, type: "file", content: "korean-single-cloud" },
          { path: "dropbox-only.txt", type: "file", content: "only-remote" },
        ],
      },
    },
    local_files: [
      { path: "Docs/notes.txt", content: "single-cloud-notes" },
      { path: "local-only.txt", content: "only-local" },
    ],
  };
}

async function withTempFixtureServer(tag, fixtureObj, fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `dbb-263-mobile-${tag}-`));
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
      // Best-effort temp cleanup on Windows.
    }
  }
}

async function scrollContainerToReveal(page, containerSelector, targetSelector) {
  await page.evaluate(({ contSel, tgtSel }) => {
    const cont = document.querySelector(contSel);
    const tgt = document.querySelector(tgtSel);
    if (!cont || !tgt) return;
    const cRect = cont.getBoundingClientRect();
    const tRect = tgt.getBoundingClientRect();
    if (tRect.right > cRect.right - 4) {
      cont.scrollLeft += tRect.right - cRect.right + 16;
    } else if (tRect.left < cRect.left + 4) {
      cont.scrollLeft -= cRect.left - tRect.left + 16;
    }
  }, { contSel: containerSelector, tgtSel: targetSelector });
}

async function inspectPopoverGeometryAndHitTest(page, menuSelector, interactiveSelector) {
  return page.evaluate(({ menuSel, itemSel }) => {
    const menu = document.querySelector(menuSel);
    if (!menu) return { exists: false };
    const cs = getComputedStyle(menu);
    const rect = menu.getBoundingClientRect();
    const vv = window.visualViewport
      ? {
          left: window.visualViewport.offsetLeft,
          top: window.visualViewport.offsetTop,
          width: window.visualViewport.width,
          height: window.visualViewport.height,
        }
      : { left: 0, top: 0, width: window.innerWidth, height: window.innerHeight };

    const cx = Math.min(vv.left + vv.width - 2, Math.max(vv.left + 2, rect.left + rect.width / 2));
    const cy = Math.min(vv.top + vv.height - 2, Math.max(vv.top + 2, rect.top + rect.height / 2));
    const centerHit = document.elementFromPoint(cx, cy);

    const item = itemSel ? menu.querySelector(itemSel) : null;
    const itemRect = item ? item.getBoundingClientRect() : null;
    const itemHit =
      itemRect && itemRect.width > 0 && itemRect.height > 0
        ? document.elementFromPoint(itemRect.left + itemRect.width / 2, itemRect.top + itemRect.height / 2)
        : null;

    // Check if the menu escapes clipping/stacking ancestors either via native top layer (:popover-open)
    // or by being mounted directly under a body-level portal host.
    let inTopLayer = false;
    try {
      inTopLayer = menu.matches(":popover-open");
    } catch (_err) {
      inTopLayer = false;
    }
    const clippingAncestors = [];
    if (!inTopLayer) {
      let ancestor = menu.parentElement;
      while (ancestor && ancestor !== document.body && ancestor !== document.documentElement) {
        const acs = getComputedStyle(ancestor);
        if (
          acs.overflowX !== "visible" ||
          acs.overflowY !== "visible" ||
          (acs.zIndex !== "auto" && Number(acs.zIndex) < 1000)
        ) {
          clippingAncestors.push({
            tag: ancestor.tagName,
            className: ancestor.className,
            overflowX: acs.overflowX,
            overflowY: acs.overflowY,
            zIndex: acs.zIndex,
          });
        }
        ancestor = ancestor.parentElement;
      }
    }

    return {
      exists: true,
      hidden: menu.hidden,
      display: cs.display,
      visibility: cs.visibility,
      inTopLayer,
      clippingAncestors,
      rect: {
        left: rect.left,
        top: rect.top,
        right: rect.right,
        bottom: rect.bottom,
        width: rect.width,
        height: rect.height,
      },
      viewport: vv,
      centerHitInMenu: !!(centerHit && menu.contains(centerHit)),
      centerHitTag: centerHit ? `${centerHit.tagName}.${centerHit.className}#${centerHit.id}` : "null",
      itemHitInMenu: itemSel ? !!(itemHit && menu.contains(itemHit)) : true,
      itemHitTag: itemHit ? `${itemHit.tagName}.${itemHit.className}#${itemHit.id}` : "null",
    };
  }, { menuSel: menuSelector, itemSel: interactiveSelector });
}

function assertPopoverUsable(info, label) {
  expect(info.exists, `${label}: exists`).toBe(true);
  expect(info.hidden, `${label}: not hidden`).toBe(false);
  expect(info.display, `${label}: display not none`).not.toBe("none");
  expect(info.rect.width, `${label}: positive width`).toBeGreaterThan(40);
  expect(info.rect.height, `${label}: positive height`).toBeGreaterThan(20);
  expect(info.rect.left, `${label}: left inside viewport`).toBeGreaterThanOrEqual(info.viewport.left - 1);
  expect(info.rect.right, `${label}: right inside viewport`).toBeLessThanOrEqual(info.viewport.left + info.viewport.width + 1);
  expect(info.rect.top, `${label}: top inside viewport`).toBeGreaterThanOrEqual(info.viewport.top - 1);
  expect(info.rect.bottom, `${label}: bottom inside viewport`).toBeLessThanOrEqual(info.viewport.top + info.viewport.height + 1);
  expect(info.centerHitInMenu, `${label}: center hit-target (${info.centerHitTag})`).toBe(true);
  expect(info.itemHitInMenu, `${label}: interactive item hit-target (${info.itemHitTag})`).toBe(true);
  expect(info.clippingAncestors, `${label}: must escape overflow/stacking ancestors via top-layer or body portal`).toEqual([]);
}

async function performTouchSwipe(page, browserName, startX, startY, endX, endY, steps = 10) {
  if (browserName === "chromium") {
    const cdp = await page.context().newCDPSession(page);
    try {
      await cdp.send("Input.dispatchTouchEvent", {
        type: "touchStart",
        touchPoints: [{ x: Math.round(startX), y: Math.round(startY), id: 1 }],
      });
      for (let i = 1; i <= steps; i += 1) {
        const x = startX + ((endX - startX) * i) / steps;
        const y = startY + ((endY - startY) * i) / steps;
        await cdp.send("Input.dispatchTouchEvent", {
          type: "touchMove",
          touchPoints: [{ x: Math.round(x), y: Math.round(y), id: 1 }],
        });
        await page.waitForTimeout(8);
      }
      // Pause briefly before lifting so Chromium's touch compositor does not
      // treat zero-delay synthetic moves as an infinite-velocity fling that
      // swallows the next deliberate tap.
      await page.waitForTimeout(60);
      await cdp.send("Input.dispatchTouchEvent", {
        type: "touchEnd",
        touchPoints: [],
      });
      await page.waitForTimeout(140);
      return "cdp-touch";
    } finally {
      await cdp.detach().catch(() => {});
    }
  }
  // Playwright WebKit mobile has neither CDP touch dispatch nor mouse.wheel;
  // horizontal cell scroll is driven via keyboard ArrowRight on the focused cell
  // interactive element, and callers annotate the WebKit limitation explicitly
  // rather than claiming touch-swipe coverage on WebKit.
  const dx = startX - endX;
  const dy = startY - endY;
  if (Math.abs(dx) >= Math.abs(dy)) {
    const focused = await page.evaluate(({ x, y }) => {
      const el = document.elementFromPoint(x, y);
      const scroller = el && el.closest ? el.closest(".browse-cell-scroll") : null;
      const focusable = scroller ? scroller.querySelector("a, button") : null;
      if (focusable) {
        focusable.focus();
        return true;
      }
      return false;
    }, { x: startX, y: startY });
    if (focused) {
      const key = dx > 0 ? "ArrowRight" : "ArrowLeft";
      await page.keyboard.press(key);
      await page.keyboard.press(key);
      await page.waitForTimeout(80);
    }
    return "webkit-keyboard-horizontal";
  }
  return "webkit-vertical-touch-unsupported";
}

test("Part A: mobile touch popovers (Allow Sync, Open, Sync Folder, Row Sync, Status) work in dual-backend portrait and short landscape", async ({ browser, browserName }) => {
  await withTempFixtureServer("popovers-dual", buildDualCloudFixture(), async () => {
    const context = await browser.newContext({
      viewport: { width: 390, height: 664 },
      isMobile: true,
      hasTouch: true,
      deviceScaleFactor: 3,
    });
    const page = await context.newPage();
    try {
      // Intercept /open-local-folder so tapping "Open in Explorer" never launches an OS file manager.
      const openLocalCalls = [];
      await page.route("**/open-local-folder", async (route) => {
        openLocalCalls.push(route.request().postData() || "");
        await route.fulfill({ status: 200, contentType: "application/json", body: '{"ok":true}' });
      });

      await page.goto(baseURL + "/");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(page.locator('tr[data-row-path="Projects"]')).toBeVisible();

      // 1. Tap Allow Sync after scrolling the tight mobile title row.
      await scrollContainerToReveal(page, ".browse-topbar-title-row", "#sync-gates-overflow-toggle");
      await page.locator("#sync-gates-overflow-toggle").tap();
      const allowInfo = await inspectPopoverGeometryAndHitTest(
        page,
        "#sync-gates-overflow-menu",
        "#enable-write-backend-gdrive",
      );
      assertPopoverUsable(allowInfo, "Allow Sync (390x664 portrait)");

      // Operating internal checkboxes inside Allow Sync keeps the menu open and updates permitted destinations.
      await page.locator('#sync-gates-overflow-menu label:has(#enable-write-backend-gdrive)').tap();
      await expect(page.locator("#enable-write-backend-gdrive")).toBeChecked();
      await expect(page.locator("#sync-gates-overflow-menu")).toBeVisible();
      await expect(page.locator("#sync-gates-overflow-toggle")).toContainText("Allow Sync (1)");

      // Tap outside (in <main>'s left margin padding, away from file links) dismisses Allow Sync cleanly.
      await page.touchscreen.tap(6, 120);
      await expect(page.locator("#sync-gates-overflow-menu")).toBeHidden();

      // 2. Tap Open -> usable hit targets; switching directly from Open -> Allow Sync MUST close Open and open Allow Sync.
      await scrollContainerToReveal(page, ".topbar", "#folder-open-toggle");
      await page.locator("#folder-open-toggle").tap();
      const openInfo = await inspectPopoverGeometryAndHitTest(
        page,
        "#folder-open-menu",
        'a.folder-open-item[data-backend-id="dropbox"]',
      );
      assertPopoverUsable(openInfo, "Open (390x664 portrait)");
      await expect(page.locator('#folder-open-menu [data-backend-id="dropbox"]')).toHaveAttribute(
        "href",
        /^https:\/\/www\.dropbox\.com\/home/,
      );
      await expect(page.locator('#folder-open-menu [data-backend-id="gdrive"]')).toHaveAttribute(
        "href",
        /^https:\/\/drive\.google\.com\/drive\//,
      );

      // Tap Allow Sync while Open is open -> Open closes, Allow Sync opens; second tap on Allow Sync toggles it closed.
      await scrollContainerToReveal(page, ".browse-topbar-title-row", "#sync-gates-overflow-toggle");
      await page.locator("#sync-gates-overflow-toggle").tap();
      await expect(page.locator("#folder-open-menu")).toBeHidden();
      await expect(page.locator("#sync-gates-overflow-menu")).toBeVisible();
      await page.locator("#sync-gates-overflow-toggle").tap();
      await expect(page.locator("#sync-gates-overflow-menu")).toBeHidden();

      // Reopen Open and tap Open Local action -> safe intercepted POST, menu closes.
      await scrollContainerToReveal(page, ".topbar", "#folder-open-toggle");
      await page.locator("#folder-open-toggle").tap();
      await page.locator("#folder-open-menu button.open-local-explorer").tap();
      await expect.poll(() => openLocalCalls.length).toBe(1);
      await expect(page.locator("#folder-open-menu")).toBeHidden();

      // 3. Tap Sync Folder -> usable hit targets, operate Source, Destination, Recursive, and reach confirmation (zero writes).
      await scrollContainerToReveal(page, ".topbar", "#gen-batch-sync-toggle");
      await page.locator("#gen-batch-sync-toggle").tap();
      const syncFolderInfo = await inspectPopoverGeometryAndHitTest(
        page,
        "#gen-batch-sync-menu",
        "#gen-batch-source",
      );
      assertPopoverUsable(syncFolderInfo, "Sync Folder (390x664 portrait)");
      await page.locator("#gen-batch-source").selectOption("dropbox");
      await expect(page.locator('[data-gen-dest-row="gdrive"]')).toBeVisible();
      await page.locator('[data-gen-dest-row="gdrive"]').tap();
      await expect(page.locator('.gen-batch-dest-checkbox[value="gdrive"]')).toBeChecked();
      await page.locator('.gen-batch-recursive').tap();
      await expect(page.locator("#batch-recursive")).toBeChecked();
      await expect(page.locator("#gen-batch-sync-menu")).toBeVisible();
      await page.locator("#gen-batch-sync-plan-btn").tap();
      await expect(page.locator("#gen-batch-sync-menu")).toBeHidden();
      await expect(page.locator("#batch-confirm")).toBeVisible({ timeout: 15000 });
      await expect(page.locator("#batch-confirm-summary")).toContainText("Dropbox");
      await expect(page.locator("#batch-confirm-list")).toContainText("Target: Google Drive");
      await page.locator("#batch-confirm-cancel").tap();
      await expect(page.locator("#batch-confirm")).toBeHidden();
      if (await page.locator("#sync-popup-hide").isVisible()) {
        await page.locator("#sync-popup-hide").tap();
        await expect(page.locator("#sync-popup")).toBeHidden();
      }

      // 4. Status popover on narrow 390px viewport must fit completely inside [0..390] (baseline overflowed left=-12!).
      await page.evaluate(() => {
        document.querySelector("main").scrollTop = 420;
      });
      const sharedRow = page.locator(`tr[data-row-path="${SHARED_DIFF_FILENAME}"]`);
      await expect(sharedRow).toBeVisible();
      // Tap the first visible status chip inside the scrollable Status cell (the full button overflows narrow 390px col-status).
      await sharedRow.locator(".browse-status-trigger .replica-chip").first().tap();
      const statusInfo = await inspectPopoverGeometryAndHitTest(
        page,
        "#browse-status-popover",
        ".browse-status-popover-close",
      );
      assertPopoverUsable(statusInfo, "Status popover (390x664 portrait)");

      // Tap Status close button cleanly dismisses it.
      await page.locator("#browse-status-popover .browse-status-popover-close").tap();
      await expect(page.locator("#browse-status-popover")).toBeHidden();

      // 5. Row Sync popover opens cleanly in top layer above all overlays, and switching directly to Allow Sync closes Row Sync.
      await sharedRow.locator(".row-sync-menu-trigger").tap();
      const rowSyncInfo = await inspectPopoverGeometryAndHitTest(
        page,
        `tr[data-row-path="${SHARED_DIFF_FILENAME}"] .row-sync-menu-popover`,
        'button.row-sync-menu-item',
      );
      assertPopoverUsable(rowSyncInfo, "Row Sync popover (390x664 portrait)");
      await scrollContainerToReveal(page, ".browse-topbar-title-row", "#sync-gates-overflow-toggle");
      await page.locator("#sync-gates-overflow-toggle").tap();
      await expect(sharedRow.locator(".row-sync-menu-popover")).toBeHidden();
      await expect(page.locator("#sync-gates-overflow-menu")).toBeVisible();
      // Tap same trigger again toggles it closed.
      await page.locator("#sync-gates-overflow-toggle").tap();
      await expect(page.locator("#sync-gates-overflow-menu")).toBeHidden();

      // 5b. Enable To Local on mobile: dropbox-only.txt keeps Copy Dropbox -> Local inside Sync menu (no extra inline button) and executes on tap.
      await scrollContainerToReveal(page, ".browse-topbar-title-row", "#sync-gates-overflow-toggle");
      await page.locator("#sync-gates-overflow-toggle").tap();
      await page.locator("#enable-to-local").check();
      await page.locator("#sync-gates-overflow-toggle").tap();
      await expect(page.locator("#sync-gates-overflow-menu")).toBeHidden();

      const dropboxOnlyRow = page.locator('tr[data-row-path="dropbox-only.txt"]');
      await dropboxOnlyRow.scrollIntoViewIfNeeded();
      await expect(dropboxOnlyRow).toBeVisible();
      await expect(dropboxOnlyRow.locator('form[data-sync-direction="dropbox_to_local"]')).toHaveCount(0);
      await dropboxOnlyRow.locator(".row-sync-menu-trigger").tap();
      const toLocalInfo = await inspectPopoverGeometryAndHitTest(
        page,
        'tr[data-row-path="dropbox-only.txt"] .row-sync-menu-popover',
        'form[data-sync-source="dropbox"][data-sync-dest="local"] button.row-sync-menu-item',
      );
      assertPopoverUsable(toLocalInfo, "Row Sync popover with Copy Dropbox -> Local (390x664 portrait)");
      const toLocalBtn = dropboxOnlyRow.locator(
        'form[data-sync-source="dropbox"][data-sync-dest="local"] button.row-sync-menu-item',
      );
      await expect(toLocalBtn).toBeEnabled();
      await toLocalBtn.tap();
      await expect(page.locator("#sync-popup-message")).toContainText(/Sync complete/i, { timeout: 15000 });
      await expect(dropboxOnlyRow.locator(".row-sync-menu-popover")).toBeHidden();
      // Reset To Local gate back off before remaining tests.
      await scrollContainerToReveal(page, ".browse-topbar-title-row", "#sync-gates-overflow-toggle");
      await page.locator("#sync-gates-overflow-toggle").tap();
      await page.locator("#enable-to-local").uncheck();
      await page.locator("#sync-gates-overflow-toggle").tap();
      await expect(page.locator("#sync-gates-overflow-menu")).toBeHidden();

      // 6. Short landscape viewport (664x340 with expanded bottom log panel): Allow Sync MUST NOT hide behind #log-panel!
      await page.setViewportSize({ width: 664, height: 340 });
      await page.waitForTimeout(100);
      await scrollContainerToReveal(page, ".browse-topbar-title-row", "#sync-gates-overflow-toggle");
      await page.locator("#sync-gates-overflow-toggle").tap();
      const allowLandscape = await inspectPopoverGeometryAndHitTest(
        page,
        "#sync-gates-overflow-menu",
        "#enable-write-backend-gdrive",
      );
      assertPopoverUsable(allowLandscape, "Allow Sync (664x340 short landscape above #log-panel)");

      // Escape dismisses cleanly.
      await page.keyboard.press("Escape");
      await expect(page.locator("#sync-gates-overflow-menu")).toBeHidden();

      // 7. Navigate into Projects folder -> Open menu updates path/href for nested folder, backend switch closes open popovers.
      await page.setViewportSize({ width: 390, height: 664 });
      await page.evaluate(() => {
        document.querySelector("main").scrollTop = 0;
      });
      await page.locator('tr[data-row-path="Projects"] a.name').tap();
      await expect(page).toHaveURL(/path=Projects/);
      await expect(page.locator('tr[data-row-path="Projects/alpha.txt"]')).toBeVisible();
      await scrollContainerToReveal(page, ".topbar", "#folder-open-toggle");
      await page.locator("#folder-open-toggle").tap();
      await expect(page.locator('#folder-open-menu [data-backend-id="dropbox"]')).toHaveAttribute(
        "href",
        /\/Projects$/,
      );
      // Switching backend closes open popover cleanly.
      await page.locator("#browse-backend-select").selectOption("gdrive");
      await expect(page.locator("#folder-open-menu")).toBeHidden();
      await expect(page.locator("body")).toHaveAttribute("data-active-backend", "gdrive");
    } finally {
      await context.close().catch(() => {});
    }
  });
});

test("Part A (single-cloud): mobile touch popovers work with Dropbox + Local at 375x667", async ({ browser }) => {
  await withTempFixtureServer("popovers-single", buildSingleCloudFixture(), async () => {
    const context = await browser.newContext({
      viewport: { width: 375, height: 667 },
      isMobile: true,
      hasTouch: true,
      deviceScaleFactor: 2,
    });
    const page = await context.newPage();
    try {
      await page.goto(baseURL + "/");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(page.locator('tr[data-row-path="dropbox-only.txt"]')).toBeVisible();

      await scrollContainerToReveal(page, ".browse-topbar-title-row", "#sync-gates-overflow-toggle");
      await page.locator("#sync-gates-overflow-toggle").tap();
      const allowInfo = await inspectPopoverGeometryAndHitTest(
        page,
        "#sync-gates-overflow-menu",
        "#enable-to-local",
      );
      assertPopoverUsable(allowInfo, "Single-cloud Allow Sync (375x667)");
      await page.locator('#sync-gates-overflow-menu label:has(#enable-to-local)').tap();
      await expect(page.locator("#enable-to-local")).toBeChecked();

      // Tap outside (in <main>'s left margin padding, away from file links) closes Allow Sync before opening Open.
      await page.touchscreen.tap(6, 120);
      await expect(page.locator("#sync-gates-overflow-menu")).toBeHidden();

      await scrollContainerToReveal(page, ".topbar", "#folder-open-toggle");
      await page.locator("#folder-open-toggle").tap();
      const openInfo = await inspectPopoverGeometryAndHitTest(
        page,
        "#folder-open-menu",
        'a.folder-open-item[data-backend-id="dropbox"]',
      );
      assertPopoverUsable(openInfo, "Single-cloud Open (375x667)");

      await page.touchscreen.tap(6, 120);
      await expect(page.locator("#folder-open-menu")).toBeHidden();
      await scrollContainerToReveal(page, ".topbar", "#gen-batch-sync-toggle");
      await page.locator("#gen-batch-sync-toggle").tap();
      const batchInfo = await inspectPopoverGeometryAndHitTest(
        page,
        "#gen-batch-sync-menu",
        "#gen-batch-source",
      );
      assertPopoverUsable(batchInfo, "Single-cloud Sync Folder (375x667)");
      await page.keyboard.press("Escape");
      await expect(page.locator("#gen-batch-sync-menu")).toBeHidden();
    } finally {
      await context.close().catch(() => {});
    }
  });
});

test("Part B: compact browse rows match pane selector font size, keep uniform thumbnail density, and align virtualization", async ({ browser }) => {
  await withTempFixtureServer("compact-rows", buildDualCloudFixture(), async () => {
    const context = await browser.newContext({
      viewport: { width: 390, height: 664 },
      isMobile: true,
      hasTouch: true,
      deviceScaleFactor: 3,
    });
    const page = await context.newPage();
    try {
      await page.route("**/thumbnail?*", async (route) => {
        await route.fulfill({ status: 200, contentType: "image/jpeg", body: thumbnailImage });
      });

      await page.goto(baseURL + "/");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect(page.locator("body")).toHaveAttribute("data-browse-virtualized", "1");

      // Minimize bottom pane so it mirrors daily mobile browsing.
      await page.locator("#bottom-pane-minimize").tap();
      await page.waitForTimeout(100);

      // Scroll slightly so both ordinary and loaded thumbnail file rows are mounted below the folders.
      await page.evaluate(() => {
        document.querySelector("main").scrollTop = 420;
      });
      await expect(page.locator(`tr[data-row-path="${SHORT_FILENAME}"]`)).toBeVisible();
      const thumbImg = page.locator(`tr[data-row-path="${THUMB_FILENAME}"] img.file-icon-thumbnail`);
      await expect(thumbImg).toBeVisible();
      await expect(thumbImg).toHaveAttribute("data-thumbnail-state", "loaded", { timeout: 10000 });

      const metrics = await page.evaluate(({ shortName, thumbName }) => {
        const paneSel = document.getElementById("bottom-pane-mode");
        const ordinaryRow = document.querySelector(`tr[data-row-path="${CSS.escape(shortName)}"]`);
        const thumbRow = document.querySelector(`tr[data-row-path="${CSS.escape(thumbName)}"]`);
        const entryName = ordinaryRow ? ordinaryRow.querySelector(".entry-name") : null;
        const typeCell = ordinaryRow ? ordinaryRow.querySelector("td:nth-child(2)") : null;
        const main = document.querySelector("main");
        const mainRect = main.getBoundingClientRect();
        const rows = Array.from(document.querySelectorAll('tr[data-browse-row-id]'));
        const visibleRows = rows.filter((tr) => {
          const r = tr.getBoundingClientRect();
          return r.height > 0 && r.bottom > mainRect.top && r.top < mainRect.bottom;
        });
        const headCells = Array.from(document.querySelectorAll(".browse-head-table thead th")).map((th) =>
          Math.round(th.getBoundingClientRect().width),
        );
        const bodyCells = ordinaryRow
          ? Array.from(ordinaryRow.querySelectorAll("td")).map((td) => Math.round(td.getBoundingClientRect().width))
          : [];
        return {
          paneFontPx: parseFloat(getComputedStyle(paneSel).fontSize),
          entryFontPx: entryName ? parseFloat(getComputedStyle(entryName).fontSize) : 0,
          cellFontPx: typeCell ? parseFloat(getComputedStyle(typeCell).fontSize) : 0,
          ordinaryHeight: ordinaryRow ? ordinaryRow.getBoundingClientRect().height : 0,
          thumbHeight: thumbRow ? thumbRow.getBoundingClientRect().height : 0,
          visibleRowCount: visibleRows.length,
          headCells,
          bodyCells,
        };
      }, { shortName: SHORT_FILENAME, thumbName: THUMB_FILENAME });

      // Browse text size closely matches bottom pane selector (~12px, within 1px).
      expect(Math.abs(metrics.entryFontPx - metrics.paneFontPx)).toBeLessThanOrEqual(1);
      expect(Math.abs(metrics.cellFontPx - metrics.paneFontPx)).toBeLessThanOrEqual(1);
      // Compact uniform row height (30-35px) for both ordinary and loaded thumbnail rows (unconditional).
      expect(metrics.ordinaryHeight).toBeGreaterThanOrEqual(29);
      expect(metrics.ordinaryHeight).toBeLessThanOrEqual(35);
      expect(metrics.thumbHeight, "loaded thumbnail row must be measured").toBeGreaterThanOrEqual(29);
      expect(Math.abs(metrics.thumbHeight - metrics.ordinaryHeight)).toBeLessThanOrEqual(1.5);
      // Header and body column widths stay aligned.
      expect(metrics.bodyCells.length).toBe(metrics.headCells.length);
      for (let i = 0; i < metrics.headCells.length; i += 1) {
        expect(Math.abs(metrics.bodyCells[i] - metrics.headCells[i])).toBeLessThanOrEqual(2);
      }
      // Higher density fits >= 12 rows in minimized-pane mobile viewport (baseline 49px fit ~9).
      expect(metrics.visibleRowCount).toBeGreaterThanOrEqual(12);

      // Scroll virtualized list all the way to the bottom -> last row is mounted and visible without cutoff.
      await page.evaluate(() => {
        const main = document.querySelector("main");
        main.scrollTop = main.scrollHeight;
      });
      const lastRow = page.locator(`tr[data-row-path="${LAST_FILENAME}"]`);
      await expect(lastRow).toBeVisible();
      // Wait for bottom window to settle and verify the final sorted item is visible in viewport.
      // Read row count and visible range together so an in-place multi-backend merge
      // (e.g. gdrive-only.txt arriving) cannot race a stale pre-captured totalRows.
      await expect.poll(async () => {
        return await page.evaluate(() => {
          const total = Number(document.body.getAttribute("data-browse-row-count") || "0");
          const range = document.body.getAttribute("data-browse-visible-range") || "0:0";
          const end = Number(range.split(":")[1] || "0");
          return total > 0 && end === total;
        });
      }).toBe(true);
      const bottomCheck = await page.evaluate(() => {
        const main = document.querySelector("main");
        const mainRect = main.getBoundingClientRect();
        const mounted = Array.from(document.querySelectorAll('tr[data-browse-row-id]:not([hidden])'));
        const last = mounted[mounted.length - 1];
        const lastRect = last ? last.getBoundingClientRect() : null;
        return {
          mountedCount: mounted.length,
          lastVisible: !!(lastRect && lastRect.top >= mainRect.top - 1 && lastRect.bottom <= mainRect.bottom + 2),
          hasOverlap: mounted.some((tr, idx) => {
            if (idx === 0) return false;
            return tr.getBoundingClientRect().top < mounted[idx - 1].getBoundingClientRect().bottom - 1;
          }),
        };
      });
      expect(bottomCheck.mountedCount).toBeGreaterThan(0);
      expect(bottomCheck.lastVisible).toBe(true);
      expect(bottomCheck.hasOverlap).toBe(false);

      // Mobile right-side fast-scrollbar dragger appears on virtualized folders and scrubs with preview bubble.
      const touchRail = page.locator("#browse-touch-scrollbar");
      await expect(touchRail).toBeVisible();
      const railBox = await touchRail.boundingBox();
      expect(railBox && railBox.height).toBeGreaterThan(80);
      const dragX = railBox.x + railBox.width / 2;
      const startY = railBox.y + railBox.height * 0.85;
      const midY = railBox.y + railBox.height * 0.4;
      await page.mouse.move(dragX, startY);
      await page.mouse.down();
      await page.mouse.move(dragX, midY, { steps: 6 });
      await expect(page.locator("body")).toHaveAttribute("data-browse-scroll-preview", "visible");
      const previewState = await page.evaluate(() => {
        const main = document.querySelector("main");
        const preview = document.getElementById("browse-scroll-preview");
        return {
          scrollTop: main ? main.scrollTop : 0,
          maxScrollTop: main ? main.scrollHeight - main.clientHeight : 0,
          indexText: (document.getElementById("browse-scroll-preview-index") || {}).textContent || "",
          nameText: (document.getElementById("browse-scroll-preview-name") || {}).textContent || "",
          visible: !!(preview && !preview.classList.contains("hidden")),
        };
      });
      expect(previewState.visible).toBe(true);
      expect(previewState.indexText).toMatch(/\d+\s*\/\s*\d+/);
      expect(previewState.nameText.length).toBeGreaterThan(0);
      expect(previewState.scrollTop).toBeGreaterThan(100);
      expect(previewState.scrollTop).toBeLessThan(previewState.maxScrollTop - 100);
      await page.mouse.up();
      await expect(page.locator("body")).toHaveAttribute("data-browse-scroll-preview", "hidden", { timeout: 3000 });

      // Verify real non-zero scroll restore across navigation + Back:
      // scroll to ~260px so Sub_10 is visible inside the viewport, tap into Sub_10, then goBack().
      await page.evaluate(() => {
        document.querySelector("main").scrollTop = 260;
      });
      const sub10Link = page.locator('tr[data-row-path="Sub_10"] a.name');
      await expect(sub10Link).toBeVisible();
      const scrollBeforeNav = await page.evaluate(() => document.querySelector("main").scrollTop);
      expect(scrollBeforeNav).toBeGreaterThanOrEqual(200);
      await sub10Link.tap();
      await expect(page).toHaveURL(/path=Sub_10/);
      await expect(page.locator('tr[data-row-path="Sub_10/child.txt"]')).toBeVisible();
      await page.goBack();
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await expect.poll(async () => page.evaluate(() => document.querySelector("main").scrollTop)).toBeGreaterThanOrEqual(
        scrollBeforeNav - 35,
      );
      const restoredScrollTop = await page.evaluate(() => document.querySelector("main").scrollTop);
      expect(Math.abs(restoredScrollTop - scrollBeforeNav)).toBeLessThanOrEqual(35);
      await expect(page.locator('tr[data-row-path="Sub_10"]')).toBeVisible();

      // Desktop size check (1280x800): compact density & font parity also hold on desktop.
      await page.setViewportSize({ width: 1280, height: 800 });
      await page.waitForTimeout(100);
      const desktopHeight = await page.evaluate(() => {
        const first = document.querySelector('tr[data-browse-row-id]:not([hidden])');
        return first ? first.getBoundingClientRect().height : 0;
      });
      expect(desktopHeight).toBeGreaterThanOrEqual(29);
      expect(desktopHeight).toBeLessThanOrEqual(35);
    } finally {
      await context.close().catch(() => {});
    }
  });
});

test("Part C: horizontal touch swipe scrolls clipped Korean name & narrow cells without triggering links or leaking recycled offsets", async ({ browser, browserName }, testInfo) => {
  await withTempFixtureServer("cell-scroll", buildDualCloudFixture(), async () => {
    const context = await browser.newContext({
      viewport: { width: 390, height: 664 },
      isMobile: true,
      hasTouch: true,
      deviceScaleFactor: 3,
    });
    const page = await context.newPage();
    try {
      await page.goto(baseURL + "/");
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await page.locator("#bottom-pane-minimize").tap();
      await page.waitForTimeout(100);

      // Scroll slightly below the 14 folders so the Korean file row is mounted in view.
      await page.evaluate(() => {
        document.querySelector("main").scrollTop = 440;
      });
      await page.waitForTimeout(80);

      let navigations = 0;
      const fileRequests = [];
      page.on("framenavigated", (frame) => {
        if (frame === page.mainFrame()) navigations += 1;
      });
      page.on("request", (req) => {
        if (req.url().includes("/file?") || req.url().includes("/download?")) {
          fileRequests.push(req.url());
        }
      });

      const koreanRow = page.locator(`tr[data-row-path="${LONG_KOREAN_FILENAME}"]`);
      await expect(koreanRow).toBeVisible();

      // Capture baseline column & header geometry before swiping.
      const beforeLayout = await page.evaluate((rowPath) => {
        const row = document.querySelector(`tr[data-row-path="${CSS.escape(rowPath)}"]`);
        const nameScroller = row.querySelector("td.col-name .browse-cell-scroll");
        const viewScroller = row.querySelector("td.view-actions .browse-cell-scroll");
        const statusScroller = row.querySelector("td.col-status .browse-cell-scroll");
        const headRects = Array.from(document.querySelectorAll(".browse-head-table thead th")).map((th) => {
          const r = th.getBoundingClientRect();
          return { l: Math.round(r.left), w: Math.round(r.width) };
        });
        const nameRect = nameScroller ? nameScroller.getBoundingClientRect() : null;
        const viewRect = viewScroller ? viewScroller.getBoundingClientRect() : null;
        const statusRect = statusScroller ? statusScroller.getBoundingClientRect() : null;
        return {
          hasNameScroller: !!nameScroller,
          hasViewScroller: !!viewScroller,
          hasStatusScroller: !!statusScroller,
          nameScrollWidth: nameScroller ? nameScroller.scrollWidth : 0,
          nameClientWidth: nameScroller ? nameScroller.clientWidth : 0,
          nameScrollLeft: nameScroller ? nameScroller.scrollLeft : 0,
          nameRect: nameRect ? { x: nameRect.left, y: nameRect.top, w: nameRect.width, h: nameRect.height } : null,
          viewScrollWidth: viewScroller ? viewScroller.scrollWidth : 0,
          viewClientWidth: viewScroller ? viewScroller.clientWidth : 0,
          viewRect: viewRect ? { x: viewRect.left, y: viewRect.top, w: viewRect.width, h: viewRect.height } : null,
          statusScrollWidth: statusScroller ? statusScroller.scrollWidth : 0,
          statusClientWidth: statusScroller ? statusScroller.clientWidth : 0,
          statusRect: statusRect ? { x: statusRect.left, y: statusRect.top, w: statusRect.width, h: statusRect.height } : null,
          headRects,
        };
      }, LONG_KOREAN_FILENAME);

      expect(beforeLayout.hasNameScroller, "name cell must have .browse-cell-scroll").toBe(true);
      expect(beforeLayout.hasViewScroller, "view-actions cell must have .browse-cell-scroll").toBe(true);
      expect(beforeLayout.hasStatusScroller, "status cell must have .browse-cell-scroll").toBe(true);
      expect(beforeLayout.nameScrollWidth).toBeGreaterThan(beforeLayout.nameClientWidth + 40);

      // 1. Real horizontal touch swipe left on clipped Korean filename cell (Chromium CDP touch;
      // WebKit keyboard ArrowRight recorded explicitly via test annotation).
      const swipeY = beforeLayout.nameRect.y + beforeLayout.nameRect.h / 2;
      const startX = beforeLayout.nameRect.x + Math.max(10, beforeLayout.nameRect.w - 10);
      const endX = beforeLayout.nameRect.x + 8;
      const horizMode = await performTouchSwipe(page, browserName, startX, swipeY, endX, swipeY, 12);
      testInfo.annotations.push({
        type: "horizontal-scroll-input",
        description: `${browserName}: ${horizMode}`,
      });
      // Second swipe to scroll further toward trailing text if name is very long.
      await performTouchSwipe(page, browserName, startX, swipeY, endX, swipeY, 12);

      const afterNameSwipe = await page.evaluate((rowPath) => {
        const row = document.querySelector(`tr[data-row-path="${CSS.escape(rowPath)}"]`);
        const nameScroller = row.querySelector("td.col-name .browse-cell-scroll");
        const entryName = row.querySelector("td.col-name .entry-name");
        const scRect = nameScroller.getBoundingClientRect();
        const textNode = entryName.firstChild;
        const range = document.createRange();
        const len = textNode.textContent.length;
        range.setStart(textNode, Math.max(0, len - 4));
        range.setEnd(textNode, len);
        const tailRect = range.getBoundingClientRect();
        const headRects = Array.from(document.querySelectorAll(".browse-head-table thead th")).map((th) => {
          const r = th.getBoundingClientRect();
          return { l: Math.round(r.left), w: Math.round(r.width) };
        });
        return {
          scrollLeft: nameScroller.scrollLeft,
          maxScroll: nameScroller.scrollWidth - nameScroller.clientWidth,
          tailRight: tailRect.right,
          tailLeft: tailRect.left,
          cellLeft: scRect.left,
          cellRight: scRect.right,
          headRects,
        };
      }, LONG_KOREAN_FILENAME);

      expect(afterNameSwipe.scrollLeft, "Korean filename cell scrollLeft must move on touch swipe").toBeGreaterThan(20);
      // Header columns must stay completely stable (no table shift).
      expect(afterNameSwipe.headRects).toEqual(beforeLayout.headRects);
      // Swipe MUST NOT trigger navigation or file preview fetch!
      expect(navigations).toBe(0);
      expect(fileRequests).toEqual([]);

      // Swipe again until trailing text ("_v2.mp4") is visible inside the cell.
      for (let attempt = 0; attempt < 14; attempt += 1) {
        const done = await page.evaluate((rowPath) => {
          const row = document.querySelector(`tr[data-row-path="${CSS.escape(rowPath)}"]`);
          const sc = row.querySelector("td.col-name .browse-cell-scroll");
          return sc.scrollLeft >= sc.scrollWidth - sc.clientWidth - 1;
        }, LONG_KOREAN_FILENAME);
        if (done) break;
        await performTouchSwipe(page, browserName, startX, swipeY, endX, swipeY, 10);
      }
      const tailVisible = await page.evaluate((rowPath) => {
        const row = document.querySelector(`tr[data-row-path="${CSS.escape(rowPath)}"]`);
        const sc = row.querySelector("td.col-name .browse-cell-scroll");
        const textNode = row.querySelector("td.col-name .entry-name").firstChild;
        const range = document.createRange();
        const len = textNode.textContent.length;
        range.setStart(textNode, Math.max(0, len - 6));
        range.setEnd(textNode, len);
        const tailRect = range.getBoundingClientRect();
        const scRect = sc.getBoundingClientRect();
        return {
          tailLeft: tailRect.left,
          tailRight: tailRect.right,
          scLeft: scRect.left,
          scRight: scRect.right,
        };
      }, LONG_KOREAN_FILENAME);
      expect(tailVisible.tailLeft).toBeGreaterThanOrEqual(tailVisible.scLeft - 3);
      expect(tailVisible.tailRight).toBeLessThanOrEqual(tailVisible.scRight + 3);
      expect(navigations).toBe(0);
      expect(fileRequests).toEqual([]);

      // 2. Narrow View cell MUST overflow at 390px and scroll on swipe without triggering Preview or Download!
      expect(beforeLayout.viewScrollWidth, "narrow view-actions cell must overflow at 390px").toBeGreaterThan(
        beforeLayout.viewClientWidth + 2,
      );
      const vY = beforeLayout.viewRect.y + beforeLayout.viewRect.h / 2;
      const vStartX = beforeLayout.viewRect.x + Math.max(6, beforeLayout.viewRect.w - 4);
      const vEndX = beforeLayout.viewRect.x + 2;
      await performTouchSwipe(page, browserName, vStartX, vY, vEndX, vY, 10);
      const viewAfter = await page.evaluate((rowPath) => {
        const row = document.querySelector(`tr[data-row-path="${CSS.escape(rowPath)}"]`);
        const sc = row.querySelector("td.view-actions .browse-cell-scroll");
        return sc.scrollLeft;
      }, LONG_KOREAN_FILENAME);
      expect(viewAfter, "narrow view-actions cell scrollLeft must move on swipe").toBeGreaterThan(0);
      expect(navigations).toBe(0);
      expect(fileRequests).toEqual([]);

      // 3. Routine /folder-info polling (SlowFolder settles after ~2.2s) MUST NOT reset the scrolled cell!
      const scrollBeforePollSettle = await page.evaluate((rowPath) => {
        const row = document.querySelector(`tr[data-row-path="${CSS.escape(rowPath)}"]`);
        return row.querySelector("td.col-name .browse-cell-scroll").scrollLeft;
      }, LONG_KOREAN_FILENAME);
      await page.waitForTimeout(2500);
      const scrollAfterPollSettle = await page.evaluate((rowPath) => {
        const row = document.querySelector(`tr[data-row-path="${CSS.escape(rowPath)}"]`);
        return row.querySelector("td.col-name .browse-cell-scroll").scrollLeft;
      }, LONG_KOREAN_FILENAME);
      expect(scrollAfterPollSettle).toBe(scrollBeforePollSettle);

      // 4. Vertical touch swipe on a cell still scrolls <main> vertically (Chromium CDP touch),
      // and recycled rows reset scrollLeft to 0!
      const mainTopBefore = await page.evaluate(() => document.querySelector("main").scrollTop);
      const vertMode = await performTouchSwipe(page, browserName, 120, 420, 120, 180, 12);
      testInfo.annotations.push({
        type: "vertical-scroll-input",
        description: `${browserName}: ${vertMode}`,
      });
      if (vertMode === "cdp-touch") {
        const mainTopAfter = await page.evaluate(() => document.querySelector("main").scrollTop);
        expect(mainTopAfter, "vertical touch swipe must still scroll <main>").toBeGreaterThan(mainTopBefore + 40);
      }

      // Scroll all the way to the bottom so pooled <tr> nodes are recycled to different rows.
      await page.evaluate(() => {
        const main = document.querySelector("main");
        main.scrollTop = main.scrollHeight;
      });
      await expect(page.locator(`tr[data-row-path="${LAST_FILENAME}"]`)).toBeVisible();
      const recycledCheck = await page.evaluate(() => {
        const mounted = Array.from(document.querySelectorAll('tr[data-browse-row-id]:not([hidden])'));
        const nonZeroOffsets = [];
        mounted.forEach((tr) => {
          tr.querySelectorAll(".browse-cell-scroll").forEach((sc) => {
            if (sc.scrollLeft > 0) {
              nonZeroOffsets.push({ path: tr.getAttribute("data-row-path"), scrollLeft: sc.scrollLeft });
            }
          });
        });
        return { nonZeroOffsets };
      });
      expect(recycledCheck.nonZeroOffsets, "recycled virtual rows must not inherit stale scrollLeft").toEqual([]);

      // 5. Verify short name does not overflow, and deliberate tap AFTER swiping still works.
      await page.evaluate(() => {
        document.querySelector("main").scrollTop = 440;
      });
      await expect(page.locator(`tr[data-row-path="${SHORT_FILENAME}"]`)).toBeVisible();
      const shortScrollable = await page.evaluate((shortName) => {
        const shortRow = document.querySelector(`tr[data-row-path="${CSS.escape(shortName)}"]`);
        const shortSc = shortRow ? shortRow.querySelector("td.col-name .browse-cell-scroll") : null;
        return shortSc ? shortSc.scrollWidth - shortSc.clientWidth : 999;
      }, SHORT_FILENAME);
      expect(shortScrollable, "short name should not overflow needlessly").toBeLessThanOrEqual(2);
      await page.evaluate(() => {
        document.querySelector("main").scrollTop = 0;
      });
      await expect(page.locator('tr[data-row-path="Projects"] a.name')).toBeVisible();
      await page.locator('tr[data-row-path="Projects"] a.name').tap();
      await expect(page).toHaveURL(/path=Projects/);
      await expect(page.locator('tr[data-row-path="Projects/alpha.txt"]')).toBeVisible();

      // 6. Keyboard horizontal scroll works on overflowed cells without mouse/touch.
      await page.goBack();
      await expect(page).not.toHaveURL(/path=Projects/);
      await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
      await page.evaluate(() => {
        document.querySelector("main").scrollTop = 440;
      });
      const koreanLink = page.locator(`tr[data-row-path="${LONG_KOREAN_FILENAME}"] a.name`);
      await expect(koreanLink).toBeVisible();
      await expect.poll(async () => {
        await koreanLink.focus();
        await page.keyboard.press("ArrowRight");
        return await page.evaluate((rowPath) => {
          const row = document.querySelector(`tr[data-row-path="${CSS.escape(rowPath)}"]`);
          const sc = row ? row.querySelector("td.col-name .browse-cell-scroll") : null;
          return sc ? sc.scrollLeft : 0;
        }, LONG_KOREAN_FILENAME);
      }, { message: "keyboard ArrowRight must scroll overflowed cell" }).toBeGreaterThan(0);
    } finally {
      await context.close().catch(() => {});
    }
  });
});
