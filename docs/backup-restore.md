# Back up and verify recovery

PostgreSQL holds the approval workflow, job and delivery history, receiver deduplication receipts, inventory adjustments, and file metadata. Staged imports and retained CSV exports store their bytes in PostgreSQL. A database archive covers these bytes alongside their metadata. Keep the private configuration and the receiver signing key separately so the same signing reference still resolves after recovery.

## Run the synthetic drill in a disposable schema

From the project root, use the existing PostgreSQL 17 server and configured roles.

```powershell
.\.venv\Scripts\python.exe -B -m unittest backend.integration.test_o10.BackupRestoreGate -v
```

The test uses the `pg_dump` and `pg_restore` binaries next to the configured `psql`. It builds an isolated synthetic workspace and completes one request through distinct-owner approval, delivery, inventory update, and CSV export. It creates a temporary custom archive under the ignored `.cache` directory. The migration login dumps the single tenant and notification recipient under forced row-level security. This scoped dump is specific to the fixture. An operator backup must include all tenants.

By default the drill parks only its generated source schema and restores the archive under the original schema name in `opsledger_dev`. It starts fresh API and receiver listeners with the runtime login. It checks the published version, request and approval binding, sender and receiver receipts, inbox notification, export bytes and event sequence. Replaying the original submission and signed delivery returns the saved responses. Stock remains at 23 after the one adjustment from 20. The archive and generated schemas are cleaned up at teardown.

## Verify the fresh-database release gate

Use an operator-provisioned empty disposable database on the same server. Its name must match `opsledger_o10_restore_<label>`, the existing migration login must own it, and the existing runtime login must be able to connect. Use the actual provisioned name in the following command.

```powershell
$env:OPSLEDGER_O10_RESTORE_DATABASE = 'opsledger_o10_restore_drill'
.\.venv\Scripts\python.exe -B -m scripts.project restore-check
```

The command requires an explicit target before running the fixture. The test checks ownership and emptiness through the migration login, restores the archive in one transaction, and verifies the trace through fresh runtime connections. It compares the restored CSV bytes and stored SHA-256 with the source. A successful run reports `O10 synthetic archive verified in fresh database` and exits 0. The drill cleans up its generated schema and retains the database. The operator-provisioned target passed with the existing restricted roles. See the [recorded drill result](o10-release-gates.md).

## Operator backup and restore

1. Arrange a maintenance window, pause new submissions, and stop the API, worker and receiver after active transactions finish. Record any delivery marked unknown and the selected request, immutable version, logical event and receipt IDs. Keep the source available until the restore is verified.
2. Use an existing authorized backup login with full visibility across forced RLS tables and private libpq authentication. Point it at the intended OpsLedger database and run PostgreSQL 17 `pg_dump --no-password --format=custom --file <private-archive>`. Keep default RLS failure behavior so missing backup authority produces an error. Record the archive's SHA-256 privately. Protect the archive as database data, including staged uploads and session digests.
3. Verify the archive hash and restore to an operator-provisioned empty database on the existing server. The target needs the original roles for the restored ACLs. With approved target credentials, run `pg_restore --no-password --exit-on-error --single-transaction --dbname <fresh-database> <private-archive>`. Keep the target isolated while verifying the schema revision, runtime authorization, selected trace, stock balance and downloadable CSV hash.
4. Reconcile unknown deliveries against receiver receipts before restarting dispatch. A logical archive captures both sides of the local implementation at its database snapshot. Effects that happen after the snapshot require reconciliation before resuming older work. Keep the original approved payload, event ID and signing-key version for allowed replays.
