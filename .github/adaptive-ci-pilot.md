# Adaptive CI/CD pilot

Status: isolated feature branch, not approved for integration. Parent: 406a3e96b737340cc11c050e3bbdca0bdcfe51f0.

Phase 2 moves only static link, source-link policy and navigation checks from
the five Python matrix jobs to the existing Documentation job for PRs targeting
dev. Those checks already execute there; all five full unit suites, CLI/error
reference, public version, demo and plugin/remote controls remain in the
matrix. Pushes and staging/release/prod PRs still use make check; the native
matrix is untouched. No job skips, check-name changes, privilege changes or
branch protection changes. The observer remains advisory.

Q-SEC / ENG-06/07/08: do not infer acceptance from the shadow classifier.
Preserve documentation job as required; verify external protection before
merge. Q-PERF / Q-ECO: 3 static commands x 5 avoided repetitions = 15 fewer
direct invocations per dev PR. Runner minutes and billing N/D. Q-RES:
fallback full check outside dev PRs; exact pre/post dry-run command multiset
for make check and make docs-check. Full command order changes by grouping
static documentation checks last, not their coverage. Isolated local tests
18/18 with Python 3.12: five new target/workflow regressions and 13 classifier
tests. No full Core suite or GitHub acceptance run. Review any dependencies
on ordering or interpreter-specific behavior; compare real outcomes before
approval. Roll back with a reviewed revert of this isolated commit.

Do not open or merge the PR while 0.20.0 promotion remains active. Before
any documentation-only job omission, implement and approve a trusted gate,
validated impact policy and fail-closed evidence; never authorize from PR
controlled data or a skipped status alone.

## Phase 3 — offline Quality Gate, shadow contract

The inventory is exactly 10 CI and 4 Platform Acceptance jobs. The evaluator
in scripts/ci_quality_gate.py receives a normalized evidence envelope. It
binds each observation to a repository, event, target, base/head and actual
checked-out merge/tree identities, policy digest, workflow digest, run/attempt
and unique job identity. No unknown, missing, duplicate, skipped, neutral,
queued, cancelled or non-successful job can complete the observation. Older
successful attempts may be represented only by a future authenticated
effective-job adapter, not by accepting untrusted historical JSON.
The impact recommendation is advisory; even editorial candidates require
all 14 observations today. COMPLETE_OBSERVATION is not a gate grant; both
authorization flags are always false. A malformed or unavailable input
returns BLOCKED. No workflow integration, GitHub permissions or protected
checks change in this phase.

Q-SEC / SEC-02/03 and ENG-06/07/08: reject mismatched identities and closed
schemas; the offline module cannot authenticate the input, derive the expected
policy from a trusted source, validate actual checkout provenance, or verify
the effective latest job view. A production gate must perform those
operations outside the PR author's control. A contributor-editable script,
an Actions success status for a skipped job or a manifest supplied by a PR
must never be used to approve omissions. Use an independently controlled,
required workflow/check integration after inspecting actual branch settings.
No secret or write-enabled execution of PR code. Q-PERF/ECO: the evaluator is
deterministic and makes no network or AI calls; no runner savings claimed.
Q-RES: all unknowns fail closed, keep promotion certification unchanged.

Next: validate the trusted collection and enforcement architecture, collect
actual checkout/runner/toolchain identities from native jobs, test adversarial
and stale evidence in a sandbox, and independently review policy/required-check
migration. Never activate documentation-only routing before these steps.
