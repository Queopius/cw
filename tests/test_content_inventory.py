from __future__ import annotations

import errno
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cw.core.content_inventory as inventory
from cw.core.content_inventory import (
    InventoryLimits,
    InventoryReferenceEntry,
    inventory_content_tree,
    read_content_metadata,
    reference_manifest_sha256,
)


class ContentInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.safe_walk = (
            os.open in os.supports_dir_fd
            and os.stat in os.supports_dir_fd
            and os.scandir in os.supports_fd
            and all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"))
        )

    def tree(self, name: str = "tree") -> Path:
        root = self.base / name
        root.mkdir()
        return root

    def reference(self, root: Path) -> tuple[list[InventoryReferenceEntry], dict[str, object], str]:
        records: list[InventoryReferenceEntry] = []
        evidence = inventory_content_tree(root, root_reference="fixture", entry_sink=records.append)
        self.assertEqual("COMPLETE", evidence["status"])
        root_hash = str(evidence["root"]["sha256"])
        return records, evidence, reference_manifest_sha256(records, root_sha256=root_hash)

    def require_safe_walk(self) -> None:
        if not self.safe_walk:
            self.skipTest("platform lacks descriptor-relative no-follow walk primitives")

    def test_inventory_is_deterministic_and_emits_postorder_reference(self) -> None:
        self.require_safe_walk()
        left = self.tree("left")
        right = self.tree("right")
        (left / "z.txt").write_bytes(b"z")
        (left / "a-dir").mkdir()
        (left / "a-dir" / "nested.txt").write_bytes(b"n\x00\xff")
        (right / "a-dir").mkdir()
        (right / "a-dir" / "nested.txt").write_bytes(b"n\x00\xff")
        (right / "z.txt").write_bytes(b"z")
        left_records: list[InventoryReferenceEntry] = []
        right_records: list[InventoryReferenceEntry] = []

        left_evidence = inventory_content_tree(left, root_reference="fixture", entry_sink=left_records.append)
        right_evidence = inventory_content_tree(right, root_reference="fixture", entry_sink=right_records.append)

        self.assertEqual("COMPLETE", left_evidence["status"])
        self.assertEqual("COMPLETE", right_evidence["status"])
        self.assertEqual(left_evidence["root"]["sha256"], right_evidence["root"]["sha256"])
        self.assertEqual(left_records, right_records)
        self.assertEqual(["a-dir/nested.txt", "a-dir", "z.txt"], [entry.path for entry in left_records])
        self.assertEqual(3, left_evidence["observed"]["entry_count"])
        self.assertEqual(2, left_evidence["observed"]["file_count"])
        self.assertEqual(1, left_evidence["observed"]["directory_count"])
        self.assertEqual(4, left_evidence["observed"]["bytes_hashed"])
        self.assertNotIn("symlink_count", left_evidence["observed"])
        self.assertNotIn("hardlink_count", left_evidence["observed"])
        self.assertEqual("NOT_ESTABLISHED", left_evidence["stability"]["external_writer_exclusion"])
        self.assertEqual("NOT_ASSESSED", left_evidence["coverage"]["same_device_mounts"])
        self.assertEqual(0, left_evidence["temporary_storage_bytes"])

    def test_reference_comparison_reports_added_missing_and_modified_nodes(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "modified.txt").write_text("old", encoding="utf-8")
        (root / "nested").mkdir()
        (root / "nested" / "removed.txt").write_text("remove", encoding="utf-8")
        expected, baseline, manifest_sha = self.reference(root)
        (root / "modified.txt").write_text("new", encoding="utf-8")
        (root / "nested" / "removed.txt").unlink()
        (root / "nested" / "added.txt").write_text("add", encoding="utf-8")

        actual = inventory_content_tree(
            root,
            root_reference="fixture",
            expected_entries=iter(expected),
            expected_reference_sha256=manifest_sha,
            expected_root_sha256=str(baseline["root"]["sha256"]),
        )
        comparison = actual["comparison"]
        self.assertEqual("COMPLETE", actual["status"])
        self.assertEqual("HASH_MATCHED", actual["reference"]["status"])
        self.assertEqual("DIFFERENT", comparison["status"])
        self.assertEqual(1, comparison["additional_count"])
        self.assertEqual(1, comparison["missing_count"])
        self.assertEqual(2, comparison["modified_count"])
        self.assertEqual("nested/added.txt", comparison["samples"]["additional"][0]["path"])

    def test_reference_manifest_is_framed_ordered_and_bound_to_root(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "ab").write_text("c", encoding="utf-8")
        (root / "a").write_text("bc", encoding="utf-8")
        records, evidence, manifest_sha = self.reference(root)
        self.assertEqual(
            manifest_sha,
            reference_manifest_sha256(iter(records), root_sha256=str(evidence["root"]["sha256"])),
        )
        self.assertNotEqual(manifest_sha, reference_manifest_sha256(records))
        with self.assertRaisesRegex(ValueError, "canonical order"):
            reference_manifest_sha256(list(reversed(records)))
        with self.assertRaisesRegex(ValueError, "canonical order"):
            reference_manifest_sha256([records[0], records[0]])

    def test_reference_rejects_ambiguous_or_unsafe_paths(self) -> None:
        for bad_path in ("../escape", "/absolute", "a//b", "a/./b", "a/../b", "a\\b", "e\u0301"):
            with self.subTest(path=bad_path):
                entry = InventoryReferenceEntry(bad_path, "file", "0" * 64, 0o644, 0, 1, 1, 0)
                with self.assertRaises(ValueError):
                    reference_manifest_sha256([entry])

    def test_reference_rejects_overlong_entry_and_root_paths_before_encoding(self) -> None:
        entry = InventoryReferenceEntry("a" * 4097, "file", "0" * 64, 0o644, 0, 0, 1, 0)
        with self.assertRaises(ValueError):
            reference_manifest_sha256([entry])

        root = self.tree()
        with self.assertRaises(ValueError):
            inventory_content_tree(root, root_reference="a" * 4097)

    def test_reference_hash_mismatch_does_not_claim_comparison(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "a").write_text("a", encoding="utf-8")
        entries, _, _ = self.reference(root)
        result = inventory_content_tree(
            root, root_reference="fixture", expected_entries=entries, expected_reference_sha256="f" * 64
        )
        self.assertEqual("COMPLETE", result["status"])
        self.assertEqual("HASH_MISMATCHED", result["reference"]["status"])
        self.assertEqual("UNKNOWN", result["comparison"]["status"])
        self.assertIsNone(result["comparison"]["additional_count"])

    def test_missing_root_digest_is_unknown_not_a_mismatch(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "a").write_text("a", encoding="utf-8")
        (root / "b").write_text("b", encoding="utf-8")
        result = inventory_content_tree(
            root,
            root_reference="fixture",
            expected_root_sha256="0" * 64,
            limits=InventoryLimits(max_entries=1, max_directory_entries=1),
        )
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertEqual("UNKNOWN", result["reference"]["status"])
        self.assertEqual("UNKNOWN", result["comparison"]["status"])

    def test_locally_rewritten_reference_is_consistent_but_not_authenticated(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        target = root / "a"
        target.write_text("authorized baseline", encoding="utf-8")
        entries, _, _ = self.reference(root)
        target.write_text("unapproved bytes", encoding="utf-8")
        current: list[InventoryReferenceEntry] = []
        changed = inventory_content_tree(root, root_reference="fixture", entry_sink=current.append)
        local_digest = reference_manifest_sha256(current, root_sha256=str(changed["root"]["sha256"]))
        result = inventory_content_tree(
            root,
            root_reference="fixture",
            expected_entries=current,
            expected_reference_sha256=local_digest,
            expected_root_sha256=str(changed["root"]["sha256"]),
        )
        self.assertEqual("MATCH", result["comparison"]["status"])
        self.assertEqual("NOT_ASSESSED", result["provenance"])
        self.assertEqual("NOT_ASSESSED", result["authenticity"])
        self.assertEqual("none", result["authority_effect"])
        self.assertNotEqual(entries, current)

    def test_invalid_reference_fails_closed(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "a").write_text("a", encoding="utf-8")
        invalid = InventoryReferenceEntry("../bad", "file", "0" * 64, 0o644, 0, 1, 1, 0)
        result = inventory_content_tree(root, root_reference="fixture", expected_entries=[invalid])
        self.assertEqual("COMPLETE", result["status"])
        self.assertEqual("INVALID", result["reference"]["status"])
        self.assertEqual("UNKNOWN", result["comparison"]["status"])

    def test_file_digest_sink_streams_raw_hash_without_changing_evidence(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "a").write_bytes(b"first")
        (root / "nested").mkdir()
        (root / "nested" / "b").write_bytes(b"second")
        observed: list[tuple[str, str]] = []

        result = inventory_content_tree(root, root_reference="fixture", file_digest_sink=lambda path, digest: observed.append((path, digest)))

        self.assertEqual("COMPLETE", result["status"])
        self.assertEqual(
            [("a", hashlib.sha256(b"first").hexdigest()), ("nested/b", hashlib.sha256(b"second").hexdigest())],
            observed,
        )
        self.assertNotIn("file_digest_sink", result)

    def test_file_digest_sink_failure_fails_closed(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "a").write_bytes(b"content")

        def fail(_path: str, _digest: str) -> None:
            raise RuntimeError("fixture recorder failure")

        result = inventory_content_tree(root, root_reference="fixture", file_digest_sink=fail)

        self.assertEqual("UNKNOWN", result["status"])
        self.assertEqual("file_digest_sink_failed", result["errors"]["samples"][0]["code"])

    def test_bounded_metadata_reader_rejects_unsafe_paths_and_links(self) -> None:
        root = self.tree()
        (root / "metadata.toml").write_bytes(b"[package]\nname = 'fixture'\n")
        read = read_content_metadata(root, "metadata.toml", max_bytes=128)
        self.assertEqual("COMPLETE", read["status"])
        self.assertEqual(b"[package]\nname = 'fixture'\n", read["content"])
        self.assertEqual("NOT_ESTABLISHED", read["external_writer_exclusion"])
        with self.assertRaises(ValueError):
            read_content_metadata(root, "../outside")
        with self.assertRaises(ValueError):
            read_content_metadata(root, "metadata.toml", max_bytes=16 * 1024 * 1024 + 1)
        if self.safe_walk:
            (root / "linked.toml").symlink_to(root / "metadata.toml")
            linked = read_content_metadata(root, "linked.toml")
            self.assertNotEqual("COMPLETE", linked["status"])

    def test_symlink_hardlink_and_special_files_are_rejected(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        outside = self.base / "outside"
        outside.write_bytes(b"outside")
        try:
            (root / "link").symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable in test filesystem: {exc}")
        result = inventory_content_tree(root, root_reference="fixture")
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertEqual("symlink_not_permitted", result["errors"]["samples"][0]["code"])
        (root / "link").unlink()
        (root / "hard-a").write_bytes(b"same")
        try:
            os.link(root / "hard-a", root / "hard-b")
        except OSError as exc:
            self.skipTest(f"hard links unavailable in test filesystem: {exc}")
        result = inventory_content_tree(root, root_reference="fixture")
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertEqual("hardlink_not_permitted", result["errors"]["samples"][0]["code"])
        fingerprinted_links = inventory_content_tree(
            root, root_reference="fixture", fingerprint_symlinks=True,
        )
        self.assertEqual("INCOMPLETE", fingerprinted_links["status"])
        self.assertEqual("hardlink_not_permitted", fingerprinted_links["errors"]["samples"][0]["code"])
        (root / "hard-a").unlink()
        (root / "hard-b").unlink()
        if hasattr(os, "mkfifo"):
            os.mkfifo(root / "fifo")
            result = inventory_content_tree(root, root_reference="fixture")
            self.assertEqual("INCOMPLETE", result["status"])
            self.assertEqual("unsupported_file_type", result["errors"]["samples"][0]["code"])

    def test_internal_symlink_fingerprint_is_no_follow_and_detects_replacement(self) -> None:
        self.require_safe_walk()
        if os.readlink not in os.supports_dir_fd:
            self.skipTest("platform lacks descriptor-relative readlink")
        root = self.tree()
        outside = self.base / "outside"
        other = self.base / "other"
        outside.write_text("first target contents", encoding="utf-8")
        other.write_text("second target contents", encoding="utf-8")
        link = root / "link"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable in test filesystem: {exc}")

        rejected = inventory_content_tree(root, root_reference="fixture")
        self.assertEqual("INCOMPLETE", rejected["status"])
        self.assertEqual("symlink_not_permitted", rejected["errors"]["samples"][0]["code"])

        real_open = os.open

        def refuse_target(path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if dir_fd is None and os.fspath(path) in {str(outside), str(other)}:
                raise AssertionError("symlink target was opened")
            if dir_fd is None:
                return real_open(path, flags, mode)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with patch.object(inventory.os, "open", refuse_target), patch.object(
            inventory.os, "supports_dir_fd", inventory.os.supports_dir_fd | {refuse_target}
        ):
            first = inventory_content_tree(root, root_reference="fixture", fingerprint_symlinks=True)
        outside.write_text("changed target contents", encoding="utf-8")
        with patch.object(inventory.os, "open", refuse_target), patch.object(
            inventory.os, "supports_dir_fd", inventory.os.supports_dir_fd | {refuse_target}
        ):
            same_link = inventory_content_tree(root, root_reference="fixture", fingerprint_symlinks=True)

        self.assertEqual("COMPLETE", first["status"])
        self.assertEqual("TARGET_HASHED_NOFOLLOW", first["coverage"]["symlinks"])
        self.assertEqual(1, first["observed"]["symlink_count"])
        self.assertNotIn("hardlink_count", first["observed"])
        self.assertEqual(first["root"]["sha256"], same_link["root"]["sha256"])

        link.unlink()
        link.symlink_to(other)
        retargeted = inventory_content_tree(root, root_reference="fixture", fingerprint_symlinks=True)
        self.assertEqual("COMPLETE", retargeted["status"])
        self.assertNotEqual(first["root"]["sha256"], retargeted["root"]["sha256"])

        real_readlink = os.readlink

        def replace_after_read(path: object, *, dir_fd: int | None = None) -> str:
            target = real_readlink(path, dir_fd=dir_fd)
            if path == "link":
                link.unlink()
                link.symlink_to(outside)
            return target

        with patch.object(inventory.os, "readlink", replace_after_read), patch.object(
            inventory.os, "supports_dir_fd", inventory.os.supports_dir_fd | {replace_after_read}
        ):
            changed_during_read = inventory_content_tree(
                root, root_reference="fixture", fingerprint_symlinks=True,
            )
        self.assertEqual("INCOMPLETE", changed_during_read["status"])
        self.assertEqual(
            "symlink_changed_during_read",
            changed_during_read["errors"]["samples"][0]["code"],
        )

    def test_link_fingerprinting_cannot_emit_governed_reference(self) -> None:
        root = self.tree()
        for option in ("fingerprint_symlinks", "fingerprint_hardlinks"):
            for comparison in (
                {"entry_sink": lambda _entry: None},
                {"expected_root_sha256": "0" * 64},
                {"expected_reference_sha256": "0" * 64},
            ):
                with self.subTest(option=option, comparison=tuple(comparison)), self.assertRaises(ValueError):
                    inventory_content_tree(
                        root, root_reference="fixture", **{option: True}, **comparison,
                    )

    def test_internal_hardlink_fingerprint_binds_content_and_link_count(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        first_path = root / "first"
        second_path = root / "second"
        first_path.write_text("shared bytes", encoding="utf-8")
        try:
            os.link(first_path, second_path)
        except OSError as exc:
            self.skipTest(f"hard links unavailable in test filesystem: {exc}")

        rejected = inventory_content_tree(root, root_reference="fixture")
        self.assertEqual("INCOMPLETE", rejected["status"])
        self.assertEqual("hardlink_not_permitted", rejected["errors"]["samples"][0]["code"])

        first = inventory_content_tree(root, root_reference="fixture", fingerprint_hardlinks=True)
        self.assertEqual("COMPLETE", first["status"])
        self.assertEqual("CONTENT_HASHED_WITH_LINK_COUNT", first["coverage"]["hardlinks"])
        self.assertEqual(2, first["observed"]["hardlink_count"])
        self.assertNotIn("symlink_count", first["observed"])
        first_path.write_text("changed shared bytes", encoding="utf-8")
        changed = inventory_content_tree(root, root_reference="fixture", fingerprint_hardlinks=True)
        self.assertEqual("COMPLETE", changed["status"])
        self.assertNotEqual(first["root"]["sha256"], changed["root"]["sha256"])

    def test_root_symlink_is_rejected(self) -> None:
        self.require_safe_walk()
        target = self.tree("target")
        link = self.base / "link"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory symlinks unavailable in test filesystem: {exc}")
        result = inventory_content_tree(link, root_reference="fixture")
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertEqual("root_not_canonical", result["errors"]["samples"][0]["code"])

    def test_file_open_access_error_is_unknown(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "secret").write_text("content", encoding="utf-8")
        real_open = os.open

        def deny_secret(path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == "secret" and dir_fd is not None:
                raise PermissionError(errno.EACCES, "fixture access denied")
            if dir_fd is None:
                return real_open(path, flags, mode)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with patch.object(inventory.os, "open", deny_secret), patch.object(
            inventory.os, "supports_dir_fd", inventory.os.supports_dir_fd | {deny_secret}
        ):
            result = inventory_content_tree(root, root_reference="fixture", expected_entries=[])
        self.assertEqual("UNKNOWN", result["status"])
        self.assertEqual("UNKNOWN", result["comparison"]["status"])
        self.assertEqual("file_open_failed", result["errors"]["samples"][0]["code"])

    def test_entry_stat_access_error_is_unknown(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "secret").write_text("content", encoding="utf-8")
        real_stat = os.stat

        def deny_stat(
            path: object, *, dir_fd: int | None = None, follow_symlinks: bool = True
        ) -> os.stat_result:
            if path == "secret" and dir_fd is not None:
                raise PermissionError(errno.EACCES, "fixture access denied")
            if dir_fd is None:
                return real_stat(path, follow_symlinks=follow_symlinks)
            return real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

        with patch.object(inventory.os, "stat", deny_stat), patch.object(
            inventory.os, "supports_dir_fd", inventory.os.supports_dir_fd | {deny_stat}
        ):
            result = inventory_content_tree(root, root_reference="fixture")
        self.assertEqual("UNKNOWN", result["status"])
        self.assertEqual("entry_stat_failed", result["errors"]["samples"][0]["code"])

    def test_file_open_missing_entry_is_known_namespace_race(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "gone").write_text("content", encoding="utf-8")
        real_open = os.open

        def remove_before_open(path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == "gone" and dir_fd is not None:
                raise FileNotFoundError(errno.ENOENT, "fixture entry disappeared")
            if dir_fd is None:
                return real_open(path, flags, mode)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with patch.object(inventory.os, "open", remove_before_open), patch.object(
            inventory.os, "supports_dir_fd", inventory.os.supports_dir_fd | {remove_before_open}
        ):
            result = inventory_content_tree(root, root_reference="fixture")
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertEqual("file_open_failed", result["errors"]["samples"][0]["code"])

    def test_directory_open_access_error_is_unknown(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "nested").mkdir()
        real_open = os.open

        def deny_directory(path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            if path == "nested" and dir_fd is not None:
                raise PermissionError(errno.EACCES, "fixture access denied")
            if dir_fd is None:
                return real_open(path, flags, mode)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with patch.object(inventory.os, "open", deny_directory), patch.object(
            inventory.os, "supports_dir_fd", inventory.os.supports_dir_fd | {deny_directory}
        ):
            result = inventory_content_tree(root, root_reference="fixture")
        self.assertEqual("UNKNOWN", result["status"])
        self.assertEqual("directory_open_failed", result["errors"]["samples"][0]["code"])

    def test_operational_limits_fail_closed(self) -> None:
        self.require_safe_walk()
        cases = (
            (InventoryLimits(max_entries=4, max_directory_entries=4), "entry_limit"),
            (InventoryLimits(max_depth=1), "depth_limit"),
            (InventoryLimits(max_file_bytes=2), "file_size_limit"),
            (InventoryLimits(max_total_bytes=2), "total_byte_limit"),
            (InventoryLimits(max_directory_entries=1), "directory_entry_limit"),
            (InventoryLimits(max_pending_name_weight_bytes=256), "pending_name_budget"),
        )
        for index, (limits, expected_code) in enumerate(cases):
            with self.subTest(limit=expected_code):
                root = self.tree(f"limit-{index}")
                (root / "a").write_bytes(b"123")
                (root / "b").write_bytes(b"x")
                (root / "deep").mkdir()
                (root / "deep" / "inner").mkdir()
                (root / "deep" / "inner" / "child").write_bytes(b"x")
                result = inventory_content_tree(root, root_reference="fixture", limits=limits)
                self.assertEqual("INCOMPLETE", result["status"])
                self.assertFalse(result["complete"])
                self.assertEqual(expected_code, result["errors"]["samples"][0]["code"])

    def test_difference_samples_are_bounded(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        entries: list[InventoryReferenceEntry] = []
        baseline = inventory_content_tree(root, root_reference="fixture", entry_sink=entries.append)
        self.assertEqual("COMPLETE", baseline["status"])
        (root / "a").write_text("a", encoding="utf-8")
        (root / "b").write_text("b", encoding="utf-8")
        result = inventory_content_tree(
            root, root_reference="fixture", expected_entries=entries,
            limits=InventoryLimits(max_difference_samples=1),
        )
        self.assertEqual("DIFFERENT", result["comparison"]["status"])
        self.assertEqual(2, result["comparison"]["additional_count"])
        self.assertEqual(1, len(result["comparison"]["samples"]["additional"]))

    def test_file_growth_during_read_is_limited_to_one_detection_byte(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        target = root / "large.bin"
        target.write_bytes(b"a" * 90_000)
        real_read = os.read
        changed = False

        def mutating_read(fd: int, size: int) -> bytes:
            nonlocal changed
            data = real_read(fd, size)
            if data and not changed:
                changed = True
                target.write_bytes(b"b" * 300_000)
            return data

        with patch.object(inventory.os, "read", mutating_read):
            result = inventory_content_tree(
                root, root_reference="fixture", limits=InventoryLimits(max_file_bytes=100_000)
            )
        self.assertTrue(changed)
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertEqual("file_size_limit", result["errors"]["samples"][0]["code"])
        self.assertLessEqual(result["observed"]["bytes_read"], 100_001)

    def test_regular_to_fifo_race_is_opened_nonblocking_and_rejected(self) -> None:
        self.require_safe_walk()
        if not hasattr(os, "mkfifo") or not hasattr(os, "O_NONBLOCK"):
            self.skipTest("FIFO race test requires POSIX nonblocking open")
        root = self.tree()
        target = root / "target"
        target.write_text("regular", encoding="utf-8")
        real_open = os.open
        replaced = False

        def replace_before_open(path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
            nonlocal replaced
            if path == "target" and dir_fd is not None:
                self.assertTrue(flags & os.O_NONBLOCK, "file opens must not block on a type-swap race")
                target.unlink()
                os.mkfifo(target)
                replaced = True
            if dir_fd is None:
                return real_open(path, flags, mode)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        with patch.object(inventory.os, "open", replace_before_open), patch.object(
            inventory.os, "supports_dir_fd", inventory.os.supports_dir_fd | {replace_before_open}
        ):
            result = inventory_content_tree(root, root_reference="fixture")
        self.assertTrue(replaced)
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertEqual("file_identity_changed", result["errors"]["samples"][0]["code"])

    def test_directory_mutation_after_child_hash_is_detected(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        target = root / "a.bin"
        target.write_bytes(b"a" * 200_000)
        real_read = os.read
        changed = False

        def mutating_read(fd: int, size: int) -> bytes:
            nonlocal changed
            data = real_read(fd, size)
            if data and not changed:
                changed = True
                (root / "late.txt").write_text("late", encoding="utf-8")
                parent_stat = root.stat()
                os.utime(root, ns=(parent_stat.st_atime_ns, parent_stat.st_mtime_ns + 2_000_000_000))
            return data

        with patch.object(inventory.os, "read", mutating_read):
            result = inventory_content_tree(root, root_reference="fixture")
        self.assertTrue(changed)
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertEqual("directory_changed_during_walk", result["errors"]["samples"][0]["code"])

    def test_streaming_sink_failure_invalidates_inventory(self) -> None:
        self.require_safe_walk()
        root = self.tree()
        (root / "a").write_text("a", encoding="utf-8")

        def fail(_: InventoryReferenceEntry) -> None:
            raise OSError("fixture sink failure")

        result = inventory_content_tree(root, root_reference="fixture", entry_sink=fail)
        self.assertEqual("UNKNOWN", result["status"])
        self.assertEqual("entry_sink_failed", result["errors"]["samples"][0]["code"])

    def test_limits_cannot_be_raised_or_given_ambiguous_integer_values(self) -> None:
        with self.assertRaisesRegex(ValueError, "cannot exceed"):
            inventory_content_tree(
                Path("/unused"), root_reference="fixture", limits=InventoryLimits(max_entries=100_001)
            )
        with self.assertRaisesRegex(ValueError, "positive integer"):
            inventory_content_tree(
                Path("/unused"), root_reference="fixture", limits=InventoryLimits(max_entries=True)
            )

    def test_unsupported_descriptor_platform_fails_closed(self) -> None:
        root = self.tree()
        with patch.object(inventory.os, "supports_dir_fd", set()):
            result = inventory_content_tree(root, root_reference="fixture")
        self.assertEqual("INCOMPLETE", result["status"])
        self.assertEqual("safe_descriptor_walk_unsupported", result["errors"]["samples"][0]["code"])


if __name__ == "__main__":
    unittest.main()
