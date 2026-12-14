# Oxbridge Health — Prior Authorization API

A HIPAA-conscious, role-isolated Utilization Management (UM) Prior Authorization backend built with **Python 3.12**, **FastAPI**, **SQLAlchemy 2.x (sync + `psycopg` v3)**, **Alembic**, and **PostgreSQL 16**.

- **Full Architecture & Database Invariants:** [docs/system-design.md](docs/system-design.md)
- **Partner OpenAPI 3.1 Specification:** [docs/openapi.json](docs/openapi.json) (live Swagger UI at `/docs`, ReDoc at `/redoc`)
- **Changes after external review:** [section 5](#5-changes-after-external-review-f1f5) (five findings, what changed, and the tests that pin each one)

---

## 1. Overview & Architecture

The service is structured as a **Role-Isolated Modular Monolith** backed by PostgreSQL 16. A single relational ACID boundary guarantees that clinical decisions, per-procedure attributions, immutable compliance audit events, and partner webhook outbox rows commit together atomically — eliminating the distributed failure modes that cause unattributed approvals.

```mermaid
flowchart TD
    subgraph Callers["Personas and Partner Systems"]
        MEM["Members (Patients)"]
        PRO["Provider Offices (Partner EHR / Web)"]
        REV["UM Reviewers (Nurses and Physicians)"]
        ADM["Ops Admins (UM Ops, Support, Team Leads)"]
        AUD["Auditors (Read-Only Compliance)"]
    end

    subgraph API["FastAPI Modular Monolith - Role-Isolated Namespaces"]
        MW["ASGI Middleware (X-Request-ID, Cache-Control: no-store, Zero-PHI Logs, JWT + DB Role Check)"]
        R_MEM["/api/v1/members (MemberRequestView - No Notes or Reasons)"]
        R_PRO["/api/v1/providers (Two-Phase Gate, Full 422 Aggregation, Idempotency)"]
        R_REV["/api/v1/reviewers (Non-Clinical Queue, SKIP LOCKED Claim, Atomic Decision)"]
        R_ADM["/api/v1/admins (Reassign, Audit Search, Support Triage, Workload, Replay)"]
        R_AUD["/api/v1/auditors (Strictly Read-Only Compliance Views)"]
        POL["Capability Policy Engine (Permission.* RBAC + ABAC + 5-Point COI)"]
        SVC["Domain Rules and ACID Services"]
    end

    subgraph Persistence["PostgreSQL 16 and Async Delivery"]
        PG["PostgreSQL 16 (CHECKs, Immutability and COI Triggers, Deferred Audit Triggers, Outbox)"]
        WRK["Outbox Webhook Worker (SKIP LOCKED + HMAC-SHA256 + Exponential Backoff)"]
    end

    MEM --> MW
    PRO --> MW
    REV --> MW
    ADM --> MW
    AUD --> MW

    MW --> R_MEM
    MW --> R_PRO
    MW --> R_REV
    MW --> R_ADM
    MW --> R_AUD

    R_MEM --> POL
    R_PRO --> POL
    R_REV --> POL
    R_ADM --> POL
    R_AUD --> POL

    POL --> SVC
    SVC -->|"ACID Transactions"| PG
    PG -->|"notification_outbox Poll"| WRK
```

### Key Architectural Highlights

- **Independent Persona Roadmaps Without Leakage:** Each user group (`/api/v1/members`, `/api/v1/providers`, `/api/v1/reviewers`, `/api/v1/admins`, `/api/v1/auditors`) owns its own router package, dedicated allowlist Pydantic DTOs, and mapper module (`app/api/v1/<persona>/`). There is no shared "kitchen-sink" response schema with runtime field stripping, so adding an internal reviewer field can never leak to `MemberRequestView`.
- **Capability-Driven Authorization (`Permission.*`):** Routes and services authorize against granular capabilities in `app/policies/permissions.py` combined with ABAC predicates (`app/policies/authorization.py`). Adding `auditor` (implemented read-only) or splitting out `support` / `team_lead` roles requires zero changes to core domain logic.
- **Five Interlocking PostgreSQL 16 Compliance Invariants (`app/db/migrations/versions/0001_initial_schema.py`):**
  1. Attribution, anti-self-review, and symmetric denial-reason `CHECK` constraints on both `prior_auth_requests` and `prior_auth_procedures`.
  2. `BEFORE UPDATE` / `BEFORE DELETE` triggers enforcing terminal decision finality, post-submission immutability of clinical inputs (`clinical_note`, `high_units_justification`, codes, units), and zero row deletion.
  3. `BEFORE INSERT OR UPDATE` COI trigger (`trg_check_reviewer_coi`) blocking any treating physician (active or historical) from assignment or decision even via raw SQL.
  4. Append-only `audit_events` ledger protected by `trg_forbid_audit_event_mutation` (and least-privilege DB role grants in AWS RDS).
  5. Bidirectional `DEFERRABLE INITIALLY DEFERRED` constraint triggers (`trg_require_decision_audit` and `trg_proc_decision_parent_consistency`) guaranteeing at `COMMIT` that every finalized request has `>= 1` procedure, zero `pending` procedures, exact parent-vs-child rollup agreement, matching `decided_by_user_id`, and a committed `request.decided` audit record.
- **HIPAA Privacy & Zero-PHI Telemetry:**
  - Two-phase submission gate checks active `patient_practice_links` (`403 PATIENT_NOT_LINKED_TO_PRACTICE`) *before* ever reading `coverage_policies`, preventing coverage enumeration.
  - Every log record, including uvicorn's own server error log, passes through a strict key allowlist (`SAFE_LOG_KEYS` in `app/logging.py`) that drops all PHI fields and never emits exception messages or tracebacks (a PostgreSQL error message can quote a row's values). The SQLAlchemy engine runs with `hide_parameters=True`, and every request body rejects control characters and invalid Unicode with a `422` before anything reaches the driver.
  - Every PHI write, single-record read (`request.viewed`), list read (`request.list_viewed`), support query (`submission_attempts.viewed`), and access denial (`authz.denied`) is logged in `audit_events`.
  - All `/api/*` responses carry `Cache-Control: no-store`, `Pragma: no-cache`, and `X-Content-Type-Options: nosniff`.
