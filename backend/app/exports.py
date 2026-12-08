"""Queue, generate and serve immutable tenant-authorized CSV exports."""

import csv
from datetime import datetime
from hashlib import sha256
from io import StringIO
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from pydantic import AwareDatetime, Field, StringConstraints
from starlette.responses import Response

from backend.app.access import DB_TEXT_PATTERN, BrowserRoute, Db, Problem, StrictBody, idempotent, private_response, tenant_access
from backend.app.activity import AUDIT_FILTER
from backend.app.db import run
from backend.app.requests import REQUEST_FILTER, VERSION_JOIN, date_bounds, request_filters
from backend.app.workflow_values import RequestStatus, WireUUID, bind_tenant, json_value, receipt, require_row


router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", route_class=BrowserRoute)
MAX_ROWS = 10_000
MAX_BYTES = 8 * 1024 * 1024
CSV_TYPE = "text/csv; charset=utf-8"
JOB_KIND = "ops.export"
INVISIBLE_PREFIX = "\u200b\u200c\u200d\u2060\ufeff"


class ExportInput(StrictBody):
    kind: Literal["requests", "audit"]
    status: RequestStatus | None = None
    created_from: Annotated[AwareDatetime, Field(strict=False)] | None = None
    created_to: Annotated[AwareDatetime, Field(strict=False)] | None = None
    workflow_version_id: WireUUID | None = None
    submitted_by: WireUUID | None = None
    q: Annotated[str, StringConstraints(max_length=100, pattern=DB_TEXT_PATTERN)] | None = None


class ExportError(Exception):
    pass


@router.post("/exports", status_code=202)
def create_export(request: Request, tenant_id: UUID, data: ExportInput, db: Db):
    date_bounds(data.created_from, data.created_to)
    if data.kind == "audit" and any(
        value is not None for value in (data.status, data.workflow_version_id, data.submitted_by, data.q)
    ):
        raise Problem(422, "EXPORT_FILTER_INVALID", "Audit exports accept date filters only.")
    payload = data.model_dump(mode="json")
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, mutation=True)

        def apply():
            export_id = uuid4()
            run(connection, """
                INSERT INTO job_runs (id, tenant_id, kind, payload, requested_by)
                VALUES (:id, :tenant, :kind, CAST(:payload AS jsonb), :actor)
            """, id=export_id, tenant=tenant_id, kind=JOB_KIND, payload=json_value(payload), actor=actor)
            return receipt(export_id, export_id)

        return idempotent(connection, request, tenant_id, actor, "export.create", payload, 202, apply)


@router.get("/jobs/{job_id}")
def get_job(request: Request, tenant_id: UUID, job_id: UUID, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id)
        job = run(connection, """
            SELECT id, kind, status, progress, attempt_count, error_code, created_at, updated_at
            FROM job_runs WHERE tenant_id = :tenant AND id = :id
              AND (kind <> :export OR requested_by = :actor)
        """, tenant=tenant_id, id=job_id, export=JOB_KIND, actor=actor).mappings().one_or_none()
        return private_response(require_row(job, "JOB_NOT_FOUND", "Job was not found."))


@router.get("/exports/{export_id}/download")
def download_export(request: Request, tenant_id: UUID, export_id: UUID, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id)
        artifact = run(connection, """
            SELECT a.content, f.sha256, f.size_bytes, j.payload->>'kind' AS kind
            FROM ops_export_artifacts a JOIN stored_files f
              ON f.tenant_id = a.tenant_id AND f.id = a.file_id
            JOIN job_runs j ON j.tenant_id = a.tenant_id AND j.id = a.file_id
            WHERE a.tenant_id = :tenant AND a.file_id = :id AND a.expires_at > clock_timestamp()
              AND f.created_by = :actor AND j.requested_by = :actor AND f.status = 'available'
              AND j.kind = :kind AND j.status = 'succeeded'
        """, tenant=tenant_id, id=export_id, actor=actor, kind=JOB_KIND).mappings().one_or_none()
    require_row(artifact, "EXPORT_NOT_FOUND", "This export is unavailable or has expired.")
    content = artifact["content"]
    if len(content) != artifact["size_bytes"] or sha256(content).hexdigest() != artifact["sha256"]:
        raise Problem(503, "EXPORT_UNAVAILABLE", "The stored export could not be verified.")
    filename = "opsledger-requests.csv" if artifact["kind"] == "requests" else "opsledger-audit.csv"
    return Response(content, media_type=CSV_TYPE, headers={
        "Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Content-Type-Options": "nosniff",
    })


