"""Strict input and allowlist response DTOs for the Reviewer persona (D-04, D-05, D-09).

`ReviewerQueueItemView` is intentionally non-clinical (no `clinical_note` or
`high_units_justification` pre-claim). `ReviewerRequestView` exposes full clinical detail,
coverage snapshot, and internal notes strictly after claim/assignment with COI verified.
"""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.v1.common import InboundModel, PageMeta
from app.domain.enums import CodeSystem, CoverageStatus, ProcedureDecision, RequestStatus


class ReviewerQueueItemView(BaseModel):
    """Non-clinical summary projection for the COI-filtered unassigned review queue (D-09)."""

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "examples": [
                {
                    "request_id": "a1b2c3d4-e5f6-4890-abcd-ef1234567890",
                    "request_number": "PA-2026-000001",
                    "planned_date_of_service": "2026-12-10",
                    "created_at": "2026-11-25T14:00:00Z",
                    "procedure_count": 2,
                    "high_units_flagged": True,
                }
            ]
        },
    )

    request_id: UUID = Field(..., description="Unique prior authorization request identifier.")
    request_number: str = Field(..., description="Human-readable reference (e.g., PA-2026-000001).")
    planned_date_of_service: date = Field(
        ...,
        description="Scheduled service date (primary ascending priority key in queue ordering).",
    )
    created_at: datetime = Field(
        ...,
        description="UTC submission timestamp (FIFO tie-breaker for identical service dates).",
    )
    procedure_count: int = Field(..., ge=1, description="Count of procedure lines on the request.")
    high_units_flagged: bool = Field(
        ...,
        description="True if any procedure requested >30 units with explicit justification.",
    )


class ReviewerQueueListResponse(BaseModel):
    """Paginated non-clinical unassigned queue visible to the authenticated reviewer."""

    model_config = ConfigDict(frozen=True)

    items: list[ReviewerQueueItemView] = Field(..., description="COI-filtered queue items.")
    page: PageMeta = Field(..., description="Pagination metadata envelope.")


class ReviewerCoverageSnapshotView(BaseModel):
    """Snapshotted coverage policy verified active on planned_date_of_service at submission."""

    model_config = ConfigDict(frozen=True)

    coverage_policy_id: UUID = Field(..., description="Snapshotted coverage policy UUID.")
    plan_code: str = Field(..., description="Health plan code (e.g., OXB-PPO-GOLD-2026).")
    status: CoverageStatus = Field(..., description="Coverage policy status.")
    effective_from: date = Field(..., description="Inclusive coverage start date.")
    effective_to: date | None = Field(
        default=None,
        description="Inclusive coverage end date, or null if open-ended.",
    )


class ReviewerProcedureView(BaseModel):
    """Full clinical procedure projection visible to the assigned/deciding reviewer."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(..., description="Unique procedure line identifier.")
    line_number: int = Field(..., ge=1, description="1-based display line order.")
    code_system: CodeSystem = Field(..., description="Procedure coding system (`CPT` or `HCPCS`).")
    procedure_code: str = Field(..., description="Normalized uppercase CPT or HCPCS code.")
    units: int = Field(..., ge=1, description="Requested service unit count.")
    high_units_flagged: bool = Field(
        ...,
        description="True if units exceeded the 30-unit threshold.",
    )
    high_units_justification: str | None = Field(
        default=None,
        description="Provider justification for >30 units, when flagged.",
    )
    decision: ProcedureDecision = Field(..., description="Per-procedure review outcome.")
    denial_reason_code: str | None = Field(
        default=None,
        description="Structured denial reason code when denied.",
    )
    denial_reason: str | None = Field(
        default=None,
        description="Official denial explanation communicated to the provider office.",
    )
    internal_reviewer_notes: str | None = Field(
        default=None,
        description="Internal UM notes (strictly hidden from Members and Provider Offices).",
    )
    decided_by_user_id: UUID | None = Field(
        default=None,
        description="Reviewer user UUID attributed with this procedure decision.",
    )
    decided_at: datetime | None = Field(
        default=None,
        description="UTC timestamp when this procedure was decided.",
    )


class ReviewerRequestView(BaseModel):
    """Full clinical request projection for a reviewer's assigned or decided requests."""

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "examples": [
                {
                    "id": "a1b2c3d4-e5f6-4890-abcd-ef1234567890",
                    "request_number": "PA-2026-000001",
                    "member_id": "2d3d18d6-9c2d-52d7-9b61-5c5ef772f61b",
                    "practice_id": "2c852586-983b-563a-b7c1-8e7b1b3a0542",
                    "coverage": {
                        "coverage_policy_id": "8e1099e7-98b2-5a77-b4db-2cf7d3e3f444",
                        "plan_code": "OXB-PPO-GOLD-2026",
                        "status": "active",
                        "effective_from": "2025-11-25",
                        "effective_to": "2029-11-24",
                    },
                    "diagnosis_code": "M17.11",
                    "planned_date_of_service": "2026-12-10",
                    "submission_timezone": "America/New_York",
                    "clinical_note": (
                        "Synthetic clinical summary: progressive right knee osteoarthritis."
                    ),
                    "status": "in_review",
                    "assigned_reviewer_id": "9f2a1b3c-4d5e-5f6a-8b7c-1d2e3f4a5b6c",
                    "assigned_at": "2026-11-25T14:15:00Z",
                    "decided_by_user_id": None,
                    "decided_at": None,
                    "decision_summary": None,
                    "version": 2,
                    "created_at": "2026-11-25T14:00:00Z",
                    "updated_at": "2026-11-25T14:15:00Z",
                    "procedures": [
                        {
                            "id": "11111111-2222-4333-8444-555555555551",
                            "line_number": 1,
                            "code_system": "CPT",
                            "procedure_code": "27447",
                            "units": 1,
                            "high_units_flagged": False,
                            "high_units_justification": None,
                            "decision": "pending",
                            "denial_reason_code": None,
                            "denial_reason": None,
                            "internal_reviewer_notes": None,
                            "decided_by_user_id": None,
                            "decided_at": None,
                        }
                    ],
                }
            ]
        },
    )

    id: UUID = Field(..., description="Unique prior authorization request identifier.")
    request_number: str = Field(..., description="Human-readable reference.")
    member_id: UUID = Field(..., description="Member UUID.")
    practice_id: UUID = Field(..., description="Submitting practice UUID.")
    coverage: ReviewerCoverageSnapshotView = Field(
        ...,
        description="Coverage policy verified active for `planned_date_of_service`.",
    )
    diagnosis_code: str = Field(..., description="Normalized ICD-10-CM diagnosis code.")
    planned_date_of_service: date = Field(..., description="Scheduled service date.")
    submission_timezone: str = Field(..., description="Effective submission IANA timezone.")
    clinical_note: str | None = Field(
        default=None,
        description="Immutable provider clinical narrative.",
    )
    distinct_order_reason: str | None = Field(
        default=None,
        description="Office's reason for declaring this a separate order despite a duplicate.",
    )
    status: RequestStatus = Field(..., description="Current request lifecycle status.")
    assigned_reviewer_id: UUID | None = Field(
        default=None,
        description="Currently assigned reviewer user UUID.",
    )
    assigned_at: datetime | None = Field(
        default=None,
        description="UTC timestamp of current assignment.",
    )
    decided_by_user_id: UUID | None = Field(
        default=None,
        description="Reviewer user UUID attributed with the final decision.",
    )
    decided_at: datetime | None = Field(
        default=None,
        description="UTC timestamp of the final decision.",
    )
    decision_summary: str | None = Field(
        default=None,
        description="Optional internal clinical summary recorded at decision time.",
    )
    version: int = Field(..., ge=1, description="Monotonic state revision counter.")
    created_at: datetime = Field(..., description="UTC submission timestamp.")
    updated_at: datetime = Field(..., description="UTC last-updated timestamp.")
    procedures: list[ReviewerProcedureView] = Field(
        ...,
        description="Full procedure lines including high-units justifications and internal notes.",
    )


