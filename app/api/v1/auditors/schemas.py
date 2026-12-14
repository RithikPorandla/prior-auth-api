"""Dedicated read-only compliance projection DTOs for the Auditor persona (Section 3.1).

Auditors intentionally own their own projection schemas decoupled from Ops Admins so compliance
teams can evolve reporting fields independently without affecting admin workflows or adding
write surface.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.api.v1.common import PageMeta
from app.domain.enums import CodeSystem, CoverageStatus, ProcedureDecision, RequestStatus


class AuditorCoverageSnapshotView(BaseModel):
    """Coverage policy snapshot exposed to compliance auditors."""

    model_config = ConfigDict(frozen=True)

    coverage_policy_id: UUID = Field(..., description="Snapshotted coverage policy UUID.")
    plan_code: str = Field(..., description="Health plan code.")
    status: CoverageStatus = Field(..., description="Coverage policy status.")
    effective_from: date = Field(..., description="Inclusive coverage start date.")
    effective_to: date | None = Field(default=None, description="Inclusive coverage end date.")


class AuditorProcedureView(BaseModel):
    """Compliance-complete procedure projection for read-only auditors."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(..., description="Unique procedure line identifier.")
    line_number: int = Field(..., ge=1, description="1-based display line order.")
    code_system: CodeSystem = Field(..., description="Procedure coding system (`CPT` or `HCPCS`).")
    procedure_code: str = Field(..., description="Normalized uppercase CPT or HCPCS code.")
    units: int = Field(..., ge=1, description="Requested service unit count.")
    high_units_flagged: bool = Field(..., description="True when >30 units override was flagged.")
    high_units_justification: str | None = Field(
        default=None,
        description="Provider justification for >30 units.",
    )
    decision: ProcedureDecision = Field(..., description="Per-procedure review outcome.")
    denial_reason_code: str | None = Field(default=None, description="Structured denial code.")
    denial_reason: str | None = Field(default=None, description="Official denial explanation.")
    internal_reviewer_notes: str | None = Field(
        default=None,
        description="Internal UM reviewer notes preserved for compliance review.",
    )
    decided_by_user_id: UUID | None = Field(
        default=None,
        description="Reviewer user UUID attributed with this procedure decision.",
    )
    decided_at: datetime | None = Field(
        default=None,
        description="UTC timestamp when this procedure was decided.",
    )


class AuditorRequestView(BaseModel):
    """Read-only compliance projection of a prior authorization request."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(..., description="Unique prior authorization request identifier.")
    request_number: str = Field(..., description="Human-readable reference.")
    member_id: UUID = Field(..., description="Member UUID.")
    practice_id: UUID = Field(..., description="Submitting practice UUID.")
    submitted_by_user_id: UUID = Field(..., description="Submitting provider staff user UUID.")
    coverage: AuditorCoverageSnapshotView = Field(..., description="Snapshotted coverage policy.")
    diagnosis_code: str = Field(..., description="Normalized ICD-10-CM primary diagnosis code.")
    planned_date_of_service: date = Field(..., description="Scheduled service date.")
    submission_timezone: str = Field(..., description="Effective submission IANA timezone.")
    clinical_note: str | None = Field(default=None, description="Immutable clinical narrative.")
    distinct_order_reason: str | None = Field(
        default=None,
        description="Office's reason for declaring this a separate order despite a duplicate.",
    )
    status: RequestStatus = Field(..., description="Current request lifecycle status.")
    assigned_reviewer_id: UUID | None = Field(
        default=None,
        description="Assigned reviewer user UUID.",
    )
    assigned_at: datetime | None = Field(default=None, description="UTC assignment timestamp.")
    decided_by_user_id: UUID | None = Field(
        default=None,
        description="Reviewer user UUID attributed with the final decision.",
    )
    decided_at: datetime | None = Field(default=None, description="UTC decision timestamp.")
    decision_summary: str | None = Field(default=None, description="Internal decision summary.")
    version: int = Field(..., ge=1, description="Monotonic state revision counter.")
    created_at: datetime = Field(..., description="UTC submission timestamp.")
    updated_at: datetime = Field(..., description="UTC last-updated timestamp.")
    procedures: list[AuditorProcedureView] = Field(..., description="Complete procedure lines.")


class AuditorRequestListResponse(BaseModel):
    """Paginated read-only list of prior authorization requests for compliance auditors."""

    model_config = ConfigDict(frozen=True)

    items: list[AuditorRequestView] = Field(..., description="Matching prior auth requests.")
    page: PageMeta = Field(..., description="Pagination metadata envelope.")


class AuditorAuditEventView(BaseModel):
    """Read-only projection of an immutable compliance audit ledger entry."""

    model_config = ConfigDict(frozen=True)

    id: int = Field(..., ge=1, description="Strictly monotonic database identity sequence ID.")
    event_uuid: UUID = Field(..., description="Globally unique event UUID.")
    occurred_at: datetime = Field(..., description="UTC timestamp when the event occurred.")
    correlation_id: str = Field(..., description="End-to-end `X-Request-ID` correlation token.")
    actor_user_id: UUID = Field(..., description="Actor user UUID.")
    actor_role: str = Field(..., description="Canonical role snapshotted at event time.")
    action: str = Field(..., description="Audit action identifier.")
    entity_type: str = Field(..., description="Audited entity type.")
    entity_id: UUID | None = Field(default=None, description="Target entity UUID (null for lists).")
    request_id: UUID | None = Field(default=None, description="Associated request UUID, if any.")
    previous_state: dict[str, Any] | None = Field(
        default=None,
        description="Zero-PHI state snapshot prior to mutation.",
    )
    new_state: dict[str, Any] | None = Field(
        default=None,
        description="Zero-PHI state snapshot after mutation.",
    )
    metadata: dict[str, Any] = Field(..., description="Zero-PHI compliance metadata.")


class AuditorRequestAuditTrailResponse(BaseModel):
    """Chronological immutable audit trail for one request (Auditor projection)."""

    model_config = ConfigDict(frozen=True)

    request_id: UUID = Field(..., description="Target prior authorization request UUID.")
    events: list[AuditorAuditEventView] = Field(
        ...,
        description="Chronological (`occurred_at ASC, id ASC`) compliance audit timeline.",
    )


class AuditorAuditEventListResponse(BaseModel):
    """Paginated compliance audit event search response (Auditor projection)."""

    model_config = ConfigDict(frozen=True)

    items: list[AuditorAuditEventView] = Field(..., description="Matching audit events.")
    page: PageMeta = Field(..., description="Pagination metadata envelope.")
