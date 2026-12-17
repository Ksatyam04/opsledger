# OpsLedger

PostgreSQL operations ledger for approvals, audit trails, and reliable delivery.

## Live demo

[Open the interactive demo](https://ksatyam04.github.io/opsledger/) · [Read the demo source](docs/demo-app.mjs)

Submit a synthetic inventory adjustment as the editor, switch to the owner to approve it, and recover the stored receipt after a simulated lost acknowledgment. Reload to inspect the browser-local balance and audit trail. The browser demo models roles and delivery recovery. The setup below runs the maintained API, PostgreSQL worker, and receiver.

## Run OpsLedger locally

OpsLedger runs an inventory approval workflow over loopback. An editor submits a signed quantity change under a published workflow version. A different owner reviews the exact change and decides. A PostgreSQL worker sends approved requests to the local receiver, which commits the stock adjustment and a receipt in one transaction. Request detail refreshes from persisted state as progress arrives and shows the acknowledged stock count after reload.

The current slice includes workspace setup, workflow publication and history, individual and CSV submission, queue search and pagination, approval, delivery, inventory, recovery, live request updates, a notification inbox, filtered CSV exports, and operational reports.

Use 64-bit Python 3.12, Node 24 LTS with npm, Git, and the PostgreSQL 17 client tools on PATH. Use the existing PostgreSQL service at `127.0.0.1:5433` with the existing `opsledger_dev` database and its separate application and migration roles.

Run the setup commands from the repository root in PowerShell.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes -r backend/requirements.txt
npm.cmd --prefix frontend ci --ignore-scripts --no-audit --no-fund --cache .cache/npm
```

If `.env.local` is absent, copy `.env.example` to it. Set `DATABASE_URL` and `MIGRATION_DATABASE_URL` to the existing dedicated roles on `127.0.0.1:5433/opsledger_dev`. Supply the existing passwords privately in those URLs or through libpq's password file. Percent-encode reserved URL characters in credentials. The file accepts UTF-8 `KEY=VALUE` lines, matching outer quotes, and whole-line comments. Process values override file values. Keep `.env.local` ignored and leave the API bound to `127.0.0.1`.

```powershell
.\.venv\Scripts\python.exe -m scripts.project doctor
.\.venv\Scripts\python.exe -m scripts.project db-check
.\.venv\Scripts\python.exe -m scripts.project migrate
npm.cmd --prefix frontend run build
.\.venv\Scripts\python.exe -m scripts.project serve
```

Apply the current migrations through `0007_request_event_lookup` for the indexed request timeline, live updates and authorized exports. The test command verifies fresh installation and upgrade from `0005_queue_history` in disposable schemas.

Set `OPSLEDGER_RECEIVER_KEY` privately to the same strong random value of at least 32 UTF-8 bytes in the worker and receiver process environments. Start each command in a separate terminal. The receiver listens on `127.0.0.1:8111` and authenticates the worker with HMAC. Keep the key stable while work using that version is pending. For overlapping key versions, see [receiver key rotation](docs/receiver-key-rotation.md). For overlapping key versions, see [receiver key rotation](docs/receiver-key-rotation.md).

```powershell
.\.venv\Scripts\python.exe -m scripts.project receiver
```

```powershell
.\.venv\Scripts\python.exe -m scripts.project worker
```

Open `http://127.0.0.1:8101/` at the default API port. Register two local accounts in separate browser profiles. As the workspace owner, add the editor by their registered email in Settings, create an inventory item, add the local receiver under Workflows, then create and publish a draft. As the editor, reload the workspace directory, open the workspace and submit an adjustment. As the owner, review it in Approvals and decide. After receiver acknowledgment, reload the request detail or inventory list to see the persisted result.

For synthetic setup, `python -m scripts.project seed` prompts for two already registered users and the owner's password. It creates a fresh, labeled workspace with an editor, a SKU and a published workflow. Submission and the approval decision remain browser actions.

### Import adjustments from CSV

From Requests, choose **Import CSV**, select a published workflow, and upload a UTF-8 file with the header `sku,delta,reason,client_row_id`. The worker validates up to 5 MiB and 1,000 data records against that workflow version and the workspace inventory. Review the exact source, valid and rejected counts. Download row errors for rejected record numbers and error codes.

Select the valid rows you want and choose **Confirm selected rows**. Each selected row creates a normal request for a distinct owner's approval. The first confirmation finalizes the selection, so skipped rows stay skipped on this import. The same selection returns the existing request links for any authorized editor. A different selection returns HTTP 409. Import history reopens the saved rows and request links after reload. Viewers can review and download errors in their workspace.

The original upload bytes are staged in PostgreSQL until validation succeeds or fails. The preview keeps validated adjustment values and safe error codes. Reuploading the same bytes against the same workflow version in the same workspace reopens the existing import. Use a corrected file to address validation errors. This rule leaves separate manually submitted adjustments independent.

### Recover or cancel an adjustment

**Outcome unknown** means the worker has no receiver acknowledgment. Inventory may already have changed. **Delivery attempts** shows recorded start and finish times, the lease deadline for open work, HTTP status when available, and safe error codes. The worker retries transient delivery failures with bounded backoff. Once automatic processing stops, an owner can open **Retry the same adjustment** and confirm the retry when the request is eligible. The worker reuses the approved payload and logical event ID. If the receiver already committed, it returns the stored receipt and the original inventory count from that adjustment.

Owners and editors can select **Cancel request** while work is still unsent. This closes any pending approval and stops the active job. Cancellation becomes unavailable when the worker records its first dispatch attempt. A committed adjustment requires a separate compensating request and approval.

### Follow updates and export filtered records

The header shows the connection state and your workspace unread count. If the event stream drops, the request queue, request detail, approvals, audit view, and inbox poll every five seconds until it reconnects. On reconnect, the API replays missed changes within the last 1,000 workspace events or directs the browser to refetch current records. Open **Notifications** to find approval decisions on your requests and mark them as read. Your read state persists after reload.

Apply filters in **Requests** or a UTC time range in **Activity**, then choose the corresponding export action. Owners, editors, and viewers can export their authorized workspace rows. The worker reads all matching pages from one query snapshot when it processes the job. Once **Download CSV** appears, the requesting member can download the same snapshot for 24 hours while their membership remains active. If the export exceeds 10,000 rows or 8 MiB, narrow the filters and repeat. CSVs include timestamps and workflow version IDs where applicable. Formula-sensitive text cells are prefixed with an apostrophe, and signed quantities remain numeric.

### Read operational reports

Open **Reports** as an active workspace member. Choose the last 24 hours, 7 days, or 30 days. The selected window stays in the page URL. **Current backlog** shows queued requests, oldest queued age since submission, pending approvals, and stored dead-lettered jobs across all ages. **Activity in selected window** shows requests submitted, attempts finalized, and retry attempts started within the displayed timestamps. **Refresh report** takes a fresh database snapshot.

Acknowledgment and failure rates use finalized attempts as their denominator and show unknown outcomes separately. An attempt that starts before the selected window can still contribute an outcome if it finishes within the window. A successful retry may acknowledge an adjustment already committed by the receiver. The p95 measures elapsed time for acknowledged dispatch attempts. Empty rates and latency display **Unavailable**. See the [metric definitions](docs/architecture.md#operational-reports) for the source and grain of each metric.

Run smoke in another terminal while the API is running.

```powershell
.\.venv\Scripts\python.exe -m scripts.project smoke
```

| Command | What it checks |
| --- | --- |
| `doctor` | Python, Node, npm, psql, ignored configuration, separate role URLs, and the PostgreSQL listener. |
| `db-check` | Read-only queries under both configured roles. Checks the server version and endpoint and rejects superuser and BYPASSRLS logins. |
| `migrate` | Upgrades `opsledger_dev` using the migration login and verifies the revision and runtime role. On a fresh schema, applies shared DDL before domain DDL. Adopts an existing deployment baseline when its ledger hashes match. |
| `migrate-check` | Read-only check of the applied Alembic head. Connects as the runtime login to verify schema grants, active tenant policies, and that inventory is invisible without a tenant context. |
| `serve` | Starts the API on `127.0.0.1:8101` by default. `GET /health/live` checks HTTP liveness. `GET /health/ready` returns 503 if the application database probe fails. |
| `smoke` | Checks both health routes over real HTTP and exits nonzero if either route is unreachable or unhealthy. |
| `test` | Builds the current frontend, then runs backend unit tests, loopback PostgreSQL and HTTP integration tests, and Playwright journeys against the real API. O10 covers runtime-role isolation, twenty-client submission and receiver races, and a native PostgreSQL archive drill. Source fixtures use disposable schemas inside `opsledger_dev`. |
| `restore-check` | Runs the O10 archive drill with a required fresh database on the existing PostgreSQL service. Set `OPSLEDGER_O10_RESTORE_DATABASE` to an operator-provisioned empty target. The command fails when the target is missing or outside the permitted naming scope. See the [restore runbook](docs/backup-restore.md). |
| `verify` | Runs the frontend tests, the full `test` gate, native and authenticated database checks, and the read-only development migration check. Writes exit codes and lock hashes under ignored `.cache/verification/`. |

### Run the database-free tests

```powershell
py -3.12 -m unittest discover -s backend/tests -v
```

The suite exercises invalid workflow transitions, fixed SHA-256 vectors, and CSV validation at the 5 MiB and 1,000-record limits. The [synthetic CSV fixture](backend/tests/fixtures/README.md) reconciles to ten valid and three rejected records.

### Verify the frontend components

```powershell
npm.cmd --prefix frontend test
npm.cmd --prefix frontend run build
```

The frontend test command builds the application, checks the release assets, then runs component interactions in Chromium through Vitest and Playwright. These component checks require no API or database. Both suites use installed Microsoft Edge on Windows or Google Chrome on other platforms. Set `OPSLEDGER_BROWSER_EXECUTABLE` to point to an existing Chromium-compatible executable when needed. Component fixtures live under `frontend/browser/`.

The Requests queue searches SKU, reason and request ID by case-insensitive substring. Combine search with status, workflow version, submitter and inclusive UTC date filters. Results open newest first with Previous and Next controls. Opening a request preserves the filters and page in its return link. A stale page link offers a return to the first page with the filters kept.

Open a workflow to review its published versions, limits and destination revision. Owners can edit the draft and rename or disable a destination for future publications. A draft that points to a disabled destination requires an explicit replacement before saving. Each published version keeps its destination routing and signing-key reference. Existing requests retain the payload and published version they were submitted with. Versions published before migration `0005_queue_history` retain their original rules and routing, with generic display labels where historical names were never recorded.

### Identity and tenant requests

Use `GET /api/v1/auth/csrf` before registration or login. Keep the challenge cookie and send the returned token in `X-CSRF-Token`. Send the exact loopback `Origin` on mutations. The default API and Vite origins are `http://127.0.0.1:8101` and `http://127.0.0.1:5101`. Re-fetch CSRF after registration or login rotates the session. The API uses `opsledger_session` as an HttpOnly, SameSite=Lax cookie for local HTTP. Logout revokes the current session.

Create a tenant with `POST /api/v1/tenants`. The authenticated creator becomes its owner. Team and inventory routes are located under `/api/v1/tenants/{tenant_id}`. For membership and inventory mutations, include an `Idempotency-Key` of 8 to 128 visible ASCII characters. Inventory listing accepts `q` for a case-insensitive SKU/name substring and supports `limit` and `cursor`. Removing or demoting the last active owner returns 409. Deactivating a member revokes that member's tenant access on the next request.

For `GET /api/v1/tenants/{tenant_id}/requests`, send up to 100 search characters in `q` and use `limit` for 1 to 100 rows (default 25). Send a returned `previous_cursor` or `next_cursor` as `cursor` with the same filters and limit. Owner destination changes use `PATCH /api/v1/tenants/{tenant_id}/destinations/{destination_id}` with the current revision, CSRF token and idempotency key. The endpoint and signing configuration use the fixed loopback receiver contract.

For custom clients, `GET /events` accepts `Last-Event-ID` or an `after` resume cursor within the tenant route. Treat `change` and `resync_required` as signals to refetch. `GET /notifications` and `GET /audit-events` are cursor-paged. Send CSRF and an idempotency key for `POST /notifications/{notification_id}/read` and `POST /exports`. Poll `GET /jobs/{job_id}` and download a completed export from `GET /exports/{export_id}/download` using the receipt's `resource_id`.

The reference implementation is AI-assisted.

## Project documentation

- [Architecture](docs/architecture.md)
- [Backup and restore drill](docs/backup-restore.md)
- [Product specification](SPEC.md)
- [Acceptance criteria](ACCEPTANCE.md)
- [O10 security, concurrency and recovery evidence](docs/o10-release-gates.md)
- [Latest test results](docs/test-results.md)
