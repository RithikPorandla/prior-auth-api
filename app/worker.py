"""Standalone transactional outbox webhook worker (`python -m app.worker`)."""

from __future__ import annotations

import signal
import threading
from types import FrameType

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.db.session import SessionLocal
from app.domain.clock import Clock, SystemClock
from app.logging import configure_logging, get_logger
from app.services.notification_service import (
    default_secret_resolver,
    process_pending_outbox_batch,
)

logger = get_logger(__name__)


def run_worker(
    *,
    session_factory: sessionmaker[Session] = SessionLocal,
    clock: Clock | None = None,
    batch_size: int = 20,
    poll_interval_seconds: float | None = None,
    timeout_seconds: float | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Poll `notification_outbox` until SIGINT/SIGTERM or stop_event triggers shutdown."""
    settings = get_settings()
    active_clock: Clock = clock or SystemClock()
    resolved_poll_interval = (
        poll_interval_seconds
        if poll_interval_seconds is not None
        else settings.webhook_poll_interval_seconds
    )
    resolved_timeout = (
        timeout_seconds if timeout_seconds is not None else settings.webhook_timeout_seconds
    )
    shutdown = stop_event or threading.Event()

    def _handle_signal(_signum: int, _frame: FrameType | None) -> None:
        logger.info("worker.shutdown_requested")
        shutdown.set()

    if stop_event is None and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    logger.info("worker.started")
    with httpx.Client(timeout=resolved_timeout) as http_client:
        while not shutdown.is_set():
            processed = 0
            session = session_factory()
            try:
                processed = process_pending_outbox_batch(
                    session,
                    http_client,
                    default_secret_resolver,
                    active_clock,
                    batch_size=batch_size,
                    timeout_seconds=resolved_timeout,
                )
            except Exception as exc:
                session.rollback()
                logger.error(
                    "worker.batch_error",
                    error_type=type(exc).__name__,
                )
            finally:
                session.close()

            if processed == 0:
                shutdown.wait(timeout=resolved_poll_interval)

    logger.info("worker.stopped")


def main() -> None:
    """CLI entrypoint for `python -m app.worker`."""
    settings = get_settings()
    configure_logging(settings.log_level)
    run_worker()


if __name__ == "__main__":
    main()
