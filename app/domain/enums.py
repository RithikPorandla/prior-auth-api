"""Canonical domain enumerations aligned with PostgreSQL CHECK constraints."""

from enum import StrEnum


class Role(StrEnum):
    """Canonical user personas supported by Oxbridge Health UM."""

    MEMBER = "member"
    PROVIDER_STAFF = "provider_staff"
    REVIEWER = "reviewer"
    OPS_ADMIN = "ops_admin"
    AUDITOR = "auditor"


class ClinicalCredential(StrEnum):
    """Clinical licensure held by UM reviewers (D-09)."""

    NURSE = "nurse"
    PHYSICIAN = "physician"


class RequestStatus(StrEnum):
    """5-state prior authorization request lifecycle (D-05)."""

    SUBMITTED = "submitted"
    IN_REVIEW = "in_review"
    APPROVED = "approved"
    PARTIALLY_APPROVED = "partially_approved"
    DENIED = "denied"


TERMINAL_STATUSES: frozenset[RequestStatus] = frozenset(
    {
        RequestStatus.APPROVED,
        RequestStatus.PARTIALLY_APPROVED,
        RequestStatus.DENIED,
    }
)


class ProcedureDecision(StrEnum):
    """Per-procedure clinical review outcome."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"


class CodeSystem(StrEnum):
    """Supported medical procedure coding systems (D-12)."""

    CPT = "CPT"
    HCPCS = "HCPCS"


class CoverageStatus(StrEnum):
    """Member coverage policy lifecycle states (D-08)."""

    ACTIVE = "active"
    TERMINATED = "terminated"
    SUSPENDED = "suspended"


class SubmissionOutcome(StrEnum):
    """Sanitized outcome recorded in submission_attempts for support desk diagnostics."""

    ACCEPTED = "accepted"
    REJECTED_MALFORMED = "rejected_malformed"
    REJECTED_VALIDATION = "rejected_validation"
    REJECTED_AUTHZ = "rejected_authz"
    REJECTED_CONFLICT = "rejected_conflict"
    ERROR_INTERNAL = "error_internal"


class OutboxStatus(StrEnum):
    """Transactional outbox delivery states for partner webhooks."""

    PENDING = "pending"
    DELIVERED = "delivered"
    DEAD_LETTER = "dead_letter"


class AuditAction(StrEnum):
    """Immutable compliance event actions logged to audit_events (HIPAA 164.312(b))."""

    REQUEST_SUBMITTED = "request.submitted"
    REQUEST_CLAIMED = "request.claimed"
    REQUEST_REASSIGNED = "request.reassigned"
    REQUEST_UNASSIGNED = "request.unassigned"
    REQUEST_DECIDED = "request.decided"
    REQUEST_VIEWED = "request.viewed"
    REQUEST_LIST_VIEWED = "request.list_viewed"
    AUDIT_TRAIL_VIEWED = "audit_trail.viewed"
    SUBMISSION_ATTEMPTS_VIEWED = "submission_attempts.viewed"
    AUTHZ_DENIED = "authz.denied"
