"""FastAPI application factory, health probes, RFC 9457 error handlers, and OpenAPI 3.1 config."""

from __future__ import annotations

import inspect
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.deps import (
    get_clock,
    get_db_session,
    get_settings_dep,
    get_token_verifier,
)
from app.api.errors import (
    PROBLEM_JSON_MEDIA_TYPE,
    PROBLEM_TYPE_BASE,
    AppError,
    AuthenticationError,
    ProblemDetails,
    ProblemErrorItem,
    pydantic_errors_to_problem_items,
    sanitize_error_items,
)
from app.api.middleware import (
    HIPAA_SECURITY_HEADERS,
    REQUEST_ID_HEADER,
    RequestContextMiddleware,
    apply_response_security_headers,
    extract_or_generate_correlation_id,
    resolve_route_template,
)
from app.api.v1 import v1_router
from app.auth.verifier import LocalHS256JwtVerifier, TokenVerifier
from app.config import Settings, get_settings
from app.domain.clock import Clock, SystemClock
from app.domain.enums import Role, SubmissionOutcome
from app.logging import configure_logging, get_logger
from app.repositories.directory_repo import DirectoryRepository
from app.services.submission_service import record_malformed_or_schema_failure

logger = get_logger(__name__)

_MALFORMED_JSON_ERROR_TYPES: frozenset[str] = frozenset({"json_invalid", "value_error.jsondecode"})
_PROVIDER_SUBMISSION_PATH = "/api/v1/providers/requests"

API_DESCRIPTION = """
Oxbridge Health Utilization Management (UM) Prior Authorization API.

## Architecture & Role Isolation
Every user persona operates under an isolated `/api/v1/<persona>` namespace backed by granular
`Permission.*` capabilities and explicit allowlist Pydantic response projections:
- **Members (`/api/v1/members`)**: Own requests and per-procedure outcomes only (never clinical
  notes, denial reasons, internal reviewer notes, or reviewer identities).
- **Provider Offices (`/api/v1/providers`)**: Practice-scoped submissions and reads (own clinical
  notes and official denial reasons; never internal reviewer notes or reviewer identities).
- **Reviewers (`/api/v1/reviewers`)**: Non-clinical COI-filtered queue, `SKIP LOCKED` atomic claim,
  full clinical detail post-claim, and atomic whole-request decisions.
- **Ops Admins (`/api/v1/admins`)**: Global read, COI-checked reassignment/unassignment, immutable
  audit trail search, zero-PHI Support Desk submission diagnostics, reviewer workload, and
  dead-letter webhook replay.
- **Auditors (`/api/v1/auditors`)**: Strictly read-only compliance seam (zero mutation endpoints).

## Authentication (`Authorization: Bearer <JWT>`)
All `/api/v1/*` endpoints require a signed Bearer JWT verified against PostgreSQL (`users.is_active`
and `claims.role == user.role`). For local development, mint tokens with:
```bash
uv run python scripts/mint_token.py --alias provider-maine
```

## Correlation (`X-Request-ID`) & Support Diagnostics
Pass an optional `X-Request-ID` header matching `^[A-Za-z0-9._-]{1,64}$` (otherwise a UUIDv4 is
generated). Every response echoes `X-Request-ID` and embeds `correlation_id` in RFC 9457 error
bodies. Every provider submission attempt — including malformed JSON (`400`), schema failures
(`422`), Gate 2 linkage denials (`403`), Gate 3 domain errors (`422`), and idempotency conflicts
(`409`) — is persisted without PHI for Support Desk lookup.

## Two-Phase Submission Gate & Idempotency
1. **Gate 1 (Syntax):** Malformed JSON (`400`) or schema violations (`422`).
2. **Gate 2 (HIPAA Anti-Enumeration):** Verifies an active `patient_practice_links` record on the
   practice-local date *before* reading `coverage_policies` (`403 PATIENT_NOT_LINKED_TO_PRACTICE`).
3. **Gate 3 (Full Aggregation):** Evaluates every business rule simultaneously (nationwide DOS
   timezone window, active coverage on DOS, ICD-10-CM & CPT/HCPCS syntax, duplicate codes, units
   `1..999` & `>30` override) and returns all actionable errors in one RFC 9457 `422` response.

Duplicates are rejected by default, with or without a key: if the practice already has an open or
decided request for the same member, date of service and procedure, the submission returns
`409 DUPLICATE_REQUEST` naming the existing request. Declare a genuinely separate order with
`distinct_order_reason`. Also send an `Idempotency-Key` header (24-hour TTL per practice;
persisted only on `201 Created`) so a retry gets the original `201` back with
`Idempotent-Replayed: true`; a different payload under the same key returns `409 Conflict`.

## Transactions & Concurrency
Each call commits exactly once, after its response is built. Admin reassignment requires
`If-Match` with the `ETag` from the last read (`412` if the request changed meanwhile).

## Partner Webhook Notifications (Transactional Outbox)
When a request reaches a terminal decision (`approved`, `partially_approved`, or `denied`) and the
submitting practice has a `webhook_url`, a HIPAA-safe thin event payload is enqueued in the same
ACID transaction and delivered with HMAC-SHA256 signing:
- `X-Oxbridge-Event-Id`: `<outbox_uuid>` (idempotent delivery key)
- `X-Oxbridge-Signature`: `t=<unix_timestamp>,v1=<hex(HMAC-SHA256(secret, f"{t}.{raw_body}"))>`
- Payload contains metadata + `details_url` only (no clinical notes or patient demographics).
""".strip()

