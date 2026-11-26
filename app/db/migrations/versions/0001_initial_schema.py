"""Initial schema, constraints, indexes, and interlocking compliance triggers.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-25 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # -------------------------------------------------------------------------
    # Sequence for human-readable request numbers (e.g., PA-2026-000001)
    # -------------------------------------------------------------------------
    op.execute(
        """
        CREATE SEQUENCE pa_request_number_seq
            START WITH 1
            INCREMENT BY 1
            NO MINVALUE
            NO MAXVALUE
            CACHE 1;
        """
    )

    # -------------------------------------------------------------------------
    # 1. Core Identity & Directory Tables
    # -------------------------------------------------------------------------
    op.create_table(
        "users",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("external_subject", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("clinical_credential", sa.Text(), nullable=True),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("external_subject", name="uq_users_external_subject"),
        sa.CheckConstraint(
            "role IN ('member', 'provider_staff', 'reviewer', 'ops_admin', 'auditor')",
            name="chk_users_role",
        ),
        sa.CheckConstraint(
            "(role = 'reviewer' AND clinical_credential IN ('nurse', 'physician')) "
            "OR (role <> 'reviewer' AND clinical_credential IS NULL)",
            name="chk_users_clinical_credential",
        ),
    )

    op.create_table(
        "practices",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("npi", sa.Text(), nullable=False),
        sa.Column("timezone", sa.Text(), nullable=False),
        sa.Column("webhook_url", sa.Text(), nullable=True),
        sa.Column("webhook_secret_ref", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("npi", name="uq_practices_npi"),
    )

    op.create_table(
        "members",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("member_code", sa.Text(), nullable=False),
        sa.Column("full_name", sa.Text(), nullable=False),
        sa.Column("date_of_birth", sa.Date(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("user_id", name="uq_members_user_id"),
        sa.UniqueConstraint("member_code", name="uq_members_member_code"),
    )

    op.create_table(
        "provider_practice_links",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "practice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("practices.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("role_at_practice", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("TRUE")),
    )
    op.create_index(
        "idx_provider_practice_links_practice",
        "provider_practice_links",
        ["practice_id"],
    )

    op.create_table(
        "patient_practice_links",
        sa.Column(
            "member_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("members.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "practice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("practices.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("effective_from", sa.Date(), primary_key=True),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="chk_patient_practice_links_dates",
        ),
    )
    op.create_index(
        "idx_patient_practice_links_practice_member",
        "patient_practice_links",
        ["practice_id", "member_id"],
    )

    op.create_table(
        "clinician_patient_relationships",
        sa.Column(
            "clinician_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "member_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("members.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("effective_from", sa.Date(), primary_key=True),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.Column("relationship_type", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="chk_clinician_patient_dates",
        ),
    )
    op.create_index(
        "idx_clinician_patient_coi",
        "clinician_patient_relationships",
        ["clinician_user_id", "member_id"],
    )

    op.create_table(
        "coverage_policies",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "member_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("members.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("plan_code", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        sa.CheckConstraint(
            "status IN ('active', 'terminated', 'suspended')",
            name="chk_coverage_policies_status",
        ),
        sa.CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name="chk_coverage_policies_dates",
        ),
    )
    op.create_index(
        "idx_coverage_policies_member_lookup",
        "coverage_policies",
        ["member_id", "status", "effective_from", "effective_to"],
    )

    # -------------------------------------------------------------------------
    # 2. Core Prior Authorization, Procedures, Audit, Support, Idempotency & Outbox
    # -------------------------------------------------------------------------
    op.create_table(
        "prior_auth_requests",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("request_number", sa.Text(), nullable=False),
        sa.Column(
            "member_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("members.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "practice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("practices.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "coverage_policy_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("coverage_policies.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "submitted_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("diagnosis_code", sa.Text(), nullable=False),
        sa.Column("planned_date_of_service", sa.Date(), nullable=False),
        sa.Column("submission_timezone", sa.Text(), nullable=False),
        sa.Column("clinical_note", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'submitted'")),
        sa.Column(
            "assigned_reviewer_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "decided_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_summary", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("request_number", name="uq_prior_auth_requests_request_number"),
        sa.CheckConstraint(
            "clinical_note IS NULL OR char_length(clinical_note) <= 10000",
            name="chk_request_clinical_note_len",
        ),
        sa.CheckConstraint(
            "status IN ('submitted', 'in_review', 'approved', 'partially_approved', 'denied')",
            name="chk_request_status",
        ),
        sa.CheckConstraint("version >= 1", name="chk_request_version_positive"),
        # Safeguard 1 (Request): Non-null assignment, attribution & anti-self-review CHECKs
        sa.CheckConstraint(
            "(status = 'submitted' AND assigned_reviewer_id IS NULL AND assigned_at IS NULL) "
            "OR (status = 'in_review' AND assigned_reviewer_id IS NOT NULL "
            "AND assigned_at IS NOT NULL) "
            "OR (status IN ('approved', 'partially_approved', 'denied') "
            "AND assigned_reviewer_id IS NOT NULL AND assigned_at IS NOT NULL)",
            name="chk_request_assignment_consistency",
        ),
        sa.CheckConstraint(
            "(status IN ('submitted', 'in_review') "
            "AND decided_by_user_id IS NULL AND decided_at IS NULL) "
            "OR (status IN ('approved', 'partially_approved', 'denied') "
            "AND decided_by_user_id IS NOT NULL "
            "AND decided_at IS NOT NULL "
            "AND decided_by_user_id = assigned_reviewer_id)",
            name="chk_request_decision_attribution",
        ),
        sa.CheckConstraint(
            "assigned_reviewer_id IS DISTINCT FROM submitted_by_user_id "
            "AND decided_by_user_id IS DISTINCT FROM submitted_by_user_id",
            name="chk_request_reviewer_not_submitter",
        ),
    )
    op.create_index(
        "idx_pa_requests_queue",
        "prior_auth_requests",
        ["planned_date_of_service", "created_at", "id"],
        postgresql_where=sa.text("status = 'submitted' AND assigned_reviewer_id IS NULL"),
    )
    op.create_index(
        "idx_pa_requests_open_reviewer",
        "prior_auth_requests",
        ["assigned_reviewer_id", "assigned_at"],
        postgresql_where=sa.text("status = 'in_review'"),
    )
    op.create_index(
        "idx_pa_requests_practice_created",
        "prior_auth_requests",
        ["practice_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "idx_pa_requests_member_created",
        "prior_auth_requests",
        ["member_id", sa.text("created_at DESC")],
    )

    op.create_table(
        "prior_auth_procedures",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("line_number", sa.SmallInteger(), nullable=False),
        sa.Column("code_system", sa.Text(), nullable=False),
        sa.Column("procedure_code", sa.Text(), nullable=False),
        sa.Column("units", sa.Integer(), nullable=False),
        sa.Column("high_units_justification", sa.Text(), nullable=True),
        sa.Column(
            "high_units_flagged",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("FALSE"),
        ),
        sa.Column("decision", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("denial_reason_code", sa.Text(), nullable=True),
        sa.Column("denial_reason", sa.Text(), nullable=True),
        sa.Column("internal_reviewer_notes", sa.Text(), nullable=True),
        sa.Column(
            "decided_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("request_id", "line_number", name="uq_proc_request_line"),
        sa.UniqueConstraint(
            "request_id",
            "code_system",
            "procedure_code",
            name="uq_proc_request_code",
        ),
        sa.CheckConstraint("line_number >= 1", name="chk_proc_line_number"),
        sa.CheckConstraint("code_system IN ('CPT', 'HCPCS')", name="chk_proc_code_system"),
        sa.CheckConstraint("units >= 1 AND units <= 999", name="chk_proc_units_bounds"),
        sa.CheckConstraint(
            "high_units_justification IS NULL OR char_length(high_units_justification) <= 1000",
            name="chk_proc_high_units_justification_len",
        ),
        sa.CheckConstraint(
            "(units <= 30 AND high_units_flagged = FALSE) "
            "OR (units > 30 AND high_units_flagged = TRUE "
            "AND high_units_justification IS NOT NULL "
            "AND length(btrim(high_units_justification)) > 0)",
            name="chk_proc_high_units_override",
        ),
        sa.CheckConstraint(
            "decision IN ('pending', 'approved', 'denied')",
            name="chk_proc_decision",
        ),
        # Safeguard 1 (Procedure): Attribution & symmetric denial-reason CHECKs
        sa.CheckConstraint(
            "(decision = 'pending' AND decided_by_user_id IS NULL AND decided_at IS NULL) "
            "OR (decision IN ('approved', 'denied') "
            "AND decided_by_user_id IS NOT NULL AND decided_at IS NOT NULL)",
            name="chk_proc_decision_attribution",
        ),
        sa.CheckConstraint(
            "(decision = 'denied' AND denial_reason IS NOT NULL "
            "AND length(btrim(denial_reason)) > 0) "
            "OR (decision IN ('pending', 'approved') "
            "AND denial_reason IS NULL AND denial_reason_code IS NULL)",
            name="chk_proc_denial_reason_consistency",
        ),
    )

    op.create_table(
        "audit_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "event_uuid",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("correlation_id", sa.Text(), nullable=False),
        sa.Column(
            "actor_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("actor_role", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("previous_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("new_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.UniqueConstraint("event_uuid", name="uq_audit_events_event_uuid"),
        sa.CheckConstraint(
            "entity_type IN ('request_list', 'submission_attempt_list', 'audit_event_list') "
            "OR entity_id IS NOT NULL",
            name="chk_audit_events_entity_id",
        ),
    )
    op.create_index(
        "idx_audit_events_request_timeline",
        "audit_events",
        ["request_id", "occurred_at", "id"],
    )
    op.create_index(
        "idx_audit_events_actor_time",
        "audit_events",
        ["actor_user_id", sa.text("occurred_at DESC")],
    )
    op.create_index(
        "idx_audit_events_action_time",
        "audit_events",
        ["action", sa.text("occurred_at DESC")],
    )
    op.create_index(
        "idx_audit_events_correlation",
        "audit_events",
        ["correlation_id"],
    )
    op.create_index(
        "idx_audit_events_metadata_gin",
        "audit_events",
        ["metadata"],
        postgresql_using="gin",
        postgresql_ops={"metadata": "jsonb_path_ops"},
    )

    op.create_table(
        "submission_attempts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("correlation_id", sa.Text(), nullable=False),
        sa.Column(
            "practice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("practices.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "actor_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("member_id_attempted", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("planned_date_of_service", sa.Date(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("http_status", sa.SmallInteger(), nullable=False),
        sa.Column(
            "created_request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "error_summary",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "outcome IN ('accepted', 'rejected_malformed', 'rejected_validation', "
            "'rejected_authz', 'rejected_conflict', 'error_internal')",
            name="chk_submission_attempts_outcome",
        ),
        sa.CheckConstraint(
            "http_status >= 100 AND http_status <= 599",
            name="chk_submission_attempts_http_status",
        ),
    )
    # Explicitly NON-UNIQUE: partner retries reusing X-Request-ID must never trigger 500 errors.
    op.create_index(
        "idx_submission_attempts_correlation_id",
        "submission_attempts",
        ["correlation_id"],
        unique=False,
    )
    op.create_index(
        "idx_submission_attempts_practice_time",
        "submission_attempts",
        ["practice_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "idx_submission_attempts_actor_time",
        "submission_attempts",
        ["actor_user_id", sa.text("created_at DESC")],
    )

    op.create_table(
        "idempotency_keys",
        sa.Column(
            "practice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("practices.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("idempotency_key", sa.Text(), primary_key=True),
        sa.Column("request_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("expires_at > created_at", name="chk_idempotency_keys_expiry"),
    )

    op.create_table(
        "notification_outbox",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "request_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("prior_auth_requests.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "practice_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("practices.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("5")),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("last_http_status", sa.SmallInteger(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'delivered', 'dead_letter')",
            name="chk_outbox_status",
        ),
        sa.CheckConstraint(
            "attempt_count >= 0 AND max_attempts >= 1",
            name="chk_outbox_attempt_count",
        ),
    )
    op.create_index(
        "idx_outbox_pending",
        "notification_outbox",
        ["next_attempt_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "idx_outbox_request_id",
        "notification_outbox",
        ["request_id"],
    )

    # -------------------------------------------------------------------------
    # 3. Interlocking PostgreSQL Triggers (Safeguards 2, 3, 4 & 5 — Section 4.3)
    # -------------------------------------------------------------------------

    # Safeguard 2a: Final-decision & clinical-input immutability on prior_auth_requests
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_guard_prior_auth_request_update()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.status IN ('approved', 'partially_approved', 'denied') THEN
                RAISE EXCEPTION 'Prior authorization decision is final and immutable'
                    USING ERRCODE = 'check_violation';
            END IF;

            IF NEW.request_number IS DISTINCT FROM OLD.request_number
               OR NEW.member_id IS DISTINCT FROM OLD.member_id
               OR NEW.practice_id IS DISTINCT FROM OLD.practice_id
               OR NEW.coverage_policy_id IS DISTINCT FROM OLD.coverage_policy_id
               OR NEW.submitted_by_user_id IS DISTINCT FROM OLD.submitted_by_user_id
               OR NEW.diagnosis_code IS DISTINCT FROM OLD.diagnosis_code
               OR NEW.planned_date_of_service IS DISTINCT FROM OLD.planned_date_of_service
               OR NEW.submission_timezone IS DISTINCT FROM OLD.submission_timezone
               OR NEW.clinical_note IS DISTINCT FROM OLD.clinical_note
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION
                    'Submitted clinical and linkage fields on prior_auth_requests are immutable'
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_guard_prior_auth_request_update
            BEFORE UPDATE ON prior_auth_requests
            FOR EACH ROW
            EXECUTE FUNCTION fn_guard_prior_auth_request_update();
        """
    )

    # Safeguard 2b: Final-decision & submission-input immutability on prior_auth_procedures
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_guard_prior_auth_procedure_update()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.decision IN ('approved', 'denied') THEN
                RAISE EXCEPTION 'Prior authorization procedure decision is final and immutable'
                    USING ERRCODE = 'check_violation';
            END IF;

            IF NEW.request_id IS DISTINCT FROM OLD.request_id
               OR NEW.line_number IS DISTINCT FROM OLD.line_number
               OR NEW.code_system IS DISTINCT FROM OLD.code_system
               OR NEW.procedure_code IS DISTINCT FROM OLD.procedure_code
               OR NEW.units IS DISTINCT FROM OLD.units
               OR NEW.high_units_flagged IS DISTINCT FROM OLD.high_units_flagged
               OR NEW.high_units_justification IS DISTINCT FROM OLD.high_units_justification THEN
                RAISE EXCEPTION 'Submitted procedure fields on prior_auth_procedures are immutable'
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_guard_prior_auth_procedure_update
            BEFORE UPDATE ON prior_auth_procedures
            FOR EACH ROW
            EXECUTE FUNCTION fn_guard_prior_auth_procedure_update();
        """
    )

    # Safeguard 2c: Reject row deletion on prior_auth_requests & prior_auth_procedures
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_forbid_prior_auth_delete()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION '% records cannot be deleted', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END;
        $$;

        CREATE TRIGGER trg_forbid_prior_auth_request_delete
            BEFORE DELETE ON prior_auth_requests
            FOR EACH ROW
            EXECUTE FUNCTION fn_forbid_prior_auth_delete();

        CREATE TRIGGER trg_forbid_prior_auth_procedure_delete
            BEFORE DELETE ON prior_auth_procedures
            FOR EACH ROW
            EXECUTE FUNCTION fn_forbid_prior_auth_delete();
        """
    )

    # Safeguard 3: DB-enforced Conflict of Interest (COI) backstop on reviewer assignment/decision
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_check_reviewer_coi()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.assigned_reviewer_id IS NOT NULL THEN
                IF EXISTS (
                    SELECT 1
                    FROM clinician_patient_relationships cpr
                    WHERE cpr.clinician_user_id = NEW.assigned_reviewer_id
                      AND cpr.member_id = NEW.member_id
                ) THEN
                    RAISE EXCEPTION
                        'Conflict of interest: assigned reviewer treats this member'
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;

            IF NEW.decided_by_user_id IS NOT NULL THEN
                IF EXISTS (
                    SELECT 1
                    FROM clinician_patient_relationships cpr
                    WHERE cpr.clinician_user_id = NEW.decided_by_user_id
                      AND cpr.member_id = NEW.member_id
                ) THEN
                    RAISE EXCEPTION
                        'Conflict of interest: deciding reviewer treats this member'
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;

            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER trg_check_reviewer_coi
            BEFORE INSERT OR UPDATE OF assigned_reviewer_id, decided_by_user_id
            ON prior_auth_requests
            FOR EACH ROW
            EXECUTE FUNCTION fn_check_reviewer_coi();
        """
    )

    # Safeguard 4: Append-only immutability trigger on audit_events
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_forbid_audit_event_mutation()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'audit_events is append-only and immutable'
                USING ERRCODE = 'restrict_violation';
        END;
        $$;

        CREATE TRIGGER trg_forbid_audit_event_mutation
            BEFORE UPDATE OR DELETE ON audit_events
            FOR EACH ROW
            EXECUTE FUNCTION fn_forbid_audit_event_mutation();
        """
    )

    # Safeguard 5a: Deferred parent-to-child rollup & audit verification on prior_auth_requests
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_require_decision_audit()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_total_count INTEGER;
            v_pending_count INTEGER;
            v_approved_count INTEGER;
            v_denied_count INTEGER;
            v_mismatch_decider_count INTEGER;
            v_expected_status TEXT;
        BEGIN
            IF NEW.status NOT IN ('approved', 'partially_approved', 'denied') THEN
                RETURN NULL;
            END IF;

            SELECT
                COUNT(*),
                COUNT(*) FILTER (WHERE decision = 'pending'),
                COUNT(*) FILTER (WHERE decision = 'approved'),
                COUNT(*) FILTER (WHERE decision = 'denied'),
                COUNT(*) FILTER (WHERE decided_by_user_id IS DISTINCT FROM NEW.decided_by_user_id)
            INTO
                v_total_count,
                v_pending_count,
                v_approved_count,
                v_denied_count,
                v_mismatch_decider_count
            FROM prior_auth_procedures
            WHERE request_id = NEW.id;

            IF v_total_count < 1 THEN
                RAISE EXCEPTION
                    'Cannot finalize prior_auth_requests (%) without at least one procedure',
                    NEW.id
                    USING ERRCODE = 'check_violation';
            END IF;

            IF v_pending_count > 0 THEN
                RAISE EXCEPTION
                    'Cannot finalize prior_auth_requests (%) while % procedure(s) remain pending',
                    NEW.id, v_pending_count
                    USING ERRCODE = 'check_violation';
            END IF;

            IF v_mismatch_decider_count > 0 THEN
                RAISE EXCEPTION
                    'Procedure decided_by_user_id must match request (%) decided_by_user_id',
                    NEW.id
                    USING ERRCODE = 'check_violation';
            END IF;

            IF v_approved_count = v_total_count THEN
                v_expected_status := 'approved';
            ELSIF v_denied_count = v_total_count THEN
                v_expected_status := 'denied';
            ELSE
                v_expected_status := 'partially_approved';
            END IF;

            IF NEW.status <> v_expected_status THEN
                RAISE EXCEPTION
                    'Request status (%) does not match procedure rollup (%) for request (%)',
                    NEW.status, v_expected_status, NEW.id
                    USING ERRCODE = 'check_violation';
            END IF;

            IF NOT EXISTS (
                SELECT 1
                FROM audit_events ae
                WHERE ae.request_id = NEW.id
                  AND ae.action = 'request.decided'
                  AND ae.actor_user_id = NEW.decided_by_user_id
            ) THEN
                RAISE EXCEPTION
                    'Cannot finalize request (%) without a matching request.decided audit event',
                    NEW.id
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NULL;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_require_decision_audit
            AFTER INSERT OR UPDATE OF status
            ON prior_auth_requests
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW
            EXECUTE FUNCTION fn_require_decision_audit();
        """
    )

    # Safeguard 5b: Deferred child-to-parent consistency verification on prior_auth_procedures
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_proc_decision_parent_consistency()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_parent_status TEXT;
            v_parent_decided_by UUID;
        BEGIN
            SELECT status, decided_by_user_id
            INTO v_parent_status, v_parent_decided_by
            FROM prior_auth_requests
            WHERE id = NEW.request_id;

            IF NEW.decision IN ('approved', 'denied') THEN
                IF v_parent_status NOT IN ('approved', 'partially_approved', 'denied')
                   OR v_parent_decided_by IS DISTINCT FROM NEW.decided_by_user_id THEN
                    RAISE EXCEPTION
                        'Decided procedure (%) requires finalized parent (%) by same reviewer',
                        NEW.id, NEW.request_id
                        USING ERRCODE = 'check_violation';
                END IF;
            ELSIF NEW.decision = 'pending'
                  AND v_parent_status IN ('approved', 'partially_approved', 'denied') THEN
                RAISE EXCEPTION
                    'Cannot attach pending procedure (%) to finalized request (%)',
                    NEW.id, NEW.request_id
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NULL;
        END;
        $$;

        CREATE CONSTRAINT TRIGGER trg_proc_decision_parent_consistency
            AFTER INSERT OR UPDATE OF decision
            ON prior_auth_procedures
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW
            EXECUTE FUNCTION fn_proc_decision_parent_consistency();
        """
    )


