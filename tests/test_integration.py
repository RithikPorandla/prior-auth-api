"""End-to-end API integration tests (IT-01 through IT-08) against real PostgreSQL 16."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.api.errors import PROBLEM_JSON_MEDIA_TYPE
from app.db.seed import (
    SEED_MEMBER_IDS,
    SEED_POLICY_IDS,
    SEED_PRACTICE_IDS,
    SEED_USER_IDS,
)
from app.domain.clock import FixedClock
from tests.conftest import admin_etag_headers

REPO_ROOT = Path(__file__).resolve().parent.parent


def _future_dos(days_ahead: int = 10) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days_ahead)).isoformat()


def _submit_valid_request(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    *,
    provider_alias: str = "provider-maine",
    member_alias: str = "member-alice",
    planned_dos: str | None = None,
    diagnosis_code: str = "m17.11",
    clinical_note: str | None = "Synthetic clinical indication for arthroplasty.",
    procedures: list[dict[str, Any]] | None = None,
    service_timezone: str | None = None,
    idempotency_key: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "member_id": str(SEED_MEMBER_IDS[member_alias]),
        "diagnosis_code": diagnosis_code,
        "planned_date_of_service": planned_dos or _future_dos(10),
        "clinical_note": clinical_note,
        "procedures": procedures
        or [
            {"code_system": "CPT", "procedure_code": "27447", "units": 1},
            {
                "code_system": "HCPCS",
                "procedure_code": "j1745",
                "units": 35,
                "confirm_high_units": True,
                "high_units_justification": "Weight-based biologic infusion protocol (35 units).",
            },
        ],
    }
    if service_timezone is not None:
        payload["service_timezone"] = service_timezone

    resp = client.post(
        "/api/v1/providers/requests",
        json=payload,
        headers=auth_headers(
            provider_alias,
            idempotency_key=idempotency_key,
            request_id=request_id,
        ),
    )
    assert resp.status_code == 201, resp.text
    result: dict[str, Any] = resp.json()
    return result


# ---------------------------------------------------------------------------
# Health Probes
# ---------------------------------------------------------------------------


def test_health_live_and_ready_endpoints(client: TestClient) -> None:
    live = client.get("/health/live")
    assert live.status_code == 200
    assert live.json() == {"status": "ok"}
    assert "X-Request-ID" in live.headers

    ready = client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready"}
    assert "X-Request-ID" in ready.headers


# ---------------------------------------------------------------------------
# IT-01: Full Happy-Path Lifecycle, Role Projections & Immutable Audit Trail
# ---------------------------------------------------------------------------


def test_it01_full_lifecycle_role_projections_and_audit_trail(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    # 1. Provider submits a 2-procedure request (lowercase codes + high-units override)
    submit_resp = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-alice"]),
            "diagnosis_code": "m17.11",
            "planned_date_of_service": _future_dos(14),
            "clinical_note": "Synthetic clinical summary: refractory knee osteoarthritis.",
            "procedures": [
                {"code_system": "CPT", "procedure_code": "27447", "units": 1},
                {
                    "code_system": "HCPCS",
                    "procedure_code": "j1745",
                    "units": 35,
                    "confirm_high_units": True,
                    "high_units_justification": "Weight-based biologic dosing verified.",
                },
            ],
        },
        headers=auth_headers("provider-maine", request_id="it01-submit-001"),
    )
    assert submit_resp.status_code == 201
    assert submit_resp.headers["X-Request-ID"] == "it01-submit-001"
    created = submit_resp.json()
    req_id = created["id"]
    assert submit_resp.headers["Location"] == f"/api/v1/providers/requests/{req_id}"
    assert created["status"] == "submitted"
    assert created["diagnosis_code"] == "M17.11"
    assert created["submission_timezone"] == "America/New_York"
    assert created["procedures"][0]["procedure_code"] == "27447"
    assert created["procedures"][0]["high_units_flagged"] is False
    assert created["procedures"][1]["procedure_code"] == "J1745"
    assert created["procedures"][1]["high_units_flagged"] is True

    proc1_id = created["procedures"][0]["id"]
    proc2_id = created["procedures"][1]["id"]

    # 2. Reviewer views non-clinical queue and claims next atomically
    queue_resp = client.get("/api/v1/reviewers/queue", headers=auth_headers("reviewer-nurse"))
    assert queue_resp.status_code == 200
    queue_items = queue_resp.json()["items"]
    assert len(queue_items) == 1
    assert queue_items[0]["request_id"] == req_id
    assert queue_items[0]["procedure_count"] == 2
    assert queue_items[0]["high_units_flagged"] is True
    assert "clinical_note" not in queue_items[0]

    claim_resp = client.post(
        "/api/v1/reviewers/queue/claim",
        headers=auth_headers("reviewer-nurse", request_id="it01-claim-001"),
    )
    assert claim_resp.status_code == 200
    claimed = claim_resp.json()
    assert claimed["id"] == req_id
    assert claimed["status"] == "in_review"
    assert claimed["assigned_reviewer_id"] == str(SEED_USER_IDS["reviewer-nurse"])
    assert claimed["coverage"]["coverage_policy_id"] == str(SEED_POLICY_IDS["policy-alice-active"])

    # 3. Reviewer submits atomic mixed decision -> partially_approved
    decision_resp = client.post(
        f"/api/v1/reviewers/requests/{req_id}/decision",
        json={
            "decision_summary": "Arthroplasty approved; infusion denied pending step therapy.",
            "procedures": [
                {
                    "procedure_id": proc1_id,
                    "decision": "approved",
                    "internal_reviewer_notes": "Imaging meets surgical necessity threshold.",
                },
                {
                    "procedure_id": proc2_id,
                    "decision": "denied",
                    "denial_reason_code": "STEP_THERAPY_MISSING",
                    "denial_reason": "Required first-line DMARD trial documentation is missing.",
                    "internal_reviewer_notes": "Internal note: no DMARD chart note attached.",
                },
            ],
        },
        headers=auth_headers("reviewer-nurse", request_id="it01-decide-001"),
    )
    assert decision_resp.status_code == 200
    decided = decision_resp.json()
    assert decided["status"] == "partially_approved"
    assert decided["decided_by_user_id"] == str(SEED_USER_IDS["reviewer-nurse"])
    assert decided["decided_at"] is not None
    assert decided["procedures"][0]["decision"] == "approved"
    assert decided["procedures"][1]["decision"] == "denied"
    assert decided["procedures"][1]["denial_reason_code"] == "STEP_THERAPY_MISSING"

    # 4. Every persona reads detail & list with its exact allowlist projection
    # Provider Office
    prov_get = client.get(
        f"/api/v1/providers/requests/{req_id}",
        headers=auth_headers("provider-maine"),
    )
    assert prov_get.status_code == 200
    prov_body = prov_get.json()
    assert prov_body["status"] == "partially_approved"
    assert prov_body["clinical_note"] is not None
    assert prov_body["procedures"][1]["denial_reason"] is not None
    assert "internal_reviewer_notes" not in prov_body["procedures"][1]
    assert "assigned_reviewer_id" not in prov_body
    assert "decided_by_user_id" not in prov_body

    prov_list = client.get("/api/v1/providers/requests", headers=auth_headers("provider-maine"))
    assert prov_list.status_code == 200
    assert prov_list.json()["page"]["total"] == 1

    # Member
    mem_get = client.get(
        f"/api/v1/members/requests/{req_id}",
        headers=auth_headers("member-alice"),
    )
    assert mem_get.status_code == 200
    mem_body = mem_get.json()
    assert mem_body["status"] == "partially_approved"
    assert [p["decision"] for p in mem_body["procedures"]] == ["approved", "denied"]
    assert "clinical_note" not in mem_body
    assert "denial_reason" not in mem_body["procedures"][1]
    assert "high_units_justification" not in mem_body["procedures"][1]

    mem_list = client.get("/api/v1/members/requests", headers=auth_headers("member-alice"))
    assert mem_list.status_code == 200
    assert mem_list.json()["page"]["total"] == 1

    # Reviewer (decided request remains readable by deciding reviewer)
    rev_get = client.get(
        f"/api/v1/reviewers/requests/{req_id}",
        headers=auth_headers("reviewer-nurse"),
    )
    assert rev_get.status_code == 200
    assert rev_get.json()["procedures"][0]["internal_reviewer_notes"] is not None

    # Ops Admin
    adm_get = client.get(
        f"/api/v1/admins/requests/{req_id}",
        headers=auth_headers("ops-admin"),
    )
    assert adm_get.status_code == 200
    assert adm_get.json()["submitted_by_user_id"] == str(SEED_USER_IDS["provider-maine"])
    assert adm_get.json()["decision_summary"] is not None

    # Auditor (read-only seam)
    aud_get = client.get(
        f"/api/v1/auditors/requests/{req_id}",
        headers=auth_headers("auditor-pat"),
    )
    assert aud_get.status_code == 200
    assert aud_get.json()["id"] == req_id

    # 5. Chronological audit trail & GIN list-viewed audit query
    trail_resp = client.get(
        f"/api/v1/admins/requests/{req_id}/audit-events",
        headers=auth_headers("ops-admin"),
    )
    assert trail_resp.status_code == 200
    events = trail_resp.json()["events"]
    actions = [ev["action"] for ev in events]
    assert "request.submitted" in actions
    assert "request.claimed" in actions
    assert "request.decided" in actions
    assert actions.count("request.viewed") >= 5
    for ev in events:
        assert ev["actor_user_id"] is not None
        assert ev["actor_role"] is not None
        assert ev["occurred_at"] is not None
        assert ev["correlation_id"]

    # GIN JSONB query finds list_viewed events whose metadata.returned_request_ids included req_id
    list_audit_resp = client.get(
        "/api/v1/admins/audit-events",
        params={"returned_request_id": req_id},
        headers=auth_headers("ops-admin"),
    )
    assert list_audit_resp.status_code == 200
    list_events = list_audit_resp.json()["items"]
    assert len(list_events) >= 2
    assert all(ev["action"] == "request.list_viewed" for ev in list_events)
    assert all(req_id in ev["metadata"]["returned_request_ids"] for ev in list_events)


# ---------------------------------------------------------------------------
# IT-02: Temporal Coverage, Expired Linkage & Maine vs Hawaii Timezone HTTP
# ---------------------------------------------------------------------------


def test_it02_temporal_coverage_and_expired_linkage_boundaries(
    app_factory: Callable[..., FastAPI],
    db_session: Session,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    # Choose a future reference clock strictly after Carol's seeded expired policy (today - 30d),
    # while Carol's seeded terminated policy still spans the range (proving terminated != active).
    today = datetime.now(UTC).date()
    clock_date = today + timedelta(days=15)
    window_start = clock_date + timedelta(days=15)
    window_end = clock_date + timedelta(days=45)
    pre_dos = clock_date + timedelta(days=5)
    post_dos = window_end + timedelta(days=1)

    policy_id = uuid.uuid4()
    db_session.execute(
        text(
            """
            INSERT INTO coverage_policies (
                id, member_id, plan_code, status, effective_from, effective_to
            )
            VALUES (
                :id, :member_id, 'OXB-BOUNDED-WINDOW', 'active',
                :effective_from, :effective_to
            )
            """
        ),
        {
            "id": policy_id,
            "member_id": SEED_MEMBER_IDS["member-carol"],
            "effective_from": window_start,
            "effective_to": window_end,
        },
    )
    db_session.commit()

    fixed_clock = FixedClock(
        datetime(clock_date.year, clock_date.month, clock_date.day, 16, 0, 0, tzinfo=UTC)
    )
    with TestClient(app_factory(clock=fixed_clock)) as tz_client:

        def _submit_carol(dos: str) -> Any:
            return tz_client.post(
                "/api/v1/providers/requests",
                json={
                    "member_id": str(SEED_MEMBER_IDS["member-carol"]),
                    "diagnosis_code": "M54.5",
                    "planned_date_of_service": dos,
                    "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
                },
                headers=auth_headers("provider-maine"),
            )

        # Pre-effective (and terminated policy spans date) -> 422 COVERAGE_INACTIVE_ON_DOS
        r_pre = _submit_carol(pre_dos.isoformat())
        assert r_pre.status_code == 422
        assert {e["code"] for e in r_pre.json()["errors"]} == {"COVERAGE_INACTIVE_ON_DOS"}

        # Exact effective_from boundary -> 201 with snapshotted coverage_policy_id
        r_start = _submit_carol(window_start.isoformat())
        assert r_start.status_code == 201
        adm_view = tz_client.get(
            f"/api/v1/admins/requests/{r_start.json()['id']}",
            headers=auth_headers("ops-admin"),
        )
        assert adm_view.json()["coverage"]["coverage_policy_id"] == str(policy_id)

        # Exact effective_to boundary -> 201
        r_end = _submit_carol(window_end.isoformat())
        assert r_end.status_code == 201

        # Day after effective_to -> 422 COVERAGE_INACTIVE_ON_DOS
        r_post = _submit_carol(post_dos.isoformat())
        assert r_post.status_code == 422
        assert {e["code"] for e in r_post.json()["errors"]} == {"COVERAGE_INACTIVE_ON_DOS"}

        # Expired patient_practice_links (member-bob @ Texas ended 2024-12-31) -> Gate 2 403
        r_expired_link = tz_client.post(
            "/api/v1/providers/requests",
            json={
                "member_id": str(SEED_MEMBER_IDS["member-bob"]),
                "diagnosis_code": "M54.5",
                "planned_date_of_service": window_start.isoformat(),
                "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
            },
            headers=auth_headers("provider-texas"),
        )
        assert r_expired_link.status_code == 403
        assert r_expired_link.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
        assert "not actively linked" in r_expired_link.json()["detail"].lower()


def test_it02_maine_vs_hawaii_http_timezone_boundary_with_fixed_clock(
    app_factory: Callable[..., FastAPI],
    auth_headers: Callable[..., dict[str, str]],
    session_factory: sessionmaker[Session],
) -> None:
    # 05:00:00Z on any date is 00:00 EST / 01:00 EDT in Maine (ref_day)
    # and 19:00 HST in Hawaii (ref_day - 1), squarely inside seeded active coverage.
    ref_day = datetime.now(UTC).date() + timedelta(days=5)
    hawaii_today_str = (ref_day - timedelta(days=1)).isoformat()
    future_str = (ref_day + timedelta(days=5)).isoformat()
    fixed_clock = FixedClock(
        datetime(ref_day.year, ref_day.month, ref_day.day, 5, 0, 0, tzinfo=UTC)
    )
    with TestClient(app_factory(clock=fixed_clock)) as tz_client:
        # Maine submits ref_day - 1 -> already past in America/New_York -> 422 DOS_IN_PAST
        maine_resp = tz_client.post(
            "/api/v1/providers/requests",
            json={
                "member_id": str(SEED_MEMBER_IDS["member-alice"]),
                "diagnosis_code": "M54.5",
                "planned_date_of_service": hawaii_today_str,
                "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
            },
            headers=auth_headers("provider-maine"),
        )
        assert maine_resp.status_code == 422
        assert "DOS_IN_PAST" in {e["code"] for e in maine_resp.json()["errors"]}

        # Hawaii submits ref_day - 1 -> still same day in Pacific/Honolulu -> 201 Created!
        hawaii_resp = tz_client.post(
            "/api/v1/providers/requests",
            json={
                "member_id": str(SEED_MEMBER_IDS["member-dave"]),
                "diagnosis_code": "M54.5",
                "planned_date_of_service": hawaii_today_str,
                "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
            },
            headers=auth_headers("provider-hawaii"),
        )
        assert hawaii_resp.status_code == 201
        assert hawaii_resp.json()["submission_timezone"] == "Pacific/Honolulu"

        # Override to a zone the Maine practice does not serve -> 422, judged in Maine's zone
        unserved_resp = tz_client.post(
            "/api/v1/providers/requests",
            json={
                "member_id": str(SEED_MEMBER_IDS["member-alice"]),
                "diagnosis_code": "M54.5",
                "planned_date_of_service": hawaii_today_str,
                "service_timezone": "Pacific/Honolulu",
                "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
            },
            headers=auth_headers("provider-maine"),
        )
        assert unserved_resp.status_code == 422
        assert {e["code"] for e in unserved_resp.json()["errors"]} == {
            "SERVICE_TIMEZONE_NOT_SERVED",
            "DOS_IN_PAST",
        }

        # Once the practice registers a Hawaii site, the same override is accepted
        with session_factory() as s:
            s.execute(
                text(
                    "UPDATE practices SET additional_service_timezones = "
                    "ARRAY['Pacific/Honolulu'] WHERE id = :id"
                ),
                {"id": SEED_PRACTICE_IDS["practice-maine"]},
            )
            s.commit()
        override_resp = tz_client.post(
            "/api/v1/providers/requests",
            json={
                "member_id": str(SEED_MEMBER_IDS["member-alice"]),
                "diagnosis_code": "M54.5",
                "planned_date_of_service": hawaii_today_str,
                "service_timezone": "Pacific/Honolulu",
                "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
            },
            headers=auth_headers("provider-maine"),
        )
        assert override_resp.status_code == 201
        assert override_resp.json()["submission_timezone"] == "Pacific/Honolulu"

        # Invalid IANA service_timezone -> 422 INVALID_TIMEZONE
        bad_tz_resp = tz_client.post(
            "/api/v1/providers/requests",
            json={
                "member_id": str(SEED_MEMBER_IDS["member-alice"]),
                "diagnosis_code": "M54.5",
                "planned_date_of_service": future_str,
                "service_timezone": "Mars/Olympus_Mons",
                "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
            },
            headers=auth_headers("provider-maine"),
        )
        assert bad_tz_resp.status_code == 422
        assert "INVALID_TIMEZONE" in {e["code"] for e in bad_tz_resp.json()["errors"]}


# ---------------------------------------------------------------------------
# IT-03: Gate 2 HIPAA Anti-Enumeration (403) vs Gate 3 Full Aggregation (422)
# ---------------------------------------------------------------------------


def test_it03_gate2_hipaa_anti_enumeration_and_gate3_full_aggregation(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    past_date = (datetime.now(UTC).date() - timedelta(days=10)).isoformat()

    # Gate 2a: Unlinked member WITH lapsed coverage + past DOS + invalid codes
    # Must fail closed 403 BEFORE inspecting coverage or leaking any clinical/coverage defect!
    unlinked_resp = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-carol"]),
            "diagnosis_code": "INVALID",
            "planned_date_of_service": past_date,
            "procedures": [{"code_system": "CPT", "procedure_code": "BAD", "units": 50}],
        },
        headers=auth_headers("provider-hawaii", request_id="it03-unlinked"),
    )
    # Gate 2b: Completely nonexistent member UUID
    nonexistent_resp = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(uuid.uuid4()),
            "diagnosis_code": "M54.5",
            "planned_date_of_service": _future_dos(10),
            "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
        },
        headers=auth_headers("provider-hawaii", request_id="it03-nonexistent"),
    )

    assert unlinked_resp.status_code == 403
    assert nonexistent_resp.status_code == 403
    assert unlinked_resp.json()["title"] == nonexistent_resp.json()["title"]
    assert unlinked_resp.json()["detail"] == nonexistent_resp.json()["detail"]
    assert "coverage" not in unlinked_resp.text.lower()
    assert "dos_in_past" not in unlinked_resp.text.lower()

    # Gate 3: Linked member (member-carol @ practice-maine has expired/terminated coverage)
    # Submit 5 simultaneous defects -> single RFC 9457 422 listing ALL 5 errors!
    gate3_resp = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-carol"]),
            "diagnosis_code": "123.4",
            "planned_date_of_service": past_date,
            "procedures": [
                {"code_system": "CPT", "procedure_code": "BAD1", "units": 1},
                {"code_system": "HCPCS", "procedure_code": "J1745", "units": 50},
            ],
        },
        headers=auth_headers("provider-maine", request_id="it03-gate3-multi"),
    )
    assert gate3_resp.status_code == 422
    assert gate3_resp.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
    problem = gate3_resp.json()
    assert problem["correlation_id"] == "it03-gate3-multi"
    errors = problem["errors"]
    codes_and_pointers = {(e["code"], e["pointer"]) for e in errors}
    assert ("DOS_IN_PAST", "/planned_date_of_service") in codes_and_pointers
    assert ("COVERAGE_INACTIVE_ON_DOS", "/planned_date_of_service") in codes_and_pointers
    assert ("INVALID_DIAGNOSIS_CODE", "/diagnosis_code") in codes_and_pointers
    assert ("INVALID_PROCEDURE_CODE", "/procedures/0/procedure_code") in codes_and_pointers
    assert ("UNITS_EXCEED_THRESHOLD", "/procedures/1/units") in codes_and_pointers
    assert all(e["remediation"] for e in errors)


# ---------------------------------------------------------------------------
# IT-04: Supportability, Gate 1 Capture, Duplicate X-Request-ID & Audited Query
# ---------------------------------------------------------------------------


def test_it04_submission_attempts_gate1_duplicate_correlation_id_and_admin_search(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    shared_corr_id = "partner-retry-corr-001"

    # (a) Malformed JSON -> 400 + submission_attempts (rejected_malformed)
    r_malformed = client.post(
        "/api/v1/providers/requests",
        content=b'{"member_id": "broken json',
        headers={
            **auth_headers("provider-maine", request_id=shared_corr_id),
            "Content-Type": "application/json",
        },
    )
    assert r_malformed.status_code == 400
    assert r_malformed.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
    assert r_malformed.headers["X-Request-ID"] == shared_corr_id
    assert r_malformed.json()["errors"][0]["code"] == "MALFORMED_JSON"

    # (b) Pydantic schema failure REUSING exact same X-Request-ID -> 422, ZERO 500 UniqueViolation!
    r_schema = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": "not-a-uuid",
            "diagnosis_code": "M54.5",
            "planned_date_of_service": _future_dos(10),
            "procedures": [],
            "unexpected_extra_field": "raw-secret-should-not-persist",
        },
        headers=auth_headers("provider-maine", request_id=shared_corr_id),
    )
    assert r_schema.status_code == 422
    assert r_schema.headers["X-Request-ID"] == shared_corr_id

    # (c) Gate 2 unlinked patient -> 403
    r_authz = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-dave"]),
            "diagnosis_code": "M54.5",
            "planned_date_of_service": _future_dos(10),
            "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
        },
        headers=auth_headers("provider-maine", request_id="support-authz-403"),
    )
    assert r_authz.status_code == 403

    # (d) Gate 3 domain validation -> 422
    r_domain = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-alice"]),
            "diagnosis_code": "BAD",
            "planned_date_of_service": _future_dos(10),
            "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 45}],
        },
        headers=auth_headers("provider-maine", request_id="support-domain-422"),
    )
    assert r_domain.status_code == 422

    # Ops Admin queries by duplicated correlation_id -> both rows present!
    by_corr = client.get(
        "/api/v1/admins/submission-attempts",
        params={"correlation_id": shared_corr_id},
        headers=auth_headers("ops-admin", request_id="admin-support-lookup-001"),
    )
    assert by_corr.status_code == 200
    corr_items = by_corr.json()["items"]
    assert len(corr_items) == 2
    assert {item["outcome"] for item in corr_items} == {
        "rejected_malformed",
        "rejected_validation",
    }
    assert "raw-secret-should-not-persist" not in by_corr.text
    for item in corr_items:
        for err in item["error_summary"]:
            assert set(err.keys()) == {"code", "pointer"}

    # Ops Admin queries by practice_id & UTC time window (`from` / `to`)
    now = datetime.now(UTC)
    by_practice = client.get(
        "/api/v1/admins/submission-attempts",
        params={
            "practice_id": str(SEED_PRACTICE_IDS["practice-maine"]),
            "from": (now - timedelta(minutes=5)).isoformat(),
            "to": (now + timedelta(minutes=5)).isoformat(),
        },
        headers=auth_headers("ops-admin"),
    )
    assert by_practice.status_code == 200
    assert by_practice.json()["page"]["total"] == 4

    # Verify the support lookup itself wrote a `submission_attempts.viewed` audit event
    audit_resp = client.get(
        "/api/v1/admins/audit-events",
        params={"action": "submission_attempts.viewed"},
        headers=auth_headers("ops-admin"),
    )
    assert audit_resp.status_code == 200
    assert audit_resp.json()["page"]["total"] >= 2


# ---------------------------------------------------------------------------
# IT-05: Idempotency-Key Replay, 409 Mismatch & Post-422-Fix Retry
# ---------------------------------------------------------------------------


def test_it05_idempotency_key_replay_mismatch_and_post_validation_fix_retry(
    client: TestClient,
    db_session: Session,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    payload = {
        "member_id": str(SEED_MEMBER_IDS["member-alice"]),
        "diagnosis_code": "M17.11",
        "planned_date_of_service": _future_dos(15),
        "clinical_note": "Idempotency test clinical note.",
        "procedures": [{"code_system": "CPT", "procedure_code": "27447", "units": 1}],
    }

    # (a) Valid payload sent twice with same Idempotency-Key -> 2nd replays exact 201
    r1 = client.post(
        "/api/v1/providers/requests",
        json=payload,
        headers=auth_headers("provider-maine", idempotency_key="idem-key-alpha"),
    )
    assert r1.status_code == 201
    assert "Idempotent-Replayed" not in r1.headers

    r2 = client.post(
        "/api/v1/providers/requests",
        json=payload,
        headers=auth_headers("provider-maine", idempotency_key="idem-key-alpha"),
    )
    assert r2.status_code == 201
    assert r2.headers.get("Idempotent-Replayed") == "true"
    assert r2.json()["id"] == r1.json()["id"]
    assert r2.json()["request_number"] == r1.json()["request_number"]

    req_count: int = db_session.execute(
        text("SELECT COUNT(*) FROM prior_auth_requests")
    ).scalar_one()
    assert req_count == 1

    # (b) Same key with modified payload -> 409 IDEMPOTENCY_KEY_PAYLOAD_MISMATCH
    modified = {**payload, "diagnosis_code": "M54.5"}
    r_mismatch = client.post(
        "/api/v1/providers/requests",
        json=modified,
        headers=auth_headers("provider-maine", idempotency_key="idem-key-alpha"),
    )
    assert r_mismatch.status_code == 409
    assert r_mismatch.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
    assert r_mismatch.json()["errors"][0]["code"] == "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH"

    # (c) Failed 422 payload with key does NOT burn key; fixed payload with same key succeeds 201!
    bad_payload = {**payload, "diagnosis_code": "INVALID"}
    r_fail = client.post(
        "/api/v1/providers/requests",
        json=bad_payload,
        headers=auth_headers("provider-maine", idempotency_key="idem-key-retry-after-fix"),
    )
    assert r_fail.status_code == 422

    # A different order (next day), so the default duplicate guard doesn't apply.
    next_day = (
        date.fromisoformat(payload["planned_date_of_service"]) + timedelta(days=1)
    ).isoformat()
    r_fixed = client.post(
        "/api/v1/providers/requests",
        json={**payload, "planned_date_of_service": next_day},
        headers=auth_headers("provider-maine", idempotency_key="idem-key-retry-after-fix"),
    )
    assert r_fixed.status_code == 201
    assert "Idempotent-Replayed" not in r_fixed.headers
    assert r_fixed.json()["id"] != r1.json()["id"]


# ---------------------------------------------------------------------------
# IT-06: Ops Admin Direct-Assign, Reassign, Unassign & Mandatory Reason
# ---------------------------------------------------------------------------


def test_it06_ops_admin_assign_reassign_unassign_and_mandatory_reason(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    created = _submit_valid_request(client, auth_headers, member_alias="member-alice")
    req_id = created["id"]
    proc1_id = created["procedures"][0]["id"]
    proc2_id = created["procedures"][1]["id"]

    # Missing/blank reason -> 422 REASON_REQUIRED
    r_blank = client.post(
        f"/api/v1/admins/requests/{req_id}/reassign",
        json={
            "target_reviewer_id": str(SEED_USER_IDS["reviewer-nurse"]),
            "reason": "   ",
        },
        headers=admin_etag_headers(client, req_id),
    )
    assert r_blank.status_code == 422
    assert r_blank.json()["errors"][0]["code"] == "REASON_REQUIRED"

    # Unassigning an already-submitted request -> 409 REQUEST_ALREADY_UNASSIGNED
    r_already_unassigned = client.post(
        f"/api/v1/admins/requests/{req_id}/reassign",
        json={"target_reviewer_id": None, "reason": "Already unassigned check."},
        headers=admin_etag_headers(client, req_id),
    )
    assert r_already_unassigned.status_code == 409

    # (a) Direct-assign submitted -> in_review (reviewer-nurse)
    r_direct = client.post(
        f"/api/v1/admins/requests/{req_id}/reassign",
        json={
            "target_reviewer_id": str(SEED_USER_IDS["reviewer-nurse"]),
            "reason": "Expedited surgical queue direct assignment.",
        },
        headers=admin_etag_headers(client, req_id),
    )
    assert r_direct.status_code == 200
    assert r_direct.json()["status"] == "in_review"
    assert r_direct.json()["assigned_reviewer_id"] == str(SEED_USER_IDS["reviewer-nurse"])

    # (b) Reassign in_review (reviewer-nurse -> reviewer-dr-chen)
    r_reassign = client.post(
        f"/api/v1/admins/requests/{req_id}/reassign",
        json={
            "target_reviewer_id": str(SEED_USER_IDS["reviewer-dr-chen"]),
            "reason": "Nurse OOO; handing off to physician reviewer.",
        },
        headers=admin_etag_headers(client, req_id),
    )
    assert r_reassign.status_code == 200
    assert r_reassign.json()["assigned_reviewer_id"] == str(SEED_USER_IDS["reviewer-dr-chen"])

    # Old assignee (reviewer-nurse) can no longer decide -> 403
    r_old_decide = client.post(
        f"/api/v1/reviewers/requests/{req_id}/decision",
        json={
            "procedures": [
                {"procedure_id": proc1_id, "decision": "approved"},
                {"procedure_id": proc2_id, "decision": "approved"},
            ]
        },
        headers=auth_headers("reviewer-nurse"),
    )
    assert r_old_decide.status_code == 403

    # (c) Unassign in_review -> submitted (returns to queue)
    r_unassign = client.post(
        f"/api/v1/admins/requests/{req_id}/reassign",
        json={"target_reviewer_id": None, "reason": "Returning to shared queue for shift change."},
        headers=admin_etag_headers(client, req_id),
    )
    assert r_unassign.status_code == 200
    assert r_unassign.json()["status"] == "submitted"
    assert r_unassign.json()["assigned_reviewer_id"] is None

    # Confirm returned to reviewer queue and can be claimed & decided by reviewer-dr-chen
    r_claim = client.post(
        f"/api/v1/reviewers/requests/{req_id}/claim",
        headers=auth_headers("reviewer-dr-chen"),
    )
    assert r_claim.status_code == 200

    r_decide = client.post(
        f"/api/v1/reviewers/requests/{req_id}/decision",
        json={
            "procedures": [
                {"procedure_id": proc1_id, "decision": "approved"},
                {"procedure_id": proc2_id, "decision": "approved"},
            ]
        },
        headers=auth_headers("reviewer-dr-chen"),
    )
    assert r_decide.status_code == 200
    assert r_decide.json()["status"] == "approved"

    # Audit trail records direct-assign, reassign, and unassign with reasons
    trail = client.get(
        f"/api/v1/admins/requests/{req_id}/audit-events",
        headers=auth_headers("ops-admin"),
    ).json()["events"]
    reassign_events = [e for e in trail if e["action"] == "request.reassigned"]
    unassign_events = [e for e in trail if e["action"] == "request.unassigned"]
    assert len(reassign_events) == 2
    assert len(unassign_events) == 1
    assert unassign_events[0]["metadata"]["reason"] == "Returning to shared queue for shift change."


# ---------------------------------------------------------------------------
# IT-07: App-Layer Finality (409 REQUEST_ALREADY_DECIDED)
# ---------------------------------------------------------------------------


def test_it07_app_layer_finality_blocks_post_decision_mutations(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    created = _submit_valid_request(client, auth_headers, member_alias="member-alice")
    req_id = created["id"]
    proc1_id = created["procedures"][0]["id"]
    proc2_id = created["procedures"][1]["id"]

    assert (
        client.post(
            f"/api/v1/reviewers/requests/{req_id}/claim",
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/v1/reviewers/requests/{req_id}/decision",
            json={
                "procedures": [
                    {"procedure_id": proc1_id, "decision": "approved"},
                    {"procedure_id": proc2_id, "decision": "approved"},
                ]
            },
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 200
    )

    # (a) Reviewer re-decision -> 409
    r_redecide = client.post(
        f"/api/v1/reviewers/requests/{req_id}/decision",
        json={
            "procedures": [
                {"procedure_id": proc1_id, "decision": "denied", "denial_reason": "Changed mind"},
                {"procedure_id": proc2_id, "decision": "denied", "denial_reason": "Changed mind"},
            ]
        },
        headers=auth_headers("reviewer-nurse"),
    )
    assert r_redecide.status_code == 409

    # (b) Ops Admin reassign & unassign -> 409
    r_reassign = client.post(
        f"/api/v1/admins/requests/{req_id}/reassign",
        json={
            "target_reviewer_id": str(SEED_USER_IDS["reviewer-dr-chen"]),
            "reason": "Reopen attempt",
        },
        headers=admin_etag_headers(client, req_id),
    )
    assert r_reassign.status_code == 409

    r_unassign = client.post(
        f"/api/v1/admins/requests/{req_id}/reassign",
        json={"target_reviewer_id": None, "reason": "Unassign finalized attempt"},
        headers=admin_etag_headers(client, req_id),
    )
    assert r_unassign.status_code == 409

    # (c) Reviewer claim-by-ID -> 409
    r_reclaim = client.post(
        f"/api/v1/reviewers/requests/{req_id}/claim",
        headers=auth_headers("reviewer-dr-chen"),
    )
    assert r_reclaim.status_code == 409


# ---------------------------------------------------------------------------
# IT-08: Live /openapi.json == docs/openapi.json & Contract Verification
# ---------------------------------------------------------------------------


def test_it08_live_openapi_matches_committed_spec_and_enforces_persona_exclusions(
    client: TestClient,
) -> None:
    live_resp = client.get("/openapi.json")
    assert live_resp.status_code == 200
    live_spec = live_resp.json()

    committed_path = REPO_ROOT / "docs" / "openapi.json"
    assert committed_path.is_file(), "docs/openapi.json must exist"
    committed_spec = json.loads(committed_path.read_text(encoding="utf-8"))

    # Live OpenAPI schema matches committed docs/openapi.json verbatim
    assert live_spec == committed_spec
    assert str(live_spec["openapi"]).startswith("3.1.")

    schemas = live_spec["components"]["schemas"]
    assert "ProblemDetails" in schemas
    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas
    assert "BearerAuth" in live_spec["components"]["securitySchemes"]

    # All 5 role namespaces present & every 4xx/5xx response uses application/problem+json
    paths = live_spec["paths"]
    for prefix in (
        "/api/v1/members/",
        "/api/v1/providers/",
        "/api/v1/reviewers/",
        "/api/v1/admins/",
        "/api/v1/auditors/",
    ):
        assert any(path.startswith(prefix) for path in paths), f"Missing namespace {prefix}"

    for path, path_item in paths.items():
        if path.startswith("/api/v1/auditors/"):
            assert set(path_item.keys()) == {"get"}, (
                f"Auditor path {path} must be strictly read-only, found {list(path_item.keys())}"
            )
        for method, operation in path_item.items():
            if not isinstance(operation, dict):
                continue
            for status_str, resp_obj in operation.get("responses", {}).items():
                if status_str.startswith(("4", "5")):
                    content = resp_obj.get("content", {})
                    assert PROBLEM_JSON_MEDIA_TYPE in content, (
                        f"{method.upper()} {path} {status_str} missing {PROBLEM_JSON_MEDIA_TYPE}"
                    )
                    assert (
                        content[PROBLEM_JSON_MEDIA_TYPE]["schema"]["$ref"]
                        == "#/components/schemas/ProblemDetails"
                    )

    # Strict schema-level allowlist exclusions prevent accidental PHI regressions
    member_req_props = set(schemas["MemberRequestView"]["properties"].keys())
    member_proc_props = set(schemas["MemberProcedureView"]["properties"].keys())
    assert member_req_props.isdisjoint(
        {
            "clinical_note",
            "decision_summary",
            "assigned_reviewer_id",
            "decided_by_user_id",
        }
    )
    assert member_proc_props.isdisjoint(
        {
            "high_units_flagged",
            "high_units_justification",
            "denial_reason",
            "denial_reason_code",
            "internal_reviewer_notes",
            "decided_by_user_id",
        }
    )

    provider_req_props = set(schemas["ProviderRequestView"]["properties"].keys())
    provider_proc_props = set(schemas["ProviderProcedureView"]["properties"].keys())
    assert provider_req_props.isdisjoint(
        {"decision_summary", "assigned_reviewer_id", "decided_by_user_id"}
    )
    assert provider_proc_props.isdisjoint({"internal_reviewer_notes", "decided_by_user_id"})

    queue_item_props = set(schemas["ReviewerQueueItemView"]["properties"].keys())
    assert queue_item_props.isdisjoint({"clinical_note", "high_units_justification", "member_id"})
