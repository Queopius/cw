#!/usr/bin/env python3
"""Compare verification rejection when a required executable is absent.

Run once against the v0.19.0 source and once against the candidate source with
the same Python environment, file count, and iteration count. This is a narrow
preflight microbenchmark, not a workflow or agent-performance benchmark.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from dataclasses import replace

from cw import __version__
from cw.checks.verification import VerificationExecutor
from cw.core.models import RequiredCommand
from tests.helpers import TempRepo


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", type=int, default=1200)
    parser.add_argument("--iterations", type=int, default=7)
    parser.add_argument("--label", default="unspecified")
    args = parser.parse_args()
    if args.files < 1 or args.iterations < 3:
        parser.error("--files must be positive and --iterations must be at least 3")

    repo = TempRepo()
    try:
        repo.artifact()
        source = repo.root / "benchmark-input"
        source.mkdir()
        for index in range(args.files):
            (source / f"file-{index:05d}.txt").write_text(
                f"fixture {index}\n", encoding="utf-8",
            )
        phase = replace(
            repo.workflow.phases[0],
            required_commands=(RequiredCommand("cw-benchmark-missing-tool-0-19-1"),),
        )
        samples_ms: list[float] = []
        error_codes: list[str | None] = []
        first_errors: list[str] | None = None
        first_checks: list[dict[str, object]] | None = None
        for _ in range(args.iterations):
            started = time.perf_counter()
            result = VerificationExecutor().execute(repo.root, repo.workflow, phase)
            samples_ms.append((time.perf_counter() - started) * 1000)
            error_codes.append(result.error_code)
            if first_errors is None:
                first_errors = list(result.errors)
                first_checks = list(result.checks)
            if result.passed:
                raise RuntimeError("missing executable was incorrectly accepted")
        if len(set(error_codes)) != 1:
            raise RuntimeError(f"failure classification changed across samples: {error_codes}")
        print(json.dumps({
            "label": args.label,
            "cw_version": __version__,
            "files": args.files,
            "iterations": args.iterations,
            "error_code": error_codes[0],
            "errors": first_errors,
            "checks": first_checks,
            "samples_ms": [round(value, 3) for value in samples_ms],
            "median_ms": round(statistics.median(samples_ms), 3),
            "max_ms": round(max(samples_ms), 3),
            "quality_scope": "missing-executable preflight only; no agent, inference, or cost measurement",
        }, sort_keys=True))
        return 0
    finally:
        repo.close()


if __name__ == "__main__":
    raise SystemExit(main())
