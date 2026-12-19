# CW 0.19.0 Direct Stabilization Record

This document records exceptional direct engineering maintenance. CW was not
used to govern, approve, or advance this work. It records no CW phase, gate, or
workflow acceptance.

## Candidate

- Base: `e299545ef785e6b9e939a56a5bd6880acdc19113` (CW 0.19.0).
- Branch: `engineering/cw-0.19.0-stabilization-direct`.
- Checkpoint: `38172f9` — `Recover interrupted planning safely`.
- Canonical 0.18.4 maintenance `033994e624df97ea62bbc7733e8d0d273578b13` is an
  ancestor of the candidate.
- PR #125 evidence-reference normalization is retained as local commit
  `99dc3ff`; its evidence-bundle completion is in `604a7bb`.
- `origin/dev` was not merged. Its release line removes 0.19.0 capabilities and
  its reviewer adapter rejects the Codex 0.177.4 `phase=final_answer` event.
  Only the independently reviewed interrupted-planning recovery behavior was
  implemented on this candidate.

## Changes recorded at this checkpoint

- Planner interruptions before workflow persistence are recorded as retryable
  planning infrastructure failures while preserving the pending goal.
- `cw retry` can recover a stranded planning state only when the project still
  has an empty, unbound plan and internally consistent state. It re-reads state
  under the operation lock; ambiguous or partially bound state fails closed.
- Reviewer compatibility retains the sanitized Codex CLI 0.177.4
  `agent_message` final-answer phase, rejects unexpected fields and phases, and
  rejects tool-execution events.
- CLI and troubleshooting documentation describe the recovery contract.

## Verification

Environment: Linux, Python 3.10.12, pytest 9.2.0.

- Focused planner, CLI, and Codex adapter regressions: 103 passed, 10 subtests
  passed.
- Evidence, reviewer-reference normalization, plan import/amendment, and
  rebaseline regressions: 132 passed, 122 subtests passed.
- Full suite at `38172f9`: 1,062 passed, 2 skipped, 3 warnings.
- The two skips are opt-in immutable Git marketplace acceptance cases in
  `tests/test_plugin_installation.py`; they require the explicit acceptance
  setting.
- Ruff passed for the changed Python files with `SIM117` ignored because the
  existing adapter test file contains a pre-existing nested-context occurrence.
- No live Codex review, external MCP call, non-Linux platform, package install,
  upgrade, rollback, or release acceptance was performed in this checkpoint.

## Acceptance boundary

This is a local engineering checkpoint only. It does not establish a release
candidate, cross-platform acceptance, live-agent acceptance, or publication
authorization. The two skipped marketplace tests and the warnings above remain
visible; no test was disabled to obtain the reported result.

## Protected-state diagnostic checkpoint

The earlier `PROTECTED_PATH_MODIFIED` incident remains unattributed: the
available historical evidence does not establish which protected field changed.
Separate disposable tests did reproduce a diagnostic gap: several integrity
rejections omitted the changed state field or phase-contract component.

The candidate now reports safe field/component names and withholds values. It
reports the first changed history index and before/after counts for rewritten
history. Untrusted field names are restricted to a conservative identifier
format; unsafe names are replaced with `[invalid-field-name]`. This improves
diagnosis without weakening the fail-closed checks. Regression tests cover
state changes, malicious field names, and phase-contract changes.

The maintenance record was moved from `docs/development/` to `engineering/` so
internal checkpoint notes are not published as user documentation. The full
suite first exposed the resulting docs-navigation inventory mismatch; after
the move, the dedicated documentation tests and full suite passed.

Verification on Linux, Python 3.10.12, pytest 9.2.0:

- Protected-state, reconciliation, session/hook, CLI-doc, and build-diagnostic
  tests: 50 passed, 1 warning.
- Documentation publishing/navigation tests: 8 passed, 1 warning.
- Ruff on `cw/core/integrity.py` and `tests/test_protected_paths.py`: passed.
- Full suite: 1,064 passed, 2 skipped, 400 subtests passed, 3 warnings in
  211.25 seconds.
- The two skips remain the opt-in immutable Git marketplace acceptance tests.
  The three warnings are the existing AnyIO and Starlette/httpx deprecations
  and a short test-only HMAC key warning.

No live Codex review, external MCP call, non-Linux platform, package install,
upgrade, rollback, or release acceptance was performed in this checkpoint.

## Validation status projection investigation

`CW-VALIDATION-STATE-CONSISTENCY` was not confirmed as state corruption. In a
disposable initialized project, `cw validate --json` returned a readiness
failure and stored a command diagnostic, while leaving workflow state and
durable phase-validation evidence unchanged. Consequently, `cw status` showed
`validation_attempt=0` and `last_error=null`; `cw error` can still retrieve the
command diagnostic. The standalone validation command and persisted
phase-validation evidence are distinct contracts.

