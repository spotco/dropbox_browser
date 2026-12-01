const path = require("node:path");
const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8018 + workerPortOffset);
process.env.DROPBOX_BROWSER_E2E_FIXTURE = path.join(
  __dirname,
  "fixtures",
  "music_formats_generated_fixture.py",
);
process.env.DROPBOX_BROWSER_E2E_MUSIC_LIBRARY_POLL_DELAY_MS = "100";

const { startIntegrationServer, stopIntegrationServer } = require("./support/integration_server");
const { installMediaSessionRecorder, mediaSessionState } = require("./support/media-session");

const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
let server = null;

test.describe.configure({ mode: "serial", timeout: 60000 });
test.use({ baseURL });

test.beforeAll(async () => {
  test.setTimeout(60000);
  server = await startIntegrationServer();
});

test.afterAll(async () => {
  await stopIntegrationServer(server);
  server = null;
});

async function installAudioSessionFake(page) {
  await page.addInitScript(() => {
    const listeners = new Set();
    const fake = {
      _type: "auto",
      _state: "inactive",
      typeSets: [],
      listenerCount: 0,
      get type() {
        return this._type;
      },
      set type(value) {
        this.typeSets.push(value);
        this._type = value;
      },
      get state() {
        return this._state;
      },
      setState(value) {
        this._state = value;
      },
      addEventListener(name, handler) {
        if (name !== "statechange") return;
        listeners.add(handler);
        this.listenerCount += 1;
      },
      removeEventListener(name, handler) {
        listeners.delete(handler);
      },
      dispatch() {
        Array.from(listeners).forEach((handler) => handler());
      },
    };
    Object.defineProperty(Navigator.prototype, "audioSession", {
      configurable: true,
      get() {
        return fake;
      },
    });
    window.__audioSessionFake = fake;
  });
}

async function openAndLoad(page) {
  await page.goto("/?path=music");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await page.locator("#bottom-pane-mode").selectOption("music-player");
  await expect(page.locator("#music-player-pane")).toBeVisible();
  await page.locator("#music-library-load").click();
  await expect
    .poll(() => page.locator("#music-player-status").innerText(), { timeout: 15000 })
    .toMatch(/Loaded 5 songs? and 0 folders?\./);
}

async function audioPaused(page) {
  return page.evaluate(() => document.getElementById("music-audio").paused);
}

async function interruptAndActivate(page) {
  return page.evaluate(() => {
    const audio = document.getElementById("music-audio");
    const fake = window.__audioSessionFake;
    const before = window.__resumePlayCalls || 0;
    fake.setState("interrupted");
    fake.dispatch();
    audio.pause();
    fake.setState("active");
    fake.dispatch();
    return {
      paused: audio.paused,
      src: audio.getAttribute("src") || "",
      playCalls: (window.__resumePlayCalls || 0) - before,
    };
  });
}

test("playback category is set before play and an interruption resumes only wanted music", async ({ page }) => {
  await installAudioSessionFake(page);
  await installMediaSessionRecorder(page);
  await openAndLoad(page);

  const beforePlay = await page.evaluate(() => ({
    type: window.__audioSessionFake.type,
    typeSets: window.__audioSessionFake.typeSets.slice(),
    listeners: window.__audioSessionFake.listenerCount,
  }));
  expect(beforePlay.type).toBe("playback");
  expect(beforePlay.typeSets).toEqual(["playback"]);
  expect(beforePlay.listeners).toBeGreaterThan(0);
  expect((await mediaSessionState(page)).metadata).toBeNull();

  await page.locator("#music-library-tree .music-tree-song").filter({ hasText: "Lossless.flac" }).dblclick();
  await expect.poll(async () => page.evaluate(() => {
    const audio = document.getElementById("music-audio");
    return Boolean(audio && !audio.paused && audio.readyState >= 2);
  }), { timeout: 30000 }).toBe(true);
  await expect.poll(async () => (await mediaSessionState(page)).playbackState).toBe("playing");

  await page.evaluate(() => {
    const audio = document.getElementById("music-audio");
    const original = audio.play.bind(audio);
    window.__resumePlayCalls = 0;
    audio.play = function () {
      window.__resumePlayCalls += 1;
      return original();
    };
  });

  // Platform pause, then interrupted -> active. The user did not press Pause.
  const resumed = await interruptAndActivate(page);
  expect(resumed.playCalls).toBe(1);
  await expect.poll(() => audioPaused(page)).toBe(false);
  await expect.poll(async () => (await mediaSessionState(page)).playbackState).toBe("playing");
  expect(await page.evaluate(() => window.__audioSessionFake.typeSets.length)).toBe(1);

  // Deliberate pause stays paused across the same transition.
  await page.locator("#music-play").click();
  await expect.poll(() => audioPaused(page)).toBe(true);
  const paused = await interruptAndActivate(page);
  expect(paused.playCalls).toBe(0);
  expect(paused.paused).toBe(true);
  expect((await mediaSessionState(page)).playbackState).toBe("paused");

  // Clearing the only queued song must not start it again.
  await page.locator("#music-next").click();
  await expect.poll(() => page.evaluate(() => {
    const audio = document.getElementById("music-audio");
    return Boolean(audio.getAttribute("src"));
  })).toBe(false);
  const cleared = await interruptAndActivate(page);
  expect(cleared.playCalls).toBe(0);
  expect(cleared.src).toBe("");
  expect((await mediaSessionState(page)).metadata).toBeNull();
});
