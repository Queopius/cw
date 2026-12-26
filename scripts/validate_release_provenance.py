#!/usr/bin/env python3
"""Fail closed unless an immutable annotated Core tag comes from prod."""
from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path


ZERO_SHA = "0" * 40


def git(root: Path, *arguments: str, check: bool = True) -> str:
    completed = subprocess.run(
        ["git", *arguments], cwd=root, text=True, encoding="utf-8", errors="replace",
        capture_output=True, check=False,
    )
    if check and completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or f"git {' '.join(arguments)} failed")
    return completed.stdout.strip()


def _validate_candidate(
    repository: Path, candidate_repository: Path, tag: str, expected_commit: str, branch_ref: str,
) -> None:
    if re.fullmatch(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", tag) is None:
        raise RuntimeError("release tag is not a stable semantic version")
    if re.fullmatch(r"[0-9a-f]{40}", expected_commit) is None:
        raise RuntimeError("expected release commit SHA is invalid")
    version = (candidate_repository / "VERSION").read_text(encoding="utf-8").strip()
    if tag != f"v{version}" or re.fullmatch(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", tag) is None:
        raise RuntimeError("release tag does not match VERSION")
    tag_ref = f"refs/tags/{tag}"
    present = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", tag_ref], cwd=repository, check=False,
    )
    if present.returncode == 1:
        raise RuntimeError("release tag does not exist")
    if present.returncode != 0:
        raise RuntimeError("release tag reference could not be verified")
    if git(repository, "cat-file", "-t", tag_ref) != "tag":
        raise RuntimeError("public release tags must be annotated")
    tag_header = git(repository, "cat-file", "-p", tag_ref).split("\n\n", 1)[0].splitlines()
    tag_names = [line.removeprefix("tag ") for line in tag_header if line.startswith("tag ")]
    tag_targets = [line.removeprefix("object ") for line in tag_header if line.startswith("object ")]
    tag_types = [line.removeprefix("type ") for line in tag_header if line.startswith("type ")]
    if tag_names != [tag] or tag_types != ["commit"] or len(tag_targets) != 1:
        raise RuntimeError("annotated release tag object has an invalid name or target type")
    peeled = git(repository, "rev-parse", f"{tag_ref}^{{commit}}")
    if peeled != expected_commit or tag_targets[0] != expected_commit:
        raise RuntimeError("tag commit does not match the workflow commit")
    candidate_head = git(candidate_repository, "rev-parse", "HEAD")
    if candidate_head != expected_commit:
        raise RuntimeError("checked out release source does not match the expected commit")
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", expected_commit, branch_ref], cwd=repository, check=False,
    )
    if ancestor.returncode != 0:
        raise RuntimeError("public release tag commit is not contained in origin/prod")


def validate(
    root: Path,
    tag: str,
    expected_commit: str,
    branch_ref: str,
    push_before: str,
    candidate_root: Path | None = None,
) -> None:
    candidate_repository = candidate_root or root
    if push_before != ZERO_SHA:
        raise RuntimeError("moved or recreated release tags are forbidden")
    _validate_candidate(root, candidate_repository, tag, expected_commit, branch_ref)


def validate_recovery(
    root: Path,
    tag: str,
    expected_tag_object: str,
    expected_commit: str,
    branch_ref: str,
    candidate_root: Path | None = None,
) -> None:
    if re.fullmatch(r"[0-9a-f]{40}", expected_tag_object) is None:
        raise RuntimeError("expected annotated tag object SHA is invalid")
    candidate_repository = candidate_root or root
    _validate_candidate(root, candidate_repository, tag, expected_commit, branch_ref)
    observed_tag_object = git(root, "rev-parse", f"refs/tags/{tag}")
    if observed_tag_object != expected_tag_object:
        raise RuntimeError("annotated tag object does not match the authorized SHA")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--candidate-repository", type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--branch-ref", default="origin/prod")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--push-before")
    mode.add_argument("--recovery-tag-object-sha")
    args = parser.parse_args()
    repository = args.repository.resolve()
    candidate_repository = args.candidate_repository.resolve() if args.candidate_repository else repository
    if args.recovery_tag_object_sha is not None:
        validate_recovery(
            repository, args.tag, args.recovery_tag_object_sha, args.expected_commit,
            args.branch_ref, candidate_repository,
        )
        print(f"{args.tag} is the authorized annotated tag contained in {args.branch_ref}.")
        return 0
    validate(
        repository, args.tag, args.expected_commit, args.branch_ref, args.push_before,
        candidate_repository,
    )
    print(f"{args.tag} is an immutable annotated tag contained in {args.branch_ref}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
