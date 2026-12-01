"""Browser identity and team management routes."""

from collections import deque
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
import re
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Request
from pydantic import Field, StringConstraints

from backend.app.access import (
    CSRF_COOKIE, DB_TEXT_PATTERN, OWNERS, PREAUTH_COOKIE, SESSION_COOKIE,
    BrowserRoute, Db, Limit, Problem, StrictBody, audit, check_origin, csrf_error,
    csrf_header, idempotent, private_response, session, tenant_access,
    token_digest, transaction_lock, valid_token,
)
from backend.app.db import run


router = APIRouter(prefix="/api/v1", route_class=BrowserRoute)
Role = Literal["owner", "editor", "viewer"]
Email = Annotated[str, StringConstraints(
    strip_whitespace=True, to_lower=True, max_length=254,
    pattern=r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$",
)]
hasher = PasswordHasher()
dummy_hash = hasher.hash(token_urlsafe(32))
rate_lock = Lock()
attempts = {"csrf": deque(), "credentials": deque()}


class Credentials(StrictBody):
    email: Email
    password: str = Field(min_length=12, max_length=128)


class TenantInput(StrictBody):
    name: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=120, pattern=DB_TEXT_PATTERN,
    )]


class MemberInput(StrictBody):
    email: Email
    role: Role


class MemberChange(StrictBody):
    role: Role
    active: bool


def rate_limit(action, limit):
    with rate_lock:
        window = attempts[action]
        now = monotonic()
        while window and now - window[0] >= 60:
            window.popleft()
        if len(window) >= limit:
            raise Problem(429, "RATE_LIMITED", "Wait before trying again.")
        window.append(now)


def cookie(response, name, token, lifetime):
    response.set_cookie(name, token, max_age=lifetime, httponly=True, samesite="lax", path="/")


def current_identity(connection, user):
    memberships = run(connection, """
        SELECT m.tenant_id, t.name AS tenant_name, m.user_id, m.role, m.active
        FROM memberships m JOIN tenants t ON t.id = m.tenant_id
        WHERE m.user_id = :id AND m.active ORDER BY m.tenant_id LIMIT 100
    """, id=user["id"]).mappings().all()
    return {"user": {"id": user["id"], "email": user["email"]}, "memberships": memberships}


def session_response(connection, user, status, previous):
    if previous is not None:
        run(connection, "UPDATE auth_sessions SET revoked_at = now() WHERE token_hash = :digest",
            digest=previous["token_hash"])
    token, csrf = token_urlsafe(32), token_urlsafe(32)
    run(connection, """
        INSERT INTO auth_sessions (token_hash, user_id, csrf_hash, expires_at)
        VALUES (:token, :actor, :csrf, now() + interval '8 hours')
    """, token=token_digest(token), actor=user["id"], csrf=token_digest(csrf))
    response = private_response(current_identity(connection, user), status)
    cookie(response, SESSION_COOKIE, token, 8 * 60 * 60)
    cookie(response, CSRF_COOKIE, csrf, 8 * 60 * 60)
    response.delete_cookie(PREAUTH_COOKIE, httponly=True, samesite="lax")
    return response


@router.get("/auth/csrf")
def get_csrf(request: Request, db: Db):
    check_origin(request, optional=True)
    rate_limit("csrf", 120)
    with db.transaction() as connection:
        current = session(connection, request, required=False)
        if current is None:
            token, browser = token_urlsafe(32), token_urlsafe(32)
            expiry = datetime.now(timezone.utc) + timedelta(minutes=10)
            run(connection, "INSERT INTO preauth_csrf (token_hash, expires_at) VALUES (:token, :expiry)",
                token=token_digest(browser + token), expiry=expiry)
            response = private_response({"csrf_token": token, "expires_at": expiry})
            cookie(response, PREAUTH_COOKIE, browser, 600)
            return response
        token = request.cookies.get(CSRF_COOKIE)
        expiry = current["expires_at"]
        if valid_token(token) and compare_digest(token_digest(token), current["csrf_hash"]):
            return private_response({"csrf_token": token, "expires_at": expiry})
        token = token_urlsafe(32)
        updated = run(connection, """
            UPDATE auth_sessions SET csrf_hash = :csrf
            WHERE token_hash = :token AND revoked_at IS NULL AND expires_at > now()
            RETURNING expires_at
        """, csrf=token_digest(token), token=current["token_hash"]).scalar_one_or_none()
        if updated is None:
            raise Problem(401, "SESSION_REQUIRED", "Sign in to continue.")
        response = private_response({"csrf_token": token, "expires_at": updated})
        cookie(response, CSRF_COOKIE, token, max(0, int((updated - datetime.now(timezone.utc)).total_seconds())))
        return response


