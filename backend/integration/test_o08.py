"""O08 acceptance over loopback HTTP and disposable PostgreSQL schemas."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import csv
from datetime import datetime
from http.client import HTTPConnection
from io import StringIO
import json
import os
from secrets import token_urlsafe
import subprocess
from threading import Event, Thread
from time import monotonic
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

from backend.app.activity import REPLAY_LIMIT
from backend.app.db import run
from backend.app.exports import expire_exports
from backend.app.migrations import upgrade
from backend.app.native import HOST, ROOT, local_settings, native_tool
from backend.app.workflow_values import SECRET_REF, bind_tenant, event
from backend.integration.test_o07 import PublicationFixture
from scripts.project import configured_logins


@contextmanager
def response_for(browser, path, cursor=None):
    headers = {"Cookie": browser.cookie_header}
    if cursor is not None:
        headers["Last-Event-ID"] = str(cursor)
    client = HTTPConnection(HOST, browser.port, timeout=5)
    try:
        client.request("GET", "/api/v1" + path, headers=headers)
        with client.getresponse() as reply:
            yield reply
    finally:
        client.close()


def frame(reply):
    fields = {}
    while line := reply.readline():
        if line == b"\n":
            if fields.get("event"):
                return fields["event"], fields.get("id"), json.loads(fields["data"])
            fields.clear()
        elif not line.startswith(b":"):
            key, _, value = line.decode().partition(":")
            fields[key] = value.strip()
    raise AssertionError("Event stream ended before the expected frame")


class LiveActivityGate(PublicationFixture, unittest.TestCase):
    schema_prefix = "opsledger_o08_"

    def foreign(self):
        actor, _, _ = self.register("o08-foreign")
        tenant, path = self.workspace(actor)
        item, _, workflow = self.setup_workflow(actor, path)
        version = self.mutate(actor, path + f"/workflows/{workflow['id']}/publish", {"expected_revision": 1})
        request_id = self.submit(version, "Synthetic matching marker", browser=actor, path=path, sku=item["sku"])
        return actor, tenant, path, request_id

    def test_replay_resync_and_live_revocation_are_tenant_scoped(self):
        version = self.publish()
        request_id = self.submit(version, "Initial synthetic request")
        url = self.path + "/events"
        with response_for(self.viewer, url) as reply:
            self.assertEqual(reply.status, 200)
            self.assertIn("text/event-stream", reply.headers["Content-Type"])
            kind, first_id, payload = frame(reply)
            self.assertEqual((kind, payload), ("ready", {}))
        foreign, _, foreign_path, _ = self.foreign()
        with response_for(foreign, foreign_path + "/events") as reply:
            _, foreign_id, _ = frame(reply)
        self.expect(foreign.call("GET", url), 404, "TENANT_NOT_FOUND")
        local = self.submit(version, "Recovery synthetic request")
        with response_for(self.viewer, url, first_id) as reply:
            kind, local_id, payload = frame(reply)
            self.assertEqual((kind, payload), ("change", {"topic": "request.submitted", "request_id": local}))
            self.assertGreater(int(local_id), int(foreign_id))
            self.assertEqual(frame(reply)[0], "ready")
            self.mutate(self.editor, self.path + f"/requests/{local}/cancel", {"expected_revision": 1}, 200)
            self.assertEqual(frame(reply)[2], {"topic": "request.cancelled", "request_id": local})
        with response_for(self.viewer, url, foreign_id) as reply:
            self.assertEqual(frame(reply)[0], "resync_required")
        self.expect(self.viewer.call("GET", url + "?after=-1"), 422, "INVALID_EVENT_CURSOR")
        with response_for(self.viewer, url + "?after=" + str(foreign_id), local_id) as reply:
            kind, cancel_id, payload = frame(reply)
            self.assertEqual((kind, payload["topic"]), ("change", "request.cancelled"))
            self.assertEqual(frame(reply), ("ready", cancel_id, {}))
        with response_for(self.viewer, url + "?after=" + cancel_id) as reply:
            self.assertEqual(frame(reply), ("ready", cancel_id, {}))
        with self.db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            run(connection, """
                INSERT INTO tenant_events (tenant_id, topic, payload)
                SELECT :tenant, 'request.submitted', jsonb_build_object('request_id', CAST(:request AS text))
                FROM generate_series(1, :size)
            """, tenant=self.tenant, request=request_id, size=REPLAY_LIMIT + 1)
        with response_for(self.viewer, url, first_id) as reply:
            kind, watermark, payload = frame(reply)
            self.assertEqual((kind, payload), ("resync_required", {}))
            self.assertGreater(int(watermark), int(local_id))
            current = self.expect(self.viewer.call("GET", self.path + f"/requests/{local}"), 200)
            self.assertEqual(current["status"], "cancelled")
            user = self.expect(self.viewer.call("GET", "/me"), 200)["user"]["id"]
            started = monotonic()
            self.expect(self.owner.call("PATCH", self.path + f"/memberships/{user}",
                                        {"role": "viewer", "active": False}, key=uuid4().hex), 200)
            self.assertEqual(frame(reply), ("access_ended", None, {"status": 404}))
            self.assertLess(monotonic() - started, 3)
        with response_for(self.owner, url) as reply:
            self.assertEqual(frame(reply)[0], "ready")
            self.expect(self.owner.call("POST", "/auth/logout"), 204)
            self.assertEqual(frame(reply), ("access_ended", None, {"status": 401}))

    def test_concurrent_commits_cannot_skip_a_lower_event_id(self):
        url = self.path + "/events"
        first_request, second_request = uuid4(), uuid4()
        inserting = Event()

        def second():
            with self.db.transaction() as connection:
                bind_tenant(connection, self.tenant)
                inserting.set()
                event(connection, self.tenant, second_request, "request.submitted")

        with response_for(self.viewer, url) as reply, ThreadPoolExecutor(1) as pool:
            _, previous, _ = frame(reply)
            with self.db.transaction() as connection:
                bind_tenant(connection, self.tenant)
                event(connection, self.tenant, first_request, "request.submitted")
                pending = pool.submit(second)
                self.assertTrue(inserting.wait(2))
                with self.db.transaction() as observer:
                    bind_tenant(observer, self.tenant)
                    self.assertEqual(run(observer, """
                        SELECT count(*) FROM tenant_events WHERE tenant_id = :tenant
                    """, tenant=self.tenant).scalar_one(), 0)
                self.assertFalse(pending.done())
            pending.result(timeout=5)
            events = [frame(reply), frame(reply)]
            ids = [int(entry[1]) for entry in events]
            self.assertLess(int(previous), ids[0])
            self.assertLess(ids[0], ids[1])
            self.assertEqual([entry[2]["request_id"] for entry in events], list(map(str, (first_request, second_request))))

    def decide(self, request_id):
        query = urlencode({"request_id": request_id})
        approval = self.expect(self.owner.call("GET", self.path + "/approvals?" + query), 200)["items"][0]
        self.mutate(self.owner, self.path + f"/approvals/{approval['id']}/decision", {
            "decision": "reject", "note": "Synthetic private decision note",
            **{key: approval[key] for key in ("workflow_version_id", "payload_sha256")},
            "expected_revision": approval["revision"],
        }, 200)

    def csv_for(self, browser, path, receipt):
        with response_for(browser, path + f"/exports/{receipt['resource_id']}/download") as reply:
            self.assertEqual(reply.status, 200)
            self.assertEqual(reply.headers["Cache-Control"], "no-store")
            self.assertIn("attachment;", reply.headers["Content-Disposition"])
            self.assertIn("text/csv", reply.headers["Content-Type"])
            return list(csv.DictReader(StringIO(reply.read().decode("utf-8"), newline="")))

    def test_private_inbox_and_filtered_immutable_exports(self):
        version = self.publish()
        dangerous = '  =Synthetic matching marker, "quoted"\nsecond line'
        first = self.mutate(self.editor, self.path + "/requests", {"workflow_version_id": version["id"],
            "payload": {"sku": self.item["sku"], "delta": -3, "reason": dangerous}}, 202)["resource_id"]
        second = self.submit(version, "Synthetic matching marker repeated")
        self.submit(version, "Unrelated synthetic records")
        foreign, foreign_tenant, foreign_path, _ = self.foreign()
        worker = self.make_worker()
        while worker.tick():
            pass
        self.decide(first)
        self.decide(second)

        url = self.path + "/notifications"
        inbox = self.expect(self.editor.call("GET", url + "?limit=1"), 200)
        self.assertEqual(inbox["unread_count"], 2)
        other = self.expect(self.editor.call("GET", url + "?cursor=" + inbox["next_cursor"]), 200)
        self.assertEqual({inbox["items"][0]["resource_id"], other["items"][0]["resource_id"]}, {first, second})
        self.assertEqual(self.expect(self.owner.call("GET", url), 200)["items"], [])
        reading = url + "/" + inbox["items"][0]["id"] + "/read"
        self.expect(self.owner.call("POST", reading, key=uuid4().hex), 404, "NOTIFICATION_NOT_FOUND")
        self.expect(foreign.call("POST", reading, key=uuid4().hex), 404, "TENANT_NOT_FOUND")
        self.expect(self.editor.call("POST", reading, csrf=False, key=uuid4().hex), 403, "CSRF_INVALID")
        read = self.mutate(self.editor, reading, None, 200)
        self.assertIsNotNone(read["read_at"])
        self.assertEqual(self.mutate(self.editor.copy(), reading, None, 200), read)
        reloaded = self.expect(self.editor.copy().call("GET", url), 200)
        self.assertEqual(reloaded["items"][0], read)
        self.assertEqual(reloaded["unread_count"], 1)
        with self.db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            self.assertEqual(run(connection, "SELECT count(*) FROM notifications").scalar_one(), 0)

        oldest = self.expect(self.viewer.call("GET", self.path + f"/requests/{first}"), 200)["created_at"]
        filters = {"q": "matching marker", "workflow_version_id": version["id"], "status": "rejected",
                   "submitted_by": self.editor_id, "created_from": oldest}
        queue_url = self.path + "/requests?" + urlencode({**filters, "limit": 1})
        queue = self.expect(self.viewer.call("GET", queue_url), 200)
        later = self.expect(self.viewer.call("GET", queue_url + "&cursor=" + queue["next_cursor"]), 200)
        export_url = self.path + "/exports"
        data = {"kind": "requests", **filters}
        self.expect(self.viewer.call("POST", export_url, data, csrf=False, key=uuid4().hex), 403, "CSRF_INVALID")
        key = uuid4().hex
        receipt = self.mutate(self.viewer, export_url, data, 202, key=key)
        self.assertEqual(self.mutate(self.viewer, export_url, data, 202, key=key), receipt)
        self.expect(self.viewer.call("POST", export_url, {**data, "q": "other"}, key=key), 409)
        self.expect(foreign.call("POST", export_url, data, key=uuid4().hex), 404, "TENANT_NOT_FOUND")
        download = "/exports/" + receipt["resource_id"] + "/download"
        with response_for(self.viewer, self.path + download) as reply:
            self.assertEqual(reply.status, 404)
        audit_filters = {"created_from": oldest}
        audits = self.expect(self.viewer.call("GET", self.path + "/audit-events?" + urlencode(audit_filters)), 200)["items"]
        audit_receipt = self.mutate(self.viewer, export_url, {"kind": "audit", **audit_filters}, 202)
        while worker.tick():
            pass
        rows = self.csv_for(self.viewer, self.path, receipt)
        self.assertEqual([row["id"] for row in rows], [row["id"] for row in queue["items"] + later["items"]])
        record = next(row for row in rows if row["id"] == first)
        self.assertEqual((record["reason"], record["delta"], record["workflow_version_id"]),
                         ("'" + dangerous, "-3", version["id"]))
        self.assertEqual(datetime.fromisoformat(record["created_at"]), datetime.fromisoformat(oldest))
        audit_rows = self.csv_for(self.viewer, self.path, audit_receipt)
        self.assertEqual([row["id"] for row in audit_rows], [row["id"] for row in audits])
        self.assertEqual({row["workflow_version_id"] for row in audit_rows if row["resource_kind"] == "request"},
                         {version["id"]})
        self.assertNotIn("Synthetic private decision note", str(audit_rows))
        for browser, path in ((self.owner, self.path), (foreign, self.path), (foreign, foreign_path)):
            with response_for(browser, path + download) as reply:
                self.assertEqual(reply.status, 404)
            self.expect(browser.call("GET", path + "/jobs/" + receipt["job_id"]), 404)
        new_match = self.submit(version, "New synthetic matching marker")
        while worker.tick():
            pass
        self.decide(new_match)
        live_queue = self.expect(self.viewer.call("GET", self.path + "/requests?" + urlencode(filters)), 200)
        self.assertEqual(live_queue["items"][0]["id"], new_match)
        self.assertEqual(self.csv_for(self.viewer, self.path, receipt), rows)
        with self.db.transaction() as connection:
            bind_tenant(connection, foreign_tenant)
            self.assertFalse(run(connection, "SELECT EXISTS (SELECT FROM ops_export_artifacts)").scalar_one())
        with self.migration_db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            run(connection, """
                UPDATE ops_export_artifacts SET expires_at = now()
                WHERE tenant_id = :tenant AND file_id = :id
            """, tenant=self.tenant, id=UUID(receipt["resource_id"]))
        with response_for(self.viewer, self.path + download) as reply:
            self.assertEqual(reply.status, 404)
        expire_exports(self.db, self.tenant)
        with self.db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            status = run(connection, "SELECT status FROM stored_files WHERE id = :id",
                         id=UUID(receipt["resource_id"])).scalar_one()
            self.assertEqual(status, "deleted")
        self.assertEqual(len(self.csv_for(self.viewer, self.path, audit_receipt)), len(audit_rows))
        viewer_id = self.expect(self.viewer.call("GET", "/me"), 200)["user"]["id"]
        self.expect(self.owner.call("PATCH", self.path + f"/memberships/{viewer_id}",
                                    {"role": "viewer", "active": False}, key=uuid4().hex), 200)
        with response_for(self.viewer, self.path + f"/exports/{audit_receipt['resource_id']}/download") as reply:
            self.assertEqual(reply.status, 404)

    def test_export_job_fences_stale_leases_and_fails_closed(self):
        version = self.publish()
        self.submit(version, "Synthetic export limit")
        self.submit(version, "Second synthetic export row")
        worker = self.make_worker()
        while worker.tick():
            pass

        def queue():
            return UUID(self.mutate(self.viewer, self.path + "/exports", {"kind": "requests"}, 202)["job_id"])

        def status(job):
            return self.expect(self.viewer.call("GET", self.path + f"/jobs/{job}"), 200)

        limited = queue()
        with patch("backend.app.exports.MAX_ROWS", 1):
            self.assertTrue(worker.tick())
        limited_job = status(limited)
        self.assertEqual((limited_job["status"], limited_job["error_code"]), ("failed", "EXPORT_TOO_LARGE"))
        large = queue()
        with patch("backend.app.exports.MAX_BYTES", 1):
            self.assertTrue(worker.tick())
        large_job = status(large)
        self.assertEqual((large_job["status"], large_job["error_code"]), ("failed", "EXPORT_TOO_LARGE"))
        requeued = queue()
        first = worker.claim(self.tenant)
        self.assertEqual(first["id"], requeued)
        with self.db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            run(connection, "UPDATE job_runs SET lease_expires_at = now() WHERE id = :id", id=requeued)
        current = worker.claim(self.tenant)
        self.assertNotEqual(current["lease_token"], first["lease_token"])
        worker.generate_export(first)
        self.assertEqual(status(requeued)["status"], "running")
        worker.generate_export(current)
        self.assertEqual(status(requeued)["status"], "succeeded")
        self.assertEqual(len(self.csv_for(self.viewer, self.path, {"resource_id": requeued})), 2)

        revoked = queue()
        viewer_id = self.expect(self.viewer.call("GET", "/me"), 200)["user"]["id"]
        self.expect(self.owner.call("PATCH", self.path + f"/memberships/{viewer_id}",
                                    {"role": "viewer", "active": False}, key=uuid4().hex), 200)
        self.assertTrue(worker.tick())
        with self.db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            result = run(connection, "SELECT status, error_code FROM job_runs WHERE id = :id", id=revoked).one()
            self.assertEqual(result, ("failed", "EXPORT_ACCESS_ENDED"))
            published = run(connection, "SELECT file_id FROM ops_export_artifacts").scalars().all()
            self.assertEqual(published, [requeued])

    def test_playwright_fallback_resync_inbox_and_download(self):
        password = token_urlsafe(24)
        editor, _, email = self.register("o08-browser-editor", password=password)
        self.mutate(self.owner, self.path + "/memberships", {"email": email, "role": "editor"})
        version = self.publish()
        request_ids = [
            self.submit(version, "Synthetic browser export match", browser=editor),
            self.submit(version, "Synthetic browser exclusion", browser=editor),
        ]
        worker = self.make_worker()
        while worker.tick():
            pass
        approvals = self.expect(self.owner.call("GET", self.path + "/approvals"), 200)["items"]
        pending = {row["request_id"]: row for row in approvals}
        stop = Event()
        failures = []

        def work():
            try:
                while not stop.wait(0.2):
                    worker.tick()
            except Exception as error:
                failures.append(type(error).__name__)

        thread = Thread(target=work, daemon=True)
        thread.start()
        try:
            process = subprocess.run([native_tool("node"), "frontend/e2e/live-activity.js"], cwd=ROOT,
                env={key: val for key, val in os.environ.items() if key != SECRET_REF},
                input=json.dumps({"origin": f"http://{HOST}:{self.api_port}", "tenant": str(self.tenant),
                    "owner": {"email": self.owner_email, "password": self.owner_password},
                    "editor": {"email": email, "password": password}, "requests": request_ids,
                    "approvals": [pending[id] for id in request_ids]}),
                capture_output=True, encoding="utf-8", errors="replace", timeout=55)
        finally:
            stop.set()
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertFalse(failures, ", ".join(failures))
        if process.returncode:
            self.fail("O08 browser failed at " + process.stderr.strip().partition("\n")[0][:180])


class LiveActivityUpgrade(PublicationFixture, unittest.TestCase):
    schema_prefix = "opsledger_o08_upgrade_"
    migration_target = "0005_queue_history"

    def test_upgrade_preserves_existing_event_ids_and_inbox_rows(self):
        version = self.publish()
        request = self.submit(version, "Existing synthetic history")
        with self.db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            original = run(connection, "SELECT max(id) FROM tenant_events WHERE tenant_id = :tenant",
                           tenant=self.tenant).scalar_one()
            run(connection, """
                INSERT INTO notifications(tenant_id, user_id, topic, resource_kind, resource_id, read_at)
                VALUES (:tenant, :actor, 'approval.rejected', 'request', :request, now())
            """, tenant=self.tenant, actor=UUID(self.editor_id), request=UUID(request))
        role = configured_logins(local_settings())["DATABASE_URL"].role
        upgrade(self.migration_db, role)
        inbox = self.expect(self.editor.call("GET", self.path + "/notifications"), 200)
        self.assertEqual((inbox["unread_count"], inbox["items"][0]["resource_id"]), (0, request))
        self.assertIsNotNone(inbox["items"][0]["read_at"])
        new_request = self.submit(version, "New synthetic history")
        with response_for(self.editor, self.path + "/events", original) as reply:
            kind, cursor, payload = frame(reply)
            self.assertEqual((kind, payload["request_id"]), ("change", new_request))
            self.assertGreater(int(cursor), original)
