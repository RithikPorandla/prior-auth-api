# Oxbridge Health Prior Authorization API — System Design

> **Status:** Implemented Architecture Specification (v1.0.0)  
> **Repository Overview & Run Guide:** [README.md](../README.md)  
> **OpenAPI 3.1 Contract:** [openapi.json](openapi.json)  
> **Scope:** Backend API architecture, PostgreSQL 16 data model & interlocking compliance invariants, HIPAA security controls, partner & supportability contracts, wishlist features, and finalized decision register (`D-01`–`D-14`).

---

## 1. Executive Architecture Overview & Stack Recommendation

### 1.1 Architectural Style: Role-Isolated Modular Monolith

Oxbridge Health's Utilization Management (UM) Prior Authorization service is implemented as a **role-isolated Modular Monolith** backed by **PostgreSQL 16**, rather than prematurely split into microservices.

**Why this fits both production longevity and rapid live feature changes:**
- **Single ACID transaction boundary:** Submitting a clinical decision atomically updates per-procedure decisions, rolls up parent request status, appends an immutable compliance audit event, and enqueues a partner webhook outbox row. One relational database eliminates distributed transaction failure modes (the exact class of bug that produces *"approved with no record of who approved it"*).
- **Independent team roadmaps without distributed overhead:** Each user persona (**Members**, **Provider Offices**, **Reviewers**, **Ops Admins**, and **Auditors**) owns its own API router package, dedicated allowlist Pydantic response DTOs, and explicit capability-driven authorization policies, while sharing a well-factored domain core. Teams evolve their persona's contract independently without risking cross-role PHI leaks.
- **Fast live modification:** Clear separation between HTTP transport, role projections, authorization policies, pure domain rules, and persistence means a live requirement change (e.g., restricting denials to `physician` credentials or modifying a validation rule) touches 1–2 predictable files with immediate test feedback.
- **Natural extraction seams:** Because the Transactional Outbox decouples asynchronous webhook delivery from request handling, the notification worker (`app/worker.py`) already runs as a separate process/container and maps directly to an ECS worker or EventBridge Pipes + SQS + Lambda pipeline in AWS without modifying API code.

### 1.2 Technology Stack

| Layer | Choice | Rationale |
|---|---|---|
| **Language** | **Python 3.12** | Native `zoneinfo` (IANA timezones), modern typing (`StrEnum`, `Protocol`), pinned `>=3.12,<3.13` for deterministic wheels. |
| **Web Framework** | **FastAPI + Uvicorn** | Automatic OpenAPI 3.1 generation for partner IT teams, typed dependency injection for auth/policy/DB sessions, clean RFC 9457 exception handlers. |
| **Validation & DTOs** | **Pydantic v2** | Fast Rust-backed validation, strict typing, `extra="forbid"` on write payloads, and zero-leakage per-role allowlist response schemas. |
| **ORM & SQL** | **SQLAlchemy 2.x (Sync ORM/Core) + `psycopg` v3** | Sync 2.0 sessions avoid `MissingGreenlet`/lazy-load footguns during live edits while running cleanly in FastAPI's AnyIO threadpool; full support for `SELECT ... FOR UPDATE SKIP LOCKED`, CTEs, and explicit `Session` transaction boundaries. |
| **Migrations** | **Alembic** | Versioned, auditable DDL migrations (`app/db/migrations/versions/0001_initial_schema.py`) including PostgreSQL `CHECK` constraints, partial & GIN indexes, and immutability/deferred triggers. |
| **Database** | **PostgreSQL 16** | ACID transactions, `SKIP LOCKED` concurrent queue semantics, `TIMESTAMPTZ`, `JSONB`, deferrable constraint triggers, and native Amazon RDS parity. |
| **Structured Logging** | **structlog** | Machine-parseable JSON logs with `contextvars` binding (`X-Request-ID`) and a mandatory PHI-redaction allowlist processor (`SAFE_LOG_KEYS`). |
| **Testing & Quality** | **pytest + httpx + real PostgreSQL + ruff + mypy** | Integration, raw-SQL DB invariant, and multi-threaded concurrency tests execute against a real PostgreSQL 16 database (`oxbridge_pa_test`, never SQLite). |
| **Packaging & Runtime** | **uv + Multi-stage Docker + Docker Compose** | Reproducible `uv.lock`, non-root `Dockerfile`, one-command local boot (`docker compose up --build`), and AWS-ready container image. |

---

## 2. System Context & AWS-Runnable Architecture

### 2.1 Production AWS Architecture Diagram

The service runs as stateless containers on AWS behind TLS-terminating ingress, backed by Multi-AZ Amazon RDS PostgreSQL 16 with KMS encryption and TLS enforcement. Partner notifications are decoupled via the Transactional Outbox pattern.

```mermaid
flowchart TD
    subgraph Callers["External and Internal Callers"]
        PO["Provider Office Systems (Partner API / Web)"]
        MP["Member Portal (Patients)"]
        RW["Reviewer Workbench (Nurses and Physicians)"]
        OA["Ops Admin Console (UM Ops, Support, Team Leads)"]
        AU["Auditor Portal (Read-Only Compliance)"]
    end

    subgraph Edge["AWS Edge and Security"]
        WAF["Route 53 and AWS WAF"]
        ALB["ALB or API Gateway (HTTPS TLS 1.3)"]
        IDP["Oxbridge Identity Service (OIDC / JWT JWKS)"]
    end

    subgraph Compute["AWS VPC Private Subnets - Compute"]
        API["ECS Fargate or App Runner (Stateless FastAPI Tasks, Multi-AZ)"]
        WORKER["Notification Worker (ECS Fargate or Lambda)"]
    end

    subgraph Data["AWS VPC Private Subnets - Data and Messaging"]
        RDS["Amazon RDS PostgreSQL 16 (Multi-AZ, KMS Encrypted, TLS Enforced)"]
        SM["AWS Secrets Manager (DB Creds, JWKS/JWT, Webhook HMAC Keys)"]
        BUS["EventBridge Pipes and SQS Queue with DLQ"]
    end

    subgraph Telemetry["Observability - Zero PHI"]
        CW["Amazon CloudWatch (Zero-PHI JSON Logs, Metrics, Alarms)"]
    end

    subgraph Partners["Partner Webhook Receivers"]
        PWH["Provider Group Webhook Endpoints (HTTPS + HMAC-SHA256)"]
    end

    PO --> WAF
    MP --> WAF
    RW --> WAF
    OA --> WAF
    AU --> WAF

    WAF --> ALB
    ALB --> API
    API -.->|"Verify Token Signature"| IDP
    API -.->|"Fetch Secrets at Startup"| SM
    API -->|"SQL over TLS (ACID TX)"| RDS
    API -->|"Zero-PHI Structured Logs"| CW

    RDS -->|"Transactional Outbox Poll or CDC"| BUS
    BUS --> WORKER
    WORKER -.->|"Fetch HMAC Secret"| SM
    WORKER -->|"Signed HTTPS Webhook + Retries"| PWH
    WORKER -->|"Update Delivery Status"| RDS
    WORKER -->|"Delivery Metrics and DLQ Alerts"| CW
```

### 2.2 AWS-to-Local Docker Compose Parity

Every AWS component maps cleanly to a local Docker Compose equivalent (`docker-compose.yml`) running the same multi-stage container image:

| Capability | AWS Production Target | Local Docker Compose Equivalent |
|---|---|---|
| **API Compute** | ECS Fargate / App Runner (Multi-AZ, `/health/live`, `/health/ready`) | `api` container (`uvicorn app.main:app`, host port `${APP_PORT:-8000}`, auto-running `alembic upgrade head && python -m app.db.seed` via `scripts/entrypoint.sh`) |
| **PostgreSQL 16** | Amazon RDS PostgreSQL 16 (Multi-AZ, KMS, `rds.force_ssl=1`, least-privilege `pa_app` role) | `db` container (`postgres:16-alpine`, host port `${POSTGRES_PORT:-5432}`, named volume `pgdata`) |
| **Secrets** | AWS Secrets Manager (injected via ECS task secrets) | `.env` / Compose environment variables (dev-only synthetic secrets in `.env.example`) |
| **Identity / Auth** | Oxbridge IdP (RS256/ES256 JWT + JWKS via `TokenVerifier`) | `LocalHS256JwtVerifier` verifying local HS256 JWTs minted via `scripts/mint_token.py` |
| **Outbox Delivery** | Outbox -> EventBridge Pipes / SQS -> Worker + DLQ | `worker` container (`python -m app.worker`) polling `notification_outbox` with `SKIP LOCKED` |
| **Telemetry** | CloudWatch Logs + Alarms (zero-PHI JSON) | `structlog` JSON to container `stdout` via identical `SAFE_LOG_KEYS` allowlist processor |

---

## 3. Layered / Modular Codebase Architecture

### 3.1 Independent Persona Roadmaps, Granular Capabilities & Auditors

