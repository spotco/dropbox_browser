const path = require("path");
const { test, expect } = require("@playwright/test");

const workerPortOffset = Number(process.env.DROPBOX_BROWSER_E2E_LANE_INDEX || "0") * 100;
process.env.PLAYWRIGHT_PORT = String(8068 + workerPortOffset);
const baseURL = `http://127.0.0.1:${process.env.PLAYWRIGHT_PORT}`;
const fixturePath = path.join(__dirname, "fixtures", "complex-names.json");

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

test("complex names browse, open exact bytes, and sync without a delete", async ({ page }) => {
  await page.goto("/");
  await expect(row(page, "100%25.txt").locator(".entry-name")).toHaveText("100%.txt");
  await expect(row(page, "%2541.txt").locator(".entry-name")).toHaveText("%41.txt");
  await expect(row(page, "caf\u00e9.txt").locator(".entry-name")).toHaveText("caf\u00e9.txt");
  await expect(row(page, "CON").locator(".entry-name")).toHaveText("CON");
  await expect(row(page, "track: live").locator(".entry-name")).toHaveText("track: live");

  const preview = row(page, "100%25.txt").locator("a", { hasText: "Preview" });
  const href = await preview.getAttribute("href");
  expect(href).toContain("100%2525.txt");
  const [opened] = await Promise.all([
    page.waitForResponse((response) => response.url().includes("/file?") && response.request().method() === "GET"),
    preview.click(),
  ]);
  expect(opened.status()).toBe(200);
  expect(opened.headers()["content-disposition"] || "").toContain("100%.txt");
  expect(await opened.text()).toBe("REMOTE-PERCENT");

  const listing = await page.request.get("/browse/endpoints/listing?path=CON");
  expect(listing.ok()).toBeTruthy();
  const listed = await listing.json();
  expect(listed.page.path).toBe("CON");
  expect(listed.page.current_local_folder).toBeNull();

  const colonListing = await page.request.get("/browse/endpoints/listing?path=" + encodeURIComponent("track: live"));
  expect(colonListing.ok()).toBeTruthy();
  const colonBody = await colonListing.json();
  expect(colonBody.page.path).toBe("track: live");
  expect(colonBody.page.current_local_folder).toBeNull();

  const sync = await page.request.post("/sync", {
    form: {
      path: "100%25.txt",
    path_schema: "2",
      kind: "file",
      direction: "local_to_dropbox",
      enable_write_dropbox: "1",
    },
  });
  expect(sync.status()).toBe(202);
  const started = await sync.json();
  await expect.poll(async () => {
    const status = await page.request.get("/sync-status?id=" + started.id);
    const payload = await status.json();
    return payload.status;
  }).toBe("complete");

  const copied = await page.request.get("/file?path=100%2525.txt&source=remote&path_schema=2");
  expect(copied.ok()).toBeTruthy();
  expect(await copied.text()).toBe("LOCAL-PERCENT!");

  const calls = await page.request.get("/__integration/calls");
  const recorded = await calls.json();
  const verbs = recorded.calls.map((call) => call.args && call.args[0]).filter(Boolean);
  expect(verbs).toContain("copyto");
  expect(verbs.some((verb) => ["delete", "purge", "deletefile"].includes(verb))).toBe(false);
});