- **Both Wishlist Features Included:**
  - **Partner Decision Notifications:** Transactional outbox (`notification_outbox`) populated inside the decision transaction and dispatched by `app/worker.py` with HIPAA-safe thin metadata payloads, `X-Oxbridge-Signature` HMAC-SHA256 signing, exponential backoff retries, dead-lettering, and admin replay (`POST /api/v1/admins/notifications/{outbox_id}/replay`).
  - **Reviewer Workload Dashboard:** `GET /api/v1/admins/reviewers/workload` aggregates open `in_review` requests via `LEFT JOIN` from active reviewers (including reviewers at `0` open load) alongside `unassigned_queue_count`.

### Implemented API Surface (25 Operations Across 24 Paths)

| Persona | Endpoints | Key Guarantees |
|---|---|---|
| **Health** | `GET /health/live`, `GET /health/ready` | Public, zero-PHI container & RDS readiness probes |
| **Members** | `GET /api/v1/members/requests`, `GET /api/v1/members/requests/{request_id}` | Own requests only (`404` on cross-tenant); no clinical notes, denial reasons, justifications, internal notes, or reviewer IDs |
| **Provider Offices** | `POST /api/v1/providers/requests`, `GET /api/v1/providers/requests`, `GET /api/v1/providers/requests/{request_id}` | Two-phase HIPAA gate, full `422` RFC 9457 error aggregation, race-safe `Idempotency-Key`, own clinical notes & official denial reasons only |
| **Reviewers** | `GET /api/v1/reviewers/queue`, `POST /api/v1/reviewers/queue/claim`, `POST /api/v1/reviewers/requests/{request_id}/claim`, `GET /api/v1/reviewers/requests`, `GET /api/v1/reviewers/requests/{request_id}`, `POST /api/v1/reviewers/requests/{request_id}/decision` | Non-clinical COI-filtered queue, `SKIP LOCKED` urgent-first + FIFO claim (`200`/`204`), atomic claim-by-ID, atomic whole-request decision |
| **Ops Admins** | `GET /api/v1/admins/requests`, `GET /api/v1/admins/requests/{request_id}`, `POST /api/v1/admins/requests/{request_id}/reassign`, `GET /api/v1/admins/requests/{request_id}/audit-events`, `GET /api/v1/admins/audit-events`, `GET /api/v1/admins/submission-attempts`, `GET /api/v1/admins/reviewers/workload`, `POST /api/v1/admins/notifications/{outbox_id}/replay` | Global visibility, COI-checked assign/reassign/unassign with mandatory reason, filterable audit search, zero-PHI support triage, workload & webhook replay |
| **Auditors** | `GET /api/v1/auditors/requests`, `GET /api/v1/auditors/requests/{request_id}`, `GET /api/v1/auditors/audit-events`, `GET /api/v1/auditors/requests/{request_id}/audit-events` | Strictly read-only compliance projections (zero mutation endpoints) |

