"""Support diagnostics (`submission_attempts`) and race-safe `idempotency_keys` repository."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.orm import Session

from app.db.models import IdempotencyKey, SubmissionAttempt
from app.domain.enums import SubmissionOutcome


def _sanitize_error_summary(items: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    """Enforce zero-PHI persistence boundary: store ONLY {code, pointer} dictionaries."""
    return [
        {
            "code": str(item["code"]),
            "pointer": str(item.get("pointer", "")),
        }
        for item in items
        if "code" in item
    ]


class SupportRepository:
    """Persistence for sanitized submission attempt telemetry and per-practice idempotency keys."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_submission_attempt(
        self,
        *,
        correlation_id: str,
        outcome: SubmissionOutcome | str,
        http_status: int,
        practice_id: UUID | None = None,
        actor_user_id: UUID | None = None,
        idempotency_key: str | None = None,
        member_id_attempted: UUID | None = None,
        planned_date_of_service: date | None = None,
        created_request_id: UUID | None = None,
        error_summary: Sequence[Mapping[str, str]] = (),
        created_at: datetime | None = None,
    ) -> SubmissionAttempt:
        """Persist a zero-PHI submission diagnostic record for support-desk lookup."""
        outcome_value = outcome.value if isinstance(outcome, SubmissionOutcome) else outcome
        attempt = SubmissionAttempt(
            correlation_id=correlation_id,
            practice_id=practice_id,
            actor_user_id=actor_user_id,
            idempotency_key=idempotency_key,
            member_id_attempted=member_id_attempted,
            planned_date_of_service=planned_date_of_service,
            outcome=outcome_value,
            http_status=http_status,
            created_request_id=created_request_id,
            error_summary=_sanitize_error_summary(error_summary),
        )
        if created_at is not None:
            attempt.created_at = created_at

        self._session.add(attempt)
        self._session.flush()
        return attempt

    def search_submission_attempts(
        self,
        *,
        correlation_id: str | None = None,
        practice_id: UUID | None = None,
        outcome: SubmissionOutcome | str | None = None,
        from_dt: datetime | None = None,
        to_dt: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SubmissionAttempt], int]:
        """Search sanitized submission attempts by correlation ID, practice, outcome, or window."""
        conditions: list[ColumnElement[bool]] = []
        if correlation_id is not None:
            conditions.append(SubmissionAttempt.correlation_id == correlation_id)
        if practice_id is not None:
            conditions.append(SubmissionAttempt.practice_id == practice_id)
        if outcome is not None:
            outcome_value = outcome.value if isinstance(outcome, SubmissionOutcome) else outcome
            conditions.append(SubmissionAttempt.outcome == outcome_value)
        if from_dt is not None:
            conditions.append(SubmissionAttempt.created_at >= from_dt)
        if to_dt is not None:
            conditions.append(SubmissionAttempt.created_at <= to_dt)

        count_stmt = select(func.count(SubmissionAttempt.id)).where(*conditions)
        total = int(self._session.execute(count_stmt).scalar_one())

        if total == 0 or offset >= total:
            return [], total

        items_stmt = (
            select(SubmissionAttempt)
            .where(*conditions)
            .order_by(SubmissionAttempt.created_at.desc(), SubmissionAttempt.id.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list(self._session.execute(items_stmt).scalars().all())
        return items, total

    def get_idempotency_key(
        self,
        *,
        practice_id: UUID,
        key: str,
        now: datetime,
    ) -> IdempotencyKey | None:
        """Return an active (non-expired) idempotency record scoped to (practice_id, key)."""
        stmt = select(IdempotencyKey).where(
            IdempotencyKey.practice_id == practice_id,
            IdempotencyKey.idempotency_key == key,
            IdempotencyKey.expires_at > now,
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def insert_idempotency_key(
        self,
        *,
        practice_id: UUID,
        key: str,
        request_hash: str,
        created_request_id: UUID,
        created_at: datetime,
        expires_at: datetime,
    ) -> IdempotencyKey:
        """Insert a new idempotency record inside the creation TX, replacing any expired row.

        If a concurrent transaction already committed an active row for (practice_id, key),
        PostgreSQL raises UniqueViolation (SQLSTATE 23505) on flush, which the service catches
        to recover cleanly.
        """
        self._session.execute(
            delete(IdempotencyKey).where(
                IdempotencyKey.practice_id == practice_id,
                IdempotencyKey.idempotency_key == key,
                IdempotencyKey.expires_at <= created_at,
            )
        )
        record = IdempotencyKey(
            practice_id=practice_id,
            idempotency_key=key,
            request_hash=request_hash,
            created_request_id=created_request_id,
            created_at=created_at,
            expires_at=expires_at,
        )
        self._session.add(record)
        self._session.flush()
        return record
