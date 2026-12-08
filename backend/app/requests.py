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
from backend.app.transitions import RequestBinding, TransitionError, cancel_request, decide_approval, transition_request
from backend.app.workflow_values import (
    Digest, Note, Payload, RequestStatus, Revision, RevisionInput, WireUUID, approval_state, enqueue, event,
    json_value, page, payload_error, receipt, receiver_body, request_state, require_row, save_state,
)


router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", route_class=BrowserRoute)
REQUEST_FIELDS = ("id, workflow_version_id, logical_event_id, payload, payload_sha256, status, "
                  "revision, submitted_by, created_at, updated_at")
REQUEST_PROJECTION = "r." + REQUEST_FIELDS.replace(", ", ", r.")
VERSION_JOIN = """
    JOIN ops_workflow_versions v ON v.tenant_id = r.tenant_id AND v.id = r.workflow_version_id
"""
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


REQUEST_FILTER = """
    tenant_id = :tenant
    AND (CAST(:status AS text) IS NULL OR status = :status)
    AND (CAST(:version AS uuid) IS NULL OR workflow_version_id = :version)
    AND (CAST(:submitter AS uuid) IS NULL OR submitted_by = :submitter)
    AND (CAST(:created_from AS timestamptz) IS NULL OR created_at >= :created_from)
    AND (CAST(:created_to AS timestamptz) IS NULL OR created_at <= :created_to)
    AND (CAST(:query AS text) IS NULL OR strpos(lower(payload->>'sku'), lower(:query)) > 0
         OR strpos(lower(payload->>'reason'), lower(:query)) > 0
         OR strpos(CAST(id AS text), lower(:query)) > 0)
"""


def date_bounds(created_from, created_to):
    if any(value is not None and value.utcoffset() is None for value in (created_from, created_to)):
        raise Problem(422, "VALIDATION_FAILED", "Date filters require a time zone.")
    if created_from is not None and created_to is not None and created_from > created_to:
        raise Problem(422, "VALIDATION_FAILED", "The end of the date range must follow or equal its start.")
    return {"created_from": created_from, "created_to": created_to}


def request_filters(status, workflow_version_id, submitted_by, created_from, created_to, q):
    return {
        "status": status, "version": workflow_version_id, "submitter": submitted_by,
        **date_bounds(created_from, created_to), "query": (q or "").strip() or None,
    }


def find_request(connection, tenant, request_id, *, lock=False):
    return require_row(run(connection, """
        SELECT * FROM ops_requests WHERE tenant_id = :tenant AND id = :request
    """ + (" FOR UPDATE" if lock else ""), tenant=tenant, request=request_id).mappings().one_or_none(),
        "REQUEST_NOT_FOUND", "Request was not found.")


@router.get("/requests")
def list_requests(
    request: Request, tenant_id: UUID, db: Db, limit: Limit = 25,
    cursor: Annotated[str | None, Query(max_length=110)] = None,
    status: RequestStatus | None = None, workflow_version_id: UUID | None = None, submitted_by: UUID | None = None,
    created_from: datetime | None = None, created_to: datetime | None = None,
    q: Annotated[str | None, Query(max_length=100, pattern=DB_TEXT_PATTERN)] = None,
):
    filters = request_filters(status, workflow_version_id, submitted_by, created_from, created_to, q)
    scope = canonical_sha256([
        str(tenant_id), limit,
        *[value.isoformat() if isinstance(value, datetime)
          else str(value) if isinstance(value, UUID) else value for value in filters.values()],
    ])
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        anchor_time = anchor_id = None
        backwards = False
        if cursor is not None:
            anchor_time, anchor_id, backwards = queue_anchor(connection, tenant_id, cursor, scope)

        # Reverse the seek and scan together. Trim the lookahead row before
        # restoring display order so Previous returns the adjacent page.
        seek, order, opposite = (">", "ASC", "<=") if backwards else ("<", "DESC", ">=")
        rows = run(connection, f"""
            WITH matching AS NOT MATERIALIZED (
                SELECT * FROM ops_requests
                WHERE {REQUEST_FILTER}
            ), batch AS MATERIALIZED (
                SELECT * FROM matching
                WHERE CAST(:anchor_id AS uuid) IS NULL OR (created_at, id) {seek} (:anchor_time, :anchor_id)
                ORDER BY created_at {order}, id {order} LIMIT :fetch
            )
            SELECT {REQUEST_PROJECTION}, v.workflow_name_snapshot, v.version_no, recent.topic AS last_event,
                EXISTS (
                    SELECT FROM matching WHERE (created_at, id) {opposite} (:anchor_time, :anchor_id)
                ) AS has_opposite
            FROM batch r {VERSION_JOIN}
            LEFT JOIN LATERAL (
                SELECT topic FROM tenant_events
                WHERE tenant_id = r.tenant_id AND payload ? 'request_id'
                  AND payload->>'request_id' = CAST(r.id AS text)
                ORDER BY id DESC LIMIT 1
            ) recent ON true
            ORDER BY r.created_at {order}, r.id {order}
        """, tenant=tenant_id, anchor_time=anchor_time, anchor_id=anchor_id, fetch=limit + 1,
            **filters).mappings().all()
        items = [{key: value for key, value in row.items() if key != "has_opposite"} for row in rows[:limit]]
        if backwards:
            items.reverse()
        lookahead = len(rows) > limit
        has_opposite = bool(rows and rows[0]["has_opposite"])
        return private_response({
            "items": items,
            "previous_cursor": f"p.{items[0]['id']}.{scope}" if (lookahead if backwards else has_opposite) else None,
            "next_cursor": f"n.{items[-1]['id']}.{scope}" if (has_opposite if backwards else lookahead) else None,
        })


