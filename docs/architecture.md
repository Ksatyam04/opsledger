# OpsLedger architecture

## Operational reports

`GET /api/v1/tenants/{tenant_id}/metrics` verifies active membership in the runtime transaction and sets the tenant context. One PostgreSQL statement reads the projections under a single snapshot. The report uses `statement_timestamp()` as its displayed end and returns both bounds. Activity uses `[window_start, window_end)` over a bounded 24-hour, 168-hour, or 720-hour interval. Explicit tenant predicates complement RLS.

| Measurement | Source and grain |
| --- | --- |
| Current queue and oldest age | One `ops_requests` row in `queued` state per item. Age is elapsed whole seconds since the earliest submission in that state. An empty queue has no age. |
| Pending approvals | Current `ops_approvals` rows in `pending` state. |
| Dead-lettered jobs | Current `job_runs` rows in `dead_letter` state, including a retained job superseded by a manual retry. |
| Requests submitted | Request rows by `created_at` in the selected window. |
| Attempt outcomes | Finalized `ops_delivery_attempts` rows by `finished_at`. Acknowledgment has no error code. The worker's uncertain codes, including expired leases, count as unknown. Other finalized errors count as failed. Each rate divides by all finalized attempts. |
| Acknowledgment p95 | PostgreSQL `percentile_cont(0.95)` over acknowledged attempt dispatch-to-persisted-completion milliseconds. Negative durations are excluded. |
| Retry totals and distribution | Attempt rows by `started_at`. An `attempt_no` above one is a retry across worker jobs. Group deliveries with a start in the window by zero, one, or multiple retry starts. |

Empty rate and percentile inputs return `null`. Counts return zero. A dispatch can contribute a start and a finish to different windows. Open attempts contribute to the start-based distribution and enter the outcome denominator only after finalization. Rates describe sender attempts, so a recovered delivery can contribute an unknown attempt and a later acknowledgment. Percentile timing includes the dispatch and sender finalization path. It excludes approval wait and retry backoff. The report needs no new tables, materialized state, or migration.

Request detail loads the tenant-authorized delivery summary and an ordered page of attempt records. Attempt cursors are scoped to the delivery. The browser displays timestamps, response status, and safe error codes. It shows the recorded lease deadline only for an unfinished attempt whose job is still running with that attempt's lease token. The retry confirmation preserves the request revision check and the original delivery identity.

## Native service

`scripts.project` owns the local command interface. FastAPI runs on loopback. The liveness route tests the API process. The readiness route runs a bounded, read-only query through the configured PostgreSQL 17 client under the application role. Application queries use SQLAlchemy Core and psycopg. Configuration and PostgreSQL errors use safe categories in HTTP responses and command output.

Python wheels and the frontend dependencies are locked in `backend/requirements.txt` and `frontend/package-lock.json`. Installed distributions carry their dependency license notices.

## Browser application

Vite builds the React application from `frontend/index.html`. FastAPI serves the same build and its assets alongside the browser API. The shell shows navigation for the active workspace and role. React Router owns filter and cursor search parameters. Request links carry the originating path and filters for return navigation. The shell closes mobile navigation and moves focus to main content when the path changes. Queue filter changes and retry move focus to the results region. Reversed UTC date ranges keep the current result set and focus the invalid field.

Native form controls use explicit labels, linked validation messages and a focused error summary. Adjustment validation uses the selected workflow's limits. The submission callback receives the version ID, SKU, signed delta and original reason. The workflow editor takes allowed destinations and a draft snapshot, and reuses the adjustment form for a preview. The save callback receives the expected revision and returns the acknowledged draft or a safe error. An acknowledged save advances the revision for subsequent edits. Background refetches preserve local edits and the original expected revision. Route integration should key the editor by workspace and workflow when opening a different draft.

Product routes load authorized data through the same-origin API. The request detail polls saved request, step and delivery state every two seconds. Browser mutations fetch a CSRF token and retain a mutation's idempotency key for retries after an uncertain response. Component tests use an in-memory router and fixtures under `frontend/browser/`. The separate Playwright journey loads the built app and uses the real PostgreSQL-backed services.

## Queue and workflow history

The queue returns one row per request for the authenticated tenant. The immutable `(created_at, id)` tuple orders rows newest first and disambiguates equal timestamps. Previous scans in ascending order, trims the lookahead row and reverses the page before returning it. Each cursor carries a direction, an anchor request ID and a digest of the tenant, filters and limit. The query resolves the anchor through authorized tenant access and RLS. Page reads reflect live status changes. Literal substring search uses bound values and keeps the configured 100-character limit.

The queue joins the request to its published version and reads the latest persisted request topic by tenant, request ID and event sequence. Migration `0005_queue_history` adds indexes for the default tenant seek and request event lookup. The substring search can still scan matching tenant rows. Comparative measurements belong to O11.

