"""復元順序・元原文/予約・記録後失敗を実Registryとfake媒体で検証する。"""
from copy import deepcopy
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from .build_inputs import canonical, digest
from .contracts import ContractError
from .postgresql_restore import PostgresqlRestore
from . import test_postgresql_allocation as allocation_tests
from .registry import RegistryError
from .test_postgresql_capacity import fixture as capacity_fixture


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.f = allocation_tests.AllocationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        f = self.f
        self.media = f.root / "restore-media"
        self.media.mkdir()
        self.manifest = dict(dumpSha256="c"*64, plan=dict(runtime=dict(pgRestoreVersion="pg_restore fixture")))
        (self.media/"manifest.json").write_bytes(canonical(self.manifest))
        self.request = dict(f.request, purpose="RESTORE_EMPTY", snapshotSha256=digest(canonical(self.manifest)))
        self.raw = canonical(self.request)
        value, self.approval, _ = capacity_fixture("RESTORE_EMPTY")
        metadata = {k:self.request[k] for k in ("purpose","operationId","target","snapshotSha256")}
        metadata["requestSha256"] = digest(self.raw)
        value["operation"] = deepcopy(metadata)
        self.approval.pop("operation");self.approval.pop("now_ms")
        now = int(time.time()*1000);value.update(measuredAtMs=now-100,expiresAtMs=now+60000)
        self.cap = canonical(value)
        f.backend.restore_settings = dict(snapshotDirectory=str(self.media))
        f.backend._restore_receipt_hash = "d"*64
        f.backend._adopted = None
        self.trace = []
        def adopt(evidence, *, deadline):
            self.trace.append("adopt")
            self.assertEqual(["restore","contents","permissions","adopt"],self.trace)
            f.backend._adopted = dict(status=dict(sha256="e"*64,state=dict(phase=dict(type="game_saved"))),evidence=evidence)
            return deepcopy(f.backend._adopted)
        f.backend.adopt = adopt
        def action(stage):
            def apply(receipt, deadline):
                self.assertTrue(f.backend.active)
                self.trace.append(stage)
                return digest(stage.encode())
            return apply
        self.control = PostgresqlRestore(f.registry,f.backend,restore_media=action("restore"),
            verify_contents=action("contents"),set_permissions=action("permissions"),configure_runtime=action("runtime"))

    def run_restore(self):
        return self.control.restore(self.f.token,self.raw,self.cap,digest(self.cap),
            capacity_approval=self.approval,deadline=time.monotonic()+20)

    def held(self):
        row, refs, instance = self.f.recorded()
        self.assertEqual("RECOVERY_REQUIRED",row["status"])
        self.assertEqual(3,len(refs))
        self.assertEqual(1,instance["pending"])
        self.assertTrue(self.f.backend.created)
        self.assertFalse(self.f.backend.active)
        journal=self.f.root/"manager/operations"/("pg-"+self.request["operationId"])
        self.assertEqual(self.raw,(journal/"request.json").read_bytes())
        self.assertEqual(self.cap,(journal/"capacity.json").read_bytes())

    def test_adopted_receipt_is_new_and_both_targets_remain_reserved(self):
        final = self.run_restore()
        self.assertEqual("ADOPTED",final["state"])
        row,refs,instance=self.f.recorded()
        self.assertEqual("COMPLETED",row["status"]);self.assertEqual(2,len(refs))
        self.assertEqual(0,instance["pending"])
        journal=self.f.root/"manager/operations"/("pg-"+self.request["operationId"])
        self.assertEqual("ALLOCATED_EMPTY",json.loads((journal/"receipt.json").read_bytes())["state"])
        self.assertEqual(final,self.f.control.receipt(self.request["operationId"]))
        with self.assertRaises(ContractError):self.run_restore()

    def test_media_ddl_data_postdata_and_acl_failure_keep_original_and_all_reservations(self):
        for stage in ("restore","contents","permissions"):
            with self.subTest(stage=stage):
                self.setUp()
                def fail(receipt,deadline):raise OSError("専用fake段階失敗")
                self.control.steps=tuple((n,fail if n==stage else callback) for n,callback in self.control.steps)
                with self.assertRaises(OSError):self.run_restore()
                self.assertNotIn("adopt",self.trace);self.held()

    def test_adopt_reply_loss_keeps_target_and_cannot_be_replayed(self):
        real=self.f.backend.adopt
        def lost(*args,**kwargs):real(*args,**kwargs);raise TimeoutError("採用後応答喪失fake")
        self.f.backend.adopt=lost
        with self.assertRaises(TimeoutError):self.run_restore()
        self.held()
        with self.assertRaises(ContractError):self.run_restore()

    def test_capacity_recheck_immediately_before_media(self):
        self.control.steps=(("restore",lambda receipt,deadline: self.fail("容量不足後に媒体実行")),)+self.control.steps[1:]
        real=self.f.backend.verify_placement
        def changed(*args,**kwargs):
            if "initialize" in self.f.backend.calls:raise ContractError("復元直前の別volume不足fake")
            return real(*args,**kwargs)
        self.f.backend.verify_placement=changed
        with self.assertRaises(ContractError):self.run_restore()
        self.held()

    def test_lease_change_during_media_prevents_contents_permissions_and_adopt(self):
        original=self.control.steps[0][1]
        def changed(receipt,deadline):
            result=original(receipt,deadline)
            with self.f.registry.transaction() as c:c.execute("UPDATE instances SET epoch=epoch+1 WHERE id='persistent-01'")
            return result
        self.control.steps=(("restore",changed),)+self.control.steps[1:]
        with self.assertRaises(RegistryError):self.run_restore()
        self.assertEqual(["restore"],self.trace);self.held()

    def test_adopted_receipt_record_failure_does_not_delete_target(self):
        from . import storage
        real=storage.write
        def fail(path,raw):
            if Path(path).name=="adopted-receipt.json":raise OSError("正常記録後receipt公開失敗fake")
            return real(path,raw)
        with patch("dev_server.postgresql_allocation.storage.write",side_effect=fail),self.assertRaises(OSError):
            self.run_restore()
        self.held()


    def test_final_readback_failure_after_registry_completion_keeps_db_generation(self):
        with patch("dev_server.postgresql_restore.PostgresqlAllocation.receipt",side_effect=OSError("完了記録後readback失敗fake")):
            with self.assertRaises(OSError):self.run_restore()
        row,refs,instance=self.f.recorded()
        self.assertEqual("RECOVERY_REQUIRED",row["status"])
        self.assertEqual(2,len(refs))
        self.assertEqual(1,instance["pending"])
        self.assertEqual("RECOVERY_REQUIRED",instance["state"])


    def test_runtime_permissions_failure_after_adopt_keeps_all_reservations(self):
        def failed(receipt,deadline):raise OSError("採用後runtime ACL失敗fake")
        self.control.configure_runtime=failed
        with self.assertRaises(OSError):self.run_restore()
        self.assertEqual(["restore","contents","permissions","adopt"],self.trace)
        self.held()


