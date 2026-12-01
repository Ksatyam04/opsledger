import assert from "node:assert/strict";
import test from "node:test";

import { readReadiness } from "../dist/health.js";

test("requests the readiness route and accepts a healthy response", async () => {
  const signal = AbortSignal.timeout(1000);
  assert.equal(await readReadiness(signal, async (path, options) => {
    assert.equal(path, "/health/ready");
    assert.equal(options.signal, signal);
    assert.equal(options.cache, "no-store");
    return Response.json({ status: "ok" });
  }), "ok");
});

test("exposes service unavailability and rejects malformed successes", async () => {
  assert.equal(await readReadiness(undefined, async () =>
    Response.json({ status: 503 }, { status: 503 })), "unavailable");
  await assert.rejects(readReadiness(undefined, async () =>
    Response.json({ status: "unknown" })), /Invalid readiness response/);
});
