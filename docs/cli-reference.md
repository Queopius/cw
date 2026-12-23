# CLI reference

This reference summarizes CW's public command surface. It is intentionally
task-oriented rather than a raw `argparse` dump, and an offline repository check
keeps command names and options synchronized with the source parser.

Run `cw help` for the compact command index or `cw <command> --help` for the
installed build's exact grammar.

## Common output modes

Every named command accepts these presentation options:

| Option | Behavior |
| --- | --- |
| `--json` | Emit stable machine-readable output where the operation supports it. |
| `--output=human|json|jsonl` | Select human or versioned `cw.output.v1` output explicitly. |
| `--llm` | Emit compact, bounded `cw.output.v1` JSON. |
| `--fields` / `-f` | Select allowlisted fields on supported read commands. |
| `--limit` / `--cursor` / `--all` | Page supported listings with explicit truncation. |
| `--debug` | Write expanded redacted diagnostics to stderr. |
| `--expand` | Return the complete canonical data projection in a machine mode. |
| `--verbose` | Include diagnostic detail and expanded evidence. |
| `--quiet` | Suppress normal human progress while retaining critical failures. |
| `--no-color` | Disable ANSI color; `NO_COLOR` and non-TTY output are also respected. |

Successful operations return `0`; workflow or operational failures normally
return `1`; invalid usage/configuration returns `2`; human action required
returns `3`; and an interrupted foreground operation returns `130`.

## Command index

| Command | Purpose |
| --- | --- |
| `cw` / `cw start` | Start or resume the canonical current phase. |
| `cw init` | Initialize CW in the current Git repository. |
| `cw plan` | Propose, inspect, approve, or rebuild a development plan. |
| `cw candidate` | Propose and authorize adoption of exact existing work, or recover an interrupted adoption transaction. |
| `cw completion` | Inspect/review the Completion Contract or authorize an extension. |
| `cw status` | Show canonical progress derived from validated evidence. |
| `cw run` | Execute a bounded multi-phase batch. |
| `cw validate` | Run current-phase deterministic validation. |
| `cw review` | Run independent review or approve a pending human gate. |
| `cw retry` | Retry the classified retryable operation. |
| `cw history` / `cw explain` | Inspect audit history or a current blocker. |
| `cw inspect` / `cw logs` | Inspect managed executions and structured events. |
| `cw mcp` | Serve the optional governed local MCP adapter over stdio. |
| `cw doctor` / `cw error` | Diagnose the environment or the latest failure. |
| `cw preflight` | Read-only checks of bounded, declared tool prerequisites. |
| `cw repair` | Reconcile CW metadata from validated evidence. |
| `cw config` / `cw integrations` | Inspect policy and integration state. |
| `cw governance` | Configure and validate release review governance. |
| `cw capabilities` / `cw schema` | Discover machine-readable output capabilities and schemas. |
| `cw update` / `cw changelog` | Manage verified CW releases and release history. |
| `cw version` / `cw --version` / `cw help` | Inspect the build or command index. |

## cw

**Purpose:** Start or resume one current phase using the standard supervisor.
With no argument, `cw` is equivalent to `cw start`.

```bash
cw
```

CW refuses to launch an implementer when the workflow is inconsistent or
complete. It never means “run all remaining phases.”

## cw init

**Syntax:** `cw init`

Initializes project-local `.cw/` metadata and Codex integration files in the
current Git repository.

```bash
cw init
```

Fails with usage/configuration exit `2` outside a Git repository.

## cw start

**Syntax:** `cw start`

The explicit spelling of `cw`. It verifies project identity, workflow
consistency, dependency gates, protected inputs, and required integrations.

```bash
cw start --verbose
```

`--json` is rejected for implementation because a machine-output shortcut must
not silently launch a mutating agent.

## cw plan

**Syntax:** `cw plan [show|approve|rebuild|rebaseline [recover]|amend] [--goal TEXT] [--file PATH] [--phase ID] [--review-ref PATH] [--expected-review-sha256 SHA256] [--add-artifact PATH] [--add-review-path PATH] [--cover-future-artifact PHASE PATH JUSTIFICATION] [--justification PATH=REASON] [--propose] [--proposal-id ID] [--proposal-sha256 SHA256] [--expected-workflow-sha256 SHA256] [--expected-state-sha256 SHA256] [--expected-prior-gate-ref PATH] [--expected-prior-gate-sha256 SHA256] [--no-prior-gate] [--reason TEXT] [--dry-run|--apply [ID]] [--yes] [--non-interactive] [--proposal PATH] [--authorize] [--operation-id ID]`

- `--goal TEXT` supplies an explicit planning goal.
- `--file PATH` supplies the repository-relative corrected proposal for `amend`.
- `--expected-workflow-sha256 SHA256` supplies the mandatory compare-and-swap guard for `amend`.
- `--expected-state-sha256 SHA256` supplies the second mandatory CAS guard for active amendment.
- `--expected-prior-gate-ref PATH` and `--expected-prior-gate-sha256 SHA256` bind recovery to externally authorized prior-gate identity; use `--no-prior-gate` for explicit absence.
- `--review-ref PATH` and `--expected-review-sha256 SHA256` select one exact,
  canonical REVISE review for `rebaseline recover`; CW never substitutes a
  different review.
