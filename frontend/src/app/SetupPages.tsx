import { useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link } from "react-router";
import { EmptyState, LoadPanel, type LoadState } from "../components/states";
import { WorkflowDraftForm, type WorkflowDraft } from "../features/workflows/WorkflowDraftForm";
import { allPages, errorMessage, useResource } from "./api";
import type { Change, Destination, Item, Membership, Workflow, WorkflowWithVersions } from "./productTypes";

export function ActionForm({ label, button, children, secondaryAction, apply, onSuccess }: {
  label: string; button: string; children?: ReactNode; apply: (data: FormData, command: string) => Promise<void>;
  onSuccess?: () => void;
  secondaryAction?: ReactNode;
}) {
  const busy = useRef(false);
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState("");
  const [saved, setSaved] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy.current) return;
    const form = event.currentTarget, data = new FormData(form);
    const submitter = (event.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null;
    busy.current = true;
    setPending(true);
    setMessage("");
    setSaved(false);
    try {
      await apply(data, submitter?.value ?? "");
      form.reset();
      setSaved(true);
      onSuccess?.();
    } catch (error) {
      setMessage(errorMessage(error));
    } finally {
      busy.current = false;
      setPending(false);
    }
  }
  return <form className="panel editor-form" aria-label={label} onSubmit={submit}>
    {children && <fieldset className="form-fields" disabled={pending}>
      <legend>{label}</legend>
      {children}
    </fieldset>}
    {message && <p role="alert">{message}</p>}
    <div className="actions">
      {secondaryAction}
      <button className="primary" type="submit" disabled={pending}>{button}</button>
      <span role="status">{pending ? "Saving…" : saved ? "Saved." : ""}</span>
    </div>
  </form>;
}

export function text(data: FormData, key: string) {
  return String(data.get(key) ?? "");
}

export function Input({ name, label, type = "text", min, max, minLength, maxLength }: {
  name: string; label: string; type?: string; min?: number; max?: number; minLength?: number; maxLength?: number;
}) {
  return <label className="field">{label}
    <input name={name} type={type} min={min} max={max} minLength={minLength} maxLength={maxLength} required />
  </label>;
}

export function InventoryPage({ path, owner, change }: { path: string; owner: boolean; change: Change }) {
  const [state, refresh] = useResource(path + "/inventory", () => allPages<Item>(path + "/inventory"), true);
  return <div className="page">
    <h1>Inventory</h1>
    {owner && <ActionForm label="Add inventory item" button="Create item"
      apply={async (data) => { await change(path + "/inventory", "POST", {
        sku: text(data, "sku"), name: text(data, "name"), initial_units: Number(data.get("units")),
      }); }} onSuccess={refresh}>
      <Input name="sku" label="SKU" maxLength={80} /><Input name="name" label="Item name" maxLength={200} />
      <Input name="units" label="Initial units" type="number" min={0} max={1_000_000_000} />
    </ActionForm>}
    <LoadPanel state={state} resource="inventory">{(items) => items.length
      ? <div className="panel state-panel"><table className="stock-table" aria-label="Inventory counts">
        <thead><tr><th scope="col">SKU</th><th scope="col">Item</th><th scope="col">Units</th></tr></thead>
        <tbody>{items.map((item) => <tr key={item.id}><th scope="row">{item.sku}</th><td>{item.name}</td><td>{item.units}</td></tr>)}</tbody>
      </table></div>
      : <EmptyState title="No inventory items">An owner can add an item with its current count.</EmptyState>}</LoadPanel>
  </div>;
}

export function TeamPage({ path, change }: { path: string; change: Change }) {
  const [state, refresh] = useResource(path + "/memberships", () => allPages<Membership>(path + "/memberships"));
  return <div className="page">
    <h1>Team settings</h1>
    <p>Ask your colleague to register, then add their email and choose a role. An editor can submit an adjustment for an owner to review.</p>
    <ActionForm label="Add team member" button="Add member" onSuccess={refresh} apply={async (data) => {
      await change(path + "/memberships", "POST", { email: text(data, "email"), role: text(data, "role") });
    }}>
      <Input name="email" label="Registered email" type="email" maxLength={254} />
      <label className="field">Role<select name="role"><option value="editor">Editor</option>
        <option value="owner">Owner</option><option value="viewer">Viewer</option></select></label>
    </ActionForm>
    <LoadPanel state={state} resource="memberships">{(items) => <section className="panel state-panel">
      <h2>Active memberships</h2>
      <ul>{items.filter((item) => item.active).map((item) => <li key={item.user_id}>
        {item.role} <code>{item.user_id}</code>
      </li>)}</ul>
    </section>}</LoadPanel>
  </div>;
}

