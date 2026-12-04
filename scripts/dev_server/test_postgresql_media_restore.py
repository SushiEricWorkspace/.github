"""媒体復元の親操作とRegistry/active境界。Data・tool・prepareは限定fake。"""

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .build_inputs import canonical, digest
from .contracts import ContractError, ROOT_FILES
from .postgresql_media_restore import PostgresqlMediaRestore
from . import storage, test_postgresql_restore as restore_tests


class MediaRestoreTests(unittest.TestCase):
    def setUp(self):
        self.__dict__.pop("action", None)
        self.f = restore_tests.RestoreTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        f = self.f.f
        self.registry, self.backend = f.registry, f.backend
        self.root, self.request = f.root, self.f.request
        self.path = self.root / "snapshots/source"
        self.path.mkdir()
        self.f.media.rename(self.path / "postgresql")
        self.backend.restore_settings["snapshotDirectory"] = str(self.path / "postgresql")
        (self.path / "data").mkdir()
        self.files = []
        for name in sorted(ROOT_FILES):
            raw = b"level-name=world\nlevel-seed=54\n" if name == "server.properties" else b"[]"
            (self.path / "data" / name).write_bytes(raw)
            self.files.append(dict(path=name, size=len(raw), sha256=digest(raw)))
        self.backend.tools = dict(files={"pg_restore": "a"*64})
        self.backend.model_runtime = dict(gav="fixture:0.5.0", sha256="b"*64)
        self.manifest = dict(snapshotId="source", artifactId=self.request["artifactId"],
            postgresql=dict(manifestSha256=self.request["snapshotSha256"], tools=self.backend.tools["files"],
                            runtime=self.backend.model_runtime), files=self.files)
        self.source_hash = digest(canonical(self.manifest))
        with self.registry.transaction() as c:
            c.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)",
                ("source", self.request["artifactId"], self.source_hash, "fixture-snapshot-operation", self.registry.clock()))
        self.control = PostgresqlMediaRestore(self.registry.generation, self.backend, {}, snapshot_backend=Mock(),
            request_raw=self.f.raw, capacity_raw=self.f.cap, capacity_sha256=digest(self.f.cap),
            capacity_approval=self.f.approval, timeout_seconds=60)
        self.payload = dict(f.token, snapshotId="source", artifactId=self.request["artifactId"],
                            generationId=self.request["target"]["generation"], acceptEula=True)
        self.registry.generation.postgresql_restore["persistent-01"] = self.control
        self.operation = "media-restore"
        self.trace = []
        self.pg = Mock()
        self.pg.prepare.side_effect = self.prepared
        def configure(instance, *args, **kwargs):
            self.registry.runtime.postgresql[instance] = self.pg
        self.configure = patch.object(self.registry.runtime, "configure_postgresql", side_effect=configure)
        self.configure.start()
        self.addCleanup(self.configure.stop)
        for target, replacement in (
            ("dev_server.postgresql_media_restore.verify_pg_snapshot", lambda *a, **k: deepcopy(self.manifest)),
            ("dev_server.postgresql_media_restore.RestoreMedia", lambda *a, **k: SimpleNamespace(callbacks=lambda: dict(
                restore_media=self.action("restore"), verify_contents=self.action("contents"),
                set_permissions=self.action("permissions"), configure_runtime=self.action("runtime"))))):
            mocked = patch(target, side_effect=replacement)
            mocked.start()
            self.addCleanup(mocked.stop)
        mocked = patch.object(self.registry.runtime, "_active_generation", side_effect=lambda row: Path(self.request["worldRoot"]).parent)
        mocked.start()
        self.addCleanup(mocked.stop)

    def action(self, stage):
        def run(receipt, deadline):
            self.trace.append(stage)
            self.f.trace.append(stage)
            self.assertTrue(self.backend.active)
            return digest(stage.encode())
        return run

    def prepared(self, payload, operation, *, initial_data, deadline):
        self.assertEqual(b"[]", initial_data["ops.json"])
        self.assertNotIn("seed", payload)
        self.trace.append("prepare")
        with self.registry.transaction() as c:
            c.execute("UPDATE instances SET generation=?,artifact=?,state='READY',pending=0 WHERE id='persistent-01'",
                (self.payload["generationId"], self.payload["artifactId"]))
        return dict(prepared=True, generation=self.payload["generationId"])

    def run_restore(self):
        return self.registry.execute("restore", self.payload, operation_id=self.operation)

    def record(self):
        with self.registry.transaction(read_only=True) as c:
            return (dict(c.execute("SELECT * FROM runtime_operations WHERE id=?", (self.operation,)).fetchone()),
                    list(c.execute("SELECT * FROM reservations WHERE operation=?", (self.operation,))),
                    dict(self.registry._instance(c, "persistent-01")))

    def test_registered_runtime_profile_rejects_before_allocation_and_preserves_approval(self):
        previous = object()
        self.registry.runtime.postgresql["persistent-01"] = previous
        with self.assertRaisesRegex(ContractError, "未登録のP承認scope"):
            self.run_restore()
        self.assertIs(previous, self.registry.runtime.postgresql["persistent-01"])
        self.assertFalse(self.backend.created)
        self.assertEqual([], self.trace)
        self.assertFalse(self.registry.generation._journal(self.operation).exists())
        with self.registry.transaction(read_only=True) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM runtime_operations WHERE id=?", (self.operation,)).fetchone())
            self.assertFalse(c.execute("SELECT 1 FROM reservations WHERE operation=?", (self.operation,)).fetchone())

    def test_relative_backup_media_rejects_before_allocation(self):
        self.control.media_directory = Path("relative-backup")
        with self.assertRaisesRegex(ContractError, "絶対path"):
            self.run_restore()
        self.assertFalse(self.backend.created)
        self.assertEqual([], self.trace)
        self.assertFalse(self.registry.generation._journal(self.operation).exists())

    def test_restore_from_approved_backup_binds_exact_copy_and_original_hash(self):
        import tempfile
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        copy = Path(temporary.name).resolve()
        (copy / "postgresql").mkdir()
        (copy / "postgresql/manifest.json").write_bytes((self.path / "postgresql/manifest.json").read_bytes())
        (copy / "data").mkdir()
        for item in self.files:
            (copy / "data" / item["path"]).write_bytes((self.path / "data" / item["path"]).read_bytes())
        self.control.media_directory = copy
        self.backend.restore_settings["snapshotDirectory"] = str(copy / "postgresql")
        self.assertTrue(self.run_restore()["restored"])
        journal = self.registry.generation._journal(self.operation)
        self.assertEqual(str(copy), json.loads((journal / "requested.json").read_bytes())["mediaDirectory"])
        self.assertTrue(self.path.is_dir())

    def test_reset_uses_registered_template_through_same_adopt_pipeline(self):
        self.payload.pop("snapshotId")
        self.payload["templateId"] = "smoke-v1"
        template = dict(snapshotId="source", artifactId=self.request["artifactId"], manifestHash=self.source_hash)
        with patch("dev_server.template_control.TemplateControl.registered", return_value=template), \
                patch("dev_server.template_initialization.check_runtime"):
            # source/target layoutを実runtimeへ照合する部分だけは専用fake。
            with patch("dev_server.runtime_bundle.verify_bundle", return_value={"layoutId":"sushieric-generation-postgresql-v1"}):
                result = self.registry.execute("reset", self.payload, operation_id=self.operation)
        self.assertTrue(result["restored"])
        self.assertEqual("reset", self.record()[0]["command"])
        self.assertEqual(["restore", "contents", "permissions", "runtime", "prepare"], self.trace)

    def test_template_init_keeps_explicit_approval_and_same_restore_pipeline(self):
        self.payload.pop("snapshotId")
        template = dict(snapshotId="source", artifactId=self.request["artifactId"], manifestHash=self.source_hash)
        self.payload.update(templateId="smoke-v1", sourceRoot=str(self.root), templateHash=digest(canonical(template)),
            approvedBy=self.registry.inventory["operator"], taskId="pg-s4", purpose="専用fake初期化")
        with patch("dev_server.template_control.TemplateControl.registered", return_value=template), \
                patch("dev_server.runtime_bundle.verify_bundle", return_value={"layoutId":"sushieric-generation-postgresql-v1"}), \
                patch("dev_server.template_initialization.check_runtime"):
            result = self.registry.execute("template-init", self.payload, operation_id=self.operation)
        self.assertTrue(result["restored"])
        self.assertEqual("template-init", self.record()[0]["command"])

    def test_missing_template_prevents_allocation(self):
        self.payload.pop("snapshotId")
        self.payload["templateId"] = "missing-template"
        with self.assertRaises(Exception):
            self.registry.execute("reset", self.payload, operation_id=self.operation)
        self.assertFalse(self.backend.created)
        self.assertEqual([], self.trace)

    def test_parent_completes_after_adopt_and_prepare_and_releases_only_own_refs(self):
        result = self.run_restore()
        self.assertTrue(result["restored"])
        self.assertEqual(["restore", "contents", "permissions", "runtime", "prepare"], self.trace)
        row, refs, instance = self.record()
        self.assertEqual("COMPLETED", row["status"])
        self.assertEqual([], refs)
        self.assertEqual("READY", instance["state"])
        # lower allocateのDB/generation参照はprepare fakeが消費しない。
        self.assertEqual(2, len(self.f.f.recorded()[1]))
        self.assertTrue(self.path.exists())

    def test_prepare_failure_keeps_parent_source_and_target_references(self):
        self.pg.prepare.side_effect = OSError("世代構築失敗fake")
        with self.assertRaises(OSError): self.run_restore()
        row, refs, instance = self.record()
        self.assertEqual("RECOVERY_REQUIRED", row["status"])
        self.assertEqual(3, len(refs))
        self.assertEqual("RECOVERY_REQUIRED", instance["state"])
        self.assertTrue(self.path.exists())
        self.assertTrue((self.root / "manager/operations" / ("pg-" + self.request["operationId"]) / "adopted-receipt.json").exists())
        with self.assertRaises(Exception): self.run_restore()

    def test_legacy_recover_does_not_release_failed_media_target(self):
        self.pg.prepare.side_effect = OSError("prepare失敗fake")
        with self.assertRaises(OSError): self.run_restore()
        refs = self.record()[1]
        from .registry import RegistryError
        for action in ("resume", "rollback"):
            with self.subTest(action=action), self.assertRaisesRegex(RegistryError, "PG target"):
                self.registry.execute("recover", dict(self.f.f.token, action=action,
                    targetOperationId=self.operation, ttlSeconds=60), operation_id="recover-" + action)
            self.assertEqual(refs, self.record()[1])

    def test_record_failure_after_ready_retains_refs_and_marks_recovery(self):
        write = storage.write
        def failed(path, raw, *args, **kwargs):
            if path.name == "completed.json": raise OSError("最終記録失敗fake")
            return write(path, raw, *args, **kwargs)
        with patch("dev_server.postgresql_media_restore.storage.write", side_effect=failed), self.assertRaises(OSError):
            self.run_restore()
        row, refs, instance = self.record()
        self.assertEqual("RECOVERY_REQUIRED", row["status"])
        self.assertEqual(3, len(refs))
        self.assertEqual(self.payload["generationId"], instance["generation"])
        self.assertEqual("RECOVERY_REQUIRED", instance["state"])

    def test_parent_token_change_after_adopt_prevents_prepare(self):
        original = self.f.control.configure_runtime
        def changed(receipt, deadline):
            with self.registry.transaction() as c:
                c.execute("UPDATE instances SET epoch=epoch+1 WHERE id='persistent-01'")
            return original(receipt, deadline)
        # Media fakeのruntimeに元lease変更を注入する。
        action = self.action
        def factory(stage):
            return changed if stage == "runtime" else action(stage)
        self.action = factory
        with self.assertRaises(Exception): self.run_restore()
        self.pg.prepare.assert_not_called()
        self.assertEqual(3, len(self.record()[1]))

    def test_wrong_snapshot_or_artifact_rejects_before_allocating(self):
        self.manifest["postgresql"]["manifestSha256"] = "e"*64
        with self.assertRaises(ContractError): self.run_restore()
        self.assertFalse(self.backend.created)
        with self.registry.transaction(read_only=True) as c:
            self.assertIsNone(c.execute("SELECT * FROM runtime_operations WHERE id=?", (self.operation,)).fetchone())

    def test_parent_fingerprint_or_journal_change_during_io_prevents_prepare(self):
        for mode in ("fingerprint", "journal", "reservation"):
            with self.subTest(mode=mode):
                if mode != "fingerprint":
                    self.doCleanups()
                    self.setUp()
                action = self.action
                def changed(receipt, deadline):
                    if mode == "journal":
                        journal = self.registry.generation._journal(self.operation)
                        (journal / "requested.json").write_bytes(b"changed")
                    else:
                        with self.registry.transaction() as c:
                            if mode == "fingerprint":
                                c.execute("UPDATE runtime_operations SET fingerprint=? WHERE id=?", ("e"*64, self.operation))
                            else:
                                c.execute("UPDATE reservations SET epoch=epoch+1 WHERE operation=?", (self.operation,))
                    return action("runtime")(receipt, deadline)
                self.action = lambda stage: changed if stage == "runtime" else action(stage)
                with self.assertRaises(ContractError): self.run_restore()
                self.pg.prepare.assert_not_called()
                self.assertEqual(3, len(self.record()[1]))
                self.assertEqual("RECOVERY_REQUIRED", self.record()[2]["state"])

    def test_source_registry_hash_change_after_adopt_preserves_target(self):
        action = self.action
        def runtime(receipt, deadline):
            with self.registry.transaction() as c:
                c.execute("UPDATE snapshots SET manifest_hash=? WHERE id='source'", ("f"*64,))
            return action("runtime")(receipt, deadline)
        self.action = lambda stage: runtime if stage == "runtime" else action(stage)
        with self.assertRaises(ContractError): self.run_restore()
        self.pg.prepare.assert_not_called()
        self.assertEqual("RECOVERY_REQUIRED", self.record()[0]["status"])
        self.assertEqual(3, len(self.record()[1]))
