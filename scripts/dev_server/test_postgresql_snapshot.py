"""実Registryとfake Data sessionで媒体公開・失敗保持・前後照合を確認する。"""

from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import Mock, patch

from .build_inputs import canonical, digest
from .contracts import ContractError
from .local_ipc import make_private
from .postgresql_media import _inventory, verify_snapshot_files
from .postgresql_snapshot import verify_pg_snapshot
from .registry import RegistryError
from .snapshot_data import collect
from . import storage, test_snapshot_control as snapshot_tests
from .test_postgresql_context import vectors


class FakeSnapshot:
    def __init__(self, test):
        self.test = test
        self.settings = dict(binding=test.binding, shop=dict(root=str(test.shop), identity="shop-fixture"))
        self.backend = SimpleNamespace(artifact_id=test.row["artifact"], tools=dict(files={"pg_dump": "a" * 64}),
            verify_placement=lambda *a, **kw: self.step("placement"),
            observe=lambda *a, **kw: deepcopy(test.catalog), runtime_connect=self.connect)
        self.failure = None
        self.active = False
        self.closed = False
        self.calls = []

    def approve_roots(self, roots):
        self.test.assertEqual([self.test.registry.root, self.test.generation], roots[:2])

    def step(self, name):
        if self.test.depth: raise AssertionError("Registry tx内のI/O")
        self.calls.append(name)

    def runtime(self, deadline):
        self.step("runtime")
        return dict(gav="fixture:model:0.4.0", sha256="a" * 64, pgDumpVersion="18.7", pgRestoreVersion="18.7")

    def connect(self, request, enabled, **kwargs):
        self.step("maintenance-on" if enabled else "maintenance-off")
        self.test.assertEqual(request["runtimeRole"], "maintenance")

    @contextmanager
    def session(self, directory, expected, operation, request_hash, runtime, *, deadline):
        self.step("open")
        self.directory = directory
        source = json.loads(expected)
        request = dict(operationId=operation, requestSha256=request_hash, sourceSha256=digest(expected),
                       gameSaved=source["phase"])
        self.maintenance = dict(source, phase=dict(type="maintenance", request=request))
        self.test.current.write_bytes(canonical(self.maintenance))
        self.plan = dict(source=dict(sha256=digest(canonical(self.maintenance)), state=self.maintenance),
            shop=self.settings["shop"], worldFiles=_inventory(self.test.world, world=True),
            shopFiles=_inventory(self.test.shop), runtime=runtime)
        storage.mkdir(directory / ".snapshot-operation")
        raw = canonical(self.plan)
        storage.write(directory / ".snapshot-operation/plan.json", raw)
        self.active = True
        try:
            yield self.plan, digest(raw)
            if self.failure == "close": raise OSError("close failure")
        finally:
            self.active = False
            self.closed = True

    def check(self, deadline):
        self.step("session-check")
        if not self.active: raise ContractError("session ended")

    def archive(self, directory, *, deadline):
        self.step("dump")
        storage.write(directory / "database.dump", b"PGDMP-fixture")
        if self.failure == "dump": raise OSError("dump failure")
        return dict(type="file", sha256=digest(b"PGDMP-fixture"), bytes=len(b"PGDMP-fixture"))

    def complete(self, tool_hash, *, deadline):
        self.step("complete")
        if self.failure == "source":
            self.test.current.write_bytes(b"changed")
            raise ContractError("source changed")
        inner = dict(plan=self.plan, dumpSha256=digest(b"PGDMP-fixture"), dumpBytes=len(b"PGDMP-fixture"), toolResultSha256=tool_hash)
        raw = canonical(inner)
        storage.write(self.directory / "manifest.json", raw)
        state = dict(self.maintenance, phase=dict(type="maintenance_complete",
            request=self.maintenance["phase"]["request"], resultSha256=digest(raw)))
        completed = canonical(state)
        self.test.current.write_bytes(completed)
        if self.failure == "response": raise TimeoutError("complete response lost")
        return raw, completed

    def verify(self, directory, expected_hash, runtime, *, deadline):
        self.step("verify")
        raw = (directory / "manifest.json").read_bytes()
        if digest(raw) != expected_hash: raise ContractError("inner hash")
        inner = json.loads(raw)
        verify_snapshot_files(directory / "world", directory / "shop_data", inner["plan"])
        if digest((directory / "database.dump").read_bytes()) != inner["dumpSha256"]: raise ContractError("dump hash")
        return inner


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.f = snapshot_tests.SnapshotTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.registry = self.f.registry
        self.root = self.f.root
        self.token = self.f.token
        self.generation = self.f.generation
        self.depth = 0
        self.operation = str(uuid.uuid4())
        self.payload = dict(self.token, action="create", snapshotId="pg-snapshot-01")
        with self.registry.transaction(read_only=True) as c:
            self.row = dict(self.registry._instance(c, self.token["instanceId"]))
        self.world = self.generation / "world"
        self.shop = self.generation / "config/SushiEricServerMod/shop_data"
        self.shop.mkdir(exist_ok=True)
        make_private(self.shop, directory=True)
        (self.shop / "empty").mkdir()
        (self.shop / "shop.yml").write_bytes(b"shop-fixture")
        (self.world / "sushieric/run-state-v2").mkdir(parents=True)
        self.current = self.world / "sushieric/run-state-v2/current.json"
        self.binding = dict(connectionReference="fixture", deploymentUuid=str(uuid.uuid4()),
            databaseUuid=str(uuid.uuid4()), worldUuid=str(uuid.uuid4()), generation=self.row["generation"],
            worldRoot=str(self.world), worldIdentity="world-fixture",
            ownershipDirectory=str(self.root / "ownership"), ownershipIdentity="ownership-fixture")
        self.state = dict(binding=self.binding, stateRevision=2,
            phase=dict(type="game_saved", evidence=dict(request=dict(runUuid=str(uuid.uuid4())))))
        self.current.write_bytes(canonical(self.state))
        self.request = dict(databaseName="source_db", maintenanceRole="maintenance", runtimeRole="game")
        self.catalog = dict(oid="1", name="source_db", owner="owner", tablespace="1663", cluster="123", runtimeConnect=False)
        self.backend = FakeSnapshot(self)
        self.backend.settings["connection"] = dict(database="source_db", role="maintenance")
        self.backend.settings.update(allocationOperationId=str(uuid.uuid4()), allocationRequestSha256="a" * 64,
                                     capacityConfirmationSha256="b" * 64)
        approved_settings = deepcopy(self.backend.settings)
        pg = SimpleNamespace(settings=lambda *a: (deepcopy(approved_settings), self.request),
            stopped=lambda *a, **kw: deepcopy(self.state), _allocation=lambda *a: ({}, dict(database=self.catalog)))
        self.registry.runtime.postgresql[self.row["id"]] = pg
        self.registry.snapshot.configure_postgresql(self.row["id"], self.backend,
            capacity_raw=b"capacity", capacity_sha256=digest(b"capacity"),
            capacity_approval=dict(cluster_reference="fixture", placements={}), timeout_seconds=60)
        self.control = self.registry.snapshot.postgresql[self.row["id"]]
        self.capacity = patch.object(self.control, "_capacity", side_effect=lambda *a: self.backend.step("capacity"))
        self.capacity.start()
        self.addCleanup(self.capacity.stop)
        # M本人認証は別試験。ここでは認証済み停止点を前提にRegistry/媒体の寿命を試験する。
        self.auth = patch.object(self.control, "_saved", return_value=(b"fixed-save-request", b"fixed-save-response"))
        self.auth.start()
        self.addCleanup(self.auth.stop)
        manifest = dict(artifactId=self.row["artifact"], schemaVersion=3, layoutId="sushieric-generation-postgresql-v1")
        verify = patch("dev_server.postgresql_snapshot.verify_bundle", return_value=manifest)
        verify.start()
        self.addCleanup(verify.stop)
        original = self.registry.transaction
        @contextmanager
        def transaction(*args, **kwargs):
            with original(*args, **kwargs) as c:
                self.depth += 1
                try: yield c
                finally: self.depth -= 1
        self.registry.transaction = transaction

    def capture(self):
        return self.registry.snapshot.execute(self.payload, operation_id=self.operation)

    def records(self):
        with self.registry.transaction(read_only=True) as c:
            row = dict(self.registry._instance(c, self.row["id"]))
            operation = c.execute("SELECT * FROM snapshot_operations WHERE id=?", (self.operation,)).fetchone()
            reservations = list(c.execute("SELECT * FROM reservations WHERE operation=?", (self.operation,)))
        return row, operation, reservations

    def test_complete_media_registered_after_session_close(self):
        result = self.capture()
        self.assertTrue(self.backend.closed)
        self.assertTrue(result["verified"])
        row, operation, reservations = self.records()
        self.assertEqual(("LEASED_STOPPED", 0, "COMPLETED", []), (row["state"], row["pending"], operation["status"], reservations))
        media = self.root / "snapshots/pg-snapshot-01"
        manifest = verify_pg_snapshot(media, self.backend, expected_hash=result["manifestHash"], deadline=time.monotonic()+10)
        self.assertEqual(manifest["schemaVersion"], 2)
        self.assertNotIn("world/level.dat", {item["path"] for item in manifest["files"]})
        self.assertTrue((media / "postgresql/world/level.dat").exists())
        self.assertTrue((media / "postgresql/shop_data/empty").is_dir())
        self.assertFalse((media / "data/postgresql.json").exists())
        self.assertLess(self.backend.calls.index("dump"), self.backend.calls.index("complete"))
        self.assertEqual(self.backend.calls.count("maintenance-on"), 1)
        self.assertEqual(self.backend.calls.count("maintenance-off"), 1)

    def test_dump_response_close_and_source_failures_keep_source_target_reservations(self):
        for failure in ("dump", "response", "close", "source"):
            if failure != "dump":
                # 各失敗を別TestCaseの専用一時rootで再現する。
                f = SnapshotTests()
                f.setUp()
            else: f = self
            try:
                f.backend.failure = failure
                with self.subTest(failure=failure), self.assertRaises((OSError, ContractError)):
                    f.capture()
                row, operation, reservations = f.records()
                self.assertEqual(("RECOVERY_REQUIRED", 1, "RECOVERY_REQUIRED", 5),
                                 (row["state"], row["pending"], operation["status"], len(reservations)))
                self.assertTrue((f.root / ("snapshots/.staging-" + f.operation)).exists())
                self.assertTrue(f.world.exists())
                self.assertTrue(f.backend.closed)
                with f.registry.transaction(read_only=True) as c:
                    self.assertIsNone(c.execute("SELECT * FROM snapshots WHERE id=?", (f.payload["snapshotId"],)).fetchone())
            finally:
                if f is not self: f.doCleanups()

    def test_capacity_shortage_is_rejected_before_snapshot_reservation(self):
        with patch.object(self.control, "_capacity", side_effect=ContractError("no space")):
            with self.assertRaises(ContractError): self.capture()
        row, operation, reservations = self.records()
        self.assertEqual(row["state"], "LEASED_STOPPED")
        self.assertIsNone(operation)
        self.assertFalse(reservations)
        self.assertNotIn("open", self.backend.calls)

    def test_omitted_manager_root_does_not_allow_real_credential_files_into_media(self):
        from .postgresql_snapshot_backend import PostgresqlSnapshotBackend
        from .postgresql_secrets import credentials
        from . import test_postgresql_snapshot_backend as backend_tests
        fixture = backend_tests.SnapshotBackendTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        underlying = fixture.backend
        vault = self.generation / "config/SushiEricServerMod/player_data/vault"
        storage.mkdir(vault)
        secret, passfile = vault / "settings.json", vault / "connection.data"
        storage.write(secret, b"dedicated-fixture-password")
        settings = deepcopy(fixture.settings)
        settings.update(binding=self.binding, shop=self.backend.settings["shop"],
            allocationOperationId=self.backend.settings["allocationOperationId"],
            allocationRequestSha256=self.backend.settings["allocationRequestSha256"],
            capacityConfirmationSha256=self.backend.settings["capacityConfirmationSha256"],
            secretRoot=str(vault), secretFile=str(secret))
        settings["connection"].update(database="source_db", role="maintenance")
        storage.write(passfile, (":".join(settings["connection"][k] for k in ("host", "port", "database", "role"))
            + ":dedicated-fixture-password\n").encode())
        underlying.data_roots = [self.root / "pg-data"]
        underlying.profiles["maintenance"] = {k: deepcopy(settings[k]) for k in ("connection", "secretRoot", "secretFile")}
        underlying.profiles["maintenance"]["passfile"] = str(passfile)
        approved = PostgresqlSnapshotBackend(underlying, settings, digest(canonical(settings)))
        # 元probeと同じく実ACL/passfile検査を通す。秘密本文は出力しない。
        with credentials(approved.settings, str(passfile), data_roots=underlying.data_roots):
            self.backend.settings = approved.settings
            self.backend.approve_roots = approved.approve_roots
            with self.assertRaisesRegex(ContractError, "分離"):
                self.capture()
        row, operation, refs = self.records()
        self.assertIsNone(operation)
        self.assertEqual([], refs)
        self.assertEqual(("LEASED_STOPPED", 0), (row["state"], row["pending"]))
        self.assertFalse((self.root / "snapshots" / self.payload["snapshotId"]).exists())
        self.assertFalse((self.root / ("snapshots/.staging-" + self.operation)).exists())
        self.assertEqual(b"dedicated-fixture-password", secret.read_bytes())

    def test_real_roots_are_required_before_reservation_or_media(self):
        with patch.object(self.backend, "approve_roots", side_effect=ContractError("秘密分離fixture")) as approve:
            with self.assertRaisesRegex(ContractError, "秘密分離"):
                self.capture()
        approve.assert_called_once_with([self.registry.root, self.generation])
        row, operation, reservations = self.records()
        self.assertEqual("LEASED_STOPPED", row["state"])
        self.assertEqual(0, row["pending"])
        self.assertIsNone(operation)
        self.assertEqual([], reservations)
        self.assertFalse((self.root / ("snapshots/.staging-" + self.operation)).exists())
        self.assertFalse((self.root / ("manager/operations/snapshot-" + self.operation)).exists())
        self.assertEqual([], self.backend.calls)

    def test_wrong_db_rejected_before_any_database_action(self):
        self.backend.settings["connection"]["database"] = "other_db"
        with self.assertRaisesRegex(ContractError, "DB/role"): self.capture()
        self.assertFalse(self.backend.calls)

    def test_missing_independent_backend_and_candidate_are_rejected(self):
        self.registry.snapshot.postgresql.clear()
        with self.assertRaises(RegistryError): self.capture()
        self.registry.snapshot.postgresql[self.row["id"]] = self.control
        with self.assertRaises((RegistryError, ContractError)):
            self.registry.snapshot.execute(dict(self.payload, action="candidate", sourceSnapshotId="source"), operation_id=self.operation)
        self.assertNotIn("open", self.backend.calls)

    def test_corrupt_dump_and_wrong_registered_manifest_are_rejected(self):
        result = self.capture()
        media = self.root / "snapshots/pg-snapshot-01"
        (media / "postgresql/database.dump").write_bytes(b"PGDMP-corrupt")
        with self.assertRaises(ContractError):
            verify_pg_snapshot(media, self.backend, expected_hash=result["manifestHash"], deadline=time.monotonic()+10)
        with self.assertRaises(ContractError):
            verify_pg_snapshot(media, self.backend, expected_hash="0" * 64, deadline=time.monotonic()+10)

    def test_old_capture_entry_rejects_pg_runtime_without_registration(self):
        self.registry.snapshot.postgresql.clear()
        self.registry.runtime.postgresql.clear()
        manifest = dict(schemaVersion=3, artifactId=self.row["artifact"])
        with patch("dev_server.snapshot_control.verify_bundle", return_value=manifest):
            with self.assertRaisesRegex(RegistryError, "PG runtime"): self.capture()
        self.assertIsNone(self.records()[1])

    def test_old_candidate_entry_rejects_pg_media(self):
        self.registry.snapshot.postgresql.clear()
        self.registry.runtime.postgresql.clear()
        payload = dict(self.payload, action="candidate", sourceSnapshotId="pg-source")
        with patch.object(self.registry.snapshot, "_registered", return_value=dict(schemaVersion=2)):
            with self.assertRaisesRegex(RegistryError, "旧candidate"):
                self.registry.snapshot.execute(payload, operation_id=self.operation)
        self.assertIsNone(self.records()[1])

    def test_dry_run_has_no_jvm_probe_or_operation_side_effect(self):
        pg = self.registry.runtime.postgresql[self.row["id"]]
        pg.stopped = Mock(side_effect=AssertionError("dry-run JVM probe"))
        before = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        result = self.registry.snapshot.execute(self.payload, operation_id=self.operation, dry_run=True)
        self.assertTrue(result["dryRun"])
        self.assertEqual(before, sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*")))
        self.assertIsNone(self.records()[1])
        pg.stopped.assert_not_called()

    def test_allocation_origin_mismatch_is_rejected_before_database_action(self):
        self.backend.settings["allocationRequestSha256"] = "0" * 64
        with self.assertRaisesRegex(ContractError, "由来"): self.capture()
        self.assertFalse(self.backend.calls)
        self.assertIsNone(self.records()[1])

    def test_capacity_expiry_after_maintenance_keeps_reservations(self):
        calls = 0
        def capacity(*args):
            nonlocal calls
            calls += 1
            if calls == 2: raise ContractError("expired after open")
        with patch.object(self.control, "_capacity", side_effect=capacity):
            with self.assertRaises(ContractError): self.capture()
        row, operation, held = self.records()
        self.assertEqual((row["state"], operation["status"], len(held)), ("RECOVERY_REQUIRED", "RECOVERY_REQUIRED", 5))
        self.assertTrue(self.backend.closed)
        self.assertNotIn("dump", self.backend.calls)

    def test_new_game_dirty_and_pending_points_are_rejected_before_open(self):
        for phase in ("new_game", "game_dirty", "maintenance", "maintenance_pending", "offline_pending"):
            self.state["phase"]["type"] = phase
            self.current.write_bytes(canonical(self.state))
            with self.subTest(phase=phase), self.assertRaises(ContractError): self.capture()
        self.assertNotIn("open", self.backend.calls)
        self.assertIsNone(self.records()[1])

    def test_failure_after_media_publication_keeps_unregistered_media_and_reservations(self):
        original = verify_pg_snapshot
        def fail(path, *args, **kwargs):
            value = original(path, *args, **kwargs)
            if path.name == self.payload["snapshotId"]: raise OSError("published readback failure")
            return value
        with patch("dev_server.postgresql_snapshot.verify_pg_snapshot", side_effect=fail):
            with self.assertRaises(OSError): self.capture()
        row, operation, held = self.records()
        self.assertEqual((row["state"], operation["status"], len(held)), ("RECOVERY_REQUIRED", "RECOVERY_REQUIRED", 5))
        self.assertTrue((self.root / "snapshots/pg-snapshot-01/COMPLETE").exists())
        with self.registry.transaction(read_only=True) as c:
            self.assertIsNone(c.execute("SELECT * FROM snapshots WHERE id=?", (self.payload["snapshotId"],)).fetchone())

    def test_actual_saved_wire_request_must_match_data_normal_point(self):
        self.auth.stop()
        pair = next(p for p in vectors()["sessions"][0]["pairs"] if p["name"] == "SAVE_REQUESTED")
        request = bytes.fromhex(pair["request"]["frameHex"])[4:]
        response = bytes.fromhex(pair["response"]["frameHex"])[4:]
        from . import mod_control_wire as wire
        message = wire.decode_frame_v3(bytes.fromhex(pair["request"]["frameHex"]))
        requested = wire._inner(message["payload"], "requestJson", "requestSha256")["request"]
        managed = dict(operationId=message["operationId"], requestBodySha256=digest(request),
            responseBodySha256=digest(response), descriptorSha256=message["descriptorSha256"])
        row = dict(self.row, runtime_proof=json.dumps(dict(managedSave=managed)))
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)", (message["operationId"], digest(request),
                "mod-control/SAVE_REQUESTED", row["id"], "COMPLETED",
                json.dumps(dict(requestBodyUtf8=request.decode(), responseBodyUtf8=response.decode()))))
        state = dict(phase=dict(type="game_saved", evidence=dict(request=requested)))
        self.assertEqual((request, response), self.control._saved(row, state))
        state["phase"]["evidence"]["request"] = dict(requested, saveUuid=str(uuid.uuid4()))
        with self.assertRaisesRegex(ContractError, "正常保存"):
            self.control._saved(row, state)


if __name__ == "__main__":
    unittest.main()
