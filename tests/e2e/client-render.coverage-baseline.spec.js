const path = require("path");
const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8044 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
const fixturePath = path.join(__dirname, "fixtures", "coverage-navigation.json");

test.use({ baseURL, viewport: { width: 1280, height: 760 } });
test.describe.configure({ mode: "serial", timeout: 30000 });

const { startIntegrationServer, stopIntegrationServer } = require("./support/integration_server");

let server = null;

test.beforeAll(async () => {
  server = await startIntegrationServer({ fixturePath });
});

test.afterAll(async () => {
  await stopIntegrationServer(server);
  server = null;
});

function row(page, relPath) {
  return page.locator(`#browse-rows tr[data-row-path="${relPath}"]`);
}

async function callsFor(request, target) {
  const response = await request.get(`${baseURL}/__integration/calls`);
  await expect(response).toBeOK();
  const payload = await response.json();
  return payload.calls.filter((call) => call.target === target && call.args && call.args[0] === "lsjson");
}

async function releaseGate(request, name) {
  const response = await request.post(`${baseURL}/__integration/release-gate`, {
    form: { name },
  });
  await expect(response).toBeOK();
}

test("rapid A to B to A navigation keeps one child scan, a second client, and a search session", async ({ page, browser, request }) => {
  await page.goto("/?path=alpha");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(row(page, "alpha/note.txt")).toBeVisible();
  await expect(row(page, "alpha/nested")).toBeVisible();
  await expect.poll(async () => (await callsFor(request, "dropbox:alpha/nested")).length).toBe(1);
  await expect(row(page, "alpha/nested").locator(".status")).not.toHaveText("Synced");

  const other = await browser.newContext();
  const otherPage = await other.newPage();
  try {
    await otherPage.goto(`${baseURL}/?path=beta`);
    await expect(otherPage.locator("body")).toHaveAttribute("data-browse-client", "ready");
    await expect(otherPage.locator("#browse-rows")).toContainText("note.txt");

    const searchResponse = await request.get(`${baseURL}/browse/endpoints/search?query=deep&recursive=1&session=1`);
    await expect(searchResponse).toBeOK();
    const searchPayload = await searchResponse.json();
    const sessionId = searchPayload.session_id;
    expect(sessionId).toBeTruthy();
    expect(searchPayload.status.search_pending === true || searchPayload.status.pending === true || searchPayload.status.complete === false).toBe(true);

    await page.locator("header .meta a[href='/']").click();
    await expect(page.locator("body")).toHaveAttribute("data-current-folder-path", "");
    await page.getByRole("link", { name: "beta", exact: true }).click();
    await expect(page.locator("body")).toHaveAttribute("data-current-folder-path", "beta");
    await expect(row(page, "beta/note.txt")).toBeVisible();
    await page.locator("header .meta a[href='/']").click();
    await page.getByRole("link", { name: "alpha", exact: true }).click();
    await expect(page.locator("body")).toHaveAttribute("data-current-folder-path", "alpha");
    await expect(row(page, "alpha/nested")).toBeVisible();
    expect((await callsFor(request, "dropbox:alpha/nested")).length).toBe(1);
    await expect(otherPage.locator("body")).toHaveAttribute("data-current-folder-path", "beta");
    await expect(otherPage.locator("#browse-rows")).toContainText("note.txt");

    await releaseGate(request, "hold-alpha-nested");
    await expect(row(page, "alpha/nested").locator(".status")).toHaveText("Synced");
    await expect(row(page, "alpha/nested").locator(".col-size")).toContainText("4 B");
    expect((await callsFor(request, "dropbox:alpha/nested")).length).toBe(1);

    // The original session stays open across navigation and progressively
    // consumes the held child listing once released, delivering deep.txt
    // without starting a second session or duplicating results.
    const collectedPaths = (searchPayload.results || []).map((item) => item.path);
    let finalStatus = searchPayload.status;
    await expect.poll(async () => {
      const followUp = await request.get(
        `${baseURL}/browse/endpoints/search?session=1&session_id=${encodeURIComponent(sessionId)}`,
      );
      const body = await followUp.json();
      expect(body.session_id).toBe(sessionId);
      for (const item of body.results || []) {
        collectedPaths.push(item.path);
      }
      finalStatus = body.status;
      if (body.status && body.status.search_scan_complete && !body.status.has_more_results) return "done";
      return "running";
    }).toBe("done");
    expect(finalStatus.complete).toBe(true);
    expect(finalStatus.missing_listing_count).toBe(0);
    expect(collectedPaths.filter((p) => p.endsWith("deep.txt"))).toEqual(["alpha/nested/deep.txt"]);
  } finally {
    await other.close();
  }
});

test("batch confirmation copies the confirmed file once and reaches a terminal status", async ({ page, request }) => {
  await page.goto("/");
  await expect(page.locator("body")).toHaveAttribute("data-browse-client", "ready");
  await expect(row(page, "local-only.txt").locator(".status")).toHaveText("Local Only");
  if (!(await page.locator("#enable-write-dropbox").isVisible())) {
    await page.locator("#sync-gates-overflow-toggle").click();
  }
  await page.locator("#enable-write-dropbox").check();
  await page.keyboard.press("Escape");
  await page.locator("#gen-batch-sync-toggle").click();
  await expect(page.locator("#gen-batch-sync-menu")).toBeVisible();
  await page.locator("#gen-batch-source").selectOption("local");
  await page.locator('#gen-batch-sync-menu .gen-batch-dest-checkbox[value="dropbox"]').check();
  await page.locator("#gen-batch-sync-plan-btn").click();
  await expect(page.locator("#batch-confirm")).toBeVisible();
  await expect(page.locator("#batch-confirm")).toContainText("local-only.txt");
  await expect(page.locator("#batch-confirm")).not.toContainText("alpha/note.txt");

  await page.locator("#batch-confirm-run").click();
  // The integration rclone records the copy but does not rewrite scripted
  // listings, so the row stays Local Only. The popup and call log are the
  // confirmation and terminal-status evidence.
  await expect(page.locator("#sync-popup-message")).toContainText(/Sync complete/i);

  const response = await request.get(`${baseURL}/__integration/calls`);
  const payload = await response.json();
  const copies = payload.calls.filter((call) => (
    call.args
    && (call.args[0] === "copyto" || call.args[0] === "rcat")
    && String(call.target).includes("local-only.txt")
  ));
  expect(copies).toHaveLength(1);
  expect(payload.calls.some((call) => call.args && ["delete", "purge", "deletefile"].includes(call.args[0]))).toBe(false);
});