The historical blocked canary operation still cannot be attributed beyond the
available evidence. A block before the product validation operation starts is
consistent with having no product validation record or workflow-state error;
this reproduction does not prove that was the historical cause. The CLI
reference now describes the projection semantics, and a regression test
asserts that a direct CLI failure does not alter workflow state/counters while
remaining diagnosable.

Verification for this documentation/contract clarification: the focused CLI
regression passed. It does not claim that the historical canary event has been
reproduced.

## Managed launcher identity correction

An isolated installation through the canonical source installer reported
`/usr/bin/python3.10` as the executable in `cw version --json`, although the
operator invoked the managed CW launcher. The cause was `runpy.run_path`, which
replaced `sys.argv[0]` with the internal entrypoint path; the diagnostic then
correctly refused to resolve the bare `cw` name through `PATH` and fell back to
Python.

The installer now passes the absolute launcher path it already knows and calls
the CLI entrypoint directly. Version diagnostics recognize the Windows `cw.cmd`
shim as an explicit launcher. Bare `cw` still does not resolve through `PATH`.
Regression coverage verifies the isolated managed install reports its actual
launcher and retains `install=managed`, and that the Windows shim path is
reported when explicitly supplied.

Focused installer/build-diagnostic/platform-structure tests: 8 passed, 1
warning. Ruff passed for the changed installer, implementation, and test files.
Full suite at code SHA `d0ebdfe82cb5df503d7571fc13911c5ec8f35858`:
1,066 passed, 2 skipped, 400 subtests passed, 3 warnings in 196.30 seconds.
The two skips are the opt-in immutable Git marketplace tests. Warnings are the
existing AnyIO and Starlette/httpx deprecations and a short test-only HMAC key.
No live-agent or non-Linux acceptance is implied.

## Local release packaging checkpoint

Source SHA: `d851b5a69cde2805acf1d05ff5928c0dd755de04` (Linux, Python 3.10.12).
The isolated Python build produced a wheel and sdist; the Core release builder
produced the platform archive and manifest. `validate_release_assets.py`
accepted the exact four Core assets and confirmed `plugin_included=false`.
`check_public_version.py` verified all public version surfaces against
`VERSION=0.19.0`.

Artifact SHA-256 values:

- Wheel: `582133b7502419665ac8f3d53cbb1a776a6b54094a75a4b5ed1602e9e4dadf22`.
- Sdist: `0b12cbbfa8eaee1852be131b509c994f681ee7e9cc353043726b590855a99454`.
- Linux x86_64 Core archive: `2be1510bf7e12e625a9d6233261d5fe560cf7207f9156ce81719e92f09ba8e2f`.
- Core manifest: `7c5af200c43b3472b9ee2f6d2a97defbe1219fe1e3de1a2decec7dd9b22f51cb`.

The wheel installed and ran in a clean Python 3.10 venv; `pip check` passed.
It correctly reports `install=development` because direct Python package installs
are unmanaged by CW's updater. The canonical installer was separately exercised
under a temporary HOME: it reported `install=managed`, the exact launcher path,
and `source_match=true` for this SHA.

The 0.18.3 stable wheel and Linux x86_64 archive were downloaded from the public
release and matched their GitHub asset digests:

- 0.18.3 wheel: `ef2dbf62bd0f2036b76d2b99a1e74e1b2379e28c0b492796a5fae7e6b98075ee`.
- 0.18.3 Linux x86_64 archive: `9bc6635d68c62af16de0b19327abe74d2e99f13b9960d4b12cd07dc8c1debe09`.

`validate_stable_update_path.py` passed update 0.18.3 → 0.19.0,
rollback 0.19.0 → 0.18.3, and re-update; the consumer sentinel remained intact
and no project `.cw` data was created or changed.

This establishes local Linux packaging and updater-path evidence only. Windows,
macOS, CI, live Codex, publication, and remote release acceptance remain
pending; the two opt-in marketplace tests remain skipped. No release was
published.

## CLI experience and local release candidate checkpoint

Code commit: `56197e36c3da722b221724753a2800d52a5264c5`.

A focused terminal-width exercise found that `status`, `help`, and error output
could exceed 36–40 columns when project names, branch names, or error codes were
long. The layout helpers now measure terminal cell width for Unicode text,
wrap long tokens, preserve meaningful internal spacing, and use compact help
and progress layouts in narrow terminals. Machine output was left untouched.
Regression coverage exercises widths 20, 24, 36, 40, and 64 with long ASCII
values and CJK text.

Validation on Python 3.10.12/Linux:

