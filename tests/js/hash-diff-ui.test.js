const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

function loadSyncControlsSandbox() {
  const listeners = Object.create(null);
  let rerenderCount = 0;
  const bodyDataset = { currentFolderPath: "anime/Season 3", activeBackend: "dropbox", defaultBackend: "dropbox" };
  const bodyClasses = new Set();
  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    URLSearchParams,
    Settings: { get(_k, d) { return d; }, set() {} },
    document: {
      body: {
        dataset: bodyDataset,
        classList: {
          toggle(cls, on) { if (on) bodyClasses.add(cls); else bodyClasses.delete(cls); },
          add(cls) { bodyClasses.add(cls); },
          remove(cls) { bodyClasses.delete(cls); },
        },
      },
      getElementById() { return null; },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener(type, fn) {
        if (!listeners[type]) listeners[type] = [];
        listeners[type].push(fn);
      },
    },
    fetch: async () => ({ ok: true, json: async () => ({}) }),
  };
  sandbox.window = sandbox;
  sandbox.window.DropboxBrowseClient = {
    rerenderCurrentRows() { rerenderCount += 1; },
  };
  const code = fs.readFileSync(
    path.resolve(__dirname, "..", "..", "dropbox_browser", "assets", "js", "sync.js"),
    "utf8"
  );
  vm.runInNewContext(code, sandbox, { filename: "sync.js" });
  return {
    sandbox,
    listeners,
    getRerenderCount: () => rerenderCount,
  };
}

test("Check Diff button is hidden by default and exposed in sync column when enabled via console command", () => {
  const { sandbox, getRerenderCount } = loadSyncControlsSandbox();
  const syncedRow = {
    kind: "file",
    path: "Season 3/ep14.mkv",
    status_label: "Synced",
    replicas: {
      local: { state: "present", equality_group: "A" },
      dropbox: { state: "present", equality_group: "A" },
    },
    comparison: { equality_groups: { A: ["local", "dropbox"] } },
  };
  const context = {
    activeBackend: "dropbox",
    defaultBackend: "dropbox",
    localBackend: "local",
    backends: [
      { id: "local", is_local: true, label: "Local", capabilities: { readable: true, writable: true } },
      { id: "dropbox", is_local: false, label: "Dropbox", capabilities: { readable: true, writable: true } },
    ],
  };

  assert.equal(sandbox.SyncControls.isHashDiffEnabled(), false);
  const beforeHtml = sandbox.SyncControls.renderCell(syncedRow.path, "file", "Synced", syncedRow, context);
  assert.equal(beforeHtml.includes("Check Diff"), false, "Check Diff must be hidden by default");

  assert.equal(sandbox.enableHashDiffCheck(true), true);
  assert.equal(sandbox.DropboxBrowseDebug.isHashDiffEnabled(), true);
  assert.equal(getRerenderCount(), 1, "Enabling via console should re-render current rows");

  const afterHtml = sandbox.SyncControls.renderCell(syncedRow.path, "file", "Synced", syncedRow, context);
  assert.match(afterHtml, /class="row-hash-diff-btn"/);
  assert.match(afterHtml, />Check Diff</);
  assert.match(afterHtml, /data-hash-diff-backend="dropbox"/);

  sandbox.DropboxBrowseDebug.disableHashDiff();
  assert.equal(sandbox.SyncControls.isHashDiffEnabled(), false);
  const disabledHtml = sandbox.SyncControls.renderCell(syncedRow.path, "file", "Synced", syncedRow, context);
  assert.equal(disabledHtml.includes("Check Diff"), false);
});
