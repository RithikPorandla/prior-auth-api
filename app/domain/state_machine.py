"""Pure prior authorization request lifecycle state machine and procedure rollup rules (D-05)."""

from collections.abc import Sequence

from app.api.errors import ConflictError
from app.domain.enums import TERMINAL_STATUSES, ProcedureDecision, RequestStatus

# Explicit transition graph matching docs/system-design.md Section 5.1.
ALLOWED_TRANSITIONS: dict[RequestStatus, frozenset[RequestStatus]] = {
    RequestStatus.SUBMITTED: frozenset({RequestStatus.IN_REVIEW}),
    RequestStatus.IN_REVIEW: frozenset(
        {
            RequestStatus.IN_REVIEW,  # Ops Admin reassignment to another eligible reviewer
            RequestStatus.SUBMITTED,  # Ops Admin unassign back to queue
            RequestStatus.APPROVED,
            RequestStatus.PARTIALLY_APPROVED,
            RequestStatus.DENIED,
        }
    ),
    RequestStatus.APPROVED: frozenset(),
    RequestStatus.PARTIALLY_APPROVED: frozenset(),
    RequestStatus.DENIED: frozenset(),
}


def is_terminal(status: RequestStatus) -> bool:
    """Return True if the request status is final and immutable."""
    return status in TERMINAL_STATUSES


def can_transition(current: RequestStatus, target: RequestStatus) -> bool:
    """Return True iff moving from current -> target is permitted by the lifecycle graph."""
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())


def assert_transition(current: RequestStatus, target: RequestStatus) -> None:
    """Enforce legal lifecycle transitions, raising ConflictError (409) on violation."""
    if is_terminal(current):
        raise ConflictError(
            f"Prior authorization request in terminal status '{current.value}' "
            "is final and immutable.",
            code="REQUEST_ALREADY_DECIDED",
        )
    if not can_transition(current, target):
        raise ConflictError(
            f"Cannot transition prior authorization request "
            f"from '{current.value}' to '{target.value}'.",
            code="INVALID_STATE_TRANSITION",
        )


def compute_request_rollup(decisions: Sequence[ProcedureDecision]) -> RequestStatus:
    """Compute the terminal parent request status from finalized per-procedure decisions (D-05)."""
    if not decisions:
        raise ValueError("Cannot compute request status rollup with zero procedures.")

    decision_set = set(decisions)
    if ProcedureDecision.PENDING in decision_set or not decision_set.issubset(
        {ProcedureDecision.APPROVED, ProcedureDecision.DENIED}
    ):
        raise ValueError("Cannot compute request status rollup while any procedure is pending.")

    if decision_set == {ProcedureDecision.APPROVED}:
        return RequestStatus.APPROVED
    if decision_set == {ProcedureDecision.DENIED}:
        return RequestStatus.DENIED
    return RequestStatus.PARTIALLY_APPROVED
