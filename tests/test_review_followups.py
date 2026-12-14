"""Regression tests for the five findings from the external code review (F1-F5).

F1  Duplicate requests are rejected by default, even without an Idempotency-Key.
F2  service_timezone is limited to zones the practice serves; approvals re-check coverage and
    the date of service at decision time.
F3  Each handler owns one transaction; the response is built before COMMIT.
F4  Unstorable text is a 422 (not a 500), and PHI never reaches server logs.
F5  Reassignment requires If-Match, so a concurrent claim/reassign is not silently overwritten.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.api.errors import ConflictError
from app.api.transaction import transaction
from app.db.seed import SEED_MEMBER_IDS, SEED_POLICY_IDS, SEED_PRACTICE_IDS, SEED_USER_IDS
from app.db.session import create_db_engine
from app.domain.clock import FixedClock
from app.logging import configure_logging
from tests.conftest import admin_etag_headers

SUBMIT_PATH = "/api/v1/providers/requests"


def _future_dos(days: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days)).isoformat()


def _dave_payload(**overrides: Any) -> dict[str, Any]:
    """member-dave @ practice-hawaii: actively linked, covered, no reviewer COI."""
    payload: dict[str, Any] = {
        "member_id": str(SEED_MEMBER_IDS["member-dave"]),
        "diagnosis_code": "M54.5",
        "planned_date_of_service": _future_dos(10),
        "clinical_note": "Synthetic note.",
        "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
    }
    payload.update(overrides)
    return payload


def _submit(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    payload: dict[str, Any],
    *,
    provider: str = "provider-hawaii",
    idempotency_key: str | None = None,
) -> Any:
    return client.post(
        SUBMIT_PATH,
        json=payload,
        headers=auth_headers(provider, idempotency_key=idempotency_key),
    )


def _claim_and_decide(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    request_id: str,
    decision: str,
) -> Any:
    claim = client.post(
        f"/api/v1/reviewers/requests/{request_id}/claim",
        headers=auth_headers("reviewer-nurse"),
    )
    assert claim.status_code == 200, claim.text
    proc_id = claim.json()["procedures"][0]["id"]
    item: dict[str, Any] = {"procedure_id": proc_id, "decision": decision}
    if decision == "denied":
        item["denial_reason"] = "Not medically necessary per synthetic criteria."
    return client.post(
        f"/api/v1/reviewers/requests/{request_id}/decision",
        json={"procedures": [item]},
        headers=auth_headers("reviewer-nurse"),
    )


def _count(session_factory: sessionmaker[Session], sql: str, **params: Any) -> int:
    with session_factory() as s:
        return int(s.execute(text(sql), params).scalar_one())


# ---------------------------------------------------------------------------
# F1: duplicate requests without a retry key
# ---------------------------------------------------------------------------


def test_f1_resubmission_without_key_is_rejected_as_duplicate(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    session_factory: sessionmaker[Session],
) -> None:
    first = _submit(client, auth_headers, _dave_payload())
    assert first.status_code == 201

    # A client retry after a timeout, or a double click, with no Idempotency-Key.
    retry = _submit(client, auth_headers, _dave_payload())
    assert retry.status_code == 409
    body = retry.json()
    assert [e["code"] for e in body["errors"]] == ["DUPLICATE_REQUEST"]
    assert body["errors"][0]["pointer"] == "/procedures/0"
    assert first.json()["request_number"] in body["errors"][0]["detail"]
    assert first.json()["id"] in body["errors"][0]["detail"]

    assert _count(session_factory, "SELECT count(*) FROM prior_auth_requests") == 1
    assert (
        _count(
            session_factory,
            "SELECT count(*) FROM submission_attempts "
            "WHERE outcome = 'rejected_conflict' AND http_status = 409",
        )
        == 1
    )


def test_f1_already_denied_procedure_cannot_be_requested_again_by_default(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    created = _submit(client, auth_headers, _dave_payload())
    assert created.status_code == 201
    assert (
        _claim_and_decide(client, auth_headers, created.json()["id"], "denied").status_code == 200
    )

    again = _submit(client, auth_headers, _dave_payload())
    assert again.status_code == 409
    assert "status denied" in again.json()["errors"][0]["detail"]

    # One duplicated line among several still flags only that line.
    mixed = _submit(
        client,
        auth_headers,
        _dave_payload(
            procedures=[
                {"code_system": "CPT", "procedure_code": "99214", "units": 1},
                {"code_system": "CPT", "procedure_code": "99213", "units": 1},
            ]
        ),
    )
    assert mixed.status_code == 409
    assert [e["pointer"] for e in mixed.json()["errors"]] == ["/procedures/1"]


def test_f1_explicit_separate_order_is_accepted_stored_immutable_and_audited(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    session_factory: sessionmaker[Session],
) -> None:
    first = _submit(client, auth_headers, _dave_payload())
    assert first.status_code == 201

    reason = "Second, separately ordered injection on the contralateral side."
    second = _submit(client, auth_headers, _dave_payload(distinct_order_reason=reason))
    assert second.status_code == 201, second.text
    assert second.json()["distinct_order_reason"] == reason

    # The reviewer sees why it is not a duplicate.
    claim = client.post(
        f"/api/v1/reviewers/requests/{second.json()['id']}/claim",
        headers=auth_headers("reviewer-nurse"),
    )
    assert claim.json()["distinct_order_reason"] == reason

    with session_factory() as s:
        meta = s.execute(
            text(
                "SELECT metadata FROM audit_events "
                "WHERE action = 'request.submitted' AND request_id = :id"
            ),
            {"id": uuid.UUID(second.json()["id"])},
        ).scalar_one()
        assert meta["distinct_order_override"] is True
        assert meta["duplicate_of_request_ids"] == [first.json()["id"]]
        # The free-text reason itself is not copied into the audit metadata.
        assert reason not in json.dumps(meta)

        # Immutable after submission, like the other clinical inputs.
        with pytest.raises(DBAPIError, match="immutable"):
            s.execute(
                text("UPDATE prior_auth_requests SET distinct_order_reason = 'x' WHERE id = :id"),
                {"id": uuid.UUID(second.json()["id"])},
            )
        s.rollback()


def test_f1_other_practice_request_is_not_reported_as_duplicate(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    """Alice is linked to Maine and Texas. Texas must not learn about Maine's request."""
    payload = {
        "member_id": str(SEED_MEMBER_IDS["member-alice"]),
        "diagnosis_code": "M54.5",
        "planned_date_of_service": _future_dos(20),
        "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
    }
    assert _submit(client, auth_headers, payload, provider="provider-maine").status_code == 201
    assert _submit(client, auth_headers, payload, provider="provider-texas").status_code == 201


