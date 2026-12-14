"""Review follow-ups: served time zones, explicit separate orders, duplicate lookup index.

Revision ID: 0002_review_followups
Revises: 0001_initial_schema
Create Date: 2026-12-14 00:00:00.000000

* practices.additional_service_timezones (F2): the IANA zones, beyond the practice's own, where
  it actually performs procedures. A submission's service_timezone override must be one of these,
  so an office can no longer pick an arbitrary far-behind zone to slip a past date past the
  "date of service is not in the past" check.
* prior_auth_requests.distinct_order_reason (F1): set only when the office explicitly declares a
  request a genuinely separate order for a patient/date/procedure that already has an open or
  decided request. Immutable after submission, like the other clinical inputs.
* ix_prior_auth_requests_duplicate_lookup (F1): serves the default duplicate check.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_review_followups"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GUARD_FUNCTION_WITH_DISTINCT_ORDER = """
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
               OR NEW.distinct_order_reason IS DISTINCT FROM OLD.distinct_order_reason
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION
                    'Submitted clinical and linkage fields on prior_auth_requests are immutable'
                    USING ERRCODE = 'check_violation';
            END IF;

            RETURN NEW;
        END;
        $$;
"""

_GUARD_FUNCTION_ORIGINAL = """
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
"""


def upgrade() -> None:
    op.add_column(
        "practices",
        sa.Column(
            "additional_service_timezones",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )

    op.add_column(
        "prior_auth_requests",
        sa.Column("distinct_order_reason", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "chk_request_distinct_order_reason",
        "prior_auth_requests",
        "distinct_order_reason IS NULL "
        "OR (btrim(distinct_order_reason) <> '' AND char_length(distinct_order_reason) <= 1000)",
    )
    # Same trigger as 0001 plus distinct_order_reason in the immutable column list.
    op.execute(_GUARD_FUNCTION_WITH_DISTINCT_ORDER)

    op.create_index(
        "ix_prior_auth_requests_duplicate_lookup",
        "prior_auth_requests",
        ["practice_id", "member_id", "planned_date_of_service"],
    )


def downgrade() -> None:
    op.drop_index("ix_prior_auth_requests_duplicate_lookup", table_name="prior_auth_requests")
    op.execute(_GUARD_FUNCTION_ORIGINAL)
    op.drop_constraint("chk_request_distinct_order_reason", "prior_auth_requests", type_="check")
    op.drop_column("prior_auth_requests", "distinct_order_reason")
    op.drop_column("practices", "additional_service_timezones")
