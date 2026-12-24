# Plan revisions and review supersession

## Governed plan amendment

`cw plan amend` has three mutually exclusive modes: replace a complete,
unapproved `PLAN_PROPOSED` document; add artifact declarations to an active
phase using the legacy artifact-only flow; or propose a governed addition to
the active phase's artifacts and review paths. The governed flow is described
below.

Inspect both public CAS values first:

```bash
cw plan show --json
cw plan amend \
  --phase 01-example \
  --add-artifact tests/fixtures/example.graphql \
  --expected-workflow-sha256 sha256:<workflow-hash> \
  --expected-state-sha256 sha256:<state-hash> \
  --reason "Declare an existing artifact omitted from the plan" \
  --dry-run --json
```

After reviewing the structured diff, apply the exact request:

```bash
cw plan amend \
  --phase 01-example \
  --add-artifact tests/fixtures/example.graphql \
  --expected-workflow-sha256 sha256:<workflow-hash> \
  --expected-state-sha256 sha256:<state-hash> \
  --reason "Declare an existing artifact omitted from the plan" \
  --apply --yes --non-interactive --json
```

`--add-artifact` is repeatable. Active mode permits no removal or other plan
change. Each path must be an existing, regular, non-linked repository-relative
POSIX path covered by the current phase's `review_paths`. The current phase
must be started, incomplete and ungated, with no live implementer, reviewer,
batch or managed run. A completed or non-current phase cannot be amended.

Apply holds the project mutation lock and rechecks both hashes and artifact
file identities immediately before its journal becomes authoritative. It
creates the canonical metadata backup plus a hashed restore inventory,
immutable old/new plan-revision snapshots, and append-only evidence
supersessions. Current-phase readiness, reviews, validations and a verified
stale session leave the active namespace but remain byte-identical in the
backup. Earlier-phase reviews and gates remain active and byte-identical.

The Completion Contract canonical payload and SHA-256 remain identical. The
result is always workflow `PROPOSED` and state `PLAN_PROPOSED`, with no active
readiness, approval, gate, session, validation or review for the amended phase.
No planner, implementer, reviewer, hook or agent runs. A human must separately
run `cw plan approve` before execution may continue. An exact replay is
idempotent; changed hashes, artifacts, operator or reason are a conflict.

In `cw.output.v1`, `changed` means that the current invocation performed a
persistent project mutation. An exact recovery replay therefore reports
`idempotent_replay=true` with `changed=false`, while retaining its recovered
domain status and recovery evidence references.

Do not manually edit `.cw`, and do not repeat `cw repair` or `cw start` to
reinterpret evidence against a changed phase contract. If an amendment journal
remains after interruption, preserve it and its backup and rerun the exact
supported operation; `cw doctor` verifies the recovered history.

Projects created before review supersessions and persisted plan revisions were
introduced may legitimately have no `.cw/supersessions` or
`.cw/plan-revisions` directory. Core `0.15.2` treats the missing
supersession namespace as an empty read index. It treats a missing
plan-revision namespace as empty only when state and history prove a coherent
legacy project: no active revision, no active revision hash, no superseded
revisions, and no historical event that requires persisted snapshots.

Read-only paths never create either directory during doctor, audit, status,
history, Stop-hook handling, or dry-run. Existing paths remain fail-closed:
files, symlinks, special files, malformed records, inconsistent identities, and
deleted namespaces in current-version projects are rejected. A valid active
amendment creates missing directories only after CAS, backup, exclusive
locking, and transaction journaling; rollback restores their original absence.
Do not create these directories as a manual workaround.

### Governed active review-scope amendment

This CLI addition belongs to the local Core `0.19.1` candidate; its presence
in candidate documentation does not indicate a published release.

Use this flow when a started phase legitimately omitted an existing file from
its artifacts or review scope. It creates a SHA-bound proposal without
changing the active plan, state, evidence, or gates. It does not invoke an
agent, reviewer, build, or validation command.

Inspect the current public CAS values, then preview and persist the proposal:

```bash
cw plan show --json
cw plan amend \
  --phase 01-example \
  --add-artifact docs/security-contract.md \
  --add-review-path docs/security-contract.md \
  --justification 'docs/security-contract.md=This existing file defines the security behavior being reviewed' \
  --expected-workflow-sha256 sha256:<workflow-hash> \
  --expected-state-sha256 sha256:<state-hash> \
  --reason 'Include the omitted security contract in this phase review' \
  --dry-run --json

cw plan amend \
  --phase 01-example \
  --add-artifact docs/security-contract.md \
  --add-review-path docs/security-contract.md \
  --justification 'docs/security-contract.md=This existing file defines the security behavior being reviewed' \
  --expected-workflow-sha256 sha256:<workflow-hash> \
  --expected-state-sha256 sha256:<state-hash> \
  --reason 'Include the omitted security contract in this phase review' \
  --propose --json
```

The persisted proposal reports its workflow and phase identity, expected
workflow/state hashes, active plan revision, per-path hashes and reasons,
semantic additions, affected evidence, Completion Contract hash, impact, and
proposal SHA-256. `cw plan amend --proposal-id pa-... --json` is read-only and
reports `PENDING` or `STALE`, including the current CAS hashes and stale
reasons. `--dry-run` is read-only; `--propose` writes only the immutable
proposal record under `.cw/plan-amendment-proposals/`.

After reviewing that exact proposal, authorize its exact digest interactively:

```bash
cw plan amend --proposal-id pa-... --proposal-sha256 sha256:<proposal-hash> --apply --authorize
```

CW asks the operator to type the full proposal digest. Non-interactive use
requires both `--authorize` and `--yes`. CW records the short-lived
authorization receipt only in the private operation journal; it is omitted
from command output. The trust boundary is the locally trusted CW CLI and the
operator's explicit invocation or typed digest. This is not a cryptographic
identity proof against another process already running with the same OS user
permissions.

The proposal is eligible only for the current ungated phase, with no active or
unrecovered managed operation. `ERROR` is eligible only when CW can verify a
retryable infrastructure failure for that same phase and operation from
current state and history. `ERROR` alone grants no authority. Added paths must
be exact existing regular files inside the project, without symlink ancestors,
hard links, traversal, wildcard paths, or protected metadata targets; every
path has an individual non-empty justification. Proposed additions cannot
remove or weaken criteria, commands, dependencies, security restrictions,
required evidence, or the Completion Contract.

An approved legacy plan can load even when a phase artifact is not covered by
that phase's `review_paths`; the global coverage check applies when a plan is
`PROPOSED`. This asymmetry also exists in v0.19.0, so it is not a regression
introduced by v0.19.1. It means a historically approved plan may be unable to
return to `PROPOSED` until every phase's declared artifacts have review
coverage. The active amendment path previously had a second limitation: a
later-phase review addition could name only an artifact owned by that same
target phase.

The repeatable `--cover-future-artifact PHASE PATH JUSTIFICATION` entries now
support a review-only reference in the active phase to an artifact owned by an
earlier phase, as well as additions for later phases. A cross-phase reference
is accepted only when the exact path has one case-unambiguous artifact
producer, the producer is earlier than the target, and the target phase
declares a direct or transitive dependency on that producer. Missing,
ambiguous, unrelated, later, or case-mismatched producers fail closed. The
exact `review_paths` entry is added to the target phase; no artifact ownership
or write permission moves. An active-phase reference can target only a
predecessor-owned artifact; references to the active phase's own artifacts
continue to use the ordinary active-phase review-scope additions.

An active producer can add its own missing coverage with `--add-review-path`
even when a dependent phase already reviews that exact artifact. CW verifies
the unique producer and the dependency of each existing exact reference;
case collisions and duplicate coverage within the target phase remain invalid.
The dependent phase and artifact ownership are unchanged. Each added path
still requires its own `--justification PATH=REASON`, both CAS hashes, and an
exact proposal authorization before application. Existing files are required
for this ordinary review-scope operation.

Rejected `plan amend --dry-run` previews return their structured error without
persisting local or global diagnostic logs. `plan rebuild --dry-run` remains
unsupported and is rejected without persistent writes. This does not make
`rebuild` an alternative to governed amendment of a historical active plan.
Rebuild rejects an existing active recorded plan revision before invoking the
planner or resetting state. Its legacy backup is not a general revision
restoration mechanism.

