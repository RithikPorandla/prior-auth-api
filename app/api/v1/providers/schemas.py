"""Strict input and allowlist response DTOs for the Provider Office persona (D-01, D-02, D-14).

Write models enforce `extra="forbid"`. Response models include the practice's own `clinical_note`,
high-units override fields, and official per-procedure `denial_reason` / `denial_reason_code`,
while strictly excluding `internal_reviewer_notes`, `decision_summary`, `assigned_reviewer_id`,
and `decided_by_user_id`.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.v1.common import InboundModel, PageMeta
from app.domain.enums import CodeSystem, ProcedureDecision, RequestStatus
from app.domain.validation import MAX_CLINICAL_NOTE_LENGTH, MAX_HIGH_UNITS_JUSTIFICATION_LENGTH


class SubmitProcedureIn(InboundModel):
    """Single CPT or HCPCS procedure line inside a prior authorization submission."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "code_system": "CPT",
                    "procedure_code": "27447",
                    "units": 1,
                    "confirm_high_units": False,
                    "high_units_justification": None,
                },
                {
                    "code_system": "HCPCS",
                    "procedure_code": "J1745",
                    "units": 35,
                    "confirm_high_units": True,
                    "high_units_justification": (
                        "Weight-based induction dosing (5 mg/kg for 70 kg patient = 350 mg; "
                        "35 billing units of 10 mg)."
                    ),
                },
            ]
        },
    )

    code_system: CodeSystem = Field(
        ...,
        description="Procedure coding system (`CPT` or `HCPCS`).",
    )
    procedure_code: str = Field(
        ...,
        description=(
            "CPT (`^\\d{5}$` or `^\\d{4}[FTU]$`) or HCPCS Level II (`^[A-V]\\d{4}$`) code. "
            "Whitespace is trimmed and letters normalized to uppercase."
        ),
    )
    units: int = Field(
        ...,
        description=(
            "Requested unit count (`1..999`). Counts above 30 are rejected as potential typos "
            "unless `confirm_high_units=true` and a non-empty `high_units_justification` are given."
        ),
    )
    confirm_high_units: bool = Field(
        default=False,
        description="Explicit opt-in acknowledgement required when `units > 30` (D-02).",
    )
    high_units_justification: str | None = Field(
        default=None,
        max_length=MAX_HIGH_UNITS_JUSTIFICATION_LENGTH,
        description=(
            "Clinical justification required when `units > 30` (max 1,000 chars, immutable once "
            "submitted; never exposed to Members)."
        ),
    )

    @field_validator("units", mode="before")
    @classmethod
    def _reject_bool_units(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("Units must be an integer, not a boolean.")
        return value

    @field_validator("procedure_code")
    @classmethod
    def _strip_procedure_code(cls, value: str) -> str:
        return value.strip()

    @field_validator("high_units_justification")
    @classmethod
    def _strip_justification(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class SubmitPriorAuthRequestIn(InboundModel):
    """Provider office payload to submit a new prior authorization request."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "practice_id": "2c852586-983b-563a-b7c1-8e7b1b3a0542",
                    "member_id": "2d3d18d6-9c2d-52d7-9b61-5c5ef772f61b",
                    "diagnosis_code": "M17.11",
                    "planned_date_of_service": "2026-12-10",
                    "service_timezone": "America/New_York",
                    "clinical_note": (
                        "Synthetic clinical summary: progressive right knee osteoarthritis "
                        "refractory to 12 weeks of physical therapy and NSAIDs."
                    ),
                    "procedures": [
                        {
                            "code_system": "CPT",
                            "procedure_code": "27447",
                            "units": 1,
                        },
                        {
                            "code_system": "HCPCS",
                            "procedure_code": "J1745",
                            "units": 35,
                            "confirm_high_units": True,
                            "high_units_justification": (
                                "Weight-based biologic dosing verified at 35 billing units."
                            ),
                        },
                    ],
                }
            ]
        },
    )

    practice_id: UUID | None = Field(
        default=None,
        description=(
            "Target practice UUID. Optional when the caller is actively linked to exactly one "
            "practice; required when linked to multiple practices."
        ),
    )
    member_id: UUID = Field(
        ...,
        description=(
            "Oxbridge synthetic member UUID. Must have an active patient-practice treatment link "
            "on the submission date (Gate 2 HIPAA check)."
        ),
    )
    diagnosis_code: str = Field(
        ...,
        description=(
            "Primary ICD-10-CM diagnosis code (`^[A-Z]\\d[A-Z0-9](\\.[A-Z0-9]{1,4})?$`, e.g., "
            "`M17.11` or `U07.1`)."
        ),
    )
    planned_date_of_service: date = Field(
        ...,
        description=(
            "Scheduled service date (`YYYY-MM-DD`). Must fall between local today and "
            "local today + 1 calendar year in the effective timezone (D-03)."
        ),
    )
    service_timezone: str | None = Field(
        default=None,
        description=(
            "Optional IANA timezone override for a procedure performed at one of the practice's "
            "other registered sites (e.g. `America/Denver` for an El Paso site of a Texas group). "
            "Must be the practice's own zone or one of its registered additional service zones; "
            "any other zone returns `422 SERVICE_TIMEZONE_NOT_SERVED`. Defaults to the practice's "
            "configured timezone."
        ),
    )
    clinical_note: str | None = Field(
        default=None,
        max_length=MAX_CLINICAL_NOTE_LENGTH,
        description=(
            "Optional clinical narrative supporting medical necessity (max 10,000 chars, "
            "immutable post-submission, strictly hidden from Members)."
        ),
    )
    procedures: list[SubmitProcedureIn] = Field(
        ...,
        max_length=100,
        description="One or more unique CPT/HCPCS procedures requested for this member.",
    )
    distinct_order_reason: str | None = Field(
        default=None,
        max_length=1000,
        description=(
            "Set ONLY to declare a genuinely separate order. By default a submission is rejected "
            "with `409 DUPLICATE_REQUEST` if this practice already has an open or decided request "
            "for the same member, date of service and procedure (protecting against client "
            "retries without an `Idempotency-Key` and double-clicks). When a second order is "
            "real (e.g. bilateral procedure ordered separately, or a re-request with new clinical "
            "evidence after a denial), explain why here; the reason is stored immutably, shown "
            "to the reviewer, and the override is audited."
        ),
    )

    @field_validator("diagnosis_code")
    @classmethod
    def _strip_diagnosis_code(cls, value: str) -> str:
        return value.strip()

    @field_validator("service_timezone")
    @classmethod
    def _strip_service_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("clinical_note", "distinct_order_reason")
    @classmethod
    def _strip_clinical_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class ProviderProcedureView(BaseModel):
    """Provider-safe projection of a procedure line (includes official denial reasons, no notes)."""

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "examples": [
                {
                    "id": "11111111-2222-4333-8444-555555555552",
                    "line_number": 2,
                    "code_system": "HCPCS",
                    "procedure_code": "J1745",
                    "units": 35,
                    "high_units_flagged": True,
                    "high_units_justification": (
                        "Weight-based biologic dosing verified at 35 billing units."
                    ),
                    "decision": "denied",
                    "denial_reason_code": "CLINICAL_CRITERIA_NOT_MET",
                    "denial_reason": (
                        "Step therapy prerequisite documentation is missing for requested agent."
                    ),
                    "decided_at": "2026-11-25T15:30:00Z",
                }
            ]
        },
    )

    id: UUID = Field(..., description="Unique procedure line identifier.")
    line_number: int = Field(..., ge=1, description="1-based display line order.")
    code_system: CodeSystem = Field(..., description="Procedure coding system (`CPT` or `HCPCS`).")
    procedure_code: str = Field(..., description="Normalized uppercase CPT or HCPCS code.")
    units: int = Field(..., ge=1, description="Requested service unit count.")
    high_units_flagged: bool = Field(
        ...,
        description="True when units exceeded the 30-unit threshold with explicit justification.",
    )
    high_units_justification: str | None = Field(
        default=None,
        description="Practice-submitted clinical justification for >30 units, when applicable.",
    )
    decision: ProcedureDecision = Field(..., description="Per-procedure review decision.")
    denial_reason_code: str | None = Field(
        default=None,
        description="Optional structured denial reason code when `decision == 'denied'`.",
    )
    denial_reason: str | None = Field(
        default=None,
        description="Official denial explanation communicated to the provider office.",
    )
    decided_at: datetime | None = Field(
        default=None,
        description="UTC timestamp when this procedure was decided, or null if pending.",
    )


class ProviderRequestView(BaseModel):
    """Provider-safe projection of a practice's prior authorization request (D-01, D-14).

    Strictly excludes `internal_reviewer_notes`, `decision_summary`, `assigned_reviewer_id`,
    and `decided_by_user_id`.
    """

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "examples": [
                {
                    "id": "a1b2c3d4-e5f6-4890-abcd-ef1234567890",
                    "request_number": "PA-2026-000001",
                    "member_id": "2d3d18d6-9c2d-52d7-9b61-5c5ef772f61b",
                    "practice_id": "2c852586-983b-563a-b7c1-8e7b1b3a0542",
                    "diagnosis_code": "M17.11",
                    "planned_date_of_service": "2026-12-10",
                    "submission_timezone": "America/New_York",
                    "clinical_note": (
                        "Synthetic clinical summary: progressive right knee osteoarthritis "
                        "refractory to conservative therapy."
                    ),
                    "status": "submitted",
                    "created_at": "2026-11-25T14:00:00Z",
                    "updated_at": "2026-11-25T14:00:00Z",
                    "decided_at": None,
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
                            "decided_at": None,
                        }
                    ],
                }
            ]
        },
    )

    id: UUID = Field(..., description="Unique prior authorization request identifier.")
    request_number: str = Field(..., description="Human-readable reference (e.g., PA-2026-000001).")
    member_id: UUID = Field(..., description="Member UUID for whom authorization was requested.")
    practice_id: UUID = Field(..., description="Submitting provider practice UUID.")
    diagnosis_code: str = Field(..., description="Normalized ICD-10-CM primary diagnosis code.")
    planned_date_of_service: date = Field(..., description="Scheduled calendar date of service.")
    submission_timezone: str = Field(
        ...,
        description="Effective IANA timezone used to validate `planned_date_of_service`.",
    )
    clinical_note: str | None = Field(
        default=None,
        description="Immutable clinical narrative submitted by the provider office.",
    )
    distinct_order_reason: str | None = Field(
        default=None,
        description="Why the office declared this a separate order (null for ordinary requests).",
    )
    status: RequestStatus = Field(..., description="Current request lifecycle status.")
    created_at: datetime = Field(..., description="UTC timestamp when the request was submitted.")
    updated_at: datetime = Field(..., description="UTC timestamp of the latest state transition.")
    decided_at: datetime | None = Field(
        default=None,
        description="UTC timestamp when the final decision was recorded, or null if open.",
    )
    procedures: list[ProviderProcedureView] = Field(
        ...,
        description="Requested procedure lines with their official decisions and denial reasons.",
    )


class ProviderRequestListResponse(BaseModel):
    """Paginated list of prior authorization requests submitted by the caller's practice(s)."""

    model_config = ConfigDict(frozen=True)

    items: list[ProviderRequestView] = Field(
        ...,
        description="Practice-scoped prior authorization requests.",
    )
    page: PageMeta = Field(..., description="Pagination metadata envelope.")