To ensure independent persona teams (**Members**, **Provider Offices**, **Reviewers**, **Ops Admins**, and **Auditors**) evolve cleanly without cross-role coupling or PHI leakage:
1. **Separate Router Package per Persona:** Routes live under `/api/v1/{members,providers,reviewers,admins,auditors}/...`. Each persona router enforces its required capabilities at route/dependency level.
2. **Strict Role-Specific Pydantic Response Schemas (Zero Shared Kitchen-Sink DTOs):** SQLAlchemy ORM models are never serialized directly and no shared `RequestResponse` schema uses runtime `exclude=` flags. Every persona defines explicit allowlist DTOs (`MemberRequestView`, `ProviderRequestView`, `ReviewerQueueItemView`, `ReviewerRequestView`, `AdminRequestView`, `AuditorRequestView`) and a dedicated `mapper.py`. Adding an internal clinical field to `ReviewerRequestView` physically cannot leak into `MemberRequestView`.
3. **Capability-Based Policy Module (RBAC + ABAC, D-13):** Routes and services authorize against granular `Permission.*` capabilities (`app/policies/permissions.py`) combined with ABAC predicates (`app/policies/authorization.py`: member ownership, active practice link, assigned reviewer, COI exclusion). In v1, `ops_admin` holds Support Desk (`VIEW_SUBMISSION_ATTEMPTS`) and Team Lead (`VIEW_REVIEWER_WORKLOAD`) capabilities; splitting out dedicated `support` or `team_lead` roles requires only adding a role-to-permission mapping and projection.
4. **Implemented Read-Only Auditor Persona:** `app/api/v1/auditors/` demonstrates the exact open/closed pattern — `Role.AUDITOR` grants `{Permission.VIEW_ALL_REQUESTS, Permission.VIEW_AUDIT_TRAIL}` and exposes strictly read-only endpoints backed by existing `QueryService` and `AuditService` with zero changes to submission, review, or decision code.

### 3.2 Layered Architecture Diagram

```mermaid
flowchart TD
    subgraph Transport["Layer 1: HTTP Transport and Cross-Cutting Middleware"]
        MW1["RequestContextMiddleware (X-Request-ID, Cache-Control: no-store, Zero-PHI Access Log)"]
        MW2["RFC 9457 Problem Details and Gate-1 Malformed-Input Support Handler"]
        MW3["Bearer JWT TokenVerifier to DB-Verified ActorContext"]
    end

    subgraph PersonaAPI["Layer 2: Role-Scoped Routers and Strict Allowlist Projections"]
        R_MEM["Members Router + MemberRequestView (No Notes / No Reasoning)"]
        R_PRO["Providers Router + ProviderRequestView + Idempotency"]
        R_REV["Reviewers Router + Non-Clinical Queue + ReviewerRequestView"]
        R_ADM["Admins Router + AdminRequestView + Support + Workload + Audit"]
        R_AUD["Auditors Router + AuditorRequestView + AuditorAuditEventView (Read-Only)"]
    end

    subgraph Policy["Layer 3: Capability Policy Engine - RBAC and ABAC"]
        POL["Permission.* Capabilities + Ownership, Practice Link, COI Checks"]
    end

    subgraph Domain["Layer 4: Application Services and Pure Domain Rules"]
        SVC["Services (Submission, Review, Admin, Query, Audit, Notification)"]
        DOM["Pure Domain Modules (Clock, Codes, Two-Phase Validation, State Machine)"]
    end

    subgraph DataLayer["Layer 5: Repositories and PostgreSQL 16"]
        REPO["Repositories (Scoped Queries, FOR UPDATE SKIP LOCKED)"]
        PG["PostgreSQL 16 (CHECKs, Triggers, Append-Only Audit, Outbox)"]
    end

    MW1 --> MW2 --> MW3
    MW3 --> R_MEM
    MW3 --> R_PRO
    MW3 --> R_REV
    MW3 --> R_ADM
    MW3 --> R_AUD

    R_MEM --> POL
    R_PRO --> POL
    R_REV --> POL
    R_ADM --> POL
    R_AUD --> POL

    POL --> SVC
    SVC --> DOM
    SVC --> REPO
    REPO --> PG
```

### 3.3 Implemented Package Layout

```text
app/
├── main.py                      # FastAPI factory, health probes, RFC 9457 handlers, OpenAPI 3.1 config
├── config.py                    # Pydantic-settings config (DB URL, JWT, policy thresholds, webhook worker)
├── logging.py                   # structlog JSON config + SAFE_LOG_KEYS PHI-redaction allowlist processor
├── worker.py                    # Standalone Transactional Outbox webhook worker (`python -m app.worker`)
├── api/
│   ├── deps.py                  # DI providers: get_db_session, get_current_actor, require_permission
│   ├── errors.py                # RFC 9457 Problem Details models, error taxonomy & sanitizer
│   ├── middleware.py            # Pure ASGI RequestContextMiddleware (X-Request-ID, HIPAA headers, access logs)
│   └── v1/
│       ├── __init__.py          # Mounts all 5 persona routers under /api/v1
│       ├── common.py            # Shared pagination & correlation metadata schemas (zero PHI/domain fields)
│       ├── members/             # router.py, schemas.py (MemberRequestView), mapper.py
│       ├── providers/           # router.py, schemas.py (SubmitRequestIn, ProviderRequestView), mapper.py
│       ├── reviewers/           # router.py, schemas.py (ReviewerQueueItemView, DecisionIn, ReviewerRequestView), mapper.py
│       ├── admins/              # router.py, schemas.py (ReassignIn, AdminRequestView, Support, Workload, AuditEvents), mapper.py
│       └── auditors/            # router.py, schemas.py (AuditorRequestView, AuditorAuditEventView), mapper.py
├── auth/
│   ├── context.py               # ActorContext (user_id, role, permissions, active_practice_ids, member_id)
│   └── verifier.py              # Protocol TokenVerifier + LocalHS256JwtVerifier (JWKS-ready interface)
├── policies/
│   ├── permissions.py           # Granular Permission StrEnum & Role -> frozenset[Permission] capability matrix
│   └── authorization.py         # Fail-closed RBAC + ABAC + COI policy predicates
├── domain/
│   ├── enums.py                 # Role, ClinicalCredential, RequestStatus, ProcedureDecision, CodeSystem, AuditAction
│   ├── clock.py                 # Injectable Clock protocol & SystemClock / FixedClock for deterministic tests
│   ├── codes.py                 # CPT, HCPCS Level II, and ICD-10-CM syntax validators & CodeValidator seam
│   ├── validation.py            # Non-short-circuiting validator: DOS timezone window, coverage, >30 units, dup codes
│   └── state_machine.py         # Legal transitions & procedure-to-request status rollup
├── services/
│   ├── submission_service.py    # Race-safe idempotency, two-phase HIPAA gate, submission_attempts capture, creation
│   ├── review_service.py        # SKIP LOCKED claim-next & claim-by-id (COI-filtered), atomic whole-request decision
│   ├── admin_service.py         # COI-checked assign/reassign/unassign, audited support diagnostics, workload, replay
│   ├── query_service.py         # Role-scoped reads + mandatory PHI read audit logging
│   ├── audit_service.py         # Append-only audit event writer & filterable compliance query service
│   └── notification_service.py  # Outbox writer, HMAC-SHA256 signing & verification, retry/DLQ batch processor
├── repositories/
│   ├── request_repo.py          # SQLAlchemy 2.x queries, SKIP LOCKED claim, claim-by-id, workload aggregation
│   ├── directory_repo.py        # Practices, members, linkages, coverage, COI lookups
│   ├── audit_repo.py            # Insert-only audit ledger & GIN metadata queries
│   ├── support_repo.py          # submission_attempts persistence & admin search
│   └── outbox_repo.py           # Outbox enqueue, SKIP LOCKED worker poll, retry/DLQ/replay updates
└── db/
    ├── session.py               # Sync Engine, SessionLocal, session_scope helper
    ├── models.py                # SQLAlchemy 2.x declarative models matching Alembic DDL
    ├── migrations/              # Alembic env + versions/0001_initial_schema.py (tables, CHECKs, indexes, triggers)
    └── seed.py                  # Idempotent 100% synthetic seed data (4 practices, 13 users, COI, coverage)
scripts/
├── entrypoint.sh                # Container entrypoint: alembic upgrade head && python -m app.db.seed
├── mint_token.py                # Local HS256 JWT minter (--alias / --all / --user-id --role)
├── export_openapi.py            # Contract-verified OpenAPI 3.1 exporter -> docs/openapi.json
└── demo_walkthrough.py          # 9-stage live end-to-end demo script across all 5 personas
```

---

## 4. PostgreSQL Data Model & Database-Level Invariants

### 4.1 Entity-Relationship Diagram

