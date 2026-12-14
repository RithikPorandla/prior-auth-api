"""Pure unit tests (UT-01 through UT-09) for domain rules, auth verifier, errors, and policies.

Zero database or network dependencies — runs in milliseconds.
"""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import pytest

from app.api.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    ConflictOfInterestError,
    ProblemDetails,
    ProblemErrorItem,
    ValidationProblemError,
    loc_to_json_pointer,
    pydantic_errors_to_problem_items,
)
from app.auth.context import ActorContext
from app.auth.verifier import LocalHS256JwtVerifier
from app.domain.clock import (
    FixedClock,
    add_one_calendar_year,
    is_valid_iana_timezone,
    local_today,
    resolve_timezone,
)
from app.domain.codes import RegexCodeValidator, normalize_code
from app.domain.enums import (
    TERMINAL_STATUSES,
    ClinicalCredential,
    CodeSystem,
    CoverageStatus,
    ProcedureDecision,
    RequestStatus,
    Role,
)
from app.domain.state_machine import (
    assert_transition,
    can_transition,
    compute_request_rollup,
    is_terminal,
)
from app.domain.validation import (
    CoveragePolicySnapshot,
    ProcedureDecisionInput,
    ProcedureInput,
    SubmissionValidationInput,
    find_active_coverage_policy,
    validate_decision,
    validate_submission,
)
from app.policies.authorization import (
    assert_no_coi_or_self_review,
    assert_provider_practice_access,
    assert_reviewer_can_claim_request,
    assert_reviewer_can_decide_request,
    assert_reviewer_can_view_request,
    can_member_view_request,
    can_provider_view_request,
    require_permission,
)
from app.policies.permissions import ROLE_PERMISSIONS, Permission, permissions_for_role

# ---------------------------------------------------------------------------
# Shared test helpers (100% synthetic data)
# ---------------------------------------------------------------------------

TEST_JWT_SECRET = "synthetic-unit-test-secret-key-32bytes!"


def _active_policy(
    effective_from: date = date(2026, 1, 1),
    effective_to: date | None = date(2030, 12, 31),
    status: CoverageStatus = CoverageStatus.ACTIVE,
) -> CoveragePolicySnapshot:
    return CoveragePolicySnapshot(
        id=uuid4(),
        status=status,
        effective_from=effective_from,
        effective_to=effective_to,
    )


def _valid_submission(
    *,
    practice_timezone: str = "America/New_York",
    service_timezone: str | None = None,
    planned_date_of_service: date = date(2026, 7, 15),
    diagnosis_code: str = "M54.5",
    procedures: list[ProcedureInput] | None = None,
    coverage_policies: list[CoveragePolicySnapshot] | None = None,
    clinical_note: str | None = "Synthetic clinical indication for prior auth.",
    additional_service_timezones: tuple[str, ...] = (),
) -> SubmissionValidationInput:
    return SubmissionValidationInput(
        practice_timezone=practice_timezone,
        service_timezone=service_timezone,
        planned_date_of_service=planned_date_of_service,
        diagnosis_code=diagnosis_code,
        procedures=(
            procedures
            if procedures is not None
            else [ProcedureInput(code_system=CodeSystem.CPT, procedure_code="99213", units=1)]
        ),
        coverage_policies=(
            coverage_policies if coverage_policies is not None else [_active_policy()]
        ),
        clinical_note=clinical_note,
        practice_additional_service_timezones=additional_service_timezones,
    )


def _actor(
    role: Role,
    *,
    user_id: UUID | None = None,
    member_id: UUID | None = None,
    active_practice_ids: frozenset[UUID] = frozenset(),
    clinical_credential: ClinicalCredential | None = None,
) -> ActorContext:
    return ActorContext(
        user_id=user_id or uuid4(),
        role=role,
        permissions=permissions_for_role(role),
        correlation_id="test-corr-id-001",
        clinical_credential=clinical_credential,
        member_id=member_id,
        active_practice_ids=active_practice_ids,
    )


def _mint_jwt(
    *,
    sub: object = None,
    role: object = Role.REVIEWER.value,
    secret: str = TEST_JWT_SECRET,
    algorithm: str = "HS256",
    exp_delta: timedelta = timedelta(hours=1),
    issuer: str | None = None,
    audience: str | None = None,
    jti: object = "jti-001",
    omit_claims: set[str] | None = None,
) -> str:
    now = datetime.now(UTC)
    payload: dict[str, object] = {
        "sub": str(uuid4()) if sub is None else sub,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + exp_delta).timestamp()),
    }
    if jti is not None:
        payload["jti"] = jti
    if issuer is not None:
        payload["iss"] = issuer
    if audience is not None:
        payload["aud"] = audience
    for key in omit_claims or set():
        payload.pop(key, None)
    return jwt.encode(payload, secret, algorithm=algorithm)


# ---------------------------------------------------------------------------
# UT-01, UT-02, UT-03: Nationwide Timezones (Maine to Hawaii) & DOS Boundaries
# ---------------------------------------------------------------------------


