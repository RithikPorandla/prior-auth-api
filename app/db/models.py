"""SQLAlchemy 2.x declarative models mirroring the PostgreSQL 16 schema verbatim.

All 13 tables, CHECK constraints, UNIQUE constraints, and indexes match
`app/db/migrations/versions/0001_initial_schema.py` and `docs/system-design.md` Sections 4.1–4.3.
Database-level immutability, COI backstop, and deferred rollup/audit constraint triggers
live in the Alembic migration so PostgreSQL enforces invariants regardless of caller.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Sequence,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Base class for all ORM models."""


# PostgreSQL sequence backing human-friendly request numbers (e.g., PA-2026-000001).
PA_REQUEST_NUMBER_SEQ = Sequence("pa_request_number_seq", metadata=Base.metadata)


class User(Base):
    """Canonical identity record across all roles (members, office staff, reviewers, admins)."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('member', 'provider_staff', 'reviewer', 'ops_admin', 'auditor')",
            name="chk_users_role",
        ),
        CheckConstraint(
            "(role = 'reviewer' AND clinical_credential IN ('nurse', 'physician')) "
            "OR (role <> 'reviewer' AND clinical_credential IS NULL)",
            name="chk_users_clinical_credential",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    external_subject: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    clinical_credential: Mapped[str | None] = mapped_column(Text, nullable=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("TRUE"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    member: Mapped[Member | None] = relationship(back_populates="user", uselist=False)
    practice_links: Mapped[list[ProviderPracticeLink]] = relationship(back_populates="user")


class Practice(Base):
    """Provider office / group with an authoritative IANA timezone and optional webhook target."""

    __tablename__ = "practices"

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    npi: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    timezone: Mapped[str] = mapped_column(Text, nullable=False)
    # Other IANA zones where this practice performs procedures (e.g. an El Paso site of a
    # Texas group). A submission's service_timezone override must be one of these.
    additional_service_timezones: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        default=list,
        server_default=text("'{}'::text[]"),
    )
    webhook_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_secret_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("TRUE"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class Member(Base):
    """Health plan member (synthetic PHI only in this repository)."""

    __tablename__ = "members"

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    member_code: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(Text, nullable=False)
    date_of_birth: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    user: Mapped[User] = relationship(back_populates="member")
    coverage_policies: Mapped[list[CoveragePolicy]] = relationship(back_populates="member")


class ProviderPracticeLink(Base):
    """Authorizes which provider_staff users may submit/view requests for which practice(s)."""

    __tablename__ = "provider_practice_links"
    __table_args__ = (Index("idx_provider_practice_links_practice", "practice_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    practice_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("practices.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    role_at_practice: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("TRUE"),
    )

    user: Mapped[User] = relationship(back_populates="practice_links")
    practice: Mapped[Practice] = relationship()


class PatientPracticeLink(Base):
    """Temporal treatment linkage between a member and a provider practice (Gate 2 HIPAA check)."""

    __tablename__ = "patient_practice_links"
    __table_args__ = (
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="chk_patient_practice_links_dates",
        ),
        Index("idx_patient_practice_links_practice_member", "practice_id", "member_id"),
    )

    member_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("members.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    practice_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("practices.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    effective_from: Mapped[date] = mapped_column(Date, primary_key=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)


class ClinicianPatientRelationship(Base):
    """Treating-clinician relationship table backing Conflict of Interest (COI) enforcement."""

    __tablename__ = "clinician_patient_relationships"
    __table_args__ = (
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="chk_clinician_patient_dates",
        ),
        Index("idx_clinician_patient_coi", "clinician_user_id", "member_id"),
    )

    clinician_user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    member_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("members.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    effective_from: Mapped[date] = mapped_column(Date, primary_key=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    relationship_type: Mapped[str] = mapped_column(Text, nullable=False)


class CoveragePolicy(Base):
    """Member health-plan coverage intervals evaluated against planned_date_of_service."""

    __tablename__ = "coverage_policies"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'terminated', 'suspended')",
            name="chk_coverage_policies_status",
        ),
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="chk_coverage_policies_dates",
        ),
        Index(
            "idx_coverage_policies_member_lookup",
            "member_id",
            "status",
            "effective_from",
            "effective_to",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    member_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("members.id", ondelete="RESTRICT"),
        nullable=False,
    )
    plan_code: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)

    member: Mapped[Member] = relationship(back_populates="coverage_policies")


class PriorAuthRequest(Base):
    """Core prior authorization request record with DB-enforced attribution and finality."""

    __tablename__ = "prior_auth_requests"
    __table_args__ = (
        CheckConstraint(
            "clinical_note IS NULL OR char_length(clinical_note) <= 10000",
            name="chk_request_clinical_note_len",
        ),
        CheckConstraint(
            "status IN ('submitted', 'in_review', 'approved', 'partially_approved', 'denied')",
            name="chk_request_status",
        ),
        CheckConstraint("version >= 1", name="chk_request_version_positive"),
        CheckConstraint(
            "(status = 'submitted' AND assigned_reviewer_id IS NULL AND assigned_at IS NULL) "
            "OR (status = 'in_review' AND assigned_reviewer_id IS NOT NULL "
            "AND assigned_at IS NOT NULL) "
            "OR (status IN ('approved', 'partially_approved', 'denied') "
            "AND assigned_reviewer_id IS NOT NULL AND assigned_at IS NOT NULL)",
            name="chk_request_assignment_consistency",
        ),
        CheckConstraint(
            "(status IN ('submitted', 'in_review') "
            "AND decided_by_user_id IS NULL AND decided_at IS NULL) "
            "OR (status IN ('approved', 'partially_approved', 'denied') "
            "AND decided_by_user_id IS NOT NULL "
            "AND decided_at IS NOT NULL "
            "AND decided_by_user_id = assigned_reviewer_id)",
            name="chk_request_decision_attribution",
        ),
        CheckConstraint(
            "assigned_reviewer_id IS DISTINCT FROM submitted_by_user_id "
            "AND decided_by_user_id IS DISTINCT FROM submitted_by_user_id",
            name="chk_request_reviewer_not_submitter",
        ),
        Index(
            "idx_pa_requests_queue",
            "planned_date_of_service",
            "created_at",
            "id",
            postgresql_where=text("status = 'submitted' AND assigned_reviewer_id IS NULL"),
        ),
        Index(
            "idx_pa_requests_open_reviewer",
            "assigned_reviewer_id",
            "assigned_at",
            postgresql_where=text("status = 'in_review'"),
        ),
        Index(
            "idx_pa_requests_practice_created",
            "practice_id",
            text("created_at DESC"),
        ),
        Index(
            "idx_pa_requests_member_created",
            "member_id",
            text("created_at DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    request_number: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    member_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("members.id", ondelete="RESTRICT"),
        nullable=False,
    )
    practice_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("practices.id", ondelete="RESTRICT"),
        nullable=False,
    )
    coverage_policy_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("coverage_policies.id", ondelete="RESTRICT"),
        nullable=False,
    )
    submitted_by_user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    diagnosis_code: Mapped[str] = mapped_column(Text, nullable=False)
    planned_date_of_service: Mapped[date] = mapped_column(Date, nullable=False)
    submission_timezone: Mapped[str] = mapped_column(Text, nullable=False)
    clinical_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Set only when the office declared this a separate order despite an existing request for
    # the same patient, date of service and procedure (otherwise that is rejected as a duplicate).
    distinct_order_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="submitted",
        server_default=text("'submitted'"),
    )
    assigned_reviewer_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    member: Mapped[Member] = relationship()
    practice: Mapped[Practice] = relationship()
    coverage_policy: Mapped[CoveragePolicy] = relationship()
    procedures: Mapped[list[PriorAuthProcedure]] = relationship(
        back_populates="request",
        order_by="PriorAuthProcedure.line_number",
        passive_deletes="all",
    )


class PriorAuthProcedure(Base):
    """Individual CPT/HCPCS procedure line belonging to a prior authorization request."""

    __tablename__ = "prior_auth_procedures"
    __table_args__ = (
        UniqueConstraint("request_id", "line_number", name="uq_proc_request_line"),
        UniqueConstraint(
            "request_id",
            "code_system",
            "procedure_code",
            name="uq_proc_request_code",
        ),
        CheckConstraint("line_number >= 1", name="chk_proc_line_number"),
        CheckConstraint("code_system IN ('CPT', 'HCPCS')", name="chk_proc_code_system"),
        CheckConstraint("units >= 1 AND units <= 999", name="chk_proc_units_bounds"),
        CheckConstraint(
            "high_units_justification IS NULL OR char_length(high_units_justification) <= 1000",
            name="chk_proc_high_units_justification_len",
        ),
        CheckConstraint(
            "(units <= 30 AND high_units_flagged = FALSE) "
            "OR (units > 30 AND high_units_flagged = TRUE "
            "AND high_units_justification IS NOT NULL "
            "AND length(btrim(high_units_justification)) > 0)",
            name="chk_proc_high_units_override",
        ),
        CheckConstraint(
            "decision IN ('pending', 'approved', 'denied')",
            name="chk_proc_decision",
        ),
        CheckConstraint(
            "(decision = 'pending' AND decided_by_user_id IS NULL AND decided_at IS NULL) "
            "OR (decision IN ('approved', 'denied') "
            "AND decided_by_user_id IS NOT NULL AND decided_at IS NOT NULL)",
            name="chk_proc_decision_attribution",
        ),
        CheckConstraint(
            "(decision = 'denied' AND denial_reason IS NOT NULL "
            "AND length(btrim(denial_reason)) > 0) "
            "OR (decision IN ('pending', 'approved') "
            "AND denial_reason IS NULL AND denial_reason_code IS NULL)",
            name="chk_proc_denial_reason_consistency",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
        nullable=False,
    )
    line_number: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    code_system: Mapped[str] = mapped_column(Text, nullable=False)
    procedure_code: Mapped[str] = mapped_column(Text, nullable=False)
    units: Mapped[int] = mapped_column(Integer, nullable=False)
    high_units_justification: Mapped[str | None] = mapped_column(Text, nullable=True)
    high_units_flagged: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("FALSE"),
    )
    decision: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    denial_reason_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    denial_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    internal_reviewer_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    request: Mapped[PriorAuthRequest] = relationship(back_populates="procedures")


class AuditEvent(Base):
    """Append-only HIPAA and compliance audit ledger (UPDATE/DELETE blocked by DB trigger)."""

    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint(
            "entity_type IN ('request_list', 'submission_attempt_list', 'audit_event_list') "
            "OR entity_id IS NOT NULL",
            name="chk_audit_events_entity_id",
        ),
        Index("idx_audit_events_request_timeline", "request_id", "occurred_at", "id"),
        Index("idx_audit_events_actor_time", "actor_user_id", text("occurred_at DESC")),
        Index("idx_audit_events_action_time", "action", text("occurred_at DESC")),
        Index("idx_audit_events_correlation", "correlation_id"),
        Index(
            "idx_audit_events_metadata_gin",
            "metadata",
            postgresql_using="gin",
            postgresql_ops={"metadata": "jsonb_path_ops"},
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    event_uuid: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        nullable=False,
        unique=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    correlation_id: Mapped[str] = mapped_column(Text, nullable=False)
    actor_user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    actor_role: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    request_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
        nullable=True,
    )
    previous_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    new_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Mapped as `event_metadata` in Python because `metadata` is reserved on SQLAlchemy Base.
    event_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )


class SubmissionAttempt(Base):
    """Sanitized support-desk diagnostic ledger recording every submission outcome."""

    __tablename__ = "submission_attempts"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('accepted', 'rejected_malformed', 'rejected_validation', "
            "'rejected_authz', 'rejected_conflict', 'error_internal')",
            name="chk_submission_attempts_outcome",
        ),
        CheckConstraint(
            "http_status >= 100 AND http_status <= 599",
            name="chk_submission_attempts_http_status",
        ),
        # Non-unique index so partner retries reusing X-Request-ID never hit UniqueViolation.
        Index("idx_submission_attempts_correlation_id", "correlation_id"),
        Index("idx_submission_attempts_practice_time", "practice_id", text("created_at DESC")),
        Index("idx_submission_attempts_actor_time", "actor_user_id", text("created_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    correlation_id: Mapped[str] = mapped_column(Text, nullable=False)
    practice_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("practices.id", ondelete="RESTRICT"),
        nullable=True,
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    idempotency_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    member_id_attempted: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        nullable=True,
    )
    planned_date_of_service: Mapped[date | None] = mapped_column(Date, nullable=True)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    http_status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    created_request_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
        nullable=True,
    )
    # Sanitized [{code, pointer}] list only — never raw input values or PHI.
    error_summary: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class IdempotencyKey(Base):
    """Per-practice idempotency record persisted only on 201 Created submissions (D-07)."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        CheckConstraint("expires_at > created_at", name="chk_idempotency_keys_expiry"),
    )

    practice_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("practices.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    idempotency_key: Mapped[str] = mapped_column(Text, primary_key=True)
    request_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_request_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class NotificationOutbox(Base):
    """Transactional outbox for HIPAA-safe thin partner decision webhooks."""

    __tablename__ = "notification_outbox"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'delivered', 'dead_letter')",
            name="chk_outbox_status",
        ),
        CheckConstraint(
            "attempt_count >= 0 AND max_attempts >= 1",
            name="chk_outbox_attempt_count",
        ),
        Index(
            "idx_outbox_pending",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index("idx_outbox_request_id", "request_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
        nullable=False,
    )
    practice_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("practices.id", ondelete="RESTRICT"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5,
        server_default=text("5"),
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_http_status: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
