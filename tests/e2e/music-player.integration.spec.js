const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8012 + workerPortOffset);
process.env.DROPBOX_BROWSER_E2E_FIXTURE = path.join(
  __dirname,
  "fixtures",
  "music_player_generated_fixture.py",
);
process.env.DROPBOX_BROWSER_E2E_MUSIC_LIBRARY_POLL_DELAY_MS = "100";

const { startIntegrationServer, stopIntegrationServer } = require("./support/integration_server");

const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;

let server = null;

test.describe.configure({ mode: "serial", timeout: 60000 });

test.use({ baseURL });

async function openMusicPlayer(page) {
  await page.goto("/?path=music");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.locator("#bottom-pane-mode").selectOption("music-player");
  await expect(page.locator("#music-player-pane")).toBeVisible();
  await expect(page.locator("#music-player-pane")).toHaveAttribute("data-player-ready", "library");
}

async function loadCompleteLibrary(page) {
  await page.locator("#music-library-load").click();
  await expect
    .poll(async () => page.locator("#music-player-status").innerText(), { timeout: 15000 })
    .toMatch(/Loaded 4 songs? and 1 folders?\./);
  await expect(page.locator("#music-library-load")).toBeEnabled({ timeout: 5000 });
}

function songRow(page, name) {
  return page
    .locator("#music-library-tree .music-tree-row.music-tree-song")
    .filter({ hasText: name })
    .first();
}

function folderRow(page, name) {
  return page
    .locator("#music-library-tree .music-tree-row.music-tree-folder")
    .filter({ hasText: name })
    .first();
}

async function expandFolder(page, name) {
  const row = folderRow(page, name);
  await expect(row).toBeVisible();
  if ((await row.getAttribute("aria-expanded")) === "false") {
    await row.locator(".music-tree-toggle").click();
  }
  await expect(row).toHaveAttribute("aria-expanded", "true");
}

async function visibleSongNames(page) {
  return (await page.locator("#music-library-tree .music-tree-song .music-tree-name").allTextContents())
    .map((name) => name.trim())
    .filter(Boolean);
}

async function playlistEntryNames(page) {
  const rows = page.locator("#music-playlist-list .music-playlist-entry");
  const count = await rows.count();
  const names = [];
  for (let i = 0; i < count; i += 1) {
    names.push((await rows.nth(i).locator(".music-playlist-filename-cell").innerText()).trim());
  }
  return names;
}

async function addSelectedSongsViaContextMenu(page) {
  const selected = page.locator("#music-library-tree .music-tree-row[aria-selected='true']").first();
  await selected.click({ button: "right" });
  const menu = page.locator("#music-library-context-menu");
  await expect(menu).toBeVisible();
  await menu.locator('[data-action="add-selected"]').click();
  await expect(menu).toBeHidden();
}

async function waitForCurrentPlaylistSong(page, filename) {
  await expect
    .poll(async () => {
      const current = page.locator("#music-playlist-list .music-playlist-entry.current");
      if ((await current.count()) === 0) return "";
      return (await current.locator(".music-playlist-filename-cell").innerText()).trim();
    }, { timeout: 10000 })
    .toBe(filename);
}

async function waitForPlaying(page) {
  await expect
    .poll(async () => {
      return page.evaluate(() => {
        const audio = document.getElementById("music-audio");
        const play = document.getElementById("music-play");
        if (!audio || !play) return null;
        return {
          paused: audio.paused,
          readyState: audio.readyState,
          playState: play.getAttribute("data-state") || "play",
          hasSrc: Boolean(audio.currentSrc || audio.src),
        };
      });
    }, { timeout: 10000 })
    .toMatchObject({
      paused: false,
      playState: "pause",
      hasSrc: true,
    });
}

async function waitForPaused(page) {
  await expect
    .poll(async () => {
      return page.evaluate(() => {
        const audio = document.getElementById("music-audio");
        const play = document.getElementById("music-play");
        if (!audio || !play) return null;
        return {
          paused: audio.paused,
          playState: play.getAttribute("data-state") || "play",
        };
      });
    }, { timeout: 10000 })
    .toMatchObject({
      paused: true,
      playState: "play",
    });
}

async function audioSnapshot(page) {
  return page.evaluate(() => {
    const audio = document.getElementById("music-audio");
    if (!audio) return null;
    return {
      paused: audio.paused,
      currentTime: audio.currentTime,
      duration: audio.duration,
      volume: audio.volume,
      src: audio.currentSrc || audio.src || "",
    };
  });
}

async function waveformCanvasSnapshot(page) {
  return page.evaluate(() => {
    const canvas = document.getElementById("music-waveform-canvas");
    if (!canvas || !canvas.width || !canvas.height) return null;
    const context = canvas.getContext("2d");
    if (!context) return null;
    const data = context.getImageData(0, 0, canvas.width, canvas.height).data;
    let hash = 0;
    let nonBackgroundPixels = 0;
    for (let index = 0; index < data.length; index += 4) {
      const red = data[index];
      const green = data[index + 1];
      const blue = data[index + 2];
      if (red !== 11 || green !== 18 || blue !== 32) nonBackgroundPixels += 1;
      hash = ((hash * 31) + red + green * 3 + blue * 7) >>> 0;
    }
    return { width: canvas.width, height: canvas.height, hash, nonBackgroundPixels };
  });
}

async function resetAudioPosition(page) {
  await page.evaluate(() => {
    const audio = document.getElementById("music-audio");
    if (!audio) return;
    audio.pause();
    audio.currentTime = 0;
    audio.dispatchEvent(new Event("timeupdate"));
  });
  await page.waitForTimeout(100);
}

async function startWaveformStatusHistory(page) {
  await page.evaluate(() => {
    const status = document.getElementById("music-waveform-status");
    window.__musicWaveformStatusHistory = [];
    if (!status || typeof MutationObserver !== "function") return;
    const observer = new MutationObserver(() => {
      window.__musicWaveformStatusHistory.push(status.textContent || "");
    });
    observer.observe(status, { childList: true, characterData: true, subtree: true });
    window.__musicWaveformStatusObserver = observer;
  });
}

function waveformFetchRequests(requests) {
  return requests.filter((request) => {
    const headers = request.headers();
    return request.resourceType() === "fetch" &&
      request.method() === "GET" &&
      new URL(request.url()).pathname === "/file" &&
      !headers.range;
  });
}

async function clearMusicSettings(page) {
  await page.evaluate(() => {
    const keys = [];
    for (let i = 0; i < localStorage.length; i += 1) {
      const key = localStorage.key(i);
      if (key && key.startsWith("dropbox-browser.music-")) keys.push(key);
    }
    keys.forEach((key) => localStorage.removeItem(key));
  });
}

