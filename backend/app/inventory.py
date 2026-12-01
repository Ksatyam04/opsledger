"""The inventory read and initial setup routes used by the O01 gate."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import Field, StringConstraints

from backend.app.access import (
    DB_TEXT_PATTERN, OWNERS, BrowserRoute, Db, Limit, Problem, StrictBody, audit,
    idempotent, private_response, tenant_access,
)
from backend.app.db import run


router = APIRouter(prefix="/api/v1", route_class=BrowserRoute)


class InventoryInput(StrictBody):
    sku: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=80, pattern=DB_TEXT_PATTERN,
    )]
    name: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=200, pattern=DB_TEXT_PATTERN,
    )]
    initial_units: int = Field(ge=0, le=1_000_000_000)


@router.get("/tenants/{tenant_id}/inventory")
def list_inventory(
    request: Request, tenant_id: UUID, db: Db, limit: Limit = 25,
    cursor: UUID | None = None, q: Annotated[str | None, Query(max_length=80, pattern=DB_TEXT_PATTERN)] = None,
):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        rows = run(connection, """
            SELECT id, sku, name, units, revision FROM ops_inventory_items
            WHERE tenant_id = :tenant AND (CAST(:cursor AS uuid) IS NULL OR id > :cursor)
              AND (CAST(:query AS text) IS NULL OR strpos(lower(sku), lower(:query)) > 0
                   OR strpos(lower(name), lower(:query)) > 0)
            ORDER BY id LIMIT :limit
        """, tenant=tenant_id, cursor=cursor, query=q, limit=limit + 1).mappings().all()
        return private_response({"items": rows[:limit], "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None})


@router.get("/tenants/{tenant_id}/inventory/{item_id}")
def get_inventory(request: Request, tenant_id: UUID, item_id: UUID, db: Db):
    with db.transaction() as connection:
        tenant_access(connection, request, tenant_id)
        item = run(connection, """
            SELECT id, sku, name, units, revision FROM ops_inventory_items
            WHERE tenant_id = :tenant AND id = :item
        """, tenant=tenant_id, item=item_id).mappings().one_or_none()
        if item is None:
            raise Problem(404, "ITEM_NOT_FOUND", "Inventory item was not found.")
        return private_response(item)


@router.post("/tenants/{tenant_id}/inventory", status_code=201)
def create_inventory(request: Request, tenant_id: UUID, data: InventoryInput, db: Db):
    with db.transaction() as connection:
        actor, _ = tenant_access(connection, request, tenant_id, OWNERS, mutation=True)

        def apply():
            item = run(connection, """
                INSERT INTO ops_inventory_items (tenant_id, sku, name, units)
                VALUES (:tenant, :sku, :name, :initial_units)
                ON CONFLICT (tenant_id, sku) DO NOTHING
                RETURNING id, sku, name, units, revision
            """, tenant=tenant_id, **data.model_dump()).mappings().one_or_none()
            if item is None:
                raise Problem(409, "SKU_EXISTS", "That SKU already exists in this tenant.")
            audit(connection, tenant_id, actor, "inventory.created", "inventory_item", item["id"])
            return item

        return idempotent(connection, request, tenant_id, actor, "inventory.create", data.model_dump(), 201, apply)