- `--phase ID` selects the current phase; `--add-artifact PATH` adds one explicit existing file and is repeatable.
- `--add-review-path PATH` adds one exact existing file to the active phase review scope; it is repeatable.
- `--cover-future-artifact PHASE PATH JUSTIFICATION` adds one exact declared artifact to the active or a later phase's review scope. An active-phase target accepts only a uniquely owned artifact from an earlier dependency; later targets may reference their own or a predecessor's artifact. It is repeatable and covered by the same persisted proposal digest and authorization as other changes.
- `--justification PATH=REASON` gives an individual reason for each governed review-scope addition; it is repeatable.
- `--propose` persists an immutable active review-scope proposal without changing the plan or evidence.
- `--proposal-id ID` inspects a proposal read-only, or selects it for apply when combined with `--proposal-sha256 SHA256 --apply --authorize`.
- `--proposal-sha256 SHA256` binds apply to the exact reviewed proposal; interactive apply also requires typing the full digest, while non-interactive apply requires `--yes`.
- `--dry-run` validates without writing. Bare `--apply` selects active amendment; `--apply ID` retains rebaseline apply.
- `--yes` explicitly confirms the exact active amendment.
- `--non-interactive` disables prompts and is valid for active apply only when paired with `--yes`.
- `show` displays the proposed or approved plan.
- `approve` approves the current proposal without rewriting it.
- `amend --file PATH --expected-workflow-sha256 SHA256` transactionally
  replaces only the current unapproved `PLAN_PROPOSED` document after complete
  validation and optimistic-concurrency verification.
- `amend --phase ID --add-artifact PATH ... --expected-workflow-sha256 SHA256
  --expected-state-sha256 SHA256 --reason TEXT --dry-run|--apply` permits only
  additions to the current started phase artifact manifest. Apply requires
  explicit confirmation and returns to `PLAN_PROPOSED`.
- `amend --phase ID --add-artifact PATH --add-review-path PATH
  --justification PATH=REASON ... --expected-workflow-sha256 SHA256
  --expected-state-sha256 SHA256 --reason TEXT --dry-run|--propose` previews or
  persists a SHA-bound addition-only proposal. The governed apply form is
  `amend --proposal-id ID --proposal-sha256 SHA256 --apply --authorize` and
  requires exact human confirmation. Only the current ungated phase is
  eligible; `ERROR` is accepted only for a matching retryable infrastructure
  failure. Apply preserves the Completion Contract, supersedes affected
  current-phase evidence without deleting it, and returns to `PLAN_PROPOSED`.
- `rebuild` replaces only an unreviewed workflow proposal without an active
  recorded plan revision. Once a revision or review exists, use a governed
  amendment or an eligible auditable `rebaseline` ceremony.
- `rebaseline --goal ... --reason ...` asks the planner for a corrected proposal.
- `rebaseline --proposal PATH --reason ...` validates a supplied repository-local proposal.
- `rebaseline --apply ID --authorize` binds explicit human authority to the exact immutable proposal hash.
- `rebaseline recover --phase ID --review-ref PATH --expected-review-sha256
  SHA256 --expected-workflow-sha256 SHA256 --expected-state-sha256 SHA256
  --reason TEXT --dry-run|--apply` is a separate recovery operation for a
  cryptographically proven post-`repair --reopen` state. Preview is
  mutation-free. Apply restores the selected REVISE context and prior valid
  gate pointer, but does not alter the workflow, create a revision, supersede
  evidence, start work, or approve a phase.
- `--operation-id ID` supplies replay-safe operation identity for apply.

Recovery output defines `changed` as persistence performed by the current
invocation: preview is `false`, first apply is `true`, and an exact replay is
`false` with `idempotent_replay=true`. Human and non-TTY output state that the
recovery was already applied and no project changes were made. JSON, JSONL and
LLM output retain recovery identity, review/CAS digests, resulting state,
evidence references and next action. JSON/JSONL recovery also uses the shared
field selection allowlist (`changed`, `idempotent_replay`, `recovery_id`,
`phase`, review/CAS fields, state result, evidence references and
`next_action`); unknown or unavailable fields are rejected.

`--proposal`, `--operation-id`, and the rebaseline-specific uses of
`--reason`, `--apply`, and `--authorize` are valid only in the `rebaseline`
combinations described above. `--reason`, `--apply`, and `--authorize` also
have the documented active-plan-amendment forms.

```bash
cw plan --goal "Add subscription billing"
cw plan show
cw plan amend --file corrected-phases.yaml --expected-workflow-sha256 sha256:<current-hash>
cw plan amend --phase 01-example --add-artifact docs/example.md --expected-workflow-sha256 sha256:<workflow-hash> --expected-state-sha256 sha256:<state-hash> --reason "Declare omitted artifact" --dry-run --json
cw plan approve
cw plan rebaseline --proposal corrected-plan.json --reason "Remove circular criteria" --json
cw plan rebaseline --apply pp-... --authorize --operation-id operator-change-42 --json
cw plan rebaseline recover --phase 02-active --review-ref .cw/reviews/02-active-attempt-01.json --expected-review-sha256 sha256:<review-hash> --expected-workflow-sha256 sha256:<workflow-hash> --expected-state-sha256 sha256:<state-hash> --expected-prior-gate-ref .cw/gates/01-previous.approved.json --expected-prior-gate-sha256 sha256:<gate-hash> --reason "Restore the proven REVISE transition" --dry-run --llm
```

`cw plan show --json` exposes the configured phase contract, including review
paths, blocking criteria, required integrations, expected evidence and links to
Completion Contract requirements. For compatibility, `required_commands`
remains an array of command strings; `required_command_details` additionally
reports each command's configured timeout. These fields describe the approved
plan and do not authorize execution outside the Verification Executor.

When a proposed plan contains `governed-hierarchical` review content, the
interactive `cw plan approve` flow displays each affected phase/path and states
that individual file contents will be omitted from the Reviewer. The operator
must type the exact workflow SHA-256 shown there. Structured or non-interactive
approval requires both `--yes` and the current exact hash, for example:

```bash
cw plan show --json
cw plan approve --yes --expected-workflow-sha256 sha256:<exact-workflow-hash>
```

This confirmation authorizes that plan's review representation. It does not
establish dependency authenticity, provenance, trust, or offline closure.

Planner infrastructure failures preserve the pending goal for `cw retry`; an
invalid or partial plan is never installed. If planning is interrupted before
the proposed workflow is persisted, CW records a retryable infrastructure
failure. After an abrupt process loss, `cw retry` first verifies that the
project still has an empty, unbound plan and an intact pending goal before it
records recovery and resumes planning. Inconsistent or partially bound state
is rejected for explicit repair rather than retried automatically.