### Repository Layout

```text
app/
├── main.py              # FastAPI factory, health probes, RFC 9457 handlers, OpenAPI 3.1 config
├── config.py            # Environment settings (DB, JWT, policy thresholds, webhook worker)
├── logging.py           # Zero-PHI structlog JSON renderer + SAFE_LOG_KEYS allowlist processor
├── worker.py            # Standalone Transactional Outbox webhook dispatcher (`python -m app.worker`)
├── api/                 # Middleware, DI deps, RFC 9457 errors, and 5 persona routers under v1/
├── auth/                # ActorContext & pluggable TokenVerifier (HS256 local / JWKS-ready prod)
├── policies/            # Granular Permission.* capability matrix & RBAC/ABAC/COI predicates
├── domain/              # Pure rules: Clock, CPT/HCPCS/ICD-10 validation, DOS timezone, state machine
├── services/            # ACID transaction orchestration (submission, review, admin, query, audit, outbox)
├── repositories/        # SQLAlchemy 2.x queries, FOR UPDATE SKIP LOCKED claims, workload SQL
└── db/                  # Models, session factory, Alembic migrations, idempotent synthetic seed
scripts/                 # Container entrypoint, JWT minter, OpenAPI exporter, end-to-end demo script
tests/                   # Unit, raw-SQL DB invariants, integration, concurrency, HIPAA, COI, wishlist
docs/                    # System design spec (system-design.md) & exported OpenAPI 3.1 (openapi.json)
```

---

## 2. How to Run Locally

### Prerequisites

