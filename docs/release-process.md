# Release process

## Governance preflight

Run `cw governance diagnose --pr NUMBER` before promotion. Solo repositories
require green checks and explicit SHA-bound CW authorization; team repositories
require a current approval from another authorized account. CW authorization is
not a GitHub review.

Authorization evidence binds both the head SHA and base SHA plus the required
check/policy fingerprint. Before merge, validate it against a fresh PR snapshot.
Legacy evidence without `base_sha` is historical only: invalidate it with
`cw governance invalidate`, preserve the original, and perform a separate new
human authorization. Never infer or backfill a historical base SHA.

If branch protection conflicts with the selected mode, run
`cw governance remote-plan --pr NUMBER`. It displays the minimum diff but never
changes remote settings, required checks, direct-push restrictions, force-push
policy, or deletion policy.

CW by Queopius uses four long-lived branches:

```text
dev → staging → release → prod
```

- `dev` receives ongoing implementation.
- `staging` receives integrated candidates for broader validation.
- `release` contains untagged versioned release candidates.
- `prod` is the default branch and represents the current production release.

Public tags are created only after the exact candidate has completed the full
promotion chain and is contained in `origin/prod`. A tag from `dev`, `staging`,
or `release` is invalid even when the same tree was previously tested there.

Promote changes with reviewed pull requests in that order. Do not force-push
long-lived branches.

## GitHub branch protection (manual)

Repository maintainers should configure GitHub rulesets for `dev`, `staging`,
`release`, and `prod`. Each long-lived branch should require a pull request and
required status checks before merge, block force pushes, and restrict branch
deletion. For `staging`, `release`, and `prod`, require both **CI** and
**Platform Acceptance** before promotion.

When classic branch protection is used, enable **Include administrators**
(`enforce_admins=true`) for `dev`. Repository administrators must use the same
pull-request path as normal development; emergency bypass is exceptional,
explicitly authorized, and recorded rather than treated as routine Codex
workflow. GitHub Actions retains read-only default workflow permissions and
does not need a direct-push bypass for CI or pull-request checks.

Rulesets are repository settings, not source-controlled CW behavior. Verify
them in GitHub and do not describe them as active until that external
configuration has been confirmed. Public source and external pull requests
remain welcome; only maintainers decide which reviewed changes are merged.

## Creating a release

1. Confirm CI passes on `release`.
2. Confirm the documentation quality gate passes:

   ```bash
   mkdocs build --strict
   ```

   For material Core changes, record the affected Q-SEC, Q-PERF, Q-ECO, and
   Q-RES requirements, regression results, comparable performance/cost data
   when available, and residual limitations. A mandatory security violation
   blocks release; an unavailable metric is reported as unavailable. See the
   [permanent quality policy](architecture/quality-attributes.md).

3. Confirm platform acceptance for the exact release candidate:

   ```bash
   make acceptance-local
   ```

   GitHub checks must also pass for Linux x86_64, Windows x86_64, macOS arm64,
   and macOS Intel while an official Intel runner remains available. A Linux
   local result is not evidence for another OS. Review the uploaded sanitized
   compatibility reports before promotion.

4. Update `VERSION` and its derived public surfaces plus `CHANGELOG.md` in the
   release candidate.
   After bumping `VERSION`, also run:

   ```bash
   make public-version-sync
   ```
   to refresh public docs version surfaces.
5. Promote the exact candidate through `release → prod` using a protected PR.
6. From the final `prod` commit, create and push one annotated tag without
   moving or recreating it:

   ```bash
   git switch prod
   git pull --ff-only origin prod
   release_version="$(cat VERSION)"
   git tag -a "v${release_version}" -m "CW CLI v${release_version}"
   git push origin "v${release_version}"
   ```

The Release Check workflow rejects tags whose commit is not reachable from
`origin/prod`, lightweight or moved tags, and names that do not match
`VERSION`. It builds artifacts for inspection but does not publish to PyPI.

## Recovering an interrupted release

