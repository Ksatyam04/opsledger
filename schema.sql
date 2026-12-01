-- OpsLedger PostgreSQL 17 domain contract. Apply shared/core.sql first.
-- Inventory adjustment is the bounded MVP workflow; this is not an accounting ledger.
BEGIN;

CREATE TABLE ops_destinations (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  name text NOT NULL, endpoint_url text NOT NULL, secret_ref text NOT NULL,
  secret_version text NOT NULL DEFAULT 'v1',
  enabled boolean NOT NULL DEFAULT true, revision integer NOT NULL DEFAULT 1,
  created_by uuid NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,name),
  CHECK (revision > 0),
  FOREIGN KEY (tenant_id,created_by) REFERENCES memberships(tenant_id,user_id)
);

CREATE TABLE ops_workflows (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 120),
  description text NOT NULL DEFAULT '',
  draft_definition jsonb NOT NULL CHECK (jsonb_typeof(draft_definition)='object'),
  draft_revision integer NOT NULL DEFAULT 1 CHECK (draft_revision > 0),
  published_version_id uuid, archived_at timestamptz, created_by uuid NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), UNIQUE (tenant_id,id),
  FOREIGN KEY (tenant_id,created_by) REFERENCES memberships(tenant_id,user_id)
);

CREATE TABLE ops_workflow_versions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  workflow_id uuid NOT NULL, version_no integer NOT NULL CHECK (version_no > 0),
  contract_version text NOT NULL CHECK (contract_version='inventory.adjustment.v1'),
  definition jsonb NOT NULL CHECK (jsonb_typeof(definition)='object'),
  definition_sha256 char(64) NOT NULL CHECK (definition_sha256 ~ '^[0-9a-f]{64}$'),
  destination_id uuid NOT NULL,
  endpoint_snapshot text NOT NULL, destination_revision integer NOT NULL,
  secret_ref_snapshot text NOT NULL, secret_version_snapshot text NOT NULL,
  created_by uuid NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,workflow_id,id), UNIQUE (tenant_id,workflow_id,version_no),
  FOREIGN KEY (tenant_id,workflow_id) REFERENCES ops_workflows(tenant_id,id),
  FOREIGN KEY (tenant_id,destination_id) REFERENCES ops_destinations(tenant_id,id),
  FOREIGN KEY (tenant_id,created_by) REFERENCES memberships(tenant_id,user_id)
);
ALTER TABLE ops_workflows ADD FOREIGN KEY (tenant_id,id,published_version_id)
  REFERENCES ops_workflow_versions(tenant_id,workflow_id,id);

CREATE TABLE ops_requests (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  workflow_version_id uuid NOT NULL,
  logical_event_id uuid NOT NULL DEFAULT gen_random_uuid(),
  payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object'),
  payload_sha256 char(64) NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
  status text NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','running','awaiting_approval','succeeded','rejected','failed','cancelled')),
  revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
  active_job_id uuid, submitted_by uuid NOT NULL, cancel_requested_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,id,workflow_version_id), UNIQUE (tenant_id,logical_event_id),
  FOREIGN KEY (tenant_id,workflow_version_id) REFERENCES ops_workflow_versions(tenant_id,id),
  FOREIGN KEY (tenant_id,active_job_id) REFERENCES job_runs(tenant_id,id),
  FOREIGN KEY (tenant_id,submitted_by) REFERENCES memberships(tenant_id,user_id)
);
CREATE INDEX ops_requests_inbox ON ops_requests(tenant_id,status,created_at DESC,id);
CREATE INDEX ops_requests_mine ON ops_requests(tenant_id,submitted_by,created_at DESC,id);

CREATE TABLE ops_step_executions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  request_id uuid NOT NULL, position integer NOT NULL CHECK (position BETWEEN 1 AND 3),
  kind text NOT NULL CHECK (kind IN ('validate','approval','deliver')),
  status text NOT NULL CHECK (status IN ('pending','running','waiting','succeeded','failed','cancelled')),
  job_id uuid, started_at timestamptz, finished_at timestamptz, error_code text,
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,request_id,id), UNIQUE (tenant_id,request_id,position),
  FOREIGN KEY (tenant_id,request_id) REFERENCES ops_requests(tenant_id,id),
  FOREIGN KEY (tenant_id,job_id) REFERENCES job_runs(tenant_id,id),
  CHECK ((position=1 AND kind='validate') OR (position=2 AND kind='approval') OR (position=3 AND kind='deliver'))
);

CREATE TABLE ops_approvals (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  request_id uuid NOT NULL, step_id uuid NOT NULL, workflow_version_id uuid NOT NULL,
  payload_sha256 char(64) NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','cancelled')),
  decision_by uuid, decision_note text, decided_at timestamptz,
  revision integer NOT NULL DEFAULT 1 CHECK (revision > 0), created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,request_id,step_id),
  FOREIGN KEY (tenant_id,request_id,workflow_version_id) REFERENCES ops_requests(tenant_id,id,workflow_version_id),
  FOREIGN KEY (tenant_id,request_id,step_id) REFERENCES ops_step_executions(tenant_id,request_id,id),
  FOREIGN KEY (tenant_id,decision_by) REFERENCES memberships(tenant_id,user_id),
  CHECK ((status IN ('approved','rejected') AND decision_by IS NOT NULL AND decided_at IS NOT NULL)
    OR (status IN ('pending','cancelled') AND decision_by IS NULL AND decided_at IS NULL))
);
CREATE INDEX ops_approval_inbox ON ops_approvals(tenant_id,status,created_at,id);

