import { defineConfig } from "@playwright/test";
import { python } from "./e2e/helpers/python";

export default defineConfig({
  testDir: "./e2e",
  timeout: 60_000,
  expect: {
    timeout: 10_000,
  },
  fullyParallel: false,
  workers: 1,
  webServer: [
    { command: `"${python}" e2e/helpers/test_backend.py`, url: "http://127.0.0.1:8787/openapi.json" },
    { command: "pnpm run dev --port 5173 --strictPort", url: "http://127.0.0.1:5173",
      env: { VITE_API_TARGET: "http://127.0.0.1:8787" } },
  ],
  use: {
    baseURL: "http://127.0.0.1:5173",
    channel: "chrome",
    headless: true,
    viewport: { width: 1440, height: 900 },
  },
});
