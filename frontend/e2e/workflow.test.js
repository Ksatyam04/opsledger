import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { mkdir } from "node:fs/promises";
import test from "node:test";
import { chromium } from "playwright";

test("a fresh browser adjustment survives reload and a different tenant is denied", { timeout: 45_000 }, async () => {
  const origin = process.env.OPSLEDGER_TEST_ORIGIN;
  assert.match(origin ?? "", /^http:\/\/127\.0\.0\.1:\d+$/);
  const executablePath = process.env.OPSLEDGER_BROWSER_EXECUTABLE;
  const browser = await chromium.launch(executablePath ? { executablePath } : {
    channel: process.platform === "win32" ? "msedge" : "chrome",
  });
  try {
    const owner = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    const editor = await browser.newPage({ viewport: { width: 390, height: 850 } });
    const outsider = await browser.newPage();
    async function register(page, role) {
      const email = "o04-" + role + "-" + randomUUID() + "@opsledger.example";
      page.setDefaultTimeout(6500);
      await page.goto(origin);
      await page.getByRole("button", { name: "Create a local account" }).click();
      await page.getByLabel("Email").fill(email);
      await page.getByLabel("Password").fill(randomBytes(24).toString("base64url"));
      await page.getByRole("button", { name: "Register", exact: true }).click();
      await page.getByRole("heading", { name: "Workspaces", exact: true }).waitFor();
      return email;
    }

    await register(owner, "owner");
    const editorEmail = await register(editor, "editor");
    await register(outsider, "outsider");
    async function workspace(page, title) {
      await page.getByLabel("Workspace name").fill(title);
      await page.getByRole("button", { name: "Create workspace" }).click();
      await page.waitForURL("**/workspaces/*/requests");
      return new URL(page.url()).pathname.split("/")[2];
    }
    const tenant = await workspace(owner, "O04 synthetic receiving workspace");
    const other = await workspace(outsider, "O04 synthetic isolated workspace");

    await owner.getByRole("link", { name: "Settings" }).click();
    await owner.getByLabel("Registered email").fill(editorEmail);
    await owner.getByRole("button", { name: "Add member" }).click();
    await owner.getByText("Saved.", { exact: true }).waitFor();
    await owner.getByRole("link", { name: "Inventory" }).click();
    await owner.getByLabel("SKU", { exact: true }).fill("O04-BROWSER-STOCK");
    await owner.getByLabel("Item name").fill("Synthetic browser stock");
    await owner.getByLabel("Initial units").fill("20");
    await owner.getByRole("button", { name: "Create item" }).click();
    await owner.getByRole("rowheader", { name: "O04-BROWSER-STOCK" }).waitFor();
    await owner.getByRole("link", { name: "Workflows" }).click();
    await owner.getByRole("button", { name: "Add local receiver" }).click();
    await owner.getByLabel("Workflow name").fill("Browser inventory adjustment");
    await owner.getByLabel("Maximum absolute quantity").fill("10");
    await owner.getByLabel("Minimum reason length").fill("10");
    await owner.getByRole("button", { name: "Create draft" }).click();
    await owner.getByRole("link", { name: "Browser inventory adjustment" }).click();
    await owner.getByRole("button", { name: "Publish workflow" }).click();
    await owner.getByText(/Published version 1/).waitFor();

    await editor.reload();
    await editor.getByRole("link", { name: "O04 synthetic receiving workspace" }).click();
    await editor.getByRole("link", { name: "New adjustment" }).click();
    await editor.getByLabel("Inventory item").selectOption("O04-BROWSER-STOCK");
    await editor.getByText(/Current stock snapshot: 20 units/).waitFor();
    await editor.getByLabel("Quantity change").fill("+7");
    await editor.getByLabel("Reason").fill("Synthetic browser stock recount");
    await editor.getByRole("button", { name: "Submit adjustment" }).press("Enter");
    await editor.waitForURL(url => /\/requests\/[0-9a-f-]{36}$/.test(url.pathname));
    const detail = editor.url();
    const request = new URL(detail).pathname.split("/").at(-1);
    await editor.getByRole("status", { name: "Request status" }).filter({ hasText: /^Awaiting approval$/ }).waitFor();
    assert.equal(await editor.getByRole("button", { name: "Approve adjustment" }).count(), 0);

    await owner.getByRole("link", { name: "Approvals" }).click();
    await owner.getByRole("link", { name: "Review O04-BROWSER-STOCK (+7)" }).click();
    await owner.getByText("Synthetic browser stock recount", { exact: true }).waitFor();
    await owner.getByText("Add 7 units to SKU O04-BROWSER-STOCK.", { exact: true }).waitFor();
    assert.equal(await owner.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    const capture = process.env.OPSLEDGER_CAPTURE_BROWSER === "1";
    if (capture) {
      await mkdir(".cache/o04-browser", { recursive: true });
      await owner.screenshot({ path: ".cache/o04-browser/desktop-approval.png", fullPage: true });
    }
    await owner.getByLabel("Decision note (optional)").fill("Synthetic owner verification");
    await owner.getByRole("button", { name: "Approve adjustment" }).press("Enter");
    await owner.getByRole("heading", { name: "Receiver acknowledged" }).waitFor();
    await editor.reload();
    await editor.getByRole("status", { name: "Request status" }).filter({ hasText: /^Succeeded$/ }).waitFor();
    const timeline = editor.getByRole("region", { name: "Request timeline" });
    await timeline.getByText("Succeeded", { exact: true }).nth(2).waitFor();
    assert.equal(await timeline.locator("time[datetime]").count(), 3);
    await editor.getByRole("region", { name: "Receiver acknowledgment" }).getByText("27 units", { exact: true }).waitFor();
    assert.equal(await editor.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    if (capture) await editor.screenshot({ path: ".cache/o04-browser/mobile-acknowledgment.png", fullPage: true });
    await editor.getByRole("link", { name: "View inventory" }).click();
    const current = editor.getByRole("row").filter({ hasText: "O04-BROWSER-STOCK" }).getByRole("cell", { name: "27", exact: true });
    await current.waitFor();
    await editor.reload();
    await current.waitFor();

    await outsider.goto(detail);
    await outsider.getByRole("heading", { name: "Workspace unavailable" }).waitFor();
    const denied = await outsider.request.get(origin + "/api/v1/tenants/" + tenant + "/requests/" + request);
    assert.equal(denied.status(), 404);
    assert.equal((await denied.json()).code, "TENANT_NOT_FOUND");
    await outsider.goto(origin + "/workspaces/" + other + "/requests/" + request);
    await outsider.getByRole("heading", { name: "Access restricted" }).waitFor();
    const guessed = await outsider.request.get(origin + "/api/v1/tenants/" + other + "/requests/" + request);
    assert.equal(guessed.status(), 404);
    assert.equal((await guessed.json()).code, "REQUEST_NOT_FOUND");
    console.log("O04_VERIFIED_IDS=" + JSON.stringify({ tenant, request }));
  } finally {
    await browser.close();
  }
});
