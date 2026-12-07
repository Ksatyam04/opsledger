"""Live O05 checks with synthetic data on the native server in a disposable schema."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import csv
from hashlib import sha256
from http.client import HTTPConnection
from io import StringIO
import json
import os
from secrets import token_urlsafe
import subprocess
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy.exc import DBAPIError

from backend.app.db import Database, make_engine, run
from backend.app.identity import attempts
from backend.app.main import app
from backend.app.migrations import check_runtime_access, upgrade
from backend.app.native import HOST, ROOT, local_settings, native_tool
from backend.app.worker import Worker
from backend.app.workflow_values import CONTRACT, DESTINATION_TEMPLATE, SECRET_REF, bind_tenant
from backend.integration.test_o01 import Browser
from backend.integration.test_o04 import http_server
from backend.tests.test_imports import FIXTURE_ROWS, SYNTHETIC_SKUS, csv_bytes
from scripts.project import configured_logins


class ImportGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        logins = configured_logins(local_settings())
        login = logins["DATABASE_URL"]
        migration = make_engine(logins["MIGRATION_DATABASE_URL"])
        runtime = make_engine(login)
        cls.addClassCleanup(migration.dispose)
        cls.addClassCleanup(runtime.dispose)
        schema = "opsledger_o05_" + uuid4().hex
        identifier = migration.dialect.identifier_preparer.quote_identifier(schema)
        with migration.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {identifier}")

        def delete_fixture_schema():
            with migration.begin() as connection:
                connection.exec_driver_sql(f"DROP SCHEMA {identifier} CASCADE")

        cls.addClassCleanup(delete_fixture_schema)
        cls.migration_db = Database(migration, schema)
        upgrade(cls.migration_db, login.role, "0003_workflow_execution")
        with cls.migration_db.transaction() as connection:
            prior = run(connection, "INSERT INTO tenants (name) VALUES ('O05 upgrade sentinel') RETURNING id").scalar_one()
        upgrade(cls.migration_db, login.role)
        cls.db = Database(runtime, schema)
        check_runtime_access(cls.db, login.role)
        with cls.db.transaction() as connection:
            retained = run(connection, "SELECT name FROM tenants WHERE id = :id", id=prior).scalar_one()
            if retained != "O05 upgrade sentinel":
                raise AssertionError("O05 migration changed the existing tenant")
        cls.key = token_urlsafe(40)
        cls.enterClassContext(patch.dict(os.environ, {SECRET_REF: cls.key}))
        cls.port = cls.enterClassContext(http_server(app, cls.db))
        cls.enterClassContext(patch.dict(os.environ, {"API_PORT": str(cls.port)}))

    def setUp(self):
        self.enterContext(patch.dict(attempts, {name: deque() for name in attempts}))

    def expect(self, outcome, status, code=None):
        actual, result = outcome
        server_code = result.get("code") if isinstance(result, dict) else None
        self.assertEqual(actual, status, server_code)
        if code:
            self.assertEqual(server_code, code)
        return result

    def register(self, role):
        browser = Browser(self.port)
        browser.refresh()
        email = f"o05-{role}-{uuid4().hex}@opsledger.example"
        user = self.expect(browser.call("POST", "/auth/register", {
            "email": email, "password": token_urlsafe(20),
        }), 201)["user"]["id"]
        browser.refresh()
        return browser, user, email

    def post(self, browser, path, data, status=201):
        return self.expect(browser.call("POST", path, data, key=uuid4().hex), status)

    def workspace(self, *members):
        owner, _, _ = self.register("owner")
        tenant = UUID(self.post(owner, "/tenants", {"name": "O05 synthetic import"})["id"])
        path = f"/tenants/{tenant}"
        for email, role in members:
            self.post(owner, path + "/memberships", {"email": email, "role": role})
        for sku in sorted(SYNTHETIC_SKUS):
            self.post(owner, path + "/inventory", {"sku": sku, "name": sku, "initial_units": 40})
        destination = self.post(owner, path + "/destinations", {
            "name": "Synthetic receiver", "endpoint_url": DESTINATION_TEMPLATE, "secret_ref": SECRET_REF,
        })
        workflow = self.post(owner, path + "/workflows", {"name": "Synthetic adjustment", "definition": {
            "contract_version": CONTRACT, "destination_id": destination["id"], "two_person_approval": True,
            "maximum_absolute_delta": 15, "minimum_reason_length": 10,
        }})
        version = self.post(owner, path + f"/workflows/{workflow['id']}/publish", {"expected_revision": 1})
        return owner, tenant, version["id"]

    def request(self, browser, method, path, body=None, content_type=None, *, csrf=True):
        headers = {"Cookie": browser.cookie_header, "Origin": browser.origin, "Idempotency-Key": uuid4().hex}
        if csrf:
            headers["X-CSRF-Token"] = browser.csrf
        if content_type:
            headers["Content-Type"] = content_type
        client = HTTPConnection(HOST, self.port, timeout=10)
        try:
            client.request(method, "/api/v1" + path, body, headers)
            with client.getresponse() as response:
                return response.status, response.headers, response.read()
        finally:
            client.close()

    def upload(self, browser, path, version, source, *, csrf=True):
        boundary = uuid4().hex
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="workflow_version_id"\r\n\r\n{version}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="synthetic.csv"\r\n'
            'Content-Type: text/csv\r\n\r\n'
        ).encode("ascii") + source + f"\r\n--{boundary}--\r\n".encode("ascii")
        status, _, content = self.request(browser, "POST", path, body, f"multipart/form-data; boundary={boundary}", csrf=csrf)
        return status, json.loads(content)

    def test_review_authorization_and_concurrent_editors_confirm_one_set(self):
        editor, editor_id, email = self.register("editor-a")
        colleague, colleague_id, colleague_email = self.register("editor-b")
        viewer, _, viewer_email = self.register("viewer")
        outsider, _, _ = self.register("outsider")
        other = UUID(self.post(outsider, "/tenants", {"name": "O05 synthetic other tenant"})["id"])
        _, tenant, version = self.workspace((email, "editor"), (colleague_email, "editor"), (viewer_email, "viewer"))
        path = f"/tenants/{tenant}/imports"
        fixture = b"\xef\xbb\xbf" + csv_bytes(*FIXTURE_ROWS)
        self.expect(self.upload(editor, path, version, fixture, csrf=False), 403, "CSRF_INVALID")
        self.expect(self.upload(viewer, path, version, fixture), 403, "ROLE_FORBIDDEN")
        receipt = self.expect(self.upload(editor, path, version, fixture), 202)
        self.assertEqual(self.expect(self.upload(colleague, path, version, fixture), 202), receipt)
        import_id = UUID(receipt["resource_id"])
        detail = f"{path}/{import_id}"
        self.assertEqual(self.expect(viewer.call("GET", detail), 200)["job_status"], "queued")
        self.expect(outsider.call("GET", detail), 404, "TENANT_NOT_FOUND")
        self.expect(outsider.call("GET", f"/tenants/{other}/imports/{import_id}"), 404, "IMPORT_NOT_FOUND")
        self.expect(outsider.call("GET", detail + "/errors"), 404, "TENANT_NOT_FOUND")
        with self.db.transaction() as connection:
            bind_tenant(connection, other)
            self.assertEqual(run(connection, "SELECT count(*) FROM ops_import_sources").scalar_one(), 0)
        with self.assertRaises(DBAPIError) as foreign_key, self.db.transaction() as connection:
            bind_tenant(connection, other)
            run(connection, """
                INSERT INTO ops_import_sources (tenant_id, import_id, content) VALUES (:tenant, :id, :content)
            """, tenant=other, id=import_id, content=b"Synthetic")
        self.assertEqual(foreign_key.exception.orig.sqlstate, "23503")

        worker = Worker(self.db, self.key.encode("ascii"))
        self.assertTrue(worker.tick())
        reviewed = self.expect(editor.call("GET", detail), 200)
        digest = sha256(fixture).hexdigest()
        self.assertEqual(reviewed["file_sha256"], digest)
        self.assertEqual(reviewed["status"], "review")
        self.assertEqual((reviewed["source_rows"], reviewed["valid_rows"], reviewed["rejected_rows"]), (13, 10, 3))
        self.assertEqual([row["source_row"] for row in reviewed["rows"]], list(range(1, 14)))
        for row, (sku, delta, reason, client_id) in zip(reviewed["rows"][:10], FIXTURE_ROWS[:10], strict=True):
            self.assertEqual(row["payload"], {"adjustment": {"sku": sku, "delta": int(delta), "reason": reason},
                                              "client_row_id": client_id})
        status, headers, report = self.request(viewer, "GET", detail + "/errors")
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertEqual(list(csv.reader(StringIO(report.decode("ascii")))), [
            ["source_row", "error_code"], ["11", "UNKNOWN_SKU"], ["12", "INVALID_DELTA"], ["13", "INVALID_REASON"],
        ])
        self.expect(viewer.call("POST", detail + "/confirm",
                               {"expected_file_sha256": digest, "selected_source_rows": [2]}, key=uuid4().hex),
                    403, "ROLE_FORBIDDEN")

        def confirm(browser, rows, *, csrf=True, expected=digest):
            return browser.call("POST", detail + "/confirm", {
                "expected_file_sha256": expected, "selected_source_rows": rows,
            }, key=uuid4().hex, csrf=csrf)

        self.expect(confirm(editor, [2], csrf=False), 403, "CSRF_INVALID")
        self.expect(confirm(editor, [2], expected="0" * 64), 409, "IMPORT_FILE_MISMATCH")
        self.expect(confirm(editor, [2, 11]), 422, "INVALID_IMPORT_SELECTION")
        with self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            self.assertEqual(run(connection, "SELECT count(*) FROM ops_import_sources").scalar_one(), 0)
            self.assertEqual(run(connection, "SELECT count(*) FROM ops_requests").scalar_one(), 0)

        # Hold the import row until both independent HTTP sessions are blocked
        # in their confirmation transaction. A sequential replay cannot pass this check.
        with ThreadPoolExecutor(2) as callers:
            with self.db.transaction() as gate:
                bind_tenant(gate, tenant)
                run(gate, "SELECT id FROM ops_imports WHERE id = :id FOR UPDATE", id=import_id)
                first = callers.submit(confirm, editor, [8, 2, 5])
                second = callers.submit(confirm, colleague, [5, 8, 2])
                deadline = monotonic() + 3
                while monotonic() < deadline:
                    with self.db.transaction() as observer:
                        waiting = run(observer, """
                            SELECT count(*) FROM pg_stat_activity
                            WHERE usename = current_user AND wait_event_type = 'Lock'
                              AND query LIKE '%FOR UPDATE OF i%'
                        """).scalar_one()
                    if waiting == 2:
                        break
                    sleep(0.03)
                self.assertEqual(waiting, 2, "Both confirmation transactions must overlap on the import lock")
            result = self.expect(first.result(), 202)
            self.assertEqual(self.expect(second.result(), 202), result)
        self.assertEqual(result["request_count"], 3)
        self.assertEqual([row["source_row"] for row in result["requests"]], [2, 5, 8])
        self.expect(confirm(colleague, [2, 5]), 409, "IMPORT_ALREADY_FINALIZED")
        self.assertEqual(self.expect(outsider.call("GET", f"/tenants/{other}/imports"), 200)["items"], [])
        finalized = self.expect(viewer.call("GET", detail), 200)
        self.assertEqual(finalized["confirmation_result"], result)
        self.assertEqual({row["source_row"] for row in finalized["rows"] if row["request_id"]}, {2, 5, 8})

        with self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            stored = run(connection, """
                SELECT row.source_row, req.id, req.payload, req.status, req.submitted_by, req.workflow_version_id
                FROM ops_import_rows row JOIN ops_requests req ON (req.tenant_id, req.id) = (row.tenant_id, row.request_id)
                WHERE row.import_id = :id ORDER BY row.source_row
            """, id=import_id).all()
            self.assertEqual(run(connection, "SELECT count(*) FROM ops_requests").scalar_one(), 3)
            self.assertEqual(run(connection, "SELECT count(*) FROM job_runs WHERE kind = 'ops.validate'").scalar_one(), 3)
            for expected, actual in zip(result["requests"], stored, strict=True):
                self.assertEqual((actual.source_row, str(actual.id)), (expected["source_row"], expected["request_id"]))
                self.assertEqual(actual.payload, reviewed["rows"][actual.source_row - 1]["payload"]["adjustment"])
                self.assertEqual((actual.status, str(actual.workflow_version_id)), ("queued", version))
                self.assertIn(str(actual.submitted_by), {editor_id, colleague_id})
        with self.migration_db.transaction() as connection:
            bind_tenant(connection, tenant)
            self.assertEqual(run(connection, "SELECT count(*) FROM audit_events WHERE action = 'import.submitted'").scalar_one(), 1)
        for row in (1, 2):
            with self.assertRaises(DBAPIError) as immutable, self.db.transaction() as connection:
                bind_tenant(connection, tenant)
                run(connection, """
                    UPDATE ops_import_rows SET request_id = NULL WHERE import_id = :id AND source_row = :row
                """, id=import_id, row=row)
            self.assertEqual(immutable.exception.orig.sqlstate, "23514")
        with self.assertRaises(DBAPIError) as immutable, self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            run(connection, "UPDATE ops_imports SET confirmation_result = '{}' WHERE id = :id", id=import_id)
        self.assertEqual(immutable.exception.orig.sqlstate, "23514")

    def test_expired_validation_lease_and_file_level_failure(self):
        owner, tenant, version = self.workspace()
        path = f"/tenants/{tenant}/imports"
        receipt = self.expect(self.upload(owner, path, version, b"\xff"), 202)
        stale = Worker(self.db, self.key.encode("ascii"))
        lease = stale.claim(tenant)
        self.assertEqual(str(lease["id"]), receipt["job_id"])
        with self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            run(connection, "UPDATE job_runs SET lease_expires_at = now() WHERE tenant_id = :tenant AND id = :id",
                tenant=tenant, id=lease["id"])
        fresh = Worker(self.db, self.key.encode("ascii"))
        takeover = fresh.claim(tenant)
        self.assertNotEqual(lease["lease_token"], takeover["lease_token"])
        stale.validate_import(lease)
        detail = path + "/" + receipt["resource_id"]
        self.assertEqual(self.expect(owner.call("GET", detail), 200)["job_status"], "running")
        fresh.validate_import(takeover)
        result = self.expect(owner.call("GET", detail), 200)
        self.assertEqual((result["status"], result["job_status"], result["error_code"]), ("failed", "failed", "INVALID_ENCODING"))
        self.assertEqual(result["rows"], [])
        with self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            self.assertEqual(run(connection, "SELECT count(*) FROM ops_import_sources").scalar_one(), 0)

    def test_browser_review_and_reload(self):
        editor, _, email = self.register("browser-editor")
        _, tenant, _ = self.workspace((email, "editor"))
        worker = Worker(self.db, self.key.encode("ascii"))
        stop = Event()

        def dispatch():
            while not stop.is_set():
                job = worker.claim(tenant)
                if job and job["kind"] == "ops.import_validate":
                    worker.validate_import(job)
                elif job:
                    worker.validate(job)
                stop.wait(0.08)

        env = {key: value for key, value in os.environ.items() if key != SECRET_REF}
        env["OPSLEDGER_TEST_ORIGIN"] = f"http://{HOST}:{self.port}"
        # Playwright starts from the same synthetic editor session on all viewports.
        env["OPSLEDGER_TEST_TENANT"] = str(tenant)
        env["OPSLEDGER_TEST_SESSION"] = editor.cookies["opsledger_session"]
        with ThreadPoolExecutor(1) as executor:
            background = executor.submit(dispatch)
            try:
                process = subprocess.run([native_tool("node"), "--test", "frontend/e2e/import.test.js"],
                                         cwd=ROOT, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=55)
            finally:
                stop.set()
                background.result(timeout=10)
        if process.returncode:
            self.fail("O05 browser journey failed. " + "\n".join(
                line.strip() for line in process.stdout.splitlines()
                if any(tag in line for tag in ("Error:", "Timeout", "waiting for", "not ok", "strict mode"))
            )[:3200])
        with self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            self.assertEqual(run(connection, "SELECT count(*) FROM ops_requests").scalar_one(), 2)