async function mediaToolbarLayoutSnapshot(page, panePrefix) {
  return page.evaluate((prefix) => {
    const selectors = [
      `#${prefix}-library-pane .music-library-header`,
      `#${prefix}-playlist-pane .music-playlist-toolbar-primary`,
      `#${prefix}-playlist-controls`,
    ];
    function rectFor(element) {
      const rect = element.getBoundingClientRect();
      return {left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom};
    }
    function intersects(left, right) {
      return left.left < right.right - 0.5 && right.left < left.right - 0.5 &&
        left.top < right.bottom - 0.5 && right.top < left.bottom - 0.5;
    }
    return selectors.map((selector) => {
      const container = document.querySelector(selector);
      if (!container) return {selector, missing: true};
      const containerRect = rectFor(container);
      const children = Array.from(container.children)
        .filter((element) => getComputedStyle(element).display !== "none")
        .map(rectFor);
      const buttons = Array.from(container.querySelectorAll("button"))
        .filter((element) => getComputedStyle(element).display !== "none")
        .map(rectFor);
      const overlaps = (rects) => rects.some((left, index) =>
        rects.slice(index + 1).some((right) => intersects(left, right)));
      const buttonNodes = Array.from(container.querySelectorAll("button"))
        .filter((element) => getComputedStyle(element).display !== "none");
      return {
        selector,
        missing: false,
        clientWidth: container.clientWidth,
        scrollWidth: container.scrollWidth,
        overflowX: getComputedStyle(container).overflowX,
        flexWrap: getComputedStyle(container).flexWrap,
        childrenOverlap: overlaps(children),
        buttonsOverlap: overlaps(buttons),
        buttonsClipped: buttonNodes.some((element) => element.scrollWidth > element.clientWidth + 1),
        buttonFlexShrink: buttonNodes.some((element) => getComputedStyle(element).flexShrink !== "0"),
        buttonOutside: buttons.some((rect) =>
          rect.left < containerRect.left - 0.5 || rect.right > containerRect.right + 0.5),
      };
    });
  }, panePrefix);
}

test("narrow music layouts: toolbars wrap, playlist and library stay usable, shared scrollbar styles apply", async ({ page }) => {
  // Dedup (e2e-dedup-faster): five standalone narrow-layout tests each
  // paid a full page load for read-only layout snapshots at two
  // viewports. They now run as sequential phases on one page; every
  // original assertion is kept verbatim inside its phase block.
  // Phase: narrow music toolbars wrap without clipping or overlap
  {
  await page.setViewportSize({width: 700, height: 700});
  await openMusicPlayer(page);

  const snapshots = await mediaToolbarLayoutSnapshot(page, "music");
  const library = snapshots[0];
  const playlistRows = snapshots.slice(1);
  expect(snapshots.every((snapshot) => !snapshot.missing)).toBe(true);
  expect(library.scrollWidth).toBeLessThanOrEqual(library.clientWidth + 1);
  expect(library.buttonOutside).toBe(false);
  expect(snapshots.every((snapshot) => !snapshot.childrenOverlap)).toBe(true);
  expect(snapshots.every((snapshot) => !snapshot.buttonsOverlap)).toBe(true);
  expect(playlistRows.every((snapshot) => snapshot.overflowX === "auto")).toBe(true);
  expect(playlistRows.every((snapshot) => snapshot.flexWrap === "nowrap")).toBe(true);
  expect(playlistRows.every((snapshot) => !snapshot.buttonsClipped)).toBe(true);
  expect(playlistRows.every((snapshot) => !snapshot.buttonFlexShrink)).toBe(true);
  expect(snapshots[2].scrollWidth).toBeGreaterThan(snapshots[2].clientWidth);
  }
  // Phase: very narrow playlist keeps its list visible while action strips stay usable
  {
  // The narrow layout is latched at page load, so re-open at 374px
  // (the standalone test loaded directly at this width).
  await page.setViewportSize({width: 374, height: 749});
  await openMusicPlayer(page);

  const snapshot = await page.evaluate(() => {
    const selectors = {
      pane: "#music-playlist-pane",
      primary: ".music-playlist-toolbar-primary",
      secondary: "#music-playlist-controls",
      table: "#music-playlist-table",
      list: "#music-playlist-list",
    };
    const boxes = {};
    Object.keys(selectors).forEach((key) => {
      const element = document.querySelector(selectors[key]);
      const rect = element.getBoundingClientRect();
      boxes[key] = {
        top: rect.top,
        bottom: rect.bottom,
        height: rect.height,
        width: rect.width,
      };
    });
    return {
      boxes,
      primaryStrip: (() => {
        const element = document.querySelector(selectors.primary);
        const button = element.querySelector("button");
        return {
          clientWidth: element.clientWidth,
          scrollWidth: element.scrollWidth,
          overflowX: getComputedStyle(element).overflowX,
          flexWrap: getComputedStyle(element).flexWrap,
          buttonWidth: button.getBoundingClientRect().width,
          buttonClipped: button.scrollWidth > button.clientWidth + 1,
        };
      })(),
      secondaryStrip: (() => {
        const element = document.querySelector(selectors.secondary);
        const buttons = Array.from(element.querySelectorAll("button"));
        return {
          clientWidth: element.clientWidth,
          scrollWidth: element.scrollWidth,
          overflowX: getComputedStyle(element).overflowX,
          flexWrap: getComputedStyle(element).flexWrap,
          labels: buttons.map((button) => button.textContent.trim()),
          buttonWidths: buttons.map((button) => button.getBoundingClientRect().width),
          buttonsClipped: buttons.some((button) => button.scrollWidth > button.clientWidth + 1),
        };
      })(),
    };
  });
  expect(snapshot.boxes.list.height).toBeGreaterThan(100);
  expect(snapshot.boxes.list.top).toBeGreaterThanOrEqual(snapshot.boxes.table.top);
  expect(snapshot.boxes.secondary.bottom).toBeLessThanOrEqual(snapshot.boxes.table.top + 0.5);
  expect(snapshot.primaryStrip.overflowX).toBe("auto");
  expect(snapshot.primaryStrip.flexWrap).toBe("nowrap");
  expect(snapshot.primaryStrip.scrollWidth).toBeGreaterThan(snapshot.primaryStrip.clientWidth);
  expect(snapshot.primaryStrip.buttonClipped).toBe(false);
  expect(snapshot.primaryStrip.buttonWidth).toBeGreaterThan(40);
  expect(snapshot.secondaryStrip.overflowX).toBe("auto");
  expect(snapshot.secondaryStrip.flexWrap).toBe("nowrap");
  expect(snapshot.secondaryStrip.scrollWidth).toBeGreaterThan(snapshot.secondaryStrip.clientWidth);
  expect(snapshot.secondaryStrip.buttonsClipped).toBe(false);
  expect(snapshot.secondaryStrip.labels).toEqual([
    "Save", "Playlists", "Rename", "Import", "Export", "Sync Pull", "Sync Push",
  ]);
  }
  // Phase: narrow music library keeps rows horizontally scrollable with the player scrollbar style
  {
  await loadCompleteLibrary(page);

  const snapshot = await page.evaluate(() => {
    const tree = document.querySelector("#music-library-tree");
    const name = tree.querySelector(".music-tree-song .music-tree-name");
    name.textContent += " - " + "A deliberately long song title ".repeat(12);
    const scrollbar = getComputedStyle(tree, "::-webkit-scrollbar");
    const thumb = getComputedStyle(tree, "::-webkit-scrollbar-thumb");
    return {
      clientWidth: tree.clientWidth,
      scrollWidth: tree.scrollWidth,
      scrollbarHeight: scrollbar.height,
      thumbBackground: thumb.backgroundImage,
    };
  });
  expect(snapshot.scrollWidth).toBeGreaterThan(snapshot.clientWidth);
  expect(snapshot.scrollbarHeight).toBe("12px");
  expect(snapshot.thumbBackground).toContain("linear-gradient");
  }
  // Phase: very narrow music library keeps controls in one styled scroll strip
  {

  const snapshot = await page.evaluate(() => {
    const toolbar = document.querySelector(".music-library-toolbar");
    const sortControls = document.querySelector(".music-library-sort-controls");
    const scrollbar = getComputedStyle(toolbar, "::-webkit-scrollbar");
    const thumb = getComputedStyle(toolbar, "::-webkit-scrollbar-thumb");
    return {
      toolbar: {
        clientWidth: toolbar.clientWidth,
        scrollWidth: toolbar.scrollWidth,
        flexWrap: getComputedStyle(toolbar).flexWrap,
        overflowX: getComputedStyle(toolbar).overflowX,
      },
      sortWrap: getComputedStyle(sortControls).flexWrap,
      scrollbarHeight: scrollbar.height,
      thumbBackground: thumb.backgroundImage,
    };
  });
  expect(snapshot.toolbar.scrollWidth).toBeGreaterThan(snapshot.toolbar.clientWidth);
  expect(snapshot.toolbar.flexWrap).toBe("nowrap");
  expect(snapshot.toolbar.overflowX).toBe("auto");
  expect(snapshot.sortWrap).toBe("nowrap");
  expect(snapshot.scrollbarHeight).toBe("12px");
  expect(snapshot.thumbBackground).toContain("linear-gradient");
  }
  // Phase: music playback controls use the shared scrollbar style when they overflow
  {

  const snapshot = await page.evaluate(() => {
    const pane = document.querySelector("#music-playback-pane");
    pane.style.height = "120px";
    pane.style.minHeight = "0";
    const scrollbar = getComputedStyle(pane, "::-webkit-scrollbar");
    const track = getComputedStyle(pane, "::-webkit-scrollbar-track");
    const thumb = getComputedStyle(pane, "::-webkit-scrollbar-thumb");
    return {
      clientHeight: pane.clientHeight,
      scrollHeight: pane.scrollHeight,
      scrollbarWidth: scrollbar.width,
      scrollbarHeight: scrollbar.height,
      trackBackground: track.backgroundColor,
      thumbBackground: thumb.backgroundImage,
      thumbBorder: thumb.borderTopWidth,
    };
  });
  expect(snapshot.scrollHeight).toBeGreaterThan(snapshot.clientHeight);
  expect(snapshot.scrollbarWidth).toBe("12px");
  expect(snapshot.scrollbarHeight).toBe("12px");
  expect(snapshot.trackBackground).toBe("rgb(22, 32, 51)");
  expect(snapshot.thumbBackground).toContain("linear-gradient");
  expect(snapshot.thumbBorder).toBe("2px");
  }
});