Use the **Release Check** `workflow_dispatch` recovery path only after the
recovery controller has reached protected `prod`. Select `prod` as the workflow
branch and provide all three exact values:

- `release_tag`: the existing stable tag, such as `v0.20.0`;
- `tag_object_sha`: `git rev-parse refs/tags/<release_tag>`;
- `commit_sha`: `git rev-parse refs/tags/<release_tag>^{commit}`.

The recovery path does not create, move, delete, or recreate a tag. It requires
the controller run to use the current `prod` commit, verifies that the named
tag is annotated and that its exact object SHA and peeled commit match the
inputs, checks the tagged candidate's `VERSION`, and requires the candidate
commit to be contained in `origin/prod`. It also requires successful, latest
CI and Platform Acceptance runs for that exact commit, and verifies each
required CI and platform job individually as completed successfully. The
controller and candidate are checked out separately: recovery policy comes
from `prod`, while
tests, wheel, sdist, updater archive, and manifest come only from the tagged
candidate. The workflow installs `.[test]` and the pinned tokenizer for both
tag creation and recovery. If the tagged candidate's `make check` does not run
its pytest-only suites, the controller runs those suites explicitly.

Release runs are serialized globally and do not cancel an in-progress release
run. It reads the existing GitHub Release state before publishing. A
missing release is created with the four-file Core allowlist. An existing
published stable release may be resumed only if every asset already present
matches the verified candidate by name, size, and SHA-256; only missing assets
are uploaded, without replacement. Extra or mismatched assets, drafts, and
prereleases block recovery. A final read verifies the exact four assets. The
normal tag-push path remains separate and still requires the original
`push-before` creation check.

Before dispatching recovery, obtain the applicable current CW human
authorization for this exact tag object and commit through the repository's
governance process. The workflow inputs bind the execution to those identities;
they do not constitute human approval by themselves.

The recovery checks provide this quality traceability:

- **Q-SEC (SEC-02/03):** exact tag, commit, version, prod ancestry, and each
  required acceptance job are verified before candidate publication. Regressions
  cover wrong tag objects, candidate commits, failed jobs, and altered assets.
- **Q-PERF (PERF-01/02):** provenance and acceptance are checked before install
  and build; successful candidate checks are reused by exact SHA. Comparable
  timing measurements are not available (N/D).
- **Q-ECO (ECO-01/02):** recovery does not repeat successful CI/platform runs;
  token or cost measurements are not available (N/D).
- **Q-RES (RES-01/03):** per-repository release serialization, partial-asset
  resume, final inventory verification, and no-clobber behavior are tested by
  `tests/test_release_recovery.py` and `tests/test_core_release.py`.

Do not use the GitHub Actions **Re-run** control to apply a later controller
fix to an earlier failed run: reruns retain that event's commit and ref. The
manual recovery path is the supported route for a tag that already exists.

Core release builds require the explicit `--component core` profile. The
profile writes only the updater archive and a manifest without
`signature.extensions.plugin`; wheel and sdist come from the Python build. An
exact four-file allowlist is validated before workflow upload and again before
GitHub publication. Existing releases are accepted idempotently only when all
present names, sizes, and SHA-256 digests match. Recovery may upload missing
allowlisted assets; it never replaces existing assets with `--clobber`.

Plugin validation remains a separate CI job. Its outputs are unpublished
candidates outside the Core release directory. Core releases do not build or
attach the public Plugin. The historical Plugin archive
downloaded from Core tag `v0.14.1` is an immutable compatibility fixture with
SHA-256 `b59275bb7e7a32e58c1d48202c9cf489874a6d21ce15fad3ef4cd6f202512021`;
it is not the current Production EAP promotion input. The current deterministic
source candidate is `cw-plugin-0.1.0.zip` with SHA-256
`62cc98683028f4143377cf4e5b795891ad15e5ac85b8997d2e6a93f61d8ed7e0`.
Legacy local `cw-plugin-0.14.0.zip` and `cw-plugin-0.10.0.zip` files are ignored
build residue and are outside every release allowlist. Publishing the current
Plugin requires a separately authorized Plugin ceremony; never overwrite the
historical fixture.

