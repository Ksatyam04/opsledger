"""O10 release gates over PostgreSQL and loopback HTTP with synthetic data."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

from sqlalchemy.exc import DBAPIError

from backend.app.access import transaction_lock
from backend.app.db import Database, make_engine, run
from backend.app.main import app
from backend.app.migrations import check_role_boundary, check_runtime_access
from backend.app.native import DB_NAME, DB_PORT, HOST, ROOT, local_settings, native_tool
from backend.app.receiver import app as receiver_app
from backend.app.workflow_values import bind_tenant, receiver_body
from backend.integration.test_o04 import http_server
from backend.integration.test_o07 import PublicationFixture
from backend.integration.test_o08 import frame, response_for
from scripts.project import configured_logins, restore_database


class ReleaseFixture(PublicationFixture):
    def request_input(self, version, *, delta=3):
        return {
            "workflow_version_id": version["id"],
            "payload": {"sku": self.item["sku"], "delta": delta, "reason": "Synthetic O10 recount"},
        }

    def approve_request(self, request_id):
        self.assertTrue(self.make_worker().tick())
        approval = self.expect(self.owner.call(
            "GET", self.path + "/approvals?" + urlencode({"request_id": request_id})
        ), 200)["items"][0]
        return self.mutate(self.owner, self.path + f"/approvals/{approval['id']}/decision", {
            "decision": "approve", "expected_revision": approval["revision"],
            "payload_sha256": approval["payload_sha256"], "workflow_version_id": approval["workflow_version_id"],
        }, 200)

    def read_export(self, browser, export_id):
        with response_for(browser, self.path + f"/exports/{export_id}/download") as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(response.headers["Content-Type"].startswith("text/csv"))
            return response.read()

    @contextmanager
    def tenant_sql(self, *, inspect_effects=False):
        db = self.migration_db if inspect_effects else self.db
        with db.transaction() as connection:
            if inspect_effects:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            bind_tenant(connection, self.tenant)
            yield connection


class SecurityAndConcurrencyGate(ReleaseFixture, unittest.TestCase):
    schema_prefix = "opsledger_o10_gate_"

    def parallel(self, values, send, *, guarded_scope=None):
        barrier = Barrier(len(values) + 1, timeout=10)

        def contender(value):
            barrier.wait()
            return send(value)

        with ThreadPoolExecutor(max_workers=len(values)) as pool:
            if guarded_scope:
                # Hold the real lock before any first write, then observe blocked
                # database sessions on that exact key before allowing the race.
                with self.db.transaction() as leader:
                    transaction_lock(leader, guarded_scope)
                    futures = [pool.submit(contender, value) for value in values]
                    barrier.wait()
                    deadline = monotonic() + 3
                    while True:
                        waiting = run(leader, """
                            SELECT count(*) FROM pg_locks waiter JOIN pg_locks held
                              USING (locktype, database, classid, objid, objsubid)
                            WHERE held.pid = pg_backend_pid() AND held.locktype = 'advisory'
                              AND held.granted AND NOT waiter.granted
                        """).scalar_one()
                        if waiting >= 2:
                            break
                        self.assertLess(monotonic(), deadline, "Expected contenders on the initial-write lock")
                        sleep(0.02)
            else:
                futures = [pool.submit(contender, value) for value in values]
                barrier.wait()
            return [future.result(timeout=12) for future in futures]

    def test_twenty_cold_submissions_commit_one_request_job_event_and_receipt(self):
        body = self.request_input(self.publish())
        key = uuid4().hex
        clients = [self.editor.copy() for _ in range(20)]
        path = self.path + "/requests"
        results = self.parallel(
            clients, lambda client: client.call("POST", path, body, key=key),
            guarded_scope=f"opsledger:idempotency:{self.tenant}:{self.editor_id}:request.submit:{key}",
        )
        receipt = self.expect(results[0], 202)
        self.assertEqual(results, [(202, receipt)] * 20)
        changed = {**body, "payload": {**body["payload"], "delta": 4}}
        self.expect(self.editor.call("POST", path, changed, key=key), 409, "IDEMPOTENCY_CONFLICT")
        with self.tenant_sql() as connection:
            self.assertEqual(run(connection, """
                SELECT id FROM ops_requests WHERE tenant_id = :tenant
            """, tenant=self.tenant).scalars().all(), [UUID(receipt["resource_id"])])
            self.assertEqual(run(connection, """
                SELECT id, payload->>'request_id' FROM job_runs
                WHERE tenant_id = :tenant AND kind = 'ops.validate'
            """, tenant=self.tenant).all(), [(UUID(receipt["job_id"]), receipt["resource_id"])])
            self.assertEqual(run(connection, """
                SELECT payload->>'request_id' FROM tenant_events
                WHERE tenant_id = :tenant AND topic = 'request.submitted'
            """, tenant=self.tenant).scalars().all(), [receipt["resource_id"]])
            self.assertEqual(run(connection, """
                SELECT response_status, response_body FROM idempotency_records
                WHERE tenant_id = :tenant AND operation = 'request.submit'
            """, tenant=self.tenant).all(), [(202, receipt)])

    def test_twenty_cold_receiver_deliveries_commit_one_effect_and_distinct_events_serialize(self):
        version = self.publish()
        request = self.mutate(self.editor, self.path + "/requests", self.request_input(version), 202)
        self.approve_request(request["resource_id"])
        detail = self.expect(self.editor.call("GET", self.path + "/requests/" + request["resource_id"]), 200)
        body = receiver_body(detail)
        event = body["logical_event_id"]
        results = self.parallel(
            range(20), lambda _: self.receiver_call(self.tenant, body),
            guarded_scope=f"opsledger:receiver:{self.tenant}:{event}",
        )
        receipt = self.expect(results[0], 200)
        self.assertEqual(results, [(200, receipt)] * 20)
        changed = {**body, "payload": {**body["payload"], "delta": 4}}
        self.expect(self.receiver_call(self.tenant, changed), 409, "EVENT_BODY_CONFLICT")
        self.assertTrue(self.make_worker().tick())
        self.assertEqual(self.assert_committed(self.tenant, UUID(request["resource_id"]), 23, 3)["response"], receipt)

        # These signed synthetic events exercise the receiver contract separately
        # from the sender. Each event updates the same SKU under a distinct key.
        def distinct(delta):
            return {**body, "logical_event_id": str(uuid4()), "payload": {**body["payload"], "delta": delta}}

        def send(entry):
            return self.receiver_call(self.tenant, entry)

        credits = self.parallel([distinct(2), distinct(2)], send)
        self.assertCountEqual([self.expect(result, 200)["units_after"] for result in credits], [25, 27])
        debits = self.parallel([distinct(-20), distinct(-20)], send)
        self.assertEqual(Counter(status for status, _ in debits), {200: 1, 422: 1})
        for status, result in debits:
            if status == 422:
                self.assertEqual(result["code"], "INSUFFICIENT_STOCK")
            else:
                self.assertEqual(result["units_after"], 7)
        with self.tenant_sql(inspect_effects=True) as connection:
            self.assertEqual(run(connection, """
                SELECT units,
                    (SELECT count(*) FROM ops_receiver_receipts WHERE tenant_id = :tenant),
                    (SELECT count(*) FROM ops_inventory_adjustments WHERE tenant_id = :tenant)
                FROM ops_inventory_items WHERE tenant_id = :tenant AND id = :item
            """, tenant=self.tenant, item=UUID(self.item["id"])).one(), (7, 4, 4))

    def test_runtime_role_isolates_api_and_sql_even_for_known_foreign_ids(self):
        role = configured_logins(local_settings())["DATABASE_URL"].role
        with self.migration_db.transaction() as connection:
            check_role_boundary(connection, self.db.schema, role)
        check_runtime_access(self.db, role)
        version = self.publish()
        body = self.request_input(version)
        submitted = self.mutate(self.editor, self.path + "/requests", body, 202)
        request_id, job_id = submitted["resource_id"], submitted["job_id"]
        export = self.mutate(self.viewer, self.path + "/exports", {"kind": "requests"}, 202)
        self.assertTrue(self.make_worker().tick())
        self.assertTrue(self.make_worker().tick())

        other, other_actor, _ = self.register("o10-unrelated-owner")
        other_tenant, other_path = self.workspace(other)
        self.setup_workflow(other, other_path)
        self.expect(other.call("GET", self.path + "/requests"), 404, "TENANT_NOT_FOUND")
        self.expect(other.call("GET", self.path + "/events"), 404, "TENANT_NOT_FOUND")
        for suffix in (
            f"/requests/{request_id}", f"/inventory/{self.item['id']}", f"/jobs/{job_id}",
            f"/exports/{export['resource_id']}/download",
        ):
            self.expect(other.call("GET", other_path + suffix), 404)
        self.expect(other.call("POST", other_path + "/requests", body, key=uuid4().hex), 404, "VERSION_NOT_FOUND")
        self.expect(self.viewer.call("POST", self.path + "/requests", body, key=uuid4().hex), 403, "ROLE_FORBIDDEN")
        self.expect(self.editor.call("POST", self.path + "/requests", body, csrf=False, key=uuid4().hex), 403, "CSRF_INVALID")
        self.expect(self.owner.call("GET", self.path + f"/exports/{export['resource_id']}/download"), 404, "EXPORT_NOT_FOUND")
        self.assertIn(request_id.encode("ascii"), self.read_export(self.viewer, export["resource_id"]))
        own_items = self.expect(self.viewer.call("GET", self.path + "/requests?q=O10%20recount"), 200)["items"]
        self.assertEqual([item["id"] for item in own_items], [request_id])
        self.assertEqual(self.expect(other.call("GET", other_path + "/requests?q=O10%20recount"), 200)["items"], [])
        with response_for(self.viewer, self.path + "/events") as response:
            self.assertEqual(response.status, 200)
            kind, cursor, _ = frame(response)
            self.assertEqual(kind, "ready")
        with response_for(other, other_path + "/events", cursor) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(frame(response)[0], "resync_required")

        for tenant in (None, other_tenant, self.tenant):
            with self.subTest(tenant_context=tenant == self.tenant), self.db.transaction() as connection:
                if tenant:
                    bind_tenant(connection, tenant)
                self.assertEqual(run(connection, """
                    SELECT count(*) FROM ops_requests WHERE id = :request
                """, request=UUID(request_id)).scalar_one(), int(tenant == self.tenant))
        # The foreign tenant is visible to this runtime transaction. A request
        # using its tenant ID must still reference a version owned by that tenant.
        with self.assertRaises(DBAPIError) as foreign_key, self.db.transaction() as connection:
            bind_tenant(connection, other_tenant)
            run(connection, """
                INSERT INTO ops_requests (tenant_id, workflow_version_id, payload, payload_sha256, submitted_by)
                VALUES (:tenant, :version, '{}'::jsonb, :digest, :actor)
            """, tenant=other_tenant, version=UUID(version["id"]), digest="0" * 64, actor=UUID(other_actor))
        self.assertEqual(foreign_key.exception.orig.sqlstate, "23503")
        with self.assertRaises(DBAPIError) as policy, self.db.transaction() as connection:
            bind_tenant(connection, other_tenant)
            run(connection, """
                INSERT INTO ops_inventory_items (tenant_id, sku, name) VALUES (:tenant, 'DENIED', 'Synthetic denial')
            """, tenant=self.tenant)
        self.assertEqual(policy.exception.orig.sqlstate, "42501")


class BackupRestoreGate(ReleaseFixture, unittest.TestCase):
    schema_prefix = "opsledger_o10_backup_"

    def postgres_tool(self, tool, login, database, args, *, options=""):
        psql = Path(native_tool("psql"))
        executable = psql.with_name(tool + psql.suffix)
        env = {name: value for name, value in os.environ.items() if not name.upper().startswith("PG")}
        if "PGPASSFILE" in os.environ:
            env["PGPASSFILE"] = os.environ["PGPASSFILE"]
        if login.password is not None:
            env["PGPASSWORD"] = login.password
        env.update(PGHOST=HOST, PGPORT=str(DB_PORT), PGDATABASE=database, PGUSER=login.role,
                   PGCONNECT_TIMEOUT="3", PGOPTIONS=options, LANG="C", LC_ALL="C")
        result = subprocess.run(
            [str(executable), "--no-password", *args], cwd=ROOT, env=env,
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
        )
        # PostgreSQL diagnostics can contain row values or archive paths.
        self.assertEqual(result.returncode, 0, f"{tool} failed (exit {result.returncode})")

    @contextmanager
    def restore_target(self, login):
        database = restore_database()
        source_engine = self.migration_db.engine
        schema = self.db.schema
        quote = source_engine.dialect.identifier_preparer.quote_identifier
        target = quote(schema)
        if database is not None:
            engine = make_engine(login, database=database)
            try:
                with engine.connect() as connection:
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    ready = run(connection, """
                        SELECT pg_get_userbyid(datdba) = current_user AND NOT EXISTS (
                            SELECT FROM pg_namespace n
                            WHERE nspname NOT IN ('pg_catalog', 'pg_toast', 'information_schema', 'public')
                            UNION ALL
                            SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                            WHERE n.nspname = 'public'
                        )
                        FROM pg_database WHERE datname = current_database()
                    """).scalar_one()
                self.assertTrue(ready, "Provide a fresh disposable database owned by the migration login")
                try:
                    yield database, engine
                finally:
                    with engine.begin() as connection:
                        connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {target} CASCADE")
            finally:
                engine.dispose()
        else:
            # The native archive retains schema names. Park just this fixture
            # so a restore can populate the now-vacant namespace atomically.
            parked = quote(schema + "_source")
            with source_engine.begin() as connection:
                connection.exec_driver_sql(f"ALTER SCHEMA {target} RENAME TO {parked}")
            try:
                yield DB_NAME, source_engine
            finally:
                with source_engine.begin() as connection:
                    connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {target} CASCADE")
                    connection.exec_driver_sql(f"ALTER SCHEMA {parked} RENAME TO {target}")

    def test_native_archive_restores_request_version_receipts_and_export(self):
        version = self.publish()
        body = self.request_input(version)
        key = uuid4().hex
        submitted = self.mutate(self.editor, self.path + "/requests", body, 202, key=key)
        request_id = submitted["resource_id"]
        url = self.path + "/requests/" + request_id
        approval = self.approve_request(request_id)
        self.assertTrue(self.make_worker().tick())
        detail = self.expect(self.editor.call("GET", url), 200)
        delivery = self.expect(self.editor.call("GET", url + "/delivery"), 200)
        summary = self.assert_committed(self.tenant, UUID(request_id), 23, 3)
        self.assertEqual((detail["workflow_version_id"], approval["payload_sha256"], delivery["receipt"]),
                         (version["id"], detail["payload_sha256"], summary["response"]))
        export = self.mutate(self.viewer, self.path + "/exports", {"kind": "requests"}, 202)
        self.assertTrue(self.make_worker().tick())
        export_id = export["resource_id"]
        csv = self.read_export(self.viewer, export_id)
        inbox = self.expect(self.editor.call("GET", self.path + "/notifications"), 200)
        self.assertEqual(len(inbox["items"]), 1)
        self.assertIn(request_id.encode("ascii"), csv)
        with self.tenant_sql() as connection:
            digest = run(connection, "SELECT sha256 FROM stored_files WHERE id = :id", id=UUID(export_id)).scalar_one()
            self.assertEqual(sha256(csv).hexdigest(), digest)
            last_event = run(connection, "SELECT max(id) FROM tenant_events").scalar_one()

        logins = configured_logins(local_settings())
        migration_login = logins["MIGRATION_DATABASE_URL"]
        runtime_login = logins["DATABASE_URL"]
        scratch = ROOT / ".cache"
        scratch.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="o10-archive-", dir=scratch) as directory:
            archive = Path(directory) / "synthetic.dump"
            # This schema contains one synthetic tenant and one approval
            # notification recipient. Forced RLS still applies to pg_dump.
            self.postgres_tool("pg_dump", migration_login, DB_NAME,
                               ["--format=custom", "--enable-row-security", "--inserts",
                                "--schema", self.db.schema, "--file", str(archive)],
                               options=f"-c app.tenant_id={self.tenant} -c app.user_id={self.editor_id}")
            self.assertGreater(archive.stat().st_size, 0)
            with self.restore_target(migration_login) as (target, restore_engine):
                self.postgres_tool("pg_restore", migration_login, target,
                                   ["--single-transaction", "--exit-on-error", "--dbname", target, str(archive)])
                restored_runtime = make_engine(runtime_login, database=target)
                self.addCleanup(restored_runtime.dispose)
                restored_db = Database(restored_runtime, self.db.schema)
                restored_owner = Database(restore_engine, self.db.schema)
                with restored_owner.transaction() as connection:
                    check_role_boundary(connection, self.db.schema, runtime_login.role)
                    self.assertEqual(run(connection, """
                        SELECT version_num FROM opsledger_alembic_version
                    """).scalar_one(), "0007_request_event_lookup")
                check_runtime_access(restored_db, runtime_login.role)
                with (
                    http_server(app, restored_db) as api_port,
                    http_server(receiver_app, restored_db) as receiver_port,
                    patch.dict(os.environ, {"API_PORT": str(api_port)}),
                    patch.multiple(self, db=restored_db, migration_db=restored_owner, receiver_port=receiver_port),
                ):
                    editor, viewer = self.editor.copy(), self.viewer.copy()
                    editor.port = viewer.port = api_port
                    self.assertEqual(self.expect(editor.call("GET", url), 200), detail)
                    self.assertEqual(self.expect(editor.call("GET", url + "/delivery"), 200), delivery)
                    versions = self.path + f"/workflows/{self.workflow['id']}/versions"
                    self.assertEqual(self.expect(viewer.call("GET", versions), 200)["items"], [version])
                    self.assertEqual(self.expect(editor.call("GET", self.path + "/notifications"), 200), inbox)
                    self.assertEqual(self.read_export(viewer, export_id), csv)
                    self.assertEqual(self.mutate(editor, self.path + "/requests", body, 202, key=key), submitted)
                    self.assertEqual(self.receiver_call(self.tenant, receiver_body(detail)), (200, summary["response"]))
                    self.assertEqual(self.assert_committed(self.tenant, UUID(request_id), 23, 3), summary)
                    with self.tenant_sql() as connection:
                        restored_digest = run(connection, "SELECT sha256 FROM stored_files WHERE id = :id",
                                              id=UUID(export_id)).scalar_one()
                        self.assertEqual(restored_digest, digest)
                        self.assertEqual(run(connection, "SELECT count(*) FROM ops_requests").scalar_one(), 1)
                        self.assertEqual(run(connection, "SELECT max(id) FROM tenant_events").scalar_one(), last_event)
                    self.mutate(editor, self.path + "/requests", body, 202)
                    with self.tenant_sql() as connection:
                        self.assertGreater(run(connection, "SELECT max(id) FROM tenant_events").scalar_one(), last_event)
                target_label = "fresh database" if target != DB_NAME else "vacant test schema"
                print(f"O10 synthetic archive verified in {target_label} | request={request_id} "
                      f"version={version['id']} event={detail['logical_event_id']} "
                      f"receipt={summary['receipt_id']} export_sha256={digest}", flush=True)
