# Contributing to CW

CW requires Python 3.10 or newer and uses the standard library for its runtime.

Run the full local check before proposing a change:

```bash
make check
```

Build or preview the documentation with isolated documentation dependencies:

```bash
python -m pip install -r docs/requirements.txt
mkdocs serve
```

Run the release-equivalent documentation gate with:

```bash
make docs-check
```

This runs the CLI/error-reference drift checks before `mkdocs build --strict`.
When the public parser changes, refresh the machine-readable snapshot with
`python scripts/check_cli_docs.py --write` and update the human reference in the
same change.

Keep workflow domain logic out of shell launchers and UI modules. New state
transitions must be explicit and tested. Never add project-specific plans,
reviews, gates, identities, or mutable state to `cw/templates/`.

Every engineering change must follow the normative
[Core engineering quality policy](docs/architecture/quality-attributes.md).
Apply the relevant ENG-01 through ENG-08 requirements, identify affected Q-SEC,
Q-PERF, Q-ECO, and Q-RES requirements in the change summary, add proportional
regression evidence, and report unavailable metrics as unavailable rather than
zero. A material refactor should record its baseline, scope, behavior/contract
preservation, and recovery path as required by ENG-03.

Ongoing work targets `dev` and is promoted through `staging`, `release`, and
`prod`. Version tags are created only from `release`; see
[`docs/release-process.md`](docs/release-process.md).
