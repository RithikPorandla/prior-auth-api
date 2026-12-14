"""Member persona HTTP router (`/api/v1/members`)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_db_session, get_query_service, require_permission
from app.api.transaction import transaction
from app.api.v1.common import build_page_meta, problem_responses
from app.api.v1.members.mapper import to_member_request_view
from app.api.v1.members.schemas import MemberRequestListResponse, MemberRequestView
from app.auth.context import ActorContext
from app.domain.enums import RequestStatus
from app.policies.permissions import Permission
from app.services.query_service import QueryService

router = APIRouter(prefix="/members", tags=["Members"])


@router.get(
    "/requests",
    response_model=MemberRequestListResponse,
    summary="List own prior authorization requests",
    description=(
        "Returns paginated prior authorization requests belonging strictly to the authenticated "
        "member. Clinical notes, denial reasoning, internal reviewer notes, and reviewer "
        "identities are never included in member responses. Every read writes a HIPAA "
        "`request.list_viewed` audit record."
    ),
    responses=problem_responses(401, 403, 422),
)
def list_member_requests(
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_OWN_REQUESTS))],
    query_service: Annotated[QueryService, Depends(get_query_service)],
    status: Annotated[
        RequestStatus | None,
        Query(description="Optional filter by request lifecycle status."),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=100, description="Maximum number of items to return (1..100)."),
    ] = 20,
    offset: Annotated[
        int,
        Query(ge=0, description="Zero-based offset for pagination."),
    ] = 0,
) -> MemberRequestListResponse:
    with transaction(session):
        page = query_service.list_member_requests(
            actor,
            status=status,
            limit=limit,
            offset=offset,
        )
        items = [to_member_request_view(req) for req in page.items]
        return MemberRequestListResponse(
            items=items,
            page=build_page_meta(
                total=page.total,
                limit=page.limit,
                offset=page.offset,
                returned=len(items),
            ),
        )


@router.get(
    "/requests/{request_id}",
    response_model=MemberRequestView,
    summary="Get a single own prior authorization request",
    description=(
        "Returns a strict member-safe view of a single prior authorization request owned by "
        "the authenticated member. Requests belonging to other members return `404 Not Found` "
        "to prevent cross-tenant existence probing. Writes a HIPAA `request.viewed` audit record."
    ),
    responses=problem_responses(
        401,
        403,
        404,
        422,
        overrides={404: "Request does not exist or belongs to a different member."},
    ),
)
def get_member_request(
    request_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_OWN_REQUESTS))],
    query_service: Annotated[QueryService, Depends(get_query_service)],
) -> MemberRequestView:
    with transaction(session):
        req = query_service.get_member_request(actor, request_id)
        return to_member_request_view(req)
