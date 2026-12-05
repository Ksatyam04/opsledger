"""Grant the O04 runtime only the operations used by the workflow."""

from alembic import context, op


revision = "0003_workflow_execution"
down_revision = "0002_identity_permissions"

INSERT_AND_READ = (
    "ops_destinations", "ops_workflows", "ops_workflow_versions", "ops_requests",
    "ops_step_executions", "ops_approvals", "ops_deliveries", "ops_delivery_attempts",
    "ops_receiver_receipts", "job_runs", "job_attempts", "tenant_events",
)
UPDATE_COLUMNS = {
    "ops_workflows": "name, description, draft_definition, draft_revision, published_version_id",
    "ops_requests": "status, revision, active_job_id, updated_at",
    "ops_step_executions": "status, job_id, started_at, finished_at, error_code",
    "ops_approvals": "status, decision_by, decision_note, decided_at, revision",
    "ops_deliveries": "status, acknowledged_at",
    "ops_delivery_attempts": "finished_at, http_status, error_code",
    "ops_inventory_items": "units, revision",
    "job_runs": (
        "status, progress, attempt_count, available_at, lease_token, lease_expires_at, "
        "result, error_code, updated_at"
    ),
    "job_attempts": "finished_at, outcome, error_code",
}


def upgrade():
    connection = op.get_bind()
    attributes = context.config.attributes
    quote = connection.dialect.identifier_preparer.quote_identifier
    schema = quote(attributes["schema"])
    runtime = quote(attributes["runtime_role"])
    tables = ", ".join(f"{schema}.{table}" for table in INSERT_AND_READ)
    connection.exec_driver_sql(f"GRANT SELECT, INSERT ON {tables} TO {runtime}")
    connection.exec_driver_sql(
        f"GRANT INSERT ON {schema}.notifications, {schema}.ops_inventory_adjustments TO {runtime}"
    )
    connection.exec_driver_sql(f"GRANT USAGE ON SEQUENCE {schema}.tenant_events_id_seq TO {runtime}")
    for table, columns in UPDATE_COLUMNS.items():
        connection.exec_driver_sql(f"GRANT UPDATE ({columns}) ON {schema}.{table} TO {runtime}")