Publication locks the workflow draft and reads the destination under a shared row lock. It stores the definition hash, workflow name and description, and destination ID, name, endpoint, revision, secret reference and key version on the immutable version. Renaming or disabling a destination increments its mutable revision and affects eligibility for future publications. Existing requests and delivery attempts retain their published binding. Approval copies the frozen route to the delivery, and the worker verifies that copy against the published version before dispatch. The version history and request detail expose the routing snapshot. Signing references stay server-side.

Legacy versions keep their exact existing definition and routing during upgrade. Their display snapshots can be null because the prior schema never retained those publication-time values. An idempotent replay of a legacy publish returns the original receipt body. The history read supplies the version's stored routing snapshot. Runtime grants permit edits to destination name, enabled flag and revision. Published workflow versions, request bindings and delivery bindings are guarded by the restricted database grants.

## Migrations and roles

Alembic revision `0001_shared_domain` applies the shared DDL and the OpsLedger DDL in that order in a fresh schema. It adopts the existing bootstrap ledger only when both source hashes match the recorded baseline. Revision `0002_identity_permissions` grants the configured runtime login the identity and inventory privileges used at this gate. The app login has no table ownership, schema CREATE, BYPASSRLS, superuser role or membership in the migration owner. The migration login owns the tables and version ledger. Each migration runs in a PostgreSQL transaction under a per-schema advisory lock.

The trusted identity gateway queries users, sessions and memberships with bound parameters. For tenant activity, it verifies the session and live role first, then sets `app.tenant_id` transaction-locally. The 21 tenant business tables in the shared and domain baselines have forced RLS. Runtime inventory queries also bind the tenant ID explicitly. Composite foreign keys enforce tenant ownership of references independently of row visibility. For example, `audit_events(tenant_id, actor_id)` references `memberships(tenant_id, user_id)`. The database setting is a defense against mistakes in trusted queries. Possession of the application database login is equivalent to access to the trusted gateway.

Registration hashes passwords with Argon2id. Sessions and pre-auth challenges store only digests. Pre-auth challenges expire after ten minutes and are consumed once, including on rejected credentials. Authenticated sessions expire after eight hours. Logout revokes the session and registration or login rotates its token and CSRF context. Local rate limits apply to credential requests and challenge issuance per API process. A mutation checks its allowed Origin and CSRF context before writing. Tenant membership reads and mutations hold the active membership lock for the transaction.

Tenant creation commits the tenant, owner membership and audit together. A per-tenant advisory lock serializes membership changes so concurrent owner removals cannot both pass the last-owner check. Team and inventory mutations commit their effect, audit and idempotency receipt together. The receipt is scoped by tenant, actor, operation and key. Identical inputs replay the stored response and changed inputs return a conflict. The recorded expiry is 24 hours. Until retention cleanup is implemented, existing receipts continue to replay after that timestamp.

Integration tests run the actual API using the configured runtime login against fresh, uniquely named schemas inside `opsledger_dev`. A separate fixture simulates upgrading the bootstrap with an existing row. The migration login creates those schemas and drops only those test-owned schemas at teardown. The test for the inventory adjustment foreign key uses the migration login with forced RLS because O01's runtime grants exclude receiver writes.

The development schema receives migrations and table grants through `project migrate`. Revision `0003_workflow_execution` adds workflow, job, event and receiver grants under the existing forced RLS policies. Column-level update grants protect published definitions, submitted payloads and approval bindings. Receiver receipts are insert-only after creation. `project migrate-check` uses read-only transactions under both logins to check the revision, ownership, runtime grants and tenant-policy behavior.

## Workflow and import rules

`backend/app/transitions.py` operates on immutable snapshots. A request starts queued, runs validation, waits for approval, queues again for delivery, and succeeds after acknowledgment. Rejection closes both the request and approval. A failed or unknown delivery can be retried when the caller has classified it as recoverable. Retrying keeps the request binding and logical event ID. Cancellation checks the request revision, closes a pending approval, and requires dispatch to be still unsent.

An approval decision checks the active owner role, distinct submitter, approval revision, and exact request ID, workflow version and payload hash. A running job transition requires the currently observed lease token. A timeout can leave delivery `unknown`, including when a worker later retries the event. A definitive delivery failure requires evidence that no attempt applied the effect.

The API and worker load tenant-scoped snapshots under transaction locks and persist the allowed transitions. The worker fences writes by the current lease token and expiry.

