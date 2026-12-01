# OpsLedger — operational approvals and reliable execution

## 1. Product decision

OpsLedger gives a small operations team a reliable way to request, approve and apply inventory adjustments. The team sees who requested a change, the exact data approved, whether the destination received it, why delivery failed and what a safe retry means. It replaces scattered messages and blind retries with an actual work queue. The MVP has one complete business workflow; it is not a general automation platform or a financial ledger.

Retain the previous project's transaction/outbox/idempotency depth, but turn it into a usable product: editable workflow drafts, immutable published versions, authenticated team roles, request submission, approval inbox, destination delivery, inventory effect, recovery controls, audit and exports. A local HTTP receiver represents a cooperating inventory application. It performs real database updates; it is not a fake success response. Both services may share one local PostgreSQL server, but receiver application and sender use separate transactions and HTTP requests. Do not claim this is a production third-party integration or globally exactly-once delivery.

Primary users: an operations editor submitting adjustments, a separate owner approving them, a viewer auditing the queue and an owner diagnosing failures. Register two actual local users for the two-person demonstration. One user cannot approve their own request. A single-owner workspace explains that another owner is needed; it does not silently bypass the rule.

## 2. Complete user journeys

### Set up a team and workflow

An owner registers, creates a tenant, adds an already registered colleague as editor and another as owner, and creates inventory items with initial counts. They configure the loopback receiver destination, whose endpoint and signing-secret reference come from local configuration. A connection check records actual success/failure without applying an adjustment. The owner edits the inventory workflow: allowed absolute quantity limit, required reason length and destination. Publish validates these fields, captures the destination revision, creates an immutable definition and changes the current-version pointer atomically. A conflicting editor receives 409 and a comparison of saved versus local draft. Existing requests retain their original version.

### Submit and follow a request

The editor chooses a published workflow, a SKU, a signed nonzero integer delta and a reason. Before confirmation, the UI displays the current count as a snapshot and explains that final validation occurs at execution. The API validates permissions/schema and commits request, idempotency receipt, initial job and event together. The UI opens the request detail and shows actual progress from SSE. The worker validates the request, records the step outcome and creates an approval task; it releases the job instead of blocking a worker while a person thinks.

### Approve the exact change

A different owner opens the approval inbox, reviews the SKU, delta, reason, submitter, workflow version and payload hash, then approves or rejects with a note. Approval includes the expected revision and exact payload hash. The server locks/checks pending state, active role, separate submitter, workflow version and unchanged payload. A single transaction records the decision, audit event, notification and next delivery job. Two simultaneous decisions cannot both win. Rejecting or cancelling closes outstanding pending approval state. Editing a submitted payload requires a new request; approval never applies to an altered payload.

### Apply an adjustment through a real receiver

The worker sends a signed HTTP request using the stable logical event ID and body hash. The receiver verifies tenant-scoped credentials, signature/time bound and body schema. In one receiver transaction it claims the event ID, checks body hash, locks the SKU, updates inventory by the delta, writes an adjustment and stores the response. Duplicate identical requests return the stored response; a changed body for the same ID returns 409. Insufficient stock is a permanent domain failure. A sender timeout may leave the outcome unknown even though the receiver committed. Retrying the same logical event resolves that ambiguity safely with this cooperative receiver.

### Recover and audit

The owner filters the work queue by failure, age, submitter or workflow. The detail view shows job attempts, lease expiry, transport errors and acknowledged receiver response. A recoverable failure offers retry of the same logical event. Changing the business payload requires a new request and approval. Cancellation stops unsent work; an already delivered adjustment requires a separately approved compensating adjustment. The UI never says cancellation reversed a delivered effect. Export the filtered queue and audit trail, including timestamps and version IDs. The viewer can inspect and export authorized data but cannot mutate requests.

### Import new work

The editor uploads a bounded CSV (`sku,delta,reason,client_row_id`). The worker validates encoding, headers, row lengths, integer ranges and existing SKUs, returns a row-level error file, and stages a preview. The editor explicitly chooses valid rows to submit. Source file hash plus source row identity prevents accidental duplicate submission for this import; independent identical business requests are not automatically deleted. The API locks the import and stores one immutable confirmation hash/result plus a unique source-row-to-request mapping. A second editor confirming the same import and row selection receives the existing result; a conflicting selection returns 409. The first confirmation finalizes the selected set for the MVP. Core actor-scoped idempotency keys alone would not protect this cross-user race. No invalid row is silently coerced. This is user-generated operational data, not a fixed demo dataset.

## 3. Functional scope

MVP includes identity/roles, inventory item creation and list, one workflow contract with draft/publish/history, single-request form, work queue, request timeline, two-person approvals, durable jobs, loopback HTTP delivery, atomic cooperative receiver, safe retries/cancellation, SSE with polling fallback, in-app notifications, CSV import/review and export, operational metrics and owner settings. Search is bounded over SKU/reason/request ID and uses a whitelist of sort/filter parameters. List limits are 25 default and 100 maximum with stable cursors.

Advanced scope adds import partial-resume recovery, operator-defined saved views, request SLA analysis, approval delegation with an audit trail, permitted additional workflow types, version comparisons, destination secret rotation and a local backup/restore UI. A generic visual DAG editor, billing, payments, external email, arbitrary scripts, OAuth and microservices are excluded until evidence justifies them. No LLM is required; the portfolio's AI depth belongs in the other products.

## 4. Architecture and data