Each entry must identify an exact declared artifact and cannot use a glob.
Later target phases remain ineligible when they have review, validation,
readiness, or gate evidence. Evidence for the active phase is included in the
existing active-amendment supersession transaction and preserved in its
verified backup. CW records the producer phase and exact observed file hash,
or absence for a not-yet-built declared output. It rechecks producer relation
and file state under workflow/state CAS before apply. The producer binding is
covered by proposal schema v3 and its digest; schema v1 and v2 proposals remain
auditable under their original contract. Audit verifies the exact proposed
review references and rejects unrelated edits. This can repair previously
approved plans with incomplete historical coverage; it does not approve the
resulting plan, transfer write scope, or satisfy completion requirements.

For example, add the current phase paths as usual, then include exact later
phase entries in the persisted proposal:

```bash
cw plan amend \
  --phase 01-example \
  --add-review-path src/current-security-test.rs \
  --justification 'src/current-security-test.rs=Required F1 security evidence' \
  --cover-future-artifact 02-package artifacts/package.deb 'Declared output is reviewed by F2' \
  --expected-workflow-sha256 sha256:<workflow-hash> \
  --expected-state-sha256 sha256:<state-hash> \
  --reason 'Restore declared artifact coverage before proposing the full plan' \
  --propose --json
```

Quality traceability for this contract change:

| Requirement | Evidence |
|---|---|
| Q-SEC / SEC-01, SEC-02, SEC-03 | Exact proposal digest, workflow/state CAS, unique producer and dependency checks, protected-path rejection, stale-content rejection, and no gate creation in `tests/test_plan_amendment.py`. |
| Q-PERF / PERF-01, PERF-02 | Producer/dependency validation occurs before proposal persistence; the existing amendment transaction and evidence supersession path are reused. Focused test durations are recorded with the phase result; no performance gain is claimed without a comparable benchmark. |
| Q-ECO / ECO-01, ECO-02 | No new agent, adapter, or inventory pass is introduced. Provider tokens and cost are unavailable for this local code/test work and are not reported as zero. |
| Q-RES / RES-02, RES-03, RES-04 | Existing backup, rollback, idempotency, CAS, and append-only evidence lifecycle remain in use; interruption, stale CAS, concurrent file changes, history preservation, and untouched evidence are covered by amendment regressions. |
| ENG-01–03 | Names distinguish producer, target, ownership, and review reference; the change is limited to the active amendment path and its existing regression fixture. |
| ENG-04–06 | The contract is technology-independent and validates exact paths, unique ownership, dependency order, and protected metadata without changing authorization or validation policy. |
| ENG-07–08 | Review references do not grant writes or gates; positive, negative, lifecycle, concurrency, and audit cases are linked to `tests/test_plan_amendment.py` and `tests/test_contractual_governance_recovery.py`. |

Apply uses the project lock and CAS over workflow, state, active revision and
proposal digest. It rechecks each file, backs up the old workflow/state and
affected evidence, records an append-only operation receipt, creates immutable
plan revision snapshots, and supersedes only affected current-phase evidence.
An interrupted operation is recovered from the verified transaction backup;
an inconsistent transaction fails closed. Earlier-phase gates and the
Completion Contract are preserved. No gate or readiness is created, and no
gate transfers to the new revision. Apply returns the workflow to
`PLAN_PROPOSED`; the operator must separately inspect and approve the revised
plan with `cw plan approve` before work resumes.

The public `plan.amend` projection includes the proposal identity, exact
semantic diff, affected-evidence list, impact summary, authorization-required
flag, and next action. These fields do not reveal the private authorization
nonce or alter the existing `cw.output.v1` envelope. A public
`authorization_sha256` commits the private receipt to the append-only state
event; audit recomputes that digest and checks the authorized actor matches
the operation's recorded operator.

This public CLI addition is released as Core `0.15.0` under SemVer. It changes
neither Plugin `0.1.0` nor `cw.remote.v1` and remains unavailable through MCP
and Remote.

### Amending an unapproved proposal

Before approval or any implementation starts, a human may replace a planner's
schema-valid but semantically incomplete proposal through the public,
transactional command:

