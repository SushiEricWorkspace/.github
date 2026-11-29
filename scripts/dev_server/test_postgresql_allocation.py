"""実Registryと失敗注入backendで割当予約・前後照合・不明時保持を検証する。"""

from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import time
import unittest
import uuid

from .build_inputs import canonical, digest
from .contracts import ContractError
from .postgresql_allocation import PostgresqlAllocation
from .registry import RegistryError
from .test_postgresql_capacity import fixture as capacity_fixture
from .test_supervisor import RegistryFixture


class FakeBackend:
    def __init__(self):
        self.calls, self.created, self.active = [], False, False
        self.fault = lambda stage: None

    def step(self, name):
        self.calls.append(name)
        self.fault(name)

    def approve(self, *args, **kwargs): self.step("approve")
    def verify_placement(self, *args, **kwargs): self.step("placement")
    def before_create(self, *args, **kwargs):
        self.step("before")
        if self.created: raise ContractError("既存target")
        return dict(absent=True)
    def create_closed(self, *args, **kwargs):
        self.created = True
        self.step("create")
    def observe(self, request, **kwargs):
        self.step("observe")
        return dict(oid=42, name=request["databaseName"], owner=request["ownerRole"], tablespace=1663, runtimeConnect=False)
    @contextmanager
    def initialize(self, request, *args, **kwargs):
        self.step("initialize")
        self.active = True
        try: yield dict(purpose=request["purpose"], publicDataReceipt="fixture")
        finally:
            self.active = False
            self.step("close")


