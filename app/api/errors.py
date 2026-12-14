"""RFC 9457 Problem Details models and zero-PHI domain exception hierarchy."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from app.domain.validation import ValidationIssue

PROBLEM_JSON_MEDIA_TYPE = "application/problem+json"
PROBLEM_TYPE_BASE = "https://api.oxbridgehealth.example/problems"


class ProblemErrorItem(BaseModel):
    """Single actionable error entry inside an RFC 9457 Problem Details payload."""

    model_config = ConfigDict(frozen=True)

    code: str = Field(..., description="Stable machine-readable error code.")
    pointer: str = Field(
        ...,
        description="RFC 6901 JSON Pointer identifying the offending field (or empty string).",
    )
    detail: str = Field(..., description="Human-readable explanation without leaking raw PHI.")
    remediation: str | None = Field(
        default=None,
        description="Concrete step the caller can take to fix this issue.",
    )

    @classmethod
    def from_validation_issue(cls, issue: ValidationIssue) -> ProblemErrorItem:
        return cls(
            code=issue.code,
            pointer=issue.pointer,
            detail=issue.detail,
            remediation=issue.remediation,
        )


class ProblemDetails(BaseModel):
    """RFC 9457 application/problem+json response body."""

    model_config = ConfigDict(frozen=True)

    type: str = Field(..., description="URI reference identifying the problem type.")
    title: str = Field(..., description="Short, human-readable summary of the problem.")
    status: int = Field(..., description="HTTP status code for this occurrence.")
    detail: str = Field(..., description="Human-readable explanation for this occurrence.")
    instance: str = Field(..., description="Request path where the problem occurred.")
    correlation_id: str = Field(
        ...,
        description="End-to-end X-Request-ID correlation identifier for support lookup.",
    )
    errors: list[ProblemErrorItem] = Field(
        default_factory=list,
        description="Complete list of structured field/rule errors (non-short-circuiting).",
    )


def sanitize_error_items(items: Sequence[ProblemErrorItem]) -> list[dict[str, str]]:
    """Strip all prose/input from error items, leaving ONLY {code, pointer} for HIPAA logs/DB."""
    return [{"code": item.code, "pointer": item.pointer} for item in items]


def loc_to_json_pointer(loc: Sequence[str | int]) -> str:
    """Convert a FastAPI/Pydantic error location tuple into an RFC 6901 JSON Pointer."""
    parts = [str(part) for part in loc]
    if parts and parts[0] == "body":
        parts = parts[1:]
    if not parts:
        return ""
    escaped = [part.replace("~", "~0").replace("/", "~1") for part in parts]
    return "/" + "/".join(escaped)


def pydantic_errors_to_problem_items(
    raw_errors: Sequence[Mapping[str, Any]],
) -> list[ProblemErrorItem]:
    """Convert FastAPI/Pydantic validation errors to zero-PHI ProblemErrorItems.

    Intentionally drops raw caller input values (the `input` field) so clinical notes,
    justifications, or demographics never leak into error telemetry.
    """
    items: list[ProblemErrorItem] = []
    for err in raw_errors:
        raw_type = str(err.get("type", "invalid_input"))
        code = "SCHEMA_" + raw_type.upper().replace(".", "_")
        loc = err.get("loc", ())
        pointer = loc_to_json_pointer(loc) if isinstance(loc, (list, tuple)) else ""
        # Use Pydantic's structural message only; never include raw `input` values.
        detail = str(err.get("msg", "Invalid field value."))
        items.append(
            ProblemErrorItem(
                code=code,
                pointer=pointer,
                detail=detail,
                remediation="Review the request schema in /docs and correct the highlighted field.",
            )
        )
    return items


class AppError(Exception):
    """Base structured domain/application error serializable to RFC 9457 Problem Details."""

    default_status_code: int = 500
    default_code: str = "INTERNAL_ERROR"
    default_title: str = "Internal server error"
    default_problem_slug: str = "internal-error"

    def __init__(
        self,
        detail: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        title: str | None = None,
        problem_type: str | None = None,
        errors: Sequence[ProblemErrorItem] = (),
    ) -> None:
        super().__init__(detail)
        self.status_code: int = status_code if status_code is not None else self.default_status_code
        self.code: str = code or self.default_code
        self.title: str = title or self.default_title
        self.detail: str = detail
        self.problem_type: str = problem_type or f"{PROBLEM_TYPE_BASE}/{self.default_problem_slug}"
        self.errors: tuple[ProblemErrorItem, ...] = tuple(errors)

    def sanitized_error_summary(self) -> list[dict[str, str]]:
        """Return zero-PHI [{code, pointer}] records safe for submission_attempts and logs."""
        if self.errors:
            return sanitize_error_items(self.errors)
        return [{"code": self.code, "pointer": ""}]

    def to_problem_details(self, *, instance: str, correlation_id: str) -> ProblemDetails:
        """Render this exception as an RFC 9457 ProblemDetails model."""
        return ProblemDetails(
            type=self.problem_type,
            title=self.title,
            status=self.status_code,
            detail=self.detail,
            instance=instance,
            correlation_id=correlation_id,
            errors=list(self.errors),
        )


class AuthenticationError(AppError):
    """401 Unauthorized: missing, expired, malformed, or revoked credentials."""

    default_status_code = 401
    default_code = "AUTHENTICATION_FAILED"
    default_title = "Authentication failed"
    default_problem_slug = "authentication-failed"


class AuthorizationError(AppError):
    """403 Forbidden: authenticated caller lacks required capability or resource scope."""

    default_status_code = 403
    default_code = "FORBIDDEN"
    default_title = "Access forbidden"
    default_problem_slug = "forbidden"


class ConflictOfInterestError(AppError):
    """403 Forbidden (reviewer action) or 409 Conflict (admin reassignment) on COI / self-review."""

    default_status_code = 403
    default_code = "CONFLICT_OF_INTEREST"
    default_title = "Conflict of interest violation"
    default_problem_slug = "conflict-of-interest"

    def __init__(
        self,
        detail: str,
        *,
        code: str | None = None,
        status_code: int = 403,
        title: str | None = None,
        problem_type: str | None = None,
        errors: Sequence[ProblemErrorItem] = (),
    ) -> None:
        if status_code not in (403, 409):
            raise ValueError("ConflictOfInterestError status_code must be 403 or 409.")
        super().__init__(
            detail,
            code=code,
            status_code=status_code,
            title=title,
            problem_type=problem_type,
            errors=errors,
        )


class NotFoundError(AppError):
    """404 Not Found: resource does not exist or is hidden across tenant boundaries."""

    default_status_code = 404
    default_code = "NOT_FOUND"
    default_title = "Resource not found"
    default_problem_slug = "not-found"


class ConflictError(AppError):
    """409 Conflict: illegal state transition, concurrent claim race, or idempotency mismatch."""

    default_status_code = 409
    default_code = "CONFLICT"
    default_title = "Resource conflict"
    default_problem_slug = "conflict"


class PreconditionFailedError(AppError):
    """412 Precondition Failed: the caller's If-Match version is stale (optimistic concurrency)."""

    default_status_code = 412
    default_code = "VERSION_MISMATCH"
    default_title = "Resource changed since it was read"
    default_problem_slug = "precondition-failed"


class PreconditionRequiredError(AppError):
    """428 Precondition Required: a state-changing call omitted the mandatory If-Match header."""

    default_status_code = 428
    default_code = "IF_MATCH_REQUIRED"
    default_title = "If-Match header required"
    default_problem_slug = "precondition-required"


class ValidationProblemError(AppError):
    """422 Unprocessable Entity: aggregated Gate-3 business rule or decision validation errors."""

    default_status_code = 422
    default_code = "VALIDATION_FAILED"
    default_title = "Validation failed"
    default_problem_slug = "validation-failed"

    @classmethod
    def from_issues(
        cls,
        issues: Sequence[ValidationIssue],
        *,
        title: str = "Prior authorization submission validation failed",
        code: str = "VALIDATION_FAILED",
    ) -> ValidationProblemError:
        items = [ProblemErrorItem.from_validation_issue(issue) for issue in issues]
        count = len(items)
        noun = "issue" if count == 1 else "issues"
        detail = f"{count} validation {noun} must be resolved before this request can be accepted."
        return cls(detail, code=code, title=title, errors=items)
