import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { EmptyState, LoadPanel } from "../components/states";
import { ApiError, api, errorMessage, useResource, type Page } from "./api";
import type { WorkspaceProps } from "./RequestPages";
import type { WorkflowWithVersions } from "./productTypes";

type ImportSummary = {
  id: string;
  status: "validating" | "review" | "submitted" | "failed";
  job_status: string;
  workflow_version_id: string;
  created_at: string;
  source_rows: number;
  valid_rows: number;
  rejected_rows: number;
  error_code: string | null;
};
type ImportRow = {
  source_row: number;
  payload: { adjustment: { sku: string; delta: number; reason: string }; client_row_id: string } | null;
  error_code: string | null;
  request_id: string | null;
};
type Confirmation = { request_count: number };
type ImportRecord = ImportSummary & {
  file_sha256: string;
  rows: ImportRow[];
  confirmation_result: Confirmation | null;
};

const statusLabels = {
  validating: "Validating", review: "Ready for review", submitted: "Submitted", failed: "Validation failed",
};
const errorLabels: Record<string, string> = {
  INVALID_ENCODING: "Save the file as UTF-8 and upload it again.",
  INVALID_HEADER: "Use the header sku,delta,reason,client_row_id in that order.",
  FILE_TOO_LARGE: "Choose a CSV of at most 5 MiB.",
  TOO_MANY_ROWS: "Limit each CSV to 1,000 data records.",
  MALFORMED_CSV: "Check CSV quoting and field lengths, then upload the corrected file.",
  IMPORT_SOURCE_UNAVAILABLE: "The staged file is unavailable. Ask a workspace owner to investigate.",
  IMPORT_SOURCE_MISMATCH: "The staged file failed its integrity check. Ask a workspace owner to investigate.",
  LEASE_EXPIRED: "Validation exhausted its worker attempts. Ask a workspace owner to check the worker.",
  ROW_COLUMN_COUNT: "Expected four fields.",
  INVALID_SKU: "SKU is missing or invalid.",
  UNKNOWN_SKU: "SKU is absent from this workspace.",
  INVALID_DELTA: "Use a nonzero whole number within the workflow limit.",
  INVALID_REASON: "Check the reason length against the workflow limits.",
  INVALID_CLIENT_ROW_ID: "Enter a row ID of 1 to 128 characters.",
};

function workflowLabel(items: WorkflowWithVersions[], id: string) {
  for (const workflow of items) {
    const version = workflow.versions.find((entry) => entry.id === id);
    if (version) return (version.workflow_name_snapshot ?? workflow.name) + " v" + version.version_no;
  }
  return id;
}