`backend/app/canonical.py` hashes validated JSON as compact ASCII bytes with object keys sorted by Unicode code point and array order preserved. It escapes Unicode with lowercase JSON escapes, preserves the original string content, and encodes booleans and null as JSON literals. Numbers are signed safe-range integers (±9,007,199,254,740,991). Fractions and floats are rejected. UUIDs enter as validated strings. Existing idempotency receipts use the same bytes for current membership and inventory inputs. The receiver's body hash will cover the exact transmitted bytes.

`backend/app/imports.py` accepts up to 5 MiB of UTF-8 CSV bytes with an optional BOM and the ordered header `sku,delta,reason,client_row_id`. It accepts up to 1,000 data records, including rejected rows, and counts a quoted multiline record once. It validates field lengths, exact SKU membership and workflow-specific delta and reason limits. It returns safe row error codes alongside accepted payloads. The raw file SHA-256 covers the original bytes. Each row SHA-256 covers its parsed strings in order. The one-based data-record ordinal distinguishes even identical records within one file.

Revision `0004_csv_imports` adds transient bytes in `ops_import_sources`, tied to the same-tenant import by a composite foreign key and protected by forced row-level security. Upload commits the private bytes, file metadata, import record and validation job together. The unique file key scopes an exact-byte replay to a tenant and published workflow version. A worker can reclaim an expired validation lease. The current lease publishes the preview, counts and terminal job status together and removes the raw bytes in that transaction. The authorized error download renders record numbers and internal error codes from persisted invalid rows.

Confirmation locks the import row before inspecting its status and fingerprint. The fingerprint includes the import ID, file hash and sorted source-record ordinals. An authorized editor confirming the same set receives the stored result even with a different actor-scoped idempotency key. A different set gets 409 after finalization. One transaction creates the approval-bound requests, validation jobs, step records, events, audit entries and unique row mappings, then stores the final confirmation result. A rollback leaves the import in review. Column grants, same-tenant foreign keys and triggers protect the persisted request payload, confirmation and source-row bindings.

## Transaction boundaries

```mermaid
flowchart TD
    submit["API commits request, validation job, idempotency receipt and audit"]
    validate["Worker commits validation and pending approval"]
    approve["API commits owner decision, delivery job and event"]
    prepare["Worker claims lease and commits attempt before send"]
    receiver["Receiver commits stock update, adjustment and deduplication receipt"]
    finish["Worker verifies lease and commits acknowledgment"]
    submit --> validate --> approve --> prepare
    prepare -->|Signed loopback HTTP| receiver
    receiver -->|Receipt| finish
```

`job_runs` is the durable queue for validation and delivery. `ops_deliveries` stores the published destination snapshot, body hash and transport state for a request. Only the worker dispatches jobs. It commits the lease and attempt before HTTP. The receiver serializes each tenant/event pair and locks the inventory row while applying the delta. A duplicate with identical bytes returns the original receipt. A different body under the same event ID returns a conflict. Network attempts can repeat. The receiver keeps a single committed effect per tenant and event.

## Recovery and cancellation

| Event | Persisted result |
| --- | --- |
| Timeout, receiver 5xx or invalid acknowledgment | The delivery becomes `unknown`. A retry uses the same event ID and canonical bytes. The job stores its next available time and uses exponential backoff with jitter between 0.75 and 10 seconds across the retry cycle. New delivery jobs allow five claims. Existing jobs retain their stored limit. |
| Receiver declines the request with HTTP 4xx | The job stops automatic retries. If an earlier attempt could have committed, the delivery stays `unknown` and an owner can retry after resolving the refusal. A definitive refusal such as insufficient stock, with no earlier uncertain send, ends in `failed` and requires a new request for a changed adjustment. |
| Claims exhaust the job budget | The job becomes `dead_letter`. An owner with the current request revision can queue a new delivery job for a recoverable request. This preserves the delivery, approval, destination, event ID and body. Attempt numbering continues across jobs and the owner action has an idempotency receipt. |
| Lease expires | The next claimant closes the expired attempt and gets a fresh token. A claim that expired before preparation has no delivery attempt. Expiry after preparation is ambiguous. Completion requires the running job's current unexpired token and its still-open delivery attempt. |
| Cancel wins before preparation | The job and any open attempt close as cancelled and its lease clears. If approval was pending, it closes as cancelled. A prior approval remains recorded. |
| Preparation wins | The worker has recorded the outbound attempt and released the database transaction. Cancellation returns a conflict from this point, including while the effect is unknown or after acknowledgment. A compensating adjustment follows a new approval. |

Cancellation takes a lock on the observed active job before locking the request, then verifies the job reference again. Workers take those locks in the same order. Approval decisions and cancellation serialize on the request before locking its approval. Competing commands using the same initial revisions therefore produce one committed transition.