OPENAPI_TAGS: list[dict[str, str]] = [
    {
        "name": "Health",
        "description": "Public zero-PHI liveness and PostgreSQL readiness probes.",
    },
    {
        "name": "Members",
        "description": "Strict least-privilege read views for authenticated health plan members.",
    },
    {
        "name": "Provider Offices",
        "description": "Prior authorization submission, idempotency, and practice-scoped reads.",
    },
    {
        "name": "Reviewers",
        "description": "COI-filtered non-clinical queue, atomic claims, and clinical decisions.",
    },
    {
        "name": "Ops Admins",
        "description": "Operational read, reassignment, compliance audit, support, and replay.",
    },
    {
        "name": "Auditors",
        "description": "Strictly read-only compliance projections and immutable audit access.",
    },
]


class HealthLiveResponse(BaseModel):
    """Liveness probe response."""

    model_config = ConfigDict(frozen=True)

    status: str = Field(..., examples=["ok"], description="Process liveness indicator.")


class HealthReadyResponse(BaseModel):
    """Readiness probe response confirming PostgreSQL connectivity."""

    model_config = ConfigDict(frozen=True)

    status: str = Field(..., examples=["ready"], description="Service readiness indicator.")


def _parse_optional_uuid(raw: Any) -> UUID | None:
    if isinstance(raw, UUID):
        return raw
    if isinstance(raw, str):
        try:
            return UUID(raw.strip())
        except ValueError:
            return None
    return None


def _parse_optional_date(raw: Any) -> date | None:
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw.strip())
        except ValueError:
            return None
    return None


def _resolve_settings(app: FastAPI) -> Settings:
    override = app.dependency_overrides.get(get_settings_dep)
    if override is not None:
        resolved: Settings = override()
        return resolved
    return get_settings()


def _resolve_clock(app: FastAPI) -> Clock:
    override = app.dependency_overrides.get(get_clock)
    if override is not None:
        resolved: Clock = override()
        return resolved
    return SystemClock()


def _resolve_verifier(app: FastAPI) -> TokenVerifier:
    override = app.dependency_overrides.get(get_token_verifier)
    if override is not None:
        resolved: TokenVerifier = override()
        return resolved
    settings = _resolve_settings(app)
    return LocalHS256JwtVerifier(
        secret=settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )


@contextmanager
def _open_independent_session(app: FastAPI) -> Iterator[Session]:
    """Open an independent DB session honoring `app.dependency_overrides[get_db_session]`."""
    provider = app.dependency_overrides.get(get_db_session, get_db_session)
    result = provider()
    if inspect.isgenerator(result):
        session: Session = next(result)
        try:
            yield session
        finally:
            try:
                next(result)
            except StopIteration:
                pass
            except Exception:
                session.close()
    else:
        yield result