```mermaid
erDiagram
    users {
        uuid id PK
        text external_subject UK
        text role
        text clinical_credential
        text display_name
        boolean is_active
        timestamptz created_at
    }

    practices {
        uuid id PK
        text name
        text npi UK
        text timezone
        text webhook_url
        text webhook_secret_ref
        boolean is_active
        timestamptz created_at
    }

    members {
        uuid id PK
        uuid user_id UK,FK
        text member_code UK
        text full_name
        date date_of_birth
        timestamptz created_at
    }

    provider_practice_links {
        uuid user_id PK,FK
        uuid practice_id PK,FK
        text role_at_practice
        boolean is_active
    }

    patient_practice_links {
        uuid member_id PK,FK
        uuid practice_id PK,FK
        date effective_from PK
        date effective_to
    }

    clinician_patient_relationships {
        uuid clinician_user_id PK,FK
        uuid member_id PK,FK
        date effective_from PK
        date effective_to
        text relationship_type
    }

    coverage_policies {
        uuid id PK
        uuid member_id FK
        text plan_code
        text status
        date effective_from
        date effective_to
    }

    prior_auth_requests {
        uuid id PK
        text request_number UK
        uuid member_id FK
        uuid practice_id FK
        uuid coverage_policy_id FK
        uuid submitted_by_user_id FK
        text diagnosis_code
        date planned_date_of_service
        text submission_timezone
        text clinical_note
        text status
        uuid assigned_reviewer_id FK
        timestamptz assigned_at
        uuid decided_by_user_id FK
        timestamptz decided_at
        text decision_summary
        int version
        timestamptz created_at
        timestamptz updated_at
    }

    prior_auth_procedures {
        uuid id PK
        uuid request_id FK
        smallint line_number
        text code_system
        text procedure_code
        int units
        text high_units_justification
        boolean high_units_flagged
        text decision
        text denial_reason_code
        text denial_reason
        text internal_reviewer_notes
        uuid decided_by_user_id FK
        timestamptz decided_at
    }

    audit_events {
        bigint id PK
        uuid event_uuid UK
        timestamptz occurred_at
        text correlation_id
        uuid actor_user_id FK
        text actor_role
        text action
        text entity_type
        uuid entity_id
        uuid request_id FK
        jsonb previous_state
        jsonb new_state
        jsonb metadata
    }

    submission_attempts {
        uuid id PK
        text correlation_id
        uuid practice_id FK
        uuid actor_user_id FK
        text idempotency_key
        uuid member_id_attempted
        date planned_date_of_service
        text outcome
        smallint http_status
        uuid created_request_id FK
        jsonb error_summary
        timestamptz created_at
    }

    idempotency_keys {
        uuid practice_id PK,FK
        text idempotency_key PK
        text request_hash
        uuid created_request_id FK
        timestamptz created_at
        timestamptz expires_at
    }

    notification_outbox {
        uuid id PK
        uuid request_id FK
        uuid practice_id FK
        text event_type
        jsonb payload
        text status
        int attempt_count
        int max_attempts
        timestamptz next_attempt_at
        smallint last_http_status
        text last_error
        timestamptz delivered_at
        timestamptz created_at
    }

    users ||--o| members : "identifies patient"
    users ||--o{ provider_practice_links : "belongs to"
    practices ||--o{ provider_practice_links : "employs"
    members ||--o{ patient_practice_links : "linked to"
    practices ||--o{ patient_practice_links : "treats"
    users ||--o{ clinician_patient_relationships : "treats as clinician (COI)"
    members ||--o{ clinician_patient_relationships : "treated by (COI)"
    members ||--o{ coverage_policies : "covered by"

    members ||--o{ prior_auth_requests : "subject of"
    practices ||--o{ prior_auth_requests : "submits"
    coverage_policies ||--o{ prior_auth_requests : "covers"
    users ||--o{ prior_auth_requests : "submits / reviews / decides"
    prior_auth_requests ||--|{ prior_auth_procedures : "contains"
    prior_auth_requests ||--o{ audit_events : "audited in"
    users ||--o{ audit_events : "performs"
    practices ||--o{ submission_attempts : "attempts"
    prior_auth_requests ||--o| submission_attempts : "created from"
    practices ||--o{ idempotency_keys : "scopes"
    prior_auth_requests ||--o{ notification_outbox : "emits"
    practices ||--o{ notification_outbox : "notifies"
```

### 4.2 Table Specifications, Constraints & Indexes

#### Core Identity & Directory Tables (Seeded)
- **`users`**:
  - `role CHECK (role IN ('member', 'provider_staff', 'reviewer', 'ops_admin', 'auditor'))`.
  - `clinical_credential TEXT NULL` with `CHECK ((role = 'reviewer' AND clinical_credential IN ('nurse', 'physician')) OR (role <> 'reviewer' AND clinical_credential IS NULL))` (**D-09**).
  - A physician who treats patients externally (seeded in `clinician_patient_relationships`) and serves as a UM reviewer shares one canonical `users.id`, making Conflict of Interest (COI) enforcement unambiguous.
- **`practices`**: Includes `timezone TEXT NOT NULL` (IANA identifier validated against `zoneinfo.available_timezones()`), optional `webhook_url`, and `webhook_secret_ref` (never raw secrets in DB in AWS production).
- **`members`**: Synthetic PHI (`full_name`, `date_of_birth`, `member_code`), linked 1:1 with `users.id` (`UNIQUE NOT NULL REFERENCES users(id) ON DELETE RESTRICT`).
- **`provider_practice_links`**: Composite PK `(user_id, practice_id)` authorizing which `provider_staff` users may submit/read for which practice(s). Callers specify `practice_id` (or default automatically when linked to exactly one active practice), and the policy layer verifies an active link exists.
- **`patient_practice_links`**: Composite PK `(member_id, practice_id, effective_from)` with `CHECK (effective_to IS NULL OR effective_to >= effective_from)`. Indexed on `(practice_id, member_id)`. Checked active on submission date in the practice's local timezone (**D-08**).
- **`clinician_patient_relationships`**: Composite PK `(clinician_user_id, member_id, effective_from)` with `CHECK (effective_to IS NULL OR effective_to >= effective_from)`. Indexed on `(clinician_user_id, member_id)` (`idx_clinician_patient_coi`) for fast `NOT EXISTS` COI checks (**D-04**).
- **`coverage_policies`**: `status CHECK (status IN ('active', 'terminated', 'suspended'))`, `CHECK (effective_to IS NULL OR effective_to >= effective_from)`. Indexed on `(member_id, status, effective_from, effective_to)` (`idx_coverage_policies_member_lookup`) so active coverage on `planned_date_of_service` resolves via a single range probe (**D-08**).

#### Core Prior Authorization & Compliance Tables
- **`prior_auth_requests`**:
  - `request_number`: Unique human-readable reference (e.g., `PA-2026-000001`) backed by PostgreSQL sequence `pa_request_number_seq`.
  - `coverage_policy_id UUID NOT NULL REFERENCES coverage_policies(id) ON DELETE RESTRICT`: Snapshots the exact active policy verified for `planned_date_of_service` at submission time (**D-08**).
  - `clinical_note TEXT NULL CHECK (clinical_note IS NULL OR char_length(clinical_note) <= 10000)`: Immutable post-submission (**D-10**), strictly hidden from Members.
  - `status CHECK (status IN ('submitted', 'in_review', 'approved', 'partially_approved', 'denied'))` (**D-05**).
  - `submission_timezone TEXT NOT NULL`: Captures the effective IANA timezone (`practices.timezone` or caller `service_timezone` override, **D-03**) used to validate `planned_date_of_service`.
  - **Key Indexes:**
    - `idx_pa_requests_queue` *(partial)*: `(planned_date_of_service ASC, created_at ASC, id ASC) WHERE status = 'submitted' AND assigned_reviewer_id IS NULL` — powers urgent-first + FIFO tie-break `FOR UPDATE SKIP LOCKED` claims (**D-09**).
    - `idx_pa_requests_open_reviewer` *(partial)*: `(assigned_reviewer_id, assigned_at ASC) WHERE status = 'in_review'` — powers reviewer open-workload aggregation and "my assigned requests" queries.
    - `idx_pa_requests_practice_created`: `(practice_id, created_at DESC)` — powers Provider Office list queries.
    - `idx_pa_requests_member_created`: `(member_id, created_at DESC)` — powers Member list queries.
- **`prior_auth_procedures`**:
  - `ON DELETE RESTRICT` on `request_id` (audited medical records are never cascade-deleted).
  - `UNIQUE (request_id, line_number)` (`uq_proc_request_line`) with `CHECK (line_number >= 1)`.
  - `UNIQUE (request_id, code_system, procedure_code)` (`uq_proc_request_code`) — prevents ambiguous duplicate codes on one request (**D-12**).
  - `code_system CHECK (code_system IN ('CPT', 'HCPCS'))`.
  - `units CHECK (units >= 1 AND units <= 999)` with `high_units_flagged BOOLEAN NOT NULL DEFAULT FALSE`, `high_units_justification TEXT NULL CHECK (high_units_justification IS NULL OR char_length(high_units_justification) <= 1000)`, and `chk_proc_high_units_override` requiring non-blank `high_units_justification` and `high_units_flagged = TRUE` whenever `units > 30` (**D-02**).
  - `decision CHECK (decision IN ('pending', 'approved', 'denied'))`.
