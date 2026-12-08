import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useSearchParams, type To } from "react-router";
import type { ReactNode } from "react";
import type { Option, WorkspaceRole } from "../../app/WorkspaceShell";
import { EmptyState, LoadPanel, type LoadState } from "../../components/states";

const statusLabels = {
  queued: "Queued",
  running: "Running",
  awaiting_approval: "Awaiting approval",
  succeeded: "Succeeded",
  rejected: "Rejected",
  failed: "Failed",
  cancelled: "Cancelled",
} as const;

type RequestStatus = keyof typeof statusLabels;

export type RequestRow = {
  id: string;
  sku: string;
  delta: number;
  submitter: string;
  status: RequestStatus;
  createdAt: string;
  workflow: string;
  version: number | null;
  lastEvent: string | null;
};

export type RequestPage = {
  rows: readonly RequestRow[];
  previousCursor?: string;
  nextCursor?: string;
};

const filterLabels = { status: "Status", workflow_version_id: "Workflow version", submitted_by: "Submitter" };
const selectKeys = Object.keys(filterLabels) as (keyof typeof filterLabels)[];
export const filterKeys = ["q", "status", "workflow_version_id", "submitted_by", "created_from", "created_to"] as const;

function QueueFilters({ workflows, submitters }: {
  workflows: readonly Option[];
  submitters: readonly Option[];
}) {
  const [params, setParams] = useSearchParams();
  const end = useRef<HTMLInputElement>(null);
  const filterId = useId();
  const dateEndId = `${filterId}-date-end`;
  const dateErrorId = `${filterId}-date-error`;
  const [invalidRange, setInvalidRange] = useState(false);
  const [selections, setSelections] = useState(() => ({
    status: params.get("status") ?? "",
    workflow_version_id: params.get("workflow_version_id") ?? "",
    submitted_by: params.get("submitted_by") ?? "",
  }));
  const options = {
    status: Object.entries(statusLabels).map(([id, label]) => ({ id, label })),
    workflow_version_id: workflows,
    submitted_by: submitters,
  };

  function apply(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const from = String(data.get("created_from") ?? "");
    const to = String(data.get("created_to") ?? "");
    if (from && to && Date.parse(`${to}Z`) < Date.parse(`${from}Z`)) {
      setInvalidRange(true);
      end.current?.focus();
      return;
    }
    const next = new URLSearchParams(params);
    for (const field of filterKeys) {
      const value = String(data.get(field) ?? "").trim();
      if (!value) next.delete(field);
      else next.set(field, field.startsWith("created_") ? new Date(`${value}Z`).toISOString() : value);
    }
    next.delete("cursor");
    setParams(next);
  }

  function dateInputValue(name: "created_from" | "created_to") {
    const value = Date.parse(params.get(name) ?? "");
    return Number.isFinite(value) ? new Date(value).toISOString().slice(0, -1) : "";
  }

  function clear() {
    const next = new URLSearchParams(params);
    filterKeys.forEach((field) => next.delete(field));
    next.delete("cursor");
    setParams(next);
  }

  return (
    <form className="panel queue-filters" aria-label="Filter requests" onSubmit={apply}>
      <label>
        Search
        <input name="q" type="search" maxLength={100} defaultValue={params.get("q") ?? ""} />
      </label>
      {selectKeys.map((name) => {
        const id = `${filterId}-${name}`;
        const selected = selections[name];
        return (
          <div className="field" key={name}>
            <label htmlFor={id}>{filterLabels[name]}</label>
            <select id={id} name={name} value={selected} onChange={(event) => {
              setSelections({ ...selections, [name]: event.currentTarget.value });
            }}>
              <option value="">All</option>
              {selected && !options[name].some(({ id }) => id === selected) && (
                <option value={selected}>Current selection</option>
              )}
              {options[name].map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
            </select>
          </div>
        );
      })}
      <label className="date-filter">
        From (UTC)
        <input type="datetime-local" name="created_from" defaultValue={dateInputValue("created_from")}
          onChange={() => setInvalidRange(false)}
          min="0001-01-01T00:00" max="9999-12-31T23:59:59.999" step="0.001" />
      </label>
      <div className="field date-filter">
        <label htmlFor={dateEndId}>To (UTC)</label>
        <input ref={end} id={dateEndId} type="datetime-local" name="created_to"
          defaultValue={dateInputValue("created_to")} onChange={() => setInvalidRange(false)}
          aria-invalid={invalidRange || undefined} aria-describedby={invalidRange ? dateErrorId : undefined}
          min="0001-01-01T00:00" max="9999-12-31T23:59:59.999" step="0.001" />
        <p id={dateErrorId} className="field-error" aria-live="polite">
          {invalidRange && "Enter an end time on or after the start time."}
        </p>
      </div>
      <div className="actions">
        <button type="submit">Apply filters</button>
        {filterKeys.some((field) => params.has(field)) && (
          <button type="button" onClick={clear}>Clear all</button>
        )}
      </div>
    </form>
  );
}

function StatusBadge({ status }: { status: RequestStatus }) {
  return <span className="status-badge" data-status={status}>{statusLabels[status]}</span>;
}

function RequestAge({ date, asOf }: { date: string; asOf: number }) {
  const minutes = Math.max(0, Math.floor((asOf - Date.parse(date)) / 60_000));
  const age = minutes >= 1440 ? `${Math.floor(minutes / 1440)}d`
    : minutes >= 60 ? `${Math.floor(minutes / 60)}h` : `${minutes}m`;
  return <time dateTime={date} title={date}>{age} ago</time>;
}

function QueueRows({ rows, requestHref, asOf }: {
  rows: readonly RequestRow[];
  requestHref: (id: string) => To;
  asOf: number;
}) {
  const { search, pathname } = useLocation();

  function requestLink(row: RequestRow) {
    return <Link to={requestHref(row.id)} state={{ returnTo: pathname + search }}
      aria-label={`Request ${row.id} for SKU ${row.sku}`}><code>{row.id}</code></Link>;
  }

  return (
    <div className="panel queue-results">
      <table className="queue-table" aria-label="Requests">
        <thead>
          <tr>{["Request / SKU", "Delta", "Submitter", "Status", "Age", "Workflow version", "Last event"]
            .map((label) => <th key={label} scope="col">{label}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.id}>
              <th scope="row"><strong>{row.sku}</strong>{requestLink(row)}</th>
              <td className="quantity">{row.delta > 0 ? `+${row.delta}` : row.delta}</td>
              <td>{row.submitter}</td>
              <td><StatusBadge status={row.status} /></td>
              <td><RequestAge date={row.createdAt} asOf={asOf} /></td>
              <td>{row.workflow}{row.version !== null && ` · v${row.version}`}</td>
              <td>{row.lastEvent ?? "None recorded"}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <ul className="queue-list" aria-label="Requests" role="list">
        {rows.map((row) => (
          <li key={row.id}>
            <div className="row-line">
              <div><strong>{row.sku}</strong> <span className="quantity">
                {row.delta > 0 ? `+${row.delta}` : row.delta} units
              </span></div>
              <StatusBadge status={row.status} />
            </div>
            <div className="row-line">{requestLink(row)}<RequestAge date={row.createdAt} asOf={asOf} /></div>
            <details>
              <summary>Request details</summary>
              <dl>
                <dt>Submitter</dt><dd>{row.submitter}</dd>
                <dt>Workflow version</dt><dd>{row.workflow}{row.version !== null && ` · v${row.version}`}</dd>
                <dt>Last event</dt><dd>{row.lastEvent ?? "None recorded"}</dd>
              </dl>
            </details>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function RequestQueue({ role, state, workflows, submitters, requestHref, newAdjustment, importCsv, exportAction, asOf }: {
  role: WorkspaceRole;
  state: LoadState<RequestPage>;
  workflows: readonly Option[];
  submitters: readonly Option[];
  requestHref: (id: string) => To;
  newAdjustment?: To;
  importCsv?: To;
  exportAction?: ReactNode;
  asOf: number;
}) {
  const [params] = useSearchParams();
  const { search } = useLocation();
  const previousSearch = useRef(search);
  const results = useRef<HTMLElement>(null);
  const filtered = filterKeys.some((field) => params.has(field));
  const retry = state.kind === "error" ? state.retry : undefined;
  const loadState = state.kind === "error" && retry ? { ...state, retry: () => {
    results.current?.focus();
    retry();
  } } : state;

  useEffect(() => {
    if (previousSearch.current !== search) {
      previousSearch.current = search;
      results.current?.focus();
    }
  }, [search]);

  function pageSearch(cursor: string) {
    const next = new URLSearchParams(params);
    next.set("cursor", cursor);
    return `?${next}`;
  }

  return (
    <div className="page">
      <div className="page-header">
        <h1>Requests</h1>
        {state.kind !== "forbidden" && role !== "viewer" && (newAdjustment || importCsv) && (
          <div className="actions">
            {newAdjustment && <Link className="button primary" to={newAdjustment}>New adjustment</Link>}
            {importCsv && <Link className="button" to={importCsv}>Import CSV</Link>}
          </div>
        )}
        {state.kind !== "forbidden" && role === "viewer" && importCsv && (
          <Link className="button" to={importCsv}>Import history</Link>
        )}
      </div>
      {role === "viewer" && <p className="hint">You can review requests. Editors and owners can submit adjustments.</p>}
      {state.kind !== "forbidden" && <QueueFilters key={search} workflows={workflows} submitters={submitters} />}
      {state.kind === "ready" && exportAction}
      <section ref={results} tabIndex={-1} aria-label="Request results">
        {params.has("cursor") && (state.kind === "error" || (state.kind === "ready" && state.data.rows.length === 0)) &&
          <Link to={`?${new URLSearchParams([...params].filter(([key]) => key !== "cursor"))}`}>First page</Link>}
        <LoadPanel state={loadState} resource="requests">
          {({ rows, previousCursor, nextCursor }) => (
            <>
              {rows.length > 0 ? <QueueRows rows={rows} requestHref={requestHref} asOf={asOf} /> : (
                <EmptyState title={filtered ? "No matching requests" : "No requests on this page"}>
                  {filtered ? "Change or clear the filters to see more requests."
                    : "Requests will appear here after an adjustment is submitted."}
                </EmptyState>
              )}
              {(previousCursor || nextCursor) && (
                <nav className="actions pagination" aria-label="Request pages">
                  {previousCursor && <Link className="button" to={pageSearch(previousCursor)}>Previous</Link>}
                  {nextCursor && <Link className="button" to={pageSearch(nextCursor)}>Next</Link>}
                </nav>
              )}
            </>
          )}
        </LoadPanel>
      </section>
    </div>
  );
}
