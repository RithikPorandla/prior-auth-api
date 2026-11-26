"""Synchronous SQLAlchemy 2.x engine and session factory backed by psycopg v3."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings


def create_db_engine(database_url: str | None = None) -> Engine:
    """Create a sync SQLAlchemy engine with SQL echoing permanently disabled for HIPAA."""
    url = database_url or get_settings().database_url
    # HIPAA safeguard: echo MUST stay False so PHI-bearing SQL bind parameters never hit stdout.
    return create_engine(
        url,
        echo=False,
        pool_pre_ping=True,
    )


def create_session_factory(bind_engine: Engine) -> sessionmaker[Session]:
    """Create a session factory with explicit flush/commit semantics."""
    return sessionmaker(
        bind=bind_engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


engine: Engine = create_db_engine()
SessionLocal: sessionmaker[Session] = create_session_factory(engine)


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a scoped SQLAlchemy session."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def session_scope(
    session_factory: sessionmaker[Session] = SessionLocal,
) -> Iterator[Session]:
    """Context manager for standalone scripts and background workers with commit/rollback safety."""
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