test("narrow music pane dividers resize and persist separately from wide pane sizes", async ({ page }) => {
  await page.setViewportSize({width: 374, height: 749});
  await openMusicPlayer(page);
  await page.evaluate(() => Settings.set("music-pane-widths", [25, 35, 40]));

  async function paneSnapshot() {
    return page.evaluate(() => {
      const rectFor = (selector) => {
        const rect = document.querySelector(selector).getBoundingClientRect();
        return {left: rect.left, top: rect.top, width: rect.width, height: rect.height};
      };
      return {
        library: rectFor("#music-library-pane"),
        playlist: rectFor("#music-playlist-pane"),
        playback: rectFor("#music-playback-pane"),
        libraryPlaylistResizer: rectFor("#music-resizer-library-playlist"),
        playlistPlaybackResizer: rectFor("#music-resizer-playlist-playback"),
        wide: Settings.get("music-pane-widths", null),
        narrowWidths: Settings.get("music-narrow-pane-widths", null),
        narrowHeights: Settings.get("music-narrow-pane-heights", null),
      };
    });
  }

  const before = await paneSnapshot();
  const verticalHandle = await page.locator("#music-resizer-library-playlist").boundingBox();
  expect(verticalHandle).not.toBeNull();
  await page.mouse.move(verticalHandle.x + verticalHandle.width / 2, verticalHandle.y + 100);
  await page.mouse.down();
  await page.mouse.move(verticalHandle.x + verticalHandle.width / 2 + 35, verticalHandle.y + 100);
  await page.mouse.up();
  const afterWidth = await paneSnapshot();
  expect(afterWidth.library.width).toBeGreaterThan(before.library.width + 20);
  expect(afterWidth.playlist.width).toBeLessThan(before.playlist.width - 20);
  expect(afterWidth.wide).toEqual([25, 35, 40]);
  expect(afterWidth.narrowWidths).toHaveLength(2);

  const horizontalHandle = await page.locator("#music-resizer-playlist-playback").boundingBox();
  expect(horizontalHandle).not.toBeNull();
  await page.mouse.move(horizontalHandle.x + 100, horizontalHandle.y + horizontalHandle.height / 2);
  await page.mouse.down();
  await page.mouse.move(horizontalHandle.x + 100, horizontalHandle.y + horizontalHandle.height / 2 + 45);
  await page.mouse.up();
  const afterHeight = await paneSnapshot();
  expect(afterHeight.playback.top).toBeGreaterThan(before.playback.top + 8);
  expect(afterHeight.playback.height).toBeLessThan(before.playback.height - 8);
  expect(afterHeight.narrowHeights).toHaveLength(2);

  await page.reload();
  await openMusicPlayer(page);
  const restored = await paneSnapshot();
  expect(Math.abs(restored.library.width - afterWidth.library.width)).toBeLessThan(2);
  expect(Math.abs(restored.playback.top - afterHeight.playback.top)).toBeLessThan(2);
  expect(restored.wide).toEqual([25, 35, 40]);
});

async function selectedLibrarySongNames(page) {
  return (
    await page
      .locator("#music-library-tree .music-tree-song[aria-selected='true'] .music-tree-name")
      .allTextContents()
  )
    .map((name) => name.trim())
    .filter(Boolean);
}

async function selectedPlaylistEntryNames(page) {
  const rows = page.locator("#music-playlist-list .music-playlist-entry.selected");
  const count = await rows.count();
  const names = [];
  for (let i = 0; i < count; i += 1) {
    names.push((await rows.nth(i).locator(".music-playlist-filename-cell").innerText()).trim());
  }
  return names;
}

async function playlistContextAction(page, songName, action) {
  await page.evaluate(({ name, dataAction }) => {
    const rows = Array.from(document.querySelectorAll("#music-playlist-list .music-playlist-entry"));
    const row = rows.find((entry) => {
      const cell = entry.querySelector(".music-playlist-filename-cell");
      return cell && cell.textContent.trim() === name;
    });
    if (!row) throw new Error("playlist row not found: " + name);
    const rect = row.getBoundingClientRect();
    row.dispatchEvent(new MouseEvent("contextmenu", {
      bubbles: true,
      cancelable: true,
      clientX: rect.left + 12,
      clientY: rect.top + 8,
      button: 2,
    }));
    const button = document.querySelector(`#music-playlist-context-menu [data-action="${dataAction}"]`);
    if (!button) throw new Error("playlist action missing: " + dataAction);
    button.click();
  }, { name: songName, dataAction: action });
}

async function readSettingsKey(page, key, fallback = null) {
  return page.evaluate(({ settingKey, defaultValue }) => {
    if (typeof Settings === "undefined" || !Settings.get) return defaultValue;
    return Settings.get(settingKey, defaultValue);
  }, { settingKey: key, defaultValue: fallback });
}

test.beforeAll(async () => {
  // The generated WAV fixture can be expensive to materialize when the full
  // Playwright project set starts together. Match the integration server's
  // 30-second readiness budget instead of the global 10-second hook timeout.
  test.setTimeout(60000);
  server = await startIntegrationServer();
});

test.afterAll(async () => {
  await stopIntegrationServer(server);
  server = null;
});