class RestoreToolLifetimeTests(unittest.TestCase):
    def test_expired_session_before_tool_does_not_launch(self):
        from .postgresql_restore_fixture import _guarded_restore_tool
        from unittest.mock import Mock
        backend=Mock()
        backend.profiles={"maintenance":{}}
        backend.check_session.side_effect=ContractError("session失効fake")
        with patch("dev_server.postgresql_restore_fixture.subprocess.Popen") as launch,self.assertRaises(ContractError):
            _guarded_restore_tool(backend,{},["pg_restore"],time.monotonic()+10,None,None)
        launch.assert_not_called()

    def test_session_loss_during_tool_stops_only_owned_client(self):
        from .postgresql_restore_fixture import _guarded_restore_tool
        from unittest.mock import Mock
        backend=Mock()
        backend.profiles={"maintenance":{}}
        backend.check_session.side_effect=[None,ContractError("媒体中session失効fake")]
        process=Mock()
        process.poll.return_value=None
        process.terminate.side_effect=lambda:setattr(process.poll,"return_value",3)
        process.wait.return_value=3
        with patch("dev_server.postgresql_restore_fixture.subprocess.Popen",return_value=process),self.assertRaises(ContractError):
            _guarded_restore_tool(backend,{},["pg_restore"],time.monotonic()+10,None,None)
        process.terminate.assert_called_once_with()
        process.kill.assert_not_called()
