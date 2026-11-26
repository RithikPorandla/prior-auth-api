"""Directory repository: users, practices, members, linkages, coverage policies, and COI."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import exists, literal, or_, select
from sqlalchemy.orm import Session, selectinload

from app.db.models import (
    ClinicianPatientRelationship,
    CoveragePolicy,
    Member,
    PatientPracticeLink,
    Practice,
    ProviderPracticeLink,
    User,
)
from app.domain.enums import Role


class DirectoryRepository:
    """Read-focused repository for identity, practice, linkage, coverage, and COI lookups."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_user_by_id(self, user_id: UUID) -> User | None:
        """Load a user by primary key regardless of active status."""
        return self._session.get(User, user_id)

    def get_active_user_by_id(self, user_id: UUID) -> User | None:
        """Load a user only if the account is currently active."""
        stmt = select(User).where(User.id == user_id, User.is_active.is_(True))
        return self._session.execute(stmt).scalar_one_or_none()

    def get_member_by_user_id(self, user_id: UUID) -> Member | None:
        """Resolve a member record from their canonical user ID."""
        stmt = select(Member).where(Member.user_id == user_id)
        return self._session.execute(stmt).scalar_one_or_none()

    def get_member_by_id(self, member_id: UUID) -> Member | None:
        """Load a member record by member primary key."""
        return self._session.get(Member, member_id)

    def get_practice_by_id(self, practice_id: UUID) -> Practice | None:
        """Load a practice record by primary key."""
        return self._session.get(Practice, practice_id)

    def list_active_provider_practice_links(self, user_id: UUID) -> list[ProviderPracticeLink]:
        """Return active provider-to-practice links for active practices."""
        stmt = (
            select(ProviderPracticeLink)
            .join(Practice, Practice.id == ProviderPracticeLink.practice_id)
            .options(selectinload(ProviderPracticeLink.practice))
            .where(
                ProviderPracticeLink.user_id == user_id,
                ProviderPracticeLink.is_active.is_(True),
                Practice.is_active.is_(True),
            )
            .order_by(ProviderPracticeLink.practice_id.asc())
        )
        return list(self._session.execute(stmt).scalars().all())

    def get_active_provider_practice_ids(self, user_id: UUID) -> frozenset[UUID]:
        """Return the set of active practice IDs a provider_staff user is linked to."""
        stmt = (
            select(ProviderPracticeLink.practice_id)
            .join(Practice, Practice.id == ProviderPracticeLink.practice_id)
            .where(
                ProviderPracticeLink.user_id == user_id,
                ProviderPracticeLink.is_active.is_(True),
                Practice.is_active.is_(True),
            )
        )
        return frozenset(self._session.execute(stmt).scalars().all())

    def has_active_patient_practice_link(
        self,
        *,
        member_id: UUID,
        practice_id: UUID,
        as_of_date: date,
    ) -> bool:
        """Verify an active temporal treatment link between member and practice on as_of_date.

        Evaluated in Gate 2 (D-06, D-08) strictly before reading coverage_policies.
        """
        stmt = select(
            exists(
                select(literal(1)).where(
                    PatientPracticeLink.member_id == member_id,
                    PatientPracticeLink.practice_id == practice_id,
                    PatientPracticeLink.effective_from <= as_of_date,
                    or_(
                        PatientPracticeLink.effective_to.is_(None),
                        PatientPracticeLink.effective_to >= as_of_date,
                    ),
                )
            )
        )
        return bool(self._session.execute(stmt).scalar_one())

    def list_coverage_policies_for_member(self, member_id: UUID) -> list[CoveragePolicy]:
        """Fetch coverage policy intervals for a member (newest effective_from first)."""
        stmt = (
            select(CoveragePolicy)
            .where(CoveragePolicy.member_id == member_id)
            .order_by(CoveragePolicy.effective_from.desc(), CoveragePolicy.id.asc())
        )
        return list(self._session.execute(stmt).scalars().all())

    def has_clinician_patient_relationship(
        self,
        *,
        clinician_user_id: UUID,
        member_id: UUID,
    ) -> bool:
        """Return True if ANY active or historical treating relationship exists (D-04)."""
        stmt = select(
            exists(
                select(literal(1)).where(
                    ClinicianPatientRelationship.clinician_user_id == clinician_user_id,
                    ClinicianPatientRelationship.member_id == member_id,
                )
            )
        )
        return bool(self._session.execute(stmt).scalar_one())

    def list_active_reviewers(self) -> list[User]:
        """Return all active users with the reviewer role."""
        stmt = (
            select(User)
            .where(User.role == Role.REVIEWER.value, User.is_active.is_(True))
            .order_by(User.display_name.asc(), User.id.asc())
        )
        return list(self._session.execute(stmt).scalars().all())
