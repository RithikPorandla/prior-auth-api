"""Idempotent synthetic seed data for local development, demos, and integration tests.

All names, dates of birth, member codes, NPIs (999000xxxx), and webhook endpoints are
100% synthetic. Deterministic UUIDv5 identifiers let CLI tools (`scripts/mint_token.py`),
documentation examples, and test suites reference seeded entities without querying first.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import literal
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.db.models import (
    Base,
    ClinicianPatientRelationship,
    CoveragePolicy,
    Member,
    PatientPracticeLink,
    Practice,
    ProviderPracticeLink,
    User,
)
from app.db.session import session_scope

# Fixed project namespace so every seeded entity UUID is deterministic across runs/machines.
SEED_NAMESPACE = uuid.UUID("7f3b5c1a-4b2e-4f8d-9a1c-0e2d4f6a8b0c")


def seed_uuid(key: str) -> uuid.UUID:
    """Derive a deterministic synthetic UUIDv5 for a named seed record."""
    return uuid.uuid5(SEED_NAMESPACE, key)


@dataclass(frozen=True)
class SeedUserSpec:
    """Declarative specification for a seeded user persona."""

    alias: str
    user_id: uuid.UUID
    external_subject: str
    role: str
    display_name: str
    clinical_credential: str | None = None
    is_active: bool = True


@dataclass(frozen=True)
class SeedPracticeSpec:
    """Declarative specification for a seeded nationwide practice."""

    alias: str
    practice_id: uuid.UUID
    name: str
    npi: str
    timezone: str
    additional_service_timezones: tuple[str, ...] = ()
    webhook_url: str | None = None
    webhook_secret_ref: str | None = None


@dataclass(frozen=True)
class SeedMemberSpec:
    """Declarative specification for a seeded synthetic member."""

    alias: str
    member_id: uuid.UUID
    user_alias: str
    member_code: str
    full_name: str
    date_of_birth: date


# -----------------------------------------------------------------------------
# Deterministic Seed Catalog (exported for scripts/mint_token.py & tests)
# -----------------------------------------------------------------------------

SEED_PRACTICES: tuple[SeedPracticeSpec, ...] = (
    SeedPracticeSpec(
        alias="practice-maine",
        practice_id=seed_uuid("practice:maine"),
        name="Pine Tree Orthopedics (Maine)",
        npi="9990001001",
        timezone="America/New_York",
    ),
    SeedPracticeSpec(
        alias="practice-texas",
        practice_id=seed_uuid("practice:texas"),
        name="Lone Star Surgical Center (Texas)",
        npi="9990001002",
        timezone="America/Chicago",
        # El Paso site: far West Texas runs on Mountain time.
        additional_service_timezones=("America/Denver",),
    ),
    SeedPracticeSpec(
        alias="practice-california",
        practice_id=seed_uuid("practice:california"),
        name="Pacific Coast Diagnostics (California)",
        npi="9990001003",
        timezone="America/Los_Angeles",
    ),
    SeedPracticeSpec(
        alias="practice-hawaii",
        practice_id=seed_uuid("practice:hawaii"),
        name="Aloha Specialty Clinic (Hawaii)",
        npi="9990001004",
        timezone="Pacific/Honolulu",
        webhook_url="https://webhooks.oxbridge-demo.invalid/hawaii-clinic",
        webhook_secret_ref="dev-hawaii-webhook-secret",
    ),
)

SEED_USERS: tuple[SeedUserSpec, ...] = (
    # Members
    SeedUserSpec(
        alias="member-alice",
        user_id=seed_uuid("user:member-alice"),
        external_subject="seed:member-alice",
        role="member",
        display_name="Synthetic Member Alice Adams",
    ),
    SeedUserSpec(
        alias="member-bob",
        user_id=seed_uuid("user:member-bob"),
        external_subject="seed:member-bob",
        role="member",
        display_name="Synthetic Member Bob Baker",
    ),
    SeedUserSpec(
        alias="member-carol",
        user_id=seed_uuid("user:member-carol"),
        external_subject="seed:member-carol",
        role="member",
        display_name="Synthetic Member Carol Clark",
    ),
    SeedUserSpec(
        alias="member-dave",
        user_id=seed_uuid("user:member-dave"),
        external_subject="seed:member-dave",
        role="member",
        display_name="Synthetic Member Dave Diaz",
    ),
    # Provider Office Staff
    SeedUserSpec(
        alias="provider-maine",
        user_id=seed_uuid("user:provider-maine"),
        external_subject="seed:provider-maine",
        role="provider_staff",
        display_name="Synthetic Staff Pat Maine-Office",
    ),
    SeedUserSpec(
        alias="provider-hawaii",
        user_id=seed_uuid("user:provider-hawaii"),
        external_subject="seed:provider-hawaii",
        role="provider_staff",
        display_name="Synthetic Staff Kai Hawaii-Office",
    ),
    SeedUserSpec(
        alias="provider-texas",
        user_id=seed_uuid("user:provider-texas"),
        external_subject="seed:provider-texas",
        role="provider_staff",
        display_name="Synthetic Staff Sam Texas-Office",
    ),
    # Utilization Management Reviewers (nurses & physicians)
    SeedUserSpec(
        alias="reviewer-nurse",
        user_id=seed_uuid("user:reviewer-nurse"),
        external_subject="seed:reviewer-nurse",
        role="reviewer",
        clinical_credential="nurse",
        display_name="Synthetic Nurse Jordan Taylor, RN",
    ),
    SeedUserSpec(
        alias="reviewer-dr-rivera",
        user_id=seed_uuid("user:reviewer-dr-rivera"),
        external_subject="seed:reviewer-dr-rivera",
        role="reviewer",
        clinical_credential="physician",
        display_name="Synthetic Dr. Elena Rivera, MD",
    ),
    SeedUserSpec(
        alias="reviewer-dr-chen",
        user_id=seed_uuid("user:reviewer-dr-chen"),
        external_subject="seed:reviewer-dr-chen",
        role="reviewer",
        clinical_credential="physician",
        display_name="Synthetic Dr. Marcus Chen, MD",
    ),
    # Operations Admin, Future Auditor, and Deactivated Account
    SeedUserSpec(
        alias="ops-admin",
        user_id=seed_uuid("user:ops-admin"),
        external_subject="seed:ops-admin",
        role="ops_admin",
        display_name="Synthetic Ops Admin Morgan Lee",
    ),
    SeedUserSpec(
        alias="auditor-pat",
        user_id=seed_uuid("user:auditor-pat"),
        external_subject="seed:auditor-pat",
        role="auditor",
        display_name="Synthetic Auditor Pat Quinn",
    ),
    SeedUserSpec(
        alias="inactive-user",
        user_id=seed_uuid("user:inactive-user"),
        external_subject="seed:inactive-user",
        role="provider_staff",
        display_name="Synthetic Inactive Staff Account",
        is_active=False,
    ),
)

SEED_MEMBERS: tuple[SeedMemberSpec, ...] = (
    SeedMemberSpec(
        alias="member-alice",
        member_id=seed_uuid("member:member-alice"),
        user_alias="member-alice",
        member_code="OXB-MEM-1001",
        full_name="Synthetic Alice Adams",
        date_of_birth=date(1985, 4, 12),
    ),
    SeedMemberSpec(
        alias="member-bob",
        member_id=seed_uuid("member:member-bob"),
        user_alias="member-bob",
        member_code="OXB-MEM-1002",
        full_name="Synthetic Bob Baker",
        date_of_birth=date(1978, 9, 23),
    ),
    SeedMemberSpec(
        alias="member-carol",
        member_id=seed_uuid("member:member-carol"),
        user_alias="member-carol",
        member_code="OXB-MEM-1003",
        full_name="Synthetic Carol Clark",
        date_of_birth=date(1991, 6, 18),
    ),
    SeedMemberSpec(
        alias="member-dave",
        member_id=seed_uuid("member:member-dave"),
        user_alias="member-dave",
        member_code="OXB-MEM-1004",
        full_name="Synthetic Dave Diaz",
        date_of_birth=date(1969, 11, 5),
    ),
)

SEED_USER_BY_ALIAS: dict[str, SeedUserSpec] = {u.alias: u for u in SEED_USERS}
SEED_PRACTICE_BY_ALIAS: dict[str, SeedPracticeSpec] = {p.alias: p for p in SEED_PRACTICES}
SEED_MEMBER_BY_ALIAS: dict[str, SeedMemberSpec] = {m.alias: m for m in SEED_MEMBERS}

SEED_USER_IDS: dict[str, uuid.UUID] = {u.alias: u.user_id for u in SEED_USERS}
SEED_PRACTICE_IDS: dict[str, uuid.UUID] = {p.alias: p.practice_id for p in SEED_PRACTICES}
SEED_MEMBER_IDS: dict[str, uuid.UUID] = {m.alias: m.member_id for m in SEED_MEMBERS}
SEED_POLICY_IDS: dict[str, uuid.UUID] = {
    "policy-alice-active": seed_uuid("policy:alice-active"),
    "policy-bob-future": seed_uuid("policy:bob-future"),
    "policy-carol-expired": seed_uuid("policy:carol-expired"),
    "policy-carol-terminated": seed_uuid("policy:carol-terminated"),
    "policy-dave-active": seed_uuid("policy:dave-active"),
}


def _insert_ignore(session: Session, model: type[Base], rows: list[dict[str, Any]]) -> int:
    """Insert rows with PostgreSQL ON CONFLICT DO NOTHING and return exact inserted row count."""
    stmt = pg_insert(model).values(rows).on_conflict_do_nothing().returning(literal(1))
    return len(session.execute(stmt).scalars().all())


def seed_database(session: Session, reference_date: date | None = None) -> dict[str, int]:
    """Idempotently populate synthetic reference data using ON CONFLICT DO NOTHING.

    Returns a summary of newly inserted rows per table (all zeros on a second run).
    """
    today = reference_date or datetime.now(UTC).date()
    inserted: dict[str, int] = {}

    # Validate configured practice timezones up front.
    for practice in SEED_PRACTICES:
        ZoneInfo(practice.timezone)
        for zone in practice.additional_service_timezones:
            ZoneInfo(zone)

    # 1. Users
    user_rows = [
        {
            "id": u.user_id,
            "external_subject": u.external_subject,
            "role": u.role,
            "clinical_credential": u.clinical_credential,
            "display_name": u.display_name,
            "is_active": u.is_active,
        }
        for u in SEED_USERS
    ]
    inserted["users"] = _insert_ignore(session, User, user_rows)

    # 2. Practices (Maine, Texas, California, Hawaii)
    practice_rows = [
        {
            "id": p.practice_id,
            "name": p.name,
            "npi": p.npi,
            "timezone": p.timezone,
            "additional_service_timezones": list(p.additional_service_timezones),
            "webhook_url": p.webhook_url,
            "webhook_secret_ref": p.webhook_secret_ref,
            "is_active": True,
        }
        for p in SEED_PRACTICES
    ]
    inserted["practices"] = _insert_ignore(session, Practice, practice_rows)

    # 3. Members
    member_rows = [
        {
            "id": m.member_id,
            "user_id": SEED_USER_IDS[m.user_alias],
            "member_code": m.member_code,
            "full_name": m.full_name,
            "date_of_birth": m.date_of_birth,
        }
        for m in SEED_MEMBERS
    ]
    inserted["members"] = _insert_ignore(session, Member, member_rows)

    # 4. Provider <-> Practice Links
    provider_link_rows = [
        {
            "user_id": SEED_USER_IDS["provider-maine"],
            "practice_id": SEED_PRACTICE_IDS["practice-maine"],
            "role_at_practice": "prior_auth_coordinator",
            "is_active": True,
        },
        {
            "user_id": SEED_USER_IDS["provider-hawaii"],
            "practice_id": SEED_PRACTICE_IDS["practice-hawaii"],
            "role_at_practice": "prior_auth_coordinator",
            "is_active": True,
        },
        {
            "user_id": SEED_USER_IDS["provider-texas"],
            "practice_id": SEED_PRACTICE_IDS["practice-texas"],
            "role_at_practice": "prior_auth_coordinator",
            "is_active": True,
        },
        # Inactive link demonstrating revoked staff access to another practice.
        {
            "user_id": SEED_USER_IDS["provider-texas"],
            "practice_id": SEED_PRACTICE_IDS["practice-california"],
            "role_at_practice": "prior_auth_coordinator",
            "is_active": False,
        },
        # Deactivated user still has a historical link; auth must reject via users.is_active=FALSE.
        {
            "user_id": SEED_USER_IDS["inactive-user"],
            "practice_id": SEED_PRACTICE_IDS["practice-maine"],
            "role_at_practice": "prior_auth_coordinator",
            "is_active": True,
        },
    ]
    inserted["provider_practice_links"] = _insert_ignore(
        session, ProviderPracticeLink, provider_link_rows
    )

    # 5. Patient <-> Practice Links (multi-practice patient + active + expired link)
    patient_link_rows = [
        # Alice: multi-practice patient actively linked to Maine and Texas (not Hawaii)
        {
            "member_id": SEED_MEMBER_IDS["member-alice"],
            "practice_id": SEED_PRACTICE_IDS["practice-maine"],
            "effective_from": date(2024, 1, 1),
            "effective_to": None,
        },
        {
            "member_id": SEED_MEMBER_IDS["member-alice"],
            "practice_id": SEED_PRACTICE_IDS["practice-texas"],
            "effective_from": date(2024, 6, 1),
            "effective_to": None,
        },
        # Bob: active in Maine, EXPIRED link in Texas (tests Gate 2 temporal check)
        {
            "member_id": SEED_MEMBER_IDS["member-bob"],
            "practice_id": SEED_PRACTICE_IDS["practice-maine"],
            "effective_from": date(2024, 1, 1),
            "effective_to": None,
        },
        {
            "member_id": SEED_MEMBER_IDS["member-bob"],
            "practice_id": SEED_PRACTICE_IDS["practice-texas"],
            "effective_from": date(2022, 1, 1),
            "effective_to": date(2024, 12, 31),
        },
        # Carol: active in California and Maine (tests expired/terminated coverage after Gate 2)
        {
            "member_id": SEED_MEMBER_IDS["member-carol"],
            "practice_id": SEED_PRACTICE_IDS["practice-california"],
            "effective_from": date(2024, 1, 1),
            "effective_to": None,
        },
        {
            "member_id": SEED_MEMBER_IDS["member-carol"],
            "practice_id": SEED_PRACTICE_IDS["practice-maine"],
            "effective_from": date(2024, 1, 1),
            "effective_to": None,
        },
        # Dave: Hawaii patient actively linked to Hawaii practice (timezone + webhook demo)
        {
            "member_id": SEED_MEMBER_IDS["member-dave"],
            "practice_id": SEED_PRACTICE_IDS["practice-hawaii"],
            "effective_from": date(2024, 1, 1),
            "effective_to": None,
        },
    ]
    inserted["patient_practice_links"] = _insert_ignore(
        session, PatientPracticeLink, patient_link_rows
    )

    # 6. Clinician <-> Patient Relationships (COI: active for Alice, historical for Bob)
    coi_rows = [
        {
            "clinician_user_id": SEED_USER_IDS["reviewer-dr-rivera"],
            "member_id": SEED_MEMBER_IDS["member-alice"],
            "effective_from": date(2024, 1, 1),
            "effective_to": None,
            "relationship_type": "treating_physician",
        },
        {
            "clinician_user_id": SEED_USER_IDS["reviewer-dr-rivera"],
            "member_id": SEED_MEMBER_IDS["member-bob"],
            "effective_from": date(2021, 1, 1),
            "effective_to": date(2023, 12, 31),
            "relationship_type": "prior_treating_physician",
        },
    ]
    inserted["clinician_patient_relationships"] = _insert_ignore(
        session, ClinicianPatientRelationship, coi_rows
    )

    # 7. Coverage Policies (active, future-starting, expired, terminated)
    coverage_rows = [
        # Alice: active coverage spanning today and > 2 years out
        {
            "id": SEED_POLICY_IDS["policy-alice-active"],
            "member_id": SEED_MEMBER_IDS["member-alice"],
            "plan_code": "OXB-PPO-GOLD-2026",
            "status": "active",
            "effective_from": today - timedelta(days=365),
            "effective_to": today + timedelta(days=1095),
        },
        # Bob: future-starting coverage (starts 60 days from today; valid for DOS >= today+60)
        {
            "id": SEED_POLICY_IDS["policy-bob-future"],
            "member_id": SEED_MEMBER_IDS["member-bob"],
            "plan_code": "OXB-HMO-FUTURE-2027",
            "status": "active",
            "effective_from": today + timedelta(days=60),
            "effective_to": today + timedelta(days=425),
        },
        # Carol: expired policy + terminated policy (no active coverage on current/future DOS)
        {
            "id": SEED_POLICY_IDS["policy-carol-expired"],
            "member_id": SEED_MEMBER_IDS["member-carol"],
            "plan_code": "OXB-PPO-SILVER-2024",
            "status": "active",
            "effective_from": today - timedelta(days=730),
            "effective_to": today - timedelta(days=30),
        },
        {
            "id": SEED_POLICY_IDS["policy-carol-terminated"],
            "member_id": SEED_MEMBER_IDS["member-carol"],
            "plan_code": "OXB-PPO-TERM-2026",
            "status": "terminated",
            "effective_from": today - timedelta(days=180),
            "effective_to": today + timedelta(days=365),
        },
        # Dave: active coverage in Hawaii
        {
            "id": SEED_POLICY_IDS["policy-dave-active"],
            "member_id": SEED_MEMBER_IDS["member-dave"],
            "plan_code": "OXB-HI-PPO-2026",
            "status": "active",
            "effective_from": today - timedelta(days=365),
            "effective_to": today + timedelta(days=1095),
        },
    ]
    inserted["coverage_policies"] = _insert_ignore(session, CoveragePolicy, coverage_rows)

    return inserted


def main() -> None:
    """CLI entry point for `python -m app.db.seed`."""
    with session_scope() as session:
        summary = seed_database(session)
    total_inserted = sum(summary.values())
    print(f"Seed complete ({total_inserted} new rows inserted): {summary}")


if __name__ == "__main__":
    main()
