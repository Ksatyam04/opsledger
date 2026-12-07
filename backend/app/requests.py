"""Tenant-scoped request submission, approval and persisted progress."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request

from backend.app.access import (
    CONTRIBUTORS, DB_TEXT_PATTERN, OWNERS, BrowserRoute, Db, Limit, Problem,
    StrictBody, audit, idempotent, private_response, tenant_access,
)
from backend.app.canonical import canonical_sha256
from backend.app.db import run
from backend.app.transitions import RequestBinding, TransitionError, decide_approval
from backend.app.workflow_values import (
    Digest, Note, Payload, RequestStatus, Revision, WireUUID, approval_state, enqueue, event,
    json_value, page, payload_error, receipt, receiver_body, request_state, require_row, save_state,
)


router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", route_class=BrowserRoute)
REQUEST_FIELDS = ("id, workflow_version_id, logical_event_id, payload, payload_sha256, status, "
                  "revision, submitted_by, created_at, updated_at")
APPROVAL_FIELDS = ("id, request_id, workflow_version_id, payload_sha256, status, revision, "
                   "decision_by, decision_note")


class RequestInput(StrictBody):
    workflow_version_id: WireUUID
    payload: Payload


class DecisionInput(StrictBody):
    decision: Literal["approve", "reject"]
    expected_revision: Revision
    workflow_version_id: WireUUID
    payload_sha256: Digest
    note: Note | None = None


def find_request(connection, tenant, request_id, *, lock=False):
    return require_row(run(connection, """
        SELECT * FROM ops_requests WHERE tenant_id = :tenant AND id = :request
    """ + (" FOR UPDATE" if lock else ""), tenant=tenant, request=request_id).mappings().one_or_none(),
        "REQUEST_NOT_FOUND", "Request was not found.")


@router.get("/requests")
def list_requests(
    request: Request, tenant_id: UUID, db: Db, limit: Limit = 25, cursor: UUID | None = None,
    status: RequestStatus | None = None, workflow_version_id: UUID | None = None, submitted_by: UUID | None = None,
    created_from: datetime | None = None, created_to: datetime | None = None,
    q: Annotated[str | None, Query(max_length=100, pattern=DB_TEXT_PATTERN)] = None,
):
    if any(value is not None and value.utcoffset() is None for value in (created_from, created_to)):
        raise Problem(422, "VALIDATION_FAILED", "Date filters require a time zone.")
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        rows = run(connection, f"""
            SELECT {REQUEST_FIELDS} FROM ops_requests
            WHERE tenant_id = :tenant AND (CAST(:cursor AS uuid) IS NULL OR id > :cursor)
              AND (CAST(:status AS text) IS NULL OR status = :status)
              AND (CAST(:version AS uuid) IS NULL OR workflow_version_id = :version)
              AND (CAST(:submitter AS uuid) IS NULL OR submitted_by = :submitter)
              AND (CAST(:created_from AS timestamptz) IS NULL OR created_at >= :created_from)
              AND (CAST(:created_to AS timestamptz) IS NULL OR created_at <= :created_to)
              AND (CAST(:query AS text) IS NULL OR strpos(lower(payload->>'sku'), lower(:query)) > 0
                   OR strpos(lower(payload->>'reason'), lower(:query)) > 0
                   OR strpos(CAST(id AS text), lower(:query)) > 0)
            ORDER BY id LIMIT :limit
        """, tenant=tenant_id, cursor=cursor, status=status, version=workflow_version_id, submitter=submitted_by,
            created_from=created_from, created_to=created_to, query=q, limit=limit + 1).mappings().all()
        return private_response(page(rows, limit))


@router.post("/requests", status_code=202)
def submit_request(request: Request, tenant_id: UUID, data: RequestInput, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, CONTRIBUTORS, mutation=True)

        def apply():
            version = current_definition(connection, tenant_id, data.workflow_version_id)
            payload = data.payload.model_dump()
            error = payload_error(connection, tenant_id, payload, version)
            if error:
                raise Problem(422, error, "Choose an existing SKU and follow the published workflow limits.")
            return create_requests(connection, tenant_id, actor, data.workflow_version_id, [payload])[0]

        return idempotent(connection, request, tenant_id, actor, "request.submit", data.model_dump(mode="json"), 202, apply)


def current_definition(connection, tenant, version):
    return require_row(run(connection, """
        SELECT v.definition FROM ops_workflow_versions v JOIN ops_workflows w
          ON w.tenant_id = v.tenant_id AND w.published_version_id = v.id
        WHERE v.tenant_id = :tenant AND v.id = :version AND w.archived_at IS NULL
        FOR SHARE OF w
    """, tenant=tenant, version=version).scalar_one_or_none(),
        "VERSION_NOT_FOUND", "Choose a current published workflow in this workspace.")


def create_requests(connection, tenant, actor, version, payloads):
    """Create the same approval-bound work for a form or a reviewed CSV batch."""
    batch = [{
        "request_id": str(uuid4()), "job_id": str(uuid4()), "payload": payload,
        "digest": canonical_sha256(payload),
    } for payload in payloads]
    rows = "jsonb_to_recordset(CAST(:batch AS jsonb)) AS entry(request_id uuid, job_id uuid, payload jsonb, digest text)"
    parameters = {"tenant": tenant, "actor": actor, "version": version, "batch": json_value(batch)}
    run(connection, f"""
        INSERT INTO job_runs (id, tenant_id, kind, payload, requested_by)
        SELECT job_id, :tenant, 'ops.validate', jsonb_build_object('request_id', CAST(request_id AS text)), :actor
        FROM {rows}
    """, **parameters)
    run(connection, f"""
        INSERT INTO ops_requests (id, tenant_id, workflow_version_id, payload, payload_sha256, active_job_id, submitted_by)
        SELECT request_id, :tenant, :version, payload, digest, job_id, :actor FROM {rows}
    """, **parameters)
    run(connection, f"""
        INSERT INTO ops_step_executions (tenant_id, request_id, position, kind, status, job_id)
        SELECT :tenant, request_id, position, kind, 'pending', CASE WHEN position = 1 THEN job_id END
        FROM {rows}
        CROSS JOIN (VALUES (1, 'validate'), (2, 'approval'), (3, 'deliver')) AS step(position, kind)
    """, **parameters)
    run(connection, f"""
        INSERT INTO tenant_events (tenant_id, topic, payload)
        SELECT :tenant, 'request.submitted', jsonb_build_object('request_id', CAST(request_id AS text))
        FROM {rows}
    """, **parameters)
    run(connection, f"""
        INSERT INTO audit_events (tenant_id, actor_id, action, resource_kind, resource_id, trace_id)
        SELECT :tenant, :actor, 'request.submitted', 'request', request_id, :trace FROM {rows}
    """, **parameters, trace=uuid4())
    return [receipt(entry["job_id"], entry["request_id"]) for entry in batch]


@router.get("/requests/{request_id}")
def get_request(request: Request, tenant_id: UUID, request_id: UUID, db: Db):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        record = find_request(connection, tenant_id, request_id)
        return private_response({key: record[key] for key in REQUEST_FIELDS.split(", ")})


@router.get("/requests/{request_id}/steps")
def list_steps(request: Request, tenant_id: UUID, request_id: UUID, db: Db,
               limit: Limit = 25, cursor: UUID | None = None):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        find_request(connection, tenant_id, request_id)
        rows = run(connection, """
            SELECT id, position, kind, status, job_id, error_code, started_at, finished_at FROM ops_step_executions
            WHERE tenant_id = :tenant AND request_id = :request AND position >
                COALESCE((SELECT position FROM ops_step_executions
                          WHERE tenant_id = :tenant AND request_id = :request AND id = :cursor), 0)
            ORDER BY position LIMIT :limit
        """, tenant=tenant_id, request=request_id, cursor=cursor, limit=limit + 1).mappings().all()
        return private_response(page(rows, limit))


@router.get("/requests/{request_id}/delivery")
def request_delivery(request: Request, tenant_id: UUID, request_id: UUID, db: Db):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        find_request(connection, tenant_id, request_id)
        row = run(connection, """
            SELECT d.status, d.logical_event_id, d.acknowledged_at, j.result AS receipt, j.error_code
            FROM ops_deliveries d
            JOIN ops_step_executions s ON s.tenant_id = d.tenant_id AND s.request_id = d.request_id AND s.position = 3
            JOIN job_runs j ON j.tenant_id = s.tenant_id AND j.id = s.job_id
            WHERE d.tenant_id = :tenant AND d.request_id = :request
        """, tenant=tenant_id, request=request_id).mappings().one_or_none()
        return private_response(row)


@router.get("/approvals")
def list_approvals(request: Request, tenant_id: UUID, db: Db, limit: Limit = 25, cursor: UUID | None = None,
                   request_id: UUID | None = None):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id, OWNERS)
        if request_id is not None:
            find_request(connection, tenant_id, request_id)
        rows = run(connection, f"""
            SELECT {APPROVAL_FIELDS} FROM ops_approvals
            WHERE tenant_id = :tenant AND (CAST(:cursor AS uuid) IS NULL OR id > :cursor)
              AND (CAST(:request AS uuid) IS NULL AND status = 'pending' OR request_id = :request)
            ORDER BY id LIMIT :limit
        """, tenant=tenant_id, cursor=cursor, request=request_id, limit=limit + 1).mappings().all()
        return private_response(page(rows, limit))


@router.post("/approvals/{approval_id}/decision")
def decision(request: Request, tenant_id: UUID, approval_id: UUID, data: DecisionInput, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            params = {"tenant": tenant_id, "approval": approval_id}
            approval = require_row(run(connection, """
                SELECT * FROM ops_approvals WHERE tenant_id = :tenant AND id = :approval FOR UPDATE
            """, **params).mappings().one_or_none(), "APPROVAL_NOT_FOUND", "Approval was not found.")
            submitted = find_request(connection, tenant_id, approval["request_id"], lock=True)
            expected = RequestBinding(submitted["id"], data.workflow_version_id, data.payload_sha256)
            if canonical_sha256(submitted["payload"]) != submitted["payload_sha256"]:
                raise Problem(409, "APPROVAL_BINDING_MISMATCH", "The submitted payload hash does not match.")
            try:
                next_request, next_approval = decide_approval(
                    request_state(submitted), approval_state(approval), data.decision, actor_id=actor,
                    active_role="owner", expected_revision=data.expected_revision, expected_binding=expected,
                )
            except TransitionError as error:
                if error.code == "SELF_DECISION":
                    raise Problem(403, error.code, "A different owner must review this adjustment.") from None
                raise Problem(409, error.code, "The approval changed. Reload it before making a decision.") from None

            updated = run(connection, f"""
                UPDATE ops_approvals SET status = :status, decision_by = :actor, decision_note = :note,
                    decided_at = now(), revision = :revision
                WHERE tenant_id = :tenant AND id = :approval RETURNING {APPROVAL_FIELDS}
            """, **params, status=next_approval.status, actor=actor, note=data.note,
                revision=next_approval.revision).mappings().one()
            run(connection, """
                UPDATE ops_step_executions SET status = 'succeeded', finished_at = now()
                WHERE tenant_id = :tenant AND id = :step
            """, tenant=tenant_id, step=approval["step_id"])
            job = None
            if data.decision == "approve":
                job = enqueue(connection, tenant_id, submitted["id"], actor, "ops.deliver")
                run(connection, """
                    UPDATE ops_step_executions SET job_id = :job
                    WHERE tenant_id = :tenant AND request_id = :request AND position = 3
                """, tenant=tenant_id, request=submitted["id"], job=job)
                run(connection, """
                    INSERT INTO ops_deliveries
                        (tenant_id, request_id, destination_id, logical_event_id, body_sha256,
                         endpoint_snapshot, destination_revision)
                    SELECT :tenant, :request, destination_id, :event, :digest, endpoint_snapshot, destination_revision
                    FROM ops_workflow_versions WHERE tenant_id = :tenant AND id = :version
                """, tenant=tenant_id, request=submitted["id"], event=submitted["logical_event_id"],
                    digest=canonical_sha256(receiver_body(submitted)), version=submitted["workflow_version_id"])
            else:
                run(connection, """
                    UPDATE ops_step_executions SET status = 'cancelled', finished_at = now()
                    WHERE tenant_id = :tenant AND request_id = :request AND position = 3
                """, tenant=tenant_id, request=submitted["id"])
            save_state(connection, tenant_id, next_request, job)
            topic = "approval." + next_approval.status
            event(connection, tenant_id, submitted["id"], topic)
            audit(connection, tenant_id, actor, topic, "request", submitted["id"])
            run(connection, """
                INSERT INTO notifications (tenant_id, user_id, topic, resource_kind, resource_id)
                VALUES (:tenant, :user, :topic, 'request', :request)
            """, tenant=tenant_id, user=submitted["submitted_by"], topic=topic, request=submitted["id"])
            return updated

        return idempotent(connection, request, tenant_id, actor, f"approval.decide:{approval_id}",
                          data.model_dump(mode="json"), 200, apply)
