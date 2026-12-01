"""Request authorization and transactional mutation helpers."""

from hashlib import sha256
from hmac import compare_digest
import json
import re
from uuid import uuid4

from fastapi import Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from starlette.responses import Response
from typing import Annotated

from backend.app.db import Database, application_database, run
from backend.app.native import HOST, api_port, local_settings


SESSION_COOKIE = "opsledger_session"
CSRF_COOKIE = "opsledger_csrf"
PREAUTH_COOKIE = "opsledger_preauth"
# PostgreSQL text cannot store the null character.
DB_TEXT_PATTERN = r"^[^\x00]*$"
OWNERS = ("owner",)
CONTRIBUTORS = ("owner", "editor")
READERS = (*CONTRIBUTORS, "viewer")
Db = Annotated[Database, Depends(application_database)]
Limit = Annotated[int, Query(ge=1, le=100)]


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Problem(Exception):
    def __init__(self, status, code, detail):
        self.status = status
        self.code = code
        self.detail = detail

    def response(self):
        return JSONResponse(
            status_code=self.status, media_type="application/problem+json",
            headers={"Cache-Control": "no-store"},
            content={
                "type": "about:blank", "title": self.code.replace("_", " ").capitalize(),
                "status": self.status, "detail": self.detail, "code": self.code,
                "trace_id": str(uuid4()),
            },
        )


def private_response(value, status=200):
    if status == 204:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    return JSONResponse(jsonable_encoder(value), status_code=status, headers={"Cache-Control": "no-store"})


class BrowserRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request):
            if request.method not in {"POST", "PATCH", "PUT", "DELETE"}:
                return await handler(request)
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 65536:
                    raise Problem(413, "BODY_TOO_LARGE", "The request body exceeds 64 KiB.")
                body.extend(chunk)
            if body and request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
                raise Problem(415, "JSON_REQUIRED", "Send application/json.")

            async def receive_body():
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            return await handler(Request(request.scope, receive_body))

        return bounded


def token_digest(value):
    return sha256(value.encode("ascii")).hexdigest()


def valid_token(value):
    return value is not None and re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is not None


def csrf_error():
    return Problem(403, "CSRF_INVALID", "A valid browser CSRF context is required.")


def check_origin(request: Request, *, optional=False):
    origin = request.headers.getlist("origin")
    if not origin and optional:
        return
    settings = local_settings()
    web_port = settings.get("WEB_PORT", "5101")
    allowed = [f"http://{HOST}:{api_port(settings)}"]
    if re.fullmatch(r"[0-9]{1,5}", web_port) and 1 <= int(web_port) <= 65535:
        allowed.append(f"http://{HOST}:{int(web_port)}")
    if len(origin) != 1 or origin[0] not in allowed:
        raise csrf_error()


def csrf_header(request):
    check_origin(request)
    values = request.headers.getlist("x-csrf-token")
    if len(values) != 1 or not valid_token(values[0]):
        raise csrf_error()
    return values[0]


def session(connection, request, *, mutation=False, required=True, exclusive=False):
    cookie = request.cookies.get(SESSION_COOKIE)
    entry = None
    if valid_token(cookie):
        # A mutation holds the active session row until its transaction commits.
        lock = " FOR UPDATE OF s" if exclusive else " FOR SHARE OF s" if mutation else ""
        entry = run(connection, """
            SELECT s.token_hash, s.csrf_hash, s.expires_at, u.id, u.email
            FROM auth_sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = :digest AND s.expires_at > now()
              AND s.revoked_at IS NULL AND u.disabled_at IS NULL
        """ + lock, digest=token_digest(cookie)).mappings().one_or_none()
    if required and entry is None:
        raise Problem(401, "SESSION_REQUIRED", "Sign in to continue.")
    if mutation and entry is not None:
        if not compare_digest(token_digest(csrf_header(request)), entry["csrf_hash"]):
            raise csrf_error()
    return entry


def tenant_access(connection, request, tenant_id, roles=READERS, *, mutation=False):
    actor = session(connection, request, mutation=mutation)
    membership = run(connection, """
        SELECT m.role, t.name AS tenant_name
        FROM memberships m JOIN tenants t ON t.id = m.tenant_id
        WHERE m.tenant_id = :tenant AND m.user_id = :actor AND m.active
        FOR SHARE OF m
    """, tenant=tenant_id, actor=actor["id"]).mappings().one_or_none()
    if membership is None:
        raise Problem(404, "TENANT_NOT_FOUND", "Tenant was not found.")
    if membership["role"] not in roles:
        raise Problem(403, "ROLE_FORBIDDEN", "Your role cannot perform this action.")
    run(connection, "SELECT set_config('app.tenant_id', :tenant, true)", tenant=str(tenant_id))
    return actor["id"], membership["tenant_name"]


def transaction_lock(connection, scope):
    run(connection, "SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))", scope=scope)


def idempotent(connection, request, tenant, actor, operation, payload, status, apply):
    keys = request.headers.getlist("idempotency-key")
    if len(keys) != 1 or not re.fullmatch(r"[!-~]{8,128}", keys[0]):
        raise Problem(422, "IDEMPOTENCY_KEY_REQUIRED", "Supply an Idempotency-Key of 8 to 128 visible ASCII characters.")
    key = keys[0]
    fingerprint = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    transaction_lock(connection, f"opsledger:idempotency:{tenant}:{actor}:{operation}:{key}")
    existing = run(connection, """
        SELECT request_hash, response_status, response_body FROM idempotency_records
        WHERE tenant_id = :tenant AND principal_id = :actor AND operation = :operation AND key = :key
    """, tenant=tenant, actor=actor, operation=operation, key=key).mappings().one_or_none()
    if existing:
        if existing["request_hash"] != fingerprint:
            raise Problem(409, "IDEMPOTENCY_CONFLICT", "The key already has a different request.")
        return private_response(existing["response_body"], existing["response_status"])

    result = jsonable_encoder(apply())
    run(connection, """
        INSERT INTO idempotency_records
            (tenant_id, principal_id, operation, key, request_hash, response_status, response_body, expires_at)
        VALUES (:tenant, :actor, :operation, :key, :fingerprint, :status, CAST(:body AS jsonb), now() + interval '24 hours')
    """, tenant=tenant, actor=actor, operation=operation, key=key, fingerprint=fingerprint,
        status=status, body=json.dumps(result))
    return private_response(result, status)


def audit(connection, tenant, actor, action, kind, resource_id):
    run(connection, """
        INSERT INTO audit_events (tenant_id, actor_id, action, resource_kind, resource_id, trace_id)
        VALUES (:tenant, :actor, :action, :kind, :resource, :trace)
    """, tenant=tenant, actor=actor, action=action, kind=kind, resource=resource_id, trace=uuid4())