def test_ut01_maine_and_hawaii_same_day_accepted_at_0300z() -> None:
    """At 2026-07-15T03:00:00Z, Maine (11pm EDT) and Hawaii (5pm HST) both allow Jul 14."""
    clock = FixedClock(datetime(2026, 7, 15, 3, 0, 0, tzinfo=UTC))

    maine_tz = resolve_timezone("America/New_York")
    hawaii_tz = resolve_timezone("Pacific/Honolulu")
    assert local_today(clock, maine_tz) == date(2026, 7, 14)
    assert local_today(clock, hawaii_tz) == date(2026, 7, 14)

    maine_issues = validate_submission(
        _valid_submission(
            practice_timezone="America/New_York",
            planned_date_of_service=date(2026, 7, 14),
        ),
        clock=clock,
    )
    hawaii_issues = validate_submission(
        _valid_submission(
            practice_timezone="Pacific/Honolulu",
            planned_date_of_service=date(2026, 7, 14),
        ),
        clock=clock,
    )
    assert maine_issues == []
    assert hawaii_issues == []


def test_ut02_maine_rejected_hawaii_accepted_at_0500z_and_timezone_override() -> None:
    """At 2026-07-15T05:00:00Z, Maine is Jul 15 (rejects Jul 14) while Hawaii accepts Jul 14."""
    clock = FixedClock(datetime(2026, 7, 15, 5, 0, 0, tzinfo=UTC))

    maine_issues = validate_submission(
        _valid_submission(
            practice_timezone="America/New_York",
            planned_date_of_service=date(2026, 7, 14),
        ),
        clock=clock,
    )
    assert [i.code for i in maine_issues] == ["DOS_IN_PAST"]
    assert maine_issues[0].pointer == "/planned_date_of_service"
    assert "America/New_York" in maine_issues[0].detail

    hawaii_issues = validate_submission(
        _valid_submission(
            practice_timezone="Pacific/Honolulu",
            planned_date_of_service=date(2026, 7, 14),
        ),
        clock=clock,
    )
    assert hawaii_issues == []

    # An override to a zone the practice does not serve is rejected, and the DOS window is still
    # judged in the practice's own zone: a Maine office can't pick a zone far behind UTC to get
    # yesterday's date accepted in the first hours of the day.
    unserved_issues = validate_submission(
        _valid_submission(
            practice_timezone="America/New_York",
            service_timezone="Pacific/Honolulu",
            planned_date_of_service=date(2026, 7, 14),
        ),
        clock=clock,
    )
    assert {i.code for i in unserved_issues} == {"SERVICE_TIMEZONE_NOT_SERVED", "DOS_IN_PAST"}
    assert "America/New_York" in next(i for i in unserved_issues if i.code == "DOS_IN_PAST").detail

    # A group that registered its Hawaii site may submit for a Hawaii DOS from Maine.
    override_issues = validate_submission(
        _valid_submission(
            practice_timezone="America/New_York",
            service_timezone="Pacific/Honolulu",
            planned_date_of_service=date(2026, 7, 14),
            additional_service_timezones=("Pacific/Honolulu",),
        ),
        clock=clock,
    )
    assert override_issues == []

    # Overriding to the practice's own zone is always allowed.
    assert (
        validate_submission(
            _valid_submission(
                practice_timezone="America/New_York",
                service_timezone="America/New_York",
            ),
            clock=clock,
        )
        == []
    )

    # Invalid IANA service_timezone is flagged cleanly without short-circuiting other errors.
    invalid_tz_issues = validate_submission(
        _valid_submission(
            practice_timezone="America/New_York",
            service_timezone="US/Not_A_Zone",
            planned_date_of_service=date(2026, 7, 14),
            diagnosis_code="BAD",
        ),
        clock=clock,
    )
    codes = {i.code for i in invalid_tz_issues}
    assert codes == {"INVALID_TIMEZONE", "DOS_IN_PAST", "INVALID_DIAGNOSIS_CODE"}
    tz_issue = next(i for i in invalid_tz_issues if i.code == "INVALID_TIMEZONE")
    assert tz_issue.pointer == "/service_timezone"

    assert is_valid_iana_timezone("America/New_York") is True
    assert is_valid_iana_timezone("Pacific/Honolulu") is True
    assert is_valid_iana_timezone("") is False
    assert is_valid_iana_timezone("Mars/Olympus_Mons") is False

    with pytest.raises(ValueError):
        resolve_timezone("America/New_York", service_timezone="")
    with pytest.raises(ValueError):
        FixedClock(datetime(2026, 7, 15, 5, 0, 0))  # naive datetime forbidden