`amend` accepts a repository-relative regular file outside `.cw/`, `.codex/`,
and `.git/`. JSON and single-document YAML are supported in every normal wheel
installation through the constrained PyYAML runtime dependency and safe loader;
unsafe tags and multiple documents are rejected. The supplied SHA is either the
raw 64-character hexadecimal digest or the canonical `sha256:<64-hex>` physical
workflow hash reported by `cw plan show --json`; surrounding whitespace and
other algorithm prefixes are rejected. CW validates
the complete proposal in memory, refuses all Completion Contract changes,
creates the standard metadata backup, journals the transaction, atomically
updates workflow and state, and reloads both before committing. A stale SHA,
invalid document, incompatible evidence, active session/readiness/run, or
failed integrity check leaves the prior proposal active. Interrupted writes
are recovered from the byte-exact backup before the same amendment can retry.
The input is opened once as a regular non-symlink file, with its identity checked
before and after the read; its audit hash is calculated from the exact bytes
parsed for the proposal.

`amend` differs from `rebuild`: it cannot invoke the planner or change the
Completion Contract, and it preserves the proposal lifecycle. It differs from
`approve`: it always leaves both workflow and state proposed, creates no plan
revision, review, gate, readiness, authorization, or execution, and still
requires `cw plan approve` as the next human action.


### Import a structured plan

A new initialized project can import a complete JSON or safe single-document YAML
workflow from a repository-relative regular file:

```bash
cw init
cw plan import --file proposals/plan.json --output=json
cw plan show
cw plan approve
```

Import is available only while the project has no plan. It applies the normal
workflow validators, rejects unsafe paths, commands, duplicates and inconsistent
references, limits input to 1 MiB and 200 phases, and records source and canonical
workflow hashes in `.cw/plan-imports/`. The resulting plan and state remain
`PROPOSED` / `PLAN_PROPOSED`; import does not approve or start work. A failure
leaves the active workflow and state unchanged.

The file-replacement and active artifact modes are mutually exclusive. Active
apply requires `--yes --non-interactive` when prompts are disabled. All active
options, including `cw plan --non-interactive`, are rejected outside `amend`.

Expected amendment failures use stable codes: `STALE_WORKFLOW_SHA` (exit 4),
invalid file/schema or arguments (exit 2), disallowed state or Completion
Contract change (exit 3), and integrity/rollback failures (exit 1).

> A plan amendment changes only an unapproved proposal. It never authorizes
> execution or satisfies a human gate.

A rebaseline is permitted only in `REVISION_REQUIRED` with an active `REVISE`
review and no gate for the current phase. Preview creates no active revision.
Apply preserves the old plan and review, records a human authorization and
supersession, activates the corrected revision as `READY`, and still requires
normal start, validation, independent review, and gate creation. It never uses
`--human-approve` to overturn `REVISE`.

## cw candidate

**Syntax:** `cw candidate adopt --phase ID --reason TEXT [--content-reference-id ID] [--protected-metadata-reconciliation-id ID] (--dry-run | --propose) | cw candidate adopt --proposal-id ID [--proposal-sha256 SHA256 --apply --authorize [--yes --non-interactive]] | cw candidate recover`

- `--dry-run` builds a read-only candidate inventory and proposal preview.
- `--propose` persists an immutable proposal bound to project, phase, plan,
  state, Completion Contract, inventory and the proposed continuation.
- `--proposal-id` inspects an immutable proposal, or selects it for exact apply.
- `--proposal-sha256` binds application to the complete proposal content.
- `--rollback-receipt-id` is accepted only with `runtime-bind --reason` and
  names the exact previously applied binding receipt to reverse.
- `--apply` applies the exact inspected proposal. `--authorize` requires
  explicit operator authorization. Interactive
  use requires typing the full SHA-256. Non-interactive use additionally
  requires `--yes` and `--non-interactive`.
- `--phase` selects the exact active phase and `--reason` records why existing
  work is being considered for adoption.
- `--content-reference-id` explicitly selects one current, previously
  human-authorized hierarchical Cargo vendor reference for this candidate.
  The reference must match the exact project, phase, plan revision, policy,
  Completion Contract and existing phase scope. It is included by digest in
  the adoption inventory; it does not authorize or trust dependency content.
- `--protected-metadata-reconciliation-id` includes the exact applied
  protected metadata receipt in the inventory. It is separate from adoption
  and only accounts for its six verified protected `.codex` paths.
- `recover` resolves a pending candidate-adoption transaction from its durable
  journal and exact before/after state.

Adoption records an operator-authorized candidate identity; it is not an
approval of quality and does not create readiness, a review or a gate. For a
complete compatible candidate, continue with `cw validate` and the normal
independent `cw review`. For a partial candidate, validation identifies missing
declared artifacts; an explicit `cw start` may launch a real Implementer
session focused on remaining work. See [Governed candidate adoption](operations-recovery/artifact-adoption.md)
for inventory limits, recovery behavior and trust boundaries.

```bash
cw candidate adopt --phase 01-example --reason "Inspect existing phase work" --dry-run --json
cw candidate adopt --phase 01-example --reason "Reuse compatible existing work" --content-reference-id gcr-<64-hex-digits> --propose --json
cw candidate adopt --phase 01-example --reason "Include verified Core metadata" --protected-metadata-reconciliation-id pmr-<64-hex-digits> --propose --json
cw candidate adopt --proposal-id ca-<64-hex-digits> --json
cw candidate adopt --proposal-id ca-<64-hex-digits> --proposal-sha256 sha256:<64-hex-digits> --apply --authorize
cw candidate recover
```

The candidate inventory is bounded and fails closed on unsupported no-follow
path checks, unsafe files, stale content, or changes outside the authorized
scope. The CW project lock coordinates CW operations but cannot exclude
uncooperative external writers; exact state, index and file hashes are checked
at the proposal/application and validation/review boundaries.

