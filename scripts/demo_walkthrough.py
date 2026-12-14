"""End-to-end live walkthrough of the Oxbridge Health Prior Authorization API.

Demonstrates every persona and invariant against a running instance (`http://localhost:8000`):
  1. Health probes (`/health/live`, `/health/ready`)
  2. Local HS256 JWT minting for all 5 personas
  3. Gate 3 full-error aggregation (`422`) & Gate 2 HIPAA anti-enumeration (`403`)
  4. Support Desk zero-PHI diagnostics (`/api/v1/admins/submission-attempts`)
  5. Valid multi-procedure submission (`201`) + race-safe idempotent replay (`Idempotent-Replayed`)
  6. Reviewer COI exclusion (hidden from queue & `403` on direct claim) + non-clinical queue view
  7. Claiming, Admin reviewer workload, Admin COI block (`409`), and Admin reassignment
  8. Atomic mixed approve/deny decision (`partially_approved`) + finality immutability (`409`)
  9. Strict Member vs. Provider vs. Admin vs. Auditor projection comparison & audit trail

Usage:
    uv run python scripts/demo_walkthrough.py [--base-url http://localhost:8000]
"""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import get_settings  # noqa: E402
from app.db.seed import SEED_MEMBER_IDS, SEED_PRACTICE_IDS, SEED_USER_BY_ALIAS  # noqa: E402