test("library loads complete tree, sort, playlist CRUD, and playback", async ({ page }) => {
  await openMusicPlayer(page);
  await expect(page.locator("#music-playlist-list")).toContainText("Playlist is empty.");

  await loadCompleteLibrary(page);

  // --- Library tree + expand nested folder ---
  await expect(songRow(page, "TrackA.wav")).toBeVisible();
  await expect(songRow(page, "TrackB.wav")).toBeVisible();
  await expect(songRow(page, "TrackC.wav")).toBeVisible();
  await expect(folderRow(page, "Side")).toBeVisible();
  await expandFolder(page, "Side");
  await expect(songRow(page, "TrackD.wav")).toBeVisible();

  // Collapse folder hides nested songs again
  await folderRow(page, "Side").locator(".music-tree-toggle").click();
  await expect(folderRow(page, "Side")).toHaveAttribute("aria-expanded", "false");
  await expect(songRow(page, "TrackD.wav")).toHaveCount(0);
  await expandFolder(page, "Side");
  await expect(songRow(page, "TrackD.wav")).toBeVisible();

  // Name sort default among root-visible songs: TrackA, TrackB, TrackC (TrackD hidden until expand)
  expect((await visibleSongNames(page)).filter((name) => name !== "TrackD.wav")).toEqual([
    "TrackA.wav",
    "TrackB.wav",
    "TrackC.wav",
  ]);

  // Date sort (default direction for date is desc): A (Mar) > C (Feb) > B (Jan)
  await page.locator('#music-library-pane [data-library-sort-key="date"]').click();
  await expect
    .poll(async () => {
      return (await visibleSongNames(page)).filter((name) => name !== "TrackD.wav");
    }, { timeout: 3000 })
    .toEqual(["TrackA.wav", "TrackC.wav", "TrackB.wav"]);

  // Restore name asc for stable later steps
  await page.locator('#music-library-pane [data-library-sort-key="name"]').click();
  await expect
    .poll(async () => {
      return (await visibleSongNames(page)).filter((name) => name !== "TrackD.wav");
    }, { timeout: 3000 })
    .toEqual(["TrackA.wav", "TrackB.wav", "TrackC.wav"]);

  // --- Multi-select add + dedupe ---
  await songRow(page, "TrackA.wav").click();
  await songRow(page, "TrackB.wav").click({ modifiers: ["ControlOrMeta"] });
  await addSelectedSongsViaContextMenu(page);
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackA.wav", "TrackB.wav"]);

  // Dedupe: add TrackA again should not grow playlist
  await songRow(page, "TrackA.wav").click();
  await addSelectedSongsViaContextMenu(page);
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 3000 })
    .toEqual(["TrackA.wav", "TrackB.wav"]);
  await expect(page.locator("#music-player-status")).toContainText("No new cached songs to add");

  // Add TrackC via dblclick (also starts playback)
  await songRow(page, "TrackC.wav").dblclick();
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackA.wav", "TrackB.wav", "TrackC.wav"]);
  await waitForCurrentPlaylistSong(page, "TrackC.wav");
  await waitForPlaying(page);

  // Nested TrackD via context add
  await songRow(page, "TrackD.wav").click();
  await addSelectedSongsViaContextMenu(page);
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackA.wav", "TrackB.wav", "TrackC.wav", "TrackD.wav"]);

  // --- Reorder: drag first handle onto last (exact drop index is pointer-sensitive) ---
  const handles = page.locator("#music-playlist-list .music-playlist-drag-handle");
  await expect(handles).toHaveCount(4);
  const orderBeforeDrag = await playlistEntryNames(page);
  await handles.nth(0).dragTo(handles.nth(3));
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .not.toEqual(orderBeforeDrag);
  expect((await playlistEntryNames(page)).slice().sort()).toEqual(orderBeforeDrag.slice().sort());

  // --- Remove via context menu (dispatch avoids post-drag click suppression) ---
  await page.waitForTimeout(400);
  await page.evaluate((name) => {
    const rows = Array.from(document.querySelectorAll("#music-playlist-list .music-playlist-entry"));
    const row = rows.find((entry) => {
      const cell = entry.querySelector(".music-playlist-filename-cell");
      return cell && cell.textContent.trim() === name;
    });
    if (!row) throw new Error("playlist row not found: " + name);
    const rect = row.getBoundingClientRect();
    row.dispatchEvent(new MouseEvent("contextmenu", {
      bubbles: true,
      cancelable: true,
      clientX: rect.left + 12,
      clientY: rect.top + 8,
      button: 2,
    }));
    const removeButton = document.querySelector("#music-playlist-context-menu [data-action=\"remove\"]");
    if (!removeButton) throw new Error("remove action missing");
    removeButton.click();
  }, "TrackD.wav");
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .not.toContain("TrackD.wav");
  expect((await playlistEntryNames(page)).length).toBe(3);

  // Play from playlist dblclick
  await page
    .locator("#music-playlist-list .music-playlist-entry")
    .filter({ hasText: "TrackB.wav" })
    .dblclick();
  await waitForCurrentPlaylistSong(page, "TrackB.wav");
  await waitForPlaying(page);

  // --- Playback: pause / play / next / prev ---
  await page.locator("#music-play").click();
  await waitForPaused(page);
  await page.locator("#music-play").click();
  await waitForPlaying(page);

  await page.locator("#music-next").click();
  await waitForCurrentPlaylistSong(page, "TrackC.wav");
  await waitForPlaying(page);

  await page.locator("#music-prev").click();
  await waitForCurrentPlaylistSong(page, "TrackB.wav");
  await waitForPlaying(page);

  // Volume smoke
  await page.locator("#music-volume-slider").fill("0.35");
  await expect
    .poll(async () => {
      const snap = await audioSnapshot(page);
      return snap && Math.abs(snap.volume - 0.35) < 0.02;
    }, { timeout: 3000 })
    .toBe(true);

  // Seek smoke (slider step is 1 second; wait for metadata to populate max > 0 on slower workers)
  await expect
    .poll(async () => Number((await page.locator("#music-progress-slider").getAttribute("max")) || "0"), {
      timeout: 15000,
    })
    .toBeGreaterThan(0);
  await page.locator("#music-progress-slider").fill("1");
  await expect
    .poll(async () => {
      const snap = await audioSnapshot(page);
      return snap && snap.currentTime >= 0.8;
    }, { timeout: 5000 })
    .toBe(true);

  // Loop on: from last track in linear order, next wraps
  await page.locator("#music-loop-toggle").click();
  await expect(page.locator("#music-loop-toggle")).toHaveAttribute("aria-pressed", "true");
  // Playlist order after earlier drag/remove is non-fixed; play last row then next.
  const namesBeforeLoop = await playlistEntryNames(page);
  const lastName = namesBeforeLoop[namesBeforeLoop.length - 1];
  await page
    .locator("#music-playlist-list .music-playlist-entry")
    .filter({ hasText: lastName })
    .dblclick();
  await waitForCurrentPlaylistSong(page, lastName);
  await page.locator("#music-next").click();
  await waitForCurrentPlaylistSong(page, namesBeforeLoop[0]);
});