**Runtime binding:** `cw candidate runtime-bind --reason TEXT (--dry-run | --propose) [--rollback-receipt-id ID] | cw candidate runtime-bind --proposal-id ID [--proposal-sha256 SHA256 --apply --authorize [--yes --non-interactive]]`

Runtime binding inspects the active controller runtime and the project's Stop
hook plus phase-gate controller command. The proposal records the exact runtime
version, declared build provenance, executable and package hashes, project and
plan identities, the host-local project-root device and inode, CAS, and byte
diff for those two protected files. The bounded package fingerprint includes
`__pycache__` bytecode because Python can execute it, and uses descriptor-
relative no-follow inspection where available. Dry-run is read-only. On
supported systems proposal persistence, the metadata backup destination,
journal creation, controller writes, receipt creation, and transaction cleanup
are anchored to opened directory descriptors and checked against the captured
project identity. Runtime persistence also checks each nested parent identity
and its ancestor change clocks around the atomic write. Apply and recovery
recheck the transaction's attached path and file identity before protected
writes and cleanup. A detached runtime parent fails closed; public recovery
can resume after the original directory is restored. Concurrent changes to an
ancestor may conservatively abort. The complete backup copy stays bound to its
opened target directory; a temporary symlink at `.cw/backups` cannot redirect
the copy, and an entry that remains replaced at the final identity check fails
closed.
Apply rechecks the runtime identity after changing the hooks and before
recording its receipt; recovery restores the backup if runtime, state, or
workflow CAS changed. Apply requires a fresh exact-digest human authorization
and records a metadata backup and receipt. Rollback is a separate proposal
bound to an applied receipt. The
operation never runs `cw init`, changes the plan, creates readiness, or creates
a gate. Runtime content hashes establish byte identity, not publisher
authenticity. Persisting a binding or rollback proposal, applying it, and
rolling it back all require descriptor-relative no-follow operations. If the
runtime capability probe reports those primitives unavailable, these
state-changing operations fail before writing proposal metadata; inspection
and dry-run remain available when bounded metadata reads succeed. The command
does not fall back to path-based proposal writes.

| Host capability | Inspect and dry-run | Persist proposal | Apply or rollback |
| --- | --- | --- | --- |
| Linux x86_64 with required `dir_fd`, `O_NOFOLLOW`, and atomic link operations | Available after bounded identity checks | Available | Available with exact authorization, CAS, backup, and transaction recovery |
| macOS Intel or ARM64 with the same capability probe passing | Available after bounded identity checks | Available | Available with exact authorization, CAS, backup, and transaction recovery; platform acceptance is still required for certification |
| Windows x86_64 or another host where the probe fails | Available when bounded inspection succeeds | Rejected before persistence | Rejected |

The probe, rather than the OS name, selects the path. Regression coverage is in
`tests/test_build_diagnostics.py`,
`tests/test_protected_metadata_reconciliation.py`,
`tests/test_artifact_adoption.py`, and
`tests/test_contractual_governance_integrated_acceptance.py`.

```bash
cw candidate runtime-bind --reason "Bind the project to this verified CW runtime" --dry-run --json
cw candidate runtime-bind --reason "Bind the project to this verified CW runtime" --propose --json
cw candidate runtime-bind --proposal-id rb-<64-hex-digits> --json
cw candidate runtime-bind --proposal-id rb-<64-hex-digits> --proposal-sha256 sha256:<64-hex-digits> --apply --authorize
cw candidate runtime-bind --rollback-receipt-id rb-<64-hex-digits> --reason "Restore the recorded controller" --propose --json
```

**Read-only scope diagnostics:** `cw candidate diagnose-scope --phase ID [--content-reference-id ID] [--protected-metadata-reconciliation-id ID] [--json]`

This command reports each changed non-ignored path outside the selected phase's
artifact and review scope, subject to the existing bounded Git status limit. It
reports the observed file kind and hash when safely readable, known artifact
owners and verified gate hashes when present, the applicable scope rule, and a
supported follow-up. It marks authorship as unverified. It writes no files and
does not convert the output into a candidate inventory, receipt, gate, or
acceptance evidence.

These additions address Q-SEC SEC-01/02/03 and Q-RES RES-02/03 through exact
identity, CAS, no-follow writes, rollback, and interruption tests. The bounded
scan and reuse of the protected-metadata transaction avoid an unbounded or
parallel mechanism (Q-PERF PERF-01/02, Q-ECO ECO-01). No benchmark, provider
token count, or cost measurement was produced by this change; those metrics
remain unavailable. ENG-01/02/03/06/07/08 are checked through the narrow module
changes, existing public mechanisms, focused regressions, and the final review.
ENG-04/05 remain framework-agnostic: scope diagnostics consume the existing
path and content model, and runtime binding introduces no project technology
profile or framework-specific rule.

```bash
cw candidate diagnose-scope --phase 01-example --json
```

## cw content-reference

**Syntax:** `cw content-reference propose --phase ID --file ABSOLUTE_PATH --reason TEXT [--dry-run] | cw content-reference show (--proposal-id ID | --reference-id ID) | cw content-reference apply --proposal-id ID --proposal-sha256 SHA256 --apply --authorize [--yes --non-interactive] | cw content-reference recover`

- `propose` accepts one bounded reference bundle from an absolute path outside
  the inspected project. It supports the closed synthetic/static Cargo vendor
  reference contract only; unsupported reference kinds fail closed. Cargo
  manifest and lockfile paths are explicit project-relative paths and may be
  nested only when both exact files share a directory; the adapter does not
  discover a manifest or infer workspace membership.
- Safe proposal input requires descriptor-relative, no-follow file opens.
  Platforms without `openat`/`O_NOFOLLOW` support fail closed; native Windows
  is currently unsupported for this command.
- `--phase`, `--file` and `--reason` identify the existing phase, external
  bundle and auditable reason for a proposal.
- `--dry-run` builds a read-only proposal preview. Without it, the immutable
  proposal is persisted under `.cw/` for inspection.
- `--proposal-id` and `--reference-id` select exactly one proposal or
  authorized reference for `show`.