```bash
cw plan show --json
cw plan amend \
  --file corrected-phases.yaml \
  --expected-workflow-sha256 sha256:<current-hash> \
  --json
```

This operation exists only in `PLAN_PROPOSED`. The expected physical SHA-256
is a mandatory compare-and-swap guard. CW accepts either 64 hexadecimal
characters or the canonical `sha256:<64-hex>` form, normalizes both to the
canonical form, and rejects whitespace or other algorithm prefixes. JSON and
single-document YAML use safe parsing; unsafe YAML tags and multiple documents
fail closed. CW validates the proposed workflow and
its dependency graph in memory and requires the canonical Completion Contract
payload and hash to remain identical. It then creates the official `.cw`
backup, records a recovery journal, writes workflow and state atomically, and
reloads their derived consistency. Any ordinary failure restores the old
workflow and state byte-for-byte; a process interruption leaves a journal that
the same command recovers before retrying.

Successful amendment retains `PLAN_PROPOSED`, zero approved phases and the
existing completion cycle. It appends a `plan_amended` history event with
old/new workflow hashes, input hash, Contract hash and backup path. Legacy
plans without an explicit plan revision retain their existing behavior. When
revision state is explicit, `cw plan amend --file` also persists a child
revision and advances the active revision in the same recovery transaction;
the old revision remains in the superseded revision set and an activation
event links it to its parent. It does not run a planner, implementer or
reviewer and cannot create a review, gate, readiness manifest or authorization.
`cw plan approve` remains a separate human decision.

Artifact-only amendment is also distinct from rebaseline. Rebaseline permits a
review-driven phase-contract correction after `REVISE`; active amendment only
adds existing artifact declarations and always returns to `PLAN_PROPOSED`.

CW identifies every current-format approved plan by a `plan_revision_id`
derived from the full SHA-256 of its canonical JSON document. The immutable
snapshot retains the exact phases, criteria, manifest, Completion Contract,
goal, schema/CW version, actor, parent revision, and canonical hashes.

Legacy schema-1 projects remain readable without mutation. Until an authorized
write needs a snapshot, CW deterministically derives the legacy identity from
the current document. Read-only status, explain, history, and doctor never
silently migrate it. If state declares an active or superseded revision, CW
requires the matching snapshot files and fails closed when they are absent.

## Ceremony

### Recovering a proven post-reopen REVISE context

`repair --reopen` intentionally invalidates the active transition. When a
phase had already produced a valid `REVISE` review and a later protected-path
error required reopen, use the explicit recovery preview rather than editing
`.cw` metadata:

```bash
cw plan rebaseline recover \
  --phase 02-active \
  --review-ref .cw/reviews/02-active-attempt-01.json \
  --expected-review-sha256 sha256:<review-hash> \
  --expected-workflow-sha256 sha256:<workflow-hash> \
  --expected-state-sha256 sha256:<state-hash> \
  --expected-prior-gate-ref .cw/gates/01-previous.approved.json \
  --expected-prior-gate-sha256 sha256:<prior-gate-hash> \
  --reason "Restore the proven REVISE transition" \
  --dry-run \
  --llm
```

Every recovery request must use exactly one mutually exclusive prior-gate
authority mode. When a prior gate exists, supply both its canonical POSIX
repository-relative reference and `--expected-prior-gate-sha256`; neither
value is valid alone. Use `--no-prior-gate` instead only when the active phase
truly has no prior gate. Do not combine `--no-prior-gate` with the reference or
digest form. CW validates the selected assertion against live gate evidence and
fails closed if it is missing, incomplete, contradictory, or false.

Apply repeats the same request with `--apply`. CW accepts it only when the
reopen provenance is proven by an append-only receipt whose full digest is
bound from protected history. An older reopen with only a mutable backup is not
eligible for recovery because it cannot independently prove review identity.
It rejects a different,
altered, superseded, linked, ambiguous, cross-phase, cross-workflow, or
cross-revision review; active readiness, sessions, runs, locks, journals,
attempts, or a current-phase gate also fail closed.

Recovery does not perform rebaseline. It restores `REVISION_REQUIRED`, the
explicit review reference and the last fully validated gate prefix, writes a
recovery receipt, and leaves the workflow and Completion Contract unchanged.
The proposal command below remains a separate operation, and its apply retains
its independent exact authorization boundary.