def authenticate(connection, request, supplied_csrf):
    current = session(connection, request, required=False)
    if current is not None:
        # Serialize rotations against logout and recheck state after taking the lock.
        locked = run(connection, """
            SELECT token_hash, csrf_hash FROM auth_sessions
            WHERE token_hash = :token AND revoked_at IS NULL AND expires_at > now()
            FOR UPDATE
        """, token=current["token_hash"]).mappings().one_or_none()
        if locked is None or not compare_digest(token_digest(supplied_csrf), locked["csrf_hash"]):
            raise csrf_error()
        return locked
    browser = request.cookies.get(PREAUTH_COOKIE)
    if not valid_token(browser):
        raise csrf_error()
    consumed = run(connection, """
        UPDATE preauth_csrf SET consumed_at = now()
        WHERE token_hash = :digest AND consumed_at IS NULL AND expires_at > now()
        RETURNING token_hash
    """, digest=token_digest(browser + supplied_csrf)).scalar_one_or_none()
    if consumed is None:
        raise csrf_error()
    return None


def credentials_flow(request, data, db, *, register):
    supplied_csrf = csrf_header(request)
    rate_limit("credentials", 20)
    with db.transaction() as connection:
        previous = authenticate(connection, request, supplied_csrf)
        if register:
            user = run(connection, """
                INSERT INTO users (email, password_hash) VALUES (:email, :password)
                ON CONFLICT DO NOTHING RETURNING id, email
            """, email=data.email, password=hasher.hash(data.password)).mappings().one_or_none()
            if user is not None:
                return session_response(connection, user, 201, previous)
            failure = Problem(409, "ACCOUNT_UNAVAILABLE", "The account could not be registered.")
        else:
            user = run(connection, """
                SELECT id, email, password_hash FROM users WHERE lower(email) = :email AND disabled_at IS NULL
            """, email=data.email).mappings().one_or_none()
            try:
                hasher.verify(user["password_hash"] if user else dummy_hash, data.password)
            except (VerificationError, InvalidHashError):
                user = None
            if user is not None:
                return session_response(connection, user, 200, previous)
            failure = Problem(401, "INVALID_CREDENTIALS", "The email or password is incorrect.")
    # Keep a verified pre-auth challenge consumed even when credentials fail.
    raise failure


@router.post("/auth/register", status_code=201)
def register(request: Request, data: Credentials, db: Db):
    return credentials_flow(request, data, db, register=True)


@router.post("/auth/login")
def login(request: Request, data: Credentials, db: Db):
    return credentials_flow(request, data, db, register=False)


@router.post("/auth/logout", status_code=204)
def logout(request: Request, db: Db):
    with db.transaction() as connection:
        current = session(connection, request, mutation=True, exclusive=True)
        run(connection, "UPDATE auth_sessions SET revoked_at = now() WHERE token_hash = :digest",
            digest=current["token_hash"])
        response = private_response(None, 204)
        for name in (SESSION_COOKIE, CSRF_COOKIE, PREAUTH_COOKIE):
            response.delete_cookie(name, httponly=True, samesite="lax")
        return response


@router.get("/me")
def get_me(request: Request, db: Db):
    with db.transaction() as connection:
        current = session(connection, request)
        return private_response(current_identity(connection, current))


