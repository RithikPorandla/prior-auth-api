"""Provider Office persona HTTP router (`/api/v1/providers`)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response, status
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db_session,
    get_query_service,
    get_submission_service,
    require_permission,
)
from app.api.transaction import transaction
from app.api.v1.common import build_page_meta, problem_responses
from app.api.v1.providers.mapper import to_provider_request_view, to_submit_request_command
from app.api.v1.providers.schemas import (
    ProviderRequestListResponse,
    ProviderRequestView,
    SubmitPriorAuthRequestIn,
)
from app.auth.context import ActorContext
from app.domain.enums import RequestStatus
from app.policies.permissions import Permission
from app.services.query_service import QueryService
from app.services.submission_service import SubmissionService

router = APIRouter(prefix="/providers", tags=["Provider Offices"])


@router.post(
    "/requests",
    response_model=ProviderRequestView,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a prior authorization request",
    description=(
        "Creates a new prior authorization request for an actively linked patient.\n\n"
        "**Two-Phase Validation Gate (D-06):**\n"
        "1. **Gate 1 (Syntax):** Malformed JSON returns `400`; schema violations return `422`. "
        "Both record a zero-PHI `submission_attempts` row for Support Desk triage.\n"
        "2. **Gate 2 (HIPAA Anti-Enumeration):** Verifies an active `patient_practice_links` "
        "record on the practice's local date *before* reading `coverage_policies`. Unlinked "
        "or unknown members fail closed with `403 PATIENT_NOT_LINKED_TO_PRACTICE`.\n"
        "3. **Gate 3 (Full Aggregation):** Evaluates every business rule simultaneously "
        "(timezone DOS window, active coverage on DOS, ICD-10-CM & CPT/HCPCS syntax, duplicate "
        "codes, units `1..999` & `>30` override) and returns all errors in a single `422`.\n\n"
        "**Duplicates (D-07):** An open or decided request from this practice for the same "
        "member, date of service and procedure returns `409 DUPLICATE_REQUEST` (no header "
        "needed); set `distinct_order_reason` to declare a genuinely separate order.\n\n"
        "**Idempotency (D-07):** Supply an optional `Idempotency-Key` header (scoped per practice, "
        "24h TTL). Matching retries replay `201 Created` with `Idempotent-Replayed: true`; "
        "different payloads with the same key return `409 IDEMPOTENCY_KEY_PAYLOAD_MISMATCH`. "
        "Failed `400`/`403`/`422` attempts never burn an idempotency key."
    ),
    responses={
        201: {
            "model": ProviderRequestView,
            "description": "Prior authorization request created (or idempotently replayed).",
            "headers": {
                "Location": {
                    "description": "Canonical URI of the created prior authorization request.",
                    "schema": {"type": "string", "example": "/api/v1/providers/requests/<uuid>"},
                },
                "Idempotent-Replayed": {
                    "description": "Present and set to `true` when replaying a prior `201` result.",
                    "schema": {"type": "string", "enum": ["true"]},
                },
                "X-Request-ID": {
                    "description": "End-to-end correlation identifier echoed for support lookup.",
                    "schema": {"type": "string"},
                },
            },
        },
        **problem_responses(
            400,
            401,
            403,
            409,
            422,
            overrides={
                403: (
                    "Caller lacks `submit_request`, is not linked to `practice_id`, or member "
                    "has no active patient-practice link (`PATIENT_NOT_LINKED_TO_PRACTICE`)."
                ),
                409: (
                    "`DUPLICATE_REQUEST` (same member, date of service and procedure already "
                    "requested by this practice) or `Idempotency-Key` reused with a different "
                    "payload."
                ),
            },
        ),
    },
)
def submit_prior_auth_request(
    payload: SubmitPriorAuthRequestIn,
    response: Response,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.SUBMIT_REQUEST))],
    submission_service: Annotated[SubmissionService, Depends(get_submission_service)],
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            max_length=128,
            pattern=r"^[!-~]{1,128}$",
            description=(
                "Optional partner-generated key (max 128 chars) enabling race-safe retry "
                "idempotency scoped to `(practice_id, Idempotency-Key)` for 24 hours."
            ),
        ),
    ] = None,
) -> ProviderRequestView:
    with transaction(session):
        command = to_submit_request_command(payload)
        result = submission_service.submit_request(
            actor,
            command,
            idempotency_key=idempotency_key,
        )
        response.headers["Location"] = f"/api/v1/providers/requests/{result.request.id}"
        if result.replayed:
            response.headers["Idempotent-Replayed"] = "true"
        return to_provider_request_view(result.request)


@router.get(
    "/requests",
    response_model=ProviderRequestListResponse,
    summary="List practice prior authorization requests",
    description=(
        "Returns paginated prior authorization requests submitted by the caller's active "
        "practice(s). Includes the practice's own clinical notes and official denial reasons, "
        "while excluding internal reviewer notes and reviewer identities. Writes a HIPAA "
        "`request.list_viewed` audit event."
    ),
    responses=problem_responses(401, 403, 422),
)
def list_provider_requests(
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_PRACTICE_REQUESTS))],
    query_service: Annotated[QueryService, Depends(get_query_service)],
    status_filter: Annotated[
        RequestStatus | None,
        Query(alias="status", description="Optional filter by request lifecycle status."),
    ] = None,
    member_id: Annotated[
        UUID | None,
        Query(description="Optional filter by synthetic member UUID."),
    ] = None,
    practice_id: Annotated[
        UUID | None,
        Query(description="Optional filter narrowed to one of the caller's active practices."),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=100, description="Maximum number of items to return (1..100)."),
    ] = 20,
    offset: Annotated[
        int,
        Query(ge=0, description="Zero-based offset for pagination."),
    ] = 0,
) -> ProviderRequestListResponse:
    with transaction(session):
        page = query_service.list_provider_requests(
            actor,
            status=status_filter,
            member_id=member_id,
            practice_id=practice_id,
            limit=limit,
            offset=offset,
        )
        items = [to_provider_request_view(req) for req in page.items]
        return ProviderRequestListResponse(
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
    response_model=ProviderRequestView,
    summary="Get a single practice prior authorization request",
    description=(
        "Returns a provider-safe view of a prior authorization request belonging to the "
        "caller's active practice(s). Requests belonging to other practices return `404 Not Found` "
        "to prevent cross-tenant probing. Writes a HIPAA `request.viewed` audit event."
    ),
    responses=problem_responses(
        401,
        403,
        404,
        422,
        overrides={404: "Request does not exist or belongs to a different practice."},
    ),
)
def get_provider_request(
    request_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    actor: Annotated[ActorContext, Depends(require_permission(Permission.VIEW_PRACTICE_REQUESTS))],
    query_service: Annotated[QueryService, Depends(get_query_service)],
) -> ProviderRequestView:
    with transaction(session):
        req = query_service.get_provider_request(actor, request_id)
        return to_provider_request_view(req)