def test_ut03_dos_one_calendar_year_and_leap_year_boundary() -> None:
    """Exact +1 calendar year is allowed; +1 day beyond is rejected, including Feb 29 -> Feb 28."""
    # Standard non-leap year boundary
    clock_std = FixedClock(datetime(2026, 7, 15, 16, 0, 0, tzinfo=UTC))
    assert add_one_calendar_year(date(2026, 7, 15)) == date(2027, 7, 15)

    assert (
        validate_submission(
            _valid_submission(planned_date_of_service=date(2027, 7, 15)),
            clock=clock_std,
        )
        == []
    )
    too_far_std = validate_submission(
        _valid_submission(planned_date_of_service=date(2027, 7, 16)),
        clock=clock_std,
    )
    assert [i.code for i in too_far_std] == ["DOS_TOO_FAR_OUT"]
    assert too_far_std[0].pointer == "/planned_date_of_service"

    # Leap-year Feb 29 -> clamped cleanly to Feb 28 next year
    clock_leap = FixedClock(datetime(2028, 2, 29, 17, 0, 0, tzinfo=UTC))
    assert add_one_calendar_year(date(2028, 2, 29)) == date(2029, 2, 28)

    assert (
        validate_submission(
            _valid_submission(planned_date_of_service=date(2029, 2, 28)),
            clock=clock_leap,
        )
        == []
    )
    too_far_leap = validate_submission(
        _valid_submission(planned_date_of_service=date(2029, 3, 1)),
        clock=clock_leap,
    )
    assert [i.code for i in too_far_leap] == ["DOS_TOO_FAR_OUT"]


# ---------------------------------------------------------------------------
# UT-04: Units Policy (0, -1, 30, 31, 999, 1000) & Clinical Text Bounds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("units", "confirm", "justification", "expected_codes"),
    [
        (0, False, None, ["INVALID_UNITS"]),
        (-1, False, None, ["INVALID_UNITS"]),
        (1, False, None, []),
        (30, False, None, []),
        (31, False, None, ["UNITS_EXCEED_THRESHOLD"]),
        (31, False, "Legitimate infusion dose", ["UNITS_EXCEED_THRESHOLD"]),
        (31, True, None, ["UNITS_EXCEED_THRESHOLD"]),
        (31, True, "   ", ["UNITS_EXCEED_THRESHOLD"]),
        (31, True, "Infusion billed per mg per protocol", []),
        (999, False, None, ["UNITS_EXCEED_THRESHOLD"]),
        (999, True, "Annual DME supply units verified", []),
        (1000, True, "Even with justification, exceeds hard cap", ["UNITS_EXCEED_HARD_LIMIT"]),
    ],
)
def test_ut04_units_threshold_override_and_hard_cap(
    units: int,
    confirm: bool,
    justification: str | None,
    expected_codes: list[str],
) -> None:
    clock = FixedClock(datetime(2026, 7, 15, 16, 0, 0, tzinfo=UTC))
    proc = ProcedureInput(
        code_system=CodeSystem.HCPCS,
        procedure_code="J1745",
        units=units,
        confirm_high_units=confirm,
        high_units_justification=justification,
    )
    issues = validate_submission(_valid_submission(procedures=[proc]), clock=clock)
    assert [i.code for i in issues] == expected_codes
    if expected_codes == ["UNITS_EXCEED_THRESHOLD"]:
        assert issues[0].pointer == "/procedures/0/units"
        assert "confirm_high_units=true" in issues[0].remediation
        assert "high_units_justification" in issues[0].remediation


def test_ut04_text_length_bounds_and_zero_echo() -> None:
    clock = FixedClock(datetime(2026, 7, 15, 16, 0, 0, tzinfo=UTC))
    sentinel_note = "SENTINEL_PHI_NOTE_" + ("x" * 10_000)
    sentinel_just = "SENTINEL_PHI_JUST_" + ("y" * 1_000)
    issues = validate_submission(
        _valid_submission(
            clinical_note=sentinel_note,
            procedures=[
                ProcedureInput(
                    code_system=CodeSystem.HCPCS,
                    procedure_code="J1745",
                    units=40,
                    confirm_high_units=True,
                    high_units_justification=sentinel_just,
                )
            ],
        ),
        clock=clock,
    )
    assert {i.code for i in issues} == {
        "CLINICAL_NOTE_TOO_LONG",
        "HIGH_UNITS_JUSTIFICATION_TOO_LONG",
    }
    for issue in issues:
        assert "SENTINEL_PHI" not in issue.detail
        assert "SENTINEL_PHI" not in issue.remediation


# ---------------------------------------------------------------------------
# UT-05: Clinical Codes (CPT, HCPCS, ICD-10-CM incl. U07.1) & Duplicates
# ---------------------------------------------------------------------------


