"""FastAPI dependency providers for settings, DB sessions, JWT auth, and capability checks."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.api.errors import AuthenticationError
from app.api.middleware import extract_or_generate_correlation_id
from app.auth.context import ActorContext
from app.auth.verifier import LocalHS256JwtVerifier, TokenVerifier
from app.config import Settings, get_settings
from app.db.session import SessionLocal
from app.domain.clock import Clock, SystemClock
from app.domain.codes import CodeValidator, RegexCodeValidator
from app.domain.enums import ClinicalCredential, Role
from app.logging import bind_log_context
from app.policies.authorization import require_permission as enforce_permission
from app.policies.permissions import Permission, permissions_for_role
from app.repositories.directory_repo import DirectoryRepository
from app.services.admin_service import AdminService
from app.services.query_service import QueryService
from app.services.review_service import ReviewService
from app.services.submission_service import SubmissionService

bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BearerAuth",
    bearerFormat="JWT",
    description=(
        "Signed Bearer JWT issued by the Oxbridge Identity Service (HS256 locally via "
        "`uv run python scripts/mint_token.py --alias <persona>`; JWKS-verified in AWS)."
    ),
)


def get_settings_dep() -> Settings:
    """Provide cached runtime application settings."""
    return get_settings()


def get_db_session() -> Iterator[Session]:
    """Yield a scoped synchronous SQLAlchemy 2.x session and always close cleanly."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def get_clock() -> Clock:
    """Provide the UTC wall clock (override in tests with FixedClock for timezone boundaries)."""
    return SystemClock()


def get_code_validator() -> CodeValidator:
    """Provide the clinical code validator (swappable for a CMS/AMA catalog implementation)."""
    return RegexCodeValidator()


def get_token_verifier(
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> TokenVerifier:
    """Provide the configured Bearer JWT verifier (D-11)."""
    return LocalHS256JwtVerifier(
        secret=settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )


def get_current_actor(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    session: Annotated[Session, Depends(get_db_session)],
    verifier: Annotated[TokenVerifier, Depends(get_token_verifier)],
) -> ActorContext:
    """Authenticate Bearer JWT and hydrate an authoritative ActorContext from PostgreSQL.

    Verifies BOTH `user.is_active is True` AND `claims.role == Role(user.role)` on every request
    so deactivated accounts or stale role-escalated tokens fail closed with RFC 9457 401.
    """
    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not credentials.credentials.strip()
    ):
        raise AuthenticationError(
            "Bearer authentication token is required.",
            code="MISSING_TOKEN",
        )

    claims = verifier.verify(credentials.credentials)
    directory_repo = DirectoryRepository(session)
    user = directory_repo.get_user_by_id(claims.user_id)

    if user is None:
        raise AuthenticationError(
            "Authenticated user account was not found.",
            code="USER_NOT_FOUND",
        )

    if user.is_active is not True:
        raise AuthenticationError(
            "Authenticated user account is inactive or revoked.",
            code="USER_INACTIVE",
        )

    try:
        db_role = Role(user.role)
    except ValueError as exc:
        raise AuthenticationError(
            "Authenticated user account has an unrecognized role.",
            code="INVALID_USER_ROLE",
        ) from exc

    if claims.role != db_role:
        raise AuthenticationError(
            "Token role claim does not match the user's current active role.",
            code="TOKEN_ROLE_MISMATCH",
        )

    clinical_credential = (
        ClinicalCredential(user.clinical_credential)
        if user.clinical_credential is not None
        else None
    )

    member_id: UUID | None = None
    if db_role is Role.MEMBER:
        member = directory_repo.get_member_by_user_id(user.id)
        if member is not None:
            member_id = member.id

    active_practice_ids: frozenset[UUID] = frozenset()
    if db_role is Role.PROVIDER_STAFF:
        active_practice_ids = directory_repo.get_active_provider_practice_ids(user.id)

    correlation_id = extract_or_generate_correlation_id(request)
    actor = ActorContext(
        user_id=user.id,
        role=db_role,
        permissions=permissions_for_role(db_role),
        correlation_id=correlation_id,
        clinical_credential=clinical_credential,
        member_id=member_id,
        active_practice_ids=active_practice_ids,
    )

    # Persist actor on request.state for access logging & Gate 1 telemetry.
    request.state.actor = actor
    bind_log_context(actor_user_id=str(actor.user_id), actor_role=actor.role.value)
    return actor


def require_permission(permission: Permission) -> Callable[..., ActorContext]:
    """Dependency factory enforcing a granular Permission.* capability (fails closed 403)."""

    def _check_permission(
        actor: Annotated[ActorContext, Depends(get_current_actor)],
    ) -> ActorContext:
        enforce_permission(actor, permission)
        return actor

    return _check_permission


def get_submission_service(
    session: Annotated[Session, Depends(get_db_session)],
    clock: Annotated[Clock, Depends(get_clock)],
    code_validator: Annotated[CodeValidator, Depends(get_code_validator)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> SubmissionService:
    """Provide a request-scoped SubmissionService wired with runtime dependencies."""
    return SubmissionService(
        session,
        clock=clock,
        code_validator=code_validator,
        high_units_threshold=settings.high_units_threshold,
        hard_units_cap=settings.hard_units_cap,
        idempotency_ttl_hours=settings.idempotency_ttl_hours,
    )


def get_review_service(
    session: Annotated[Session, Depends(get_db_session)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> ReviewService:
    """Provide a request-scoped ReviewService."""
    return ReviewService(session, clock=clock)


def get_admin_service(
    session: Annotated[Session, Depends(get_db_session)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> AdminService:
    """Provide a request-scoped AdminService."""
    return AdminService(session, clock=clock)


def get_query_service(
    session: Annotated[Session, Depends(get_db_session)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> QueryService:
    """Provide a request-scoped QueryService."""
    return QueryService(session, clock=clock)