- **`audit_events`**:
  - `id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY` (strictly monotonic ordering).
  - `actor_role TEXT NOT NULL` snapshotted at event time (survives future user role changes).
  - `entity_id UUID NULL` with `CHECK (entity_type IN ('request_list', 'submission_attempt_list', 'audit_event_list') OR entity_id IS NOT NULL)`.
  - **Key Indexes:** `idx_audit_events_request_timeline` `(request_id, occurred_at ASC, id ASC)`, `idx_audit_events_actor_time` `(actor_user_id, occurred_at DESC)`, `idx_audit_events_action_time` `(action, occurred_at DESC)`, `idx_audit_events_correlation` `(correlation_id)`, and `idx_audit_events_metadata_gin` `USING GIN (metadata jsonb_path_ops)`.
- **`submission_attempts`**:
  - `outcome CHECK (outcome IN ('accepted', 'rejected_malformed', 'rejected_validation', 'rejected_authz', 'rejected_conflict', 'error_internal'))`.
  - **Non-unique** index `idx_submission_attempts_correlation_id` on `(correlation_id)` so partner retries reusing `X-Request-ID` never fail with `UniqueViolation`.
  - Composite indexes `idx_submission_attempts_practice_time` `(practice_id, created_at DESC)` and `idx_submission_attempts_actor_time` `(actor_user_id, created_at DESC)`.
  - `error_summary JSONB NOT NULL DEFAULT '[]'::jsonb` stores **ONLY sanitized `{code, pointer}` pairs** (never raw caller input values, clinical notes, justifications, or patient names).
- **`idempotency_keys`**:
  - Composite PK `(practice_id, idempotency_key)` with `request_hash`, `created_request_id`, `created_at`, `expires_at` (`CHECK (expires_at > created_at)`). Persisted **ONLY on `201 Created`** (24-hour TTL, **D-07**).
- **`notification_outbox`**:
  - `status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'dead_letter'))`. Workers hold in-flight rows under `FOR UPDATE SKIP LOCKED`, avoiding stuck intermediate states on worker crash.
  - Partial index `idx_outbox_pending` on `(next_attempt_at ASC) WHERE status = 'pending'` and `idx_outbox_request_id` on `(request_id)`.

### 4.3 Database-Level Safeguards Preventing Unattributed Approvals

> **Requirement:** *"Last year an audit found a request marked 'approved' with no record of who approved it. That cannot happen again."*

Relying solely on application code is insufficient because a future refactor, background script, or partial failure could bypass service logic. Five interlocking PostgreSQL invariants are enforced in `app/db/migrations/versions/0001_initial_schema.py`:

1. **Non-Null Attribution, Self-Review, & Symmetric Denial-Reason `CHECK` Constraints:**
   - On `prior_auth_requests`:
     ```sql
     CONSTRAINT chk_request_assignment_consistency CHECK (
       (status = 'submitted' AND assigned_reviewer_id IS NULL AND assigned_at IS NULL)
       OR (status = 'in_review' AND assigned_reviewer_id IS NOT NULL AND assigned_at IS NOT NULL)
       OR (status IN ('approved', 'partially_approved', 'denied')
           AND assigned_reviewer_id IS NOT NULL AND assigned_at IS NOT NULL)
     ),
     CONSTRAINT chk_request_decision_attribution CHECK (
       (status IN ('submitted', 'in_review') AND decided_by_user_id IS NULL AND decided_at IS NULL)
       OR (status IN ('approved', 'partially_approved', 'denied')
           AND decided_by_user_id IS NOT NULL
           AND decided_at IS NOT NULL
           AND decided_by_user_id = assigned_reviewer_id)
     ),
     CONSTRAINT chk_request_reviewer_not_submitter CHECK (
       assigned_reviewer_id IS DISTINCT FROM submitted_by_user_id
       AND decided_by_user_id IS DISTINCT FROM submitted_by_user_id
     )
     ```
   - On `prior_auth_procedures`:
     ```sql
     CONSTRAINT chk_proc_decision_attribution CHECK (
       (decision = 'pending' AND decided_by_user_id IS NULL AND decided_at IS NULL)
       OR (decision IN ('approved', 'denied') AND decided_by_user_id IS NOT NULL AND decided_at IS NOT NULL)
     ),
     CONSTRAINT chk_proc_denial_reason_consistency CHECK (
       (decision = 'denied' AND denial_reason IS NOT NULL AND length(btrim(denial_reason)) > 0)
       OR (decision IN ('pending', 'approved') AND denial_reason IS NULL AND denial_reason_code IS NULL)
     )
     ```
   - Paired with Pydantic `.strip()` normalization before persistence so Unicode whitespace cannot bypass `btrim()`.

2. **Immutable Final-Decision, Immutable Clinical Inputs, & No-Delete Triggers:**
   - `trg_guard_prior_auth_request_update` (`BEFORE UPDATE ON prior_auth_requests`): raises `check_violation` on any modification once `OLD.status IN ('approved', 'partially_approved', 'denied')`, and rejects any post-submission change to `request_number`, `member_id`, `practice_id`, `coverage_policy_id`, `submitted_by_user_id`, `diagnosis_code`, `planned_date_of_service`, `submission_timezone`, `clinical_note`, or `created_at` (**D-10**).
   - `trg_guard_prior_auth_procedure_update` (`BEFORE UPDATE ON prior_auth_procedures`): blocks updates once `OLD.decision IN ('approved', 'denied')` and blocks post-submission edits to `request_id`, `line_number`, `code_system`, `procedure_code`, `units`, `high_units_flagged`, or `high_units_justification`.
   - `trg_forbid_prior_auth_request_delete` & `trg_forbid_prior_auth_procedure_delete` (`BEFORE DELETE`): unconditionally raise `restrict_violation`.

3. **DB-Enforced Conflict of Interest (COI) Backstop Trigger (`trg_check_reviewer_coi`):**
   - `BEFORE INSERT OR UPDATE OF assigned_reviewer_id, decided_by_user_id ON prior_auth_requests` checks `clinician_patient_relationships` for `(NEW.assigned_reviewer_id, NEW.member_id)` and `(NEW.decided_by_user_id, NEW.member_id)`. Any active or historical treating relationship (**D-04**) aborts the statement with `check_violation`.

4. **Append-Only Immutable `audit_events` Table (`trg_forbid_audit_event_mutation`):**
   - `BEFORE UPDATE OR DELETE ON audit_events` unconditionally raises `restrict_violation` (`'audit_events is append-only and immutable'`), protecting even elevated dev/admin sessions.
   - In AWS RDS production deployments, this is complemented by DB role separation (`GRANT SELECT, INSERT ON audit_events TO pa_app; REVOKE UPDATE, DELETE, TRUNCATE`).

5. **Single ACID Transaction + Bidirectional Deferred Constraint Triggers:**
   - `DecisionService` executes procedure updates, parent status rollup, `audit_events` insertion (`request.decided`), and `notification_outbox` enqueue in **one PostgreSQL transaction**.
   - **Parent-to-Child + Audit (`trg_require_decision_audit`):** `AFTER INSERT OR UPDATE OF status ON prior_auth_requests DEFERRABLE INITIALLY DEFERRED` verifies at `COMMIT` that any terminal request (`approved`, `partially_approved`, `denied`) has:
     1. `COUNT(prior_auth_procedures) >= 1`,
     2. Zero `pending` procedures,
     3. Every procedure's `decided_by_user_id = NEW.decided_by_user_id`,
     4. Exact rollup agreement (`approved` iff all approved, `denied` iff all denied, `partially_approved` iff mixed), and
     5. A matching `audit_events` row (`request_id = NEW.id`, `action = 'request.decided'`, `actor_user_id = NEW.decided_by_user_id`).
   - **Child-to-Parent (`trg_proc_decision_parent_consistency`):** `AFTER INSERT OR UPDATE OF decision ON prior_auth_procedures DEFERRABLE INITIALLY DEFERRED` verifies that decided procedures require a finalized parent by the same reviewer and prevents attaching `pending` procedures to an already-finalized parent.

---

## 5. Key Flows

### 5.1 Request Lifecycle State Machine

```mermaid
stateDiagram-v2
    [*] --> submitted : Provider submits valid request
    submitted --> in_review : Reviewer claims via claim-next SKIP LOCKED or claim-by-id with COI check
    submitted --> in_review : Ops Admin directly assigns COI-eligible reviewer
    in_review --> in_review : Ops Admin reassigns to another COI-eligible reviewer
    in_review --> submitted : Ops Admin unassigns back to queue
    in_review --> approved : Assigned reviewer approves all procedures atomically
    in_review --> partially_approved : Assigned reviewer approves some and denies others with reasons
    in_review --> denied : Assigned reviewer denies all procedures with reasons
    approved --> [*]
    partially_approved --> [*]
    denied --> [*]
```

