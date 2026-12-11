"""Owner configuration and immutable inventory workflow publication."""

from uuid import UUID

from fastapi import APIRouter, Request
from sqlalchemy.exc import IntegrityError

from backend.app.access import (
    OWNERS, BrowserRoute, Db, Limit, Problem, StrictBody, audit, idempotent, private_response, tenant_access,
)
from backend.app.canonical import canonical_sha256
from backend.app.db import run
from backend.app.workflow_values import (
    CONTRACT, DESTINATION_TEMPLATE, KEY_VERSION, KEY_VERSIONS, SECRET_REF, Definition, Name, Note, RevisionInput, SigningVersion,
    json_value, page, require_row,
)


router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", route_class=BrowserRoute)
WORKFLOW_FIELDS = "id, name, description, draft_revision, draft_definition, published_version_id, archived_at IS NOT NULL AS archived"
VERSION_FIELDS = (
    "id, workflow_id, version_no, definition, definition_sha256, created_at, workflow_name_snapshot, "
    "workflow_description_snapshot, destination_id, destination_name_snapshot, endpoint_snapshot, destination_revision"
)
DESTINATION_FIELDS = "id, name, endpoint_url, enabled, revision, secret_version AS key_version"


class DestinationInput(StrictBody):
    name: Name
    endpoint_url: str
    secret_ref: str
    key_version: SigningVersion = KEY_VERSION


class DestinationChange(RevisionInput):
    name: Name
    enabled: bool


class WorkflowInput(StrictBody):
    name: Name
    description: Note = ""
    definition: Definition


class DraftInput(RevisionInput):
    workflow: WorkflowInput


def workflow(connection, tenant, workflow_id, *, lock=False):
    return require_row(run(connection, f"""
        SELECT {WORKFLOW_FIELDS} FROM ops_workflows WHERE tenant_id = :tenant AND id = :workflow
    """ + (" FOR UPDATE" if lock else ""), tenant=tenant, workflow=workflow_id).mappings().one_or_none(),
        "WORKFLOW_NOT_FOUND", "Workflow was not found.")


def destination(connection, tenant, destination_id, *, lock=False):
    row = run(connection, """
        SELECT * FROM ops_destinations WHERE tenant_id = :tenant AND id = :destination AND enabled
    """ + (" FOR SHARE" if lock else ""), tenant=tenant, destination=destination_id).mappings().one_or_none()
    if row is None:
        raise Problem(422, "DESTINATION_UNAVAILABLE", "Choose an enabled destination in this workspace.")
    if row["endpoint_url"] != DESTINATION_TEMPLATE or row["secret_ref"] != SECRET_REF or row["secret_version"] not in KEY_VERSIONS:
        raise Problem(422, "DESTINATION_UNAVAILABLE", "Choose the configured local receiver.")
    return row


@router.get("/destinations")
def list_destinations(request: Request, tenant_id: UUID, db: Db, limit: Limit = 25, cursor: UUID | None = None):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        rows = run(connection, f"""
            SELECT {DESTINATION_FIELDS} FROM ops_destinations
            WHERE tenant_id = :tenant AND (CAST(:cursor AS uuid) IS NULL OR id > :cursor)
            ORDER BY id LIMIT :limit
        """, tenant=tenant_id, cursor=cursor, limit=limit + 1).mappings().all()
        return private_response(page(rows, limit))