def test_ut05_clinical_code_validation_and_normalization() -> None:
    validator = RegexCodeValidator()

    assert normalize_code("  m54.5 ") == "M54.5"

    # CPT valid & invalid
    for valid_cpt in ("99213", "0001F", "0123T", "0001U", " 99213 ", "0001f"):
        assert validator.validate_procedure(CodeSystem.CPT, valid_cpt) is True
    for invalid_cpt in ("9921", "992130", "0001Z", "J1745", "", "   "):
        assert validator.validate_procedure(CodeSystem.CPT, invalid_cpt) is False

    # HCPCS valid & invalid
    for valid_hcpcs in ("J1745", "A0425", "V5299", " j1745 "):
        assert validator.validate_procedure(CodeSystem.HCPCS, valid_hcpcs) is True
    for invalid_hcpcs in ("Z9999", "W0001", "99213", "J174", ""):
        assert validator.validate_procedure(CodeSystem.HCPCS, invalid_hcpcs) is False

    # ICD-10-CM valid (including WHO emergency code U07.1 and lowercase normalization) & invalid
    for valid_icd in ("M54.5", "M17.11", "U07.1", "E11", "S72.001A", " m54.5 ", "u07.1"):
        assert validator.validate_diagnosis(valid_icd) is True
    for invalid_icd in ("123.4", "M5", "M54.", "M54.12345", "MM4.5", ""):
        assert validator.validate_diagnosis(invalid_icd) is False


def test_ut05_duplicate_procedure_codes_and_empty_procedures() -> None:
    clock = FixedClock(datetime(2026, 7, 15, 16, 0, 0, tzinfo=UTC))

    # Normalized duplicate (case + whitespace) rejected at second occurrence
    dup_issues = validate_submission(
        _valid_submission(
            procedures=[
                ProcedureInput(code_system=CodeSystem.HCPCS, procedure_code="j1745", units=2),
                ProcedureInput(code_system=CodeSystem.HCPCS, procedure_code=" J1745 ", units=3),
            ]
        ),
        clock=clock,
    )
    assert [i.code for i in dup_issues] == ["DUPLICATE_PROCEDURE_CODE"]
    assert dup_issues[0].pointer == "/procedures/1/procedure_code"

    # Empty procedures list rejected cleanly
    empty_issues = validate_submission(_valid_submission(procedures=[]), clock=clock)
    assert [i.code for i in empty_issues] == ["EMPTY_PROCEDURES"]
    assert empty_issues[0].pointer == "/procedures"


# ---------------------------------------------------------------------------
# UT-06: 5-Defect Non-Short-Circuiting Aggregation, Coverage Gaps & RFC 9457
# ---------------------------------------------------------------------------


def test_ut06_five_defect_full_aggregation_and_rfc9457_zero_phi() -> None:
    """Single submission with 5 defects returns ALL 5 in one 422 ProblemDetails payload."""
    clock = FixedClock(datetime(2026, 7, 15, 16, 0, 0, tzinfo=UTC))
    terminated_policy = _active_policy(status=CoverageStatus.TERMINATED)

    issues = validate_submission(
        _valid_submission(
            practice_timezone="America/New_York",
            planned_date_of_service=date(2026, 7, 10),  # 1. Past DOS
            coverage_policies=[terminated_policy],  # 2. Inactive coverage
            diagnosis_code="123.4",  # 3. Bad ICD-10
            procedures=[
                ProcedureInput(
                    code_system=CodeSystem.CPT,
                    procedure_code="0001Z",  # 4. Bad CPT at index 0
                    units=2,
                ),
                ProcedureInput(
                    code_system=CodeSystem.HCPCS,
                    procedure_code="J1745",
                    units=50,  # 5. Unconfirmed >30 units at index 1
                ),
            ],
        ),
        clock=clock,
    )

    assert len(issues) == 5
    by_code = {issue.code: issue for issue in issues}
    assert set(by_code) == {
        "DOS_IN_PAST",
        "COVERAGE_INACTIVE_ON_DOS",
        "INVALID_DIAGNOSIS_CODE",
        "INVALID_PROCEDURE_CODE",
        "UNITS_EXCEED_THRESHOLD",
    }
    assert by_code["DOS_IN_PAST"].pointer == "/planned_date_of_service"
    assert by_code["COVERAGE_INACTIVE_ON_DOS"].pointer == "/planned_date_of_service"
    assert by_code["INVALID_DIAGNOSIS_CODE"].pointer == "/diagnosis_code"
    assert by_code["INVALID_PROCEDURE_CODE"].pointer == "/procedures/0/procedure_code"
    assert by_code["UNITS_EXCEED_THRESHOLD"].pointer == "/procedures/1/units"

    err = ValidationProblemError.from_issues(issues)
    assert err.status_code == 422

    # RFC 9457 ProblemDetails serialization
    problem = err.to_problem_details(
        instance="/api/v1/providers/requests",
        correlation_id="corr-ut06-123",
    )
    assert isinstance(problem, ProblemDetails)
    assert problem.status == 422
    assert problem.correlation_id == "corr-ut06-123"
    assert len(problem.errors) == 5
    assert all(isinstance(item, ProblemErrorItem) and item.remediation for item in problem.errors)

    # Zero-PHI sanitized summary for submission_attempts.error_summary contains ONLY {code, pointer}
    summary = err.sanitized_error_summary()
    assert len(summary) == 5
    for entry in summary:
        assert set(entry.keys()) == {"code", "pointer"}


