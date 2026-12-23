# CW 0.19.0 / 0.19.1 performance evidence

## Scope and limitations

The figures below are local engineering measurements, not platform acceptance
or a general claim about agent throughput. The missing-tool benchmark measures
only how early deterministic validation rejects an unavailable executable. It
does not include Codex inference, compilation, a complete workflow, token use,
or monetary cost.

The CW Desktop figures are transcribed from the earlier Etapa A assessment. Its
raw run logs were not present in the isolated 0.19.1 engineering checkout and
were not re-read here. Keep them as historical context, not a reproducible
0.19.0-versus-0.19.1 comparison.

## Reproducible preflight benchmark

Harness: `scripts/benchmark_missing_tool_preflight.py`. It creates a disposable
Git project with a valid required artifact and 1,200 additional untracked text
files, then measures seven attempts to reject the same missing verification
executable. Both versions returned
`VERIFICATION_INFRASTRUCTURE_ERROR`; 0.19.0 reached command launch after its
filesystem snapshots, while the candidate rejected the missing executable in
command preflight before those snapshots.

Environment: Python 3.10.12, Linux x86_64, local filesystem. Each result is the
median of seven samples from one process; the range is shown to expose local
variation. The harness performs no agent or provider call.

| Source | Median | Range | Result |
|---|---:|---:|---|
| Published v0.19.0 tag `6fc62cf` | 111.848 ms | 87.013–132.522 ms | Same infrastructure error, after snapshots and spawn attempt |
| 0.19.1 candidate at measurement time | 0.789 ms | 0.776–0.995 ms | Same infrastructure error, before project snapshots |

Samples in milliseconds, in execution order:

- v0.19.0: 125.918, 87.013, 132.522, 87.532, 111.453, 111.848, 121.481.
- 0.19.1: 0.995, 0.789, 0.776, 0.779, 0.777, 0.805, 0.812.

Reproduce after extracting the published tag to a disposable directory and
using the same Python environment and candidate harness. The source archive was
created from the published v0.19.0 tag; the candidate measurements were repeated
after the relative-PATH correction:

```bash
PYTHONPATH=/path/to/v0.19.0-source python3 scripts/benchmark_missing_tool_preflight.py \
  --files 1200 --iterations 7 --label v0.19.0
PYTHONPATH=/path/to/0.19.1-engineering python3 scripts/benchmark_missing_tool_preflight.py \
  --files 1200 --iterations 7 --label candidate
```

These numbers support PERF-01 for this specific preflight case only. They are
not a universal phase timeout or a quality-adjusted delivery benchmark.

## Earlier CW Desktop observations

The prior assessment reported six implementation runs totaling 5,627.225 s,
358 commands, and 1,170,869 ms of command duration. The remaining elapsed time
cannot be attributed solely to reasoning: startup, provider work, waiting,
integration, and uninstrumented intervals were not separated reliably. It
reported 20,810,755 input tokens, including 20,119,475 cached input tokens,
228,587 output tokens, and 175,809 reasoning output tokens. Planner/reviewer
token data and trustworthy monetary cost were unavailable. Do not sum
reasoning output on top of output tokens unless the provider contract states
they are disjoint.

These reported figures motivate the added local duration/token reporting and
the implementation-readiness recovery. They do not establish that 0.19.1
reduces total workflow time or tokens. A comparable Codex-direct versus CW
governed Desktop experiment, token capture for planner/reviewer sessions,
cost-per-accepted-delivery data, and recovery-time measurements remain pending.

## Current instrumentation

Managed run records retain provider-reported token counters with their source
event, retain each usage event, display the latest values without summing
events whose cumulative semantics are unknown, separate reasoning output, and
do not infer subscription cost. They record startup timing, recognizable
build/test command durations, other command durations, validation and review
durations, readiness-recovery duration, and overall managed-run elapsed time.
Planning, other recovery paths, and provider wait are not separated yet.
Activity gaps are not labeled as model
reasoning or provider wait because the available event stream cannot make that
distinction reliably. Usage and change inventories remain local; no telemetry
is sent.