const receiver = {
  name: "Local inventory receiver", endpoint_url: "http://127.0.0.1:8111/receiver/v1/tenants/{tenant_id}/adjustments",
  secret_ref: "OPSLEDGER_RECEIVER_KEY",
};

function DestinationEditor({ path, target, change, refresh }: {
  path: string; target: Destination; change: Change; refresh: () => void;
}) {
  return <details className="panel state-panel">
    <summary>{target.name} · revision {target.revision} · {target.enabled ? "Enabled" : "Disabled"}</summary>
    <ActionForm label="Destination settings" button="Save destination" onSuccess={refresh}
      apply={async (data) => {
        await change(path + "/destinations/" + target.id, "PATCH", {
          name: text(data, "name"), enabled: data.has("enabled"), expected_revision: target.revision,
        });
      }}>
      <label className="field">Destination name<input name="name" required maxLength={120} defaultValue={target.name} /></label>
      <label><input type="checkbox" name="enabled" defaultChecked={target.enabled} /> Enabled for future publications</label>
      <p>Signing key {target.key_version ?? "v1"}. Published versions keep their saved destination.</p>
    </ActionForm>
  </details>;
}

export function WorkflowPage({ path, root, owner, change, state, refresh }: {
  path: string; root: string; owner: boolean; change: Change;
  state: LoadState<WorkflowWithVersions[]>; refresh: () => void;
}) {
  const [destinations, refreshDestinations] = useResource(path + "/destinations", () => allPages<Destination>(path + "/destinations"));
  return <div className="page">
    <h1>Workflows</h1>
    <LoadPanel state={state} resource="workflows">{(workflows) => workflows.length > 0
      ? <ul className="panel state-panel record-list">{workflows.map((workflow) => {
        const version = workflow.versions.find(({ id }) => id === workflow.published_version_id);
        return <li key={workflow.id}><Link to={root + "/workflows/" + workflow.id}>{workflow.name}</Link>
          <span>{version ? "Published version " + version.version_no : "Unpublished"}</span></li>;
      })}</ul>
      : <EmptyState title="No workflows">An owner can create and publish an inventory adjustment workflow.</EmptyState>}
    </LoadPanel>
    {owner && <LoadPanel state={destinations} resource="delivery destinations">{(items) => {
      const choices = items.filter((item) => item.enabled);
      return <>
        {choices.length > 0 && <ActionForm label="New workflow draft" button="Create draft" onSuccess={refresh} apply={async (data) => {
          await change(path + "/workflows", "POST", {
            name: text(data, "name"), definition: {
              contract_version: "inventory.adjustment.v1", two_person_approval: true,
              destination_id: text(data, "destination"), maximum_absolute_delta: Number(data.get("maximum")),
              minimum_reason_length: Number(data.get("minimum")),
            },
          });
        }}>
          <Input name="name" label="Workflow name" maxLength={120} />
          <Input name="maximum" label="Maximum absolute quantity" type="number" min={1} max={10_000} />
          <Input name="minimum" label="Minimum reason length" type="number" min={10} max={100} />
          <label className="field">Delivery destination<select name="destination">
            {choices.map(({ id, name }) => <option key={id} value={id}>{name}</option>)}
          </select></label>
        </ActionForm>}
        <section className="page" aria-label="Delivery destinations">
          <h2>Delivery destinations</h2>
          {items.map((target) => <DestinationEditor key={target.id + ":" + target.revision}
            path={path} target={target} change={change} refresh={refreshDestinations} />)}
          <ActionForm label="New delivery destination" button="Add local receiver" onSuccess={refreshDestinations}
            apply={async (data) => { await change(path + "/destinations", "POST", { ...receiver, name: text(data, "name"), key_version: text(data, "key_version") }); }}>
            <label className="field">Destination name<input name="name" required maxLength={120}
              defaultValue={items.length === 0 ? receiver.name : ""} /></label>
            <label className="field">Signing key version<select name="key_version" defaultValue="v1">
              <option value="v1">v1</option><option value="v2">v2</option>
            </select></label>
          </ActionForm>
        </section>
      </>;
    }}</LoadPanel>}
  </div>;
}

