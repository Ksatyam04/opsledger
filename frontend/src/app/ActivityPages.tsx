import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { EmptyState, LoadPanel } from "../components/states";
import { api, errorMessage, useResource, type Page } from "./api";
import type { Change } from "./productTypes";

type Receipt = { job_id: string; resource_id: string };
type ExportJob = { status: "queued" | "running" | "succeeded" | "failed" | "cancelled" | "dead_letter"; error_code: string | null };
export type Inbox = Page<{
  id: string; topic: string; resource_kind: string; resource_id: string | null;
  created_at: string; read_at: string | null;
}> & { unread_count: number };
type AuditRow = { id: string; actor_id: string | null; action: string; resource_kind: string;
  resource_id: string | null; created_at: string };

export function ExportAction({ path, change, kind, filters }: {
  path: string; change: Change; kind: "requests" | "audit"; filters: Record<string, string>;
}) {
  const [receipt, setReceipt] = useState<Receipt>();
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState("");
  const [processing, setProcessing] = useState(false);
  return <div className="actions export-action">
    <button type="button" disabled={starting || processing} onClick={async () => {
      setStarting(true);
      setReceipt(undefined);
      setError("");
      try {
        setReceipt(await change<Receipt>(path + "/exports", "POST", { kind, ...filters }));
        setProcessing(true);
      } catch (failure) { setError(errorMessage(failure)); }
      finally { setStarting(false); }
    }}>{kind === "requests" ? "Export filtered requests" : "Export filtered audit"}</button>
    {error && <p role="alert">{error}</p>}
    {starting && <span role="status">Starting CSV export</span>}
    {receipt && <ExportProgress path={path} receipt={receipt} onPending={setProcessing} />}
  </div>;
}

function exportPending(job: ExportJob) {
  return job.status === "queued" || job.status === "running";
}

function ExportProgress({ path, receipt, onPending }: { path: string; receipt: Receipt; onPending: (pending: boolean) => void }) {
  const url = path + "/jobs/" + receipt.job_id;
  const [state] = useResource(url, () => api<ExportJob>(url), exportPending);
  const pending = state.kind === "loading" || (state.kind === "ready" && exportPending(state.data));
  useEffect(() => onPending(pending), [onPending, pending]);
  return <LoadPanel state={state} resource="export status">{(job) => {
    if (exportPending(job)) return <span role="status">Preparing CSV</span>;
    if (job.status === "succeeded") return <a className="button"
      href={"/api/v1" + path + "/exports/" + receipt.resource_id + "/download"}>Download CSV</a>;
    return <p role="alert">{job.error_code === "EXPORT_TOO_LARGE"
      ? "This export exceeds the limit. Narrow the filters and try again."
      : "The export could not be prepared. Try again."}</p>;
  }}</LoadPanel>;
}

export function useInbox(path: string, cursor?: string | null, limit?: number) {
  const params = new URLSearchParams();
  if (cursor) params.set("cursor", cursor);
  if (limit) params.set("limit", String(limit));
  const url = path + "/notifications?" + params;
  return useResource(url, () => api<Inbox>(url), "live");
}

function Time({ value }: { value: string }) {
  return <time dateTime={value}>{new Date(value).toLocaleString()}</time>;
}

function Pages({ current, next }: { current: URLSearchParams; next: string | null }) {
  const first = new URLSearchParams(current);
  first.delete("cursor");
  const later = new URLSearchParams(current);
  if (next) later.set("cursor", next);
  return <nav className="actions pagination" aria-label="Pages">
    {current.has("cursor") && <Link to={"?" + first}>First page</Link>}
    {next && <Link to={"?" + later}>Next</Link>}
  </nav>;
}

