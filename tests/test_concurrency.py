"""Multi-threaded concurrency & locking tests (CT-01 through CT-05) against PostgreSQL 16.

Each test spawns real OS threads synchronized via `threading.Barrier`, with each thread using
its own `TestClient(app)` and real PostgreSQL connection from the pool to exercise
`SELECT ... FOR UPDATE SKIP LOCKED`, `FOR UPDATE` serialization, and race-safe `Idempotency-Key`
conflict recovery.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.db.seed import SEED_MEMBER_IDS, SEED_USER_IDS
from tests.conftest import admin_etag_headers


def _future_dos(days_ahead: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days_ahead)).isoformat()


def _create_extra_reviewers(session_factory: sessionmaker[Session], count: int) -> list[uuid.UUID]:
    """Insert extra active synthetic reviewers so 5+ distinct reviewers can race in parallel."""
    created_ids: list[uuid.UUID] = []
    with session_factory() as session:
        for idx in range(count):
            user_id = uuid.uuid4()
            session.execute(
                text(
                    """
                    INSERT INTO users (
                        id, external_subject, role, clinical_credential, display_name, is_active
                    )
                    VALUES (:id, :sub, 'reviewer', 'nurse', :name, TRUE)
                    """
                ),
                {
                    "id": user_id,
                    "sub": f"test:concurrent-reviewer-{idx}-{user_id}",
                    "name": f"Synthetic Concurrent Reviewer {idx + 1}",
                },
            )
            created_ids.append(user_id)
        session.commit()
    return created_ids


def _submit_dave_request(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    *,
    planned_dos: str,
    procedure_code: str = "99213",
) -> dict[str, Any]:
    """Submit a request for member-dave (zero COI with any reviewer)."""
    resp = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-dave"]),
            "diagnosis_code": "M54.5",
            "planned_date_of_service": planned_dos,
            "procedures": [{"code_system": "CPT", "procedure_code": procedure_code, "units": 1}],
        },
        headers=auth_headers("provider-hawaii"),
    )
    assert resp.status_code == 201, resp.text
    result: dict[str, Any] = resp.json()
    return result


# ---------------------------------------------------------------------------
# CT-01: Queue Claim-Next Race (5 Threads Racing for 1 Request)
# ---------------------------------------------------------------------------


def test_ct01_five_reviewers_race_claim_next_for_single_request(
    app_factory: Callable[..., FastAPI],
    session_factory: sessionmaker[Session],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    app = app_factory()
    extra_ids = _create_extra_reviewers(session_factory, 2)
    reviewer_ids = [
        SEED_USER_IDS["reviewer-nurse"],
        SEED_USER_IDS["reviewer-dr-chen"],
        SEED_USER_IDS["reviewer-dr-rivera"],
        *extra_ids,
    ]
    assert len(reviewer_ids) == 5

    with TestClient(app) as setup_client:
        created = _submit_dave_request(setup_client, auth_headers, planned_dos=_future_dos(10))
        req_id = created["id"]

    barrier = Barrier(len(reviewer_ids))

    def _claim_next(reviewer_id: uuid.UUID) -> tuple[uuid.UUID, int, str | None]:
        with TestClient(app) as thread_client:
            headers = auth_headers(user_id=reviewer_id, role="reviewer")
            barrier.wait(timeout=10.0)
            resp = thread_client.post("/api/v1/reviewers/queue/claim", headers=headers)
            claimed_id = resp.json()["id"] if resp.status_code == 200 else None
            return reviewer_id, resp.status_code, claimed_id

    with ThreadPoolExecutor(max_workers=len(reviewer_ids)) as pool:
        results = list(pool.map(_claim_next, reviewer_ids))

    winners = [r for r in results if r[1] == 200]
    empties = [r for r in results if r[1] == 204]
    assert len(winners) == 1, f"Expected exactly 1 winner, got {results}"
    assert len(empties) == 4, f"Expected exactly 4 empty queue responses, got {results}"
    winner_id, _, claimed_id = winners[0]
    assert claimed_id == req_id

    with session_factory() as verify_session:
        row = (
            verify_session.execute(
                text("SELECT status, assigned_reviewer_id FROM prior_auth_requests WHERE id = :id"),
                {"id": uuid.UUID(req_id)},
            )
            .mappings()
            .one()
        )
        assert row["status"] == "in_review"
        assert row["assigned_reviewer_id"] == winner_id

        claim_audits: int = verify_session.execute(
            text(
                "SELECT COUNT(*) FROM audit_events "
                "WHERE request_id = :id AND action = 'request.claimed'"
            ),
            {"id": uuid.UUID(req_id)},
        ).scalar_one()
        assert claim_audits == 1


# ---------------------------------------------------------------------------
# CT-02: Queue Claim-Next Throughput & Priority Order (5 Threads, 5 Requests)
# ---------------------------------------------------------------------------


def test_ct02_five_reviewers_claim_five_distinct_requests_and_priority_order(
    app_factory: Callable[..., FastAPI],
    session_factory: sessionmaker[Session],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    app = app_factory()
    extra_ids = _create_extra_reviewers(session_factory, 2)
    reviewer_ids = [
        SEED_USER_IDS["reviewer-nurse"],
        SEED_USER_IDS["reviewer-dr-chen"],
        SEED_USER_IDS["reviewer-dr-rivera"],
        *extra_ids,
    ]

    # Submit 5 requests in scrambled DOS order (including a same-DOS FIFO tie-breaker pair)
    with TestClient(app) as setup_client:
        req_dos_30 = _submit_dave_request(setup_client, auth_headers, planned_dos=_future_dos(30))
        req_dos_05_a = _submit_dave_request(setup_client, auth_headers, planned_dos=_future_dos(5))
        req_dos_15 = _submit_dave_request(setup_client, auth_headers, planned_dos=_future_dos(15))
        # Same DOS, different procedure: a distinct order, not a duplicate of req_dos_05_a.
        req_dos_05_b = _submit_dave_request(
            setup_client, auth_headers, planned_dos=_future_dos(5), procedure_code="99214"
        )
        req_dos_20 = _submit_dave_request(setup_client, auth_headers, planned_dos=_future_dos(20))

        # Verify queue ordering strictly follows planned_date_of_service ASC, created_at ASC, id ASC
        queue_resp = setup_client.get(
            "/api/v1/reviewers/queue",
            headers=auth_headers("reviewer-nurse"),
        )
        assert queue_resp.status_code == 200
        ordered_ids = [item["request_id"] for item in queue_resp.json()["items"]]
        expected_order = [
            req_dos_05_a["id"],
            req_dos_05_b["id"],
            req_dos_15["id"],
            req_dos_20["id"],
            req_dos_30["id"],
        ]
        assert ordered_ids == expected_order

    barrier = Barrier(len(reviewer_ids))

    def _claim_next(reviewer_id: uuid.UUID) -> tuple[int, str | None]:
        with TestClient(app) as thread_client:
            headers = auth_headers(user_id=reviewer_id, role="reviewer")
            barrier.wait(timeout=10.0)
            resp = thread_client.post("/api/v1/reviewers/queue/claim", headers=headers)
            claimed_id = resp.json()["id"] if resp.status_code == 200 else None
            return resp.status_code, claimed_id

    with ThreadPoolExecutor(max_workers=len(reviewer_ids)) as pool:
        results = list(pool.map(_claim_next, reviewer_ids))

    statuses = [status for status, _ in results]
    claimed_ids = [req_id for _, req_id in results if req_id is not None]
    assert statuses == [200] * 5, f"Expected all 5 claims to succeed, got {results}"
    assert len(set(claimed_ids)) == 5
    assert set(claimed_ids) == set(expected_order)


# ---------------------------------------------------------------------------
# CT-03: Claim-by-ID Race (5 Threads Racing for Exact Same Request ID)
# ---------------------------------------------------------------------------


def test_ct03_five_reviewers_race_claim_by_id_exactly_one_wins(
    app_factory: Callable[..., FastAPI],
    session_factory: sessionmaker[Session],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    app = app_factory()
    extra_ids = _create_extra_reviewers(session_factory, 2)
    reviewer_ids = [
        SEED_USER_IDS["reviewer-nurse"],
        SEED_USER_IDS["reviewer-dr-chen"],
        SEED_USER_IDS["reviewer-dr-rivera"],
        *extra_ids,
    ]

    with TestClient(app) as setup_client:
        req_id = _submit_dave_request(setup_client, auth_headers, planned_dos=_future_dos(12))["id"]

    barrier = Barrier(len(reviewer_ids))

    def _claim_by_id(reviewer_id: uuid.UUID) -> tuple[uuid.UUID, int]:
        with TestClient(app) as thread_client:
            headers = auth_headers(user_id=reviewer_id, role="reviewer")
            barrier.wait(timeout=10.0)
            resp = thread_client.post(f"/api/v1/reviewers/requests/{req_id}/claim", headers=headers)
            return reviewer_id, resp.status_code

    with ThreadPoolExecutor(max_workers=len(reviewer_ids)) as pool:
        results = list(pool.map(_claim_by_id, reviewer_ids))

    winners = [r for r in results if r[1] == 200]
    conflicts = [r for r in results if r[1] == 409]
    assert len(winners) == 1, f"Expected 1 winner, got {results}"
    assert len(conflicts) == 4, f"Expected 4 409 conflicts, got {results}"


# ---------------------------------------------------------------------------
# CT-04: Concurrent Decision vs Duplicate Decision & Decision vs Admin Reassign
# ---------------------------------------------------------------------------


def test_ct04a_concurrent_duplicate_decision_serializes_cleanly(
    app_factory: Callable[..., FastAPI],
    session_factory: sessionmaker[Session],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    app = app_factory()
    with TestClient(app) as setup_client:
        created = _submit_dave_request(setup_client, auth_headers, planned_dos=_future_dos(10))
        req_id = created["id"]
        proc_id = created["procedures"][0]["id"]
        assert (
            setup_client.post(
                f"/api/v1/reviewers/requests/{req_id}/claim",
                headers=auth_headers("reviewer-nurse"),
            ).status_code
            == 200
        )

    barrier = Barrier(2)

    def _submit_decision(_idx: int) -> int:
        with TestClient(app) as thread_client:
            headers = auth_headers("reviewer-nurse")
            barrier.wait(timeout=10.0)
            resp = thread_client.post(
                f"/api/v1/reviewers/requests/{req_id}/decision",
                json={"procedures": [{"procedure_id": proc_id, "decision": "approved"}]},
                headers=headers,
            )
            return int(resp.status_code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(_submit_decision, [0, 1]))

    assert statuses == [200, 409]

    with session_factory() as verify_session:
        decided_audits: int = verify_session.execute(
            text(
                "SELECT COUNT(*) FROM audit_events "
                "WHERE request_id = :id AND action = 'request.decided'"
            ),
            {"id": uuid.UUID(req_id)},
        ).scalar_one()
        assert decided_audits == 1


def test_ct04b_concurrent_decision_vs_admin_reassign_serializes_without_inconsistency(
    app_factory: Callable[..., FastAPI],
    session_factory: sessionmaker[Session],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    app = app_factory()
    with TestClient(app) as setup_client:
        created = _submit_dave_request(setup_client, auth_headers, planned_dos=_future_dos(10))
        req_id = created["id"]
        proc_id = created["procedures"][0]["id"]
        assert (
            setup_client.post(
                f"/api/v1/reviewers/requests/{req_id}/claim",
                headers=auth_headers("reviewer-nurse"),
            ).status_code
            == 200
        )

    with TestClient(app) as read_client:
        admin_headers = admin_etag_headers(read_client, req_id)
    barrier = Barrier(2)

    def _run_action(action: str) -> tuple[str, int]:
        with TestClient(app) as thread_client:
            if action == "decide":
                headers = auth_headers("reviewer-nurse")
                barrier.wait(timeout=10.0)
                resp = thread_client.post(
                    f"/api/v1/reviewers/requests/{req_id}/decision",
                    json={"procedures": [{"procedure_id": proc_id, "decision": "approved"}]},
                    headers=headers,
                )
            else:
                # The admin read the request (and its ETag) before either action landed.
                headers = admin_headers
                barrier.wait(timeout=10.0)
                resp = thread_client.post(
                    f"/api/v1/admins/requests/{req_id}/reassign",
                    json={
                        "target_reviewer_id": str(SEED_USER_IDS["reviewer-dr-chen"]),
                        "reason": "Concurrent shift reassignment race test.",
                    },
                    headers=headers,
                )
            return action, resp.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = dict(pool.map(_run_action, ["decide", "reassign"]))

    assert 500 not in outcomes.values(), f"Unexpected 500 in race: {outcomes}"

    with session_factory() as verify_session:
        req_row = (
            verify_session.execute(
                text(
                    """
                    SELECT status, assigned_reviewer_id, decided_by_user_id
                    FROM prior_auth_requests
                    WHERE id = :id
                    """
                ),
                {"id": uuid.UUID(req_id)},
            )
            .mappings()
            .one()
        )
        proc_decision: str = verify_session.execute(
            text("SELECT decision FROM prior_auth_procedures WHERE id = :id"),
            {"id": uuid.UUID(proc_id)},
        ).scalar_one()

    if outcomes["decide"] == 200:
        # Decision committed first -> the admin's If-Match version is stale -> 412, not a
        # silent overwrite (and never a reassignment of a decided request).
        assert outcomes["reassign"] == 412
        assert req_row["status"] == "approved"
        assert req_row["decided_by_user_id"] == SEED_USER_IDS["reviewer-nurse"]
        assert proc_decision == "approved"
    else:
        # Reassign locked the row first -> decision MUST fail with 403 (nurse no longer assigned)
        assert outcomes["reassign"] == 200
        assert outcomes["decide"] == 403
        assert req_row["status"] == "in_review"
        assert req_row["assigned_reviewer_id"] == SEED_USER_IDS["reviewer-dr-chen"]
        assert req_row["decided_by_user_id"] is None
        assert proc_decision == "pending"


# ---------------------------------------------------------------------------
# CT-05: Concurrent Idempotency-Key Races (Identical & Differing Payloads)
# ---------------------------------------------------------------------------


def test_ct05a_five_concurrent_identical_idempotency_requests_create_one_row(
    app_factory: Callable[..., FastAPI],
    session_factory: sessionmaker[Session],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    app = app_factory()
    idem_key = f"ct05-identical-{uuid.uuid4()}"
    payload = {
        "member_id": str(SEED_MEMBER_IDS["member-dave"]),
        "diagnosis_code": "M54.5",
        "planned_date_of_service": _future_dos(20),
        "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 2}],
    }
    barrier = Barrier(5)

    def _submit(_idx: int) -> tuple[int, str | None]:
        with TestClient(app) as thread_client:
            headers = auth_headers("provider-hawaii", idempotency_key=idem_key)
            barrier.wait(timeout=10.0)
            resp = thread_client.post("/api/v1/providers/requests", json=payload, headers=headers)
            req_id = resp.json().get("id") if resp.status_code == 201 else None
            return resp.status_code, req_id

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(_submit, range(5)))

    statuses = [status for status, _ in results]
    returned_ids = {req_id for _, req_id in results if req_id is not None}
    assert statuses == [201] * 5, f"Expected all 201 replays with zero 500s, got {results}"
    assert len(returned_ids) == 1

    with session_factory() as verify_session:
        total_requests: int = verify_session.execute(
            text("SELECT COUNT(*) FROM prior_auth_requests")
        ).scalar_one()
        assert total_requests == 1


def test_ct05b_five_concurrent_differing_idempotency_requests_one_201_four_409(
    app_factory: Callable[..., FastAPI],
    session_factory: sessionmaker[Session],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    app = app_factory()
    idem_key = f"ct05-mismatch-{uuid.uuid4()}"
    dos = _future_dos(21)
    barrier = Barrier(5)

    def _submit(units_val: int) -> int:
        payload = {
            "member_id": str(SEED_MEMBER_IDS["member-dave"]),
            "diagnosis_code": "M54.5",
            "planned_date_of_service": dos,
            "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": units_val}],
        }
        with TestClient(app) as thread_client:
            headers = auth_headers("provider-hawaii", idempotency_key=idem_key)
            barrier.wait(timeout=10.0)
            resp = thread_client.post("/api/v1/providers/requests", json=payload, headers=headers)
            return int(resp.status_code)

    with ThreadPoolExecutor(max_workers=5) as pool:
        statuses = sorted(pool.map(_submit, [1, 2, 3, 4, 5]))

    assert statuses == [201, 409, 409, 409, 409]

    with session_factory() as verify_session:
        total_requests: int = verify_session.execute(
            text("SELECT COUNT(*) FROM prior_auth_requests")
        ).scalar_one()
        assert total_requests == 1