React/TypeScript uses feature modules for work queue, approvals, workflows, inventory and administration. TanStack Query owns server state, URL parameters own filter state, React Hook Form plus Zod owns bounded input validation. The backend remains authoritative. Use route loaders/lazy loading and reuse accessible table/dialog components; do not place all state in a giant global store.

FastAPI routers call typed application services; services manage transaction boundaries and permission checks; repository functions perform parameterized SQLAlchemy queries against PostgreSQL 17. Alembic owns migrations. A separate process runs the bounded PostgreSQL worker. A tiny cooperating receiver process listens on loopback port 8111 and uses separate connections/transactions. It shares domain code only where business rules actually match. Serve the built frontend from the API in the local release. Development uses Vite proxying.

`schema.sql` describes thirteen domain tables plus shared core. Published versions are immutable; mutable workflow drafts use optimistic revision checks. Requests retain version, input hash and logical event ID. Approval decisions reference the request/version/step and payload hash. Published workflow versions freeze the endpoint, destination revision, secret reference and signing-key version; deliveries copy that frozen endpoint. A later destination edit cannot retarget a request. Key rotation must preserve referenced key versions until pending work is resolved, or explicitly block the affected requests for operator recovery. Restrict update grants or add database triggers to enforce immutable version/input/receipt fields. Keep archived workflow rows while requests reference them. Do not cascade-delete audit history accidentally.

Transaction A creates request + idempotency response + job + event. Transaction B moves validated work into approval wait. Transaction C records one approval decision + delivery job. Transaction D claims a worker lease briefly. Transaction E is the receiver's effect + deduplication receipt. Transaction F finalizes delivery only if its lease token remains current. There is deliberately no transaction spanning HTTP. An outbox record is appropriate when one business change must create durable delivery work; avoid creating both an outbox and another indistinguishable queue with no ownership rule. Define the dispatcher boundary in an ADR.

## 5. API behavior

`API.yaml` covers workflows/drafts/publishing, inventory, requests, approvals, deliveries, imports, jobs/events and exports; `shared/COMMON_API.yaml` covers identity and shared surfaces. Mutations require session + CSRF + server authorization, and submissions/publish/decisions/retry/import confirmation require an idempotency key. Revision mismatch, invalid transitions and payload mismatch return 409 with a safe current-state hint. Forbidden cross-tenant IDs return 404 where revealing existence is unnecessary. No API operation accepts arbitrary SQL, shell commands or a raw destination URL from a request submitter.

Receiver authentication is separate from browser sessions: HMAC-SHA256 over canonical version, timestamp, event ID and body bytes with constant-time comparison. Resolve the key from a local secret reference, never logs or model arguments. Use a bounded timestamp tolerance and rotate keys with an explicit overlap policy. The same event may legitimately be retried with a fresh transport timestamp and identical body. A locally seeded test secret is visibly local-only. If external destinations are added, require HTTPS, exact owner allowlists, redirect blocking and SSRF controls; do not assume localhost-only controls prove public-network security.

## 6. Nonfunctional and operational requirements

Correctness: zero duplicate inventory effects for an identical event, no self-approval, no cross-tenant reads/writes, no stale-worker finalization, no lost durable accepted request after a process restart. These are test invariants, not probabilistic accuracy targets. Delivery is at least once; receiver idempotency gives one committed effect for this particular receiver and event scope.

Performance targets, to be measured on recorded local hardware: ordinary list/detail reads p95 under 500 ms at 20 local concurrent clients and 10,000 requests; POST acknowledgment p95 under 500 ms excluding worker execution; a 1,000-row bounded CSV validation under 30 seconds; progress visible within 3 seconds during healthy local execution. These are initial budgets, not achieved metrics. Include warmup, sample count, p50/p95, error rate and SQL EXPLAIN evidence. If hardware cannot meet them, record results and adjust scope transparently rather than fabricate success.

Index `(tenant_id,status,created_at,id)` for queues; compare EXPLAIN ANALYZE before/after on a safe seeded database. Do not benchmark against an empty table or mix receiver failure injection with latency measurements. Limit upload 5 MiB/1,000 rows in the MVP, body 64 KiB, reason 1,000 characters, HTTP timeout 5 seconds, maximum 5 delivery attempts with bounded jitter. Bound settings server-side. Persist notification read state; no external notification service is necessary.

Logs contain trace/request/job/attempt IDs and safe error codes, not reason text or secrets. Operator metrics include queue age, pending approvals, success/failure rate, retry distribution, delivery latency and dead-letter count, all computed from actual events with clear windows. Display empty denominators as unavailable. A job's enqueue-to-approval wait is not worker execution latency. Provide readiness, graceful shutdown, recovery, DB backup and restore runbooks.

## 7. Data and ethical demonstration

Use a small deterministic synthetic inventory fixture (clearly labeled) for repeatable tests, plus arbitrary new user submissions/imports. No public dataset is necessary for a transactional product. Create a local fault receiver mode with explicit flags for timeout-after-commit, 500, malformed response and unavailable destination. Those modes exist only in the test/demo profile and are visible in recordings. Do not use a fault simulation as evidence of real traffic or customers.

## 8. Verification and learning

See ACCEPTANCE.md and ML_EVALUATION.md for invariant, concurrency and performance protocols. This product's mathematics is state-machine reasoning, transaction boundaries, set uniqueness, collision-resistant hashes, retry timing and queueing interpretation. It is intentionally not a supervised-learning project. The interview story should explain why a network timeout cannot tell the sender whether a receiver committed, then demonstrate the actual recovery path. Independent learning exercises are separate from the reference application and never block Codex from implementing the next valid task.
