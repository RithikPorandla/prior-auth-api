"""Adversarial raw-SQL database invariant proofs (DB-01 through DB-10) against PostgreSQL 16.

Every test executes raw SQL directly against real PostgreSQL 16 (bypassing FastAPI and
application services) to verify that CHECK constraints, ON DELETE RESTRICT foreign keys,
BEFORE UPDATE/DELETE immutability triggers, COI backstop triggers, and DEFERRABLE INITIALLY
DEFERRED parent/child/audit constraint triggers mathematically prevent compliance failures.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime

import psycopg.errors
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.seed import (
    SEED_MEMBER_IDS,
    SEED_POLICY_IDS,
    SEED_PRACTICE_IDS,
    SEED_USER_IDS,
)

# ---------------------------------------------------------------------------
# Raw-SQL fixture helpers (100% synthetic test data)
# ---------------------------------------------------------------------------


def _next_request_number(session: Session) -> str:
    seq_val: int = session.execute(text("SELECT nextval('pa_request_number_seq')")).scalar_one()
    return f"PA-2026-{seq_val:06d}"


def _insert_raw_request(
    session: Session,
    *,
    member_alias: str = "member-dave",
    practice_alias: str = "practice-hawaii",
    policy_alias: str = "policy-dave-active",
    submitted_by_alias: str = "provider-hawaii",
    status: str = "submitted",
    assigned_reviewer_alias: str | None = None,
    decided_by_alias: str | None = None,
    diagnosis_code: str = "M54.5",
    planned_dos: date = date(2026, 12, 15),
    submission_timezone: str = "Pacific/Honolulu",
    clinical_note: str | None = "Synthetic raw-SQL clinical note.",
) -> uuid.UUID:
    """Insert a prior_auth_requests row via raw SQL and return its UUID."""
    req_id = uuid.uuid4()
    assigned_id = SEED_USER_IDS[assigned_reviewer_alias] if assigned_reviewer_alias else None
    decided_id = SEED_USER_IDS[decided_by_alias] if decided_by_alias else None
    now_utc = datetime.now(UTC)

    session.execute(
        text(
            """
            INSERT INTO prior_auth_requests (
                id,
                request_number,
                member_id,
                practice_id,
                coverage_policy_id,
                submitted_by_user_id,
                diagnosis_code,
                planned_date_of_service,
                submission_timezone,
                clinical_note,
                status,
                assigned_reviewer_id,
                assigned_at,
                decided_by_user_id,
                decided_at
            ) VALUES (
                :id,
                :request_number,
                :member_id,
                :practice_id,
                :coverage_policy_id,
                :submitted_by_user_id,
                :diagnosis_code,
                :planned_date_of_service,
                :submission_timezone,
                :clinical_note,
                :status,
                :assigned_reviewer_id,
                :assigned_at,
                :decided_by_user_id,
                :decided_at
            )
            """
        ),
        {
            "id": req_id,
            "request_number": _next_request_number(session),
            "member_id": SEED_MEMBER_IDS[member_alias],
            "practice_id": SEED_PRACTICE_IDS[practice_alias],
            "coverage_policy_id": SEED_POLICY_IDS[policy_alias],
            "submitted_by_user_id": SEED_USER_IDS[submitted_by_alias],
            "diagnosis_code": diagnosis_code,
            "planned_date_of_service": planned_dos,
            "submission_timezone": submission_timezone,
            "clinical_note": clinical_note,
            "status": status,
            "assigned_reviewer_id": assigned_id,
            "assigned_at": now_utc if assigned_id is not None else None,
            "decided_by_user_id": decided_id,
            "decided_at": now_utc if decided_id is not None else None,
        },
    )
    return req_id


def _insert_raw_procedure(
    session: Session,
    *,
    request_id: uuid.UUID,
    line_number: int = 1,
    code_system: str = "CPT",
    procedure_code: str = "99213",
    units: int = 1,
    high_units_flagged: bool = False,
    high_units_justification: str | None = None,
    decision: str = "pending",
    denial_reason_code: str | None = None,
    denial_reason: str | None = None,
    internal_reviewer_notes: str | None = None,
    decided_by_alias: str | None = None,
) -> uuid.UUID:
    """Insert a prior_auth_procedures row via raw SQL and return its UUID."""
    proc_id = uuid.uuid4()
    decided_id = SEED_USER_IDS[decided_by_alias] if decided_by_alias else None
    now_utc = datetime.now(UTC)

    session.execute(
        text(
            """
            INSERT INTO prior_auth_procedures (
                id,
                request_id,
                line_number,
                code_system,
                procedure_code,
                units,
                high_units_flagged,
                high_units_justification,
                decision,
                denial_reason_code,
                denial_reason,
                internal_reviewer_notes,
                decided_by_user_id,
                decided_at
            ) VALUES (
                :id,
                :request_id,
                :line_number,
                :code_system,
                :procedure_code,
                :units,
                :high_units_flagged,
                :high_units_justification,
                :decision,
                :denial_reason_code,
                :denial_reason,
                :internal_reviewer_notes,
                :decided_by_user_id,
                :decided_at
            )
            """
        ),
        {
            "id": proc_id,
            "request_id": request_id,
            "line_number": line_number,
            "code_system": code_system,
            "procedure_code": procedure_code,
            "units": units,
            "high_units_flagged": high_units_flagged,
            "high_units_justification": high_units_justification,
            "decision": decision,
            "denial_reason_code": denial_reason_code,
            "denial_reason": denial_reason,
            "internal_reviewer_notes": internal_reviewer_notes,
            "decided_by_user_id": decided_id,
            "decided_at": now_utc if decided_id is not None else None,
        },
    )
    return proc_id


def _insert_raw_audit_event(
    session: Session,
    *,
    actor_alias: str,
    actor_role: str = "reviewer",
    action: str = "request.decided",
    entity_type: str = "prior_auth_request",
    entity_id: uuid.UUID | None,
    request_id: uuid.UUID | None,
    correlation_id: str = "corr-db-invariant-test",
    metadata: dict[str, object] | None = None,
) -> int:
    """Insert an audit_events row via raw SQL and return its generated BIGINT id."""
    audit_id: int = session.execute(
        text(
            """
            INSERT INTO audit_events (
                correlation_id,
                actor_user_id,
                actor_role,
                action,
                entity_type,
                entity_id,
                request_id,
                metadata
            ) VALUES (
                :correlation_id,
                :actor_user_id,
                :actor_role,
                :action,
                :entity_type,
                :entity_id,
                :request_id,
                CAST(:metadata AS jsonb)
            )
            RETURNING id
            """
        ),
        {
            "correlation_id": correlation_id,
            "actor_user_id": SEED_USER_IDS[actor_alias],
            "actor_role": actor_role,
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "request_id": request_id,
            "metadata": json.dumps(metadata or {}),
        },
    ).scalar_one()
    return int(audit_id)


def _seed_in_review_request(
    session: Session,
    *,
    reviewer_alias: str = "reviewer-nurse",
    procedure_codes: tuple[str, ...] = ("99213",),
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """Create and commit an `in_review` request with pending procedures."""
    req_id = _insert_raw_request(
        session,
        status="in_review",
        assigned_reviewer_alias=reviewer_alias,
    )
    proc_ids = [
        _insert_raw_procedure(
            session,
            request_id=req_id,
            line_number=idx,
            procedure_code=code,
        )
        for idx, code in enumerate(procedure_codes, start=1)
    ]
    session.commit()
    return req_id, proc_ids


def _seed_finalized_request(
    session: Session,
    *,
    reviewer_alias: str = "reviewer-nurse",
    outcomes: tuple[tuple[str, str | None], ...] = (("approved", None),),
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """Create and commit a valid finalized request with matching rollup and audit event."""
    codes = tuple(f"9921{i + 1}" for i in range(len(outcomes)))
    req_id, proc_ids = _seed_in_review_request(
        session,
        reviewer_alias=reviewer_alias,
        procedure_codes=codes,
    )
    reviewer_id = SEED_USER_IDS[reviewer_alias]

    decisions = [d for d, _ in outcomes]
    if all(d == "approved" for d in decisions):
        rollup_status = "approved"
    elif all(d == "denied" for d in decisions):
        rollup_status = "denied"
    else:
        rollup_status = "partially_approved"

    for proc_id, (decision, denial_reason) in zip(proc_ids, outcomes, strict=True):
        session.execute(
            text(
                """
                UPDATE prior_auth_procedures
                SET decision = :decision,
                    denial_reason = :denial_reason,
                    decided_by_user_id = :reviewer_id,
                    decided_at = now()
                WHERE id = :proc_id
                """
            ),
            {
                "decision": decision,
                "denial_reason": denial_reason,
                "reviewer_id": reviewer_id,
                "proc_id": proc_id,
            },
        )

    session.execute(
        text(
            """
            UPDATE prior_auth_requests
            SET status = :status,
                decided_by_user_id = :reviewer_id,
                decided_at = now()
            WHERE id = :req_id
            """
        ),
        {
            "status": rollup_status,
            "reviewer_id": reviewer_id,
            "req_id": req_id,
        },
    )
    _insert_raw_audit_event(
        session,
        actor_alias=reviewer_alias,
        action="request.decided",
        entity_type="prior_auth_request",
        entity_id=req_id,
        request_id=req_id,
    )
    session.commit()
    return req_id, proc_ids


def _assert_pg_error(
    exc_info: pytest.ExceptionInfo[IntegrityError],
    expected_pg_error: type[psycopg.errors.Error],
    *,
    constraint_name: str | None = None,
    message_substring: str | None = None,
) -> None:
    """Assert that SQLAlchemy's IntegrityError wraps the exact psycopg error & constraint."""
    orig = exc_info.value.orig
    assert isinstance(orig, expected_pg_error), (
        f"Expected {expected_pg_error.__name__}, got {type(orig).__name__}: {orig}"
    )
    if constraint_name is not None:
        assert orig.diag.constraint_name == constraint_name, (
            f"Expected constraint {constraint_name!r}, got {orig.diag.constraint_name!r}"
        )
    if message_substring is not None:
        assert message_substring.lower() in str(orig).lower(), (
            f"Expected {message_substring!r} in PostgreSQL error message: {orig}"
        )


