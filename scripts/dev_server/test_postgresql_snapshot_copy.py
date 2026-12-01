"""PG媒体コピーは既存耐久コピーを使い、失敗先/原本/予約を保持する。"""

from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from .build_inputs import canonical, digest
from .contracts import ContractError
from .local_ipc import make_private
from .template_control import TemplateControl
from .registry import RegistryError
from . import storage, test_postgresql_snapshot as snapshot_tests


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.f = snapshot_tests.SnapshotTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.registry = self.f.registry
        (self.f.generation / "ops.json").write_bytes(b'[{"name":"private-operator"}]')
        (self.f.generation / "config/SushiEricServerMod/config.yml").write_bytes(
            (Path(__file__).parent / "testdata/postgresql-mod-config.yml").read_bytes())
        self.source = self.f.capture()
        self.operation = str(uuid.uuid4())
        self.payload = dict(self.f.payload, action="candidate", snapshotId="pg-shared", sourceSnapshotId=self.f.payload["snapshotId"])

    def copy(self):
        return self.registry.snapshot.execute(self.payload, operation_id=self.operation)

    def recorded(self):
        with self.registry.transaction(read_only=True) as c:
            return (c.execute("SELECT * FROM snapshot_operations WHERE id=?", (self.operation,)).fetchone(),
                    list(c.execute("SELECT * FROM reservations WHERE operation=?", (self.operation,))),
                    dict(self.registry._instance(c, self.f.row["id"])))

    def test_candidate_keeps_data_archive_and_normalizes_only_portable_files(self):
        result = self.copy()
        self.assertTrue(result["candidate"])
        path = self.f.root / "snapshots/pg-shared"
        source = self.f.root / "snapshots" / self.f.payload["snapshotId"]
        self.assertEqual(b"[]\n", (path / "data/ops.json").read_bytes())
        self.assertEqual(b'[{"name":"private-operator"}]', (source / "data/ops.json").read_bytes())
        self.assertEqual((source / "postgresql/database.dump").read_bytes(), (path / "postgresql/database.dump").read_bytes())
        self.assertTrue((path / "postgresql/shop_data/empty").is_dir())
        self.assertEqual("pg-shared", self.registry.snapshot._registered("pg-shared")["snapshotId"])
        with patch("dev_server.template_control.verify_bundle", return_value=dict(schemaVersion=3,
                artifactId=self.f.row["artifact"], layoutId="sushieric-generation-postgresql-v1")):
            self.assertEqual("pg-shared", TemplateControl(self.registry)._shared("pg-shared")[0]["snapshotId"])
        operation, refs, row = self.recorded()
        self.assertEqual(("COMPLETED", [], "LEASED_STOPPED", 0), (operation["status"], refs, row["state"], row["pending"]))
        self.assertTrue(self.copy()["replayed"])

    def test_private_media_cannot_be_used_as_shared_template(self):
        with self.assertRaises(RegistryError): TemplateControl(self.registry)._shared(self.f.payload["snapshotId"])

    def test_relative_backup_approval_rejects_before_reserving_or_copying(self):
        self.f.control.backup_directory = Path("relative-backup")
        self.payload = dict(self.f.token, action="backup", snapshotId=self.f.payload["snapshotId"], backupId="copy-one")
        with patch("dev_server.postgresql_snapshot_copy.copy_verified_tree") as copy, self.assertRaisesRegex(ContractError, "絶対path"):
            self.copy()
        copy.assert_not_called()
        self.assertIsNone(self.recorded()[0])

    def test_backup_uses_same_copy_without_rewriting_any_media_bytes(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        make_private(root, directory=True)
        self.f.control.backup_directory = root
        self.payload = dict(self.f.token, action="backup", snapshotId=self.f.payload["snapshotId"], backupId="copy-one")
        result = self.copy()
        path = root / "copy-one"
        self.assertFalse(result["candidate"])
        self.assertEqual(self.source["manifestHash"], digest((path / "manifest.json").read_bytes()))
        self.assertEqual(b'[{"name":"private-operator"}]', (path / "data/ops.json").read_bytes())
        self.assertTrue(self.copy()["replayed"])

    def test_copy_failure_keeps_partial_target_and_all_refs(self):
        def failed(source, destination):
            storage.mkdir(destination)
            storage.write(destination / "partial", b"partial")
            raise OSError("耐久コピー中失敗fixture")
        with patch("dev_server.postgresql_snapshot_copy.copy_verified_tree", side_effect=failed), self.assertRaises(OSError):
            self.copy()
        op, refs, row = self.recorded()
        self.assertEqual(("RECOVERY_REQUIRED", 4, "RECOVERY_REQUIRED"), (op["status"], len(refs), row["state"]))
        self.assertTrue((self.f.root / ("snapshots/.staging-" + self.operation) / "partial").exists())
        self.assertTrue((self.f.root / "snapshots" / self.f.payload["snapshotId"]).exists())
        for action in ("resume", "rollback"):
            with self.subTest(action=action), self.assertRaisesRegex(RegistryError, "PG媒体コピー"):
                self.registry.execute("recover", dict(self.f.token, action=action,
                    targetOperationId=self.operation, ttlSeconds=60), operation_id="recover-" + action)
            self.assertEqual(4, len(self.recorded()[1]))

    def test_committed_response_loss_keeps_terminal_record_and_only_replays(self):
        original = self.registry.transaction
        lost = False
        @contextmanager
        def transaction(*, read_only=False):
            nonlocal lost
            terminal = False
            with original(read_only=read_only) as c:
                yield c
                if not read_only and not lost:
                    row = c.execute("SELECT status FROM snapshot_operations WHERE id=?", (self.operation,)).fetchone()
                    terminal = row is not None and row["status"] == "COMPLETED"
            if terminal:
                lost = True
                raise OSError("確定直後の応答喪失fixture")
        with patch.object(self.registry, "transaction", transaction), self.assertRaises(OSError):
            self.copy()
        operation, refs, row = self.recorded()
        self.assertEqual(("COMPLETED", [], "LEASED_STOPPED", 0), (operation["status"], refs, row["state"], row["pending"]))
        with patch("dev_server.postgresql_snapshot_copy.copy_verified_tree") as copy:
            self.assertTrue(self.copy()["replayed"])
            copy.assert_not_called()

    def test_epoch_change_after_copy_prevents_publication_and_keeps_refs(self):
        from .backup_verification import copy_verified_tree
        def changed(source, destination):
            proof = copy_verified_tree(source, destination)
            with self.registry.transaction() as c:
                c.execute("UPDATE instances SET epoch=epoch+1 WHERE id=?", (self.f.row["id"],))
            return proof
        with patch("dev_server.postgresql_snapshot_copy.copy_verified_tree", side_effect=changed), self.assertRaises(RegistryError):
            self.copy()
        self.assertEqual(4, len(self.recorded()[1]))
        self.assertFalse((self.f.root / "snapshots/pg-shared").exists())

    def test_unknown_format_does_not_enter_legacy_or_copy_pipeline(self):
        source = self.f.root / "snapshots" / self.f.payload["snapshotId"]
        raw = json.loads((source / "manifest.json").read_bytes())
        raw["schemaVersion"] = 1
        (source / "manifest.json").write_bytes(canonical(raw))
        with patch("dev_server.postgresql_snapshot_copy.copy_verified_tree") as copy, self.assertRaises(ContractError):
            self.copy()
        copy.assert_not_called()
        self.assertIsNone(self.recorded()[0])
