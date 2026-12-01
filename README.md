# OpsLedger

PostgreSQL operations ledger for approvals, audit trails, and reliable delivery.

## Run OpsLedger locally

OpsLedger currently serves health, registration, login, tenant membership and initial inventory routes over loopback. Owners manage the team and create inventory items. Active owners, editors and viewers can list the team and inspect inventory. The TypeScript package builds the readiness client. The approval workflow, worker, receiver and browser product UI are later milestones.

The backend includes database-free workflow transitions, canonical JSON hashing and bounded inventory CSV validation. Only the shared hash is wired into the API today, where membership and inventory mutations use it for idempotency receipts. The CSV validator is ready to run against a caller-supplied SKU snapshot and published workflow limits. Upload, preview persistence and confirmation enter with the import milestone.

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
.\.venv\Scripts\python.exe -m scripts.project serve
```

Run smoke in a second terminal while the API is running.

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
| `test` | Runs unit tests and loopback HTTP and PostgreSQL integration tests. Synthetic fixtures use newly created, disposable schemas inside `opsledger_dev`. The migration login creates and removes those schemas. |
| `verify` | Runs tests, native and authenticated database checks, the development migration check, and the TypeScript tests and build. Writes exit codes and lock hashes under ignored `.cache/verification/`. |

`seed`, `worker`, and `receiver` exit 2 pending the product workflow milestone. Integration tests create their own inventory and accounts. The application never requires a fixture account.

### Run the database-free tests

```powershell
py -3.12 -m unittest discover -s backend/tests -v
```

The suite exercises invalid workflow transitions, fixed SHA-256 vectors, and CSV validation at the 5 MiB and 1,000-record limits. The [synthetic CSV fixture](backend/tests/fixtures/README.md) reconciles to ten valid and three rejected records.

### Identity and tenant requests

Use `GET /api/v1/auth/csrf` before registration or login. Keep the challenge cookie and send the returned token in `X-CSRF-Token`. Send the exact loopback `Origin` on mutations. The default API and Vite origins are `http://127.0.0.1:8101` and `http://127.0.0.1:5101`. Re-fetch CSRF after registration or login rotates the session. The API uses `opsledger_session` as an HttpOnly, SameSite=Lax cookie for local HTTP. Logout revokes the current session.

Create a tenant with `POST /api/v1/tenants`. The authenticated creator becomes its owner. Team and inventory routes are located under `/api/v1/tenants/{tenant_id}`. For membership and inventory mutations, include an `Idempotency-Key` of 8 to 128 visible ASCII characters. Inventory listing accepts `q` for a case-insensitive SKU/name substring and supports `limit` and `cursor`. Removing or demoting the last active owner returns 409. Deactivating a member revokes that member's tenant access on the next request.

The reference implementation is AI-assisted.

## Project documentation

- [Architecture](docs/architecture.md)
- [Product specification](SPEC.md)
- [Acceptance criteria](ACCEPTANCE.md)
- [Latest test results](docs/test-results.md)