# ---------------------------------------------------------------------------
# DB-01: No Orphan Approvals (Request Level)
# ---------------------------------------------------------------------------


class TestDB01RequestAttributionChecks:
    """DB-01: PostgreSQL CHECK constraints forbid terminal requests without approver attribution."""

    @pytest.mark.parametrize("terminal_status", ["approved", "partially_approved", "denied"])
    def test_terminal_request_with_null_decided_by_raises_check_violation(
        self,
        db_session: Session,
        terminal_status: str,
    ) -> None:
        req_id, _ = _seed_in_review_request(db_session)

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = :status,
                        decided_by_user_id = NULL,
                        decided_at = now()
                    WHERE id = :req_id
                    """
                ),
                {"status": terminal_status, "req_id": req_id},
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_request_decision_attribution",
        )
        db_session.rollback()

    def test_terminal_request_with_null_decided_at_raises_check_violation(
        self,
        db_session: Session,
    ) -> None:
        req_id, _ = _seed_in_review_request(db_session)

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = 'approved',
                        decided_by_user_id = :reviewer_id,
                        decided_at = NULL
                    WHERE id = :req_id
                    """
                ),
                {"reviewer_id": SEED_USER_IDS["reviewer-nurse"], "req_id": req_id},
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_request_decision_attribution",
        )
        db_session.rollback()

    def test_terminal_request_decider_must_match_assigned_reviewer(
        self,
        db_session: Session,
    ) -> None:
        req_id, _ = _seed_in_review_request(db_session, reviewer_alias="reviewer-nurse")

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = 'approved',
                        decided_by_user_id = :other_reviewer_id,
                        decided_at = now()
                    WHERE id = :req_id
                    """
                ),
                {"other_reviewer_id": SEED_USER_IDS["reviewer-dr-chen"], "req_id": req_id},
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_request_decision_attribution",
        )
        db_session.rollback()

    def test_in_review_request_with_null_assigned_reviewer_raises_check_violation(
        self,
        db_session: Session,
    ) -> None:
        req_id = _insert_raw_request(db_session, status="submitted")
        db_session.commit()

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = 'in_review',
                        assigned_reviewer_id = NULL,
                        assigned_at = NULL
                    WHERE id = :req_id
                    """
                ),
                {"req_id": req_id},
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_request_assignment_consistency",
        )
        db_session.rollback()


# ---------------------------------------------------------------------------
# DB-02: No Orphan Approvals (Procedure Level)
# ---------------------------------------------------------------------------


