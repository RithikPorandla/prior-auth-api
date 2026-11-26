"""Pagination envelope and RFC 9457 OpenAPI response helpers (zero domain/PHI DTOs)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.api.errors import PROBLEM_JSON_MEDIA_TYPE, ProblemDetails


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
    422: "Schema or business validation failed; all actionable errors are returned together.",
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
