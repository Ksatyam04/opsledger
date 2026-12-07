"""Private CSV intake, persisted row review and transactional confirmation."""

from email import policy
from email.parser import BytesParser
from hashlib import sha256
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from pydantic import Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from backend.app.access import (
    CONTRIBUTORS, BrowserRoute, Db, Limit, Problem, StrictBody, audit, csrf_header,
    idempotent, private_response, tenant_access,
)
from backend.app.canonical import canonical_sha256
from backend.app.db import run
from backend.app.imports import MAX_SOURCE_ROWS, MAX_UPLOAD_BYTES
from backend.app.requests import create_requests, current_definition
from backend.app.workflow_values import Digest, json_value, page, receipt, require_row


intake = APIRouter(prefix="/api/v1/tenants/{tenant_id}/imports")
router = APIRouter(prefix="/api/v1/tenants/{tenant_id}/imports", route_class=BrowserRoute)

IMPORT_FIELDS = """
    i.id, i.workflow_version_id, i.status, i.source_rows, i.valid_rows,
    i.source_rows - i.valid_rows AS rejected_rows, i.created_at, i.job_id,
    i.report->>'error_code' AS error_code, j.status AS job_status
"""


class Confirmation(StrictBody):
    expected_file_sha256: Digest
    selected_source_rows: list[Annotated[int, Field(ge=1, le=MAX_SOURCE_ROWS)]] = Field(
        min_length=1, max_length=MAX_SOURCE_ROWS,
    )


def multipart_fields(content_type, body):
    # The HTTP body is bounded before MIME parsing. Browser forms only need
    # two raw parts, with no MIME transfer encodings or nested messages.
    def malformed():
        return Problem(422, "INVALID_UPLOAD", "Send one CSV file and one published workflow version.")

    if len(content_type) > 200 or not content_type.isascii() or "\r" in content_type or "\n" in content_type:
        raise malformed()
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + body,
    )
    if message.defects or not message.is_multipart():
        raise malformed()
    fields = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if (part.defects or part.is_multipart() or part.get_content_disposition() != "form-data"
                or name not in {"file", "workflow_version_id"} or name in fields
                or part.get("Content-Transfer-Encoding") is not None):
            raise malformed()
        fields[name] = part.get_payload(decode=True)
    if fields.keys() != {"file", "workflow_version_id"}:
        raise malformed()
    if len(fields["file"]) > MAX_UPLOAD_BYTES:
        raise Problem(413, "FILE_TOO_LARGE", "Choose a CSV file of at most 5 MiB.")
    try:
        version = UUID(fields["workflow_version_id"].decode("ascii"))
    except ValueError:
        raise malformed() from None
    return version, fields["file"]


