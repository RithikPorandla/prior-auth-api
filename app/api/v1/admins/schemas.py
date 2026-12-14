"""Strict input and allowlist response DTOs for the Ops Admin persona (D-09, D-13, Section 8)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.v1.common import InboundModel, PageMeta
from app.domain.enums import (
    ClinicalCredential,
    CodeSystem,
    CoverageStatus,
    OutboxStatus,
    ProcedureDecision,
    RequestStatus,
    SubmissionOutcome,
)


class AdminCoverageSnapshotView(BaseModel):
    """Coverage policy snapshotted on a prior authorization request."""

    model_config = ConfigDict(frozen=True)

    coverage_policy_id: UUID = Field(..., description="Snapshotted coverage policy UUID.")
    plan_code: str = Field(..., description="Health plan code.")
    status: CoverageStatus = Field(..., description="Coverage policy status.")
    effective_from: date = Field(..., description="Inclusive coverage start date.")
    effective_to: date | None = Field(default=None, description="Inclusive coverage end date.")


class AdminProcedureView(BaseModel):
    """Unrestricted procedure projection visible to Ops Admins."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(..., description="Unique procedure line identifier.")
    line_number: int = Field(..., ge=1, description="1-based display line order.")
    code_system: CodeSystem = Field(..., description="Procedure coding system (`CPT` or `HCPCS`).")
    procedure_code: str = Field(..., description="Normalized uppercase CPT or HCPCS code.")
    units: int = Field(..., ge=1, description="Requested service unit count.")
    high_units_flagged: bool = Field(..., description="True when >30 units override was used.")
    high_units_justification: str | None = Field(
        default=None,
        description="Provider justification for >30 units.",
    )
    decision: ProcedureDecision = Field(..., description="Per-procedure review outcome.")
    denial_reason_code: str | None = Field(default=None, description="Structured denial code.")
    denial_reason: str | None = Field(default=None, description="Official denial explanation.")
    internal_reviewer_notes: str | None = Field(
        default=None,
        description="Internal UM reviewer notes.",
    )
    decided_by_user_id: UUID | None = Field(
        default=None,
        description="Reviewer user UUID attributed with this procedure decision.",
    )
    decided_at: datetime | None = Field(
        default=None,
        description="UTC timestamp when this procedure was decided.",
    )


class AdminRequestView(BaseModel):
    """Full operational request view for Ops Admins across all practices and members."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(..., description="Unique prior authorization request identifier.")
    request_number: str = Field(..., description="Human-readable reference (e.g., PA-2026-000001).")
    member_id: UUID = Field(..., description="Member UUID.")
    practice_id: UUID = Field(..., description="Submitting practice UUID.")
    submitted_by_user_id: UUID = Field(
        ...,
        description="Provider staff user UUID who submitted this request.",
    )
    coverage: AdminCoverageSnapshotView = Field(..., description="Snapshotted coverage policy.")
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
        description="Currently assigned reviewer user UUID.",
    )
    assigned_at: datetime | None = Field(default=None, description="UTC assignment timestamp.")
    decided_by_user_id: UUID | None = Field(
        default=None,
        description="Reviewer user UUID who finalized the decision.",
    )
    decided_at: datetime | None = Field(default=None, description="UTC decision timestamp.")
    decision_summary: str | None = Field(default=None, description="Internal decision summary.")
    version: int = Field(..., ge=1, description="Monotonic state revision counter.")
    created_at: datetime = Field(..., description="UTC submission timestamp.")
    updated_at: datetime = Field(..., description="UTC last-updated timestamp.")
    procedures: list[AdminProcedureView] = Field(..., description="Complete procedure lines.")


class AdminRequestListResponse(BaseModel):
    """Paginated global list of prior authorization requests for Ops Admins."""

    model_config = ConfigDict(frozen=True)

    items: list[AdminRequestView] = Field(..., description="Matching prior auth requests.")
    page: PageMeta = Field(..., description="Pagination metadata envelope.")


class ReassignRequestIn(InboundModel):
    """Ops Admin payload to reassign, direct-assign, or unassign a non-terminal request (D-09)."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "target_reviewer_id": "3c4d5e6f-7a8b-5c9d-0e1f-2a3b4c5d6e7f",
                    "reason": "Assigned nurse OOO; reassigned for physician specialty review.",
                },
                {
                    "target_reviewer_id": None,
                    "reason": "Returning request to unassigned queue during shift handoff.",
                },
            ]
        },
    )

    target_reviewer_id: UUID | None = Field(
        default=None,
        description=(
            "Active reviewer user UUID to assign/reassign to, or `null` to unassign an "
            "`in_review` request back to the `submitted` queue."
        ),
    )
    reason: str = Field(
        ...,
        max_length=1000,
        description="Mandatory operational reason persisted to `audit_events`.",
    )

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        return value.strip()


