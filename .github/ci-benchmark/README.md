# Adaptive CI/CD — reproducible baseline

Date: 24 December 2026. Data source: public GitHub Actions run and
attempt-specific jobs endpoints, one GET per selected run/attempt.
This is the historical CW Core 0.20.0 baseline; not a new experiment
or an acceptance of the adaptive branch. The snapshot normalizes public
job IDs, names, runner IDs, timestamps, status, result and step names
(no logs, secrets or personal data). Keep the fixture outside package data.

Reproduce without network:

    python3 -m scripts.ci_run_metrics --input .github/ci-benchmark/baseline-0.20.0.json

Collect another explicit run sample (single snapshot; gh authentication
required; GET only, no polling or workflow actions):

    python3 -m scripts.ci_run_metrics --run 51460660694 --run 51460660992

## Selected cohort

Four completed pairs of CI + Platform Acceptance. Include the first
cancelled attempt of #139 and its selective retry; do not count carried
jobs twice. This is a deliberately bounded baseline, not a representative
random sample of all PRs or failed changes.

| Event | CI run | Platform run | Runner seconds |
| --- | --- | --- | ---: |
| PR #138 | [51460660694](https://github.com/Queopius/cw/actions/runs/51460660694) | [51460660992](https://github.com/Queopius/cw/actions/runs/51460660992) | 1690 |
| Push dev | [51539313173](https://github.com/Queopius/cw/actions/runs/51539313173) | [51539313212](https://github.com/Queopius/cw/actions/runs/51539313212) | 1677 |
| PR #139 | [51539381099](https://github.com/Queopius/cw/actions/runs/51539381099) | [51539381115](https://github.com/Queopius/cw/actions/runs/51539381115) | 1721 |
| Push staging | [51543782424](https://github.com/Queopius/cw/actions/runs/51543782424) | [51543782885](https://github.com/Queopius/cw/actions/runs/51543782885) | 1721 |

- Known completed-runner active time: 6,809 s (113 min 29 s).
- Mean per pair: 1,702.25 s (28.37 min).
- Known queue intervals summed across 56 assigned jobs: 2,113 s (35 min
  13 s). This is not wall-clock elapsed time.
- One cancelled ARM64 record before any assigned runner: 902 s (15 min
  2 s) from job creation to completion; not runner-active time.
- Three carried job records in PR #139 retry have new API record IDs
  but the same job, runner, start and completion. Deduplicate using
  physical-run identity, not only record ID. Preserve both the failure
  and subsequent successful retry.
- 56 successful records, one cancelled, zero unknown assigned-runner
  durations in this selected sample. Do not equate runner seconds with
  billing minutes or money. Actual billed cost and AI tokens N/D.

## Future comparison protocol

Collect comparable editorial, material and promotion cohorts after independent
review and integration. Use the same change classes, policy, OS/architecture,
toolchain, acceptance criteria, release path and cold/warm conditions.
Measure total runner-active seconds, critical-path wall duration separately,
queue, unassigned elapsed, retries, validated output and cost where available.
Capture all attempts including failures. Do not infer queue for an unallocated
job from its synthetic started_at, ignore unknown duration or silently use a
partial page. Report missing values as unavailable.

Q-PERF-03/ECO-03/RES-03: baseline and rerun accounting. Q-SEC-02/ENG-08:
no merge authority, no evidence reuse authorization, no credentials stored,
immutable source IDs and explicit cohort limits. Seven focused regression
tests plus the existing adaptive tests are run in an isolated Linux fixture.
