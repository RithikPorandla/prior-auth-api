"""Explicit ORM-to-DTO mappers for the strictly read-only Auditor persona."""

from __future__ import annotations

from app.api.v1.auditors.schemas import (
    AuditorAuditEventView,
    AuditorCoverageSnapshotView,
    AuditorProcedureView,
    AuditorRequestView,
)
from app.db.models import AuditEvent, PriorAuthProcedure, PriorAuthRequest
from app.domain.enums import CodeSystem, CoverageStatus, ProcedureDecision, RequestStatus


def to_auditor_procedure_view(proc: PriorAuthProcedure) -> AuditorProcedureView:
    """Project a procedure ORM row into AuditorProcedureView."""
    return AuditorProcedureView(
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


def to_auditor_request_view(request: PriorAuthRequest) -> AuditorRequestView:
    """Project a request ORM row into AuditorRequestView."""
    policy = request.coverage_policy
    return AuditorRequestView(
        id=request.id,
        request_number=request.request_number,
        member_id=request.member_id,
        practice_id=request.practice_id,
        submitted_by_user_id=request.submitted_by_user_id,
        coverage=AuditorCoverageSnapshotView(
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
        procedures=[to_auditor_procedure_view(proc) for proc in request.procedures],
    )


def to_auditor_audit_event_view(event: AuditEvent) -> AuditorAuditEventView:
    """Project an AuditEvent ORM row into AuditorAuditEventView."""
    return AuditorAuditEventView(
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
