import assert from "node:assert/strict";
import { mkdir, readFile } from "node:fs/promises";
import { chromium } from "playwright";

process.stdin.setEncoding("utf8");
let input = "";
for await (const chunk of process.stdin) input += chunk;
const { origin, tenant, owner, editor, requests, approvals } = JSON.parse(input);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const browser = await chromium.launch(process.env.OPSLEDGER_BROWSER_EXECUTABLE
  ? { executablePath: process.env.OPSLEDGER_BROWSER_EXECUTABLE }
  : { channel: process.platform === "win32" ? "msedge" : "chrome" });
const root = "/workspaces/" + tenant;
const api = origin + "/api/v1";
let stage = "sign-in";

async function signIn(page, path, account) {
  page.setDefaultTimeout(8500);
  await page.goto(origin + path);
  await page.getByLabel("Email").fill(account.email);
  await page.getByLabel("Password").fill(account.password);
  await page.getByRole("button", { name: "Sign in", exact: true }).press("Enter");
}

async function decide(context, approval) {
  const csrf = await context.request.get(api + "/auth/csrf");
  assert.equal(csrf.status(), 200);
  const decision = await context.request.post(api + "/tenants/" + tenant + "/approvals/" + approval.id + "/decision", {
    headers: { Origin: origin, "X-CSRF-Token": (await csrf.json()).csrf_token, "Idempotency-Key": `browser-decision-${approval.id}` },
    data: { decision: "reject", expected_revision: approval.revision,
      workflow_version_id: approval.workflow_version_id, payload_sha256: approval.payload_sha256 },
  });
  assert.equal(decision.status(), 200);
}

async function capture(page, screen) {
  const save = process.env.OPSLEDGER_CAPTURE_BROWSER === "1";
  if (save) await mkdir(".cache/o08-browser", { recursive: true });
  for (const [width, height] of [[1920, 1080], [1440, 900], [768, 1024], [390, 844]]) {
    await page.setViewportSize({ width, height });
    await page.evaluate(() => document.fonts.ready);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    if (save) await page.screenshot({ path: `.cache/o08-browser/${screen}-${width}.png`, fullPage: true });
  }
  await page.setViewportSize({ width: 1440, height: 900 });
}

async function download(page) {
  const pending = page.waitForEvent("download");
  await page.getByRole("link", { name: "Download CSV", exact: true }).press("Enter");
  const file = await pending;
  return { filename: file.suggestedFilename(), text: await readFile(await file.path(), "utf8") };
}

try {
  const admin = await browser.newPage();
  await signIn(admin, root + "/approvals", owner);
  await admin.getByRole("heading", { name: "Approvals" }).waitFor();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  let allow = false;
  let forcedResync = false;
  await page.route("**/events*", async (route) => {
    if (!allow) return route.abort();
    if (forcedResync) return route.continue();
    forcedResync = true;
    return route.continue({ headers: { ...await route.request().allHeaders(), "last-event-id": "9223372036854775807" } });
  });
  const stream = page.getByRole("status", { name: "Live updates" });
  await signIn(page, root + "/requests/" + requests[0], editor);

  stage = "polling fallback";
  await stream.getByText("Reconnecting", { exact: true }).waitFor();
  await page.getByText("Awaiting approval", { exact: true }).first().waitFor();
  await decide(admin.context(), approvals[0]);
  await page.getByRole("status", { name: "Request status" }).getByText("Rejected", { exact: true }).waitFor();
  await page.getByRole("link", { name: "Notifications (1 unread)" }).waitFor();

  stage = "reconnect and resync";
  allow = true;
  await stream.getByText("Live", { exact: true }).waitFor({ timeout: 20_000 });
  assert.equal(forcedResync, true);
  await decide(admin.context(), approvals[1]);
  await page.getByRole("link", { name: "Notifications (2 unread)" }).press("Enter");
  stage = "persist inbox read state";
  const inbox = page.getByRole("list", { name: "Notification inbox" });
  const notification = inbox.getByRole("listitem").filter({
    has: page.getByRole("link", { name: "View request" }).and(page.locator('a[href$="/' + requests[1] + '"]')),
  });
  await notification.getByRole("button", { name: "Mark read", exact: true }).press("Enter");
  await notification.getByText("Read", { exact: true }).waitFor();
  await page.getByRole("link", { name: "Notifications (1 unread)" }).waitFor();
  await page.reload();
  await notification.getByText("Read", { exact: true }).waitFor();
  await page.getByRole("link", { name: "Notifications (1 unread)" }).waitFor();
  assert.equal(await inbox.getByRole("button", { name: "Mark read", exact: true }).count(), 1);
  await capture(page, "inbox");

  stage = "download current filtered queue";
  await page.getByRole("link", { name: "Requests", exact: true }).press("Enter");
  await page.getByRole("searchbox", { name: "Search" }).fill("export match");
  await page.getByRole("button", { name: "Apply filters" }).press("Enter");
  await page.getByRole("button", { name: "Export filtered requests" }).press("Enter");
  const queue = await download(page);
  assert.equal(queue.filename, "opsledger-requests.csv");
  assert.ok(queue.text.includes(requests[0]));
  assert.equal(queue.text.includes(requests[1]), false);

  stage = "download audit trail";
  await page.getByRole("link", { name: "Activity", exact: true }).press("Enter");
  await page.getByRole("list", { name: "Audit events" }).waitFor();
  await capture(page, "activity");
  await page.getByRole("button", { name: "Export filtered audit" }).press("Enter");
  const audit = await download(page);
  assert.equal(audit.filename, "opsledger-audit.csv");
  assert.match(audit.text, /approval\.rejected/);
  assert.equal(audit.text.includes("Synthetic browser export match"), false);

  stage = "change audit date range and recover an empty result";
  await page.getByLabel("From (UTC)", { exact: true }).fill("9999-01-01T00:00");
  await page.getByRole("button", { name: "Apply filters" }).press("Enter");
  await page.getByRole("heading", { name: "No matching activity" }).waitFor();
  await page.getByRole("button", { name: "Clear all" }).press("Enter");
  await page.getByRole("list", { name: "Audit events" }).waitFor();
} catch (error) {
  console.error(`${stage}: ${error.name}: ${error.message.split("\n")[0]}`);
  process.exitCode = 1;
} finally {
  await browser.close();
}