def _extract_gate1_submission_context(
    app: FastAPI,
    request: Request,
    exc: RequestValidationError,
    session: Session,
) -> tuple[UUID | None, UUID | None, str | None, UUID | None, date | None]:
    """Best-effort extraction of actor, practice, idempotency key, member, and DOS for Gate 1."""
    actor = getattr(request.state, "actor", None)
    actor_user_id: UUID | None = None
    inferred_practice_id: UUID | None = None

    if actor is not None:
        actor_user_id = actor.user_id
        if len(actor.active_practice_ids) == 1:
            inferred_practice_id = next(iter(actor.active_practice_ids))
    else:
        auth_header = request.headers.get("Authorization", "")
        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            verifier = _resolve_verifier(app)
            try:
                claims = verifier.verify(token.strip())
            except AuthenticationError:
                claims = None
            if claims is not None:
                actor_user_id = claims.user_id
                directory_repo = DirectoryRepository(session)
                user = directory_repo.get_active_user_by_id(claims.user_id)
                if user is not None and user.role == Role.PROVIDER_STAFF.value:
                    active_practice_ids = directory_repo.get_active_provider_practice_ids(user.id)
                    if len(active_practice_ids) == 1:
                        inferred_practice_id = next(iter(active_practice_ids))

    raw_idem = request.headers.get("Idempotency-Key")
    idempotency_key = raw_idem.strip() if raw_idem and raw_idem.strip() else None

    body_practice_id: UUID | None = None
    member_id_attempted: UUID | None = None
    planned_date_of_service: date | None = None
    if isinstance(exc.body, Mapping):
        body_practice_id = _parse_optional_uuid(exc.body.get("practice_id"))
        member_id_attempted = _parse_optional_uuid(exc.body.get("member_id"))
        planned_date_of_service = _parse_optional_date(exc.body.get("planned_date_of_service"))

    resolved_practice_id = body_practice_id or inferred_practice_id
    return (
        actor_user_id,
        resolved_practice_id,
        idempotency_key,
        member_id_attempted,
        planned_date_of_service,
    )


def _problem_response(
    problem: ProblemDetails,
    *,
    request_path: str,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    headers: dict[str, str] = {}
    apply_response_security_headers(
        headers,
        correlation_id=problem.correlation_id,
        path=request_path,
    )
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(
        status_code=problem.status,
        content=problem.model_dump(mode="json"),
        media_type=PROBLEM_JSON_MEDIA_TYPE,
        headers=headers,
    )


def _install_openapi_31_customization(app: FastAPI) -> None:
    """Normalize OpenAPI 3.1 error responses to strictly use RFC 9457 `ProblemDetails`."""

    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema

        schema = get_openapi(
            title=app.title,
            version=app.version,
            openapi_version=app.openapi_version,
            summary=app.summary,
            description=app.description,
            routes=app.routes,
            tags=app.openapi_tags,
        )

        components = schema.setdefault("components", {})
        schemas = components.setdefault("schemas", {})

        # Ensure ProblemDetails & ProblemErrorItem are always present in components/schemas.
        problem_schema = ProblemDetails.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        defs = problem_schema.pop("$defs", {})
        for def_name, def_body in defs.items():
            schemas.setdefault(def_name, def_body)
        schemas["ProblemDetails"] = problem_schema

        problem_ref = {"$ref": "#/components/schemas/ProblemDetails"}

        for path_item in schema.get("paths", {}).values():
            if not isinstance(path_item, dict):
                continue
            for operation in path_item.values():
                if not isinstance(operation, dict):
                    continue
                responses = operation.get("responses")
                if not isinstance(responses, dict):
                    continue
                for status_str, resp_obj in list(responses.items()):
                    if not isinstance(resp_obj, dict):
                        continue
                    if status_str.startswith(("4", "5")):
                        resp_obj["content"] = {
                            PROBLEM_JSON_MEDIA_TYPE: {
                                "schema": problem_ref,
                            }
                        }

        # Remove unused FastAPI default validation schemas replaced by RFC 9457 ProblemDetails.
        schemas.pop("HTTPValidationError", None)
        schemas.pop("ValidationError", None)

        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]