def test_ut06_coverage_gap_diagnostics_and_boundaries() -> None:
    """Active coverage checked on planned_date_of_service with actionable non-PHI diagnostics."""
    clock = FixedClock(datetime(2026, 5, 15, 16, 0, 0, tzinfo=UTC))
    window_policy = _active_policy(effective_from=date(2026, 6, 1), effective_to=date(2026, 6, 30))

    # Exact boundary dates accepted
    assert find_active_coverage_policy([window_policy], date(2026, 6, 1)) == window_policy
    assert find_active_coverage_policy([window_policy], date(2026, 6, 30)) == window_policy
    assert (
        validate_submission(
            _valid_submission(
                planned_date_of_service=date(2026, 6, 1),
                coverage_policies=[window_policy],
            ),
            clock=clock,
        )
        == []
    )

    # Not yet effective on DOS
    early = validate_submission(
        _valid_submission(
            planned_date_of_service=date(2026, 5, 20),
            coverage_policies=[window_policy],
        ),
        clock=clock,
    )
    assert [i.code for i in early] == ["COVERAGE_INACTIVE_ON_DOS"]
    assert "not yet effective" in early[0].detail

    # Ended before DOS
    late = validate_submission(
        _valid_submission(
            planned_date_of_service=date(2026, 7, 1),
            coverage_policies=[window_policy],
        ),
        clock=clock,
    )
    assert [i.code for i in late] == ["COVERAGE_INACTIVE_ON_DOS"]
    assert "ends before" in late[0].detail

    # No policy on file
    none_issues = validate_submission(
        _valid_submission(
            planned_date_of_service=date(2026, 6, 10),
            coverage_policies=[],
        ),
        clock=clock,
    )
    assert [i.code for i in none_issues] == ["COVERAGE_INACTIVE_ON_DOS"]
    assert "no coverage policy" in none_issues[0].detail


def test_pydantic_error_adapter_never_leaks_raw_input_phi() -> None:
    assert loc_to_json_pointer(("body", "procedures", 1, "units")) == "/procedures/1/units"
    assert loc_to_json_pointer(("query", "practice_id")) == "/query/practice_id"

    items = pydantic_errors_to_problem_items(
        [
            {
                "type": "string_too_long",
                "loc": ("body", "clinical_note"),
                "msg": "String should have at most 10000 characters",
                "input": "SENTINEL_PATIENT_SECRET_DIAGNOSIS_TEXT",
            }
        ]
    )
    assert len(items) == 1
    assert items[0].pointer == "/clinical_note"
    assert "SENTINEL_PATIENT_SECRET" not in items[0].detail


# ---------------------------------------------------------------------------
# UT-07: Lifecycle State Machine & Procedure-to-Request Status Rollup
# ---------------------------------------------------------------------------


def test_ut07_status_rollup_and_state_machine_transitions() -> None:
    assert (
        compute_request_rollup([ProcedureDecision.APPROVED, ProcedureDecision.APPROVED])
        is RequestStatus.APPROVED
    )
    assert (
        compute_request_rollup([ProcedureDecision.DENIED, ProcedureDecision.DENIED])
        is RequestStatus.DENIED
    )
    assert (
        compute_request_rollup([ProcedureDecision.APPROVED, ProcedureDecision.DENIED])
        is RequestStatus.PARTIALLY_APPROVED
    )

    with pytest.raises(ValueError):
        compute_request_rollup([])
    with pytest.raises(ValueError):
        compute_request_rollup([ProcedureDecision.APPROVED, ProcedureDecision.PENDING])

    # Legal transitions
    legal_pairs = [
        (RequestStatus.SUBMITTED, RequestStatus.IN_REVIEW),
        (RequestStatus.IN_REVIEW, RequestStatus.IN_REVIEW),
        (RequestStatus.IN_REVIEW, RequestStatus.SUBMITTED),
        (RequestStatus.IN_REVIEW, RequestStatus.APPROVED),
        (RequestStatus.IN_REVIEW, RequestStatus.PARTIALLY_APPROVED),
        (RequestStatus.IN_REVIEW, RequestStatus.DENIED),
    ]
    for src, dst in legal_pairs:
        assert can_transition(src, dst) is True
        assert_transition(src, dst)

    # Illegal non-terminal transitions (cannot skip review)
    for dst in (
        RequestStatus.SUBMITTED,
        RequestStatus.APPROVED,
        RequestStatus.PARTIALLY_APPROVED,
        RequestStatus.DENIED,
    ):
        assert can_transition(RequestStatus.SUBMITTED, dst) is False
        with pytest.raises(ConflictError) as exc_info:
            assert_transition(RequestStatus.SUBMITTED, dst)
        assert exc_info.value.code == "INVALID_STATE_TRANSITION"

    # Terminal states are strictly immutable
    for terminal in TERMINAL_STATUSES:
        assert is_terminal(terminal) is True
        for target in RequestStatus:
            assert can_transition(terminal, target) is False
            with pytest.raises(ConflictError) as exc_info:
                assert_transition(terminal, target)
            assert exc_info.value.code == "REQUEST_ALREADY_DECIDED"


