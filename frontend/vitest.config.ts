import { playwright } from "@vitest/browser-playwright";
import { defineConfig } from "vitest/config";

const executablePath = process.env.OPSLEDGER_BROWSER_EXECUTABLE;
const channel = process.platform === "win32" ? "msedge" : "chrome";

export default defineConfig({
  server: { host: "127.0.0.1" },
  test: {
    include: ["browser/**/*.test.tsx"],
    attachmentsDir: ".cache/component-test-attachments",
    browser: {
      enabled: true,
      headless: true,
      provider: playwright({ launchOptions: executablePath ? { executablePath } : { channel } }),
      instances: [{ browser: "chromium" }],
    },
  },
});