test("playlist save, load, rename, overwrite, delete survive reload", async ({ page }) => {
  await openMusicPlayer(page);
  await loadCompleteLibrary(page);

  await songRow(page, "TrackA.wav").dblclick();
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackA.wav"]);
  await waitForPlaying(page);

  // Rename required before first save of "New Playlist"
  await page.locator("#music-playlist-save").click();
  await expect(page.locator("#music-playlist-rename-dialog")).toBeVisible();
  await page.locator("#music-playlist-rename-input").fill("Road Trip");
  await page.locator("#music-playlist-rename-confirm").click();
  await expect(page.locator("#music-playlist-rename-dialog")).toBeHidden();
  await expect(page.locator("#music-active-playlist-name")).toHaveText("Road Trip");
  await expect(page.locator("#music-playlist-save-toast")).toBeVisible();
  await expect(page.locator("#music-playlist-save-toast-text")).toContainText('Saved "Road Trip"');

  // Add another song → dirty; save again
  await songRow(page, "TrackB.wav").click();
  await addSelectedSongsViaContextMenu(page);
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackA.wav", "TrackB.wav"]);
  await page.locator("#music-playlist-save").click();
  await expect(page.locator("#music-playlist-save-toast-text")).toContainText('Saved "Road Trip"');

  // New playlist, rename to same name, overwrite confirm
  await page.locator("#music-playlist-load").click();
  await expect(page.locator("#music-playlist-load-dialog")).toBeVisible();
  await expect(page.locator("#music-playlist-load")).toHaveText("Playlists");
  await expect(page.locator("#music-playlist-load-title")).toHaveText("Load Playlist: Songs");
  await page.locator("#music-playlist-load-new").click();
  // Dirty discard may prompt overwrite-style confirm
  const discardDialog = page.locator("#music-playlist-overwrite-dialog");
  if (await discardDialog.isVisible().catch(() => false)) {
    await page.locator("#music-playlist-overwrite-confirm").click();
  }
  await expect(page.locator("#music-playlist-load-dialog")).toBeHidden();
  await expect(page.locator("#music-active-playlist-name")).toHaveText("New Playlist");
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 3000 })
    .toEqual([]);

  await songRow(page, "TrackC.wav").dblclick();
  await page.locator("#music-playlist-rename").click();
  await expect(page.locator("#music-playlist-rename-dialog")).toBeVisible();
  await page.locator("#music-playlist-rename-input").fill("Road Trip");
  await page.locator("#music-playlist-rename-confirm").click();
  // Overwrite existing saved name
  await expect(page.locator("#music-playlist-overwrite-dialog")).toBeVisible();
  await page.locator("#music-playlist-overwrite-confirm").click();
  await expect(page.locator("#music-active-playlist-name")).toHaveText("Road Trip");
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackC.wav"]);

  // Reload page; load saved playlist from storage
  await page.reload();
  await openMusicPlayer(page);
  await page.locator("#music-playlist-load").click();
  await expect(page.locator("#music-playlist-load-dialog")).toBeVisible();
  const loadRow = page
    .locator("#music-playlist-load-list .music-playlist-load-entry")
    .filter({ hasText: "Road Trip" })
    .first();
  await expect(loadRow).toBeVisible();
  await loadRow.click();
  await page.locator("#music-playlist-load-confirm").click();
  await expect(page.locator("#music-playlist-load-dialog")).toBeHidden();
  await expect(page.locator("#music-active-playlist-name")).toHaveText("Road Trip");
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackC.wav"]);

  // Delete via load dialog context menu
  await page.locator("#music-playlist-load").click();
  await expect(page.locator("#music-playlist-load-dialog")).toBeVisible();
  const deleteTarget = page
    .locator("#music-playlist-load-list .music-playlist-load-entry")
    .filter({ hasText: "Road Trip" })
    .first();
  await deleteTarget.click({ button: "right" });
  const loadMenu = page.locator("#music-playlist-load-context-menu");
  await expect(loadMenu).toBeVisible();
  await loadMenu.locator(".music-context-menu-group").filter({ hasText: "Playlist" }).hover();
  await loadMenu.locator('[data-action="delete"]').click();
  await expect
    .poll(async () => {
      return page.locator("#music-playlist-load-list .music-playlist-load-entry").count();
    }, { timeout: 5000 })
    .toBe(0);
  await page.locator("#music-playlist-load-cancel").click();
});

test("playlist m3u import and json export", async ({ page }) => {
  await openMusicPlayer(page);
  await loadCompleteLibrary(page);

  // Seed one saved playlist so export has content after m3u import as well
  await songRow(page, "TrackA.wav").dblclick();
  await page.locator("#music-playlist-save").click();
  await page.locator("#music-playlist-rename-input").fill("Seed Export");
  await page.locator("#music-playlist-rename-confirm").click();
  await expect(page.locator("#music-active-playlist-name")).toHaveText("Seed Export");

  const m3uPath = path.join(os.tmpdir(), `music-player-e2e-${Date.now()}.m3u8`);
  fs.writeFileSync(
    m3uPath,
    [
      "#EXTM3U",
      "music/TrackB.wav",
      "music/TrackC.wav",
      "",
    ].join("\n"),
    "utf8",
  );

  await page.locator("#music-playlist-import-input").setInputFiles(m3uPath);
  await expect
    .poll(async () => page.locator("#music-player-status").innerText(), { timeout: 5000 })
    .toMatch(/Imported/i);

  await page.locator("#music-playlist-load").click();
  await expect(page.locator("#music-playlist-load-dialog")).toBeVisible();
  const imported = page
    .locator("#music-playlist-load-list .music-playlist-load-entry")
    .filter({ hasText: "music-player-e2e" });
  // Name derived from filename without extension
  await expect(
    page.locator("#music-playlist-load-list .music-playlist-load-entry").filter({
      hasText: path.basename(m3uPath, path.extname(m3uPath)),
    }),
  ).toBeVisible({ timeout: 5000 });
  await expect(
    page.locator("#music-playlist-load-list .music-playlist-load-entry").filter({
      hasText: path.basename(m3uPath, path.extname(m3uPath)),
    }).locator(".music-playlist-load-song-count"),
  ).toHaveText("2 songs");

  // Load imported playlist
  await page
    .locator("#music-playlist-load-list .music-playlist-load-entry")
    .filter({ hasText: path.basename(m3uPath, path.extname(m3uPath)) })
    .click();
  await page.locator("#music-playlist-load-confirm").click();
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackB.wav", "TrackC.wav"]);

  const downloadPromise = page.waitForEvent("download", { timeout: 10000 });
  await page.locator("#music-playlist-export").click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toBe("dropbox_browser_music_playlists.json");
  const downloadPath = await download.path();
  expect(downloadPath).toBeTruthy();
  const exported = JSON.parse(fs.readFileSync(downloadPath, "utf8"));
  expect(exported.version).toBe(2);
  expect(exported.path_schema).toBe(2);
  expect(Array.isArray(exported.playlists)).toBe(true);
  expect(exported.playlists.length).toBeGreaterThanOrEqual(2);
  const names = exported.playlists.map((playlist) => playlist.name);
  expect(names).toContain("Seed Export");
  expect(names).toContain(path.basename(m3uPath, path.extname(m3uPath)));

  try {
    fs.unlinkSync(m3uPath);
  } catch (_error) {
    // temp cleanup best-effort
  }
});

