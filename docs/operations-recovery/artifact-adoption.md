# Governed candidate adoption

Candidate adoption binds existing repository work to the current approved
phase so CW can validate and review it without automatically starting an
Implementer. It is an explicit, auditable state operation; it is not a quality
decision, plan amendment, readiness result, review, gate, or completion approval.

The operator must use an approved plan and the current, ungated phase. A live
Implementer session, active run, readiness marker, incompatible transaction,
gate, or unresolved infrastructure error blocks adoption. Additional changed
files outside the phase's artifacts and review paths also block it. Extend the
plan through [governed plan amendment](../plan-revisions.md) before proposing
work outside the authorized scope.

## Operation distinctions

| Operation | Purpose | Authority effect |
| --- | --- | --- |
| Operation reconciliation | Resolve a specifically identified interrupted operation from its durable evidence. | Records a supported recovery; never invents historical identity or outcome. |
| Evidence recovery | Recreate current evidence only after the current inputs pass their checks. | Does not transfer an old readiness, review, or gate. |
| Artifact adoption | Bind an exact, inspected candidate inventory to an approved current phase. | Records an exact human-authorized adoption; does not approve quality. |
| Workflow continuity | Continue from validation/review or start a focused Implementer session for incomplete work. | Uses the normal validation, review, and gate transitions. |
| Workflow succession | Establish a new workflow when existing authority cannot safely be continued. | Requires its own plan and approvals; adoption does not silently create it. |

Adoption does not reconcile unknown historical operations. Indeterminate retry
records remain indeterminate until an applicable reconciliation contract proves
more. It does not transfer historical readiness, reviews, gates, or approvals.

## Inspect and authorize an exact candidate

First request a read-only preview. Persisting a proposal is a separate operation
and does not change the active plan or workflow state.

```bash
cw candidate adopt --phase 01-example \
  --reason "Reuse the completed work already present in this phase" \
  --dry-run --json

cw candidate adopt --phase 01-example \
  --reason "Reuse the completed work already present in this phase" \
  --propose --json

cw candidate adopt --proposal-id ca-<64-hex-digits> --json
```

Inspect the full proposal and its SHA-256. Apply is bound to that proposal and
the observed workflow/state CAS. Interactive application requires typing the
full digest:

```bash
cw candidate adopt --proposal-id ca-<64-hex-digits> \
  --proposal-sha256 sha256:<64-hex-digits> --apply --authorize
```

For a deliberately non-interactive operator invocation, the exact digest,
`--authorize`, `--non-interactive`, and `--yes` are all required. The trust
boundary is the locally trusted CW process and explicit operator invocation;
this is not cryptographic proof against another process with the same OS-user
permissions.

The immutable proposal binds project/workflow identity, current phase, plan and
revision hashes, state hash, Completion Contract hash, candidate inventory,
provenance limitations, compatibility, evidence policy, and the proposed next
operation. Proposal inspection and preview do not execute the Implementer or
Reviewer. Required preflight is re-evaluated immediately before application;
BLOCKED or UNKNOWN required checks prevent adoption.

## Candidate inventory and limits

The inventory records:

- Project identity matched to the local Git repository identity.
- Workflow, active plan revision, phase, Completion Contract, and Git HEAD/branch.
- SHA-256 of the Git index, separate index/worktree status codes, and hashes of
  declared artifacts and bounded files under the approved review paths.
- Relevant untracked and ignored files inside the review scope. `.gitignore`
  never removes an in-scope file from inventory.
- Missing declared artifacts and additional in-scope review files.
- The source as a local Git worktree. A content hash proves byte identity only;
  it does not prove authorship, origin, correctness, or quality.

Inventory is bounded to 20,000 inspected entries, 1 MiB per file, 4 MiB total
review content, 2 MiB Git status output, and a 64 MiB Git index. An exceeded
limit, malformed status, unsupported no-follow descriptor capability, unsafe
path, symlink, hard-linked file, changing file/index, or unverifiable project
identity blocks the operation. CW does not claim that this bounded scan
audits every file in a repository: it covers the declared artifacts and the
approved review paths, while any reported non-ignored change outside that
scope blocks adoption.

CW's project lock coordinates CW operations; it cannot exclude arbitrary
external writers. The proposal and application recheck state, plan, index,
paths, and hashes. Validation rechecks the candidate after deterministic
commands; review rechecks it after the Reviewer and before an automatic gate.
A change detected at those boundaries blocks the transition. These checks do
not claim system-wide writer exclusivity.

## Continuation and evidence

For a complete compatible candidate, `cw validate` runs current deterministic
checks and, only on success, creates schema-version 2 readiness bound to the
adoption receipt and current inventory. It creates no Implementer session.
`cw review` then uses the normal independent Reviewer. Only the normal review
and gate logic can approve the phase. Human-review phases still require their
usual separate human action.

For a partial candidate, validation reports the missing declared artifacts.
An explicit `cw start` creates a real Implementer session and provides the
bounded inventory and missing artifacts, asking the Implementer to preserve
existing valid work and focus only on missing artifacts or audited REVISE
findings. Complete adopted candidates cannot be started directly. When that
focused session completes, readiness schema version 2 retains the adoption
receipt identity, records a fresh candidate inventory hash, and includes the
actual session ID created for that continuation. It does not invent an
Implementer session for a complete candidate. The Reviewer receives the
current reviewed-scope changes, including in-scope supplemental files created
during focused continuation, and Core rechecks the candidate identity after
review and before an automatic gate. A REVISE review retains its exact audited
findings and does not create a gate.