class TestDB02ProcedureAttributionChecks:
    """DB-02: PostgreSQL CHECK constraints forbid decided procedures lacking attribution."""

    def test_approved_procedure_with_null_decided_by_raises_check_violation(
        self,
        db_session: Session,
    ) -> None:
        _, proc_ids = _seed_in_review_request(db_session)

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = 'approved',
                        decided_by_user_id = NULL,
                        decided_at = now()
                    WHERE id = :proc_id
                    """
                ),
                {"proc_id": proc_ids[0]},
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_proc_decision_attribution",
        )
        db_session.rollback()

    def test_approved_procedure_with_null_decided_at_raises_check_violation(
        self,
        db_session: Session,
    ) -> None:
        _, proc_ids = _seed_in_review_request(db_session)

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = 'approved',
                        decided_by_user_id = :reviewer_id,
                        decided_at = NULL
                    WHERE id = :proc_id
                    """
                ),
                {"reviewer_id": SEED_USER_IDS["reviewer-nurse"], "proc_id": proc_ids[0]},
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_proc_decision_attribution",
        )
        db_session.rollback()

    def test_denied_procedure_with_null_decided_by_or_decided_at_raises_check_violation(
        self,
        db_session: Session,
    ) -> None:
        _, proc_ids = _seed_in_review_request(db_session)

        with pytest.raises(IntegrityError) as exc_info_user:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = 'denied',
                        denial_reason = 'Does not meet clinical necessity criteria.',
                        decided_by_user_id = NULL,
                        decided_at = now()
                    WHERE id = :proc_id
                    """
                ),
                {"proc_id": proc_ids[0]},
            )
        _assert_pg_error(
            exc_info_user,
            psycopg.errors.CheckViolation,
            constraint_name="chk_proc_decision_attribution",
        )
        db_session.rollback()

        with pytest.raises(IntegrityError) as exc_info_ts:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = 'denied',
                        denial_reason = 'Does not meet clinical necessity criteria.',
                        decided_by_user_id = :reviewer_id,
                        decided_at = NULL
                    WHERE id = :proc_id
                    """
                ),
                {"reviewer_id": SEED_USER_IDS["reviewer-nurse"], "proc_id": proc_ids[0]},
            )
        _assert_pg_error(
            exc_info_ts,
            psycopg.errors.CheckViolation,
            constraint_name="chk_proc_decision_attribution",
        )
        db_session.rollback()


# ---------------------------------------------------------------------------
# DB-03: Symmetric Denial-Reason Checks
# ---------------------------------------------------------------------------


class TestDB03DenialReasonSymmetry:
    """DB-03: Denied procedures require non-blank reason; non-denied must have NULL reason/code."""

    @pytest.mark.parametrize("bad_reason", [None, "", "   "])
    def test_denied_procedure_with_missing_or_blank_reason_raises_check_violation(
        self,
        db_session: Session,
        bad_reason: str | None,
    ) -> None:
        _, proc_ids = _seed_in_review_request(db_session)

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = 'denied',
                        denial_reason = :reason,
                        decided_by_user_id = :reviewer_id,
                        decided_at = now()
                    WHERE id = :proc_id
                    """
                ),
                {
                    "reason": bad_reason,
                    "reviewer_id": SEED_USER_IDS["reviewer-nurse"],
                    "proc_id": proc_ids[0],
                },
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_proc_denial_reason_consistency",
        )
        db_session.rollback()

    def test_approved_procedure_with_denial_reason_raises_check_violation(
        self,
        db_session: Session,
    ) -> None:
        _, proc_ids = _seed_in_review_request(db_session)

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = 'approved',
                        denial_reason = 'unexpected',
                        decided_by_user_id = :reviewer_id,
                        decided_at = now()
                    WHERE id = :proc_id
                    """
                ),
                {"reviewer_id": SEED_USER_IDS["reviewer-nurse"], "proc_id": proc_ids[0]},
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_proc_denial_reason_consistency",
        )
        db_session.rollback()

    def test_approved_procedure_with_denial_reason_code_raises_check_violation(
        self,
        db_session: Session,
    ) -> None:
        _, proc_ids = _seed_in_review_request(db_session)

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = 'approved',
                        denial_reason = NULL,
                        denial_reason_code = 'NOT_MEDICALLY_NECESSARY',
                        decided_by_user_id = :reviewer_id,
                        decided_at = now()
                    WHERE id = :proc_id
                    """
                ),
                {"reviewer_id": SEED_USER_IDS["reviewer-nurse"], "proc_id": proc_ids[0]},
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_proc_denial_reason_consistency",
        )
        db_session.rollback()

    def test_pending_procedure_with_stale_denial_fields_raises_check_violation(
        self,
        db_session: Session,
    ) -> None:
        _, proc_ids = _seed_in_review_request(db_session)

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET denial_reason_code = 'EXPERIMENTAL'
                    WHERE id = :proc_id
                    """
                ),
                {"proc_id": proc_ids[0]},
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_proc_denial_reason_consistency",
        )
        db_session.rollback()


# ---------------------------------------------------------------------------
# DB-04: Append-Only Audit Ledger Immutability
# ---------------------------------------------------------------------------


class TestDB04AuditEventsAppendOnly:
    """DB-04: Raw SQL UPDATE and DELETE on audit_events are rejected by DB trigger."""

    def test_update_and_delete_on_audit_events_are_blocked(
        self,
        db_session: Session,
    ) -> None:
        req_id = _insert_raw_request(db_session)
        audit_id = _insert_raw_audit_event(
            db_session,
            actor_alias="provider-hawaii",
            actor_role="provider_staff",
            action="request.submitted",
            entity_type="prior_auth_request",
            entity_id=req_id,
            request_id=req_id,
        )
        db_session.commit()

        with pytest.raises(IntegrityError) as exc_update:
            db_session.execute(
                text("UPDATE audit_events SET action = 'tampered' WHERE id = :audit_id"),
                {"audit_id": audit_id},
            )
        _assert_pg_error(
            exc_update,
            psycopg.errors.RestrictViolation,
            message_substring="audit_events is append-only and immutable",
        )
        db_session.rollback()

        with pytest.raises(IntegrityError) as exc_delete:
            db_session.execute(
                text("DELETE FROM audit_events WHERE id = :audit_id"),
                {"audit_id": audit_id},
            )
        _assert_pg_error(
            exc_delete,
            psycopg.errors.RestrictViolation,
            message_substring="audit_events is append-only and immutable",
        )
        db_session.rollback()

        persisted_action: str = db_session.execute(
            text("SELECT action FROM audit_events WHERE id = :audit_id"),
            {"audit_id": audit_id},
        ).scalar_one()
        assert persisted_action == "request.submitted"