@router.post("/tenants", status_code=201)
def create_tenant(request: Request, data: TenantInput, db: Db):
    with db.transaction() as connection:
        actor = session(connection, request, mutation=True)
        tenant = run(connection, """
            INSERT INTO tenants (name) VALUES (:name) RETURNING id, name, created_at
        """, name=data.name).mappings().one()
        run(connection, "INSERT INTO memberships (tenant_id, user_id, role) VALUES (:tenant, :actor, 'owner')",
            tenant=tenant["id"], actor=actor["id"])
        run(connection, "SELECT set_config('app.tenant_id', :tenant, true)", tenant=str(tenant["id"]))
        audit(connection, tenant["id"], actor["id"], "tenant.created", "tenant", tenant["id"])
        return private_response(tenant, 201)


@router.get("/tenants/{tenant_id}/memberships")
def list_members(request: Request, tenant_id: UUID, db: Db, limit: Limit = 25, cursor: UUID | None = None):
    with db.transaction() as connection:
        _, tenant_name = tenant_access(connection, request, tenant_id)
        rows = run(connection, """
            SELECT tenant_id, CAST(:name AS text) AS tenant_name, user_id, role, active
            FROM memberships WHERE tenant_id = :tenant
                AND (CAST(:cursor AS uuid) IS NULL OR user_id > :cursor)
            ORDER BY user_id LIMIT :limit
        """, tenant=tenant_id, name=tenant_name, cursor=cursor, limit=limit + 1).mappings().all()
        return private_response({"items": rows[:limit], "next_cursor": rows[limit - 1]["user_id"] if len(rows) > limit else None})


@router.post("/tenants/{tenant_id}/memberships", status_code=201)
def add_member(request: Request, tenant_id: UUID, data: MemberInput, db: Db):
    with db.transaction() as connection:
        transaction_lock(connection, f"opsledger:memberships:{tenant_id}")
        actor, name = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            user_id = run(connection, "SELECT id FROM users WHERE lower(email) = :email AND disabled_at IS NULL",
                          email=data.email).scalar_one_or_none()
            if user_id is None:
                raise Problem(404, "ACCOUNT_NOT_FOUND", "The registered account was not found.")
            entry = run(connection, """
                INSERT INTO memberships (tenant_id, user_id, role) VALUES (:tenant, :user, :role)
                ON CONFLICT DO NOTHING RETURNING tenant_id, user_id, role, active
            """, tenant=tenant_id, user=user_id, role=data.role).mappings().one_or_none()
            if entry is None:
                raise Problem(409, "MEMBERSHIP_EXISTS", "Change the existing membership.")
            audit(connection, tenant_id, actor, "membership.added", "membership", user_id)
            return {**entry, "tenant_name": name}

        return idempotent(connection, request, tenant_id, actor, "membership.add", data.model_dump(), 201, apply)


@router.patch("/tenants/{tenant_id}/memberships/{user_id}")
def change_member(request: Request, tenant_id: UUID, user_id: UUID, data: MemberChange, db: Db):
    with db.transaction() as connection:
        transaction_lock(connection, f"opsledger:memberships:{tenant_id}")
        actor, name = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            member = run(connection, """
                SELECT role, active FROM memberships WHERE tenant_id = :tenant AND user_id = :user
            """, tenant=tenant_id, user=user_id).mappings().one_or_none()
            if member is None:
                raise Problem(404, "MEMBERSHIP_NOT_FOUND", "The membership was not found.")
            if member["role"] == "owner" and member["active"] and (data.role != "owner" or not data.active):
                other = run(connection, """
                    SELECT EXISTS (
                        SELECT FROM memberships m JOIN users u ON u.id = m.user_id
                        WHERE m.tenant_id = :tenant AND m.user_id <> :user AND m.role = 'owner'
                          AND m.active AND u.disabled_at IS NULL
                    )
                """, tenant=tenant_id, user=user_id).scalar_one()
                if not other:
                    raise Problem(409, "LAST_OWNER", "The tenant needs an active owner.")
            entry = run(connection, """
                UPDATE memberships SET role = :role, active = :active
                WHERE tenant_id = :tenant AND user_id = :user RETURNING tenant_id, user_id, role, active
            """, tenant=tenant_id, user=user_id, **data.model_dump()).mappings().one()
            audit(connection, tenant_id, actor, "membership.changed", "membership", user_id)
            return {**entry, "tenant_name": name}

        payload = {"user_id": str(user_id), **data.model_dump()}
        return idempotent(connection, request, tenant_id, actor, "membership.change", payload, 200, apply)
