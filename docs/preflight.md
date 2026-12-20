# Declarative preflight

The C1.5.3 assessment found that CW could not express bounded, deterministic
environment prerequisites before a costly start, validation, or review. This
contract adds only closed executable presence/version probes. It is not a
general command runner or a package-manager dependency solver.

Any future technology profile must select only the bounded probes and trusted
adapters defined by ENG-06 in the [engineering quality policy](architecture/quality-attributes.md).
Profiles do not enlarge this contract or grant command, network, installation,
or environment-modification authority.

`cw.preflight.policy.v1` declares bounded prerequisites in an approved workflow.
`cw.preflight.v1` reports one read-only evaluation. Both are carried inside the
existing `cw.output.v1` envelope in machine output; the envelope itself is
unchanged.

Preflight detects environment prerequisites before implementation, validation,
or review starts. It does not create readiness, validation receipts, reviews,
human approvals, or gates. A passing preflight is not acceptance of code and
does not grant authority to advance a workflow.

## Policy

The optional top-level `preflight` field in a workflow has a project scope or a
phase scope and selects one or more operations. Declarations are closed and
reject unknown fields, tools, probe types, phases, operations, and malformed
version bounds.

```json
{
  "schema": "cw.preflight.policy.v1",
  "requirements": [
    {
      "id": "node-for-implementation",
      "target": {"scope": "project"},
      "operations": ["start"],
      "enforcement": "required",
      "probe": {"type": "executable.version", "tool": "node", "minimum": "22.0.0"}
    },
    {
      "id": "rust-for-native-validation",
      "target": {"scope": "phase", "phase_id": "02-native-build"},
      "operations": ["validate"],
      "enforcement": "required",
      "probe": {"type": "executable.present", "tool": "cargo"}
    }
  ]
}
```

The current fixed tool names are `cargo`, `codex`, `git`, `node`, `npm`,
`python`, and `rustc`. `executable.present` checks discovery on the operator's
current `PATH`. `executable.version` invokes only the selected fixed tool with
its fixed `--version` argument, without a shell, stdin, or project-supplied
arguments. It accepts a minimum version and/or an exclusive upper version.
Paths and scripts cannot be declared by a workflow. The tool resolved from
`PATH` is an operator-provided executable and must be trusted; CW cannot prove
the provenance or benign behavior of an arbitrary host executable.

Project requirements apply to the selected operation throughout the workflow.
Phase requirements apply only when that exact phase and operation are
evaluated. Supported operations are `start`, `validate`, and `review`.
The strict Codex structured-output subset cannot express uniqueness for an
array. Core therefore checks duplicate operation selectors and all other policy
semantics after a planner response and before saving a proposal; a response
with duplicate selectors is rejected. Null optional version bounds are
normalized away, and a version probe with no remaining bound is rejected by
the same deterministic validator.

## Result and enforcement

Each check retains its own status. Overall `PASS` means every applicable
required check passed; recommended checks can still report an issue. `BLOCKED`
means at least one required prerequisite is demonstrably absent or outside its
declared range. `UNKNOWN` means a required condition could not be established,
for example because a version command timed out or returned unrecognized
output. Both `BLOCKED` and `UNKNOWN` stop the corresponding operation.
`NOT_APPLICABLE` means no policy requirement selected the requested operation
and phase. A required unknown never becomes a pass.

The result includes the workflow and policy SHA-256 values, platform and
architecture, safe tool/version observations, diagnostic codes, and
`authority_effect: none`. It does not include executable paths. The executable
fingerprint is a SHA-256 of path and filesystem metadata, not a content hash or
publisher signature. It is returned to the caller but is not persisted as a
receipt or reused as evidence.

```bash
cw preflight --operation start --output=json
cw preflight --operation validate --phase 02-native-build --output=json
cw schema show cw.preflight.policy.v1 --output=json
cw schema show cw.preflight.v1 --output=json
```

The command does not mutate CW workflow state. A version probe does execute the
selected host tool's fixed `--version` operation. Core evaluates applicable
requirements again inside the start, validate, and review operation locks,
before integration checks, state changes, validation, reviewer startup, or a
human review decision. The explicit command is diagnostic; its earlier result
is not a reusable token. An external actor that can replace an executable or
edit the plan outside CW's lock can still race a host-local probe. The report
binds the plan observed by that invocation, and the consuming operation
performs its own fresh check.
Preflight remains a prerequisite check, not a replacement for Core state,
integrity, authorization, validation, or gate checks.

