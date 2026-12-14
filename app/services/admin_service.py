"""Operations admin service: reassignment, compliance audit queries, support, workload, replay."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.api.errors import (
    ConflictError,
    ConflictOfInterestError,
    NotFoundError,
    PreconditionFailedError,
    ProblemErrorItem,
    ValidationProblemError,
)
from app.auth.context import ActorContext
from app.db.models import AuditEvent, NotificationOutbox, PriorAuthRequest, SubmissionAttempt
from app.domain.clock import Clock, SystemClock
from app.domain.enums import AuditAction, RequestStatus, Role, SubmissionOutcome
from app.domain.state_machine import assert_transition, is_terminal
from app.domain.validation import ValidationIssue
from app.logging import get_logger
from app.policies.authorization import assert_no_coi_or_self_review, require_permission
from app.policies.permissions import Permission
from app.repositories.audit_repo import AuditRepository
from app.repositories.directory_repo import DirectoryRepository
from app.repositories.outbox_repo import OutboxRepository
from app.repositories.request_repo import RequestRepository, ReviewerWorkloadRow
from app.repositories.support_repo import SupportRepository
from app.services.audit_service import AuditService

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class AuditEventPage:
    """Paginated global compliance audit event search response."""

    items: tuple[AuditEvent, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class SubmissionAttemptPage:
    """Paginated zero-PHI support-desk submission attempts search response."""

    items: tuple[SubmissionAttempt, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class ReviewerWorkloadReport:
    """Real-time reviewer open workload aggregation plus unassigned queue depth."""

    reviewers: tuple[ReviewerWorkloadRow, ...]
    unassigned_queue_count: int


class AdminService:
    """Operations administration, compliance inspection, support diagnostics, and replay."""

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
        self._audit_repo = AuditRepository(session)
        self._support_repo = SupportRepository(session)
        self._outbox_repo = OutboxRepository(session)
        self._audit_service = AuditService(session, clock=self._clock)

    def reassign_request(
        self,
        actor: ActorContext,
        request_id: UUID,
        target_reviewer_id: UUID | None,
        reason: str,
        expected_version: int,
    ) -> PriorAuthRequest:
        """Reassign, direct-assign, or unassign a non-terminal request with COI check & audit.

        `expected_version` is the version the admin last saw (sent as `If-Match`). It is
        compared under the row lock, so a reviewer claiming the request, another admin's
        reassignment, or a decision landing a moment earlier is reported as 412 instead of
        being silently overwritten.
        """
        require_permission(actor, Permission.REASSIGN_REQUEST)

        cleaned_reason = reason.strip()
        if not cleaned_reason:
            raise ValidationProblemError.from_issues(
                [
                    ValidationIssue(
                        code="REASON_REQUIRED",
                        pointer="/reason",
                        detail=(
                            "A non-empty operational reason is required for reviewer "
                            "assignment changes."
                        ),
                        remediation="Provide a concise reason explaining why the change is needed.",
                    )
                ],
                title="Reassignment validation failed",
                code="VALIDATION_FAILED",
            )

        now = self._clock.now_utc()
        req = self._request_repo.lock_request_for_update(request_id)
        if req is None:
            raise NotFoundError(
                "Prior authorization request was not found.",
                code="REQUEST_NOT_FOUND",
            )

        if req.version != expected_version:
            raise PreconditionFailedError(
                f"Request changed since you read it (you sent version {expected_version}; "
                f'current version is {req.version}, ETag "{req.version}"). Reload the request '
                "to see its current status and assignee, then retry if still needed.",
                errors=[
                    ProblemErrorItem(
                        code="VERSION_MISMATCH",
                        pointer="",
                        detail=(
                            "Another change (a reviewer claim, another reassignment or a "
                            "decision) landed after your read."
                        ),
                        remediation="Re-read the request and decide again with its new ETag.",
                    )
                ],
            )

        current_status = RequestStatus(req.status)
        if is_terminal(current_status):
            raise ConflictError(
                f"Prior authorization request in terminal status '{current_status.value}' "
                "is final and immutable.",
                code="REQUEST_ALREADY_DECIDED",
            )

        prev_reviewer_id = req.assigned_reviewer_id

        # Mode 1: Unassign (in_review -> submitted)
        if target_reviewer_id is None:
            if current_status is RequestStatus.SUBMITTED:
                raise ConflictError(
                    "Prior authorization request is already unassigned in the queue.",
                    code="REQUEST_ALREADY_UNASSIGNED",
                )

            assert_transition(current_status, RequestStatus.SUBMITTED)
            req.status = RequestStatus.SUBMITTED.value
            req.assigned_reviewer_id = None
            req.assigned_at = None
            req.version += 1
            req.updated_at = now
            self._session.flush()

            self._audit_service.record_lifecycle_event(
                actor=actor,
                action=AuditAction.REQUEST_UNASSIGNED,
                request_id=req.id,
                previous_state={
                    "status": current_status.value,
                    "assigned_reviewer_id": str(prev_reviewer_id) if prev_reviewer_id else None,
                },
                new_state={
                    "status": RequestStatus.SUBMITTED.value,
                    "assigned_reviewer_id": None,
                    "version": req.version,
                },
                event_metadata={
                    "reason": cleaned_reason,
                    "previous_reviewer_id": str(prev_reviewer_id) if prev_reviewer_id else None,
                },
                occurred_at=now,
            )
            logger.info(
                "admin.request_unassigned",
                correlation_id=actor.correlation_id,
                request_id=str(req.id),
                actor_user_id=str(actor.user_id),
                actor_role=actor.role.value,
                outcome="unassigned",
            )
            return req

        # Mode 2 & 3: Direct-assign (submitted -> in_review) or Reassign (in_review -> in_review)
        target_user = self._directory_repo.get_user_by_id(target_reviewer_id)
        if (
            target_user is None
            or not target_user.is_active
            or target_user.role != Role.REVIEWER.value
        ):
            raise ValidationProblemError.from_issues(
                [
                    ValidationIssue(
                        code="INVALID_TARGET_REVIEWER",
                        pointer="/target_reviewer_id",
                        detail="Target reviewer must be an active user with the 'reviewer' role.",
                        remediation="Select an active reviewer user ID and retry.",
                    )
                ],
                title="Reassignment validation failed",
                code="INVALID_TARGET_REVIEWER",
            )

        has_coi = self._directory_repo.has_clinician_patient_relationship(
            clinician_user_id=target_user.id,
            member_id=req.member_id,
        )
        try:
            assert_no_coi_or_self_review(
                reviewer_user_id=target_user.id,
                submitted_by_user_id=req.submitted_by_user_id,
                has_treating_relationship=has_coi,
                for_admin_reassignment=True,
            )
        except ConflictOfInterestError:
            reason_code = "reviewer_coi_violation" if has_coi else "reviewer_self_submission"
            self._audit_service.record_authz_denied(
                actor=actor,
                entity_type="prior_auth_request",
                entity_id=req.id,
                request_id=req.id,
                reason_code=reason_code,
                extra_metadata={
                    "operation": "reassign",
                    "target_reviewer_id": str(target_user.id),
                },
                occurred_at=now,
            )
            logger.warning(
                "admin.reassign_denied_coi",
                correlation_id=actor.correlation_id,
                request_id=str(req.id),
                actor_user_id=str(actor.user_id),
                actor_role=actor.role.value,
                status_code=409,
                outcome="denied",
                error_codes=["REVIEWER_CONFLICT_OF_INTEREST"],
            )
            raise

        assert_transition(current_status, RequestStatus.IN_REVIEW)
        mode = "direct_assign" if current_status is RequestStatus.SUBMITTED else "reassign"
        req.status = RequestStatus.IN_REVIEW.value
        req.assigned_reviewer_id = target_user.id
        req.assigned_at = now
        req.version += 1
        req.updated_at = now
        self._session.flush()

        self._audit_service.record_lifecycle_event(
            actor=actor,
            action=AuditAction.REQUEST_REASSIGNED,
            request_id=req.id,
            previous_state={
                "status": current_status.value,
                "assigned_reviewer_id": str(prev_reviewer_id) if prev_reviewer_id else None,
            },
            new_state={
                "status": RequestStatus.IN_REVIEW.value,
                "assigned_reviewer_id": str(target_user.id),
                "version": req.version,
            },
            event_metadata={
                "reason": cleaned_reason,
                "mode": mode,
                "previous_reviewer_id": str(prev_reviewer_id) if prev_reviewer_id else None,
                "new_reviewer_id": str(target_user.id),
            },
            occurred_at=now,
        )
        logger.info(
            "admin.request_reassigned",
            correlation_id=actor.correlation_id,
            request_id=str(req.id),
            actor_user_id=str(actor.user_id),
            actor_role=actor.role.value,
            outcome=mode,
        )
        return req

    def get_request_audit_trail(
        self,
        actor: ActorContext,
        request_id: UUID,
    ) -> list[AuditEvent]:
        """Return the chronological compliance audit timeline for one request (audited read)."""
        require_permission(actor, Permission.VIEW_AUDIT_TRAIL)
        req = self._request_repo.get_by_id(request_id)
        if req is None:
            raise NotFoundError(
                "Prior authorization request was not found.",
                code="REQUEST_NOT_FOUND",
            )

        events = self._audit_repo.list_for_request(request_id)
        self._audit_service.record_audit_trail_viewed(
            actor=actor,
            returned_count=len(events),
            request_id=req.id,
        )
        return events

    def search_audit_events(
        self,
        actor: ActorContext,
        *,
        request_id: UUID | None = None,
        actor_user_id: UUID | None = None,
        action: AuditAction | str | None = None,
        correlation_id: str | None = None,
        returned_request_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> AuditEventPage:
        """Search global compliance audit events with GIN metadata lookup (audited read)."""
        require_permission(actor, Permission.VIEW_AUDIT_TRAIL)
        items, total = self._audit_repo.search_events(
            request_id=request_id,
            actor_user_id=actor_user_id,
            action=action,
            correlation_id=correlation_id,
            returned_request_id=returned_request_id,
            limit=limit,
            offset=offset,
        )

        filter_metadata: dict[str, Any] = {"total": total}
        if request_id is not None:
            filter_metadata["filter_request_id"] = str(request_id)
        if actor_user_id is not None:
            filter_metadata["filter_actor_user_id"] = str(actor_user_id)
        if action is not None:
            filter_metadata["filter_action"] = (
                action.value if isinstance(action, AuditAction) else action
            )
        if correlation_id is not None:
            filter_metadata["filter_correlation_id"] = correlation_id
        if returned_request_id is not None:
            filter_metadata["filter_returned_request_id"] = str(returned_request_id)

        self._audit_service.record_audit_trail_viewed(
            actor=actor,
            returned_count=len(items),
            request_id=None,
            filter_metadata=filter_metadata,
        )
        return AuditEventPage(items=tuple(items), total=total, limit=limit, offset=offset)

    def search_submission_attempts(
        self,
        actor: ActorContext,
        *,
        correlation_id: str | None = None,
        practice_id: UUID | None = None,
        outcome: SubmissionOutcome | str | None = None,
        from_dt: datetime | None = None,
        to_dt: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SubmissionAttemptPage:
        """Search zero-PHI submission attempt telemetry for support desk triage (audited read)."""
        require_permission(actor, Permission.VIEW_SUBMISSION_ATTEMPTS)
        items, total = self._support_repo.search_submission_attempts(
            correlation_id=correlation_id,
            practice_id=practice_id,
            outcome=outcome,
            from_dt=from_dt,
            to_dt=to_dt,
            limit=limit,
            offset=offset,
        )

        filter_metadata: dict[str, Any] = {"total": total}
        if correlation_id is not None:
            filter_metadata["filter_correlation_id"] = correlation_id
        if practice_id is not None:
            filter_metadata["filter_practice_id"] = str(practice_id)
        if outcome is not None:
            filter_metadata["filter_outcome"] = (
                outcome.value if isinstance(outcome, SubmissionOutcome) else outcome
            )

        self._audit_service.record_submission_attempts_viewed(
            actor=actor,
            returned_count=len(items),
            filter_metadata=filter_metadata,
        )
        return SubmissionAttemptPage(items=tuple(items), total=total, limit=limit, offset=offset)

    def get_reviewer_workload(self, actor: ActorContext) -> ReviewerWorkloadReport:
        """Return per-reviewer open in_review request counts (incl. 0-load) and queue depth."""
        require_permission(actor, Permission.VIEW_REVIEWER_WORKLOAD)
        reviewers = self._request_repo.get_reviewer_workloads()
        unassigned_queue_count = self._request_repo.count_unassigned_queue()
        return ReviewerWorkloadReport(
            reviewers=tuple(reviewers),
            unassigned_queue_count=unassigned_queue_count,
        )

    def replay_notification(
        self,
        actor: ActorContext,
        outbox_id: UUID,
    ) -> NotificationOutbox:
        """Reset a dead-lettered partner webhook notification back to pending."""
        require_permission(actor, Permission.REPLAY_NOTIFICATIONS)
        now = self._clock.now_utc()
        outbox = self._outbox_repo.replay_dead_letter(outbox_id, now=now)
        logger.info(
            "admin.outbox_replayed",
            correlation_id=actor.correlation_id,
            outbox_id=str(outbox.id),
            request_id=str(outbox.request_id),
            practice_id=str(outbox.practice_id),
            actor_user_id=str(actor.user_id),
            actor_role=actor.role.value,
            outcome=outbox.status,
        )
        return outbox