def downgrade() -> None:
    # Drop triggers & trigger functions first
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_proc_decision_parent_consistency ON prior_auth_procedures;
        DROP FUNCTION IF EXISTS fn_proc_decision_parent_consistency();

        DROP TRIGGER IF EXISTS trg_require_decision_audit ON prior_auth_requests;
        DROP FUNCTION IF EXISTS fn_require_decision_audit();

        DROP TRIGGER IF EXISTS trg_forbid_audit_event_mutation ON audit_events;
        DROP FUNCTION IF EXISTS fn_forbid_audit_event_mutation();

        DROP TRIGGER IF EXISTS trg_check_reviewer_coi ON prior_auth_requests;
        DROP FUNCTION IF EXISTS fn_check_reviewer_coi();

        DROP TRIGGER IF EXISTS trg_forbid_prior_auth_procedure_delete ON prior_auth_procedures;
        DROP TRIGGER IF EXISTS trg_forbid_prior_auth_request_delete ON prior_auth_requests;
        DROP FUNCTION IF EXISTS fn_forbid_prior_auth_delete();

        DROP TRIGGER IF EXISTS trg_guard_prior_auth_procedure_update ON prior_auth_procedures;
        DROP FUNCTION IF EXISTS fn_guard_prior_auth_procedure_update();

        DROP TRIGGER IF EXISTS trg_guard_prior_auth_request_update ON prior_auth_requests;
        DROP FUNCTION IF EXISTS fn_guard_prior_auth_request_update();
        """
    )

    # Drop tables in reverse FK dependency order
    op.drop_table("notification_outbox")
    op.drop_table("idempotency_keys")
    op.drop_table("submission_attempts")
    op.drop_table("audit_events")
    op.drop_table("prior_auth_procedures")
    op.drop_table("prior_auth_requests")
    op.drop_table("coverage_policies")
    op.drop_table("clinician_patient_relationships")
    op.drop_table("patient_practice_links")
    op.drop_table("provider_practice_links")
    op.drop_table("members")
    op.drop_table("practices")
    op.drop_table("users")

    op.execute("DROP SEQUENCE IF EXISTS pa_request_number_seq;")