test("library selection, playlist context play, and shuffle next is non-sequential", async ({ page }) => {
  await openMusicPlayer(page);
  await clearMusicSettings(page);
  await page.reload();
  await openMusicPlayer(page);
  await loadCompleteLibrary(page);
  await expandFolder(page, "Side");

  // Shift-range select TrackA..TrackC among root songs
  await songRow(page, "TrackA.wav").click();
  await songRow(page, "TrackC.wav").click({ modifiers: ["Shift"] });
  await expect
    .poll(async () => selectedLibrarySongNames(page), { timeout: 3000 })
    .toEqual(["TrackA.wav", "TrackB.wav", "TrackC.wav"]);

  // With a selection already active, Ctrl/Cmd+A expands to same-parent siblings
  // (root songs + Side folder), not nested Side children like TrackD.
  await page.locator("#music-library-tree").focus();
  await page.keyboard.press("ControlOrMeta+A");
  await expect
    .poll(async () => selectedLibrarySongNames(page), { timeout: 3000 })
    .toEqual(["TrackA.wav", "TrackB.wav", "TrackC.wav"]);
  await expect(folderRow(page, "Side")).toHaveAttribute("aria-selected", "true");

  // Build a 4-song playlist for shuffle/context-play coverage
  await songRow(page, "TrackA.wav").click();
  await songRow(page, "TrackB.wav").click({ modifiers: ["ControlOrMeta"] });
  await songRow(page, "TrackC.wav").click({ modifiers: ["ControlOrMeta"] });
  await songRow(page, "TrackD.wav").click({ modifiers: ["ControlOrMeta"] });
  await addSelectedSongsViaContextMenu(page);
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackA.wav", "TrackB.wav", "TrackC.wav", "TrackD.wav"]);

  // Playlist Ctrl/Cmd+A select-all
  await page.locator("#music-playlist-list").focus();
  await page.keyboard.press("ControlOrMeta+A");
  await expect
    .poll(async () => selectedPlaylistEntryNames(page), { timeout: 3000 })
    .toEqual(["TrackA.wav", "TrackB.wav", "TrackC.wav", "TrackD.wav"]);

  // Context menu Play (not dblclick)
  await playlistContextAction(page, "TrackC.wav", "play");
  await waitForCurrentPlaylistSong(page, "TrackC.wav");
  await waitForPlaying(page);

  // Deterministic shuffle: Math.random = 0.5 yields next index 3 from current 0 after rebuild;
  // from current TrackC (index 2), pin 2 and next is not index 3 sequential TrackD if sequence is non-linear.
  // Safer: play TrackA (index 0), enable shuffle with random 0.5 → next must not be TrackB.
  await page.evaluate(() => {
    Math.random = () => 0.5;
  });
  await playlistContextAction(page, "TrackA.wav", "play");
  await waitForCurrentPlaylistSong(page, "TrackA.wav");
  if ((await page.locator("#music-shuffle-toggle").getAttribute("aria-pressed")) !== "true") {
    await page.locator("#music-shuffle-toggle").click();
  }
  await expect(page.locator("#music-shuffle-toggle")).toHaveAttribute("aria-pressed", "true");
  await page.locator("#music-next").click();
  await expect
    .poll(async () => {
      const current = page.locator("#music-playlist-list .music-playlist-entry.current");
      if ((await current.count()) === 0) return "";
      return (await current.locator(".music-playlist-filename-cell").innerText()).trim();
    }, { timeout: 5000 })
    .not.toBe("TrackB.wav");
  const shuffledNext = await page
    .locator("#music-playlist-list .music-playlist-entry.current .music-playlist-filename-cell")
    .innerText();
  expect(["TrackA.wav", "TrackB.wav", "TrackC.wav", "TrackD.wav"]).toContain(shuffledNext.trim());
});

test("waveform visualization survives multiple playlist next and previous songs", async ({ page }) => {
  await openMusicPlayer(page);
  await clearMusicSettings(page);
  await page.reload();
  await openMusicPlayer(page);
  await loadCompleteLibrary(page);

  const requests = [];
  page.on("request", (request) => requests.push(request));

  await songRow(page, "TrackA.wav").dblclick();
  await waitForCurrentPlaylistSong(page, "TrackA.wav");
  await waitForPlaying(page);
  await songRow(page, "TrackB.wav").click();
  await addSelectedSongsViaContextMenu(page);
  await expect.poll(async () => playlistEntryNames(page), { timeout: 3000 })
    .toEqual(["TrackA.wav", "TrackB.wav"]);

  const panel = page.locator("#music-waveform-panel");
  await expect.poll(() => panel.evaluate((element) => element.open)).toBe(false);
  const playbackLayout = await page.evaluate(() => {
    const pane = document.getElementById("music-playback-pane");
    const surface = document.querySelector(".music-playback-surface");
    const volume = document.querySelector(".music-volume-row");
    const waveform = document.getElementById("music-waveform-panel");
    return {
      paneOverflowY: pane ? getComputedStyle(pane).overflowY : "",
      surfaceMinHeight: surface ? getComputedStyle(surface).minHeight : "",
      volumeBottom: volume ? volume.getBoundingClientRect().bottom : 0,
      waveformTop: waveform ? waveform.getBoundingClientRect().top : 0,
    };
  });
  expect(playbackLayout.paneOverflowY).toBe("auto");
  expect(playbackLayout.surfaceMinHeight).toBe("260px");
  expect(playbackLayout.waveformTop).toBeGreaterThanOrEqual(playbackLayout.volumeBottom);
  const requestsBeforeVisualization = waveformFetchRequests(requests).length;
  expect(requestsBeforeVisualization).toBe(0);

  // Fixture tracks are only 1.5s. Keep single-track loop on so natural end
  // does not auto-advance and cancel in-flight waveform decode/processing.
  const loopToggle = page.locator("#music-loop-toggle");
  if ((await loopToggle.getAttribute("aria-pressed")) !== "true") {
    await loopToggle.click();
  }
  await expect(loopToggle).toHaveAttribute("aria-pressed", "true");
  await page.evaluate(async () => {
    const audio = document.getElementById("music-audio");
    if (!audio) return;
    audio.loop = true;
    audio.currentTime = 0;
    await audio.play();
  });
  await waitForPlaying(page);
  await startWaveformStatusHistory(page);
  await panel.locator("summary").click();
  await expect.poll(async () => page.locator("#music-waveform-status").innerText(), { timeout: 20000 })
    .toMatch(/Audio visualization ready at \d+ samples\./);
  await expect.poll(() => waveformCanvasSnapshot(page), { timeout: 5000 })
    .toMatchObject({ width: expect.any(Number), height: expect.any(Number) });
  const firstSongCanvas = await waveformCanvasSnapshot(page);
  expect(firstSongCanvas.nonBackgroundPixels).toBeGreaterThan(20);
  const statusHistory = await page.evaluate(() => window.__musicWaveformStatusHistory || []);
  expect(statusHistory.some((text) => /Pulling audio data for visualization\./.test(text))).toBe(true);
  expect(statusHistory.some((text) =>
    /sample round \d+\/\d+: \d+ of \d+ samples completed\./.test(text) ||
    /Audio visualization processing samples/.test(text) ||
    /Audio visualization ready at \d+ samples\./.test(text)
  )).toBe(true);
  expect(waveformFetchRequests(requests)).toHaveLength(1);
  await resetAudioPosition(page);
  const firstSongAtStart = await waveformCanvasSnapshot(page);

  await page.locator("#music-next").click();
  await waitForCurrentPlaylistSong(page, "TrackB.wav");
  await waitForPlaying(page);
  await expect.poll(() => waveformFetchRequests(requests).length, { timeout: 15000 }).toBe(2);
  await expect.poll(async () => page.locator("#music-waveform-status").innerText(), { timeout: 20000 })
    .toMatch(/Audio visualization ready at \d+ samples\./);
  await resetAudioPosition(page);
  const secondSongCanvas = await waveformCanvasSnapshot(page);
  expect(secondSongCanvas.nonBackgroundPixels).toBeGreaterThan(20);
  expect(secondSongCanvas.hash).not.toBe(firstSongAtStart.hash);
  expect(waveformFetchRequests(requests)).toHaveLength(2);

  await page.locator("#music-prev").click();
  await waitForCurrentPlaylistSong(page, "TrackA.wav");
  await waitForPlaying(page);
  await expect.poll(async () => page.locator("#music-waveform-status").innerText(), { timeout: 15000 })
    .toMatch(/Audio visualization loaded from cache at \d+ samples\./);
  await resetAudioPosition(page);
  const firstSongAfterPrevious = await waveformCanvasSnapshot(page);
  expect(firstSongAfterPrevious.nonBackgroundPixels).toBeGreaterThan(20);
  expect(firstSongAfterPrevious.hash).toBe(firstSongAtStart.hash);
  expect(waveformFetchRequests(requests)).toHaveLength(2);

  await page.locator("#music-play").click();
  await waitForPlaying(page);
  await page.locator("#music-waveform-reload").click();
  await expect.poll(() => waveformFetchRequests(requests).length, { timeout: 15000 }).toBe(3);
  await expect.poll(async () => page.locator("#music-waveform-status").innerText(), { timeout: 20000 })
    .toMatch(/Audio visualization ready at \d+ samples\./);
  const finalStatusHistory = await page.evaluate(() => window.__musicWaveformStatusHistory || []);
  expect(finalStatusHistory.some((text) => /Waiting for audio data to load for visualization\./.test(text))).toBe(true);
  await expect(page.locator("#music-waveform-reload")).toBeVisible();

  await panel.locator("summary").click();
  await expect.poll(() => panel.evaluate((element) => element.open)).toBe(false);
  await expect.poll(async () => page.evaluate(() =>
    window.localStorage.getItem("dropbox-browser.music-waveform-open"))).toBe("false");
  await page.reload();
  await openMusicPlayer(page);
  await expect.poll(() => panel.evaluate((element) => element.open)).toBe(false);

  await panel.locator("summary").click();
  await expect.poll(() => panel.evaluate((element) => element.open)).toBe(true);
  await expect.poll(async () => page.evaluate(() =>
    window.localStorage.getItem("dropbox-browser.music-waveform-open"))).toBe("true");
  await page.reload();
  await openMusicPlayer(page);
  await expect.poll(() => panel.evaluate((element) => element.open)).toBe(true);
});

