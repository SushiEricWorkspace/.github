"""Snapshot planのfile境界を実FSと差替え・読取失敗の負例で確認する。"""

from copy import deepcopy
import errno
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from .contracts import ContractError
from .postgresql_media import verify_snapshot_files
from .registry import RegistryError


def file_entry(data):
    return {"type": "file", "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


class SnapshotFilesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.world = self.root / "world"
        self.shop = self.root / "shop"
        self.world.mkdir()
        self.shop.mkdir()
        (self.world / "sushieric").mkdir()
        (self.world / "empty").mkdir()
        (self.shop / "empty").mkdir()
        self.data = b"world-data"
        (self.world / "level.dat").write_bytes(self.data)
        (self.world / "session.lock").write_bytes(b"minecraft-lock")
        (self.world / "sushieric/db-access.lock").write_bytes(b"owner-lock")
        (self.shop / "shop.yml").write_bytes(b"shop-data")
        self.plan = {
            "worldFiles": {"empty": {"type": "directory"}, "sushieric": {"type": "directory"},
                           "level.dat": file_entry(self.data), "session.lock": file_entry(b"minecraft-lock")},
            "shopFiles": {"empty": {"type": "directory"}, "shop.yml": file_entry(b"shop-data")},
        }

    def verify(self, plan=None):
        verify_snapshot_files(self.world, self.shop, self.plan if plan is None else plan)

    def test_world_and_shop_match_without_writing(self):
        before = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        self.verify()
        self.assertEqual(sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*")), before)
        self.assertEqual((self.world / "sushieric/db-access.lock").read_bytes(), b"owner-lock")

    def test_shop_inside_world_is_a_separate_tree(self):
        destination = self.world / "shop_data"
        self.shop.rename(destination)
        self.shop = destination
        self.verify()

    def test_empty_directory_is_required(self):
        (self.world / "empty").rmdir()
        with self.assertRaisesRegex(RegistryError, "world"):
            self.verify()

    def test_extra_empty_directory_is_rejected(self):
        (self.shop / "extra").mkdir()
        with self.assertRaisesRegex(RegistryError, "shop"):
            self.verify()

    def test_missing_and_extra_files_are_rejected(self):
        file = self.world / "level.dat"
        file.unlink()
        with self.assertRaises(RegistryError):
            self.verify()
        file.write_bytes(self.data)
        (self.world / "extra").write_bytes(b"extra")
        with self.assertRaises(RegistryError):
            self.verify()

    def test_session_lock_is_not_a_legacy_exclusion(self):
        (self.world / "session.lock").write_bytes(b"changed")
        with self.assertRaises(RegistryError):
            self.verify()

    def test_only_exact_owner_lock_is_excluded(self):
        (self.world / "sushieric/db-access.lock.extra").write_bytes(b"extra")
        with self.assertRaises(RegistryError):
            self.verify()

    def test_same_size_changed_content_is_rejected(self):
        (self.world / "level.dat").write_bytes(b"x" * len(self.data))
        with self.assertRaises(RegistryError):
            self.verify()

    def test_file_replaced_with_directory_is_rejected(self):
        file = self.shop / "shop.yml"
        file.unlink()
        file.mkdir()
        with self.assertRaises(RegistryError):
            self.verify()

    def test_plan_field_type_size_and_hash_mismatches_are_rejected(self):
        for field, value in (("type", "directory"), ("bytes", len(self.data) + 1), ("sha256", "0" * 64)):
            with self.subTest(field=field):
                plan = deepcopy(self.plan)
                plan["worldFiles"]["level.dat"][field] = value
                with self.assertRaises(RegistryError):
                    self.verify(plan)

    def test_plan_path_is_not_used_to_read_outside_source(self):
        plan = deepcopy(self.plan)
        plan["worldFiles"]["../outside"] = file_entry(b"outside")
        with self.assertRaises(RegistryError):
            self.verify(plan)
        self.assertFalse((self.root / "outside").exists())

    def test_unknown_plan_file_fields_are_not_ignored(self):
        plan = deepcopy(self.plan)
        plan["shopFiles"]["shop.yml"]["ignored"] = True
        with self.assertRaises(RegistryError):
            self.verify(plan)

    def test_hardlink_is_rejected_even_when_hash_matches(self):
        file = self.world / "level.dat"
        os.link(file, self.root / "hardlink")
        with self.assertRaisesRegex(RegistryError, "独立"):
            self.verify()

    def symlink(self, source, target, directory=False):
        try:
            source.symlink_to(target, target_is_directory=directory)
        except OSError as error:
            if error.errno in (errno.EPERM, errno.EACCES) or getattr(error, "winerror", None) == 1314:
                self.skipTest("実symlink作成権限がありません")
            raise

    def test_file_symlink_is_rejected(self):
        original = self.world / "level.dat"
        original.unlink()
        outside = self.root / "outside"
        outside.write_bytes(self.data)
        self.symlink(original, outside)
        with self.assertRaises(OSError):
            self.verify()

    def test_directory_symlink_is_rejected(self):
        target = self.root / "external"
        target.mkdir()
        self.symlink(self.world / "linked", target, directory=True)
        with self.assertRaises(OSError):
            self.verify()

    def test_symlink_in_root_parent_is_rejected(self):
        self.symlink(self.root / "alias", self.world, directory=True)
        with self.assertRaises(OSError):
            verify_snapshot_files(self.root / "alias", self.shop, self.plan)

    def test_overlapping_or_relative_roots_are_rejected(self):
        for world, shop in ((self.world, self.world), (self.world, self.root),
                            (Path("world"), self.shop), (self.world, self.root / "absent")):
            with self.subTest(world=world, shop=shop), self.assertRaises(RegistryError):
                verify_snapshot_files(world, shop, self.plan)

    def test_shop_file_mutation_is_rejected(self):
        (self.shop / "shop.yml").write_bytes(b"changed")
        with self.assertRaisesRegex(RegistryError, "shop"):
            self.verify()

    def check_collision(self, names):
        first, second = (self.world / name for name in names)
        first.mkdir()
        if second.exists():
            self.skipTest("このFSでは別表記のdirectoryが同一実体です")
        second.mkdir()
        plan = deepcopy(self.plan)
        plan["worldFiles"].update({name: {"type": "directory"} for name in names})
        with self.assertRaisesRegex(RegistryError, "衝突"):
            self.verify(plan)

    def test_unicode_collisions_are_rejected(self):
        self.check_collision(("NFC-é", "NFC-e\u0301"))

    def test_case_collisions_are_rejected(self):
        self.check_collision(("Case", "case"))

    def test_windows_nonportable_path_is_rejected_before_read(self):
        with patch("dev_server.postgresql_media.os.walk",
                   return_value=[(str(self.world), [], ["CON.txt"])]):
            with self.assertRaises(ContractError):
                self.verify()

    def test_changed_file_during_streaming_read_is_rejected(self):
        original = hashlib.file_digest

        def changed(reader, algorithm):
            result = original(reader, algorithm)
            if Path(reader.name).name == "level.dat":
                with Path(reader.name).open("ab") as writer:
                    writer.write(b"changed")
            return result

        with patch("dev_server.postgresql_media.hashlib.file_digest", side_effect=changed):
            with self.assertRaisesRegex(RegistryError, "読取中"):
                self.verify()
        self.assertEqual((self.world / "level.dat").read_bytes(), self.data + b"changed")

    def test_replaced_file_after_read_is_rejected(self):
        from . import postgresql_media
        original = postgresql_media.plain_path
        checked = 0
        path = self.world / "level.dat"

        def replaced(candidate):
            nonlocal checked
            if candidate == path:
                checked += 1
                if checked == 3:
                    path.rename(self.world / "old")
                    path.write_bytes(self.data)
            original(candidate)

        with patch.object(postgresql_media, "plain_path", side_effect=replaced):
            with self.assertRaisesRegex(RegistryError, "読取中"):
                self.verify()
        self.assertEqual((self.world / "old").read_bytes(), self.data)

    def test_windows_path_and_fd_ctime_difference_does_not_change_content(self):
        from types import SimpleNamespace
        from . import postgresql_media
        original = postgresql_media.os.fstat

        def different_ctime(fd):
            info = original(fd)
            return SimpleNamespace(**{key: getattr(info, key)
                                      for key in ("st_dev", "st_ino", "st_size", "st_mtime_ns")},
                                   st_ctime_ns=0)

        with patch.object(postgresql_media.os, "fstat", side_effect=different_ctime):
            self.verify()

    def test_file_added_after_parent_enumeration_is_rejected(self):
        original = hashlib.file_digest
        changed = False
        def added(reader, algorithm):
            nonlocal changed
            result = original(reader, algorithm)
            if Path(reader.name).name == "level.dat" and not changed:
                (self.world / "late-file").write_bytes(b"late")
                changed = True
            return result
        with patch("dev_server.postgresql_media.hashlib.file_digest", side_effect=added):
            with self.assertRaisesRegex(RegistryError, "子集合"):
                self.verify()
        self.assertEqual((self.world / "late-file").read_bytes(), b"late")

    def test_visited_directory_replaced_with_file_is_rejected(self):
        original = os.walk
        changed = False
        def replaced(root, **kwargs):
            nonlocal changed
            for item in original(root, **kwargs):
                yield item
                if Path(item[0]) == self.world / "empty" and not changed:
                    (self.world / "empty").rmdir()
                    (self.world / "empty").write_bytes(b"now-file")
                    changed = True
        with patch("dev_server.postgresql_media.os.walk", side_effect=replaced):
            with self.assertRaisesRegex(RegistryError, "子集合|directory"):
                self.verify()
        self.assertTrue((self.world / "empty").is_file())

    def test_same_size_update_with_restored_mtime_during_read_is_rejected(self):
        original = hashlib.file_digest
        changed = False
        path = self.world / "level.dat"
        before = path.stat()
        def updated(reader, algorithm):
            nonlocal changed
            result = original(reader, algorithm)
            if Path(reader.name) == path and not changed:
                path.write_bytes(b"x" * len(self.data))
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                changed = True
            return result
        with patch("dev_server.postgresql_media.hashlib.file_digest", side_effect=updated):
            with self.assertRaisesRegex(RegistryError, "読取中"):
                self.verify()
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(path.stat().st_size, before.st_size)
        self.assertNotEqual(hashlib.sha256(path.read_bytes()).hexdigest(), self.plan["worldFiles"]["level.dat"]["sha256"])

    def test_excluded_shop_name_does_not_collide_with_world_names(self):
        excluded = self.world / "NFC-e\u0301"
        self.shop.rename(excluded)
        self.shop = excluded
        included = self.world / "NFC-é"
        if included.exists():
            self.skipTest("このFSでは正規化別名を別directoryとして作れません")
        included.mkdir()
        self.plan["worldFiles"][included.name] = {"type": "directory"}
        self.verify()
        self.assertNotIn(excluded.name, self.plan["worldFiles"])
        self.assertEqual((excluded / "shop.yml").read_bytes(), b"shop-data")

    def test_read_failure_retains_source_and_produces_no_completion(self):
        with patch("dev_server.postgresql_media.hashlib.file_digest", side_effect=OSError("読取失敗")):
            with self.assertRaisesRegex(OSError, "読取失敗"):
                self.verify()
        self.assertEqual((self.world / "level.dat").read_bytes(), self.data)
        self.assertFalse((self.root / "COMPLETE").exists())


if __name__ == "__main__":
    unittest.main()
