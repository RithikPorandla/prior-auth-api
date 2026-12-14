"""Prior authorization request repository with scoped queries, SKIP LOCKED claims, and workload."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import ColumnElement, and_, exists, func, literal, or_, select, text, tuple_
from sqlalchemy.orm import Session, selectinload

from app.db.models import (
    PA_REQUEST_NUMBER_SEQ,
    ClinicianPatientRelationship,
    PriorAuthProcedure,
    PriorAuthRequest,
    User,
)
from app.domain.enums import RequestStatus, Role


@dataclass(frozen=True, slots=True)
class ReviewerQueueRow:
    """Strictly non-clinical summary projection for the unassigned reviewer queue (D-09)."""

    request_id: UUID
    request_number: str
    planned_date_of_service: date
    created_at: datetime
    procedure_count: int
    high_units_flagged: bool


@dataclass(frozen=True, slots=True)
class DuplicateProcedureRow:
    """An existing request line for the same practice, member, date of service and procedure."""

    request_id: UUID
    request_number: str
    status: str
    code_system: str
    procedure_code: str


@dataclass(frozen=True, slots=True)
class ReviewerWorkloadRow:
    """Per-reviewer open in_review workload aggregation row (Section 8.2)."""

    reviewer_id: UUID
    display_name: str
    clinical_credential: str | None
    open_request_count: int
    oldest_assigned_at: datetime | None


def _coi_exists_clause(reviewer_user_id: UUID) -> ColumnElement[bool]:
    """Return an EXISTS predicate matching any active or historical COI for reviewer_user_id."""
    return exists(
        select(literal(1)).where(
            ClinicianPatientRelationship.clinician_user_id == reviewer_user_id,
            ClinicianPatientRelationship.member_id == PriorAuthRequest.member_id,
        )
    )


class RequestRepository:
    """Persistence and concurrency-safe query operations for prior authorization requests."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def next_request_number(self, *, year: int) -> str:
        """Generate the next human-readable request number (PA-{year}-{seq:06d})."""
        seq_val = int(
            self._session.execute(select(PA_REQUEST_NUMBER_SEQ.next_value())).scalar_one()
        )
        return f"PA-{year}-{seq_val:06d}"

    def create_request(
        self,
        request: PriorAuthRequest,
        procedures: Sequence[PriorAuthProcedure],
    ) -> PriorAuthRequest:
        """Persist a new PriorAuthRequest and its child PriorAuthProcedure rows within active TX."""
        request.procedures = list(procedures)
        self._session.add(request)
        self._session.flush()
        return request

    def lock_submission_slot(
        self,
        *,
        practice_id: UUID,
        member_id: UUID,
        planned_date_of_service: date,
    ) -> None:
        """Serialize submissions for one (practice, member, date of service) until COMMIT.

        Two submissions for the same slot arriving together (a retry racing the original, a
        double click) would otherwise both pass the duplicate check before either commits.
        A transaction-scoped advisory lock makes the second wait and then see the first.
        """
        slot = f"pa-submission:{practice_id}:{member_id}:{planned_date_of_service.isoformat()}"
        self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:slot, 0))"),
            {"slot": slot},
        )

    def find_duplicate_procedures(
        self,
        *,
        practice_id: UUID,
        member_id: UUID,
        planned_date_of_service: date,
        procedures: Sequence[tuple[str, str]],
    ) -> list[DuplicateProcedureRow]:
        """Return existing lines (any status: open or decided) matching (code_system, code).

        Scoped to the submitting practice: reporting another practice's request for this
        patient would disclose care the office is not party to.
        """
        if not procedures:
            return []
        stmt = (
            select(
                PriorAuthRequest.id,
                PriorAuthRequest.request_number,
                PriorAuthRequest.status,
                PriorAuthProcedure.code_system,
                PriorAuthProcedure.procedure_code,
            )
            .join(PriorAuthProcedure, PriorAuthProcedure.request_id == PriorAuthRequest.id)
            .where(
                PriorAuthRequest.practice_id == practice_id,
                PriorAuthRequest.member_id == member_id,
                PriorAuthRequest.planned_date_of_service == planned_date_of_service,
                tuple_(PriorAuthProcedure.code_system, PriorAuthProcedure.procedure_code).in_(
                    list(procedures)
                ),
            )
            .order_by(PriorAuthRequest.created_at, PriorAuthProcedure.line_number)
        )
        return [
            DuplicateProcedureRow(
                request_id=row.id,
                request_number=row.request_number,
                status=row.status,
                code_system=row.code_system,
                procedure_code=row.procedure_code,
            )
            for row in self._session.execute(stmt)
        ]

    def get_by_id(self, request_id: UUID) -> PriorAuthRequest | None:
        """Load a prior authorization request by ID with eager procedures and coverage policy."""
        stmt = (
            select(PriorAuthRequest)
            .options(
                selectinload(PriorAuthRequest.procedures),
                selectinload(PriorAuthRequest.coverage_policy),
            )
            .where(PriorAuthRequest.id == request_id)
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def lock_request_for_update(self, request_id: UUID) -> PriorAuthRequest | None:
        """Acquire a PostgreSQL FOR UPDATE row lock to serialize concurrent mutations."""
        stmt = (
            select(PriorAuthRequest)
            .options(
                selectinload(PriorAuthRequest.procedures),
                selectinload(PriorAuthRequest.coverage_policy),
            )
            .where(PriorAuthRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def _paginated_query(
        self,
        conditions: Sequence[ColumnElement[bool]],
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[PriorAuthRequest], int]:
        """Run a deterministic paginated request list query and companion total count."""
        count_stmt = select(func.count(PriorAuthRequest.id)).where(*conditions)
        total = int(self._session.execute(count_stmt).scalar_one())

        if total == 0 or offset >= total:
            return [], total

        items_stmt = (
            select(PriorAuthRequest)
            .options(
                selectinload(PriorAuthRequest.procedures),
                selectinload(PriorAuthRequest.coverage_policy),
            )
            .where(*conditions)
            .order_by(PriorAuthRequest.created_at.desc(), PriorAuthRequest.id.desc())
            .limit(limit)
            .offset(offset)
        )
        items = list(self._session.execute(items_stmt).scalars().all())
        return items, total

    def list_for_member(
        self,
        *,
        member_id: UUID,
        status: RequestStatus | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PriorAuthRequest], int]:
        """List prior authorization requests scoped strictly to a single member."""
        conditions: list[ColumnElement[bool]] = [PriorAuthRequest.member_id == member_id]
        if status is not None:
            conditions.append(PriorAuthRequest.status == status.value)
        return self._paginated_query(conditions, limit=limit, offset=offset)

    def get_for_member(
        self,
        *,
        member_id: UUID,
        request_id: UUID,
    ) -> PriorAuthRequest | None:
        """Fetch a single request scoped strictly to member_id."""
        stmt = (
            select(PriorAuthRequest)
            .options(
                selectinload(PriorAuthRequest.procedures),
                selectinload(PriorAuthRequest.coverage_policy),
            )
            .where(
                PriorAuthRequest.id == request_id,
                PriorAuthRequest.member_id == member_id,
            )
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def list_for_practices(
        self,
        *,
        practice_ids: frozenset[UUID],
        status: RequestStatus | None = None,
        member_id: UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PriorAuthRequest], int]:
        """List prior authorization requests scoped strictly to a provider's active practices."""
        if not practice_ids:
            return [], 0

        conditions: list[ColumnElement[bool]] = [PriorAuthRequest.practice_id.in_(practice_ids)]
        if status is not None:
            conditions.append(PriorAuthRequest.status == status.value)
        if member_id is not None:
            conditions.append(PriorAuthRequest.member_id == member_id)
        return self._paginated_query(conditions, limit=limit, offset=offset)

    def get_for_practices(
        self,
        *,
        practice_ids: frozenset[UUID],
        request_id: UUID,
    ) -> PriorAuthRequest | None:
        """Fetch a single request scoped strictly to practice_ids."""
        if not practice_ids:
            return None

        stmt = (
            select(PriorAuthRequest)
            .options(
                selectinload(PriorAuthRequest.procedures),
                selectinload(PriorAuthRequest.coverage_policy),
            )
            .where(
                PriorAuthRequest.id == request_id,
                PriorAuthRequest.practice_id.in_(practice_ids),
            )
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def list_for_reviewer(
        self,
        *,
        reviewer_user_id: UUID,
        status: RequestStatus | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PriorAuthRequest], int]:
        """List requests assigned to or previously decided by reviewer_user_id, excluding COI."""
        conditions: list[ColumnElement[bool]] = [
            or_(
                PriorAuthRequest.assigned_reviewer_id == reviewer_user_id,
                PriorAuthRequest.decided_by_user_id == reviewer_user_id,
            ),
            PriorAuthRequest.submitted_by_user_id != reviewer_user_id,
            ~_coi_exists_clause(reviewer_user_id),
        ]
        if status is not None:
            conditions.append(PriorAuthRequest.status == status.value)
        return self._paginated_query(conditions, limit=limit, offset=offset)

    def list_all(
        self,
        *,
        status: RequestStatus | None = None,
        practice_id: UUID | None = None,
        member_id: UUID | None = None,
        assigned_reviewer_id: UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PriorAuthRequest], int]:
        """Unrestricted admin/auditor request listing with optional filters."""
        conditions: list[ColumnElement[bool]] = []
        if status is not None:
            conditions.append(PriorAuthRequest.status == status.value)
        if practice_id is not None:
            conditions.append(PriorAuthRequest.practice_id == practice_id)
        if member_id is not None:
            conditions.append(PriorAuthRequest.member_id == member_id)
        if assigned_reviewer_id is not None:
            conditions.append(PriorAuthRequest.assigned_reviewer_id == assigned_reviewer_id)
        return self._paginated_query(conditions, limit=limit, offset=offset)

    def list_reviewer_queue(
        self,
        *,
        reviewer_user_id: UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[ReviewerQueueRow], int]:
        """Return COI-filtered, non-clinical unassigned queue items ordered by DOS ASC, FIFO."""
        eligibility = (
            PriorAuthRequest.status == RequestStatus.SUBMITTED.value,
            PriorAuthRequest.assigned_reviewer_id.is_(None),
            PriorAuthRequest.submitted_by_user_id != reviewer_user_id,
            ~_coi_exists_clause(reviewer_user_id),
        )

        count_stmt = select(func.count(PriorAuthRequest.id)).where(*eligibility)
        total = int(self._session.execute(count_stmt).scalar_one())

        if total == 0 or offset >= total:
            return [], total

        stmt = (
            select(
                PriorAuthRequest.id.label("request_id"),
                PriorAuthRequest.request_number,
                PriorAuthRequest.planned_date_of_service,
                PriorAuthRequest.created_at,
                func.count(PriorAuthProcedure.id).label("procedure_count"),
                func.coalesce(func.bool_or(PriorAuthProcedure.high_units_flagged), False).label(
                    "high_units_flagged"
                ),
            )
            .outerjoin(PriorAuthProcedure, PriorAuthProcedure.request_id == PriorAuthRequest.id)
            .where(*eligibility)
            .group_by(
                PriorAuthRequest.id,
                PriorAuthRequest.request_number,
                PriorAuthRequest.planned_date_of_service,
                PriorAuthRequest.created_at,
            )
            .order_by(
                PriorAuthRequest.planned_date_of_service.asc(),
                PriorAuthRequest.created_at.asc(),
                PriorAuthRequest.id.asc(),
            )
            .limit(limit)
            .offset(offset)
        )

        rows = [
            ReviewerQueueRow(
                request_id=row.request_id,
                request_number=row.request_number,
                planned_date_of_service=row.planned_date_of_service,
                created_at=row.created_at,
                procedure_count=int(row.procedure_count),
                high_units_flagged=bool(row.high_units_flagged),
            )
            for row in self._session.execute(stmt).all()
        ]
        return rows, total

    def claim_next_from_queue(
        self,
        *,
        reviewer_user_id: UUID,
        claimed_at: datetime,
    ) -> PriorAuthRequest | None:
        """Atomically claim the next COI-eligible queue item using FOR UPDATE SKIP LOCKED."""
        stmt = (
            select(PriorAuthRequest)
            .options(
                selectinload(PriorAuthRequest.procedures),
                selectinload(PriorAuthRequest.coverage_policy),
            )
            .where(
                PriorAuthRequest.status == RequestStatus.SUBMITTED.value,
                PriorAuthRequest.assigned_reviewer_id.is_(None),
                PriorAuthRequest.submitted_by_user_id != reviewer_user_id,
                ~_coi_exists_clause(reviewer_user_id),
            )
            .order_by(
                PriorAuthRequest.planned_date_of_service.asc(),
                PriorAuthRequest.created_at.asc(),
                PriorAuthRequest.id.asc(),
            )
            .with_for_update(skip_locked=True)
            .limit(1)
            .execution_options(populate_existing=True)
        )

        req = self._session.execute(stmt).scalar_one_or_none()
        if req is None:
            return None

        req.status = RequestStatus.IN_REVIEW.value
        req.assigned_reviewer_id = reviewer_user_id
        req.assigned_at = claimed_at
        req.version += 1
        req.updated_at = claimed_at
        self._session.flush()
        return req

    def get_reviewer_workloads(self) -> list[ReviewerWorkloadRow]:
        """Aggregate open in_review requests across all active reviewers (including 0-load)."""
        open_count_expr = func.count(PriorAuthRequest.id)
        stmt = (
            select(
                User.id.label("reviewer_id"),
                User.display_name,
                User.clinical_credential,
                open_count_expr.label("open_request_count"),
                func.min(PriorAuthRequest.assigned_at).label("oldest_assigned_at"),
            )
            .outerjoin(
                PriorAuthRequest,
                and_(
                    PriorAuthRequest.assigned_reviewer_id == User.id,
                    PriorAuthRequest.status == RequestStatus.IN_REVIEW.value,
                ),
            )
            .where(
                User.role == Role.REVIEWER.value,
                User.is_active.is_(True),
            )
            .group_by(User.id, User.display_name, User.clinical_credential)
            .order_by(open_count_expr.desc(), User.display_name.asc(), User.id.asc())
        )
        return [
            ReviewerWorkloadRow(
                reviewer_id=row.reviewer_id,
                display_name=row.display_name,
                clinical_credential=row.clinical_credential,
                open_request_count=int(row.open_request_count),
                oldest_assigned_at=row.oldest_assigned_at,
            )
            for row in self._session.execute(stmt).all()
        ]

    def count_unassigned_queue(self) -> int:
        """Return total count of currently unassigned requests in the review queue."""
        stmt = select(func.count(PriorAuthRequest.id)).where(
            PriorAuthRequest.status == RequestStatus.SUBMITTED.value,
            PriorAuthRequest.assigned_reviewer_id.is_(None),
        )
        return int(self._session.execute(stmt).scalar_one())
