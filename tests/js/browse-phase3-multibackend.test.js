const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href);
}

test("browse api and navigation round-trip backend and active_only while omitting default backend in page href", async () => {
  const api = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/api.js");
  const nav = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/navigation.js");

  assert.equal(
    api.buildBrowseListingEndpoint({path: "Docs", backend: "gdrive", activeOnly: true}),
    "/browse/endpoints/listing?path=Docs&backend=gdrive&active_only=1&path_schema=2",
  );
  assert.equal(
    api.buildBrowsePageHref({path: "Docs", backend: "gdrive", defaultBackend: "dropbox", activeOnly: true}),
    "/?path=Docs&backend=gdrive&active_only=1&path_schema=2",
  );
  assert.equal(
    api.buildBrowsePageHref({path: "Docs", backend: "dropbox", defaultBackend: "dropbox", activeOnly: false}),
    "/?path=Docs&path_schema=2",
  );

  const parsed = nav.readBrowseLocation("?path=Docs&backend=gdrive&active_only=1&path_schema=2");
  assert.equal(parsed.path, "Docs");
  assert.equal(parsed.backend, "gdrive");
  assert.equal(parsed.activeOnly, true);
});

test("isConfirmedActivePresent and activeOnly filter require present state on active backend (no local fallback)", async () => {
  const search = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/search.js");
  const rows = [
    {
      id: "file:active.txt",
      display_name: "active.txt",
      kind: "file",
      type_label: "TXT",
      status_label: "GDrive Only",
      replicas: {local: {state: "missing"}, dropbox: {state: "missing"}, gdrive: {state: "present"}},
    },
    {
      id: "file:local_fallback.txt",
      display_name: "local_fallback.txt",
      kind: "file",
      type_label: "TXT",
      status_label: "Local Only",
      replicas: {local: {state: "present"}, dropbox: {state: "missing"}, gdrive: {state: "missing"}},
    },
    {
      id: "file:stale_active.txt",
      display_name: "stale_active.txt",
      kind: "file",
      type_label: "TXT",
      status_label: "Stale",
      replicas: {local: {state: "missing"}, dropbox: {state: "missing"}, gdrive: {state: "stale"}},
    },
    {
      id: "file:inactive_cloud.txt",
      display_name: "inactive_cloud.txt",
      kind: "file",
      type_label: "TXT",
      status_label: "Dropbox Only",
      replicas: {local: {state: "missing"}, dropbox: {state: "present"}, gdrive: {state: "missing"}},
    },
  ];

  assert.equal(search.isConfirmedActivePresent(rows[0], "gdrive"), true);
  assert.equal(search.isConfirmedActivePresent(rows[1], "gdrive"), false);
  assert.equal(search.isConfirmedActivePresent(rows[2], "gdrive"), false);
  assert.equal(search.isConfirmedActivePresent(rows[3], "gdrive"), false);

  const filtered = search.filterBrowseRows(rows, {}, {activeOnly: true, activeBackend: "gdrive"});
  assert.deepEqual(filtered.map((r) => r.id), ["file:active.txt"]);
});

test("reconcileBrowseRows deduplicates by stable id and enforces activeOnly", async () => {
  const stateMod = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/state.js");
  const rows = [
    {id: "file:a.txt", kind: "file", path: "a.txt", replicas: {gdrive: {state: "present"}}},
    {id: "file:a.txt", kind: "file", path: "a.txt", replicas: {gdrive: {state: "present"}}},
    {id: "file:b.txt", kind: "file", path: "b.txt", replicas: {gdrive: {state: "missing"}, dropbox: {state: "present"}}},
  ];
  const mergedAll = stateMod.reconcileBrowseRows([], rows, {activeBackend: "gdrive", activeOnly: false});
  assert.deepEqual(mergedAll.map((r) => r.id), ["file:a.txt", "file:b.txt"]);
  const mergedActiveOnly = stateMod.reconcileBrowseRows([], rows, {activeBackend: "gdrive", activeOnly: true});
  assert.deepEqual(mergedActiveOnly.map((r) => r.id), ["file:a.txt"]);
});

