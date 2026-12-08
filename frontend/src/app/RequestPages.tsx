import { useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import { AdjustmentForm } from "../features/requests/AdjustmentForm";
import { filterKeys, RequestQueue, type RequestPage } from "../features/requests/RequestQueue";
import { EmptyState, LoadPanel, type LoadState } from "../components/states";
import { allPages, api, errorMessage, useResource, type Page } from "./api";
import { ExportAction } from "./ActivityPages";
import { ActionForm, text } from "./SetupPages";
import type { Approval, Change, Delivery, Identity, Item, Membership, OpsRequest, RequestDetailRecord, Step, WorkflowWithVersions } from "./productTypes";

export type WorkspaceProps = {
  path: string; root: string; member: Membership; identity: Identity; change: Change;
  workflows: LoadState<WorkflowWithVersions[]>;
};

const statusLabels: Record<OpsRequest["status"], string> = {
  queued: "Queued", running: "Running", awaiting_approval: "Awaiting approval",
  succeeded: "Succeeded", rejected: "Rejected", failed: "Failed", cancelled: "Cancelled",
};
const stepLabels = { validate: "Validation", approval: "Owner approval", deliver: "Delivery" };
const stepStates: Record<string, string> = {
  pending: "Pending", running: "Running", waiting: "Waiting", succeeded: "Succeeded", failed: "Failed", cancelled: "Cancelled",
};

const eventLabels: Record<string, string> = {
  "request.submitted": "Request submitted",
  "request.awaiting_approval": "Awaiting approval",
  "approval.approved": "Request approved",
  "approval.rejected": "Request rejected",
  "request.cancelled": "Request cancelled",
  "request.failed": "Request failed",
  "delivery.started": "Delivery started",
  "delivery.retry_queued": "Automatic retry queued",
  "delivery.retry_requested": "Retry requested",
  "delivery.acknowledged": "Delivery acknowledged",
  "delivery.failed": "Delivery failed",
  "delivery.unknown": "Delivery outcome unknown",
};
type QueueResponse = Page<OpsRequest & { last_event: string | null }> & { previous_cursor: string | null };

function versionIndex(workflows: WorkspaceProps["workflows"]) {
  return new Map(workflows.kind === "ready" ? workflows.data.flatMap((workflow) =>
    workflow.versions.map((version) => [
      version.id, { name: version.workflow_name_snapshot ?? workflow.name, number: version.version_no },
    ] as const)) : []);
}

export function QueuePage({ path, root, member, identity, workflows, change }: WorkspaceProps) {
  const [params] = useSearchParams();
  const [query] = useResource(path + "/requests?" + params, () => api<QueueResponse>(path + "/requests?" + params), "live");
  const [members] = useResource(path + "/memberships", () => allPages<Membership>(path + "/memberships"));
  const versions = versionIndex(workflows);
  const state: LoadState<RequestPage> = query.kind === "ready" ? { kind: "ready", data: {
    rows: query.data.items.map((row) => ({
      id: row.id, sku: row.payload.sku, delta: row.payload.delta, status: row.status, createdAt: row.created_at,
      submitter: row.submitted_by === identity.user.id ? identity.user.email : row.submitted_by,
      workflow: row.workflow_name_snapshot ?? "Workflow",
      version: row.version_no,
      lastEvent: row.last_event && (eventLabels[row.last_event] ?? row.last_event),
    })), nextCursor: query.data.next_cursor ?? undefined, previousCursor: query.data.previous_cursor ?? undefined,
  } } : query;
  const filters = Object.fromEntries(filterKeys.flatMap((key) => {
    const value = params.get(key);
    return value === null ? [] : [[key, value]];
  }));
  return <RequestQueue role={member.role} state={state} asOf={Date.now()} newAdjustment={root + "/requests/new"}
    exportAction={<ExportAction key={JSON.stringify(filters)} path={path} change={change} kind="requests" filters={filters} />}
    importCsv={root + "/imports"}
    requestHref={(id) => root + "/requests/" + id}
    workflows={Array.from(versions, ([id, version]) => ({ id, label: version.name + " v" + version.number }))}
    submitters={members.kind === "ready" ? members.data.map(({ user_id, role }) => ({
      id: user_id, label: user_id === identity.user.id ? "Me" : role + " " + user_id.slice(0, 8),
    })) : []} />;
}

export function NewRequest({ path, root, workflows, change }: WorkspaceProps) {
  const navigate = useNavigate();
  const [inventory] = useResource(path + "/inventory", () => allPages<Item>(path + "/inventory"));
  return <div className="page">
    <h1>New adjustment</h1>
    <LoadPanel state={workflows} resource="published workflows">{(items) =>
      <LoadPanel state={inventory} resource="inventory">{(stock) => <AdjustmentForm
        inventory={stock} workflows={items.flatMap((workflow) => {
          const version = workflow.versions.find(({ id }) => id === workflow.published_version_id);
          return version && !workflow.archived ? [{
            id: version.id, label: (version.workflow_name_snapshot ?? workflow.name) + " v" + version.version_no,
            limits: version.definition,
          }] : [];
        })}
        onSubmit={async (payload) => {
          try {
            const result = await change<{ resource_id: string }>(path + "/requests", "POST", payload);
            navigate(root + "/requests/" + result.resource_id);
          } catch (error) {
            return { message: errorMessage(error) };
          }
        }}
      />}</LoadPanel>}</LoadPanel>
  </div>;
}

export function ApprovalInbox({ path, root, identity }: WorkspaceProps) {
  const [state] = useResource(path + "/approvals", async () => {
    const approvals = await api<Page<Approval>>(path + "/approvals");
    return Promise.all(approvals.items.map(async (approval) => ({
      approval, request: await api<OpsRequest>(path + "/requests/" + approval.request_id),
    })));
  }, "live");
  return <div className="page">
    <h1>Approvals</h1>
    <LoadPanel state={state} resource="approvals">{(items) => items.length
      ? <ul className="panel state-panel record-list">{items.map(({ approval, request }) =>
        <li key={approval.id}><Link to={root + "/requests/" + request.id}>
          Review {request.payload.sku} ({request.payload.delta > 0 ? "+" : ""}{request.payload.delta})
        </Link>{request.submitted_by === identity.user.id && <span>A different owner must decide</span>}</li>)}</ul>
      : <EmptyState title="No pending approvals">Validated requests will appear here for an owner to review.</EmptyState>}
    </LoadPanel>
  </div>;
}

function ApprovalPanel({ approval, request, change, path, refresh }: {
  approval: Approval; request: OpsRequest; change: Change; path: string; refresh: () => void;
}) {
  const [decision, setDecision] = useState<"approve" | "reject">("approve");
  const { delta, sku } = request.payload;
  const effect = delta > 0 ? "Add " + delta + " units to SKU " + sku : "Remove " + Math.abs(delta) + " units from SKU " + sku;
  return <ActionForm label="Approval decision" button={decision === "approve" ? "Approve adjustment" : "Reject adjustment"}
    onSuccess={refresh} apply={async (data) => {
      await change(path + "/approvals/" + approval.id + "/decision", "POST", {
        decision, expected_revision: approval.revision, workflow_version_id: request.workflow_version_id,
        payload_sha256: request.payload_sha256, note: text(data, "note"),
      });
    }}>
    <p>{effect}.</p>
    <label className="field">Decision<select value={decision} onChange={(e) => setDecision(e.target.value === "reject" ? "reject" : "approve")}>
      <option value="approve">Approve</option><option value="reject">Reject</option>
    </select></label>
    <label className="field">Decision note (optional)<textarea name="note" maxLength={1000} rows={2} /></label>
  </ActionForm>;
}

export function RequestDetail({ id, path, root, member, identity, change }: WorkspaceProps & { id: string }) {
  const url = path + "/requests/" + id;
  const location = useLocation();
  const returnTo = location.state?.returnTo;
  const queue = root + "/requests";
  const [state, refresh] = useResource(url, async () => {
    const request = await api<RequestDetailRecord>(url);
    const [steps, delivery, approvals] = await Promise.all([
      api<Page<Step>>(url + "/steps"), api<Delivery | null>(url + "/delivery"),
      member.role === "owner" && request.status === "awaiting_approval"
        ? api<Page<Approval>>(path + "/approvals?request_id=" + id) : null,
    ]);
    const approval = approvals?.items.find(({ status }) => status === "pending");
    return { request, steps: steps.items, delivery, approval };
  }, "live");
  return <div className="page">
    <Link to={typeof returnTo === "string" && (returnTo === queue || returnTo.startsWith(queue + "?")) ? returnTo : queue}>
      Back to requests
    </Link>
    <h1>Adjustment request</h1>
    <LoadPanel state={state} resource="request">{({ request, steps, delivery, approval }) => {
      const canCancel = member.role !== "viewer" &&
        ["queued", "awaiting_approval"].includes(request.status) &&
        (!delivery || delivery.status === "pending");
      return <>
        <section className="panel state-panel detail" aria-label="Submitted adjustment">
          <h2>{request.payload.sku} <span className="quantity">{request.payload.delta > 0 ? "+" : ""}{request.payload.delta} units</span></h2>
          <p role="status" aria-label="Request status">{statusLabels[request.status]}</p>
          <dl>
            <dt>Request ID</dt><dd><code>{request.id}</code></dd>
            <dt>Submitted by</dt><dd>{request.submitted_by === identity.user.id ? identity.user.email : request.submitted_by}</dd>
            <dt>Reason</dt><dd>{request.payload.reason}</dd>
            <dt>Workflow version</dt><dd>{request.workflow_name_snapshot ?? "Workflow"} v{request.version_no}</dd>
            <dt>Published version ID</dt><dd><code>{request.workflow_version_id}</code></dd>
            <dt>Delivery destination</dt><dd>{request.destination_name_snapshot ?? "Local receiver"} · revision {request.destination_revision}</dd>
            <dt>Payload SHA-256</dt><dd><code>{request.payload_sha256}</code></dd>
          </dl>
        </section>
        <section className="panel state-panel" aria-label="Request timeline">
          <h2>Request timeline</h2>
          <ol className="timeline">{steps.map((step) => {
            const timestamp = step.finished_at ?? step.started_at;
            return <li key={step.id}>
              <strong>{stepLabels[step.kind]}</strong> <span>{stepStates[step.status] ?? step.status}</span>
              {step.error_code && <code>{step.error_code}</code>}
              {timestamp && <time dateTime={timestamp}>{new Date(timestamp).toLocaleString()}</time>}
            </li>;
          })}</ol>
        </section>
        {approval && request.submitted_by === identity.user.id && <EmptyState title="Another owner is needed">
          A different owner must review this adjustment.
        </EmptyState>}
        {approval && request.submitted_by !== identity.user.id &&
          <ApprovalPanel approval={approval} request={request} change={change} path={path} refresh={refresh} />}
        {delivery?.status === "unknown" && <EmptyState title="Outcome unknown">
          The receiver has yet to confirm whether it applied this adjustment.
          {request.status === "running" && !delivery.retryable && " An automatic retry is scheduled."}
        </EmptyState>}
        {canCancel && <ActionForm label="Cancel unsent work" button="Cancel request" onSuccess={refresh}
          apply={async () => { await change(url + "/cancel", "POST", { expected_revision: request.revision }); }}>
          <p>Cancellation closes this request before dispatch. A committed adjustment requires a separate approved change.</p>
        </ActionForm>}
        {member.role === "owner" && delivery?.retryable &&
          <ActionForm label="Retry delivery" button="Retry the same adjustment" onSuccess={refresh}
            apply={async () => { await change(url + "/retry", "POST", { expected_revision: request.revision }); }}>
            <p>The worker will reuse the approved payload and the same delivery event.</p>
          </ActionForm>}
        {delivery?.receipt && <section className="panel state-panel detail" aria-label="Receiver acknowledgment">
          <h2>Receiver acknowledged</h2>
          <dl>
            <dt>Inventory after adjustment</dt><dd>{delivery.receipt.units_after} units</dd>
            <dt>Adjustment ID</dt><dd><code>{delivery.receipt.adjustment_id}</code></dd>
            <dt>Logical event ID</dt><dd><code>{delivery.logical_event_id}</code></dd>
          </dl>
          <Link to={root + "/inventory"}>View inventory</Link>
        </section>}
      </>;
    }}</LoadPanel>
  </div>;
}
