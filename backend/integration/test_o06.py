"""Recovery gate using synthetic fixtures, real HTTP and PostgreSQL transactions."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from secrets import token_urlsafe
import subprocess
from threading import Barrier, Event
from time import monotonic, sleep
import unittest
from uuid import UUID, uuid4

from backend.app.db import run
from backend.app.native import HOST, ROOT, native_tool
from backend.app.receiver import app as receiver_app
from backend.app.workflow_values import CONTRACT, DESTINATION_TEMPLATE, SECRET_REF, bind_tenant
from backend.integration.test_o04 import WorkflowFixture, http_server


class RecoveryGate(WorkflowFixture, unittest.TestCase):
    schema_prefix = "opsledger_o06_"

    def setUp(self):
        super().setUp()
        self.owner_password = token_urlsafe(24)
        self.owner, self.owner_id, self.owner_email = self.register("o06-owner", password=self.owner_password)
        self.other_owner, self.other_owner_id, owner_email = self.register("o06-second-owner")
        self.editor, _, editor_email = self.register("o06-editor")
        self.tenant = UUID(self.mutate(self.owner, "/tenants", {"name": "O06 synthetic recovery"})["id"])
        self.path = f"/tenants/{self.tenant}"
        for role, email in (("owner", owner_email), ("editor", editor_email)):
            self.mutate(self.owner, self.path + "/memberships", {"role": role, "email": email})
        self.mutate(self.owner, self.path + "/inventory", {
            "sku": "O06-STOCK", "name": "Synthetic recovery stock", "initial_units": 20,
        })
        target = self.mutate(self.owner, self.path + "/destinations", {
            "name": "Synthetic loopback receiver", "endpoint_url": DESTINATION_TEMPLATE, "secret_ref": SECRET_REF,
        })
        workflow = self.mutate(self.owner, self.path + "/workflows", {
            "name": "Synthetic recovery workflow", "definition": {
                "contract_version": CONTRACT, "destination_id": target["id"], "two_person_approval": True,
                "maximum_absolute_delta": 30, "minimum_reason_length": 10,
            },
        })
        self.version = self.mutate(self.owner, self.path + f"/workflows/{workflow['id']}/publish", {"expected_revision": 1})
        self.worker = self.make_worker()

    def submit(self, *, delta=3):
        receipt = self.mutate(self.editor, self.path + "/requests", {
            "workflow_version_id": self.version["id"],
            "payload": {"sku": "O06-STOCK", "delta": delta, "reason": "Synthetic stock recount for recovery"},
        }, 202)
        url = self.path + f"/requests/{receipt['resource_id']}"
        return url, self.request(url)

    def request(self, url):
        return self.expect(self.editor.call("GET", url), 200)

    def awaiting(self, *, delta=3):
        url, request = self.submit(delta=delta)
        self.assertTrue(self.worker.tick())
        approval = self.expect(self.owner.call("GET", self.path + "/approvals?request_id=" + request["id"]), 200)["items"][0]
        decision_url = self.path + f"/approvals/{approval['id']}/decision"
        decision = {"decision": "approve", "expected_revision": approval["revision"],
                    "payload_sha256": approval["payload_sha256"], "workflow_version_id": approval["workflow_version_id"]}
        return url, decision_url, decision

    def approve(self, *, delta=3):
        url, decision_url, decision = self.awaiting(delta=delta)
        self.mutate(self.owner, decision_url, decision, 200)
        return url

    @contextmanager
    def transaction(self, *, read_effects=False):
        db = self.migration_db if read_effects else self.db
        with db.transaction() as connection:
            if read_effects:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            bind_tenant(connection, self.tenant)
            yield connection

    def effects(self, event_id):
        with self.transaction(read_effects=True) as connection:
            return run(connection, """
                SELECT i.units, count(DISTINCT r.id) AS receipts, count(x.id) AS adjustments,
                    min(r.body_sha256) AS body_sha256
                FROM ops_inventory_items i
                LEFT JOIN ops_receiver_receipts r ON r.tenant_id = i.tenant_id AND r.logical_event_id = :event
                LEFT JOIN ops_inventory_adjustments x ON x.tenant_id = r.tenant_id AND x.receipt_id = r.id AND x.item_id = i.id
                WHERE i.tenant_id = :tenant AND i.sku = 'O06-STOCK' GROUP BY i.units
            """, tenant=self.tenant, event=event_id).mappings().one()

    def assert_effect(self, request, units, count):
        result = self.effects(UUID(request["logical_event_id"]))
        self.assertEqual((result["units"], result["receipts"], result["adjustments"]), (units, count, count))
        return result

    def attempts(self, request):
        with self.transaction() as connection:
            return run(connection, """
                SELECT a.attempt_no, a.http_status, a.error_code, j.outcome, a.finished_at IS NOT NULL
                FROM ops_delivery_attempts a
                JOIN ops_deliveries d ON d.tenant_id = a.tenant_id AND d.id = a.delivery_id
                JOIN job_attempts j ON j.tenant_id = a.tenant_id AND j.id = a.job_attempt_id
                WHERE d.tenant_id = :tenant AND d.request_id = :request ORDER BY a.attempt_no
            """, tenant=self.tenant, request=request["id"]).all()

    def reschedule(self, request, field):
        # Advance only the scenario's persisted scheduling field. Claiming and
        # expiry still use PostgreSQL's clock and the production worker code.
        self.assertIn(field, ("available_at", "lease_expires_at"))
        with self.transaction() as connection:
            changed = run(connection, f"""
                UPDATE job_runs SET {field} = clock_timestamp() - interval '1 second'
                WHERE tenant_id = :tenant AND id = (
                    SELECT active_job_id FROM ops_requests WHERE tenant_id = :tenant AND id = :request
                )
            """, tenant=self.tenant, request=request["id"])
            self.assertEqual(changed.rowcount, 1)

    def delivery(self, url):
        return self.expect(self.editor.call("GET", url + "/delivery"), 200)

    def evidence(self, scenario, request, **details):
        if os.environ.get("OPSLEDGER_O06_EVIDENCE") == "1":
            print("O06_EVIDENCE=" + json.dumps({
                "scenario": scenario, "request_id": request["id"], "event_id": request["logical_event_id"],
                **details,
            }), flush=True)

    @contextmanager
    def delayed_receiver(self):
        committed, release = Event(), Event()

        def wrap(application):
            async def app(scope, receive, send):
                async def delay_first_receipt(message):
                    if message["type"] == "http.response.start" and message["status"] == 200 and not committed.is_set():
                        committed.set()
                        await asyncio.to_thread(release.wait, 8)
                    await send(message)

                if scope["type"] == "http" and scope["method"] == "POST":
                    await application(scope, receive, delay_first_receipt)
                else:
                    await application(scope, receive, send)

            return app

        with http_server(receiver_app, self.db, wrap=wrap) as port:
            try:
                yield self.make_worker(port=port, timeout=1.5), committed
            finally:
                release.set()

    def test_receiver_commit_before_real_timeout_recovers_one_effect(self):
        url = self.approve()
        start = monotonic()
        with self.delayed_receiver() as (worker, committed):
            self.assertTrue(worker.tick())
            self.assertTrue(committed.is_set(), "The real receiver did not reach response start after commit.")
            request = self.request(url)
            self.assertEqual(request["status"], "running")
            unknown = self.delivery(url)
            self.assertEqual((unknown["status"], unknown["receipt"], unknown["retryable"]), ("unknown", None, False))
            self.assertEqual(self.attempts(request), [(1, None, "TRANSPORT_OUTCOME_UNKNOWN", "failed", True)])
            effect = self.assert_effect(request, 23, 1)
            with self.transaction() as connection:
                status, delay = run(connection, """
                    SELECT status, EXTRACT(epoch FROM available_at - updated_at)
                    FROM job_runs WHERE tenant_id = :tenant AND kind = 'ops.deliver' AND payload->>'request_id' = :request
                """, tenant=self.tenant, request=request["id"]).one()
                self.assertEqual(status, "queued")
                self.assertTrue(0.75 <= delay <= 1.25, delay)
            deadline = monotonic() + 5
            while not worker.tick():
                self.assertLess(monotonic(), deadline, "Automatic retry did not become available.")
                sleep(0.05)
        terminal = self.request(url)
        summary = self.assert_committed(self.tenant, UUID(request["id"]), 23, 3)
        self.assertEqual(terminal["logical_event_id"], unknown["logical_event_id"])
        self.assertEqual(self.delivery(url)["receipt"], summary["response"])
        self.assertEqual(effect["body_sha256"], summary["delivered_hash"])
        self.assertEqual(self.attempts(request), [
            (1, None, "TRANSPORT_OUTCOME_UNKNOWN", "failed", True), (2, 200, None, "succeeded", True),
        ])
        self.evidence("commit_then_timeout", request, attempts=["timeout", 200], persisted_retry_delay_s=float(delay),
                      receipts=effect["receipts"], adjustments=effect["adjustments"], units=23,
                      terminal=terminal["status"], elapsed_s=round(monotonic() - start, 3))

    def test_reclaim_before_send_and_fence_late_completion_after_send(self):
        for sent_before_expiry in (False, True):
            with self.subTest(sent_before_expiry=sent_before_expiry):
                start = monotonic()
                url = self.approve()
                request = self.request(url)
                old = self.worker.claim(self.tenant)
                old_attempt = None
                if sent_before_expiry:
                    old_attempt = self.worker.prepare_delivery(old)
                    endpoint, event_id, body, _, signing = old_attempt
                    late_receipt = self.worker.transport(endpoint, signing, self.tenant, event_id, body)
                    self.assertEqual(late_receipt.status, "acknowledged")
                initial_units = 23 if sent_before_expiry else 20
                self.assert_effect(request, initial_units + (3 if sent_before_expiry else 0), int(sent_before_expiry))

                self.reschedule(request, "lease_expires_at")
                if sent_before_expiry:
                    self.assertFalse(self.worker.complete_delivery(old, old_attempt[3], late_receipt))
                replacement = self.make_worker()
                current = replacement.claim(self.tenant)
                self.assertEqual(current["id"], old["id"])
                self.assertNotEqual(current["lease_token"], old["lease_token"])
                self.assertIsNone(self.worker.prepare_delivery(old))
                if sent_before_expiry:
                    self.assertFalse(self.worker.complete_delivery(old, old_attempt[3], late_receipt))
                    self.assertEqual(self.attempts(request), [(1, None, "LEASE_EXPIRED", "lease_expired", True)])
                replacement.deliver(current)
                terminal = self.request(url)
                self.assertEqual(terminal["status"], "succeeded")
                self.assertEqual(self.delivery(url)["status"], "acknowledged")
                if sent_before_expiry:
                    self.assertFalse(self.worker.complete_delivery(old, old_attempt[3], late_receipt))
                    self.assertEqual(self.delivery(url)["receipt"], late_receipt.receipt)
                with self.transaction() as connection:
                    outcomes = run(connection, """
                        SELECT a.outcome FROM job_attempts a WHERE a.tenant_id = :tenant AND a.job_id = :job
                        ORDER BY a.attempt_no
                    """, tenant=self.tenant, job=old["id"]).scalars().all()
                    self.assertEqual(outcomes, ["lease_expired", "succeeded"])
                effect = self.assert_effect(request, initial_units + 3, 1)
                self.evidence("lease_after_send" if sent_before_expiry else "lease_before_send", request,
                              outcomes=outcomes, receipts=effect["receipts"], adjustments=effect["adjustments"],
                              units=effect["units"], terminal=terminal["status"], elapsed_s=round(monotonic() - start, 3))

    def test_concurrent_approve_reject_cancel_have_single_winner(self):
        url, decision_url, decision = self.awaiting()
        request = self.request(url)
        rev = {"expected_revision": request["revision"]}
        contenders = [
            ("approve", self.owner.copy(), decision_url, decision),
            ("reject", self.other_owner.copy(), decision_url, {**decision, "decision": "reject"}),
            ("cancel", self.editor.copy(), url + "/cancel", rev),
        ]
        start = monotonic()
        barrier = Barrier(len(contenders))

        def send(contender):
            name, client, route, data = contender
            barrier.wait(timeout=5)
            return name, client.call("POST", route, data, key=uuid4().hex)

        with ThreadPoolExecutor(len(contenders)) as pool:
            results = dict(pool.map(send, contenders))
        self.assertCountEqual([status for status, _ in results.values()], [200, 409, 409])
        winner = next(name for name, (status, _) in results.items() if status == 200)
        final = self.request(url)
        approval_state, actor, request_state = {
            "approve": ("approved", self.owner_id, "queued"),
            "reject": ("rejected", self.other_owner_id, "rejected"),
            "cancel": ("cancelled", None, "cancelled"),
        }[winner]
        self.assertEqual((final["status"], final["revision"]), (request_state, request["revision"] + 1))
        topic = "request.cancelled" if winner == "cancel" else "approval." + approval_state
        with self.transaction() as connection:
            approval = run(connection, """
                SELECT status, CAST(decision_by AS text), revision FROM ops_approvals
                WHERE tenant_id = :tenant AND request_id = :request
            """, tenant=self.tenant, request=request["id"]).one()
            self.assertEqual(approval, (approval_state, actor, decision["expected_revision"] + 1))
            jobs = run(connection, """
                SELECT kind FROM job_runs WHERE tenant_id = :tenant AND payload->>'request_id' = :request ORDER BY kind
            """, tenant=self.tenant, request=request["id"]).scalars().all()
            self.assertEqual(jobs, ["ops.deliver", "ops.validate"] if winner == "approve" else ["ops.validate"])
            events = run(connection, """
                SELECT topic FROM tenant_events WHERE tenant_id = :tenant AND payload->>'request_id' = :request
                  AND topic IN ('approval.approved', 'approval.rejected', 'request.cancelled')
            """, tenant=self.tenant, request=request["id"]).scalars().all()
            self.assertEqual(events, [topic])
        self.assert_effect(request, 20, 0)
        self.evidence("decision_race", request, winner=winner, statuses={name: result[0] for name, result in results.items()},
                      terminal=request_state, receipts=0, adjustments=0, elapsed_s=round(monotonic() - start, 3))
        if winner == "approve":
            self.mutate(self.editor, url + "/cancel", {"expected_revision": final["revision"]}, 200)

    def test_cancel_wins_before_prepare_and_loses_after_prepare(self):
        for dispatch_first in (False, True):
            with self.subTest(dispatch_first=dispatch_first):
                start = monotonic()
                url = self.approve()
                job = self.worker.claim(self.tenant)
                prepared = self.worker.prepare_delivery(job) if dispatch_first else None
                request = self.request(url)
                rev = {"expected_revision": request["revision"]}
                token = uuid4().hex
                self.expect(self.editor.call("POST", url + "/cancel", rev, key=token, csrf=False), 403, "CSRF_INVALID")
                if dispatch_first:
                    self.expect(self.editor.call("POST", url + "/cancel", rev, key=token), 409, "INVALID_TRANSITION")
                    self.assert_effect(request, 20, 0)
                    endpoint, event_id, body, attempt, signing = prepared
                    result = self.worker.transport(endpoint, signing, self.tenant, event_id, body)
                    self.assertTrue(self.worker.complete_delivery(job, attempt, result))
                    current = self.request(url)
                    self.expect(self.editor.call("POST", url + "/cancel", {"expected_revision": current["revision"]},
                                                 key=token), 409, "INVALID_TRANSITION")
                    self.assert_effect(request, 23, 1)
                else:
                    cancelled = self.mutate(self.editor, url + "/cancel", rev, 200, key=token)
                    self.assertEqual(self.mutate(self.editor, url + "/cancel", rev, 200, key=token), cancelled)
                    self.assertEqual(cancelled["status"], "cancelled")
                    self.assertIsNone(self.worker.prepare_delivery(job))
                    self.assertFalse(self.worker.tick())
                    self.assertEqual(self.attempts(request), [])
                    with self.transaction() as connection:
                        outcome = run(connection, """
                            SELECT j.status, j.lease_token, a.outcome FROM job_runs j
                            JOIN job_attempts a ON a.tenant_id = j.tenant_id AND a.job_id = j.id
                            WHERE j.tenant_id = :tenant AND j.id = :job
                        """, tenant=self.tenant, job=job["id"]).one()
                        self.assertEqual(outcome, ("cancelled", None, "cancelled"))
                    self.assert_effect(request, 20, 0)
                self.evidence("dispatch_before_cancel" if dispatch_first else "cancel_before_dispatch", request,
                              terminal=self.request(url)["status"], receipts=int(dispatch_first), adjustments=int(dispatch_first),
                              elapsed_s=round(monotonic() - start, 3))

    def test_permanent_stock_rejection_cannot_be_retried(self):
        url = self.approve(delta=-21)
        self.assertTrue(self.worker.tick())
        request, delivery = self.request(url), self.delivery(url)
        self.assertEqual((request["status"], delivery["status"], delivery["error_code"], delivery["retryable"]),
                         ("failed", "failed", "RECEIVER_REJECTED", False))
        self.expect(self.owner.call("POST", url + "/retry", {"expected_revision": request["revision"]}, key=uuid4().hex),
                    409, "INVALID_TRANSITION")
        self.assertEqual(self.attempts(request), [(1, 422, "RECEIVER_REJECTED", "failed", True)])
        self.assert_effect(request, 20, 0)

    def test_transient_errors_dead_letter_and_owner_retry_is_idempotent(self):
        url = self.approve()
        request = self.request(url)
        start = monotonic()
        responses = iter([(503, b"{}"), (200, b"[]")] + [(503, b"{}")] * 3)

        def wrap(application):
            async def app(scope, receive, send):
                if scope["type"] == "lifespan":
                    return await application(scope, receive, send)
                status, body = next(responses)
                await send({"type": "http.response.start", "status": status})
                await send({"type": "http.response.body", "body": body})
            return app

        with http_server(receiver_app, self.db, wrap=wrap) as port:
            worker = self.make_worker(port=port)
            for attempt in range(5):
                if attempt:
                    self.reschedule(request, "available_at")
                self.assertTrue(worker.tick())
        failed, delivery = self.request(url), self.delivery(url)
        self.assertEqual((failed["status"], delivery["status"], delivery["retryable"]), ("failed", "unknown", True))
        self.assertFalse(self.worker.tick())
        self.assert_effect(request, 20, 0)
        with self.transaction() as connection:
            state = run(connection, """
                SELECT j.status, j.attempt_count, j.lease_token FROM job_runs j
                WHERE j.tenant_id = :tenant AND kind = 'ops.deliver' AND payload->>'request_id' = :request
            """, tenant=self.tenant, request=request["id"]).one()
            self.assertEqual(state, ("dead_letter", 5, None))

        rev = {"expected_revision": failed["revision"]}
        token = uuid4().hex
        retry = self.mutate(self.owner, url + "/retry", rev, 202, key=token)
        self.assertEqual(self.mutate(self.owner, url + "/retry", rev, 202, key=token), retry)
        self.expect(self.owner.call("POST", url + "/retry", rev, key=uuid4().hex), 409, "REVISION_CONFLICT")
        self.assertTrue(self.worker.tick())
        terminal = self.request(url)
        self.assertEqual((terminal["status"], terminal["logical_event_id"]), ("succeeded", request["logical_event_id"]))
        self.assertEqual(self.attempts(request), [
            (1, 503, "RECEIVER_UNAVAILABLE", "failed", True),
            (2, 200, "INVALID_RECEIVER_RESPONSE", "failed", True),
            (3, 503, "RECEIVER_UNAVAILABLE", "failed", True),
            (4, 503, "RECEIVER_UNAVAILABLE", "failed", True),
            (5, 503, "RECEIVER_UNAVAILABLE", "failed", True),
            (6, 200, None, "succeeded", True),
        ])
        effect = self.assert_effect(request, 23, 1)
        self.evidence("dead_letter_retry", request, automatic_claims=5, operator_sends=1,
                      receipts=effect["receipts"], adjustments=effect["adjustments"], units=effect["units"],
                      terminal=terminal["status"], elapsed_s=round(monotonic() - start, 3))

    def test_recovery_mutations_enforce_roles_and_tenant_boundary(self):
        url, request = self.submit()
        viewer, _, viewer_email = self.register("o06-viewer")
        self.mutate(self.owner, self.path + "/memberships", {"role": "viewer", "email": viewer_email})
        outsider, _, _ = self.register("o06-outsider")
        other = self.mutate(outsider, "/tenants", {"name": "O06 synthetic separate workspace"})["id"]
        rev = {"expected_revision": request["revision"]}
        for action in ("/cancel", "/retry"):
            self.expect(viewer.call("POST", url + action, rev, key=uuid4().hex), 403, "ROLE_FORBIDDEN")
            self.expect(outsider.call("POST", url + action, rev, key=uuid4().hex), 404, "TENANT_NOT_FOUND")
            guessed = f"/tenants/{other}/requests/{request['id']}{action}"
            self.expect(outsider.call("POST", guessed, rev, key=uuid4().hex), 404, "REQUEST_NOT_FOUND")
        self.assertEqual(self.request(url), request)
        self.mutate(self.editor, url + "/cancel", rev, 200)

    def test_playwright_retry_unknown_and_cancel_unsent(self):
        url = self.approve()
        with self.delayed_receiver() as (worker, committed):
            self.assertTrue(worker.tick())
            self.assertTrue(committed.is_set())
        request = self.request(url)
        self.reschedule(request, "available_at")
        self.assertTrue(self.make_worker(key=b"invalid-synthetic-signing-key" * 2).tick())
        failed, delivery = self.request(url), self.delivery(url)
        self.assertEqual((failed["status"], delivery["status"], delivery["retryable"]), ("failed", "unknown", True))
        rev = {"expected_revision": failed["revision"]}
        self.expect(self.editor.call("POST", url + "/retry", rev, key=uuid4().hex), 403, "ROLE_FORBIDDEN")
        self.expect(self.owner.call("POST", url + "/retry", rev, csrf=False, key=uuid4().hex), 403, "CSRF_INVALID")
        self.expect(self.owner.call("POST", url + "/retry", {"expected_revision": rev["expected_revision"] - 1},
                                    key=uuid4().hex), 409, "REVISION_CONFLICT")
        self.assert_effect(request, 23, 1)
        cancel_url, _, _ = self.awaiting()
        stop = Event()
        with ThreadPoolExecutor(1) as pool:
            def dispatch():
                while not stop.is_set():
                    self.worker.tick()
                    stop.wait(0.08)

            background = pool.submit(dispatch)
            try:
                env = {key: value for key, value in os.environ.items() if key != SECRET_REF}
                process = subprocess.run(
                    [native_tool("node"), "frontend/e2e/recovery.js"], cwd=ROOT, env=env,
                    input=json.dumps({
                        "origin": f"http://{HOST}:{self.api_port}", "email": self.owner_email, "password": self.owner_password,
                        "retryPath": "/workspaces" + url.removeprefix("/tenants"),
                        "cancelPath": "/workspaces" + cancel_url.removeprefix("/tenants"),
                    }), capture_output=True, encoding="utf-8", errors="replace", timeout=45,
                )
            finally:
                stop.set()
                background.result(timeout=10)
        # Browser diagnostics can include form values; keep subprocess output private.
        stage = process.stderr.strip()
        diagnostic = stage if stage in {"sign-in", "retry", "cancel"} else "browser startup or teardown"
        self.assertEqual(process.returncode, 0, "O06 Playwright recovery failed during " + diagnostic)
        self.assertEqual(self.request(cancel_url)["status"], "cancelled")
        self.assert_effect(self.request(cancel_url), 23, 0)
        terminal = self.request(url)
        self.assertEqual(self.delivery(url)["logical_event_id"], request["logical_event_id"])
        self.assertEqual((terminal["status"], terminal["payload_sha256"]), ("succeeded", request["payload_sha256"]))
        self.assert_effect(request, 23, 1)
        self.assertEqual(self.attempts(request), [
            (1, None, "TRANSPORT_OUTCOME_UNKNOWN", "failed", True),
            (2, 401, "RECEIVER_REJECTED", "failed", True),
            (3, 200, None, "succeeded", True),
        ])

