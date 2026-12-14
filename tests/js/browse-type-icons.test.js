const fs = require("node:fs");
const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href);
}

test("all vendored file-type SVG icons exist on disk and have a square viewBox", async () => {
  const typeIcons = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/type-icons.js");
  const iconDir = path.resolve(__dirname, "..", "..", "dropbox_browser", "assets", "icons", "file-type-icons");
  const files = new Set([
    typeIcons.FOLDER_TYPE_ICON,
    typeIcons.EXTENSIONLESS_TYPE_ICON,
    ...Object.values(typeIcons.VENDORED_TYPE_ICONS),
  ]);

  assert.ok(files.size >= 150, `expected broad icon coverage, got ${files.size}`);
  for (const fname of files) {
    const fullPath = path.join(iconDir, fname);
    assert.ok(fs.existsSync(fullPath), `missing vendored icon: ${fname}`);
    const content = fs.readFileSync(fullPath, "utf8");
    assert.match(content, /viewBox="0 0 100 100"/, `icon ${fname} should be 100x100 square`);
  }
});

test("resolveTypeIcon returns vendored icons and rich tooltips for folders, known files, and extensionless files", async () => {
  const typeIcons = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/type-icons.js");

  const folder = typeIcons.resolveTypeIcon({ kind: "folder", type_label: "folder" });
  assert.equal(folder.src, "/assets/icons/file-type-icons/folder.svg");
  assert.equal(folder.tooltip, "Folder");
  assert.equal(folder.isGenerated, false);

  const png = typeIcons.resolveTypeIcon({ kind: "file", type_label: "PNG" });
  assert.equal(png.src, "/assets/icons/file-type-icons/image.svg");
  assert.equal(png.tooltip, ".PNG (Portable Network Graphics)");
  assert.equal(png.isGenerated, false);

  const dottedPng = typeIcons.resolveTypeIcon({ kind: "file", type_label: ".png" });
  assert.equal(dottedPng.src, "/assets/icons/file-type-icons/image.svg");
  assert.equal(dottedPng.tooltip, ".PNG (Portable Network Graphics)");

  const pdf = typeIcons.resolveTypeIcon({ kind: "file", type_label: "pdf" });
  assert.equal(pdf.src, "/assets/icons/file-type-icons/pdf.svg");
  assert.equal(pdf.tooltip, ".PDF (Portable Document Format)");
  assert.equal(pdf.isGenerated, false);

  const mp4 = typeIcons.resolveTypeIcon({ kind: "file", type_label: "mp4" });
  assert.equal(mp4.src, "/assets/icons/file-type-icons/video.svg");
  assert.equal(mp4.tooltip, ".MP4 (MPEG-4 Video)");
  assert.equal(mp4.isGenerated, false);

  const extensionless = typeIcons.resolveTypeIcon({ kind: "file", type_label: "file" });
  assert.equal(extensionless.src, "/assets/icons/file-type-icons/blank.svg");
  assert.equal(extensionless.tooltip, "File (No Extension)");
  assert.equal(extensionless.isGenerated, false);

  // A file literally named "foo.folder" should not masquerade as a directory icon.
  const dotFolderFile = typeIcons.resolveTypeIcon({ kind: "file", type_label: "folder" });
  assert.equal(dotFolderFile.isGenerated, true);
  assert.equal(dotFolderFile.tooltip, ".FOLDER File");
});

