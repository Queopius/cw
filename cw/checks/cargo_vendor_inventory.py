"""Closed read-only adapter for one narrow Cargo vendor layout.

This adapter compares project metadata and vendor bytes with a separately
supplied reference. It does not execute Cargo, resolve dependency edges,
authenticate the reference, or prove dependency availability/offline closure.
Manifest and lockfile locations are explicit relative paths; nested paths are
accepted only for a co-located single-package manifest and lockfile.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from cw.core.content_inventory import (
    InventoryLimits,
    InventoryReferenceEntry,
    inventory_content_tree,
    read_content_metadata,
)

try:
    import tomllib
except ImportError:  # Python 3.10 has no stdlib TOML parser.
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover - optional runtime capability
        tomllib = None  # type: ignore[assignment,misc]

CARGO_VENDOR_SCHEMA = "cw.cargo-vendor-inventory.v1"
CARGO_REFERENCE_SCHEMA = "cw.cargo-vendor-reference.v1"
_LOCK_REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
_CARGO_VENDOR_COMMENT = (
    "This file only protects against accidental modifications. It is not a security mechanism and "
    "does not protect against malicious changes."
)
_CHECKSUM = re.compile(r"[0-9a-f]{64}")
_PACKAGE_NAME = re.compile(r"[A-Za-z0-9_-]+")
_FEATURE_REFERENCE = re.compile(
    r"(?:[A-Za-z0-9_-]+|dep:[A-Za-z0-9_-]+|[A-Za-z0-9_-]+(?:\?/|/)[A-Za-z0-9_-]+)"
)
_VERSION_CORE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_VERSION_IDENTIFIER = re.compile(r"[0-9A-Za-z-]+")
_MAX_CARGO_METADATA_BYTES = 8 * 1024 * 1024
_MAX_CARGO_METADATA_TOTAL_BYTES = 32 * 1024 * 1024
_MAX_LOCK_PACKAGES = 10_000
_MAX_CHECKSUM_FILES = 100_000
_MAX_DEPENDENCIES_PER_PACKAGE = 10_000
_MAX_REFERENCE_BYTES = 8 * 1024 * 1024
_DEFAULT_INVENTORY_LIMITS = InventoryLimits()


class _UnsupportedCargo(ValueError):
    """A valid Cargo construct outside this adapter's declared subset."""


class _InvalidCargo(ValueError):
    """Malformed or internally inconsistent Cargo metadata/content."""