- A proposal is bound to the exact project, active phase, workflow and plan
  revision, Completion Contract, existing approved scope, reference metadata,
  policy, and state hash. It cannot expand the approved scope.
- `show --proposal-id` reports whether that exact proposal remains current.
  `show --reference-id` checks the durable receipt and reports whether its
  governing workflow context remains current.
- `apply` requires the full proposal SHA-256 and explicit human authorization.
  Interactive use requires typing the full digest. Non-interactive use also
  requires `--yes --non-interactive`. The application uses the existing
  operation lock, state CAS, metadata backup, durable transaction and receipt.
- `--proposal-sha256`, `--apply` and `--authorize` are mandatory for apply;
  `--yes` and `--non-interactive` are required together when prompts are not
  available.
- `recover` completes only an exact already-authorized pending reference
  transaction. It fails closed if proposal, backup, context, or receipt data
  do not match.

An authorized reference identifies comparison content only. Its local source
claim is operator-declared; authenticity, provenance, dependency closure and
offline availability are not established. Reference authorization does not
authorize candidate adoption, create readiness, approve code, run a reviewer,
or create a gate. See [Governed content references](operations-recovery/governed-content-references.md).

```bash
cw content-reference propose --phase 01-example --file /absolute/path/reference.json --reason "Bind the reviewed vendor baseline" --dry-run --json
cw content-reference propose --phase 01-example --file /absolute/path/reference.json --reason "Bind the reviewed vendor baseline" --json
cw content-reference show --proposal-id gcrp-<64-hex-digits> --json
cw content-reference apply --proposal-id gcrp-<64-hex-digits> --proposal-sha256 sha256:<64-hex-digits> --apply --authorize
cw content-reference show --reference-id gcr-<64-hex-digits> --json
cw content-reference recover
```

## cw completion

**Syntax:** `cw completion [show|review|approve|reject|adopt] [--target TYPE]`

- `show` is the default and displays the contract, latest review, coverage, and pending proposal.
- `review` runs the independent read-only system completion reviewer.
- `approve` explicitly authorizes and appends the current extension proposal.
- `reject` records rejection without changing phases.
- `adopt` with `--target TYPE` explicitly adds a contract to a legacy workflow.

Supported adoption templates are `proof-of-concept`, `functional-prototype`,
`internal-tool`, `controlled-pilot`, `production`, and `public-release`.

```bash
cw completion show
cw completion review
cw completion approve
cw completion adopt --target controlled-pilot
```

`approve` is a supervisor-level human authorization boundary. A completion
reviewer or extension planner cannot invoke it or start proposed work.

## cw status

**Syntax:** `cw status`

Renders the effective workflow state, phase timeline, attempts, readiness, and
gate status. Counters derive from the validated contiguous gate chain.
`validation_attempt` counts persisted phase-validation evidence; it is not a
count of direct `cw validate` invocations. A command-level validation
failure can be available through `cw error` while `status.last_error` remains
unset, because it did not transition the workflow state.

```bash
cw status --json
```

This read operation explains inconsistent evidence and directs the user to
`cw repair` without silently mutating it.

In legacy JSON, `ready` means only that the readiness marker exists. The
additive `readiness` object reports `marker_present`, semantic `validity`
(`ABSENT`, `UNKNOWN`, `VALID`, `STALE`, or `INCOMPATIBLE`), whether validity
was checked, and a stable `reason_code`. Status reads local metadata and may
hash declared artifacts to confirm receipt freshness, but never runs workflow
commands, builds, reviewers, or AI. Consumers must not treat `ready=true` as
proof of validated readiness. If artifact storage is temporarily unreadable,
readiness remains `UNKNOWN` with `READINESS_EVIDENCE_UNAVAILABLE`; a missing
declared artifact is `STALE`.

See [Agent output protocol](llm-output.md) for versioned envelopes, fields,
pagination, redaction, exit codes, and LLM examples.

## cw capabilities

**Syntax:** `cw capabilities [--output=json|jsonl] [--llm] [--fields LIST]`

Reports Core, Plugin, Remote, schema, formatter, pagination, and command
capabilities without reading or modifying a project.

## cw schema

**Syntax:** `cw schema show NAME [--output=json|jsonl] [--llm] [--fields LIST]`

Returns the closed JSON Schema for a supported contract, including
`cw.output.v1`, `cw.preflight.policy.v1`, `cw.preflight.v1`,
`cw.content-reference-input.v1`, `cw.content-reference-proposal.v1`,
`cw.governed-content-reference.v1`, and `cw.content-reference-receipt.v1`.

## cw run

**Syntax:** `cw run [N] [--phases N] [--max-time DURATION] [--until PHASE] [--resume] [--dry-run] [--yes] [--non-interactive]`

- `--phases N` is equivalent to positional `N`.
- `--max-time DURATION` accepts bounded forms such as `30m`, `90m`, or `1h30m`.
- `--until PHASE` runs through one configured target and cannot accompany a phase count.
- `--resume` continues a safely recoverable batch with its original remaining budget.
- `--dry-run` previews scope without launching Codex.
- `--yes` answers confirmation but cannot bypass hard caps or human gates.
- `--non-interactive` disables prompts and fails if required confirmation is absent.

```bash
cw run 3 --max-time 2h
cw run --until 08-inventory --dry-run
```

The first phase/time/safety boundary wins. A completed workflow launches no phase.

## cw validate

**Syntax:** `cw validate`

Runs readiness, dependency, artifact, containment, configured command, and hash
checks for the current phase without semantic review.
This direct CLI check does not create a durable phase-validation attempt or
change workflow state. A successful check may refresh the readiness manifest's
verification receipt; a failed check stores a command diagnostic for `cw error`.

```bash
cw validate --verbose
```

Returns human-action exit `3` when there is nothing ready to validate.

## cw preflight

**Syntax:** `cw preflight --operation OPERATION [--phase ID]`

`--operation` is required and `OPERATION` is `start`, `validate`, or `review`.
`--phase` selects an explicit plan phase for the read-only inspection.

