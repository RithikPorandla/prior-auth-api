# Prior Authorization API

**A healthcare utilization-management backend.** Provider offices submit prior-authorization requests, clinical reviewers claim and decide them, and admins and auditors oversee the process, with HIPAA-grade privacy and correctness enforced all the way down to the database.

[![CI](https://github.com/RithikPorandla/Auth_API_Challenge/actions/workflows/ci.yml/badge.svg)](https://github.com/RithikPorandla/Auth_API_Challenge/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![SQLAlchemy 2](https://img.shields.io/badge/SQLAlchemy-2.x-D71F00)
![Tests](https://img.shields.io/badge/tests-132%20passing-brightgreen)
![Lint](https://img.shields.io/badge/lint-ruff-261230?logo=ruff&logoColor=white)
![Types](https://img.shields.io/badge/types-mypy-2A6DB2)

> Fictional scenario ("Oxbridge Health"), 100% synthetic data. Built as a senior backend take-home, then
> hardened after a detailed external code review. **[What the review found and what changed →](docs/review-response.md)**

---

## Highlights

- **Correct when things happen at once.** Reviewers pull work with `FOR UPDATE SKIP LOCKED`; claims and decisions re-check state under a row lock; simultaneous duplicate submissions are serialized with an advisory lock; admin reassignment uses `If-Match`/`ETag`; retries are idempotent. All of it is tested with real threads against real PostgreSQL.
- **The database enforces the audit rules itself.** `CHECK` constraints and triggers make it impossible, even with raw SQL, to finalize a request without a decider, a denial reason, and a matching audit record; decided requests and the audit log are immutable.
- **Privacy by construction.** Each persona gets its own response models (members never see clinical notes or reviewer reasoning); an office must be linked to a patient before coverage is even looked up; reviewers with a treating relationship are excluded at every step; logs pass a field allowlist and never contain exception text.
- **Built for partner integration.** OpenAPI 3.1, [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) errors that report *every* problem in one response with a JSON pointer and a fix, request IDs for support, and HMAC-signed decision webhooks delivered through a transactional outbox.
- **Facts are re-checked when they can change.** Coverage and date of service are verified again at approval time; duplicates are rejected even without an idempotency key.

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        P[Provider offices]
        R[Reviewers]
        M[Members]
        A[Admins & auditors]
    end
    subgraph API["FastAPI service"]
        RT["Per-persona routers<br/>/providers /reviewers /members /admins /auditors"]
        PO["Permissions & conflict-of-interest policy"]
        SV["Services<br/>(one transaction per request)"]
    end
    DB[("PostgreSQL 16<br/>constraints · triggers · audit log · outbox")]
    W["Outbox worker"]
    PW[Partner webhook endpoints]

    P & R & M & A --> RT --> PO --> SV --> DB
    DB --> W -->|HMAC-signed| PW
```

A modular monolith: one ACID boundary means a decision, its audit record, and its webhook event commit together or not at all. Full design: **[docs/system-design.md](docs/system-design.md)**.

### Request lifecycle

```mermaid
stateDiagram-v2
    [*] --> submitted: office submits
    submitted --> in_review: reviewer claims / admin assigns
    in_review --> submitted: admin unassigns
    in_review --> in_review: admin reassigns (If-Match)
    in_review --> approved: all lines approved
    in_review --> partially_approved: mixed
    in_review --> denied: all lines denied
    approved --> [*]
    partially_approved --> [*]
    denied --> [*]
```

## Quick start

Requires Docker and [`uv`](https://docs.astral.sh/uv/).

```bash
docker compose up --build            # Postgres 16 + API + outbox worker; migrates and seeds
curl -s localhost:8000/health/ready   # {"status":"ready"}

uv sync --dev
uv run python scripts/demo_walkthrough.py   # end-to-end tour of every persona
```

Then open **http://localhost:8000/docs**. To call endpoints, mint a token for any seeded persona:

```bash
uv run python scripts/mint_token.py --all            # e.g. provider-maine, reviewer-nurse, ops-admin
TOKEN=$(uv run python scripts/mint_token.py --alias provider-maine)
curl -H "Authorization: Bearer $TOKEN" localhost:8000/api/v1/providers/requests
```

Seeded personas, scenarios, and AWS deployment notes: **[docs/running-locally.md](docs/running-locally.md)**.

## API at a glance

| Persona | What they can do |
|---|---|
| **Provider offices** `/api/v1/providers` | Submit requests (validated in full, duplicate-safe, idempotent); read their practice's requests |
| **Reviewers** `/api/v1/reviewers` | See a non-clinical queue filtered for conflicts of interest; claim next or by ID; decide every procedure line atomically |
| **Members** `/api/v1/members` | See their own requests and outcomes, never clinical notes or reviewer details |
| **Ops admins** `/api/v1/admins` | Assign, reassign, and unassign reviewers; search the audit log; triage failed submissions; view workload; replay webhooks |
| **Auditors** `/api/v1/auditors` | Read-only compliance views of requests and the audit trail |

Contract: [docs/openapi.json](docs/openapi.json) (25 operations across 24 paths).

## Tests

**132 tests**, run against a real PostgreSQL 16 in CI on every push.

```bash
docker compose up -d db
uv run pytest        # tests
uv run ruff check .  # lint
uv run mypy app      # types
```

| Suite | What it proves |
|---|---|
| `test_db_invariants.py` | Raw SQL that bypasses the app still can't create unattributed approvals, edit decided records, or tamper with the audit log |
| `test_concurrency.py` | Parallel claims, claim/decision/reassign races, and idempotency-key races resolve to one consistent outcome |
| `test_security_hipaa.py` | Sentinel PHI never appears in logs, error bodies, audit metadata, or member responses; token and tenant checks hold |
| `test_coi.py` | A reviewer who treats the patient is blocked at all five points: queue, claim, read, reassignment, decision |
| `test_integration.py` | Full HTTP lifecycle, time-zone boundaries (Maine vs. Hawaii), error aggregation, and that the live OpenAPI matches the committed spec |
| `test_review_followups.py` | The five review findings: duplicates, time zones and coverage, transactions, input/log safety, concurrent reassignment |
| `test_domain_unit.py`, `test_wishlist.py` | Pure business rules; webhook signing, retries, dead-lettering, and reviewer workload |

## Project layout

```text
app/
├── api/            HTTP layer: one router package per persona, errors, transaction boundary
├── policies/       permissions and conflict-of-interest rules
├── domain/         pure business rules: validation, time zones, state machine
├── services/       use cases: submission, review, admin, queries, audit, notifications
├── repositories/   SQL: locking claims, duplicate lookup, workload
├── db/             models, Alembic migrations (constraints and triggers live here), seed data
└── worker.py       outbox webhook dispatcher
tests/              unit, database-invariant, integration, concurrency, security
docs/               design, decisions, review response, OpenAPI
```

## Documentation

| | |
|---|---|
| [System design](docs/system-design.md) | Architecture, data model, database invariants, key flows, security design |
| [Decisions & assumptions](docs/decisions.md) | 17 recorded decisions where the requirements were ambiguous, each with its reason |
| [Review response](docs/review-response.md) | Five findings from an external code review, root causes, and fixes |
| [Running locally](docs/running-locally.md) | Setup, seeded scenarios, demo walkthrough, AWS deployment notes |
| [How AI was used](docs/ai-usage.md) | Workflow, and the concrete mistakes caught and corrected |

**Stack:** Python 3.12 · FastAPI · Pydantic v2 · SQLAlchemy 2 (sync) + psycopg 3 · Alembic · PostgreSQL 16 · structlog · pytest · ruff · mypy · Docker Compose
