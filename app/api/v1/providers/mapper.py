"""Explicit DTO-to-command and ORM-to-DTO allowlist mappers for Provider Offices."""

from __future__ import annotations

from app.api.v1.providers.schemas import (
    ProviderProcedureView,
    ProviderRequestView,
    SubmitPriorAuthRequestIn,
)
from app.db.models import PriorAuthProcedure, PriorAuthRequest
from app.domain.enums import CodeSystem, ProcedureDecision, RequestStatus
from app.services.submission_service import SubmitProcedureCommand, SubmitRequestCommand


def to_submit_request_command(payload: SubmitPriorAuthRequestIn) -> SubmitRequestCommand:
    """Translate validated Provider Office HTTP payload into a service-layer submission command."""
    return SubmitRequestCommand(
        member_id=payload.member_id,
        diagnosis_code=payload.diagnosis_code,
        planned_date_of_service=payload.planned_date_of_service,
        procedures=tuple(
            SubmitProcedureCommand(
                code_system=proc.code_system,
                procedure_code=proc.procedure_code,
                units=proc.units,
                confirm_high_units=proc.confirm_high_units,
                high_units_justification=proc.high_units_justification,
            )
            for proc in payload.procedures
        ),
        practice_id=payload.practice_id,
        service_timezone=payload.service_timezone,
        clinical_note=payload.clinical_note,
        distinct_order_reason=payload.distinct_order_reason,
    )


def to_provider_procedure_view(proc: PriorAuthProcedure) -> ProviderProcedureView:
    """Project a procedure ORM row into ProviderProcedureView (excludes internal reviewer data)."""
    return ProviderProcedureView(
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
        decided_at=proc.decided_at,
    )


def to_provider_request_view(request: PriorAuthRequest) -> ProviderRequestView:
    """Project a request ORM row into ProviderRequestView (no internal notes or reviewer ID)."""
    return ProviderRequestView(
        id=request.id,
        request_number=request.request_number,
        member_id=request.member_id,
        practice_id=request.practice_id,
        diagnosis_code=request.diagnosis_code,
        planned_date_of_service=request.planned_date_of_service,
        submission_timezone=request.submission_timezone,
        clinical_note=request.clinical_note,
        distinct_order_reason=request.distinct_order_reason,
        status=RequestStatus(request.status),
        created_at=request.created_at,
        updated_at=request.updated_at,
        decided_at=request.decided_at,
        procedures=[to_provider_procedure_view(proc) for proc in request.procedures],
    )