*Terminal states (`approved`, `partially_approved`, `denied`) are strictly immutable in PostgreSQL (**D-05**). Reviewer self-release is disallowed; direct-assign and unassign are audited Ops Admin actions (**D-09**). Appeals are out of scope.*

### 5.2 Request Submission Flow (Race-Safe Idempotency, Two-Phase HIPAA Gate & Supportability)

```mermaid
sequenceDiagram
    autonumber
    actor Office as Provider Office
    participant MW as Middleware - Request-ID, Auth, Schema
    participant SVC as SubmissionService
    participant VAL as Validation Aggregator
    participant DB as PostgreSQL 16

    Office->>MW: POST /api/v1/providers/requests with Bearer JWT, Idempotency-Key, X-Request-ID
    MW->>MW: Verify JWT, DB is_active and claims.role == user.role, verify active provider_practice_link

    alt Malformed JSON or Pydantic Schema Error
        MW->>DB: Independent TX - INSERT submission_attempts outcome rejected_malformed or rejected_validation with sanitized code and pointer only
        MW-->>Office: 400 or 422 RFC 9457 Problem Details and X-Request-ID
    else Syntactically Valid Payload
        MW->>SVC: submit_request actor, practice_id, payload, idempotency_key, correlation_id

        opt Idempotency-Key Provided - Fast-Path Check
            SVC->>DB: SELECT from idempotency_keys WHERE practice_id and key and expires_at > now
            alt Existing Active Key Found
                alt Payload SHA-256 Matches
                    DB-->>Office: 201 Created replaying original ProviderRequestView and Idempotent-Replayed header
                else Payload SHA-256 Differs
                    SVC->>DB: Independent TX - INSERT submission_attempts outcome rejected_conflict
                    DB-->>Office: 409 Conflict RFC 9457 Problem Details and X-Request-ID
                end
            end
        end

        Note over SVC,DB: GATE 2 - HIPAA Anti-Enumeration Linkage Check BEFORE Reading Coverage
        SVC->>DB: Read practice timezone and check active patient_practice_links on practice-local today
        alt Patient Not Linked to Practice or Unknown Member
            SVC->>DB: Independent TX - INSERT submission_attempts outcome rejected_authz and INSERT audit_events authz.denied
            SVC-->>Office: 403 Forbidden PATIENT_NOT_LINKED_TO_PRACTICE without leaking coverage or member existence
        else Active Patient-Practice Link Confirmed
            Note over SVC,VAL: GATE 3 - Full Non-Short-Circuiting Business Validation
            SVC->>DB: Read coverage_policies for member_id
            SVC->>VAL: Evaluate ALL rules simultaneously without short-circuiting
            Note over VAL: Checks active coverage on DOS, DOS between local_today and local_today+1yr, ICD-10-CM format, CPT/HCPCS format, duplicate procedure codes, units 1..999 and >30 override rule

            alt One or More Business Validation Errors
                VAL-->>SVC: All ValidationError code, pointer, detail, remediation
                SVC->>DB: Independent TX - INSERT submission_attempts outcome rejected_validation with sanitized code and pointer only
                SVC-->>Office: 422 Unprocessable Entity RFC 9457 with ALL errors and X-Request-ID
            else All Validations Pass
                SVC->>DB: BEGIN TX - INSERT prior_auth_requests with coverage_policy_id, INSERT procedures, INSERT audit_events request.submitted, INSERT submission_attempts accepted, INSERT idempotency_keys if key provided - COMMIT
                alt Concurrent Idempotency-Key UniqueViolation 23505
                    SVC->>DB: ROLLBACK then SELECT committed idempotency_keys row
                    SVC-->>Office: Replay 201 Created if hash matches or 409 Conflict if hash differs
                else Commit Succeeded
                    SVC-->>Office: 201 Created ProviderRequestView, Location header, and X-Request-ID
                end
            end
        end
    end
```

### 5.3 Concurrent Queue Claim, COI Exclusion, Admin Reassignment & Atomic Decision

```mermaid
sequenceDiagram
    autonumber
    actor RevA as Reviewer A
    actor RevB as Reviewer B
    actor Admin as Ops Admin
    participant SVC as Review and Admin Services
    participant DB as PostgreSQL 16
    participant Worker as Outbox Worker

    par Concurrent Queue Claims - Urgent DOS First then FIFO
        RevA->>SVC: POST /api/v1/reviewers/queue/claim
        SVC->>DB: BEGIN - SELECT eligible submitted request excluding COI and self-submit for RevA ORDER BY planned_date_of_service ASC, created_at ASC, id ASC FOR UPDATE SKIP LOCKED LIMIT 1
        DB-->>SVC: Locks Request 1
        SVC->>DB: UPDATE status in_review, assigned_reviewer_id RevA - INSERT audit_events request.claimed - COMMIT
        SVC-->>RevA: 200 OK ReviewerRequestView for Request 1 (or 204 if none eligible)
    and
        RevB->>SVC: POST /api/v1/reviewers/queue/claim
        SVC->>DB: BEGIN - SELECT eligible submitted request excluding COI and self-submit for RevB ORDER BY planned_date_of_service ASC, created_at ASC, id ASC FOR UPDATE SKIP LOCKED LIMIT 1
        DB-->>SVC: Skips locked Request 1, Locks Request 2
        SVC->>DB: UPDATE status in_review, assigned_reviewer_id RevB - INSERT audit_events request.claimed - COMMIT
        SVC-->>RevB: 200 OK ReviewerRequestView for Request 2
    end

    Note over RevA,DB: Reviewers may also claim a specific queue item via POST /api/v1/reviewers/requests/request_id/claim using atomic conditional UPDATE with COI check

    Note over Admin,DB: Admin Reassignment - Reviewer A goes OOO so hand Request 1 to Reviewer B
    Admin->>SVC: POST /api/v1/admins/requests/1/reassign target_reviewer_id RevB and mandatory reason
    SVC->>DB: BEGIN - SELECT Request 1 FOR UPDATE
    SVC->>DB: Verify non-terminal status, RevB is active reviewer, no COI and not submitter
    SVC->>DB: UPDATE assigned_reviewer_id RevB, assigned_at now - INSERT audit_events request.reassigned - COMMIT
    SVC-->>Admin: 200 OK AdminRequestView

    Note over RevB,Worker: Atomic Whole-Request Decision - All Procedures Decided Together
    RevB->>SVC: POST /api/v1/reviewers/requests/1/decision per-procedure approve or deny with denial reasons
    SVC->>DB: BEGIN - SELECT Request 1 FOR UPDATE
    SVC->>SVC: Verify assigned_reviewer_id is RevB, re-check COI, verify ALL procedures covered, verify every denial has reason, compute rollup status
    SVC->>DB: UPDATE prior_auth_procedures decision, denial_reason, decided_by_user_id RevB, decided_at
    SVC->>DB: UPDATE prior_auth_requests status partially_approved, decided_by_user_id RevB, decided_at
    SVC->>DB: INSERT audit_events action request.decided with procedure decision summary
    SVC->>DB: INSERT notification_outbox event prior_auth.decided with thin non-PHI payload
    SVC->>DB: COMMIT - Deferred triggers confirm exact rollup, zero pending procedures, and matching audit_events row
    SVC-->>RevB: 200 OK ReviewerRequestView

    Worker->>DB: BEGIN - Poll notification_outbox WHERE status pending AND next_attempt_at <= now FOR UPDATE SKIP LOCKED
    Worker->>Worker: Sign payload HMAC-SHA256 and POST to Practice webhook URL
    Worker->>DB: UPDATE status delivered or increment attempt_count with backoff or dead_letter - COMMIT
```

---

## 6. HIPAA, Security & Compliance Design

### 6.1 Authentication & Identity Token Model (**D-11**)

- **Production Contract:** Every `/api/v1/*` endpoint requires `Authorization: Bearer <JWT>` containing `sub` (UUID matching `users.id`), `role` (`member`, `provider_staff`, `reviewer`, `ops_admin`, `auditor`), `iss`, `aud`, `iat`, `exp`, and `jti`.
- **Pluggable `TokenVerifier` Interface (`app/auth/verifier.py`):**
  - Production AWS target: `JWKSJwtVerifier` (RS256/ES256 verified against IdP JWKS with strict `iss`/`aud`/`exp`).
  - Local / dev implementation: `LocalHS256JwtVerifier` reading signing config from `app/config.py`, paired with `scripts/mint_token.py` (`--alias` / `--all` / `--user-id --role`). No unsigned `X-User-Id` bypass headers exist anywhere in the app.
- **Authoritative Database Verification (`app/api/deps.py`):** On every authenticated request, `get_current_actor` loads the user from PostgreSQL and enforces **both** `users.is_active = TRUE` **and** `claims.role == user.role` (rejecting deactivated or role-drifted tokens with `401`), then loads active practice links (`provider_practice_links`) or `member_id` (`members.user_id`) from PostgreSQL.