## Platform release gate

The deterministic platform workflow builds and installs the wheel outside the
checkout, executes `cw` as an external command, runs a real subprocess fake for
the public Codex contract, and exercises completion and recovery. A stable
release requires installation, CLI smoke, deterministic E2E, and core recovery
to pass on each claimed supported OS.

Update/rollback and native process/interrupt tests are required for the stronger
**verified** status. The manual `Real Codex Acceptance` workflow is an additional
attestation: it is never replaced by fake-Codex evidence and reports
`NOT CONFIGURED` when its explicit credential is absent. See [Platform support
and certification](testing/platform-support.md).

## Documentation validation

Documentation dependencies are isolated from the CW runtime. Install them and
preview the site locally with:

```bash
python -m pip install -r docs/requirements.txt
mkdocs serve
```

Run the same strict validation used by CI with:

```bash
make docs-check
```

This validates the public CLI snapshot/reference, complete error-code coverage,
local documentation links/anchors, and the strict MkDocs build. Warnings fail
the documentation job and block release promotion.

## Read the Docs publishing

The canonical public documentation URL is <https://docs.cwcli.dev>. Read the
Docs should build the production documentation from `prod`; `dev` may be
activated separately as a non-default development version. Repository changes
continue through the normal `dev → staging → release → prod` promotion path.
The intended Read the Docs project name is `CW — Codex Workflow`, with the
suggested slug `cw-codex-workflow`.

The repository configuration prepares a reproducible strict MkDocs build, but
domain attachment remains an external operation. After the first successful
Read the Docs build:

1. add `docs.cwcli.dev` in the Read the Docs project domain settings;
2. obtain the exact DNS target assigned by Read the Docs;
3. create only that supplied DNS record and verify HTTPS.

Do not publish an interim `readthedocs.io` hostname as CW's canonical public
documentation identity, and do not guess the custom-domain DNS target.

Read the Docs manages `stable` from the highest stable semantic Git tag. The
`Release Check` workflow validates each `v*` tag, synchronizes it to Read the
Docs, activates and builds that version, and verifies the resulting alias.
This command repairs only the Read the Docs version/alias after a completed
release workflow. To recover a failed or interrupted release publication, use
the **Release Check** `workflow_dispatch` procedure above first; it reruns the
candidate checks and resumes the four-asset GitHub Release safely.

For a manual Read the Docs alias sync after the release tag already exists, run:

```bash
python3 scripts/sync_readthedocs_stable.py \
  --project cw-codex-workflow \
  --alias stable \
  --version "v$(cat VERSION)" \
  --trigger-build
```

(or run the `Read the Docs stable alias sync` workflow). The command fails if
the tag does not exist in Git, its documentation does not build, or `stable`
does not resolve to that exact version. Do not report a release as documented
until this verification succeeds.

Before promotion, run the offline installation/isolation demonstration:

```bash
make demo
```

It installs CW by copy into a temporary HOME, runs `cw init` in two independent
Git repositories, generates repository-specific plans without network access,
approves a phase in repository A through a simulated independent reviewer, and
asserts that repository B's identity, plan, state, and gates are byte-for-byte
unchanged. The underlying reproducible runner is `scripts/demo_isolation.py`.

## Hero demo artifact

The landing-page hero contract is a sanitized structured recording of a real CW
workflow, not a hand-authored transcript. Validate the committed artifact on
every release with:

```bash
make demo-check
```

Re-record it only when the visible lifecycle changes materially. Recording is a
maintainer operation that uses a disposable Git repository, the current
installed CW build, real Codex planning/implementation/review, and a verified
approval gate:

```bash
python scripts/record_hero_demo.py --dry-run
python scripts/record_hero_demo.py
```

The real recording needs Codex authentication and network access; CI never
regenerates it. A failed recording must preserve the last-known-good
`demo/hero/hero-demo.json`.
