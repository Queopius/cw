"""Conservative CI impact classifier. Shadow evidence only; never authorizes merges."""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")
# Candidate editorial paths, not an approved skip policy.
EDITORIAL = frozenset({
    b"docs/getting-started.md",
    b"docs/start-here/index.md",
    b"docs/using-cw/index.md",
    b"docs/troubleshooting.md",
})


@dataclass(frozen=True)
class Change:
    old_mode: bytes
    new_mode: bytes
    status: bytes
    path: bytes


def parse_diff(raw: bytes) -> list[Change]:
    if not raw:
        return []
    parts = raw.split(b"\0")
    if parts.pop() != b"" or len(parts) % 2:
        raise ValueError("Malformed null-delimited diff")
    changes = []
    for i in range(0, len(parts), 2):
        m = re.fullmatch(rb":([0-7]{6}) ([0-7]{6}) [0-9a-f]{40} [0-9a-f]{40} ([AMDT])", parts[i])
        if not m or not parts[i + 1]:
            raise ValueError("Unsupported diff")
        changes.append(Change(*m.groups(), parts[i + 1]))
    return changes


def recommend(changes: list[Change]) -> str:
    if changes and all(c.status == b"M" and c.old_mode == c.new_mode == b"100644"
                       and c.path in EDITORIAL for c in changes):
        return "editorial-candidate"
    return "full"


def git(*args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args], stderr=subprocess.PIPE, timeout=30
    )


def evaluate(event: str, target: str, base: str, head: str, merge: str) -> dict:
    report = {
        "schema": "cw.ci-impact.shadow.v1", "shadow_only": True, "event": event,
        "target": target, "base": base, "head": head, "merge": merge,
        "recommendation": "full", "reason": "outside-pilot", "changed_count": None,
    }
    if event != "pull_request" or target != "dev":
        return report
    try:
        if not all(SHA.fullmatch(x) for x in (base, head, merge)):
            raise ValueError("Invalid commit identity")
        for value in (base, head, merge):
            if git("cat-file", "-t", value).strip() != b"commit":
                raise ValueError("Not a commit")
        if git("rev-parse", "HEAD").strip().decode() != merge:
            raise ValueError("Checkout does not match merge SHA")
        # Require the actual synthetic merge's exact first and second parents.
        parents = git("rev-list", "--parents", "-n", "1", merge).decode().split()
        if parents != [merge, base, head]:
            raise ValueError("Merge ancestry mismatch")
        raw = git("diff", "--raw", "-z", "--no-renames", "--no-abbrev", "--no-ext-diff",
                  "--no-textconv", base, merge, "--")
        changes = parse_diff(raw)
        # Also compare the contributor delta to its unique merge base. A
        # material change resolved away by merge is still material input.
        ancestors = git("merge-base", "--all", base, head).decode().splitlines()
        if len(ancestors) != 1 or not SHA.fullmatch(ancestors[0]):
            raise ValueError("Ambiguous merge base")
        contributor = parse_diff(git("diff", "--raw", "-z", "--no-renames", "--no-abbrev",
                                     "--no-ext-diff", "--no-textconv", ancestors[0], head, "--"))
        decision = "editorial-candidate" if (
            recommend(changes) == recommend(contributor) == "editorial-candidate"
        ) else "full"
        report.update(recommendation=decision, changed_count=len(changes),
                      reason="allowlisted-regular-modifications" if decision != "full"
                      else "non-editorial-or-unknown")
    except (ValueError, UnicodeError, OSError, subprocess.SubprocessError):
        report["reason"] = "comparison-unavailable-or-invalid"
    return report


def main() -> int:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        pr = event["pull_request"]
        if not isinstance(pr["base"]["ref"], str):
            raise ValueError("Invalid base ref")
        values = [os.environ["GITHUB_EVENT_NAME"], pr["base"]["ref"],
                  pr["base"]["sha"], pr["head"]["sha"], os.environ["GITHUB_SHA"]]
        if not all(isinstance(v, str) for v in values):
            raise ValueError("Invalid event identity")
        report = evaluate(*values)
    except (KeyError, ValueError, TypeError, OSError, UnicodeError):
        report = {"schema": "cw.ci-impact.shadow.v1", "shadow_only": True,
                  "recommendation": "full", "reason": "event-unavailable-or-invalid"}
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
