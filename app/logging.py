"""Zero-PHI structured JSON logging using structlog with a strict key allowlist.

HIPAA Security & Privacy safeguard:
Application logs sent to stdout / CloudWatch are treated as non-PHI infrastructure.
Every log record passes through `redact_phi_allowlist` immediately before JSON serialization,
structurally dropping any field outside `SAFE_LOG_KEYS` so PHI (clinical_note,
high_units_justification, full_name, date_of_birth, diagnosis_code, denial_reason, etc.)
can never reach stdout even if accidentally passed by a caller or middleware.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

import structlog
from structlog.typing import EventDict, WrappedLogger

SAFE_LOG_KEYS: frozenset[str] = frozenset(
    {
        "timestamp",
        "level",
        "event",
        "logger",
        "correlation_id",
        "http_method",
        "route_template",
        "status_code",
        "duration_ms",
        "actor_user_id",
        "actor_role",
        "practice_id",
        "request_id",
        "outcome",
        "error_codes",
        "attempt_count",
        "outbox_id",
        "error_type",
    }
)


def redact_phi_allowlist(
    _logger: WrappedLogger,
    _method_name: str,
    event_dict: EventDict,
) -> EventDict:
    """Drop every key outside SAFE_LOG_KEYS so PHI can never be emitted to logs."""
    return {key: value for key, value in event_dict.items() if key in SAFE_LOG_KEYS}


def configure_logging(log_level: str = "INFO") -> None:
    """Configure structlog and stdlib logging to emit zero-PHI JSON records to stdout."""
    resolved_level = getattr(logging, log_level.upper(), logging.INFO)

    shared_processors: list[structlog.typing.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="timestamp"),
    ]

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            redact_phi_allowlist,
            structlog.processors.JSONRenderer(),
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(resolved_level)

    # Uvicorn installs its own plain-text handlers (dictConfig at startup), and its error logger
    # prints full tracebacks for unhandled exceptions, which can embed PHI from exception messages
    # or SQL parameters. Detach those handlers so every server log record propagates to the root
    # handler above and passes through the same allowlist (which drops exc_info/tracebacks).
    for name in ("uvicorn", "uvicorn.error", "uvicorn.asgi"):
        server_logger = logging.getLogger(name)
        server_logger.handlers.clear()
        server_logger.propagate = True

    # Never emit SQL parameter bindings to logs (HIPAA defense-in-depth).
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").disabled = True


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a structlog logger whose output is enforced through the PHI allowlist."""
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger


def bind_log_context(**kwargs: Any) -> None:
    """Bind safe operational keys to structlog contextvars (drops non-allowlisted keys)."""
    safe_kwargs = {k: v for k, v in kwargs.items() if k in SAFE_LOG_KEYS}
    if safe_kwargs:
        structlog.contextvars.bind_contextvars(**safe_kwargs)


def clear_log_context() -> None:
    """Clear structlog contextvars at request boundaries."""
    structlog.contextvars.clear_contextvars()