- **Docker & Docker Compose v2** (for PostgreSQL 16, API container, and outbox worker)
- **Python 3.12** and **[`uv`](https://docs.astral.sh/uv/)** (for running local CLI helpers, walkthrough demo, tests, and linters)

### Step 1: Boot the Full Stack (PostgreSQL 16 + API + Outbox Worker)

```bash
docker compose up --build
# Or run detached via Makefile:
make up
```

Default ports are **`8000`** (API) and **`5432`** (PostgreSQL), configurable via `APP_PORT` and `POSTGRES_PORT` (see [.env.example](.env.example)). On startup, `scripts/entrypoint.sh` automatically applies Alembic migrations (`alembic upgrade head`) and loads the idempotent synthetic seed dataset (`python -m app.db.seed`).

Verify the stack is healthy:

```bash
curl -s http://localhost:8000/health/live
curl -s http://localhost:8000/health/ready
```

### Step 2: Explore Interactive Docs & Mint Dev JWTs

- **Swagger UI:** `http://localhost:8000/docs`
- **ReDoc:** `http://localhost:8000/redoc`
- **OpenAPI 3.1 JSON:** `http://localhost:8000/openapi.json` (regenerate static `docs/openapi.json` via `uv run python scripts/export_openapi.py` or `make openapi`)

Install local dev dependencies and mint HS256 Bearer JWTs for any seeded persona:

```bash
uv sync --dev

# Print ready-to-use Bearer JWTs for all 13 seeded personas:
uv run python scripts/mint_token.py --all
# (or: make tokens)

# Mint a single raw JWT for scripting / Swagger Authorize button:
TOKEN=$(uv run python scripts/mint_token.py --alias provider-maine)
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/api/v1/providers/requests
```

#### Seeded Synthetic Scenarios (`app/db/seed.py` — 100% Synthetic Data)

| Category | Alias | Role / Timezone | Built-In Scenario |
|---|---|---|---|
| **Practices** | `practice-maine`, `practice-texas`, `practice-california`, `practice-hawaii` | `America/New_York`, `America/Chicago`, `America/Los_Angeles`, `Pacific/Honolulu` | Nationwide Maine-to-Hawaii timezone testing; Hawaii has a configured `webhook_url` for outbox demos |
| **Members** | `member-alice` | `member` | Active coverage (>2 yrs); linked to Maine & Texas (unlinked in Hawaii) |
| **Members** | `member-bob` | `member` | Future coverage starting `today + 60d`; active Maine link, **expired** Texas link |
| **Members** | `member-carol` | `member` | **Expired & terminated** coverage only (tests Gate 3 coverage error after passing Gate 2) |
| **Members** | `member-dave` | `member` | Active coverage; linked to Hawaii (webhook & Hawaii timezone demo) |
| **Provider Staff** | `provider-maine`, `provider-hawaii`, `provider-texas` | `provider_staff` | Practice-scoped submitters (`provider-texas` also has an inactive California link) |
| **Reviewers** | `reviewer-nurse` | `reviewer` (`nurse`) | Jordan Taylor, RN — no COI |
| **Reviewers** | `reviewer-dr-rivera` | `reviewer` (`physician`) | Dr. Elena Rivera, MD — **active COI with Alice, historical COI with Bob** |
| **Reviewers** | `reviewer-dr-chen` | `reviewer` (`physician`) | Dr. Marcus Chen, MD — no COI |
| **Governance** | `ops-admin`, `auditor-pat`, `inactive-user` | `ops_admin`, `auditor`, `provider_staff` (`is_active=False`) | Ops Admin, strictly read-only Auditor, and deactivated user proving DB `is_active` rejection |

### Step 3: Run the End-to-End Live Walkthrough

With the API running on `http://localhost:8000`:

```bash
uv run python scripts/demo_walkthrough.py
```

The walkthrough exercises all 9 flows end-to-end: health probes, Gate 3 full `422` error aggregation, Gate 2 `403` anti-enumeration, Ops Admin zero-PHI Support Desk lookup, multi-procedure `201` submission + `Idempotent-Replayed`, Dr. Rivera COI exclusion + non-clinical queue, Admin workload + COI `409` block + reassignment, atomic `partially_approved` decision + `409` finality, and Member vs. Provider vs. Admin vs. Auditor projection and audit-trail verification.

### Step 4: Run Tests, Linting & Type Checking

Start PostgreSQL if it is not already running, then execute the full suite against the real PostgreSQL 16 test database (`oxbridge_pa_test`):

```bash
docker compose up -d db
uv run pytest -v          # or: make test
uv run ruff check .       # or: make lint
uv run mypy app
```

The test suite verifies:
- **Pure domain rules (`tests/test_domain_unit.py`):** Maine-to-Hawaii DOS boundaries, leap years, >30 units override, CPT/HCPCS/ICD-10-CM validation, duplicate codes, state rollup, capability policies.
- **Adversarial raw-SQL DB invariants (`tests/test_db_invariants.py`):** Proves PostgreSQL itself rejects orphan approvals, missing `audit_events`, mismatched rollups, decided procedures on open parents, post-decision edits, deletions, audit tampering, and raw-SQL COI assignments.
- **Full API integration & OpenAPI contract (`tests/test_integration.py`):** Full lifecycle, temporal coverage/linkage, HTTP Maine-vs-Hawaii timezone tests, Gate 1/2/3 error handling & `submission_attempts` capture, idempotency, admin reassignment, and live `/openapi.json` == `docs/openapi.json` verification.
- **Multi-threaded Postgres concurrency (`tests/test_concurrency.py`):** Parallel `SKIP LOCKED` queue claims, claim-by-ID races, decision-vs-reassignment races, and simultaneous `Idempotency-Key` races.
- **HIPAA, BOLA & zero-PHI canaries (`tests/test_security_hipaa.py`):** Sentinel PHI strings verified absent from logs, `submission_attempts`, `audit_events.metadata`, Member responses, pre-claim queues, and `500` responses, plus JWT integrity and `Cache-Control: no-store`.
- **Conflict of Interest (`tests/test_coi.py`):** Active & historical COI enforced across all 5 choke points including mid-review COI formation.
- **Wishlist (`tests/test_wishlist.py`):** Outbox thin payload, HMAC-SHA256 verification, retry/dead-letter/replay lifecycle, and `LEFT JOIN` reviewer workload including `0`-load reviewers.

To shut down containers cleanly:

```bash
docker compose down       # or: make down
```

### AWS Runnability Summary

The multi-stage [Dockerfile](Dockerfile) runs as a non-root user (`appuser`) with built-in `/health/live` checks and maps cleanly to AWS without code changes:
- **Compute:** ECS Fargate or App Runner (Multi-AZ stateless FastAPI tasks behind ALB + AWS WAF enforcing TLS 1.3).
- **Database:** Amazon RDS for PostgreSQL 16 (Multi-AZ, KMS encryption at rest, `rds.force_ssl=1`, least-privilege `pa_app` DB role with `REVOKE UPDATE, DELETE, TRUNCATE ON audit_events`).
- **Secrets & Identity:** AWS Secrets Manager for DB credentials, webhook HMAC keys, and IdP JWKS config; swap `LocalHS256JwtVerifier` for a `JWKSJwtVerifier` implementing `app/auth/verifier.py`'s `TokenVerifier` protocol.
- **Observability & Partner Webhooks:** CloudWatch Logs ingesting zero-PHI stdout JSON; Transactional Outbox polled by an ECS worker or bridged via EventBridge Pipes + SQS (with DLQ) to a webhook delivery worker.

---

## 3. Decisions and Assumptions (`D-01`–`D-17`)

Every ambiguous or potentially conflicting business requirement in the prompt was resolved explicitly and implemented consistently across the API, domain layer, and PostgreSQL schema:

| ID | Topic | Decision Implemented | Rationale |
|---|---|---|---|
| **D-01** | **Member vs. Office Visibility of Denial Reasons & Internal Notes** | Members see ONLY per-procedure `decision` (`pending` / `approved` / `denied`) — never `clinical_note`, `denial_reason`, `denial_reason_code`, `internal_reviewer_notes`, or `decision_summary`. Provider Offices see their own `clinical_note` and official `denial_reason`/`denial_reason_code`, never `internal_reviewer_notes`. | Satisfies strict HIPAA/UM member privacy ("clinical notes and reviewer reasoning are internal, and members must never see them") while giving offices actionable clinical denial reasons. |
| **D-02** | **>30 Units Threshold ("Almost Always a Typo")** | Soft-block `units > 30` with `422 UNITS_EXCEED_THRESHOLD` by default; accept up to hard cap `999` only when `confirm_high_units: true` and non-empty `high_units_justification` are supplied, setting `high_units_flagged = true` for reviewers. | Respects *"almost always"* (legitimate infusions/PT/DME exist) while stopping accidental typos in both UI and partner EHR calls. |
| **D-03** | **Nationwide DOS Timezone Window ("Maine to Hawaii")** | Evaluate `planned_date_of_service` against `practices.timezone` (with an optional `service_timezone` override that must be the practice's own zone or one of its registered `additional_service_timezones`, snapshotted in `submission_timezone`): `local_today <= DOS <= add_one_calendar_year(local_today)` (same-day inclusive; Feb 29 clamped to Feb 28). | Prevents UTC `date.today()` bugs that falsely reject evening submissions from Hawaii (up to 10 hours behind UTC) while blocking retroactive procedures cleanly. |
| **D-04** | **Physician Conflict of Interest (COI) Scope** | Individual clinician: **any active OR historical** row in `clinician_patient_relationships` PLUS `reviewer_id != submitted_by_user_id`. Enforced across **all 5 choke points** (queue listing, claim-next/claim-by-id, admin reassignment, reviewer detail read `403`, decision submission) AND backed by `trg_check_reviewer_coi`. | Eliminates read-side, reassignment, and post-claim COI loopholes while keeping small regional specialist pools workable. |
| **D-05** | **Whole-Request Status Rollup on Mixed Outcomes** | 5-state lifecycle: `submitted`, `in_review`, and 3 immutable terminal states: `approved` (all approved), `partially_approved` (mixed), and `denied` (all denied), verified by deferred DB constraint trigger. | Matches standard healthcare UM semantics so members, offices, and partner webhooks immediately understand mixed outcomes without scanning child arrays. |
| **D-06** | **HIPAA Anti-Enumeration vs. Full-Error Aggregation** | **Two-phase gate:** verify active `patient_practice_links` FIRST and fail closed with `403 PATIENT_NOT_LINKED_TO_PRACTICE` *before* reading `coverage_policies`; once linked, evaluate all business rules without short-circuiting and return every violation in one RFC 9457 `422`. | Prevents unauthorized offices from probing arbitrary members' coverage status while telling authorized offices everything to fix in one round trip. |
| **D-07** | **Duplicate Submissions & `Idempotency-Key`** | Two layers. (1) Default duplicate guard, no header needed: a submission is rejected with `409 DUPLICATE_REQUEST` if the same practice already has an open **or decided** request for the same member, date of service and procedure (serialized per slot with a transaction-scoped advisory lock, so simultaneous double-submits create exactly one). A genuinely separate order is declared with `distinct_order_reason`, stored immutably, shown to the reviewer, and audited. (2) Optional `Idempotency-Key`, scoped to `(practice_id, idempotency_key)`, 24h TTL, canonical SHA-256 hash check, persisted **only on `201`**: a matching retry replays the original `201` with `Idempotent-Replayed: true`; a different payload returns `409`. | A client retry after a timeout, or a double click, must never create a second authorization, whether or not the client sends a key. The duplicate check is scoped to the submitting practice because reporting another practice's request would disclose care the office is not party to. |
| **D-08** | **Temporal Validity (Coverage vs. Linkage)** | Active coverage is verified strictly on `planned_date_of_service` (`status = 'active'` and `effective_from <= DOS <= effective_to`), snapshotted in `coverage_policy_id`; `patient_practice_links` is verified active on the submission date in the practice's local timezone. | Allows scheduling future procedures under future-starting coverage (e.g., `member-bob`) while verifying current office authority at submission time. |
| **D-09** | **Reviewer Queue, Admin Powers & Credentials** | Support both `POST /queue/claim` (`SKIP LOCKED`, ordered by `planned_date_of_service ASC, created_at ASC, id ASC`) and `POST /requests/{id}/claim`; disallow reviewer self-release; Ops Admin supports reassign, direct-assign, and unassign (all with COI check + mandatory reason); pre-claim queue returns non-clinical summary only; `clinical_credential` (`nurse`/`physician`) modeled with equal v1 permissions. | Prioritizes imminent procedures with FIFO tie-break, upholds HIPAA minimum-necessary before claim, strictly honors *"until they decide it or an admin hands it to someone else"*, and makes physician-only denial rules a 3-line live change. |
| **D-10** | **Clinical Notes & High-Units Justification** | Immutable post-submission (DB trigger enforced), bounded (`clinical_note <= 10,000` chars; `high_units_justification <= 1,000` chars), never logged (allowlisted logs carry no exception text or tracebacks) and never copied into error summaries or audit metadata, strictly excluded from `MemberRequestView` and pre-claim queue. | Preserves exact clinical record reviewed at decision time and prevents secondary-channel PHI leaks. |
| **D-11** | **Auth Token Format & DB Verification** | Standard `Authorization: Bearer <JWT>` (HS256 locally via `scripts/mint_token.py`; JWKS-ready `TokenVerifier` protocol for AWS). Every request checks DB `users.is_active = TRUE` **and** `claims.role == user.role`. | Mirrors real production OIDC authentication without login UI bloat or spoofable `X-User-Id` headers, and immediately revokes deactivated or demoted users. |
| **D-12** | **Clinical Code Validation & Duplicate Procedures** | Uppercase-normalized official regexes: CPT `^\d{5}$` or `^\d{4}[FTU]$`; HCPCS `^[A-V]\d{4}$`; ICD-10-CM `^[A-Z]\d[A-Z0-9](\.[A-Z0-9]{1,4})?$` (permits WHO codes like `U07.1`). Reject duplicate `(code_system, procedure_code)` within a single request (`UNIQUE` constraint). | Catches typos reliably without licensing proprietary AMA/CMS code tables, while isolating validation behind `app/domain/codes.py` for future catalog lookups. |
| **D-13** | **Support Desk, Team Leads & Auditors Mapping** | Authorize via granular `Permission.*` capabilities (`app/policies/permissions.py`), mapping Support Desk (`VIEW_SUBMISSION_ATTEMPTS`) and Team Lead (`VIEW_REVIEWER_WORKLOAD`) capabilities to `ops_admin` in v1, and implementing `auditor` as a strictly read-only role. | Proves the open/closed extensibility required by *"we'll be adding new groups (auditors are next)"* without inventing unrequested roles upfront. |
| **D-15** | **Where a Transaction Commits** | Every handler opens one transaction with `with transaction(session):` (`app/api/transaction.py`) and builds its response inside it. Services never commit. A normal return commits; an expected rejection (`AppError`: 403/404/409/412/422) also commits, so its `authz.denied` audit event or support-desk attempt row survives; anything else rolls back. Services raise `AppError` only before changing domain state. | A reader of a handler sees when its changes become durable, two service calls can share one transaction, and a failure while building the response can no longer report a saved request as a `500` that a keyless client would retry into a duplicate. |
| **D-16** | **Concurrent Admin Reassignment** | `POST /admins/requests/{id}/reassign` requires `If-Match` with the `ETag` (the request's `version`) from the admin's last read: `428` if missing, `412 VERSION_MISMATCH` if a reviewer claim, another reassignment or a decision landed since. `GET /admins/requests/{id}` and the reassign response return `ETag`. | Without it, an admin's assignment silently replaced a reviewer's claim made a moment earlier, and the second of two admins silently overwrote the first. Reviewer claim and decision already re-check state under the row lock, so they do not need it. |
| **D-17** | **Facts That Change While a Request Waits** | When a reviewer approves any procedure, coverage on the date of service and "date of service has not passed" (in the request's `submission_timezone`) are re-checked under the row lock; if either fails the approval is refused with `409 APPROVAL_PRECONDITIONS_CHANGED` and the request is unchanged. Denials are always allowed. | A request can sit in the queue while coverage is terminated or the procedure date goes by; approving then would authorize an uncovered service or skip retro review. **Open question for the business:** should a request whose date has passed be routed to a retro-review workflow automatically, rather than left for the reviewer to deny? |
| **D-14** | **Reviewer Identity Privacy** | Omit `assigned_reviewer_id` and `decided_by_user_id` from `MemberRequestView` and `ProviderRequestView`; retain full attribution in PostgreSQL and expose to Reviewers (own), Ops Admins, and Auditors. | Matches real-world UM governance (protects individual nurses/physicians from external pressure) while keeping complete regulatory attribution. |

---

## 4. How AI Was Used

### Workflow & Direction

AI coding assistants were used deliberately under an **architecture-first, adversarial-verification workflow**:
1. **Design Before Code:** Authored the full system architecture, PostgreSQL ERD, trigger invariants, and 14-item decision matrix in `docs/system-design.md` before writing a single application line.
2. **Parallel Layer Isolation:** Implemented cleanly separated modules — database schema/migrations/seed, pure domain/policy/auth logic, repositories/ACID services, role-scoped FastAPI routers/OpenAPI export, and the automated test suite — enforcing `ruff` and strict `mypy` at every step.
3. **Adversarial Verification:** Directed dedicated design review and test suites to actively try breaking HIPAA boundaries (PHI canaries, cross-tenant BOLA), raw-SQL PostgreSQL invariants, and multi-threaded concurrency races.

### Concrete Mistakes & Gaps Caught During Review and Changed

1. **HIPAA Coverage-Enumeration Leak in Single-Pass Validation:**
   - *What AI initially produced:* A single non-short-circuiting validation pass that checked `patient_practice_links` and `coverage_policies` together and returned all errors in one `422`.
   - *Why it was wrong:* An unlinked provider office could submit arbitrary `member_id` values and infer whether someone else's patient had active Oxbridge coverage from the returned `COVERAGE_INACTIVE_ON_DOS` error — a HIPAA Privacy Rule violation.
   - *What we changed:* Split validation into a strict two-phase gate — Gate 2 verifies active `patient_practice_links` first and immediately fails closed with `403 PATIENT_NOT_LINKED_TO_PRACTICE` before `coverage_policies` is ever queried.
2. **`submission_attempts.correlation_id` Uniqueness Trap:**
   - *What AI initially produced:* A `UNIQUE` constraint on `submission_attempts.correlation_id`.
   - *Why it was wrong:* Partner EHR integrations routinely echo the same caller-supplied `X-Request-ID` across retries; a unique index would turn retried submissions into `500 UniqueViolation` crashes.
   - *What we changed:* Converted `idx_submission_attempts_correlation_id` to a non-unique B-tree index and added Gate-1 exception-handler telemetry so malformed JSON (`400`) and Pydantic schema (`422`) failures also persist zero-PHI `{code, pointer}`-only diagnostics.
3. **Deferred Decision Audit & Rollup Trigger Blind Spots:**
   - *What AI initially produced:* A deferred constraint trigger firing only on `AFTER UPDATE` of `prior_auth_requests`, checking only for non-pending procedures and an `audit_events` row.
   - *Why it was wrong:* A direct `INSERT` of a terminal request bypassed `AFTER UPDATE`, a finalized request with zero procedures or a parent status contradicting its children (`approved` when a procedure was `denied`) could slip through, and a rogue update could mark a child procedure `approved` on a still-open `in_review` parent.
   - *What we changed:* Hardened into bidirectional `DEFERRABLE INITIALLY DEFERRED` constraint triggers (`trg_require_decision_audit` on `AFTER INSERT OR UPDATE OF status` validating `COUNT >= 1`, exact child rollup agreement, matching `decided_by_user_id`, and matching `request.decided` audit row; plus `trg_proc_decision_parent_consistency` on `AFTER INSERT OR UPDATE OF decision`), along with `chk_request_reviewer_not_submitter` and symmetric `chk_proc_denial_reason_consistency`.
4. **Secondary PHI Channel (`high_units_justification`):**
   - *What AI initially produced:* Guarded `clinical_note` in Member response exclusions and zero-PHI log checks, but forgot to classify the newly added `high_units_justification` override text identically.
   - *Why it was wrong:* Clinicians routinely enter diagnosis/dosing context in high-unit justifications, making it PHI that could leak to Members or stdout logs.
   - *What we changed:* Classified `high_units_justification` and `high_units_flagged` as clinical PHI — immutable post-submission, excluded from `MemberRequestView` and pre-claim queues, stripped by `SAFE_LOG_KEYS`, and tested with sentinel PHI canaries.
5. **Clinical Code Regex & Unicode Whitespace Edge Cases:**
   - *What AI initially produced:* ICD-10-CM regex `[A-TV-Z]` (missing `U`), CPT suffix `[A-Z]` (too permissive), and DB checks relying solely on PostgreSQL `btrim()` for non-blank strings.
   - *Why it was wrong:* Valid WHO emergency codes like COVID-19 (`U07.1`) were rejected, invalid CPT suffixes passed, and PostgreSQL `btrim()` trims only ASCII spaces (`' '`) rather than Unicode whitespace like `\u00a0`.
   - *What we changed:* Updated ICD-10-CM to `^[A-Z]\d[A-Z0-9](\.[A-Z0-9]{1,4})?$`, tightened CPT Category II/III suffixes to `^\d{4}[FTU]$`, and paired DB `CHECK` constraints with Pydantic `.strip()` normalization before persistence.

---

## 5. Changes After External Review (F1–F5)

An external reviewer assessed commit `1821ed2`. The five areas they singled out, what was wrong, and what changed. Every fix is pinned by a test in `tests/test_review_followups.py` that fails if the fix is reverted.

| # | Finding | Root cause | Change |
|---|---|---|---|
| **F1** | Without an `Idempotency-Key`, the same patient, date and procedure could be submitted twice, including re-requesting an already-denied procedure. | Duplicate protection depended entirely on an optional header. | Default duplicate guard (`409 DUPLICATE_REQUEST`, pointer to the duplicated line, existing request number). Concurrent submits for one slot are serialized with `pg_advisory_xact_lock`. Explicit override via `distinct_order_reason` (migration `0002`: immutable column, audited). See D-07. |
| **F2** | Any valid `service_timezone` was accepted, so a Maine office could choose a zone 12 hours behind UTC and submit yesterday's date. Coverage and date were never re-checked before approval. | The override wasn't tied to where the service happens; validity was checked only at submission. | Overrides are limited to the practice's own zone and its registered `additional_service_timezones` (migration `0002`; seed registers El Paso's `America/Denver` for the Texas group). Approvals re-check coverage and date at decision time. See D-03 and D-17. |
| **F3** | Services committed internally, including on reads and rejection paths. After committing, the submission re-read the request in a new transaction, so a failure there reported a saved request as a `500`. | No single place owned the transaction boundary. | Handlers own the transaction (`app/api/transaction.py`). All `commit()`/`rollback()` calls were removed from services. Responses are built before `COMMIT`. The idempotency race recovery uses a `SAVEPOINT`. The duplicate `get_db` was removed. See D-15. |
| **F4** | A NUL character in a clinical note, justification, denial reason or internal note caused a `500` (with no support-desk attempt recorded for submissions). Uvicorn then logged the full traceback, including SQL parameters, outside the allowlist. | Text fields weren't checked for unstorable characters; the engine didn't hide parameters; uvicorn's handlers bypassed the log formatter. | `InboundModel` base class rejects C0/C1 control characters and lone surrogates in every request-body string (`422 SCHEMA_UNSAFE_CHARACTERS`, and the attempt is recorded). Correlation-ID filters and `Idempotency-Key` are pattern-checked. `hide_parameters=True` is set on the engine. Uvicorn's loggers now propagate to the allowlisted handler, which drops tracebacks. Verified against a live uvicorn process. |
| **F5** | Reassignment didn't compare the assignee with what the admin saw: a reviewer's claim, or a second admin's reassignment, was silently overwritten. | No optimistic-concurrency check on the admin path. | `If-Match` with `ETag` = request `version` is required (`428`/`412`). See D-16. |

**Pattern behind all five:** the original code enforced rules well *at one instant* (constraints, row locks, gates) but not across time: a retry after a timeout, a second click, a date passing, coverage ending, or another user acting between a read and a write. Each fix makes the check happen where the change happens, or makes the client prove it saw the current state.
