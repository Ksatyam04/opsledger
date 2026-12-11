import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import axe from "axe-core";
import { chromium } from "playwright";

process.stdin.setEncoding("utf8");
let input = "";
for await (const chunk of process.stdin) input += chunk;
const { origin, fixtures, editor, owner } = JSON.parse(input);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const executablePath = process.env.OPSLEDGER_BROWSER_EXECUTABLE;
const browser = await chromium.launch(executablePath ? { executablePath } : {
  channel: process.platform === "win32" ? "msedge" : "chrome",
});
const capture = process.env.OPSLEDGER_CAPTURE_BROWSER === "1";
const widths = [];
let stage = "startup";

async function newPage(session, width) {
  const height = { 390: 844, 768: 1024, 1440: 900, 1920: 1080 }[width];
  const page = await browser.newPage({ viewport: { width, height }, locale: "en-US" });
  await page.context().addCookies([{ name: "opsledger_session", value: session, url: origin, httpOnly: true }]);
  page.setDefaultTimeout(8_000);
  return page;
}

async function focused(target) {
  return target.evaluate((element) => element === document.activeElement);
}

async function tabTo(page, target, key) {
  await target.waitFor();
  for (let count = 0; count < 55; count++) {
    if (await focused(target)) {
      if (key) await page.keyboard.press(key);
      return;
    }
    await page.keyboard.press("Tab");
  }
  assert.fail("Keyboard could not reach the control");
}

async function navigateByKey(page, name) {
  const nav = page.getByRole("navigation", { name: "Workspace" });
  if (!(await nav.isVisible())) await tabTo(page, page.getByRole("button", { name: "Menu", exact: true }), "Enter");
  await tabTo(page, nav.getByRole("link", { name, exact: true }), "Enter");
  await page.waitForFunction(() => document.activeElement === document.querySelector(".workspace-main"));
}

async function inspect(page, width, step) {
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, "page overflow");
  await page.addScriptTag({ content: axe.source });
  const violations = await page.evaluate(async () => (await window.axe.run({
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21aa"] },
  })).violations.map(({ id, impact }) => `${id}/${impact}`));
  assert.deepEqual(violations, [], "automated accessibility violations " + violations.join(", "));
  if (capture) await page.screenshot({ path: `.cache/o09-browser/${step}-${width}.png`, fullPage: step !== "recovery" });
}

function status(page, label) {
  return page.getByRole("status", { name: "Request status" }).filter({ hasText: new RegExp(`^${label}$`) });
}

