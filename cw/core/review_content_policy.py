"""Versioned policy for representing reviewed content in bounded evidence."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

REVIEW_CONTENT_POLICY_SCHEMA = "cw.review-content-policy.v1"
SUPPORTED_HIERARCHICAL_REFERENCE_KINDS = frozenset({"cargo-vendor"})


def canonical_review_content_policy(policy: dict[str, Any]) -> bytes:
    return json.dumps(policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def review_content_policy_sha256(policy: dict[str, Any]) -> str:
    return hashlib.sha256(
        b"cw-review-content-policy-v1\0" + canonical_review_content_policy(policy)
    ).hexdigest()


def validate_review_content_policy(policy: Any, review_paths: tuple[str, ...]) -> None:
    """Validate opt-in rules; absence of a policy retains full-content review."""
    if policy is None:
        return
    if not isinstance(policy, dict) or set(policy) != {"schema", "default", "rules"}:
        raise ValueError("review_content_policy_shape_invalid")
    if policy.get("schema") != REVIEW_CONTENT_POLICY_SCHEMA or policy.get("default") != "individual":
        raise ValueError("review_content_policy_version_or_default_invalid")
    rules = policy.get("rules")
    if not isinstance(rules, list) or len(rules) > 32:
        raise ValueError("review_content_policy_rules_invalid")
    seen: set[str] = set()
    hierarchical_roots: list[str] = []
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {"review_path", "mode", "reference_kind"}:
            raise ValueError("review_content_policy_rule_shape_invalid")
        path = rule.get("review_path")
        mode = rule.get("mode")
        kind = rule.get("reference_kind")
        if not isinstance(path, str) or path not in review_paths or path in seen:
            raise ValueError("review_content_policy_path_invalid")
        seen.add(path)
        if not isinstance(mode, str) or mode not in {"individual", "governed-hierarchical"}:
            raise ValueError("review_content_policy_mode_invalid")
        if mode == "individual":
            if kind is not None:
                raise ValueError("individual_review_policy_reference_kind_invalid")
            continue
        if not isinstance(kind, str) or kind not in SUPPORTED_HIERARCHICAL_REFERENCE_KINDS:
            raise ValueError("hierarchical_review_reference_kind_unsupported")
        if not path.endswith("/**"):
            raise ValueError("hierarchical_review_path_must_be_recursive")
        root = path[:-3]
        posix = PurePosixPath(root)
        windows = PureWindowsPath(root)
        if (
            not root
            or posix.is_absolute()
            or windows.is_absolute()
            or windows.drive
            or "\\" in root
            or any(part in {"", ".", ".."} for part in posix.parts)
            or posix.as_posix() != root
            or any(character in root for character in "*?[]")
            or not re.fullmatch(r"[^\x00-\x1f\x7f]+", root)
        ):
            raise ValueError("hierarchical_review_root_unsafe")
        if any(root == previous or root.startswith(previous + "/") or previous.startswith(root + "/") for previous in hierarchical_roots):
            raise ValueError("hierarchical_review_rules_overlap")
        hierarchical_roots.append(root)


def hierarchical_rule_for_reference(
    policy: dict[str, Any] | None, *, vendor_path: str, reference_kind: str,
) -> dict[str, Any] | None:
    if policy is None:
        return None
    for rule in policy["rules"]:
        if (
            rule["mode"] == "governed-hierarchical"
            and rule["reference_kind"] == reference_kind
            and rule["review_path"] == f"{vendor_path}/**"
        ):
            return rule
    return None


def has_hierarchical_rules(policy: dict[str, Any] | None) -> bool:
    return bool(policy and any(rule["mode"] == "governed-hierarchical" for rule in policy["rules"]))
