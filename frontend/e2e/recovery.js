import assert from "node:assert/strict";
import { chromium } from "playwright";

process.stdin.setEncoding("utf8");
let input = "";
for await (const chunk of process.stdin) input += chunk;
const { origin, email, password, retryPath, cancelPath } = JSON.parse(input);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const executablePath = process.env.OPSLEDGER_BROWSER_EXECUTABLE;
const browser = await chromium.launch(executablePath ? { executablePath } : {
  channel: process.platform === "win32" ? "msedge" : "chrome",
});
let stage = "sign-in";
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(6500);
  await page.goto(origin + retryPath);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in", exact: true }).press("Enter");
  const status = page.getByRole("status", { name: "Request status" });
  stage = "retry";
  await status.filter({ hasText: /^Failed$/ }).waitFor();
  await page.getByRole("heading", { name: "Outcome unknown", exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Cancel request" }).count(), 0);
  await page.getByRole("button", { name: "Retry the same adjustment" }).press("Enter");
  await page.getByRole("dialog", { name: "Retry delivery" }).getByRole("button", { name: "Confirm retry" }).press("Enter");
  await page.getByRole("heading", { name: "Receiver acknowledged" }).waitFor();
  await page.reload();
  await status.filter({ hasText: /^Succeeded$/ }).waitFor();
  await page.getByRole("region", { name: "Receiver acknowledgment" }).getByText("23 units", { exact: true }).waitFor();

  stage = "cancel";
  await page.goto(origin + cancelPath);
  await status.filter({ hasText: /^Awaiting approval$/ }).waitFor();
  await page.getByRole("button", { name: "Cancel request" }).press("Enter");
  await status.filter({ hasText: /^Cancelled$/ }).waitFor();
  await page.reload();
  await status.filter({ hasText: /^Cancelled$/ }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Approve adjustment" }).count(), 0);
} catch {
  console.error(stage);
  process.exitCode = 1;
} finally {
  await browser.close();
}