def create_app() -> FastAPI:
    """Create and configure the Oxbridge Health Prior Authorization FastAPI application."""
    settings = get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title="Oxbridge Health Prior Authorization API",
        version="1.0.0",
        summary="HIPAA-safe, role-isolated Utilization Management Prior Authorization API.",
        description=API_DESCRIPTION,
        openapi_tags=OPENAPI_TAGS,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    app.add_middleware(RequestContextMiddleware)

    # ------------------------------------------------------------------
    # Public Zero-PHI Health Endpoints
    # ------------------------------------------------------------------

    @app.get(
        "/health/live",
        response_model=HealthLiveResponse,
        tags=["Health"],
        summary="Liveness probe",
        description="Zero-PHI process liveness check for ECS/App Runner/Docker health checks.",
    )
    def health_live() -> HealthLiveResponse:
        return HealthLiveResponse(status="ok")

    @app.get(
        "/health/ready",
        response_model=HealthReadyResponse,
        tags=["Health"],
        summary="Readiness probe",
        description="Executes `SELECT 1` against PostgreSQL 16 and returns `200` or `503`.",
        responses={
            503: {
                "model": ProblemDetails,
                "description": "Database readiness probe failed.",
            }
        },
    )
    def health_ready(
        request: Request,
        session: Annotated[Session, Depends(get_db_session)],
    ) -> HealthReadyResponse | JSONResponse:
        try:
            session.execute(text("SELECT 1")).scalar_one()
        except Exception as exc:
            correlation_id = extract_or_generate_correlation_id(request)
            logger.error(
                "health.ready_failed",
                correlation_id=correlation_id,
                error_type=type(exc).__name__,
            )
            problem = ProblemDetails(
                type=f"{PROBLEM_TYPE_BASE}/service-unavailable",
                title="Service unavailable",
                status=503,
                detail="PostgreSQL readiness check failed.",
                instance=request.url.path,
                correlation_id=correlation_id,
                errors=[
                    ProblemErrorItem(
                        code="DATABASE_UNAVAILABLE",
                        pointer="",
                        detail="The backing PostgreSQL database is not reachable.",
                        remediation="Retry shortly or inspect database container health.",
                    )
                ],
            )
            return _problem_response(problem, request_path=request.url.path)
        return HealthReadyResponse(status="ready")

    # ------------------------------------------------------------------
    # Global RFC 9457 (application/problem+json) Exception Handlers
    # ------------------------------------------------------------------

    @app.exception_handler(AppError)
    def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        correlation_id = extract_or_generate_correlation_id(request)
        problem = exc.to_problem_details(
            instance=request.url.path,
            correlation_id=correlation_id,
        )
        return _problem_response(problem, request_path=request.url.path)

    @app.exception_handler(RequestValidationError)
    def handle_request_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        correlation_id = extract_or_generate_correlation_id(request)
        raw_errors = exc.errors()
        is_malformed_json = any(
            str(err.get("type", "")) in _MALFORMED_JSON_ERROR_TYPES for err in raw_errors
        )

        if is_malformed_json:
            http_status = 400
            outcome = SubmissionOutcome.REJECTED_MALFORMED
            items = [
                ProblemErrorItem(
                    code="MALFORMED_JSON",
                    pointer="",
                    detail="Request body could not be parsed as valid JSON.",
                    remediation=(
                        "Verify JSON syntax and Content-Type: application/json header, then retry."
                    ),
                )
            ]
            problem = ProblemDetails(
                type=f"{PROBLEM_TYPE_BASE}/malformed-request",
                title="Malformed JSON request body",
                status=400,
                detail="Request body contains invalid JSON syntax.",
                instance=request.url.path,
                correlation_id=correlation_id,
                errors=items,
            )
        else:
            http_status = 422
            outcome = SubmissionOutcome.REJECTED_VALIDATION
            items = pydantic_errors_to_problem_items(raw_errors)
            count = len(items)
            noun = "issue" if count == 1 else "issues"
            problem = ProblemDetails(
                type=f"{PROBLEM_TYPE_BASE}/validation-failed",
                title="Request schema validation failed",
                status=422,
                detail=(
                    f"{count} schema validation {noun} must be resolved before this request "
                    "can be accepted."
                ),
                instance=request.url.path,
                correlation_id=correlation_id,
                errors=items,
            )

        if (
            request.method.upper() == "POST"
            and request.url.path.rstrip("/") == _PROVIDER_SUBMISSION_PATH
        ):
            try:
                clock = _resolve_clock(app)
                with _open_independent_session(app) as telemetry_session:
                    (
                        actor_user_id,
                        practice_id,
                        idempotency_key,
                        member_id_attempted,
                        planned_date_of_service,
                    ) = _extract_gate1_submission_context(app, request, exc, telemetry_session)
                    record_malformed_or_schema_failure(
                        telemetry_session,
                        correlation_id=correlation_id,
                        http_status=http_status,
                        outcome=outcome,
                        error_summary=sanitize_error_items(items),
                        practice_id=practice_id,
                        actor_user_id=actor_user_id,
                        idempotency_key=idempotency_key,
                        member_id_attempted=member_id_attempted,
                        planned_date_of_service=planned_date_of_service,
                        clock=clock,
                    )
                    telemetry_session.commit()
            except Exception as db_exc:
                # Zero-PHI log: record exception class only, never message/traceback.
                logger.warning(
                    "submission.gate1_telemetry_failed",
                    correlation_id=correlation_id,
                    error_type=type(db_exc).__name__,
                )

        return _problem_response(problem, request_path=request.url.path)

    @app.exception_handler(StarletteHTTPException)
    def handle_starlette_http_exception(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        correlation_id = extract_or_generate_correlation_id(request)
        status_code = int(exc.status_code)
        detail = str(exc.detail) if exc.detail else "HTTP error occurred."
        code = f"HTTP_{status_code}"
        title = "Resource not found" if status_code == 404 else "HTTP request error"
        problem = ProblemDetails(
            type=f"{PROBLEM_TYPE_BASE}/http-{status_code}",
            title=title,
            status=status_code,
            detail=detail,
            instance=request.url.path,
            correlation_id=correlation_id,
            errors=[
                ProblemErrorItem(
                    code=code,
                    pointer="",
                    detail=detail,
                )
            ],
        )
        return _problem_response(problem, request_path=request.url.path)

    @app.exception_handler(Exception)
    def handle_unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        correlation_id = extract_or_generate_correlation_id(request)
        route_template = resolve_route_template(request.scope, request.url.path)

        # HIPAA guarantee: log ONLY safe operational metadata — never exc message or traceback!
        logger.error(
            "unhandled_exception",
            error_type=type(exc).__name__,
            correlation_id=correlation_id,
            route_template=route_template,
        )

        problem = ProblemDetails(
            type=f"{PROBLEM_TYPE_BASE}/internal-error",
            title="Internal server error",
            status=500,
            detail=(
                "An unexpected internal error occurred. Provide the correlation_id when "
                "contacting Oxbridge Health Support."
            ),
            instance=request.url.path,
            correlation_id=correlation_id,
            errors=[
                ProblemErrorItem(
                    code="INTERNAL_ERROR",
                    pointer="",
                    detail="An unexpected server error prevented completing this request.",
                    remediation="Retry the request or contact support with your X-Request-ID.",
                )
            ],
        )

        # Explicitly attach X-Request-ID and HIPAA no-cache headers (runs in ServerErrorMiddleware).
        headers = {
            REQUEST_ID_HEADER: correlation_id,
            **HIPAA_SECURITY_HEADERS,
        }
        return JSONResponse(
            status_code=500,
            content=problem.model_dump(mode="json"),
            media_type=PROBLEM_JSON_MEDIA_TYPE,
            headers=headers,
        )

    app.include_router(v1_router)
    _install_openapi_31_customization(app)
    return app


app = create_app()
