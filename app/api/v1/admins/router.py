"""Ops Admin persona HTTP router (`/api/v1/admins`)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy.orm import Session

from app.api.deps import get_admin_service, get_db_session, get_query_service, require_permission
from app.api.errors import PreconditionRequiredError, ProblemErrorItem
from app.api.transaction import transaction
from app.api.v1.admins.mapper import (
    to_admin_audit_event_view,
    to_admin_outbox_view,
    to_admin_request_view,
    to_admin_submission_attempt_view,
    to_admin_workload_response,
)
from app.api.v1.admins.schemas import (
    AdminAuditEventListResponse,
    AdminOutboxView,
    AdminRequestAuditTrailResponse,
    AdminRequestListResponse,
    AdminRequestView,
    AdminReviewerWorkloadResponse,
    AdminSubmissionAttemptListResponse,
    ReassignRequestIn,
)
from app.api.v1.common import (
    ETAG_PATTERN,
    build_page_meta,
    format_etag,
    parse_etag,
    problem_responses,
)
from app.auth.context import ActorContext
from app.domain.enums import AuditAction, RequestStatus, SubmissionOutcome
from app.policies.permissions import Permission
from app.services.admin_service import AdminService
from app.services.query_service import QueryService

router = APIRouter(prefix="/admins", tags=["Ops Admins"])


@router.get(
    "/requests",
    response_model=AdminRequestListResponse,
    summary="List all prior authorization requests across practices",
    description=(
        "Unrestricted operational listing across all practices, members, and reviewers with "
        "optional filters. Writes a HIPAA `request.list_viewed` audit event."
    ),
    responses=problem_responses(401, 403, 422),
)
def list_all_requests(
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
) -> AdminRequestListResponse:
    with transaction(session):
        page = query_service.list_all_requests(
            actor,
            status=status_filter,
            practice_id=practice_id,
            member_id=member_id,
            assigned_reviewer_id=assigned_reviewer_id,
            projection_schema="AdminRequestView",
            limit=limit,
            offset=offset,
        )
        items = [to_admin_request_view(req) for req in page.items]
        return AdminRequestListResponse(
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
    response_model=AdminRequestView,
    summary="Get full details of any prior authorization request",
    description=(
        "Returns the unrestricted operational view of any prior authorization request, including "
        "clinical notes, internal reviewer notes, and attribution. Writes a HIPAA `request.viewed` "
        "audit event."
    ),
    responses=problem_responses(401, 403, 404, 422),
)
def get_admin_request(
    request_id: UUID,
    response: Response,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_ALL_REQUESTS))],
    query_service: Annotated[QueryService, Depends(get_query_service)],
) -> AdminRequestView:
    with transaction(session):
        req = query_service.get_any_request(actor, request_id, projection_schema="AdminRequestView")
        response.headers["ETag"] = format_etag(req.version)
        return to_admin_request_view(req)


@router.post(
    "/requests/{request_id}/reassign",
    response_model=AdminRequestView,
    summary="Reassign, direct-assign, or unassign a prior authorization request",
    description=(
        "Supports three operational transitions on non-terminal requests (D-09):\n"
        "- **Reassign (`in_review -> in_review`):** Provide a new active reviewer UUID.\n"
        "- **Direct-assign (`submitted -> in_review`):** Provide an active reviewer UUID.\n"
        "- **Unassign (`in_review -> submitted`):** Set `target_reviewer_id` to `null`.\n\n"
        "All assignments enforce COI and self-review exclusion (returning `409 "
        "REVIEWER_CONFLICT_OF_INTEREST` and auditing `authz.denied` on conflict), require a "
        "non-empty `reason`, and reject terminal requests with `409 REQUEST_ALREADY_DECIDED`.\n\n"
        "**Optimistic concurrency:** send `If-Match` with the `ETag` from your last read of the "
        "request (`GET /api/v1/admins/requests/{request_id}`). If a reviewer claimed it, another "
        "admin reassigned it, or it was decided since then, the call fails with `412 "
        "VERSION_MISMATCH` instead of overwriting that change. Omitting `If-Match` returns `428`. "
        "The response carries the new `ETag`."
    ),
    responses=problem_responses(
        400,
        401,
        403,
        404,
        409,
        412,
        422,
        428,
        overrides={
            409: (
                "Target reviewer has a Conflict of Interest, request is already decided, "
                "or request is already unassigned."
            ),
        },
    ),
)
def reassign_request(
    request_id: UUID,
    payload: ReassignRequestIn,
    response: Response,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.REASSIGN_REQUEST))],
    admin_service: Annotated[AdminService, Depends(get_admin_service)],
    if_match: Annotated[
        str | None,
        Header(
            alias="If-Match",
            pattern=ETAG_PATTERN,
            description=(
                'The `ETag` (e.g. `"3"`) returned by your last read of this request. '
                "Required: a stale value returns `412`, a missing one `428`."
            ),
        ),
    ] = None,
) -> AdminRequestView:
    if if_match is None:
        raise PreconditionRequiredError(
            "Send If-Match with the ETag from your last read of this request so a concurrent "
            "claim or reassignment is not silently overwritten.",
            errors=[
                ProblemErrorItem(
                    code="IF_MATCH_REQUIRED",
                    pointer="",
                    detail="The If-Match request header is missing.",
                    remediation=(
                        "GET /api/v1/admins/requests/{request_id}, then send its ETag "
                        'header value (e.g. "3") as If-Match.'
                    ),
                )
            ],
        )
    with transaction(session):
        req = admin_service.reassign_request(
            actor,
            request_id,
            target_reviewer_id=payload.target_reviewer_id,
            reason=payload.reason,
            expected_version=parse_etag(if_match),
        )
        response.headers["ETag"] = format_etag(req.version)
        return to_admin_request_view(req)


@router.get(
    "/requests/{request_id}/audit-events",
    response_model=AdminRequestAuditTrailResponse,
    summary="Get chronological compliance audit trail for one request",
    description=(
        "Returns the complete append-only `audit_events` timeline (`occurred_at ASC, id ASC`) "
        "for a single request, answering who submitted, viewed, claimed, reassigned, or decided "
        "it and when. Every read writes an `audit_trail.viewed` audit event."
    ),
    responses=problem_responses(401, 403, 404, 422),
)
def get_request_audit_events(
    request_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_AUDIT_TRAIL))],
    admin_service: Annotated[AdminService, Depends(get_admin_service)],
) -> AdminRequestAuditTrailResponse:
    with transaction(session):
        events = admin_service.get_request_audit_trail(actor, request_id)
        return AdminRequestAuditTrailResponse(
            request_id=request_id,
            events=[to_admin_audit_event_view(event) for event in events],
        )


@router.get(
    "/audit-events",
    response_model=AdminAuditEventListResponse,
    summary="Search global immutable compliance audit events",
    description=(
        "Searches across the append-only `audit_events` ledger by `request_id`, `actor_user_id`, "
        "`action`, `correlation_id`, or `returned_request_id` (GIN JSONB lookup over "
        "`request.list_viewed` events so compliance can answer who ever saw a request via list "
        "endpoints). Every read writes an `audit_trail.viewed` audit event."
    ),
    responses=problem_responses(401, 403, 422),
)
def search_audit_events(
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
) -> AdminAuditEventListResponse:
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
        items = [to_admin_audit_event_view(event) for event in page.items]
        return AdminAuditEventListResponse(
            items=items,
            page=build_page_meta(
                total=page.total,
                limit=page.limit,
                offset=page.offset,
                returned=len(items),
            ),
        )


@router.get(
    "/submission-attempts",
    response_model=AdminSubmissionAttemptListResponse,
    summary="Search zero-PHI submission attempts for Support Desk triage",
    description=(
        "Enables Support Desk engineers to diagnose failed provider submissions by "
        "`correlation_id` (`X-Request-ID`), `practice_id`, `outcome`, or UTC time window "
        "(`from` / `to`) across Gate 1 (`400`/`422`), Gate 2 (`403`), Gate 3 (`422`), conflicts "
        "(`409`), and accepted creations (`201`). Error summaries store strictly `{code, pointer}` "
        "with zero PHI. Every read writes a `submission_attempts.viewed` audit event."
    ),
    responses=problem_responses(401, 403, 422),
)
def search_submission_attempts(
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[
        ActorContext,
        Depends(require_permission(Permission.VIEW_SUBMISSION_ATTEMPTS)),
    ],
    admin_service: Annotated[AdminService, Depends(get_admin_service)],
    correlation_id: Annotated[
        str | None,
        Query(
            pattern=r"^[A-Za-z0-9._-]{1,64}$",
            description="Exact `X-Request-ID` correlation identifier reported by the caller.",
        ),
    ] = None,
    practice_id: Annotated[
        UUID | None,
        Query(description="Filter by submitting practice UUID."),
    ] = None,
    outcome: Annotated[
        SubmissionOutcome | None,
        Query(description="Filter by submission attempt outcome."),
    ] = None,
    from_dt: Annotated[
        datetime | None,
        Query(alias="from", description="Inclusive UTC start timestamp (ISO 8601)."),
    ] = None,
    to_dt: Annotated[
        datetime | None,
        Query(alias="to", description="Inclusive UTC end timestamp (ISO 8601)."),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=200, description="Maximum number of attempts to return (1..200)."),
    ] = 50,
    offset: Annotated[
        int,
        Query(ge=0, description="Zero-based offset for pagination."),
    ] = 0,
) -> AdminSubmissionAttemptListResponse:
    with transaction(session):
        page = admin_service.search_submission_attempts(
            actor,
            correlation_id=correlation_id,
            practice_id=practice_id,
            outcome=outcome,
            from_dt=from_dt,
            to_dt=to_dt,
            limit=limit,
            offset=offset,
        )
        items = [to_admin_submission_attempt_view(attempt) for attempt in page.items]
        return AdminSubmissionAttemptListResponse(
            items=items,
            page=build_page_meta(
                total=page.total,
                limit=page.limit,
                offset=page.offset,
                returned=len(items),
            ),
        )


@router.get(
    "/reviewers/workload",
    response_model=AdminReviewerWorkloadResponse,
    summary="Get real-time reviewer open workload and queue backlog",
    description=(
        "Returns open `in_review` request counts for every active reviewer (including reviewers "
        "with 0 open requests via `LEFT JOIN`) alongside `unassigned_queue_count` (Section 8.2)."
    ),
    responses=problem_responses(401, 403),
)
def get_reviewer_workload(
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[
        ActorContext,
        Depends(require_permission(Permission.VIEW_REVIEWER_WORKLOAD)),
    ],
    admin_service: Annotated[AdminService, Depends(get_admin_service)],
) -> AdminReviewerWorkloadResponse:
    with transaction(session):
        report = admin_service.get_reviewer_workload(actor)
        return to_admin_workload_response(report)


@router.post(
    "/notifications/{outbox_id}/replay",
    response_model=AdminOutboxView,
    summary="Replay a dead-lettered partner webhook notification",
    description=(
        "Resets a `dead_letter` outbox row back to `pending` with `attempt_count = 0` and "
        "`next_attempt_at = now` so the outbox worker re-dispatches the HMAC-SHA256 signed "
        "partner notification (Section 8.1). Returns `409` if the outbox row is not dead-lettered."
    ),
    responses=problem_responses(
        401,
        403,
        404,
        409,
        422,
        overrides={409: "Notification outbox entry is not in `dead_letter` status."},
    ),
)
def replay_notification(
    outbox_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.REPLAY_NOTIFICATIONS))],
    admin_service: Annotated[AdminService, Depends(get_admin_service)],
) -> AdminOutboxView:
    with transaction(session):
        outbox = admin_service.replay_notification(actor, outbox_id)
        return to_admin_outbox_view(outbox)
