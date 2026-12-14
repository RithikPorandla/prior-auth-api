"""Prior authorization submission service: race-safe idempotency, HIPAA Gate 2, Gate 3 & ACID TX."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import NoReturn
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.errors import (
    AuthorizationError,
    ConflictError,
    ProblemErrorItem,
    ValidationProblemError,
)
from app.auth.context import ActorContext
from app.config import get_settings
from app.db.models import PriorAuthProcedure, PriorAuthRequest, SubmissionAttempt
from app.domain.clock import Clock, SystemClock, local_today, resolve_timezone
from app.domain.codes import CodeValidator, RegexCodeValidator, normalize_code
from app.domain.enums import (
    AuditAction,
    CodeSystem,
    CoverageStatus,
    ProcedureDecision,
    RequestStatus,
    SubmissionOutcome,
)
from app.domain.validation import (
    CoveragePolicySnapshot,
    ProcedureInput,
    SubmissionValidationInput,
    ValidationIssue,
    find_active_coverage_policy,
    validate_submission,
)
from app.logging import get_logger
from app.policies.authorization import assert_provider_practice_access, require_permission
from app.policies.permissions import Permission
from app.repositories.directory_repo import DirectoryRepository
from app.repositories.request_repo import DuplicateProcedureRow, RequestRepository
from app.repositories.support_repo import SupportRepository
from app.services.audit_service import AuditService

logger = get_logger(__name__)

_PG_UNIQUE_VIOLATION = "23505"


@dataclass(frozen=True, slots=True)
class SubmitProcedureCommand:
    """Service-layer input for a single requested CPT/HCPCS procedure line."""

    code_system: CodeSystem
    procedure_code: str
    units: int
    confirm_high_units: bool = False
    high_units_justification: str | None = None


@dataclass(frozen=True, slots=True)
class SubmitRequestCommand:
    """Service-layer input for creating a prior authorization request (no FastAPI coupling)."""

    member_id: UUID
    diagnosis_code: str
    planned_date_of_service: date
    procedures: tuple[SubmitProcedureCommand, ...]
    practice_id: UUID | None = None
    service_timezone: str | None = None
    clinical_note: str | None = None
    distinct_order_reason: str | None = None


@dataclass(frozen=True, slots=True)
class SubmissionResult:
    """Result returned by SubmissionService.submit_request indicating creation vs. replay."""

    request: PriorAuthRequest
    replayed: bool = False


def compute_submission_hash(practice_id: UUID, command: SubmitRequestCommand) -> str:
    """Compute canonical SHA-256 hash of a submission payload for Idempotency-Key verification."""
    canonical = {
        "practice_id": str(practice_id),
        "member_id": str(command.member_id),
        "diagnosis_code": normalize_code(command.diagnosis_code),
        "planned_date_of_service": command.planned_date_of_service.isoformat(),
        "service_timezone": command.service_timezone,
        "clinical_note": command.clinical_note,
        "distinct_order_reason": command.distinct_order_reason,
        "procedures": [
            {
                "code_system": proc.code_system.value,
                "procedure_code": normalize_code(proc.procedure_code),
                "units": proc.units,
                "confirm_high_units": proc.confirm_high_units,
                "high_units_justification": proc.high_units_justification,
            }
            for proc in command.procedures
        ],
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _is_unique_violation(exc: IntegrityError) -> bool:
    """Return True if an IntegrityError originated from PostgreSQL SQLSTATE 23505."""
    orig = exc.orig
    if orig is None:
        return False
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate == _PG_UNIQUE_VIOLATION


def record_malformed_or_schema_failure(
    session: Session,
    *,
    correlation_id: str,
    http_status: int,
    outcome: SubmissionOutcome,
    error_summary: Sequence[Mapping[str, str]] = (),
    practice_id: UUID | None = None,
    actor_user_id: UUID | None = None,
    idempotency_key: str | None = None,
    member_id_attempted: UUID | None = None,
    planned_date_of_service: date | None = None,
    clock: Clock | None = None,
) -> SubmissionAttempt:
    """Record a zero-PHI Gate-1 (400/422) submission_attempts row (the caller commits it).

    Verifies optional FK references (`practice_id`, `actor_user_id`) before inserting so
    malformed payloads with nonexistent IDs never trigger ForeignKeyViolation inside
    FastAPI exception handlers.
    """
    active_clock: Clock = clock or SystemClock()
    directory_repo = DirectoryRepository(session)
    support_repo = SupportRepository(session)

    safe_practice_id: UUID | None = None
    if practice_id is not None and directory_repo.get_practice_by_id(practice_id) is not None:
        safe_practice_id = practice_id

    safe_actor_user_id: UUID | None = None
    if actor_user_id is not None and directory_repo.get_user_by_id(actor_user_id) is not None:
        safe_actor_user_id = actor_user_id

    attempt = support_repo.record_submission_attempt(
        correlation_id=correlation_id,
        practice_id=safe_practice_id,
        actor_user_id=safe_actor_user_id,
        idempotency_key=idempotency_key,
        member_id_attempted=member_id_attempted,
        planned_date_of_service=planned_date_of_service,
        outcome=outcome,
        http_status=http_status,
        error_summary=error_summary,
        created_at=active_clock.now_utc(),
    )
    logger.info(
        "submission.rejected_gate1",
        correlation_id=correlation_id,
        practice_id=str(safe_practice_id) if safe_practice_id else None,
        actor_user_id=str(safe_actor_user_id) if safe_actor_user_id else None,
        status_code=http_status,
        outcome=outcome.value,
        error_codes=[item["code"] for item in attempt.error_summary if "code" in item],
    )
    return attempt


class SubmissionService:
    """Handles Provider Office prior authorization submissions end-to-end."""

    def __init__(
        self,
        session: Session,
        *,
        clock: Clock | None = None,
        code_validator: CodeValidator | None = None,
        high_units_threshold: int | None = None,
        hard_units_cap: int | None = None,
        idempotency_ttl_hours: int | None = None,
    ) -> None:
        settings = get_settings()
        self._session = session
        self._clock: Clock = clock or SystemClock()
        self._code_validator: CodeValidator = code_validator or RegexCodeValidator()
        self._high_units_threshold = (
            high_units_threshold
            if high_units_threshold is not None
            else settings.high_units_threshold
        )
        self._hard_units_cap = (
            hard_units_cap if hard_units_cap is not None else settings.hard_units_cap
        )
        self._idempotency_ttl_hours = (
            idempotency_ttl_hours
            if idempotency_ttl_hours is not None
            else settings.idempotency_ttl_hours
        )
        self._directory_repo = DirectoryRepository(session)
        self._request_repo = RequestRepository(session)
        self._support_repo = SupportRepository(session)
        self._audit_service = AuditService(session, clock=self._clock)

    def record_malformed_or_schema_failure(
        self,
        *,
        correlation_id: str,
        http_status: int,
        outcome: SubmissionOutcome,
        error_summary: Sequence[Mapping[str, str]] = (),
        practice_id: UUID | None = None,
        actor_user_id: UUID | None = None,
        idempotency_key: str | None = None,
        member_id_attempted: UUID | None = None,
        planned_date_of_service: date | None = None,
    ) -> SubmissionAttempt:
        """Instance wrapper for persisting Gate-1 (400/422) submission_attempts records."""
        return record_malformed_or_schema_failure(
            self._session,
            correlation_id=correlation_id,
            http_status=http_status,
            outcome=outcome,
            error_summary=error_summary,
            practice_id=practice_id,
            actor_user_id=actor_user_id,
            idempotency_key=idempotency_key,
            member_id_attempted=member_id_attempted,
            planned_date_of_service=planned_date_of_service,
            clock=self._clock,
        )

    def submit_request(
        self,
        actor: ActorContext,
        command: SubmitRequestCommand,
        *,
        idempotency_key: str | None = None,
    ) -> SubmissionResult:
        """Validate and submit a prior authorization request across Gate 2, Gate 3 & ACID TX."""
        require_permission(actor, Permission.SUBMIT_REQUEST)
        now = self._clock.now_utc()
        normalized_key = (
            idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        )

        # ------------------------------------------------------------------
        # Step 1: Resolve & authorize target practice_id (fail closed 403)
        # ------------------------------------------------------------------
        practice_id = self._resolve_and_authorize_practice(
            actor=actor,
            command=command,
            normalized_key=normalized_key,
            now=now,
        )
        practice = self._directory_repo.get_practice_by_id(practice_id)
        if practice is None or not practice.is_active:
            self._record_authz_rejection(
                actor=actor,
                practice_id=practice.id if practice is not None else None,
                command=command,
                normalized_key=normalized_key,
                error_code="PRACTICE_ACCESS_DENIED",
                pointer="/practice_id",
                entity_type="practice",
                entity_id=practice_id,
                reason_code="practice_inactive_or_missing",
                now=now,
            )
            raise AuthorizationError(
                "Target practice is inactive or unavailable.",
                code="PRACTICE_ACCESS_DENIED",
            )

        # ------------------------------------------------------------------
        # Step 2: Idempotency-Key fast-path check (D-07)
        # ------------------------------------------------------------------
        request_hash: str | None = None
        if normalized_key is not None:
            request_hash = compute_submission_hash(practice_id, command)
            replay_result = self._check_existing_idempotency_key(
                actor=actor,
                practice_id=practice_id,
                command=command,
                normalized_key=normalized_key,
                request_hash=request_hash,
                now=now,
            )
            if replay_result is not None:
                return replay_result

        # ------------------------------------------------------------------
        # Step 3: Gate 2 — HIPAA Anti-Enumeration Linkage Check (D-06, D-08)
        # Strictly BEFORE reading coverage_policies!
        # ------------------------------------------------------------------
        practice_tz = resolve_timezone(practice.timezone)
        submission_local_date = local_today(self._clock, practice_tz)
        has_link = self._directory_repo.has_active_patient_practice_link(
            member_id=command.member_id,
            practice_id=practice_id,
            as_of_date=submission_local_date,
        )
        if not has_link:
            self._record_authz_rejection(
                actor=actor,
                practice_id=practice_id,
                command=command,
                normalized_key=normalized_key,
                error_code="PATIENT_NOT_LINKED_TO_PRACTICE",
                pointer="/member_id",
                entity_type="member",
                entity_id=command.member_id,
                reason_code="patient_not_linked_to_practice",
                now=now,
                extra_metadata={"practice_id": str(practice_id)},
            )
            raise AuthorizationError(
                "Member is not actively linked to this practice.",
                code="PATIENT_NOT_LINKED_TO_PRACTICE",
            )

        # ------------------------------------------------------------------
        # Step 4: Gate 3 — Full Non-Short-Circuiting Domain Validation
        # ------------------------------------------------------------------
        policy_rows = self._directory_repo.list_coverage_policies_for_member(command.member_id)
        policy_snapshots = [
            CoveragePolicySnapshot(
                id=policy.id,
                status=CoverageStatus(policy.status),
                effective_from=policy.effective_from,
                effective_to=policy.effective_to,
            )
            for policy in policy_rows
        ]
        validation_input = SubmissionValidationInput(
            practice_timezone=practice.timezone,
            planned_date_of_service=command.planned_date_of_service,
            diagnosis_code=command.diagnosis_code,
            procedures=[
                ProcedureInput(
                    code_system=proc.code_system,
                    procedure_code=proc.procedure_code,
                    units=proc.units,
                    confirm_high_units=proc.confirm_high_units,
                    high_units_justification=proc.high_units_justification,
                )
                for proc in command.procedures
            ],
            coverage_policies=policy_snapshots,
            service_timezone=command.service_timezone,
            clinical_note=command.clinical_note,
            practice_additional_service_timezones=tuple(practice.additional_service_timezones),
        )
        issues = validate_submission(
            validation_input,
            clock=self._clock,
            code_validator=self._code_validator,
            high_units_threshold=self._high_units_threshold,
            hard_units_cap=self._hard_units_cap,
        )
        if issues:
            err = ValidationProblemError.from_issues(issues)
            self._support_repo.record_submission_attempt(
                correlation_id=actor.correlation_id,
                practice_id=practice_id,
                actor_user_id=actor.user_id,
                idempotency_key=normalized_key,
                member_id_attempted=command.member_id,
                planned_date_of_service=command.planned_date_of_service,
                outcome=SubmissionOutcome.REJECTED_VALIDATION,
                http_status=422,
                error_summary=err.sanitized_error_summary(),
                created_at=now,
            )
            logger.info(
                "submission.rejected_validation",
                correlation_id=actor.correlation_id,
                practice_id=str(practice_id),
                actor_user_id=str(actor.user_id),
                actor_role=actor.role.value,
                status_code=422,
                outcome=SubmissionOutcome.REJECTED_VALIDATION.value,
                error_codes=[issue.code for issue in issues],
            )
            raise err

        # ------------------------------------------------------------------
        # Step 5: Happy Path — Single ACID TX + Race-Safe Idempotency Insert
        # ------------------------------------------------------------------
        active_policy = find_active_coverage_policy(
            policy_snapshots,
            command.planned_date_of_service,
        )
        if active_policy is None:  # pragma: no cover - invariant guaranteed by validate_submission
            raise RuntimeError("Active coverage policy missing after passing validation.")

        effective_tz = resolve_timezone(practice.timezone, command.service_timezone)
        effective_local_date = local_today(self._clock, effective_tz)

        # ------------------------------------------------------------------
        # Step 5a: Duplicate guard (default on; works with or without Idempotency-Key)
        # ------------------------------------------------------------------
        self._request_repo.lock_submission_slot(
            practice_id=practice_id,
            member_id=command.member_id,
            planned_date_of_service=command.planned_date_of_service,
        )
        if normalized_key is not None and request_hash is not None:
            # A same-key retry may have committed while we waited for the slot lock: replay it
            # rather than report the winner as a duplicate of itself.
            replay_result = self._check_existing_idempotency_key(
                actor=actor,
                practice_id=practice_id,
                command=command,
                normalized_key=normalized_key,
                request_hash=request_hash,
                now=now,
            )
            if replay_result is not None:
                return replay_result
        duplicates = self._request_repo.find_duplicate_procedures(
            practice_id=practice_id,
            member_id=command.member_id,
            planned_date_of_service=command.planned_date_of_service,
            procedures=[
                (proc.code_system.value, normalize_code(proc.procedure_code))
                for proc in command.procedures
            ],
        )
        if duplicates and command.distinct_order_reason is None:
            self._reject_duplicate(
                actor=actor,
                practice_id=practice_id,
                command=command,
                normalized_key=normalized_key,
                duplicates=duplicates,
                now=now,
            )

        # The inserts run in a SAVEPOINT so that losing an Idempotency-Key race (another
        # transaction committed the same key first) undoes only this attempt's rows; the outer
        # transaction stays usable to look up and replay the winner. The handler commits.
        try:
            with self._session.begin_nested():
                created_request = self._insert_request(
                    actor=actor,
                    command=command,
                    practice_id=practice_id,
                    coverage_policy_id=active_policy.id,
                    effective_tz_key=effective_tz.key,
                    effective_local_year=effective_local_date.year,
                    normalized_key=normalized_key,
                    request_hash=request_hash,
                    duplicate_request_ids=sorted({str(dup.request_id) for dup in duplicates}),
                    now=now,
                )
        except IntegrityError as exc:
            if (
                normalized_key is not None
                and request_hash is not None
                and _is_unique_violation(exc)
            ):
                recovered = self._check_existing_idempotency_key(
                    actor=actor,
                    practice_id=practice_id,
                    command=command,
                    normalized_key=normalized_key,
                    request_hash=request_hash,
                    now=now,
                )
                if recovered is not None:
                    return recovered
            raise

        logger.info(
            "submission.accepted",
            correlation_id=actor.correlation_id,
            request_id=str(created_request.id),
            practice_id=str(practice_id),
            actor_user_id=str(actor.user_id),
            actor_role=actor.role.value,
            status_code=201,
            outcome=SubmissionOutcome.ACCEPTED.value,
        )
        return SubmissionResult(request=created_request, replayed=False)

    def _insert_request(
        self,
        *,
        actor: ActorContext,
        command: SubmitRequestCommand,
        practice_id: UUID,
        coverage_policy_id: UUID,
        effective_tz_key: str,
        effective_local_year: int,
        normalized_key: str | None,
        request_hash: str | None,
        duplicate_request_ids: list[str],
        now: datetime,
    ) -> PriorAuthRequest:
        """Insert the request, its procedures, audit event, attempt row and idempotency key."""
        request_number = self._request_repo.next_request_number(year=effective_local_year)
        pa_request = PriorAuthRequest(
            request_number=request_number,
            member_id=command.member_id,
            practice_id=practice_id,
            coverage_policy_id=coverage_policy_id,
            submitted_by_user_id=actor.user_id,
            diagnosis_code=normalize_code(command.diagnosis_code),
            planned_date_of_service=command.planned_date_of_service,
            submission_timezone=effective_tz_key,
            clinical_note=command.clinical_note,
            distinct_order_reason=command.distinct_order_reason,
            status=RequestStatus.SUBMITTED.value,
            version=1,
            created_at=now,
            updated_at=now,
        )
        procedure_models = [
            PriorAuthProcedure(
                line_number=idx + 1,
                code_system=proc.code_system.value,
                procedure_code=normalize_code(proc.procedure_code),
                units=proc.units,
                high_units_flagged=proc.units > self._high_units_threshold,
                high_units_justification=(
                    proc.high_units_justification.strip() or None
                    if proc.high_units_justification is not None
                    else None
                ),
                decision=ProcedureDecision.PENDING.value,
            )
            for idx, proc in enumerate(command.procedures)
        ]
        created_request = self._request_repo.create_request(pa_request, procedure_models)

        self._audit_service.record_lifecycle_event(
            actor=actor,
            action=AuditAction.REQUEST_SUBMITTED,
            request_id=created_request.id,
            previous_state=None,
            new_state={
                "status": RequestStatus.SUBMITTED.value,
                "procedure_count": len(procedure_models),
                "high_units_flagged_count": sum(
                    1 for proc in procedure_models if proc.high_units_flagged
                ),
                "version": created_request.version,
            },
            event_metadata={
                "practice_id": str(practice_id),
                "coverage_policy_id": str(coverage_policy_id),
                "submission_timezone": effective_tz_key,
                # The reason text may be clinical, so only the fact of the override is audited.
                "distinct_order_override": command.distinct_order_reason is not None,
                "duplicate_of_request_ids": duplicate_request_ids,
            },
            occurred_at=now,
        )
        self._support_repo.record_submission_attempt(
            correlation_id=actor.correlation_id,
            practice_id=practice_id,
            actor_user_id=actor.user_id,
            idempotency_key=normalized_key,
            member_id_attempted=command.member_id,
            planned_date_of_service=command.planned_date_of_service,
            outcome=SubmissionOutcome.ACCEPTED,
            http_status=201,
            created_request_id=created_request.id,
            error_summary=[],
            created_at=now,
        )
        if normalized_key is not None and request_hash is not None:
            self._support_repo.insert_idempotency_key(
                practice_id=practice_id,
                key=normalized_key,
                request_hash=request_hash,
                created_request_id=created_request.id,
                created_at=now,
                expires_at=now + timedelta(hours=self._idempotency_ttl_hours),
            )

        return created_request

    def _resolve_and_authorize_practice(
        self,
        *,
        actor: ActorContext,
        command: SubmitRequestCommand,
        normalized_key: str | None,
        now: datetime,
    ) -> UUID:
        """Resolve explicit or single-practice default practice_id, failing closed on 403/422."""
        if command.practice_id is not None:
            try:
                assert_provider_practice_access(
                    actor,
                    command.practice_id,
                    required_permission=Permission.SUBMIT_REQUEST,
                )
            except AuthorizationError:
                existing_practice = self._directory_repo.get_practice_by_id(command.practice_id)
                self._record_authz_rejection(
                    actor=actor,
                    practice_id=existing_practice.id if existing_practice is not None else None,
                    command=command,
                    normalized_key=normalized_key,
                    error_code="PRACTICE_ACCESS_DENIED",
                    pointer="/practice_id",
                    entity_type="practice",
                    entity_id=command.practice_id,
                    reason_code="practice_access_denied",
                    now=now,
                )
                raise
            return command.practice_id

        if len(actor.active_practice_ids) == 1:
            return next(iter(actor.active_practice_ids))

        if not actor.active_practice_ids:
            self._record_authz_rejection(
                actor=actor,
                practice_id=None,
                command=command,
                normalized_key=normalized_key,
                error_code="PRACTICE_ACCESS_DENIED",
                pointer="/practice_id",
                entity_type="user",
                entity_id=actor.user_id,
                reason_code="no_active_practice_link",
                now=now,
            )
            raise AuthorizationError(
                "Caller is not actively linked to any practice.",
                code="PRACTICE_ACCESS_DENIED",
            )

        issue = ValidationIssue(
            code="PRACTICE_ID_REQUIRED",
            pointer="/practice_id",
            detail="Caller is linked to multiple practices; practice_id must be specified.",
            remediation="Provide an explicit practice_id matching one of your active practices.",
        )
        err = ValidationProblemError.from_issues([issue])
        self._support_repo.record_submission_attempt(
            correlation_id=actor.correlation_id,
            practice_id=None,
            actor_user_id=actor.user_id,
            idempotency_key=normalized_key,
            member_id_attempted=command.member_id,
            planned_date_of_service=command.planned_date_of_service,
            outcome=SubmissionOutcome.REJECTED_VALIDATION,
            http_status=422,
            error_summary=err.sanitized_error_summary(),
            created_at=now,
        )
        raise err

    def _check_existing_idempotency_key(
        self,
        *,
        actor: ActorContext,
        practice_id: UUID,
        command: SubmitRequestCommand,
        normalized_key: str,
        request_hash: str,
        now: datetime,
    ) -> SubmissionResult | None:
        """Replay existing 201 request on hash match or persist rejected_conflict and raise 409."""
        existing = self._support_repo.get_idempotency_key(
            practice_id=practice_id,
            key=normalized_key,
            now=now,
        )
        if existing is None:
            return None

        if existing.request_hash == request_hash:
            existing_req = self._request_repo.get_by_id(existing.created_request_id)
            if existing_req is None:  # pragma: no cover - ON DELETE RESTRICT protects FK
                raise RuntimeError("Idempotency key points to missing prior authorization request.")
            logger.info(
                "submission.idempotent_replay",
                correlation_id=actor.correlation_id,
                request_id=str(existing_req.id),
                practice_id=str(practice_id),
                actor_user_id=str(actor.user_id),
                actor_role=actor.role.value,
                status_code=201,
                outcome="replayed",
            )
            return SubmissionResult(request=existing_req, replayed=True)

        conflict_error = ConflictError(
            "Idempotency-Key was previously used with a different request payload.",
            code="IDEMPOTENCY_KEY_PAYLOAD_MISMATCH",
            errors=[
                ProblemErrorItem(
                    code="IDEMPOTENCY_KEY_PAYLOAD_MISMATCH",
                    pointer="",
                    detail=(
                        "This Idempotency-Key already completed for a different submission payload."
                    ),
                    remediation=(
                        "Generate a new Idempotency-Key for a distinct request or resend "
                        "the exact original payload."
                    ),
                )
            ],
        )
        self._support_repo.record_submission_attempt(
            correlation_id=actor.correlation_id,
            practice_id=practice_id,
            actor_user_id=actor.user_id,
            idempotency_key=normalized_key,
            member_id_attempted=command.member_id,
            planned_date_of_service=command.planned_date_of_service,
            outcome=SubmissionOutcome.REJECTED_CONFLICT,
            http_status=409,
            error_summary=conflict_error.sanitized_error_summary(),
            created_at=now,
        )
        logger.warning(
            "submission.idempotency_mismatch",
            correlation_id=actor.correlation_id,
            practice_id=str(practice_id),
            actor_user_id=str(actor.user_id),
            actor_role=actor.role.value,
            status_code=409,
            outcome=SubmissionOutcome.REJECTED_CONFLICT.value,
            error_codes=["IDEMPOTENCY_KEY_PAYLOAD_MISMATCH"],
        )
        raise conflict_error

    def _reject_duplicate(
        self,
        *,
        actor: ActorContext,
        practice_id: UUID,
        command: SubmitRequestCommand,
        normalized_key: str | None,
        duplicates: Sequence[DuplicateProcedureRow],
        now: datetime,
    ) -> NoReturn:
        """Record a rejected_conflict attempt and raise 409 DUPLICATE_REQUEST."""
        line_by_code = {
            (proc.code_system.value, normalize_code(proc.procedure_code)): idx
            for idx, proc in enumerate(command.procedures)
        }
        items = [
            ProblemErrorItem(
                code="DUPLICATE_REQUEST",
                pointer=f"/procedures/{line_by_code[(dup.code_system, dup.procedure_code)]}",
                detail=(
                    f"{dup.code_system} {dup.procedure_code} for this member on "
                    f"{command.planned_date_of_service.isoformat()} is already on request "
                    f"{dup.request_number} (id {dup.request_id}, status {dup.status})."
                ),
                remediation=(
                    "If this is a retry, use the existing request. If it is a genuinely separate "
                    "order, resubmit with distinct_order_reason explaining why."
                ),
            )
            for dup in duplicates
        ]
        conflict_error = ConflictError(
            "This practice already has a request for the same member, date of service and "
            "procedure.",
            code="DUPLICATE_REQUEST",
            errors=items,
        )
        self._support_repo.record_submission_attempt(
            correlation_id=actor.correlation_id,
            practice_id=practice_id,
            actor_user_id=actor.user_id,
            idempotency_key=normalized_key,
            member_id_attempted=command.member_id,
            planned_date_of_service=command.planned_date_of_service,
            outcome=SubmissionOutcome.REJECTED_CONFLICT,
            http_status=409,
            error_summary=conflict_error.sanitized_error_summary(),
            created_at=now,
        )
        logger.warning(
            "submission.rejected_duplicate",
            correlation_id=actor.correlation_id,
            practice_id=str(practice_id),
            actor_user_id=str(actor.user_id),
            actor_role=actor.role.value,
            status_code=409,
            outcome=SubmissionOutcome.REJECTED_CONFLICT.value,
            error_codes=["DUPLICATE_REQUEST"],
        )
        raise conflict_error

    def _record_authz_rejection(
        self,
        *,
        actor: ActorContext,
        practice_id: UUID | None,
        command: SubmitRequestCommand,
        normalized_key: str | None,
        error_code: str,
        pointer: str,
        entity_type: str,
        entity_id: UUID | None,
        reason_code: str,
        now: datetime,
        extra_metadata: dict[str, str] | None = None,
    ) -> None:
        """Record submission_attempts (rejected_authz) + authz.denied audit before a 403."""
        self._support_repo.record_submission_attempt(
            correlation_id=actor.correlation_id,
            practice_id=practice_id,
            actor_user_id=actor.user_id,
            idempotency_key=normalized_key,
            member_id_attempted=command.member_id,
            planned_date_of_service=command.planned_date_of_service,
            outcome=SubmissionOutcome.REJECTED_AUTHZ,
            http_status=403,
            error_summary=[{"code": error_code, "pointer": pointer}],
            created_at=now,
        )
        self._audit_service.record_authz_denied(
            actor=actor,
            entity_type=entity_type,
            entity_id=entity_id,
            reason_code=reason_code,
            extra_metadata=extra_metadata,
            occurred_at=now,
        )
        logger.warning(
            "submission.rejected_authz",
            correlation_id=actor.correlation_id,
            practice_id=str(practice_id) if practice_id else None,
            actor_user_id=str(actor.user_id),
            actor_role=actor.role.value,
            status_code=403,
            outcome=SubmissionOutcome.REJECTED_AUTHZ.value,
            error_codes=[error_code],
        )