test("unknown extensions generate cached square SVG badges with multi-line layout for long extensions", async () => {
  const typeIcons = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/type-icons.js");
  typeIcons.clearFallbackTypeSvgCache();

  const pvm = typeIcons.resolveTypeIcon({ kind: "file", type_label: "pvm" });
  assert.equal(pvm.isGenerated, true);
  assert.equal(pvm.tooltip, ".PVM (Parallels Virtual Machine)");
  assert.ok(pvm.src.startsWith("data:image/svg+xml;charset=utf-8,"));
  const decodedPvm = decodeURIComponent(pvm.src.slice("data:image/svg+xml;charset=utf-8,".length));
  assert.match(decodedPvm, /viewBox="0 0 100 100"/);
  assert.match(decodedPvm, />PVM<\/text>/);

  // Cached lookup returns the exact same data URI.
  const pvmAgain = typeIcons.resolveTypeIcon({ kind: "file", type_label: "PVM" });
  assert.equal(pvmAgain.src, pvm.src);

  // 4-letter unknown extension stays on 1 line.
  const fourLetter = typeIcons.layoutBadgeLines("mbox");
  assert.deepEqual(fourLetter.lines, ["MBOX"]);

  // 5-8 letter extension wraps cleanly into 2 lines.
  const sevenLetter = typeIcons.layoutBadgeLines("parquet");
  assert.deepEqual(sevenLetter.lines, ["PARQ", "UET"]);

  // >8 letter extension truncates with ellipsis on 2 lines while tooltip keeps full extension.
  const longLayout = typeIcons.layoutBadgeLines("superlongext");
  assert.deepEqual(longLayout.lines, ["SUPE", "RLO\u2026"]);
  const longResolved = typeIcons.resolveTypeIcon({ kind: "file", type_label: "superlongext" });
  assert.equal(longResolved.tooltip, ".SUPERLONGEXT File");

  // Special characters are XML-escaped safely inside generated SVG.
  const weirdSvg = typeIcons.generateFallbackTypeSvg("a&b<");
  assert.match(weirdSvg, /A&amp;B&lt;/);
});

test("renderBrowseRowsBody renders square type icons and hover tooltips in col-type", async () => {
  global.window = { SyncControls: null };
  const render = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/render.js");
  const html = render.renderBrowseRowsBody([
    {
      id: "folder:photos",
      display_name: "Photos",
      path: "Photos",
      kind: "folder",
      remote: true,
      local: true,
      type_label: "folder",
      icon_href: "/assets/icons/material-icon-theme/folder-base.svg",
      status_label: "Synced",
      status_class: "both",
      size_display: "10 MB",
      count_display: "2 files",
      date_display: "2025-01-01 00:00",
      metadata_complete: true,
      sort_name: "photos",
      sort_date: 1,
      folder_href: "/?path=Photos",
      sync: { allowed: false, directions: [] },
    },
    {
      id: "file:diagram.png",
      display_name: "diagram.png",
      path: "diagram.png",
      kind: "file",
      remote: true,
      local: false,
      type_label: "png",
      icon_href: "/assets/icons/material-icon-theme/image.svg",
      status_label: "Dropbox Only",
      status_class: "remote",
      size_display: "12 KB",
      count_display: "",
      date_display: "2025-01-02 00:00",
      metadata_complete: true,
      sort_name: "diagram.png",
      sort_date: 2,
      preview_href: "/file?path=diagram.png&source=remote",
      download_href: "/download?path=diagram.png&source=remote",
      sync: { allowed: false, directions: [] },
    },
    {
      id: "file:archive.mbox",
      display_name: "archive.mbox",
      path: "archive.mbox",
      kind: "file",
      remote: true,
      local: false,
      type_label: "mbox",
      icon_href: "/assets/icons/material-icon-theme/document.svg",
      status_label: "Dropbox Only",
      status_class: "remote",
      size_display: "4 MB",
      count_display: "",
      date_display: "2025-01-03 00:00",
      metadata_complete: true,
      sort_name: "archive.mbox",
      sort_date: 3,
      preview_href: "/file?path=archive.mbox&source=remote",
      download_href: "/download?path=archive.mbox&source=remote",
      sync: { allowed: false, directions: [] },
    },
  ]);

  assert.match(html, /class="type-icon-wrap" title="Folder" data-type-label="folder"/);
  assert.match(html, /class="type-icon" src="\/assets\/icons\/file-type-icons\/folder\.svg" alt="Folder" title="Folder"/);
  assert.match(html, /class="type-icon-wrap" title="\.PNG \(Portable Network Graphics\)" data-type-label="png"/);
  assert.match(html, /class="type-icon" src="\/assets\/icons\/file-type-icons\/image\.svg" alt="\.PNG \(Portable Network Graphics\)" title="\.PNG \(Portable Network Graphics\)"/);
  assert.match(html, /class="type-icon-wrap" title="\.MBOX \(Mailbox Email Archive\)" data-type-label="mbox" data-type-icon-generated="1"/);
  assert.match(html, /class="type-icon" src="data:image\/svg\+xml;charset=utf-8,/);
});