- Full suite: 1,068 passed, 2 skipped, 415 subtests passed, 3 warnings in
  198.86 seconds. The skips are opt-in immutable Git marketplace tests. The
  warnings are the existing AnyIO and Starlette/httpx deprecations and a
  short test-only HMAC key warning.
- UI and output protocol: 40 passed, 28 subtests passed.
- Batch output regression and UI: 42 passed, 30 subtests passed.
- CLI help/color/TTY subset: 6 passed.
- Ruff and `git diff --check`: passed for changed UI and test files.
- Documentation policy, CLI reference, and navigation validators: passed.
- Wheel and sdist built from a clean archive; Core archive and Core-only
  manifest built from the clean code commit. Release asset validation accepted
  exactly four Core assets, with no Plugin.
- Wheel SHA-256:
  `0b60edd23bac53a49f40a7ccdf6fe204fb6079b4f8a909f195ac47088b47cc13`.
- Sdist SHA-256:
  `29ceeb949996a85882900f06668dd53faf7c3850b29266e93167f498370a84b5`.
- Linux x86_64 Core archive SHA-256:
  `95ef4c98c3da6ac06dabe431cd51e6fe39d6f1de21bf7193ce0c611f89a469f8`.
- Core manifest SHA-256:
  `f1c8c2ae773ce77ee13493d241779073a254f9865773354e7e7d04abcfb06948`.
- Clean venv install: `pip check` passed; `cw --version` returned 0.19.0;
  version JSON resolved the venv launcher and source commit. The wheel install
  reports `install=development`, as expected for an unmanaged Python package.
- Installed `cw help` at `COLUMNS=36` produced no line wider than 36 terminal
  cells.
- Stable update-path validation used the public 0.18.3 wheel and Linux archive,
  both matching their published GitHub asset digests. Update, rollback, and
  re-update passed; the consumer sentinel was preserved.

This establishes `LOCAL_RC_READY` for Linux x86_64 and Python 3.10 only.
CI, Windows, macOS, live Codex/reviewer, and publication acceptance remain
pending. The private audit export is a separate checkpoint and does not confer
CW workflow acceptance or release publication.

## Codex 0.177.4 compatibility and completion evidence checkpoint

Source commit: `a87b79cfc225ef4882d1e98d46f21c9ce586c132` on Linux x86_64,
Python 3.10.12. This remains exceptional direct maintenance; no CW workflow or
gate accepted the engineering work.

The Codex planner schema now satisfies the strict structured-output contract:
all object properties are required, optional command timeouts are represented
as explicit `null`, and empty completion links are explicit. A local schema
preflight rejects non-strict object definitions before starting Codex. The
planner prompt pins completion-target identity to CW's deterministic goal
classification. The Codex 0.177.4 adapter accepts allowlisted `commentary` and
`final_answer` agent-message phases, but still rejects unknown phases, extra
fields, and tool execution. Semantic reviewers run without the shared daemon or
user integrations, with apps and shell tools disabled and the read-only
sandbox retained.

The real completion reviewer had previously lacked artifact contents while
being forbidden from filesystem and MCP access. Completion review now receives
a canonical bundle built from validated phase gates, linked reviews, receipts,
and declared artifacts. Artifact reads remain bounded (1 MiB per file, 4 MiB
total), confined, hash-checked, UTF-8 checked, and redacted before prompting.
The reviewer may cite only the bundle's explicit paths; citations outside the
bundle fail validation. Completion reports record the bundle digest, artifact
hashes, and citation paths. Gate creation and validation rebuild the bundle and
compare its digest and manifests. Historical receipts are checked against the
plan revision or, for legacy gates without revision IDs, against the linked
review, current artifact identities, receipt digest, commands, and contract;
this preserves historical PASS evidence without creating new approval
authority.

A real CW 0.19.0 workflow ran with Codex CLI 0.177.4 from the clean final wheel.
The disposable project completed planner, implementation, deterministic test,
phase review, gate, and completion review. CW reported one approved phase, one
valid gate, both completion requirements `VERIFIED`, `COMPLETED`, and no
consistency or gate errors. The final real recording is
`demo/hero/hero-demo.json`, whose provenance names this exact source commit.
The reviewer adapter rejects any tool/MCP execution event before accepting a
review result; the successful real review therefore passed that check.

Verification on this source tree:

- Full suite: 1,075 passed, 2 skipped, 416 subtests passed, 3 warnings in
  193.60 seconds. The skips remain the opt-in immutable Git marketplace tests.
  Warnings are the existing AnyIO/pytest and Starlette/httpx deprecations and a
  short test-only HMAC key warning.
- Planner, Codex adapter, reviewer isolation, completion, and evidence focused
  regressions passed; the final focused completion suite was 17 passed.
- Ruff passed for touched Python files with the established baseline ignores
  (`PIE810`, `PLW1510`, `RUF012`, `SIM117`); import sorting and `git diff
  --check` passed.
