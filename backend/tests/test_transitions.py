"""Exercise the workflow rules with deterministic synthetic state snapshots."""

from dataclasses import replace
import unittest
from uuid import UUID

from backend.app.canonical import canonical_sha256
from backend.app.transitions import (
    ApprovalState, RequestBinding, RequestState, TransitionError, cancel_request, decide_approval,
    transition_delivery, transition_job, transition_request,
)


class TransitionTests(unittest.TestCase):
    def setUp(self):
        self.binding = RequestBinding(
            UUID(int=1), UUID(int=2),
            canonical_sha256({"sku": "SYNTH-A12", "delta": -2, "reason": "Synthetic request"}),
        )
        self.submitter = UUID(int=3)
        self.approver = UUID(int=4)
        self.queued = RequestState(self.binding, self.submitter, UUID(int=5))
        self.waiting = replace(self.queued, status="awaiting_approval", revision=3)
        self.approval = ApprovalState(self.binding)

    def decision(self, command="approve", *, request=None, approval=None, **overrides):
        options = dict(actor_id=self.approver, active_role="owner", expected_revision=1, expected_binding=self.binding)
        return decide_approval(request or self.waiting, approval or self.approval, command, **(options | overrides))

    def test_validated_approval_and_acknowledgment_preserve_immutable_binding(self):
        validating = transition_request(self.queued, "start_validation")
        waiting = transition_request(validating, "validation_passed")
        self.assertEqual(waiting, self.waiting)
        queued, approval = self.decision(request=waiting)
        self.assertEqual((approval.status, approval.revision, approval.binding), ("approved", 2, self.binding))
        delivering = transition_request(queued, "start_delivery", approval=approval, delivery_status="pending")
        sending = transition_delivery("pending", "send")
        acknowledged = transition_delivery(sending, "acknowledge")
        finished = transition_request(delivering, "delivery_acknowledged", approval=approval, delivery_status=acknowledged)
        self.assertEqual(finished, replace(self.queued, status="succeeded", revision=6))
        self.assertEqual((self.queued.revision, self.approval.status), (1, "pending"))

    def test_decision_requires_distinct_active_owner_and_exact_binding(self):
        for actor, role, message in (
            (self.submitter, "owner", "SELF_DECISION"),
            (self.approver, "editor", "OWNER_REQUIRED"),
            (self.approver, "viewer", "OWNER_REQUIRED"),
            (self.approver, None, "OWNER_REQUIRED"),
        ):
            with self.subTest(actor=actor, role=role), self.assertRaisesRegex(TransitionError, message):
                self.decision(actor_id=actor, active_role=role)
        for mismatch in (
            replace(self.binding, request_id=UUID(int=8)),
            replace(self.binding, workflow_version_id=UUID(int=8)),
            replace(self.binding, payload_sha256="0" * 64),
        ):
            with self.subTest(binding=mismatch), self.assertRaisesRegex(TransitionError, "APPROVAL_BINDING_MISMATCH"):
                self.decision(expected_binding=mismatch)
            with self.assertRaisesRegex(TransitionError, "APPROVAL_BINDING_MISMATCH"):
                self.decision(approval=ApprovalState(mismatch))

    def test_second_decision_with_stale_or_current_revision_cannot_win(self):
        request, approval = self.decision("reject")
        self.assertEqual((request.status, approval.status), ("rejected", "rejected"))
        with self.assertRaisesRegex(TransitionError, "REVISION_CONFLICT"):
            self.decision(request=request, approval=approval)
        with self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
            self.decision(request=request, approval=approval, expected_revision=2)
        with self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
            self.decision("submit")

    def test_cancel_closes_pending_approval_and_denies_late_decisions(self):
        request, approval = cancel_request(self.waiting, self.approval, expected_revision=3)
        self.assertEqual((request.status, request.revision), ("cancelled", 4))
        self.assertEqual((approval.status, approval.revision), ("cancelled", 2))
        with self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
            self.decision(request=request, approval=approval, expected_revision=2)
        with self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
            cancel_request(self.waiting, None, expected_revision=3)
        with self.assertRaisesRegex(TransitionError, "REVISION_CONFLICT"):
            cancel_request(self.waiting, self.approval, expected_revision=2)

    def test_cancel_preserves_a_prior_approval_and_stops_at_dispatch(self):
        request, approval = self.decision()
        cancelled, retained = cancel_request(request, approval, expected_revision=4, delivery_status="pending")
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(retained, approval)
        for status in ("sending", "unknown", "acknowledged", "failed"):
            with self.subTest(delivery=status), self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
                cancel_request(request, approval, expected_revision=4, delivery_status=status)

    def test_retry_keeps_the_event_and_requires_recoverable_delivery(self):
        delivering = replace(self.queued, status="running", revision=5)
        approval = ApprovalState(self.binding, "approved")
        unknown = transition_delivery("sending", "outcome_unknown")
        failed = transition_request(delivering, "delivery_failed", approval=approval, delivery_status=unknown)
        retry_options = dict(approval=approval, delivery_status=unknown)
        with self.assertRaisesRegex(TransitionError, "REVISION_CONFLICT"):
            transition_request(failed, "retry", expected_revision=5, recoverable=True, **retry_options)
        with self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
            transition_request(failed, "retry", expected_revision=6, **retry_options)
        retry = transition_request(failed, "retry", expected_revision=6, recoverable=True, **retry_options)
        self.assertEqual(retry, replace(self.queued, revision=7))
        with self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
            cancel_request(retry, approval, expected_revision=7, delivery_status=unknown)
        self.assertEqual(transition_delivery(unknown, "send", recoverable=True), "sending")

    def test_request_cannot_skip_validation_or_approval_or_infer_success(self):
        running = transition_request(self.queued, "start_validation")
        failed = transition_request(running, "validation_failed")
        approved = ApprovalState(self.binding, "approved")
        for state, command, context in (
            (self.queued, "validation_passed", {}),
            (self.queued, "start_delivery", {"delivery_status": "pending"}),
            (self.waiting, "start_delivery", {"approval": self.approval, "delivery_status": "pending"}),
            (running, "validation_passed", {"approval": approved, "delivery_status": "sending"}),
            (running, "delivery_acknowledged", {"approval": approved, "delivery_status": "unknown"}),
            (failed, "retry", {"expected_revision": failed.revision, "recoverable": True}),
            (replace(running, status="succeeded"), "start_validation", {}),
        ):
            with self.subTest(state=state.status, command=command, context=context):
                with self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
                    transition_request(state, command, **context)
        wrong_approval = replace(approved, binding=replace(self.binding, request_id=UUID(int=8)))
        with self.assertRaisesRegex(TransitionError, "APPROVAL_BINDING_MISMATCH"):
            transition_request(self.queued, "start_delivery", approval=wrong_approval, delivery_status="pending")

    def test_job_rejects_stale_lease_after_requeue_and_reclaim(self):
        old, new = UUID(int=9), UUID(int=10)
        running = transition_job("queued", "claim")
        queued = transition_job(running, "requeue", lease_token=old, expected_lease_token=old)
        running = transition_job(queued, "claim")
        for command in ("succeed", "fail", "cancel", "requeue", "dead_letter"):
            with self.subTest(command=command), self.assertRaisesRegex(TransitionError, "LEASE_CONFLICT"):
                transition_job(running, command, lease_token=new, expected_lease_token=old)
        with self.assertRaisesRegex(TransitionError, "LEASE_CONFLICT"):
            transition_job(running, "succeed")
        self.assertEqual(transition_job(running, "succeed", lease_token=new, expected_lease_token=new), "succeeded")

    def test_job_and_delivery_reject_impossible_terminal_operations(self):
        for status in ("succeeded", "failed", "cancelled", "dead_letter", "running"):
            with self.subTest(job=status), self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
                transition_job(status, "claim")
        for status, command in (
            ("pending", "acknowledge"), ("sending", "send"), ("acknowledged", "send"),
            ("failed", "send"), ("unknown", "send"), ("unknown", "fail"),
        ):
            with self.subTest(delivery=status, command=command), self.assertRaisesRegex(TransitionError, "INVALID_TRANSITION"):
                transition_delivery(status, command)