@intake.post("", status_code=202)
async def upload(request: Request, tenant_id: UUID, db: Db):
    csrf_header(request)
    content_type = request.headers.get("content-type", "")
    if content_type.partition(";")[0].strip().lower() != "multipart/form-data":
        raise Problem(415, "MULTIPART_REQUIRED", "Upload the CSV as multipart form data.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_UPLOAD_BYTES + 8192:
            raise Problem(413, "FILE_TOO_LARGE", "Choose a CSV file of at most 5 MiB.")
        body.extend(chunk)
    return await run_in_threadpool(stage_upload, request, db, tenant_id, content_type, body)


def stage_upload(request, db, tenant, content_type, body):
    version, source = multipart_fields(content_type, body)
    digest = sha256(source).hexdigest()
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant, CONTRIBUTORS, mutation=True)

        def apply():
            current_definition(connection, tenant, version)
            storage_key = f"ops-import/{version}/{digest}"
            file_id = run(connection, """
                INSERT INTO stored_files (tenant_id, storage_key, sha256, mime_type, size_bytes, status, created_by)
                VALUES (:tenant, :key, :digest, 'text/csv', :size, 'quarantined', :actor)
                ON CONFLICT (tenant_id, storage_key) DO NOTHING RETURNING id
            """, tenant=tenant, key=storage_key, digest=digest, size=len(source), actor=actor).scalar_one_or_none()
            if file_id is None:
                existing = run(connection, """
                    SELECT i.id, i.job_id FROM stored_files f JOIN ops_imports i
                      ON i.tenant_id = f.tenant_id AND i.stored_file_id = f.id
                    WHERE f.tenant_id = :tenant AND f.storage_key = :key
                """, tenant=tenant, key=storage_key).mappings().one()
                return receipt(existing["job_id"], existing["id"])

            import_id = uuid4()
            job_id = run(connection, """
                INSERT INTO job_runs (tenant_id, kind, payload, requested_by)
                VALUES (:tenant, 'ops.import_validate', jsonb_build_object('import_id', CAST(:id AS text)), :actor)
                RETURNING id
            """, tenant=tenant, id=import_id, actor=actor).scalar_one()
            run(connection, """
                INSERT INTO ops_imports (id, tenant_id, workflow_version_id, stored_file_id, job_id, status, created_by)
                VALUES (:id, :tenant, :version, :file, :job, 'validating', :actor)
            """, tenant=tenant, id=import_id, version=version, file=file_id, job=job_id, actor=actor)
            run(connection, """
                INSERT INTO ops_import_sources (tenant_id, import_id, content) VALUES (:tenant, :id, :source)
            """, tenant=tenant, id=import_id, source=source)
            audit(connection, tenant, actor, "import.uploaded", "import", import_id)
            return receipt(job_id, import_id)

        return idempotent(connection, request, tenant, actor, "import.upload",
                          {"version": str(version), "sha256": digest}, 202, apply)


@router.get("")
def list_imports(request: Request, tenant_id: UUID, db: Db, limit: Limit = 25, cursor: UUID | None = None):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        rows = run(connection, f"""
            SELECT {IMPORT_FIELDS} FROM ops_imports i JOIN job_runs j ON j.tenant_id = i.tenant_id AND j.id = i.job_id
            WHERE i.tenant_id = :tenant
              AND (CAST(:cursor AS uuid) IS NULL OR (i.created_at, i.id) < (
                  SELECT created_at, id FROM ops_imports WHERE tenant_id = :tenant AND id = :cursor
              ))
            ORDER BY i.created_at DESC, i.id DESC LIMIT :limit
        """, tenant=tenant_id, cursor=cursor, limit=limit + 1).mappings().all()
        return private_response(page(rows, limit))


@router.get("/{import_id}")
def import_detail(request: Request, tenant_id: UUID, import_id: UUID, db: Db):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        row = require_row(run(connection, f"""
            SELECT {IMPORT_FIELDS}, f.sha256 AS file_sha256, i.confirmation_result,
              COALESCE((
                  SELECT jsonb_agg(jsonb_build_object(
                      'source_row', r.source_row, 'payload', r.validated_payload, 'error_code', r.error_code,
                      'request_id', r.request_id) ORDER BY r.source_row)
                  FROM ops_import_rows r WHERE r.tenant_id = i.tenant_id AND r.import_id = i.id
              ), '[]'::jsonb) AS rows
            FROM ops_imports i
            JOIN job_runs j ON j.tenant_id = i.tenant_id AND j.id = i.job_id
            JOIN stored_files f ON f.tenant_id = i.tenant_id AND f.id = i.stored_file_id
            WHERE i.tenant_id = :tenant AND i.id = :id
        """, tenant=tenant_id, id=import_id).mappings().one_or_none(),
            "IMPORT_NOT_FOUND", "Import was not found.")
        return private_response(dict(row))


@router.get("/{import_id}/errors")
def import_errors(request: Request, tenant_id: UUID, import_id: UUID, db: Db):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        require_row(run(connection, """
            SELECT id FROM ops_imports WHERE tenant_id = :tenant AND id = :id
        """, tenant=tenant_id, id=import_id).scalar_one_or_none(), "IMPORT_NOT_FOUND", "Import was not found.")
        rows = run(connection, """
            SELECT source_row, error_code FROM ops_import_rows
            WHERE tenant_id = :tenant AND import_id = :id AND error_code IS NOT NULL ORDER BY source_row
        """, tenant=tenant_id, id=import_id).all()
        if not rows:
            raise Problem(404, "IMPORT_ERRORS_NOT_FOUND", "No row error report is available.")
        # Only server-generated codes and record numbers enter the spreadsheet.
        report = "source_row,error_code\r\n" + "".join(f"{row},{code}\r\n" for row, code in rows)
        return Response(report, media_type="text/csv", headers={
            "Cache-Control": "no-store", "Content-Disposition": 'attachment; filename="opsledger-import-errors.csv"',
            "X-Content-Type-Options": "nosniff",
        })