# ---------------------------------------------------------------------------
# UT-08: Atomic Decision Payload Validation
# ---------------------------------------------------------------------------


def test_ut08_decision_validation_happy_paths_and_full_defect_aggregation() -> None:
    p1, p2, p3, unknown_id = uuid4(), uuid4(), uuid4(), uuid4()

    # Happy path: mixed approve + deny with reason
    valid_decisions = [
        ProcedureDecisionInput(
            procedure_id=p1,
            decision=ProcedureDecision.APPROVED,
            internal_reviewer_notes="Meets MCG criteria.",
        ),
        ProcedureDecisionInput(
            procedure_id=p2,
            decision=ProcedureDecision.DENIED,
            denial_reason="Conservative therapy not yet attempted.",
            denial_reason_code="CLINICAL_CRITERIA_NOT_MET",
        ),
    ]
    assert validate_decision({p1, p2}, valid_decisions) == []

    # Multi-defect payload: missing p3, unknown ID, duplicate p1, pending decision,
    # denied with blank reason, approved with stale denial_reason + denial_reason_code.
    bad_decisions = [
        ProcedureDecisionInput(
            procedure_id=p1,
            decision=ProcedureDecision.APPROVED,
            denial_reason="Should not be present",
            denial_reason_code="STALE_CODE",
        ),
        ProcedureDecisionInput(
            procedure_id=p1,  # duplicate
            decision=ProcedureDecision.PENDING,  # invalid decision
        ),
        ProcedureDecisionInput(
            procedure_id=p2,
            decision=ProcedureDecision.DENIED,
            denial_reason="   ",  # blank denial reason
        ),
        ProcedureDecisionInput(
            procedure_id=unknown_id,  # unknown ID
            decision=ProcedureDecision.APPROVED,
        ),
    ]
    issues = validate_decision({p1, p2, p3}, bad_decisions)
    codes = [i.code for i in issues]
    assert "UNEXPECTED_DENIAL_REASON" in codes
    assert codes.count("UNEXPECTED_DENIAL_REASON") == 2  # reason + reason_code
    assert "DUPLICATE_PROCEDURE_DECISION" in codes
    assert "INVALID_PROCEDURE_DECISION" in codes
    assert "DENIAL_REASON_REQUIRED" in codes
    assert "UNKNOWN_PROCEDURE_ID" in codes
    assert "MISSING_PROCEDURE_DECISION" in codes
    missing_issue = next(i for i in issues if i.code == "MISSING_PROCEDURE_DECISION")
    assert str(p3) in missing_issue.detail


# ---------------------------------------------------------------------------
# UT-09: JWT Verification & Exhaustive RBAC / ABAC / COI Policy Matrix
# ---------------------------------------------------------------------------


def test_ut09_jwt_verifier_valid_and_rejected_tokens() -> None:
    verifier = LocalHS256JwtVerifier(
        secret=TEST_JWT_SECRET,
        algorithm="HS256",
        issuer="oxbridge-idp",
        audience="oxbridge-pa-api",
    )

    # All 5 roles parse cleanly
    for role in Role:
        uid = uuid4()
        tok = _mint_jwt(
            sub=str(uid),
            role=role.value,
            issuer="oxbridge-idp",
            audience="oxbridge-pa-api",
            jti="tok-123",
        )
        claims = verifier.verify(tok)
        assert claims.user_id == uid
        assert claims.role is role
        assert claims.jti == "tok-123"

    # Missing / blank token
    with pytest.raises(AuthenticationError) as exc_missing:
        verifier.verify("   ")
    assert exc_missing.value.code == "MISSING_TOKEN"
    assert exc_missing.value.status_code == 401

    # Expired token
    expired = _mint_jwt(
        exp_delta=timedelta(seconds=-10),
        issuer="oxbridge-idp",
        audience="oxbridge-pa-api",
    )
    with pytest.raises(AuthenticationError) as exc_exp:
        verifier.verify(expired)
    assert exc_exp.value.code == "TOKEN_EXPIRED"

    # Tampered signature / wrong secret
    wrong_sig = _mint_jwt(
        secret="a-completely-different-secret-key-32bytes!",
        issuer="oxbridge-idp",
        audience="oxbridge-pa-api",
    )
    with pytest.raises(AuthenticationError) as exc_sig:
        verifier.verify(wrong_sig)
    assert exc_sig.value.code == "INVALID_TOKEN_SIGNATURE"

    # Wrong issuer & audience
    bad_iss = _mint_jwt(issuer="evil-idp", audience="oxbridge-pa-api")
    with pytest.raises(AuthenticationError) as exc_iss:
        verifier.verify(bad_iss)
    assert exc_iss.value.code == "INVALID_TOKEN_ISSUER"

    bad_aud = _mint_jwt(issuer="oxbridge-idp", audience="other-service")
    with pytest.raises(AuthenticationError) as exc_aud:
        verifier.verify(bad_aud)
    assert exc_aud.value.code == "INVALID_TOKEN_AUDIENCE"

    # Missing required claims
    no_role = _mint_jwt(issuer="oxbridge-idp", audience="oxbridge-pa-api", omit_claims={"role"})
    with pytest.raises(AuthenticationError) as exc_claim:
        verifier.verify(no_role)
    assert exc_claim.value.code == "MISSING_TOKEN_CLAIMS"

    # Invalid sub UUID / unknown role / non-string jti
    for bad_token in (
        _mint_jwt(sub="not-a-uuid", issuer="oxbridge-idp", audience="oxbridge-pa-api"),
        _mint_jwt(role="superuser", issuer="oxbridge-idp", audience="oxbridge-pa-api"),
        _mint_jwt(jti=12345, issuer="oxbridge-idp", audience="oxbridge-pa-api"),
    ):
        with pytest.raises(AuthenticationError) as exc_bad:
            verifier.verify(bad_token)
        assert exc_bad.value.code == "INVALID_TOKEN_CLAIMS"

    # Unsigned alg=none token rejected
    unsigned = jwt.encode(
        {
            "sub": str(uuid4()),
            "role": Role.OPS_ADMIN.value,
            "iat": int(datetime.now(UTC).timestamp()),
            "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
            "iss": "oxbridge-idp",
            "aud": "oxbridge-pa-api",
        },
        "",
        algorithm="none",
    )
    with pytest.raises(AuthenticationError):
        verifier.verify(unsigned)

    # Misconfigured verifier fails fast
    with pytest.raises(ValueError):
        LocalHS256JwtVerifier(secret="")
    with pytest.raises(ValueError):
        LocalHS256JwtVerifier(secret=TEST_JWT_SECRET, algorithm="none")