CREATE TABLE ops_deliveries (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  request_id uuid NOT NULL, destination_id uuid NOT NULL,
  logical_event_id uuid NOT NULL, body_sha256 char(64) NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
  -- Copy the immutable endpoint/version from the published workflow, never from
  -- the current mutable destination row. Rotation must preserve pending key versions.
  endpoint_snapshot text NOT NULL, destination_revision integer NOT NULL,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sending','acknowledged','failed','unknown')),
  created_at timestamptz NOT NULL DEFAULT now(), acknowledged_at timestamptz,
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,logical_event_id), UNIQUE (tenant_id,request_id),
  FOREIGN KEY (tenant_id,request_id) REFERENCES ops_requests(tenant_id,id),
  FOREIGN KEY (tenant_id,destination_id) REFERENCES ops_destinations(tenant_id,id)
);

CREATE TABLE ops_delivery_attempts (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  delivery_id uuid NOT NULL, attempt_no integer NOT NULL CHECK (attempt_no > 0),
  job_attempt_id uuid NOT NULL, started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
  http_status integer CHECK (http_status BETWEEN 100 AND 599), error_code text,
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,delivery_id,attempt_no),
  FOREIGN KEY (tenant_id,delivery_id) REFERENCES ops_deliveries(tenant_id,id),
  FOREIGN KEY (tenant_id,job_attempt_id) REFERENCES job_attempts(tenant_id,id)
);

CREATE TABLE ops_inventory_items (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  sku text NOT NULL CHECK (length(sku) BETWEEN 1 AND 80), name text NOT NULL,
  units bigint NOT NULL DEFAULT 0 CHECK (units >= 0), revision integer NOT NULL DEFAULT 1,
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,sku), CHECK (revision > 0)
);

CREATE TABLE ops_receiver_receipts (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  logical_event_id uuid NOT NULL, body_sha256 char(64) NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
  response jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,logical_event_id)
);

CREATE TABLE ops_inventory_adjustments (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  item_id uuid NOT NULL, receipt_id uuid NOT NULL, delta bigint NOT NULL CHECK (delta <> 0),
  reason text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,receipt_id),
  FOREIGN KEY (tenant_id,item_id) REFERENCES ops_inventory_items(tenant_id,id),
  FOREIGN KEY (tenant_id,receipt_id) REFERENCES ops_receiver_receipts(tenant_id,id)
);

CREATE TABLE ops_imports (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  workflow_version_id uuid NOT NULL, stored_file_id uuid NOT NULL, job_id uuid NOT NULL,
  status text NOT NULL CHECK (status IN ('validating','review','submitted','failed')),
  source_rows integer NOT NULL DEFAULT 0, valid_rows integer NOT NULL DEFAULT 0,
  report jsonb NOT NULL DEFAULT '{}', created_by uuid NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  confirmation_sha256 char(64), confirmed_by uuid, confirmed_at timestamptz,
  confirmation_result jsonb,
  UNIQUE (tenant_id,id),
  FOREIGN KEY (tenant_id,workflow_version_id) REFERENCES ops_workflow_versions(tenant_id,id),
  FOREIGN KEY (tenant_id,stored_file_id) REFERENCES stored_files(tenant_id,id),
  FOREIGN KEY (tenant_id,job_id) REFERENCES job_runs(tenant_id,id),
  FOREIGN KEY (tenant_id,created_by) REFERENCES memberships(tenant_id,user_id),
  FOREIGN KEY (tenant_id,confirmed_by) REFERENCES memberships(tenant_id,user_id),
  CHECK (source_rows >= 0 AND valid_rows BETWEEN 0 AND source_rows),
  CHECK ((status='submitted' AND confirmation_sha256 IS NOT NULL AND confirmation_sha256 ~ '^[0-9a-f]{64}$'
    AND confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL AND confirmation_result IS NOT NULL)
    OR (status<>'submitted' AND confirmation_sha256 IS NULL AND confirmed_by IS NULL
    AND confirmed_at IS NULL AND confirmation_result IS NULL))
);

CREATE TABLE ops_import_rows (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL REFERENCES tenants(id),
  import_id uuid NOT NULL, source_row integer NOT NULL CHECK (source_row > 0),
  row_sha256 char(64) NOT NULL CHECK (row_sha256 ~ '^[0-9a-f]{64}$'),
  validated_payload jsonb, error_code text, request_id uuid,
  UNIQUE (tenant_id,id), UNIQUE (tenant_id,import_id,source_row), UNIQUE (tenant_id,request_id),
  FOREIGN KEY (tenant_id,import_id) REFERENCES ops_imports(tenant_id,id),
  FOREIGN KEY (tenant_id,request_id) REFERENCES ops_requests(tenant_id,id),
  CHECK ((validated_payload IS NOT NULL AND error_code IS NULL)
    OR (validated_payload IS NULL AND error_code IS NOT NULL AND request_id IS NULL))
);

DO $$
DECLARE relation_name text;
BEGIN
  FOREACH relation_name IN ARRAY ARRAY['ops_destinations','ops_workflows','ops_workflow_versions',
    'ops_requests','ops_step_executions','ops_approvals','ops_deliveries','ops_delivery_attempts',
    'ops_inventory_items','ops_receiver_receipts','ops_inventory_adjustments','ops_imports','ops_import_rows'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',relation_name);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY',relation_name);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = NULLIF(current_setting(''app.tenant_id'',true),'''')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting(''app.tenant_id'',true),'''')::uuid)',relation_name);
  END LOOP;
END $$;

-- Application/migration tests must also enforce immutable version definitions,
-- payloads and receipt rows. Use restricted UPDATE grants or update-blocking
-- triggers for those columns; do not confuse RLS with column immutability.
COMMIT;