class ReviewerRequestListResponse(BaseModel):
    """Paginated list of requests assigned to or previously decided by the reviewer."""

    model_config = ConfigDict(frozen=True)

    items: list[ReviewerRequestView] = Field(..., description="Reviewer-scoped requests.")
    page: PageMeta = Field(..., description="Pagination metadata envelope.")


class ProcedureDecisionItemIn(InboundModel):
    """Single per-procedure clinical decision inside an atomic whole-request decision payload."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "procedure_id": "11111111-2222-4333-8444-555555555551",
                    "decision": "approved",
                    "internal_reviewer_notes": "Meets InterQual total knee arthroplasty criteria.",
                },
                {
                    "procedure_id": "11111111-2222-4333-8444-555555555552",
                    "decision": "denied",
                    "denial_reason_code": "CLINICAL_CRITERIA_NOT_MET",
                    "denial_reason": (
                        "Step therapy documentation for preferred first-line therapy is missing."
                    ),
                    "internal_reviewer_notes": "Confirmed no prior DMARD trial noted in chart.",
                },
            ]
        },
    )

    procedure_id: UUID = Field(..., description="Procedure UUID belonging to this request.")
    decision: ProcedureDecision = Field(
        ...,
        description="Final procedure outcome (`approved` or `denied`).",
    )
    denial_reason: str | None = Field(
        default=None,
        max_length=2000,
        description=(
            "Mandatory non-empty denial explanation when `decision == 'denied'`; must be "
            "omitted or null when `decision == 'approved'`."
        ),
    )
    denial_reason_code: str | None = Field(
        default=None,
        max_length=64,
        description="Optional structured denial code when `decision == 'denied'`.",
    )
    internal_reviewer_notes: str | None = Field(
        default=None,
        max_length=5000,
        description="Optional internal UM notes (strictly hidden from Members and Offices).",
    )

    @field_validator("denial_reason", "denial_reason_code", "internal_reviewer_notes")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class SubmitDecisionIn(InboundModel):
    """Atomic whole-request decision payload deciding every procedure simultaneously (D-05)."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "decision_summary": (
                        "Primary arthroplasty approved; biologic infusion denied pending step "
                        "therapy documentation."
                    ),
                    "procedures": [
                        {
                            "procedure_id": "11111111-2222-4333-8444-555555555551",
                            "decision": "approved",
                            "internal_reviewer_notes": "Imaging confirms Kellgren-Lawrence IV.",
                        },
                        {
                            "procedure_id": "11111111-2222-4333-8444-555555555552",
                            "decision": "denied",
                            "denial_reason_code": "STEP_THERAPY_MISSING",
                            "denial_reason": "Required step therapy documentation not provided.",
                            "internal_reviewer_notes": "Provider may resubmit with chart docs.",
                        },
                    ],
                }
            ]
        },
    )

    procedures: list[ProcedureDecisionItemIn] = Field(
        ...,
        description="Decisions covering every procedure on the request (all decided together).",
    )
    decision_summary: str | None = Field(
        default=None,
        max_length=2000,
        description="Optional internal summary of the whole-request review decision.",
    )

    @field_validator("decision_summary")
    @classmethod
    def _strip_decision_summary(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None
