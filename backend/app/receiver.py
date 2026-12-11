"""Loopback inventory receiver with an independent effect transaction."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest, digest
import os
import re
from uuid import UUID, uuid4

from fastapi import FastAPI, Request
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from backend.app.access import Db, Problem, private_response, transaction_lock
from backend.app.canonical import MAX_SAFE_INTEGER, canonical_json
from backend.app.db import run
from backend.app.native import FoundationError
from backend.app.workflow_values import (
    CONTRACT, KEY_VERSION, KEY_VERSIONS, ROTATED_KEY_VERSION, ROTATED_SECRET_REF,
    SECRET_REF, ReceiverInput, bind_tenant, json_value,
)


app = FastAPI(title="OpsLedger inventory receiver", docs_url=None, redoc_url=None, openapi_url=None)
RECEIVER_PORT = 8111
# Canonical JSON may use twelve ASCII bytes per Unicode character.
MAX_BODY = 16 * 1024
TIMESTAMP = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class VersionedSigningKey:
    version: str
    secret: bytes = field(repr=False)


def configured_receiver_keys():
    keys = {}
    for version, variable in ((KEY_VERSION, SECRET_REF), (ROTATED_KEY_VERSION, ROTATED_SECRET_REF)):
        value = os.environ.get(variable, "").encode("utf-8")
        if value:
            if len(value) < 32:
                raise FoundationError("RECEIVER_KEY_INVALID: use at least 32 private bytes per configured key")
            keys[version] = value
    if not keys:
        raise FoundationError("RECEIVER_KEY_REQUIRED: configure a private receiver key")
    if len(keys) == 2 and compare_digest(keys[KEY_VERSION], keys[ROTATED_KEY_VERSION]):
        raise FoundationError("RECEIVER_KEY_INVALID: use different private values for the two key versions")
    return keys


def signature(key, tenant, timestamp, event_id, body, *, version=KEY_VERSION):
    tenant_key = digest(key, f"opsledger:{version}:{tenant}".encode("ascii"), "sha256")
    prefix = f"{CONTRACT}\n{timestamp}\n{event_id}\n".encode("ascii")
    return digest(tenant_key, prefix + body, "sha256").hex()


def signed_headers(key, tenant, event_id, body):
    timestamp = datetime.now(timezone.utc).strftime(TIMESTAMP)
    headers = {
        "Content-Type": "application/json",
        "X-Ops-Timestamp": timestamp,
        "X-Ops-Event-Id": str(event_id),
    }
    version = KEY_VERSION
    if isinstance(key, VersionedSigningKey):
        version, key = key.version, key.secret
        headers["X-Ops-Key-Version"] = version
    headers["X-Ops-Signature"] = signature(key, tenant, timestamp, event_id, body, version=version)
    return headers


def verify(request, tenant, body):
    fields = [request.headers.getlist(f"x-ops-{name}") for name in ("timestamp", "event-id", "signature")]
    denied = Problem(401, "SIGNATURE_INVALID", "Receiver authentication failed.")
    if any(len(values) != 1 for values in fields):
        raise denied
    timestamp, event, mac = (values[0] for values in fields)
    try:
        signed_at = datetime.strptime(timestamp, TIMESTAMP).replace(tzinfo=timezone.utc)
        event_id = UUID(event)
    except ValueError:
        raise denied from None
    if (signed_at.strftime(TIMESTAMP) != timestamp or str(event_id) != event
            or abs((datetime.now(timezone.utc) - signed_at).total_seconds()) > 300
            or not re.fullmatch(r"[0-9a-f]{64}", mac)):
        raise denied
    versions = request.headers.getlist("x-ops-key-version")
    if len(versions) > 1:
        raise denied
    version = versions[0] if versions else KEY_VERSION
    if version not in KEY_VERSIONS:
        raise denied
    key = configured_receiver_keys().get(version)
    if key is None or not compare_digest(mac, signature(key, tenant, timestamp, event_id, body, version=version)):
        raise denied
    return event_id


@app.exception_handler(Problem)
def receiver_problem(_request: Request, error: Problem):
    return error.response()


@app.exception_handler(SQLAlchemyError)
@app.exception_handler(FoundationError)
def unavailable(_request: Request, _error: Exception):
    return Problem(503, "RECEIVER_UNAVAILABLE", "The receiver operation could not be completed.").response()


def ensure_tenant(connection, tenant):
    if not run(connection, "SELECT EXISTS (SELECT FROM tenants WHERE id = :tenant)", tenant=tenant).scalar_one():
        raise Problem(404, "TENANT_NOT_FOUND", "Receiver workspace was not found.")
    bind_tenant(connection, tenant)


@app.get("/receiver/v1/tenants/{tenant_id}/health")
def health(request: Request, tenant_id: UUID, db: Db):
    verify(request, tenant_id, b"")
    with db.transaction() as connection:
        ensure_tenant(connection, tenant_id)
    return private_response({"status": "ok"})


def apply_adjustment(db, tenant, data, body_hash):
    with db.transaction() as connection:
        ensure_tenant(connection, tenant)
        # Serialize this event before a receipt exists. The unique key and FK
        # independently protect the relationship once the effect is committed.
        transaction_lock(connection, f"opsledger:receiver:{tenant}:{data.logical_event_id}")
        existing = run(connection, """
            SELECT body_sha256, response FROM ops_receiver_receipts
            WHERE tenant_id = :tenant AND logical_event_id = :event
        """, tenant=tenant, event=data.logical_event_id).mappings().one_or_none()
        if existing:
            if existing["body_sha256"] != body_hash:
                raise Problem(409, "EVENT_BODY_CONFLICT", "The event already has a different body.")
            return existing["response"]

        item = run(connection, """
            SELECT id, units FROM ops_inventory_items WHERE tenant_id = :tenant AND sku = :sku FOR UPDATE
        """, tenant=tenant, sku=data.payload.sku).mappings().one_or_none()
        if item is None:
            raise Problem(422, "SKU_NOT_FOUND", "The SKU was not found.")
        units = item["units"] + data.payload.delta
        if units < 0:
            raise Problem(422, "INSUFFICIENT_STOCK", "This adjustment would leave negative inventory.")
        if units > MAX_SAFE_INTEGER:
            raise Problem(422, "STOCK_LIMIT", "This adjustment would exceed the supported inventory range.")
        receipt_id, adjustment_id = uuid4(), uuid4()
        result = {
            "receipt_id": str(receipt_id), "logical_event_id": str(data.logical_event_id),
            "adjustment_id": str(adjustment_id), "units_after": units,
        }
        run(connection, """
            INSERT INTO ops_receiver_receipts (id, tenant_id, logical_event_id, body_sha256, response)
            VALUES (:receipt, :tenant, :event, :digest, CAST(:response AS jsonb))
        """, receipt=receipt_id, tenant=tenant, event=data.logical_event_id, digest=body_hash,
            response=json_value(result))
        run(connection, """
            UPDATE ops_inventory_items SET units = :units, revision = revision + 1
            WHERE tenant_id = :tenant AND id = :item
        """, tenant=tenant, item=item["id"], units=units)
        run(connection, """
            INSERT INTO ops_inventory_adjustments (id, tenant_id, item_id, receipt_id, delta, reason)
            VALUES (:adjustment, :tenant, :item, :receipt, :delta, :reason)
        """, adjustment=adjustment_id, tenant=tenant, item=item["id"], receipt=receipt_id,
            delta=data.payload.delta, reason=data.payload.reason)
        return result


@app.post("/receiver/v1/tenants/{tenant_id}/adjustments")
async def receive(request: Request, tenant_id: UUID, db: Db):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise Problem(415, "JSON_REQUIRED", "Send application/json.")
    buffer = bytearray()
    async for chunk in request.stream():
        if len(buffer) + len(chunk) > MAX_BODY:
            raise Problem(413, "BODY_TOO_LARGE", "The receiver body exceeds 16 KiB.")
        buffer.extend(chunk)
    body = bytes(buffer)
    event_id = verify(request, tenant_id, body)
    try:
        data = ReceiverInput.model_validate_json(body)
        if data.logical_event_id != event_id or body != canonical_json(data.model_dump(mode="json")):
            raise ValueError
    except (ValidationError, ValueError):
        raise Problem(422, "RECEIVER_BODY_INVALID", "Send the canonical adjustment for the signed event.") from None
    result = await run_in_threadpool(apply_adjustment, db, tenant_id, data, sha256(body).hexdigest())
    return private_response(result)
