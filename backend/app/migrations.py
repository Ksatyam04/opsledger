"""Apply or inspect OpsLedger's schema under the dedicated migration login."""

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.exc import SQLAlchemyError

from backend.app.db import Database, make_engine, run
from backend.app.native import ROOT, FoundationError


VERSION_TABLE = "opsledger_alembic_version"


def migration_config(connection, schema, runtime_role):
    config = Config()
    config.set_main_option("script_location", str(ROOT / "backend" / "migrations"))
    config.attributes.update(connection=connection, schema=schema, runtime_role=runtime_role)
    return config


def check_role_boundary(connection, schema, runtime_role):
    safe = run(connection, """
        SELECT NOT (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb
            OR r.rolreplication)
          AND r.rolname <> current_user
          AND NOT pg_has_role(r.oid, current_user, 'MEMBER')
          AND NOT has_schema_privilege(r.oid, n.oid, 'CREATE')
          AND NOT EXISTS (
            SELECT FROM pg_roles elevated
            WHERE (elevated.rolsuper OR elevated.rolbypassrls OR elevated.rolcreaterole
                OR elevated.rolname IN ('pg_read_all_data', 'pg_write_all_data'))
              AND pg_has_role(r.oid, elevated.oid, 'MEMBER')
          )
          AND NOT EXISTS (
            SELECT FROM pg_class owned
            WHERE owned.relnamespace = n.oid AND owned.relkind IN ('r', 'p', 'S')
              AND (owned.relowner <> (current_user::regrole)::oid
                   OR pg_has_role(r.oid, owned.relowner, 'MEMBER'))
          )
        FROM pg_roles r CROSS JOIN pg_namespace n
        WHERE r.rolname = :runtime AND n.nspname = :schema
    """, schema=schema, runtime=runtime_role).scalar_one_or_none()
    if not safe:
        raise FoundationError("DB_ROLE_INVALID: runtime must be separate, restricted and unable to own schema objects")


def upgrade(database, runtime_role, target="head"):
    with database.transaction() as connection:
        run(connection, "SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))",
            scope=f"opsledger:migrations:{database.schema}")
        check_role_boundary(connection, database.schema, runtime_role)
        config = migration_config(connection, database.schema, runtime_role)
        command.upgrade(config, target)


