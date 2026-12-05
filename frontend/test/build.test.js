import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import test from "node:test";

test("the production build contains a browser entry and excludes component fixtures", async () => {
  const dist = new URL("../dist/", import.meta.url);
  const html = await readFile(new URL("index.html", dist), "utf8");
  assert.match(html, /<div id="root"><\/div>/);
  assert.match(html, /<script[^>]+src="\/assets\//);
  const assets = await readdir(new URL("assets/", dist));
  for (const asset of assets) {
    const content = await readFile(new URL("assets/" + asset, dist), "utf8");
    assert.doesNotMatch(content, /O03-TEST-SKU|o03-test-request-0001|Sample workspace|@testing-library|vitest\/browser/);
  }
});
