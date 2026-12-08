# opsledger decisions

Record a decision when it changes an important trade-off. Use date, context, alternatives, choice, reason, consequences and evidence. Prefer a short ADR under docs/adr for durable architecture decisions. Do not fabricate historical decisions or rewrite failures as planned successes.

Initial intended choices are in SPEC.md and shared/CONVENTIONS.md. Exact versions become decisions only after compatibility is verified.

## 2026-12-01 — O00 command scope

The command contract describes the full release, while O00 precedes migrations, domain logic and the end-to-end approval slice. O00 uses the installed PostgreSQL client for read-only diagnostics and implements the shared HTTP health routes. The authenticated inventory receiver, writes and job processing depend on later tasks, so their command names return explicit unavailable errors. This keeps the database and receiver transaction work with O01 and O04.

The dependency locks cover the code O00 runs. The frontend lock contains TypeScript for the readiness client. React and Vite enter with the UI implementation. The foundation `verify` manifest records the gate, checks and pending product verification. The release gate adds actual browser and recovery journeys.

## 2026-12-01 — Adopt the PostgreSQL baseline in O01

The configured `opsledger_dev` already has the shared and domain baseline and a bootstrap checksum ledger. Alembic adopts the baseline on a checksum match and records schema privileges as a separate revision. Fresh schemas execute the original shared and domain scripts in order. The existing migration login can create schemas inside `opsledger_dev` and has no cluster database-creation privilege. O01 isolates clean and upgrade tests in disposable schemas using both existing logins. Project verification reads the public migration state and runs fixtures only in those disposable schemas.

The shared identity summary says the CSRF bootstrap validates an exact Origin. Same-origin browser GET requests can omit Origin, so this read uses the same-origin response policy and validates Origin when supplied. Mutations always require an exact loopback Origin and a token bound to the browser or authenticated session. The inventory list contract calls for search but omits its query parameter. O01 accepts `q` as a bounded SKU/name search. The editor mutation boundary is verified through the same runtime gateway used by the routes. Editor request submission belongs to the workflow milestone.

## 2026-12-01 — O02 canonical bytes and CSV record identity

Use the existing receipt serializer's compact ASCII JSON format so O01 receipts can replay with the same fingerprint. The canonical helper accepts validated JSON scalars and containers with safe-range integers, rejects floats and invalid Unicode, and preserves string normalization. Golden vectors cover byte compatibility and Unicode key ordering. Hashes identify values. Authorization, uniqueness and version immutability require their own application and database checks.

The CSV contract names `client_row_id`, while confirmation selects numeric `source_row` and storage enforces uniqueness by import and row number. Treat `client_row_id` as opaque nonblank text of up to 128 characters and use the data-record ordinal as the source row identity. Repeated identifiers and identical rows remain distinct. Use comma-delimited UTF-8 with an optional BOM. Parse deltas as signed decimal text with no padding, leading zeroes, or fractional notation. Check the reason minimum after trimming surrounding whitespace and preserve the original accepted reason. Keep the parser's standard field-size guard. Parsing failures reject the file, while parsed rows that fail field or workflow validation get row-level codes. File and record hashes have separate byte contracts documented in the architecture.

## 2026-12-02 — O03 frontend boundary

O03 precedes the server-backed browser journey. Build a component library with typed load states and action callbacks, and exercise it in an in-memory router confined to browser tests. The authored route and server-state layers will use the integrations described in the product specification. At this gate, native controls and bounded TypeScript validation cover both forms without a production fixture route. Preserve the draft's expected revision during refetch and advance it only from an acknowledged save result. This keeps stale edits eligible for the server's revision check and lets the next edit save against the last acknowledged snapshot.

## O04 execution boundary

Use `job_runs` as the transactional outbox for committed requests and approvals. Store delivery identity, frozen destination, body hash and transport status in `ops_deliveries`. This gives one claimable queue and one delivery record per request. The worker commits its attempt before HTTP and acknowledges the result only with its current lease. The receiver's tenant/event key and stock update live in a separate transaction. Repeated transport attempts can return the same committed receipt.

