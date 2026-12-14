"""Pagination envelope and RFC 9457 OpenAPI response helpers (zero domain/PHI DTOs)."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticCustomError

from app.api.errors import PROBLEM_JSON_MEDIA_TYPE, ProblemDetails

# Characters PostgreSQL or the UTF-8 encoder cannot store (NUL, lone surrogates), plus the other
# C0/C1 control characters that have no meaning in clinical or operational free text. Tab, LF
# and CR stay allowed so multi-line notes keep working.
_UNSAFE_TEXT_CHARS: re.Pattern[str] = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]"
)


def contains_unsafe_text(value: str) -> bool:
    """Return True if value holds a control character or lone surrogate we refuse to store."""
    return _UNSAFE_TEXT_CHARS.search(value) is not None


class InboundModel(BaseModel):
    """Base for every request body: rejects unstorable characters in ANY string field with a 422.

    Without this, a NUL in a clinical note passes validation and fails only inside the database
    driver, which surfaces as a 500 (and, for submissions, leaves no support-desk attempt record).
    Applying it at the base class means a new text field is protected without remembering to.
    """

    @field_validator("*", mode="before")
    @classmethod
    def _reject_unsafe_text(cls, value: Any) -> Any:
        if isinstance(value, str) and contains_unsafe_text(value):
            # Never echo the input: it may be PHI.
            raise PydanticCustomError(
                "unsafe_characters",
                "Text contains control characters (such as NUL) or invalid Unicode that "
                "cannot be stored. Remove them and retry.",
            )
        return value


# Strong entity tag carrying the row's optimistic-concurrency `version` (RFC 9110 section 8.8.3).
ETAG_PATTERN = r'^"[0-9]{1,18}"$'


def format_etag(version: int) -> str:
    """Render a request version as a strong ETag, e.g. 3 -> '"3"'."""
    return f'"{version}"'


def parse_etag(value: str) -> int:
    """Parse a strong ETag produced by format_etag (shape already enforced by ETAG_PATTERN)."""
    return int(value.strip('"'))


class PageMeta(BaseModel):
    """Standard pagination metadata envelope shared across list endpoints."""

    model_config = ConfigDict(
        frozen=True,
        json_schema_extra={
            "examples": [
                {
                    "total": 42,
                    "limit": 20,
                    "offset": 0,
                    "has_more": True,
                }
            ]
        },
    )

    total: int = Field(..., ge=0, description="Total number of matching records across all pages.")
    limit: int = Field(..., ge=1, description="Maximum number of records requested in this page.")
    offset: int = Field(..., ge=0, description="Zero-based index of the first returned record.")
    has_more: bool = Field(
        ...,
        description="True when additional matching records exist past `offset + len(items)`.",
    )


def build_page_meta(*, total: int, limit: int, offset: int, returned: int) -> PageMeta:
    """Construct a deterministic PageMeta envelope from repository count and slice bounds."""
    return PageMeta(
        total=total,
        limit=limit,
        offset=offset,
        has_more=(offset + returned) < total,
    )


_DEFAULT_ERROR_DESCRIPTIONS: dict[int, str] = {
    400: "Malformed JSON request body (RFC 9457 `application/problem+json`).",
    401: "Missing, expired, malformed, or revoked Bearer JWT credentials.",
    403: (
        "Authenticated caller lacks required capability, tenant scope, "
        "or has a Conflict of Interest."
    ),
    404: "Requested resource does not exist or is outside the caller's tenant boundary.",
    409: (
        "State transition conflict, concurrent claim race, COI reassignment block, "
        "or idempotency mismatch."
    ),
    412: (
        "`If-Match` version is stale: the resource changed since the caller read it. "
        "Re-read it (the current `ETag` is in the problem detail) and retry."
    ),
    422: "Schema or business validation failed; all actionable errors are returned together.",
    428: "The mandatory `If-Match` header (the `ETag` from the last read) was not sent.",
    500: "Unexpected internal server error (zero-PHI response with `X-Request-ID`).",
}


def problem_responses(
    *status_codes: int,
    overrides: dict[int, str] | None = None,
) -> dict[int | str, dict[str, Any]]:
    """Build OpenAPI 3.1 `responses` mappings documenting RFC 9457 `ProblemDetails` payloads."""
    custom = overrides or {}
    responses: dict[int | str, dict[str, Any]] = {}
    for code in status_codes:
        description = custom.get(code, _DEFAULT_ERROR_DESCRIPTIONS.get(code, "Error response."))
        responses[code] = {
            "model": ProblemDetails,
            "description": description,
            "content": {
                PROBLEM_JSON_MEDIA_TYPE: {
                    "schema": {"$ref": "#/components/schemas/ProblemDetails"},
                }
            },
        }
    return responses
