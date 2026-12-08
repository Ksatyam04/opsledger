import { useEffect, useRef, useState, type FormEvent } from "react";
import type { Option } from "../../app/WorkspaceShell";
import { ErrorSummary, Field, useFormFeedback, type FieldErrors, type FormFailure } from "../../components/forms";
import { AdjustmentForm, type AdjustmentLimits, type InventoryChoice } from "../requests/AdjustmentForm";

type WorkflowDefinition = AdjustmentLimits & {
  contract_version: "inventory.adjustment.v1";
  destination_id: string;
  two_person_approval: true;
};

type WorkflowInput = { name: string; description: string; definition: WorkflowDefinition };
export type WorkflowDraft = WorkflowInput & { revision: number; publishedVersion: number | null };
export type WorkflowDraftUpdate = { expected_revision: number; workflow: WorkflowInput };
export type WorkflowDraftSaveResult =
  | { kind: "saved"; draft: WorkflowDraft }
  | { kind: "error"; failure: FormFailure<DraftField> };

const labels = {
  name: "Workflow name",
  description: "Description",
  maximum_absolute_delta: "Maximum absolute quantity",
  minimum_reason_length: "Minimum reason length",
  destination_id: "Delivery destination",
};
type DraftField = keyof typeof labels;
const limitRules = {
  maximum_absolute_delta: { min: 1, max: 10_000 },
  minimum_reason_length: { min: 10, max: 100 },
};
const limitFields = ["maximum_absolute_delta", "minimum_reason_length"] as const;

export function WorkflowDraftForm({ draft, destinations, previewInventory, onSave }: {
  draft: WorkflowDraft;
  destinations: readonly Option[];
  previewInventory: readonly InventoryChoice[];
  onSave: (update: WorkflowDraftUpdate) => Promise<WorkflowDraftSaveResult>;
}) {
  // Keep edits tied to the snapshot that opened this form. A refetch must not rebase them.
  const [baseDraft, setBaseDraft] = useState(draft);
  const [preview, setPreview] = useState<WorkflowInput>();
  const previewHeading = useRef<HTMLHeadingElement>(null);
  const feedback = useFormFeedback<DraftField>();
  const { idFor, pending, failure, succeeded } = feedback;
  const savedDestination = baseDraft.definition.destination_id;
  const savedDestinationUnavailable = !destinations.some(({ id }) => id === savedDestination);

  useEffect(() => {
    if (preview) previewHeading.current?.focus();
  }, [preview]);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const data = new FormData(event.currentTarget);
    const name = String(data.get("name") ?? "").trim();
    const description = String(data.get("description") ?? "");
    const destinationId = String(data.get("destination_id") ?? "");
    const issues: FieldErrors<DraftField> = {};
    const limits = { maximum_absolute_delta: 0, minimum_reason_length: 0 };

    if (!name || [...name].length > 120) issues.name = "Enter a name from 1 to 120 characters.";
    if ([...description].length > 1000) issues.description = "Use 1,000 characters or fewer.";
    for (const field of limitFields) {
      const input = String(data.get(field) ?? "");
      const value = Number(input);
      const { min, max } = limitRules[field];
      if (!/^\d+$/.test(input) || value < min || value > max) {
        issues[field] = `Enter a whole number from ${min} to ${max}.`;
      }
      limits[field] = value;
    }
    if (!destinations.some(({ id }) => id === destinationId)) {
      issues.destination_id = "Choose an allowed delivery destination.";
    }
    if (Object.keys(issues).length) {
      feedback.showValidation(issues);
      return;
    }

    const workflow: WorkflowInput = {
      name, description,
      definition: { ...limits, destination_id: destinationId, contract_version: "inventory.adjustment.v1",
        two_person_approval: true },
    };
    const submitter = (event.nativeEvent as SubmitEvent).submitter;
    if (submitter?.getAttribute("value") === "preview") {
      feedback.clear();
      setPreview(workflow);
      return;
    }
    submitter?.focus();
    void feedback.submit(async () => {
      const result = await onSave({ expected_revision: baseDraft.revision, workflow });
      if (result.kind === "error") return result.failure;
      setBaseDraft(result.draft);
      setPreview(undefined);
    });
  }

  return (
    <div className="page">
      <div className="page-header"><h1>Edit workflow draft</h1></div>
      <p className="hint">Draft revision {baseDraft.revision} · {baseDraft.publishedVersion === null
        ? "Unpublished" : `Published version ${baseDraft.publishedVersion}`}</p>
      <ol className="workflow-steps" aria-label="Workflow steps">
        <li>Validate</li>
        <li>Owner approval</li>
        <li>Deliver</li>
      </ol>
      <form className="panel editor-form" aria-label="Workflow draft" noValidate
        onSubmit={submit} onChange={() => {
          setPreview(undefined);
          feedback.markEdited();
        }}>
        {failure && <ErrorSummary failure={failure} labels={labels} idFor={idFor} />}
        <fieldset key={baseDraft.revision} className="form-fields" disabled={pending}>
          <legend>Draft settings</legend>
          <Field id={idFor("name")} name="name" label={labels.name} error={failure?.fields?.name}>
            {(attributes) => <input {...attributes} defaultValue={baseDraft.name} required />}
          </Field>
          <Field id={idFor("description")} name="description" label={labels.description} error={failure?.fields?.description}>
            {(attributes) => <textarea {...attributes} defaultValue={baseDraft.description} rows={3} />}
          </Field>
          {limitFields.map((field) => (
            <Field key={field} id={idFor(field)} name={field} label={labels[field]} error={failure?.fields?.[field]}>
              {(attributes) => <input {...attributes} inputMode="numeric" defaultValue={baseDraft.definition[field]} required />}
            </Field>
          ))}
          <Field id={idFor("destination_id")} name="destination_id" label={labels.destination_id}
            hint={savedDestinationUnavailable ? "Choose an enabled destination before saving this draft." : undefined}
            error={failure?.fields?.destination_id}>
            {(attributes) => (
              <select {...attributes} defaultValue={savedDestination} required>
                <option value="">Choose a destination</option>
                {savedDestinationUnavailable &&
                  <option value={savedDestination} disabled>Saved destination unavailable</option>}
                {destinations.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
              </select>
            )}
          </Field>
          <p className="hint">An owner other than the submitter must approve every adjustment.</p>
        </fieldset>
        <div className="actions">
          <button className="primary" type="submit" aria-disabled={pending}>Save draft</button>
          <button type="submit" value="preview" aria-disabled={pending}>Preview request form</button>
          <span role="status">{pending ? "Saving draft…" : succeeded ? "Draft saved." : ""}</span>
        </div>
      </form>
      {preview && (
        <section aria-label="Request form preview">
          <h2 ref={previewHeading} tabIndex={-1}>Request form preview</h2>
          <AdjustmentForm workflows={[{ id: "preview", label: preview.name, limits: preview.definition }]}
            inventory={previewInventory} />
        </section>
      )}
    </div>
  );
}
