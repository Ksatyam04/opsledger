import type { WorkspaceRole } from "./WorkspaceShell";
import type { AdjustmentInput, AdjustmentLimits, InventoryChoice } from "../features/requests/AdjustmentForm";
import type { RequestRow } from "../features/requests/RequestQueue";

export type Membership = { tenant_id: string; tenant_name: string; user_id: string; role: WorkspaceRole; active: boolean };
export type Identity = { user: { id: string; email: string }; memberships: Membership[] };
export type Item = InventoryChoice & { id: string };
export type Destination = { id: string; name: string; enabled: boolean; revision: number; endpoint_url: string; key_version?: "v1" | "v2" };
export type Definition = AdjustmentLimits & {
  contract_version: "inventory.adjustment.v1"; destination_id: string; two_person_approval: true;
};
type DestinationSnapshot = {
  destination_id: string; destination_name_snapshot: string | null; destination_revision: number; endpoint_snapshot: string;
};
export type Version = DestinationSnapshot & {
  id: string; workflow_id: string; version_no: number; definition: Definition; definition_sha256: string;
  workflow_name_snapshot: string | null; workflow_description_snapshot: string | null; created_at: string;
};
export type Workflow = {
  id: string; name: string; description: string; draft_revision: number; draft_definition: Definition;
  published_version_id: string | null; archived: boolean;
};
export type WorkflowWithVersions = Workflow & { versions: Version[] };
export type OpsRequest = AdjustmentInput & {
  id: string; logical_event_id: string; payload_sha256: string; status: RequestRow["status"];
  revision: number; submitted_by: string; created_at: string;
  workflow_name_snapshot: string | null; version_no: number;
};
export type RequestDetailRecord = OpsRequest & DestinationSnapshot;
export type Approval = {
  id: string; request_id: string; workflow_version_id: string; payload_sha256: string; revision: number;
  status: "pending" | "approved" | "rejected" | "cancelled"; decision_by: string | null;
};
export type Step = {
  id: string; kind: "validate" | "approval" | "deliver"; status: string; error_code: string | null;
  started_at: string | null; finished_at: string | null;
};
export type Delivery = {
  id: string; status: string; logical_event_id: string; acknowledged_at: string | null; error_code: string | null;
  retryable: boolean;
  receipt: { adjustment_id: string; receipt_id: string; units_after: number } | null;
};
export type DeliveryAttempt = {
  id: string; attempt_no: number; started_at: string; finished_at: string | null;
  lease_expires_at: string | null; http_status: number | null; error_code: string | null;
};
export type Change = <T>(path: string, method: string, body?: object, multipartKey?: string) => Promise<T>;
