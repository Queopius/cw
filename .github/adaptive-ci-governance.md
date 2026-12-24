# ADR: independent Adaptive CI governance (proposed)

Status: PROPOSED — no deployment, no check assignment, no authorization to skip.
Date: 2026-12-24. Scope: Queopius/cw (public, personal owner; repository ID 1332241344).
Release freeze: keep dev, staging, release, prod and PR #140 intact.

## Decision and alternatives

Candidate preferred: a dedicated CW Quality Gate GitHub App, with its evaluator
and policy registry held outside the contributor-editable repository. The
App publishes a single uniquely named check tied to its own numeric App ID.
The maintainer must bind the required check to that specific source, not
"any source". This is an enforcement proposal, not an installed App.

| Option | Assessment |
| --- | --- |
| Job in the PR's workflows | Reject as sole trusted enforcement: the PR can edit the job, policy and dependencies. |
| Required workflow at organization/enterprise level | Consider only if repository/account eligibility and isolation are confirmed. The current repository is personal. |
| Separate GitHub App | Preferred: independent identity and permission boundary, test in a disposable repository first. Operational hosting, costs and maintenance remain open. |
| Manual maintainer verification | Safe interim with current checks and CW authorizations; not automation nor a substitute for future enforcement. |

The branch protection GET returned 403 under the connector, and the exposed
ruleset list was empty. These observations do not prove protection is absent.
No administrative modification is made. Neither the App nor a hosted service
is configured. A standalone artifact signature does not establish that the
tests really ran or that the workflow was approved.

## Responsibilities and trust boundaries

1. **Untrusted execution plane:** PR code, Git diffs, docs, workflow scripts,
   test logs, build artifacts and proposed manifests are untrusted. Existing
   Actions jobs have read-only tokens; no App credentials are provided.
   Do not execute PR scripts in a privileged collector, including via
   pull_request_target or workflow_run. In future, use disposable isolated
   test runners with no collector credentials and tightly bounded interfaces.
2. **Trusted control plane:** separately maintained deployable evaluator,
   versioned immutable policy registry, secret storage, independently reviewed
   test and workflow definitions. App identity is pinned by numeric ID.
   The evaluator uses authenticated GitHub API queries for immutable repository
   ID, PR, base/head and actual tested merge identity. No PR-provided expected
   digest or job inventory is trusted. Verify exact workflow ref/content,
   checked-out tree, commands and evidence provenance; if the trusted harness
   cannot establish actual checkout or test execution, block.
3. **Check publisher:** restricted to reporting the dedicated gate, never
   merging, pushing, publishing artifacts or altering governance. Proposed
   App scopes: metadata read, pull requests read, contents read, Actions
   read, Checks write (only if using Checks API; confirm expected-source
   selection in the sandbox, including whether Statuses write is needed for
   binding a status). No administration, contents write, repository secrets
   access or workflows write. Use installation-scoped short-lived tokens.
   Keep the private key and webhook secret in independent secret storage.
4. **Maintainer:** reviews the exact policy digest, independently approves
   normative content and workflow/policy modifications, verifies branch
   settings, and retains CW promotion authorizations. A new policy cannot
   authorize its own adoption. Use a last-known-good policy to evaluate
   policy-change candidates, with explicit separate approval before rollout.

## Event and evidence lifecycle

- Signed webhook deliveries (PR opened, reopened, synchronize, ready for
  review, base changes, workflow completion and check rerun requests as
  applicable) are signals, not authorization. Verify HMAC-SHA256 against
  raw request body in constant time, allowlist installation and repository
  IDs, limit payload sizes, deduplicate delivery IDs, and treat events
  arriving out of order as normal. Acknowledge and enqueue durable work;
  bounded retries and operator redelivery; no indefinite polling.
- Key a decision by repository ID, PR number, target branch, base SHA, head
  SHA, exact test merge SHA and tree SHA, policy digest and expected context.
  Subsequent evidence binds run ID, effective attempt, check/job ID, exact
  tested inputs and authenticated provenance. Distinct job names alone do
  not identify a trusted job. Pin actions and record actual runner/image,
  toolchain, dependency and test inventory digests.
