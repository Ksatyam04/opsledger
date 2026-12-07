"""Validate a staged CSV outside the worker claim and publication transactions."""

from dataclasses import asdict
from hashlib import sha256
from uuid import UUID

from backend.app.access import audit
from backend.app.db import run
from backend.app.imports import AdjustmentLimits, ImportFileError, validate_import_csv
from backend.app.workflow_values import bind_tenant, json_value


def validate_source(db, job):
    tenant, import_id = job["tenant_id"], UUID(job["payload"]["import_id"])
    with db.transaction() as connection:
        bind_tenant(connection, tenant)
        staged = run(connection, """
            SELECT s.content, f.sha256, v.definition
            FROM ops_imports i
            JOIN ops_import_sources s ON s.tenant_id = i.tenant_id AND s.import_id = i.id
            JOIN stored_files f ON f.tenant_id = i.tenant_id AND f.id = i.stored_file_id
            JOIN ops_workflow_versions v ON v.tenant_id = i.tenant_id AND v.id = i.workflow_version_id
            WHERE i.tenant_id = :tenant AND i.id = :id AND i.job_id = :job AND i.status = 'validating'
        """, tenant=tenant, id=import_id, job=job["id"]).mappings().one_or_none()
    if staged is None:
        raise ImportFileError("IMPORT_SOURCE_UNAVAILABLE")
    if sha256(staged["content"]).hexdigest() != staged["sha256"]:
        raise ImportFileError("IMPORT_SOURCE_MISMATCH")

    def known_skus(candidates):
        with db.transaction() as connection:
            bind_tenant(connection, tenant)
            return set(run(connection, """
                SELECT sku FROM ops_inventory_items WHERE tenant_id = :tenant AND sku = ANY(:candidates)
            """, tenant=tenant, candidates=list(candidates)).scalars())

    definition = staged["definition"]
    return validate_import_csv(staged["content"], known_skus=known_skus, limits=AdjustmentLimits(
        maximum_absolute_delta=definition["maximum_absolute_delta"],
        minimum_reason_length=definition["minimum_reason_length"],
    ))


def publish_validation(connection, job, result=None, error=None):
    """Publish rows and counts only while the caller holds the current job lease."""
    tenant, import_id = job["tenant_id"], UUID(job["payload"]["import_id"])
    file_id = run(connection, """
        UPDATE ops_imports SET status = :status, source_rows = :source_rows, valid_rows = :valid_rows,
          report = CAST(:report AS jsonb)
        WHERE tenant_id = :tenant AND id = :id AND job_id = :job AND status = 'validating'
        RETURNING stored_file_id
    """, tenant=tenant, id=import_id, job=job["id"], status="failed" if error else "review",
        source_rows=result.source_rows if result else 0, valid_rows=result.valid_rows if result else 0,
        report=json_value({"error_code": error})).scalar_one_or_none()
    if file_id is None:
        return
    if result and result.rows:
        rows = [{
            "source_row": row.source_row, "digest": row.row_sha256, "error_code": row.error_code,
            "payload": {"adjustment": asdict(row.payload), "client_row_id": row.client_row_id} if row.payload else None,
        } for row in result.rows]
        run(connection, """
            INSERT INTO ops_import_rows (tenant_id, import_id, source_row, row_sha256, validated_payload, error_code)
            SELECT :tenant, :id, source_row, digest, payload, error_code
            FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS entry(source_row int, digest text, payload jsonb, error_code text)
        """, tenant=tenant, id=import_id, rows=json_value(rows))
    run(connection, """
        DELETE FROM ops_import_sources WHERE tenant_id = :tenant AND import_id = :id
    """, tenant=tenant, id=import_id)
    run(connection, """
        UPDATE stored_files SET status = :status WHERE tenant_id = :tenant AND id = :id
    """, tenant=tenant, id=file_id, status="rejected" if error else "deleted")
    audit(connection, tenant, None, "import.validation_failed" if error else "import.validated", "import", import_id)