export function NotificationsPage({ path, root, change }: { path: string; root: string; change: Change }) {
  const [params] = useSearchParams();
  const [state, refresh] = useInbox(path, params.get("cursor"));
  const [pending, setPending] = useState<string>();
  const [error, setError] = useState("");
  return <div className="page">
    <h1>Notifications</h1>
    <LoadPanel state={state} resource="notifications">{(inbox) => <>
      {inbox.items.length === 0 ? <EmptyState title="No notifications">Approval decisions for your requests appear here.</EmptyState>
        : <ul className="panel activity-list" aria-label="Notification inbox">
          {inbox.items.map((item) => <li key={item.id}>
            <div>
              <strong>{item.topic === "approval.approved" ? "Request approved"
                : item.topic === "approval.rejected" ? "Request rejected" : item.topic}</strong>
              {item.resource_kind === "request" && item.resource_id &&
                <Link to={root + "/requests/" + item.resource_id}>View request</Link>}
              <Time value={item.created_at} />
            </div>
            {item.read_at ? <span>Read</span> : <button type="button" disabled={pending !== undefined}
              onClick={async () => {
                setPending(item.id);
                setError("");
                try {
                  await change(path + "/notifications/" + item.id + "/read", "POST");
                  refresh();
                  window.dispatchEvent(new Event("opsledger-activity-changed"));
                } catch (failure) { setError(errorMessage(failure)); }
                finally { setPending(undefined); }
              }}>{pending === item.id ? "Marking read" : "Mark read"}</button>}
          </li>)}
        </ul>}
      {error && <p role="alert">{error}</p>}
      <Pages current={params} next={inbox.next_cursor} />
    </>}</LoadPanel>
    {state.kind === "error" && params.has("cursor") && <Link to="?">First page</Link>}
  </div>;
}

const dateFilters = ["created_from", "created_to"] as const;

export function ActivityPage({ path, root, change }: { path: string; root: string; change: Change }) {
  const [params, setParams] = useSearchParams();
  const [error, setError] = useState("");
  const filters = Object.fromEntries([...params].filter(([key]) => key === "created_from" || key === "created_to"));
  const url = path + "/audit-events?" + params;
  const [state, refresh] = useResource(url, () => api<Page<AuditRow>>(url), "live");
  return <div className="page">
    <div className="page-header"><h1>Activity</h1>
      <button type="button" onClick={refresh}>Refresh activity</button>
    </div>
    <form key={String(params)} className="panel actions audit-filters" aria-label="Filter activity" onSubmit={(event) => {
      event.preventDefault();
      const form = new FormData(event.currentTarget);
      const next = new URLSearchParams();
      for (const key of dateFilters) {
        const value = String(form.get(key) ?? "");
        if (value) next.set(key, new Date(value + "Z").toISOString());
      }
      if (next.has("created_from") && next.has("created_to") &&
          Date.parse(next.get("created_from")!) > Date.parse(next.get("created_to")!)) {
        setError("Enter an end time on or after the start time.");
        return;
      }
      setError("");
      setParams(next);
    }}>
      {dateFilters.map((key) => {
        const date = Date.parse(params.get(key) ?? "");
        return <label className="field" key={key}>{key === "created_from" ? "From (UTC)" : "To (UTC)"}
          <input type="datetime-local" name={key} min="0001-01-01T00:00" max="9999-12-31T23:59:59.999"
            step="0.001" defaultValue={Number.isFinite(date) ? new Date(date).toISOString().slice(0, -1) : ""} />
        </label>;
      })}
      <button type="submit">Apply filters</button>
      {Object.keys(filters).length > 0 && <button type="button" onClick={() => { setError(""); setParams({}); }}>Clear all</button>}
      {error && <p role="alert">{error}</p>}
    </form>
    <LoadPanel state={state} resource="audit events">{(audit) => <>
      <ExportAction key={JSON.stringify(filters)} path={path} change={change} kind="audit" filters={filters} />
      {audit.items.length === 0 ? <EmptyState title="No matching activity">Change or clear the date filters.</EmptyState>
        : <ul className="panel activity-list audit-list" aria-label="Audit events">
          {audit.items.map((entry) => <li key={entry.id}>
            <div><strong>{entry.action}</strong><Time value={entry.created_at} /></div>
            <div>{entry.resource_kind === "request" && entry.resource_id
              ? <Link to={root + "/requests/" + entry.resource_id}>View request</Link>
              : <span>{entry.resource_kind}{entry.resource_id && " " + entry.resource_id}</span>}
            <span className="hint">{entry.actor_id ? "Actor " + entry.actor_id : "Worker"}</span></div>
          </li>)}
        </ul>}
      <Pages current={params} next={audit.next_cursor} />
    </>}</LoadPanel>
    {state.kind === "error" && params.has("cursor") && <Link to={"?" + new URLSearchParams(filters)}>First page</Link>}
  </div>;
}
