const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const compactModuleUrl = pathToFileURL(
  path.resolve(__dirname, "../../dropbox_browser/assets/js/browse/compact.js"),
).href;

test("pyQuotePlus matches Python urllib.parse.quote_plus semantics", async () => {
  const { pyQuotePlus } = await import(compactModuleUrl);
  assert.equal(pyQuotePlus("Camera Uploads/a b.jpg"), "Camera+Uploads%2Fa+b.jpg");
  assert.equal(pyQuotePlus("track! (1) 'test'*"), "track%21+%281%29+%27test%27%2A");
  assert.equal(pyQuotePlus("100%25+done"), "100%2525%2Bdone");
});

test("hydrateBrowseListingPayload passes non-compact payloads through untouched", async () => {
  const { hydrateBrowseListingPayload, materializeBrowseRow } = await import(compactModuleUrl);
  const plain = { rows: [{ id: "file:a.txt", display_name: "a.txt" }] };
  const result = hydrateBrowseListingPayload(plain);
  assert.strictEqual(result, plain);
  assert.strictEqual(materializeBrowseRow(plain.rows[0]), plain.rows[0]);
});

test("hydrateBrowseListingPayload hydrates compact rows lazily and supports mutation shadowing", async () => {
  const { hydrateBrowseListingPayload, materializeBrowseRow } = await import(compactModuleUrl);
  const comparison0 = {
    policy: "name_type_size",
    content_identity: false,
    complete: true,
    partial: false,
    all_equal: true,
    known_diff: false,
    type_conflict: false,
    ambiguous: false,
    pending_backends: [],
    error_backends: [],
    ambiguous_backends: [],
    unsupported_backends: [],
    equality_groups: { A: ["local", "dropbox"] },
  };
  const payload = {
    compact_schema: 1,
    page: { path: "Camera Uploads" },
    compact_meta: {
      active_backend_id: "dropbox",
      quoted_active_id: "dropbox",
      local_backend_id: "local",
      quoted_local_id: "local",
      route_extras_query: "",
      local_path_prefix: "/data/local/",
      backends: [
        { backend_id: "local", label: "Local", short_label: "L" },
        { backend_id: "dropbox", label: "Dropbox", short_label: "D" },
      ],
      type_table: ["jpg", "folder"],
      icon_table: ["image.svg", "folder.svg"],
      status_table: ["Synced", "Loading"],
      str_table: ["local", "dropbox"],
      state_table: ["present", "missing"],
      sync_dirs_table: [[]],
      comparison_table: [comparison0],
    },
    rows: [
      [
        "IMG_001.jpg",
        null,
        2 | 4 | 8 | 32 | 128 | 512,
        0,
        0,
        0,
        0,
        "1.0 KB",
        "",
        "2026-01-01 00:00",
        null,
        1024,
        1767225600,
        "Camera Uploads/IMG_001.jpg",
        0,
        0,
        0,
        0,
        0,
        [
          [0, 1024, 1767225600, "A"],
          [0, 1024, 1767225600, "A"],
        ],
      ],
      [
        "Subfolder",
        null,
        1 | 2 | 128 | 512,
        1,
        1,
        1,
        null,
        "—",
        "3 files",
        "—",
        null,
        0,
        0,
        null,
        null,
        0,
        0,
        1,
        null,
        [
          [1, null, null, null],
          [0, 500, 1767225600, null, { metadata_complete: false, file_count: 3, complete: false }],
        ],
      ],
    ],
  };

  hydrateBrowseListingPayload(payload);
  const [imgRow, dirRow] = payload.rows;

  assert.equal(imgRow.id, "file:Camera Uploads/IMG_001.jpg");
  assert.equal(imgRow.icon_href, "/assets/icons/material-icon-theme/image.svg");
  assert.equal(imgRow.status_class, "both");
  assert.equal(imgRow.sort_name, "img_001.jpg");
  assert.equal(imgRow.local_copy_path, "/data/local/Camera Uploads/IMG_001.jpg");
  assert.equal(
    imgRow.original_file_href,
    "/file?backend=dropbox&path=Camera+Uploads%2FIMG_001.jpg&path_schema=2&pinned_backend=local",
  );
  assert.equal(
    imgRow.thumbnail_href,
    "/thumbnail?backend=dropbox&path=Camera+Uploads%2FIMG_001.jpg&path_schema=2&pinned_backend=local",
  );
  assert.equal(imgRow.preview_href, imgRow.original_file_href);
  assert.equal(imgRow.replicas.local.label, "Local");
  assert.equal(imgRow.replicas.dropbox.exact_name, "IMG_001.jpg");
  assert.strictEqual(imgRow.comparison, comparison0);

  assert.equal(dirRow.folder_href, "/?path=Camera+Uploads%2FSubfolder&path_schema=2");
  assert.equal(dirRow.replicas.local.state, "missing");
  assert.equal(dirRow.replicas.local.exact_name, null);
  assert.equal(dirRow.replicas.dropbox.file_count, 3);
  assert.equal(dirRow.replicas.dropbox.metadata_complete, false);

  // folder-info.js mutates status_label, status_class, sort_status, replicas, and sync in place
  dirRow.status_label = "Synced";
  dirRow.status_class = "both";
  dirRow.sort_status = "Synced";
  dirRow.replicas = { dropbox: { state: "present", label: "Dropbox" } };
  assert.equal(dirRow.status_class, "both");
  assert.equal(dirRow.sort_status, "Synced");
  assert.deepEqual(dirRow.replicas, { dropbox: { state: "present", label: "Dropbox" } });

  // materializeBrowseRow creates a plain own-property object compatible with Object.assign
  const plain = Object.assign({}, materializeBrowseRow(imgRow));
  assert.equal(plain.original_file_href, imgRow.original_file_href);
  assert.equal(plain.thumbnail_href, imgRow.thumbnail_href);
  assert.equal(plain.id, imgRow.id);
  assert.equal(plain.replicas.dropbox.size, 1024);
});