test("status module renders stable replica strip, equality groups, non-content-identity note, and 5+ backend compaction", async () => {
  const status = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/status.js");
  const fourBackends = [
    {id: "local", display_name: "Local", short_label: "L", is_local: true},
    {id: "dropbox", display_name: "Dropbox", short_label: "D", is_local: false},
    {id: "gdrive", display_name: "GDrive <Main>", short_label: "G", is_local: false},
    {id: "archive", display_name: "Archive", short_label: "A", is_local: false},
  ];
  const row = {
    id: "file:report.pdf",
    display_name: "report.pdf",
    path: "report.pdf",
    kind: "file",
    status_label: "Has Diffs",
    metadata_source: "gdrive",
    read_source: "gdrive",
    readable_in_active_view: true,
    replicas: {
      local: {state: "present", size: 100},
      dropbox: {state: "present", size: 100},
      gdrive: {state: "present", size: 250},
      archive: {state: "error", error: "offline"},
    },
    comparison: {
      complete: true,
      equality_groups: {local: "A", dropbox: "A", gdrive: "B"},
    },
  };

  const model = status.buildStatusStripModel(row, fourBackends, "gdrive");
  assert.equal(model.compacted, false);
  assert.deepEqual(model.visibleBadges.map((b) => b.text), ["L:A", "D:A", "G:B", "A:!"]);
  assert.match(model.nonContentIdentityNote, /not content/i);

  const html = status.renderStatusCellHtml(row, fourBackends, "gdrive");
  assert.match(html, /browse-status-trigger/);
  assert.match(html, /GDrive &lt;Main&gt;/);
  assert.doesNotMatch(html, /<Main>/);

  const sixBackends = [
    ...fourBackends,
    {id: "onedrive", display_name: "OneDrive", short_label: "O", is_local: false},
    {id: "b2", display_name: "Backblaze", short_label: "B", is_local: false},
  ];
  const compactModel = status.buildStatusStripModel(row, sixBackends, "gdrive");
  assert.equal(compactModel.compacted, true);
  assert.equal(compactModel.visibleBadges.length, 3);
  assert.equal(compactModel.hiddenCount, 3);
  assert.equal(compactModel.aggregateText, "3/6 (+3)");

  const detail = status.buildStatusDetailModel(row, fourBackends, "gdrive");
  assert.equal(detail.metadataSourceLabel, "GDrive <Main>");
  assert.equal(detail.readSourceLabel, "GDrive <Main>");
  assert.equal(detail.items[3].detailReason, "offline");
});

test("renderBrowseRowsBody suppresses Preview/Download and file links for inactive-cloud-only rows", async () => {
  const render = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/render.js");
  const context = {
    activeBackend: "gdrive",
    defaultBackend: "dropbox",
    localBackend: "local",
    backends: [
      {id: "local", display_name: "Local", short_label: "L", is_local: true},
      {id: "dropbox", display_name: "Dropbox", short_label: "D", is_local: false},
      {id: "gdrive", display_name: "GDrive", short_label: "G", is_local: false},
    ],
  };
  const inactiveRow = {
    id: "file:only-dropbox.txt",
    display_name: "only-dropbox.txt",
    path: "only-dropbox.txt",
    kind: "file",
    type_label: "TXT",
    icon_href: "/assets/icons/material-icon-theme/document.svg",
    status_label: "Dropbox Only",
    status_class: "remote",
    size_display: "12 B",
    date_display: "2026-01-01",
    sort_name: "only-dropbox.txt",
    sort_date: 1,
    preview_href: null,
    download_href: null,
    readable_in_active_view: false,
    metadata_source: "dropbox",
    read_source: null,
    replicas: {
      local: {state: "missing"},
      dropbox: {state: "present", size: 12},
      gdrive: {state: "missing"},
    },
    comparison: {complete: true, equality_groups: {dropbox: "A"}},
  };
  const html = render.renderBrowseRowsBody([inactiveRow], context);
  assert.match(html, /name-unreadable/);
  assert.match(html, /On Dropbox \(switch backend to open\)/);
  assert.doesNotMatch(html, />Preview</);
  assert.doesNotMatch(html, />Download</);

  const ambiguousOnActiveRow = {
    id: "file:dup.pptx",
    path: "dup.pptx",
    display_name: "dup.pptx",
    kind: "file",
    type_label: "pptx",
    icon_href: "/assets/icons/file.svg",
    size_display: "\u2014",
    date_display: "",
    status_label: "Ambiguous",
    status_class: "ambiguous",
    preview_href: null,
    download_href: null,
    readable_in_active_view: false,
    metadata_source: "gdrive",
    read_source: null,
    replicas: {
      local: {state: "missing"},
      dropbox: {state: "missing"},
      gdrive: {state: "ambiguous"},
    },
    comparison: {complete: true, ambiguous: true, equality_groups: {}},
  };
  const ambHtml = render.renderBrowseRowsBody([ambiguousOnActiveRow], context);
  assert.match(ambHtml, /Ambiguous duplicate on GDrive/);
  assert.doesNotMatch(ambHtml, /switch backend to open/);
});
