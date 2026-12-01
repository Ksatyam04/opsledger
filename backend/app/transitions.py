"""Pure transitions over snapshots from the trusted transaction caller."""

from dataclasses import dataclass, replace
from uuid import UUID


class TransitionError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class RequestBinding:
    request_id: UUID
    workflow_version_id: UUID
    payload_sha256: str


@dataclass(frozen=True)
class RequestState:
    binding: RequestBinding
    submitted_by: UUID
    logical_event_id: UUID
    status: str = "queued"
    revision: int = 1


@dataclass(frozen=True)
class ApprovalState:
    binding: RequestBinding
    status: str = "pending"
    revision: int = 1


def _advance(state, status):
    return replace(state, status=status, revision=state.revision + 1)


def transition_request(
    request: RequestState, command: str, *, approval: ApprovalState | None = None,
    delivery_status: str | None = None, expected_revision: int | None = None, recoverable: bool = False,
) -> RequestState:
    """Advance a worker stage or retry recoverable delivery of the same event."""
    if command == "retry" and expected_revision != request.revision:
        raise TransitionError("REVISION_CONFLICT")
    if approval and request.binding != approval.binding:
        raise TransitionError("APPROVAL_BINDING_MISMATCH")
    if approval is None and delivery_status is None:
        next_status = {
            ("queued", "start_validation"): "running",
            ("running", "validation_passed"): "awaiting_approval",
            ("running", "validation_failed"): "failed",
        }.get((request.status, command))
        if next_status:
            return _advance(request, next_status)
    if approval and approval.status == "approved":
        if command == "start_delivery" and request.status == "queued":
            if delivery_status == "pending" or (recoverable and delivery_status in {"failed", "unknown"}):
                return _advance(request, "running")
        if command == "delivery_acknowledged" and request.status == "running" and delivery_status == "acknowledged":
            return _advance(request, "succeeded")
        if delivery_status in {"failed", "unknown"}:
            if command == "delivery_failed" and request.status == "running":
                return _advance(request, "failed")
            if command == "retry" and request.status == "failed" and recoverable:
                return _advance(request, "queued")
    raise TransitionError("INVALID_TRANSITION")


def decide_approval(
    request: RequestState, approval: ApprovalState, command: str, *, actor_id: UUID,
    active_role: str | None, expected_revision: int, expected_binding: RequestBinding,
) -> tuple[RequestState, ApprovalState]:
    """Propose a paired request/approval update for one distinct active owner."""
    if active_role != "owner":
        raise TransitionError("OWNER_REQUIRED")
    if actor_id == request.submitted_by:
        raise TransitionError("SELF_DECISION")
    if request.binding != approval.binding or request.binding != expected_binding:
        raise TransitionError("APPROVAL_BINDING_MISMATCH")
    if approval.revision != expected_revision:
        raise TransitionError("REVISION_CONFLICT")
    if request.status != "awaiting_approval" or approval.status != "pending":
        raise TransitionError("INVALID_TRANSITION")
    if command == "approve":
        return _advance(request, "queued"), _advance(approval, "approved")
    if command == "reject":
        return _advance(request, "rejected"), _advance(approval, "rejected")
    raise TransitionError("INVALID_TRANSITION")


def cancel_request(
    request: RequestState, approval: ApprovalState | None, *,
    expected_revision: int, delivery_status: str | None = None,
) -> tuple[RequestState, ApprovalState | None]:
    """Cancel work only before dispatch and close any linked pending approval."""
    if request.revision != expected_revision:
        raise TransitionError("REVISION_CONFLICT")
    if request.status not in {"queued", "running", "awaiting_approval"} or delivery_status not in {None, "pending"}:
        raise TransitionError("INVALID_TRANSITION")
    if approval and request.binding != approval.binding:
        raise TransitionError("APPROVAL_BINDING_MISMATCH")
    pending_approval = approval is not None and approval.status == "pending"
    if (request.status == "awaiting_approval") != pending_approval:
        raise TransitionError("INVALID_TRANSITION")
    if approval is not None and pending_approval:
        approval = _advance(approval, "cancelled")
    return _advance(request, "cancelled"), approval


_JOB_TRANSITIONS = {
    ("queued", "claim"): "running",
    ("queued", "cancel"): "cancelled",
    ("running", "succeed"): "succeeded",
    ("running", "fail"): "failed",
    ("running", "cancel"): "cancelled",
    ("running", "requeue"): "queued",
    ("running", "dead_letter"): "dead_letter",
}


def transition_job(
    status: str, command: str, *, lease_token: UUID | None = None, expected_lease_token: UUID | None = None,
) -> str:
    """Only the observed current lease can change a running job."""
    next_status = _JOB_TRANSITIONS.get((status, command))
    if next_status is None:
        raise TransitionError("INVALID_TRANSITION")
    if status == "running" and (lease_token is None or lease_token != expected_lease_token):
        raise TransitionError("LEASE_CONFLICT")
    return next_status


_DELIVERY_TRANSITIONS = {
    ("pending", "send"): "sending",
    ("failed", "send"): "sending",
    ("unknown", "send"): "sending",
    ("sending", "acknowledge"): "acknowledged",
    ("sending", "fail"): "failed",
    ("sending", "outcome_unknown"): "unknown",
}


def transition_delivery(status: str, command: str, *, recoverable: bool = False) -> str:
    """Track transport attempts. Failure requires a known absence of an effect."""
    next_status = _DELIVERY_TRANSITIONS.get((status, command))
    if next_status is None or (status in {"failed", "unknown"} and not recoverable):
        raise TransitionError("INVALID_TRANSITION")
    return next_status
