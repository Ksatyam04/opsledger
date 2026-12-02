import { cleanup, render } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, expect, test, vi } from "vitest";
import { page, userEvent } from "vitest/browser";
import {
  AdjustmentForm, WorkflowDraftForm, type AdjustmentInput, type WorkflowDraft, type WorkflowDraftUpdate,
} from "../src/components";

// Synthetic options and callback results used only by the browser tests.
const inventory = [{ sku: "O03-TEST-SKU", name: "Sample bracket", units: 42 }];
const published = [{ id: "test-version", label: "Stock adjustment v2",
  limits: { maximum_absolute_delta: 25, minimum_reason_length: 12 } }];
const destinations = [{ id: "test-destination", label: "Sample receiver" }];
const draft: WorkflowDraft = {
  name: "Stock adjustment", description: "Sample draft", revision: 7, publishedVersion: 2,
  definition: { contract_version: "inventory.adjustment.v1", maximum_absolute_delta: 25,
    minimum_reason_length: 12, destination_id: destinations[0].id, two_person_approval: true },
};

afterEach(cleanup);

test("adjustment validation focuses the summary and its links focus described fields", async () => {
  await page.viewport(390, 850);
  const onSubmit = vi.fn(async (_input: AdjustmentInput) => {});
  const { container } = render(<main className="ol"><AdjustmentForm workflows={published} inventory={inventory}
    onSubmit={onSubmit} /></main>);
  const submit = page.getByRole("button", { name: "Submit adjustment" });
  await submit.click();
  const summary = page.getByRole("group", { name: "Check the highlighted fields" });
  await expect.element(summary).toHaveFocus();
  await userEvent.keyboard("{Tab}{Enter}");
  const sku = page.getByLabelText("Inventory item");
  await expect.element(sku).toHaveFocus();
  await expect.element(sku).toHaveAccessibleDescription("Select an inventory item.");
  await expect.element(sku).toHaveAttribute("aria-invalid", "true");
  await sku.selectOptions(inventory[0].sku);
  await expect.element(page.getByText(/Current stock snapshot: 42 units/)).toBeVisible();
  const delta = page.getByLabelText("Quantity change");
  const reason = page.getByLabelText("Reason", { exact: true });
  await delta.fill("26");
  await reason.fill("    short    ");
  await submit.click();
  await expect.element(summary).toHaveFocus();
  await expect.element(delta).toHaveAccessibleDescription(/nonzero whole number between −25 and \+25/);
  await expect.element(reason).toHaveAttribute("aria-invalid", "true");
  expect(onSubmit).not.toHaveBeenCalled();
  expect(document.documentElement.scrollWidth).toBe(390);
  const result = await axe.run(container, { runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21aa"] } });
  expect(result.violations.map(({ id }) => id)).toEqual([]);
});

test("a failed adjustment keeps safe input and a keyboard retry submits the exact payload once per attempt", async () => {
  await page.viewport(768, 900);
  const first = Promise.withResolvers<void>();
  const onSubmit = vi.fn(async (_input: AdjustmentInput) => {}).mockImplementationOnce(() => first.promise);
  render(<main className="ol"><AdjustmentForm workflows={published} inventory={inventory} onSubmit={onSubmit} /></main>);
  await page.getByLabelText("Inventory item").selectOptions(inventory[0].sku);
  await page.getByLabelText("Quantity change").fill("-3");
  const reason = page.getByLabelText("Reason", { exact: true });
  await reason.fill("  Correcting the sample count  ");
  const submit = page.getByRole("button", { name: "Submit adjustment" });
  await userEvent.keyboard("{Shift>}{Tab}{/Shift}{Enter}{Enter}");
  await expect.element(submit).toHaveFocus();
  await expect.element(submit).toHaveAttribute("aria-disabled", "true");
  await expect.element(page.getByText("Submitting adjustment…")).toBeVisible();
  expect(onSubmit).toHaveBeenCalledTimes(1);

  first.reject(new Error("test connection interrupted"));
  await expect.element(page.getByRole("group", { name: "Couldn’t save your changes" })).toHaveFocus();
  await expect.element(page.getByText(/Your entries are still here/)).toBeVisible();
  await expect.element(reason).toHaveValue("  Correcting the sample count  ");
  await userEvent.keyboard("{Tab}{Tab}{Tab}{Tab}{Tab}{Enter}");
  await expect.element(page.getByText("Adjustment submitted.")).toBeVisible();
  const payload = { workflow_version_id: "test-version", payload: {
    sku: "O03-TEST-SKU", delta: -3, reason: "  Correcting the sample count  ",
  } };
  expect(onSubmit.mock.calls).toEqual([[payload], [payload]]);
});

test("the draft validates before preview and saves with the acknowledged revision on the next edit", async () => {
  await page.viewport(1440, 900);
  const onSave = vi.fn(async ({ expected_revision, workflow }: WorkflowDraftUpdate) => ({
    kind: "saved" as const, draft: { ...workflow, revision: expected_revision + 1, publishedVersion: 2 },
  }));
  render(<main className="ol"><WorkflowDraftForm draft={draft} destinations={destinations}
    previewInventory={inventory} onSave={onSave} /></main>);
  await expect.element(page.getByRole("list", { name: "Workflow steps" })).toHaveTextContent("ValidateOwner approvalDeliver");
  const maximum = page.getByLabelText("Maximum absolute quantity");
  await maximum.fill("10001");
  const preview = page.getByRole("button", { name: "Preview request form" });
  await preview.click();
  await expect.element(page.getByRole("group", { name: "Check the highlighted fields" })).toHaveFocus();
  await expect.element(maximum).toHaveAccessibleDescription("Enter a whole number from 1 to 10000.");
  expect(onSave).not.toHaveBeenCalled();
  await maximum.fill("30");
  await preview.click();
  await expect.element(page.getByRole("heading", { name: "Request form preview" })).toHaveFocus();
  await expect.element(page.getByLabelText("Quantity change")).toHaveAccessibleDescription(/−30 and \+30/);
  await expect.element(page.getByRole("button", { name: "Submit adjustment" })).not.toBeInTheDocument();
  expect(onSave).not.toHaveBeenCalled();

  const save = page.getByRole("button", { name: "Save draft" });
  await save.click();
  await expect.element(page.getByText("Draft revision 8 · Published version 2")).toBeVisible();
  await expect.element(page.getByText("Draft saved.")).toBeVisible();
  await expect.element(save).toHaveFocus();
  await page.getByLabelText("Workflow name").fill("Recount adjustment");
  await save.click();
  await expect.element(page.getByText("Draft revision 9 · Published version 2")).toBeVisible();
  expect(onSave.mock.calls).toEqual([
    [{ expected_revision: 7, workflow: { name: draft.name, description: draft.description,
      definition: { ...draft.definition, maximum_absolute_delta: 30 } } }],
    [{ expected_revision: 8, workflow: { name: "Recount adjustment", description: draft.description,
      definition: { ...draft.definition, maximum_absolute_delta: 30 } } }],
  ]);
});

test("refetching a draft preserves local edits and the conflict reports the saved revision", async () => {
  const onSave = vi.fn(async (_update: WorkflowDraftUpdate) => ({
    kind: "error" as const, failure: { message: "Revision 8 is now saved. Reopen the draft to review it." },
  }));
  function view(snapshot: WorkflowDraft) {
    return <main className="ol"><WorkflowDraftForm draft={snapshot} destinations={destinations}
      previewInventory={inventory} onSave={onSave} /></main>;
  }
  const { rerender } = render(view(draft));
  const name = page.getByLabelText("Workflow name");
  await name.fill("Local draft edit");
  rerender(view({ ...draft, revision: 8, name: "Saved edit" }));
  await page.getByRole("button", { name: "Save draft" }).click();
  await expect.element(page.getByRole("group", { name: "Couldn’t save your changes" })).toHaveFocus();
  await expect.element(page.getByText(/Revision 8 is now saved/)).toBeVisible();
  await expect.element(name).toHaveValue("Local draft edit");
  expect(onSave.mock.calls[0][0].expected_revision).toBe(7);
});

test("a missing workflow or inventory guides the user without a submit action", async () => {
  const onSubmit = vi.fn(async () => {});
  render(<main className="ol"><AdjustmentForm workflows={[]} inventory={[]} onSubmit={onSubmit} /></main>);
  await expect.element(page.getByRole("heading", { name: "Adjustments are unavailable" })).toBeVisible();
  expect(page.getByRole("status").element().textContent).toContain("publish a workflow and add an inventory item");
  await expect.element(page.getByRole("button", { name: "Submit adjustment" })).not.toBeInTheDocument();
  expect(onSubmit).not.toHaveBeenCalled();
});
