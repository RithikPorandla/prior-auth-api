# Running Locally

> [README](../README.md) · [Running locally](running-locally.md) · [Decisions](decisions.md) · [Review response](review-response.md) · [System design](system-design.md) · [AI usage](ai-usage.md)

## Prerequisites

- **Docker & Docker Compose v2** (for PostgreSQL 16, API container, and outbox worker)
- **Python 3.12** and **[`uv`](https://docs.astral.sh/uv/)** (for running local CLI helpers, walkthrough demo, tests, and linters)

## Step 1: Boot the Full Stack (PostgreSQL 16 + API + Outbox Worker)

```bash
docker compose up --build
# Or run detached via Makefile:
make up
```

Default ports are **`8000`** (API) and **`5432`** (PostgreSQL), configurable via `APP_PORT` and `POSTGRES_PORT` (see [.env.example](../.env.example)). On startup, `scripts/entrypoint.sh` automatically applies Alembic migrations (`alembic upgrade head`) and loads the idempotent synthetic seed dataset (`python -m app.db.seed`).

Verify the stack is healthy:

```bash
curl -s http://localhost:8000/health/live
curl -s http://localhost:8000/health/ready
```

## Step 2: Explore Interactive Docs & Mint Dev JWTs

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

### Seeded Synthetic Scenarios (`app/db/seed.py` — 100% Synthetic Data)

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

## Step 3: Run the End-to-End Live Walkthrough

With the API running on `http://localhost:8000`:

```bash
uv run python scripts/demo_walkthrough.py
```

The walkthrough exercises all 9 flows end-to-end: health probes, Gate 3 full `422` error aggregation, Gate 2 `403` anti-enumeration, Ops Admin zero-PHI Support Desk lookup, multi-procedure `201` submission + `Idempotent-Replayed`, Dr. Rivera COI exclusion + non-clinical queue, Admin workload + COI `409` block + reassignment, atomic `partially_approved` decision + `409` finality, and Member vs. Provider vs. Admin vs. Auditor projection and audit-trail verification.

## Step 4: Run Tests, Linting & Type Checking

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

## AWS Runnability Summary

The multi-stage [Dockerfile](../Dockerfile) runs as a non-root user (`appuser`) with built-in `/health/live` checks and maps cleanly to AWS without code changes:
- **Compute:** ECS Fargate or App Runner (Multi-AZ stateless FastAPI tasks behind ALB + AWS WAF enforcing TLS 1.3).
- **Database:** Amazon RDS for PostgreSQL 16 (Multi-AZ, KMS encryption at rest, `rds.force_ssl=1`, least-privilege `pa_app` DB role with `REVOKE UPDATE, DELETE, TRUNCATE ON audit_events`).
- **Secrets & Identity:** AWS Secrets Manager for DB credentials, webhook HMAC keys, and IdP JWKS config; swap `LocalHS256JwtVerifier` for a `JWKSJwtVerifier` implementing `app/auth/verifier.py`'s `TokenVerifier` protocol.
- **Observability & Partner Webhooks:** CloudWatch Logs ingesting zero-PHI stdout JSON; Transactional Outbox polled by an ECS worker or bridged via EventBridge Pipes + SQS (with DLQ) to a webhook delivery worker.