def _mint_jwt(*, user_id: uuid.UUID, role: str) -> str:
    """Mint a local HS256 Bearer JWT matching app.config settings."""
    settings = get_settings()
    now_ts = int(datetime.now(UTC).timestamp())
    payload = {
        "sub": str(user_id),
        "role": role,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now_ts,
        "exp": now_ts + settings.jwt_ttl_seconds,
        "jti": str(uuid.uuid4()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def _auth_headers(alias: str, *, correlation_id: str | None = None, **extra: str) -> dict[str, str]:
    spec = SEED_USER_BY_ALIAS[alias]
    token = _mint_jwt(user_id=spec.user_id, role=spec.role)
    headers = {"Authorization": f"Bearer {token}"}
    if correlation_id:
        headers["X-Request-ID"] = correlation_id
    headers.update(extra)
    return headers


def _expect_status(resp: httpx.Response, expected: int, step: str) -> Any:
    if resp.status_code != expected:
        raise RuntimeError(
            f"[{step}] Expected HTTP {expected}, got {resp.status_code}: {resp.text}"
        )
    if resp.status_code == 204:
        return None
    return resp.json()


def _banner(title: str) -> None:
    print(f"\n=== {title} ===")


def run_walkthrough(base_url: str) -> None:
    run_tag = uuid.uuid4().hex[:8]
    alice_member_id = str(SEED_MEMBER_IDS["member-alice"])
    dave_member_id = str(SEED_MEMBER_IDS["member-dave"])
    maine_practice_id = str(SEED_PRACTICE_IDS["practice-maine"])
    hawaii_practice_id = str(SEED_PRACTICE_IDS["practice-hawaii"])
    dr_rivera_id = str(SEED_USER_BY_ALIAS["reviewer-dr-rivera"].user_id)
    dr_chen_id = str(SEED_USER_BY_ALIAS["reviewer-dr-chen"].user_id)

    future_dos = (date.today() + timedelta(days=14)).isoformat()
    past_dos = (date.today() - timedelta(days=2)).isoformat()

    with httpx.Client(base_url=base_url.rstrip("/"), timeout=15.0) as client:
        # 1. Public Health Probes
        _banner("1. Health Probes (/health/live & /health/ready)")
        live = _expect_status(client.get("/health/live"), 200, "health/live")
        ready = _expect_status(client.get("/health/ready"), 200, "health/ready")
        print(f"  /health/live  -> {live}")
        print(f"  /health/ready -> {ready}")

        # 2. Gate 3 Full-Error Aggregation (422 RFC 9457)
        _banner("2. Gate 3 Full-Error Aggregation (422 RFC 9457)")
        bad_corr_id = f"demo-gate3-{run_tag}"
        bad_payload = {
            "practice_id": maine_practice_id,
            "member_id": alice_member_id,
            "diagnosis_code": "NOT-ICD10",
            "planned_date_of_service": past_dos,
            "clinical_note": "Synthetic note that must NEVER leak into submission_attempts.",
            "procedures": [
                {"code_system": "CPT", "procedure_code": "BAD", "units": 45},
            ],
        }
        bad_resp = client.post(
            "/api/v1/providers/requests",
            headers=_auth_headers("provider-maine", correlation_id=bad_corr_id),
            json=bad_payload,
        )
        bad_body = _expect_status(bad_resp, 422, "gate3-422")
        assert bad_resp.headers["content-type"].startswith("application/problem+json")
        assert bad_resp.headers["x-request-id"] == bad_corr_id
        error_codes = [e["code"] for e in bad_body["errors"]]
        for required_code in (
            "DOS_IN_PAST",
            "INVALID_DIAGNOSIS_CODE",
            "INVALID_PROCEDURE_CODE",
            "UNITS_EXCEED_THRESHOLD",
        ):
            assert required_code in error_codes, f"Missing {required_code} in {error_codes}"
        print(f"  422 returned ALL {len(error_codes)} aggregated errors: {error_codes}")

        # 3. Gate 2 HIPAA Anti-Enumeration (403)
        _banner("3. Gate 2 HIPAA Anti-Enumeration (403 Unlinked Patient)")
        gate2_corr_id = f"demo-gate2-{run_tag}"
        gate2_resp = client.post(
            "/api/v1/providers/requests",
            headers=_auth_headers("provider-hawaii", correlation_id=gate2_corr_id),
            json={
                "practice_id": hawaii_practice_id,
                "member_id": alice_member_id,
                "diagnosis_code": "M17.11",
                "planned_date_of_service": future_dos,
                "procedures": [{"code_system": "CPT", "procedure_code": "27447", "units": 1}],
            },
        )
        gate2_body = _expect_status(gate2_resp, 403, "gate2-403")
        assert gate2_body["correlation_id"] == gate2_corr_id
        print(f"  403 blocked unlinked patient before coverage read: {gate2_body['detail']}")

        # 4. Support Desk Diagnostics Lookup (Zero-PHI)
        _banner("4. Ops Admin Support Diagnostics (GET /api/v1/admins/submission-attempts)")
        attempts = _expect_status(
            client.get(
                "/api/v1/admins/submission-attempts",
                headers=_auth_headers("ops-admin"),
                params={"correlation_id": bad_corr_id},
            ),
            200,
            "support-lookup",
        )
        assert len(attempts["items"]) == 1
        attempt_row = attempts["items"][0]
        assert attempt_row["outcome"] == "rejected_validation"
        assert "Synthetic note" not in str(attempt_row)
        print(
            f"  Found attempt {attempt_row['id']} outcome={attempt_row['outcome']} "
            f"sanitized_errors={attempt_row['error_summary']}"
        )

        # 5. Valid Multi-Procedure Submission + Idempotent Replay
        _banner("5. Valid Multi-Procedure Submission (201) & Idempotent Replay")
        idem_key = f"demo-idem-{run_tag}"
        valid_payload = {
            "practice_id": maine_practice_id,
            "member_id": alice_member_id,
            "diagnosis_code": "m17.11",
            "planned_date_of_service": future_dos,
            "clinical_note": (
                "Synthetic patient Alice: right knee OA refractory to 12 weeks PT and NSAIDs."
            ),
            "procedures": [
                {"code_system": "CPT", "procedure_code": "27447", "units": 1},
                {
                    "code_system": "HCPCS",
                    "procedure_code": "j1745",
                    "units": 35,
                    "confirm_high_units": True,
                    "high_units_justification": (
                        "Weight-based induction dosing requires 35 billing units."
                    ),
                },
            ],
        }
        create_resp = client.post(
            "/api/v1/providers/requests",
            headers=_auth_headers("provider-maine", **{"Idempotency-Key": idem_key}),
            json=valid_payload,
        )
        created = _expect_status(create_resp, 201, "create-pa")
        request_id = created["id"]
        assert create_resp.headers["location"] == f"/api/v1/providers/requests/{request_id}"
        assert "idempotent-replayed" not in {k.lower() for k in create_resp.headers}
        assert created["diagnosis_code"] == "M17.11"
        assert created["procedures"][1]["high_units_flagged"] is True

        replay_resp = client.post(
            "/api/v1/providers/requests",
            headers=_auth_headers("provider-maine", **{"Idempotency-Key": idem_key}),
            json=valid_payload,
        )
        replayed = _expect_status(replay_resp, 201, "replay-pa")
        assert replayed["id"] == request_id
        assert replay_resp.headers.get("idempotent-replayed") == "true"
        print(
            f"  Created {created['request_number']} ({request_id}); "
            "replayed cleanly with Idempotent-Replayed: true"
        )

        # Also submit a Hawaii request for Dave to showcase webhook outbox + SKIP LOCKED queue claim
        hawaii_resp = client.post(
            "/api/v1/providers/requests",
            headers=_auth_headers("provider-hawaii"),
            json={
                "practice_id": hawaii_practice_id,
                "member_id": dave_member_id,
                "diagnosis_code": "U07.1",
                "planned_date_of_service": future_dos,
                "clinical_note": "Synthetic Hawaii clinic respiratory follow-up.",
                "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 2}],
            },
        )
        dave_req = _expect_status(hawaii_resp, 201, "create-hawaii-pa")
        print(f"  Created Hawaii webhook-enabled request {dave_req['request_number']}")

        # 6. Reviewer COI Exclusion & Non-Clinical Queue
        _banner("6. Reviewer COI Exclusion & Non-Clinical Queue")
        rivera_queue = _expect_status(
            client.get(
                "/api/v1/reviewers/queue",
                headers=_auth_headers("reviewer-dr-rivera"),
                params={"limit": 100},
            ),
            200,
            "rivera-queue",
        )
        rivera_ids = {item["request_id"] for item in rivera_queue["items"]}
        assert request_id not in rivera_ids, "COI physician must NOT see Alice's request in queue!"

        rivera_claim = client.post(
            f"/api/v1/reviewers/requests/{request_id}/claim",
            headers=_auth_headers("reviewer-dr-rivera"),
        )
        _expect_status(rivera_claim, 403, "rivera-coi-claim")
        print(
            "  Dr. Rivera (Alice's treating physician) excluded from queue "
            "& blocked 403 on claim"
        )

        nurse_queue = _expect_status(
            client.get(
                "/api/v1/reviewers/queue",
                headers=_auth_headers("reviewer-nurse"),
                params={"limit": 100},
            ),
            200,
            "nurse-queue",
        )
        alice_queue_item = next(
            (item for item in nurse_queue["items"] if item["request_id"] == request_id),
            None,
        )
        assert alice_queue_item is not None
        assert "clinical_note" not in alice_queue_item
        assert "high_units_justification" not in alice_queue_item
        print(f"  Nurse sees non-clinical queue summary only: {alice_queue_item}")

        claimed = _expect_status(
            client.post(
                f"/api/v1/reviewers/requests/{request_id}/claim",
                headers=_auth_headers("reviewer-nurse"),
            ),
            200,
            "nurse-claim-by-id",
        )
        assert claimed["status"] == "in_review"
        assert claimed["clinical_note"] is not None
        print(f"  Nurse claimed {claimed['request_number']} -> status={claimed['status']}")

        # 7. Ops Admin Workload, COI Block (409), and Reassignment
        _banner("7. Ops Admin Reviewer Workload & COI-Checked Reassignment")
        workload = _expect_status(
            client.get("/api/v1/admins/reviewers/workload", headers=_auth_headers("ops-admin")),
            200,
            "workload",
        )
        print(
            f"  Workload: {len(workload['reviewers'])} active reviewers, "
            f"unassigned_queue_count={workload['unassigned_queue_count']}"
        )

        # Reassignment needs If-Match: the ETag from the admin's last read of the request.
        admin_view = client.get(
            f"/api/v1/admins/requests/{request_id}", headers=_auth_headers("ops-admin")
        )
        _expect_status(admin_view, 200, "admin-read-etag")
        admin_etag_headers = {**_auth_headers("ops-admin"), "If-Match": admin_view.headers["ETag"]}

        coi_reassign = client.post(
            f"/api/v1/admins/requests/{request_id}/reassign",
            headers=admin_etag_headers,
            json={"target_reviewer_id": dr_rivera_id, "reason": "Testing COI block"},
        )
        _expect_status(coi_reassign, 409, "admin-coi-block")
        print("  Admin reassignment to conflicted Dr. Rivera blocked with 409 Conflict")

        reassigned = _expect_status(
            client.post(
                f"/api/v1/admins/requests/{request_id}/reassign",
                headers=admin_etag_headers,
                json={
                    "target_reviewer_id": dr_chen_id,
                    "reason": "Nurse OOO; physician specialist review required.",
                },
            ),
            200,
            "admin-reassign-chen",
        )
        assert reassigned["assigned_reviewer_id"] == dr_chen_id
        print(f"  Admin reassigned {reassigned['request_number']} to Dr. Chen ({dr_chen_id})")

        # 8. Atomic Mixed Decision (Approve 1, Deny 1) + Immutability Check
        _banner("8. Atomic Mixed Decision (partially_approved) & Finality Immutability")
        proc1_id = reassigned["procedures"][0]["id"]
        proc2_id = reassigned["procedures"][1]["id"]
        decision_payload = {
            "decision_summary": "TKA approved; biologic infusion denied pending step therapy.",
            "procedures": [
                {
                    "procedure_id": proc1_id,
                    "decision": "approved",
                    "internal_reviewer_notes": "Meets InterQual surgical criteria.",
                },
                {
                    "procedure_id": proc2_id,
                    "decision": "denied",
                    "denial_reason_code": "STEP_THERAPY_MISSING",
                    "denial_reason": "Required step therapy documentation was not submitted.",
                    "internal_reviewer_notes": "Internal note: no prior DMARD trial documented.",
                },
            ],
        }
        decided = _expect_status(
            client.post(
                f"/api/v1/reviewers/requests/{request_id}/decision",
                headers=_auth_headers("reviewer-dr-chen"),
                json=decision_payload,
            ),
            200,
            "submit-decision",
        )
        assert decided["status"] == "partially_approved"
        assert decided["decided_by_user_id"] == dr_chen_id

        # Second decision attempt must fail 409 (DB + service immutability)
        repeat_decision = client.post(
            f"/api/v1/reviewers/requests/{request_id}/decision",
            headers=_auth_headers("reviewer-dr-chen"),
            json=decision_payload,
        )
        _expect_status(repeat_decision, 409, "immutability-409")
        print(
            f"  Dr. Chen decided {decided['request_number']} -> status={decided['status']}; "
            "repeat decision rejected 409"
        )

        # 9. Strict Persona Projection Comparison + Compliance Audit Trail
        _banner("9. Persona Projection Isolation & Immutable Audit Trail")
        member_view = _expect_status(
            client.get(
                f"/api/v1/members/requests/{request_id}",
                headers=_auth_headers("member-alice"),
            ),
            200,
            "member-view",
        )
        for forbidden_req_key in (
            "clinical_note",
            "decision_summary",
            "assigned_reviewer_id",
            "decided_by_user_id",
        ):
            assert forbidden_req_key not in member_view
        for proc in member_view["procedures"]:
            for forbidden_proc_key in (
                "high_units_flagged",
                "high_units_justification",
                "denial_reason",
                "denial_reason_code",
                "internal_reviewer_notes",
                "decided_by_user_id",
            ):
                assert forbidden_proc_key not in proc
        print(f"  MemberRequestView keys:   {sorted(member_view.keys())}")

        provider_view = _expect_status(
            client.get(
                f"/api/v1/providers/requests/{request_id}",
                headers=_auth_headers("provider-maine"),
            ),
            200,
            "provider-view",
        )
        assert provider_view["clinical_note"] is not None
        assert provider_view["procedures"][1]["denial_reason"] is not None
        for forbidden_prov_key in (
            "decision_summary",
            "assigned_reviewer_id",
            "decided_by_user_id",
        ):
            assert forbidden_prov_key not in provider_view
        for proc in provider_view["procedures"]:
            assert "internal_reviewer_notes" not in proc
            assert "decided_by_user_id" not in proc
        print(f"  ProviderRequestView keys: {sorted(provider_view.keys())}")

        admin_view = _expect_status(
            client.get(
                f"/api/v1/admins/requests/{request_id}",
                headers=_auth_headers("ops-admin"),
            ),
            200,
            "admin-view",
        )
        assert admin_view["decided_by_user_id"] == dr_chen_id
        assert admin_view["procedures"][1]["internal_reviewer_notes"] is not None
        print(f"  AdminRequestView keys:    {sorted(admin_view.keys())}")

        # Auditor read-only compliance seam
        auditor_trail = _expect_status(
            client.get(
                f"/api/v1/auditors/requests/{request_id}/audit-events",
                headers=_auth_headers("auditor-pat"),
            ),
            200,
            "auditor-trail",
        )
        actions = [event["action"] for event in auditor_trail["events"]]
        for expected_action in (
            "request.submitted",
            "authz.denied",
            "request.claimed",
            "request.reassigned",
            "request.decided",
            "request.viewed",
        ):
            assert expected_action in actions, f"Missing {expected_action} in {actions}"

        auditor_write_block = client.post(
            f"/api/v1/admins/requests/{request_id}/reassign",
            headers=_auth_headers("auditor-pat"),
            json={"target_reviewer_id": None, "reason": "Auditors must be strictly read-only"},
        )
        _expect_status(auditor_write_block, 403, "auditor-readonly-403")
        print(f"  Auditor timeline ({len(actions)} immutable events): {actions}")
        print("  Auditor blocked 403 on admin mutation endpoint (strictly read-only).")

    print("\nALL END-TO-END DEMO WALKTHROUGH CHECKS PASSED!")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Oxbridge Prior Auth API demo walkthrough.")
    parser.add_argument(
        "--base-url",
        default="http://localhost:8000",
        help="Running API base URL (default: http://localhost:8000).",
    )
    args = parser.parse_args(argv)
    run_walkthrough(args.base_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
