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

## Completion candidate — safe optimizations and explicit activation boundary

### Implemented on this branch

- P0 classification and gate: shadow only; hypothetical editorial route leaves
  Documentation and proposes 13 omissions from the *existing* 14 jobs (a
  production solution also needs classification and an independent required
  gate, so goal is 3 jobs total). No omissions have been authorized.
- P1 dev PRs: links, source-link policy and navigation checks now run once in
  the dedicated Documentation job instead of six times. The five matrix
  suites and contract/version checks remain. Fifteen direct command invocations
  avoided per dev PR when this candidate is integrated. Full promotion commands
  still run with identical inventory. No measured runner-minute saving yet.
- Secure fixture cache: cache only three public historical blobs in dev PRs,
  opt-in only via CW_CI_PUBLIC_FIXTURE_CACHE=true after a benchmark, no
  restore-key fallback, no publish cache and no secrets. Every byte stream
  is SHA-256 verified before use. Corruption or cache service failure falls
  back to secure downloads; a bad download fails instead of passing. Original
  compatibility validators remain. Warm hit avoids up to three downloads;
  total fixture transfer 1,154,998 bytes from GitHub release metadata,
  so cache overhead may outweigh savings; real hit rates/timing N/D. No claim of locked transitive dependencies;
  general pip/npm/Docker caching remains deferred until hashed/locked inputs
  and a comparable cold/warm experiment justify it (cache is not evidence).
- Native matrix: split its costly combined block into six named steps with
  unchanged shell, environment, commands and order. All four native platforms,
  installed-wheel, installers and recovery coverage remain. This is profiling,
  not a claim that tests are independent of OS; remove repetitions only after
  test-ID inventory and positive/negative coverage mapping show equivalence.
- Read the Docs and manual Real Codex inputs: use environment variables and
  validate the version/project format; Codex accepts an exact stable numeric
  version. No invocation of real Codex. Release remains read-only except the
  existing publish job. RTD sync is a separate job after verify, while publish
  needs both verify and RTD success. This adds one Linux job per release but
  supports retry after RTD failure without rebuilding when verified artifact
  is still available; expired/missing artifacts require full verification.
  Publication ordering and asset allowlist unchanged.
- Read-only snapshot tool: python -m scripts.ci_github_snapshot --pr NUMBER
  --ci-run RUN_ID --platform-run RUN_ID. One GET per PR/run/job list, no
  polling. GitHub run metadata is not actual checkout attestation, so tool
  reports BLOCKED even with 14 observed successes. It never writes checks.
- Reuse policy: compare complete job input identity and successful source
  status, including exact base/head/merge/tree, policy and workflow digests,
  runner, tools, dependency, test and environment digests. Compatibility is
  advisory; identical tree alone cannot authorize reuse, e.g. marketplace
  test uses PR head. No cross-promotion evidence is accepted by this code.

### Mandatory activation sequence (not performed)

1. Verify current required-check names and branch/ruleset policy with a
   maintainer-admin read. On a personal repository, do not assume organization
   required-workflow rulesets are available. Decide a genuinely independent
   trusted required check (supported ruleset-controlled workflow or separately
   controlled GitHub App). A check name alone or a contributor-editable caller
   is not a trusted boundary. No pull_request_target execution of proposed code.
2. Review dependencies of the four editorial candidate paths and the exact
   changed content. Preserve README/package/version, contracts, governance,
   security documents, workflow, manifests, symlinks, unknowns as full. Record
   human scope approval for changes that affect normative instructions.
3. Run shadow observations on representative PRs (10 editorial and 10
   material/mixed as initial sample). Use actual tested merge tree, checked-out
   identity and verified workflow provenance. Authenticate each job observation
   via an independently controlled evidence collector. Verify artifact digests
   against authenticated run, workflow, effective attempt and conclusion.
   No secrets or write-token in untrusted jobs. Derive expected policy and
   fingerprints independently, never accept them solely from PR JSON.
4. Only after independent review and maintainer acceptance, migrate required
   checks to the independent gate. Gate runs on every relevant change, checks
   exact PR head/base and provenance, and fails closed on missing/stale,
   unexpected, failed, cancelled or skipped required jobs. A deliberately
   not-required operation is recorded as NOT_REQUIRED, never PASS. Enforce
   safe rollback by re-establishing the old required checks before disabling
   the new gate. Keep all 14 official controls until migration is validated.
5. Activate docs-only routing in dev first; evaluate post-merge pushes with
   independently verified before/after inputs, not merely previous PR status.
   Promotions remain full until an explicit, approved policy for equivalent
   evidence is validated. Preserve SHA-bound human authorization and
   fresh base/head snapshot in every promotion. For future cross-promotion
   reuse, prove test-specific input equivalence rather than dropping context
   fields; attest exact tree, policy, workflow, OS, toolchain, dependencies,
   test IDs, context-dependent inputs and source trust.
6. Measure runner-active vs queue time, cold/warm cache, canceled/retried jobs,
   docs-only vs material PRs, quality and recovery on comparable candidates.
   Baseline 28.4 runner-min per full 14-job cycle from the earlier four-run
   sample. 30–45% overall reduction and 14→3 jobs on editorial changes
   are objectives, not measured results. Record cost and token data N/D where
   unavailable. No agent polling. Rollback by reviewed revert once safe.

The branch candidate is not a release, not deployed and not authorization
to skip checks. Final integration readiness remains PARTIAL until the
release freeze ends, independent review and full GitHub acceptance complete,
and the trusted enforcement and policy migration are proven. No change to
existing publication or four branch tips is authorized by this document.

### Candidate acceptance record (local, 24 December 2026)

