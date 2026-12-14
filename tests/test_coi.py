"""Conflict of Interest (COI) & self-review defense-in-depth tests (COI-01 through COI-05).

Verifies all 5 application choke points plus PostgreSQL trigger enforcement across active COI
(`reviewer-dr-rivera` -> `member-alice`), historical COI (`reviewer-dr-rivera` -> `member-bob`),
self-submission (`submitted_by_user_id == reviewer_id`), and post-claim COI formation.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.seed import (
    SEED_MEMBER_IDS,
    SEED_POLICY_IDS,
    SEED_PRACTICE_IDS,
    SEED_USER_IDS,
)
from tests.conftest import admin_etag_headers


def _future_dos(days_ahead: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days_ahead)).isoformat()


def _submit_request(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    *,
    provider_alias: str,
    member_alias: str,
    days_ahead: int = 10,
) -> dict[str, Any]:
    resp = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS[member_alias]),
            "diagnosis_code": "M54.5",
            "planned_date_of_service": _future_dos(days_ahead),
            "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
        },
        headers=auth_headers(provider_alias),
    )
    assert resp.status_code == 201, resp.text
    result: dict[str, Any] = resp.json()
    return result


# ---------------------------------------------------------------------------
# COI-01: Queue Visibility Excludes Both Active & Historical Treating COI
# ---------------------------------------------------------------------------


def test_coi01_queue_hides_active_and_historical_coi_from_conflicted_physician(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    # Alice: active COI with Dr. Rivera; Bob: historical COI (policy starts today+60); Dave: no COI
    alice_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-maine",
        member_alias="member-alice",
        days_ahead=10,
    )
    bob_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-maine",
        member_alias="member-bob",
        days_ahead=90,
    )
    dave_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-hawaii",
        member_alias="member-dave",
        days_ahead=15,
    )

    # Dr. Rivera sees ONLY Dave's request — Alice (active COI) & Bob (historical COI) are hidden
    rivera_queue = client.get(
        "/api/v1/reviewers/queue",
        headers=auth_headers("reviewer-dr-rivera"),
    )
    assert rivera_queue.status_code == 200
    rivera_ids = [item["request_id"] for item in rivera_queue.json()["items"]]
    assert rivera_ids == [dave_req["id"]]

    # Unconflicted Dr. Chen sees all 3 requests
    chen_queue = client.get(
        "/api/v1/reviewers/queue",
        headers=auth_headers("reviewer-dr-chen"),
    )
    assert chen_queue.status_code == 200
    chen_ids = {item["request_id"] for item in chen_queue.json()["items"]}
    assert chen_ids == {alice_req["id"], bob_req["id"], dave_req["id"]}


# ---------------------------------------------------------------------------
# COI-02: Queue Claim-Next Returns 204 When Only COI Requests Exist
# ---------------------------------------------------------------------------


def test_coi02_claim_next_returns_204_when_only_conflicted_requests_exist(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    alice_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-maine",
        member_alias="member-alice",
        days_ahead=10,
    )
    bob_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-maine",
        member_alias="member-bob",
        days_ahead=90,
    )

    claim_resp = client.post(
        "/api/v1/reviewers/queue/claim",
        headers=auth_headers("reviewer-dr-rivera"),
    )
    assert claim_resp.status_code == 204

    # Both requests remain unassigned (`submitted`) in admin view
    for req_id in (alice_req["id"], bob_req["id"]):
        adm = client.get(
            f"/api/v1/admins/requests/{req_id}",
            headers=auth_headers("ops-admin"),
        ).json()
        assert adm["status"] == "submitted"
        assert adm["assigned_reviewer_id"] is None


# ---------------------------------------------------------------------------
# COI-03: Direct Claim, Direct Read & Self-Submission Return 403 + Audit
# ---------------------------------------------------------------------------


def test_coi03_direct_claim_read_and_self_submission_return_403_with_committed_audit(
    client: TestClient,
    db_session: Session,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    alice_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-maine",
        member_alias="member-alice",
        days_ahead=10,
    )
    bob_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-maine",
        member_alias="member-bob",
        days_ahead=90,
    )

    # 1) Active COI (Alice) & Historical COI (Bob): claim-by-id & read -> 403 + authz.denied
    for req_id in (alice_req["id"], bob_req["id"]):
        r_claim = client.post(
            f"/api/v1/reviewers/requests/{req_id}/claim",
            headers=auth_headers("reviewer-dr-rivera"),
        )
        assert r_claim.status_code == 403

        r_read = client.get(
            f"/api/v1/reviewers/requests/{req_id}",
            headers=auth_headers("reviewer-dr-rivera"),
        )
        assert r_read.status_code == 403

        audit_rows: list[dict[str, Any]] = list(
            db_session.execute(
                text(
                    """
                    SELECT metadata
                    FROM audit_events
                    WHERE request_id = :req_id
                      AND actor_user_id = :actor_id
                      AND action = 'authz.denied'
                    """
                ),
                {
                    "req_id": uuid.UUID(req_id),
                    "actor_id": SEED_USER_IDS["reviewer-dr-rivera"],
                },
            )
            .scalars()
            .all()
        )
        operations = {row["operation"] for row in audit_rows}
        assert {"claim_by_id", "view_request"}.issubset(operations)
        assert all(row["reason_code"] == "coi_violation" for row in audit_rows)

    # 2) Self-submission: request whose submitted_by_user_id == reviewer-dr-chen
    self_req_id = uuid.uuid4()
    db_session.execute(
        text(
            """
            INSERT INTO prior_auth_requests (
                id, request_number, member_id, practice_id, coverage_policy_id,
                submitted_by_user_id, diagnosis_code, planned_date_of_service,
                submission_timezone, status
            ) VALUES (
                :id, 'PA-2026-990001', :member_id, :practice_id, :policy_id,
                :submitter_id, 'M54.5', :dos, 'Pacific/Honolulu', 'submitted'
            )
            """
        ),
        {
            "id": self_req_id,
            "member_id": SEED_MEMBER_IDS["member-dave"],
            "practice_id": SEED_PRACTICE_IDS["practice-hawaii"],
            "policy_id": SEED_POLICY_IDS["policy-dave-active"],
            "submitter_id": SEED_USER_IDS["reviewer-dr-chen"],
            "dos": datetime.now(UTC).date() + timedelta(days=20),
        },
    )
    db_session.execute(
        text(
            """
            INSERT INTO prior_auth_procedures (
                request_id, line_number, code_system, procedure_code, units, decision
            ) VALUES (:req_id, 1, 'CPT', '99213', 1, 'pending')
            """
        ),
        {"req_id": self_req_id},
    )
    db_session.commit()

    # Absent from Dr. Chen's own queue
    chen_queue = client.get(
        "/api/v1/reviewers/queue",
        headers=auth_headers("reviewer-dr-chen"),
    ).json()["items"]
    assert str(self_req_id) not in {item["request_id"] for item in chen_queue}

    # Direct claim & read return 403 with committed self_review_prohibited audit events
    assert (
        client.post(
            f"/api/v1/reviewers/requests/{self_req_id}/claim",
            headers=auth_headers("reviewer-dr-chen"),
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/reviewers/requests/{self_req_id}",
            headers=auth_headers("reviewer-dr-chen"),
        ).status_code
        == 403
    )

    self_audits: list[dict[str, Any]] = list(
        db_session.execute(
            text(
                """
                SELECT metadata
                FROM audit_events
                WHERE request_id = :req_id
                  AND actor_user_id = :actor_id
                  AND action = 'authz.denied'
                """
            ),
            {"req_id": self_req_id, "actor_id": SEED_USER_IDS["reviewer-dr-chen"]},
        )
        .scalars()
        .all()
    )
    assert len(self_audits) == 2
    assert all(row["reason_code"] == "self_review_prohibited" for row in self_audits)


# ---------------------------------------------------------------------------
# COI-04: Ops Admin Assign / Reassign Guard (409 + Committed authz.denied)
# ---------------------------------------------------------------------------


def test_coi04_ops_admin_assign_and_reassign_blocked_on_active_and_historical_coi(
    client: TestClient,
    db_session: Session,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    alice_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-maine",
        member_alias="member-alice",
        days_ahead=10,
    )
    bob_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-maine",
        member_alias="member-bob",
        days_ahead=90,
    )

    # Direct-assign historical COI (Bob -> Dr. Rivera) -> 409
    r_direct_bob = client.post(
        f"/api/v1/admins/requests/{bob_req['id']}/reassign",
        json={
            "target_reviewer_id": str(SEED_USER_IDS["reviewer-dr-rivera"]),
            "reason": "Testing historical COI admin guard.",
        },
        headers=admin_etag_headers(client, bob_req["id"]),
    )
    assert r_direct_bob.status_code == 409

    # Nurse claims Alice's request; Ops Admin attempts reassign to Dr. Rivera (active COI) -> 409
    assert (
        client.post(
            f"/api/v1/reviewers/requests/{alice_req['id']}/claim",
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 200
    )
    r_reassign_alice = client.post(
        f"/api/v1/admins/requests/{alice_req['id']}/reassign",
        json={
            "target_reviewer_id": str(SEED_USER_IDS["reviewer-dr-rivera"]),
            "reason": "Testing active COI admin reassign guard.",
        },
        headers=admin_etag_headers(client, alice_req["id"]),
    )
    assert r_reassign_alice.status_code == 409

    # Assignment remained unchanged (still reviewer-nurse)
    alice_state = client.get(
        f"/api/v1/admins/requests/{alice_req['id']}",
        headers=auth_headers("ops-admin"),
    ).json()
    assert alice_state["assigned_reviewer_id"] == str(SEED_USER_IDS["reviewer-nurse"])

    # Both blocked admin reassignments persisted committed `authz.denied` audit records
    for req_id in (alice_req["id"], bob_req["id"]):
        denied_count: int = db_session.execute(
            text(
                """
                SELECT COUNT(*)
                FROM audit_events
                WHERE request_id = :req_id
                  AND actor_user_id = :admin_id
                  AND action = 'authz.denied'
                """
            ),
            {"req_id": uuid.UUID(req_id), "admin_id": SEED_USER_IDS["ops-admin"]},
        ).scalar_one()
        assert denied_count == 1


# ---------------------------------------------------------------------------
# COI-05: Post-Claim COI Formation Blocks Decision Mid-Review (403)
# ---------------------------------------------------------------------------


def test_coi05_post_claim_coi_blocks_decision_and_allows_admin_reassignment(
    client: TestClient,
    db_session: Session,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    dave_req = _submit_request(
        client,
        auth_headers,
        provider_alias="provider-hawaii",
        member_alias="member-dave",
        days_ahead=14,
    )
    req_id = dave_req["id"]
    proc_id = dave_req["procedures"][0]["id"]

    # Dr. Chen has no COI initially -> claims successfully
    assert (
        client.post(
            f"/api/v1/reviewers/requests/{req_id}/claim",
            headers=auth_headers("reviewer-dr-chen"),
        ).status_code
        == 200
    )

    # New treating relationship forms mid-review between Dr. Chen and Dave
    db_session.execute(
        text(
            """
            INSERT INTO clinician_patient_relationships (
                clinician_user_id, member_id, effective_from, effective_to, relationship_type
            ) VALUES (
                :clinician_id, :member_id, DATE '2026-01-01', NULL, 'treating_physician'
            )
            """
        ),
        {
            "clinician_id": SEED_USER_IDS["reviewer-dr-chen"],
            "member_id": SEED_MEMBER_IDS["member-dave"],
        },
    )
    db_session.commit()

    # Dr. Chen's decision attempt is rejected 403 + committed authz.denied audit
    r_decide = client.post(
        f"/api/v1/reviewers/requests/{req_id}/decision",
        json={"procedures": [{"procedure_id": proc_id, "decision": "approved"}]},
        headers=auth_headers("reviewer-dr-chen"),
    )
    assert r_decide.status_code == 403

    denied_meta: dict[str, Any] = db_session.execute(
        text(
            """
            SELECT metadata
            FROM audit_events
            WHERE request_id = :req_id
              AND actor_user_id = :actor_id
              AND action = 'authz.denied'
            """
        ),
        {"req_id": uuid.UUID(req_id), "actor_id": SEED_USER_IDS["reviewer-dr-chen"]},
    ).scalar_one()
    assert denied_meta["operation"] == "submit_decision"
    assert denied_meta["reason_code"] == "coi_violation"

    # Request remains `in_review`, so Ops Admin can reassign to unconflicted nurse who decides
    assert (
        client.post(
            f"/api/v1/admins/requests/{req_id}/reassign",
            json={
                "target_reviewer_id": str(SEED_USER_IDS["reviewer-nurse"]),
                "reason": "Post-claim COI discovered; reassigned to unconflicted nurse.",
            },
            headers=admin_etag_headers(client, req_id),
        ).status_code
        == 200
    )
    r_nurse_decide = client.post(
        f"/api/v1/reviewers/requests/{req_id}/decision",
        json={"procedures": [{"procedure_id": proc_id, "decision": "approved"}]},
        headers=auth_headers("reviewer-nurse"),
    )
    assert r_nurse_decide.status_code == 200
    assert r_nurse_decide.json()["status"] == "approved"