- Classify from trusted Git object/diff operations, checking both
  contributor delta and tested merge delta. Empty, renamed, missing,
  malformed, type-changing, ambiguous, unknown or normative changes => FULL.
  Editorial route is an approved finite set with reviewed dependency closure;
  classification alone cannot determine semantics of arbitrary Markdown.
  Keep docs build, link and policy checks, plus any documented dependency
  controls. Do not equate docs-only with harmless.
- A success requires all mandatory evidence under the selected approved
  policy, not an artifact asserting success. Verify complete trustworthy
  latest attempt, no stale carried evidence, substitutions, policy changes,
  missing records, job failure, cancellation, neutral or skip. A future
  NOT_REQUIRED operation is recorded with exact reason and policy digest,
  never as a successful test. A required skip/neutral is not a pass.
- Fetch live PR and base refs again immediately before publication; invalidate
  on any drift. Bind the check to the GitHub-required exact candidate context
  (test merge vs head semantics verified on sandbox), enforce up-to-date
  base and restricted merges, and test the base/head race. Do not publish
  a successful head-only fallback if the merge context is missing. Avoid
  cross-PR status collision on a shared head. If the platform cannot enforce
  exact revision/context including the race, keep all current checks.
- Persist an append-only decision record (identity, expected inventory,
  observed results, rejected reasons, policy/version, timestamps and digest)
  with bounded retention, access control, and independent verification.
  No credentials or raw sensitive logs are stored. Duplicate events cannot
  override a newer decision; stale in-flight work cannot mark a new revision
  green. Fail closed if data, API, collector, App or policy is unavailable.
- The check must never emit a green/neutral/skipped conclusion on uncertainty.
  Use in-progress for pending verified work, failure/action-required for a
  confirmed block, and success only for a complete authoritative decision.
  Distinguish evidence results from human authorization to merge.

## Rollout and rollback contract

A. Keep the existing 14 controls on every current official cycle.
   Inventory actual required-check settings, restriction on direct pushes,
   admin/bypass behavior, strict/up-to-date branch policy and applicable
   merge strategy. Capture an exact read-only settings snapshot. The final
   gate is not enabled just because it has the same check name.
B. In a separate disposable sandbox, deploy the App and confirm source
   binding (numeric App ID), exact head/merge enforcement, provenance,
   negative and positive checks, no secrets exposed and failed/neutral/skip
   behavior. If a capability is unavailable, stop. No secret values in Git.
C. Collect 10 real editorial and 10 real material/mixed PR observations
   under shadow policy, including independent human review and full tests.
   Historical review found no allowlisted editorial candidates among 39 PRs.
   Do not fabricate missing positive cases or implicitly widen policy.
D. Add the independently authenticated check while retaining the existing
   checks, then prove it blocks correctly with a real integration candidate.
   Verify settings and exact identities before every transition. Only after
   authorized acceptance replace the old required-check set in dev with the
   independent gate and selected policy; test a truly editorial PR, a mixed
   PR and a workflow-changing PR. Promotions remain full.
E. Rollback: stop routing, re-establish and verify original required-check
   configuration while the gate is still enforcing; rerun official controls
   on current heads, then remove the experimental requirement if justified.
   Never remove both enforcement mechanisms. Any maintenance outage blocks
   merges, not tests. Production publication keeps all current release gates.

## Acceptance matrix (not executed against a real App)

| ID | Scenario | Expected decision |
| --- | --- | --- |
| G01 | Fully authenticated, current full inventory | SUCCESS (sandbox only until approval) |
| G02 | Approved editorial candidate, exact docs checks | SUCCESS only after activation; shadow remains full |
| G03 | Contributor spoofs check name or edits policy | BLOCKED |
| G04 | Fake success artifact / unauthorized workflow | BLOCKED |
| G05 | Old head, advanced base, retarget or changed merge tree | BLOCKED; new evaluation |
| G06 | Shared head across different PRs/targets | No cross-context authorization |
| G07 | Missing/failed/cancelled/neutral/skipped required job | BLOCKED |
| G08 | Selective retry carries stale or unproven job | BLOCKED |
| G09 | Duplicate/out-of-order webhook or replay | Idempotent; no stale success |
| G10 | Invalid signature, repository or installation | Reject before evaluation |
| G11 | App outage, rate limit, missing evidence | BLOCKED; recover without bypass |
| G12 | Policy upgrade without exact human approval | BLOCKED |
| G13 | Direct push or bypass path avoids gate | Activation rejected |
| G14 | Rollback amid failed gate | Old protections verified before gate removal |
| G15 | Untrusted code/artifact attempts credential access | No privileged execution or exposure |
| G16 | Identical tree on next promotion, context differs | FULL until job-specific equivalence proved |