- Clean-source wheel and sdist built. Wheel SHA-256:
  `f1cbc475df121fd01c397f880152851867cd5552622f2dd2b168adc5566fedad`.
  Sdist SHA-256:
  `1a89834c84aba54467d657ae7efeb3388d2305662875cb58707f117a247e2066`.
- Linux x86_64 Core archive SHA-256:
  `fd2cd05febf78050b0712e10df2cfa4da49d8e35945613bd57c5b42b99d0f70d`.
  Core manifest SHA-256:
  `3b96db52da4e28782f6f640a48941e3ea0e90f5b9d68eecf1fc3961f208965a0`.
  Release asset validation accepted exactly four Core assets and no Plugin;
  public version surfaces match `VERSION=0.19.0`.
- The exact wheel installed in a fresh venv; `pip check` passed and imports
  resolved to that venv's site-packages. The extracted Core archive entrypoint
  reported 0.19.0. Narrow help output stayed within 36 columns.
- Stable 0.18.3 wheel and archive hashes matched the previously verified
  published assets. The exact candidate updater path passed update, rollback,
  and re-update; the consumer sentinel and project data were preserved.
- The final wheel revalidated the real completion artifact through `cw status`:
  `COMPLETED`, `consistent=true`, 2/2 completion requirements, no consistency
  issues, and no gate error.
- After refreshing the public hero recording, hero-demo, public-version,
  documentation-publishing, and release-hygiene checks passed: 53 passed, 8
  subtests passed. The public-version validator still confirms
  `VERSION=0.19.0`.

This establishes `LOCAL_RC_READY` for Linux x86_64 and Python 3.10 at
`a87b79cfc225ef4882d1e98d46f21c9ce586c132`. CI, Windows, macOS, remote MCP,
publication, and release authorization remain pending. The two marketplace
skips remain visible. No release was published, and this direct-maintenance
record is not a CW workflow acceptance.

## Final origin/dev integration checkpoint

On 2026-12-19, the accepted candidate was reconciled with the current public
`origin/dev` tip in `integration/cw-0.19.0-final`.

- Accepted candidate code: `a87b79cfc225ef4882d1e98d46f21c9ce586c132`.
- Candidate evidence/documentation tip: `a51b018a66a61db184dc1190f51ef3010c76c68f`.
- `origin/dev` was verified against GitHub at
  `7246460f1612bc2edbb3c5da2f9490e4910e6334` before integration.
- The merge-base was `ab13cf20651d8d5d641c5029ceafb651aa7c8f20`; the dev
  side contributed 16 commits, including ancestry-only merge commits.
- The integration preserves the accepted 0.19.0 Core, the Codex 0.177.4
  adapter and completion-review guarantees, Plugin 0.1.0 contracts, MCP
  surfaces, and dev's managed-runtime, OAuth-subject, and production-EAP
  contracts. No Dashboard or experimental External Operation Authorization
  work was added.

Semantic conflict decisions:

- Planning recovery keeps the candidate's lock-scoped state reload and stricter
  consistency predicates. Regression coverage from both lines is retained,
  including malformed output and transport/timeout retry paths.
- Version documentation follows the source candidate at Core 0.19.0 and keeps
  Plugin 0.1.0 independently versioned.
- Plugin metadata identifies 0.19.0 as locally compatibility-tested. The
  remote staging real-project E2E evidence remains explicitly on Core 0.18.3;
  no remote 0.19.0 acceptance is claimed.
- The production EAP contract records `core_version: 0.18.3` separately from
  the repository `VERSION=0.19.0`. This preserves the existing production
  baseline and does not deploy or promote the new candidate.
- Installer regression expectations now read the source VERSION rather than
  pinning the old 0.18.3 implementation value.

Integration verification on Linux, Python 3.10:

- First focused integration run exposed stale 0.18.3 assumptions in installer,
  Plugin, and production-candidate checks. Those contracts were reconciled as
  described above; no security check was relaxed.
- Re-run of installer, Plugin, MCP-development, and production-contract suites:
  54 passed, 2 opt-in immutable Git marketplace tests skipped.
- Complete suite on the integrated source tree: 1,098 tests passed, 2 skipped,
  in 198.97 seconds. The skips remain the opt-in immutable Git marketplace
  tests. Observed warnings were test/runtime deprecations and a short
  test-only HMAC key warning.
- This suite run covered the integrated product tree before this ledger
  addendum. The addendum records results only; the focused documentation
  validators must pass on the final committed tree.

This checkpoint is an integrated local candidate, not a public merge, remote
deployment, Plugin publication, or release. CI and platform acceptance remain
pending; the existing production EAP remains pinned to Core 0.18.3.
