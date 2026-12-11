"""Validated values and persistence helpers shared by the workflow stages."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StringConstraints, field_validator

from backend.app.access import DB_TEXT_PATTERN, Problem, StrictBody
from backend.app.canonical import canonical_json
from backend.app.db import run
from backend.app.transitions import ApprovalState, RequestBinding, RequestState


CONTRACT = "inventory.adjustment.v1"
DESTINATION_TEMPLATE = "http://127.0.0.1:8111/receiver/v1/tenants/{tenant_id}/adjustments"
SECRET_REF = "OPSLEDGER_RECEIVER_KEY"
KEY_VERSION = "v1"
ROTATED_KEY_VERSION = "v2"
ROTATED_SECRET_REF = "OPSLEDGER_RECEIVER_KEY_V2"
KEY_VERSIONS = (KEY_VERSION, ROTATED_KEY_VERSION)
SigningVersion = Literal["v1", "v2"]
WireUUID = Annotated[UUID, Field(strict=False)]
Revision = Annotated[int, Field(ge=1, le=2_147_483_647)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=DB_TEXT_PATTERN)]
Note = Annotated[str, StringConstraints(max_length=1000, pattern=DB_TEXT_PATTERN)]
RequestStatus = Literal["queued", "running", "awaiting_approval", "succeeded", "rejected", "failed", "cancelled"]


class RevisionInput(StrictBody):
    expected_revision: Revision


class Definition(StrictBody):
    contract_version: Literal["inventory.adjustment.v1"]
    maximum_absolute_delta: int = Field(ge=1, le=10_000)
    minimum_reason_length: int = Field(ge=10, le=100)
    destination_id: WireUUID
    two_person_approval: Literal[True]

    @field_validator("two_person_approval", mode="before")
    @classmethod
    def require_true(cls, value):
        if value is not True:
            raise ValueError("Two-person approval is required.")
        return value


class Payload(StrictBody):
    sku: Annotated[str, StringConstraints(min_length=1, max_length=80, pattern=DB_TEXT_PATTERN)]
    delta: int = Field(ge=-10_000, le=10_000)
    reason: Annotated[str, StringConstraints(min_length=10, max_length=1000, pattern=DB_TEXT_PATTERN)]

    @field_validator("delta")
    @classmethod
    def nonzero(cls, value):
        if value == 0:
            raise ValueError("Delta must be nonzero.")
        return value


class ReceiverInput(StrictBody):
    contract_version: Literal["inventory.adjustment.v1"]
    logical_event_id: WireUUID
    request_id: WireUUID
    payload: Payload


def json_value(value):
    return canonical_json(value).decode("ascii")


def require_row(row, code, detail):
    if row is None:
        raise Problem(404, code, detail)
    return row


def page(rows, limit):
    return {"items": rows[:limit], "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None}


def bind_tenant(connection, tenant):
    run(connection, "SELECT set_config('app.tenant_id', :tenant, true)", tenant=str(tenant))


def event(connection, tenant, request_id, topic):
    run(connection, """
        INSERT INTO tenant_events (tenant_id, topic, payload)
        VALUES (:tenant, :topic, jsonb_build_object('request_id', CAST(:request AS text)))
    """, tenant=tenant, request=request_id, topic=topic)


def enqueue(connection, tenant, request_id, actor, kind):
    # Keep three claims for validation and allow up to five for delivery.
    max_attempts = 5 if kind == "ops.deliver" else 3
    return run(connection, """
        INSERT INTO job_runs (tenant_id, kind, payload, requested_by, max_attempts)
        VALUES (:tenant, :kind, jsonb_build_object('request_id', CAST(:request AS text)), :actor, :max_attempts)
        RETURNING id
    """, tenant=tenant, request=request_id, actor=actor, kind=kind, max_attempts=max_attempts).scalar_one()


def receipt(job_id, resource_id):
    return {"job_id": job_id, "resource_id": resource_id, "status": "queued"}


def binding(row):
    return RequestBinding(row["request_id"] if "request_id" in row else row["id"],
                          row["workflow_version_id"], row["payload_sha256"])


def request_state(row):
    return RequestState(binding(row), row["submitted_by"], row["logical_event_id"], row["status"], row["revision"])


def approval_state(row):
    return ApprovalState(binding(row), row["status"], row["revision"])


def save_state(connection, tenant, state, active_job=None):
    run(connection, """
        UPDATE ops_requests SET status = :status, revision = :revision, active_job_id = :job, updated_at = now()
        WHERE tenant_id = :tenant AND id = :request
    """, tenant=tenant, request=state.binding.request_id, status=state.status, revision=state.revision, job=active_job)


def receiver_body(request):
    return {
        "contract_version": CONTRACT, "logical_event_id": str(request["logical_event_id"]),
        "request_id": str(request["id"]), "payload": request["payload"],
    }


def payload_error(connection, tenant, payload, definition):
    if (not 0 < abs(payload["delta"]) <= definition["maximum_absolute_delta"]
            or len(payload["reason"].strip()) < definition["minimum_reason_length"]):
        return "WORKFLOW_LIMITS"
    if not run(connection, """
        SELECT EXISTS (SELECT FROM ops_inventory_items WHERE tenant_id = :tenant AND sku = :sku)
    """, tenant=tenant, sku=payload["sku"]).scalar_one():
        return "SKU_NOT_FOUND"
    return None

