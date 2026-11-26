"""HIPAA compliance audit service writing zero-PHI events to the append-only audit ledger."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.auth.context import ActorContext
from app.db.models import AuditEvent
from app.domain.clock import Clock, SystemClock
from app.domain.enums import AuditAction
from app.repositories.audit_repo import AuditRepository

_LIST_ENTITY_TYPES: frozenset[str] = frozenset(
    {
        "request_list",
        "submission_attempt_list",
        "audit_event_list",
    }
)


class AuditService:
    """Thin zero-PHI audit facade over AuditRepository (never commits on behalf of callers)."""

    def __init__(
        self,
        session: Session,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._audit_repo = AuditRepository(session)
        self._clock: Clock = clock or SystemClock()

    def record_lifecycle_event(
        self,
        *,
        actor: ActorContext,
        action: AuditAction,
        request_id: UUID,
        previous_state: dict[str, Any] | None = None,
        new_state: dict[str, Any] | None = None,
        event_metadata: dict[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        """Append a request lifecycle mutation event within the caller's active transaction."""
        return self._audit_repo.append_event(
            correlation_id=actor.correlation_id,
            actor_user_id=actor.user_id,
            actor_role=actor.role.value,
            action=action,
            entity_type="prior_auth_request",
            entity_id=request_id,
            request_id=request_id,
            previous_state=previous_state,
            new_state=new_state,
            event_metadata=event_metadata or {},
            occurred_at=occurred_at or self._clock.now_utc(),
        )

    def record_request_viewed(
        self,
        *,
        actor: ActorContext,
        request_id: UUID,
        projection_schema: str,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        """Append a HIPAA PHI single-request read audit event."""
        return self._audit_repo.append_event(
            correlation_id=actor.correlation_id,
            actor_user_id=actor.user_id,
            actor_role=actor.role.value,
            action=AuditAction.REQUEST_VIEWED,
            entity_type="prior_auth_request",
            entity_id=request_id,
            request_id=request_id,
            event_metadata={"projection_schema": projection_schema},
            occurred_at=occurred_at or self._clock.now_utc(),
        )

    def record_request_list_viewed(
        self,
        *,
        actor: ActorContext,
        projection_schema: str,
        returned_request_ids: Sequence[UUID],
        total: int,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        """Append a HIPAA PHI list-read audit event with returned request IDs for GIN lookup."""
        id_strings = [str(req_id) for req_id in returned_request_ids]
        return self._audit_repo.append_event(
            correlation_id=actor.correlation_id,
            actor_user_id=actor.user_id,
            actor_role=actor.role.value,
            action=AuditAction.REQUEST_LIST_VIEWED,
            entity_type="request_list",
            entity_id=None,
            request_id=None,
            event_metadata={
                "projection_schema": projection_schema,
                "returned_count": len(id_strings),
                "total": total,
                "returned_request_ids": id_strings,
            },
            occurred_at=occurred_at or self._clock.now_utc(),
        )

    def record_audit_trail_viewed(
        self,
        *,
        actor: ActorContext,
        returned_count: int,
        request_id: UUID | None = None,
        filter_metadata: dict[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        """Append a compliance audit event recording access to audit trail endpoints."""
        metadata: dict[str, Any] = {"returned_count": returned_count}
        if filter_metadata:
            metadata.update(filter_metadata)

        if request_id is not None:
            return self._audit_repo.append_event(
                correlation_id=actor.correlation_id,
                actor_user_id=actor.user_id,
                actor_role=actor.role.value,
                action=AuditAction.AUDIT_TRAIL_VIEWED,
                entity_type="prior_auth_request",
                entity_id=request_id,
                request_id=request_id,
                event_metadata=metadata,
                occurred_at=occurred_at or self._clock.now_utc(),
            )

        return self._audit_repo.append_event(
            correlation_id=actor.correlation_id,
            actor_user_id=actor.user_id,
            actor_role=actor.role.value,
            action=AuditAction.AUDIT_TRAIL_VIEWED,
            entity_type="audit_event_list",
            entity_id=None,
            request_id=None,
            event_metadata=metadata,
            occurred_at=occurred_at or self._clock.now_utc(),
        )

    def record_submission_attempts_viewed(
        self,
        *,
        actor: ActorContext,
        returned_count: int,
        filter_metadata: dict[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        """Append a compliance audit event recording support-desk diagnostic reads."""
        metadata: dict[str, Any] = {"returned_count": returned_count}
        if filter_metadata:
            metadata.update(filter_metadata)

        return self._audit_repo.append_event(
            correlation_id=actor.correlation_id,
            actor_user_id=actor.user_id,
            actor_role=actor.role.value,
            action=AuditAction.SUBMISSION_ATTEMPTS_VIEWED,
            entity_type="submission_attempt_list",
            entity_id=None,
            request_id=None,
            event_metadata=metadata,
            occurred_at=occurred_at or self._clock.now_utc(),
        )

    def record_authz_denied(
        self,
        *,
        actor: ActorContext,
        entity_type: str,
        entity_id: UUID | None,
        reason_code: str,
        request_id: UUID | None = None,
        extra_metadata: dict[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        """Append a security/authorization denial event (satisfies chk_audit_events_entity_id)."""
        resolved_entity_type = entity_type
        resolved_entity_id = entity_id
        if resolved_entity_id is None and resolved_entity_type not in _LIST_ENTITY_TYPES:
            resolved_entity_type = "user"
            resolved_entity_id = actor.user_id

        metadata: dict[str, Any] = {"reason_code": reason_code}
        if extra_metadata:
            metadata.update(extra_metadata)

        return self._audit_repo.append_event(
            correlation_id=actor.correlation_id,
            actor_user_id=actor.user_id,
            actor_role=actor.role.value,
            action=AuditAction.AUTHZ_DENIED,
            entity_type=resolved_entity_type,
            entity_id=resolved_entity_id,
            request_id=request_id,
            event_metadata=metadata,
            occurred_at=occurred_at or self._clock.now_utc(),
        )