If an authorized active plan amendment must widen the phase after adopted
readiness exists, amendment preflight validates the readiness v2 adoption
receipt, its plan and workflow provenance, and the real continuation
event/session identity where present before recording it as superseded
evidence. It does not require the current candidate bytes to match that
readiness inventory: this path preserves the readiness as historical evidence
so an amendment can invalidate it after relevant content changes. It never
accepts that readiness as current for the amended contract. Normal validation
and review require a fresh candidate inventory under the amended scope.

Old validation evidence is preserved but not reused by default. Current
deterministic validation must prove the present candidate and environment;
the Reviewer remains independent. An adoption receipt and history event are
append-only. The backup covers CW metadata and is bound to the exact prior
state hash. Active-amendment evidence is read and hashed from one stable file
identity: no-follow directory descriptors where supported, and, on Windows,
checked path/open-handle identities with reparse-point checks before and after
the bounded read. No prior gate is copied or transferred. Windows platform
acceptance remains a separate requirement.

If application is interrupted, normal workflow commands fail closed while the
durable adoption transaction is pending. Recover it with:

```bash
cw candidate recover
cw status --json
cw history
```

Recovery either removes a transaction whose state still matches its recorded
pre-application state or completes the exact receipt when the state matches
its recorded post-application state. Any third state or conflicting receipt
blocks recovery. Exact apply replay is idempotent and creates no second history
event or gate.

## Public output and compatibility

`cw candidate adopt --json` exposes the immutable proposal, inventory, CAS
identities, preconditions, compatibility, and next operation. `cw status` may
report a valid adoption receipt while explicitly marking the current candidate
`NOT_RECHECKED`; that field is not readiness. `cw.output.v1` projects the
allowlisted `candidate.adopt`, `candidate.recover`, and `status` fields.

Readiness schema version 1 remains session-bound and unchanged. Version 2 is
adoption-bound and stores both the immutable adoption inventory hash and the
hash of the current candidate snapshot used for readiness. It may also contain
the actual `session_id` of a focused continuation; that identifier is checked
against the active session and the append-only continuation event. Complete
adoption does not fabricate a session ID. Existing workflows do not acquire an
adoption record or new readiness unless an operator explicitly uses the new
command. Any incompatible Completion Contract or phase change invalidates
adoption context; the original plan must be amended using the separate
governed amendment process.

## Verified behavior and limitations

Local deterministic fixtures cover complete and partial candidates, focused
continuation through readiness, validation and review, no redundant
Implementer call for a complete candidate, exact human authorization,
stale state/content/index, altered proposal, out-of-scope changes, ignored
in-scope files, symlinks, required preflight blocking, transactional recovery,
readiness recovery, independent review, candidate mutation during review,
and the absence of an adoption-created gate. Fixture actors and reviewer
responses are synthetic and do not establish real provider or platform
acceptance.

The bounded no-follow implementation fails closed on platforms that do not
provide the descriptor operations it requires; multiplatform acceptance must
be demonstrated separately. Same-user or administrative external processes
are outside the cooperative lock boundary. Adoption is therefore not a
physical snapshot or a proof of provenance. It is not a replacement for plan
amendment, operation reconciliation, deterministic validation, independent
review, or the Completion Contract.

## Engineering quality traceability

| Policy | Application in this capability | Evidence or limit |
| --- | --- | --- |
| ENG-01 | Inventory, proposal, authorization, transaction and projection have separate responsibilities and bounded diagnostics. | Focused positive/negative fixtures; semantic maintainability remains subject to independent review. |
| ENG-02 | The Core owns candidate identity and transitions; the CLI authorizes and presents; the existing verifier and reviewer retain their boundaries. | No project-language or provider-specific policy is added. |
| ENG-03 | The change is isolated from prior candidate commits and preserves existing session-bound readiness schema v1. | Focused regressions and final Core suite are required; external platform behavior remains pending. |
| ENG-04 | The inventory operates on repository paths, Git identity and the generic phase contract. | Platform no-follow support is required; unsupported platforms block. |
| ENG-05 | No framework detection or technology profile is introduced. | Technology profiles remain a separate future capability. |
| ENG-06 | Proposals accept no project-declared commands; normal declared validation and preflight remain under Core policy. | Required preflight BLOCKED/UNKNOWN prevents apply; reviewer cannot execute project commands. |
| ENG-07 | Adoption supplies candidate identity only; validation, independent review, human gates and the Completion Contract retain their existing authorities. | Fixtures assert adoption alone creates no readiness or gate. |
| ENG-08 | Content, plan, state, index, authorization and receipt identities are linked; exact replay is idempotent. | Hashes prove bytes, not authorship; external writers are not excluded by CW locks. |

Security is preserved through bounded no-follow inventory, explicit proposal
authorization, CAS and transactional receipts. Performance and economic cost
are bounded by entry and byte limits and by avoiding an Implementer call for a
complete candidate; no monetary or provider-token savings are inferred from
synthetic fixtures. Resilience comes from durable receipts and transaction
recovery; historical reviews, evidence and gates are not transferred.
