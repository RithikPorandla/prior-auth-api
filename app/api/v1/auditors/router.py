"""Auditor persona HTTP router (`/api/v1/auditors`) — strictly read-only compliance seam."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_admin_service, get_db_session, get_query_service, require_permission
from app.api.transaction import transaction
from app.api.v1.auditors.mapper import to_auditor_audit_event_view, to_auditor_request_view
from app.api.v1.auditors.schemas import (
    AuditorAuditEventListResponse,
    AuditorRequestAuditTrailResponse,
    AuditorRequestListResponse,
    AuditorRequestView,
)
from app.api.v1.common import build_page_meta, problem_responses
from app.auth.context import ActorContext
from app.domain.enums import AuditAction, RequestStatus
from app.policies.permissions import Permission
from app.services.admin_service import AdminService
from app.services.query_service import QueryService

router = APIRouter(prefix="/auditors", tags=["Auditors"])


@router.get(
    "/requests",
    response_model=AuditorRequestListResponse,
    summary="List all prior authorization requests (read-only compliance view)",
    description=(
        "Strictly read-only compliance seam over all prior authorization requests using "
        "`AuditorRequestView`. Zero mutation endpoints exist on `/api/v1/auditors`. Every read "
        "writes a HIPAA `request.list_viewed` audit event."
    ),
    responses=problem_responses(401, 403, 422),
)
def list_auditor_requests(
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_ALL_REQUESTS))],
    query_service: Annotated[QueryService, Depends(get_query_service)],
    status_filter: Annotated[
        RequestStatus | None,
        Query(alias="status", description="Optional filter by request lifecycle status."),
    ] = None,
    practice_id: Annotated[
        UUID | None,
        Query(description="Optional filter by submitting practice UUID."),
    ] = None,
    member_id: Annotated[
        UUID | None,
        Query(description="Optional filter by member UUID."),
    ] = None,
    assigned_reviewer_id: Annotated[
        UUID | None,
        Query(description="Optional filter by assigned reviewer user UUID."),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=100, description="Maximum number of items to return (1..100)."),
    ] = 20,
    offset: Annotated[
        int,
        Query(ge=0, description="Zero-based offset for pagination."),
    ] = 0,
) -> AuditorRequestListResponse:
    with transaction(session):
        page = query_service.list_all_requests(
            actor,
            status=status_filter,
            practice_id=practice_id,
            member_id=member_id,
            assigned_reviewer_id=assigned_reviewer_id,
            projection_schema="AuditorRequestView",
            limit=limit,
            offset=offset,
        )
        items = [to_auditor_request_view(req) for req in page.items]
        return AuditorRequestListResponse(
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
    response_model=AuditorRequestView,
    summary="Get a single prior authorization request (read-only compliance view)",
    description=(
        "Returns the complete read-only compliance projection (`AuditorRequestView`) for a "
        "prior authorization request. Writes a HIPAA `request.viewed` audit event."
    ),
    responses=problem_responses(401, 403, 404, 422),
)
def get_auditor_request(
    request_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_ALL_REQUESTS))],
    query_service: Annotated[QueryService, Depends(get_query_service)],
) -> AuditorRequestView:
    with transaction(session):
        req = query_service.get_any_request(
            actor, request_id, projection_schema="AuditorRequestView"
        )
        return to_auditor_request_view(req)


@router.get(
    "/audit-events",
    response_model=AuditorAuditEventListResponse,
    summary="Search immutable compliance audit events (read-only)",
    description=(
        "Searches the append-only `audit_events` compliance ledger with optional filters "
        "including GIN JSONB lookup via `returned_request_id`. Writes an `audit_trail.viewed` "
        "audit event."
    ),
    responses=problem_responses(401, 403, 422),
)
def search_auditor_audit_events(
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_AUDIT_TRAIL))],
    admin_service: Annotated[AdminService, Depends(get_admin_service)],
    request_id: Annotated[
        UUID | None,
        Query(description="Filter by direct `audit_events.request_id`."),
    ] = None,
    actor_user_id: Annotated[
        UUID | None,
        Query(description="Filter by actor user UUID."),
    ] = None,
    action: Annotated[
        AuditAction | None,
        Query(description="Filter by canonical audit action."),
    ] = None,
    correlation_id: Annotated[
        str | None,
        Query(
            pattern=r"^[A-Za-z0-9._-]{1,64}$",
            description="Filter by `X-Request-ID` correlation identifier.",
        ),
    ] = None,
    returned_request_id: Annotated[
        UUID | None,
        Query(
            description=(
                "GIN JSONB lookup matching `request.list_viewed` events whose "
                "`metadata.returned_request_ids` array contained this request UUID."
            )
        ),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=200, description="Maximum number of audit events to return (1..200)."),
    ] = 50,
    offset: Annotated[
        int,
        Query(ge=0, description="Zero-based offset for pagination."),
    ] = 0,
) -> AuditorAuditEventListResponse:
    with transaction(session):
        page = admin_service.search_audit_events(
            actor,
            request_id=request_id,
            actor_user_id=actor_user_id,
            action=action,
            correlation_id=correlation_id,
            returned_request_id=returned_request_id,
            limit=limit,
            offset=offset,
        )
        items = [to_auditor_audit_event_view(event) for event in page.items]
        return AuditorAuditEventListResponse(
            items=items,
            page=build_page_meta(
                total=page.total,
                limit=page.limit,
                offset=page.offset,
                returned=len(items),
            ),
        )


@router.get(
    "/requests/{request_id}/audit-events",
    response_model=AuditorRequestAuditTrailResponse,
    summary="Get chronological compliance audit trail for one request (read-only)",
    description=(
        "Returns the complete chronological compliance audit trail for a single request. "
        "Writes an `audit_trail.viewed` audit event."
    ),
    responses=problem_responses(401, 403, 404, 422),
)
def get_auditor_request_audit_events(
    request_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_AUDIT_TRAIL))],
    admin_service: Annotated[AdminService, Depends(get_admin_service)],
) -> AuditorRequestAuditTrailResponse:
    with transaction(session):
        events = admin_service.get_request_audit_trail(actor, request_id)
        return AuditorRequestAuditTrailResponse(
            request_id=request_id,
            events=[to_auditor_audit_event_view(event) for event in events],
        )