function UploadForm({ path, root, change, items }: Pick<WorkspaceProps, "path" | "root" | "change"> & {
  items: WorkflowWithVersions[];
}) {
  const navigate = useNavigate();
  const key = useRef<string | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const versions = items.flatMap((workflow) => workflow.published_version_id && !workflow.archived
    ? [workflow.published_version_id] : []);

  async function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const file = form.get("file");
    if (!(file instanceof File) || file.size === 0 || file.size > 5 * 1024 * 1024) {
      setError("Choose a nonempty CSV file of at most 5 MiB.");
      return;
    }
    setBusy(true);
    setError("");
    key.current ??= crypto.randomUUID();
    try {
      const result = await change<{ resource_id: string }>(path + "/imports", "POST", form, key.current);
      navigate(root + "/imports/" + result.resource_id);
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  if (!versions.length) return <EmptyState title="A published workflow is required">
    <Link to={root + "/workflows"}>View workflows</Link>
  </EmptyState>;
  return <form className="panel editor-form" aria-labelledby="choose-csv" onSubmit={upload}
    onChange={() => { key.current = undefined; setError(""); }}>
    <h2 id="choose-csv">Choose file</h2>
    <fieldset className="form-fields" disabled={busy}>
      <label className="field">Published workflow
        <select name="workflow_version_id" required>
          {versions.map((id) => <option key={id} value={id}>{workflowLabel(items, id)}</option>)}
        </select>
      </label>
      <label className="field">CSV file
        <input name="file" type="file" accept=".csv,text/csv" required aria-describedby="csv-format" />
      </label>
      <p id="csv-format" className="hint">UTF-8 with columns <code>sku,delta,reason,client_row_id</code>.
        Up to 5 MiB and 1,000 data records.</p>
      <div className="actions">
        <button className="primary" type="submit">{busy ? "Uploading…" : "Validate CSV"}</button>
      </div>
    </fieldset>
    {error && <p role="alert">{error}</p>}
  </form>;
}

export function ImportsPage(props: WorkspaceProps) {
  const { path, root, member, workflows } = props;
  const [params, setParams] = useSearchParams();
  const cursor = params.get("cursor");
  const listPath = path + "/imports" + (cursor ? "?cursor=" + encodeURIComponent(cursor) : "");
  const [history] = useResource(listPath, () => api<Page<ImportSummary>>(listPath));
  return <div className="page">
    <div className="page-header"><h1>{member.role === "viewer" ? "CSV imports" : "Import CSV"}</h1>
      <Link to={root + "/requests"}>Back to requests</Link>
    </div>
    {member.role !== "viewer" && <LoadPanel state={workflows} resource="published workflows">
      {(items) => <UploadForm {...props} items={items} />}
    </LoadPanel>}
    <section className="panel state-panel" aria-labelledby="import-history">
      <h2 id="import-history">Import history</h2>
      <LoadPanel state={history} resource="import history">{({ items, next_cursor }) => <>
        {items.length ? <ul className="import-history">{items.map((entry) => <li key={entry.id}>
          <Link to={root + "/imports/" + entry.id}>Import <time dateTime={entry.created_at}>
            {new Date(entry.created_at).toLocaleString()}
          </time></Link>
          <span>{statusLabels[entry.status]}</span>
        </li>)}</ul> : <p>No imports on this page.</p>}
        <div className="actions">
          {cursor && <button type="button" onClick={() => setParams({})}>Latest imports</button>}
          {next_cursor && <button type="button" onClick={() => setParams({ cursor: next_cursor })}>Older imports</button>}
        </div>
      </>}</LoadPanel>
    </section>
  </div>;
}

function Review({ entry, path, root, member, change, workflows, refresh }: WorkspaceProps & {
  entry: ImportRecord;
  refresh: () => void;
}) {
  const [selected, setSelected] = useState<number[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [submitted, setSubmitted] = useState<Confirmation>();
  const progressHeading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (submitted) progressHeading.current?.focus();
  }, [submitted]);
  const result = entry.confirmation_result ?? submitted;
  const canConfirm = member.role !== "viewer" && entry.status === "review" && !result && entry.valid_rows > 0;
  const valid = entry.rows.filter((row) => row.payload !== null);
  const scrollRows = entry.rows.length > 30;

  async function confirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      setSubmitted(await change<Confirmation>(path + "/imports/" + entry.id + "/confirm", "POST", {
        expected_file_sha256: entry.file_sha256, selected_source_rows: [...selected].sort((a, b) => a - b),
      }));
      refresh();
    } catch (failure) {
      setError(errorMessage(failure));
      if (failure instanceof ApiError && failure.status === 409) refresh();
    } finally {
      setBusy(false);
    }
  }

  return <>
    <section className="panel state-panel" aria-label="Import status">
      <h2 ref={progressHeading} tabIndex={-1}>{entry.status === "validating" ? "Validate" : result ? "Import submitted" : entry.status === "review" ? "Review rows" : "Validation failed"}</h2>
      <p className="hint">Workflow {workflowLabel(workflows.kind === "ready" ? workflows.data : [], entry.workflow_version_id)}</p>
      {entry.status === "validating" && <p role="status">{entry.job_status === "queued"
        ? "Queued for validation. A local worker must be running."
        : "Validation is running. Review will open when it finishes."}</p>}
      {entry.status === "failed" && <p role="alert">{errorLabels[entry.error_code ?? ""] ?? "The file could not be validated."}</p>}
      {(entry.status === "review" || result) && <p role="status" aria-label="Row reconciliation">
        {entry.source_rows} source rows · {entry.valid_rows} valid · {entry.rejected_rows} rejected
      </p>}
      {result && <p role="status">{result.request_count} {result.request_count === 1 ? "request" : "requests"} submitted. This selection is final.</p>}
      {entry.status === "review" && !entry.valid_rows && <p>There are no valid rows to submit.</p>}
      {entry.rejected_rows > 0 && <a className="button" href={"/api/v1" + path + "/imports/" + entry.id + "/errors"}>Download row errors</a>}
    </section>
    {entry.rows.length > 0 && <form className="page" onSubmit={confirm}>
      <fieldset className="form-fields" disabled={busy}>
        <legend>Source records</legend>
        {canConfirm && <div className="actions">
          <button type="button" onClick={() => setSelected(valid.map((row) => row.source_row))}>Select all valid rows</button>
          <button type="button" onClick={() => setSelected([])} disabled={!selected.length}>Clear selection</button>
        </div>}
        <div className={scrollRows ? "panel import-row-scroll" : "panel"}
          role={scrollRows ? "region" : undefined} aria-label={scrollRows ? "Source records" : undefined}
          tabIndex={scrollRows ? 0 : undefined}>
          <table className="import-table" aria-label="CSV source records">
            <thead><tr><th scope="col">Row</th><th scope="col">Adjustment</th><th scope="col">Outcome</th></tr></thead>
            <tbody>{entry.rows.map(({ source_row, payload, error_code, request_id }) => <tr key={source_row}>
              <th scope="row">
                {canConfirm && payload ? <label className="import-row-select">
                  <input type="checkbox" aria-label={"Select row " + source_row}
                  checked={selected.includes(source_row)} onChange={(event) => {
                    const checked = event.currentTarget.checked;
                    setSelected((rows) => checked ? [...rows, source_row] : rows.filter((row) => row !== source_row));
                  }} />
                  {source_row}
                </label> : source_row}
              </th>
              <td>{payload ? <>
                <strong>{payload.adjustment.sku} ({payload.adjustment.delta > 0 ? "+" : ""}{payload.adjustment.delta})</strong>
                <div>{payload.adjustment.reason}</div>
                <small className="hint">Client row ID {payload.client_row_id}</small>
              </> : "Rejected"}</td>
              <td>{request_id ? <Link to={root + "/requests/" + request_id}>View request for row {source_row}</Link>
                : error_code ? errorLabels[error_code] ?? "Invalid row."
                : result ? entry.status === "submitted" ? "Skipped" : "Finalizing" : "Valid"}</td>
            </tr>)}</tbody>
          </table>
        </div>
        {canConfirm && <section className="panel state-panel import-confirm">
          <h2>Submit valid rows</h2>
          <p role="status">{selected.length} of {entry.valid_rows} valid rows selected. Confirmation creates requests
            for owner approval and finalizes this import.</p>
          <button className="primary" type="submit" disabled={!selected.length}>
            {busy ? "Submitting…" : "Confirm selected rows"}
          </button>
        </section>}
      </fieldset>
      {error && <p role="alert">{error}</p>}
    </form>}
  </>;
}

export function ImportDetail(props: WorkspaceProps & { id: string }) {
  const { path, root, id } = props;
  const url = path + "/imports/" + id;
  const [state, refresh] = useResource(url, () => api<ImportRecord>(url), (entry) => entry.status === "validating");
  return <div className="page">
    <div className="page-header"><h1>CSV import</h1><Link to={root + "/imports"}>Import history</Link></div>
    <LoadPanel state={state} resource="CSV import">
      {(entry) => <Review {...props} entry={entry} refresh={refresh} />}
    </LoadPanel>
  </div>;
}