The destination accepts the fixed local endpoint template and a named environment key. The worker substitutes the approved tenant UUID, and the receiver uses a tenant-specific HMAC key derived from the configured local key. Test listeners use ephemeral loopback ports so the integration suite can exercise HTTP without attaching to a running development receiver.

The vertical slice uses polling to read persisted progress. The SSE and operator recovery gates cover replay and recovery controls. Revision `0003_workflow_execution` limits runtime updates to mutable workflow and execution fields while retaining the checksum-tracked baseline DDL.

## O05 CSV confirmation result and download

The API draft describes confirmation as a generic job receipt and mentions an error-file ID. The specification requires a durable result for the entire selected set and a downloadable error report. Confirmation synchronously commits that set and returns its row-to-request links. Each request then proceeds through its own durable validation job. Download errors through the tenant import route, generated from immutable row numbers and safe error codes. This avoids storing a second copy of the report.

Canonicalize selection order inside the shared import lock. Keep the final result with the import for its lifetime so cross-editor replays survive the separate actor receipt lifecycle. Reusing an identical uploaded file in the same tenant and workflow version points to its existing review or result. Validation remains bound to the version chosen at upload even if an owner later publishes another version.

## 2026-12-07 O06 dispatch and retry boundaries

Use the committed preparation transaction as the cancellation cutoff. The worker cannot atomically coordinate cancellation with socket writes or determine whether an expired prepared attempt reached the receiver. A queued or claimed first delivery can still be cancelled before preparation. A later HTTP refusal preserves the unknown outcome of an earlier ambiguous send.

The product specification calls for five delivery attempts and the shared queue defaults to three. Set new delivery jobs to five claims, keeping the existing validation budget and the limits on already-persisted jobs. The stored lease interval bounds takeover after an abandoned claim. HTTP failures use persisted backoff. Exhaustion allows a new, explicitly authorized job to reuse the original delivery. Keep its attempt history on the same delivery across jobs. The existing schema and grants cover these transitions.

## 2026-12-07 O07 queue links and publication history

The API draft described SKU search and a single forward cursor. The product and interface call for literal SKU, reason and ID search and Previous and Next. Use a fixed newest-first keyset order with a UUID tie-breaker. Use both directions with a query-scoped cursor. Earlier UUID-only queue links require a return to the first page. Status changes can move requests into or out of the live result set.

The delivery contract already stored the frozen endpoint, destination revision and key reference. Add publication-time display fields in revision `0005_queue_history`. Older publications keep their stored routing and use null for display context that was never collected. A destination edit can rename or disable its record for future publications. Existing published versions continue using their frozen local receiver configuration. Destination key rotation remains an advanced gate.

## O08 replay window and export ownership

Use the persisted request events as tenant-scoped invalidation hints. The common contract leaves retention open. Use a replay window of 1,000 changes through the reconnect watermark and resync outside that window. Preserve historical rows for request and queue reads. Allocate IDs under a per-tenant transaction lock so a committed cursor can safely advance past earlier IDs. The notification inbox reads the submitter's decision rows directly under recipient-scoped authorization.

Reuse the domain job endpoint and queue for asynchronous exports. A viewer may request an export, and an active member can download only their own completed exports. Apply the view's filters at worker execution and include all matching pages within the size limits. Store immutable CSV bytes for 24 hours in PostgreSQL with the existing file metadata and SHA-256. Apply the changes in a new migration to preserve the baseline DDL hashes and existing development rows.

## O09 report windows and delivery grain

The API draft names an explicit window but offers no selector. Use bounded rolling windows of 24 hours, 7 days, and 30 days with a 7-day default. Queue age, pending approvals, and dead-letter state describe the current backlog. In-window counts use request creation, attempt start, or attempt finish according to the metric. Rates describe sender-side finalized attempts. Unknowns share the denominator and have their own count. Use acknowledged attempt duration for p95 so the tail excludes approval wait, retry backoff, and expired leases.

The product spec calls for lease visibility in recovery, and the attempt response omitted it. Expose the nullable deadline for the job lease that still matches an unfinished attempt. A finished attempt keeps its recorded result and timestamps. The report and attempt history use existing tables and require no schema migration.
