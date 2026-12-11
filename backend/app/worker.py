"""Durable validate and delivery jobs guarded by PostgreSQL leases."""

from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
import json
import random
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from backend.app.access import audit
from backend.app.canonical import MAX_SAFE_INTEGER, canonical_json, canonical_sha256
from backend.app.db import run
from backend.app.exports import JOB_KIND, ExportError, build_export, expire_exports, export_member, publish_export
from backend.app.import_jobs import publish_validation, validate_source
from backend.app.imports import ImportFileError
from backend.app.native import HOST
from backend.app.receiver import VersionedSigningKey, signed_headers
from backend.app.transitions import transition_delivery, transition_request
from backend.app.workflow_values import (
    DESTINATION_TEMPLATE, KEY_VERSION, KEY_VERSIONS, ROTATED_KEY_VERSION, SECRET_REF, approval_state, bind_tenant, event, json_value,
    payload_error, receiver_body, request_state, save_state,
)


UNCERTAIN_ATTEMPT_CODES = (
    "LEASE_EXPIRED", "TRANSPORT_OUTCOME_UNKNOWN", "RECEIVER_UNAVAILABLE", "INVALID_RECEIVER_RESPONSE",
)


@dataclass(frozen=True)
class TransportResult:
    status: str
    http_status: int | None = None
    code: str | None = None
    receipt: dict | None = None
    retry: bool = False


def send_adjustment(endpoint, key, tenant, event_id, body, *, timeout=5):
    url = urlsplit(endpoint)
    connection = HTTPConnection(HOST, url.port, timeout=timeout)
    try:
        connection.request("POST", url.path, body=body, headers=signed_headers(key, tenant, event_id, body))
        with connection.getresponse() as response:
            status = response.status
            if status >= 500:
                return TransportResult("unknown", status, "RECEIVER_UNAVAILABLE", retry=True)
            if status != 200:
                code = "RECEIVER_REJECTED" if 400 <= status < 500 else "INVALID_RECEIVER_RESPONSE"
                return (TransportResult("failed", status, code) if 400 <= status < 500
                        else TransportResult("unknown", status, code, retry=True))
            raw = response.read(4097)
        try:
            if len(raw) > 4096:
                raise ValueError
            result = json.loads(raw)
            if (set(result) != {"receipt_id", "adjustment_id", "logical_event_id", "units_after"}
                    or result["logical_event_id"] != str(event_id)
                    or type(result["units_after"]) is not int
                    or not 0 <= result["units_after"] <= MAX_SAFE_INTEGER):
                raise ValueError
            for field in ("receipt_id", "adjustment_id"):
                if str(UUID(result[field])) != result[field]:
                    raise ValueError
        except (ValueError, TypeError, AttributeError, KeyError):
            return TransportResult("unknown", status, "INVALID_RECEIVER_RESPONSE", retry=True)
        return TransportResult("acknowledged", status, receipt=result)
    except (OSError, HTTPException):
        return TransportResult("unknown", code="TRANSPORT_OUTCOME_UNKNOWN", retry=True)
    finally:
        connection.close()