def test_ut09_exhaustive_rbac_permission_matrix() -> None:
    """Exhaustive 5 roles x 13 permissions matrix: allowed passes, forbidden fails closed."""
    assert set(ROLE_PERMISSIONS.keys()) == set(Role)

    # Verify Auditor is strictly read-only (D-13)
    assert ROLE_PERMISSIONS[Role.AUDITOR] == frozenset(
        {Permission.VIEW_ALL_REQUESTS, Permission.VIEW_AUDIT_TRAIL}
    )

    for role in Role:
        actor = _actor(role)
        expected = ROLE_PERMISSIONS[role]
        for permission in Permission:
            if permission in expected:
                require_permission(actor, permission)
            else:
                with pytest.raises(AuthorizationError) as exc_info:
                    require_permission(actor, permission)
                assert exc_info.value.status_code == 403
                assert exc_info.value.code == "FORBIDDEN_PERMISSION"


def test_ut09_abac_member_and_provider_isolation() -> None:
    member_a_id, member_b_id = uuid4(), uuid4()
    practice_a_id, practice_b_id = uuid4(), uuid4()

    member_a = _actor(Role.MEMBER, member_id=member_a_id)
    member_without_link = _actor(Role.MEMBER, member_id=None)
    provider_a = _actor(Role.PROVIDER_STAFF, active_practice_ids=frozenset({practice_a_id}))
    admin = _actor(
        Role.OPS_ADMIN,
        member_id=member_a_id,
        active_practice_ids=frozenset({practice_a_id}),
    )

    # Member isolation
    assert can_member_view_request(member_a, member_a_id) is True
    assert can_member_view_request(member_a, member_b_id) is False
    assert can_member_view_request(member_without_link, member_a_id) is False
    assert can_member_view_request(provider_a, member_a_id) is False
    assert can_member_view_request(admin, member_a_id) is False  # admin uses admin endpoints/perm

    # Provider practice isolation
    assert can_provider_view_request(provider_a, practice_a_id) is True
    assert can_provider_view_request(provider_a, practice_b_id) is False
    assert can_provider_view_request(member_a, practice_a_id) is False

    assert_provider_practice_access(provider_a, practice_a_id)
    with pytest.raises(AuthorizationError) as exc_prac:
        assert_provider_practice_access(provider_a, practice_b_id)
    assert exc_prac.value.code == "PRACTICE_ACCESS_DENIED"

    with pytest.raises(AuthorizationError) as exc_role:
        assert_provider_practice_access(member_a, practice_a_id)
    assert exc_role.value.code == "FORBIDDEN_PERMISSION"


