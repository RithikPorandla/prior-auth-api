"""Granular capability definitions and Role -> Permission matrix (D-13)."""

from enum import StrEnum

from app.domain.enums import Role


class Permission(StrEnum):
    """Explicit capabilities checked across role-scoped routers and services."""

    VIEW_OWN_REQUESTS = "view_own_requests"
    SUBMIT_REQUEST = "submit_request"
    VIEW_PRACTICE_REQUESTS = "view_practice_requests"
    VIEW_REVIEW_QUEUE = "view_review_queue"
    CLAIM_REVIEW_REQUEST = "claim_review_request"
    VIEW_ASSIGNED_REQUESTS = "view_assigned_requests"
    DECIDE_REQUEST = "decide_request"
    VIEW_ALL_REQUESTS = "view_all_requests"
    REASSIGN_REQUEST = "reassign_request"
    VIEW_AUDIT_TRAIL = "view_audit_trail"
    VIEW_SUBMISSION_ATTEMPTS = "view_submission_attempts"
    VIEW_REVIEWER_WORKLOAD = "view_reviewer_workload"
    REPLAY_NOTIFICATIONS = "replay_notifications"


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.MEMBER: frozenset(
        {
            Permission.VIEW_OWN_REQUESTS,
        }
    ),
    Role.PROVIDER_STAFF: frozenset(
        {
            Permission.SUBMIT_REQUEST,
            Permission.VIEW_PRACTICE_REQUESTS,
        }
    ),
    Role.REVIEWER: frozenset(
        {
            Permission.VIEW_REVIEW_QUEUE,
            Permission.CLAIM_REVIEW_REQUEST,
            Permission.VIEW_ASSIGNED_REQUESTS,
            Permission.DECIDE_REQUEST,
        }
    ),
    Role.OPS_ADMIN: frozenset(
        {
            Permission.VIEW_ALL_REQUESTS,
            Permission.REASSIGN_REQUEST,
            Permission.VIEW_AUDIT_TRAIL,
            Permission.VIEW_SUBMISSION_ATTEMPTS,
            Permission.VIEW_REVIEWER_WORKLOAD,
            Permission.REPLAY_NOTIFICATIONS,
        }
    ),
    Role.AUDITOR: frozenset(
        {
            Permission.VIEW_ALL_REQUESTS,
            Permission.VIEW_AUDIT_TRAIL,
        }
    ),
}


def permissions_for_role(role: Role) -> frozenset[Permission]:
    """Fail-closed capability lookup for a canonical user role."""
    return ROLE_PERMISSIONS.get(role, frozenset())