Evaluates only closed prerequisites declared in the approved workflow for the
selected operation and phase. Omitting `--phase` uses the current phase; for
`start` after an approval, it selects the next phase that `cw start` would
begin. Output is read-only and uses the `cw.preflight.v1` result inside the
unchanged `cw.output.v1` envelope in structured modes. Required `BLOCKED` or
`UNKNOWN` checks exit `3`. This diagnostic result is not cached or reusable
authority. See [Declarative preflight](preflight.md).

## cw review

**Syntax:** `cw review [recover-infrastructure|authorize-retry] [--human-approve] [--phase ID] [--review-ref PATH] [--expected-review-sha256 SHA256] [--expected-workflow-sha256 SHA256] [--expected-state-sha256 SHA256] [--reason TEXT] [--dry-run|--apply] [--acknowledge-unverifiable-legacy]`

Runs the independent read-only reviewer after validation. `--human-approve`
verifies and accepts a pending human gate; it is not an approval bypass.

```bash
cw review
cw review --human-approve
```

Only semantic `REVISE` consumes an attempt. Infrastructure failures are separate.

`recover-infrastructure` is a separate, fail-closed historical correction. It
requires the exact active `REVISE` review, its digest, workflow/state CAS, a
reason, and exactly one of preview or explicit apply. CW accepts it only when a
validated Verification Receipt and a linked structured infrastructure event
prove that the reviewer attempted a command and encountered infrastructure
failure. Unlinked logs are rejected fail-closed.
`--phase` and `--review-ref` select the active evidence; the three independent
CAS controls are `--expected-review-sha256`, `--expected-workflow-sha256`, and
`--expected-state-sha256`. `--reason` is mandatory.

```bash
cw review recover-infrastructure \
  --phase 02-active \
  --review-ref .cw/reviews/02-active-attempt-01.json \
  --expected-review-sha256 sha256:<review-hash> \
  --expected-workflow-sha256 sha256:<workflow-hash> \
  --expected-state-sha256 sha256:<state-hash> \
  --reason "Reviewer cache failure was misclassified" \
  --dry-run --output=json
```

Replace every angle-bracket placeholder with the live value reported by CW.
Apply uses the same command with `--apply` instead of `--dry-run`. It restores
one attempt, records backup/supersession/receipt evidence, and leaves a
retryable infrastructure error. It never runs commands or agents; run `cw
retry` separately.

`authorize-retry` is the explicit human-authorized path for an unverifiable
historical `REVISE`. It creates one pending authorization without changing
attempt counters. `cw retry` then regenerates deterministic verification and
readiness; a technical error leaves the authorization pending, while the next
semantic `REVISE` or `APPROVE` consumes it exactly once. The explicit
`--acknowledge-unverifiable-legacy` flag is required for this operation.

```bash
cw review authorize-retry \
  --phase 02-active \
  --review-ref .cw/reviews/02-active-attempt-01.json \
  --expected-review-sha256 sha256:<review-hash> \
  --expected-workflow-sha256 sha256:<workflow-hash> \
  --expected-state-sha256 sha256:<state-hash> \
  --reason "Authorize a fresh review of unverifiable historical evidence" \
  --acknowledge-unverifiable-legacy \
  --apply
```

## cw retry

**Syntax:** `cw retry`

Interrupted retry reconciliation is a separate, human-authorized action:

```bash
cw retry reconcile --dry-run --json
cw retry reconcile --retry-id rt-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa --reason "Explain why reconciliation is needed" --dry-run --json
cw retry reconcile --retry-id rt-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --reason "Explain why reconciliation is needed" \
  --expected-state-sha256 sha256:STATE_HASH \
  --expected-workflow-sha256 sha256:WORKFLOW_HASH \
  --proposal-sha256 sha256:PROPOSAL_HASH --apply --authorize --json
```

Retries the classified planning, implementation, verification, or review
operation. Review recovery regenerates verification evidence deterministically
before semantic review; it does not automatically reuse historical receipts.
A review retry never invokes the implementer.

`retry reconcile --dry-run` lists unresolved operations without writing. A
targeted preview is eligible only when one identified retry remains open, its
durable state and history agree, the recorded retry supervisor is absent, and
CW finds no active operation lock, managed run, or live matching session owner.
New review and implementation retries are correlated with a managed run so CW
can inspect the child process as well. A verification retry without a durable
managed-run record remains indeterminate because a validator child may outlive
its supervisor. Legacy starts and operations without sufficient process
tracking evidence remain indeterminate. Apply
uses `--retry-id`, `--reason`, `--expected-state-sha256`,
`--expected-workflow-sha256`, `--proposal-sha256`, `--apply`, and
`--authorize`; `--dry-run` is the read-only preview mode. Apply requires the
exact state SHA, workflow SHA, proposal SHA, and reason. With
`--authorize`, CW checks the proposal again, requires an interactive terminal,
and asks the operator to type the full proposal SHA-256. The resulting local
human authorization is bound to the proposal and retry ID and is recorded in
the receipt. CW takes a backup and appends a reconciliation event; it preserves
the original `retry_started` event and error, creates no gate, and does not
claim the interrupted operation succeeded. A reconciled retry can then be
retried as a new operation. Repeating the exact apply is idempotent. This is a
local CLI authorization record, not a cryptographic identity assertion.

```bash
cw error
cw retry
```

It refuses deterministic configuration errors and completed workflows.
For a stranded `PLANNING` state, it resumes only when the project identity,
empty plan, unbound workflow metadata, and pending goal satisfy the safe
recovery preconditions. Ambiguous or partially persisted planning state is
rejected for explicit repair.

## cw history

**Syntax:** `cw history [--phase PHASE]`

Shows the audit timeline reconstructed from gates, reviews, and events.
`--phase PHASE` narrows the result.

```bash
cw history --phase 08-inventory
```

## cw explain

**Syntax:** `cw explain`

Explains why the workflow is blocked and names a safe recovery without writing.

