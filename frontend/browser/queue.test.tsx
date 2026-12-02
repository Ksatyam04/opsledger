import { cleanup, render } from "@testing-library/react";
import axe from "axe-core";
import { Link, MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { page, userEvent } from "vitest/browser";
import { RequestQueue, WorkspaceShell, type LoadState, type RequestPage, type WorkspaceRole } from "../src/components";

// Synthetic browser fixture. The component build has no route that loads this file.
const row = {
  id: "o03-test-request-0001",
  sku: "O03-TEST-SKU",
  delta: -3,
  submitter: "Sample editor",
  status: "awaiting_approval",
  createdAt: "2026-01-01T10:00:00Z",
  workflow: "Sample stock adjustment",
  version: 2,
  lastEvent: "Approval requested",
} as const;

const ready = { kind: "ready", data: { rows: [row], previousCursor: "earlier", nextCursor: "later" } } as const;

function RequestDetail() {
  const { state } = useLocation();
  return <><h1>Request detail</h1><Link to={state.returnTo}>Back to requests</Link></>;
}

function Fixture({ state = ready, role = "owner", initial = "/requests", onTenantChange = () => {} }: {
  state?: LoadState<RequestPage>;
  role?: WorkspaceRole;
  initial?: string;
  onTenantChange?: (id: string) => void;
}) {
  return (
    <MemoryRouter initialEntries={[initial]}>
      <WorkspaceShell role={role} links={{ requests: "/requests", workflows: "/workflows", settings: "/settings" }}
        tenant={{ active: { id: "test", label: "Sample workspace" }, choices: [
          { id: "test", label: "Sample workspace" }, { id: "second-test", label: "Another sample workspace" },
        ], onChange: onTenantChange }}>
        <Routes>
          <Route path="/requests" element={<RequestQueue role={role} state={state} workflows={[]} submitters={[]}
            newAdjustment="/new" importCsv="/import" requestHref={(id) => `/requests/${id}`}
            asOf={Date.parse("2026-01-01T11:30:00Z")} />} />
          <Route path="/requests/:id" element={<RequestDetail />} />
          <Route path="/workflows" element={<h1>Workflows</h1>} />
        </Routes>
      </WorkspaceShell>
    </MemoryRouter>
  );
}

afterEach(cleanup);

test("keyboard users can skip navigation, close the mobile menu and open another section", async () => {
  await page.viewport(390, 850);
  render(<Fixture />);
  await userEvent.tab();
  await expect.element(page.getByRole("link", { name: "Skip to main content" })).toHaveFocus();
  await userEvent.keyboard("{Enter}");
  await expect.element(page.getByRole("main")).toHaveFocus();

  const menu = page.getByRole("button", { name: "Menu", exact: true });
  (menu.element() as HTMLElement).focus();
  await userEvent.keyboard("{Enter}{Tab}");
  const requests = page.getByRole("link", { name: "Requests", exact: true });
  await expect.element(requests).toHaveFocus();
  await expect.element(requests).toHaveAttribute("aria-current", "page");
  await userEvent.keyboard("{Escape}");
  await expect.element(menu).toHaveFocus();
  await expect.element(menu).toHaveAttribute("aria-expanded", "false");

  await userEvent.keyboard("{Enter}{Tab}{Tab}{Enter}");
  await expect.element(page.getByRole("heading", { name: "Workflows" })).toBeVisible();
  await expect.element(page.getByRole("main")).toHaveFocus();
  await expect.element(menu).toHaveAttribute("aria-expanded", "false");
});

test("opening request detail from the queue closes the mobile menu and focuses main", async () => {
  await page.viewport(390, 850);
  render(<Fixture />);
  await page.getByRole("button", { name: "Menu", exact: true }).click();
  const detail = page.getByRole("link", { name: `Request ${row.id} for SKU ${row.sku}` });
  await detail.click();
  await expect.element(page.getByRole("heading", { name: "Request detail" })).toBeVisible();
  await expect.element(page.getByRole("main")).toHaveFocus();
  await expect.element(page.getByRole("button", { name: "Menu", exact: true })).toHaveAttribute("aria-expanded", "false");
  await expect.element(page.getByRole("navigation", { name: "Workspace" })).not.toBeInTheDocument();
});

test("filter URLs drive cursor links and survive a request detail round trip", async () => {
  await page.viewport(1440, 900);
  render(<Fixture initial="/requests?cursor=stale&limit=25" />);
  await page.getByRole("searchbox", { name: "Search" }).fill("test bracket");
  await page.getByLabelText("Status", { exact: true }).selectOptions("awaiting_approval");
  await page.getByLabelText("From (UTC)").fill("2026-01-02T10:00");
  const end = page.getByLabelText("To (UTC)");
  await end.fill("2026-01-01T10:00");
  const apply = page.getByRole("button", { name: "Apply filters" });
  await apply.click();
  await expect.element(end).toHaveFocus();
  await expect.element(end).toHaveAttribute("aria-invalid", "true");
  await expect.element(end).toHaveAccessibleDescription("Enter an end time on or after the start time.");
  await expect.element(page.getByText("Enter an end time on or after the start time.")).toBeVisible();
  await expect.element(page.getByRole("link", { name: "Next" })).toHaveAttribute("href", "/requests?cursor=later&limit=25");

  await end.fill("2026-01-03T10:00");
  await expect.element(end).not.toHaveAttribute("aria-invalid");
  await apply.click();
  await expect.element(page.getByRole("region", { name: "Request results" })).toHaveFocus();
  const next = page.getByRole("link", { name: "Next" });
  const params = new URL((next.element() as HTMLAnchorElement).href).searchParams;
  expect(Object.fromEntries(params)).toEqual({ limit: "25", q: "test bracket", status: "awaiting_approval",
    created_from: "2026-01-02T10:00:00.000Z", created_to: "2026-01-03T10:00:00.000Z", cursor: "later" });
  await next.click();
  await page.getByRole("link", { name: `Request ${row.id} for SKU ${row.sku}` }).click();
  await expect.element(page.getByRole("main")).toHaveFocus();
  const back = page.getByRole("link", { name: "Back to requests" });
  expect(new URL((back.element() as HTMLAnchorElement).href).searchParams.toString()).toBe(params.toString());
  await back.click();
  await expect.element(page.getByRole("searchbox", { name: "Search" })).toHaveValue("test bracket");
  await page.getByRole("button", { name: "Clear all" }).click();
  await expect.element(page.getByRole("searchbox", { name: "Search" })).toHaveValue("");
  await expect.element(next).toHaveAttribute("href", "/requests?limit=25&cursor=later");
});

test("loading, empty, retry and denied states are distinct and retry keeps keyboard focus", async () => {
  await page.viewport(768, 900);
  const retry = vi.fn(() => view.rerender(<Fixture state={{ kind: "loading" }} />));
  const view = render(<Fixture state={{ kind: "loading" }} initial="/requests?status=failed" />);
  await expect.element(page.getByRole("status")).toHaveTextContent("Loading requests…");
  view.rerender(<Fixture state={{ kind: "ready", data: { rows: [] } }} />);
  await expect.element(page.getByRole("heading", { name: "No matching requests" })).toBeVisible();
  await page.getByRole("button", { name: "Clear all" }).click();
  await expect.element(page.getByRole("heading", { name: "No requests on this page" })).toBeVisible();
  view.rerender(<Fixture state={{ kind: "error", message: "The API is unavailable.", retry }} />);
  await expect.element(page.getByRole("alert").getByText("The API is unavailable.")).toBeVisible();
  await page.getByRole("button", { name: "Retry" }).click();
  expect(retry).toHaveBeenCalledTimes(1);
  await expect.element(page.getByRole("region", { name: "Request results" })).toHaveFocus();
  await expect.element(page.getByRole("status")).toHaveTextContent("Loading requests…");
  view.rerender(<Fixture state={{ kind: "forbidden", message: "You no longer have workspace access." }} />);
  await expect.element(page.getByRole("alert").getByRole("heading", { name: "Access restricted" })).toBeVisible();
  await expect.element(page.getByRole("link", { name: "New adjustment" })).not.toBeInTheDocument();
  await expect.element(page.getByRole("form", { name: "Filter requests" })).not.toBeInTheDocument();
});

test.each([390, 768, 1440])("the viewer queue fits %ipx and exposes readable request details", async (width) => {
  await page.viewport(width, 900);
  const onTenantChange = vi.fn();
  const { container } = render(<Fixture role="viewer" onTenantChange={onTenantChange} />);
  if (width < 960) await page.getByRole("button", { name: "Menu", exact: true }).click();
  await expect.element(page.getByRole("link", { name: "Settings" })).not.toBeInTheDocument();
  await expect.element(page.getByRole("link", { name: "New adjustment" })).not.toBeInTheDocument();
  await expect.element(page.getByRole("link", { name: "Import CSV" })).not.toBeInTheDocument();
  await page.getByRole("combobox", { name: "Workspace" }).selectOptions("second-test");
  expect(onTenantChange).toHaveBeenCalledWith("second-test");

  const rows = page.getByRole(width === 390 ? "list" : "table", { name: "Requests" });
  await expect.element(rows).toBeVisible();
  if (width === 390) {
    const summary = page.getByText("Request details", { exact: true }).element() as HTMLElement;
    summary.focus();
    await userEvent.keyboard("{Enter}");
  }
  await expect.element(rows.getByText("Approval requested")).toBeVisible();
  await expect.element(rows.getByText("Awaiting approval", { exact: true })).toBeVisible();
  expect(document.documentElement.clientWidth).toBe(width);
  expect(document.documentElement.scrollWidth).toBe(width);
  const result = await axe.run(container, { runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21aa"] } });
  expect(result.violations.map(({ id, nodes }) => ({ id, targets: nodes.map((node) => node.target) }))).toEqual([]);
});