def test_f1_concurrent_double_submit_without_key_creates_exactly_one_request(
    app_factory: Callable[..., FastAPI],
    auth_headers: Callable[..., dict[str, str]],
    session_factory: sessionmaker[Session],
) -> None:
    app = app_factory()
    payload = _dave_payload()
    barrier = Barrier(3)

    def _post(_: int) -> int:
        with TestClient(app) as thread_client:
            headers = auth_headers("provider-hawaii")
            barrier.wait(timeout=10.0)
            return thread_client.post(SUBMIT_PATH, json=payload, headers=headers).status_code

    with ThreadPoolExecutor(max_workers=3) as pool:
        statuses = sorted(pool.map(_post, range(3)))

    assert statuses == [201, 409, 409]
    assert _count(session_factory, "SELECT count(*) FROM prior_auth_requests") == 1


def test_f1_same_key_retry_still_replays_instead_of_reporting_duplicate(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    first = _submit(client, auth_headers, _dave_payload(), idempotency_key="dup-key-1")
    replay = _submit(client, auth_headers, _dave_payload(), idempotency_key="dup-key-1")
    assert first.status_code == replay.status_code == 201
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json()["id"] == first.json()["id"]


# ---------------------------------------------------------------------------
# F2: date of service and coverage
# ---------------------------------------------------------------------------


def test_f2_override_to_a_registered_service_zone_is_accepted(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    """Texas practice registered its El Paso site (America/Denver) in the seed."""
    payload = {
        "member_id": str(SEED_MEMBER_IDS["member-alice"]),
        "diagnosis_code": "M54.5",
        "planned_date_of_service": _future_dos(7),
        "service_timezone": "America/Denver",
        "procedures": [{"code_system": "CPT", "procedure_code": "99213", "units": 1}],
    }
    ok = _submit(client, auth_headers, payload, provider="provider-texas")
    assert ok.status_code == 201, ok.text
    assert ok.json()["submission_timezone"] == "America/Denver"

    unserved = _submit(
        client,
        auth_headers,
        {
            **payload,
            "service_timezone": "Pacific/Kiritimati",
            "planned_date_of_service": _future_dos(8),
        },
        provider="provider-texas",
    )
    assert unserved.status_code == 422
    assert [e["code"] for e in unserved.json()["errors"]] == ["SERVICE_TIMEZONE_NOT_SERVED"]


def test_f2_approval_blocked_when_coverage_ended_while_waiting_but_denial_allowed(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    session_factory: sessionmaker[Session],
) -> None:
    created = _submit(client, auth_headers, _dave_payload())
    assert created.status_code == 201
    request_id = created.json()["id"]

    with session_factory() as s:
        s.execute(
            text("UPDATE coverage_policies SET status = 'terminated' WHERE id = :id"),
            {"id": SEED_POLICY_IDS["policy-dave-active"]},
        )
        s.commit()

    approve = _claim_and_decide(client, auth_headers, request_id, "approved")
    assert approve.status_code == 409
    assert approve.json()["errors"][0]["code"] == "COVERAGE_INACTIVE_AT_DECISION"

    # Nothing was changed by the refused approval; the reviewer can still deny.
    proc_id = created.json()["procedures"][0]["id"]
    deny = client.post(
        f"/api/v1/reviewers/requests/{request_id}/decision",
        json={
            "procedures": [
                {
                    "procedure_id": proc_id,
                    "decision": "denied",
                    "denial_reason": "Coverage terminated before the date of service.",
                }
            ]
        },
        headers=auth_headers("reviewer-nurse"),
    )
    assert deny.status_code == 200, deny.text
    assert deny.json()["status"] == "denied"


def test_f2_approval_blocked_when_date_of_service_passed_while_waiting(
    app_factory: Callable[..., FastAPI],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    with TestClient(app_factory()) as submit_client:
        created = _submit(
            submit_client, auth_headers, _dave_payload(planned_date_of_service=_future_dos(2))
        )
        assert created.status_code == 201

    later = FixedClock(datetime.now(UTC) + timedelta(days=5))
    with TestClient(app_factory(clock=later)) as review_client:
        approve = _claim_and_decide(review_client, auth_headers, created.json()["id"], "approved")
    assert approve.status_code == 409
    assert [e["code"] for e in approve.json()["errors"]] == ["DOS_PASSED_BEFORE_DECISION"]


# ---------------------------------------------------------------------------
# F3: the handler owns the transaction
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def commit(self) -> None:
        self.calls.append("commit")

    def rollback(self) -> None:
        self.calls.append("rollback")


def test_f3_transaction_commits_on_success_and_on_expected_rejection_only() -> None:
    ok = _FakeSession()
    with transaction(ok):  # type: ignore[arg-type]
        pass
    assert ok.calls == ["commit"]

    rejected = _FakeSession()
    with pytest.raises(ConflictError), transaction(rejected):  # type: ignore[arg-type]
        raise ConflictError("expected rejection", code="X")
    assert rejected.calls == ["commit"]  # keeps the rejection's audit/attempt rows

    crashed = _FakeSession()
    with pytest.raises(RuntimeError), transaction(crashed):  # type: ignore[arg-type]
        raise RuntimeError("bug")
    assert crashed.calls == ["rollback"]


def test_f3_failure_building_the_response_saves_nothing(
    app_factory: Callable[..., FastAPI],
    auth_headers: Callable[..., dict[str, str]],
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before: the request was committed, then a separate read failed -> 500 for a saved
    request, and a keyless client retry created a duplicate. Now the response is built inside
    the transaction, so a 500 means nothing was saved and the retry is safe."""
    import importlib

    provider_router = importlib.import_module("app.api.v1.providers.router")

    def _boom(_: Any) -> Any:
        raise RuntimeError("simulated failure while building the response")

    monkeypatch.setattr(provider_router, "to_provider_request_view", _boom)
    with TestClient(app_factory(), raise_server_exceptions=False) as broken_client:
        resp = _submit(broken_client, auth_headers, _dave_payload())
    assert resp.status_code == 500
    assert _count(session_factory, "SELECT count(*) FROM prior_auth_requests") == 0
    assert (
        _count(
            session_factory, "SELECT count(*) FROM audit_events WHERE action = 'request.submitted'"
        )
        == 0
    )

    monkeypatch.undo()
    with TestClient(app_factory()) as fixed_client:
        assert _submit(fixed_client, auth_headers, _dave_payload()).status_code == 201
    assert _count(session_factory, "SELECT count(*) FROM prior_auth_requests") == 1


def test_f3_rejection_telemetry_is_still_committed(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    session_factory: sessionmaker[Session],
) -> None:
    # Dave is not linked to the Maine practice -> 403 with an authz.denied audit + attempt row.
    resp = _submit(client, auth_headers, _dave_payload(), provider="provider-maine")
    assert resp.status_code == 403
    assert (
        _count(session_factory, "SELECT count(*) FROM audit_events WHERE action = 'authz.denied'")
        == 1
    )
    assert (
        _count(
            session_factory,
            "SELECT count(*) FROM submission_attempts WHERE outcome = 'rejected_authz'",
        )
        == 1
    )


# ---------------------------------------------------------------------------
# F4: bad input is a 422, and PHI never reaches logs
# ---------------------------------------------------------------------------

PHI_SENTINEL = "PHI-SENTINEL-clinical-narrative"


@pytest.mark.parametrize(
    ("field_path", "bad_value"),
    [
        (("clinical_note",), f"{PHI_SENTINEL}\u0000tail"),
        (("procedures", 0, "high_units_justification"), "dose\u0000"),
        (("diagnosis_code",), "M54\u0000.5"),
        (("clinical_note",), "bell\u0007char"),
    ],
)
def test_f4_control_characters_in_submission_are_422_and_recorded(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
    session_factory: sessionmaker[Session],
    field_path: tuple[Any, ...],
    bad_value: str,
) -> None:
    payload = _dave_payload(
        procedures=[
            {
                "code_system": "HCPCS",
                "procedure_code": "J1745",
                "units": 35,
                "confirm_high_units": True,
                "high_units_justification": "Weight-based dosing.",
            }
        ]
    )
    target: Any = payload
    for key in field_path[:-1]:
        target = target[key]
    target[field_path[-1]] = bad_value

    resp = _submit(client, auth_headers, payload)
    assert resp.status_code == 422, resp.text
    errors = resp.json()["errors"]
    assert [e["code"] for e in errors] == ["SCHEMA_UNSAFE_CHARACTERS"]
    assert errors[0]["pointer"] == "/" + "/".join(str(p) for p in field_path)
    assert PHI_SENTINEL not in resp.text  # never echoed back
    # The support desk can see the failed attempt.
    assert (
        _count(
            session_factory,
            "SELECT count(*) FROM submission_attempts WHERE http_status = 422",
        )
        == 1
    )


def test_f4_lone_surrogate_is_422_not_500(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    body = json.dumps(_dave_payload(clinical_note="SURROGATE")).replace("SURROGATE", "\\ud800")
    resp = client.post(
        SUBMIT_PATH,
        content=body.encode(),
        headers={**auth_headers("provider-hawaii"), "Content-Type": "application/json"},
    )
    assert resp.status_code == 422
    assert resp.json()["errors"][0]["code"] == "SCHEMA_UNSAFE_CHARACTERS"


def test_f4_control_characters_in_decision_and_reassign_text_are_422(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    created = _submit(client, auth_headers, _dave_payload())
    request_id = created.json()["id"]
    proc_id = created.json()["procedures"][0]["id"]

    reassign = client.post(
        f"/api/v1/admins/requests/{request_id}/reassign",
        json={"target_reviewer_id": str(SEED_USER_IDS["reviewer-nurse"]), "reason": "x\u0000y"},
        headers=admin_etag_headers(client, request_id),
    )
    assert reassign.status_code == 422

    client.post(
        f"/api/v1/reviewers/requests/{request_id}/claim", headers=auth_headers("reviewer-nurse")
    )
    for field in ("denial_reason", "internal_reviewer_notes"):
        item = {
            "procedure_id": proc_id,
            "decision": "denied",
            "denial_reason": "Reason.",
            field: "text\u0000more",
        }
        resp = client.post(
            f"/api/v1/reviewers/requests/{request_id}/decision",
            json={"procedures": [item]},
            headers=auth_headers("reviewer-nurse"),
        )
        assert resp.status_code == 422, (field, resp.text)
        assert resp.json()["errors"][0]["code"] == "SCHEMA_UNSAFE_CHARACTERS"

    bad_filter = client.get(
        "/api/v1/admins/audit-events",
        params={"correlation_id": "abc\u0000"},
        headers=auth_headers("ops-admin"),
    )
    assert bad_filter.status_code == 422


def test_f4_engine_hides_bind_parameters_but_server_text_can_still_carry_values(
    test_database_url: str,
) -> None:
    """hide_parameters removes SQLAlchemy's `[parameters: ...]` dump from every DB error, but
    PostgreSQL's own message can still quote a value (here the cast input; for a CHECK
    violation, DETAIL "Failing row contains (...)" quotes the whole row). That is why the real
    guarantee is the next test: exception text and tracebacks never reach the logs at all."""
    engine = create_db_engine(test_database_url)
    try:
        with engine.connect() as conn, pytest.raises(DBAPIError) as exc_info:
            conn.execute(text("SELECT CAST(:note AS integer)"), {"note": PHI_SENTINEL})
        message = str(exc_info.value)
        assert "SQL parameters hidden due to hide_parameters=True" in message
        assert "[parameters:" not in message
        assert PHI_SENTINEL in message  # server-side echo: must never be logged (see below)
    finally:
        engine.dispose()


def test_f4_server_error_logs_go_through_the_allowlist(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Uvicorn's error logger used to print full tracebacks on its own handler."""
    import logging.config

    from uvicorn.config import LOGGING_CONFIG

    logging.config.dictConfig(LOGGING_CONFIG)  # what `uvicorn app.main:app` does at startup
    configure_logging("INFO")  # what create_app() does afterwards
    try:
        raise ValueError(f"psycopg error with parameters: {PHI_SENTINEL}")
    except ValueError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "Exception in ASGI application" in output
    assert PHI_SENTINEL not in output
    assert "Traceback" not in output


# ---------------------------------------------------------------------------
# F5: reassignments a moment apart
# ---------------------------------------------------------------------------


def test_f5_reassign_requires_if_match_and_returns_new_etag(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    request_id = _submit(client, auth_headers, _dave_payload()).json()["id"]
    body = {"target_reviewer_id": str(SEED_USER_IDS["reviewer-nurse"]), "reason": "Assign."}

    missing = client.post(
        f"/api/v1/admins/requests/{request_id}/reassign",
        json=body,
        headers=auth_headers("ops-admin"),
    )
    assert missing.status_code == 428
    assert missing.json()["errors"][0]["code"] == "IF_MATCH_REQUIRED"

    headers = admin_etag_headers(client, request_id)
    assert headers["If-Match"] == '"1"'
    ok = client.post(f"/api/v1/admins/requests/{request_id}/reassign", json=body, headers=headers)
    assert ok.status_code == 200
    assert ok.headers["ETag"] == '"2"'


def test_f5_reviewer_claim_between_admin_read_and_reassign_is_not_overwritten(
    client: TestClient,
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    request_id = _submit(client, auth_headers, _dave_payload()).json()["id"]
    admin_headers = admin_etag_headers(client, request_id)  # admin opens the request

    # A reviewer picks it up a moment before the admin submits the assignment.
    claim = client.post(
        f"/api/v1/reviewers/requests/{request_id}/claim",
        headers=auth_headers("reviewer-dr-chen"),
    )
    assert claim.status_code == 200

    stale = client.post(
        f"/api/v1/admins/requests/{request_id}/reassign",
        json={"target_reviewer_id": str(SEED_USER_IDS["reviewer-nurse"]), "reason": "Assign."},
        headers=admin_headers,
    )
    assert stale.status_code == 412
    assert stale.json()["errors"][0]["code"] == "VERSION_MISMATCH"
    assert '"2"' in stale.json()["detail"]

    current = client.get(f"/api/v1/admins/requests/{request_id}", headers=auth_headers("ops-admin"))
    assert current.json()["assigned_reviewer_id"] == str(SEED_USER_IDS["reviewer-dr-chen"])


def test_f5_two_admins_reassigning_from_the_same_view_second_gets_412(
    app_factory: Callable[..., FastAPI],
    auth_headers: Callable[..., dict[str, str]],
) -> None:
    app = app_factory()
    with TestClient(app) as setup_client:
        request_id = _submit(setup_client, auth_headers, _dave_payload()).json()["id"]
        seen = admin_etag_headers(setup_client, request_id)  # both admins saw version 1

    targets = [SEED_USER_IDS["reviewer-nurse"], SEED_USER_IDS["reviewer-dr-chen"]]
    barrier = Barrier(2)

    def _reassign(target: uuid.UUID) -> int:
        with TestClient(app) as admin_client:
            barrier.wait(timeout=10.0)
            return admin_client.post(
                f"/api/v1/admins/requests/{request_id}/reassign",
                json={"target_reviewer_id": str(target), "reason": "Shift handoff."},
                headers=seen,
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(_reassign, targets))
    assert statuses == [200, 412]


def test_practice_seed_registers_el_paso_zone() -> None:
    """Guards the seed data the F2 tests rely on."""
    from app.db.seed import SEED_PRACTICES

    texas = next(p for p in SEED_PRACTICES if p.practice_id == SEED_PRACTICE_IDS["practice-texas"])
    assert texas.additional_service_timezones == ("America/Denver",)