test("overwrite and discard cancel keep prior playlist state", async ({ page }) => {
  await openMusicPlayer(page);
  await clearMusicSettings(page);
  await page.reload();
  await openMusicPlayer(page);
  await loadCompleteLibrary(page);

  await songRow(page, "TrackA.wav").dblclick();
  await page.locator("#music-playlist-save").click();
  await page.locator("#music-playlist-rename-input").fill("Keep Me");
  await page.locator("#music-playlist-rename-confirm").click();
  await expect(page.locator("#music-active-playlist-name")).toHaveText("Keep Me");
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 3000 })
    .toEqual(["TrackA.wav"]);

  // Dirty: add TrackB, attempt New Playlist, cancel discard
  await songRow(page, "TrackB.wav").click();
  await addSelectedSongsViaContextMenu(page);
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 3000 })
    .toEqual(["TrackA.wav", "TrackB.wav"]);
  await page.locator("#music-playlist-load").click();
  await expect(page.locator("#music-playlist-load-dialog")).toBeVisible();
  await page.locator("#music-playlist-load-new").click();
  await expect(page.locator("#music-playlist-overwrite-dialog")).toBeVisible();
  await page.locator("#music-playlist-overwrite-cancel").click();
  await expect(page.locator("#music-playlist-overwrite-dialog")).toBeHidden();
  // Cancel leaves load dialog open or closes without applying new — either way active playlist stays dirty.
  await expect(page.locator("#music-active-playlist-name")).toHaveText("Keep Me");
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 3000 })
    .toEqual(["TrackA.wav", "TrackB.wav"]);
  if (await page.locator("#music-playlist-load-dialog").isVisible()) {
    await page.locator("#music-playlist-load-cancel").click();
  }

  // Save dirty state, then start new clean playlist and attempt overwrite-by-name cancel
  await page.locator("#music-playlist-save").click();
  await page.locator("#music-playlist-load").click();
  await page.locator("#music-playlist-load-new").click();
  await expect(page.locator("#music-active-playlist-name")).toHaveText("New Playlist");
  await songRow(page, "TrackC.wav").dblclick();
  await page.locator("#music-playlist-rename").click();
  await page.locator("#music-playlist-rename-input").fill("Keep Me");
  await page.locator("#music-playlist-rename-confirm").click();
  await expect(page.locator("#music-playlist-overwrite-dialog")).toBeVisible();
  await page.locator("#music-playlist-overwrite-cancel").click();
  await expect(page.locator("#music-playlist-overwrite-dialog")).toBeHidden();
  // Overwrite cancel must not rename/save over the stored playlist.
  await expect(page.locator("#music-active-playlist-name")).toHaveText("New Playlist");
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 3000 })
    .toEqual(["TrackC.wav"]);

  // Load saved "Keep Me" and prove stored content was not replaced by TrackC-only overwrite.
  await page.locator("#music-playlist-load").click();
  await expect(page.locator("#music-playlist-load-dialog")).toBeVisible();
  const loadRow = page
    .locator("#music-playlist-load-list .music-playlist-load-entry")
    .filter({ hasText: "Keep Me" })
    .first();
  await loadRow.click();
  await page.locator("#music-playlist-load-confirm").click();
  if (await page.locator("#music-playlist-overwrite-dialog").isVisible().catch(() => false)) {
    await page.locator("#music-playlist-overwrite-confirm").click();
  }
  await expect(page.locator("#music-active-playlist-name")).toHaveText("Keep Me");
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackA.wav", "TrackB.wav"]);
});

