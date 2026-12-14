"""Explicit ORM-to-DTO mappers for the Ops Admin persona."""

from __future__ import annotations

from app.api.v1.admins.schemas import (
    AdminAuditEventView,
    AdminCoverageSnapshotView,
    AdminOutboxView,
    AdminProcedureView,
    AdminRequestView,
    AdminReviewerWorkloadItemView,
    AdminReviewerWorkloadResponse,
    AdminSubmissionAttemptErrorItem,
    AdminSubmissionAttemptView,
)
from app.db.models import (
    AuditEvent,
    NotificationOutbox,
    PriorAuthProcedure,
    PriorAuthRequest,
    SubmissionAttempt,
)
from app.domain.enums import (
    ClinicalCredential,
    CodeSystem,
    CoverageStatus,
    OutboxStatus,
    ProcedureDecision,
    RequestStatus,
    SubmissionOutcome,
)
from app.repositories.request_repo import ReviewerWorkloadRow
from app.services.admin_service import ReviewerWorkloadReport


def to_admin_procedure_view(proc: PriorAuthProcedure) -> AdminProcedureView:
    """Project a procedure ORM row into AdminProcedureView."""
    return AdminProcedureView(
        id=proc.id,
        line_number=proc.line_number,
        code_system=CodeSystem(proc.code_system),
        procedure_code=proc.procedure_code,
        units=proc.units,
        high_units_flagged=proc.high_units_flagged,
        high_units_justification=proc.high_units_justification,
        decision=ProcedureDecision(proc.decision),
        denial_reason_code=proc.denial_reason_code,
        denial_reason=proc.denial_reason,
        internal_reviewer_notes=proc.internal_reviewer_notes,
        decided_by_user_id=proc.decided_by_user_id,
        decided_at=proc.decided_at,
    )


def to_admin_request_view(request: PriorAuthRequest) -> AdminRequestView:
    """Project a request ORM row into AdminRequestView."""
    policy = request.coverage_policy
    return AdminRequestView(
        id=request.id,
        request_number=request.request_number,
        member_id=request.member_id,
        practice_id=request.practice_id,
        submitted_by_user_id=request.submitted_by_user_id,
        coverage=AdminCoverageSnapshotView(
            coverage_policy_id=policy.id,
            plan_code=policy.plan_code,
            status=CoverageStatus(policy.status),
            effective_from=policy.effective_from,
            effective_to=policy.effective_to,
        ),
        diagnosis_code=request.diagnosis_code,
        planned_date_of_service=request.planned_date_of_service,
        submission_timezone=request.submission_timezone,
        clinical_note=request.clinical_note,
        distinct_order_reason=request.distinct_order_reason,
        status=RequestStatus(request.status),
        assigned_reviewer_id=request.assigned_reviewer_id,
        assigned_at=request.assigned_at,
        decided_by_user_id=request.decided_by_user_id,
        decided_at=request.decided_at,
        decision_summary=request.decision_summary,
        version=request.version,
        created_at=request.created_at,
        updated_at=request.updated_at,
        procedures=[to_admin_procedure_view(proc) for proc in request.procedures],
    )


def to_admin_audit_event_view(event: AuditEvent) -> AdminAuditEventView:
    """Project an AuditEvent ORM row into AdminAuditEventView."""
    return AdminAuditEventView(
        id=event.id,
        event_uuid=event.event_uuid,
        occurred_at=event.occurred_at,
        correlation_id=event.correlation_id,
        actor_user_id=event.actor_user_id,
        actor_role=event.actor_role,
        action=event.action,
        entity_type=event.entity_type,
        entity_id=event.entity_id,
        request_id=event.request_id,
        previous_state=event.previous_state,
        new_state=event.new_state,
        metadata=dict(event.event_metadata),
    )


def to_admin_submission_attempt_view(attempt: SubmissionAttempt) -> AdminSubmissionAttemptView:
    """Project a SubmissionAttempt ORM row into AdminSubmissionAttemptView."""
    errors = [
        AdminSubmissionAttemptErrorItem(
            code=str(item.get("code", "")),
            pointer=str(item.get("pointer", "")),
        )
        for item in attempt.error_summary
        if isinstance(item, dict)
    ]
    return AdminSubmissionAttemptView(
        id=attempt.id,
        correlation_id=attempt.correlation_id,
        practice_id=attempt.practice_id,
        actor_user_id=attempt.actor_user_id,
        idempotency_key=attempt.idempotency_key,
        member_id_attempted=attempt.member_id_attempted,
        planned_date_of_service=attempt.planned_date_of_service,
        outcome=SubmissionOutcome(attempt.outcome),
        http_status=attempt.http_status,
        created_request_id=attempt.created_request_id,
        error_summary=errors,
        created_at=attempt.created_at,
    )


def to_admin_workload_item_view(row: ReviewerWorkloadRow) -> AdminReviewerWorkloadItemView:
    """Project a ReviewerWorkloadRow dataclass into AdminReviewerWorkloadItemView."""
    return AdminReviewerWorkloadItemView(
        reviewer_id=row.reviewer_id,
        display_name=row.display_name,
        clinical_credential=(
            ClinicalCredential(row.clinical_credential)
            if row.clinical_credential is not None
            else None
        ),
        open_request_count=row.open_request_count,
        oldest_assigned_at=row.oldest_assigned_at,
    )


def to_admin_workload_response(report: ReviewerWorkloadReport) -> AdminReviewerWorkloadResponse:
    """Project a ReviewerWorkloadReport into AdminReviewerWorkloadResponse."""
    return AdminReviewerWorkloadResponse(
        reviewers=[to_admin_workload_item_view(row) for row in report.reviewers],
        unassigned_queue_count=report.unassigned_queue_count,
    )


def to_admin_outbox_view(outbox: NotificationOutbox) -> AdminOutboxView:
    """Project a NotificationOutbox ORM row into AdminOutboxView."""
    return AdminOutboxView(
        id=outbox.id,
        request_id=outbox.request_id,
        practice_id=outbox.practice_id,
        event_type=outbox.event_type,
        payload=dict(outbox.payload),
        status=OutboxStatus(outbox.status),
        attempt_count=outbox.attempt_count,
        max_attempts=outbox.max_attempts,
        next_attempt_at=outbox.next_attempt_at,
        last_http_status=outbox.last_http_status,
        last_error=outbox.last_error,
        delivered_at=outbox.delivered_at,
        created_at=outbox.created_at,
    )