## Promotion reuse: separate future contract

The current ci_reuse_policy.py compares all context fields, including branch
and SHAs; it cannot yet support cross-promotion reuse. Do not relax these
fields globally. Identify job-level deterministic contracts, including
marketplace ref, release channel, installer/update context, runner/OS,
actual dependency and toolchain identities, fixtures, code/test inputs and
exact artifact hashes. Only a reviewed profile can omit irrelevant fields
from a comparison. Build/update/rollback/packaging, publication provenance
and branch-specific governance retain fresh controls by default. A fresh
human authorization and CAS for each promotion remain mandatory. Stale or
unavailable provenance means run the native test again.

## Economics and operational limits

One independent decision service can avoid per-platform work on eligible
changes, but no actual savings are proven. Pilot 62/62 success is not a
full acceptance. Baseline 28.37 runner-minutes per 14-job cycle is historical,
not actual billing. Measure comparable docs, mixed and promotion cycles,
including collector compute, API calls, retries, queue time and hosting.
Prefer existing no-additional-cost infrastructure if demonstrably isolated;
do not assume free hosting or silently introduce subscriptions. If unavailable,
continue shadow mode. No App installation, account configuration, secrets or
production settings are authorized in this ADR.

## GitHub official references

- [Protected branches and expected source](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
- [Ruleset rules](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)
- [Required checks and merge identity](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks)
- [Check runs API](https://docs.github.com/en/rest/checks/runs)
- [Webhook validation](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)
- [Untrusted PR security](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target)

## Offline decision prototype (implemented)

scripts/ci_governance_preview.py supplies bounded webhook HMAC validation
with closed JSON-key parsing, repository and installation binding, supported
event/action screening and a delivery comparison helper. It does not expose
an HTTP server or hold a real secret; receipt deduplication is a pure
comparison, not a durable queue or replay store. Header event/delivery fields
are signals; HMAC authenticates the body, not the headers. No signal is job
evidence. The 256 kB body bound is intentionally conservative; real events
outside it require safe handling instead of silent success.

The preview accepts a separately supplied expected policy digest and workflow
digests, compares two exact PR/merge/tree snapshots, binds evidence to the
numeric repository and PR, requires all 14 jobs, and rejects unverified
carried attempts. It uses the existing shadow evaluator for job completeness.
A matching input remains a fixture; status COMPLETE_FIXTURE cannot authorize
a check, a merge, an omission or deployment. Actual checkout/test attestation,
policy registry, App, GitHub API adapter, secret storage, atomic replay ledger,
independent runners, and source-bound required-check acceptance are not
implemented. No network or GitHub mutation exists in this module.

Local isolated run: 83 targeted tests passed (62 earlier + 21 new),
including stale/mismatched context, policy/workflow changes, missing/failed/
skipped jobs, cross-PR mismatch, selective retries, invalid signatures,
scope, payload bounds and duplicate/conflicting deliveries. This is not the
16-case live App acceptance. The branch-only hosted workflow will execute
these regressions if scheduled; no official platform tests are affected.

## Maintainer decision: defer deployment

The maintainer explicitly postponed the independent GitHub App pending a
demonstrated need and economical operation. Preserve the ADR and offline
prototype as alternatives, not prerequisites to all CI optimization. The
existing 14 required check contexts are visible on every principal branch.
No automatic omission/attestation shortcut is authorized; an alternative
must demonstrate independent trust or retain existing full controls.
