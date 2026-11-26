"""Transactional outbox notification builder, HMAC-SHA256 signer, and batch webhook dispatcher."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import NotificationOutbox, PriorAuthRequest
from app.domain.clock import Clock, SystemClock
from app.logging import get_logger
from app.repositories.directory_repo import DirectoryRepository
from app.repositories.outbox_repo import OutboxRepository

logger = get_logger(__name__)

# Exponential retry schedule in seconds: 10s -> 1m -> 5m -> 30m -> 2h (Section 8.1).
WEBHOOK_BACKOFF_SECONDS: tuple[int, ...] = (10, 60, 300, 1800, 7200)


def compute_backoff_seconds(attempt_number: int) -> int:
    """Return exponential backoff delay in seconds for a 1-indexed failed attempt."""
    idx = min(max(attempt_number - 1, 0), len(WEBHOOK_BACKOFF_SECONDS) - 1)
    return WEBHOOK_BACKOFF_SECONDS[idx]


def sign_webhook_payload(secret: str, timestamp: int, raw_body: bytes) -> str:
    """Compute X-Oxbridge-Signature header value: `t={timestamp},v1={hmac_sha256_hex}`."""
    signed_input = f"{timestamp}.".encode() + raw_body
    signature_hex = hmac.new(secret.encode("utf-8"), signed_input, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={signature_hex}"


def verify_webhook_signature(
    secret: str,
    signature_header: str,
    raw_body: bytes,
    *,
    now_timestamp: int | None = None,
    tolerance_seconds: int = 300,
) -> bool:
    """Verify an incoming X-Oxbridge-Signature header using constant-time comparison."""
    parts: dict[str, str] = {}
    for segment in signature_header.split(","):
        key, sep, value = segment.strip().partition("=")
        if sep and key and value:
            parts[key] = value

    raw_ts = parts.get("t")
    provided_sig = parts.get("v1")
    if raw_ts is None or provided_sig is None:
        return False

    try:
        timestamp = int(raw_ts)
    except ValueError:
        return False

    if now_timestamp is not None and abs(now_timestamp - timestamp) > tolerance_seconds:
        return False

    expected_header = sign_webhook_payload(secret, timestamp, raw_body)
    expected_sig = expected_header.partition("v1=")[2]
    return hmac.compare_digest(provided_sig, expected_sig)


def default_secret_resolver(secret_ref: str | None) -> str:
    """Resolve a practice webhook HMAC secret from environment or local dev default."""
    if secret_ref:
        env_key = "OXBRIDGE_WEBHOOK_SECRET_" + secret_ref.upper().replace("-", "_")
        env_val = os.getenv(env_key)
        if env_val:
            return env_val
    return get_settings().webhook_signing_secret


class NotificationService:
    """Constructs HIPAA-safe thin webhook payloads and enqueues outbox events in active TX."""

    def __init__(
        self,
        session: Session,
        *,
        clock: Clock | None = None,
        max_attempts: int | None = None,
    ) -> None:
        self._outbox_repo = OutboxRepository(session)
        self._clock: Clock = clock or SystemClock()
        self._max_attempts = (
            max_attempts if max_attempts is not None else get_settings().webhook_max_attempts
        )

    @staticmethod
    def build_decision_payload(
        *,
        event_id: UUID,
        request: PriorAuthRequest,
        occurred_at: datetime,
    ) -> dict[str, Any]:
        """Build a strictly non-PHI thin webhook payload (Section 8.1)."""
        iso_ts = occurred_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return {
            "event_id": str(event_id),
            "event_type": "prior_auth.decided",
            "occurred_at": iso_ts,
            "request_id": str(request.id),
            "request_number": request.request_number,
            "status": request.status,
            "details_url": f"/api/v1/providers/requests/{request.id}",
        }

    def enqueue_decision_notification(
        self,
        *,
        request: PriorAuthRequest,
        occurred_at: datetime | None = None,
    ) -> NotificationOutbox:
        """Insert a `prior_auth.decided` outbox row within the decision's ACID transaction."""
        ts = occurred_at or self._clock.now_utc()
        event_id = uuid4()
        payload = self.build_decision_payload(
            event_id=event_id,
            request=request,
            occurred_at=ts,
        )
        return self._outbox_repo.enqueue(
            event_id=event_id,
            request_id=request.id,
            practice_id=request.practice_id,
            event_type="prior_auth.decided",
            payload=payload,
            max_attempts=self._max_attempts,
            next_attempt_at=ts,
            created_at=ts,
        )