def queue_anchor(connection, tenant, cursor, scope):
    try:
        direction, raw_id, cursor_scope = cursor.split(".")
        anchor_id = UUID(raw_id)
    except ValueError:
        raise Problem(422, "INVALID_QUEUE_CURSOR", "That page link is unavailable. Return to the first page.") from None
    if cursor_scope == scope and direction in ("n", "p"):
        created_at = run(connection, """
            SELECT created_at FROM ops_requests WHERE tenant_id = :tenant AND id = :anchor
        """, tenant=tenant, anchor=anchor_id).scalar_one_or_none()
        if created_at is not None:
            return created_at, anchor_id, direction == "p"
    raise Problem(422, "INVALID_QUEUE_CURSOR", "That page link is unavailable. Return to the first page.")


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
        record = require_row(run(connection, f"""
            SELECT {REQUEST_PROJECTION}, v.workflow_name_snapshot, v.version_no,
                v.destination_id, v.destination_revision, v.destination_name_snapshot, v.endpoint_snapshot
            FROM ops_requests r {VERSION_JOIN}
            WHERE r.tenant_id = :tenant AND r.id = :request
        """, tenant=tenant_id, request=request_id).mappings().one_or_none(),
            "REQUEST_NOT_FOUND", "Request was not found.")
        return private_response(record)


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
        return private_response(delivery_summary(connection, tenant_id, request_id))


def delivery_summary(connection, tenant, request_id):
    return run(connection, """
        SELECT d.id, d.status, d.logical_event_id, d.acknowledged_at, j.result AS receipt, j.error_code,
            (r.status = 'failed' AND (j.status = 'dead_letter' OR
                (d.status = 'unknown' AND j.error_code IS NOT DISTINCT FROM 'RECEIVER_REJECTED'))) AS retryable
        FROM ops_deliveries d
        JOIN ops_requests r ON r.tenant_id = d.tenant_id AND r.id = d.request_id
        JOIN ops_step_executions s ON s.tenant_id = d.tenant_id AND s.request_id = d.request_id AND s.position = 3
        JOIN job_runs j ON j.tenant_id = s.tenant_id AND j.id = s.job_id
        WHERE d.tenant_id = :tenant AND d.request_id = :request
    """, tenant=tenant, request=request_id).mappings().one_or_none()


@router.get("/deliveries/{delivery_id}/attempts")
def delivery_attempts(request: Request, tenant_id: UUID, delivery_id: UUID, db: Db,
                      limit: Limit = 25, cursor: UUID | None = None):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        params = {"tenant": tenant_id, "delivery": delivery_id}
        require_row(run(connection, """
            SELECT id FROM ops_deliveries WHERE tenant_id = :tenant AND id = :delivery
        """, **params).scalar_one_or_none(), "DELIVERY_NOT_FOUND", "Delivery was not found.")
        after = 0
        if cursor is not None:
            after = run(connection, """
                SELECT attempt_no FROM ops_delivery_attempts
                WHERE tenant_id = :tenant AND delivery_id = :delivery AND id = :cursor
            """, **params, cursor=cursor).scalar_one_or_none()
            if after is None:
                raise Problem(422, "INVALID_CURSOR", "The cursor does not belong to this delivery.")
        rows = run(connection, """
            SELECT a.id, a.attempt_no, a.started_at, a.finished_at, a.http_status, a.error_code,
                   j.lease_expires_at
            FROM ops_delivery_attempts a
            JOIN job_attempts ja ON ja.tenant_id = a.tenant_id AND ja.id = a.job_attempt_id
            LEFT JOIN job_runs j ON j.tenant_id = ja.tenant_id AND j.id = ja.job_id
                AND j.lease_token = ja.lease_token AND j.status = 'running' AND a.finished_at IS NULL
            WHERE a.tenant_id = :tenant AND a.delivery_id = :delivery AND a.attempt_no > :after
            ORDER BY a.attempt_no LIMIT :limit
        """, **params, after=after, limit=limit + 1).mappings().all()
        return private_response(page(rows, limit))


def request_approval(connection, tenant, request_id):
    return run(connection, """
        SELECT * FROM ops_approvals WHERE tenant_id = :tenant AND request_id = :request FOR UPDATE
    """, tenant=tenant, request=request_id).mappings().one_or_none()


