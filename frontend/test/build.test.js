import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import test from "node:test";

test("the library build contains components and health code without browser fixtures or an HTML route", async () => {
  const dist = new URL("../dist/", import.meta.url);
  const assets = (await readdir(dist)).sort();
  assert.deepEqual(assets, ["components.js", "health.js", "opsledger.css"]);
  for (const asset of assets) {
    const content = await readFile(new URL(asset, dist), "utf8");
    assert.doesNotMatch(content, /O03-TEST-SKU|o03-test-request-0001|Sample workspace|@testing-library|vitest\/browser/);
  }
  const { AdjustmentForm, RequestQueue, WorkflowDraftForm, WorkspaceShell } = await import("../dist/components.js");
  for (const component of [AdjustmentForm, RequestQueue, WorkflowDraftForm, WorkspaceShell]) {
    assert.equal(typeof component, "function");
  }
});
