"""Exercise owner-controlled receiver rotation through real HTTP and PostgreSQL."""
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import os
from secrets import token_urlsafe
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from backend.app.canonical import canonical_json
from backend.app.native import HOST
from backend.app.receiver import TIMESTAMP, VersionedSigningKey, signature, signed_headers
from backend.app.worker import Worker, send_adjustment
from backend.app.workflow_values import DESTINATION_TEMPLATE, ROTATED_SECRET_REF, SECRET_REF, receiver_body
from backend.integration.test_o07 import PublicationFixture


class SigningRotationGate(PublicationFixture, TestCase):
    schema_prefix = "opsledger_o12_rotate_"

    def replay(self, request, credential, update=None):
        body = canonical_json(receiver_body(request))
        event = request["logical_event_id"]
        headers = signed_headers(credential, self.tenant, event, body)
        if update:
            update(headers, body, event)
        connection = HTTPConnection(HOST, self.receiver_port, timeout=5)
        try:
            connection.request("POST", f"/receiver/v1/tenants/{self.tenant}/adjustments", body, headers)
            with connection.getresponse() as response:
                return response.status, json.loads(response.read())
        finally:
            connection.close()

    def ready(self, version, request_id):
        request_url = self.path + f"/requests/{request_id}"
        request = self.expect(self.editor.call("GET", request_url), 200)
        approval = self.expect(self.owner.call("GET", self.path + f"/approvals?request_id={request_id}"), 200)["items"][0]
        self.mutate(self.owner, self.path + f"/approvals/{approval['id']}/decision", {
            "decision": "approve", "expected_revision": approval["revision"],
            "workflow_version_id": version["id"], "payload_sha256": request["payload_sha256"],
        }, 200)
        return request

    def test_immutable_versions_survive_overlap_and_retired_signatures_fail(self):
        first = self.publish()
        old_id = self.submit(first, "Synthetic old key request")
        key2 = token_urlsafe(40)
        self.enterContext(patch.dict(os.environ, {ROTATED_SECRET_REF: key2}))
        credential = VersionedSigningKey("v2", key2.encode("ascii"))
        destination_data = {"name": "New receiver signing version", "endpoint_url": DESTINATION_TEMPLATE,
                            "secret_ref": SECRET_REF, "key_version": "v2"}
        route = self.path + "/destinations"
        self.expect(self.editor.call("POST", route, destination_data, key=uuid4().hex), 403)
        self.expect(self.owner.call("POST", route, {**destination_data, "key_version": "v9"}, key=uuid4().hex), 422)
        chosen = self.mutate(self.owner, route, destination_data)
        self.assertEqual(chosen["key_version"], "v2")

        route = self.path + f"/workflows/{self.workflow['id']}"
        draft = self.expect(self.owner.call(
            "PUT", route + "/draft", {"expected_revision": 2, "workflow": {
                "name": "Workflow with newly signed delivery",
                "definition": {**first["definition"], "destination_id": chosen["id"]},
            }}, key=uuid4().hex), 200)
        second = self.mutate(self.owner, route + "/publish", {"expected_revision": draft["draft_revision"]})
        new_id = self.submit(second, "Synthetic rotated key request")
        observed = {}
        def transport(endpoint, key, tenant, event, body):
            observed[str(event)] = key.version if isinstance(key, VersionedSigningKey) else "v1"
            local = f"http://{HOST}:{self.receiver_port}{urlsplit(endpoint).path}"
            return send_adjustment(local, key, tenant, event, body)
        worker = Worker(self.db, self.key.encode("ascii"), rotated_key=credential.secret, transport=transport)
        while worker.tick():
            pass
        old_request = self.ready(first, old_id)
        new_request = self.ready(second, new_id)
        while worker.tick():
            pass
        self.assertEqual(observed, {old_request["logical_event_id"]: "v1", new_request["logical_event_id"]: "v2"})
        for request_id in (old_id, new_id):
            request = self.expect(self.editor.call("GET", self.path + f"/requests/{request_id}"), 200)
            self.assertEqual(request["status"], "succeeded")
        old_replay = self.expect(self.replay(old_request, self.key.encode("ascii")), 200)
        new_replay = self.expect(self.replay(new_request, credential), 200)
        self.assertNotEqual(old_replay["receipt_id"], new_replay["receipt_id"])

        def stale(headers, body, event):
            timestamp = (datetime.now(timezone.utc) - timedelta(minutes=6)).strftime(TIMESTAMP)
            headers["X-Ops-Timestamp"] = timestamp
            headers["X-Ops-Signature"] = signature(credential.secret, self.tenant, timestamp, event, body, version="v2")

        self.expect(self.replay(new_request, credential, stale), 401, "SIGNATURE_INVALID")
        self.expect(self.replay(new_request, credential, lambda headers, *_: headers.update({
            "X-Ops-Key-Version": "v1",
        })), 401, "SIGNATURE_INVALID")
        with patch.dict(os.environ, {SECRET_REF: ""}):
            self.expect(self.replay(old_request, self.key.encode("ascii")), 401, "SIGNATURE_INVALID")
            self.assertEqual(self.expect(self.replay(new_request, credential), 200), new_replay)
        self.assertEqual(self.expect(self.owner.call("GET", self.path + f"/inventory/{self.item['id']}"), 200)["units"], 34)
        print("Rotation verified: immutable v1/v2 snapshots, distinct receipts, body replay, stale and retired key rejection.", flush=True)

