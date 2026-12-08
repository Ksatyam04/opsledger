import { useSearchParams } from "react-router";
import { LoadPanel } from "../components/states";
import { api, useResource } from "./api";

type Metrics = {
  window_start: string; window_end: string;
  request_count: number; queued_requests: number; oldest_queued_age_seconds: number | null;
  pending_approvals: number; dead_letters: number;
  completed_attempts: number; acknowledged_attempts: number; failed_attempts: number; unknown_attempts: number;
  retry_count: number; retry_distribution: { zero: number; one: number; multiple: number };
  delivery_success_rate: number | null; delivery_failure_rate: number | null; delivery_p95_ms: number | null;
};

const counts = new Intl.NumberFormat();
const percentages = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });

function dateTime(value: string) {
  return <time dateTime={value}>{new Date(value).toLocaleString(undefined, { timeZoneName: "short" })}</time>;
}

function age(seconds: number | null) {
  if (seconds === null) return "Unavailable";
  let remaining = seconds;
  const units = [[86400, "d"], [3600, "h"], [60, "m"], [1, "s"]] as const;
  return units.map(([divisor, suffix]) => {
    const value = Math.floor(remaining / divisor);
    remaining %= divisor;
    return value ? `${counts.format(value)}${suffix}` : "";
  }).filter(Boolean).slice(0, 2).join(" ") || "0s";
}

function rate(value: number | null, numerator: number, denominator: number) {
  return value === null ? "Unavailable" : <>
    {percentages.format(value)} <small className="hint">({counts.format(numerator)} of {counts.format(denominator)})</small>
  </>;
}

export function ReportsPage({ path }: { path: string }) {
  const [params, setParams] = useSearchParams();
  const selected = params.get("window");
  const window = selected === "24h" || selected === "30d" ? selected : "7d";
  const url = path + "/metrics?window=" + window;
  const [state, refresh] = useResource(url, () => api<Metrics>(url));

  return <div className="page">
    <div className="page-header"><h1>Operational reports</h1>
      <div className="actions report-controls">
        <label className="field">Activity window
          <select value={window} onChange={(event) => setParams({ window: event.target.value })}>
            <option value="24h">Last 24 hours</option><option value="7d">Last 7 days</option><option value="30d">Last 30 days</option>
          </select>
        </label>
        <button type="button" onClick={refresh}>Refresh report</button>
      </div>
    </div>
    <LoadPanel state={state} resource="operational report">{(metrics) => <>
      <section className="panel state-panel" aria-label="Current backlog">
        <h2>Current backlog</h2>
        <p className="hint">As of {dateTime(metrics.window_end)}. Includes work from before the selected window.</p>
        <dl className="report-totals">
          <div><dt>Queued requests</dt><dd>{counts.format(metrics.queued_requests)}</dd></div>
          <div><dt>Oldest queued since submission</dt><dd>{age(metrics.oldest_queued_age_seconds)}</dd></div>
          <div><dt>Pending approvals</dt><dd>{counts.format(metrics.pending_approvals)}</dd></div>
          <div><dt>Stored dead-lettered jobs</dt><dd>{counts.format(metrics.dead_letters)}</dd></div>
        </dl>
      </section>
      <section className="panel state-panel" aria-label="Activity in selected window">
        <h2>Activity in selected window</h2>
        <p className="hint" role="status">From {dateTime(metrics.window_start)} up to {dateTime(metrics.window_end)}.</p>
        <dl className="report-totals">
          <div><dt>Requests submitted</dt><dd>{counts.format(metrics.request_count)}</dd></div>
          <div><dt>Finalized delivery attempts</dt><dd>{counts.format(metrics.completed_attempts)}</dd></div>
          <div><dt>Retry attempts started</dt><dd>{counts.format(metrics.retry_count)}</dd></div>
        </dl>
        <div className="report-detail">
          <div>
            <h3>Attempt outcomes</h3>
            <dl className="report-breakdown">
              <dt>Acknowledgment rate</dt><dd>{rate(metrics.delivery_success_rate, metrics.acknowledged_attempts, metrics.completed_attempts)}</dd>
              <dt>Failure rate</dt><dd>{rate(metrics.delivery_failure_rate, metrics.failed_attempts, metrics.completed_attempts)}</dd>
              <dt>Unknown outcomes</dt><dd>{counts.format(metrics.unknown_attempts)}</dd>
              <dt>p95 acknowledgment time</dt><dd>{metrics.delivery_p95_ms === null
                ? "Unavailable" : counts.format(metrics.delivery_p95_ms) + " ms"}</dd>
            </dl>
            <p className="hint">Rates use all finalized attempts, including unknowns. Timing measures acknowledged dispatch attempts.</p>
          </div>
          <div>
            <h3>Retry distribution</h3>
            <dl className="report-breakdown">
              <dt>No retries started</dt><dd>{counts.format(metrics.retry_distribution.zero)}</dd>
              <dt>One retry started</dt><dd>{counts.format(metrics.retry_distribution.one)}</dd>
              <dt>Two or more retries started</dt><dd>{counts.format(metrics.retry_distribution.multiple)}</dd>
            </dl>
            <p className="hint">Counts deliveries with at least one attempt started in this window.</p>
          </div>
        </div>
      </section>
    </>}</LoadPanel>
  </div>;
}
