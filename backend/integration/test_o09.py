"""Operational reporting and responsive journeys using synthetic disposable schemas."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import os
import subprocess
from threading import Event
import unittest
from uuid import UUID

from backend.app.db import run
from backend.app.native import HOST, ROOT, native_tool
from backend.app.worker import TransportResult
from backend.app.workflow_values import SECRET_REF, bind_tenant
from backend.integration.test_o07 import PublicationFixture


class ReportsGate(PublicationFixture, unittest.TestCase):
    schema_prefix = "opsledger_o09_"

    def report(self, window="7d", actor=None, path=None):
        return self.expect((actor or self.viewer).call("GET", (path or self.path) + f"/metrics?window={window}"), 200)

    def approve(self, request, worker):
        self.assertTrue(worker.tick())
        pending = self.expect(self.owner.call("GET", self.path + "/approvals?request_id=" + request), 200)["items"][0]
        self.mutate(self.owner, self.path + f"/approvals/{pending['id']}/decision", {
            "decision": "approve", "expected_revision": pending["revision"],
            "payload_sha256": pending["payload_sha256"], "workflow_version_id": pending["workflow_version_id"],
        }, 200)

    def test_live_report_denominators_windows_and_runtime_authorization(self):
        outsider, _, _ = self.register("o09-outsider")
        _, other = self.workspace(outsider)
        empty = self.report()
        self.assertEqual(empty["retry_distribution"], {"zero": 0, "one": 0, "multiple": 0})
        for metric in ("request_count", "queued_requests", "pending_approvals", "dead_letters", "completed_attempts"):
            self.assertEqual(empty[metric], 0, metric)
        for metric in ("delivery_success_rate", "delivery_failure_rate", "delivery_p95_ms", "oldest_queued_age_seconds"):
            self.assertIsNone(empty[metric], metric)
        self.expect(self.viewer.call("GET", self.path + "/metrics?window=365d"), 422, "VALIDATION_FAILED")
        self.expect(outsider.call("GET", self.path + "/metrics"), 404, "TENANT_NOT_FOUND")

        version, worker = self.publish(), self.make_worker()
        recent = self.submit(version, "Synthetic recent acknowledged request")
        self.approve(recent, worker)
        self.assertTrue(worker.tick())
        prior = self.submit(version, "Synthetic older acknowledged request")
        self.approve(prior, worker)
        self.assertTrue(worker.tick())
        refusal = self.submit(version, "Synthetic refusal and no inventory effect")
        self.approve(refusal, worker)
        self.assertTrue(self.make_worker(key=b"synthetic-incorrect-receiver-key").tick())
        unknown = self.submit(version, "Synthetic unknown outcome and dead letter")
        self.approve(unknown, worker)
        with self.migration_db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            run(connection, """
                UPDATE job_runs SET max_attempts = 1 WHERE tenant_id = :tenant AND id = (
                    SELECT active_job_id FROM ops_requests WHERE tenant_id = :tenant AND id = :request
                )
            """, tenant=self.tenant, request=UUID(unknown))
        worker.transport = lambda *_: TransportResult("unknown", code="TRANSPORT_OUTCOME_UNKNOWN", retry=True)
        self.assertTrue(worker.tick())
        self.submit(version, "Synthetic pending approval snapshot")
        self.assertTrue(worker.tick())
        queued = self.submit(version, "Synthetic aged backlog request")
        with self.migration_db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            for request, days, millis in ((recent, 0, 10), (prior, 2, 30)):
                run(connection, """
                    UPDATE ops_delivery_attempts a SET finished_at = now() - make_interval(days => :days),
                        started_at = now() - make_interval(days => :days) - :millis * interval '1 millisecond'
                    FROM ops_deliveries d WHERE a.tenant_id = :tenant AND d.tenant_id = a.tenant_id
                      AND d.id = a.delivery_id AND d.request_id = :request
                """, tenant=self.tenant, request=UUID(request), days=days, millis=millis)
            run(connection, """
                UPDATE ops_delivery_attempts a SET started_at = now() - interval '25 hours'
                FROM ops_deliveries d WHERE a.tenant_id = :tenant AND d.tenant_id = a.tenant_id
                  AND d.id = a.delivery_id AND d.request_id = :request
            """, tenant=self.tenant, request=UUID(refusal))
            run(connection, """
                UPDATE ops_requests SET created_at = now() - CASE WHEN id = :queued
                    THEN interval '45 days' ELSE interval '2 days' END
                WHERE tenant_id = :tenant AND id IN (:queued, :prior)
            """, tenant=self.tenant, queued=UUID(queued), prior=UUID(prior))

        for window, hours, requests, completed, acknowledgments, p95 in (
            ("24h", 24, 4, 3, 1, 10), ("7d", 168, 5, 4, 2, 29), ("30d", 720, 5, 4, 2, 29),
        ):
            with self.subTest(window=window):
                actual = self.report(window)
                self.assertEqual(datetime.fromisoformat(actual["window_end"]) - datetime.fromisoformat(actual["window_start"]),
                                 timedelta(hours=hours))
                self.assertEqual((actual["request_count"], actual["completed_attempts"], actual["acknowledged_attempts"]),
                                 (requests, completed, acknowledgments))
                self.assertEqual((actual["pending_approvals"], actual["queued_requests"], actual["dead_letters"]), (1, 1, 1))
                self.assertGreaterEqual(actual["oldest_queued_age_seconds"], 45 * 86400)
                self.assertEqual((actual["failed_attempts"], actual["unknown_attempts"]), (1, 1))
                # The refusal was finalized within 24 hours but started earlier.
                dispatches = completed - 1 if window == "24h" else completed
                self.assertEqual(actual["retry_distribution"], {"zero": dispatches, "one": 0, "multiple": 0})
                self.assertAlmostEqual(actual["delivery_p95_ms"], p95)
                self.assertAlmostEqual(actual["delivery_success_rate"], acknowledgments / completed)
                self.assertAlmostEqual(actual["delivery_failure_rate"], 1 / completed)
        self.assertEqual(self.report(actor=outsider, path=other)["completed_attempts"], 0)
        delivery = self.expect(self.viewer.call("GET", self.path + f"/requests/{recent}/delivery"), 200)
        attempts = self.path + f"/deliveries/{delivery['id']}/attempts"
        result = self.expect(self.viewer.call("GET", attempts), 200)
        self.assertEqual([row["http_status"] for row in result["items"]], [200])
        self.expect(outsider.call("GET", attempts), 404, "TENANT_NOT_FOUND")
        self.expect(outsider.call("GET", attempts.replace(self.path, other)), 404, "DELIVERY_NOT_FOUND")

    def test_open_attempt_lease_and_finalized_outcomes_are_distinct(self):
        worker = self.make_worker()
        request = self.submit(self.publish(), "Synthetic delivery with a held lease")
        self.approve(request, worker)
        job = worker.claim(self.tenant)
        endpoint, event_id, body, attempt_id, signing = worker.prepare_delivery(job)
        delivery = self.expect(self.viewer.call("GET", self.path + f"/requests/{request}/delivery"), 200)
        attempts = self.path + f"/deliveries/{delivery['id']}/attempts"
        active = self.expect(self.viewer.call("GET", attempts), 200)["items"][0]
        self.assertIsNone(active["finished_at"])
        self.assertEqual(datetime.fromisoformat(active["lease_expires_at"]), job["lease_expires_at"])
        report = self.report("24h")
        self.assertEqual(report["retry_distribution"], {"zero": 1, "one": 0, "multiple": 0})
        self.assertEqual(report["completed_attempts"], 0)
        self.assertIsNone(report["delivery_success_rate"])
        self.assertIsNone(report["delivery_failure_rate"])
        self.assertIsNone(report["delivery_p95_ms"])

        result = worker.transport(endpoint, signing, self.tenant, event_id, body)
        self.assertTrue(worker.complete_delivery(job, attempt_id, result))
        finished = self.expect(self.viewer.call("GET", attempts), 200)["items"][0]
        self.assertEqual(finished["id"], active["id"])
        self.assertIsNotNone(finished["finished_at"])
        self.assertIsNone(finished["lease_expires_at"])
        self.assertEqual(finished["http_status"], 200)
        report = self.report("24h")
        self.assertEqual(report["completed_attempts"], 1)
        self.assertEqual(report["delivery_success_rate"], 1)

    def test_playwright_each_width_completes_the_four_journeys(self):
        fixtures = []
        editor_email = self.expect(self.editor.call("GET", "/me"), 200)["user"]["email"]
        for width in (390, 768, 1440, 1920):
            tenant, path = self.workspace(self.owner)
            self.mutate(self.owner, path + "/memberships", {
                "email": editor_email, "role": "editor",
            })
            item, _, workflow = self.setup_workflow(self.owner, path)
            self.mutate(self.owner, path + f"/workflows/{workflow['id']}/publish", {"expected_revision": 1})
            fixtures.append({"width": width, "tenant": str(tenant), "sku": item["sku"]})

        worker = self.make_worker()
        real_transport = worker.transport
        sent = {}

        def lost_ack_then_refusal(endpoint, key, tenant, event_id, body):
            attempt = sent[event_id] = sent.get(event_id, 0) + 1
            if attempt == 2:
                return real_transport(endpoint, b"synthetic-incorrect-receiver-key", tenant, event_id, body)
            receipt = real_transport(endpoint, key, tenant, event_id, body)
            if attempt == 1:
                self.assertEqual(receipt.status, "acknowledged")
                # Discard the first acknowledgment only after the real receiver committed.
                return TransportResult("unknown", code="TRANSPORT_OUTCOME_UNKNOWN", retry=True)
            return receipt

        worker.transport = lost_ack_then_refusal
        stop = Event()
        with ThreadPoolExecutor(1) as pool:
            def work():
                while not stop.is_set():
                    worker.tick()
                    stop.wait(0.08)

            background = pool.submit(work)
            try:
                process = subprocess.run([native_tool("node"), "frontend/e2e/reports-journeys.js"], cwd=ROOT,
                    env={name: value for name, value in os.environ.items() if name != SECRET_REF},
                    input=json.dumps({"fixtures": fixtures, "origin": f"http://{HOST}:{self.api_port}",
                        "editor": self.editor.cookies["opsledger_session"],
                        "owner": self.owner.cookies["opsledger_session"]}),
                    capture_output=True, encoding="utf-8", errors="replace", timeout=200)
            finally:
                stop.set()
                background.result(timeout=10)
        diagnostic = process.stderr.strip().splitlines()[:1]
        self.assertEqual(process.returncode, 0, "O09 browser: " + " ".join(diagnostic)[:230])
        browser_proof = json.loads(process.stdout)
        self.assertEqual(browser_proof["widths"], [390, 768, 1440, 1920])
        print("O09_BROWSER=" + json.dumps(browser_proof))
        self.assertEqual(sorted(sent.values()), [3, 3, 3, 3])
        for fixture in fixtures:
            path = "/tenants/" + fixture["tenant"]
            result = self.report("24h", self.editor, path)
            self.assertEqual((result["request_count"], result["completed_attempts"], result["retry_count"]), (2, 3, 2))
            self.assertEqual((result["acknowledged_attempts"], result["failed_attempts"], result["unknown_attempts"]), (1, 1, 1))
            self.assertEqual(result["retry_distribution"], {"zero": 0, "one": 0, "multiple": 1})
            tenant = UUID(fixture["tenant"])
            with self.migration_db.transaction() as connection:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                bind_tenant(connection, tenant)
                effect = run(connection, """
                    SELECT i.units, count(a.id), count(DISTINCT a.receipt_id)
                    FROM ops_inventory_items i JOIN ops_inventory_adjustments a
                      ON a.tenant_id = i.tenant_id AND a.item_id = i.id
                    WHERE i.tenant_id = :tenant AND a.receipt_id IS NOT NULL GROUP BY i.id
                """, tenant=tenant).one()
                self.assertEqual(effect, (23, 1, 1))
