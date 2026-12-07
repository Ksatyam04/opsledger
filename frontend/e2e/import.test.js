import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import test from "node:test";
import { chromium } from "playwright";

test("review a fresh CSV, download the errors and reopen the finalized selection", { timeout: 45_000 }, async () => {
  const origin = process.env.OPSLEDGER_TEST_ORIGIN;
  assert.match(origin ?? "", /^http:\/\/127\.0\.0\.1:\d+$/);
  const tenant = process.env.OPSLEDGER_TEST_TENANT;
  const browser = await chromium.launch(process.env.OPSLEDGER_BROWSER_EXECUTABLE
    ? { executablePath: process.env.OPSLEDGER_BROWSER_EXECUTABLE }
    : { channel: process.platform === "win32" ? "msedge" : "chrome" });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 920 } });
    await page.context().addCookies([{
      name: "opsledger_session", value: process.env.OPSLEDGER_TEST_SESSION, url: origin, httpOnly: true,
    }]);
    page.setDefaultTimeout(6500);
    await page.goto(origin + "/workspaces/" + tenant + "/requests");
    await page.getByRole("link", { name: "Import CSV" }).press("Enter");
    const input = page.getByLabel("CSV file");
    await input.setInputFiles({
      name: "synthetic-browser-import.csv",
      mimeType: "text/csv",
      buffer: Buffer.from([
        "sku,delta,reason,client_row_id",
        ...Array.from({ length: 10 }, (_, index) => `SYNTH-A12,1,"Synthetic café recount ${index + 1}",browser-${index + 1}`),
        "SYNTH-ABSENT,1,Synthetic missing SKU,browser-11",
        "SYNTH-A12,0,Synthetic invalid delta,browser-12",
        "SYNTH-B24,1,Short,browser-13",
      ].join("\r\n") + "\r\n"),
    });
    await page.getByRole("button", { name: "Validate CSV" }).press("Enter");
    await page.getByRole("heading", { name: "Review rows" }).waitFor();
    const importUrl = page.url();
    const table = page.getByRole("table", { name: "CSV source records" });
    assert.equal(await table.getByRole("row").count(), 14);
    assert.equal(await table.getByRole("checkbox").count(), 10);
    await page.getByRole("status", { name: "Row reconciliation" })
      .filter({ hasText: "13 source rows · 10 valid · 3 rejected" }).waitFor();
    await table.getByText("Synthetic café recount 2", { exact: true }).waitFor();
    const downloadReady = page.waitForEvent("download");
    await page.getByRole("link", { name: "Download row errors" }).press("Enter");
    const download = await downloadReady;
    assert.equal(download.suggestedFilename(), "opsledger-import-errors.csv");
    let report = "";
    for await (const chunk of await download.createReadStream()) report += chunk;
    assert.equal(report, "source_row,error_code\r\n11,UNKNOWN_SKU\r\n12,INVALID_DELTA\r\n13,INVALID_REASON\r\n");

    const capture = process.env.OPSLEDGER_CAPTURE_BROWSER === "1";
    for (const width of [1440, 768, 390]) {
      await page.setViewportSize({ width, height: 920 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, width);
      if (capture && width !== 768) {
        await mkdir(".cache/o05-browser", { recursive: true });
        await page.screenshot({ path: `.cache/o05-browser/review-${width}.png`, fullPage: true });
      }
    }
    await table.getByRole("checkbox", { name: "Select row 2", exact: true }).press("Space");
    await table.getByRole("checkbox", { name: "Select row 8", exact: true }).press("Space");
    await page.getByText(/2 of 10 valid rows selected/).waitFor();
    await page.getByRole("button", { name: "Confirm selected rows" }).press("Enter");
    await page.getByRole("heading", { name: "Import submitted" }).waitFor();
    await table.getByRole("link", { name: "View request for row 2", exact: true }).waitFor();
    await page.reload();
    await page.getByText("2 requests submitted. This selection is final.").waitFor();
    assert.equal(await table.getByText("Skipped", { exact: true }).count(), 8);
    assert.equal(await table.getByRole("checkbox").count(), 0);
    await table.getByRole("link", { name: "View request for row 8", exact: true }).press("Enter");
    await page.getByRole("status", { name: "Request status" }).filter({ hasText: /^Awaiting approval$/ }).waitFor();
    await page.getByText("Synthetic café recount 8", { exact: true }).waitFor();
    await page.goto(importUrl);
    await page.getByRole("link", { name: "Import history" }).press("Enter");
    await page.getByRole("heading", { name: "Import history" }).waitFor();
    const stored = page.getByRole("link", { name: /^Import / }).filter({ has: page.locator("time") });
    await stored.press("Enter");
    assert.equal(page.url(), importUrl);
    await page.getByRole("heading", { name: "Import submitted" }).waitFor();

    await page.getByRole("link", { name: "Import history" }).press("Enter");
    await page.getByLabel("CSV file").setInputFiles({
      name: "synthetic-scroll.csv",
      mimeType: "text/csv",
      buffer: Buffer.from("sku,delta,reason,client_row_id\n" + Array.from({ length: 31 }, (_, index) =>
        `SYNTH-A12,-1,Synthetic shelf adjustment,scroll-${index + 1}\n`).join("")),
    });
    await page.getByRole("button", { name: "Validate CSV" }).press("Enter");
    const scrollRegion = page.getByRole("region", { name: "Source records" });
    await scrollRegion.waitFor();
    assert.equal(await scrollRegion.evaluate((element) => element.scrollHeight > element.clientHeight), true);
    await scrollRegion.getByRole("checkbox", { name: "Select row 31", exact: true }).press("Space");
    await page.getByText(/1 of 31 valid rows selected/).waitFor();
    console.log("O05 browser " + browser.version());
  } finally {
    await browser.close();
  }
});