@router.post("/destinations", status_code=201)
def create_destination(request: Request, tenant_id: UUID, data: DestinationInput, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            if data.endpoint_url != DESTINATION_TEMPLATE or data.secret_ref != SECRET_REF:
                raise Problem(422, "DESTINATION_UNAVAILABLE", "Use the configured local receiver and signing key reference.")
            row = run(connection, f"""
                INSERT INTO ops_destinations (tenant_id, name, endpoint_url, secret_ref, secret_version, created_by)
                VALUES (:tenant, :name, :endpoint_url, :secret_ref, :key_version, :actor)
                ON CONFLICT (tenant_id, name) DO NOTHING RETURNING {DESTINATION_FIELDS}
            """, tenant=tenant_id, actor=actor, **data.model_dump()).mappings().one_or_none()
            if row is None:
                raise Problem(409, "DESTINATION_EXISTS", "The destination name is already in use.")
            audit(connection, tenant_id, actor, "destination.created", "destination", row["id"])
            return row

        # Preserve request hashes from releases where v1 was implicit.
        material = data.model_dump(exclude={"key_version"}) if data.key_version == KEY_VERSION else data.model_dump()
        return idempotent(connection, request, tenant_id, actor, "destination.create", material, 201, apply)


@router.patch("/destinations/{destination_id}")
def edit_destination(request: Request, tenant_id: UUID, destination_id: UUID, data: DestinationChange, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            saved = require_row(run(connection, """
                SELECT revision FROM ops_destinations WHERE tenant_id = :tenant AND id = :destination FOR UPDATE
            """, tenant=tenant_id, destination=destination_id).mappings().one_or_none(),
                "DESTINATION_NOT_FOUND", "Destination was not found.")
            if saved["revision"] != data.expected_revision:
                raise Problem(409, "REVISION_CONFLICT", "The destination changed. Reload it before editing again.")
            try:
                row = run(connection, f"""
                    UPDATE ops_destinations SET name = :name, enabled = :enabled, revision = revision + 1
                    WHERE tenant_id = :tenant AND id = :destination RETURNING {DESTINATION_FIELDS}
                """, tenant=tenant_id, destination=destination_id, name=data.name, enabled=data.enabled).mappings().one()
            except IntegrityError as error:
                if getattr(error.orig, "sqlstate", None) == "23505":
                    raise Problem(409, "DESTINATION_EXISTS", "The destination name is already in use.") from None
                raise
            audit(connection, tenant_id, actor, "destination.updated", "destination", destination_id)
            return row

        return idempotent(connection, request, tenant_id, actor, f"destination.edit:{destination_id}",
                          data.model_dump(), 200, apply)


@router.get("/workflows")
def list_workflows(request: Request, tenant_id: UUID, db: Db, limit: Limit = 25, cursor: UUID | None = None):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        rows = run(connection, f"""
            SELECT {WORKFLOW_FIELDS} FROM ops_workflows
            WHERE tenant_id = :tenant AND (CAST(:cursor AS uuid) IS NULL OR id > :cursor)
            ORDER BY id LIMIT :limit
        """, tenant=tenant_id, cursor=cursor, limit=limit + 1).mappings().all()
        return private_response(page(rows, limit))


@router.post("/workflows", status_code=201)
def create_workflow(request: Request, tenant_id: UUID, data: WorkflowInput, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            destination(connection, tenant_id, data.definition.destination_id)
            row = run(connection, f"""
                INSERT INTO ops_workflows (tenant_id, name, description, draft_definition, created_by)
                VALUES (:tenant, :name, :description, CAST(:definition AS jsonb), :actor)
                RETURNING {WORKFLOW_FIELDS}
            """, tenant=tenant_id, actor=actor, name=data.name, description=data.description,
                definition=json_value(data.definition.model_dump(mode="json"))).mappings().one()
            audit(connection, tenant_id, actor, "workflow.created", "workflow", row["id"])
            return row

        return idempotent(connection, request, tenant_id, actor, "workflow.create", data.model_dump(mode="json"), 201, apply)


@router.get("/workflows/{workflow_id}")
def get_workflow(request: Request, tenant_id: UUID, workflow_id: UUID, db: Db):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        return private_response(workflow(connection, tenant_id, workflow_id))


def check_draft(connection, tenant, workflow_id, expected_revision):
    saved = workflow(connection, tenant, workflow_id, lock=True)
    if saved["archived"] or saved["draft_revision"] != expected_revision:
        raise Problem(409, "REVISION_CONFLICT", "The workflow draft changed. Reload it before trying again.")
    return saved


@router.put("/workflows/{workflow_id}/draft")
def save_draft(request: Request, tenant_id: UUID, workflow_id: UUID, data: DraftInput, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            check_draft(connection, tenant_id, workflow_id, data.expected_revision)
            update = data.workflow
            destination(connection, tenant_id, update.definition.destination_id)
            row = run(connection, f"""
                UPDATE ops_workflows SET name = :name, description = :description,
                    draft_definition = CAST(:definition AS jsonb), draft_revision = draft_revision + 1
                WHERE tenant_id = :tenant AND id = :workflow RETURNING {WORKFLOW_FIELDS}
            """, tenant=tenant_id, workflow=workflow_id, name=update.name, description=update.description,
                definition=json_value(update.definition.model_dump(mode="json"))).mappings().one()
            audit(connection, tenant_id, actor, "workflow.draft_saved", "workflow", workflow_id)
            return row

        return idempotent(connection, request, tenant_id, actor, f"workflow.save:{workflow_id}",
                          data.model_dump(mode="json"), 200, apply)


@router.post("/workflows/{workflow_id}/publish", status_code=201)
def publish(request: Request, tenant_id: UUID, workflow_id: UUID, data: RevisionInput, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            saved = check_draft(connection, tenant_id, workflow_id, data.expected_revision)
            definition = Definition.model_validate(saved["draft_definition"]).model_dump(mode="json")
            target = destination(connection, tenant_id, UUID(definition["destination_id"]), lock=True)
            version = run(connection, f"""
                INSERT INTO ops_workflow_versions
                    (tenant_id, workflow_id, version_no, contract_version, definition, definition_sha256,
                     destination_id, endpoint_snapshot, destination_revision, secret_ref_snapshot,
                     secret_version_snapshot, created_by, workflow_name_snapshot, workflow_description_snapshot,
                     destination_name_snapshot)
                SELECT :tenant, :workflow, COALESCE(max(version_no), 0) + 1, :contract, CAST(:definition AS jsonb),
                    :digest, :destination, :endpoint, :destination_revision, :secret_ref, :secret_version, :actor,
                    :workflow_name, :workflow_description, :destination_name
                FROM ops_workflow_versions WHERE tenant_id = :tenant AND workflow_id = :workflow
                RETURNING {VERSION_FIELDS}
            """, tenant=tenant_id, workflow=workflow_id, contract=CONTRACT, definition=json_value(definition),
                digest=canonical_sha256(definition), destination=target["id"], endpoint=target["endpoint_url"],
                destination_revision=target["revision"], secret_ref=target["secret_ref"],
                secret_version=target["secret_version"], actor=actor, workflow_name=saved["name"],
                workflow_description=saved["description"], destination_name=target["name"]).mappings().one()
            run(connection, """
                UPDATE ops_workflows SET published_version_id = :version, draft_revision = draft_revision + 1
                WHERE tenant_id = :tenant AND id = :workflow
            """, tenant=tenant_id, workflow=workflow_id, version=version["id"])
            audit(connection, tenant_id, actor, "workflow.published", "workflow_version", version["id"])
            return version

        return idempotent(connection, request, tenant_id, actor, f"workflow.publish:{workflow_id}",
                          data.model_dump(), 201, apply)


@router.get("/workflows/{workflow_id}/versions")
def list_versions(request: Request, tenant_id: UUID, workflow_id: UUID, db: Db,
                  limit: Limit = 25, cursor: UUID | None = None):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        workflow(connection, tenant_id, workflow_id)
        before = None
        if cursor is not None:
            before = run(connection, """
                SELECT version_no FROM ops_workflow_versions
                WHERE tenant_id = :tenant AND workflow_id = :workflow AND id = :cursor
            """, tenant=tenant_id, workflow=workflow_id, cursor=cursor).scalar_one_or_none()
            if before is None:
                raise Problem(422, "INVALID_VERSION_CURSOR", "That page link is unavailable for this workflow.")
        rows = run(connection, f"""
            SELECT {VERSION_FIELDS} FROM ops_workflow_versions
            WHERE tenant_id = :tenant AND workflow_id = :workflow
              AND (CAST(:before AS integer) IS NULL OR version_no < :before)
            ORDER BY version_no DESC LIMIT :limit
        """, tenant=tenant_id, workflow=workflow_id, before=before, limit=limit + 1).mappings().all()
        return private_response(page(rows, limit))