52 pilot regressions passed on an isolated Python 3.12 fixture containing
the exact changed scripts/Makefile/workflows; four existing release hygiene
checks also passed against the candidate (56 focused tests total).
All five workflow YAML files and applicable Bash scripts parsed; PowerShell
execution, real network cache hit/miss and full repository suite not run.
The GitHub API reported the three immutable fixture digests matching the
pinned values. The one-shot PR #140 observation reported 13/14 successes,
ARM64 not successful, and provenance/trusted-policy not attested. No polling.
Protection endpoint returned 403; accessible repository ruleset list was
empty. This does not establish absence of branch protection. No branch
settings changed. No acceptance or actual measured wall-time/cost claim.

### Reproducible baseline follow-up

The benchmark computation is now executable in scripts/ci_run_metrics.py
and the selected eight-workflow historical snapshot is in
.github/ci-benchmark/baseline-0.20.0.json. The accounting deduplicates
three carried job records despite GitHub creating new IDs on a selective
retry; the canceled unassigned ARM64 record is preserved separately.
Reproduction: 6,809 runner-active seconds over four complete pairs,
2,113 seconds of known queue intervals summed across assigned jobs and
902 seconds of elapsed unassigned cancellation. These are not billed
minutes or end-to-end wall time. See .github/ci-benchmark/README.md for
source IDs, sample limitations and future controlled comparison. The
combined isolated suite now passes 59 tests; no new GitHub acceptance
has been run and no actual optimization saving has yet been measured.

### Experimental hosted validation

An isolated push workflow, Adaptive CI Shadow Pilot, is restricted to
feat/adaptive-ci-cd. It uses one Ubuntu runner, read-only repository
permissions, pinned actions, no persisted checkout credentials, no secrets,
and a ten-minute execution limit. It does not run on the four promotion
branches or any PR, and it cannot publish or grant an official check.
The targeted tests include 20 synthetic two-parent Git merge scenarios
(10 editorial combinations and 10 material/mixed cases). These are fixtures,
not the 20 representative real PR observations required for activation.
The branch workflow exercises the focused CI policy suite on GitHub if
scheduled; it is not native platform or full repository acceptance.

### Hosted result and historical PR screen (24 December 2026)

[Run 51567033579](https://github.com/Queopius/cw/actions/runs/51567033579)
completed successfully at 986e07216aa463d72dfef4c13c69253dade61863.
Job 159376128524 logged 62 passing targeted tests in 1.850 s, including
the two synthetic ten-scenario groups. The job timestamps show nine
seconds of assigned runner activity and three seconds of known queue
time. These are pilot-only timings, not results from an optimized full
CI cycle and not a comparable savings measurement.

Read-only retrospective: the closed PR list targeting dev returned 39
records (38 merged, one closed unmerged). All changed-file pages were
retrieved, including page two for #136. The normalized path/status
inventory is in .github/ci-benchmark/history-dev-pr-screen.json.
35 PRs changed paths outside docs/, one (#73) changed only
docs/early-adopter-program.md, and three (#123, #75, #69) had empty
file lists. None matches the current four-path editorial allowlist.
All 39 must retain full controls under this screening. This is path
screening, not a reconstruction of actual tested merge trees, file
modes, or authenticated historical job evidence. No real positive
editorial cohort was found; do not broaden the allowlist based on file
extensions alone. The 10+10 real-PR activation sample remains unmet.

Next: after release freeze, maintainer-admin must verify required-check
policy and identify an independent enforcement mechanism. Collect real
editorial cases without changing protected-branch checks; review exact
document dependencies and content. Until then the pilot remains shadow,
including promotions and documentation; no skips, merges or reuse are
authorized by this result.

### Independent governance decision proposal

See [ADR: independent Adaptive CI governance](adaptive-ci-governance.md).
The recommended candidate is a separately controlled GitHub App with a
source-bound check; its deployment, trusted evidence, settings, economics
and sandbox acceptance remain unverified. The ADR defines a 16-scenario
acceptance matrix and rollback ordering. No checks are disabled.

### Offline governance building blocks

The independent-governance preview and 21 new adversarial fixture tests are
implemented; 83 focused tests passed locally in an isolated candidate.
No actual App, check publisher, authenticated evidence collector or durable
delivery ledger is deployed. The existing official inventory remains full.
See [ADR](adaptive-ci-governance.md) for precise limits.

### Acceptance checkpoint (24 December 2026)

The exact prototype candidate b6d863a962ed2d3b28c00db9c2ac02ea5105564d
passed hosted run [51576172968](https://github.com/Queopius/cw/actions/runs/51576172968).
Job 159406609655 logged 83 targeted tests in 2.574 seconds (12 seconds
runner-active). Local and remote targeted suites pass; no full repository
or multiplatform acceptance ran on this experimental revision.

Branch metadata now confirms all four branches are protected and advertise
the same 14 required check contexts, source app_id 15368. dev reports
enforcement_level everyone; staging, release and prod report non_admins.
The direct admin protection endpoint still returned 403; strict base
freshness, direct-push restrictions, and other bypass settings are not
verified. Empty exposed ruleset list does not imply absent protection.
See .github/ci-benchmark/acceptance-checkpoint.json for normalized evidence.

Founder decision: defer the independent GitHub App. Keep its offline
prototype; do not install or deploy a service. Acceptance and activation
remain the current phase, before cross-promotion reuse. The historical
screen found zero eligible editorial cases among 39 closed dev PRs; no
new actual PR against protected branches is authorized during release
freeze. Full 14 controls remain mandatory. No automatic editorial omission
or cross-promotion reuse may be activated on this record. The release tag
lookup is 404 and PR #140 is still open; do not make protection changes.