def process_pending_outbox_batch(
    session: Session,
    http_client: httpx.Client,
    secret_resolver: Callable[[str | None], str] = default_secret_resolver,
    clock: Clock | None = None,
    batch_size: int = 20,
    *,
    timeout_seconds: float | None = None,
) -> int:
    """Poll due outbox rows with SKIP LOCKED, dispatch signed webhooks, update status, and commit.

    Returns the number of outbox rows processed in this batch.
    """
    active_clock: Clock = clock or SystemClock()
    outbox_repo = OutboxRepository(session)
    directory_repo = DirectoryRepository(session)

    now = active_clock.now_utc()
    rows = outbox_repo.poll_due_batch(now=now, limit=batch_size)
    if not rows:
        session.rollback()
        return 0

    for row in rows:
        practice = directory_repo.get_practice_by_id(row.practice_id)
        if practice is None or not practice.webhook_url:
            outbox_repo.schedule_retry_or_dead_letter(
                row,
                now=active_clock.now_utc(),
                backoff_seconds=0,
                http_status=None,
                error_message="Practice webhook URL is not configured.",
                force_dead_letter=True,
            )
            logger.warning(
                "outbox.dead_lettered_missing_webhook",
                outbox_id=str(row.id),
                request_id=str(row.request_id),
                practice_id=str(row.practice_id),
                attempt_count=row.attempt_count,
                outcome=row.status,
            )
            continue

        raw_body = json.dumps(row.payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        attempt_ts = active_clock.now_utc()
        secret = secret_resolver(practice.webhook_secret_ref)
        signature = sign_webhook_payload(secret, int(attempt_ts.timestamp()), raw_body)
        headers = {
            "Content-Type": "application/json",
            "X-Oxbridge-Signature": signature,
            "X-Oxbridge-Event-Id": str(row.id),
        }

        try:
            if timeout_seconds is not None:
                response = http_client.post(
                    practice.webhook_url,
                    content=raw_body,
                    headers=headers,
                    timeout=timeout_seconds,
                )
            else:
                response = http_client.post(
                    practice.webhook_url,
                    content=raw_body,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            next_attempt_num = row.attempt_count + 1
            backoff = compute_backoff_seconds(next_attempt_num)
            outbox_repo.schedule_retry_or_dead_letter(
                row,
                now=active_clock.now_utc(),
                backoff_seconds=backoff,
                http_status=None,
                error_message=f"{type(exc).__name__}: webhook transport error",
            )
            logger.warning(
                "outbox.delivery_failed",
                outbox_id=str(row.id),
                request_id=str(row.request_id),
                practice_id=str(row.practice_id),
                attempt_count=row.attempt_count,
                outcome=row.status,
                error_type=type(exc).__name__,
            )
            continue

        if 200 <= response.status_code < 300:
            outbox_repo.mark_delivered(
                row,
                delivered_at=active_clock.now_utc(),
                http_status=response.status_code,
            )
            logger.info(
                "outbox.delivered",
                outbox_id=str(row.id),
                request_id=str(row.request_id),
                practice_id=str(row.practice_id),
                status_code=response.status_code,
                attempt_count=row.attempt_count,
                outcome=row.status,
            )
        else:
            next_attempt_num = row.attempt_count + 1
            backoff = compute_backoff_seconds(next_attempt_num)
            outbox_repo.schedule_retry_or_dead_letter(
                row,
                now=active_clock.now_utc(),
                backoff_seconds=backoff,
                http_status=response.status_code,
                error_message=f"HTTP {response.status_code} from partner webhook receiver",
            )
            logger.warning(
                "outbox.delivery_failed",
                outbox_id=str(row.id),
                request_id=str(row.request_id),
                practice_id=str(row.practice_id),
                status_code=response.status_code,
                attempt_count=row.attempt_count,
                outcome=row.status,
            )

    session.commit()
    return len(rows)
