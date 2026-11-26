"""Authenticated caller claims and resolved runtime actor context."""

from dataclasses import dataclass
from uuid import UUID

from app.domain.enums import ClinicalCredential, Role
from app.policies.permissions import Permission


@dataclass(frozen=True, slots=True)
class TokenClaims:
    """Verified identity claims extracted from a signed Bearer JWT."""

    user_id: UUID
    role: Role
    jti: str | None = None


@dataclass(frozen=True, slots=True)
class ActorContext:
    """Authoritative per-request security principal hydrated from JWT + PostgreSQL."""

    user_id: UUID
    role: Role
    permissions: frozenset[Permission]
    correlation_id: str
    clinical_credential: ClinicalCredential | None = None
    member_id: UUID | None = None
    active_practice_ids: frozenset[UUID] = frozenset()

    def has_permission(self, permission: Permission) -> bool:
        """Return True iff this actor holds the requested granular capability."""
        return permission in self.permissions