Identical probe declarations are deduplicated only within one evaluation.
There is no cross-process cache: executable discovery, versions, `PATH`, and
the plan are mutable. A version probe records a privacy-safe executable
metadata fingerprint and returns `UNKNOWN` if its resolved identity changes
immediately before or during the probe. This narrows ordinary races but does
not provide an OS-level immutable-handle execution guarantee. Tool executables
are operator-provided and must come from a trusted `PATH`; the workflow cannot
select a path or supply code to execute.

## npm offline closure decision

Core 0.19.1 does not provide `dependency.offline_closure` for npm. We did not
run `npm ci`, lifecycle scripts, builds, or network requests to assess it.

The npm cache is opaque and is explicitly documented as a cache, not a durable
source of package data; `npm cache verify` verifies cache integrity and may
remove invalid entries, but does not prove that every record required by a
particular lockfile is available. `npm ci` also mutates `node_modules`, checks
package/lock consistency and depends on install-affecting configuration such
as peer-dependency flags. Its documented lifecycle behavior makes it
unsuitable as a read-only preflight probe. See [npm cache](https://docs.npmjs.com/cli/v11/commands/npm-cache/),
[`npm ci`](https://docs.npmjs.com/cli/npm-ci/), and [npm lifecycle scripts](https://docs.npmjs.com/using-npm/scripts.html/).

`cacache` can verify bytes by a Subresource Integrity digest, including a
lookup that bypasses the cache index. That alone cannot establish that npm's
resolver will find all lockfile records under the project's registry mappings,
lockfile version, npm configuration, optional/platform dependency rules, and
package source types. `pacote` is npm's package fetcher and passes cache and
integrity behavior through its own APIs, but a trustworthy adapter would need
to bind a supported npm/pacote behavior and prove every resolved package path
without allowing network, extraction, scripts, or mutation. References:
[cacache API](https://github.com/npm/cacache), [pacote](https://github.com/npm/pacote).

That complete compatibility surface is not proven at a reasonable 0.19.1
scope. The npm adapter is therefore deferred. Checking for a lockfile, scanning
cache files, or verifying only tarball digests would be an incomplete signal
and is deliberately not exposed as PASS.

## Extending probe adapters

The Core evaluator owns requirement selection, status aggregation, and
fail-closed enforcement. Probe behavior lives behind a small adapter registry
under `cw/preflight/adapters/`. A future package-manager adapter can add a
closed contract and register its own validator/evaluator without adding
package-specific branches to the aggregation engine. The public policy schema
must be extended deliberately when a new probe type becomes supported; unknown
declarations are rejected rather than executed.

## Quality trace

| Attribute | Effect and evidence |
| --- | --- |
| Q-SEC / SEC-01, SEC-03 | Fixed probes, closed parameters, and operation-side reevaluation keep preflight separate from state and authority. `tests/test_preflight_policy.py` covers malformed declarations, UNKNOWN blocking, read-only output, and operation stops before implementation, validation, or review. |
| Q-SEC / SEC-02 | The result binds the observed workflow/policy hashes; no persistent result is reused. This is diagnostic evidence, not an acceptance receipt. |
| Q-PERF / PERF-01 | Tool prerequisites can be checked before implementer, validator, or reviewer work. |
| Q-PERF / PERF-02 and Q-ECO / ECO-01 | Identical probes are deduplicated within one evaluation; no unsafe cross-operation cache or AI call is introduced. |
| Q-PERF / PERF-03 and Q-ECO / ECO-02/03 | This implementation records no token or cost data. Those metrics remain unavailable here. |
| Q-RES / RES-01, RES-03 | Required unknown or failed checks stop the operation with a specific report; preflight does not create recovery or gate state. The focused tests cover missing and unrecognized tool-version observations. |
| Q-RES / RES-04 | Tests and static checks run directly with repository tools; CW is only exercised as the product under test. |

The first implementation deliberately defers npm offline dependency closure:
lockfile and cache scans cannot prove npm's full resolver behavior without a
supported, non-mutating offline resolution contract. The limitation is
fail-closed and does not report an incomplete cache signal as PASS.

The checks cover the declared preflight contract only; they do not prove host
isolation, all platform executables, offline package closure, or release
readiness.