def check_runtime_access(database, runtime_role):
    with database.transaction() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        safe = run(connection, """
            SELECT current_user = :runtime
              AND has_schema_privilege(n.oid, 'USAGE')
              AND NOT has_schema_privilege(n.oid, 'CREATE')
              AND NOT EXISTS (
                SELECT FROM (VALUES
                    ('users', 'SELECT'), ('users', 'INSERT'),
                    ('tenants', 'SELECT'), ('tenants', 'INSERT'),
                    ('memberships', 'SELECT'), ('memberships', 'INSERT'),
                    ('auth_sessions', 'SELECT'), ('auth_sessions', 'INSERT'),
                    ('preauth_csrf', 'SELECT'), ('preauth_csrf', 'INSERT'),
                    ('ops_inventory_items', 'SELECT'), ('ops_inventory_items', 'INSERT'),
                    ('idempotency_records', 'SELECT'), ('idempotency_records', 'INSERT'),
                    ('audit_events', 'INSERT'), ('audit_events', 'SELECT'),
                    ('notifications', 'SELECT'), ('notifications', 'INSERT'),
                    ('ops_export_artifacts', 'SELECT'), ('ops_export_artifacts', 'INSERT'),
                    ('ops_export_artifacts', 'DELETE')
                ) AS required(table_name, privilege)
                WHERE NOT has_table_privilege(format('%I.%I', n.nspname, required.table_name), required.privilege)
              )
              AND NOT EXISTS (
                SELECT FROM (VALUES
                    ('memberships', 'role'), ('memberships', 'active'),
                    ('auth_sessions', 'csrf_hash'), ('auth_sessions', 'revoked_at'),
                    ('preauth_csrf', 'consumed_at'), ('notifications', 'read_at')
                ) AS required(table_name, column_name)
                WHERE NOT has_column_privilege(format('%I.%I', n.nspname, required.table_name),
                                               required.column_name, 'UPDATE')
              )
              AND NOT EXISTS (
                SELECT FROM (VALUES ('users'), ('audit_events'), ('ops_workflow_versions'),
                    ('ops_receiver_receipts'), ('ops_inventory_adjustments'), ('idempotency_records'),
                    ('portfolio_schema_migrations'), ('opsledger_alembic_version')
                ) AS guarded(table_name)
                WHERE has_any_column_privilege(format('%I.%I', n.nspname, guarded.table_name), 'UPDATE')
                   OR has_table_privilege(format('%I.%I', n.nspname, guarded.table_name), 'DELETE, TRUNCATE')
              )
              AND NOT EXISTS (
                SELECT FROM (VALUES ('payload'), ('payload_sha256'), ('submitted_by'),
                    ('workflow_version_id'), ('logical_event_id'), ('created_at')) AS guarded(column_name)
                WHERE has_column_privilege(format('%I.ops_requests', n.nspname), guarded.column_name, 'UPDATE')
              )
              AND NOT EXISTS (
                SELECT FROM (VALUES ('destination_id'), ('endpoint_snapshot'), ('destination_revision'),
                    ('logical_event_id'), ('body_sha256')) AS guarded(column_name)
                WHERE has_column_privilege(format('%I.ops_deliveries', n.nspname), guarded.column_name, 'UPDATE')
              )
              AND NOT EXISTS (
                SELECT FROM (VALUES ('endpoint_url'), ('secret_ref'), ('secret_version')) AS guarded(column_name)
                WHERE has_column_privilege(format('%I.ops_destinations', n.nspname), guarded.column_name, 'UPDATE')
              )
              AND NOT has_any_column_privilege(format('%I.ops_export_artifacts', n.nspname), 'UPDATE')
              AND NOT has_table_privilege(format('%I.notifications', n.nspname), 'DELETE, TRUNCATE')
            FROM pg_namespace n WHERE n.nspname = :schema
        """, runtime=runtime_role, schema=database.schema).scalar_one()
        if not safe:
            raise FoundationError("DB_RUNTIME_GRANTS_INVALID: check OpsLedger's runtime privileges")

        # Verify the actual runtime connection has RLS enabled even when the
        # development schema contains no tenant rows.
        protected = run(connection, """
            SELECT count(*) = 16 AND bool_and(c.relforcerowsecurity AND row_security_active(c.oid))
              AND bool_and(EXISTS (
                  SELECT FROM pg_policy p WHERE p.polrelid = c.oid AND p.polname = 'tenant_isolation'
                    AND p.polqual IS NOT NULL AND p.polwithcheck IS NOT NULL
              ))
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = :schema AND c.relname IN ('ops_inventory_items', 'audit_events',
                'idempotency_records', 'ops_workflow_versions', 'ops_requests', 'ops_approvals',
                'ops_deliveries', 'ops_receiver_receipts', 'job_runs', 'tenant_events',
                'stored_files', 'ops_imports', 'ops_import_rows', 'ops_import_sources',
                'notifications', 'ops_export_artifacts')
        """, schema=database.schema).scalar_one()
        if not protected:
            raise FoundationError("DB_RUNTIME_RLS_INVALID: check OpsLedger's tenant policies")
        visible = run(connection, "SELECT EXISTS (SELECT FROM ops_inventory_items)").scalar_one()
        if visible:
            raise FoundationError("DB_RUNTIME_RLS_INVALID: inventory is visible without a tenant context")


def migrate(logins, *, check=False):
    runtime = logins["DATABASE_URL"].role
    engine = make_engine(logins["MIGRATION_DATABASE_URL"])
    runtime_engine = make_engine(logins["DATABASE_URL"])
    try:
        database = Database(engine)
        if not check:
            upgrade(database, runtime)
        with database.transaction() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            check_role_boundary(connection, database.schema, runtime)
            config = migration_config(connection, database.schema, runtime)
            expected = ScriptDirectory.from_config(config).get_current_head()
            actual = MigrationContext.configure(connection, opts={
                "version_table": VERSION_TABLE, "version_table_schema": database.schema,
            }).get_current_revision()
            if actual != expected:
                raise FoundationError("MIGRATION_REQUIRED: run project migrate with the configured migration login")
        check_runtime_access(Database(runtime_engine, database.schema), runtime)
    except SQLAlchemyError as error:
        state = getattr(getattr(error, "orig", None), "sqlstate", None)
        raise FoundationError(f"MIGRATION_FAILED: PostgreSQL SQLSTATE {state or 'unavailable'}") from None
    finally:
        runtime_engine.dispose()
        engine.dispose()
    return expected
