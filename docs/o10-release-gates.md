# O10 security, concurrency and restore

The runtime-role and concurrency gates passed on native PostgreSQL 17.12. The restore drill recovered the same synthetic approval and CSV export in a vacant test schema. The operator-provisioned restore database passed native recovery with both existing restricted roles.

## Results

| Gate | Observation |
| --- | --- |
| Runtime role | The application login had no ownership or RLS bypass on the test schema. Missing and foreign tenant contexts exposed zero selected request rows, while the owning tenant saw one. Guessed request, inventory, job and export IDs returned 404. A foreign event cursor triggered resync without replaying tenant data. The runtime's direct cross-tenant write failed with SQLSTATE `42501`. A same-tenant insert with a foreign version failed with `23503`. |
| Submission | All 20 concurrent requests returned the same 202 response. One request, one validation job, one submitted event and one idempotency receipt persisted. A changed quantity returned 409. The test held the real advisory key before the first write and observed at least two blocked PostgreSQL sessions before releasing it. |
| Receiver | All 20 signed deliveries returned the same 200 response. The event committed one receipt and one adjustment, changing stock from 20 to 23. A changed body returned 409. Two distinct credits moved stock to 25 and 27. Two distinct competing debits produced one 200 and one 422, leaving stock at 7. |
| Restore | Native `pg_dump` and `pg_restore` round-tripped the selected trace and the exact CSV bytes. A fresh API and receiver listener reread the archived workflow version, request and delivery under the runtime role. API and receiver replay returned the original responses and left one effect with stock at 23. A subsequent submission advanced the restored event sequence. The database itself was the existing development database, using the vacant fixture schema. |

## Commands

Run from the repository root with the existing private local configuration. The PostgreSQL and browser fixtures are synthetic.

| Command | Result |
| --- | --- |
| `.\.venv\Scripts\python.exe -B -m scripts.project test` | Exit 0. All 67 tests passed in 151.847 seconds after the frontend build, including 4 O10 tests and the existing O09 Playwright journeys. |
| `.\.venv\Scripts\python.exe -B -m unittest backend.integration.test_o10.BackupRestoreGate -v` | Exit 0 on the isolated schema path. The full gate reran this path with notification and event-sequence comparisons. |
| `.\.venv\Scripts\python.exe -B -m scripts.project doctor` | Exit 0. Native tools and the existing listener verified. |
| `.\.venv\Scripts\python.exe -B -m scripts.project db-check` | Exit 0. Both configured logins authenticated through the read-only psql probes. |
| `.\.venv\Scripts\python.exe -B -m scripts.project migrate-check` | Exit 1 with `MIGRATION_REQUIRED` for the existing development revision. The isolated and restored schemas verified `0006_live_activity`. |

The test run used Windows x64, Python 3.12.10, Node 24.18.0, npm 11.16.0, psql and PostgreSQL 17.12, and Edge 158.0.4370.61. Source base `3f2cc12a6000135dc3787c0f7b8d3f5e3be4a71b`.

After the full suite, nine consecutive focused `unittest` runs exited 0 with eight tests each. Across ten runs, the selected tests covered the runtime-role and twenty-client checks, receiver commit followed by timeout, stale lease before and after dispatch, the approval decision and cancellation races, and dead-letter recovery. The [manifest](../evidence/experiments/20261208T150150Z-o10/manifest.json) records the focused test selectors and exit codes.

## Fresh-database command

`python -m scripts.project restore-check` requires the operator's disposable target before starting the drill. Running it with the target unset exited 1 with `RESTORE_DATABASE_REQUIRED`. The database-free regression test also confirmed that the development database name is rejected. Read-only probes under both configured logins found zero eligible restore databases and confirmed that neither login has `CREATEDB`. The fresh-database verdict therefore remains pending.

The rerun on working tree base `9b86ddd7c184e78b886dae49838d2f3047fbac38` passed all 68 project tests in 147.987 seconds after the frontend build. All four O10 integration cases passed. The archive again restored the complete trace into a vacant schema. It preserved the exact CSV bytes and stored SHA-256, and replay left stock at 23. The [rerun manifest](../evidence/experiments/20261208T151846Z-o10/manifest.json) records the commands, environment, and synthetic trace.

- [Integration tests](../backend/integration/test_o10.py)
- [O10 synthetic trace and environment](../evidence/experiments/20261208T150150Z-o10/manifest.json)
- [SQL constraints, locks and transaction boundaries](architecture.md#release-transaction-evidence)
- [Backup and restore runbook](backup-restore.md)
- [O06 observed timeout, stale lease and cancellation outcomes](../evidence/experiments/20261207T135349Z-o06/manifest.json)
- [O08 replay and private export evidence](../evidence/experiments/20261208T135737Z-o08/manifest.json)
- [O09 workflow browser evidence](../evidence/experiments/20261208T144051Z-o09/manifest.json)

## Dedicated restore database

The focused drill and the full 68-test suite both passed on PostgreSQL 17. Fresh runtime connections verified the immutable approval, receiver and sender receipts, notification, event sequence, CSV bytes and hash. Replay preserved one adjustment and stock at 23. [Synthetic recovery manifest](../evidence/experiments/20261211T090543Z-o10-fresh-database/manifest.json)

The first full rerun exposed an inbox test timing race after reload. The navigation badge and notification list load independently. The test now waits for the same notification to display its persisted Read state before checking the remaining unread control.
