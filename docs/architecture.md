# OpsLedger architecture

## Native service

`scripts.project` owns the local command interface. FastAPI runs on loopback. The liveness route tests the API process. The readiness route runs a bounded, read-only query through the configured PostgreSQL 17 client under the application role. Application queries use SQLAlchemy Core and psycopg. Configuration and PostgreSQL errors use safe categories in HTTP responses and command output.

The frontend builds a typed readiness client shared by future browser work. Its tests use synthetic responses. Python wheels and the TypeScript compiler are locked in `backend/requirements.txt` and `frontend/package-lock.json`. Installed distributions carry their dependency license notices.

## Migrations and roles

Alembic revision `0001_shared_domain` applies the shared DDL and the OpsLedger DDL in that order in a fresh schema. It adopts the existing bootstrap ledger only when both source hashes match the recorded baseline. Revision `0002_identity_permissions` grants the configured runtime login the identity and inventory privileges used at this gate. The app login has no table ownership, schema CREATE, BYPASSRLS, superuser role or membership in the migration owner. The migration login owns the tables and version ledger. Each migration runs in a PostgreSQL transaction under a per-schema advisory lock.

The trusted identity gateway queries users, sessions and memberships with bound parameters. For tenant activity, it verifies the session and live role first, then sets `app.tenant_id` transaction-locally. The 21 tenant business tables in the shared and domain baselines have forced RLS. Runtime inventory queries also bind the tenant ID explicitly. Composite foreign keys enforce tenant ownership of references independently of row visibility. For example, `audit_events(tenant_id, actor_id)` references `memberships(tenant_id, user_id)`. The database setting is a defense against mistakes in trusted queries. Possession of the application database login is equivalent to access to the trusted gateway.

Registration hashes passwords with Argon2id. Sessions and pre-auth challenges store only digests. Pre-auth challenges expire after ten minutes and are consumed once, including on rejected credentials. Authenticated sessions expire after eight hours. Logout revokes the session and registration or login rotates its token and CSRF context. Local rate limits apply to credential requests and challenge issuance per API process. A mutation checks its allowed Origin and CSRF context before writing. Tenant membership reads and mutations hold the active membership lock for the transaction.

Tenant creation commits the tenant, owner membership and audit together. A per-tenant advisory lock serializes membership changes so concurrent owner removals cannot both pass the last-owner check. Team and inventory mutations commit their effect, audit and idempotency receipt together. The receipt is scoped by tenant, actor, operation and key. Identical inputs replay the stored response and changed inputs return a conflict. The recorded expiry is 24 hours. Until retention cleanup is implemented, existing receipts continue to replay after that timestamp.

Integration tests run the actual API using the configured runtime login against fresh, uniquely named schemas inside `opsledger_dev`. A separate fixture simulates upgrading the bootstrap with an existing row. The migration login creates those schemas and drops only those test-owned schemas at teardown. The test for the inventory adjustment foreign key uses the migration login with forced RLS because O01's runtime grants exclude receiver writes.

The development schema receives migrations and table grants through `project migrate`. `project migrate-check` uses read-only transactions under both logins. The migration login checks revision and ownership. The runtime login checks its effective O01 grants, observes active forced RLS on inventory, audit and idempotency tables, and verifies that its inventory query without a tenant context returns no rows.

## Planned product workflow

```mermaid
flowchart LR
    node0["Submit"]
    node1["Authorize"]
    node2["Transaction + audit"]
    node3["Outbox"]
    node4["Delivery"]
    node0 --> node1 --> node2 --> node3 --> node4
```

See the product specification for implementation milestones and verification criteria.