The recovery suite uses disposable schemas and loopback listeners. For the commit-before-timeout scenario, a test-only wrapper holds back the real receiver's HTTP response after its PostgreSQL transaction returns. The worker records a socket timeout, retries, and acknowledges the existing receipt. Additional test-only responses exercise HTTP 503 and malformed acknowledgments. Lease tests change the deadline in the isolated fixture and use the real PostgreSQL claim and completion queries.

### Release transaction evidence

| Observed O10 result | PostgreSQL boundary |
| --- | --- |
| Twenty simultaneous submissions with one key returned the same HTTP 202 receipt. The tenant retained one request, validation job, submitted event and idempotency row. Changing the quantity under that key returned HTTP 409. | `pg_advisory_xact_lock` serializes the tenant, actor, operation and key before the first receipt exists. The unique constraint on `idempotency_records (tenant_id, principal_id, operation, key)` backs the key grain. The request, job, steps, event, audit and response commit in the API transaction. Replay checks the stored canonical SHA-256. |
| Twenty signed attempts for a new event returned the same HTTP 200 receiver receipt and committed one stock adjustment. A changed body returned HTTP 409. Distinct credits both committed and only one of two competing debits could consume the available stock. | A per-tenant/event transaction advisory lock serializes the initial receipt lookup. `UNIQUE (tenant_id, logical_event_id)` protects receipt identity and `UNIQUE (tenant_id, receipt_id)` ties one adjustment to the receipt. `SELECT ... FOR UPDATE` serializes different events for the same inventory item, and `CHECK (units >= 0)` protects the stored balance. The receiver commits the receipt, balance and adjustment together in its own transaction. |
| The runtime login could read its own request and could not read it without a bound tenant or from another tenant. A foreign version reference failed with SQLSTATE `23503`. An insert into the wrong tenant failed with `42501`. | API membership and role checks precede the transaction-local `app.tenant_id` binding. Forced RLS applies `USING` to visible rows and `WITH CHECK` to writes. The composite foreign key from `ops_requests (tenant_id, workflow_version_id)` independently checks version ownership. The test verifies that the runtime role lacks ownership and RLS bypass. |
| The synthetic archive restored the request, immutable version, both saved responses and exact CSV bytes in a vacant schema. Replay kept the original stock effect and new work advanced the restored event sequence. | The archive captures committed PostgreSQL data. `stored_files` metadata and the `ops_export_artifacts` bytes share the snapshot. The restore applies schema, data, sequences, constraints, policies and grants in one transaction. The browser-facing API and the HMAC receiver reopened the restored data through the runtime login. |

The transaction locks add waiting on shared keys or SKUs. Their scopes allow unrelated submissions and different SKUs to proceed concurrently. A preliminary existence check alone would allow two first writers to see an empty receipt set. The transaction lock defines which writer can proceed before the unique row exists. Delivery after a committed receiver response still depends on lease fencing at the sender. The recovery test proves that a stale holder cannot acknowledge a job after a replacement claims it.

See the [O10 tests and recorded commands](o10-release-gates.md), the [O06 recovery evidence](../evidence/experiments/20261207T135349Z-o06/manifest.json), and the [restore runbook](backup-restore.md).

## Live events, inbox, and exports

Revision `0006_live_activity` retains existing event IDs and assigns new IDs under a per-tenant transaction advisory lock. A plain sequence can allocate a lower ID to a transaction that commits late. Serializing allocation through commit prevents a stream from passing an uncommitted lower ID for its tenant. The sequence still has gaps from rollbacks and other tenants. The lock adds contention among concurrent event writers within a tenant.

Each stream checks the session and membership in a short transaction before opening and on each poll. Idle streams poll every second. Reconnect captures a tenant watermark, validates the cursor against the latest 1,000 replayable changes, and sends bounded batches through the watermark before moving to live changes. An unknown or stale cursor receives the current tenant watermark with `resync_required`. The browser refetches authorized API resources, deduplicates IDs, polls every five seconds during disconnect, and retries the stream with backoff from two to sixteen seconds. The API caps concurrent streams at 32 per process. The replay window bounds reads while retaining existing event history.

Approval decisions commit the submitter's notification alongside the request change and audit entry. Inbox reads and mark-read bind both tenant and recipient in SQL and in transaction-local RLS policy settings. Only the `read_at` column is writable by the runtime login. Live hints carry the topic and request ID within the authorized tenant connection. Decision notes and notification contents stay on the authenticated data endpoints.

Export creation commits an actor-scoped idempotency receipt and a job with validated filters. The worker reuses the queue and audit predicates and reads a single ordered snapshot. It rechecks membership and the current lease before atomically publishing the file metadata, bytes, hash, and completion status. The artifact's composite file foreign key and forced RLS protect the tenant boundary. Download checks active membership, the requesting member, expiry, status, length and SHA-256. The worker periodically removes expired bytes and marks their file metadata deleted.