@router.post("/requests/{request_id}/cancel")
def cancel(request: Request, tenant_id: UUID, request_id: UUID, data: RevisionInput, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, CONTRIBUTORS, mutation=True)

        def apply():
            # Match the worker's job -> request lock order. Recheck the active
            # job after locking the request in case a decision ran in between.
            observed = find_request(connection, tenant_id, request_id)
            job_id = observed["active_job_id"]
            if job_id is not None:
                run(connection, """
                    SELECT id FROM job_runs WHERE tenant_id = :tenant AND id = :job FOR UPDATE
                """, tenant=tenant_id, job=job_id).scalar_one()
            submitted = find_request(connection, tenant_id, request_id, lock=True)
            if submitted["active_job_id"] != job_id:
                raise Problem(409, "REVISION_CONFLICT", "The request changed. Reload it before cancelling.")
            approval = request_approval(connection, tenant_id, request_id)
            delivery = delivery_summary(connection, tenant_id, request_id)
            try:
                state, next_approval = cancel_request(
                    request_state(submitted), approval_state(approval) if approval else None,
                    expected_revision=data.expected_revision, delivery_status=delivery["status"] if delivery else None,
                )
            except TransitionError as error:
                raise Problem(409, error.code, "Cancellation is available only before dispatch. Reload the request.") from None
            params = {"tenant": tenant_id, "request": request_id}
            if next_approval and next_approval.status == "cancelled":
                run(connection, """
                    UPDATE ops_approvals SET status = 'cancelled', revision = :revision
                    WHERE tenant_id = :tenant AND id = :id
                """, tenant=tenant_id, id=approval["id"], revision=next_approval.revision)
            if job_id is not None:
                run(connection, """
                    UPDATE job_attempts SET outcome = 'cancelled', finished_at = now()
                    WHERE tenant_id = :tenant AND job_id = :job AND finished_at IS NULL
                """, tenant=tenant_id, job=job_id)
                run(connection, """
                    UPDATE job_runs SET status = 'cancelled', lease_token = NULL, lease_expires_at = NULL, updated_at = now()
                    WHERE tenant_id = :tenant AND id = :job AND status IN ('queued', 'running')
                """, tenant=tenant_id, job=job_id)
            run(connection, """
                UPDATE ops_step_executions SET status = 'cancelled', finished_at = now()
                WHERE tenant_id = :tenant AND request_id = :request AND status IN ('pending', 'running', 'waiting')
            """, **params)
            save_state(connection, tenant_id, state)
            event(connection, tenant_id, request_id, "request.cancelled")
            audit(connection, tenant_id, actor, "request.cancelled", "request", request_id)
            updated = find_request(connection, tenant_id, request_id)
            return {key: updated[key] for key in REQUEST_FIELDS.split(", ")}

        return idempotent(connection, request, tenant_id, actor, f"request.cancel:{request_id}",
                          data.model_dump(mode="json"), 200, apply)


@router.post("/requests/{request_id}/retry", status_code=202)
def retry(request: Request, tenant_id: UUID, request_id: UUID, data: RevisionInput, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            submitted = find_request(connection, tenant_id, request_id, lock=True)
            approval = request_approval(connection, tenant_id, request_id)
            delivery = delivery_summary(connection, tenant_id, request_id)
            try:
                state = transition_request(
                    request_state(submitted), "retry", approval=approval_state(approval) if approval else None,
                    delivery_status=delivery["status"] if delivery else None,
                    expected_revision=data.expected_revision, recoverable=bool(delivery and delivery["retryable"]),
                )
            except TransitionError as error:
                raise Problem(409, error.code, "Retry requires a recoverable delivery and the current request revision.") from None
            job = enqueue(connection, tenant_id, request_id, actor, "ops.deliver")
            run(connection, """
                UPDATE ops_step_executions SET job_id = :job, status = 'pending', finished_at = NULL, error_code = NULL
                WHERE tenant_id = :tenant AND request_id = :request AND position = 3
            """, tenant=tenant_id, request=request_id, job=job)
            save_state(connection, tenant_id, state, job)
            event(connection, tenant_id, request_id, "delivery.retry_requested")
            audit(connection, tenant_id, actor, "delivery.retry_requested", "request", request_id)
            return receipt(job, request_id)

        return idempotent(connection, request, tenant_id, actor, f"request.retry:{request_id}",
                          data.model_dump(mode="json"), 202, apply)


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
            request_id = require_row(run(connection, """
                SELECT request_id FROM ops_approvals WHERE tenant_id = :tenant AND id = :approval
            """, **params).scalar_one_or_none(), "APPROVAL_NOT_FOUND", "Approval was not found.")
            submitted = find_request(connection, tenant_id, request_id, lock=True)
            approval = require_row(run(connection, """
                SELECT * FROM ops_approvals WHERE tenant_id = :tenant AND id = :approval FOR UPDATE
            """, **params).mappings().one_or_none(), "APPROVAL_NOT_FOUND", "Approval was not found.")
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