try {
  if (capture) await mkdir(".cache/o09-browser", { recursive: true });
  for (const { width, tenant, sku } of fixtures) {
    stage = `${width} open sessions`;
    const root = `${origin}/workspaces/${tenant}`;
    const requester = await newPage(editor, width);
    const approver = await newPage(owner, width);
    stage = `${width} submit`;
    await requester.goto(root + "/requests");
    await requester.getByRole("heading", { name: "Requests", exact: true }).waitFor();
    const skip = requester.getByRole("link", { name: "Skip to main content" });
    await requester.keyboard.press("Tab");
    assert.equal(await focused(skip), true, "first Tab should reach the skip link");
    await requester.keyboard.press("Enter");
    assert.equal(await focused(requester.getByRole("main")), true);
    await tabTo(requester, requester.getByRole("link", { name: "New adjustment" }), "Enter");
    const submit = requester.getByRole("button", { name: "Submit adjustment" });
    const item = requester.getByLabel("Inventory item");
    await tabTo(requester, item, "End");
    assert.equal(await item.inputValue(), sku);
    await requester.getByText(/Current stock snapshot: 20 units/).waitFor();
    const delta = requester.getByLabel("Quantity change");
    await tabTo(requester, delta);
    await requester.keyboard.type("+3");
    await tabTo(requester, submit, "Enter");
    const summary = requester.getByRole("group", { name: "Check the highlighted fields" });
    await summary.waitFor();
    assert.equal(await focused(summary), true);
    await tabTo(requester, summary.getByRole("link", { name: /^Reason:/ }), "Enter");
    assert.equal(await focused(requester.getByLabel("Reason", { exact: true })), true);
    await requester.keyboard.type(`Synthetic browser count at ${width} pixels`);
    await summary.waitFor({ state: "hidden" });
    await inspect(requester, width, "submission");
    await tabTo(requester, submit, "Enter");
    await status(requester, "Awaiting approval").waitFor();
    const detail = requester.url();
    assert.equal(await requester.getByRole("button", { name: "Approve adjustment" }).count(), 0);

    stage = `${width} approve`;
    await approver.goto(root + "/requests");
    await approver.getByRole("heading", { name: "Requests", exact: true }).waitFor();
    await navigateByKey(approver, "Approvals");
    await tabTo(approver, approver.getByRole("link", { name: `Review ${sku} (+3)` }), "Enter");
    assert.equal(approver.url(), detail);
    const payload = approver.getByRole("region", { name: "Submitted adjustment" });
    await payload.getByText(`Synthetic browser count at ${width} pixels`, { exact: true }).waitFor();
    await payload.getByText("Original workflow v1", { exact: true }).waitFor();
    assert.equal(await payload.getByText(/^[a-f0-9]{64}$/).count(), 1);
    await approver.getByText(`Add 3 units to SKU ${sku}.`, { exact: true }).waitFor();
    await inspect(approver, width, "approval");
    await tabTo(approver, approver.getByLabel("Decision note (optional)"));
    await approver.keyboard.type("Synthetic owner reviewed the exact adjustment");
    await tabTo(approver, approver.getByRole("button", { name: "Approve adjustment" }), "Enter");
    const detailHeading = approver.getByRole("heading", { name: "Adjustment request" });
    await approver.waitForFunction(() => document.activeElement?.textContent === "Adjustment request");

    stage = `${width} recover`;
    await status(approver, "Failed").waitFor();
    await approver.getByRole("heading", { name: "Outcome unknown" }).waitFor();
    const attempts = approver.getByRole("region", { name: "Delivery attempts" });
    await attempts.getByText("TRANSPORT_OUTCOME_UNKNOWN", { exact: true }).waitFor();
    await attempts.getByText("HTTP 401", { exact: true }).waitFor();
    assert.equal(await approver.getByRole("button", { name: "Cancel request" }).count(), 0);
    const retry = approver.getByRole("button", { name: "Retry the same adjustment" });
    await tabTo(approver, retry, "Enter");
    const dialog = approver.getByRole("dialog", { name: "Retry delivery" });
    const back = dialog.getByRole("button", { name: "Back to request" });
    assert.equal(await focused(back), true, "retry dialog default focus");
    await inspect(approver, width, "recovery");
    stage = `${width} dismiss retry`;
    await approver.keyboard.press("Escape");
    await dialog.waitFor({ state: "hidden" });
    assert.equal(await focused(retry), true, "Escape restores trigger focus");
    stage = `${width} confirm retry`;
    await approver.keyboard.press("Enter");
    const retried = approver.waitForResponse((response) => response.request().method() === "POST" && response.url().endsWith("/retry"));
    await tabTo(approver, dialog.getByRole("button", { name: "Confirm retry" }), "Enter");
    assert.equal((await retried).status(), 202, "owner retry API status");
    await dialog.waitFor({ state: "hidden" });
    assert.equal(await focused(detailHeading), true, "committed retry moves focus to request");
    stage = `${width} reload recovery`;
    await approver.reload();
    await status(approver, "Succeeded").waitFor();
    await attempts.getByText("HTTP 200", { exact: true }).waitFor();
    await approver.getByRole("region", { name: "Receiver acknowledgment" }).getByText("23 units", { exact: true }).waitFor();
    await requester.reload();
    await status(requester, "Succeeded").waitFor();

    stage = `${width} import`;
    await tabTo(requester, requester.getByRole("link", { name: "Back to requests" }), "Enter");
    await tabTo(requester, requester.getByRole("link", { name: "Import CSV" }), "Enter");
    const file = requester.getByLabel("CSV file");
    await tabTo(requester, file);
    // Inject a synthetic file at the native file picker boundary.
    await file.setInputFiles({ name: "synthetic-o09.csv", mimeType: "text/csv", buffer: Buffer.from(
      `sku,delta,reason,client_row_id\n${sku},1,Synthetic selected row,row-one\n${sku},2,Synthetic skipped row,row-two\n${sku},0,Synthetic invalid row,row-three\n`,
    ) });
    await tabTo(requester, requester.getByRole("button", { name: "Validate CSV" }), "Enter");
    await requester.getByRole("heading", { name: "Review rows" }).waitFor();
    await requester.getByRole("status", { name: "Row reconciliation" }).filter({ hasText: /3 source rows.*2 valid.*1 rejected/ }).waitFor();
    const downloadReady = requester.waitForEvent("download");
    await tabTo(requester, requester.getByRole("link", { name: "Download row errors" }), "Enter");
    assert.equal((await downloadReady).suggestedFilename(), "opsledger-import-errors.csv");
    await tabTo(requester, requester.getByRole("checkbox", { name: "Select row 1", exact: true }), "Space");
    await inspect(requester, width, "import-review");
    await tabTo(requester, requester.getByRole("button", { name: "Confirm selected rows" }), "Enter");
    const confirmed = requester.getByRole("heading", { name: "Import submitted" });
    await confirmed.waitFor();
    await requester.waitForFunction(() => document.activeElement?.textContent === "Import submitted");
    await requester.reload();
    await requester.getByText("1 request submitted. This selection is final.").waitFor();
    await requester.getByText("Skipped", { exact: true }).waitFor();
    await tabTo(requester, requester.getByRole("link", { name: "View request for row 1" }), "Enter");
    await status(requester, "Awaiting approval").waitFor();

    stage = `${width} reports`;
    await navigateByKey(requester, "Reports");
    const range = requester.getByLabel("Activity window");
    await tabTo(requester, range, "Home");
    await requester.waitForURL("**/reports?window=24h");
    const activity = requester.getByRole("region", { name: "Activity in selected window" });
    const acknowledgment = activity.getByText("Acknowledgment rate", { exact: true }).locator("xpath=following-sibling::dd[1]");
    await acknowledgment.filter({ hasText: /33.3%.*1 of 3/ }).waitFor();
    await requester.reload();
    await acknowledgment.filter({ hasText: /33.3%.*1 of 3/ }).waitFor();
    assert.equal(await range.inputValue(), "24h");
    const upperBound = activity.locator("time").last();
    const previousEnd = await upperBound.getAttribute("datetime");
    await tabTo(requester, requester.getByRole("button", { name: "Refresh report" }), "Enter");
    await requester.waitForFunction((previousEnd) => {
      const bounds = document.querySelectorAll('section[aria-label="Activity in selected window"] time');
      return bounds[1]?.dateTime > previousEnd;
    }, previousEnd);
    assert.equal(await range.inputValue(), "24h");
    await inspect(requester, width, "reports");
    stage = String(width) + " validate the persisted audit trail";
    await navigateByKey(requester, "Activity");
    const audit = requester.getByRole("list", { name: "Audit events" });
    const requestPath = new URL(detail).pathname;
    const rowsForRequest = audit.getByRole("listitem").filter({
      has: requester.getByRole("link", { name: "View request" })
        .and(requester.locator('a[href="' + requestPath + '"]')),
    });
    const events = ["request.submitted", "approval.approved", "delivery.retry_requested", "delivery.acknowledged"];
    for (const name of events) {
      await rowsForRequest.getByText(name, { exact: true }).waitFor();
    }
    const labels = await rowsForRequest.locator("strong").allTextContents();
    const order = events.map((name) => labels.indexOf(name));
    assert.deepEqual(order, [...order].sort((left, right) => right - left), "newest audit events first");
    await inspect(requester, width, "audit");
    const acknowledged = rowsForRequest.filter({
      has: requester.getByText("delivery.acknowledged", { exact: true }),
    });
    await tabTo(requester, acknowledged.getByRole("link", { name: "View request" }), "Enter");
    assert.equal(requester.url(), detail);
    await status(requester, "Succeeded").waitFor();
    widths.push(width);
    await Promise.all([requester.close(), approver.close()]);
  }
  console.log(JSON.stringify({ widths, browser: browser.version(), audit: "persisted submission, approval, retry and acknowledgment", accessibility: "WCAG 2 A/AA and 2.1 AA axe rule tags" }));
} catch (error) {
  // Keep browser diagnostics free of credentials, form values, and private URLs.
  const detail = error.code === "ERR_ASSERTION" ? error.message.split("\n")[0] : error.name;
  console.error(`${stage} ${detail}`);
  process.exitCode = 1;
} finally {
  await browser.close();
}
