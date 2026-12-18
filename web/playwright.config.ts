import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "./e2e",
  timeout: 30_000,
  fullyParallel: false,
  reporter: "list",
  use: {
    baseURL: "http://127.0.0.1:15173",
    trace: "retain-on-failure",
  },
  projects: [{ name: "chrome", use: { ...devices["Desktop Chrome"], channel: "chrome" } }],
  webServer: [
    {
      command: "VITE_PORT=15173 VITE_API_TARGET=http://127.0.0.1:18000 npm run dev -- --host 127.0.0.1",
      url: "http://127.0.0.1:15173",
      reuseExistingServer: false,
      timeout: 30_000,
    },
  ],
});
