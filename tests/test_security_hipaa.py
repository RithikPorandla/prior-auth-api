"""RBAC, multi-tenancy, auth integrity & HIPAA zero-PHI security tests (SEC-01 through SEC-05)."""

from __future__ import annotations

import io
import json
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import get_submission_service
from app.api.errors import PROBLEM_JSON_MEDIA_TYPE
from app.db.seed import SEED_MEMBER_IDS, SEED_USER_IDS

SENTINEL_CLINICAL_NOTE = "SENTINEL_PHI_CLINICAL_NOTE_XYZ"
SENTINEL_HIGH_UNITS = "SENTINEL_PHI_HIGH_UNITS_XYZ"
SENTINEL_PATIENT_NAME = "SENTINEL_PATIENT_NAME"
SENTINEL_DENIAL_REASON = "SENTINEL_DENIAL_REASON_XYZ"
SENTINEL_DENIAL_CODE = "SENTINEL_DENIAL_CODE_XYZ"
SENTINEL_INTERNAL_NOTE = "SENTINEL_INTERNAL_NOTE_XYZ"
SENTINEL_DECISION_SUMMARY = "SENTINEL_DECISION_SUMMARY_XYZ"


def _future_dos(days_ahead: int = 12) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days_ahead)).isoformat()


def _collect_all_keys(obj: Any) -> set[str]:
    """Recursively collect every JSON object key across nested dicts/lists."""
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_collect_all_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_collect_all_keys(item))
    return keys


