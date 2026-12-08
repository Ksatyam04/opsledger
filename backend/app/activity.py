"""Tenant event replay, private inbox reads and redacted audit history."""

from asyncio import sleep
from datetime import datetime
import json
import re
from threading import BoundedSemaphore
from time import monotonic
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from backend.app.access import (
    BrowserRoute, Db, Limit, Problem, check_origin, idempotent, private_response, tenant_access,
)
from backend.app.db import run
from backend.app.requests import date_bounds
from backend.app.workflow_values import page, require_row


router = APIRouter(prefix="/api/v1/tenants/{tenant_id}", route_class=BrowserRoute)
REPLAY_LIMIT = 1000
EVENT_BATCH = 100
STREAM_SLOTS = BoundedSemaphore(32)
NOTIFICATION_FIELDS = "id, topic, resource_kind, resource_id, read_at, created_at"
AUDIT_FIELDS = "id, actor_id, action, resource_kind, resource_id, trace_id, created_at"
AUDIT_FILTER = """
    tenant_id = :tenant
    AND (CAST(:created_from AS timestamptz) IS NULL OR created_at >= :created_from)
    AND (CAST(:created_to AS timestamptz) IS NULL OR created_at <= :created_to)
"""


def event_frame(kind, data, cursor=None):
    prefix = f"id: {cursor}\n" if cursor is not None else ""
    return f"{prefix}event: {kind}\ndata: {json.dumps(data)}\n\n"


def stream_start(db, request, tenant, supplied):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant)
        window = run(connection, """
            SELECT COALESCE(max(id), 0) AS newest, count(*) AS size,
                COALESCE(bool_or(id = :cursor), false) AS contains_cursor
            FROM (SELECT id FROM tenant_events WHERE tenant_id = :tenant
                  ORDER BY id DESC LIMIT :bound) retained
        """, tenant=tenant, cursor=supplied, bound=REPLAY_LIMIT + 1).mappings().one()
    newest = window["newest"]
    if supplied is None:
        return newest, newest, "ready"
    if (supplied == 0 and window["size"] <= REPLAY_LIMIT) or window["contains_cursor"]:
        return supplied, newest, None
    return newest, newest, "resync_required"


def event_batch(db, request, tenant, after, through):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant)
        return run(connection, """
            SELECT id, topic, payload->>'request_id' AS request_id
            FROM tenant_events WHERE tenant_id = :tenant AND id > :after
                AND (CAST(:through AS bigint) IS NULL OR id <= :through)
            ORDER BY id LIMIT :bound
        """, tenant=tenant, after=after, through=through, bound=EVENT_BATCH).mappings().all()


@router.get("/events")
async def stream(request: Request, tenant_id: UUID, db: Db, after: str | None = None):
    check_origin(request, optional=True)
    raw = request.headers.get("last-event-id") or after
    cursor = None
    if raw:
        if not re.fullmatch(r"(?:0|[1-9][0-9]{0,18})", raw) or int(raw) > 2**63 - 1:
            raise Problem(422, "INVALID_EVENT_CURSOR", "Reconnect without the invalid event cursor.")
        cursor = int(raw)
    start, watermark, marker = await run_in_threadpool(stream_start, db, request, tenant_id, cursor)

    async def messages():
        if not STREAM_SLOTS.acquire(blocking=False):
            yield "retry: 5000\n\n"
            return
        try:
            yield "retry: 2000\n\n"
            current = start
            replay_through = watermark if marker is None else None
            if marker:
                yield event_frame(marker, {}, current)
            heartbeat = monotonic() + 10
            while True:
                batch = await run_in_threadpool(event_batch, db, request, tenant_id, current, replay_through)
                for row in batch:
                    current = row["id"]
                    yield event_frame("change", {"topic": row["topic"], "request_id": row["request_id"]}, current)
                if replay_through is not None and (current == replay_through or len(batch) < EVENT_BATCH):
                    replay_through = None
                    yield event_frame("ready", {}, current)
                    continue
                if len(batch) < EVENT_BATCH:
                    if monotonic() >= heartbeat:
                        yield ": keepalive\n\n"
                        heartbeat = monotonic() + 10
                    await sleep(1)
        except Problem as error:
            yield event_frame("access_ended", {"status": error.status})
        except SQLAlchemyError:
            # The client reconnects from the last frame it actually observed.
            return
        finally:
            STREAM_SLOTS.release()

    return StreamingResponse(messages(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def before(connection, table, criteria, parameters, cursor):
    if cursor is None:
        return {"anchor": None, "time": None}
    timestamp = run(connection, f"""
        SELECT created_at FROM {table} WHERE {criteria} AND id = :cursor
    """, **parameters, cursor=cursor).scalar_one_or_none()
    if timestamp is None:
        raise Problem(422, "INVALID_CURSOR", "This page link is unavailable. Return to the first page.")
    return {"anchor": cursor, "time": timestamp}


def bind_inbox(connection, actor):
    run(connection, "SELECT set_config('app.user_id', :actor, true)", actor=str(actor))


@router.get("/notifications")
def notifications(request: Request, tenant_id: UUID, db: Db, limit: Limit = 25, cursor: UUID | None = None):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id)
        bind_inbox(connection, actor)
        keys = {"tenant": tenant_id, "actor": actor}
        criteria = "tenant_id = :tenant AND user_id = :actor"
        anchor = before(connection, "notifications", criteria, keys, cursor)
        rows = run(connection, f"""
            SELECT {NOTIFICATION_FIELDS} FROM notifications WHERE {criteria}
              AND (CAST(:anchor AS uuid) IS NULL OR (created_at, id) < (:time, :anchor))
            ORDER BY created_at DESC, id DESC LIMIT :limit
        """, **keys, **anchor, limit=limit + 1).mappings().all()
        unread = run(connection, f"""
            SELECT count(*) FROM notifications WHERE {criteria} AND read_at IS NULL
        """, **keys).scalar_one()
        return private_response({**page(rows, limit), "unread_count": unread})


@router.post("/notifications/{notification_id}/read")
def mark_read(request: Request, tenant_id: UUID, notification_id: UUID, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, mutation=True)
        bind_inbox(connection, actor)

        def apply():
            row = run(connection, f"""
                UPDATE notifications SET read_at = COALESCE(read_at, clock_timestamp())
                WHERE tenant_id = :tenant AND user_id = :actor AND id = :id
                RETURNING {NOTIFICATION_FIELDS}
            """, tenant=tenant_id, actor=actor, id=notification_id).mappings().one_or_none()
            return require_row(row, "NOTIFICATION_NOT_FOUND", "Notification was not found.")

        return idempotent(connection, request, tenant_id, actor, f"notification.read:{notification_id}", {}, 200, apply)


@router.get("/audit-events")
def audit_events(request: Request, tenant_id: UUID, db: Db, limit: Limit = 25, cursor: UUID | None = None,
                 created_from: datetime | None = None, created_to: datetime | None = None):
    bounds = date_bounds(created_from, created_to)
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        keys = {"tenant": tenant_id, **bounds}
        anchor = before(connection, "audit_events", AUDIT_FILTER, keys, cursor)
        rows = run(connection, f"""
            SELECT {AUDIT_FIELDS} FROM audit_events WHERE {AUDIT_FILTER}
              AND (CAST(:anchor AS uuid) IS NULL OR (created_at, id) < (:time, :anchor))
            ORDER BY created_at DESC, id DESC LIMIT :limit
        """, **keys, **anchor, limit=limit + 1).mappings().all()
        return private_response(page(rows, limit))
