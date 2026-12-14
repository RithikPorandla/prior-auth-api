# How AI Was Used

> [README](../README.md) · [Running locally](running-locally.md) · [Decisions](decisions.md) · [Review response](review-response.md) · [System design](system-design.md) · [AI usage](ai-usage.md)

## Workflow & Direction

AI coding assistants were used deliberately under an **architecture-first, adversarial-verification workflow**:
1. **Design Before Code:** Authored the full system architecture, PostgreSQL ERD, trigger invariants, and 14-item decision matrix in `docs/system-design.md` before writing a single application line.
2. **Parallel Layer Isolation:** Implemented cleanly separated modules — database schema/migrations/seed, pure domain/policy/auth logic, repositories/ACID services, role-scoped FastAPI routers/OpenAPI export, and the automated test suite — enforcing `ruff` and `mypy` at every step.
3. **Adversarial Verification:** Directed dedicated design review and test suites to actively try breaking HIPAA boundaries (PHI canaries, cross-tenant BOLA), raw-SQL PostgreSQL invariants, and multi-threaded concurrency races.

## Concrete Mistakes & Gaps Caught During Review and Changed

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