def _create_decided_request_with_sentinels(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> str:
    """Submit, claim, and partially approve a request populated with every PHI sentinel."""
    sub_resp = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-alice"]),
            "diagnosis_code": "M54.5",
            "planned_date_of_service": _future_dos(12),
            "clinical_note": SENTINEL_CLINICAL_NOTE,
            "procedures": [
                {"code_system": "CPT", "procedure_code": "27447", "units": 1},
                {
                    "code_system": "HCPCS",
                    "procedure_code": "J1745",
                    "units": 35,
                    "confirm_high_units": True,
                    "high_units_justification": SENTINEL_HIGH_UNITS,
                },
            ],
        },
        headers=auth_headers("provider-maine"),
    )
    assert sub_resp.status_code == 201, sub_resp.text
    created = sub_resp.json()
    req_id: str = created["id"]
    proc1_id = created["procedures"][0]["id"]
    proc2_id = created["procedures"][1]["id"]

    assert (
        client.post(
            f"/api/v1/reviewers/requests/{req_id}/claim",
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 200
    )

    dec_resp = client.post(
        f"/api/v1/reviewers/requests/{req_id}/decision",
        json={
            "decision_summary": SENTINEL_DECISION_SUMMARY,
            "procedures": [
                {
                    "procedure_id": proc1_id,
                    "decision": "approved",
                    "internal_reviewer_notes": SENTINEL_INTERNAL_NOTE,
                },
                {
                    "procedure_id": proc2_id,
                    "decision": "denied",
                    "denial_reason_code": SENTINEL_DENIAL_CODE,
                    "denial_reason": SENTINEL_DENIAL_REASON,
                    "internal_reviewer_notes": SENTINEL_INTERNAL_NOTE,
                },
            ],
        },
        headers=auth_headers("reviewer-nurse"),
    )
    assert dec_resp.status_code == 200, dec_resp.text
    return req_id


# ---------------------------------------------------------------------------
# SEC-01: Member PHI & Reasoning Isolation
# ---------------------------------------------------------------------------


def test_sec01_member_view_excludes_clinical_notes_denial_reasoning_and_reviewer_ids(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    req_id = _create_decided_request_with_sentinels(client, auth_headers)
    reviewer_uuid_str = str(SEED_USER_IDS["reviewer-nurse"])

    forbidden_keys = {
        "clinical_note",
        "high_units_justification",
        "high_units_flagged",
        "denial_reason",
        "denial_reason_code",
        "internal_reviewer_notes",
        "decision_summary",
        "assigned_reviewer_id",
        "decided_by_user_id",
    }
    forbidden_substrings = (
        SENTINEL_CLINICAL_NOTE,
        SENTINEL_HIGH_UNITS,
        SENTINEL_DENIAL_REASON,
        SENTINEL_DENIAL_CODE,
        SENTINEL_INTERNAL_NOTE,
        SENTINEL_DECISION_SUMMARY,
        reviewer_uuid_str,
    )

    for url in ("/api/v1/members/requests", f"/api/v1/members/requests/{req_id}"):
        resp = client.get(url, headers=auth_headers("member-alice"))
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "no-store"
        assert resp.headers.get("Pragma") == "no-cache"
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"

        found_keys = _collect_all_keys(resp.json())
        assert found_keys.isdisjoint(forbidden_keys), (
            f"Forbidden keys leaked in {url}: {found_keys & forbidden_keys}"
        )
        for sentinel in forbidden_substrings:
            assert sentinel not in resp.text, f"Forbidden value {sentinel!r} leaked in {url}"


# ---------------------------------------------------------------------------
# SEC-02: Provider Office Internal-Note & Reviewer Identity Isolation
# ---------------------------------------------------------------------------


def test_sec02_provider_view_includes_official_denials_but_excludes_internal_notes_and_reviewer_ids(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    req_id = _create_decided_request_with_sentinels(client, auth_headers)
    reviewer_uuid_str = str(SEED_USER_IDS["reviewer-nurse"])

    forbidden_keys = {
        "internal_reviewer_notes",
        "decision_summary",
        "assigned_reviewer_id",
        "decided_by_user_id",
    }
    forbidden_substrings = (
        SENTINEL_INTERNAL_NOTE,
        SENTINEL_DECISION_SUMMARY,
        reviewer_uuid_str,
    )

    for url in ("/api/v1/providers/requests", f"/api/v1/providers/requests/{req_id}"):
        resp = client.get(url, headers=auth_headers("provider-maine"))
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "no-store"

        # Allowed provider fields are present
        assert SENTINEL_CLINICAL_NOTE in resp.text
        assert SENTINEL_HIGH_UNITS in resp.text
        assert SENTINEL_DENIAL_REASON in resp.text
        assert SENTINEL_DENIAL_CODE in resp.text

        # Internal notes & reviewer identities are strictly excluded
        found_keys = _collect_all_keys(resp.json())
        assert found_keys.isdisjoint(forbidden_keys)
        for sentinel in forbidden_substrings:
            assert sentinel not in resp.text


# ---------------------------------------------------------------------------
# SEC-03: Cross-Tenant BOLA, Minimum Necessary Queue, Unowned Read & Auditors
# ---------------------------------------------------------------------------


def test_sec03_cross_tenant_bola_minimum_necessary_queue_and_readonly_auditors(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    # Provider Maine submits for member-alice (note: Alice is linked to BOTH Maine & Texas!)
    sub_resp = client.post(
        "/api/v1/providers/requests",
        json={
            "member_id": str(SEED_MEMBER_IDS["member-alice"]),
            "diagnosis_code": "M54.5",
            "planned_date_of_service": _future_dos(15),
            "clinical_note": SENTINEL_CLINICAL_NOTE,
            "procedures": [
                {
                    "code_system": "HCPCS",
                    "procedure_code": "J1745",
                    "units": 40,
                    "confirm_high_units": True,
                    "high_units_justification": SENTINEL_HIGH_UNITS,
                }
            ],
        },
        headers=auth_headers("provider-maine"),
    )
    assert sub_resp.status_code == 201
    req_id = sub_resp.json()["id"]

    # (a) Member BOLA: member-bob gets 404 for member-alice's request & sees 0 in list
    assert (
        client.get(
            f"/api/v1/members/requests/{req_id}",
            headers=auth_headers("member-bob"),
        ).status_code
        == 404
    )
    assert (
        client.get("/api/v1/members/requests", headers=auth_headers("member-bob")).json()["items"]
        == []
    )

    # (b) Practice BOLA: provider-texas gets 404 for Maine's request (even though Alice is in Texas)
    assert (
        client.get(
            f"/api/v1/providers/requests/{req_id}",
            headers=auth_headers("provider-texas"),
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/api/v1/providers/requests",
            headers=auth_headers("provider-texas"),
        ).json()["items"]
        == []
    )

    # (c) Pre-claim queue omits clinical_note and high_units_justification (HIPAA minimum necessary)
    queue_resp = client.get("/api/v1/reviewers/queue", headers=auth_headers("reviewer-nurse"))
    assert queue_resp.status_code == 200
    assert SENTINEL_CLINICAL_NOTE not in queue_resp.text
    assert SENTINEL_HIGH_UNITS not in queue_resp.text
    assert _collect_all_keys(queue_resp.json()).isdisjoint(
        {"clinical_note", "high_units_justification"}
    )

    # (d) Reviewer detail read on unclaimed request -> 403
    assert (
        client.get(
            f"/api/v1/reviewers/requests/{req_id}",
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 403
    )

    # Once claimed by reviewer-nurse, another reviewer (reviewer-dr-chen) gets 403 on detail read
    assert (
        client.post(
            f"/api/v1/reviewers/requests/{req_id}/claim",
            headers=auth_headers("reviewer-nurse"),
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/api/v1/reviewers/requests/{req_id}",
            headers=auth_headers("reviewer-dr-chen"),
        ).status_code
        == 403
    )

    # (e) Auditors are strictly read-only across /api/v1/auditors/* and blocked from mutations
    assert (
        client.get("/api/v1/auditors/requests", headers=auth_headers("auditor-pat")).status_code
        == 200
    )
    assert (
        client.get(
            f"/api/v1/auditors/requests/{req_id}",
            headers=auth_headers("auditor-pat"),
        ).status_code
        == 200
    )
    assert (
        client.get("/api/v1/auditors/audit-events", headers=auth_headers("auditor-pat")).status_code
        == 200
    )
    assert (
        client.get(
            f"/api/v1/auditors/requests/{req_id}/audit-events",
            headers=auth_headers("auditor-pat"),
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/auditors/requests",
            json={},
            headers=auth_headers("auditor-pat"),
        ).status_code
        == 405
    )
    assert (
        client.post(
            f"/api/v1/admins/requests/{req_id}/reassign",
            json={
                "target_reviewer_id": str(SEED_USER_IDS["reviewer-dr-chen"]),
                "reason": "Auditor mutation attempt",
            },
            headers=auth_headers("auditor-pat"),
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/admins/submission-attempts",
            headers=auth_headers("auditor-pat"),
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/v1/admins/reviewers/workload",
            headers=auth_headers("auditor-pat"),
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# SEC-04: Auth & Token Integrity (401 vs 403)
# ---------------------------------------------------------------------------


def test_sec04_auth_token_integrity_and_role_enforcement(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    # Missing token -> 401
    r_missing = client.get("/api/v1/members/requests")
    assert r_missing.status_code == 401
    assert r_missing.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
    assert r_missing.headers.get("Cache-Control") == "no-store"

    # Expired token -> 401
    r_expired = client.get(
        "/api/v1/members/requests",
        headers=auth_headers("member-alice", ttl_seconds=-120),
    )
    assert r_expired.status_code == 401

    # Tampered signature -> 401
    r_tampered = client.get(
        "/api/v1/members/requests",
        headers=auth_headers("member-alice", secret="wrong-adversarial-signing-secret-key!"),
    )
    assert r_tampered.status_code == 401

    # Deactivated user (is_active=FALSE in DB) -> 401
    r_inactive = client.get(
        "/api/v1/providers/requests",
        headers=auth_headers("inactive-user"),
    )
    assert r_inactive.status_code == 401

    # Stale/escalated JWT role claim (member-alice claiming ops_admin) -> 401 TOKEN_ROLE_MISMATCH
    r_role_mismatch = client.get(
        "/api/v1/admins/requests",
        headers=auth_headers("member-alice", role="ops_admin"),
    )
    assert r_role_mismatch.status_code == 401

    # Wrong-role access with valid token -> 403 Forbidden across all foreign namespaces
    for url in (
        "/api/v1/providers/requests",
        "/api/v1/reviewers/queue",
        "/api/v1/admins/requests",
        "/api/v1/auditors/requests",
    ):
        resp = client.get(url, headers=auth_headers("member-alice"))
        assert resp.status_code == 403, f"Expected 403 for member on {url}, got {resp.status_code}"


# ---------------------------------------------------------------------------
# SEC-05: Zero-PHI Canary Proof Across Logs, Telemetry, Audits, Views & 500s
# ---------------------------------------------------------------------------


def test_sec05_zero_phi_canary_across_all_channels_and_hipaa_headers(
    app_factory: Callable[..., FastAPI],
    db_session: Session,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    # Inject a distinct sentinel patient name directly on member-alice in the test DB
    db_session.execute(
        text("UPDATE members SET full_name = :name WHERE id = :member_id"),
        {"name": SENTINEL_PATIENT_NAME, "member_id": SEED_MEMBER_IDS["member-alice"]},
    )
    db_session.commit()

    app = app_factory()

    # Tap into the exact structlog/stdlib JSON formatter installed by create_app()
    log_stream = io.StringIO()
    root_logger = logging.getLogger()
    assert root_logger.handlers, "Expected configured zero-PHI structlog handler"
    tap_handler = logging.StreamHandler(log_stream)
    tap_handler.setFormatter(root_logger.handlers[0].formatter)
    root_logger.addHandler(tap_handler)

    try:
        with TestClient(app) as tc:
            # 1) 201 Created + Claim + Decision + Pre-claim Queue + Member Read
            sub_resp = tc.post(
                "/api/v1/providers/requests",
                json={
                    "member_id": str(SEED_MEMBER_IDS["member-alice"]),
                    "diagnosis_code": "M54.5",
                    "planned_date_of_service": _future_dos(15),
                    "clinical_note": SENTINEL_CLINICAL_NOTE,
                    "procedures": [
                        {
                            "code_system": "HCPCS",
                            "procedure_code": "J1745",
                            "units": 40,
                            "confirm_high_units": True,
                            "high_units_justification": SENTINEL_HIGH_UNITS,
                        }
                    ],
                },
                headers=auth_headers("provider-maine", request_id="sec05-201"),
            )
            assert sub_resp.status_code == 201
            assert sub_resp.headers.get("Cache-Control") == "no-store"
            req_id = sub_resp.json()["id"]
            proc_id = sub_resp.json()["procedures"][0]["id"]

            # Pre-claim queue read
            queue_resp = tc.get("/api/v1/reviewers/queue", headers=auth_headers("reviewer-nurse"))
            assert queue_resp.status_code == 200
            assert queue_resp.headers.get("Cache-Control") == "no-store"

            # Claim + Deny with sentinel reasoning
            assert (
                tc.post(
                    f"/api/v1/reviewers/requests/{req_id}/claim",
                    headers=auth_headers("reviewer-nurse"),
                ).status_code
                == 200
            )
            assert (
                tc.post(
                    f"/api/v1/reviewers/requests/{req_id}/decision",
                    json={
                        "decision_summary": SENTINEL_DECISION_SUMMARY,
                        "procedures": [
                            {
                                "procedure_id": proc_id,
                                "decision": "denied",
                                "denial_reason_code": SENTINEL_DENIAL_CODE,
                                "denial_reason": SENTINEL_DENIAL_REASON,
                                "internal_reviewer_notes": SENTINEL_INTERNAL_NOTE,
                            }
                        ],
                    },
                    headers=auth_headers("reviewer-nurse"),
                ).status_code
                == 200
            )

            member_resp = tc.get(
                f"/api/v1/members/requests/{req_id}",
                headers=auth_headers("member-alice"),
            )
            assert member_resp.status_code == 200

            # 2) Malformed JSON 400 containing sentinel PHI
            r400 = tc.post(
                "/api/v1/providers/requests",
                content=(
                    f'{{"clinical_note": "{SENTINEL_CLINICAL_NOTE}", '
                    f'"patient": "{SENTINEL_PATIENT_NAME}"'
                ).encode(),
                headers={
                    **auth_headers("provider-maine", request_id="sec05-400"),
                    "Content-Type": "application/json",
                },
            )
            assert r400.status_code == 400
            assert r400.headers.get("Cache-Control") == "no-store"

            # 3) Gate 2 403 containing sentinel PHI
            r403 = tc.post(
                "/api/v1/providers/requests",
                json={
                    "member_id": str(uuid.uuid4()),
                    "diagnosis_code": "M54.5",
                    "planned_date_of_service": _future_dos(15),
                    "clinical_note": SENTINEL_CLINICAL_NOTE,
                    "procedures": [
                        {
                            "code_system": "HCPCS",
                            "procedure_code": "J1745",
                            "units": 40,
                            "confirm_high_units": True,
                            "high_units_justification": SENTINEL_HIGH_UNITS,
                        }
                    ],
                },
                headers=auth_headers("provider-maine", request_id="sec05-403"),
            )
            assert r403.status_code == 403
            assert r403.headers.get("Cache-Control") == "no-store"

            # 4) Gate 3 422 (and Gate 1 schema 422) containing sentinel PHI
            r422 = tc.post(
                "/api/v1/providers/requests",
                json={
                    "member_id": str(SEED_MEMBER_IDS["member-alice"]),
                    "diagnosis_code": "BAD_CODE",
                    "planned_date_of_service": "2020-01-01",
                    "clinical_note": SENTINEL_CLINICAL_NOTE,
                    "procedures": [
                        {
                            "code_system": "HCPCS",
                            "procedure_code": "J1745",
                            "units": 50,
                            "confirm_high_units": False,
                            "high_units_justification": SENTINEL_HIGH_UNITS,
                        }
                    ],
                },
                headers=auth_headers("provider-maine", request_id="sec05-422"),
            )
            assert r422.status_code == 422
            assert r422.headers.get("Cache-Control") == "no-store"

        # 5) Forced unhandled 500 whose Python exception message contains sentinel PHI!
        crash_app = app_factory()

        class _ExplodingSubmissionService:
            def submit_request(self, *_args: Any, **_kwargs: Any) -> Any:
                raise RuntimeError(
                    f"Simulated DB crash with {SENTINEL_CLINICAL_NOTE} and "
                    f"{SENTINEL_HIGH_UNITS} for {SENTINEL_PATIENT_NAME}"
                )

        crash_app.dependency_overrides[get_submission_service] = _ExplodingSubmissionService
        with TestClient(crash_app, raise_server_exceptions=False) as crash_client:
            r500 = crash_client.post(
                "/api/v1/providers/requests",
                json={
                    "member_id": str(SEED_MEMBER_IDS["member-alice"]),
                    "diagnosis_code": "M54.5",
                    "planned_date_of_service": _future_dos(15),
                    "clinical_note": SENTINEL_CLINICAL_NOTE,
                    "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
                },
                headers=auth_headers("provider-maine", request_id="sec05-500"),
            )
            assert r500.status_code == 500
            assert r500.headers["content-type"].startswith(PROBLEM_JSON_MEDIA_TYPE)
            assert r500.headers["X-Request-ID"] == "sec05-500"
            assert r500.headers.get("Cache-Control") == "no-store"
    finally:
        root_logger.removeHandler(tap_handler)

    # Assert ZERO PHI sentinel strings across EVERY telemetry & restricted channel
    sentinels = (
        SENTINEL_CLINICAL_NOTE,
        SENTINEL_HIGH_UNITS,
        SENTINEL_PATIENT_NAME,
        SENTINEL_DENIAL_REASON,
        SENTINEL_INTERNAL_NOTE,
        SENTINEL_DECISION_SUMMARY,
    )

    # Channel 1: Captured structlog JSON logs (confirm real logs were emitted, zero PHI)
    raw_logs = log_stream.getvalue()
    log_lines = [line for line in raw_logs.splitlines() if line.strip()]
    assert len(log_lines) >= 5, f"Expected structured JSON logs, got {len(log_lines)}"
    for line in log_lines:
        parsed = json.loads(line)
        assert "event" in parsed
    for sentinel in sentinels:
        assert sentinel not in raw_logs, f"PHI sentinel {sentinel!r} leaked to stdout logs!"
    assert "M54.5" not in raw_logs, "Diagnosis code M54.5 leaked to stdout logs!"

    # Channel 2: submission_attempts table (error_summary + all fields)
    attempts_rows: list[str] = list(
        db_session.execute(text("SELECT error_summary::text FROM submission_attempts"))
        .scalars()
        .all()
    )
    assert len(attempts_rows) >= 4
    attempts_blob = "\n".join(str(r) for r in attempts_rows)
    for sentinel in sentinels:
        assert sentinel not in attempts_blob, (
            f"PHI sentinel {sentinel!r} leaked into submission_attempts!"
        )

    # Channel 3: audit_events table (previous_state, new_state, metadata)
    audit_rows: list[str] = list(
        db_session.execute(
            text(
                "SELECT COALESCE(previous_state::text, '') || "
                "COALESCE(new_state::text, '') || metadata::text "
                "FROM audit_events"
            )
        )
        .scalars()
        .all()
    )
    assert len(audit_rows) >= 4
    audit_blob = "\n".join(str(r) for r in audit_rows)
    for sentinel in sentinels:
        assert sentinel not in audit_blob, f"PHI sentinel {sentinel!r} leaked into audit_events!"

    # Channel 4, 5, 6: Member view, pre-claim queue, and 400/403/422/500 error bodies
    for label, body in (
        ("member_response", member_resp.text),
        ("preclaim_queue", queue_resp.text),
        ("error_400", r400.text),
        ("error_403", r403.text),
        ("error_422", r422.text),
        ("error_500", r500.text),
    ):
        for sentinel in sentinels:
            assert sentinel not in body, f"PHI sentinel {sentinel!r} leaked in {label}!"
