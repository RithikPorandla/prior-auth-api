"""Shared pytest fixtures for PostgreSQL 16 integration, DB invariant, and API tests.

Important:
- Pure unit tests (`tests/test_domain_unit.py`) do not request database fixtures, so none of
  the DB fixtures below are `autouse=True`. Pure unit tests therefore remain completely
  offline/sandbox-safe.
- Database fixtures connect strictly to `TEST_DATABASE_URL` (defaulting to `oxbridge_pa_test`,
  never the dev database `oxbridge_pa`), ensure Alembic migrations are at `head`, and perform a
  clean per-test `TRUNCATE ... RESTART IDENTITY CASCADE` + synthetic re-seed via
  `app.db.seed.seed_database`.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jwt
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import get_clock, get_db_session
from app.config import get_settings
from app.db.seed import SEED_USER_BY_ALIAS, seed_database
from app.db.session import create_session_factory
from app.domain.clock import Clock
from app.main import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent

# All 13 application tables in dependency-safe order (TRUNCATE ... CASCADE handles FKs cleanly
# and bypasses row-level BEFORE DELETE immutability triggers).
ALL_TABLES: tuple[str, ...] = (
    "notification_outbox",
    "idempotency_keys",
    "submission_attempts",
    "audit_events",
    "prior_auth_procedures",
    "prior_auth_requests",
    "coverage_policies",
    "clinician_patient_relationships",
    "patient_practice_links",
    "provider_practice_links",
    "members",
    "practices",
    "users",
)

TRUNCATE_ALL_SQL = text(f"TRUNCATE TABLE {', '.join(ALL_TABLES)} RESTART IDENTITY CASCADE;")
RESET_REQUEST_NUMBER_SEQ_SQL = text("ALTER SEQUENCE pa_request_number_seq RESTART WITH 1;")


def resolve_test_database_url() -> str:
    """Resolve the PostgreSQL 16 test database URL (never falling back to dev DATABASE_URL)."""
    env_url = os.environ.get("TEST_DATABASE_URL")
    if env_url and env_url.strip():
        return env_url.strip()
    return get_settings().test_database_url


def run_alembic_upgrade_head(database_url: str) -> None:
    """Apply Alembic migrations to `head` against the specified test database URL."""
    alembic_cfg = Config(str(REPO_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("path_separator", "os")
    alembic_cfg.set_main_option("script_location", str(REPO_ROOT / "app" / "db" / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(alembic_cfg, "head")


def reset_and_seed_database(engine: Engine) -> dict[str, int]:
    """Truncate all tables, reset sequences, and re-seed deterministic synthetic fixtures."""
    with engine.begin() as conn:
        conn.execute(TRUNCATE_ALL_SQL)
        conn.execute(RESET_REQUEST_NUMBER_SEQ_SQL)

    factory = create_session_factory(engine)
    with factory() as session:
        summary = seed_database(session)
        session.commit()
        return summary


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """PostgreSQL 16 connection URL dedicated to automated tests."""
    return resolve_test_database_url()


@pytest.fixture(scope="session")
def db_engine(test_database_url: str) -> Iterator[Engine]:
    """Session-scoped PostgreSQL 16 engine with migrations verified at `head`.

    Configured with a generous connection pool so multi-threaded concurrency tests
    (`FOR UPDATE SKIP LOCKED`, concurrent claims, idempotency races) run without pool starvation.
    `echo=False` is mandatory to uphold HIPAA zero-PHI logging.
    """
    run_alembic_upgrade_head(test_database_url)
    engine = create_engine(
        test_database_url,
        echo=False,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
    )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def seeded_db(db_engine: Engine) -> dict[str, int]:
    """Per-test clean database reset (TRUNCATE + RESTART IDENTITY) and synthetic re-seed."""
    return reset_and_seed_database(db_engine)


@pytest.fixture
def session_factory(
    db_engine: Engine,
    seeded_db: dict[str, int],
) -> sessionmaker[Session]:
    """Multi-connection session factory backed by a cleanly reset and seeded test database."""
    _ = seeded_db
    return create_session_factory(db_engine)


@pytest.fixture
def db_session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Per-test SQLAlchemy session with guaranteed rollback/close cleanup on teardown."""
    session = session_factory()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def mint_test_token(
    *,
    alias: str | None = None,
    user_id: uuid.UUID | None = None,
    role: str | None = None,
    ttl_seconds: int | None = None,
    secret: str | None = None,
    algorithm: str | None = None,
    issuer: str | None = None,
    audience: str | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """Mint a signed HS256 JWT for seeded personas or custom negative-auth test cases."""
    settings = get_settings()
    if alias is not None:
        spec = SEED_USER_BY_ALIAS[alias]
        resolved_user_id = user_id or spec.user_id
        resolved_role = role if role is not None else spec.role
    else:
        if user_id is None or role is None:
            raise ValueError("Provide either `alias` or both `user_id` and `role`.")
        resolved_user_id = user_id
        resolved_role = role

    ttl = settings.jwt_ttl_seconds if ttl_seconds is None else ttl_seconds
    now_ts = int(datetime.now(UTC).timestamp())
    payload: dict[str, Any] = {
        "sub": str(resolved_user_id),
        "role": resolved_role,
        "iss": settings.jwt_issuer if issuer is None else issuer,
        "aud": settings.jwt_audience if audience is None else audience,
        "iat": now_ts,
        "exp": now_ts + ttl,
        "jti": str(uuid.uuid4()),
    }
    if extra_claims:
        payload.update(extra_claims)

    return jwt.encode(
        payload,
        settings.jwt_secret if secret is None else secret,
        algorithm=settings.jwt_algorithm if algorithm is None else algorithm,
    )


def build_auth_headers(
    alias: str | None = None,
    *,
    user_id: uuid.UUID | None = None,
    role: str | None = None,
    ttl_seconds: int | None = None,
    secret: str | None = None,
    request_id: str | None = None,
    idempotency_key: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct Authorization Bearer headers (plus optional X-Request-ID / Idempotency-Key)."""
    token = mint_test_token(
        alias=alias,
        user_id=user_id,
        role=role,
        ttl_seconds=ttl_seconds,
        secret=secret,
    )
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    if request_id is not None:
        headers["X-Request-ID"] = request_id
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    if extra_headers:
        headers.update(extra_headers)
    return headers


@pytest.fixture
def mint_token() -> Callable[..., str]:
    """Helper fixture for minting Bearer JWTs in API/security tests."""
    return mint_test_token


@pytest.fixture
def auth_headers() -> Callable[..., dict[str, str]]:
    """Helper fixture returning `Authorization: Bearer <jwt>` headers for any seeded persona."""
    return build_auth_headers


@pytest.fixture
def app_factory(
    session_factory: sessionmaker[Session],
) -> Callable[..., FastAPI]:
    """Create a FastAPI app wired strictly to `oxbridge_pa_test` with optional clock override."""

    def _create_test_app(*, clock: Clock | None = None) -> FastAPI:
        app = create_app()

        def _override_get_db_session() -> Iterator[Session]:
            session = session_factory()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db_session] = _override_get_db_session
        if clock is not None:
            app.dependency_overrides[get_clock] = lambda: clock
        return app

    return _create_test_app


@pytest.fixture
def client(app_factory: Callable[..., FastAPI]) -> Iterator[TestClient]:
    """Per-test FastAPI TestClient backed by a cleanly reset and seeded PostgreSQL 16 test DB."""
    with TestClient(app_factory()) as test_client:
        yield test_client


def admin_etag_headers(client: TestClient, request_id: str) -> dict[str, str]:
    """Ops-admin headers carrying If-Match from a fresh read, as a real admin client would send.

    Reassignment requires If-Match (optimistic concurrency), so tests read the request's
    current ETag first, exactly like the admin UI does before showing the reassign form.
    """
    headers = build_auth_headers("ops-admin")
    read = client.get(f"/api/v1/admins/requests/{request_id}", headers=headers)
    assert read.status_code == 200, read.text
    return {**headers, "If-Match": read.headers["ETag"]}
