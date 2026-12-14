"""Pure, non-short-circuiting business validation for submissions and clinical decisions."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID
from zoneinfo import ZoneInfo

from app.domain.clock import (
    Clock,
    add_one_calendar_year,
    is_valid_iana_timezone,
    local_today,
    resolve_timezone,
)
from app.domain.codes import CodeValidator, RegexCodeValidator, normalize_code
from app.domain.enums import CodeSystem, CoverageStatus, ProcedureDecision

DEFAULT_HIGH_UNITS_THRESHOLD = 30
DEFAULT_HARD_UNITS_CAP = 999
MAX_CLINICAL_NOTE_LENGTH = 10_000
MAX_HIGH_UNITS_JUSTIFICATION_LENGTH = 1_000

_DEFAULT_CODE_VALIDATOR = RegexCodeValidator()


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """Actionable validation defect mapped 1:1 to RFC 9457 ProblemErrorItem."""

    code: str
    pointer: str
    detail: str
    remediation: str


@dataclass(frozen=True, slots=True)
class CoveragePolicySnapshot:
    """Minimal pure snapshot of a member coverage policy (zero ORM coupling)."""

    id: UUID
    status: CoverageStatus
    effective_from: date
    effective_to: date | None = None


@dataclass(frozen=True, slots=True)
class ProcedureInput:
    """Pure input for a single requested procedure line."""

    code_system: CodeSystem
    procedure_code: str
    units: int
    confirm_high_units: bool = False
    high_units_justification: str | None = None


@dataclass(frozen=True, slots=True)
class SubmissionValidationInput:
    """Pure Gate-3 submission validation payload (evaluated only after HIPAA linkage passes)."""

    practice_timezone: str
    planned_date_of_service: date
    diagnosis_code: str
    procedures: Sequence[ProcedureInput]
    coverage_policies: Sequence[CoveragePolicySnapshot]
    service_timezone: str | None = None
    clinical_note: str | None = None
    # Zones, beyond practice_timezone, where the practice actually performs procedures.
    practice_additional_service_timezones: Sequence[str] = ()


@dataclass(frozen=True, slots=True)
class ProcedureDecisionInput:
    """Pure input for a single procedure decision inside an atomic whole-request decision."""

    procedure_id: UUID
    decision: ProcedureDecision
    denial_reason: str | None = None
    denial_reason_code: str | None = None
    internal_reviewer_notes: str | None = None


def find_active_coverage_policy(
    policies: Sequence[CoveragePolicySnapshot],
    date_of_service: date,
) -> CoveragePolicySnapshot | None:
    """Return the first active coverage policy covering date_of_service, or None (D-08)."""
    for policy in policies:
        if policy.status is not CoverageStatus.ACTIVE:
            continue
        if policy.effective_from <= date_of_service and (
            policy.effective_to is None or policy.effective_to >= date_of_service
        ):
            return policy
    return None


def _describe_coverage_gap(
    policies: Sequence[CoveragePolicySnapshot],
    date_of_service: date,
) -> str:
    """Explain why DOS lacks active coverage without leaking policy IDs or extra PHI."""
    dos_str = date_of_service.isoformat()
    if not policies:
        return f"Member has no coverage policy on file for planned date of service ({dos_str})."

    active_policies = [p for p in policies if p.status is CoverageStatus.ACTIVE]
    if not active_policies:
        return (
            f"Member does not have an active coverage policy on {dos_str} "
            "(existing coverage is terminated or suspended)."
        )

    all_not_yet_effective = all(p.effective_from > date_of_service for p in active_policies)
    if all_not_yet_effective:
        return f"Member coverage is not yet effective on planned date of service ({dos_str})."

    all_ended_before_dos = all(
        p.effective_to is not None and p.effective_to < date_of_service for p in active_policies
    )
    if all_ended_before_dos:
        return f"Member coverage ends before planned date of service ({dos_str})."

    return (
        f"Member does not have active coverage on planned date of service ({dos_str}) "
        "due to a gap between coverage periods."
    )


def _resolve_effective_timezone(
    data: SubmissionValidationInput,
    issues: list[ValidationIssue],
) -> ZoneInfo | None:
    """Validate optional service_timezone without blocking downstream DOS checks.

    The override must be a zone the practice actually serves. Accepting any valid zone let an
    office in Maine pick a zone 12 hours behind UTC and submit yesterday's date in the first
    hours of each day, skipping retro review. A disallowed override is reported and the DOS
    window is still evaluated in the practice's own zone.
    """
    if data.service_timezone is not None:
        served = {data.practice_timezone, *data.practice_additional_service_timezones}
        if is_valid_iana_timezone(data.service_timezone):
            if data.service_timezone in served:
                return resolve_timezone(data.practice_timezone, data.service_timezone)
            issues.append(
                ValidationIssue(
                    code="SERVICE_TIMEZONE_NOT_SERVED",
                    pointer="/service_timezone",
                    detail=(
                        f"service_timezone {data.service_timezone} is not a time zone this "
                        f"practice serves ({', '.join(sorted(served))})."
                    ),
                    remediation=(
                        "Omit service_timezone, use one of the practice's served time zones, or "
                        "ask Oxbridge Provider Relations to register the additional service site."
                    ),
                )
            )
        else:
            issues.append(
                ValidationIssue(
                    code="INVALID_TIMEZONE",
                    pointer="/service_timezone",
                    detail="Provided service_timezone is not a valid IANA timezone identifier.",
                    remediation=(
                        "Supply a valid IANA timezone such as America/New_York or "
                        "Pacific/Honolulu, or omit service_timezone to use the practice default."
                    ),
                )
            )

    if is_valid_iana_timezone(data.practice_timezone):
        return resolve_timezone(data.practice_timezone)

    # Practice timezone itself is invalid (defensive fallback if seed/config was corrupted).
    if data.service_timezone is None:
        issues.append(
            ValidationIssue(
                code="INVALID_TIMEZONE",
                pointer="/service_timezone",
                detail="Practice timezone is not a valid IANA timezone identifier.",
                remediation=(
                    "Provide a valid IANA service_timezone override or contact support "
                    "to update the practice timezone."
                ),
            )
        )
    return None


def validate_submission(
    data: SubmissionValidationInput,
    *,
    clock: Clock,
    code_validator: CodeValidator = _DEFAULT_CODE_VALIDATOR,
    high_units_threshold: int = DEFAULT_HIGH_UNITS_THRESHOLD,
    hard_units_cap: int = DEFAULT_HARD_UNITS_CAP,
    max_clinical_note_length: int = MAX_CLINICAL_NOTE_LENGTH,
    max_high_units_justification_length: int = MAX_HIGH_UNITS_JUSTIFICATION_LENGTH,
) -> list[ValidationIssue]:
    """Evaluate ALL Gate-3 business rules simultaneously without short-circuiting.

    Every violation across timezone, DOS window, active coverage, diagnosis code,
    clinical note bounds, and every procedure line is returned in a single pass.
    """
    issues: list[ValidationIssue] = []

    # 1. Timezone resolution & DOS bounds (D-03)
    resolved_tz = _resolve_effective_timezone(data, issues)
    if resolved_tz is not None:
        today_local = local_today(clock, resolved_tz)
        max_dos = add_one_calendar_year(today_local)

        if data.planned_date_of_service < today_local:
            issues.append(
                ValidationIssue(
                    code="DOS_IN_PAST",
                    pointer="/planned_date_of_service",
                    detail=(
                        f"Planned date of service ({data.planned_date_of_service.isoformat()}) "
                        f"is before today ({today_local.isoformat()}) "
                        f"in timezone {resolved_tz.key}."
                    ),
                    remediation=(
                        f"Submit a planned date of service on or after {today_local.isoformat()} "
                        "(retroactive reviews are not accepted via this API)."
                    ),
                )
            )
        elif data.planned_date_of_service > max_dos:
            issues.append(
                ValidationIssue(
                    code="DOS_TOO_FAR_OUT",
                    pointer="/planned_date_of_service",
                    detail=(
                        f"Planned date of service ({data.planned_date_of_service.isoformat()}) "
                        f"is more than one calendar year after today ({today_local.isoformat()}) "
                        f"in timezone {resolved_tz.key}."
                    ),
                    remediation=(
                        f"Submit a planned date of service on or before {max_dos.isoformat()}."
                    ),
                )
            )

    # 2. Active coverage on planned_date_of_service (D-08)
    if find_active_coverage_policy(data.coverage_policies, data.planned_date_of_service) is None:
        issues.append(
            ValidationIssue(
                code="COVERAGE_INACTIVE_ON_DOS",
                pointer="/planned_date_of_service",
                detail=_describe_coverage_gap(data.coverage_policies, data.planned_date_of_service),
                remediation=(
                    "Verify the member's active policy dates and update "
                    "the planned date of service."
                ),
            )
        )

    # 3. Diagnosis code format (ICD-10-CM, D-12) — never echo raw diagnosis input in detail.
    if not code_validator.validate_diagnosis(data.diagnosis_code):
        issues.append(
            ValidationIssue(
                code="INVALID_DIAGNOSIS_CODE",
                pointer="/diagnosis_code",
                detail="Diagnosis code is not a valid ICD-10-CM format.",
                remediation=(
                    "Provide a valid ICD-10-CM code matching pattern "
                    r"^[A-Z][0-9][A-Z0-9](\.[A-Z0-9]{1,4})?$ (e.g., M17.11 or U07.1)."
                ),
            )
        )

    # 4. Clinical note length bound (D-10) — never echo clinical note text.
    if data.clinical_note is not None and len(data.clinical_note) > max_clinical_note_length:
        issues.append(
            ValidationIssue(
                code="CLINICAL_NOTE_TOO_LONG",
                pointer="/clinical_note",
                detail=(
                    f"Clinical note exceeds the maximum allowed length of "
                    f"{max_clinical_note_length} characters."
                ),
                remediation=(
                    f"Shorten clinical_note to {max_clinical_note_length} characters or fewer."
                ),
            )
        )

    # 5. Procedures array & per-procedure checks (D-02, D-10, D-12)
    if not data.procedures:
        issues.append(
            ValidationIssue(
                code="EMPTY_PROCEDURES",
                pointer="/procedures",
                detail="At least one procedure is required for a prior authorization request.",
                remediation=(
                    "Include one or more valid CPT or HCPCS procedures in the procedures array."
                ),
            )
        )
        return issues

    seen_codes: set[tuple[CodeSystem, str]] = set()
    for idx, proc in enumerate(data.procedures):
        line_num = idx + 1
        normalized_code = normalize_code(proc.procedure_code)

        if not code_validator.validate_procedure(proc.code_system, normalized_code):
            if proc.code_system is CodeSystem.CPT:
                remediation = (
                    "Provide a valid 5-digit CPT code (e.g., 99213) or Category II/III/PLA code "
                    "matching ^[0-9]{4}[FTU]$ (e.g., 0001F, 0123T)."
                )
            else:
                remediation = (
                    "Provide a valid HCPCS Level II code matching ^[A-V][0-9]{4}$ (e.g., J1745)."
                )
            issues.append(
                ValidationIssue(
                    code="INVALID_PROCEDURE_CODE",
                    pointer=f"/procedures/{idx}/procedure_code",
                    detail=(
                        f"Procedure line {line_num} does not have a valid "
                        f"{proc.code_system.value} code format."
                    ),
                    remediation=remediation,
                )
            )

        code_key = (proc.code_system, normalized_code)
        if normalized_code and code_key in seen_codes:
            issues.append(
                ValidationIssue(
                    code="DUPLICATE_PROCEDURE_CODE",
                    pointer=f"/procedures/{idx}/procedure_code",
                    detail=(
                        f"Procedure line {line_num} duplicates a {proc.code_system.value} "
                        "procedure code already included in this request."
                    ),
                    remediation=(
                        "Remove the duplicate procedure line or combine the requested units "
                        "onto a single procedure line."
                    ),
                )
            )
        elif normalized_code:
            seen_codes.add(code_key)

        if proc.units < 1:
            issues.append(
                ValidationIssue(
                    code="INVALID_UNITS",
                    pointer=f"/procedures/{idx}/units",
                    detail=(
                        f"Procedure line {line_num} requests {proc.units} units, "
                        "which must be at least 1."
                    ),
                    remediation=(
                        f"Provide a positive integer unit count between 1 and {hard_units_cap}."
                    ),
                )
            )
        elif proc.units > hard_units_cap:
            issues.append(
                ValidationIssue(
                    code="UNITS_EXCEED_HARD_LIMIT",
                    pointer=f"/procedures/{idx}/units",
                    detail=(
                        f"Procedure line {line_num} requests {proc.units} units, exceeding "
                        f"the hard maximum of {hard_units_cap} units."
                    ),
                    remediation=f"Reduce units to {hard_units_cap} or fewer.",
                )
            )
        elif proc.units > high_units_threshold:
            has_justification = bool(
                proc.high_units_justification and proc.high_units_justification.strip()
            )
            if not (proc.confirm_high_units and has_justification):
                issues.append(
                    ValidationIssue(
                        code="UNITS_EXCEED_THRESHOLD",
                        pointer=f"/procedures/{idx}/units",
                        detail=(
                            f"Procedure line {line_num} requests {proc.units} units, exceeding "
                            f"the standard {high_units_threshold}-unit typo threshold without "
                            "explicit confirmation and clinical justification."
                        ),
                        remediation=(
                            f"Correct units to {high_units_threshold} or fewer, or set "
                            "confirm_high_units=true with a non-empty high_units_justification "
                            "if clinically intended."
                        ),
                    )
                )

        if (
            proc.high_units_justification is not None
            and len(proc.high_units_justification) > max_high_units_justification_length
        ):
            issues.append(
                ValidationIssue(
                    code="HIGH_UNITS_JUSTIFICATION_TOO_LONG",
                    pointer=f"/procedures/{idx}/high_units_justification",
                    detail=(
                        f"Procedure line {line_num} high_units_justification exceeds the maximum "
                        f"allowed length of {max_high_units_justification_length} characters."
                    ),
                    remediation=(
                        f"Shorten high_units_justification to "
                        f"{max_high_units_justification_length} characters or fewer."
                    ),
                )
            )

    return issues


def validate_decision(
    expected_procedure_ids: set[UUID],
    decisions: Sequence[ProcedureDecisionInput],
) -> list[ValidationIssue]:
    """Validate an atomic whole-request clinical decision payload without short-circuiting.

    Ensures every procedure on the request is decided exactly once as 'approved' or 'denied',
    denied procedures carry a non-blank denial_reason, and approved procedures carry neither
    denial_reason nor denial_reason_code.
    """
    issues: list[ValidationIssue] = []
    seen_ids: set[UUID] = set()

    for idx, item in enumerate(decisions):
        if item.procedure_id not in expected_procedure_ids:
            issues.append(
                ValidationIssue(
                    code="UNKNOWN_PROCEDURE_ID",
                    pointer=f"/procedures/{idx}/procedure_id",
                    detail=(
                        f"Procedure ID {item.procedure_id} does not belong to this "
                        "prior authorization request."
                    ),
                    remediation=(
                        "Submit decisions only for procedure IDs belonging to this request."
                    ),
                )
            )

        if item.procedure_id in seen_ids:
            issues.append(
                ValidationIssue(
                    code="DUPLICATE_PROCEDURE_DECISION",
                    pointer=f"/procedures/{idx}/procedure_id",
                    detail=(
                        f"Procedure ID {item.procedure_id} appears more than once in the "
                        "decision payload."
                    ),
                    remediation="Include exactly one decision entry per procedure on the request.",
                )
            )
        else:
            seen_ids.add(item.procedure_id)

        if item.decision not in (ProcedureDecision.APPROVED, ProcedureDecision.DENIED):
            issues.append(
                ValidationIssue(
                    code="INVALID_PROCEDURE_DECISION",
                    pointer=f"/procedures/{idx}/decision",
                    detail=(
                        f"Procedure decision must be 'approved' or 'denied' "
                        f"(got '{item.decision.value}')."
                    ),
                    remediation=(
                        "Set decision to either 'approved' or 'denied' for every procedure."
                    ),
                )
            )
        elif item.decision is ProcedureDecision.DENIED:
            if item.denial_reason is None or not item.denial_reason.strip():
                issues.append(
                    ValidationIssue(
                        code="DENIAL_REASON_REQUIRED",
                        pointer=f"/procedures/{idx}/denial_reason",
                        detail=(
                            "A non-empty denial_reason is required whenever a procedure is denied."
                        ),
                        remediation="Provide a clear clinical or administrative denial_reason.",
                    )
                )
        elif item.decision is ProcedureDecision.APPROVED:
            if item.denial_reason is not None:
                issues.append(
                    ValidationIssue(
                        code="UNEXPECTED_DENIAL_REASON",
                        pointer=f"/procedures/{idx}/denial_reason",
                        detail="An approved procedure must not include a denial_reason.",
                        remediation=(
                            "Omit denial_reason (or set it to null) when approving a procedure."
                        ),
                    )
                )
            if item.denial_reason_code is not None:
                issues.append(
                    ValidationIssue(
                        code="UNEXPECTED_DENIAL_REASON",
                        pointer=f"/procedures/{idx}/denial_reason_code",
                        detail="An approved procedure must not include a denial_reason_code.",
                        remediation=(
                            "Omit denial_reason_code (or set it to null) "
                            "when approving a procedure."
                        ),
                    )
                )

    for missing_id in sorted(expected_procedure_ids - seen_ids, key=str):
        issues.append(
            ValidationIssue(
                code="MISSING_PROCEDURE_DECISION",
                pointer="/procedures",
                detail=(
                    f"Missing decision for procedure ID {missing_id}; "
                    "all procedures must be decided together."
                ),
                remediation=(
                    "Provide an 'approved' or 'denied' decision for every procedure on the "
                    "request in a single submission."
                ),
            )
        )

    return issues


def recheck_approval_preconditions(
    *,
    planned_date_of_service: date,
    submission_timezone: str,
    coverage_policies: Sequence[CoveragePolicySnapshot],
    clock: Clock,
) -> list[ValidationIssue]:
    """Re-check, at decision time, the submission facts that can change while a request waits.

    Coverage and the date of service were valid when the office submitted, but a request can
    sit in the queue while coverage is terminated or the date of service goes by. Approving
    then would authorize an uncovered service, or a procedure that already happened without the
    retro review it needs. Returns every issue found (empty list = approval may proceed).
    Denials are not blocked: denying is always a safe outcome.
    """
    issues: list[ValidationIssue] = []
    tz = resolve_timezone(submission_timezone)
    today_local = local_today(clock, tz)
    if planned_date_of_service < today_local:
        issues.append(
            ValidationIssue(
                code="DOS_PASSED_BEFORE_DECISION",
                pointer="/procedures",
                detail=(
                    f"The planned date of service ({planned_date_of_service.isoformat()}) passed "
                    f"while the request was pending (today is {today_local.isoformat()} in "
                    f"{tz.key}); it can no longer be approved prospectively."
                ),
                remediation=(
                    "Deny with a reason directing the office to retrospective review, or "
                    "escalate to UM operations."
                ),
            )
        )
    if find_active_coverage_policy(coverage_policies, planned_date_of_service) is None:
        issues.append(
            ValidationIssue(
                code="COVERAGE_INACTIVE_AT_DECISION",
                pointer="/procedures",
                detail=(
                    "The member no longer has active coverage on the planned date of service; "
                    "coverage changed after the request was submitted."
                ),
                remediation="Deny with a coverage reason; approvals require active coverage.",
            )
        )
    return issues
