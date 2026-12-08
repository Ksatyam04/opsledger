"""Order replay IDs by tenant commit and add private CSV artifacts."""

from alembic import context, op


revision = "0006_live_activity"
down_revision = "0005_queue_history"


def upgrade():
    connection = op.get_bind()
    attributes = context.config.attributes
    quote = connection.dialect.identifier_preparer.quote_identifier
    schema = quote(attributes["schema"])
    runtime = quote(attributes["runtime_role"])
    connection.exec_driver_sql(f"""
        ALTER TABLE tenant_events ALTER COLUMN id DROP DEFAULT;
        ALTER SEQUENCE tenant_events_id_seq CACHE 1;
        CREATE FUNCTION ops_allocate_event_id() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtextextended(
                TG_TABLE_SCHEMA || ':opsledger:events:' || NEW.tenant_id::text, 0));
            NEW.id := nextval(pg_get_serial_sequence(
                format('%I.tenant_events', TG_TABLE_SCHEMA), 'id'));
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER ops_event_commit_order BEFORE INSERT ON tenant_events
            FOR EACH ROW EXECUTE FUNCTION ops_allocate_event_id();

        CREATE POLICY inbox_recipient ON notifications AS RESTRICTIVE FOR SELECT
            USING (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid);
        CREATE POLICY inbox_mark_read ON notifications AS RESTRICTIVE FOR UPDATE
            USING (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid)
            WITH CHECK (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid);
        CREATE INDEX notifications_unread ON notifications (tenant_id, user_id) WHERE read_at IS NULL;
        CREATE INDEX audit_page ON audit_events (tenant_id, created_at DESC, id DESC);

        CREATE TABLE ops_export_artifacts (
            tenant_id uuid NOT NULL,
            file_id uuid NOT NULL,
            content bytea NOT NULL CHECK (octet_length(content) <= 8388608),
            expires_at timestamptz NOT NULL,
            PRIMARY KEY (tenant_id, file_id),
            FOREIGN KEY (tenant_id, file_id) REFERENCES stored_files(tenant_id, id)
        );
        ALTER TABLE ops_export_artifacts ENABLE ROW LEVEL SECURITY;
        ALTER TABLE ops_export_artifacts FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON ops_export_artifacts
            USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)
            WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid);
        CREATE INDEX ops_export_expiry ON ops_export_artifacts (tenant_id, expires_at);

        GRANT SELECT ON {schema}.audit_events, {schema}.notifications TO {runtime};
        GRANT UPDATE (read_at) ON {schema}.notifications TO {runtime};
        GRANT SELECT, INSERT, DELETE ON {schema}.ops_export_artifacts TO {runtime};
    """, execution_options={"no_parameters": True})