# ---------------------------------------------------------------------------
# DB-05: Finality, No-Delete & Clinical Input Immutability Triggers
# ---------------------------------------------------------------------------


class TestDB05ImmutabilityTriggers:
    """DB-05: Decided rows cannot be mutated/deleted; clinical inputs are immutable post-submit."""

    def test_decided_request_and_procedure_cannot_be_updated_or_deleted(
        self,
        db_session: Session,
    ) -> None:
        req_id, proc_ids = _seed_finalized_request(db_session)

        # UPDATE finalized request status
        with pytest.raises(IntegrityError) as exc_req_upd:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = 'denied', decision_summary = 'Retroactive tampering'
                    WHERE id = :req_id
                    """
                ),
                {"req_id": req_id},
            )
        _assert_pg_error(
            exc_req_upd,
            psycopg.errors.CheckViolation,
            message_substring="Prior authorization decision is final and immutable",
        )
        db_session.rollback()

        # DELETE finalized request
        with pytest.raises(IntegrityError) as exc_req_del:
            db_session.execute(
                text("DELETE FROM prior_auth_requests WHERE id = :req_id"),
                {"req_id": req_id},
            )
        _assert_pg_error(
            exc_req_del,
            psycopg.errors.RestrictViolation,
            message_substring="prior_auth_requests records cannot be deleted",
        )
        db_session.rollback()

        # UPDATE finalized procedure
        with pytest.raises(IntegrityError) as exc_proc_upd:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = 'denied',
                        denial_reason = 'Attempted reversal after approval'
                    WHERE id = :proc_id
                    """
                ),
                {"proc_id": proc_ids[0]},
            )
        _assert_pg_error(
            exc_proc_upd,
            psycopg.errors.CheckViolation,
            message_substring="Prior authorization procedure decision is final and immutable",
        )
        db_session.rollback()

        # DELETE finalized procedure
        with pytest.raises(IntegrityError) as exc_proc_del:
            db_session.execute(
                text("DELETE FROM prior_auth_procedures WHERE id = :proc_id"),
                {"proc_id": proc_ids[0]},
            )
        _assert_pg_error(
            exc_proc_del,
            psycopg.errors.RestrictViolation,
            message_substring="prior_auth_procedures records cannot be deleted",
        )
        db_session.rollback()

    def test_post_submission_clinical_inputs_are_immutable_even_while_open(
        self,
        db_session: Session,
    ) -> None:
        req_id = _insert_raw_request(db_session, status="submitted")
        proc_id = _insert_raw_procedure(
            db_session,
            request_id=req_id,
            procedure_code="J1745",
            code_system="HCPCS",
            units=45,
            high_units_flagged=True,
            high_units_justification="Weight-based infusion protocol per oncology plan.",
        )
        db_session.commit()

        # Immutable request clinical/linkage inputs
        for column_sql, params in (
            (
                "clinical_note = :val",
                {"val": "Modified clinical note after submission", "id": req_id},
            ),
            ("diagnosis_code = :val", {"val": "J06.9", "id": req_id}),
            (
                "planned_date_of_service = planned_date_of_service + INTERVAL '1 day'",
                {"id": req_id},
            ),
        ):
            with pytest.raises(IntegrityError) as exc_info:
                db_session.execute(
                    text(f"UPDATE prior_auth_requests SET {column_sql} WHERE id = :id"),
                    params,
                )
            _assert_pg_error(
                exc_info,
                psycopg.errors.CheckViolation,
                message_substring="Submitted clinical and linkage fields",
            )
            db_session.rollback()

        # Immutable procedure clinical inputs
        for column_sql, params in (
            ("procedure_code = :val", {"val": "J1746", "id": proc_id}),
            ("units = :val", {"val": 50, "id": proc_id}),
            (
                "high_units_justification = :val",
                {"val": "Altered justification text", "id": proc_id},
            ),
        ):
            with pytest.raises(IntegrityError) as exc_info:
                db_session.execute(
                    text(f"UPDATE prior_auth_procedures SET {column_sql} WHERE id = :id"),
                    params,
                )
            _assert_pg_error(
                exc_info,
                psycopg.errors.CheckViolation,
                message_substring="Submitted procedure fields",
            )
            db_session.rollback()

        # Even open submitted requests/procedures cannot be deleted
        with pytest.raises(IntegrityError) as exc_open_del:
            db_session.execute(
                text("DELETE FROM prior_auth_procedures WHERE id = :id"),
                {"id": proc_id},
            )
        _assert_pg_error(
            exc_open_del,
            psycopg.errors.RestrictViolation,
            message_substring="prior_auth_procedures records cannot be deleted",
        )
        db_session.rollback()


# ---------------------------------------------------------------------------
# DB-06: Approver Referential Integrity (ON DELETE RESTRICT)
# ---------------------------------------------------------------------------


class TestDB06ApproverReferentialIntegrity:
    """DB-06: Deleting a user who approved a request is blocked by ON DELETE RESTRICT."""

    def test_delete_approver_user_raises_foreign_key_violation(
        self,
        db_session: Session,
    ) -> None:
        req_id, _ = _seed_finalized_request(db_session, reviewer_alias="reviewer-nurse")
        approver_id = SEED_USER_IDS["reviewer-nurse"]

        with pytest.raises(IntegrityError) as exc_info:
            db_session.execute(
                text("DELETE FROM users WHERE id = :approver_id"),
                {"approver_id": approver_id},
            )
        _assert_pg_error(exc_info, psycopg.errors.ForeignKeyViolation)
        db_session.rollback()

        # Approver and request attribution remain intact
        decided_by: uuid.UUID | None = db_session.execute(
            text("SELECT decided_by_user_id FROM prior_auth_requests WHERE id = :req_id"),
            {"req_id": req_id},
        ).scalar_one()
        assert decided_by == approver_id


# ---------------------------------------------------------------------------
# DB-07: Atomic Multi-Statement Rollback Proof
# ---------------------------------------------------------------------------