def export_member(connection, tenant, actor, *, lock=False):
    return run(connection, """
        SELECT true FROM memberships m JOIN users u ON u.id = m.user_id
        WHERE m.tenant_id = :tenant AND m.user_id = :actor AND m.active AND u.disabled_at IS NULL
    """ + (" FOR SHARE OF m" if lock else ""), tenant=tenant, actor=actor).scalar_one_or_none()


def csv_cell(value):
    if not isinstance(value, str):
        return value.isoformat() if isinstance(value, datetime) else value
    for index, character in enumerate(value):
        if character.isspace() or ord(character) < 32 or character in INVISIBLE_PREFIX:
            continue
        if character in "=+-@＝＋－＠" or any(prefix in value[:index] for prefix in "\t\r\n"):
            return "'" + value
        break
    else:
        if any(prefix in value for prefix in "\t\r\n"):
            return "'" + value
    return value


def build_export(db, job):
    tenant = job["tenant_id"]
    data = ExportInput.model_validate(job["payload"])
    with db.transaction() as connection:
        bind_tenant(connection, tenant)
        if not export_member(connection, tenant, job["requested_by"]):
            raise ExportError("EXPORT_ACCESS_ENDED")
        if data.kind == "requests":
            filters = request_filters(data.status, data.workflow_version_id, data.submitted_by,
                                      data.created_from, data.created_to, data.q)
            result = run(connection, f"""
                WITH matching AS (SELECT * FROM ops_requests WHERE {REQUEST_FILTER}
                    ORDER BY created_at DESC, id DESC LIMIT :limit)
                SELECT r.id, r.payload->>'sku' AS sku, CAST(r.payload->>'delta' AS integer) AS delta,
                    r.payload->>'reason' AS reason, r.status, r.submitted_by, r.created_at, r.updated_at,
                    r.workflow_version_id, v.version_no, v.workflow_name_snapshot, recent.topic AS last_event
                FROM matching r {VERSION_JOIN}
                LEFT JOIN LATERAL (
                    SELECT topic FROM tenant_events WHERE tenant_id = r.tenant_id AND payload ? 'request_id'
                      AND payload->>'request_id' = CAST(r.id AS text)
                    ORDER BY id DESC LIMIT 1
                ) recent ON true
                ORDER BY r.created_at DESC, r.id DESC
            """, **filters, tenant=tenant, limit=MAX_ROWS + 1)
        else:
            result = run(connection, f"""
                WITH matching AS (SELECT * FROM audit_events WHERE {AUDIT_FILTER}
                    ORDER BY created_at DESC, id DESC LIMIT :limit)
                SELECT a.id, a.actor_id, a.action, a.resource_kind, a.resource_id, a.trace_id, a.created_at,
                    CASE WHEN a.resource_kind = 'workflow_version' THEN a.resource_id
                         ELSE r.workflow_version_id END AS workflow_version_id
                FROM matching a LEFT JOIN ops_requests r ON a.resource_kind = 'request'
                  AND r.tenant_id = a.tenant_id AND r.id = a.resource_id
                ORDER BY a.created_at DESC, a.id DESC
            """, **date_bounds(data.created_from, data.created_to), tenant=tenant, limit=MAX_ROWS + 1)
        columns = list(result.keys())
        rows = result.all()
    if len(rows) > MAX_ROWS:
        raise ExportError("EXPORT_TOO_LARGE")
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(columns)
    writer.writerows([csv_cell(value) for value in row] for row in rows)
    content = output.getvalue().encode("utf-8")
    if len(content) > MAX_BYTES:
        raise ExportError("EXPORT_TOO_LARGE")
    return content, len(rows)


def publish_export(connection, job, content):
    tenant, actor, file_id = job["tenant_id"], job["requested_by"], job["id"]
    run(connection, """
        INSERT INTO stored_files (id, tenant_id, storage_key, sha256, mime_type, size_bytes, status, created_by)
        VALUES (:id, :tenant, :storage, :digest, :mime, :size, 'available', :actor)
    """, id=file_id, tenant=tenant, storage=f"exports/{file_id}", digest=sha256(content).hexdigest(),
        mime=CSV_TYPE, size=len(content), actor=actor)
    run(connection, """
        INSERT INTO ops_export_artifacts (tenant_id, file_id, content, expires_at)
        VALUES (:tenant, :id, :content, clock_timestamp() + interval '24 hours')
    """, tenant=tenant, id=file_id, content=content)


def expire_exports(db, tenant):
    with db.transaction() as connection:
        bind_tenant(connection, tenant)
        run(connection, """
            WITH removed AS (
                DELETE FROM ops_export_artifacts
                WHERE tenant_id = :tenant AND expires_at <= clock_timestamp() RETURNING file_id
            )
            UPDATE stored_files SET status = 'deleted'
            WHERE tenant_id = :tenant AND id IN (SELECT file_id FROM removed)
        """, tenant=tenant)
