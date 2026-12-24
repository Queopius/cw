"""Retrieve only immutable historical compatibility fixtures, rehashing cache hits."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import tempfile

MAX_FIXTURE_BYTES = 128 * 1024 * 1024

FIXTURES = {
    "codex_workflow-0.17.0-py3-none-any.whl": (
        "https://github.com/Queopius/cw/releases/download/v0.17.0/codex_workflow-0.17.0-py3-none-any.whl",
        "d5055cb6d4452b80b4fab2c7837b8f44610bbb5012eb509c4e22ecf74b890ccd",
    ),
    "cw-0.17.0-linux-x86_64.tar.gz": (
        "https://github.com/Queopius/cw/releases/download/v0.17.0/cw-0.17.0-linux-x86_64.tar.gz",
        "2c15ccd46831ec488aa013dd286ec493b207f11d0c1477895e312e50f98f3946",
    ),
    "cw-plugin-0.1.0.zip": (
        "https://github.com/Queopius/cw/releases/download/v0.14.1/cw-plugin-0.1.0.zip",
        "b59275bb7e7a32e58c1d48202c9cf489874a6d21ce15fad3ef4cd6f202512021",
    ),
}


def verified(path: Path, expected: str) -> bool:
    try:
        # Never follow a cache-controlled symlink or consume special files.
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_FIXTURE_BYTES:
            return False
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest() == expected
    except OSError:
        return False


def download(url: str, target: Path) -> None:
    subprocess.run(
        ["curl", "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2",
         "--location", "--fail", "--silent", "--show-error", "--max-time", "180",
         "--max-filesize", str(MAX_FIXTURE_BYTES), "--output", str(target), url], check=True, timeout=190,
    )


def ensure_fixture(root: Path, name: str, url: str, expected: str, fetch=download) -> str:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("fixture directory must be a regular directory")
    path = root / name
    if verified(path, expected):
        return "verified-cache-hit"
    # Bad cache entries never become path targets for download or extraction.
    # Atomic replacement replaces a symlink itself rather than its referent.
    fd, temporary_name = tempfile.mkstemp(prefix=".fixture-", dir=root)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        fetch(url, temporary)
        if not verified(temporary, expected):
            raise ValueError("fixture SHA-256 mismatch")
        os.replace(temporary, path)
        return "verified-download"
    finally:
        temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    for name, (url, expected) in FIXTURES.items():
        status = ensure_fixture(args.directory, name, url, expected)
        print(f"{name}: {status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
