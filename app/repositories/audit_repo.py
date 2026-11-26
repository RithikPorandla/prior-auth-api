"""Insert-only compliance audit ledger repository (HIPAA 164.312(b))."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from app.db.models import AuditEvent
from app.domain.enums import AuditAction


class AuditRepository:
    """Append-only repository for immutable `audit_events` records."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def append_event(
        self,
        *,
        correlation_id: str,
        actor_user_id: UUID,
        actor_role: str,
        action: AuditAction | str,
        entity_type: str,
        entity_id: UUID | None = None,
        request_id: UUID | None = None,
        previous_state: dict[str, Any] | None = None,
        new_state: dict[str, Any] | None = None,
        event_metadata: dict[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        """Insert a single immutable audit event within the caller's active transaction."""
        action_value = action.value if isinstance(action, AuditAction) else action
        event = AuditEvent(
            correlation_id=correlation_id,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
            action=action_value,
            entity_type=entity_type,
            entity_id=entity_id,
            request_id=request_id,
            previous_state=previous_state,
            new_state=new_state,
            event_metadata=dict(event_metadata) if event_metadata is not None else {},
        )
        if occurred_at is not None:
            event.occurred_at = occurred_at

        self._session.add(event)
        self._session.flush()
        return event

    def list_for_request(self, request_id: UUID) -> list[AuditEvent]:
        """Return the complete chronological audit timeline for a single request."""
        stmt = (
            select(AuditEvent)
            .where(AuditEvent.request_id == request_id)
            .order_by(AuditEvent.occurred_at.asc(), AuditEvent.id.asc())
        )
        return list(self._session.execute(stmt).scalars().all())

    def search_events(
        self,
        *,
        request_id: UUID | None = None,
        actor_user_id: UUID | None = None,
        action: AuditAction | str | None = None,
        correlation_id: str | None = None,
        returned_request_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AuditEvent], int]:
        """Search global audit events with optional JSONB containment lookup for list views.

        `returned_request_id` executes `metadata @> '{"returned_request_ids": ["..."]}'`,
        backed by the `idx_audit_events_metadata_gin` (jsonb_path_ops) GIN index.
        """
        conditions: list[ColumnElement[bool]] = []
        if request_id is not None:
            conditions.append(AuditEvent.request_id == request_id)
        if actor_user_id is not None:
            conditions.append(AuditEvent.actor_user_id == actor_user_id)
        if action is not None:
            action_value = action.value if isinstance(action, AuditAction) else action
            conditions.append(AuditEvent.action == action_value)
        if correlation_id is not None:
            conditions.append(AuditEvent.correlation_id == correlation_id)
        if returned_request_id is not None:
            conditions.append(
                AuditEvent.event_metadata.contains(
                    {"returned_request_ids": [str(returned_request_id)]}
                )
            )

        count_stmt = select(func.count(AuditEvent.id)).where(*conditions)
        total = int(self._session.execute(count_stmt).scalar_one())

        if total == 0 or offset >= total:
            return [], total

        items_stmt = (
            select(AuditEvent)
            .where(*conditions)
            .order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list(self._session.execute(items_stmt).scalars().all())
        return items, total
