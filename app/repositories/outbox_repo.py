"""Transactional outbox repository for HIPAA-safe thin partner webhook notifications."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.errors import ConflictError, NotFoundError
from app.db.models import NotificationOutbox
from app.domain.enums import OutboxStatus

MAX_ERROR_LENGTH = 500


class OutboxRepository:
    """Persistence and SKIP LOCKED polling for `notification_outbox` records."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def enqueue(
        self,
        *,
        request_id: UUID,
        practice_id: UUID,
        event_type: str,
        payload: dict[str, Any],
        max_attempts: int = 5,
        next_attempt_at: datetime | None = None,
        created_at: datetime | None = None,
        event_id: UUID | None = None,
    ) -> NotificationOutbox:
        """Insert a pending outbox notification inside the caller's active transaction."""
        outbox = NotificationOutbox(
            id=event_id or uuid4(),
            request_id=request_id,
            practice_id=practice_id,
            event_type=event_type,
            payload=dict(payload),
            status=OutboxStatus.PENDING.value,
            attempt_count=0,
            max_attempts=max_attempts,
        )
        if next_attempt_at is not None:
            outbox.next_attempt_at = next_attempt_at
        if created_at is not None:
            outbox.created_at = created_at

        self._session.add(outbox)
        self._session.flush()
        return outbox

    def get_by_id(self, outbox_id: UUID) -> NotificationOutbox | None:
        """Fetch an outbox row by primary key."""
        return self._session.get(NotificationOutbox, outbox_id)

    def poll_due_batch(
        self,
        *,
        now: datetime,
        limit: int = 20,
    ) -> list[NotificationOutbox]:
        """Claim a batch of due pending outbox rows via FOR UPDATE SKIP LOCKED."""
        stmt = (
            select(NotificationOutbox)
            .where(
                NotificationOutbox.status == OutboxStatus.PENDING.value,
                NotificationOutbox.next_attempt_at <= now,
            )
            .order_by(
                NotificationOutbox.next_attempt_at.asc(),
                NotificationOutbox.created_at.asc(),
                NotificationOutbox.id.asc(),
            )
            .with_for_update(skip_locked=True)
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        return list(self._session.execute(stmt).scalars().all())

    def mark_delivered(
        self,
        outbox: NotificationOutbox,
        *,
        delivered_at: datetime,
        http_status: int,
    ) -> NotificationOutbox:
        """Record successful 2xx webhook delivery."""
        outbox.status = OutboxStatus.DELIVERED.value
        outbox.attempt_count += 1
        outbox.last_http_status = http_status
        outbox.last_error = None
        outbox.delivered_at = delivered_at
        self._session.flush()
        return outbox

    def schedule_retry_or_dead_letter(
        self,
        outbox: NotificationOutbox,
        *,
        now: datetime,
        backoff_seconds: int,
        http_status: int | None,
        error_message: str,
        force_dead_letter: bool = False,
    ) -> NotificationOutbox:
        """Increment attempt count and either schedule exponential backoff or dead-letter."""
        outbox.attempt_count += 1
        outbox.last_http_status = http_status
        outbox.last_error = error_message[:MAX_ERROR_LENGTH]

        if force_dead_letter or outbox.attempt_count >= outbox.max_attempts:
            outbox.status = OutboxStatus.DEAD_LETTER.value
        else:
            outbox.status = OutboxStatus.PENDING.value
            outbox.next_attempt_at = now + timedelta(seconds=backoff_seconds)

        self._session.flush()
        return outbox

    def replay_dead_letter(
        self,
        outbox_id: UUID,
        *,
        now: datetime,
    ) -> NotificationOutbox:
        """Reset a dead-lettered notification back to pending for immediate redelivery."""
        stmt = (
            select(NotificationOutbox)
            .where(NotificationOutbox.id == outbox_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        outbox = self._session.execute(stmt).scalar_one_or_none()
        if outbox is None:
            raise NotFoundError(
                "Notification outbox entry was not found.",
                code="NOTIFICATION_NOT_FOUND",
            )
        if outbox.status != OutboxStatus.DEAD_LETTER.value:
            raise ConflictError(
                f"Only dead-lettered notifications can be replayed "
                f"(current status: '{outbox.status}').",
                code="NOTIFICATION_NOT_DEAD_LETTER",
            )

        outbox.status = OutboxStatus.PENDING.value
        outbox.attempt_count = 0
        outbox.next_attempt_at = now
        outbox.last_http_status = None
        outbox.last_error = None
        outbox.delivered_at = None
        self._session.flush()
        return outbox
