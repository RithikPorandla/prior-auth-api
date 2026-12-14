"""Reviewer persona HTTP router (`/api/v1/reviewers`)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from app.api.deps import get_db_session, get_query_service, get_review_service, require_permission
from app.api.transaction import transaction
from app.api.v1.common import build_page_meta, problem_responses
from app.api.v1.reviewers.mapper import (
    to_procedure_decision_inputs,
    to_reviewer_queue_item_view,
    to_reviewer_request_view,
)
from app.api.v1.reviewers.schemas import (
    ReviewerQueueListResponse,
    ReviewerRequestListResponse,
    ReviewerRequestView,
    SubmitDecisionIn,
)
from app.auth.context import ActorContext
from app.domain.enums import RequestStatus
from app.policies.permissions import Permission
from app.services.query_service import QueryService
from app.services.review_service import ReviewService

router = APIRouter(prefix="/reviewers", tags=["Reviewers"])


@router.get(
    "/queue",
    response_model=ReviewerQueueListResponse,
    summary="View unassigned review queue (non-clinical summary)",
    description=(
        "Returns unassigned (`submitted`) requests ordered urgently by "
        "`planned_date_of_service ASC, created_at ASC, id ASC`. Requests for patients with whom "
        "the caller has any active or historical treating relationship (COI) or that the caller "
        "submitted are automatically excluded. Returns **non-clinical summary metadata only** "
        "(no `clinical_note` or `high_units_justification` pre-claim)."
    ),
    responses=problem_responses(401, 403, 422),
)
def list_review_queue(
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_REVIEW_QUEUE))],
    review_service: Annotated[ReviewService, Depends(get_review_service)],
    limit: Annotated[
        int,
        Query(ge=1, le=100, description="Maximum number of queue items to return (1..100)."),
    ] = 20,
    offset: Annotated[
        int,
        Query(ge=0, description="Zero-based offset for pagination."),
    ] = 0,
) -> ReviewerQueueListResponse:
    with transaction(session):
        page = review_service.list_queue(actor, limit=limit, offset=offset)
        items = [to_reviewer_queue_item_view(row) for row in page.items]
        return ReviewerQueueListResponse(
            items=items,
            page=build_page_meta(
                total=page.total,
                limit=page.limit,
                offset=page.offset,
                returned=len(items),
            ),
        )


@router.post(
    "/queue/claim",
    response_model=None,
    summary="Atomically claim next eligible request from the queue",
    description=(
        "Uses PostgreSQL `SELECT ... FOR UPDATE SKIP LOCKED` ordered by "
        "`planned_date_of_service ASC, created_at ASC, id ASC` to claim the next COI-eligible "
        "unassigned request without race conditions. Returns `200 OK` with full clinical "
        "`ReviewerRequestView`, or `204 No Content` when no eligible requests remain."
    ),
    responses={
        200: {
            "model": ReviewerRequestView,
            "description": "Next eligible request claimed and transitioned to `in_review`.",
        },
        204: {
            "description": "No eligible unassigned requests remain in the queue for this reviewer.",
        },
        **problem_responses(401, 403),
    },
)
def claim_next_from_queue(
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.CLAIM_REVIEW_REQUEST))],
    review_service: Annotated[ReviewService, Depends(get_review_service)],
) -> ReviewerRequestView | Response:
    with transaction(session):
        req = review_service.claim_next(actor)
        if req is None:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        return to_reviewer_request_view(req)


@router.post(
    "/requests/{request_id}/claim",
    response_model=ReviewerRequestView,
    summary="Atomically claim a specific unassigned request by ID",
    description=(
        "Locks the target request `FOR UPDATE`, verifies no Conflict of Interest (active or "
        "historical treating relationship) or self-submission, transitions "
        "`submitted -> in_review`, and records a `request.claimed` audit event. Returns "
        "`403 CONFLICT_OF_INTEREST` on COI (logged to `audit_events`) or `409` if already "
        "claimed/decided."
    ),
    responses=problem_responses(
        401,
        403,
        404,
        409,
        422,
        overrides={
            403: "Caller lacks claim permission or has a Conflict of Interest with this member.",
            409: "Request was already claimed by another reviewer or is already decided.",
        },
    ),
)
def claim_request_by_id(
    request_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.CLAIM_REVIEW_REQUEST))],
    review_service: Annotated[ReviewService, Depends(get_review_service)],
) -> ReviewerRequestView:
    with transaction(session):
        req = review_service.claim_by_id(actor, request_id)
        return to_reviewer_request_view(req)


@router.get(
    "/requests",
    response_model=ReviewerRequestListResponse,
    summary="List requests assigned to or previously decided by the reviewer",
    description=(
        "Returns paginated full clinical projections for requests currently assigned to or "
        "previously decided by the authenticated reviewer (excluding any COI records). Writes "
        "a HIPAA `request.list_viewed` audit event."
    ),
    responses=problem_responses(401, 403, 422),
)
def list_reviewer_requests(
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_ASSIGNED_REQUESTS))],
    query_service: Annotated[QueryService, Depends(get_query_service)],
    status_filter: Annotated[
        RequestStatus | None,
        Query(alias="status", description="Optional filter by request lifecycle status."),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=100, description="Maximum number of items to return (1..100)."),
    ] = 20,
    offset: Annotated[
        int,
        Query(ge=0, description="Zero-based offset for pagination."),
    ] = 0,
) -> ReviewerRequestListResponse:
    with transaction(session):
        page = query_service.list_reviewer_requests(
            actor,
            status=status_filter,
            limit=limit,
            offset=offset,
        )
        items = [to_reviewer_request_view(req) for req in page.items]
        return ReviewerRequestListResponse(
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
    response_model=ReviewerRequestView,
    summary="Get full clinical details for an assigned or decided request",
    description=(
        "Returns full clinical details, coverage policy status, and internal notes for a request "
        "currently assigned to or previously decided by the caller. Returns `403` (and logs an "
        "`authz.denied` audit event) if the caller has a COI or is not the assigned/deciding "
        "reviewer. Writes a HIPAA `request.viewed` audit event on success."
    ),
    responses=problem_responses(
        401,
        403,
        404,
        422,
        overrides={
            403: "Conflict of Interest or request is not assigned to / decided by this reviewer.",
        },
    ),
)
def get_reviewer_request(
    request_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_ASSIGNED_REQUESTS))],
    query_service: Annotated[QueryService, Depends(get_query_service)],
) -> ReviewerRequestView:
    with transaction(session):
        req = query_service.get_reviewer_request(actor, request_id)
        return to_reviewer_request_view(req)


@router.post(
    "/requests/{request_id}/decision",
    response_model=ReviewerRequestView,
    summary="Submit atomic whole-request clinical decision",
    description=(
        "Atomically records per-procedure `approved`/`denied` outcomes (requiring a non-empty "
        "`denial_reason` on every denial), computes the parent rollup (`approved`, "
        "`partially_approved`, or `denied`), appends the immutable `request.decided` audit event, "
        "and enqueues a HIPAA-safe thin partner webhook in `notification_outbox` — all inside "
        "one ACID transaction enforced by PostgreSQL deferred constraint triggers. Terminal "
        "decisions are strictly immutable (`409 REQUEST_ALREADY_DECIDED`)."
    ),
    responses=problem_responses(
        400,
        401,
        403,
        404,
        409,
        422,
        overrides={
            403: "Conflict of Interest or caller is not the currently assigned reviewer.",
            409: "Request is not `in_review` or has already reached a final terminal decision.",
            422: (
                "Decision payload validation failed (missing procedure decision, unknown/duplicate "
                "procedure ID, missing denial reason, or denial reason on an approved procedure)."
            ),
        },
    ),
)
def submit_decision(
    request_id: UUID,
    payload: SubmitDecisionIn,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.DECIDE_REQUEST))],
    review_service: Annotated[ReviewService, Depends(get_review_service)],
) -> ReviewerRequestView:
    with transaction(session):
        decisions = to_procedure_decision_inputs(payload)
        req = review_service.submit_decision(
            actor,
            request_id,
            decisions=decisions,
            decision_summary=payload.decision_summary,
        )
        return to_reviewer_request_view(req)
