import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { chromium } from "playwright";

process.stdin.setEncoding("utf8");
let input = "";
for await (const chunk of process.stdin) input += chunk;
const { origin, tenant, owner, viewer, requests, versionId, submitterId } = JSON.parse(input);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const executablePath = process.env.OPSLEDGER_BROWSER_EXECUTABLE;
const browser = await chromium.launch(executablePath ? { executablePath } : {
  channel: process.platform === "win32" ? "msedge" : "chrome",
});
const capture = process.env.OPSLEDGER_CAPTURE_BROWSER === "1";
const viewports = [[1440, 900], [1920, 1080], [768, 1024], [390, 844]];
const root = "/workspaces/" + tenant;
let stage = "owner sign-in";

async function checkLayout(page, screen) {
  if (capture) await mkdir(".cache/o07-browser", { recursive: true });
  for (const [width, height] of viewports) {
    await page.setViewportSize({ width, height });
    await page.evaluate(() => document.fonts.ready);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    if (capture) await page.screenshot({ path: `.cache/o07-browser/${screen}-${width}.png`, fullPage: true });
  }
}

async function signIn(page, path, { email, password }) {
  page.setDefaultTimeout(6500);
  await page.goto(origin + path);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in", exact: true }).press("Enter");
}

try {
  const admin = await browser.newPage();
  await signIn(admin, root + "/workflows", owner);
  stage = "edit the destination for future publications";
  await admin.getByText("Original receiver · revision 1 · Enabled", { exact: true }).press("Enter");
  const destination = admin.getByRole("form", { name: "Destination settings" });
  await destination.getByLabel("Destination name").fill("Renamed receiver");
  await destination.getByLabel("Enabled for future publications").uncheck();
  await destination.getByRole("button", { name: "Save destination" }).press("Enter");
  await admin.getByText("Renamed receiver · revision 2 · Disabled", { exact: true }).waitFor();
  const create = admin.getByRole("form", { name: "New delivery destination" });
  await create.getByLabel("Destination name").fill("Replacement receiver");
  await create.getByRole("button", { name: "Add local receiver" }).press("Enter");
  await admin.getByText("Replacement receiver · revision 1 · Enabled", { exact: true }).waitFor();

  stage = "republish the edited workflow";
  await admin.getByRole("link", { name: "Original workflow", exact: true }).press("Enter");
  const draft = admin.getByRole("form", { name: "Workflow draft" });
  const savedTarget = draft.getByLabel("Delivery destination");
  await savedTarget.getByRole("option", { name: "Saved destination unavailable" }).waitFor({ state: "attached" });
  assert.equal(await savedTarget.locator("option:checked").textContent(), "Saved destination unavailable");
  assert.match(await savedTarget.getAttribute("aria-describedby"), /-hint$/);
  await draft.getByRole("button", { name: "Save draft", exact: true }).press("Enter");
  await draft.getByText("Choose an allowed delivery destination.", { exact: true }).last().waitFor();
  await draft.getByLabel("Workflow name").fill("New workflow");
  await draft.getByLabel("Maximum absolute quantity").fill("2");
  await savedTarget.selectOption({ label: "Replacement receiver" });
  await draft.getByRole("button", { name: "Save draft", exact: true }).press("Enter");
  await draft.getByText("Draft saved.", { exact: true }).waitFor();
  await admin.getByRole("button", { name: "Publish workflow" }).press("Enter");
  await admin.getByText("Version 2 · Current · New workflow", { exact: true }).waitFor();
  await admin.close();

  stage = "viewer sign-in";
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  await signIn(page, root + "/requests?limit=1", viewer);
  await page.getByRole("heading", { name: "Requests", exact: true }).waitFor();
  assert.equal(await page.getByRole("link", { name: "New adjustment" }).count(), 0);
  const visibleRequest = (id) => page.getByRole("link", { name: "Request " + id + " for SKU O07-PART" });

  stage = "queue filter";
  await page.getByRole("searchbox", { name: "Search" }).fill("notebook");
  await page.getByRole("button", { name: "Apply filters" }).press("Enter");
  await visibleRequest(requests[0]).waitFor();
  assert.equal(new URL(page.url()).searchParams.get("q"), "notebook");
  await checkLayout(page, "queue");
  await page.setViewportSize({ width: 1440, height: 900 });

  stage = "next page and detail return";
  await page.getByRole("link", { name: "Next", exact: true }).press("Enter");
  await visibleRequest(requests[1]).waitFor();
  const secondPage = page.url();
  await visibleRequest(requests[1]).press("Enter");
  await page.getByText("Original workflow v1", { exact: true }).waitFor();
  await page.getByText("Original receiver · revision 1", { exact: true }).waitFor();
  await page.reload();
  await page.getByRole("link", { name: "Back to requests" }).press("Enter");
  await visibleRequest(requests[1]).waitFor();
  assert.equal(page.url(), secondPage);
  await page.getByRole("link", { name: "Previous", exact: true }).press("Enter");
  await visibleRequest(requests[0]).waitFor();
  stage = "rejected cursor and recovery";
  await page.goto(origin + root + "/requests?q=notebook&limit=1&cursor=invalid");
  await page.getByText("That page link is unavailable. Return to the first page.", { exact: true }).waitFor();
  await page.getByRole("link", { name: "First page", exact: true }).press("Enter");
  await visibleRequest(requests[0]).waitFor();

  stage = "read-only workflow history";
  await page.getByRole("link", { name: "Workflows", exact: true }).press("Enter");
  await page.getByRole("link", { name: "New workflow", exact: true }).press("Enter");
  const history = page.getByRole("region", { name: "Published workflow history" });
  await history.getByText("Version 2 · Current · New workflow", { exact: true }).waitFor();
  await history.getByText("Version 1 · Original workflow", { exact: true }).press("Enter");
  await history.getByText("Original receiver · revision 1", { exact: true }).waitFor();
  assert.equal(await page.getByRole("button", { name: "Publish workflow" }).count(), 0);
  await checkLayout(page, "history");

  stage = "mobile next page and filtered end";
  await page.goto(secondPage);
  await visibleRequest(requests[1]).waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  await page.getByRole("link", { name: "Next", exact: true }).press("Enter");
  await visibleRequest(requests[2]).waitFor();
  assert.equal(await page.getByRole("link", { name: "Next", exact: true }).count(), 0);

  stage = "saved filters while their options are loading";
  const saved = new URLSearchParams({ workflow_version_id: versionId, submitted_by: submitterId });
  let releaseOptions;
  const optionsReady = new Promise((resolve) => { releaseOptions = resolve; });
  await page.route(/\/api\/v1\/tenants\/[^/]+\/(workflows|memberships)\?/, async (route) => {
    await optionsReady;
    await route.continue();
  });
  const workflowFilter = page.getByLabel("Workflow version", { exact: true });
  const submitterFilter = page.getByLabel("Submitter", { exact: true });
  try {
    await page.goto(origin + root + "/requests?" + saved);
    await workflowFilter.getByRole("option", { name: "Current selection" }).waitFor({ state: "attached" });
    await submitterFilter.getByRole("option", { name: "Current selection" }).waitFor({ state: "attached" });
    assert.equal(await workflowFilter.inputValue(), versionId);
    assert.equal(await submitterFilter.inputValue(), submitterId);
  } finally {
    releaseOptions();
  }
  stage = "saved filters after their options load";
  await workflowFilter.getByRole("option", { name: "Original workflow v1" }).waitFor({ state: "attached" });
  await submitterFilter.getByRole("option", { name: "editor " + submitterId.slice(0, 8) }).waitFor({ state: "attached" });
  assert.equal(await workflowFilter.inputValue(), versionId);
  assert.equal(await submitterFilter.inputValue(), submitterId);
  await page.getByRole("searchbox", { name: "Search" }).fill("notebook");
  await page.getByRole("button", { name: "Apply filters" }).press("Enter");
  await page.waitForURL((url) => url.searchParams.get("q") === "notebook");
  assert.equal(new URL(page.url()).searchParams.get("workflow_version_id"), versionId);
  assert.equal(new URL(page.url()).searchParams.get("submitted_by"), submitterId);
} catch {
  process.stderr.write(stage + "\n");
  process.exitCode = 1;
} finally {
  await browser.close();
}
