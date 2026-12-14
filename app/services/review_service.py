"""Clinical review service: COI-filtered queue, SKIP LOCKED claim, claim-by-id, atomic decision."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from app.api.errors import (
    AuthorizationError,
    ConflictError,
    ConflictOfInterestError,
    NotFoundError,
    ProblemErrorItem,
    ValidationProblemError,
)
from app.auth.context import ActorContext
from app.db.models import PriorAuthRequest
from app.domain.clock import Clock, SystemClock
from app.domain.enums import AuditAction, CoverageStatus, ProcedureDecision, RequestStatus
from app.domain.state_machine import assert_transition, compute_request_rollup, is_terminal
from app.domain.validation import (
    CoveragePolicySnapshot,
    ProcedureDecisionInput,
    recheck_approval_preconditions,
    validate_decision,
)
from app.logging import get_logger
from app.policies.authorization import (
    assert_reviewer_can_claim_request,
    assert_reviewer_can_decide_request,
    require_permission,
)
from app.policies.permissions import Permission
from app.repositories.directory_repo import DirectoryRepository
from app.repositories.request_repo import RequestRepository, ReviewerQueueRow
from app.services.audit_service import AuditService
from app.services.notification_service import NotificationService

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class QueuePage:
    """Paginated non-clinical reviewer queue summary."""

    items: tuple[ReviewerQueueRow, ...]
    total: int
    limit: int
    offset: int


class ReviewService:
    """Orchestrates reviewer queue listing, atomic claiming, and atomic whole-request decisions."""

    def __init__(
        self,
        session: Session,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session = session
        self._clock: Clock = clock or SystemClock()
        self._directory_repo = DirectoryRepository(session)
        self._request_repo = RequestRepository(session)
        self._audit_service = AuditService(session, clock=self._clock)
        self._notification_service = NotificationService(session, clock=self._clock)

    def list_queue(
        self,
        actor: ActorContext,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> QueuePage:
        """Return COI-filtered, non-clinical unassigned queue ordered by DOS ASC, FIFO."""
        require_permission(actor, Permission.VIEW_REVIEW_QUEUE)
        rows, total = self._request_repo.list_reviewer_queue(
            reviewer_user_id=actor.user_id,
            limit=limit,
            offset=offset,
        )
        return QueuePage(items=tuple(rows), total=total, limit=limit, offset=offset)

    def claim_next(self, actor: ActorContext) -> PriorAuthRequest | None:
        """Atomically claim the next COI-eligible queue item via FOR UPDATE SKIP LOCKED."""
        require_permission(actor, Permission.CLAIM_REVIEW_REQUEST)
        now = self._clock.now_utc()

        req = self._request_repo.claim_next_from_queue(
            reviewer_user_id=actor.user_id,
            claimed_at=now,
        )
        if req is None:
            return None

        self._audit_service.record_lifecycle_event(
            actor=actor,
            action=AuditAction.REQUEST_CLAIMED,
            request_id=req.id,
            previous_state={
                "status": RequestStatus.SUBMITTED.value,
                "assigned_reviewer_id": None,
            },
            new_state={
                "status": RequestStatus.IN_REVIEW.value,
                "assigned_reviewer_id": str(actor.user_id),
                "version": req.version,
            },
            event_metadata={"claim_mode": "queue_next"},
            occurred_at=now,
        )
        logger.info(
            "review.claimed_next",
            correlation_id=actor.correlation_id,
            request_id=str(req.id),
            practice_id=str(req.practice_id),
            actor_user_id=str(actor.user_id),
            actor_role=actor.role.value,
            outcome="claimed",
        )
        return req

    def claim_by_id(self, actor: ActorContext, request_id: UUID) -> PriorAuthRequest:
        """Atomically claim a specific unassigned request under FOR UPDATE with COI enforcement."""
        require_permission(actor, Permission.CLAIM_REVIEW_REQUEST)
        now = self._clock.now_utc()

        req = self._request_repo.lock_request_for_update(request_id)
        if req is None:
            raise NotFoundError(
                "Prior authorization request was not found.",
                code="REQUEST_NOT_FOUND",
            )

        current_status = RequestStatus(req.status)
        if is_terminal(current_status):
            raise ConflictError(
                f"Prior authorization request in terminal status '{current_status.value}' "
                "is already decided and final.",
                code="REQUEST_ALREADY_DECIDED",
            )

        has_coi = self._directory_repo.has_clinician_patient_relationship(
            clinician_user_id=actor.user_id,
            member_id=req.member_id,
        )
        try:
            assert_reviewer_can_claim_request(
                actor=actor,
                submitted_by_user_id=req.submitted_by_user_id,
                has_treating_relationship=has_coi,
            )
        except ConflictOfInterestError:
            reason_code = "coi_violation" if has_coi else "self_review_prohibited"
            self._audit_service.record_authz_denied(
                actor=actor,
                entity_type="prior_auth_request",
                entity_id=req.id,
                request_id=req.id,
                reason_code=reason_code,
                extra_metadata={"operation": "claim_by_id"},
                occurred_at=now,
            )
            logger.warning(
                "review.claim_denied_coi",
                correlation_id=actor.correlation_id,
                request_id=str(req.id),
                actor_user_id=str(actor.user_id),
                actor_role=actor.role.value,
                status_code=403,
                outcome="denied",
                error_codes=["CONFLICT_OF_INTEREST"],
            )
            raise

        if current_status is not RequestStatus.SUBMITTED or req.assigned_reviewer_id is not None:
            raise ConflictError(
                "Prior authorization request has already been claimed by a reviewer.",
                code="REQUEST_ALREADY_CLAIMED",
            )

        assert_transition(current_status, RequestStatus.IN_REVIEW)
        req.status = RequestStatus.IN_REVIEW.value
        req.assigned_reviewer_id = actor.user_id
        req.assigned_at = now
        req.version += 1
        req.updated_at = now
        self._session.flush()

        self._audit_service.record_lifecycle_event(
            actor=actor,
            action=AuditAction.REQUEST_CLAIMED,
            request_id=req.id,
            previous_state={
                "status": RequestStatus.SUBMITTED.value,
                "assigned_reviewer_id": None,
            },
            new_state={
                "status": RequestStatus.IN_REVIEW.value,
                "assigned_reviewer_id": str(actor.user_id),
                "version": req.version,
            },
            event_metadata={"claim_mode": "by_id"},
            occurred_at=now,
        )
        logger.info(
            "review.claimed_by_id",
            correlation_id=actor.correlation_id,
            request_id=str(req.id),
            practice_id=str(req.practice_id),
            actor_user_id=str(actor.user_id),
            actor_role=actor.role.value,
            outcome="claimed",
        )
        return req

    def submit_decision(
        self,
        actor: ActorContext,
        request_id: UUID,
        decisions: Sequence[ProcedureDecisionInput],
        decision_summary: str | None = None,
    ) -> PriorAuthRequest:
        """Atomically decide all procedures, roll up status, audit, and enqueue outbox webhook."""
        require_permission(actor, Permission.DECIDE_REQUEST)
        now = self._clock.now_utc()

        req = self._request_repo.lock_request_for_update(request_id)
        if req is None:
            raise NotFoundError(
                "Prior authorization request was not found.",
                code="REQUEST_NOT_FOUND",
            )

        current_status = RequestStatus(req.status)
        if is_terminal(current_status):
            raise ConflictError(
                f"Prior authorization request in status '{current_status.value}' "
                "is already decided and final.",
                code="REQUEST_ALREADY_DECIDED",
            )

        has_coi = self._directory_repo.has_clinician_patient_relationship(
            clinician_user_id=actor.user_id,
            member_id=req.member_id,
        )
        try:
            assert_reviewer_can_decide_request(
                actor=actor,
                request_status=current_status,
                assigned_reviewer_id=req.assigned_reviewer_id,
                submitted_by_user_id=req.submitted_by_user_id,
                has_treating_relationship=has_coi,
            )
        except ConflictOfInterestError:
            reason_code = "coi_violation" if has_coi else "self_review_prohibited"
            self._audit_service.record_authz_denied(
                actor=actor,
                entity_type="prior_auth_request",
                entity_id=req.id,
                request_id=req.id,
                reason_code=reason_code,
                extra_metadata={"operation": "submit_decision"},
                occurred_at=now,
            )
            logger.warning(
                "review.decision_denied_coi",
                correlation_id=actor.correlation_id,
                request_id=str(req.id),
                actor_user_id=str(actor.user_id),
                actor_role=actor.role.value,
                status_code=403,
                outcome="denied",
                error_codes=["CONFLICT_OF_INTEREST"],
            )
            raise
        except AuthorizationError as exc:
            self._audit_service.record_authz_denied(
                actor=actor,
                entity_type="prior_auth_request",
                entity_id=req.id,
                request_id=req.id,
                reason_code="reviewer_not_assigned",
                extra_metadata={"operation": "submit_decision"},
                occurred_at=now,
            )
            logger.warning(
                "review.decision_denied_authz",
                correlation_id=actor.correlation_id,
                request_id=str(req.id),
                actor_user_id=str(actor.user_id),
                actor_role=actor.role.value,
                status_code=403,
                outcome="denied",
                error_codes=[exc.code],
            )
            raise

        expected_procedure_ids = {proc.id for proc in req.procedures}
        issues = validate_decision(expected_procedure_ids, decisions)
        if issues:
            raise ValidationProblemError.from_issues(
                issues,
                title="Prior authorization decision validation failed",
                code="DECISION_VALIDATION_FAILED",
            )

        if any(item.decision is ProcedureDecision.APPROVED for item in decisions):
            self._assert_still_approvable(req)

        rollup_status = compute_request_rollup([item.decision for item in decisions])
        assert_transition(current_status, rollup_status)

        decisions_by_id = {item.procedure_id: item for item in decisions}
        for proc in req.procedures:
            proc_input = decisions_by_id[proc.id]
            proc.decision = proc_input.decision.value
            if proc_input.decision is ProcedureDecision.DENIED:
                proc.denial_reason = (
                    proc_input.denial_reason.strip()
                    if proc_input.denial_reason is not None
                    else None
                )
                proc.denial_reason_code = (
                    proc_input.denial_reason_code.strip() or None
                    if proc_input.denial_reason_code is not None
                    else None
                )
            else:
                proc.denial_reason = None
                proc.denial_reason_code = None
            proc.internal_reviewer_notes = proc_input.internal_reviewer_notes
            proc.decided_by_user_id = actor.user_id
            proc.decided_at = now

        req.status = rollup_status.value
        req.decided_by_user_id = actor.user_id
        req.decided_at = now
        req.decision_summary = decision_summary
        req.version += 1
        req.updated_at = now
        self._session.flush()

        # Zero-PHI per-procedure outcome snapshot (satisfies trg_require_decision_audit).
        procedure_outcomes = [
            {
                "procedure_id": str(proc.id),
                "line_number": proc.line_number,
                "decision": proc.decision,
                "has_denial_reason": proc.denial_reason is not None,
            }
            for proc in req.procedures
        ]
        approved_count = sum(
            1 for proc in req.procedures if proc.decision == ProcedureDecision.APPROVED.value
        )
        denied_count = sum(
            1 for proc in req.procedures if proc.decision == ProcedureDecision.DENIED.value
        )
        self._audit_service.record_lifecycle_event(
            actor=actor,
            action=AuditAction.REQUEST_DECIDED,
            request_id=req.id,
            previous_state={
                "status": current_status.value,
                "assigned_reviewer_id": str(actor.user_id),
            },
            new_state={
                "status": rollup_status.value,
                "decided_by_user_id": str(actor.user_id),
                "version": req.version,
                "procedure_outcomes": procedure_outcomes,
            },
            event_metadata={
                "approved_count": approved_count,
                "denied_count": denied_count,
            },
            occurred_at=now,
        )

        # Enqueue HIPAA-safe thin partner webhook inside the same ACID TX if configured.
        practice = self._directory_repo.get_practice_by_id(req.practice_id)
        if practice is not None and practice.webhook_url:
            self._notification_service.enqueue_decision_notification(
                request=req,
                occurred_at=now,
            )

        logger.info(
            "review.decided",
            correlation_id=actor.correlation_id,
            request_id=str(req.id),
            practice_id=str(req.practice_id),
            actor_user_id=str(actor.user_id),
            actor_role=actor.role.value,
            outcome=rollup_status.value,
        )
        return req

    def _assert_still_approvable(self, req: PriorAuthRequest) -> None:
        """Refuse an approval if coverage or the date of service changed while it waited (409).

        Checked under the row lock, against the member's coverage as it is now and "today" in
        the request's submission time zone. Denials skip this check.
        """
        policies = [
            CoveragePolicySnapshot(
                id=policy.id,
                status=CoverageStatus(policy.status),
                effective_from=policy.effective_from,
                effective_to=policy.effective_to,
            )
            for policy in self._directory_repo.list_coverage_policies_for_member(req.member_id)
        ]
        issues = recheck_approval_preconditions(
            planned_date_of_service=req.planned_date_of_service,
            submission_timezone=req.submission_timezone,
            coverage_policies=policies,
            clock=self._clock,
        )
        if issues:
            raise ConflictError(
                "This request can no longer be approved: facts checked at submission have "
                "changed. It can still be denied.",
                code="APPROVAL_PRECONDITIONS_CHANGED",
                errors=[ProblemErrorItem.from_validation_issue(issue) for issue in issues],
            )
