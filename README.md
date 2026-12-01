# OpsLedger

PostgreSQL operations ledger for approvals, audit trails, and reliable delivery.

## Run the native foundation

The O00 foundation runs a loopback FastAPI service with liveness and PostgreSQL readiness endpoints. The TypeScript package builds the browser readiness client. Identity, approvals, migrations, and the inventory receiver are later milestones.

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
| `serve` | Starts the API on `127.0.0.1:8101` by default. `GET /health/live` checks HTTP liveness. `GET /health/ready` returns 503 if the application database probe fails. |
| `smoke` | Checks both health routes over real HTTP and exits nonzero if either route is unreachable or unhealthy. |
| `test` | Runs the backend foundation tests without a live database. |
| `verify` | Runs backend tests, the native and authenticated database checks, and the TypeScript tests and build. Writes exit codes and lock hashes under ignored `.cache/verification/`. |

`seed`, `worker`, and `receiver` exit 2 with the milestone each command requires. The stage verification covers the foundation. Browser product journeys are evaluated after integration.

The reference implementation is AI-assisted.

## Project documentation

- [Architecture](docs/architecture.md)
- [Product specification](SPEC.md)
- [Acceptance criteria](ACCEPTANCE.md)
- [Latest test results](docs/test-results.md)
