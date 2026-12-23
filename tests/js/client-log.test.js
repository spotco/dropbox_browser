const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

test("ClientLogger posts /client-log without keepalive so it never starves unload sendBeacon quota", async () => {
  const source = fs.readFileSync(
    path.resolve(__dirname, "..", "..", "dropbox_browser/assets/js/client-log.js"),
    "utf8",
  );
  const fetchCalls = [];
  let cancelledBodies = 0;
  const sandbox = {
    URLSearchParams,
    console: { info() {}, log() {}, warn() {}, error() {} },
    document: {
      body: {
        dataset: {
          clientLogEnabled: "1",
          clientLogSubsystems: JSON.stringify({ video: true }),
        },
      },
    },
    window: {
      location: { href: "http://127.0.0.1:8000/" },
      console: { info() {}, log() {}, warn() {}, error() {} },
    },
    fetch(url, options) {
      fetchCalls.push({ url, options });
      return Promise.resolve({
        ok: true,
        body: {
          cancel() {
            cancelledBodies += 1;
            return Promise.resolve();
          },
        },
      });
    },
  };
  vm.runInNewContext(source, sandbox);
  const sent = sandbox.window.ClientLogger.info("video", "HLS fragment loaded", { frag_sn: 1 });
  assert.equal(sent, true);
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, "/client-log");
  assert.equal(fetchCalls[0].options.method, "POST");
  assert.notEqual(fetchCalls[0].options.keepalive, true);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(cancelledBodies, 1);
});
