"""Stage private CSV bytes and protect finalized import receipts and mappings."""

from alembic import context, op


revision = "0004_csv_imports"
down_revision = "0003_workflow_execution"


def upgrade():
    connection = op.get_bind()
    attributes = context.config.attributes
    quote = connection.dialect.identifier_preparer.quote_identifier
    schema = quote(attributes["schema"])
    runtime = quote(attributes["runtime_role"])
    connection.exec_driver_sql("""
        ALTER TABLE ops_imports ADD CONSTRAINT ops_imports_source_once UNIQUE (tenant_id, stored_file_id);
        CREATE TABLE ops_import_sources (
            tenant_id uuid NOT NULL,
            import_id uuid NOT NULL,
            content bytea NOT NULL CHECK (octet_length(content) <= 5242880),
            PRIMARY KEY (tenant_id, import_id),
            FOREIGN KEY (tenant_id, import_id) REFERENCES ops_imports(tenant_id, id)
        );
        ALTER TABLE ops_import_sources ENABLE ROW LEVEL SECURITY;
        ALTER TABLE ops_import_sources FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON ops_import_sources
          USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)
          WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid);

        CREATE FUNCTION ops_guard_finalized_import() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Finalized import data is immutable' USING ERRCODE = '23514';
        END;
        $$;
        CREATE TRIGGER ops_import_finalized BEFORE UPDATE ON ops_imports
          FOR EACH ROW WHEN (OLD.status = 'submitted') EXECUTE FUNCTION ops_guard_finalized_import();
        CREATE TRIGGER ops_import_row_mapped BEFORE UPDATE ON ops_import_rows
          FOR EACH ROW WHEN (OLD.request_id IS NOT NULL) EXECUTE FUNCTION ops_guard_finalized_import();

        CREATE FUNCTION ops_guard_import_row_write() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (SELECT status FROM ops_imports WHERE tenant_id = NEW.tenant_id AND id = NEW.import_id
                FOR SHARE) = 'submitted' THEN
                RAISE EXCEPTION 'Finalized import rows are immutable' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER ops_import_row_write BEFORE INSERT OR UPDATE ON ops_import_rows
          FOR EACH ROW EXECUTE FUNCTION ops_guard_import_row_write();
    """)
    connection.exec_driver_sql(
        f"GRANT SELECT, INSERT ON {schema}.ops_imports, {schema}.ops_import_rows, {schema}.stored_files TO {runtime}"
    )
    connection.exec_driver_sql(f"GRANT SELECT, INSERT, DELETE ON {schema}.ops_import_sources TO {runtime}")
    connection.exec_driver_sql(f"""
        GRANT UPDATE (status, source_rows, valid_rows, report, confirmation_sha256, confirmed_by,
                      confirmed_at, confirmation_result) ON {schema}.ops_imports TO {runtime};
        GRANT UPDATE (request_id) ON {schema}.ops_import_rows TO {runtime};
        GRANT UPDATE (status) ON {schema}.stored_files TO {runtime};
    """)
