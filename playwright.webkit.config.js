const path = require("path");
const { defineConfig } = require("@playwright/test");

const port = Number(process.env.PLAYWRIGHT_PORT || "8076");
const repoRoot = __dirname;

// Focused WebKit mobile check (no Chromium executablePath or Chromium-only args).
module.exports = defineConfig({
  testDir: path.join(repoRoot, "tests", "e2e"),
  timeout: 45000,
  fullyParallel: false,
  workers: 1,
  use: {
    browserName: "webkit",
    baseURL: `http://127.0.0.1:${port}`,
    trace: "on-first-retry",
  },
  projects: [
    {
      name: "mobile-webkit",
      testMatch: /client-render\.mobile-browse-ux\.spec\.js$/,
    },
  ],
});
