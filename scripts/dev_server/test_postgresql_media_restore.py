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

    def _setup_abnormal_generation(self, *, pending_stop=False, mod_control_stop=False):
        from .local_ipc import make_private
        old_gen = "33333333-3333-4333-8333-333333333333"
        old_op = "11111111-1111-4111-8111-111111111111"
        old_dir = self.root / "instances/persistent-01/generations" / old_gen
        old_dir.mkdir(parents=True)
        make_private(old_dir, directory=True)
        old_world = old_dir / "world"
        old_world.mkdir()
        (old_world / "dirty.marker").write_bytes(b"dirty-original")
        old_binding = dict(connectionReference="fixture", deployment="persistent-01", database="old_dirty_db",
                           worldUuid="22222222-2222-4222-8222-222222222222", generation=old_gen,
                           worldRoot=str(old_world), worldIdentity="old-world-id",
                           ownershipDirectory=str(self.request["ownershipDirectory"]), ownershipIdentity="old-owner-id")
        self.backend.restore_settings["failed"] = dict(binding=deepcopy(old_binding))
        old_settings = dict(binding=old_binding, allocationOperationId=old_op)
        old_settings_raw = canonical(old_settings)
        storage.write(old_dir / "postgresql.json", old_settings_raw)
        active = self.root / "instances/persistent-01/active.json"
        storage.write(active, canonical(dict(version=1, generationId=old_gen, artifactId=self.request["artifactId"])))
        old_journal = self.root / "manager/operations" / ("pg-" + old_op)
        old_journal.mkdir(parents=True)
        old_req = dict(self.request, operationId=old_op, purpose="NEW_GAME", snapshotSha256=None,
                       databaseName="old_dirty_db", ownerRole="old_owner", maintenanceRole="old_maint",
                       runtimeRole="old_game", worldRoot=str(old_world),
                       target=dict(self.request["target"], generation=old_gen))
        old_raw = canonical(old_req)
        old_meta = {k: old_req[k] for k in ("purpose", "operationId", "target", "snapshotSha256")}
        old_meta["requestSha256"] = digest(old_raw)
        old_cap = json.loads(self.f.cap)
        old_cap["operation"] = old_meta
        old_cap_raw = canonical(old_cap)
        old_token = dict(self.f.f.token, expectedGeneration=None)
        old_receipt = dict(format=1, operation=old_meta, artifactId=self.request["artifactId"],
                           token=old_token,
                           capacityConfirmationSha256=digest(old_cap_raw),
                           database=dict(oid="77", name="old_dirty_db", owner="old_owner", tablespace="1663", cluster="123456"),
                           data=dict(purpose="NEW_GAME", status=dict(state=dict(binding=old_binding))),
                           state="INITIALIZED")
        old_receipt_raw = canonical(old_receipt)
        storage.write(old_journal / "request.json", old_raw)
        storage.write(old_journal / "capacity.json", old_cap_raw)
        storage.write(old_journal / "receipt.json", old_receipt_raw)
        old_gen_record = dict(version=2, generationId=old_gen, artifactId=self.request["artifactId"],
                              layoutId="sushieric-generation-postgresql-v1", operationId="old-gen-prepare",
                              allocationOperationId=old_op, allocationReceiptSha256=digest(old_receipt_raw),
                              database=old_binding, postgresSettingsSha256=digest(old_settings_raw), files=[])
        storage.write(old_dir / "generation.json", canonical(old_gen_record))
        old_prep_journal = self.root / "manager/operations/generation-old-gen-prepare"
        old_prep_journal.mkdir(parents=True)
        make_private(old_prep_journal, directory=True)
        old_prep_result = dict(instanceId="persistent-01", generation=old_gen, prepared=True)
        storage.write(old_prep_journal / "prepared.json", canonical(dict(recordHash=digest(canonical(old_gen_record)))))
        storage.write(old_prep_journal / "committed.json", canonical(old_prep_result))
        old_alloc_fp = digest(canonical(dict(requestSha256=old_meta["requestSha256"], token=old_token,
                                             capacityConfirmationSha256=digest(old_cap_raw))))
        old_run = dict(runId="run-abnormal", instanceId="persistent-01", generationId=old_gen,
                       artifactId=self.request["artifactId"], nonce="ab-nonce",
                       endpoints=dict(management=None),
                       startOperationId="start-abnormal", startRequestHash="a"*64,
                       creation=dict(pid=99991), identity=dict(pid=99991, bootId="boot-1"),
                       jvmAndChildrenExited=False, runtimeSaveCompleted=False)
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      (old_op, old_alloc_fp, "pg-allocate-NEW_GAME", "persistent-01", "COMPLETED",
                       canonical(dict(receiptSha256=digest(old_receipt_raw), journal=str(old_journal))).decode()))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("old-gen-prepare", "f"*64, "prepare", "persistent-01", "COMPLETED",
                       canonical(old_prep_result).decode()))
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                      (old_op, "pg-database:" + old_cap["clusterReference"] + ":old_dirty_db", "persistent-01",
                       self.f.f.token["leaseId"], self.f.f.token["epoch"]))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("start-abnormal", "a"*64, "start", "persistent-01", "COMPLETED", "{}"))
            c.execute("INSERT INTO runs VALUES(?,?,?,?)",
                      ("run-abnormal", "persistent-01", old_gen, canonical(old_run).decode()))
            c.execute("INSERT INTO run_admission VALUES(?,?,?,?,?,?,?,?,?,?)",
                      ("run-abnormal", "persistent-01", self.f.f.token["leaseId"], self.f.f.token["epoch"],
                       old_gen, "ab-nonce", "OPEN", 1, None, "start-abnormal"))
            c.execute("INSERT INTO endpoint_reservations VALUES(?,?,?,?,?,?,?,?)",
                      ("run-abnormal", "persistent-01", "minecraft", "127.0.0.1", "tcp", "127.0.0.1", 26500, 0))
            if pending_stop:
                c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                          ("stop-abnormal", "b"*64, "stop", "persistent-01", "RECOVERY_REQUIRED", '{"error":"STOP_TIMEOUT"}'))
                c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                          ("stop-abnormal", "artifact:" + self.request["artifactId"], "persistent-01",
                           self.f.f.token["leaseId"], self.f.f.token["epoch"]))
                c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                          ("stop-abnormal", "stop:stop-abnormal", "persistent-01",
                           self.f.f.token["leaseId"], self.f.f.token["epoch"]))
            if mod_control_stop:
                c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                          ("direct-stop-1234", "b"*64, "stop", "persistent-01", "PENDING", '{"runId":"run-abnormal"}'))
                c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                          ("ctrl-stop-block", "c"*64, "mod-control/STOP_BLOCK", "persistent-01", "RECOVERY_REQUIRED", "{}"))
                c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                          ("ctrl-stop-block", "stop:direct-stop-1234", "persistent-01",
                           self.f.f.token["leaseId"], self.f.f.token["epoch"]))
            c.execute("UPDATE instances SET state='RECOVERY_REQUIRED',generation=?,artifact=?,generation_bound=1,run_id='run-abnormal',pending=? WHERE id='persistent-01'",
                      (old_gen, self.request["artifactId"], 1 if (pending_stop or mod_control_stop) else 0))
        self.payload["expectedGeneration"] = old_gen
        self.f.f.token["expectedGeneration"] = old_gen
        self.backend.close_database = Mock(return_value=dict(oid="77", name="old_dirty_db", owner="old_owner",
                                                             tablespace="1663", cluster="123456",
                                                             runtimeConnect=False, maintenanceConnect=False, backends=0, prepared=0))
        old_active_gen = patch.object(self.registry.runtime, "_active_generation",
                                      side_effect=lambda row: old_dir if row["generation"] == old_gen else Path(self.request["worldRoot"]).parent)
        old_active_gen.start()
        self.addCleanup(old_active_gen.stop)
        def prepared_replace(payload, operation, *, initial_data, deadline, allow_recovery=False):
            self.assertTrue(allow_recovery)
            self.trace.append("prepare")
            with self.registry.transaction() as c:
                c.execute("UPDATE instances SET generation=?,artifact=?,generation_bound=1,state='READY',pending=0,run_id=NULL,runtime_proof=NULL,clean_proof=NULL WHERE id='persistent-01'",
                          (self.payload["generationId"], self.payload["artifactId"]))
            return dict(prepared=True, generation=self.payload["generationId"])
        self.pg.prepare.side_effect = prepared_replace
        return old_gen, old_dir, old_run

    def test_abnormal_recovery_required_restore_succeeds_and_preserves_old_evidence(self):
        old_gen, old_dir, old_run = self._setup_abnormal_generation(pending_stop=True)
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True):
            result = self.run_restore()
        self.assertTrue(result["restored"])
        self.assertEqual(old_gen, result["supersededGeneration"])
        self.assertEqual(2, self.backend.close_database.call_count)
        self.assertIs(True, self.backend.close_database.call_args_list[0].kwargs.get("revoke"))
        self.assertIs(True, self.backend.close_database.call_args_list[0].kwargs.get("require_closed"))
        self.assertIs(False, self.backend.close_database.call_args_list[1].kwargs.get("revoke"))
        self.assertIs(True, self.backend.close_database.call_args_list[1].kwargs.get("require_closed"))
        row, refs, instance = self.record()
        self.assertEqual("COMPLETED", row["status"])
        self.assertEqual([], refs)
        self.assertEqual("READY", instance["state"])
        self.assertEqual(0, instance["pending"])
        self.assertIsNone(instance["run_id"])
        self.assertEqual(b"dirty-original", (old_dir / "world/dirty.marker").read_bytes())
        with self.registry.transaction(read_only=True) as c:
            stored_run = json.loads(c.execute("SELECT record FROM runs WHERE id='run-abnormal'").fetchone()[0])
            self.assertEqual(old_run, stored_run)
            self.assertEqual("BLOCKED", c.execute("SELECT gate FROM run_admission WHERE run='run-abnormal'").fetchone()[0])
            self.assertIsNone(c.execute("SELECT 1 FROM endpoint_reservations WHERE instance='persistent-01'").fetchone())
            self.assertEqual("SUPERSEDED", c.execute("SELECT status FROM runtime_operations WHERE id='stop-abnormal'").fetchone()[0])

    def test_abnormal_reset_and_mod_control_direct_stop_failure_recover_cleanly(self):
        old_gen, _, _ = self._setup_abnormal_generation(mod_control_stop=True)
        self.payload.pop("snapshotId")
        self.payload["templateId"] = "smoke-v1"
        template = dict(snapshotId="source", artifactId=self.request["artifactId"], manifestHash=self.source_hash)
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True), \
                patch("dev_server.template_control.TemplateControl.registered", return_value=template), \
                patch("dev_server.template_initialization.check_runtime"), \
                patch("dev_server.runtime_bundle.verify_bundle", return_value={"layoutId": "sushieric-generation-postgresql-v1"}):
            result = self.registry.execute("reset", self.payload, operation_id=self.operation)
        self.assertTrue(result["restored"])
        self.assertEqual(old_gen, result["supersededGeneration"])
        with self.registry.transaction(read_only=True) as c:
            self.assertEqual("SUPERSEDED", c.execute("SELECT status FROM runtime_operations WHERE id='direct-stop-1234'").fetchone()[0])
            self.assertEqual("SUPERSEDED", c.execute("SELECT status FROM runtime_operations WHERE id='ctrl-stop-block'").fetchone()[0])
            self.assertIsNone(c.execute("SELECT 1 FROM reservations WHERE operation='ctrl-stop-block'").fetchone())

    def test_abnormal_restore_rejects_live_old_process_before_allocation(self):
        old_gen, old_dir, _ = self._setup_abnormal_generation()
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=False):
            with self.assertRaises(Exception):
                self.run_restore()
        self.assertFalse(self.backend.created)
        self.backend.close_database.assert_not_called()
        self.assertEqual([], self.trace)
        self.assertEqual(b"dirty-original", (old_dir / "world/dirty.marker").read_bytes())

    def test_abnormal_restore_rejects_remaining_old_pg_backends_before_allocation(self):
        self._setup_abnormal_generation()
        self.backend.close_database.side_effect = ContractError("旧DBに残存backendがあります")
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True):
            with self.assertRaisesRegex(ContractError, "backend"):
                self.run_restore()
        self.assertFalse(self.backend.created)
        self.assertEqual([], self.trace)

    def test_abnormal_restore_rejects_non_start_stop_incomplete_operation_before_allocation(self):
        self._setup_abnormal_generation()
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("pending-alloc", "e"*64, "pg-allocate-RESTORE_EMPTY", "persistent-01", "RECOVERY_REQUIRED", "{}"))
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True):
            with self.assertRaises(Exception):
                self.run_restore()
        self.assertFalse(self.backend.created)
        self.assertEqual([], self.trace)

    def test_abnormal_restore_prepare_failure_preserves_old_abnormal_state(self):
        old_gen, old_dir, old_run = self._setup_abnormal_generation(pending_stop=True)
        self.pg.prepare.side_effect = OSError("prepare失敗fake")
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True):
            with self.assertRaises(OSError):
                self.run_restore()
        self.assertEqual(b"dirty-original", (old_dir / "world/dirty.marker").read_bytes())
        with self.registry.transaction(read_only=True) as c:
            self.assertEqual("OPEN", c.execute("SELECT gate FROM run_admission WHERE run='run-abnormal'").fetchone()[0])
            self.assertIsNotNone(c.execute("SELECT 1 FROM endpoint_reservations WHERE run='run-abnormal'").fetchone())
            self.assertEqual("RECOVERY_REQUIRED", c.execute("SELECT status FROM runtime_operations WHERE id='stop-abnormal'").fetchone()[0])
            self.assertEqual(old_run, json.loads(c.execute("SELECT record FROM runs WHERE id='run-abnormal'").fetchone()[0]))

    def test_p1_1_dry_run_does_not_revoke_old_database_and_invalid_source_skips_close(self):
        self._setup_abnormal_generation()
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True):
            preview = self.registry.execute("restore", self.payload, operation_id=self.operation, dry_run=True)
        self.assertTrue(preview["dryRun"])
        # dry_runはREVOKEを発行してはならない（revoke=False, require_closed=Falseでの読み取り観測のみ）。
        self.assertTrue(self.backend.close_database.called)
        self.assertIs(False, self.backend.close_database.call_args.kwargs.get("revoke"))
        self.assertIs(False, self.backend.close_database.call_args.kwargs.get("require_closed"))
        self.backend.close_database.reset_mock()
        self.manifest["postgresql"]["manifestSha256"] = "e" * 64
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True):
            with self.assertRaises(ContractError):
                self.run_restore()
        self.backend.close_database.assert_not_called()

    def test_p1_2_past_generation_live_process_and_spawn_pending_and_bad_stop_ref_rejected(self):
        self._setup_abnormal_generation()
        past_run = dict(runId="run-older-gen", instanceId="persistent-01", generationId="44444444-4444-4444-8444-444444444444",
                        artifactId=self.request["artifactId"], nonce="older-nonce", endpoints=dict(management=None),
                        startOperationId="start-older", startRequestHash="a"*64,
                        creation=dict(pid=88888), identity=dict(pid=88888, bootId="boot-1"),
                        jvmAndChildrenExited=False, runtimeSaveCompleted=False)
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runs VALUES(?,?,?,?)",
                      ("run-older-gen", "persistent-01", past_run["generationId"], canonical(past_run).decode()))
        def gone_side_effect(creation, identity, nonce):
            return nonce != "older-nonce"
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", side_effect=gone_side_effect):
            with self.assertRaises(ContractError):
                self.run_restore()
        self.assertFalse(self.backend.created)
        with self.registry.transaction() as c:
            c.execute("DELETE FROM runs WHERE id='run-older-gen'")
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("offline-h:55555555-5555-4555-8555-555555555555", "f"*64, "offline-h-session", "persistent-01",
                       "COMPLETED", canonical(dict(sessionId="55555555-5555-4555-8555-555555555555",
                                                   resourceState="CLOSED", gateState="CLOSED",
                                                   creation=None, spawnPending=True)).decode()))
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True):
            with self.assertRaises(ContractError):
                self.run_restore()
        self.assertFalse(self.backend.created)
        # 任意操作者によるstop:予約（bad_stop_ref）と不正なpg-database:予約も割当前に拒否される。
        with self.registry.transaction() as c:
            c.execute("DELETE FROM runtime_operations WHERE id='offline-h:55555555-5555-4555-8555-555555555555'")
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("stop-fail-1", "b"*64, "stop", "persistent-01", "RECOVERY_REQUIRED", "{}"))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("foreign-op", "e"*64, "restore", "persistent-01", "COMPLETED", "{}"))
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                      ("foreign-op", "stop:stop-fail-1", "persistent-01",
                       self.f.f.token["leaseId"], self.f.f.token["epoch"]))
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True):
            with self.assertRaisesRegex(ContractError, "stop予約"):
                self.run_restore()
        self.assertFalse(self.backend.created)
        with self.registry.transaction() as c:
            c.execute("DELETE FROM reservations WHERE operation='foreign-op'")
            c.execute("DELETE FROM runtime_operations WHERE id IN ('stop-fail-1','foreign-op')")
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                      ("unknown-alloc", "pg-database:fixture_cluster:unknown_db", "persistent-01",
                       self.f.f.token["leaseId"], self.f.f.token["epoch"]))
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True):
            with self.assertRaises(Exception):
                self.run_restore()
        self.assertFalse(self.backend.created)

    def test_p1_3_post_prepare_failure_preserves_old_abnormal_ops_and_admission(self):
        self._setup_abnormal_generation(pending_stop=True)
        # 親確定前のcompleted.json書込失敗でも旧状態が書き換わらないことを検証する。
        write = storage.write
        def fail_completed(path, raw, *args, **kwargs):
            if path.name == "completed.json":
                raise OSError("completed.json失敗fake")
            return write(path, raw, *args, **kwargs)
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True), \
                patch("dev_server.postgresql_media_restore.storage.write", side_effect=fail_completed):
            with self.assertRaises(OSError):
                self.run_restore()
        with self.registry.transaction(read_only=True) as c:
            self.assertEqual("OPEN", c.execute("SELECT gate FROM run_admission WHERE run='run-abnormal'").fetchone()[0])
            self.assertIsNotNone(c.execute("SELECT 1 FROM endpoint_reservations WHERE run='run-abnormal'").fetchone())
            self.assertEqual("RECOVERY_REQUIRED", c.execute("SELECT status FROM runtime_operations WHERE id='stop-abnormal'").fetchone()[0])

    def test_reap_control_sockets_runs_only_after_recovering_commit_outside_lock(self):
        # 非recoveringの通常restoreでは呼ばれない
        with patch.object(self.registry.runtime, "reap_control_sockets") as reap:
            result = self.run_restore()
        self.assertTrue(result["restored"])
        reap.assert_not_called()

        # recoveringのdry_runでは呼ばれない
        self.setUp()
        self._setup_abnormal_generation()
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True), \
                patch.object(self.registry.runtime, "reap_control_sockets") as reap:
            preview = self.registry.execute("restore", self.payload, operation_id=self.operation, dry_run=True)
        self.assertTrue(preview["dryRun"])
        reap.assert_not_called()

        # recovering確定後・PG lock解放後に1回だけ呼ばれ、例外が出ても確定済みrestoreを巻き戻さない
        lock_free_at_reap = []
        def failing_reap():
            lock = self.registry.writer.postgresql.locks["persistent-01"]
            acquired = lock.acquire(blocking=False)
            if acquired:
                lock.release()
            lock_free_at_reap.append(acquired)
            raise RuntimeError("reap failure after commit")
        with patch("dev_server.postgresql_media_restore.runtime_process.recorded_gone", return_value=True), \
                patch.object(self.registry.runtime, "reap_control_sockets", side_effect=failing_reap) as reap:
            result = self.run_restore()
        self.assertTrue(result["restored"])
        self.assertEqual(1, reap.call_count)
        self.assertEqual([True], lock_free_at_reap)
        operation, reservations, instance = self.record()
        self.assertEqual("COMPLETED", operation["status"])
        self.assertEqual([], reservations)
        self.assertEqual("READY", instance["state"])
        self.assertEqual(0, instance["pending"])
