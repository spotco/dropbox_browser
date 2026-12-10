const path = require("node:path");
const {pathToFileURL} = require("node:url");
const test = require("node:test");
const assert = require("node:assert/strict");

async function importModuleFromWorkspace(relativePath) {
  const absolutePath = path.resolve(__dirname, "..", "..", relativePath);
  return import(pathToFileURL(absolutePath).href);
}

test("normalizeBrowsePath accepts canonical spelling and rejects malformed paths", async () => {
  const browseApi = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/api.js");

  assert.equal(browseApi.normalizeBrowsePath(""), "");
  assert.equal(browseApi.normalizeBrowsePath("Music/Album"), "Music/Album");
  assert.equal(browseApi.normalizeBrowsePath("Music/100%25.txt"), "Music/100%25.txt");
  assert.equal(browseApi.normalizeBrowsePath("Music/%2541.txt"), "Music/%2541.txt");
  assert.equal(browseApi.normalizeBrowsePath("a%2Fb"), "a%2Fb");
  assert.equal(browseApi.normalizeBrowsePath("a%5Cb"), "a%5Cb");
  assert.equal(browseApi.normalizeBrowsePath("a%2fb/b%5cc"), "a%2Fb/b%5Cc");
  assert.equal(browseApi.normalizeBrowsePath("Music/song.mp3 "), "Music/song.mp3 ");
  assert.equal(browseApi.normalizeBrowsePath("  song.mp3"), "  song.mp3");
  assert.equal(browseApi.normalizeBrowsePath("track: live"), "track: live");
  assert.equal(browseApi.normalizeBrowsePath("C:foo"), "C:foo");
  assert.equal(browseApi.normalizeBrowsePath("\u97f3\u697d/\u{1F3B5}"), "\u97f3\u697d/\u{1F3B5}");
  assert.equal(browseApi.canonicalSegmentToLogical("100%25"), "100%");
  assert.equal(browseApi.canonicalSegmentToLogical("%2541"), "%41");
  assert.equal(browseApi.canonicalSegmentToLogical("%2525"), "%25");
  assert.equal(browseApi.canonicalSegmentToLogical("%2F"), "/");
  assert.equal(browseApi.canonicalSegmentToLogical("%5C"), "\\");
  assert.equal(browseApi.logicalBasename("Music/100%25.txt"), "100%.txt");
  assert.equal(browseApi.logicalBasename("Music/%2541.txt"), "%41.txt");

  for (const rejected of [
    "music\\albums",
    "/Music",
    "Music/",
    "Music//Album",
    "Music/./Album",
    "..",
    "Music/../Album",
    ".",
    "C:",
    "c:",
    "C:/Windows",
    "100%",
    "%41",
    "%2e",
    "%2e/%2e",
    "%",
    "100%2",
    "a%",
    "a/\u0000",
    "a/\u007f",
  ]) {
    assert.throws(() => browseApi.normalizeBrowsePath(rejected), /Invalid canonical path/, rejected);
  }
});

test("buildBrowseListingEndpoint emits canonical browse query params", async () => {
  const browseApi = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/api.js");

  assert.equal(
    browseApi.buildBrowseListingEndpoint({ path: "Music/Album", sort: "date", dir: "desc", refresh: true }),
    "/browse/endpoints/listing?path=Music%2FAlbum&sort=date&dir=desc&refresh=1&path_schema=2",
  );
  assert.equal(
    browseApi.buildBrowseListingEndpoint({ path: "", sort: "bogus", dir: "sideways", refresh: false }),
    "/browse/endpoints/listing?path_schema=2",
  );
  assert.equal(
    browseApi.buildBrowseListingEndpoint({ path: "Music/100%25.txt" }),
    "/browse/endpoints/listing?path=Music%2F100%2525.txt&path_schema=2",
  );
});

test("buildBrowsePageHref omits sort and direction params", async () => {
  const browseApi = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/api.js");

  assert.equal(
    browseApi.buildBrowsePageHref({ path: "Music" }),
    "/?path=Music&path_schema=2",
  );
  assert.equal(
    browseApi.buildBrowsePageHref({ path: "Music", sort: "size", dir: "desc" }),
    "/?path=Music&path_schema=2",
  );
  assert.equal(
    browseApi.buildBrowsePageHref({
      path: "Music",
      filters: { query: "mix", kind: "file", status: "Dropbox Only", type: "audio" },
    }),
    "/?path=Music&path_schema=2&q=mix&kind=file&status=Dropbox+Only&type=audio",
  );
  assert.equal(
    browseApi.buildBrowsePageHref({ path: "Music/Album", reveal: "Music/Album/Track.m4a" }),
    "/?path=Music%2FAlbum&reveal=Music%2FAlbum%2FTrack.m4a&path_schema=2",
  );
  assert.equal(
    browseApi.buildBrowsePageHref(
      { path: "folder" },
      "?path=folder&music_playlist_sync_path=folder%2Fplaylists.json&video_playlist_sync_path=folder%2Fvideos.json",
    ),
    "/?path=folder&path_schema=2&music_playlist_sync_path=folder%2Fplaylists.json&video_playlist_sync_path=folder%2Fvideos.json",
  );
  assert.equal(
    browseApi.buildBrowsePageHref(
      { path: "folder", filters: { query: "mix" } },
      "?q=old&music_playlist_sync_path=kept.json",
    ),
    "/?path=folder&path_schema=2&q=mix&music_playlist_sync_path=kept.json",
  );
});

test("buildFolderInfoQuery appends repeated paths and current folder", async () => {
  const folderInfo = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/folder-info.js");

  assert.equal(
    folderInfo.buildFolderInfoQuery(["Music", "Music/Album"], "Music"),
    "/folder-info?paths=Music&paths=Music%2FAlbum&current=Music&path_schema=2",
  );
});

test("readBrowseLocation ignores legacy sort state in URL search", async () => {
  const navigation = await importModuleFromWorkspace("dropbox_browser/assets/js/browse/navigation.js");

  assert.deepEqual(
    navigation.readBrowseLocation("?path=Music%2FAlbum&sort=date&dir=desc&refresh=1&q=mix&kind=file&status=Dropbox+Only&type=audio"),
    {
      path: "Music/Album",
      reveal: "",
      sort: "name",
      dir: "asc",
      backend: "",
      activeOnly: false,
      refresh: true,
      filters: { query: "mix", kind: "file", status: "Dropbox Only", type: "audio" },
    },
  );
  assert.deepEqual(
    navigation.readBrowseLocation("?path=Music%2FAlbum&reveal=Music%2FAlbum%2FTrack.m4a"),
    {
      path: "Music/Album",
      reveal: "Music/Album/Track.m4a",
      sort: "name",
      dir: "asc",
      backend: "",
      activeOnly: false,
      refresh: false,
      filters: { query: "", kind: "all", status: "all", type: "all" },
    },
  );
  assert.deepEqual(
    navigation.readBrowseLocation("?path=Music%2F100%2525.txt"),
    {
      path: "Music/100%25.txt",
      reveal: "",
      sort: "name",
      dir: "asc",
      backend: "",
      activeOnly: false,
      refresh: false,
      filters: { query: "", kind: "all", status: "all", type: "all" },
    },
  );
  assert.deepEqual(
    navigation.readBrowseLocation("?path=..%2Fbad&sort=nope"),
    {
      path: "",
      reveal: "",
      sort: "name",
      dir: "asc",
      backend: "",
      activeOnly: false,
      refresh: false,
      filters: { query: "", kind: "all", status: "all", type: "all" },
    },
  );
});
