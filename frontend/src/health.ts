export type Health = "ok" | "unavailable";

export async function readReadiness(
  signal?: AbortSignal,
  request: typeof fetch = fetch,
): Promise<Health> {
  const response = await request("/health/ready", {
    headers: { Accept: "application/json, application/problem+json" },
    cache: "no-store",
    signal,
  });
  if (response.status === 503) return "unavailable";
  if (response.status !== 200) throw new Error("Unexpected readiness HTTP status");

  const body: unknown = await response.json();
  if (body && typeof body === "object" && "status" in body && body.status === "ok") {
    return "ok";
  }
  throw new Error("Invalid readiness response");
}