class TestDB07AtomicDecisionRollback:
    """DB-07: Failure mid-decision rolls back parent, procedures, audit, and outbox atomically."""

    def test_simulated_failure_before_commit_rolls_back_all_tables(
        self,
        session_factory: sessionmaker[Session],
    ) -> None:
        with session_factory() as setup_session:
            req_id, proc_ids = _seed_in_review_request(
                setup_session,
                reviewer_alias="reviewer-nurse",
                procedure_codes=("99213", "73721"),
            )

        reviewer_id = SEED_USER_IDS["reviewer-nurse"]

        # Simulate a multi-statement decision transaction that fails on the outbox write
        # right before COMMIT (using an invalid outbox status CHECK failure).
        with session_factory() as tx_session:
            for proc_id in proc_ids:
                tx_session.execute(
                    text(
                        """
                        UPDATE prior_auth_procedures
                        SET decision = 'approved',
                            decided_by_user_id = :reviewer_id,
                            decided_at = now()
                        WHERE id = :proc_id
                        """
                    ),
                    {"reviewer_id": reviewer_id, "proc_id": proc_id},
                )

            tx_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = 'approved',
                        decided_by_user_id = :reviewer_id,
                        decided_at = now()
                    WHERE id = :req_id
                    """
                ),
                {"reviewer_id": reviewer_id, "req_id": req_id},
            )

            _insert_raw_audit_event(
                tx_session,
                actor_alias="reviewer-nurse",
                action="request.decided",
                entity_type="prior_auth_request",
                entity_id=req_id,
                request_id=req_id,
            )

            with pytest.raises(IntegrityError) as exc_outbox:
                tx_session.execute(
                    text(
                        """
                        INSERT INTO notification_outbox (
                            request_id,
                            practice_id,
                            event_type,
                            payload,
                            status
                        ) VALUES (
                            :req_id,
                            :practice_id,
                            'prior_auth.decided',
                            '{"status": "approved"}'::jsonb,
                            'invalid_simulated_failure'
                        )
                        """
                    ),
                    {
                        "req_id": req_id,
                        "practice_id": SEED_PRACTICE_IDS["practice-hawaii"],
                    },
                )
            _assert_pg_error(
                exc_outbox,
                psycopg.errors.CheckViolation,
                constraint_name="chk_outbox_status",
            )
            tx_session.rollback()

        # Verify on a fresh independent connection that ZERO partial mutations persisted
        with session_factory() as verify_session:
            req_row = (
                verify_session.execute(
                    text(
                        """
                        SELECT status, decided_by_user_id, decided_at
                        FROM prior_auth_requests
                        WHERE id = :req_id
                        """
                    ),
                    {"req_id": req_id},
                )
                .mappings()
                .one()
            )
            assert req_row["status"] == "in_review"
            assert req_row["decided_by_user_id"] is None
            assert req_row["decided_at"] is None

            proc_rows = (
                verify_session.execute(
                    text(
                        """
                        SELECT decision, decided_by_user_id, decided_at
                        FROM prior_auth_procedures
                        WHERE request_id = :req_id
                        ORDER BY line_number
                        """
                    ),
                    {"req_id": req_id},
                )
                .mappings()
                .all()
            )
            assert len(proc_rows) == 2
            for row in proc_rows:
                assert row["decision"] == "pending"
                assert row["decided_by_user_id"] is None
                assert row["decided_at"] is None

            audit_count: int = verify_session.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM audit_events
                    WHERE request_id = :req_id AND action = 'request.decided'
                    """
                ),
                {"req_id": req_id},
            ).scalar_one()
            assert audit_count == 0

            outbox_count: int = verify_session.execute(
                text("SELECT COUNT(*) FROM notification_outbox WHERE request_id = :req_id"),
                {"req_id": req_id},
            ).scalar_one()
            assert outbox_count == 0


# ---------------------------------------------------------------------------
# DB-08: audit_events entity_id Constraint & GIN JSONB Containment Query
# ---------------------------------------------------------------------------


class TestDB08AuditEntityIdAndGinIndex:
    """DB-08: Single-record audit events require entity_id; list types permit NULL + GIN query."""

    @pytest.mark.parametrize(
        "single_entity_type",
        ["prior_auth_request", "prior_auth_procedure", "submission_attempt"],
    )
    def test_single_record_entity_type_with_null_entity_id_raises_check_violation(
        self,
        db_session: Session,
        single_entity_type: str,
    ) -> None:
        with pytest.raises(IntegrityError) as exc_info:
            _insert_raw_audit_event(
                db_session,
                actor_alias="ops-admin",
                actor_role="ops_admin",
                action="request.viewed",
                entity_type=single_entity_type,
                entity_id=None,
                request_id=None,
            )
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            constraint_name="chk_audit_events_entity_id",
        )
        db_session.rollback()

    @pytest.mark.parametrize(
        "list_entity_type",
        ["request_list", "submission_attempt_list", "audit_event_list"],
    )
    def test_list_entity_types_permit_null_entity_id(
        self,
        db_session: Session,
        list_entity_type: str,
    ) -> None:
        audit_id = _insert_raw_audit_event(
            db_session,
            actor_alias="ops-admin",
            actor_role="ops_admin",
            action=f"{list_entity_type}.viewed",
            entity_type=list_entity_type,
            entity_id=None,
            request_id=None,
            metadata={"result_count": 0},
        )
        db_session.commit()

        row = (
            db_session.execute(
                text("SELECT entity_type, entity_id FROM audit_events WHERE id = :audit_id"),
                {"audit_id": audit_id},
            )
            .mappings()
            .one()
        )
        assert row["entity_type"] == list_entity_type
        assert row["entity_id"] is None

    def test_gin_jsonb_path_ops_index_exists_and_supports_containment_queries(
        self,
        db_session: Session,
    ) -> None:
        # Confirm idx_audit_events_metadata_gin definition in pg_indexes
        index_def: str = db_session.execute(
            text(
                """
                SELECT indexdef
                FROM pg_indexes
                WHERE tablename = 'audit_events'
                  AND indexname = 'idx_audit_events_metadata_gin'
                """
            )
        ).scalar_one()
        assert "USING gin" in index_def
        assert "jsonb_path_ops" in index_def

        target_req_id = str(uuid.uuid4())
        other_req_id = str(uuid.uuid4())

        matching_id = _insert_raw_audit_event(
            db_session,
            actor_alias="ops-admin",
            actor_role="ops_admin",
            action="request.list_viewed",
            entity_type="request_list",
            entity_id=None,
            request_id=None,
            metadata={"returned_request_ids": [target_req_id, other_req_id], "result_count": 2},
        )
        _insert_raw_audit_event(
            db_session,
            actor_alias="ops-admin",
            actor_role="ops_admin",
            action="request.list_viewed",
            entity_type="request_list",
            entity_id=None,
            request_id=None,
            metadata={"returned_request_ids": [other_req_id], "result_count": 1},
        )
        db_session.commit()

        needle = json.dumps({"returned_request_ids": [target_req_id]})
        matched_ids: list[int] = list(
            db_session.execute(
                text(
                    """
                    SELECT id
                    FROM audit_events
                    WHERE metadata @> CAST(:needle AS jsonb)
                    """
                ),
                {"needle": needle},
            )
            .scalars()
            .all()
        )
        assert matched_ids == [matching_id]

        # Verify PostgreSQL planner can use idx_audit_events_metadata_gin for @> containment
        db_session.execute(text("SET LOCAL enable_seqscan = off"))
        plan_lines: list[str] = list(
            db_session.execute(
                text(
                    """
                    EXPLAIN
                    SELECT id
                    FROM audit_events
                    WHERE metadata @> CAST(:needle AS jsonb)
                    """
                ),
                {"needle": needle},
            )
            .scalars()
            .all()
        )
        plan_text = "\n".join(plan_lines)
        assert "idx_audit_events_metadata_gin" in plan_text
        db_session.rollback()


