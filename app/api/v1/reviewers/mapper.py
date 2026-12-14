"""Explicit ORM-to-DTO and DTO-to-domain mappers for the Reviewer persona."""

from __future__ import annotations

from app.api.v1.reviewers.schemas import (
    ReviewerCoverageSnapshotView,
    ReviewerProcedureView,
    ReviewerQueueItemView,
    ReviewerRequestView,
    SubmitDecisionIn,
)
from app.db.models import PriorAuthProcedure, PriorAuthRequest
from app.domain.enums import CodeSystem, CoverageStatus, ProcedureDecision, RequestStatus
from app.domain.validation import ProcedureDecisionInput
from app.repositories.request_repo import ReviewerQueueRow


def to_reviewer_queue_item_view(row: ReviewerQueueRow) -> ReviewerQueueItemView:
    """Project a queue summary row into ReviewerQueueItemView (strictly non-clinical)."""
    return ReviewerQueueItemView(
        request_id=row.request_id,
        request_number=row.request_number,
        planned_date_of_service=row.planned_date_of_service,
        created_at=row.created_at,
        procedure_count=row.procedure_count,
        high_units_flagged=row.high_units_flagged,
    )


def to_reviewer_procedure_view(proc: PriorAuthProcedure) -> ReviewerProcedureView:
    """Project a procedure ORM row into ReviewerProcedureView (full clinical & internal notes)."""
    return ReviewerProcedureView(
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


def to_reviewer_request_view(request: PriorAuthRequest) -> ReviewerRequestView:
    """Project a request ORM row into ReviewerRequestView (full clinical + coverage snapshot)."""
    policy = request.coverage_policy
    return ReviewerRequestView(
        id=request.id,
        request_number=request.request_number,
        member_id=request.member_id,
        practice_id=request.practice_id,
        coverage=ReviewerCoverageSnapshotView(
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
        procedures=[to_reviewer_procedure_view(proc) for proc in request.procedures],
    )


def to_procedure_decision_inputs(payload: SubmitDecisionIn) -> list[ProcedureDecisionInput]:
    """Translate a validated decision HTTP body into pure domain ProcedureDecisionInput items."""
    return [
        ProcedureDecisionInput(
            procedure_id=item.procedure_id,
            decision=item.decision,
            denial_reason=item.denial_reason,
            denial_reason_code=item.denial_reason_code,
            internal_reviewer_notes=item.internal_reviewer_notes,
        )
        for item in payload.procedures
    ]
