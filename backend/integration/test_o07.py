"""O07 queue and publication verification with synthetic disposable schemas."""

from datetime import UTC, datetime, timedelta
import json
import os
import subprocess
import unittest
from secrets import token_urlsafe
from urllib.parse import urlencode
from uuid import UUID, uuid4

from fastapi.encoders import jsonable_encoder
from sqlalchemy.exc import DBAPIError

from backend.app.canonical import canonical_sha256
from backend.app.db import run
from backend.app.migrations import check_runtime_access, upgrade
from backend.app.native import HOST, ROOT, native_tool
from backend.app.workflow_values import CONTRACT, DESTINATION_TEMPLATE, KEY_VERSION, SECRET_REF, bind_tenant, json_value
from backend.integration.test_o04 import WorkflowFixture


class PublicationFixture(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.owner_password = token_urlsafe(24)
        self.owner, self.owner_id, self.owner_email = self.register("o07-owner", password=self.owner_password)
        self.editor, self.editor_id, editor_email = self.register("o07-editor")
        self.viewer_password = token_urlsafe(24)
        self.viewer, _, self.viewer_email = self.register("o07-viewer", password=self.viewer_password)
        self.tenant, self.path = self.workspace(self.owner)
        self.mutate(self.owner, self.path + "/memberships", {"email": editor_email, "role": "editor"})
        self.mutate(self.owner, self.path + "/memberships", {"email": self.viewer_email, "role": "viewer"})
        self.item, self.target, self.workflow = self.setup_workflow(self.owner, self.path)

    def workspace(self, owner):
        tenant = UUID(self.mutate(owner, "/tenants", {"name": "O07 synthetic workspace"})["id"])
        return tenant, f"/tenants/{tenant}"

    def target_at(self, owner, path, name):
        return self.mutate(owner, path + "/destinations", {
            "name": name, "endpoint_url": DESTINATION_TEMPLATE, "secret_ref": SECRET_REF,
        })

    def setup_workflow(self, owner, path):
        item = self.mutate(owner, path + "/inventory", {
            "sku": "O07-PART", "name": "Synthetic inventory item", "initial_units": 20,
        })
        target = self.target_at(owner, path, "Original receiver")
        workflow = self.mutate(owner, path + "/workflows", {
            "name": "Original workflow", "description": "Synthetic original rules", "definition": {
                "contract_version": CONTRACT, "maximum_absolute_delta": 10, "minimum_reason_length": 10,
                "destination_id": target["id"], "two_person_approval": True,
            },
        })
        return item, target, workflow

    def publish(self):
        return self.mutate(self.owner, self.path + f"/workflows/{self.workflow['id']}/publish", {"expected_revision": 1})

    def submit(self, version, reason, *, browser=None, path=None, sku=None):
        return self.mutate(browser or self.editor, (path or self.path) + "/requests", {
            "workflow_version_id": version["id"],
            "payload": {"sku": sku or self.item["sku"], "delta": 7, "reason": reason},
        }, 202)["resource_id"]


class QueueAndHistoryGate(PublicationFixture, unittest.TestCase):
    schema_prefix = "opsledger_o07_"

    def test_destination_and_workflow_edits_preserve_pending_request_and_delivery(self):
        old = self.publish()
        request_id = self.submit(old, "Original synthetic reason")
        request_url = self.path + "/requests/" + request_id
        before = self.expect(self.viewer.call("GET", request_url), 200)
        target_url = self.path + "/destinations/" + self.target["id"]
        edit = {"name": "Disabled receiver", "enabled": False, "expected_revision": 1}
        self.expect(self.viewer.call("PATCH", target_url, edit, key=uuid4().hex), 403)
        self.expect(self.owner.call("PATCH", target_url, edit, csrf=False, key=uuid4().hex), 403)
        key = uuid4().hex
        changed = self.expect(self.owner.call("PATCH", target_url, edit, key=key), 200)
        self.assertEqual((changed["name"], changed["enabled"], changed["revision"]), ("Disabled receiver", False, 2))
        self.assertEqual(self.expect(self.owner.call("PATCH", target_url, edit, key=key), 200), changed)
        self.expect(self.owner.call("PATCH", target_url, edit, key=uuid4().hex), 409, "REVISION_CONFLICT")

        workflow_url = self.path + "/workflows/" + self.workflow["id"]
        self.expect(self.owner.call("POST", workflow_url + "/publish", {"expected_revision": 2}, key=uuid4().hex),
                    422, "DESTINATION_UNAVAILABLE")
        replacement = self.target_at(self.owner, self.path, "Replacement receiver")
        replacement = self.expect(self.owner.call("PATCH", self.path + "/destinations/" + replacement["id"],
            {"name": "New receiver", "enabled": True, "expected_revision": 1}, key=uuid4().hex), 200)
        new_draft = {
            "name": "New workflow", "description": "Changed future rules",
            "definition": {**old["definition"], "maximum_absolute_delta": 2, "destination_id": replacement["id"]},
        }
        saved = self.expect(self.owner.call("PUT", workflow_url + "/draft",
            {"expected_revision": 2, "workflow": new_draft}, key=uuid4().hex), 200)
        new = self.mutate(self.owner, workflow_url + "/publish", {"expected_revision": saved["draft_revision"]})
        self.assertEqual((new["definition"]["maximum_absolute_delta"], new["destination_id"], new["destination_revision"]),
                         (2, replacement["id"], 2))

        versions = workflow_url + "/versions?limit=1"
        first = self.expect(self.viewer.call("GET", versions), 200)
        self.assertEqual(first["items"], [new])
        second = self.expect(self.viewer.call("GET", versions + "&cursor=" + first["next_cursor"]), 200)
        self.assertEqual(second, {"items": [old], "next_cursor": None})
        self.assertEqual((old["workflow_name_snapshot"], old["destination_name_snapshot"], old["destination_revision"]),
                         ("Original workflow", "Original receiver", 1))
        self.assertEqual(self.expect(self.viewer.call("GET", request_url), 200), before)

        outsider, _, _ = self.register("o07-outsider")
        _, other_path = self.workspace(outsider)
        self.expect(outsider.call("GET", versions), 404)
        self.expect(outsider.call("PATCH", target_url.replace(self.path, other_path), edit, key=uuid4().hex),
                    404, "DESTINATION_NOT_FOUND")
        payload = before["payload"]
        self.expect(self.editor.call("POST", self.path + "/requests",
            {"payload": payload, "workflow_version_id": old["id"]}, key=uuid4().hex), 404, "VERSION_NOT_FOUND")
        self.expect(self.editor.call("POST", self.path + "/requests",
            {"payload": payload, "workflow_version_id": new["id"]}, key=uuid4().hex), 422)

        # This privileged fixture change distinguishes reading the immutable
        # signing and endpoint snapshot from looking up current receiver values.
        with self.migration_db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            run(connection, """
                UPDATE ops_destinations SET endpoint_url = 'http://127.0.0.1:1/unavailable',
                    secret_ref = 'O07_SYNTHETIC_UNUSED', secret_version = 'fixture', revision = 3
                WHERE tenant_id = :tenant AND id = :target
            """, tenant=self.tenant, target=UUID(self.target["id"]))
        worker = self.make_worker()
        self.assertTrue(worker.tick())
        approval = self.expect(self.owner.call("GET", self.path + "/approvals?request_id=" + request_id), 200)["items"][0]
        self.mutate(self.owner, self.path + f"/approvals/{approval['id']}/decision", {
            "expected_revision": approval["revision"], "decision": "approve",
            "workflow_version_id": old["id"], "payload_sha256": before["payload_sha256"],
        }, 200)
        for sql, target in (
            ("UPDATE ops_workflow_versions SET destination_revision = 9 WHERE id = :id", old["id"]),
            ("UPDATE ops_requests SET workflow_version_id = :version WHERE id = :id", request_id),
            ("UPDATE ops_deliveries SET endpoint_snapshot = 'changed' WHERE request_id = :id", request_id),
        ):
            with self.assertRaises(DBAPIError) as denied, self.db.transaction() as connection:
                bind_tenant(connection, self.tenant)
                run(connection, sql, id=UUID(target), version=UUID(new["id"]))
            self.assertEqual(denied.exception.orig.sqlstate, "42501")

        self.assertTrue(worker.tick())
        verified = self.assert_committed(self.tenant, UUID(request_id), 27, 7)
        self.assertEqual(str(verified["logical_event_id"]), before["logical_event_id"])
        queue = self.expect(self.viewer.call("GET", self.path + "/requests?status=succeeded"), 200)
        self.assertEqual([(row["id"], row["last_event"]) for row in queue["items"]],
                         [(request_id, "delivery.acknowledged")])
        after = self.expect(self.viewer.call("GET", request_url), 200)
        for field in ("payload", "payload_sha256", "workflow_version_id", "logical_event_id", "destination_id",
                      "destination_name_snapshot", "destination_revision", "endpoint_snapshot", "workflow_name_snapshot"):
            self.assertEqual(after[field], before[field])
        with self.db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            snapshot = run(connection, """
                SELECT d.destination_id, d.destination_revision, d.endpoint_snapshot,
                    v.secret_ref_snapshot, v.secret_version_snapshot
                FROM ops_deliveries d JOIN ops_requests r ON r.tenant_id = d.tenant_id AND r.id = d.request_id
                JOIN ops_workflow_versions v ON v.tenant_id = r.tenant_id AND v.id = r.workflow_version_id
                WHERE d.tenant_id = :tenant AND d.request_id = :request
            """, tenant=self.tenant, request=UUID(request_id)).one()
            self.assertEqual(snapshot, (UUID(self.target["id"]), 1, DESTINATION_TEMPLATE, SECRET_REF, KEY_VERSION))

    def test_queue_search_and_bidirectional_cursors_are_stable_and_tenant_scoped(self):
        version = self.publish()
        other, _, _ = self.register("o07-foreign")
        other_tenant, other_path = self.workspace(other)
        _, _, other_workflow = self.setup_workflow(other, other_path)
        other_version = self.mutate(other, other_path + f"/workflows/{other_workflow['id']}/publish", {"expected_revision": 1})
        foreign_id = self.submit(other_version, "Synthetic literal %_ marker", browser=other, path=other_path)
        self.mutate(self.owner, self.path + "/inventory", {
            "sku": "O07-OTHER", "name": "Second synthetic item", "initial_units": 10,
        })
        tied = sorted([self.submit(version, "Synthetic literal %_ marker") for _ in range(4)], reverse=True)
        early = self.submit(version, "First synthetic %_ marker")
        different = self.submit(version, "Synthetic literal AA marker", sku="O07-OTHER", browser=self.owner)
        boundary = datetime(2026, 12, 1, 13, tzinfo=UTC)
        with self.migration_db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            run(connection, """
                UPDATE ops_requests SET created_at = CASE WHEN id = :early THEN :earlier ELSE :boundary END
                WHERE tenant_id = :tenant
            """, tenant=self.tenant, early=UUID(early), earlier=boundary - timedelta(seconds=1), boundary=boundary)

        url = self.path + "/requests"

        def get(**filters):
            return self.expect(self.viewer.call("GET", url + "?" + urlencode(filters)), 200)

        def ids(page):
            return [item["id"] for item in page["items"]]

        filters = {"q": "%_", "limit": 2, "status": "queued", "submitted_by": self.editor_id,
                   "workflow_version_id": version["id"]}
        first = get(**filters)
        self.assertEqual((ids(first), first["previous_cursor"]), (tied[:2], None))
        self.assertTrue(all(item["last_event"] == "request.submitted" for item in first["items"]))
        latest = self.submit(version, "Later synthetic %_ marker")
        second = get(**filters, cursor=first["next_cursor"])
        self.assertEqual(ids(second), tied[2:])
        self.assertEqual(ids(get(**filters, cursor=second["previous_cursor"])), tied[:2])
        third = get(**filters, cursor=second["next_cursor"])
        self.assertEqual((ids(third), third["next_cursor"]), ([early], None))
        self.assertEqual(ids(get(**filters, cursor=third["previous_cursor"])), ids(second))
        self.assertEqual(ids(get(**filters)), [latest, tied[0]])
        self.assertEqual(ids(get(q=" o07-othER ")), [different])
        self.assertEqual(ids(get(q=tied[1].upper())), [tied[1]])
        self.assertEqual(ids(get(q=foreign_id)), [])
        self.assertEqual(ids(get(workflow_version_id=other_version["id"])), [])
        self.assertEqual(ids(get(**{**filters, "status": "failed"})), [])
        self.assertEqual(ids(get(q="%_", created_from=boundary.isoformat(), created_to=boundary.isoformat())), tied)

        forged = first["next_cursor"].replace(tied[1], foreign_id)
        for invalid in (
            {"cursor": forged, **filters}, {"cursor": "malformed", **filters},
            {"cursor": first["next_cursor"], **{**filters, "q": "literal"}},
            {"cursor": first["next_cursor"], **{**filters, "limit": 1}},
        ):
            self.expect(self.viewer.call("GET", url + "?" + urlencode(invalid)), 422, "INVALID_QUEUE_CURSOR")
        self.expect(other.call("GET", url), 404)
        self.expect(other.call("GET", other_path + "/requests?" + urlencode(
            {"cursor": first["next_cursor"], **filters})), 422, "INVALID_QUEUE_CURSOR")
        self.expect(self.viewer.call("GET", url + "?limit=101"), 422)
        self.expect(self.viewer.call("GET", url + "?created_from=2026-12-02T00:00:00Z&created_to=2026-12-01T00:00:00Z"),
                    422, "VALIDATION_FAILED")
        with self.db.transaction() as connection:
            bind_tenant(connection, other_tenant)
            self.assertIsNone(run(connection, "SELECT id FROM ops_requests WHERE id = :id", id=UUID(latest)).scalar_one_or_none())
            self.assertIsNone(run(connection, "SELECT id FROM ops_workflow_versions WHERE id = :id",
                                  id=UUID(version["id"])).scalar_one_or_none())

    def test_playwright_queue_return_and_read_only_history(self):
        version = self.publish()
        earliest = self.submit(version, "Synthetic notebook count")
        middle = self.submit(version, "Synthetic notebook recount")
        newest = self.submit(version, "Synthetic notebook reconciliation")
        self.submit(version, "Synthetic cable reconciliation")
        process = subprocess.run([native_tool("node"), "frontend/e2e/queue-history.js"], cwd=ROOT,
            env={key: val for key, val in os.environ.items() if key != SECRET_REF},
            input=json.dumps({"origin": f"http://{HOST}:{self.api_port}", "tenant": str(self.tenant),
                "owner": {"email": self.owner_email, "password": self.owner_password},
                "viewer": {"email": self.viewer_email, "password": self.viewer_password},
                "requests": [newest, middle, earliest], "versionId": version["id"],
                "submitterId": self.editor_id}),
            capture_output=True, encoding="utf-8", errors="replace", timeout=50)
        if process.returncode:
            self.fail("O07 browser failed at " + process.stderr.strip().partition("\n")[0][:180])


class LegacyPublicationGate(PublicationFixture, unittest.TestCase):
    schema_prefix = "opsledger_o07_upgrade_"
    migration_target = "0004_csv_imports"

    def test_upgrade_preserves_legacy_workflow_destination_and_request(self):
        definition = self.workflow["draft_definition"]
        publish_input = {"expected_revision": 1}
        publish_key = uuid4().hex
        with self.migration_db.transaction() as connection:
            bind_tenant(connection, self.tenant)
            publication = run(connection, """
                INSERT INTO ops_workflow_versions (tenant_id, workflow_id, version_no, contract_version, definition,
                    definition_sha256, destination_id, endpoint_snapshot, destination_revision,
                    secret_ref_snapshot, secret_version_snapshot, created_by)
                SELECT w.tenant_id, w.id, 1, :contract, w.draft_definition, :digest,
                    d.id, d.endpoint_url, d.revision, d.secret_ref, d.secret_version, w.created_by
                FROM ops_workflows w JOIN ops_destinations d ON d.tenant_id = w.tenant_id
                WHERE w.id = :workflow AND d.id = :target
                RETURNING id, workflow_id, version_no, definition, definition_sha256, created_at
            """, workflow=UUID(self.workflow["id"]), target=UUID(self.target["id"]), contract=CONTRACT,
                digest=canonical_sha256(definition)).mappings().one()
            version = publication["id"]
            original_response = jsonable_encoder(publication)
            run(connection, """
                UPDATE ops_workflows SET published_version_id = :version, draft_revision = 2 WHERE id = :workflow
            """, version=version, workflow=UUID(self.workflow["id"]))
            run(connection, """
                INSERT INTO idempotency_records
                    (tenant_id, principal_id, operation, key, request_hash, response_status, response_body, expires_at)
                VALUES (:tenant, :owner, :operation, :key, :digest, 201, CAST(:body AS jsonb), now() + interval '24 hours')
            """, tenant=self.tenant, owner=self.owner_id, operation=f"workflow.publish:{self.workflow['id']}",
                key=publish_key, digest=canonical_sha256(publish_input), body=json_value(original_response))
        request_id = self.submit({"id": str(version)}, "Synthetic request before migration")
        with self.db.transaction() as connection:
            runtime = run(connection, "SELECT current_user").scalar_one()
        upgrade(self.migration_db, runtime)
        check_runtime_access(self.db, runtime)
        workflow_url = self.path + f"/workflows/{self.workflow['id']}"
        replay = self.mutate(self.owner, workflow_url + "/publish", publish_input, key=publish_key)
        self.assertEqual(replay, original_response)
        history = self.expect(self.viewer.call("GET", workflow_url + "/versions"), 200)["items"]
        self.assertEqual(len(history), 1)
        historical = history[0]
        self.assertEqual((historical["id"], historical["definition"], historical["endpoint_snapshot"],
                          historical["destination_revision"]), (str(version), definition, DESTINATION_TEMPLATE, 1))
        self.assertIsNone(historical["workflow_name_snapshot"])
        self.assertIsNone(historical["destination_name_snapshot"])
        persisted = self.expect(self.viewer.call("GET", self.path + "/requests/" + request_id), 200)
        self.assertEqual((persisted["workflow_version_id"], persisted["payload"]["reason"], persisted["destination_id"]),
                         (str(version), "Synthetic request before migration", self.target["id"]))