export function WorkflowHistory({ workflow }: { workflow: WorkflowWithVersions }) {
  return <section className="page" aria-label="Published workflow history">
    <h2>Published history</h2>
    {workflow.versions.length === 0 ? <EmptyState title="No published versions">
      Published versions will appear here.
    </EmptyState> : workflow.versions.map((version) => <details key={version.id} className="panel state-panel">
      <summary>Version {version.version_no}{version.id === workflow.published_version_id && " · Current"}
        {version.workflow_name_snapshot && " · " + version.workflow_name_snapshot}</summary>
      <dl className="snapshot-fields">
        <dt>Version ID</dt><dd><code>{version.id}</code></dd>
        <dt>Published</dt><dd><time dateTime={version.created_at}>{new Date(version.created_at).toLocaleString()}</time></dd>
        {version.workflow_description_snapshot && <><dt>Description</dt><dd>{version.workflow_description_snapshot}</dd></>}
        <dt>Maximum absolute quantity</dt><dd>{version.definition.maximum_absolute_delta}</dd>
        <dt>Minimum reason length</dt><dd>{version.definition.minimum_reason_length}</dd>
        <dt>Approval</dt><dd>A different owner</dd>
        <dt>Destination</dt><dd>{version.destination_name_snapshot ?? "Local receiver"} · revision {version.destination_revision}</dd>
        <dt>Destination ID</dt><dd><code>{version.destination_id}</code></dd>
        <dt>Receiver endpoint</dt><dd><code>{version.endpoint_snapshot}</code></dd>
        <dt>Definition SHA-256</dt><dd><code>{version.definition_sha256}</code></dd>
      </dl>
    </details>)}
  </section>;
}

export function DraftPage({ path, workflow, change, refresh }: {
  path: string; workflow: WorkflowWithVersions; change: Change; refresh: () => void;
}) {
  const [state] = useResource(path + "/draft-options", async () => {
    const [destinations, items] = await Promise.all([
      allPages<Destination>(path + "/destinations"), allPages<Item>(path + "/inventory"),
    ]);
    return { destinations: destinations.filter(({ enabled }) => enabled).map(({ id, name }) => ({ id, label: name })), items };
  });
  const publishedVersion = workflow.versions.find(({ id }) => id === workflow.published_version_id)?.version_no ?? null;
  const [draft, setDraft] = useState<WorkflowDraft>({
    name: workflow.name, description: workflow.description, definition: workflow.draft_definition,
    revision: workflow.draft_revision, publishedVersion,
  });
  const draftPath = path + "/workflows/" + workflow.id;
  return <div className="page">
    <LoadPanel state={state} resource="draft options">{({ destinations, items }) =>
      <WorkflowDraftForm key={draft.publishedVersion} draft={draft}
        destinations={destinations} previewInventory={items}
        onSave={async (update) => {
          try {
            const saved = await change<Workflow>(draftPath + "/draft", "PUT", update);
            const next = { ...update.workflow, revision: saved.draft_revision, publishedVersion: draft.publishedVersion };
            setDraft(next);
            refresh();
            return { kind: "saved", draft: next };
          } catch (error) {
            return { kind: "error", failure: { message: errorMessage(error) } };
          }
        }}
      />}</LoadPanel>
    <ActionForm label="Publish saved draft" button="Publish workflow" apply={async () => {
      const version = await change<{ version_no: number }>(draftPath + "/publish", "POST", { expected_revision: draft.revision });
      setDraft({ ...draft, revision: draft.revision + 1, publishedVersion: version.version_no });
      refresh();
    }}>
      <p>Publish draft revision {draft.revision} for new adjustments. Existing requests keep their published version.</p>
    </ActionForm>
  </div>;
}