class AdminAuditEventView(BaseModel):
    """Immutable HIPAA and compliance audit ledger entry."""

    model_config = ConfigDict(frozen=True)

    id: int = Field(..., ge=1, description="Strictly monotonic database identity sequence ID.")
    event_uuid: UUID = Field(..., description="Globally unique event UUID.")
    occurred_at: datetime = Field(..., description="UTC timestamp when the event occurred.")
    correlation_id: str = Field(..., description="End-to-end `X-Request-ID` correlation token.")
    actor_user_id: UUID = Field(..., description="User UUID of the actor who performed the action.")
    actor_role: str = Field(..., description="Canonical role snapshotted at event time.")
    action: str = Field(..., description="Audit action identifier (e.g., `request.decided`).")
    entity_type: str = Field(..., description="Audited entity type.")
    entity_id: UUID | None = Field(default=None, description="Target entity UUID (null for lists).")
    request_id: UUID | None = Field(
        default=None,
        description="Associated prior authorization request UUID, when applicable.",
    )
    previous_state: dict[str, Any] | None = Field(
        default=None,
        description="Zero-PHI state snapshot prior to mutation.",
    )
    new_state: dict[str, Any] | None = Field(
        default=None,
        description="Zero-PHI state snapshot after mutation.",
    )
    metadata: dict[str, Any] = Field(
        ...,
        description=(
            "Zero-PHI operational context (e.g., `projection_schema`, `returned_request_ids`)."
        ),
    )


class AdminRequestAuditTrailResponse(BaseModel):
    """Chronological immutable audit trail for a single prior authorization request."""

    model_config = ConfigDict(frozen=True)

    request_id: UUID = Field(..., description="Target prior authorization request UUID.")
    events: list[AdminAuditEventView] = Field(
        ...,
        description="Chronological (`occurred_at ASC, id ASC`) compliance audit timeline.",
    )


class AdminAuditEventListResponse(BaseModel):
    """Paginated global compliance audit search response."""

    model_config = ConfigDict(frozen=True)

    items: list[AdminAuditEventView] = Field(..., description="Matching audit events.")
    page: PageMeta = Field(..., description="Pagination metadata envelope.")


class AdminSubmissionAttemptErrorItem(BaseModel):
    """Sanitized zero-PHI error pointer stored on a submission attempt diagnostic row."""

    model_config = ConfigDict(frozen=True)

    code: str = Field(..., description="Stable machine-readable error code.")
    pointer: str = Field(..., description="RFC 6901 JSON Pointer to the offending field.")


class AdminSubmissionAttemptView(BaseModel):
    """Zero-PHI support desk telemetry record for a provider submission attempt."""

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "examples": [
                {
                    "id": "55555555-6666-4777-8888-999999999999",
                    "correlation_id": "partner-retry-20261125-001",
                    "practice_id": "2c852586-983b-563a-b7c1-8e7b1b3a0542",
                    "actor_user_id": "4e11920c-8b3d-5c77-a28f-0123456789ab",
                    "idempotency_key": "idem-20261125-001",
                    "member_id_attempted": "2d3d18d6-9c2d-52d7-9b61-5c5ef772f61b",
                    "planned_date_of_service": "2026-11-24",
                    "outcome": "rejected_validation",
                    "http_status": 422,
                    "created_request_id": None,
                    "error_summary": [
                        {"code": "DOS_IN_PAST", "pointer": "/planned_date_of_service"},
                        {"code": "UNITS_EXCEED_THRESHOLD", "pointer": "/procedures/0/units"},
                    ],
                    "created_at": "2026-11-25T14:05:12Z",
                }
            ]
        },
    )

    id: UUID = Field(..., description="Submission attempt diagnostic UUID.")
    correlation_id: str = Field(..., description="`X-Request-ID` echoed to the caller.")
    practice_id: UUID | None = Field(default=None, description="Resolved practice UUID if known.")
    actor_user_id: UUID | None = Field(default=None, description="Resolved caller user UUID.")
    idempotency_key: str | None = Field(
        default=None,
        description="Inbound `Idempotency-Key` header, when provided.",
    )
    member_id_attempted: UUID | None = Field(
        default=None,
        description="Member UUID supplied in payload, when syntactically parseable.",
    )
    planned_date_of_service: date | None = Field(
        default=None,
        description="Planned DOS supplied in payload, when syntactically parseable.",
    )
    outcome: SubmissionOutcome = Field(..., description="Categorized submission outcome.")
    http_status: int = Field(..., ge=100, le=599, description="HTTP status returned to the caller.")
    created_request_id: UUID | None = Field(
        default=None,
        description="Created prior auth request UUID when `outcome == 'accepted'`.",
    )
    error_summary: list[AdminSubmissionAttemptErrorItem] = Field(
        ...,
        description="Strictly sanitized `{code, pointer}` entries (zero PHI or raw inputs).",
    )
    created_at: datetime = Field(..., description="UTC timestamp when the attempt was recorded.")