class _UnknownCargo(ValueError):
    """Required evidence or a safe observation is unavailable."""


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _bounded_items(value: Any, maximum: int, code: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise _InvalidCargo(code)
    pairs: list[tuple[Any, Any]] = []
    try:
        for index, item in enumerate(value.items()):
            if index >= maximum:
                raise _InvalidCargo(code)
            if not isinstance(item[0], str) or len(item[0]) > 64:
                raise _InvalidCargo(code)
            pairs.append(item)
    except RuntimeError as exc:
        raise _InvalidCargo("cargo_reference_changed_during_snapshot") from exc
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _InvalidCargo(code)
    return result


def _valid_semver(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 128:
        return False
    core, separator, build = value.partition("+")
    if separator and (not build or "+" in build):
        return False
    core_part, prerelease_separator, prerelease = core.partition("-")
    if _VERSION_CORE.fullmatch(core_part) is None:
        return False
    if prerelease_separator:
        identifiers = prerelease.split(".")
        if not prerelease or any(_VERSION_IDENTIFIER.fullmatch(item) is None for item in identifiers):
            return False
        if any(item.isdigit() and len(item) > 1 and item.startswith("0") for item in identifiers):
            return False
    return not separator or all(_VERSION_IDENTIFIER.fullmatch(item) is not None for item in build.split("."))


def _valid_version_requirement(value: str) -> bool:
    """Accept only a bounded subset of Cargo's semver requirement syntax."""
    if not value or len(value) > 256 or any(ord(char) < 32 for char in value):
        return False
    for clause in value.split(","):
        item = clause.strip()
        for operator in (">=", "<=", ">", "<", "=", "~", "^"):
            if item.startswith(operator):
                item = item[len(operator):].strip()
                break
        if not item:
            return False
        core, separator, build = item.partition("+")
        if separator and (not build or "+" in build):
            return False
        core_part, prerelease_separator, prerelease = core.partition("-")
        components = core_part.split(".")
        if len(components) > 3 or not components:
            return False
        wildcard_positions = [index for index, component in enumerate(components) if component in {"*", "x", "X"}]
        if wildcard_positions and (len(wildcard_positions) != 1 or wildcard_positions[0] != len(components) - 1):
            return False
        for component in components:
            if component in {"*", "x", "X"} or (
                component.isascii() and component.isdigit()
                and (component == "0" or not component.startswith("0"))
            ):
                continue
            else:
                return False
        if wildcard_positions and (prerelease_separator or separator):
            return False
        if prerelease_separator:
            if len(components) != 3 or wildcard_positions or not prerelease:
                return False
            prerelease_ids = prerelease.split(".")
            if any(_VERSION_IDENTIFIER.fullmatch(part) is None for part in prerelease_ids):
                return False
            if any(part.isdigit() and len(part) > 1 and part.startswith("0") for part in prerelease_ids):
                return False
        if separator and any(_VERSION_IDENTIFIER.fullmatch(part) is None for part in build.split(".")):
            return False
    return True


def _reference_snapshot(reference: Any, *, allow_missing_digest: bool = False) -> dict[str, Any]:
    maximum_fields = 13
    top = _bounded_items(reference, maximum_fields, "cargo_reference_shape_invalid")
    required = {
        "schema", "reference_id", "manifest_path", "manifest_sha256", "lock_path", "lock_sha256",
        "config_path", "config_sha256", "vendor_path", "vendor_root_sha256", "vendor_manifest_sha256",
        "packages",
    }
    expected_keys = required if allow_missing_digest else required | {"reference_sha256"}
    if set(top) != expected_keys:
        raise _InvalidCargo("cargo_reference_shape_invalid")
    if not isinstance(top["schema"], str) or top["schema"] != CARGO_REFERENCE_SCHEMA:
        raise _InvalidCargo("cargo_reference_schema_invalid")
    reference_id = top["reference_id"]
    if not isinstance(reference_id, str) or re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", reference_id) is None:
        raise _InvalidCargo("cargo_reference_id_invalid")
    digest_keys = (
        "manifest_sha256", "lock_sha256", "config_sha256", "vendor_root_sha256", "vendor_manifest_sha256",
    )
    if any(not isinstance(top[key], str) or _CHECKSUM.fullmatch(top[key]) is None for key in digest_keys):
        raise _InvalidCargo("cargo_reference_digest_invalid")
    if not allow_missing_digest and (
        not isinstance(top["reference_sha256"], str) or _CHECKSUM.fullmatch(top["reference_sha256"]) is None
    ):
        raise _InvalidCargo("cargo_reference_digest_invalid")
    paths = ("manifest_path", "lock_path", "config_path", "vendor_path")
    for key in paths:
        if not isinstance(top[key], str) or len(top[key]) > 4096:
            raise _InvalidCargo("cargo_reference_path_invalid")
        _safe_relative(top[key])
    manifest_path = PurePosixPath(top["manifest_path"])
    lock_path = PurePosixPath(top["lock_path"])
    if (
        manifest_path.name != "Cargo.toml"
        or lock_path.name != "Cargo.lock"
        or manifest_path.parent != lock_path.parent
    ):
        raise _UnsupportedCargo("cargo_manifest_lock_location_unsupported")
    package_value = top["packages"]
    if type(package_value) is not list:
        raise _InvalidCargo("cargo_reference_package_list_invalid")
    package_items = package_value[:_MAX_LOCK_PACKAGES + 1]
    if len(package_items) != len(package_value) or len(package_items) > _MAX_LOCK_PACKAGES:
        raise _InvalidCargo("cargo_reference_package_list_invalid")
    packages: list[dict[str, str]] = []
    for raw_package in package_items:
        package = _bounded_items(raw_package, 4, "cargo_reference_package_invalid")
        if set(package) != {"name", "version", "source", "checksum"}:
            raise _InvalidCargo("cargo_reference_package_invalid")
        if (
            not isinstance(package["name"], str) or len(package["name"]) > 128
            or _PACKAGE_NAME.fullmatch(package["name"]) is None
            or not _valid_semver(package["version"])
            or not isinstance(package["source"], str) or package["source"] != _LOCK_REGISTRY
            or not isinstance(package["checksum"], str) or _CHECKSUM.fullmatch(package["checksum"]) is None
        ):
            raise _InvalidCargo("cargo_reference_package_invalid")
        packages.append({key: package[key] for key in ("name", "version", "source", "checksum")})
    snapshot = {key: top[key] for key in required if key != "packages"}
    snapshot["packages"] = packages
    if not allow_missing_digest:
        snapshot["reference_sha256"] = top["reference_sha256"]
    encoded = _canonical({key: value for key, value in snapshot.items() if key != "reference_sha256"})
    if len(encoded) > _MAX_REFERENCE_BYTES:
        raise _InvalidCargo("cargo_reference_size_limit")
    return snapshot


def _reference_hash(snapshot: dict[str, Any]) -> str:
    body = {key: value for key, value in snapshot.items() if key != "reference_sha256"}
    encoded = _canonical(body)
    if len(encoded) > _MAX_REFERENCE_BYTES:
        raise _InvalidCargo("cargo_reference_size_limit")
    return hashlib.sha256(b"cw-cargo-vendor-reference-v1\0" + encoded).hexdigest()


def cargo_reference_sha256(reference: Mapping[str, Any]) -> str:
    """Digest a reference document; this does not authenticate its authority."""
    if type(reference) is not dict:
        raise _InvalidCargo("cargo_reference_shape_invalid")
    snapshot = _reference_snapshot(reference, allow_missing_digest="reference_sha256" not in reference)
    return _reference_hash(snapshot)


def _safe_relative(value: Any) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise _InvalidCargo("cargo_path_invalid")
    try:
        if len(value.encode("utf-8", errors="strict")) > 4096:
            raise _InvalidCargo("cargo_path_limit")
    except UnicodeEncodeError as exc:
        raise _InvalidCargo("cargo_path_encoding_invalid") from exc
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise _InvalidCargo("cargo_path_invalid")
    if path.as_posix() != value:
        raise _InvalidCargo("cargo_path_ambiguous")
    if any(
        len(part.encode("utf-8", errors="strict")) > 255
        or unicodedata.normalize("NFC", part) != part
        or any(ord(char) < 32 or ord(char) == 127 for char in part)
        for part in path.parts
    ):
        raise _InvalidCargo("cargo_path_component_invalid")
    return value


def _read_toml(root: Path, path: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if tomllib is None:
        raise _UnknownCargo("toml_parser_unavailable")
    evidence = read_content_metadata(root, path, max_bytes=_MAX_CARGO_METADATA_BYTES)
    content = evidence.get("content")
    if evidence.get("status") != "COMPLETE" or not isinstance(content, bytes):
        raise _UnknownCargo(f"metadata_unavailable:{evidence.get('diagnostic_code', 'unknown')}")
    try:
        parsed = tomllib.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError) as exc:
        raise _InvalidCargo("cargo_toml_invalid") from exc
    if not isinstance(parsed, dict):
        raise _InvalidCargo("cargo_toml_shape_invalid")
    return parsed, {key: value for key, value in evidence.items() if key != "content"}


def _reject_external_cargo_configuration(root: Path, environment: Mapping[str, str]) -> None:
    if any(key.startswith("CARGO_") and key != "CARGO_HOME" for key in environment):
        raise _UnsupportedCargo("cargo_environment_override_unsupported")
    allowed = root / ".cargo" / "config.toml"
    cargo_home_value = environment.get("CARGO_HOME")
    try:
        cargo_home = Path(cargo_home_value).expanduser() if cargo_home_value else Path.home() / ".cargo"
    except (OSError, RuntimeError) as exc:
        raise _UnknownCargo("cargo_home_resolution_unknown") from exc
    if not cargo_home.is_absolute():
        raise _UnsupportedCargo("relative_cargo_home_unsupported")
    if len(os.fspath(cargo_home)) > 4096:
        raise _UnsupportedCargo("cargo_home_path_limit")
    candidates = {
        ancestor / ".cargo" / name
        for ancestor in (root, *root.parents)
        for name in ("config", "config.toml")
    }
    candidates.update(cargo_home / name for name in ("config", "config.toml"))
    allowed_path = Path(os.path.abspath(allowed))
    for candidate in candidates:
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _UnknownCargo("cargo_configuration_visibility_unknown") from exc
        if candidate.is_symlink() or candidate.parent.is_symlink():
            raise _UnsupportedCargo("cargo_configuration_symlink_unsupported")
        if Path(os.path.abspath(candidate)) != allowed_path:
            raise _UnsupportedCargo("external_cargo_configuration_unsupported")


def _parse_manifest(manifest: dict[str, Any]) -> tuple[str, str]:
    if set(manifest) - {"package", "lib", "dependencies", "dev-dependencies", "build-dependencies"}:
        raise _UnsupportedCargo("manifest_workspace_target_feature_or_extra_fields_unsupported")
    package = manifest.get("package")
    if not isinstance(package, dict) or set(package) - {
        "name", "version", "edition", "description", "authors",
    }:
        raise _UnsupportedCargo("narrow_single_package_manifest_required")
    name, version = package.get("name"), package.get("version")
    if not isinstance(name, str) or len(name) > 128 or _PACKAGE_NAME.fullmatch(name) is None:
        raise _InvalidCargo("package_name_invalid")
    if not _valid_semver(version):
        raise _InvalidCargo("package_version_invalid")
    description = package.get("description")
    if description is not None and (
        not isinstance(description, str) or len(description) > 4096
        or any(ord(char) < 32 and char not in "\t" for char in description)
    ):
        raise _UnsupportedCargo("package_description_unsupported")
    authors = package.get("authors")
    if authors is not None and (
        not isinstance(authors, list) or len(authors) > 128
        or any(
            not isinstance(author, str) or not author or len(author) > 256
            or any(ord(char) < 32 for char in author)
            for author in authors
        )
    ):
        raise _UnsupportedCargo("package_authors_unsupported")
    if "edition" in package and (
        not isinstance(package["edition"], str)
        or package["edition"] not in {"2015", "2018", "2021", "2024"}
    ):
        raise _UnsupportedCargo("cargo_edition_unsupported")

    library = manifest.get("lib")
    if library is not None:
        if not isinstance(library, dict) or set(library) - {"name", "crate-type"}:
            raise _UnsupportedCargo("cargo_library_fields_unsupported")
        library_name = library.get("name")
        if library_name is not None and (
            not isinstance(library_name, str) or len(library_name) > 128
            or _PACKAGE_NAME.fullmatch(library_name) is None
        ):
            raise _UnsupportedCargo("cargo_library_name_invalid")
        crate_types = library.get("crate-type")
        if crate_types is not None and (
            not isinstance(crate_types, list) or not crate_types or len(crate_types) > 3
            or not all(isinstance(item, str) for item in crate_types)
            or len(set(crate_types)) != len(crate_types)
            or any(item not in {"staticlib", "cdylib", "rlib"} for item in crate_types)
        ):
            raise _UnsupportedCargo("cargo_library_crate_types_unsupported")

    def valid_dependency_spec(spec: Any) -> bool:
        if isinstance(spec, str):
            return _valid_version_requirement(spec)
        if not isinstance(spec, dict) or set(spec) - {"version", "features"} or "version" not in spec:
            return False
        requirement = spec.get("version")
        features = spec.get("features", [])
        return (
            isinstance(requirement, str)
            and _valid_version_requirement(requirement)
            and isinstance(features, list)
            and len(features) <= 256
            and all(isinstance(item, str) for item in features)
            and len(set(features)) == len(features)
            and all(_FEATURE_REFERENCE.fullmatch(item) is not None for item in features)
        )

    for table_name in ("dependencies", "dev-dependencies", "build-dependencies"):
        dependencies = manifest.get(table_name, {})
        if not isinstance(dependencies, dict):
            raise _InvalidCargo("dependency_table_invalid")
        if len(dependencies) > _MAX_DEPENDENCIES_PER_PACKAGE:
            raise _UnknownCargo("cargo_dependency_count_limit")
        if any(
            not isinstance(name, str) or len(name) > 128 or _PACKAGE_NAME.fullmatch(name) is None
            or not valid_dependency_spec(spec)
            for name, spec in dependencies.items()
        ):
            raise _UnsupportedCargo("dependency_requirement_outside_supported_semver_subset")
    return name, version


def _parse_lock(lock: dict[str, Any], root_package: tuple[str, str]) -> list[dict[str, str]]:
    if set(lock) != {"version", "package"}:
        raise _UnsupportedCargo("cargo_lock_fields_unsupported")
    if lock.get("version") != 4:
        raise _UnsupportedCargo("cargo_lock_version_unsupported")
    packages = lock.get("package")
    if not isinstance(packages, list) or not 1 <= len(packages) <= _MAX_LOCK_PACKAGES:
        raise _InvalidCargo("cargo_lock_package_count_invalid")
    root_count = 0
    registry: list[dict[str, str]] = []
    seen: set[tuple[str, str, str | None]] = set()
    for package in packages:
        if not isinstance(package, dict) or set(package) - {"name", "version", "source", "checksum", "dependencies"}:
            raise _UnsupportedCargo("cargo_lock_package_fields_unsupported")
        name, version = package.get("name"), package.get("version")
        if not isinstance(name, str) or len(name) > 128 or _PACKAGE_NAME.fullmatch(name) is None:
            raise _InvalidCargo("cargo_lock_package_name_invalid")
        if not _valid_semver(version):
            raise _InvalidCargo("cargo_lock_package_version_invalid")
        source = package.get("source")
        identity = (name, version, source if isinstance(source, str) else None)
        if identity in seen:
            raise _InvalidCargo("cargo_lock_duplicate_package")
        seen.add(identity)
        dependencies = package.get("dependencies", [])
        if (
            not isinstance(dependencies, list)
            or len(dependencies) > _MAX_DEPENDENCIES_PER_PACKAGE
            or not all(isinstance(item, str) and len(item) <= 1024 for item in dependencies)
        ):
            raise _InvalidCargo("cargo_lock_dependencies_invalid")
        if source is None:
            if (name, version) != root_package:
                raise _UnsupportedCargo("path_or_workspace_dependency_unsupported")
            if "checksum" in package:
                raise _InvalidCargo("root_package_checksum_unexpected")
            root_count += 1
            continue
        if source != _LOCK_REGISTRY:
            raise _UnsupportedCargo("non_crates_io_source_unsupported")
        checksum = package.get("checksum")
        if not isinstance(checksum, str) or _CHECKSUM.fullmatch(checksum) is None:
            raise _InvalidCargo("registry_checksum_missing_or_invalid")
        registry.append({"name": name, "version": version, "source": source, "checksum": checksum})
    if root_count != 1:
        raise _InvalidCargo("root_package_identity_ambiguous")
    return sorted(registry, key=lambda item: (item["name"], item["version"], item["source"]))


def _parse_vendor_config(config: dict[str, Any]) -> str:
    if set(config) != {"source"} or not isinstance(config.get("source"), dict):
        raise _UnsupportedCargo("cargo_config_fields_unsupported")
    source = config["source"]
    if set(source) != {"crates-io", "vendored-sources"}:
        raise _UnsupportedCargo("cargo_source_configuration_unsupported")
    if source["crates-io"] != {"replace-with": "vendored-sources"}:
        raise _UnsupportedCargo("cargo_source_replacement_unsupported")
    vendor = source["vendored-sources"]
    if not isinstance(vendor, dict) or set(vendor) != {"directory"}:
        raise _UnsupportedCargo("cargo_vendor_directory_required")
    return _safe_relative(vendor.get("directory"))


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _InvalidCargo("vendor_checksum_duplicate_json_key")
        result[key] = value
    return result


def _validate_reference(reference: Any) -> dict[str, Any]:
    snapshot = _reference_snapshot(reference)
    if snapshot.get("schema") != CARGO_REFERENCE_SCHEMA:
        raise _InvalidCargo("cargo_reference_shape_invalid")
    if snapshot["config_path"] != ".cargo/config.toml":
        raise _UnsupportedCargo("cargo_config_location_unsupported")
    packages = snapshot["packages"]
    if packages != sorted(packages, key=lambda item: (item["name"], item["version"], item["source"])):
        raise _InvalidCargo("cargo_reference_packages_not_canonical")
    if len({(item["name"], item["version"], item["source"]) for item in packages}) != len(packages):
        raise _InvalidCargo("cargo_reference_package_duplicate")
    if _reference_hash(snapshot) != snapshot["reference_sha256"]:
        raise _InvalidCargo("cargo_reference_digest_mismatch")
    return snapshot


def _read_vendor_checksums(
    root: Path,
    vendor_path: str,
    packages: list[dict[str, str]],
    metadata_bytes: int,
) -> tuple[dict[str, str], set[str], int]:
    expected_files: dict[str, str] = {}
    checksum_metadata_paths: set[str] = set()
    total = metadata_bytes
    for package in packages:
        package_root = f"{vendor_path}/{package['name']}-{package['version']}"
        checksum_path = f"{package_root}/.cargo-checksum.json"
        remaining_budget = _MAX_CARGO_METADATA_TOTAL_BYTES - total
        if remaining_budget <= 0:
            raise _UnknownCargo("cargo_metadata_total_limit")
        evidence = read_content_metadata(
            root, checksum_path,
            max_bytes=min(_MAX_CARGO_METADATA_BYTES, remaining_budget),
        )
        content = evidence.get("content")
        if evidence.get("status") != "COMPLETE" or not isinstance(content, bytes):
            raise _UnknownCargo(f"vendor_checksum_unavailable:{evidence.get('diagnostic_code', 'unknown')}")
        total += int(evidence.get("size_bytes", 0))
        if total > _MAX_CARGO_METADATA_TOTAL_BYTES:
            raise _UnknownCargo("cargo_metadata_total_limit")
        try:
            parsed = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_pairs)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise _InvalidCargo("vendor_checksum_json_invalid") from exc
        if (
            not isinstance(parsed, dict)
            or set(parsed) not in ({"package", "files"}, {"$comment", "package", "files"})
            or parsed.get("package") != package["checksum"]
            or not isinstance(parsed.get("files"), dict)
            or ("$comment" in parsed and parsed["$comment"] != _CARGO_VENDOR_COMMENT)
        ):
            raise _InvalidCargo("vendor_checksum_package_or_shape_mismatch")
        checksum_metadata_paths.add(checksum_path.removeprefix(vendor_path + "/"))
        for relative, digest in parsed["files"].items():
            relative = _safe_relative(relative)
            if relative == ".cargo-checksum.json" or not isinstance(digest, str) or _CHECKSUM.fullmatch(digest) is None:
                raise _InvalidCargo("vendor_checksum_entry_invalid")
            full_path = f"{package_root}/{relative}".removeprefix(vendor_path + "/")
            if full_path in expected_files:
                raise _InvalidCargo("vendor_checksum_path_duplicate")
            expected_files[full_path] = digest
            if len(expected_files) > _MAX_CHECKSUM_FILES:
                raise _UnknownCargo("cargo_checksum_file_limit")
    return expected_files, checksum_metadata_paths, total


def verify_cargo_vendor_snapshot(
    root: Path,
    *,
    reference: dict[str, Any] | None,
    expected_reference_sha256: str | None,
    expected_entries: Iterable[InventoryReferenceEntry] | None,
    environment: Mapping[str, str] | None = None,
    limits: InventoryLimits = _DEFAULT_INVENTORY_LIMITS,
    file_digest_sink: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Compare a narrow Cargo vendor snapshot to a supplied reference.

    ``expected_reference_sha256`` must be obtained out-of-band by the caller.
    The adapter verifies its equality to the document but cannot authenticate
    the caller or grant any workflow authority.
    """
    output: dict[str, Any] = {
        "schema": CARGO_VENDOR_SCHEMA,
        "status": "UNKNOWN",
        "classification": "cargo-vendor-snapshot-candidate",
        "reference_status": "NOT_SUPPLIED",
        "metadata_status": "UNKNOWN",
        "package_status": "UNKNOWN",
        "checksum_coverage": "UNKNOWN",
        "vendor_inventory": None,
        "trust": {
            "authority_effect": "none",
            "authenticity": "NOT_ASSESSED",
            "provenance": "NOT_ASSESSED",
            "coverage": "UNKNOWN",
            "compatibility": "UNKNOWN",
            "reproducibility": "NOT_ASSESSED",
            "dependency_resolution": "NOT_EXECUTED",
            "availability": "UNKNOWN",
            "offline_closure": "UNKNOWN",
            "reference_authority": "NOT_AUTHENTICATED_BY_ADAPTER",
        },
        "diagnostics": [],
    }
    env = dict(os.environ if environment is None else environment)
    try:
        if tomllib is None:
            raise _UnknownCargo("toml_parser_unavailable")
        if reference is None or expected_reference_sha256 is None:
            raise _UnknownCargo("external_trust_reference_required")
        if expected_entries is None:
            output["reference_status"] = "TREE_REFERENCE_UNVERIFIED"
            raise _UnknownCargo("vendor_tree_reference_entries_required")
        trusted = _validate_reference(reference)
        if not isinstance(expected_reference_sha256, str) or _CHECKSUM.fullmatch(expected_reference_sha256) is None:
            raise _InvalidCargo("external_reference_digest_invalid")
        if expected_reference_sha256 != trusted["reference_sha256"]:
            raise _InvalidCargo("external_reference_digest_mismatch")
        output["reference_status"] = "HASH_MATCHED_AUTHORITY_UNVERIFIED"
        try:
            canonical_root = root.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise _UnknownCargo("project_root_unavailable") from exc
        if not root.is_absolute() or root != canonical_root or root.is_symlink():
            raise _InvalidCargo("project_root_not_canonical")
        root = canonical_root
        _reject_external_cargo_configuration(root, env)
        manifest, manifest_evidence = _read_toml(root, trusted["manifest_path"])
        lock, lock_evidence = _read_toml(root, trusted["lock_path"])
        config, config_evidence = _read_toml(root, trusted["config_path"])
        actual_digests = {
            "manifest_sha256": manifest_evidence["sha256"],
            "lock_sha256": lock_evidence["sha256"],
            "config_sha256": config_evidence["sha256"],
        }
        expected_digests = {key: trusted[key] for key in actual_digests}
        if actual_digests != expected_digests:
            raise _InvalidCargo("cargo_metadata_reference_mismatch")
        root_package = _parse_manifest(manifest)
        locked_packages = _parse_lock(lock, root_package)
        vendor_path = _parse_vendor_config(config)
        if vendor_path != trusted["vendor_path"] or locked_packages != trusted["packages"]:
            raise _InvalidCargo("cargo_lock_or_vendor_reference_mismatch")
        output["metadata_status"] = "MATCHED"
        checksum_metadata_bytes = sum(int(item["size_bytes"]) for item in (manifest_evidence, lock_evidence, config_evidence))
        expected_files, checksum_paths, _ = _read_vendor_checksums(
            root, vendor_path, locked_packages, checksum_metadata_bytes,
        )
        remaining_files = expected_files
        observed_package_directories: set[str] = set()
        checksum_mismatch = False
        unlisted_file = False

        def capture_entry(entry: InventoryReferenceEntry) -> None:
            if entry.kind == "directory" and "/" not in entry.path:
                observed_package_directories.add(entry.path)

        def verify_file(path: str, digest: str) -> None:
            nonlocal checksum_mismatch, unlisted_file
            if file_digest_sink is not None:
                try:
                    file_digest_sink(path, digest)
                except Exception as exc:
                    raise _UnknownCargo("cargo_file_digest_sink_failed") from exc
            if path in checksum_paths:
                return
            expected = remaining_files.pop(path, None)
            if expected is None:
                unlisted_file = True
            elif expected != digest:
                checksum_mismatch = True

        inventory = inventory_content_tree(
            root / PurePosixPath(vendor_path),
            root_reference=vendor_path,
            limits=limits,
            expected_entries=expected_entries,
            expected_reference_sha256=trusted["vendor_manifest_sha256"],
            expected_root_sha256=trusted["vendor_root_sha256"],
            entry_sink=capture_entry,
            file_digest_sink=verify_file,
        )
        output["vendor_inventory"] = inventory
        if inventory["status"] != "COMPLETE":
            output["status"] = inventory["status"]
            output["diagnostics"].append("vendor_inventory_not_complete")
            return output
        if inventory["reference"].get("status") != "HASH_MATCHED" or inventory["comparison"].get("status") != "MATCH":
            output["status"] = "INCOMPLETE" if inventory["comparison"].get("status") == "DIFFERENT" else "UNKNOWN"
            output["reference_status"] = "TREE_REFERENCE_MISMATCH" if output["status"] == "INCOMPLETE" else "TREE_REFERENCE_UNVERIFIED"
            output["diagnostics"].append("vendor_tree_reference_not_matched")
            return output
        package_directories = {f"{item['name']}-{item['version']}" for item in locked_packages}
        if observed_package_directories != package_directories:
            raise _InvalidCargo("vendor_package_directory_set_mismatch")
        if unlisted_file:
            raise _InvalidCargo("vendor_file_not_covered_by_checksum")
        if checksum_mismatch:
            raise _InvalidCargo("vendor_file_checksum_mismatch")
        if remaining_files:
            raise _InvalidCargo("vendor_checksum_file_missing")
        output["package_status"] = "MATCHED"
        output["checksum_coverage"] = "MATCHED_TO_SCANNED_BYTES"
        output["status"] = "COMPLETE"
        output["trust"].update({
            "coverage": "REFERENCE_TREE_MATCHED",
            "compatibility": "NARROW_STATIC_SUBSET_MATCHED",
            "reference_authority": "EXTERNAL_DIGEST_MATCHED_AUTHORITY_UNVERIFIED",
        })
        return output
    except _UnsupportedCargo as exc:
        output["status"] = "UNSUPPORTED"
        output["diagnostics"].append(str(exc))
    except _InvalidCargo as exc:
        output["status"] = "INCOMPLETE"
        output["diagnostics"].append(str(exc))
    except _UnknownCargo as exc:
        output["status"] = "UNKNOWN"
        output["diagnostics"].append(str(exc))
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        output["status"] = "UNKNOWN"
        output["diagnostics"].append(f"cargo_metadata_unavailable:{type(exc).__name__}")
    return output
