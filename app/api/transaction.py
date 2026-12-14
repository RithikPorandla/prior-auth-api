"""The single commit point for an API operation.

Every handler that touches the database wraps its work in ``with transaction(session):`` and
builds its response inside the block, so a reader of the handler sees exactly where changes
become durable, and two service calls in one handler share one transaction.

Services never call ``commit()``. They flush, raise, and leave the decision to this block:

* the block finishes normally   -> COMMIT (domain change + its audit events + outbox rows)
* an ``AppError`` escapes       -> COMMIT, then re-raise. An expected rejection (403, 404, 409,
  422) may have recorded *why* it was rejected (``authz.denied`` audit event, support-desk
  ``submission_attempts`` row) and those records must survive. Services therefore raise
  ``AppError`` only BEFORE changing domain state; anything they flushed is rejection telemetry.
* anything else escapes        -> ROLLBACK, then re-raise (becomes a 500).

The response DTO is built inside the block from the objects already loaded in this
transaction, so there is no read-after-commit that could fail and turn a saved request into a
500 (which a client without an Idempotency-Key would then retry into a duplicate).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.orm import Session

from app.api.errors import AppError


@contextmanager
def transaction(session: Session) -> Iterator[Session]:
    """Commit on success or expected rejection; roll back on unexpected failure."""
    try:
        yield session
    except AppError:
        session.commit()
        raise
    except BaseException:
        session.rollback()
        raise
    session.commit()