class AdminSubmissionAttemptListResponse(BaseModel):
    """Paginated support desk search results over `submission_attempts`."""

    model_config = ConfigDict(frozen=True)

    items: list[AdminSubmissionAttemptView] = Field(
        ...,
        description="Matching zero-PHI submission attempt diagnostic records.",
    )
    page: PageMeta = Field(..., description="Pagination metadata envelope.")


class AdminReviewerWorkloadItemView(BaseModel):
    """Open `in_review` request count for one active reviewer (including 0-load reviewers)."""

    model_config = ConfigDict(frozen=True)

    reviewer_id: UUID = Field(..., description="Active reviewer user UUID.")
    display_name: str = Field(..., description="Reviewer display name.")
    clinical_credential: ClinicalCredential | None = Field(
        default=None,
        description="Reviewer clinical licensure (`nurse` or `physician`).",
    )
    open_request_count: int = Field(
        ...,
        ge=0,
        description="Count of requests currently assigned to this reviewer in `in_review` status.",
    )
    oldest_assigned_at: datetime | None = Field(
        default=None,
        description="UTC assignment timestamp of this reviewer's oldest open request, or null.",
    )


class AdminReviewerWorkloadResponse(BaseModel):
    """Real-time reviewer open workload summary plus unassigned review queue depth (Section 8.2)."""

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "examples": [
                {
                    "reviewers": [
                        {
                            "reviewer_id": "9f2a1b3c-4d5e-5f6a-8b7c-1d2e3f4a5b6c",
                            "display_name": "Synthetic Nurse Jordan Taylor, RN",
                            "clinical_credential": "nurse",
                            "open_request_count": 3,
                            "oldest_assigned_at": "2026-11-25T13:10:00Z",
                        },
                        {
                            "reviewer_id": "3c4d5e6f-7a8b-5c9d-0e1f-2a3b4c5d6e7f",
                            "display_name": "Synthetic Dr. Marcus Chen, MD",
                            "clinical_credential": "physician",
                            "open_request_count": 0,
                            "oldest_assigned_at": None,
                        },
                    ],
                    "unassigned_queue_count": 4,
                }
            ]
        },
    )

    reviewers: list[AdminReviewerWorkloadItemView] = Field(
        ...,
        description="All active reviewers sorted by open request count descending.",
    )
    unassigned_queue_count: int = Field(
        ...,
        ge=0,
        description="Total unassigned (`submitted`) requests currently waiting in the queue.",
    )


class AdminOutboxView(BaseModel):
    """Transactional outbox partner webhook delivery record."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(..., description="Outbox event UUID (also sent as `X-Oxbridge-Event-Id`).")
    request_id: UUID = Field(..., description="Associated prior authorization request UUID.")
    practice_id: UUID = Field(..., description="Target provider practice UUID.")
    event_type: str = Field(..., description="Event type (e.g., `prior_auth.decided`).")
    payload: dict[str, Any] = Field(
        ...,
        description="HIPAA-safe thin webhook payload pointing to `details_url`.",
    )
    status: OutboxStatus = Field(..., description="Outbox delivery state.")
    attempt_count: int = Field(..., ge=0, description="Number of delivery attempts made so far.")
    max_attempts: int = Field(..., ge=1, description="Maximum attempts before dead-lettering.")
    next_attempt_at: datetime = Field(..., description="UTC timestamp of next scheduled attempt.")
    last_http_status: int | None = Field(
        default=None,
        description="HTTP status returned by the partner webhook endpoint on the latest attempt.",
    )
    last_error: str | None = Field(
        default=None,
        description="Sanitized transport or HTTP error summary from the latest failed attempt.",
    )
    delivered_at: datetime | None = Field(
        default=None,
        description="UTC timestamp when delivery succeeded, or null.",
    )
    created_at: datetime = Field(..., description="UTC timestamp when the outbox row was enqueued.")
