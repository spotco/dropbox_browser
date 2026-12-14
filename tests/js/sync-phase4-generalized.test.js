const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

function loadSyncControls({ gates = {} } = {}) {
  const code = fs.readFileSync(
    path.resolve(__dirname, "..", "..", "dropbox_browser/assets/js/sync.js"),
    "utf-8",
  );
  const gateInputs = {};
  Object.keys(gates).forEach((bid) => {
    gateInputs[bid] = {
      checked: !!gates[bid],
      getAttribute: (attr) => (attr === "data-write-gate-backend" ? bid : null),
      addEventListener: () => {},
    };
  });
  const doc = {
    body: {
      dataset: { activeBackend: "dropbox", defaultBackend: "dropbox", currentFolderPath: "" },
      classList: { toggle: () => {} },
      setAttribute: () => {},
    },
    getElementById: (id) => {
      if (id === "enable-to-local") return gateInputs.local || null;
      if (id === "enable-write-dropbox") return gateInputs.dropbox || null;
      return null;
    },
    querySelector: (sel) => {
      const m = sel.match(/data-write-gate-backend="([^"]+)"/);
      if (m) return gateInputs[m[1]] || null;
      return null;
    },
    querySelectorAll: (sel) => {
      if (sel === "input[data-write-gate-backend]") return Object.values(gateInputs);
      return [];
    },
    addEventListener: () => {},
  };
  const win = { document: doc };
  const sandbox = {
    window: win,
    document: doc,
    Settings: { get: (_k, d) => d, set: () => {} },
    URLSearchParams,
    setTimeout,
    clearTimeout,
  };
  vm.runInNewContext(code, sandbox);
  return { SyncControls: win.SyncControls, gateInputs };
}

test("computeRowSyncActions enables all valid pairs, skips equal replicas, and flags unresolved destinations", () => {
  const { SyncControls } = loadSyncControls({
    gates: { local: false, dropbox: false, gdrive: false, archive: false },
  });
  const backends = [
    { id: "local", label: "Local", capabilities: { readable: true, writable: true } },
    { id: "dropbox", label: "Dropbox", capabilities: { readable: true, writable: true } },
    { id: "gdrive", label: "GDrive", capabilities: { readable: true, writable: true } },
    { id: "archive", label: "Archive", capabilities: { readable: true, writable: false } },
  ];
  const row = {
    kind: "file",
    path: "doc.txt",
    ambiguous: false,
    type_conflict: false,
    replicas: {
      local: { state: "present", equality_group: "A" },
      dropbox: { state: "present", equality_group: "A" },
      gdrive: { state: "present", equality_group: "B" },
      archive: { state: "error" },
    },
    comparison: { equality_groups: { A: ["local", "dropbox"], B: ["gdrive"] } },
  };
  const actions = SyncControls.computeRowSyncActions(row, {
    backends,
    defaultBackend: "dropbox",
    localBackend: "local",
  });
  // local<->dropbox skipped (both group A); archive not writable so never a destination.
  const pairs = Array.from(actions, (a) => `${a.sourceId}->${a.destId}`);
  assert.deepEqual(pairs.sort(), [
    "dropbox->gdrive",
    "gdrive->dropbox",
    "gdrive->local",
    "local->gdrive",
  ]);
  assert.ok(actions.every((a) => a.executable === true));
  assert.ok(actions.every((a) => a.gateEnabled === false));
  assert.ok(actions.every((a) => a.isOverwrite === true));

  // Unresolved destination state (unknown/error) is marked destUnresolved=true with Check & Copy label.
  const rowUnknown = {
    kind: "file",
    path: "late.txt",
    replicas: {
      dropbox: { state: "present", equality_group: "A" },
      gdrive: { state: "unknown" },
    },
    comparison: { equality_groups: { A: ["dropbox"] } },
  };
  const unknownActions = SyncControls.computeRowSyncActions(rowUnknown, {
    backends: backends.slice(1, 3),
    defaultBackend: "dropbox",
    localBackend: "",
  });
  assert.equal(unknownActions.length, 1);
  assert.equal(unknownActions[0].destUnresolved, true);
  assert.match(unknownActions[0].label, /Check & Copy Dropbox -> GDrive/);
});

test("computeRowSyncActions blocks ambiguous and type_conflict rows", () => {
  const { SyncControls } = loadSyncControls({ gates: { dropbox: true, gdrive: true } });
  const backends = [
    { id: "dropbox", label: "Dropbox", capabilities: { readable: true, writable: true } },
    { id: "gdrive", label: "GDrive", capabilities: { readable: true, writable: true } },
  ];
  assert.deepEqual(
    Array.from(SyncControls.computeRowSyncActions(
      { kind: "file", path: "x", ambiguous: true, replicas: { dropbox: { state: "present" }, gdrive: { state: "missing" } } },
      { backends, defaultBackend: "dropbox" },
    )),
    [],
  );
  assert.deepEqual(
    Array.from(SyncControls.computeRowSyncActions(
      { kind: "file", path: "x", type_conflict: true, replicas: { dropbox: { state: "present" }, gdrive: { state: "present" } } },
      { backends, defaultBackend: "dropbox" },
    )),
    [],
  );
});

test("renderCell keeps To Local inside the Sync menu in multi-backend mode without an extra inline button", () => {
  const { SyncControls } = loadSyncControls({ gates: { local: true, dropbox: false, gdrive: false } });
  const backends = [
    { id: "local", label: "Local", capabilities: { readable: true, writable: true } },
    { id: "dropbox", label: "Dropbox", capabilities: { readable: true, writable: true } },
    { id: "gdrive", label: "GDrive", capabilities: { readable: true, writable: true } },
  ];
  const row = {
    kind: "file",
    path: "photo.jpg",
    replicas: {
      local: { state: "missing" },
      dropbox: { state: "present", equality_group: "A" },
      gdrive: { state: "present", equality_group: "A" },
    },
    comparison: { equality_groups: { A: ["dropbox", "gdrive"] } },
  };
  const html = SyncControls.renderCell("photo.jpg", "file", "Dropbox Only", row, {
    backends,
    defaultBackend: "dropbox",
    localBackend: "local",
  });

  // No standalone inline legacy button beside the Sync menu.
  assert.doesNotMatch(html, /data-sync-direction="dropbox_to_local"/);
  assert.match(html, /class="row-sync-menu-trigger"/);
  // Copy Dropbox -> Local is inside the Sync menu popover and enabled when the local gate is checked.
  assert.match(html, /data-sync-source="dropbox" data-sync-dest="local"/);
  assert.match(html, /Copy Dropbox -&gt; Local/);
  assert.match(html, /data-sync-source="gdrive" data-sync-dest="local"/);
  assert.match(html, /Copy GDrive -&gt; Local/);
});
