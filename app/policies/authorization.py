"""Fail-closed RBAC, ABAC, multi-tenant scope, and Conflict of Interest (COI) policies."""

from uuid import UUID

from app.api.errors import AuthorizationError, ConflictError, ConflictOfInterestError
from app.auth.context import ActorContext
from app.domain.enums import RequestStatus
from app.domain.state_machine import is_terminal
from app.policies.permissions import Permission


def require_permission(actor: ActorContext, permission: Permission) -> None:
    """Fail closed with 403 if the actor lacks the required capability."""
    if not actor.has_permission(permission):
        raise AuthorizationError(
            f"Caller lacks required permission '{permission.value}'.",
            code="FORBIDDEN_PERMISSION",
        )


def can_member_view_request(actor: ActorContext, request_member_id: UUID) -> bool:
    """Return True iff the caller is a member viewing their own prior authorization request."""
    return (
        actor.has_permission(Permission.VIEW_OWN_REQUESTS)
        and actor.member_id is not None
        and actor.member_id == request_member_id
    )


def can_provider_view_request(actor: ActorContext, request_practice_id: UUID) -> bool:
    """Return True iff the caller is actively linked to the practice that submitted the request."""
    return (
        actor.has_permission(Permission.VIEW_PRACTICE_REQUESTS)
        and request_practice_id in actor.active_practice_ids
    )


def assert_provider_practice_access(
    actor: ActorContext,
    practice_id: UUID,
    *,
    required_permission: Permission = Permission.SUBMIT_REQUEST,
) -> None:
    """Verify the provider staff caller holds permission and an active link to practice_id."""
    require_permission(actor, required_permission)
    if practice_id not in actor.active_practice_ids:
        raise AuthorizationError(
            "Caller is not actively linked to the specified practice.",
            code="PRACTICE_ACCESS_DENIED",
        )


def assert_no_coi_or_self_review(
    *,
    reviewer_user_id: UUID,
    submitted_by_user_id: UUID,
    has_treating_relationship: bool,
    for_admin_reassignment: bool = False,
) -> None:
    """Enforce individual clinician-patient COI and self-submission exclusion (D-04).

    Raises 403 CONFLICT_OF_INTEREST for reviewer actions, or 409 REVIEWER_CONFLICT_OF_INTEREST
    when an Ops Admin attempts to assign/reassign a conflicted reviewer.
    """
    status_code = 409 if for_admin_reassignment else 403
    code = "REVIEWER_CONFLICT_OF_INTEREST" if for_admin_reassignment else "CONFLICT_OF_INTEREST"

    if has_treating_relationship:
        raise ConflictOfInterestError(
            "Reviewer has a treating clinician relationship with this member "
            "and cannot review this request.",
            code=code,
            status_code=status_code,
        )

    if reviewer_user_id == submitted_by_user_id:
        raise ConflictOfInterestError(
            "Reviewer cannot review a prior authorization request that they submitted.",
            code=code,
            status_code=status_code,
        )


def assert_reviewer_can_claim_request(
    *,
    actor: ActorContext,
    submitted_by_user_id: UUID,
    has_treating_relationship: bool,
) -> None:
    """Verify a reviewer holds claim capability and has no COI/self-review conflict."""
    require_permission(actor, Permission.CLAIM_REVIEW_REQUEST)
    assert_no_coi_or_self_review(
        reviewer_user_id=actor.user_id,
        submitted_by_user_id=submitted_by_user_id,
        has_treating_relationship=has_treating_relationship,
    )


def assert_reviewer_can_view_request(
    *,
    actor: ActorContext,
    assigned_reviewer_id: UUID | None,
    decided_by_user_id: UUID | None,
    submitted_by_user_id: UUID,
    has_treating_relationship: bool,
) -> None:
    """Verify reviewer full-clinical read scope (D-04, D-09).

    Reviewers may view clinical details ONLY for requests currently assigned to them or
    previously decided by them, and NEVER for a patient with whom they have a COI.
    """
    require_permission(actor, Permission.VIEW_ASSIGNED_REQUESTS)
    assert_no_coi_or_self_review(
        reviewer_user_id=actor.user_id,
        submitted_by_user_id=submitted_by_user_id,
        has_treating_relationship=has_treating_relationship,
    )

    is_owner = actor.user_id == assigned_reviewer_id or actor.user_id == decided_by_user_id
    if not is_owner:
        raise AuthorizationError(
            "Reviewer may only view requests currently assigned to or previously decided by them.",
            code="REVIEWER_NOT_ASSIGNED",
        )


def assert_reviewer_can_decide_request(
    *,
    actor: ActorContext,
    request_status: RequestStatus,
    assigned_reviewer_id: UUID | None,
    submitted_by_user_id: UUID,
    has_treating_relationship: bool,
) -> None:
    """Verify reviewer can submit the atomic whole-request decision (D-04, D-05, D-09).

    Enforces capability, COI/self-review (including post-claim relationships), non-terminal
    state, active in_review status, and exact assignment ownership.
    """
    require_permission(actor, Permission.DECIDE_REQUEST)
    assert_no_coi_or_self_review(
        reviewer_user_id=actor.user_id,
        submitted_by_user_id=submitted_by_user_id,
        has_treating_relationship=has_treating_relationship,
    )

    if is_terminal(request_status):
        raise ConflictError(
            f"Prior authorization request in status '{request_status.value}' "
            "is already decided and final.",
            code="REQUEST_ALREADY_DECIDED",
        )

    if request_status is not RequestStatus.IN_REVIEW:
        raise ConflictError(
            "Prior authorization request must be claimed (in_review) "
            "before a decision can be submitted.",
            code="REQUEST_NOT_IN_REVIEW",
        )

    if assigned_reviewer_id != actor.user_id:
        raise AuthorizationError(
            "Only the currently assigned reviewer may submit a decision for this request.",
            code="REVIEWER_NOT_ASSIGNED",
        )