### 6.2 Granular Capabilities (`Permission.*`), Authorization Matrix & Least-Privilege Projections

All endpoints and services check explicit `Permission.*` capabilities (`app/policies/permissions.py`, **D-13**):

| Role | Granted Capabilities (`Permission.*`) |
|---|---|
| `member` | `VIEW_OWN_REQUESTS` |
| `provider_staff` | `SUBMIT_REQUEST`, `VIEW_PRACTICE_REQUESTS` |
| `reviewer` | `VIEW_REVIEW_QUEUE`, `CLAIM_REVIEW_REQUEST`, `VIEW_ASSIGNED_REQUESTS`, `DECIDE_REQUEST` |
| `ops_admin` | `VIEW_ALL_REQUESTS`, `REASSIGN_REQUEST`, `VIEW_AUDIT_TRAIL`, `VIEW_SUBMISSION_ATTEMPTS`, `VIEW_REVIEWER_WORKLOAD`, `REPLAY_NOTIFICATIONS` |
| `auditor` | `VIEW_ALL_REQUESTS`, `VIEW_AUDIT_TRAIL` (strictly read-only) |

Role-scoped data boundaries & strict Pydantic projection allowlists:

| Role | Namespace | Scope Filter | Visible Fields | Forbidden Fields |
|---|---|---|---|---|
| **Member** | `/api/v1/members/*` | `request.member_id == actor.member_id` (`404` on cross-tenant ID) | Request summary (`request_number`, `status`, `planned_date_of_service`, `diagnosis_code`), per-procedure (`code_system`, `procedure_code`, `units`, `decision` only) | `clinical_note`, `high_units_justification`, `high_units_flagged`, `decision_summary`, `internal_reviewer_notes`, `denial_reason`, `denial_reason_code` (**D-01**, **D-10**), `assigned_reviewer_id`, `decided_by_user_id` (**D-14**) |
| **Provider Office** | `/api/v1/providers/*` | `request.practice_id IN actor.active_practice_ids` (`404` on cross-tenant ID) | Submitted request fields including own `clinical_note` and `high_units_justification`, request status, per-procedure `decision` + `denial_reason` + `denial_reason_code` | `internal_reviewer_notes`, `decision_summary` (**D-01**), other practices' requests, `assigned_reviewer_id`, `decided_by_user_id` (**D-14**) |
| **Reviewer** | `/api/v1/reviewers/*` | Queue (`GET /queue`): unassigned, **no COI**, not self-submitted; Detail (`GET /requests/{request_id}`): `assigned_reviewer_id == actor.user_id` OR `decided_by_user_id == actor.user_id`, AND **no COI** (**D-04**, **D-09**) | Queue: **non-clinical summary only** (`request_id`, `request_number`, `planned_date_of_service`, `created_at`, procedure count, `high_units_flagged` — NO `clinical_note` pre-claim); Detail (post-claim): full clinical context (`clinical_note`, `high_units_justification`, `high_units_flagged`, procedures, coverage metadata, own notes) | Any request for a patient in `clinician_patient_relationships` (hidden from queue; direct claim/read/decide returns `403`), other reviewers' assigned requests, pre-claim `clinical_note` |
| **Ops Admin** | `/api/v1/admins/*` | Unrestricted (all practices, members, reviewers) | Everything: full requests, procedures, audit trail, submission attempts, reviewer workload | Still cannot mutate final decisions or edit/delete `audit_events` |
| **Auditor** | `/api/v1/auditors/*` | Read-only across all requests & `audit_events` | Full compliance view (`AuditorRequestView`) + complete `audit_events` timeline | Zero write/mutation endpoints (strictly read-only) |

### 6.3 PHI Access & Mutation Audit Logging (HIPAA § 164.312(b))

- **State-changing events** (committed in the same ACID transaction as the mutation):
  - `request.submitted`, `request.claimed`, `request.reassigned`, `request.unassigned`, `request.decided`.
- **PHI & Support Read events** (recorded before returning data):
  - `request.viewed` (records `actor_user_id`, `actor_role`, `request_id`, `correlation_id`, `metadata.projection_schema`).
  - `request.list_viewed` (records `metadata.returned_request_ids` & result count; queryable via `GET /api/v1/admins/audit-events` and `GET /api/v1/auditors/audit-events` using `idx_audit_events_metadata_gin`).
  - `audit_trail.viewed` and `submission_attempts.viewed` (audits every admin/auditor read of compliance and support endpoints).
- **Security / Access Denial events:**
  - `authz.denied` (records `actor_user_id`, `actor_role`, attempted `entity_id`, and sanitized reason code such as `coi_violation` or `patient_not_linked_to_practice`).

### 6.4 Zero-PHI Structured Logging & Error Hygiene

Application logs emitted to stdout / CloudWatch are strictly non-PHI infrastructure (`app/logging.py`):
- **Allowlist-Based `structlog` Processor (`redact_phi_allowlist`):** Every log record drops any key outside `SAFE_LOG_KEYS`:
  `timestamp`, `level`, `event`, `logger`, `correlation_id`, `http_method`, `route_template`, `status_code`, `duration_ms`, `actor_user_id`, `actor_role`, `practice_id`, `request_id`, `outcome`, `error_codes`, `attempt_count`, `outbox_id`, `error_type`.
- **Strictly Prohibited in Logs & Error Telemetry:** Request/response bodies, `clinical_note`, `high_units_justification`, `full_name`, `date_of_birth`, `diagnosis_code`, `procedure_code`, `denial_reason`, `internal_reviewer_notes`, raw SQL parameter bindings (`sqlalchemy.engine` clamped to `WARNING`, `uvicorn.access` disabled), and raw exception messages/tracebacks.
- **Immutability & Bounds (D-10):** `clinical_note` (`<= 10,000` chars) and `high_units_justification` (`<= 1,000` chars) are immutable after submission at both Pydantic and PostgreSQL trigger layers.
- **HTTP Security Headers:** `RequestContextMiddleware` attaches `Cache-Control: no-store`, `Pragma: no-cache`, and `X-Content-Type-Options: nosniff` on all `/api/*` responses (and on unhandled `500` responses).
- **Synthetic-Data-Only Guarantee:** All seed fixtures (`app/db/seed.py`), OpenAPI examples, and tests use 100% synthetic identifiers (e.g., `"Synthetic Alice Adams"`, NPIs `9990001001`–`9990001004`, `.invalid` webhook host).

---

## 7. Supportability & Partner API Design

### 7.1 `X-Request-ID` End-to-End Correlation

- `RequestContextMiddleware` accepts an inbound `X-Request-ID` matching `^[A-Za-z0-9._-]{1,64}$` or generates a UUIDv4.
- The correlation ID is bound to `structlog.contextvars`, echoed in the `X-Request-ID` response header on every response (2xx/4xx/5xx), embedded in every RFC 9457 Problem Details body (`correlation_id`), and persisted in `submission_attempts.correlation_id` (non-unique index) and `audit_events.correlation_id`.

### 7.2 Support Desk Diagnostics ("My Submission Didn't Go Through")

- **Admin Support Endpoint:** `GET /api/v1/admins/submission-attempts?correlation_id=...&practice_id=...&from=...&to=...&outcome=...` (requires `Permission.VIEW_SUBMISSION_ATTEMPTS`; every read writes a `submission_attempts.viewed` audit event).
- **Complete Failure-Path Capture:** An independent short DB session persists a `submission_attempts` row on **every** submission failure path — malformed JSON (`400`, `rejected_malformed`), Pydantic schema violations (`422`, `rejected_validation`), Gate 2 linkage failures (`403`, `rejected_authz`), Gate 3 domain errors (`422`, `rejected_validation`), and idempotency payload conflicts (`409`, `rejected_conflict`).
- **Zero-PHI Sanitization:** `submission_attempts.error_summary` stores **only sanitized `{code, pointer}` pairs** via `sanitize_error_items()` — never raw caller strings, `clinical_note`, `high_units_justification`, or patient demographics.

### 7.3 Two-Phase Gate, RFC 9457 Problem Details & Full-Error Aggregation

All `4xx`/`5xx` errors return `Content-Type: application/problem+json` following **RFC 9457**. Submission validation executes in strict phases (**D-06**):
1. **Gate 1 (Request Schema Syntax):** Malformed JSON (`400`) or Pydantic schema violations (`422`), recording a zero-PHI `submission_attempts` row in an independent session.
2. **Gate 2 (HIPAA Anti-Enumeration Linkage Check):** Verifies an active `patient_practice_links` row for `(practice_id, member_id)` on the practice-local date **BEFORE** ever reading `coverage_policies`. Unlinked or nonexistent members fail closed with `403 Forbidden` (`PATIENT_NOT_LINKED_TO_PRACTICE`).
3. **Gate 3 (Full Non-Short-Circuiting Domain Validation):** Once linkage is verified, evaluates every business rule simultaneously (nationwide DOS timezone window, active coverage on DOS, ICD-10-CM syntax, CPT/HCPCS syntax, duplicate `(code_system, procedure_code)`, units `1..999` and `>30` override) and returns all errors in one `422` response:

