# Governed content references

## Purpose

`cw content-reference` records an operator-authorized comparison reference for
the supported synthetic/static Cargo vendor contract. The reference is
separate from candidate adoption. It does not grant workflow authority, widen
the approved phase scope, approve code, create readiness, run a reviewer, or
create a gate.

The operator supplies one strict JSON bundle through an absolute path outside
the project being inspected. CW reads that file without following symlinks,
checks that it is a bounded single-link regular file, and stores the normalized
reference proposal and expected hierarchical entries under `.cw/`. The source
locator is represented by a digest, not a copied external filesystem path.
The implementation requires descriptor-relative no-follow opens; platforms
that lack these primitives fail closed. Native Windows is currently
unsupported for proposal input.

The first supported reference kind is deliberately narrow: `cargo-vendor`.
It binds the Cargo metadata snapshot and the `cw.content-inventory.v1`
reference manifest to an exact existing phase scope. `manifest_path` and
`lock_path` are explicit canonical project-relative paths; they must end in
`Cargo.toml` and `Cargo.lock` and share a parent directory. A nested single-
package manifest is supported without discovery. Workspaces remain unsupported.
The Cargo configuration path is still the explicit project-root
`.cargo/config.toml`. All metadata paths must already be in the approved phase
scope; the vendor directory must already have the exact recursive review path
`<vendor_path>/**`. The operation cannot amend the plan or add paths.
The supported manifest subset includes package `description` and `authors`,
`[lib]` `name` and `crate-type`, and dependency inline tables containing only
`version` and `features`. Other target, workspace, source, or dependency fields
remain unsupported and fail closed.
Cargo vendor checksum files may omit `$comment` or use Cargo's exact generated
non-security warning. Other checksum metadata fields or comment values remain
unsupported and fail closed; this marker is not authentication evidence.

## Propose and inspect

Preview without writing a proposal:

```bash
cw content-reference propose \
  --phase 01-example \
  --file /absolute/path/reference-bundle.json \
  --reason "Bind the reviewed vendor baseline" \
  --dry-run --json
```

Persist an immutable proposal for inspection by omitting `--dry-run`. The
proposal binds the project and workflow, active phase, plan revision and hash,
Completion Contract hash, exact existing artifacts and review paths, policy
identity, expected state hash, reference document, expected entries, source
claim and proposal digest. The source claim remains operator-declared.

Inspect the persisted proposal and its currentness:

```bash
cw content-reference show --proposal-id gcrp-<64-hex-digits> --json
```

Proposal creation and inspection are read-only with respect to the workflow
state, plan and gates. Persisting a proposal creates only proposal evidence
under `.cw/`.

## Exact human authorization and application

The operator must inspect the full proposal and authorize the exact
`proposal_sha256`. Interactive application asks for the complete digest. A
non-interactive caller must pass both `--yes` and `--non-interactive` with
`--authorize`; those flags still bind the authorization to the exact supplied
digest.

```bash
cw content-reference apply \
  --proposal-id gcrp-<64-hex-digits> \
  --proposal-sha256 sha256:<64-hex-digits> \
  --apply --authorize
```

Application rechecks the proposal, project state, workflow and plan context
under CW's existing operation lock. It verifies the backup and state hash
before recording the reference. The record is installed atomically with a
durable transaction journal and receipt. CW's lock coordinates CW operations;
it does not exclude external writers. A changed state or context fails closed.

An exact replay is idempotent. A plan, phase, scope, policy or Completion
Contract change makes the reference stale for current use. The proposal,
record and receipt are consistency-checked against one another and retained
for audit. Their local hashes detect accidental mismatch; they are not
cryptographic signatures and do not provide tamper-proof storage against an
actor able to rewrite the project's `.cw` files.

## Recovery

If the process stops after the transaction journal is durable, use:

```bash
cw content-reference recover
```

Recovery finishes only the exact pending reference transaction after checking
its proposal, authorization evidence fields, backup, before-state hash and
current workflow context. It does not change workflow state. A malformed or
inconsistent transaction remains blocked for operator investigation; recovery
does not guess or repair its contents.

## Trust and limits

These are separate properties:

- **Identity/integrity:** CW hashes the supplied reference bytes and expected
  hierarchical entries and checks their internal consistency.
- **Authorization:** CW records that an explicit human CLI action was bound to
  the exact proposal digest using the existing authorization mechanism.
- **Authenticity and provenance:** not assessed. A local checksum or
  operator-provided source claim does not prove who produced the reference.
- **Coverage:** the reference manifest must be complete and internally
  consistent within the declared supported subset and resource limits.
- **Compatibility:** the record binds the reference to the current plan scope.
  Artifact Adoption may separately select its exact ID; Core then revalidates
  the record and compares every current vendor entry before binding its digest
  to the adoption proposal. Neither step widens the approved plan scope.
- **Offline closure:** not assessed. Neither Cargo metadata nor a vendor
  checksum proves that every required dependency is available or usable
  offline.

Unknown, unsupported, stale or incomplete required evidence must not be used
as a positive comparison. The reference is not an approval of dependency
trust. Artifact Adoption uses it only as an exact hierarchical comparison
baseline. Every referenced file remains in the semantic review bundle as
path, hash and actual content; the reference does not exclude it from review.
Authenticity, provenance and offline closure remain unassessed.

## Structured contracts

The public schemas are discoverable with `cw capabilities --json` and
`cw schema show NAME --json`:

- `cw.content-reference-input.v1`
- `cw.content-reference-proposal.v1`
- `cw.governed-content-reference.v1`
- `cw.content-reference-receipt.v1`

`--output=json` and `--output=jsonl` use the existing `cw.output.v1` envelope;
the legacy `--json` option retains its existing raw JSON behavior. The
reference-specific schema identifies the payload. This additive surface does
not alter `cw.output.v1` or legacy workflows.
