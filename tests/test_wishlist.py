"""Wishlist feature tests (WL-01 through WL-03): Transactional Outbox & Reviewer Workload."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import NotificationOutbox
from app.db.seed import SEED_MEMBER_IDS, SEED_PRACTICE_BY_ALIAS, SEED_USER_IDS
from app.services.notification_service import (
    WEBHOOK_BACKOFF_SECONDS,
    default_secret_resolver,
    process_pending_outbox_batch,
    verify_webhook_signature,
)


class _MutableClock:
    """Deterministic UTC clock that tests can advance past exponential backoff delays."""

    def __init__(self, current: datetime) -> None:
        self._current = current

    def now_utc(self) -> datetime:
        return self._current

    def advance(self, seconds: int) -> None:
        self._current += timedelta(seconds=seconds)


def _future_dos(days_ahead: int = 12) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days_ahead)).isoformat()


def _submit_and_decide_hawaii_request(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    *,
    clinical_note: str = "SENTINEL_WEBHOOK_CLINICAL_NOTE",
    high_units_justification: str = "SENTINEL_WEBHOOK_JUSTIFICATION",
    days_ahead: int = 12,
) -> dict[str, Any]:
    """Submit and decide a request for practice-hawaii (which has webhook_url configured)."""
    sub = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-dave"]),
            "diagnosis_code": "M54.5",
            "planned_date_of_service": _future_dos(days_ahead),
            "clinical_note": clinical_note,
            "procedures": [
                {
                    "code_system": "HCPCS",
                    "procedure_code": "J1745",
                    "units": 35,
                    "confirm_high_units": True,
                    "high_units_justification": high_units_justification,
                }
            ],
        },
        headers=auth_headers("provider-hawaii"),
    )
    assert sub.status_code == 201, sub.text
    created = sub.json()
    req_id = created["id"]
    proc_id = created["procedures"][0]["id"]

    assert (
        client.post(
            f"/api/v1/reviewers/requests/{req_id}/claim",
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 200
    )
    dec = client.post(
        f"/api/v1/reviewers/requests/{req_id}/decision",
        json={"procedures": [{"procedure_id": proc_id, "decision": "approved"}]},
        headers=auth_headers("reviewer-nurse"),
    )
    assert dec.status_code == 200, dec.text
    result: dict[str, Any] = dec.json()
    return result


# ---------------------------------------------------------------------------
# WL-01: Outbox Atomicity, Thin Non-PHI Payload & HMAC-SHA256 Signed Delivery
# ---------------------------------------------------------------------------


def test_wl01_outbox_thin_non_phi_payload_and_hmac_signed_delivery(
    client: TestClient,
    session_factory: sessionmaker[Session],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    decided = _submit_and_decide_hawaii_request(client, auth_headers)
    req_id = decided["id"]

    # Also verify a practice WITHOUT webhook_url (Maine) does not enqueue an outbox row
    maine_sub = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-alice"]),
            "diagnosis_code": "M54.5",
            "planned_date_of_service": _future_dos(14),
            "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
        },
        headers=auth_headers("provider-maine"),
    ).json()
    assert (
        client.post(
            f"/api/v1/reviewers/requests/{maine_sub['id']}/claim",
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/v1/reviewers/requests/{maine_sub['id']}/decision",
            json={
                "procedures": [
                    {"procedure_id": maine_sub["procedures"][0]["id"], "decision": "approved"}
                ]
            },
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 200
    )

    with session_factory() as check_session:
        rows = list(check_session.execute(select(NotificationOutbox)).scalars().all())
        assert len(rows) == 1
        outbox = rows[0]
        assert str(outbox.request_id) == req_id
        assert outbox.status == "pending"
        assert outbox.attempt_count == 0
        outbox_id = outbox.id

    captured_requests: list[httpx.Request] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(status_code=200, json={"received": True})

    dispatch_clock = _MutableClock(datetime.now(UTC) + timedelta(seconds=1))
    with (
        httpx.Client(transport=httpx.MockTransport(_mock_handler)) as mock_http,
        session_factory() as worker_session,
    ):
        processed = process_pending_outbox_batch(
            worker_session,
            mock_http,
            default_secret_resolver,
            dispatch_clock,
        )

    assert processed == 1
    assert len(captured_requests) == 1
    sent = captured_requests[0]

    hawaii_spec = SEED_PRACTICE_BY_ALIAS["practice-hawaii"]
    assert str(sent.url) == hawaii_spec.webhook_url
    assert sent.headers["X-Oxbridge-Event-Id"] == str(outbox_id)

    # Verify HMAC-SHA256 signature matches exact raw bytes & rejects tampering
    secret = default_secret_resolver(hawaii_spec.webhook_secret_ref)
    sig_header = sent.headers["X-Oxbridge-Signature"]
    raw_body = sent.content
    assert verify_webhook_signature(
        secret,
        sig_header,
        raw_body,
        now_timestamp=int(dispatch_clock.now_utc().timestamp()),
    )
    assert not verify_webhook_signature(secret, sig_header, raw_body + b"tampered")
    assert not verify_webhook_signature("wrong-secret", sig_header, raw_body)

    # Verify payload is thin and strictly zero-PHI
    payload = json.loads(raw_body.decode("utf-8"))
    assert set(payload.keys()) == {
        "event_id",
        "event_type",
        "occurred_at",
        "request_id",
        "request_number",
        "status",
        "details_url",
    }
    assert payload["event_type"] == "prior_auth.decided"
    assert payload["request_id"] == req_id
    assert payload["status"] == "approved"
    assert payload["details_url"] == f"/api/v1/providers/requests/{req_id}"
    decoded = raw_body.decode("utf-8")
    for forbidden in (
        "SENTINEL_WEBHOOK_CLINICAL_NOTE",
        "SENTINEL_WEBHOOK_JUSTIFICATION",
        "M54.5",
        "Synthetic Dave Diaz",
    ):
        assert forbidden not in decoded

    # Verify DB transitioned pending -> delivered
    with session_factory() as verify_session:
        updated = verify_session.get(NotificationOutbox, outbox_id)
        assert updated is not None
        assert updated.status == "delivered"
        assert updated.attempt_count == 1
        assert updated.last_http_status == 200
        assert updated.delivered_at is not None


# ---------------------------------------------------------------------------
# WL-02: Exponential Backoff Retry (503x2 -> 200), Dead-Letter & Admin Replay
# ---------------------------------------------------------------------------


def test_wl02_retry_backoff_recovery_dead_letter_and_admin_replay(
    client: TestClient,
    session_factory: sessionmaker[Session],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    # Part A: 503 twice -> exponential backoff -> succeeds on 3rd attempt (200)
    _submit_and_decide_hawaii_request(client, auth_headers)
    with session_factory() as s:
        outbox_a = s.execute(select(NotificationOutbox)).scalar_one()
        outbox_a_id = outbox_a.id

    responses_a = iter([503, 503, 200])

    def _handler_a(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=next(responses_a))

    clock = _MutableClock(datetime.now(UTC) + timedelta(seconds=1))
    with httpx.Client(transport=httpx.MockTransport(_handler_a)) as mock_http:
        # Attempt 1 -> 503 -> pending with +10s backoff
        with session_factory() as s:
            assert process_pending_outbox_batch(s, mock_http, default_secret_resolver, clock) == 1
            row = s.get(NotificationOutbox, outbox_a_id)
            assert row is not None
            assert row.status == "pending"
            assert row.attempt_count == 1
            assert row.last_http_status == 503

        # Too early (+5s < 10s backoff) -> 0 rows polled
        clock.advance(5)
        with session_factory() as s:
            assert process_pending_outbox_batch(s, mock_http, default_secret_resolver, clock) == 0

        # Attempt 2 (+5s more == 10s) -> 503 -> pending with +60s backoff
        clock.advance(5)
        with session_factory() as s:
            assert process_pending_outbox_batch(s, mock_http, default_secret_resolver, clock) == 1
            row = s.get(NotificationOutbox, outbox_a_id)
            assert row is not None
            assert row.status == "pending"
            assert row.attempt_count == 2

        # Attempt 3 (+60s) -> 200 -> delivered!
        clock.advance(WEBHOOK_BACKOFF_SECONDS[1])
        with session_factory() as s:
            assert process_pending_outbox_batch(s, mock_http, default_secret_resolver, clock) == 1
            row = s.get(NotificationOutbox, outbox_a_id)
            assert row is not None
            assert row.status == "delivered"
            assert row.attempt_count == 3
            assert row.last_http_status == 200
            assert row.delivered_at is not None

    # Replaying an already-delivered notification -> 409 Conflict
    r_replay_delivered = client.post(
        f"/api/v1/admins/notifications/{outbox_a_id}/replay",
        headers=auth_headers("ops-admin"),
    )
    assert r_replay_delivered.status_code == 409

    # Part B: Exhaust all 5 attempts -> dead_letter -> Admin replay -> delivered!
    _submit_and_decide_hawaii_request(client, auth_headers, days_ahead=13)
    with session_factory() as s:
        outbox_b = s.execute(
            select(NotificationOutbox).where(NotificationOutbox.id != outbox_a_id)
        ).scalar_one()
        outbox_b_id = outbox_b.id
        max_attempts = outbox_b.max_attempts

    # Advance past outbox_b's created_at / next_attempt_at
    clock = _MutableClock(datetime.now(UTC) + timedelta(seconds=1))
    with httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(status_code=503))
    ) as failing_http:
        for attempt_idx in range(max_attempts):
            with session_factory() as s:
                assert (
                    process_pending_outbox_batch(s, failing_http, default_secret_resolver, clock)
                    == 1
                )
            clock.advance(WEBHOOK_BACKOFF_SECONDS[attempt_idx] + 1)

    with session_factory() as s:
        dead_row = s.get(NotificationOutbox, outbox_b_id)
        assert dead_row is not None
        assert dead_row.status == "dead_letter"
        assert dead_row.attempt_count == max_attempts
        assert dead_row.last_http_status == 503

    # Ops Admin replays the dead-lettered row via API
    r_replay = client.post(
        f"/api/v1/admins/notifications/{outbox_b_id}/replay",
        headers=auth_headers("ops-admin"),
    )
    assert r_replay.status_code == 200
    replayed = r_replay.json()
    assert replayed["id"] == str(outbox_b_id)
    assert replayed["status"] == "pending"
    assert replayed["attempt_count"] == 0
    assert replayed["last_http_status"] is None

    # Replayed row delivers cleanly when partner recovers
    recovery_clock = _MutableClock(datetime.now(UTC) + timedelta(seconds=1))
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(status_code=200))
        ) as ok_http,
        session_factory() as s,
    ):
        assert (
            process_pending_outbox_batch(s, ok_http, default_secret_resolver, recovery_clock) == 1
        )
        delivered_row = s.get(NotificationOutbox, outbox_b_id)
        assert delivered_row is not None
        assert delivered_row.status == "delivered"
        assert delivered_row.attempt_count == 1
        assert delivered_row.last_http_status == 200


# ---------------------------------------------------------------------------
# WL-03: Reviewer Open Workload (LEFT JOIN Zero-Count + Queue Backlog)
# ---------------------------------------------------------------------------


def test_wl03_reviewer_open_workload_includes_zero_load_and_excludes_decided(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    dos_offsets = iter(range(15, 30))

    def _create_dave_req() -> tuple[str, str]:
        # Each on its own date: six identical orders for one slot would be duplicates.
        resp = client.post(
            "/api/v1/providers/requests",
            json={
                "member_id": str(SEED_MEMBER_IDS["member-dave"]),
                "diagnosis_code": "M54.5",
                "planned_date_of_service": _future_dos(next(dos_offsets)),
                "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
            },
            headers=auth_headers("provider-hawaii"),
        )
        assert resp.status_code == 201
        body = resp.json()
        return str(body["id"]), str(body["procedures"][0]["id"])

    # Create 6 requests for member-dave (zero COI with any reviewer):
    # - reviewer-nurse: 2 open (in_review) + 1 decided (approved) -> open count = 2
    # - reviewer-dr-chen: 1 open (in_review) -> open count = 1
    # - reviewer-dr-rivera: 0 open + 1 decided (denied) -> open count = 0 (LEFT JOIN proof!)
    # - 1 left unassigned in queue -> unassigned_queue_count = 1
    r_nurse_open_1, _ = _create_dave_req()
    r_nurse_open_2, _ = _create_dave_req()
    r_nurse_done, p_nurse_done = _create_dave_req()
    r_chen_open, _ = _create_dave_req()
    r_rivera_done, p_rivera_done = _create_dave_req()
    _unassigned_req, _ = _create_dave_req()

    for req_id in (r_nurse_open_1, r_nurse_open_2, r_nurse_done):
        assert (
            client.post(
                f"/api/v1/reviewers/requests/{req_id}/claim",
                headers=auth_headers("reviewer-nurse"),
            ).status_code
            == 200
        )
    assert (
        client.post(
            f"/api/v1/reviewers/requests/{r_nurse_done}/decision",
            json={"procedures": [{"procedure_id": p_nurse_done, "decision": "approved"}]},
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 200
    )

    assert (
        client.post(
            f"/api/v1/reviewers/requests/{r_chen_open}/claim",
            headers=auth_headers("reviewer-dr-chen"),
        ).status_code
        == 200
    )

    assert (
        client.post(
            f"/api/v1/reviewers/requests/{r_rivera_done}/claim",
            headers=auth_headers("reviewer-dr-rivera"),
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/v1/reviewers/requests/{r_rivera_done}/decision",
            json={
                "procedures": [
                    {
                        "procedure_id": p_rivera_done,
                        "decision": "denied",
                        "denial_reason": "Does not meet guidelines.",
                    }
                ]
            },
            headers=auth_headers("reviewer-dr-rivera"),
        ).status_code
        == 200
    )

    workload_resp = client.get(
        "/api/v1/admins/reviewers/workload",
        headers=auth_headers("ops-admin"),
    )
    assert workload_resp.status_code == 200
    report = workload_resp.json()
    assert report["unassigned_queue_count"] == 1

    reviewers = report["reviewers"]
    assert len(reviewers) == 3
    by_id: dict[uuid.UUID, dict[str, Any]] = {
        uuid.UUID(item["reviewer_id"]): item for item in reviewers
    }

    nurse_row = by_id[SEED_USER_IDS["reviewer-nurse"]]
    chen_row = by_id[SEED_USER_IDS["reviewer-dr-chen"]]
    rivera_row = by_id[SEED_USER_IDS["reviewer-dr-rivera"]]

    assert nurse_row["open_request_count"] == 2
    assert nurse_row["oldest_assigned_at"] is not None
    assert chen_row["open_request_count"] == 1
    assert chen_row["oldest_assigned_at"] is not None
    assert rivera_row["open_request_count"] == 0
    assert rivera_row["oldest_assigned_at"] is None

    # Sorted descending by open_request_count
    counts = [item["open_request_count"] for item in reviewers]
    assert counts == [2, 1, 0]