# ---------------------------------------------------------------------------
# DB-09: Bidirectional Deferred Constraint Triggers at COMMIT
# ---------------------------------------------------------------------------


class TestDB09DeferredDecisionAndRollupTriggers:
    """DB-09: trg_require_decision_audit + trg_proc_decision_parent_consistency at COMMIT."""

    @pytest.mark.parametrize(
        ("terminal_status", "proc_outcomes"),
        [
            ("approved", (("approved", None),)),
            ("denied", (("denied", "Not medically necessary."),)),
            ("partially_approved", (("approved", None), ("denied", "Exceeds policy benefit."))),
        ],
    )
    def test_update_parent_terminal_without_audit_event_fails_at_commit(
        self,
        db_session: Session,
        terminal_status: str,
        proc_outcomes: tuple[tuple[str, str | None], ...],
    ) -> None:
        codes = tuple(f"9921{i + 1}" for i in range(len(proc_outcomes)))
        req_id, proc_ids = _seed_in_review_request(db_session, procedure_codes=codes)
        reviewer_id = SEED_USER_IDS["reviewer-nurse"]

        for proc_id, (decision, reason) in zip(proc_ids, proc_outcomes, strict=True):
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = :decision,
                        denial_reason = :reason,
                        decided_by_user_id = :reviewer_id,
                        decided_at = now()
                    WHERE id = :proc_id
                    """
                ),
                {
                    "decision": decision,
                    "reason": reason,
                    "reviewer_id": reviewer_id,
                    "proc_id": proc_id,
                },
            )

        # Statements succeed before COMMIT because constraint trigger is INITIALLY DEFERRED.
        db_session.execute(
            text(
                """
                UPDATE prior_auth_requests
                SET status = :status,
                    decided_by_user_id = :reviewer_id,
                    decided_at = now()
                WHERE id = :req_id
                """
            ),
            {"status": terminal_status, "reviewer_id": reviewer_id, "req_id": req_id},
        )

        with pytest.raises(IntegrityError) as exc_info:
            db_session.commit()
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            message_substring="without a matching request.decided audit event",
        )
        db_session.rollback()

    def test_insert_terminal_parent_without_audit_event_fails_at_commit(
        self,
        db_session: Session,
    ) -> None:
        req_id = _insert_raw_request(
            db_session,
            status="approved",
            assigned_reviewer_alias="reviewer-nurse",
            decided_by_alias="reviewer-nurse",
        )
        _insert_raw_procedure(
            db_session,
            request_id=req_id,
            decision="approved",
            decided_by_alias="reviewer-nurse",
        )

        with pytest.raises(IntegrityError) as exc_info:
            db_session.commit()
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            message_substring="without a matching request.decided audit event",
        )
        db_session.rollback()

    def test_terminal_parent_with_wrong_audit_actor_fails_at_commit(
        self,
        db_session: Session,
    ) -> None:
        req_id, proc_ids = _seed_in_review_request(db_session, reviewer_alias="reviewer-nurse")
        reviewer_id = SEED_USER_IDS["reviewer-nurse"]

        db_session.execute(
            text(
                """
                UPDATE prior_auth_procedures
                SET decision = 'approved', decided_by_user_id = :reviewer_id, decided_at = now()
                WHERE id = :proc_id
                """
            ),
            {"reviewer_id": reviewer_id, "proc_id": proc_ids[0]},
        )
        db_session.execute(
            text(
                """
                UPDATE prior_auth_requests
                SET status = 'approved', decided_by_user_id = :reviewer_id, decided_at = now()
                WHERE id = :req_id
                """
            ),
            {"reviewer_id": reviewer_id, "req_id": req_id},
        )
        # Audit event cites a DIFFERENT actor than decided_by_user_id!
        _insert_raw_audit_event(
            db_session,
            actor_alias="reviewer-dr-chen",
            action="request.decided",
            entity_type="prior_auth_request",
            entity_id=req_id,
            request_id=req_id,
        )

        with pytest.raises(IntegrityError) as exc_info:
            db_session.commit()
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            message_substring="without a matching request.decided audit event",
        )
        db_session.rollback()

    def test_terminal_parent_with_zero_procedures_fails_at_commit(
        self,
        db_session: Session,
    ) -> None:
        req_id = _insert_raw_request(
            db_session,
            status="approved",
            assigned_reviewer_alias="reviewer-nurse",
            decided_by_alias="reviewer-nurse",
        )
        _insert_raw_audit_event(
            db_session,
            actor_alias="reviewer-nurse",
            action="request.decided",
            entity_type="prior_auth_request",
            entity_id=req_id,
            request_id=req_id,
        )

        with pytest.raises(IntegrityError) as exc_info:
            db_session.commit()
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            message_substring="without at least one procedure",
        )
        db_session.rollback()

    def test_terminal_parent_with_pending_procedure_fails_at_commit(
        self,
        db_session: Session,
    ) -> None:
        req_id, proc_ids = _seed_in_review_request(
            db_session,
            procedure_codes=("99213", "73721"),
        )
        reviewer_id = SEED_USER_IDS["reviewer-nurse"]

        # Decide only the first procedure; leave the second pending.
        db_session.execute(
            text(
                """
                UPDATE prior_auth_procedures
                SET decision = 'approved', decided_by_user_id = :reviewer_id, decided_at = now()
                WHERE id = :proc_id
                """
            ),
            {"reviewer_id": reviewer_id, "proc_id": proc_ids[0]},
        )
        db_session.execute(
            text(
                """
                UPDATE prior_auth_requests
                SET status = 'approved', decided_by_user_id = :reviewer_id, decided_at = now()
                WHERE id = :req_id
                """
            ),
            {"reviewer_id": reviewer_id, "req_id": req_id},
        )
        _insert_raw_audit_event(
            db_session,
            actor_alias="reviewer-nurse",
            action="request.decided",
            entity_type="prior_auth_request",
            entity_id=req_id,
            request_id=req_id,
        )

        with pytest.raises(IntegrityError) as exc_info:
            db_session.commit()
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            message_substring="remain pending",
        )
        db_session.rollback()

    @pytest.mark.parametrize(
        ("claimed_parent_status", "proc_outcomes"),
        [
            ("approved", (("denied", "Experimental procedure."),)),
            ("approved", (("approved", None), ("denied", "Missing conservative therapy."))),
            ("denied", (("approved", None),)),
            ("partially_approved", (("approved", None), ("approved", None))),
            ("partially_approved", (("denied", "Reason A."), ("denied", "Reason B."))),
        ],
    )
    def test_parent_status_mismatch_with_child_rollup_fails_at_commit(
        self,
        db_session: Session,
        claimed_parent_status: str,
        proc_outcomes: tuple[tuple[str, str | None], ...],
    ) -> None:
        codes = tuple(f"9921{i + 1}" for i in range(len(proc_outcomes)))
        req_id, proc_ids = _seed_in_review_request(db_session, procedure_codes=codes)
        reviewer_id = SEED_USER_IDS["reviewer-nurse"]

        for proc_id, (decision, reason) in zip(proc_ids, proc_outcomes, strict=True):
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = :decision,
                        denial_reason = :reason,
                        decided_by_user_id = :reviewer_id,
                        decided_at = now()
                    WHERE id = :proc_id
                    """
                ),
                {
                    "decision": decision,
                    "reason": reason,
                    "reviewer_id": reviewer_id,
                    "proc_id": proc_id,
                },
            )

        db_session.execute(
            text(
                """
                UPDATE prior_auth_requests
                SET status = :status,
                    decided_by_user_id = :reviewer_id,
                    decided_at = now()
                WHERE id = :req_id
                """
            ),
            {"status": claimed_parent_status, "reviewer_id": reviewer_id, "req_id": req_id},
        )
        _insert_raw_audit_event(
            db_session,
            actor_alias="reviewer-nurse",
            action="request.decided",
            entity_type="prior_auth_request",
            entity_id=req_id,
            request_id=req_id,
        )

        with pytest.raises(IntegrityError) as exc_info:
            db_session.commit()
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            message_substring="does not match procedure rollup",
        )
        db_session.rollback()

    @pytest.mark.parametrize(
        ("parent_first", "expected_msg"),
        [
            # Updating procedure first fires trg_proc_decision_parent_consistency first at COMMIT.
            (False, "by same reviewer"),
            # Updating parent first fires trg_require_decision_audit first at COMMIT.
            (True, "Procedure decided_by_user_id must match request"),
        ],
    )
    def test_child_decider_mismatch_with_parent_decider_fails_at_commit(
        self,
        db_session: Session,
        parent_first: bool,
        expected_msg: str,
    ) -> None:
        req_id, proc_ids = _seed_in_review_request(db_session, reviewer_alias="reviewer-nurse")

        def _update_child() -> None:
            # Child decided by Dr. Chen while parent is finalized by Nurse Taylor!
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_procedures
                    SET decision = 'approved',
                        decided_by_user_id = :other_reviewer_id,
                        decided_at = now()
                    WHERE id = :proc_id
                    """
                ),
                {"other_reviewer_id": SEED_USER_IDS["reviewer-dr-chen"], "proc_id": proc_ids[0]},
            )

        def _update_parent() -> None:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = 'approved',
                        decided_by_user_id = :parent_reviewer_id,
                        decided_at = now()
                    WHERE id = :req_id
                    """
                ),
                {"parent_reviewer_id": SEED_USER_IDS["reviewer-nurse"], "req_id": req_id},
            )

        if parent_first:
            _update_parent()
            _update_child()
        else:
            _update_child()
            _update_parent()

        _insert_raw_audit_event(
            db_session,
            actor_alias="reviewer-nurse",
            action="request.decided",
            entity_type="prior_auth_request",
            entity_id=req_id,
            request_id=req_id,
        )

        with pytest.raises(IntegrityError) as exc_info:
            db_session.commit()
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            message_substring=expected_msg,
        )
        db_session.rollback()

    @pytest.mark.parametrize("open_parent_status", ["submitted", "in_review"])
    def test_decided_child_procedure_on_non_terminal_parent_fails_at_commit(
        self,
        db_session: Session,
        open_parent_status: str,
    ) -> None:
        assigned_alias = "reviewer-nurse" if open_parent_status == "in_review" else None
        req_id = _insert_raw_request(
            db_session,
            status=open_parent_status,
            assigned_reviewer_alias=assigned_alias,
        )
        proc_id = _insert_raw_procedure(db_session, request_id=req_id)
        db_session.commit()

        # Decide procedure while leaving parent non-terminal (`submitted` or `in_review`).
        db_session.execute(
            text(
                """
                UPDATE prior_auth_procedures
                SET decision = 'approved',
                    decided_by_user_id = :reviewer_id,
                    decided_at = now()
                WHERE id = :proc_id
                """
            ),
            {"reviewer_id": SEED_USER_IDS["reviewer-nurse"], "proc_id": proc_id},
        )

        with pytest.raises(IntegrityError) as exc_info:
            db_session.commit()
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            message_substring="requires finalized parent",
        )
        db_session.rollback()

    def test_attaching_pending_procedure_to_finalized_parent_fails_at_commit(
        self,
        db_session: Session,
    ) -> None:
        req_id, _ = _seed_finalized_request(db_session)

        _insert_raw_procedure(
            db_session,
            request_id=req_id,
            line_number=2,
            procedure_code="73721",
            decision="pending",
        )

        with pytest.raises(IntegrityError) as exc_info:
            db_session.commit()
        _assert_pg_error(
            exc_info,
            psycopg.errors.CheckViolation,
            message_substring="Cannot attach pending procedure",
        )
        db_session.rollback()

    @pytest.mark.parametrize(
        ("expected_status", "outcomes"),
        [
            ("approved", (("approved", None), ("approved", None))),
            ("denied", (("denied", "Criteria not met."), ("denied", "Policy exclusion."))),
            ("partially_approved", (("approved", None), ("denied", "Insufficient documentation."))),
        ],
    )
    def test_positive_control_valid_atomic_commit_succeeds(
        self,
        db_session: Session,
        expected_status: str,
        outcomes: tuple[tuple[str, str | None], ...],
    ) -> None:
        req_id, proc_ids = _seed_finalized_request(
            db_session,
            reviewer_alias="reviewer-nurse",
            outcomes=outcomes,
        )

        persisted_status: str = db_session.execute(
            text("SELECT status FROM prior_auth_requests WHERE id = :req_id"),
            {"req_id": req_id},
        ).scalar_one()
        assert persisted_status == expected_status
        assert len(proc_ids) == len(outcomes)


