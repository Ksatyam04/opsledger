"""O04 integration gate. Synthetic accounts and effects live only in a disposable schema."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
from secrets import token_urlsafe
import socket
import subprocess
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy.exc import DBAPIError
import uvicorn

from backend.app.canonical import canonical_json, canonical_sha256
from backend.app.db import Database, application_database, make_engine, run
from backend.app.identity import attempts
from backend.app.main import app
from backend.app.migrations import upgrade
from backend.app.native import HOST, ROOT, local_settings, native_tool
from backend.app.receiver import app as receiver_app, signed_headers
from backend.app.worker import TransportResult, Worker, send_adjustment
from backend.app.workflow_values import CONTRACT, DESTINATION_TEMPLATE, SECRET_REF, bind_tenant, receiver_body
from backend.integration.test_o01 import Browser
from scripts.project import configured_logins


@contextmanager
def http_server(application, db, *, wrap=None):
    with socket.socket() as listener:
        listener.bind((HOST, 0))
        listener.listen()
        with patch.dict(application.dependency_overrides, {application_database: lambda: db}):
            server = uvicorn.Server(uvicorn.Config(
                wrap(application) if wrap else application,
                access_log=False, log_level="critical", proxy_headers=False,
            ))
            thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                deadline = monotonic() + 6
                while not server.started:
                    if monotonic() >= deadline or not thread.is_alive():
                        raise RuntimeError("O04 loopback server failed to start")
                    sleep(0.025)
                yield listener.getsockname()[1]
            finally:
                server.should_exit = True
                thread.join(timeout=6)
                if thread.is_alive():
                    raise RuntimeError("O04 loopback server failed to stop")


class WorkflowFixture:
    schema_prefix = "opsledger_o04_"
    migration_target = "head"

    @classmethod
    def setUpClass(cls):
        logins = configured_logins(local_settings())
        login = logins["DATABASE_URL"]
        owner_engine = make_engine(logins["MIGRATION_DATABASE_URL"])
        runtime_engine = make_engine(login)
        cls.addClassCleanup(owner_engine.dispose)
        cls.addClassCleanup(runtime_engine.dispose)
        schema = cls.schema_prefix + uuid4().hex
        identifier = owner_engine.dialect.identifier_preparer.quote_identifier(schema)
        with owner_engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {identifier}")

        def teardown_schema():
            with owner_engine.begin() as connection:
                connection.exec_driver_sql(f"DROP SCHEMA {identifier} CASCADE")

        cls.addClassCleanup(teardown_schema)
        cls.migration_db = Database(owner_engine, schema)
        upgrade(cls.migration_db, login.role, cls.migration_target)
        cls.db = Database(runtime_engine, schema)
        cls.key = token_urlsafe(40)
        cls.enterClassContext(patch.dict(os.environ, {SECRET_REF: cls.key}))
        cls.receiver_port = cls.enterClassContext(http_server(receiver_app, cls.db))
        cls.api_port = cls.enterClassContext(http_server(app, cls.db))
        cls.enterClassContext(patch.dict(os.environ, {"API_PORT": str(cls.api_port)}))

    def setUp(self):
        # Each scenario is independent of traffic from other suites. The API
        # still enforces the real limits on every request in this scenario.
        self.enterContext(patch.dict(attempts, {name: deque() for name in attempts}))

    def make_worker(self, *, port=None, timeout=5, key=None):
        def transport(endpoint, key, tenant, event_id, body):
            # Keep the production destination contract while isolating the test listener.
            endpoint = f"http://{HOST}:{port or self.receiver_port}{urlsplit(endpoint).path}"
            return send_adjustment(endpoint, key, tenant, event_id, body, timeout=timeout)
        return Worker(self.db, key or self.key.encode("ascii"), transport=transport)

    def expect(self, outcome, status, code=None):
        actual, result = outcome
        self.assertEqual(actual, status, result.get("code") if isinstance(result, dict) else None)
        if code:
            self.assertEqual(result["code"], code)
        return result

    def register(self, label, *, password=None):
        browser = Browser(self.api_port)
        email = f"{label}-{uuid4().hex}@opsledger.example"
        browser.refresh()
        user = self.expect(browser.call("POST", "/auth/register", {"email": email, "password": password or token_urlsafe(20)}),
                           201)["user"]["id"]
        browser.refresh()
        return browser, user, email

    def mutate(self, browser, path, data, result=201, *, key=None):
        return self.expect(browser.call("POST", path, data, key=key or uuid4().hex), result)

    def receiver_call(self, tenant, body, *, signing_tenant=None):
        wire = canonical_json(body)
        headers = signed_headers(self.key.encode("ascii"), signing_tenant or tenant, body["logical_event_id"], wire)
        connection = HTTPConnection(HOST, self.receiver_port, timeout=6)
        try:
            connection.request("POST", f"/receiver/v1/tenants/{tenant}/adjustments", wire, headers)
            with connection.getresponse() as response:
                return response.status, json.loads(response.read())
        finally:
            connection.close()

    def assert_committed(self, tenant, request_id, units, delta):
        with self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            summary = run(connection, """
                SELECT r.status, r.submitted_by, a.decision_by, d.status AS delivery_status,
                    d.logical_event_id, rc.id AS receipt_id, rc.response, j.result, r.payload, r.payload_sha256,
                    a.payload_sha256 AS approved_hash, d.body_sha256 AS delivered_hash,
                    rc.body_sha256 AS received_hash, a.workflow_version_id AS approved_version, r.workflow_version_id
                FROM ops_requests r
                JOIN ops_approvals a ON a.tenant_id = r.tenant_id AND a.request_id = r.id
                JOIN ops_deliveries d ON d.tenant_id = r.tenant_id AND d.request_id = r.id
                JOIN ops_receiver_receipts rc ON rc.tenant_id = d.tenant_id AND rc.logical_event_id = d.logical_event_id
                JOIN ops_step_executions s ON s.tenant_id = r.tenant_id AND s.request_id = r.id AND s.position = 3
                JOIN job_runs j ON j.tenant_id = s.tenant_id AND j.id = s.job_id
                WHERE r.tenant_id = :tenant AND r.id = :request
            """, tenant=tenant, request=request_id).mappings().one()
            self.assertEqual((summary["status"], summary["delivery_status"]), ("succeeded", "acknowledged"))
            self.assertNotEqual(summary["submitted_by"], summary["decision_by"])
            self.assertEqual(summary["response"], summary["result"])
            self.assertEqual(summary["response"]["units_after"], units)
            self.assertEqual(summary["payload_sha256"], canonical_sha256(summary["payload"]))
            self.assertEqual(summary["approved_hash"], summary["payload_sha256"])
            self.assertEqual(summary["approved_version"], summary["workflow_version_id"])
            self.assertEqual(summary["received_hash"], summary["delivered_hash"])
            self.assertEqual(run(connection, """
                SELECT array_agg(kind ORDER BY kind), count(*) FILTER (WHERE status = 'succeeded' AND lease_token IS NULL)
                FROM job_runs WHERE tenant_id = :tenant AND payload->>'request_id' = :request
            """, tenant=tenant, request=str(request_id)).one(), (["ops.deliver", "ops.validate"], 2))
            self.assertEqual(run(connection, """
                SELECT count(*) FROM ops_receiver_receipts WHERE tenant_id = :tenant AND logical_event_id = :event
            """, tenant=tenant, event=summary["logical_event_id"]).scalar_one(), 1)
        # The runtime can insert receiver effects but has no general adjustment
        # read grant. Use the migration login only to inspect the committed row.
        with self.migration_db.transaction() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            bind_tenant(connection, tenant)
            effect = run(connection, """
                SELECT x.id, x.delta, x.reason, i.sku, i.units
                FROM ops_inventory_adjustments x
                JOIN ops_inventory_items i ON i.tenant_id = x.tenant_id AND i.id = x.item_id
                WHERE x.tenant_id = :tenant AND x.receipt_id = :receipt
            """, tenant=tenant, receipt=summary["receipt_id"]).one()
            self.assertEqual(effect, (UUID(summary["response"]["adjustment_id"]), delta,
                                      summary["payload"]["reason"], summary["payload"]["sku"], units))
        return summary


class WorkflowGate(WorkflowFixture, unittest.TestCase):
    def test_postgresql_worker_and_receiver_journey(self):
        owner, owner_id, owner_email = self.register("owner")
        editor, editor_id, editor_email = self.register("editor")
        outsider, outsider_id, _ = self.register("outsider")
        tenant = UUID(self.mutate(owner, "/tenants", {"name": "O04 synthetic workflow"})["id"])
        other = UUID(self.mutate(outsider, "/tenants", {"name": "O04 synthetic unrelated workspace"})["id"])
        path = f"/tenants/{tenant}"
        other_path = f"/tenants/{other}"
        self.mutate(owner, path + "/memberships", {"email": editor_email, "role": "editor"})
        item = self.mutate(owner, path + "/inventory", {"sku": "O04-STOCK", "name": "Synthetic stock", "initial_units": 25})
        target = self.mutate(owner, path + "/destinations", {
            "name": "Synthetic local receiver", "endpoint_url": DESTINATION_TEMPLATE, "secret_ref": SECRET_REF,
        })
        workflow = self.mutate(owner, path + "/workflows", {"name": "Synthetic inventory adjustment", "definition": {
            "contract_version": CONTRACT, "destination_id": target["id"], "two_person_approval": True,
            "maximum_absolute_delta": 10, "minimum_reason_length": 10,
        }})
        version = self.mutate(owner, path + f"/workflows/{workflow['id']}/publish", {"expected_revision": 1})
        payload = {"workflow_version_id": version["id"], "payload": {
            "sku": "O04-STOCK", "delta": -4, "reason": "Synthetic recount " + chr(0x1F4E6) * 982,
        }}
        key = uuid4().hex
        receipt = self.mutate(editor, path + "/requests", payload, 202, key=key)
        self.assertEqual(self.mutate(editor, path + "/requests", payload, 202, key=key), receipt)
        changed = {**payload, "payload": {**payload["payload"], "delta": -5}}
        self.expect(editor.call("POST", path + "/requests", changed, key=key), 409, "IDEMPOTENCY_CONFLICT")
        request_id = UUID(receipt["resource_id"])
        url = path + f"/requests/{request_id}"
        self.assertEqual(self.expect(editor.call("GET", url), 200)["status"], "queued")
        self.assertEqual(self.expect(owner.call("GET", path + f"/inventory/{item['id']}"), 200)["units"], 25)
        self.assertTrue(self.make_worker().tick())
        request = self.expect(editor.call("GET", url), 200)
        self.assertEqual(request["status"], "awaiting_approval")
        approval = self.expect(owner.call("GET", path + "/approvals"), 200)["items"][0]
        decision_url = path + f"/approvals/{approval['id']}/decision"
        decision = {"decision": "approve", "expected_revision": approval["revision"],
                    "payload_sha256": approval["payload_sha256"], "workflow_version_id": approval["workflow_version_id"]}
        self.expect(editor.call("POST", decision_url, decision, key=uuid4().hex), 403, "ROLE_FORBIDDEN")
        self.expect(owner.call("POST", decision_url, decision, csrf=False, key=uuid4().hex), 403, "CSRF_INVALID")
        self.expect(owner.call("POST", decision_url, {**decision, "payload_sha256": "0" * 64}, key=uuid4().hex),
                    409, "APPROVAL_BINDING_MISMATCH")
        self.expect(outsider.call("GET", url), 404, "TENANT_NOT_FOUND")
        self.expect(outsider.call("GET", other_path + f"/requests/{request_id}/delivery"), 404, "REQUEST_NOT_FOUND")
        self.expect(outsider.call("POST", other_path + "/requests", payload, key=uuid4().hex), 404, "VERSION_NOT_FOUND")

        with self.db.transaction() as connection:
            self.assertEqual(run(connection, "SELECT count(*) FROM ops_requests").scalar_one(), 0)
            bind_tenant(connection, other)
            self.assertEqual(run(connection, "SELECT count(*) FROM ops_requests WHERE id = :id", id=request_id).scalar_one(), 0)
        with self.assertRaises(DBAPIError) as foreign_key, self.db.transaction() as connection:
            bind_tenant(connection, other)
            run(connection, """
                INSERT INTO ops_requests (tenant_id, workflow_version_id, payload, payload_sha256, submitted_by)
                VALUES (:tenant, :version, '{}', :digest, :actor)
            """, tenant=other, version=UUID(version["id"]), digest="0" * 64, actor=UUID(outsider_id))
        self.assertEqual(foreign_key.exception.orig.sqlstate, "23503")
        with self.assertRaises(DBAPIError) as immutable, self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            run(connection, "UPDATE ops_requests SET payload = '{}' WHERE id = :id", id=request_id)
        self.assertEqual(immutable.exception.orig.sqlstate, "42501")
        with self.assertRaises(DBAPIError) as immutable, self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            run(connection, "UPDATE ops_workflow_versions SET definition = '{}' WHERE id = :id", id=UUID(version["id"]))
        self.assertEqual(immutable.exception.orig.sqlstate, "42501")

        decision_key = uuid4().hex
        approved = self.mutate(owner, decision_url, decision, 200, key=decision_key)
        self.assertEqual(self.mutate(owner, decision_url, decision, 200, key=decision_key), approved)
        self.expect(owner.call("POST", decision_url, {**decision, "decision": "reject"}, key=uuid4().hex), 409)
        self.assertEqual(approved["decision_by"], owner_id)
        self.assertNotEqual(approved["decision_by"], editor_id)
        self.assertEqual(self.expect(editor.call("GET", url), 200)["status"], "queued")
        worker = self.make_worker()
        send = worker.transport
        delivery_ids = []
        received = []

        def lose_first_acknowledgment(endpoint, key, tenant_id, event_id, body):
            result = send(endpoint, key, tenant_id, event_id, body)
            self.assertEqual(result.status, "acknowledged")
            delivery_ids.append(event_id)
            received.append(result.receipt)
            if len(delivery_ids) == 1:
                return TransportResult("unknown", code="TRANSPORT_OUTCOME_UNKNOWN", retry=True)
            return result

        with patch.object(worker, "transport", side_effect=lose_first_acknowledgment):
            self.assertTrue(worker.tick())
            self.assertNotEqual(self.expect(editor.call("GET", url), 200)["status"], "succeeded")
            self.assertEqual(self.expect(owner.call("GET", path + f"/inventory/{item['id']}"), 200)["units"], 21)
            deadline = monotonic() + 6
            while not worker.tick():
                self.assertLess(monotonic(), deadline, "The durable retry did not become runnable.")
                sleep(0.05)

        summary = self.assert_committed(tenant, request_id, 21, -4)
        self.assertEqual(delivery_ids, [summary["logical_event_id"]] * 2)
        self.assertEqual(received, [summary["response"]] * 2)
        with self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            attempts = run(connection, """
                SELECT a.error_code, a.http_status
                FROM ops_delivery_attempts a JOIN ops_deliveries d
                  ON d.tenant_id = a.tenant_id AND d.id = a.delivery_id
                WHERE d.tenant_id = :tenant AND d.logical_event_id = :event
                ORDER BY a.attempt_no
            """, tenant=tenant, event=summary["logical_event_id"]).all()
            self.assertEqual(attempts, [("TRANSPORT_OUTCOME_UNKNOWN", None), (None, 200)])
            topics = run(connection, """
                SELECT topic FROM tenant_events WHERE tenant_id = :tenant AND payload->>'request_id' = :request
                  AND topic IN ('delivery.retry_queued', 'delivery.acknowledged')
            """, tenant=tenant, request=str(request_id)).scalars().all()
            self.assertCountEqual(topics, ["delivery.retry_queued", "delivery.acknowledged"])
        self.assertEqual(self.expect(editor.call("GET", url + "/delivery"), 200)["receipt"], summary["response"])
        body = receiver_body(request)
        with ThreadPoolExecutor(4) as executor:
            duplicates = list(executor.map(lambda _: self.receiver_call(tenant, body), range(4)))
        self.assertTrue(all(result == (200, summary["response"]) for result in duplicates))
        self.expect(self.receiver_call(tenant, {**body, "payload": changed["payload"]}), 409, "EVENT_BODY_CONFLICT")
        self.expect(self.receiver_call(other, body, signing_tenant=tenant), 401, "SIGNATURE_INVALID")
        self.assert_committed(tenant, request_id, 21, -4)

        mine = self.mutate(owner, path + "/requests", payload, 202)
        self.assertTrue(self.make_worker().tick())
        own_approval = self.expect(owner.call("GET", path + f"/approvals?request_id={mine['resource_id']}"), 200)["items"][0]
        own_decision = {**decision, "expected_revision": own_approval["revision"]}
        self.expect(owner.call("POST", path + f"/approvals/{own_approval['id']}/decision", own_decision, key=uuid4().hex),
                    403, "SELF_DECISION")
        self.assertEqual(self.expect(editor.call("GET", path + f"/inventory/{item['id']}"), 200)["units"], 21)

    def test_playwright_browser_reload_and_tenant_denial(self):
        if not (ROOT / "frontend" / "dist" / "index.html").is_file():
            self.fail("Build the frontend before running the O04 browser journey.")
        stop = Event()
        with ThreadPoolExecutor(1) as executor:
            def dispatch():
                worker = self.make_worker()
                while not stop.is_set():
                    worker.tick()
                    stop.wait(0.08)

            background = executor.submit(dispatch)
            try:
                env = {key: value for key, value in os.environ.items() if key != SECRET_REF}
                env["OPSLEDGER_TEST_ORIGIN"] = f"http://{HOST}:{self.api_port}"
                process = subprocess.run(
                    [native_tool("node"), "--test", "frontend/e2e/workflow.test.js"], cwd=ROOT, env=env,
                    capture_output=True, encoding="utf-8", errors="replace", timeout=55,
                )
            finally:
                stop.set()
                background.result(timeout=10)
        if process.returncode:
            self.fail("Playwright journey failed. " + "\n".join(
                line.strip() for line in process.stdout.splitlines()
                if any(tag in line for tag in ("Error:", "Timeout", "waiting for", "not ok", "strict mode"))
            )[:3200])
        marker = next((line for line in process.stdout.splitlines() if "O04_VERIFIED_IDS=" in line), None)
        self.assertIsNotNone(marker, "Playwright did not reach the verified journey end")
        ids = json.loads(marker.split("O04_VERIFIED_IDS=", 1)[1])
        self.assert_committed(UUID(ids["tenant"]), UUID(ids["request"]), 27, 7)
