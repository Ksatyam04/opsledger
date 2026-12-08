import { useState, type FormEvent } from "react";
import { ErrorSummary, Field, useFormFeedback, type FieldErrors, type FormFailure } from "../../components/forms";
import { EmptyState } from "../../components/states";

export type AdjustmentLimits = {
  maximum_absolute_delta: number;
  minimum_reason_length: number;
};

export type PublishedWorkflow = {
  id: string;
  label: string;
  limits: AdjustmentLimits;
};

export type InventoryChoice = { sku: string; name: string; units: number };
export type AdjustmentInput = {
  workflow_version_id: string;
  payload: { sku: string; delta: number; reason: string };
};

const labels = {
  workflow_version_id: "Published workflow",
  sku: "Inventory item",
  delta: "Quantity change",
  reason: "Reason",
};
type AdjustmentField = keyof typeof labels;

const signedInteger = /^[+-]?(?:0|[1-9][0-9]{0,4})$/;

export function AdjustmentForm({ workflows, inventory, onSubmit }: {
  workflows: readonly PublishedWorkflow[];
  inventory: readonly InventoryChoice[];
  onSubmit?: (input: AdjustmentInput) => Promise<FormFailure<AdjustmentField> | void>;
}) {
  const [versionId, setVersionId] = useState(workflows.length === 1 ? workflows[0].id : "");
  const [sku, setSku] = useState("");
  const feedback = useFormFeedback<AdjustmentField>();
  const { idFor, pending, failure, succeeded } = feedback;
  const workflow = workflows.find(({ id }) => id === versionId);
  const item = inventory.find((choice) => choice.sku === sku);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!onSubmit || pending) return;
    const data = new FormData(event.currentTarget);
    const quantity = String(data.get("delta") ?? "");
    const delta = Number(quantity);
    const reason = String(data.get("reason") ?? "");
    const deltaLimit = workflow?.limits.maximum_absolute_delta ?? 10_000;
    const reasonMinimum = workflow?.limits.minimum_reason_length ?? 10;
    const issues: FieldErrors<AdjustmentField> = {};

    if (!workflow) issues.workflow_version_id = "Select an available published workflow.";
    if (!item) issues.sku = "Select an inventory item.";
    if (!signedInteger.test(quantity) || delta === 0 || Math.abs(delta) > deltaLimit) {
      issues.delta = `Enter a nonzero whole number between −${deltaLimit} and +${deltaLimit}.`;
    }
    if ([...reason.trim()].length < reasonMinimum || [...reason].length > 1000 || reason.includes("\0")) {
      issues.reason = `Enter a reason with at least ${reasonMinimum} characters of text and at most 1,000 characters in total.`;
    }
    if (Object.keys(issues).length || !workflow || !item) {
      feedback.showValidation(issues);
      return;
    }
    (event.nativeEvent as SubmitEvent).submitter?.focus();
    void feedback.submit(() => onSubmit({
      workflow_version_id: workflow.id,
      payload: { sku: item.sku, delta, reason },
    }));
  }

  if (!workflows.length || !inventory.length) {
    return (
      <EmptyState title="Adjustments are unavailable">
        Ask an owner to {!workflows.length && "publish a workflow"}{!workflows.length && !inventory.length && " and "}
        {!inventory.length && "add an inventory item"}.
      </EmptyState>
    );
  }

  return (
    <form className="panel editor-form" aria-label="Inventory adjustment" onSubmit={submit}
      onChange={() => {
        feedback.markEdited();
        if (failure?.fields) feedback.clear();
      }} noValidate>
      {failure && <ErrorSummary failure={failure} labels={labels} idFor={idFor} />}
      <fieldset className="form-fields" disabled={pending}>
        <legend>Adjustment details</legend>
        <Field id={idFor("workflow_version_id")} name="workflow_version_id" label={onSubmit ? labels.workflow_version_id : "Workflow"}
          error={failure?.fields?.workflow_version_id}>
          {(attributes) => (
            <select {...attributes} required value={workflow ? versionId : ""}
              onChange={(event) => setVersionId(event.target.value)}>
              <option value="">Choose a workflow</option>
              {workflows.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
            </select>
          )}
        </Field>
        <Field id={idFor("sku")} name="sku" label={labels.sku} error={failure?.fields?.sku}>
          {(attributes) => (
            <select {...attributes} required value={item ? sku : ""} onChange={(event) => setSku(event.target.value)}
              aria-describedby={[attributes["aria-describedby"], `${idFor("sku")}-stock`].filter(Boolean).join(" ")}>
              <option value="">Choose an inventory item</option>
              {inventory.map(({ sku, name }) => <option key={sku} value={sku}>{sku} · {name}</option>)}
            </select>
          )}
        </Field>
        <p className="hint stock" id={`${idFor("sku")}-stock`} role="status">
          {item && `Current stock snapshot: ${item.units} units. The worker checks stock at execution.`}
        </p>
        <Field id={idFor("delta")} name="delta" label={labels.delta} error={failure?.fields?.delta}
          hint={workflow
            ? `Use a whole number between −${workflow.limits.maximum_absolute_delta} and +${workflow.limits.maximum_absolute_delta}. Zero is invalid.`
            : "Use a positive whole number to add units or a negative one to remove units."}>
          {(attributes) => <input {...attributes} type="text" required />}
        </Field>
        <Field id={idFor("reason")} name="reason" label={labels.reason} error={failure?.fields?.reason}
          hint={workflow && `At least ${workflow.limits.minimum_reason_length} characters of text.`}>
          {(attributes) => <textarea {...attributes} rows={4} required />}
        </Field>
      </fieldset>
      {onSubmit && (
        <div className="actions">
          <button className="primary" type="submit" aria-disabled={pending}>Submit adjustment</button>
          <span role="status">{pending ? "Submitting adjustment…" : succeeded ? "Adjustment submitted." : ""}</span>
        </div>
      )}
    </form>
  );
}