```json
{
  "type": "https://api.oxbridgehealth.example/problems/validation-failed",
  "title": "Prior authorization submission validation failed",
  "status": 422,
  "detail": "4 validation issues must be resolved before this request can be accepted.",
  "instance": "/api/v1/providers/requests",
  "correlation_id": "8f3c2b10-4b2a-4d3e-9a1b-2c3d4e5f6a7b",
  "errors": [
    {
      "code": "DOS_IN_PAST",
      "pointer": "/planned_date_of_service",
      "detail": "Planned date of service (2026-11-24) is before today (2026-11-25) in timezone America/New_York.",
      "remediation": "Submit a planned date of service on or after 2026-11-25 (retroactive reviews are not accepted via this API)."
    },
    {
      "code": "COVERAGE_INACTIVE_ON_DOS",
      "pointer": "/planned_date_of_service",
      "detail": "Member does not have active coverage on 2026-11-24.",
      "remediation": "Verify the member's active policy dates and update the planned date of service."
    },
    {
      "code": "UNITS_EXCEED_THRESHOLD",
      "pointer": "/procedures/1/units",
      "detail": "Procedure line 2 requests 45 units, exceeding the standard 30-unit typo threshold without justification.",
      "remediation": "Correct units to 30 or fewer, or set confirm_high_units=true with a non-empty high_units_justification if clinically intended."
    },
    {
      "code": "INVALID_DIAGNOSIS_CODE",
      "pointer": "/diagnosis_code",
      "detail": "Diagnosis code is not a valid ICD-10-CM format.",
      "remediation": "Provide a valid ICD-10-CM code matching pattern ^[A-Z][0-9][A-Z0-9](\\.[A-Z0-9]{1,4})?$ (e.g., M17.11 or U07.1)."
    }
  ]
}
```

### 7.4 Partner API Readiness (Race-Safe Idempotency, OpenAPI 3.1 & Versioning)

- **Race-Safe Idempotency (`Idempotency-Key`, D-07):** Scoped to `(practice_id, idempotency_key)` on `POST /api/v1/providers/requests` with 24-hour TTL and persisted **only on `201 Created`**. Fast-path lookup checks for an existing active key; under concurrent parallel retries, the composite PK ensures only one transaction commits while the losing transaction catches PostgreSQL `UniqueViolation` (`23505`), rolls back cleanly, re-reads the committed key, and replays `201 Created` (`Idempotent-Replayed: true`) if the canonical payload SHA-256 matches or returns `409 Conflict` (`IDEMPOTENCY_KEY_PAYLOAD_MISMATCH`) if it differs.
- **Self-Serve OpenAPI 3.1 Documentation:** FastAPI serves `/openapi.json`, `/docs`, and `/redoc`, normalized so every `4xx`/`5xx` response references RFC 9457 `ProblemDetails` (`application/problem+json`). Static contract snapshot at [docs/openapi.json](openapi.json) (24 paths, 25 operations, 50 schemas) is verified by automated tests.
- **Versioning & Compatibility:** Major version in URI path (`/api/v1/...`). Additive optional response fields remain backward-compatible; breaking schema changes ship under `/api/v2/...` with `Deprecation` and `Sunset` headers (RFC 8594).

### 7.5 Implemented Endpoint Surface (25 Operations Across 24 Paths)

| Persona | Method & Path | Capability (`Permission.*`) | Purpose |
|---|---|---|---|
| **Health** | `GET /health/live`, `GET /health/ready` | *(public)* | Liveness & PostgreSQL readiness probes (zero-PHI) |
| **Member** | `GET /api/v1/members/requests`, `GET /api/v1/members/requests/{request_id}` | `VIEW_OWN_REQUESTS` | List/view own requests via strict `MemberRequestView` |
| **Provider Office** | `POST /api/v1/providers/requests` | `SUBMIT_REQUEST` | Submit request (race-safe `Idempotency-Key`, two-phase gate, full `422` aggregation, `201` + `Location`) |
| **Provider Office** | `GET /api/v1/providers/requests`, `GET /api/v1/providers/requests/{request_id}` | `VIEW_PRACTICE_REQUESTS` | List/view requests submitted by caller's active practice(s) |
| **Reviewer** | `GET /api/v1/reviewers/queue` | `VIEW_REVIEW_QUEUE` | View COI-filtered unassigned queue (**non-clinical summary only**, no `clinical_note`) |
| **Reviewer** | `POST /api/v1/reviewers/queue/claim` | `CLAIM_REVIEW_REQUEST` | Atomically claim next eligible request (`SKIP LOCKED`, `planned_date_of_service ASC, created_at ASC, id ASC`, COI-excluded; returns `200` or `204`) |
| **Reviewer** | `POST /api/v1/reviewers/requests/{request_id}/claim` | `CLAIM_REVIEW_REQUEST` | Atomically claim specific unassigned request by ID (conditional `UPDATE` + COI check) |
| **Reviewer** | `GET /api/v1/reviewers/requests`, `GET /api/v1/reviewers/requests/{request_id}` | `VIEW_ASSIGNED_REQUESTS` | View full clinical details for requests assigned to or previously decided by caller (COI-checked) |
| **Reviewer** | `POST /api/v1/reviewers/requests/{request_id}/decision` | `DECIDE_REQUEST` | Atomically decide all procedures + audit + outbox enqueue |
| **Ops Admin** | `GET /api/v1/admins/requests`, `GET /api/v1/admins/requests/{request_id}` | `VIEW_ALL_REQUESTS` | Unrestricted read across all requests |
| **Ops Admin** | `POST /api/v1/admins/requests/{request_id}/reassign` | `REASSIGN_REQUEST` | Reassign, direct-assign, or unassign request with COI check & mandatory reason (**D-09**) |
| **Ops Admin** | `GET /api/v1/admins/requests/{request_id}/audit-events` | `VIEW_AUDIT_TRAIL` | Full immutable compliance timeline for one request ("who did what, and when") |
| **Ops Admin** | `GET /api/v1/admins/audit-events` | `VIEW_AUDIT_TRAIL` | Filterable global compliance search (`request_id`, `actor_user_id`, `action`, `correlation_id`, metadata lookup for `request.list_viewed`) |
| **Ops Admin** | `GET /api/v1/admins/submission-attempts` | `VIEW_SUBMISSION_ATTEMPTS` | Support desk zero-PHI diagnostic search by `correlation_id` or `(practice_id, from, to, outcome)` (audited read) |
| **Ops Admin** | `GET /api/v1/admins/reviewers/workload` | `VIEW_REVIEWER_WORKLOAD` | Wishlist: per-reviewer open `in_review` count (including `0`-load reviewers) + `unassigned_queue_count` |
| **Ops Admin** | `POST /api/v1/admins/notifications/{outbox_id}/replay` | `REPLAY_NOTIFICATIONS` | Wishlist: replay dead-lettered partner webhook notification |
| **Auditor** | `GET /api/v1/auditors/requests`, `GET /api/v1/auditors/requests/{request_id}`, `GET /api/v1/auditors/audit-events`, `GET /api/v1/auditors/requests/{request_id}/audit-events` | `VIEW_ALL_REQUESTS`, `VIEW_AUDIT_TRAIL` | Strictly read-only compliance projections (zero mutation permissions) |

---

## 8. Wishlist Design (Implemented)

### 8.1 Provider Office Decision Notifications (Transactional Outbox -> Signed Webhooks)

1. **Transactional Atomicity:** Inside `DecisionService.submit_decision()`, the same PostgreSQL transaction that commits procedure decisions and `audit_events` inserts one row into `notification_outbox` (`event_type = 'prior_auth.decided'`, `status = 'pending'`) whenever the submitting practice has a configured `webhook_url`.
2. **HIPAA-Safe Thin Webhook Payload:** Carries event metadata only (no clinical notes, diagnosis, or patient demographics):
   ```json
   {
     "event_id": "019363f2-7c90-7b11-8e2a-9c4f1d2e3a4b",
     "event_type": "prior_auth.decided",
     "occurred_at": "2026-11-25T15:30:00Z",
     "request_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
     "request_number": "PA-2026-000142",
     "status": "partially_approved",
     "details_url": "/api/v1/providers/requests/a1b2c3d4-e5f6-7890-abcd-ef1234567890"
   }
   ```
   The partner authenticates to `details_url` over TLS to retrieve the authorized `ProviderRequestView` (which is itself PHI-read audited).