def test_ut09_coi_and_reviewer_workflow_policies() -> None:
    reviewer_a_id, reviewer_b_id, submitter_id = uuid4(), uuid4(), uuid4()
    reviewer_a = _actor(
        Role.REVIEWER,
        user_id=reviewer_a_id,
        clinical_credential=ClinicalCredential.PHYSICIAN,
    )
    auditor = _actor(Role.AUDITOR)

    # 1. Direct COI & self-review helper (403 for reviewer, 409 for admin reassignment)
    assert_no_coi_or_self_review(
        reviewer_user_id=reviewer_a_id,
        submitted_by_user_id=submitter_id,
        has_treating_relationship=False,
    )
    with pytest.raises(ConflictOfInterestError) as exc_rev_coi:
        assert_no_coi_or_self_review(
            reviewer_user_id=reviewer_a_id,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=True,
        )
    assert exc_rev_coi.value.status_code == 403
    assert exc_rev_coi.value.code == "CONFLICT_OF_INTEREST"

    with pytest.raises(ConflictOfInterestError) as exc_admin_coi:
        assert_no_coi_or_self_review(
            reviewer_user_id=reviewer_a_id,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=True,
            for_admin_reassignment=True,
        )
    assert exc_admin_coi.value.status_code == 409
    assert exc_admin_coi.value.code == "REVIEWER_CONFLICT_OF_INTEREST"

    with pytest.raises(ConflictOfInterestError) as exc_self:
        assert_no_coi_or_self_review(
            reviewer_user_id=reviewer_a_id,
            submitted_by_user_id=reviewer_a_id,
            has_treating_relationship=False,
        )
    assert exc_self.value.status_code == 403
    assert exc_self.value.code == "CONFLICT_OF_INTEREST"

    # 2. Reviewer claim guard
    assert_reviewer_can_claim_request(
        actor=reviewer_a,
        submitted_by_user_id=submitter_id,
        has_treating_relationship=False,
    )
    with pytest.raises(ConflictOfInterestError):
        assert_reviewer_can_claim_request(
            actor=reviewer_a,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=True,
        )
    with pytest.raises(AuthorizationError):
        assert_reviewer_can_claim_request(
            actor=auditor,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=False,
        )

    # 3. Reviewer view scope (assigned OR previously decided; never unclaimed, other's, or COI)
    assert_reviewer_can_view_request(
        actor=reviewer_a,
        assigned_reviewer_id=reviewer_a_id,
        decided_by_user_id=None,
        submitted_by_user_id=submitter_id,
        has_treating_relationship=False,
    )
    assert_reviewer_can_view_request(
        actor=reviewer_a,
        assigned_reviewer_id=None,
        decided_by_user_id=reviewer_a_id,
        submitted_by_user_id=submitter_id,
        has_treating_relationship=False,
    )
    with pytest.raises(AuthorizationError) as exc_unclaimed:
        assert_reviewer_can_view_request(
            actor=reviewer_a,
            assigned_reviewer_id=None,
            decided_by_user_id=None,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=False,
        )
    assert exc_unclaimed.value.code == "REVIEWER_NOT_ASSIGNED"

    with pytest.raises(AuthorizationError):
        assert_reviewer_can_view_request(
            actor=reviewer_a,
            assigned_reviewer_id=reviewer_b_id,
            decided_by_user_id=None,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=False,
        )

    with pytest.raises(ConflictOfInterestError):
        assert_reviewer_can_view_request(
            actor=reviewer_a,
            assigned_reviewer_id=reviewer_a_id,
            decided_by_user_id=None,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=True,
        )

    # 4. Reviewer decision guard (capability, COI post-claim, non-terminal, in_review, ownership)
    assert_reviewer_can_decide_request(
        actor=reviewer_a,
        request_status=RequestStatus.IN_REVIEW,
        assigned_reviewer_id=reviewer_a_id,
        submitted_by_user_id=submitter_id,
        has_treating_relationship=False,
    )

    # Post-claim COI caught at decision time (COI-05)
    with pytest.raises(ConflictOfInterestError) as exc_post_coi:
        assert_reviewer_can_decide_request(
            actor=reviewer_a,
            request_status=RequestStatus.IN_REVIEW,
            assigned_reviewer_id=reviewer_a_id,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=True,
        )
    assert exc_post_coi.value.status_code == 403

    # Terminal request cannot be re-decided (IT-07)
    with pytest.raises(ConflictError) as exc_term:
        assert_reviewer_can_decide_request(
            actor=reviewer_a,
            request_status=RequestStatus.APPROVED,
            assigned_reviewer_id=reviewer_a_id,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=False,
        )
    assert exc_term.value.code == "REQUEST_ALREADY_DECIDED"

    # Unclaimed submitted request cannot be decided directly
    with pytest.raises(ConflictError) as exc_sub:
        assert_reviewer_can_decide_request(
            actor=reviewer_a,
            request_status=RequestStatus.SUBMITTED,
            assigned_reviewer_id=None,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=False,
        )
    assert exc_sub.value.code == "REQUEST_NOT_IN_REVIEW"

    # Another reviewer's in_review request rejected
    with pytest.raises(AuthorizationError) as exc_other:
        assert_reviewer_can_decide_request(
            actor=reviewer_a,
            request_status=RequestStatus.IN_REVIEW,
            assigned_reviewer_id=reviewer_b_id,
            submitted_by_user_id=submitter_id,
            has_treating_relationship=False,
        )
    assert exc_other.value.code == "REVIEWER_NOT_ASSIGNED"
