# CW Commercial Readiness Maintenance Register

Scope: the owner-authorized reliability incidents CW-GOV-002, CW-PLAN-001/002,
CW-READY-001, CW-STATE-001, CW-REVIEW-002/003. CW is the product under test;
this register is not a CW workflow or release approval.

| Incident | Finding / root cause | Code and regression evidence | Status |
|---|---|---|---|
| CW-EXEC-001 | Long prompts were previously placed in argv; accepted 0.18.4 base transports them on stdin. | Existing `tests/test_codex_adapter.py` large/Unicode/argv-leak tests. | Preserved; focal tests pass. |
| CW-GOV-001 | Legacy supersession recovery is in accepted 0.18.4 base. | Existing `tests/test_plan_revisions.py` historical and supersession integrity tests. | Preserved; focal tests pass. |
| CW-HIST-001 | Historical rebaseline event rendering is in accepted 0.18.4 base. | `tests/test_mcp_runtime.py::MCPRuntimeTests.test_official_cw_history_reads_rebaseline_proposal_event`. | Preserved; focal test passes. |
| CW-REVIEW-001 | Codex 0.177.4 reviewer `agent_message.phase` support is in accepted 0.18.4 base. | `tests/test_reviewer_infrastructure_isolation.py` sanitized 0.177.4 event regression. | Preserved; focal test passes. |
| CW-GOV-002 | `review --dry-run` shared a parser flag with read-only recovery previews, but the normal semantic/human approval path ignored it and created a real gate. | Reject unsupported dry-run combinations before project access; regressions snapshot runtime metadata and ensure no planner/reviewer is launched. | Implemented; focal tests pass. |
| CW-PLAN-001 | Planner prompt and provider schema under-specified literal paths, permitted commands, and reference constraints relative to semantic validation. | Prompt/schema strengthened; backend and Completion Contract shape checks now reject invalid IDs/references and duplicates; regressions cover glob and shell command errors. | Implemented; focal tests pass. |
| CW-PLAN-002 | No supported deterministic import path existed for a structured plan in a newly initialized project. | `cw plan import --file …` validates the same workflow/plan contracts, bounds and hashes the source, records provenance, and only creates `PROPOSED`; tests cover valid, malformed/unsafe, duplicate, symlink, and no-partial-state cases. | Implemented; focal tests pass. |
| CW-READY-001 | Retry could not replace invalid readiness or stale sessions because session creation rejected existing runtime files; early context validation also blocked recovery. | Retry admits only a narrow recoverable readiness mismatch, reruns only declared deterministic checks, preserves old inputs under `.cw/readiness-history/`, and emits a recovery receipt before review resumes. | Implemented; missing/invalid readiness focal tests pass. |
| CW-STATE-001 | Recovery paths need fail-closed eligibility and transactional state/file restoration around readiness regeneration. | Readiness recovery is lock-scoped, refuses live sessions, snapshots state/files, restores active inputs on failure, and preserves counters/history; state/gate/revision transaction regressions and the final full suite pass. | Implemented; final suite passes. Abrupt process-loss fault injection is not separately demonstrated. |
| CW-REVIEW-002 | Reviewer prompt included the final Completion Contract without sufficiently distinguishing current phase criteria from future phase requirements. | Reviewer mandate now says to evaluate the active phase criteria, retain applicable global safety checks, and not reject an earlier phase solely for pending future work. | Implemented; prompt contract tests pass. |
| CW-REVIEW-003 | Retry output copied the recovered infrastructure error into `classification`, contradicting the semantic review result and persisted state. | Output now reports `SEMANTIC_REVIEW` separately from `recovered_error_code`; regression checks CLI result against state and history. | Implemented; focal test passes. |

## Final candidate evidence

- The exact final source commit is embedded in the release archive's
  `BUILD.json` and the release handoff report.
- Final full `make check`: 1,035 tests passed, 2 skipped; documentation,
  public-version, synthetic-demo, plugin, remote, staging, and package checks
  passed on Linux x86_64.
- Synthetic DEMO-001 and DEMO-002 passed using local Codex fixtures. No real
  Codex service was called.
- Independent review passed for the final plan-import fix and its regressions.
  It noted a non-blocking TOCTOU limitation if a local attacker concurrently
  replaces the receipt directory after validation.
- The Core release archive, wheel, and sdist were built and tested in isolated
  environments; update, rollback, and re-update from the accepted 0.18.4
  artifacts passed.

## Verification limits

The candidate is locally validated on Linux x86_64 only. No real Codex
acceptance or Windows/macOS CI evidence is claimed. These limits prevent a
commercial compatibility claim for those environments.
