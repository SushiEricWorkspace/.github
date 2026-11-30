"""固定tool・Data file集合・段階順序を専用fake/実FSで検証する。"""

from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .build_inputs import canonical, digest
from .contracts import ContractError
from .postgresql_media import _inventory
from .postgresql_restore_media import RestoreMedia, restore_archive, RestoreToolFailure, _guarded_restore_tool
from . import test_postgresql_backend as backend_tests


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.media = self.root / "media"
        self.world, self.shop = self.root / "world", self.root / "shop"
        for path in (self.media, self.media / "world", self.media / "shop_data", self.world, self.shop):
            path.mkdir()
        (self.media / "world/empty").mkdir()
        (self.media / "world/level.dat").write_bytes(b"world")
        (self.media / "shop_data/settings.yml").write_bytes(b"shop")
        self.manifest = dict(dumpSha256=digest(b"PGDMP fixture"), plan=dict(
            worldFiles=_inventory(self.media / "world"), shopFiles=_inventory(self.media / "shop_data")))
        (self.media / "manifest.json").write_bytes(canonical(self.manifest))
        self.request = dict(worldRoot=str(self.world), ownerRole="owner", maintenanceRole="maintenance",
                            runtimeRole="game", databaseName="target")
        self.backend = SimpleNamespace(restore_settings=dict(snapshotDirectory=str(self.media),
            target=dict(shop=dict(root=str(self.shop)))), check_session=Mock(), _sql=Mock(), _adopted=None)
        self.source, self.capacity = Mock(), Mock()
        self.control = RestoreMedia(self.backend, self.request, check_source=self.source, check_capacity=self.capacity)
        self.receipt, self.deadline = dict(state="ALLOCATED_EMPTY"), time.monotonic() + 20
        mocked = patch("dev_server.postgresql_restore_media.restore_archive", return_value="a"*64)
        self.archive = mocked.start()
        self.addCleanup(mocked.stop)

    def apply(self):
        self.control.restore(self.receipt, self.deadline)
        self.control.contents(self.receipt, self.deadline)
        self.control.permissions(self.receipt, self.deadline)

    def test_whole_restore_files_permissions_then_adopt_then_runtime(self):
        self.apply()
        self.assertTrue((self.world / "empty").is_dir())
        self.assertEqual(b"world", (self.world / "level.dat").read_bytes())
        self.assertEqual(b"shop", (self.shop / "settings.yml").read_bytes())
        self.capacity.assert_called_once_with(self.deadline)
        evidence = dict(toolResultSha256=digest(canonical(self.control.proofs)))
        self.control.before_adopt(self.receipt, evidence, self.deadline)
        self.assertNotIn('TO "game"', self.backend._sql.call_args.args[1])
        self.backend._adopted = dict(status="saved")
        self.control.runtime(self.receipt, self.deadline)
        self.assertIn('REVOKE CONNECT', self.backend._sql.call_args.args[1])
        self.assertTrue(all("GRANT CONNECT" not in call.args[1] for call in self.backend._sql.call_args_list))

    def test_order_mutations_do_not_run_sql_or_tool(self):
        for method in ("contents", "permissions", "runtime"):
            with self.subTest(method=method), self.assertRaises(ContractError):
                getattr(self.control, method)(self.receipt, self.deadline)
        self.backend._sql.assert_not_called()
        self.archive.assert_not_called()

    def test_second_restore_and_foreign_receipt_are_rejected(self):
        self.control.restore(self.receipt, self.deadline)
        with self.assertRaises(ContractError): self.control.restore(self.receipt, self.deadline)
        with self.assertRaises(ContractError): self.control.contents(dict(state="foreign"), self.deadline)
        self.assertTrue((self.world / "level.dat").exists())

    def test_capacity_or_source_failure_prevents_tool(self):
        for dependency in (self.capacity, self.source):
            with self.subTest(dependency=dependency):
                dependency.side_effect = ContractError("専用fake容量/元変更")
                with self.assertRaises(ContractError): self.control.restore(self.receipt, self.deadline)
                dependency.side_effect = None
        self.archive.assert_not_called()

    def test_existing_file_is_preserved_on_restore_failure(self):
        (self.world / "level.dat").write_bytes(b"original")
        with self.assertRaises(ContractError): self.control.restore(self.receipt, self.deadline)
        self.assertEqual(b"original", (self.world / "level.dat").read_bytes())

    def test_content_mutation_after_permissions_blocks_adopt(self):
        self.apply()
        (self.world / "level.dat").write_bytes(b"changed")
        with self.assertRaises(Exception):
            self.control.before_adopt(self.receipt, dict(toolResultSha256=digest(canonical(self.control.proofs))), self.deadline)
        self.assertEqual(b"changed", (self.world / "level.dat").read_bytes())

    def test_false_completion_and_missing_adopt_block_runtime(self):
        self.apply()
        with self.assertRaises(ContractError):
            self.control.before_adopt(self.receipt, dict(toolResultSha256="b"*64), self.deadline)
        with self.assertRaises(ContractError): self.control.runtime(self.receipt, self.deadline)
        self.assertEqual(1, self.backend._sql.call_count)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        f = backend_tests.BackendTests()
        f.setUp()
        self.backend, self.request = f.backend, f.request
        self.request["purpose"] = "RESTORE_EMPTY"
        self.backend.check_session = Mock()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.archive = self.root / "database.dump"
        self.archive.write_bytes(b"PGDMP archive")
        manifest = canonical(dict(dumpSha256=digest(self.archive.read_bytes())))
        (self.root / "manifest.json").write_bytes(manifest)
        self.request["snapshotSha256"] = digest(manifest)
        self.backend.restore_settings = dict(snapshotDirectory=str(self.root))
        self.backend.tools = dict(directory=str(self.root), files={("pg_restore.exe" if os.name == "nt" else "pg_restore"): "a"*64})
        for target, value in (("credentials", nullcontext()), ("validate_libpq_request", None)):
            mock = patch("dev_server.postgresql_restore_media." + target, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def test_fixed_whole_archive_uses_held_fd_and_no_filter_or_clean(self):
        def tool(backend, request, argv, deadline, stdout, stderr, *, stdin):
            self.assertEqual(b"PGDMP archive", stdin.read())
            self.assertIn("--single-transaction", argv)
            self.assertIn("--format=custom", argv)
            self.assertNotIn(str(self.archive), argv)
            self.assertFalse(any(arg.startswith(("--clean", "--create", "--table", "--schema=", "--data-only", "--section", "--use-list", "--disable-triggers")) for arg in argv))
            return 0
        with patch("dev_server.postgresql_restore_media._guarded_restore_tool", side_effect=tool):
            self.assertEqual(64, len(restore_archive(self.backend, self.request, time.monotonic()+10)))

    def test_corrupt_archive_rejects_before_launch(self):
        self.archive.write_bytes(b"broken")
        with patch("dev_server.postgresql_restore_media._guarded_restore_tool") as tool, self.assertRaises(ContractError):
            restore_archive(self.backend, self.request, time.monotonic()+10)
        tool.assert_not_called()

    def test_profile_database_mismatch_rejects_before_launch(self):
        self.request["databaseName"] = "other"
        with patch("dev_server.postgresql_restore_media._guarded_restore_tool") as tool, self.assertRaises(ContractError):
            restore_archive(self.backend, self.request, time.monotonic()+10)
        tool.assert_not_called()

    def test_nonzero_restore_keeps_archive_and_reports_only_phase(self):
        def failed(backend, request, argv, deadline, stdout, stderr, **kwargs):
            stderr.write(b"error COPY fixture")
            return 1
        with patch("dev_server.postgresql_restore_media._guarded_restore_tool", side_effect=failed):
            with self.assertRaises(RestoreToolFailure) as error:
                restore_archive(self.backend, self.request, time.monotonic()+10)
        self.assertTrue(error.exception.phase["copy"])
        self.assertEqual(b"PGDMP archive", self.archive.read_bytes())

    def test_in_place_rewrite_even_with_restored_mtime_is_rejected(self):
        def changed(*args, **kwargs):
            stamp = self.archive.stat()
            self.archive.write_bytes(b"PGDMP changed")
            os.utime(self.archive, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            return 0
        with patch("dev_server.postgresql_restore_media._guarded_restore_tool", side_effect=changed), self.assertRaises(ContractError):
            restore_archive(self.backend, self.request, time.monotonic()+10)

    def test_expired_client_is_killed_and_reaped_after_term_timeout(self):
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("fixture", 5), 3]
        self.backend.check_session.side_effect = [None, ContractError("session失効fake")]
        with patch("dev_server.postgresql_restore_media.subprocess.Popen", return_value=process), self.assertRaises(ContractError):
            _guarded_restore_tool(self.backend, self.request, ["pg_restore"], time.monotonic()+10, None, None)
        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()
        self.assertEqual(2, process.wait.call_count)