class Worker:
    def __init__(self, db, key, *, rotated_key=None, transport=send_adjustment):
        self.db = db
        self.key = key
        self.signing_keys = {KEY_VERSION: key, ROTATED_KEY_VERSION: rotated_key}
        self.transport = transport
        self.worker_id = str(uuid4())
        self.next_export_cleanup = 0

    def tick(self):
        # The dispatcher only reads tenant IDs. Domain queries bind one tenant.
        with self.db.transaction() as connection:
            tenants = run(connection, "SELECT id FROM tenants ORDER BY id").scalars().all()
        worked = False
        cleanup = monotonic() >= self.next_export_cleanup
        for tenant in tenants:
            if cleanup:
                expire_exports(self.db, tenant)
            job = self.claim(tenant)
            if job:
                worked = True
                if job["kind"] == "ops.validate":
                    self.validate(job)
                elif job["kind"] == "ops.import_validate":
                    self.validate_import(job)
                elif job["kind"] == JOB_KIND:
                    self.generate_export(job)
                else:
                    self.deliver(job)
        if cleanup:
            self.next_export_cleanup = monotonic() + 60
        return worked

    def serve(self):
        while True:
            if not self.tick():
                sleep(0.35)

    def claim(self, tenant):
        with self.db.transaction() as connection:
            bind_tenant(connection, tenant)
            job = run(connection, """
                SELECT * FROM job_runs
                WHERE tenant_id = :tenant AND kind IN ('ops.validate', 'ops.deliver', 'ops.import_validate', :export)
                  AND ((status = 'queued' AND available_at <= clock_timestamp())
                    OR (status = 'running' AND lease_expires_at <= clock_timestamp()))
                ORDER BY available_at, created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
            """, tenant=tenant, export=JOB_KIND).mappings().one_or_none()
            if job is None:
                return None
            if job["status"] == "running":
                self.expire(connection, job)
                if job["attempt_count"] >= job["max_attempts"]:
                    self.finish(connection, job, "dead_letter", "LEASE_EXPIRED")
                    if job["kind"] == "ops.import_validate":
                        publish_validation(connection, job, error="LEASE_EXPIRED")
                    elif job["kind"] != JOB_KIND:
                        self.fail_request(connection, job, "LEASE_EXPIRED")
                    return None
            leased = run(connection, """
                UPDATE job_runs SET status = 'running', attempt_count = attempt_count + 1,
                    lease_token = :token, lease_expires_at = clock_timestamp() + interval '15 seconds', updated_at = now()
                WHERE tenant_id = :tenant AND id = :job RETURNING *
            """, tenant=tenant, job=job["id"], token=uuid4()).mappings().one()
            attempt = run(connection, """
                INSERT INTO job_attempts (tenant_id, job_id, attempt_no, lease_token, worker_id)
                VALUES (:tenant, :job, :attempt, :token, :worker) RETURNING id
            """, tenant=tenant, job=job["id"], attempt=leased["attempt_count"], token=leased["lease_token"],
                worker=self.worker_id).scalar_one()
            return {**leased, "attempt_id": attempt}

    def expire(self, connection, job):
        params = {"tenant": job["tenant_id"], "job": job["id"], "token": job["lease_token"]}
        run(connection, """
            UPDATE ops_delivery_attempts SET finished_at = now(), error_code = 'LEASE_EXPIRED'
            WHERE tenant_id = :tenant AND finished_at IS NULL AND job_attempt_id IN (
                SELECT id FROM job_attempts WHERE tenant_id = :tenant AND job_id = :job AND lease_token = :token
            )
        """, **params)
        run(connection, """
            UPDATE job_attempts SET finished_at = now(), outcome = 'lease_expired', error_code = 'LEASE_EXPIRED'
            WHERE tenant_id = :tenant AND job_id = :job AND lease_token = :token
        """, **params)

    def current(self, connection, job):
        bind_tenant(connection, job["tenant_id"])
        return run(connection, """
            SELECT true FROM job_runs WHERE tenant_id = :tenant AND id = :job AND status = 'running'
              AND lease_token = :token AND lease_expires_at > clock_timestamp() FOR UPDATE
        """, tenant=job["tenant_id"], job=job["id"], token=job["lease_token"]).scalar_one_or_none()

    def finish(self, connection, job, status, code=None, result=None, delay=0):
        updated = run(connection, """
            UPDATE job_runs SET status = :status, progress = :progress, result = CAST(:result AS jsonb),
                error_code = :code, lease_token = NULL, lease_expires_at = NULL, updated_at = now(),
                available_at = now() + CAST(:delay AS double precision) * interval '1 second'
            WHERE tenant_id = :tenant AND id = :job AND status = 'running' AND lease_token = :token
        """, tenant=job["tenant_id"], job=job["id"], token=job["lease_token"], status=status,
            code=code, result=json_value(result) if result is not None else None, delay=delay,
            progress=100 if status == "succeeded" else 0)
        if updated.rowcount != 1:
            raise RuntimeError("Worker completion lost its lease")
        if "attempt_id" in job:
            run(connection, """
                UPDATE job_attempts SET finished_at = now(), outcome = :outcome, error_code = :code
                WHERE tenant_id = :tenant AND id = :attempt AND lease_token = :token
            """, tenant=job["tenant_id"], attempt=job["attempt_id"], token=job["lease_token"],
                outcome="succeeded" if status == "succeeded" else "failed", code=code)

    def load_request(self, connection, job):
        return run(connection, """
            SELECT * FROM ops_requests WHERE tenant_id = :tenant AND id = :request AND active_job_id = :job FOR UPDATE
        """, tenant=job["tenant_id"], request=UUID(job["payload"]["request_id"]), job=job["id"]).mappings().one_or_none()

    def generate_export(self, job):
        try:
            content, count = build_export(self.db, job)
            code = None
        except ExportError as error:
            code = str(error)
        with self.db.transaction() as connection:
            if not self.current(connection, job):
                return
            if code is None and not export_member(connection, job["tenant_id"], job["requested_by"], lock=True):
                code = "EXPORT_ACCESS_ENDED"
            if code:
                self.finish(connection, job, "failed", code)
            else:
                publish_export(connection, job, content)
                self.finish(connection, job, "succeeded", result={"row_count": count})

    def step(self, connection, request, position, status, code=None):
        return run(connection, """
            UPDATE ops_step_executions SET status = :status, started_at = COALESCE(started_at, now()),
                finished_at = CASE WHEN :status IN ('succeeded', 'failed', 'cancelled') THEN now() ELSE NULL END,
                error_code = :code
            WHERE tenant_id = :tenant AND request_id = :request AND position = :position RETURNING id
        """, tenant=request["tenant_id"], request=request["id"], position=position,
            status=status, code=code).scalar_one()

    def fail_request(self, connection, job, code):
        request = self.load_request(connection, job)
        if request is None:
            return
        tenant = job["tenant_id"]
        if job["kind"] == "ops.deliver":
            run(connection, """
                UPDATE ops_deliveries SET status = CASE WHEN status IN ('sending', 'unknown') THEN 'unknown' ELSE 'failed' END
                WHERE tenant_id = :tenant AND request_id = :request
            """, tenant=tenant, request=request["id"])
        self.step(connection, request, 1 if job["kind"] == "ops.validate" else 3, "failed", code)
        run(connection, """
            UPDATE ops_requests SET status = 'failed', revision = revision + 1, active_job_id = NULL, updated_at = now()
            WHERE tenant_id = :tenant AND id = :request
        """, tenant=tenant, request=request["id"])
        event(connection, tenant, request["id"], "request.failed")

    def validate(self, job):
        with self.db.transaction() as connection:
            if not self.current(connection, job):
                return
            request = self.load_request(connection, job)
            if request is None:
                self.finish(connection, job, "failed", "REQUEST_STATE_CHANGED")
                return
            tenant = job["tenant_id"]
            definition = run(connection, """
                SELECT definition FROM ops_workflow_versions WHERE tenant_id = :tenant AND id = :version
            """, tenant=tenant, version=request["workflow_version_id"]).scalar_one()
            state = transition_request(request_state(request), "start_validation")
            error = payload_error(connection, tenant, request["payload"], definition)
            if canonical_sha256(request["payload"]) != request["payload_sha256"]:
                error = "PAYLOAD_HASH_MISMATCH"
            state = transition_request(state, "validation_failed" if error else "validation_passed")
            self.step(connection, request, 1, "failed" if error else "succeeded", error)
            if not error:
                approval_step = self.step(connection, request, 2, "waiting")
                run(connection, """
                    INSERT INTO ops_approvals (tenant_id, request_id, step_id, workflow_version_id, payload_sha256)
                    VALUES (:tenant, :request, :step, :version, :digest)
                """, tenant=tenant, request=request["id"], step=approval_step,
                    version=request["workflow_version_id"], digest=request["payload_sha256"])
            save_state(connection, tenant, state)
            event(connection, tenant, request["id"], "request." + state.status)
            self.finish(connection, job, "failed" if error else "succeeded", error)

    def validate_import(self, job):
        try:
            result = validate_source(self.db, job)
            error = None
        except ImportFileError as failure:
            result, error = None, failure.code
        with self.db.transaction() as connection:
            if self.current(connection, job):
                publish_validation(connection, job, result, error)
                self.finish(connection, job, "failed" if error else "succeeded", error)

    def delivery_context(self, connection, request):
        parameters = {"tenant": request["tenant_id"], "request": request["id"], "version": request["workflow_version_id"]}
        delivery = run(connection, """
            SELECT d.*, v.secret_ref_snapshot, v.secret_version_snapshot,
                (d.destination_id, d.destination_revision, d.endpoint_snapshot) =
                (v.destination_id, v.destination_revision, v.endpoint_snapshot) AS matches_version
            FROM ops_deliveries d JOIN ops_workflow_versions v ON v.tenant_id = d.tenant_id AND v.id = :version
            WHERE d.tenant_id = :tenant AND d.request_id = :request
        """, **parameters).mappings().one()
        approval = run(connection, """
            SELECT a.* FROM ops_approvals a JOIN ops_step_executions s
              ON s.tenant_id = a.tenant_id AND s.request_id = a.request_id AND s.id = a.step_id
            WHERE a.tenant_id = :tenant AND a.request_id = :request AND s.position = 2
        """, **parameters).mappings().one()
        return delivery, approval

    def prepare_delivery(self, job):
        with self.db.transaction() as connection:
            if not self.current(connection, job):
                return None
            request = self.load_request(connection, job)
            if request is None:
                self.finish(connection, job, "failed", "REQUEST_STATE_CHANGED")
                return None
            tenant = job["tenant_id"]
            delivery, approval = self.delivery_context(connection, request)
            state = request_state(request)
            approved = approval_state(approval)
            body = receiver_body(request)
            if (approved.status != "approved" or state.binding != approved.binding
                    or approval["decision_by"] == request["submitted_by"]
                    or canonical_sha256(request["payload"]) != request["payload_sha256"]
                    or canonical_sha256(body) != delivery["body_sha256"]
                    or delivery["logical_event_id"] != state.logical_event_id
                    or not delivery["matches_version"]
                    or delivery["endpoint_snapshot"] != DESTINATION_TEMPLATE
                    or delivery["secret_ref_snapshot"] != SECRET_REF
                    or delivery["secret_version_snapshot"] not in KEY_VERSIONS):
                self.fail_request(connection, job, "DELIVERY_BINDING_INVALID")
                self.finish(connection, job, "failed", "DELIVERY_BINDING_INVALID")
                return None

            version = delivery["secret_version_snapshot"]
            key = self.signing_keys.get(version)
            if key is None:
                self.fail_request(connection, job, "SIGNING_KEY_UNAVAILABLE")
                self.finish(connection, job, "failed", "SIGNING_KEY_UNAVAILABLE")
                return None
            signing = key if version == KEY_VERSION else VersionedSigningKey(version, key)

            if state.status == "queued":
                state = transition_request(
                    state, "start_delivery", approval=approved, delivery_status=delivery["status"], recoverable=True,
                )
                save_state(connection, tenant, state, job["id"])
                event(connection, tenant, request["id"], "delivery.started")
            previous = "unknown" if delivery["status"] == "sending" else delivery["status"]
            status = transition_delivery(previous, "send", recoverable=True)
            run(connection, "UPDATE ops_deliveries SET status = :status WHERE tenant_id = :tenant AND id = :id",
                status=status, tenant=tenant, id=delivery["id"])
            self.step(connection, request, 3, "running")
            attempt = run(connection, """
                INSERT INTO ops_delivery_attempts (tenant_id, delivery_id, attempt_no, job_attempt_id)
                SELECT :tenant, :delivery, COALESCE(max(attempt_no), 0) + 1, :attempt
                FROM ops_delivery_attempts WHERE tenant_id = :tenant AND delivery_id = :delivery
                RETURNING id
            """, tenant=tenant, delivery=delivery["id"], attempt=job["attempt_id"]).scalar_one()
            endpoint = delivery["endpoint_snapshot"].format(tenant_id=tenant)
            return endpoint, state.logical_event_id, canonical_json(body), attempt, signing

    def deliver(self, job):
        prepared = self.prepare_delivery(job)
        if prepared:
            endpoint, event_id, body, attempt, signing = prepared
            result = self.transport(endpoint, signing, job["tenant_id"], event_id, body)
            self.complete_delivery(job, attempt, result)

    def complete_delivery(self, job, attempt, result):
        with self.db.transaction() as connection:
            if not self.current(connection, job):
                return False
            request = self.load_request(connection, job)
            if request is None:
                self.finish(connection, job, "failed", "REQUEST_STATE_CHANGED")
                return False
            tenant = job["tenant_id"]
            delivery, approval = self.delivery_context(connection, request)
            updated = run(connection, """
                UPDATE ops_delivery_attempts SET finished_at = now(), http_status = :http, error_code = :code
                WHERE tenant_id = :tenant AND delivery_id = :delivery AND id = :attempt
                  AND job_attempt_id = :claimed AND finished_at IS NULL
            """, tenant=tenant, delivery=delivery["id"], attempt=attempt, claimed=job["attempt_id"],
                http=result.http_status, code=result.code)
            if updated.rowcount != 1:
                return False
            command = {"acknowledged": "acknowledge", "failed": "fail", "unknown": "outcome_unknown"}[result.status]
            if result.status == "failed" and run(connection, """
                SELECT EXISTS (
                    SELECT FROM ops_delivery_attempts WHERE tenant_id = :tenant AND delivery_id = :delivery
                      AND error_code = ANY(:codes)
                )
            """, tenant=tenant, delivery=delivery["id"], codes=list(UNCERTAIN_ATTEMPT_CODES)).scalar_one():
                # A later refusal says nothing about an earlier unacknowledged send.
                command = "outcome_unknown"
            status = transition_delivery(delivery["status"], command)
            run(connection, """
                UPDATE ops_deliveries SET status = :status, acknowledged_at = CASE WHEN :status = 'acknowledged' THEN now() END
                WHERE tenant_id = :tenant AND id = :id
            """, status=status, tenant=tenant, id=delivery["id"])
            if result.retry and job["attempt_count"] < job["max_attempts"]:
                delay = min(8, 2 ** (job["attempt_count"] - 1)) * random.uniform(0.75, 1.25)
                self.finish(connection, job, "queued", result.code, delay=delay)
                event(connection, tenant, request["id"], "delivery.retry_queued")
                return True
            success = status == "acknowledged"
            state = transition_request(
                request_state(request), "delivery_acknowledged" if success else "delivery_failed",
                approval=approval_state(approval), delivery_status=status,
            )
            self.step(connection, request, 3, "succeeded" if success else "failed", result.code)
            save_state(connection, tenant, state)
            self.finish(connection, job, "succeeded" if success else "dead_letter" if result.retry else "failed",
                        result.code, result.receipt)
            topic = "delivery." + status
            audit(connection, tenant, None, topic, "request", request["id"])
            event(connection, tenant, request["id"], topic)
            return True
