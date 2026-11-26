"""Role-scoped read service enforcing tenant isolation, COI checks, and HIPAA read auditing."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from app.api.errors import AuthorizationError, ConflictOfInterestError, NotFoundError
from app.auth.context import ActorContext
from app.db.models import PriorAuthRequest
from app.domain.clock import Clock, SystemClock
from app.domain.enums import RequestStatus, Role
from app.logging import get_logger
from app.policies.authorization import (
    assert_provider_practice_access,
    assert_reviewer_can_view_request,
    can_member_view_request,
    can_provider_view_request,
    require_permission,
)
from app.policies.permissions import Permission
from app.repositories.directory_repo import DirectoryRepository
from app.repositories.request_repo import RequestRepository
from app.services.audit_service import AuditService

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class RequestPage:
    """Paginated list of role-scoped prior authorization requests."""

    items: tuple[PriorAuthRequest, ...]
    total: int
    limit: int
    offset: int


class QueryService:
    """Executes persona-scoped reads with mandatory committed HIPAA PHI read audit logging."""

    def __init__(
        self,
        session: Session,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session = session
        self._clock: Clock = clock or SystemClock()
        self._directory_repo = DirectoryRepository(session)
        self._request_repo = RequestRepository(session)
        self._audit_service = AuditService(session, clock=self._clock)

    # ------------------------------------------------------------------
    # Member scoped reads (strict own-member isolation; 404 cross-tenant)
    # ------------------------------------------------------------------

    def list_member_requests(
        self,
        actor: ActorContext,
        *,
        status: RequestStatus | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> RequestPage:
        """List prior authorization requests belonging strictly to the authenticated member."""
        require_permission(actor, Permission.VIEW_OWN_REQUESTS)
        if actor.member_id is None:
            items: list[PriorAuthRequest] = []
            total = 0
        else:
            items, total = self._request_repo.list_for_member(
                member_id=actor.member_id,
                status=status,
                limit=limit,
                offset=offset,
            )

        self._audit_service.record_request_list_viewed(
            actor=actor,
            projection_schema="MemberRequestView",
            returned_request_ids=[req.id for req in items],
            total=total,
        )
        self._session.commit()
        return RequestPage(items=tuple(items), total=total, limit=limit, offset=offset)

    def get_member_request(
        self,
        actor: ActorContext,
        request_id: UUID,
    ) -> PriorAuthRequest:
        """Load a single member request, returning 404 across tenant boundaries."""
        require_permission(actor, Permission.VIEW_OWN_REQUESTS)
        req = self._request_repo.get_by_id(request_id)
        if req is None or not can_member_view_request(actor, req.member_id):
            raise NotFoundError(
                "Prior authorization request was not found.",
                code="REQUEST_NOT_FOUND",
            )

        self._audit_service.record_request_viewed(
            actor=actor,
            request_id=req.id,
            projection_schema="MemberRequestView",
        )
        self._session.commit()
        return req

    # ------------------------------------------------------------------
    # Provider Office scoped reads (active practice scope; 404 cross-tenant)
    # ------------------------------------------------------------------

    def list_provider_requests(
        self,
        actor: ActorContext,
        *,
        status: RequestStatus | None = None,
        member_id: UUID | None = None,
        practice_id: UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> RequestPage:
        """List requests submitted by the provider caller's active practice(s)."""
        require_permission(actor, Permission.VIEW_PRACTICE_REQUESTS)
        if practice_id is not None:
            assert_provider_practice_access(
                actor,
                practice_id,
                required_permission=Permission.VIEW_PRACTICE_REQUESTS,
            )
            scoped_practice_ids = frozenset({practice_id})
        else:
            scoped_practice_ids = actor.active_practice_ids

        items, total = self._request_repo.list_for_practices(
            practice_ids=scoped_practice_ids,
            status=status,
            member_id=member_id,
            limit=limit,
            offset=offset,
        )
        self._audit_service.record_request_list_viewed(
            actor=actor,
            projection_schema="ProviderRequestView",
            returned_request_ids=[req.id for req in items],
            total=total,
        )
        self._session.commit()
        return RequestPage(items=tuple(items), total=total, limit=limit, offset=offset)

    def get_provider_request(
        self,
        actor: ActorContext,
        request_id: UUID,
    ) -> PriorAuthRequest:
        """Load a single request belonging to the provider's active practices (404 otherwise)."""
        require_permission(actor, Permission.VIEW_PRACTICE_REQUESTS)
        req = self._request_repo.get_by_id(request_id)
        if req is None or not can_provider_view_request(actor, req.practice_id):
            raise NotFoundError(
                "Prior authorization request was not found.",
                code="REQUEST_NOT_FOUND",
            )

        self._audit_service.record_request_viewed(
            actor=actor,
            request_id=req.id,
            projection_schema="ProviderRequestView",
        )
        self._session.commit()
        return req

    # ------------------------------------------------------------------
    # Reviewer scoped reads (assigned/decided + strict COI denial & audit)
    # ------------------------------------------------------------------

    def list_reviewer_requests(
        self,
        actor: ActorContext,
        *,
        status: RequestStatus | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> RequestPage:
        """List requests assigned to or previously decided by the reviewer (COI excluded)."""
        require_permission(actor, Permission.VIEW_ASSIGNED_REQUESTS)
        items, total = self._request_repo.list_for_reviewer(
            reviewer_user_id=actor.user_id,
            status=status,
            limit=limit,
            offset=offset,
        )
        self._audit_service.record_request_list_viewed(
            actor=actor,
            projection_schema="ReviewerRequestView",
            returned_request_ids=[req.id for req in items],
            total=total,
        )
        self._session.commit()
        return RequestPage(items=tuple(items), total=total, limit=limit, offset=offset)

    def get_reviewer_request(
        self,
        actor: ActorContext,
        request_id: UUID,
    ) -> PriorAuthRequest:
        """Load full clinical detail for a reviewer's assigned/decided request (403 on COI)."""
        require_permission(actor, Permission.VIEW_ASSIGNED_REQUESTS)
        req = self._request_repo.get_by_id(request_id)
        if req is None:
            raise NotFoundError(
                "Prior authorization request was not found.",
                code="REQUEST_NOT_FOUND",
            )

        has_coi = self._directory_repo.has_clinician_patient_relationship(
            clinician_user_id=actor.user_id,
            member_id=req.member_id,
        )
        try:
            assert_reviewer_can_view_request(
                actor=actor,
                assigned_reviewer_id=req.assigned_reviewer_id,
                decided_by_user_id=req.decided_by_user_id,
                submitted_by_user_id=req.submitted_by_user_id,
                has_treating_relationship=has_coi,
            )
        except ConflictOfInterestError:
            reason_code = "coi_violation" if has_coi else "self_review_prohibited"
            self._audit_service.record_authz_denied(
                actor=actor,
                entity_type="prior_auth_request",
                entity_id=req.id,
                request_id=req.id,
                reason_code=reason_code,
                extra_metadata={"operation": "view_request"},
            )
            self._session.commit()
            logger.warning(
                "query.reviewer_view_denied_coi",
                correlation_id=actor.correlation_id,
                request_id=str(req.id),
                actor_user_id=str(actor.user_id),
                actor_role=actor.role.value,
                status_code=403,
                outcome="denied",
                error_codes=["CONFLICT_OF_INTEREST"],
            )
            raise
        except AuthorizationError as exc:
            self._audit_service.record_authz_denied(
                actor=actor,
                entity_type="prior_auth_request",
                entity_id=req.id,
                request_id=req.id,
                reason_code="reviewer_not_assigned",
                extra_metadata={"operation": "view_request"},
            )
            self._session.commit()
            logger.warning(
                "query.reviewer_view_denied_unassigned",
                correlation_id=actor.correlation_id,
                request_id=str(req.id),
                actor_user_id=str(actor.user_id),
                actor_role=actor.role.value,
                status_code=403,
                outcome="denied",
                error_codes=[exc.code],
            )
            raise

        self._audit_service.record_request_viewed(
            actor=actor,
            request_id=req.id,
            projection_schema="ReviewerRequestView",
        )
        self._session.commit()
        return req

    # ------------------------------------------------------------------
    # Ops Admin & Auditor unrestricted reads (Permission.VIEW_ALL_REQUESTS)
    # ------------------------------------------------------------------

    def list_all_requests(
        self,
        actor: ActorContext,
        *,
        status: RequestStatus | None = None,
        practice_id: UUID | None = None,
        member_id: UUID | None = None,
        assigned_reviewer_id: UUID | None = None,
        projection_schema: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> RequestPage:
        """List all prior authorization requests for ops_admin or read-only auditor roles."""
        require_permission(actor, Permission.VIEW_ALL_REQUESTS)
        schema_name = projection_schema or (
            "AuditorRequestView" if actor.role is Role.AUDITOR else "AdminRequestView"
        )
        items, total = self._request_repo.list_all(
            status=status,
            practice_id=practice_id,
            member_id=member_id,
            assigned_reviewer_id=assigned_reviewer_id,
            limit=limit,
            offset=offset,
        )
        self._audit_service.record_request_list_viewed(
            actor=actor,
            projection_schema=schema_name,
            returned_request_ids=[req.id for req in items],
            total=total,
        )
        self._session.commit()
        return RequestPage(items=tuple(items), total=total, limit=limit, offset=offset)

    def get_any_request(
        self,
        actor: ActorContext,
        request_id: UUID,
        *,
        projection_schema: str | None = None,
    ) -> PriorAuthRequest:
        """Load any prior authorization request by ID for ops_admin or auditor roles."""
        require_permission(actor, Permission.VIEW_ALL_REQUESTS)
        schema_name = projection_schema or (
            "AuditorRequestView" if actor.role is Role.AUDITOR else "AdminRequestView"
        )
        req = self._request_repo.get_by_id(request_id)
        if req is None:
            raise NotFoundError(
                "Prior authorization request was not found.",
                code="REQUEST_NOT_FOUND",
            )

        self._audit_service.record_request_viewed(
            actor=actor,
            request_id=req.id,
            projection_schema=schema_name,
        )
        self._session.commit()
        return req