3. **Cryptographic Signing & Retry Policy (`app/services/notification_service.py`, `app/worker.py`):**
   - Worker polls `notification_outbox` with `SELECT ... FOR UPDATE SKIP LOCKED WHERE status = 'pending' AND next_attempt_at <= now() LIMIT 20`. Rows remain `pending` under the row lock until updated (`delivered`, rescheduled `pending`, or `dead_letter`), preventing stuck rows on crash.
   - Signs each POST with `X-Oxbridge-Signature: t=<unix_ts>,v1=<hex(HMAC-SHA256(secret, f"{t}.{raw_body}"))>` and `X-Oxbridge-Event-Id: <event_id>`.
   - Retries non-2xx / timeout failures with exponential backoff (`10s -> 60s -> 5m -> 30m -> 2h`). After `max_attempts` (default `5`), marks `status = 'dead_letter'` for Ops Admin replay via `POST /api/v1/admins/notifications/{outbox_id}/replay`.

### 8.2 Reviewer Open-Workload Aggregation (Team Leads / Ops Admins)

- **Endpoint:** `GET /api/v1/admins/reviewers/workload` (`Permission.VIEW_REVIEWER_WORKLOAD`).
- **Core Query:** Uses a `LEFT JOIN` from active reviewers so reviewers at `0` open load still appear, backed by partial index `idx_pa_requests_open_reviewer`:
  ```sql
  SELECT
      u.id AS reviewer_id,
      u.display_name,
      u.clinical_credential,
      COUNT(r.id) AS open_request_count,
      MIN(r.assigned_at) AS oldest_assigned_at
  FROM users u
  LEFT JOIN prior_auth_requests r
      ON r.assigned_reviewer_id = u.id
     AND r.status = 'in_review'
  WHERE u.role = 'reviewer'
    AND u.is_active = TRUE
  GROUP BY u.id, u.display_name, u.clinical_credential
  ORDER BY open_request_count DESC, u.display_name ASC;
  ```
- **Response Envelope:** Returns `reviewers[]` plus `unassigned_queue_count` (count of `status = 'submitted'`).

---

## 9. Finalized Business Rules & Decision Register (`D-01`–`D-14`)

All 14 ambiguous or potentially conflicting business requirements were finalized and implemented consistently across API projections, domain rules, and PostgreSQL invariants:

| ID | Topic | Status | Implemented Decision | Alternatives Considered |
|---|---|---|---|---|
| **D-01** | **Member & Office Denial-Reason / Internal-Note Visibility** | **Decided & Implemented** | **Two-tier separation + strict member minimalism:** Members see ONLY per-procedure `decision` (`pending`/`approved`/`denied`) — NEVER `clinical_note`, `denial_reason`, `denial_reason_code`, `internal_reviewer_notes`, or `decision_summary`. Provider Offices see their own `clinical_note` + official `denial_reason`/`denial_reason_code`, NEVER `internal_reviewer_notes`. Reviewers/Admins/Auditors see full context within scope. | Expose a curated member-safe denial summary to Members; or hide `denial_reason` from Offices too. |
| **D-02** | **>30 Units Threshold ("Almost Always a Typo")** | **Decided & Implemented** | **Soft-block with explicit opt-in override + hard cap `999`:** reject `units > 30` by default (`422 UNITS_EXCEED_THRESHOLD`), accept up to `999` only when `confirm_high_units: true` and non-empty `high_units_justification` are supplied, and persist `high_units_flagged = true` for reviewer visibility. | Unconditional hard block rejecting any `units > 30`. |
| **D-03** | **Nationwide DOS Timezone Window ("Maine to Hawaii")** | **Decided & Implemented** | Evaluate against **`practices.timezone`** (with optional caller `service_timezone` override validated against `zoneinfo.available_timezones()`, snapshotted in `submission_timezone`): `local_today <= planned_date_of_service <= add_one_calendar_year(local_today)` (same-day inclusive; Feb 29 clamped to Feb 28). | Block same-day (`DOS > local_today`); or evaluate in UTC. |
| **D-04** | **Physician Conflict of Interest (COI) Scope & Enforcement** | **Decided & Implemented** | **Individual clinician — any active OR historical row** in `clinician_patient_relationships` PLUS `reviewer_id != submitted_by_user_id`; enforced across **all 5 choke points** (queue listing, claim-next/claim-by-id, admin reassignment, reviewer detail read `403`, decision submission) AND backed by `trg_check_reviewer_coi`. | Active + 365-day cooling-off window only; or practice-wide COI exclusion. |
| **D-05** | **Whole-Request Status Rollup on Mixed Decisions** | **Decided & Implemented** | **5-state lifecycle:** `submitted`, `in_review`, and 3 immutable terminal states: `approved` (all approved), `partially_approved` (mixed), `denied` (all denied), verified by `trg_require_decision_audit`. | Single terminal status `decided` with outcomes only on procedures. |
| **D-06** | **HIPAA AuthZ vs. Validation Aggregation Gate** | **Decided & Implemented** | **Two-phase gate:** verify active `patient_practice_links` FIRST -> fail closed `403 PATIENT_NOT_LINKED_TO_PRACTICE` before ever reading `coverage_policies`; once linked, run full non-short-circuiting `422` aggregation across all business rules. | Evaluate coverage even on unlinked patients (HIPAA enumeration violation — rejected). |
| **D-07** | **Duplicate Submissions & `Idempotency-Key`** | **Decided & Implemented** | Optional (partner-recommended) **`Idempotency-Key` header** on `POST /api/v1/providers/requests`, scoped per `(practice_id, idempotency_key)`, 24h TTL, SHA-256 payload check, race-safe PK conflict recovery, persisted **only on `201` creations** (matching hash replays `201` + `Idempotent-Replayed: true`; mismatch returns `409`). | Hard deduplication on `(member_id, procedure_code, planned_date_of_service)`. |
| **D-08** | **Temporal Validity (Coverage vs. Patient–Practice Linkage)** | **Decided & Implemented** | **Coverage:** active on `planned_date_of_service` (`status = 'active'`, `effective_from <= DOS <= effective_to`), snapshotted in `prior_auth_requests.coverage_policy_id`. **Patient–practice link:** active on the submission date in the practice's local timezone. | Require patient–practice linkage active on `planned_date_of_service` as well. |
| **D-09** | **Reviewer & Admin Queue Workflow & Credentials** | **Decided & Implemented** | Support both **`claim` next** (`SKIP LOCKED`, ordered by `planned_date_of_service ASC, created_at ASC, id ASC`, returning `200` or `204`) and **`claim-by-id`**; disallow reviewer self-release; Ops Admin supports **reassign**, **direct-assign**, and **unassign** (all with COI check & mandatory reason); reviewer queue returns **non-clinical summary only** while detail reads scope to own assigned/decided; model `clinical_credential` (`nurse`/`physician`) with equal v1 permissions. | FIFO-only ordering; restrict Admin strictly to `in_review -> in_review`; restrict denials to `physician` only. |
| **D-10** | **Clinical Notes & High-Units Justification (Mutability, Size, PHI)** | **Decided & Implemented** | Immutable post-submission (DB trigger enforced), bounded (`clinical_note <= 10,000` chars; `high_units_justification <= 1,000` chars), zero presence in logs/error summaries/audit metadata, strictly excluded from `MemberRequestView` and pre-claim queue. | Allow editing `clinical_note` while `submitted` with versioned history. |
| **D-11** | **Auth Token Format & Local Evaluation UX** | **Decided & Implemented** | Standard **`Authorization: Bearer <JWT>`** (HS256 locally + `scripts/mint_token.py`; JWKS-ready `TokenVerifier` for AWS). Every request verifies DB `users.is_active = TRUE` **and** `claims.role == user.role`. | Unsigned `X-User-Id` header or static opaque token map. |
| **D-12** | **Clinical Code Validation & Duplicate Procedures** | **Decided & Implemented** | Uppercase-normalized strict regexes (`app/domain/codes.py`): **CPT** `^\d{5}$` or `^\d{4}[FTU]$`; **HCPCS** `^[A-V]\d{4}$`; **ICD-10-CM** `^[A-Z]\d[A-Z0-9](\.[A-Z0-9]{1,4})?$` (permits `U07.1`); reject duplicate `(code_system, procedure_code)` within one request (`uq_proc_request_code`). Extensible `CodeValidator` seam for future reference tables. | Seeded allowlist table of codes; or permit duplicate identical codes on one request. |
| **D-13** | **Granular Capabilities for Support Desk, Team Leads & Auditors** | **Decided & Implemented** | Authorize via granular **`Permission.*` capabilities** mapped from canonical roles (`member`, `provider_staff`, `reviewer`, `ops_admin`, `auditor`), assigning Support Desk & Team Lead capabilities to `ops_admin` in v1 and shipping `auditor` strictly read-only. | Create 7 separate roles upfront in v1. |
| **D-14** | **Reviewer Identity Privacy** | **Decided & Implemented** | **Hide individual reviewer identity** (`assigned_reviewer_id`, `decided_by_user_id`) from both `MemberRequestView` and `ProviderRequestView`; retain full attribution in PostgreSQL and expose to Reviewers (own), Ops Admins, and Auditors. | Expose `decided_by_user_id` to Provider Offices. |