After an independent `REVISE`, create a proposal:

```bash
cw plan rebaseline \
  --proposal corrected-plan.json \
  --reason "Remove circular Phase 00 criteria" \
  --json
```

The JSON preview reports old/new revision IDs, the immutable proposal hash, and
the exact apply command. It does not change the active plan. After inspecting
that proposal, a human may authorize the exact hash:

```bash
cw plan rebaseline \
  --apply pp-<sha256> \
  --authorize \
  --operation-id operator-change-42 \
  --json
```

Apply requires `REVISION_REQUIRED`, a current-phase `REVISE`, no current gate,
changed criteria/manifest, matching actor, mandatory reason, unexpired grant,
unused nonce, stable proposal/review hashes, and the project operation lock.
Already approved earlier phases must remain byte-equivalent and retain their
gates.

Operation IDs are 1–128 ASCII letters, digits, `.`, `_`, `:`, or `-`. Preview
does not accept authorization/apply options; apply does not accept planning,
proposal-file, or reason options.

## Evidence and attempts

The original review is never edited. A separate `.cw/supersessions/*.json`
record binds its path and SHA-256 to revision A, proposal/revision B, reason,
human authorization, operation, nonce, timestamp, CW version, and resulting
state. Revision B activates as `READY` with no inherited current-phase gate.

The bound review is the terminal `REVISE` that authorizes correcting revision
A. Earlier review attempts from revision A remain immutable historical records;
they do not receive fabricated per-review supersessions. Audit resolves them
against revision A only when exactly one validated revision transition leaves
that historical revision. A missing or ambiguous transition fails closed.

Global phase and validation attempts remain monotonic. The first review under
revision B is global attempt 2 when revision A consumed attempt 1; it is
revision attempt 1. Validation records likewise expose both global and
revision-local attempt numbers.
Validation, review, and gate evidence for revision B must share revision hash,
phase, candidate SHA, and artifact hashes.

## Additive schema fields

Current-format plan revisions contain `plan_revision_id`, canonical and source
workflow hashes, parent revision, timestamps, CW/workflow schema versions,
workflow identity/goal/document, Completion Contract hash, actor/origin and an
optional authorization reference. Validation, review and gate evidence add the
revision identity/hash, phase, candidate SHA, attempts, artifact hashes and
writer/schema versions. Legacy records omit these fields and use deterministic
resolution rather than being rewritten.

Supersession records contain their own full-hash identity, old review path/hash,
old/new revision IDs and hashes, proposal ID/hash, reason, actor/origin, exact
authorization evidence, operation ID, timestamp, writer version, resulting
state and normalized result. Unknown kinds, unsafe paths, missing revisions,
hash mismatches, ambiguous operations/nonces and cross-project references fail
closed.

`plan.rebaseline` is classified centrally as a high-consequence authorization
capability. It is available only to trusted local host code and intentionally
excluded from MCP and remote capability profiles.

## Worked `cw-dashboard` case

The regression fixture records review attempt 1 at SHA-256
`cb995baf9e70709e37fd66e53c01f30ac81d2f92963f1381101b6473aa2bf1d4`.
The test uses an isolated repository, preserves its synthetic old review bytes,
activates corrected criteria, proves no gate exists before review attempt 2,
then verifies that only revision B can create the eventual gate. It never opens
or modifies the actual `cw-dashboard` worktree.

## Compatibility and migration

- Reviews without revision IDs bind to the active legacy contract unless a
  validated supersession deterministically binds them to its old snapshot.
- Existing gates remain valid when their phase contract is unchanged.
- Explicit revision metadata is introduced by current-format plan approval or
  an authorized plan/Completion Contract mutation. Legacy validation, review,
  and gate records remain byte-identical and use deterministic resolution.
- Missing or corrupt referenced revisions fail closed; CW never reconstructs
  historical criteria from reviewer prose.

This capability is backward-compatible in project schema 1 but materially adds
governance semantics and CLI surface. Under the current pre-1.0 policy, a new
minor release is the safer recommendation; maintainers must decide the version
and publish it through the normal release branches.
