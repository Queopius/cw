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

## Protected Core metadata

The six protected `.codex` resources remain outside ordinary plan amendments
and artifact adoption. When their provenance must be recorded, use the separate
protected metadata reconciliation operation:

```bash
cw repair --reconcile-protected-metadata \
  --reason "Record the verified Core-managed project metadata" --dry-run --json

cw repair --reconcile-protected-metadata \
  --reason "Record the verified Core-managed project metadata" --propose --json

cw repair --reconcile-protected-metadata \
  --proposal-id pmr-<64-hex-digits> --json

cw repair --reconcile-protected-metadata \
  --proposal-id pmr-<64-hex-digits> \
  --proposal-sha256 sha256:<64-hex-digits> --apply --authorize
```

Core compares five hook, prompt, and schema files byte for byte with this
installed Core build's templates and controller rendering. This establishes
exact current generator equivalence, not the historical writer of those five
files. It verifies the workflow file through the project identity, explicit active plan revision,
state binding, validated workflow history, and matching governed backups when
available. Unknown or modified content blocks proposal creation; an operator
must preserve it and use an independently verified Core source or backup before
retrying. A location or filename alone is not provenance.

Application makes a full metadata backup, records all six exact hashes, and
adds one audited event under the exact proposal digest. It does not change the
protected files, workflow state or plan, and grants no readiness, gate,
acceptance, or completion result. The separate adoption proposal may include
the applied reconciliation with
`--protected-metadata-reconciliation-id pmr-<64-hex-digits>`. Core then checks
the receipt, workflow revision, project identity, and current bytes again.
Only those six exact paths are accounted for; other `.codex` paths remain
protected and block ordinary adoption.

If the transaction stops after the state CAS, recover only its recorded
receipt:

```bash
cw repair --reconcile-protected-metadata --recover
```

## Exact plan scope

A verified Cargo hierarchical reference accounts for the complete physical
tree only after Core validates its exact reference, path, and current tree
comparison. Those descendants are represented by that reference in the
candidate inventory and do not also appear as ordinary out-of-scope paths.
This handling applies only to the exact authorized reference path; vendor
content remains subject to physical integrity limits and is not hidden from
inventory. Core reports the total count and a bounded sample of any other
out-of-scope changes.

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

cw candidate adopt --phase 01-example \
  --reason "Inspect the exact previously authorized Cargo vendor baseline" \
  --content-reference-id gcr-<64-hex-digits> --propose --json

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

The flat adoption inventory is bounded to 20,000 inspected entries. An
explicitly selected current Cargo vendor reference uses the adapter's separate
100,000-entry ceiling for that exact subtree; this does not raise the flat
limit elsewhere. The other limits are 2 MiB Git status output and a 64 MiB
Git index. An exceeded limit,
malformed status, unsupported no-follow descriptor capability, unsafe path,
symlink, hard-linked file, changing file/index, or unverifiable project
identity blocks the operation. CW does not claim that this bounded scan
audits every file in a repository: it covers the declared artifacts and the
approved review paths, while any reported non-ignored change outside that
scope blocks adoption.

For a phase that already contains an exact recursive Cargo vendor review path,
the operator may select one current `cargo-vendor` content reference with
`--content-reference-id`. This does not amend the phase. Core revalidates the
reference's exact project, phase, plan revision, policy and Completion
Contract, then runs the closed Cargo adapter and full hierarchical tree
comparison. Every descendant is checked under the adapter's own 100,000-entry
and byte limits. The adoption inventory binds the reference record and receipt
hashes, full-tree digest, comparison and counts rather than copying all vendor
entries into the flat file list. The inventory does not treat the reference as
authentic, establish offline closure, or exempt any content from review.

By default, and for every plan without an explicit policy, Core reconstructs
the complete per-file enumeration from the authorized reference and includes
the actual content of each reviewed file in the ordinary review bundle. The
existing 1 MiB per-file and 4 MiB aggregate semantic-review content limits
apply; an oversized individual file or bundle remains blocked. Existing plans
without `review_content_policy` retain this behavior and their existing
evidence schemas.

A newly approved phase may explicitly opt one exact recursive review path into
`cw.review-content-policy.v1` with mode `governed-hierarchical` and the closed
`cargo-vendor` reference kind. Its exact current governed reference is still
required and rechecked against the approved plan, reference, and complete tree.
The inventory must finish with complete physical coverage and an exact
deterministic integrity match. The whole tree is inventoried and bound, but
individual dependency bytes are omitted from the semantic-review prompt. This
policy is part of the approved phase contract; it is not inferred from a
directory name, `.gitignore`, or adapter result.

For that explicitly authorized tree, the 1 MiB per-file and 4 MiB aggregate
limits apply to content delivered for semantic review, not to bytes inventoried
deterministically. No summary, digest, classification, or reference proves
authenticity, provenance, dependency trust, reproducibility, or offline
closure. The Reviewer must mark a criterion UNKNOWN if it needs an omitted
file's contents; UNKNOWN cannot pass a blocking criterion. A path whose policy
is `individual`, or any path in a legacy plan, continues to receive each file's
actual content subject to the existing bounds. Other declared artifacts and
supplemental review content remain subject to the same bounds. The complete
constructed prompt still has the existing 4 MiB `PromptTransport` ceiling and
is rejected before entering `REVIEWING` if it is too large.

Policy-bound review bundles use `cw.semantic-review-evidence.v3`. They carry
the policy digest and a per-reference record of physical coverage, exact
integrity comparison, counts, content bytes inventoried, whether individual
content was included, and explicit `NOT_ASSESSED`/`UNKNOWN` trust properties.
Legacy hierarchical bundles without this new policy retain
`cw.semantic-review-evidence.v2`, with each reviewed file present once in
`observed_changes` as `[path, kind, sha256, content]`; non-hierarchical legacy
bundles retain `cw.semantic-review-evidence.v1`. The v2 bundle declares
UTF-8/line-ending normalization once. Neither schema change modifies the
Reviewer tools, access, or number of calls.

Candidate status is still recorded and out-of-scope changes still block. The
Core lock does not exclude external writers; the current reference and
candidate inventory are rechecked at proposal, apply, validation and review
boundaries.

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
policy-bound hierarchical review over more than 20,000 entries and more than
4 MiB inventoried dependency bytes, individual-review size enforcement, and
the absence of an adoption-created gate. Fixture actors and reviewer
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
