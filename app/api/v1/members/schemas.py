"""Strict allowlist response DTOs for the Member persona (D-01, D-10, D-14).

Member projections intentionally omit clinical notes, high-units flags/justifications,
denial reasons/codes, internal reviewer notes, decision summaries, and reviewer identities.
"""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.api.v1.common import PageMeta
from app.domain.enums import CodeSystem, ProcedureDecision, RequestStatus


class MemberProcedureView(BaseModel):
    """Member-safe projection of a single requested procedure and its decision status only."""

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "examples": [
                {
                    "id": "11111111-2222-4333-8444-555555555551",
                    "line_number": 1,
                    "code_system": "CPT",
                    "procedure_code": "27447",
                    "units": 1,
                    "decision": "approved",
                }
            ]
        },
    )

    id: UUID = Field(..., description="Unique procedure line identifier.")
    line_number: int = Field(..., ge=1, description="1-based display line order on the request.")
    code_system: CodeSystem = Field(..., description="Procedure coding system (`CPT` or `HCPCS`).")
    procedure_code: str = Field(..., description="Normalized uppercase CPT or HCPCS code.")
    units: int = Field(..., ge=1, description="Requested service unit count.")
    decision: ProcedureDecision = Field(
        ...,
        description="Per-procedure review outcome (`pending`, `approved`, or `denied`).",
    )


class MemberRequestView(BaseModel):
    """Member-safe projection of a prior authorization request (no clinical notes or reasoning)."""

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "examples": [
                {
                    "id": "a1b2c3d4-e5f6-4890-abcd-ef1234567890",
                    "request_number": "PA-2026-000001",
                    "status": "partially_approved",
                    "diagnosis_code": "M17.11",
                    "planned_date_of_service": "2026-12-10",
                    "created_at": "2026-11-25T14:00:00Z",
                    "decided_at": "2026-11-25T15:30:00Z",
                    "procedures": [
                        {
                            "id": "11111111-2222-4333-8444-555555555551",
                            "line_number": 1,
                            "code_system": "CPT",
                            "procedure_code": "27447",
                            "units": 1,
                            "decision": "approved",
                        },
                        {
                            "id": "11111111-2222-4333-8444-555555555552",
                            "line_number": 2,
                            "code_system": "HCPCS",
                            "procedure_code": "J1745",
                            "units": 35,
                            "decision": "denied",
                        },
                    ],
                }
            ]
        },
    )

    id: UUID = Field(..., description="Unique prior authorization request identifier.")
    request_number: str = Field(..., description="Human-readable reference (e.g., PA-2026-000001).")
    status: RequestStatus = Field(..., description="Current request lifecycle status.")
    diagnosis_code: str = Field(..., description="Normalized ICD-10-CM primary diagnosis code.")
    planned_date_of_service: date = Field(..., description="Scheduled calendar date of service.")
    created_at: datetime = Field(..., description="UTC timestamp when the request was submitted.")
    decided_at: datetime | None = Field(
        default=None,
        description="UTC timestamp when the final decision was recorded, or null if open.",
    )
    procedures: list[MemberProcedureView] = Field(
        ...,
        description="Requested procedures and their individual approval outcomes.",
    )


class MemberRequestListResponse(BaseModel):
    """Paginated list of prior authorization requests visible to the authenticated member."""

    model_config = ConfigDict(frozen=True)

    items: list[MemberRequestView] = Field(..., description="Member-scoped prior auth requests.")
    page: PageMeta = Field(..., description="Pagination metadata envelope.")
