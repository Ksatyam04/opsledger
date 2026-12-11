"""Make the tenant event lookup directly indexable under forced RLS."""
from alembic import context, op

revision = "0007_request_event_lookup"
down_revision = "0006_live_activity"


def upgrade():
    connection = op.get_bind()
    attributes = context.config.attributes
    schema = connection.dialect.identifier_preparer.quote_identifier(attributes["schema"])
    connection.exec_driver_sql(f"""
        ALTER TABLE {schema}.tenant_events ADD COLUMN request_id_uuid uuid
            GENERATED ALWAYS AS (
                CASE WHEN (payload->>'request_id') ~
                    '^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$'
                THEN (payload->>'request_id')::uuid ELSE NULL END
            ) STORED;
        CREATE INDEX tenant_events_request_uuid_latest ON {schema}.tenant_events
            (tenant_id, request_id_uuid, id DESC) WHERE request_id_uuid IS NOT NULL;
        DROP INDEX {schema}.tenant_events_request_latest;
    """, execution_options={"no_parameters": True})