# ---------------------------------------------------------------------------
# DB-10: DB-Level COI & Self-Review Backstop
# ---------------------------------------------------------------------------


class TestDB10CoiAndSelfReviewBackstop:
    """DB-10: PostgreSQL COI trigger & anti-self-review CHECK hold even on raw SQL."""

    @pytest.mark.parametrize(
        ("member_alias", "practice_alias", "policy_alias", "submitter_alias"),
        [
            # Active COI: reviewer-dr-rivera treats member-alice (effective_to IS NULL)
            ("member-alice", "practice-maine", "policy-alice-active", "provider-maine"),
            # Historical COI: reviewer-dr-rivera treated member-bob (ended 2023-12-31)
            ("member-bob", "practice-maine", "policy-bob-future", "provider-maine"),
        ],
    )
    def test_assigning_or_inserting_conflicted_physician_raises_coi_error(
        self,
        db_session: Session,
        member_alias: str,
        practice_alias: str,
        policy_alias: str,
        submitter_alias: str,
    ) -> None:
        # 1) UPDATE path (claiming/assigning existing submitted request)
        req_id = _insert_raw_request(
            db_session,
            member_alias=member_alias,
            practice_alias=practice_alias,
            policy_alias=policy_alias,
            submitted_by_alias=submitter_alias,
            submission_timezone="America/New_York",
            status="submitted",
        )
        db_session.commit()

        with pytest.raises(IntegrityError) as exc_update:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = 'in_review',
                        assigned_reviewer_id = :coi_reviewer_id,
                        assigned_at = now()
                    WHERE id = :req_id
                    """
                ),
                {
                    "coi_reviewer_id": SEED_USER_IDS["reviewer-dr-rivera"],
                    "req_id": req_id,
                },
            )
        _assert_pg_error(
            exc_update,
            psycopg.errors.CheckViolation,
            message_substring="Conflict of interest",
        )
        db_session.rollback()

        # 2) Direct INSERT path with conflicted reviewer
        with pytest.raises(IntegrityError) as exc_insert:
            _insert_raw_request(
                db_session,
                member_alias=member_alias,
                practice_alias=practice_alias,
                policy_alias=policy_alias,
                submitted_by_alias=submitter_alias,
                submission_timezone="America/New_York",
                status="in_review",
                assigned_reviewer_alias="reviewer-dr-rivera",
            )
        _assert_pg_error(
            exc_insert,
            psycopg.errors.CheckViolation,
            message_substring="Conflict of interest",
        )
        db_session.rollback()

    def test_post_claim_coi_blocks_decision_at_database_layer(
        self,
        db_session: Session,
    ) -> None:
        # Reviewer Dr. Chen initially has NO COI with member-dave, so claiming succeeds.
        req_id, proc_ids = _seed_in_review_request(
            db_session,
            reviewer_alias="reviewer-dr-chen",
        )
        dr_chen_id = SEED_USER_IDS["reviewer-dr-chen"]

        # A treating relationship is subsequently recorded for (Dr. Chen, Dave).
        db_session.execute(
            text(
                """
                INSERT INTO clinician_patient_relationships (
                    clinician_user_id,
                    member_id,
                    effective_from,
                    effective_to,
                    relationship_type
                ) VALUES (
                    :clinician_id,
                    :member_id,
                    DATE '2026-01-01',
                    NULL,
                    'treating_physician'
                )
                """
            ),
            {
                "clinician_id": dr_chen_id,
                "member_id": SEED_MEMBER_IDS["member-dave"],
            },
        )
        db_session.commit()

        # Raw SQL attempt to decide the previously claimed request must fail via COI trigger.
        db_session.execute(
            text(
                """
                UPDATE prior_auth_procedures
                SET decision = 'approved', decided_by_user_id = :reviewer_id, decided_at = now()
                WHERE id = :proc_id
                """
            ),
            {"reviewer_id": dr_chen_id, "proc_id": proc_ids[0]},
        )

        with pytest.raises(IntegrityError) as exc_decide:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = 'approved',
                        decided_by_user_id = :reviewer_id,
                        decided_at = now()
                    WHERE id = :req_id
                    """
                ),
                {"reviewer_id": dr_chen_id, "req_id": req_id},
            )
        _assert_pg_error(
            exc_decide,
            psycopg.errors.CheckViolation,
            message_substring="Conflict of interest",
        )
        db_session.rollback()

    def test_assigning_or_deciding_by_submitter_raises_check_violation(
        self,
        db_session: Session,
    ) -> None:
        req_id = _insert_raw_request(
            db_session,
            submitted_by_alias="provider-hawaii",
            status="submitted",
        )
        db_session.commit()
        submitter_id = SEED_USER_IDS["provider-hawaii"]

        # UPDATE assigning the original submitter as reviewer
        with pytest.raises(IntegrityError) as exc_assign:
            db_session.execute(
                text(
                    """
                    UPDATE prior_auth_requests
                    SET status = 'in_review',
                        assigned_reviewer_id = :submitter_id,
                        assigned_at = now()
                    WHERE id = :req_id
                    """
                ),
                {"submitter_id": submitter_id, "req_id": req_id},
            )
        _assert_pg_error(
            exc_assign,
            psycopg.errors.CheckViolation,
            constraint_name="chk_request_reviewer_not_submitter",
        )
        db_session.rollback()

        # Direct INSERT where submitter == assigned_reviewer == decider
        with pytest.raises(IntegrityError) as exc_decide:
            _insert_raw_request(
                db_session,
                submitted_by_alias="provider-hawaii",
                status="approved",
                assigned_reviewer_alias="provider-hawaii",
                decided_by_alias="provider-hawaii",
            )
        _assert_pg_error(
            exc_decide,
            psycopg.errors.CheckViolation,
            constraint_name="chk_request_reviewer_not_submitter",
        )
        db_session.rollback()