class AllocationTests(RegistryFixture, unittest.TestCase):
    def setUp(self):
        RegistryFixture.setUp(self)
        self.token = self.acquire()
        self.backend = FakeBackend()
        self.control = PostgresqlAllocation(self.registry, self.backend)
        self.generation = str(uuid.uuid4())
        self.request = dict(format=1, purpose="NEW_GAME", operationId=str(uuid.uuid4()),
            target=dict(deploymentUuid=str(uuid.uuid4()), databaseUuid=str(uuid.uuid4()), worldUuid=str(uuid.uuid4()), generation=self.generation),
            snapshotSha256=None, databaseName="fixture_db", ownerRole="fixture_owner", maintenanceRole="fixture_maintenance",
            runtimeRole="fixture_game", worldRoot=str(self.root / "instances/persistent-01/generations" / self.generation / "world"),
            ownershipDirectory=str(self.root / "ownership"), artifactId="a" * 64)

    def allocate(self, *, purpose=None):
        if purpose is not None:
            self.request["purpose"] = purpose
            self.request["snapshotSha256"] = "b" * 64 if purpose == "RESTORE_EMPTY" else None
        raw = canonical(self.request)
        value, approval, live = capacity_fixture(self.request["purpose"])
        self.live = live
        metadata = {name: self.request[name] for name in ("purpose", "operationId", "target", "snapshotSha256")}
        metadata["requestSha256"] = digest(raw)
        value["operation"] = approval["operation"] = deepcopy(metadata)
        now = int(time.time() * 1000)
        value.update(measuredAtMs=now - 100, expiresAtMs=now + 60000)
        approval.pop("operation")
        approval.pop("now_ms")
        capacity_raw = canonical(value)
        return self.control.allocate(self.token, raw, capacity_raw, digest(capacity_raw),
            capacity_approval=approval, deadline=time.monotonic() + 20)

    def recorded(self):
        with self.registry.transaction(read_only=True) as connection:
            operation = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (self.request["operationId"],)).fetchone()
            reservations = connection.execute("SELECT * FROM reservations WHERE operation=?", (self.request["operationId"],)).fetchall()
            row = connection.execute("SELECT * FROM instances WHERE id='persistent-01'").fetchone()
            return operation, reservations, row

    def test_new_game_immutable_receipt_and_no_active_switch_or_reexecution(self):
        with self.allocate() as receipt:
            self.assertTrue(self.backend.active)
            self.assertEqual("NEW_GAME", receipt["operation"]["purpose"])
            self.assertEqual("ALLOCATED", self.recorded()[0]["status"])
            receipt["artifactId"] = "caller-change"
        self.assertFalse(self.backend.active)
        operation, reservations, row = self.recorded()
        self.assertEqual("COMPLETED", operation["status"])
        self.assertEqual(2, len(reservations))
        self.assertIsNone(row["generation"])
        self.assertEqual(0, row["pending"])
        self.assertEqual("a" * 64, self.control.receipt(self.request["operationId"])["artifactId"])
        with self.assertRaises(ContractError):
            with self.allocate(): self.fail("再実行を受け付けました")

    def test_restore_receipt_is_held_only_inside_same_session_then_target_retained(self):
        with self.allocate(purpose="RESTORE_EMPTY") as receipt:
            self.assertTrue(self.backend.active)
            self.assertEqual("RESTORE_EMPTY", receipt["data"]["purpose"])
            self.assertEqual("b" * 64, receipt["operation"]["snapshotSha256"])
        self.assertFalse(self.backend.active)
        self.assertEqual("CLOSED_RETAINED", self.recorded()[0]["status"])
        with self.assertRaises(ContractError):
            with self.allocate(): self.fail("close済みtargetを再使用しました")

    def test_sql_failure_preserves_target_original_and_all_reservations(self):
        self.backend.fault = lambda stage: (_ for _ in ()).throw(OSError("SQL応答喪失fixture")) if stage == "create" else None
        with self.assertRaises(OSError):
            with self.allocate(): self.fail("失敗を成功扱いしました")
        operation, reservations, row = self.recorded()
        self.assertEqual("RECOVERY_REQUIRED", operation["status"])
        self.assertTrue(self.backend.created)
        self.assertEqual(3, len(reservations))
        self.assertEqual(1, row["pending"])
        journal = self.root / "manager/operations" / ("pg-" + self.request["operationId"])
        self.assertTrue((journal / "request.json").is_file())
        self.assertTrue((journal / "capacity.json").is_file())

    def test_data_failure_after_db_creation_is_retained(self):
        self.backend.fault = lambda stage: (_ for _ in ()).throw(OSError("Data失敗fixture")) if stage == "initialize" else None
        with self.assertRaises(OSError):
            with self.allocate(): pass
        self.assertTrue(self.backend.created)
        self.assertEqual("RECOVERY_REQUIRED", self.recorded()[0]["status"])
        self.assertEqual(3, len(self.recorded()[1]))

    def test_response_loss_after_recording_is_unknown_and_never_replayed(self):
        with self.assertRaises(OSError):
            with self.allocate():
                raise OSError("記録後応答喪失fixture")
        operation, reservations, row = self.recorded()
        self.assertEqual("RECOVERY_REQUIRED", operation["status"])
        self.assertEqual(3, len(reservations))
        self.assertEqual(1, row["pending"])
        journal = self.root / "manager/operations" / ("pg-" + self.request["operationId"])
        self.assertTrue((journal / "receipt.json").exists())
        with self.assertRaises(ContractError): self.control.receipt(self.request["operationId"])

    def test_close_failure_keeps_session_result_unknown(self):
        self.backend.fault = lambda stage: (_ for _ in ()).throw(OSError("close失敗fixture")) if stage == "close" else None
        with self.assertRaises(OSError):
            with self.allocate(): pass
        self.assertEqual("RECOVERY_REQUIRED", self.recorded()[0]["status"])
        self.assertEqual(3, len(self.recorded()[1]))

    def test_lease_changed_during_io_cannot_publish_success(self):
        self.backend.fault = lambda stage: setattr(self, "now", 121) if stage == "initialize" else None
        with self.assertRaises(RegistryError):
            with self.allocate(): self.fail("期限切れ貸出を確定しました")
        self.assertEqual("RECOVERY_REQUIRED", self.recorded()[0]["status"])
        self.assertEqual(3, len(self.recorded()[1]))

    def test_changed_database_oid_after_data_operation_is_not_published(self):
        original = self.backend.observe
        def observe(request, **kwargs):
            value = original(request, **kwargs)
            if self.backend.calls.count("observe") > 1: value["oid"] = 99
            return value
        self.backend.observe = observe
        with self.assertRaisesRegex(ContractError, "生成識別"):
            with self.allocate(): self.fail("別OIDを確定しました")
        self.assertEqual("RECOVERY_REQUIRED", self.recorded()[0]["status"])
        self.assertEqual(3, len(self.recorded()[1]))

    def test_capacity_drop_after_database_change_retains_target(self):
        def fault(stage):
            if stage == "initialize":
                for volume in self.live.values(): volume.update(freeBytes=0, usedBytes=1000)
        self.backend.fault = fault
        with self.assertRaisesRegex(ContractError, "空き容量"):
            with self.allocate(): self.fail("容量低下を確定しました")
        self.assertTrue(self.backend.created)
        self.assertEqual("RECOVERY_REQUIRED", self.recorded()[0]["status"])

    def test_shared_cluster_reservation_rejects_other_instance_before_create(self):
        other_id = next(item["instanceId"] for item in self.registry.inventory["instances"] if item["instanceId"] != "persistent-01")
        other_token = self.acquire(other_id, "acquire-other")
        other_backend = FakeBackend()
        with self.allocate():
            original = self.token, self.request, self.control
            self.token = other_token
            self.request = dict(self.request, operationId=str(uuid.uuid4()))
            self.request["target"] = dict(self.request["target"], generation=str(uuid.uuid4()))
            self.request["worldRoot"] = str(self.root / "instances" / other_id / "generations" / self.request["target"]["generation"] / "world")
            self.control = PostgresqlAllocation(self.registry, other_backend)
            try:
                with self.assertRaisesRegex(ContractError, "予約中"):
                    with self.allocate(): self.fail("共有clusterを二重取得しました")
            finally:
                self.token, self.request, self.control = original
        self.assertNotIn("create", other_backend.calls)

    def test_changed_pending_cannot_publish_success(self):
        def fault(stage):
            if stage == "initialize":
                with self.registry.transaction() as connection:
                    connection.execute("UPDATE instances SET pending=2 WHERE id='persistent-01'")
        self.backend.fault = fault
        with self.assertRaisesRegex(ContractError, "pending"):
            with self.allocate(): self.fail("変更されたpendingを確定しました")
        self.assertEqual("RECOVERY_REQUIRED", self.recorded()[0]["status"])
        self.assertEqual(3, len(self.recorded()[1]))

    def test_changed_reservation_cannot_publish_success(self):
        def fault(stage):
            if stage == "initialize":
                with self.registry.transaction() as connection:
                    connection.execute("UPDATE reservations SET epoch=epoch+1 WHERE operation=?",
                                       (self.request["operationId"],))
        self.backend.fault = fault
        with self.assertRaisesRegex(ContractError, "予約"):
            with self.allocate(): self.fail("別epochの予約を確定しました")
        self.assertEqual("RECOVERY_REQUIRED", self.recorded()[0]["status"])
        self.assertEqual(3, len(self.recorded()[1]))

    def test_receipt_mutation_inside_scope_is_retained_as_unknown(self):
        with self.assertRaisesRegex(ContractError, "receipt"):
            with self.allocate():
                path = self.root / "manager/operations" / ("pg-" + self.request["operationId"]) / "receipt.json"
                path.write_bytes(b"{}")
        self.assertEqual("RECOVERY_REQUIRED", self.recorded()[0]["status"])
        self.assertEqual(3, len(self.recorded()[1]))


if __name__ == "__main__":
    unittest.main()