```bash
cw explain
```

## cw mcp

**Syntax:** `cw mcp [serve|chatgpt-dev] [--project PATH] [--allowed-root PATH] [--surface read-only|controlled-actions]`

Starts the optional governed local MCP runtime over stdio. `--project`
authorizes an initialized CW project and may be repeated. `--allowed-root`
constrains configured projects to a canonical local boundary and may also be
repeated. With neither option, the current project is the only allowed root.

```bash
cw mcp serve --project /absolute/path/to/project
```

Project paths are startup configuration supplied by the local operator; MCP
tool calls use opaque handles. Stdout is reserved for protocol messages and
diagnostics go to stderr. The closed surface adds only authorized phase start,
configured validation, independent review request, narrow retry, and operation
poll/cancel to the read tools. It exposes no arbitrary shell/filesystem/Git,
gate, repair, rebaseline, or extension-authorization operation. Install the optional
`codex-workflow[mcp]` dependency before serving.

`cw mcp chatgpt-dev` is the Secure MCP Tunnel development bootstrap. It
requires at least one explicit `--project`, fixes the typed origin to
`chatgpt_app`, and defaults `--surface` to `read-only`. Select
`--surface controlled-actions` only when the tested ChatGPT workspace permits
write actions. A blocked known tool returns
`PLATFORM_CAPABILITY_UNAVAILABLE`; high-consequence actions remain absent.

## cw remote

**Syntax:** `cw remote gateway|pair|grant|agent [OPTIONS]`

Starts or configures the optional CW Remote implementation candidate:

- `gateway` serves the OAuth-protected Streamable HTTP MCP resource and the
  signed agent control endpoints. A public deployment must terminate TLS and
  use canonical HTTPS issuer, resource, and JWKS URLs.
- `pair` creates a local asymmetric device credential and requests a
  short-lived, single-use pairing challenge. It prints the gateway pairing page
  URL and a human-readable code; browser OAuth login and explicit Approve or
  Reject complete the ceremony.
- `grant` explicitly maps one canonical local CW project to a remotely opaque
  handle after the device has been paired.
- `agent` starts the outbound-only long-poll client for the locally stored
  project grants.

```bash
cw remote gateway --issuer-url https://identity.example.invalid \
  --resource-url https://gateway.example.invalid/mcp \
  --jwks-url https://identity.example.invalid/jwks.json
cw remote pair --gateway-url https://gateway.example.invalid
cw remote grant --gateway-url https://gateway.example.invalid --project .
cw remote agent --gateway-url https://gateway.example.invalid
```

The examples are non-routable placeholders, not deployed CW services. Remote
support requires `codex-workflow[remote]`. The command never grants a path
received from a remote caller, and no high-consequence authorization is
discoverable through the gateway.

Gateway options are `--issuer-url`, `--resource-url`, `--jwks-url`,
`--database`, `--host`, and `--port`. Agent/operator options are
`--gateway-url`, `--credentials`, `--state`, `--device-name`, `--project`, and
`--allowed-root`. Credentials and state default to the cross-platform CW global
configuration directory; secrets are never printed by the gateway or agent.

## cw inspect

**Syntax:** `cw inspect [session|run|completion] [RUN_ID]`

`session` inspects the active/latest execution. `run RUN_ID` selects one record.
`completion` emits normalized Completion Contract, review, proposal, and cycle
evidence suitable for automation.

```bash
cw inspect session
cw inspect run run_0123456789abcdef0123456789abcdef --verbose
cw inspect completion --json
```

## cw logs

**Syntax:** `cw logs [--run RUN_ID]`

Reads the latest or selected redacted structured event log. `--run RUN_ID`
selects a stable CW run identity rather than a PID.

```bash
cw logs --run run_0123456789abcdef0123456789abcdef
```

## cw doctor

**Syntax:** `cw doctor [--reviewer] [--integrations] [--codex] [--performance] [--processes]`

- `--reviewer` adds a live ephemeral connectivity/structured-output check and
  separately reports reviewer sandbox/hooks/web isolation plus private
  Verification Executor temp/cache preflight and cleanup. It does not run any
  workflow command.
- `--integrations` inspects configured integration health.
- `--codex` reports the latest sanitized managed Codex invocation.
- `--performance` shows measurable startup timings only.
- `--processes` distinguishes current, stale, and unrelated processes.

```bash
cw doctor
cw doctor --integrations --codex --verbose
```

The ordinary command is local; explicitly requested live checks may contact Codex.

## cw error

**Syntax:** `cw error [--raw]`

Shows the latest structured diagnostic. `--raw` includes complete redacted detail.

```bash
cw error
cw error --raw
```

## cw repair

**Syntax:**

```text
cw repair [--reopen PHASE]
cw repair --dispose-session (--dry-run | --propose)
cw repair --dispose-session --proposal-id ID [--apply --proposal-sha256 SHA --authorize]
cw repair --dispose-session --recover
cw repair --reconcile-protected-metadata --reason TEXT (--dry-run | --propose)
cw repair --reconcile-protected-metadata --proposal-id ID [--apply --proposal-sha256 SHA --authorize]
cw repair --reconcile-protected-metadata --recover
```

Backs up and atomically reconciles CW metadata from validated evidence.
`--reopen PHASE` explicitly invalidates dependent gates after backup.

`--dispose-session` is a separate, exact-authorization recovery for an
implementer session whose matching run is complete and recorded
`project_change_observation.status` as `unavailable`. It verifies project and
plan identity, current state, process absence, the session, readiness, and run
records. The proposal binds the preserved review history and exact effects.
Apply makes a complete metadata backup, removes only the stale session and its
matching readiness manifest, and appends an audit receipt. It does not rebuild
the missing baseline, validate or adopt artifacts, change a gate, or grant
readiness or completion. A later adoption flow must build a new inventory.
Its mode flags are `--dry-run`, `--propose`, `--proposal-id`, `--proposal-sha256`,
`--apply`, `--authorize`, `--yes`, `--non-interactive`, and `--recover`.