test("json import and music settings survive reload", async ({ page }) => {
  await openMusicPlayer(page);
  await clearMusicSettings(page);
  await page.reload();
  await openMusicPlayer(page);
  await loadCompleteLibrary(page);

  // JSON import (export covered by earlier test)
  const jsonPath = path.join(os.tmpdir(), `music-player-e2e-${Date.now()}.json`);
  fs.writeFileSync(
    jsonPath,
    JSON.stringify({
      version: 1,
      exported_at: 100,
      playlists: [
        {
          name: "Alpha List",
          last_modified: 10,
          songs: ["music/TrackA.wav"],
        },
        {
          name: "Zeta List",
          last_modified: 99,
          songs: ["music/TrackA.wav", "music/TrackD.wav"],
        },
      ],
    }),
    "utf8",
  );
  await page.locator("#music-playlist-import-input").setInputFiles(jsonPath);
  await expect
    .poll(async () => page.locator("#music-player-status").innerText(), { timeout: 5000 })
    .toMatch(/Merged playlist JSON|Imported/i);

  // Load-dialog sort UI: name asc vs last_modified desc
  await page.locator("#music-playlist-load").click();
  await expect(page.locator("#music-playlist-load-dialog")).toBeVisible();
  await page.locator("#music-playlist-load-filter-input").fill("");
  await page.locator('#music-playlist-load-dialog [data-playlist-sort-key="name"]').click();
  await expect(page.locator('#music-playlist-load-dialog [data-playlist-sort-key="name"]')).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect
    .poll(async () => {
      return page.locator("#music-playlist-load-list .music-playlist-load-entry").allTextContents();
    }, { timeout: 3000 })
    .toEqual(expect.arrayContaining([
      expect.stringContaining("Alpha List"),
      expect.stringContaining("Zeta List"),
    ]));
  // Name ascending: Alpha before Zeta in list order
  await expect
    .poll(async () => {
      const texts = await page.locator("#music-playlist-load-list .music-playlist-load-entry").allTextContents();
      const alpha = texts.findIndex((text) => text.includes("Alpha List"));
      const zeta = texts.findIndex((text) => text.includes("Zeta List"));
      return alpha >= 0 && zeta >= 0 ? alpha < zeta : false;
    }, { timeout: 3000 })
    .toBe(true);

  await page.locator('#music-playlist-load-dialog [data-playlist-sort-key="last_modified"]').click();
  await expect(page.locator('#music-playlist-load-dialog [data-playlist-sort-key="last_modified"]')).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  // last_modified default direction is desc: Zeta (99) before Alpha (10)
  await expect
    .poll(async () => {
      const texts = await page.locator("#music-playlist-load-list .music-playlist-load-entry").allTextContents();
      const alpha = texts.findIndex((text) => text.includes("Alpha List"));
      const zeta = texts.findIndex((text) => text.includes("Zeta List"));
      return alpha >= 0 && zeta >= 0 ? zeta < alpha : false;
    }, { timeout: 3000 })
    .toBe(true);

  await page
    .locator("#music-playlist-load-list .music-playlist-load-entry")
    .filter({ hasText: "Zeta List" })
    .click();
  await page.locator("#music-playlist-load-confirm").click();
  await expect
    .poll(async () => playlistEntryNames(page), { timeout: 5000 })
    .toEqual(["TrackA.wav", "TrackD.wav"]);

  // Change library sort + widths/panes; toggle volume/shuffle/loop via UI so host persist runs
  await page.locator('#music-library-pane [data-library-sort-key="date"]').click();
  await expect(page.locator('#music-library-pane [data-library-sort-key="date"]')).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await page.evaluate(() => {
    Settings.set("music-playlist-column-widths", { index: 52, filename: 180, path: 300, reorder: 56 });
    Settings.set("music-pane-widths", [30, 45, 25]);
    Settings.set("music-playlist-load-filter", "Zeta");
  });
  await page.locator("#music-volume-slider").fill("0.4");
  await page.locator("#music-shuffle-toggle").click();
  await page.locator("#music-loop-toggle").click();
  await expect(page.locator("#music-shuffle-toggle")).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator("#music-loop-toggle")).toHaveAttribute("aria-pressed", "true");

  await expect
    .poll(async () => readSettingsKey(page, "music-library-sort"), { timeout: 3000 })
    .toMatchObject({ key: "date", direction: "desc" });
  await expect
    .poll(async () => readSettingsKey(page, "music-volume"), { timeout: 3000 })
    .toBeCloseTo(0.4, 2);
  await expect
    .poll(async () => readSettingsKey(page, "music-shuffle-enabled"), { timeout: 3000 })
    .toBe(true);
  await expect
    .poll(async () => readSettingsKey(page, "music-loop-playlist"), { timeout: 3000 })
    .toBe(true);

  await page.reload();
  await openMusicPlayer(page);

  // Sort / widths / playback mode settings restored
  await expect(page.locator('#music-library-pane [data-library-sort-key="date"]')).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(page.locator("#music-shuffle-toggle")).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator("#music-loop-toggle")).toHaveAttribute("aria-pressed", "true");
  await expect
    .poll(async () => {
      const snap = await audioSnapshot(page);
      return snap && Math.abs(snap.volume - 0.4) < 0.02;
    }, { timeout: 3000 })
    .toBe(true);
  await expect
    .poll(async () => readSettingsKey(page, "music-library-sort"), { timeout: 3000 })
    .toMatchObject({ key: "date", direction: "desc" });
  await expect
    .poll(async () => readSettingsKey(page, "music-playlist-column-widths"), { timeout: 3000 })
    .toMatchObject({ index: 52, filename: 180, path: 300, reorder: 56 });
  await expect
    .poll(async () => readSettingsKey(page, "music-pane-widths"), { timeout: 3000 })
    .toEqual([30, 45, 25]);
  await expect
    .poll(async () => readSettingsKey(page, "music-volume"), { timeout: 3000 })
    .toBeCloseTo(0.4, 2);
  await expect
    .poll(async () => readSettingsKey(page, "music-shuffle-enabled"), { timeout: 3000 })
    .toBe(true);
  await expect
    .poll(async () => readSettingsKey(page, "music-loop-playlist"), { timeout: 3000 })
    .toBe(true);

  // Column widths applied to CSS custom property on playlist table.
  // Layout fits saved proportions into the live list width, so absolute px values
  // may scale; still require a four-column grid with index < filename < path.
  await expect
    .poll(async () => {
      return page.evaluate(() => {
        const table = document.getElementById("music-playlist-table");
        return table ? getComputedStyle(table).getPropertyValue("--music-playlist-grid-columns").trim() : "";
      });
    }, { timeout: 5000 })
    .toMatch(/^\d+(\.\d+)?px \d+(\.\d+)?px \d+(\.\d+)?px \d+(\.\d+)?px$/);
  const appliedColumns = await page.evaluate(() => {
    const table = document.getElementById("music-playlist-table");
    const value = table ? getComputedStyle(table).getPropertyValue("--music-playlist-grid-columns").trim() : "";
    return value.split(/\s+/).map((part) => Number.parseFloat(part));
  });
  expect(appliedColumns).toHaveLength(4);
  // Filename and path still fit into the pane. The reorder column keeps its
  // saved width so the drag buttons do not scale.
  expect(appliedColumns[0]).toBeGreaterThanOrEqual(16);
  expect(appliedColumns[1]).toBeGreaterThan(appliedColumns[0]);
  expect(appliedColumns[2]).toBeGreaterThan(appliedColumns[1]);
  expect(appliedColumns[3]).toBe(56);

  // Load-dialog filter restored; sort UI still reflects last clicked last_modified
  await page.locator("#music-playlist-load").click();
  await expect(page.locator("#music-playlist-load-filter-input")).toHaveValue("Zeta");
  await expect(
    page.locator("#music-playlist-load-list .music-playlist-load-entry").filter({ hasText: "Zeta List" }),
  ).toBeVisible();
  await page.locator("#music-playlist-load-cancel").click();

  try {
    fs.unlinkSync(jsonPath);
  } catch (_error) {
    // best-effort cleanup
  }
});

const {
  checkRowContextMenuNearEdges,
  checkWidePaneDividerExtremes,
  checkNarrowPaneDividerExtremes,
  checkPlaylistColumnFloors,
} = require("./support/media-pane-ui");

test("music playlist columns drag down to the 16px floor with grabbable handles and persist", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await openMusicPlayer(page);
  await page.evaluate(() => Settings.set("music-playlist-column-widths", null));
  await openMusicPlayer(page);
  await checkPlaylistColumnFloors(page, {
    prefix: "music",
    reopen: openMusicPlayer,
    settingKey: "music-playlist-column-widths",
  });
  // The video player's playlist widths are a separate key and are not written.
  const videoWidths = await page.evaluate(() => Settings.get("video-playlist-column-widths", null));
  expect(videoWidths).toBeNull();
});

test("music context menus near the bottom-right edge flip so every item and submenu stays visible", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await openMusicPlayer(page);
  await loadCompleteLibrary(page);
  await songRow(page, "TrackA.wav").click();
  await songRow(page, "TrackB.wav").click({ modifiers: ["Shift"] });
  await addSelectedSongsViaContextMenu(page);
  await expect.poll(async () => (await playlistEntryNames(page)).length).toBeGreaterThan(1);
  // A short bottom panel puts the last playlist row near the window bottom.
  await page.evaluate(() => document.documentElement.style.setProperty("--log-panel-height", "190px"));

  await checkRowContextMenuNearEdges(page, {
    rowSelector: "#music-playlist-list .music-playlist-entry",
    menuSelector: "#music-playlist-context-menu",
    submenuParentLabel: "Copy",
    label: "music playlist",
  });
  await checkRowContextMenuNearEdges(page, {
    rowSelector: "#music-library-tree .music-tree-row",
    menuSelector: "#music-library-context-menu",
    submenuParentLabel: "Select",
    label: "music library",
  });
});

test("music pane dividers collapse each pane to ~1px, stay grabbable and persist", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await openMusicPlayer(page);
  await checkWidePaneDividerExtremes(page, {
    prefix: "music",
    reopen: openMusicPlayer,
    widthsSettingKey: "music-pane-widths",
  });
});

test("narrow music pane dividers collapse each pane to ~1px and stay grabbable", async ({ page }) => {
  await page.setViewportSize({ width: 374, height: 749 });
  await openMusicPlayer(page);
  await checkNarrowPaneDividerExtremes(page, { prefix: "music" });
});