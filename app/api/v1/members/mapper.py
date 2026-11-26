"""Explicit ORM-to-DTO allowlist mappers for the Member persona."""

from __future__ import annotations

from app.api.v1.members.schemas import MemberProcedureView, MemberRequestView
from app.db.models import PriorAuthProcedure, PriorAuthRequest
from app.domain.enums import CodeSystem, ProcedureDecision, RequestStatus


def to_member_procedure_view(proc: PriorAuthProcedure) -> MemberProcedureView:
    """Project a procedure ORM row into MemberProcedureView (omits all clinical/denial text)."""
    return MemberProcedureView(
        id=proc.id,
        line_number=proc.line_number,
        code_system=CodeSystem(proc.code_system),
        procedure_code=proc.procedure_code,
        units=proc.units,
        decision=ProcedureDecision(proc.decision),
    )


def to_member_request_view(request: PriorAuthRequest) -> MemberRequestView:
    """Project a request ORM row into MemberRequestView (strict HIPAA/D-01 allowlist)."""
    return MemberRequestView(
        id=request.id,
        request_number=request.request_number,
        status=RequestStatus(request.status),
        diagnosis_code=request.diagnosis_code,
        planned_date_of_service=request.planned_date_of_service,
        created_at=request.created_at,
        decided_at=request.decided_at,
        procedures=[to_member_procedure_view(proc) for proc in request.procedures],
    )
