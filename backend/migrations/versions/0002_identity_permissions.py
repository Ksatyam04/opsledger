"""Grant the runtime login the privileges used by the O01 routes."""

from alembic import context, op


revision = "0002_identity_permissions"
down_revision = "0001_shared_domain"


def upgrade():
    connection = op.get_bind()
    attributes = context.config.attributes
    quote = connection.dialect.identifier_preparer.quote_identifier
    schema = quote(attributes["schema"])
    runtime = quote(attributes["runtime_role"])
    connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {runtime}")
    for table in ("users", "tenants", "memberships", "auth_sessions", "preauth_csrf",
                  "ops_inventory_items", "idempotency_records"):
        connection.exec_driver_sql(f"GRANT SELECT, INSERT ON {schema}.{table} TO {runtime}")
    connection.exec_driver_sql(f"GRANT INSERT ON {schema}.audit_events TO {runtime}")
    for table, columns in (
        ("preauth_csrf", "consumed_at"),
        ("auth_sessions", "csrf_hash, revoked_at"),
        ("memberships", "role, active"),
    ):
        connection.exec_driver_sql(f"GRANT UPDATE ({columns}) ON {schema}.{table} TO {runtime}")
