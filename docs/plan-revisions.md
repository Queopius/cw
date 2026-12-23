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

When global proposed-plan validation finds an already-declared artifact in a
later, ungated phase that is outside that phase's `review_paths`, the active
proposal may also use repeatable `--cover-future-artifact PHASE PATH
JUSTIFICATION` entries. Each entry must name one exact artifact already
declared by a later phase; it cannot add an artifact, use a glob, target a
phase with review or gate evidence, or change phase criteria. CW records the
later artifact's exact observed hash, or its absence for a not-yet-built
declared output, and rechecks that state under CAS before apply. The proposal
digest covers these additions and their reasons. Their apply is authorized by
the same exact proposal SHA-256 as the current-phase changes. Audit restores
the listed review paths against the prior revision and rejects any other
future-phase change. This supports recovery of a previously approved plan
whose historical coverage is incomplete; it does not approve the resulting
plan or completion requirements.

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
