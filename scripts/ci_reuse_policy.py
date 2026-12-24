"""Conservative compatibility check for potential CI evidence reuse.

This is not an authentication, signature verification, skip or merge authority.
All current jobs bind complete revision context. A future independent profile
requires an explicitly reviewed input model and a trusted evidence adapter.
"""
from __future__ import annotations

import re
from typing import Any

from scripts.ci_quality_gate import EXPECTED

SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
FIELDS = {
    "repository", "workflow", "job", "event", "target", "base", "head", "merge",
    "tree", "workflow_sha256", "policy_sha256", "runner_identity_sha256",
    "toolchain_sha256", "dependencies_sha256", "tests_sha256",
    "environment_sha256",
}
DIGESTS = {p for p in FIELDS if p.endswith("_sha256")}


def valid_context(context: Any) -> bool:
    return (
        type(context) is dict and set(context) == FIELDS
        and context["repository"] == "Queopius/cw"
        and type(context["workflow"]) is str and type(context["job"]) is str
        and (context["workflow"], context["job"]) in EXPECTED
        and context["event"] in ("pull_request", "push")
        and context["target"] in ("dev", "staging", "release", "prod")
        and all(type(context[k]) is str and SHA.fullmatch(context[k])
                for k in ("base", "head", "merge", "tree"))
        and all(type(context[k]) is str and DIGEST.fullmatch(context[k]) for k in DIGESTS)
    )


def compare(source: Any, target: Any) -> dict:
    report = {"schema": "cw.ci-reuse.shadow.v1", "compatible_candidate": False,
              "authorizes_reuse": False, "authorizes_omission": False, "mismatches": []}
    if (type(source) is not dict or set(source) != {"context", "status", "conclusion"}
            or not valid_context(source["context"]) or not valid_context(target)):
        report["reason"] = "missing-or-invalid-context"
        return report
    if source["status"] != "completed" or source["conclusion"] != "success":
        report["reason"] = "source-not-successful"
        return report
    report["mismatches"] = sorted(k for k in FIELDS if source["context"][k] != target[k])
    report["compatible_candidate"] = not report["mismatches"]
    report["reason"] = "exact-input-candidate" if report["compatible_candidate"] else "input-changed"
    return report
