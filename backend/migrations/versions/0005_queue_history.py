"""Index queue reads and retain the display context of future publications."""

from alembic import context, op


revision = "0005_queue_history"
down_revision = "0004_csv_imports"


def upgrade():
    connection = op.get_bind()
    attributes = context.config.attributes
    quote = connection.dialect.identifier_preparer.quote_identifier
    schema = quote(attributes["schema"])
    runtime = quote(attributes["runtime_role"])
    connection.exec_driver_sql(f"""
        ALTER TABLE {schema}.ops_workflow_versions
            ADD COLUMN workflow_name_snapshot text,
            ADD COLUMN workflow_description_snapshot text,
            ADD COLUMN destination_name_snapshot text;

        CREATE INDEX ops_requests_queue ON {schema}.ops_requests (tenant_id, created_at DESC, id DESC);
        CREATE INDEX tenant_events_request_latest ON {schema}.tenant_events
            (tenant_id, (payload->>'request_id'), id DESC) WHERE payload ? 'request_id';

        GRANT UPDATE (name, enabled, revision) ON {schema}.ops_destinations TO {runtime};
    """, execution_options={"no_parameters": True})