`--reconcile-protected-metadata` separately records exact content provenance
for the six protected Core `.codex` files. It requires an explicit active plan
revision, valid project identity, a quiescent workflow, exact current Core
generator bytes for hooks/prompts/schemas, and the current workflow's audited
revision/history. The five template-equivalent files do not attest their
historical writer. Exact application backs up all six files, binds their hashes
to the human-authorized proposal digest, and records an audit receipt without
changing `.codex`, granting readiness, or creating a gate. Unknown or modified
content blocks proposal creation. An applied receipt may be supplied separately
to `cw candidate adopt --protected-metadata-reconciliation-id ID`; Core checks
its identity, revision and file hashes again. The reconciliation flags are
`--reason`, `--dry-run`, `--propose`, `--proposal-id`, `--proposal-sha256`,
`--apply`, `--authorize`, `--yes`, `--non-interactive`, and `--recover`.

```bash
cw explain
cw repair
cw repair --dispose-session --dry-run
cw repair --dispose-session --propose
cw repair --dispose-session --proposal-id <proposal-id>
cw repair --dispose-session --proposal-id <proposal-id> --apply \
  --proposal-sha256 sha256:<exact-digest> --authorize
cw repair --dispose-session --recover
cw repair --reconcile-protected-metadata --reason "Record verified managed metadata" --dry-run --json
cw repair --reconcile-protected-metadata --reason "Record verified managed metadata" --propose --json
cw repair --reconcile-protected-metadata --proposal-id <proposal-id>
cw repair --reconcile-protected-metadata --proposal-id <proposal-id> --apply \
  --proposal-sha256 sha256:<exact-digest> --authorize
cw repair --reconcile-protected-metadata --recover
cw repair --dry-run --dispose-session
cw repair --propose --dispose-session
cw repair --proposal-id <proposal-id> --dispose-session
cw repair --apply --proposal-id <proposal-id> --dispose-session \
  --proposal-sha256 sha256:<exact-digest>
cw repair --authorize --proposal-id <proposal-id> --dispose-session
cw repair --proposal-sha256 sha256:<exact-digest> --dispose-session
cw repair --recover --dispose-session
cw repair --yes --non-interactive --apply --proposal-id <proposal-id> \
  --proposal-sha256 sha256:<exact-digest> --authorize --dispose-session
```

!!! warning
    Do not run `cw repair --reopen PHASE` as a generic retry. Normal repair does
    not fabricate approvals or modify application code.

!!! warning
    Session disposition requires explicit confirmation of the exact proposal
    digest. In non-interactive use, add both `--non-interactive --yes`. If an
    interrupted transaction exists, other workflow operations fail closed until
    `cw repair --dispose-session --recover` completes it.

## cw config

**Syntax:** `cw config [set KEY VALUE]`

Shows effective non-secret policy or validates and writes one supported setting.

```bash
cw config
cw config set execution.default_phases 1
```

## cw governance

**Syntax:** `cw governance [configure|diagnose|authorize|invalidate|remote-plan] [--mode solo-maintainer|team-reviewed|detect] [--pr NUMBER] [--head-sha SHA] [--base-sha SHA] [--reason TEXT] [--yes] [--non-interactive] [--replace]`

- `configure` selects an explicit review model; `detect` uses current GitHub permissions.
- `diagnose` reads collaborators, reviews, protection, and checks without mutation.
- `authorize` creates SHA-bound solo-maintainer evidence after all checks pass.
- `invalidate` preserves and invalidates one exact authorization before a separate reauthorization.
- `remote-plan` shows the minimum branch-protection change but never applies it.
- `--mode` selects `solo-maintainer`, `team-reviewed`, or explicit GitHub detection.
- `--pr` binds diagnosis and authorization to one pull request.
- `--head-sha` identifies the exact authorization head commit to invalidate.
- `--base-sha` disambiguates authorizations sharing a PR and head.
- `--reason` records a required, non-empty invalidation reason.
- `--non-interactive` disables prompts and requires explicit mode/confirmation options.
- `--yes` is the explicit non-interactive authorization confirmation.
- `--replace` is required to replace an existing explicit mode.

```bash
cw governance configure --mode solo-maintainer --non-interactive
cw governance diagnose --pr 34
cw governance authorize --pr 34 --yes --non-interactive
cw governance invalidate --pr 37 --head-sha SHA --reason incomplete-base-sha-evidence
cw governance remote-plan --pr 34 --json
```

CW authorization is not a GitHub review. Team mode always requires a current
approval by another authorized account.

## cw integrations

**Syntax:** `cw integrations [status|check|info] [NAME]`

`status` is the default summary, `check` performs health checks, and `info NAME`
shows one integration's requirement, health, and impact.

```bash
cw integrations status
cw integrations info vercel
```

## cw update

**Syntax:** `cw update [rollback] [--check] [--info] [--version VERSION] [--channel stable|beta|dev] [--with-remote]`

- `--check` queries availability without installing.
- `--info` shows trusted release information.
- `--version VERSION` selects an explicit version.
- `--channel stable|beta|dev` changes channel for this invocation.
- `--with-remote` stages `codex-workflow[remote]` dependencies inside the
  selected managed runtime before atomic activation. Later updates preserve
  that runtime feature.
- `rollback` returns to the retained prior healthy version.

```bash
cw update --check
cw update --info
cw update --with-remote
cw update rollback
```

Only one update action may be selected. Source installations are not self-updated.

## cw changelog

**Syntax:** `cw changelog`

Displays bundled trusted release history without contacting a release service.

```bash
cw changelog
```

## cw version

**Syntax:** `cw version` or `cw --version`

Both forms show the same installed Core / CLI version. `cw --version` is the
project-independent compatibility form; `cw version` retains verbose and JSON
diagnostics for installation paths, build/source fingerprints, and
stale-install detection.

```bash
cw version --verbose
cw --version
```

## cw help

**Syntax:** `cw help`

Shows the compact public command index and examples.

```bash
cw help
```
