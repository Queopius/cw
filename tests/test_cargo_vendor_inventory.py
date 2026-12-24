from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cw.checks.cargo_vendor_inventory as cargo
from cw.core.content_inventory import (
    InventoryLimits,
    InventoryReferenceEntry,
    inventory_content_tree,
    reference_manifest_sha256,
)


class CargoVendorInventoryTests(unittest.TestCase):
    package_checksum = "a" * 64
    registry = "registry+https://github.com/rust-lang/crates.io-index"

    def setUp(self) -> None:
        if (
            os.open not in os.supports_dir_fd
            or os.stat not in os.supports_dir_fd
            or os.scandir not in os.supports_fd
            or not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"))
        ):
            self.skipTest("platform lacks the generic inventory's descriptor-relative no-follow walk")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "project"
        self.root.mkdir()
        (self.root / ".cargo").mkdir()
        (self.root / ".cargo/config.toml").write_text(
            '[source.crates-io]\nreplace-with = "vendored-sources"\n'
            '[source.vendored-sources]\ndirectory = "vendor"\n', encoding="utf-8",
        )
        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\nversion = "1.0.0"\nedition = "2021"\n'
            '[dependencies]\nserde = "1.0"\n', encoding="utf-8",
        )
        (self.root / "Cargo.lock").write_text(
            'version = 4\n\n[[package]]\nname = "fixture"\nversion = "1.0.0"\n'
            'dependencies = ["serde 1.0.0 (registry+https://github.com/rust-lang/crates.io-index)"]\n\n'
            '[[package]]\nname = "serde"\nversion = "1.0.0"\n'
            f'source = "{self.registry}"\nchecksum = "{self.package_checksum}"\n', encoding="utf-8",
        )
        package = self.root / "vendor/serde-1.0.0"
        (package / "src").mkdir(parents=True)
        (package / "src/lib.rs").write_bytes(b"pub fn fixture() {}\n")
        file_digest = hashlib.sha256((package / "src/lib.rs").read_bytes()).hexdigest()
        (package / ".cargo-checksum.json").write_text(
            json.dumps({"package": self.package_checksum, "files": {"src/lib.rs": file_digest}}, sort_keys=True),
            encoding="utf-8",
        )
        self.environment = {"CARGO_HOME": str(self.base / "cargo-home")}

    def prepare_reference(self) -> tuple[dict[str, object], list[InventoryReferenceEntry]]:
        vendor_root = self.root / "vendor"
        entries: list[InventoryReferenceEntry] = []
        inventory = inventory_content_tree(vendor_root, root_reference="vendor", entry_sink=entries.append)
        self.assertEqual("COMPLETE", inventory["status"])
        metadata = {
            "Cargo.toml": "manifest_sha256",
            "Cargo.lock": "lock_sha256",
            ".cargo/config.toml": "config_sha256",
        }
        reference: dict[str, object] = {
            "schema": cargo.CARGO_REFERENCE_SCHEMA,
            "reference_id": "synthetic-fixture-authorized-outside-project",
            "manifest_path": "Cargo.toml",
            "manifest_sha256": "",
            "lock_path": "Cargo.lock",
            "lock_sha256": "",
            "config_path": ".cargo/config.toml",
            "config_sha256": "",
            "vendor_path": "vendor",
            "vendor_root_sha256": inventory["root"]["sha256"],
            "vendor_manifest_sha256": reference_manifest_sha256(
                entries, root_sha256=str(inventory["root"]["sha256"]),
            ),
            "packages": [{
                "name": "serde", "version": "1.0.0", "source": self.registry,
                "checksum": self.package_checksum,
            }],
        }
        for path, field in metadata.items():
            reference[field] = hashlib.sha256((self.root / path).read_bytes()).hexdigest()
        reference["reference_sha256"] = cargo.cargo_reference_sha256(reference)
        return reference, entries

    def verify(self, reference: dict[str, object] | None = None, entries: list[InventoryReferenceEntry] | None = None, **kwargs: object) -> dict[str, object]:
        if reference is None or entries is None:
            reference, entries = self.prepare_reference()
        return cargo.verify_cargo_vendor_snapshot(
            self.root,
            reference=reference,
            expected_reference_sha256=str(reference["reference_sha256"]) if reference else None,
            expected_entries=entries,
            environment=self.environment,
            **kwargs,
        )

    def test_external_reference_exact_tree_matches_without_granting_authority(self) -> None:
        result = self.verify()
        self.assertEqual("COMPLETE", result["status"])
        self.assertEqual("HASH_MATCHED_AUTHORITY_UNVERIFIED", result["reference_status"])
        self.assertEqual("MATCHED_TO_SCANNED_BYTES", result["checksum_coverage"])
        self.assertEqual("none", result["trust"]["authority_effect"])
        self.assertEqual("NOT_ASSESSED", result["trust"]["authenticity"])
        self.assertEqual("NOT_ASSESSED", result["trust"]["provenance"])
        self.assertEqual("UNKNOWN", result["trust"]["offline_closure"])

    def test_tauri_library_and_version_features_manifest_matches_exact_vendor(self) -> None:
        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\nversion = "1.0.0"\n'
            'description = "Tauri manifest fixture"\nauthors = ["CW Test"]\nedition = "2021"\n\n'
            '[lib]\nname = "fixture_lib"\ncrate-type = ["staticlib", "cdylib", "rlib"]\n\n'
            '[build-dependencies]\nserde = { version = "1.0", features = [] }\n\n'
            '[dependencies]\nserde = { version = "1.0", features = ["derive"] }\n\n'
            '[dev-dependencies]\nserde = { version = "1.0", features = ["test"] }\n',
            encoding="utf-8",
        )

        result = self.verify()

        self.assertEqual("COMPLETE", result["status"])
        self.assertEqual("MATCHED", result["metadata_status"])
        self.assertEqual("MATCHED_TO_SCANNED_BYTES", result["checksum_coverage"])

    def test_cargo_generated_vendor_checksum_comment_is_supported(self) -> None:
        checksum_path = self.root / "vendor/serde-1.0.0/.cargo-checksum.json"
        checksum = json.loads(checksum_path.read_text(encoding="utf-8"))
        checksum["$comment"] = cargo._CARGO_VENDOR_COMMENT
        checksum_path.write_text(json.dumps(checksum, sort_keys=True), encoding="utf-8")

        result = self.verify()

        self.assertEqual("COMPLETE", result["status"])
        self.assertEqual("MATCHED_TO_SCANNED_BYTES", result["checksum_coverage"])

    def test_vendor_checksum_comment_and_extra_fields_remain_strict(self) -> None:
        checksum_path = self.root / "vendor/serde-1.0.0/.cargo-checksum.json"
        original = json.loads(checksum_path.read_text(encoding="utf-8"))
        for field, value in (("$comment", "unrecognized comment"), ("generated_by", "cargo")):
            with self.subTest(field=field):
                checksum = {**original, field: value}
                checksum_path.write_text(json.dumps(checksum), encoding="utf-8")
                result = self.verify()
                self.assertEqual("INCOMPLETE", result["status"])
                self.assertIn("vendor_checksum_package_or_shape_mismatch", result["diagnostics"])

    def test_tauri_manifest_extension_rejects_unmodeled_fields_and_dependency_sources(self) -> None:
        unsupported_manifests = (
            '[package]\nname = "fixture"\nversion = "1.0.0"\n'
            '[lib]\npath = "src/lib.rs"\n',
            '[package]\nname = "fixture"\nversion = "1.0.0"\n'
            '[dependencies]\nserde = { version = "1.0", path = "../serde" }\n',
            '[package]\nname = "fixture"\nversion = "1.0.0"\n'
            '[dependencies]\nserde = { version = "1.0", features = [{ name = "derive" }] }\n',
        )
        for manifest in unsupported_manifests:
            with self.subTest(manifest=manifest):
                (self.root / "Cargo.toml").write_text(manifest, encoding="utf-8")
                reference, entries = self.prepare_reference()
                result = self.verify(reference, entries)
                self.assertEqual("UNSUPPORTED", result["status"])

    def test_dependency_version_string_remains_supported(self) -> None:
        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\nversion = "1.0.0"\n'
            '[dependencies]\nserde = "^1.0"\n', encoding="utf-8",
        )

        result = self.verify()

        self.assertEqual("COMPLETE", result["status"])

    def test_nested_manifest_and_lock_are_supported_when_explicit_and_co_located(self) -> None:
        nested = self.root / "src-tauri"
        nested.mkdir()
        (nested / "Cargo.toml").write_bytes((self.root / "Cargo.toml").read_bytes())
        (nested / "Cargo.lock").write_bytes((self.root / "Cargo.lock").read_bytes())
        reference, entries = self.prepare_reference()
        reference["manifest_path"] = "src-tauri/Cargo.toml"
        reference["manifest_sha256"] = hashlib.sha256((nested / "Cargo.toml").read_bytes()).hexdigest()
        reference["lock_path"] = "src-tauri/Cargo.lock"
        reference["lock_sha256"] = hashlib.sha256((nested / "Cargo.lock").read_bytes()).hexdigest()
        reference["reference_sha256"] = cargo.cargo_reference_sha256(reference)

        result = self.verify(reference, entries)

        self.assertEqual("COMPLETE", result["status"])
        self.assertEqual("MATCHED", result["metadata_status"])

    def test_nested_manifest_and_lock_must_share_an_explicit_project_directory(self) -> None:
        nested = self.root / "src-tauri"
        nested.mkdir()
        (nested / "Cargo.toml").write_bytes((self.root / "Cargo.toml").read_bytes())
        (nested / "Cargo.lock").write_bytes((self.root / "Cargo.lock").read_bytes())
        reference, entries = self.prepare_reference()
        reference["manifest_path"] = "src-tauri/Cargo.toml"
        reference["manifest_sha256"] = hashlib.sha256((nested / "Cargo.toml").read_bytes()).hexdigest()
        reference["lock_path"] = "Cargo.lock"

        result = self.verify(reference, entries)

        self.assertEqual("UNSUPPORTED", result["status"])
        self.assertIn("cargo_manifest_lock_location_unsupported", result["diagnostics"])

    def test_nested_manifest_path_traversal_is_rejected(self) -> None:
        reference, entries = self.prepare_reference()
        reference["manifest_path"] = "src-tauri/../Cargo.toml"

        result = self.verify(reference, entries)

        self.assertEqual("INCOMPLETE", result["status"])
        self.assertIn("cargo_path_invalid", result["diagnostics"])

    def test_reference_is_snapshotted_before_later_processing(self) -> None:
        reference, entries = self.prepare_reference()
        parse_manifest = cargo._parse_manifest

        def mutate_after_reference_validation(manifest: dict[str, object]) -> tuple[str, str]:
            reference["vendor_path"] = "attacker-controlled"
            reference["packages"][0]["checksum"] = "b" * 64
            return parse_manifest(manifest)

        with patch.object(cargo, "_parse_manifest", side_effect=mutate_after_reference_validation):
            result = self.verify(reference, entries)
        self.assertEqual("COMPLETE", result["status"])
        self.assertEqual("attacker-controlled", reference["vendor_path"])

    def test_reference_input_is_bounded_before_canonical_serialization(self) -> None:
        reference, _entries = self.prepare_reference()
        reference["packages"][0]["name"] = "x" * (1024 * 1024)
        with self.assertRaisesRegex(ValueError, "cargo_reference_package_invalid"):
            cargo.cargo_reference_sha256(reference)
        reference, _entries = self.prepare_reference()
        reference["packages"] = [reference["packages"][0]] * (cargo._MAX_LOCK_PACKAGES + 1)
        with self.assertRaisesRegex(ValueError, "cargo_reference_package_list_invalid"):
            cargo.cargo_reference_sha256(reference)

    def test_modified_added_and_missing_vendor_content_mismatch_reference(self) -> None:
        for mutation in ("modified", "added", "missing"):
            with self.subTest(mutation=mutation):
                reference, entries = self.prepare_reference()
                package = self.root / "vendor/serde-1.0.0"
                if mutation == "modified":
                    (package / "src/lib.rs").write_bytes(b"changed")
                elif mutation == "added":
                    (package / "extra.txt").write_text("extra", encoding="utf-8")
                else:
                    (package / "src/lib.rs").unlink()
                result = self.verify(reference, entries)
                self.assertEqual("INCOMPLETE", result["status"])
                self.assertEqual("TREE_REFERENCE_MISMATCH", result["reference_status"])

    def test_locally_changed_content_and_checksum_still_mismatch_external_reference(self) -> None:
        reference, entries = self.prepare_reference()
        package = self.root / "vendor/serde-1.0.0"
        changed = b"coordinated local rewrite"
        (package / "src/lib.rs").write_bytes(changed)
        (package / ".cargo-checksum.json").write_text(json.dumps({
            "package": self.package_checksum,
            "files": {"src/lib.rs": hashlib.sha256(changed).hexdigest()},
        }), encoding="utf-8")
        result = self.verify(reference, entries)
        self.assertEqual("INCOMPLETE", result["status"])

    def test_external_hash_mismatch_and_absent_reference_fail_closed(self) -> None:
        reference, entries = self.prepare_reference()
        result = cargo.verify_cargo_vendor_snapshot(
            self.root, reference=reference, expected_reference_sha256="0" * 64,
            expected_entries=entries, environment=self.environment,
        )
        self.assertEqual("INCOMPLETE", result["status"])
        missing = cargo.verify_cargo_vendor_snapshot(
            self.root, reference=None, expected_reference_sha256=None,
            expected_entries=None, environment=self.environment,
        )
        self.assertEqual("UNKNOWN", missing["status"])

    def test_unsupported_lock_sources_workspaces_features_and_environment_are_rejected(self) -> None:
        (self.root / "Cargo.toml").write_text(
            '[workspace]\nmembers = ["crates/*"]\n', encoding="utf-8",
        )
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("UNSUPPORTED", result["status"])

        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\nversion = "1.0.0"\n'
            '[patch.crates-io]\nserde = { path = "../serde" }\n', encoding="utf-8",
        )
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("UNSUPPORTED", result["status"])

        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\nversion = "1.0.0"\nfeatures = { default = [] }\n',
            encoding="utf-8",
        )
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("UNSUPPORTED", result["status"])

        reference, entries = self.prepare_reference()
        result = cargo.verify_cargo_vendor_snapshot(
            self.root, reference=reference, expected_reference_sha256=str(reference["reference_sha256"]),
            expected_entries=entries, environment={**self.environment, "CARGO_NET_OFFLINE": "true"},
        )
        self.assertEqual("UNSUPPORTED", result["status"])

    def test_checksum_coverage_detects_unlisted_file_even_with_new_synthetic_reference(self) -> None:
        package = self.root / "vendor/serde-1.0.0"
        (package / "unlisted.rs").write_text("not in package checksum map", encoding="utf-8")
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertIn("vendor_file_not_covered_by_checksum", result["diagnostics"])

    def test_checksum_content_mismatch_and_bad_path_are_rejected(self) -> None:
        package = self.root / "vendor/serde-1.0.0"
        (package / ".cargo-checksum.json").write_text(json.dumps({
            "package": self.package_checksum, "files": {"src/lib.rs": "0" * 64},
        }), encoding="utf-8")
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertIn("vendor_file_checksum_mismatch", result["diagnostics"])

        (package / ".cargo-checksum.json").write_text(json.dumps({
            "package": self.package_checksum, "files": {"../outside": "0" * 64},
        }), encoding="utf-8")
        result = self.verify()
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertIn("cargo_path_invalid", result["diagnostics"])

    def test_deeply_nested_checksum_json_returns_structured_invalid_result(self) -> None:
        package = self.root / "vendor/serde-1.0.0"
        (package / ".cargo-checksum.json").write_text("[" * 2_000 + "0" + "]" * 2_000, encoding="ascii")
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertTrue(
            {"vendor_checksum_json_invalid", "vendor_checksum_package_or_shape_mismatch"}
            & set(result["diagnostics"])
        )

    def test_toml_parser_recursion_returns_structured_invalid_result(self) -> None:
        reference, entries = self.prepare_reference()
        with patch.object(cargo.tomllib, "loads", side_effect=RecursionError("fixture depth")):
            result = self.verify(reference, entries)
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertIn("cargo_toml_invalid", result["diagnostics"])

    def test_resource_limits_and_missing_toml_parser_do_not_pass(self) -> None:
        reference, entries = self.prepare_reference()
        limited = self.verify(reference, entries, limits=InventoryLimits(max_entries=1, max_directory_entries=1))
        self.assertEqual("INCOMPLETE", limited["status"])
        with patch.object(cargo, "tomllib", None):
            unavailable = self.verify(reference, entries)
        self.assertEqual("UNKNOWN", unavailable["status"])

    def test_ambiguous_external_configuration_is_unsupported(self) -> None:
        external_home = self.base / "external-cargo-home"
        external_home.mkdir()
        (external_home / "config.toml").write_text("[net]\noffline = true\n", encoding="utf-8")
        reference, entries = self.prepare_reference()
        result = cargo.verify_cargo_vendor_snapshot(
            self.root, reference=reference, expected_reference_sha256=str(reference["reference_sha256"]),
            expected_entries=entries, environment={"CARGO_HOME": str(external_home)},
        )
        self.assertEqual("UNSUPPORTED", result["status"])

    def test_configuration_symlink_loop_is_reported_without_escaping(self) -> None:
        reference, entries = self.prepare_reference()
        config = self.root / ".cargo/config.toml"
        config.unlink()
        try:
            config.symlink_to(config)
        except (NotImplementedError, OSError):
            self.skipTest("file symlink unavailable")
        result = self.verify(reference, entries)
        self.assertEqual("UNSUPPORTED", result["status"])
        self.assertIn("cargo_configuration_symlink_unsupported", result["diagnostics"])

    def test_unresolvable_cargo_home_is_unknown_not_an_uncaught_error(self) -> None:
        reference, entries = self.prepare_reference()
        with patch.object(cargo.Path, "expanduser", side_effect=RuntimeError("home unavailable")):
            result = cargo.verify_cargo_vendor_snapshot(
                self.root, reference=reference, expected_reference_sha256=str(reference["reference_sha256"]),
                expected_entries=entries, environment={"CARGO_HOME": "~unavailable/.cargo"},
            )
        self.assertEqual("UNKNOWN", result["status"])
        self.assertIn("cargo_home_resolution_unknown", result["diagnostics"])

    def test_checksum_reader_caps_each_file_to_remaining_aggregate_budget(self) -> None:
        package = [{
            "name": "serde", "version": "1.0.0", "source": self.registry,
            "checksum": self.package_checksum,
        }]
        with (
            patch.object(cargo, "read_content_metadata", return_value={
                "status": "UNKNOWN", "diagnostic_code": "fixture_stop",
            }) as reader,
            self.assertRaises(cargo._UnknownCargo),
        ):
            cargo._read_vendor_checksums(
                self.root, "vendor", package,
                cargo._MAX_CARGO_METADATA_TOTAL_BYTES - 7,
            )
        self.assertEqual(7, reader.call_args.kwargs["max_bytes"])

    def test_git_source_and_unsupported_lock_version_are_rejected(self) -> None:
        lock_path = self.root / "Cargo.lock"
        lock_path.write_text(
            'version = 4\n\n[[package]]\nname = "fixture"\nversion = "1.0.0"\n\n'
            '[[package]]\nname = "serde"\nversion = "1.0.0"\n'
            'source = "git+https://example.invalid/serde"\n', encoding="utf-8",
        )
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("UNSUPPORTED", result["status"])

        lock_path.write_text("version = 3\n", encoding="utf-8")
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("UNSUPPORTED", result["status"])

    def test_malformed_semver_and_dependency_requirements_do_not_match_subset(self) -> None:
        self.assertFalse(cargo._valid_semver("1.2.3-01"))
        self.assertFalse(cargo._valid_version_requirement("not-a-version"))
        self.assertFalse(cargo._valid_version_requirement("1.*.2"))
        self.assertFalse(cargo._valid_version_requirement("١.2.3"))
        self.assertTrue(cargo._valid_version_requirement("^1.2.3, < 2"))
        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\nversion = "1.0.0"\n'
            '[dependencies]\nserde = "1.2.3-01"\n', encoding="utf-8",
        )
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("UNSUPPORTED", result["status"])

        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\nversion = "1.0.0"\n'
            '[dependencies]\n"invalid key" = "1.0.0"\n', encoding="utf-8",
        )
        reference, entries = self.prepare_reference()
        result = self.verify(reference, entries)
        self.assertEqual("UNSUPPORTED", result["status"])

    def test_missing_tree_reference_entries_cannot_produce_complete(self) -> None:
        reference, _entries = self.prepare_reference()
        result = cargo.verify_cargo_vendor_snapshot(
            self.root, reference=reference, expected_reference_sha256=str(reference["reference_sha256"]),
            expected_entries=None, environment=self.environment,
        )
        self.assertNotEqual("COMPLETE", result["status"])
        self.assertEqual("TREE_REFERENCE_UNVERIFIED", result["reference_status"])

    def test_noncanonical_project_root_is_rejected(self) -> None:
        reference, entries = self.prepare_reference()
        alias = self.base / "project-alias"
        try:
            alias.symlink_to(self.root, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("directory symlink unavailable")
        result = cargo.verify_cargo_vendor_snapshot(
            alias, reference=reference, expected_reference_sha256=str(reference["reference_sha256"]),
            expected_entries=entries, environment=self.environment,
        )
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertIn("project_root_not_canonical", result["diagnostics"])


if __name__ == "__main__":
    unittest.main()