@router.post("/{import_id}/confirm", status_code=202)
def confirm(request: Request, tenant_id: UUID, import_id: UUID, data: Confirmation, db: Db):
    selected = sorted(set(data.selected_source_rows))
    if len(selected) != len(data.selected_source_rows):
        raise Problem(422, "DUPLICATE_SELECTION", "Choose each source row at most once.")
    selection = {"import_id": str(import_id), "file_sha256": data.expected_file_sha256, "source_rows": selected}
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, CONTRIBUTORS, mutation=True)

        def apply():
            # The row lock spans both the result and all mapped requests.
            # Actor-scoped idempotency alone cannot serialize distinct editors.
            staged = require_row(run(connection, """
                SELECT i.status, i.workflow_version_id, i.confirmation_sha256, i.confirmation_result, f.sha256
                FROM ops_imports i JOIN stored_files f ON f.tenant_id = i.tenant_id AND f.id = i.stored_file_id
                WHERE i.tenant_id = :tenant AND i.id = :id FOR UPDATE OF i
            """, tenant=tenant_id, id=import_id).mappings().one_or_none(),
                "IMPORT_NOT_FOUND", "Import was not found.")
            if staged["sha256"] != data.expected_file_sha256:
                raise Problem(409, "IMPORT_FILE_MISMATCH", "Reload the import to review its source file.")
            fingerprint = canonical_sha256(selection)
            if staged["status"] == "submitted":
                if staged["confirmation_sha256"] == fingerprint:
                    return staged["confirmation_result"]
                raise Problem(409, "IMPORT_ALREADY_FINALIZED", "Another confirmation finalized a different row selection.")
            if staged["status"] != "review":
                raise Problem(409, "IMPORT_NOT_READY", "The import is unavailable for row confirmation.")
            rows = run(connection, """
                SELECT source_row, validated_payload->'adjustment' AS payload FROM ops_import_rows
                WHERE tenant_id = :tenant AND import_id = :id AND source_row = ANY(:selected)
                  AND error_code IS NULL ORDER BY source_row
            """, tenant=tenant_id, id=import_id, selected=selected).mappings().all()
            if len(rows) != len(selected):
                raise Problem(422, "INVALID_IMPORT_SELECTION", "Select only valid rows from this import.")
            receipts = create_requests(connection, tenant_id, actor, staged["workflow_version_id"],
                                       [row["payload"] for row in rows])
            mapped = [{"source_row": row, "request_id": created["resource_id"]}
                      for row, created in zip(selected, receipts, strict=True)]
            run(connection, """
                UPDATE ops_import_rows r SET request_id = selected.request_id
                FROM jsonb_to_recordset(CAST(:mapping AS jsonb)) AS selected(source_row int, request_id uuid)
                WHERE r.tenant_id = :tenant AND r.import_id = :id AND r.source_row = selected.source_row
            """, tenant=tenant_id, id=import_id, mapping=json_value(mapped))
            result = {"import_id": str(import_id), "request_count": len(mapped), "requests": mapped}
            run(connection, """
                UPDATE ops_imports SET status = 'submitted', confirmation_sha256 = :digest,
                  confirmation_result = CAST(:result AS jsonb), confirmed_at = now(), confirmed_by = :actor
                WHERE tenant_id = :tenant AND id = :id
            """, tenant=tenant_id, id=import_id, digest=fingerprint, result=json_value(result), actor=actor)
            audit(connection, tenant_id, actor, "import.submitted", "import", import_id)
            return result

        return idempotent(connection, request, tenant_id, actor, "import.confirm", selection, 202, apply)
