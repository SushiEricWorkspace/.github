"""実Registryと専用fakeでPG世代予約・前後照合・未知結果保持を検証する。"""

from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch

from .build_inputs import canonical, digest, regular_bytes
from .contracts import ContractError, POSTGRESQL_LAYOUT_ID
from .local_ipc import make_private
from .postgresql_allocation import PostgresqlAllocation
from .postgresql_backend import PostgresqlBackend
from .registry import RegistryError
from . import test_postgresql_allocation as allocation_fixture
from .test_postgresql_context import settings_fixture, vectors
from .test_supervisor import RegistryFixture


class RuntimeBackend(allocation_fixture.FakeBackend):
    def __init__(self, test):
        super().__init__()
        self.test = test
        self.artifact_id = test.request["artifactId"]
        self.connection_reference = "fixture"
        _, settings = settings_fixture("Windows" if os.name == "nt" else "Darwin")
        connection = dict(settings["connection"], role=test.request["maintenanceRole"])
        self.profiles = dict(maintenance=dict(connection=connection))
        self.game = dict(connection=dict(connection, role=test.request["runtimeRole"]),
            secretRoot=settings["secretRoot"], secretFile=settings["secretFile"], passfile=settings["secretRoot"] + "/pass")
        self.connected = False
        self.live_writer = False
        self.binding = dict(connectionReference="fixture", **test.request["target"],
            worldRoot=test.request["worldRoot"], worldIdentity="fixture-world",
            ownershipDirectory=test.request["ownershipDirectory"], ownershipIdentity="fixture-owner")

    def step(self, name):
        if getattr(self.test, "depth", 0):
            raise AssertionError("Registry tx内の外部I/O: " + name)
        super().step(name)

    @contextmanager
    def initialize(self, request, metadata, capacity_hash, *args, **kwargs):
        self.step("initialize")
        self.state = dict(format=2, storageContractVersion=2, backend="postgresql", schemaVersion=1,
            binding=self.binding, stateRevision=0, phase=dict(type="new_game",
            operationId=request["operationId"], requestSha256=metadata["requestSha256"],
            capacityConfirmationSha256=capacity_hash, migrationChecksum=1, database=dict(revision=0)))
        yield dict(purpose="NEW_GAME", status=dict(state=deepcopy(self.state)))

    def runtime_host(self, mode, settings, *, deadline, shop=None):
        self.step(mode)
        if mode == "lookup":
            return dict(format=1, binding=deepcopy(self.binding), shop=dict(root=str(shop), identity="fixture-shop"),
                allocationOperationId=settings["operationId"], allocationRequestSha256=settings["requestSha256"],
                capacityConfirmationSha256=settings["capacityConfirmationSha256"], connection=deepcopy(settings["connection"]),
                secretRoot=settings["secretRoot"], secretFile=settings["secretFile"])
        if self.live_writer:
            raise ContractError("live world lock fixture")
        return deepcopy(self.state)

    def observe(self, request, *, deadline, connected=False):
        value = super().observe(request, deadline=deadline)
        value["runtimeConnect"] = self.connected
        if connected is not None and connected != self.connected:
            raise ContractError("CONNECT fixture")
        return value

    def runtime_connect(self, request, enabled, *, expected_database, deadline):
        self.connected = enabled
        self.step("grant" if enabled else "revoke")
        value = self.observe(request, deadline=deadline, connected=enabled)
        if any(value[k] != expected_database[k] for k in ("oid", "name", "owner", "tablespace", "cluster")):
            raise ContractError("OID fixture")
        return value


class PostgresqlRuntimeTests(RegistryFixture, unittest.TestCase):
    def setUp(self):
        allocation_fixture.AllocationTests.setUp(self)
        self.backend = RuntimeBackend(self)
        self.control = PostgresqlAllocation(self.registry, self.backend)
        allocate = self.control.allocate
        def capture(*args, **kwargs):
            self.approval = deepcopy(kwargs["capacity_approval"])
            return allocate(*args, **kwargs)
        self.control.allocate = capture
        with allocation_fixture.AllocationTests.allocate(self):
            pass
        self.backend.calls.clear()
        self.depth = 0
        transaction = self.registry.transaction
        @contextmanager
        def tracked(*args, **kwargs):
            with transaction(*args, **kwargs) as connection:
                self.depth += 1
                try:
                    yield connection
                finally:
                    self.depth -= 1
        self.registry.transaction = tracked
        self.registry.runtime.configure_postgresql("persistent-01", self.backend, self.backend.game,
            capacity_approval=self.approval, prepare_timeout_seconds=60)
        self.pg = self.registry.runtime.postgresql["persistent-01"]
        self.manifest = dict(schemaVersion=3, artifactId="a" * 64, layoutId=POSTGRESQL_LAYOUT_ID, files=[])
        bundle = self.root / "artifacts" / self.manifest["artifactId"]
        bundle.mkdir(parents=True)
        (bundle / "runtime.json").write_bytes(canonical(self.manifest))
        (bundle / "COMPLETE").write_text(self.manifest["artifactId"], encoding="utf-8")
        def verify(path):
            if self.depth:
                raise AssertionError("Registry tx内のbundle I/O")
            return deepcopy(self.manifest)
        mock = patch("dev_server.postgresql_runtime.verify_bundle", side_effect=verify)
        mock.start()
        self.addCleanup(mock.stop)
        self.payload = dict(self.token, artifactId="a" * 64, generationId=self.generation,
            acceptEula=True, seed=7, allocationOperationId=self.request["operationId"])
        self.destination = Path(self.request["worldRoot"]).parent
        self.prepare_id = "pg-prepare-fixture"

    def prepare(self, dry=False):
        return self.registry.execute("prepare", self.payload, operation_id=self.prepare_id, dry_run=dry)

    def row(self):
        with self.registry.transaction(read_only=True) as connection:
            return dict(self.registry._instance(connection, "persistent-01"))

    def operation(self):
        with self.registry.transaction(read_only=True) as connection:
            item = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (self.prepare_id,)).fetchone()
            return None if item is None else dict(item)

    def references(self):
        with self.registry.transaction(read_only=True) as connection:
            return {r["reference"] for r in connection.execute("SELECT reference FROM reservations WHERE operation=?",
                (self.request["operationId"],))}

    def executable_runtime(self):
        bundle = self.root / "artifacts" / self.manifest["artifactId"]
        files = [("jdk/bin/java", b"fixed-java", 0o755),
                 ("native/jna/darwin-cache", b"fixed-cache", 0o700),
                 ("launch/input.cfg", b"fixed-input", 0o644)]
        for name, raw, mode in files:
            path = bundle / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            path.chmod(mode)
            self.manifest["files"].append(dict(path=name, sha256=digest(raw), size=len(raw)))
        return files

    def test_snapshot_completed_point_is_normal_but_pending_and_dirty_are_not(self):
        self.prepare()
        self.backend.state["stateRevision"] = 10
        for phase in ("game_saved", "offline_edited", "maintenance_complete"):
            self.backend.state["phase"] = dict(type=phase)
            with self.subTest(phase=phase):
                self.assertEqual(phase, self.pg.stopped(self.row(), self.destination, time.monotonic()+20)["phase"]["type"])
        for phase in ("game_dirty", "maintenance_pending", "maintenance", "offline_pending"):
            self.backend.state["phase"] = dict(type=phase)
            with self.subTest(phase=phase), self.assertRaises(ContractError):
                self.pg.stopped(self.row(), self.destination, time.monotonic()+20)

    @unittest.skipIf(os.name == "nt", "POSIX世代実行bit専用")
    def test_prepare_preserves_private_jdk_and_native_executable_modes(self):
        files = self.executable_runtime()
        self.assertTrue(self.prepare()["prepared"])
        for name, raw, mode in files:
            path = self.destination / "runtime" / name
            self.assertEqual(raw, path.read_bytes())
            self.assertEqual(0o700 if mode & 0o100 else 0o600, path.stat().st_mode & 0o777)
            self.assertEqual(1, path.stat().st_nlink)

    @unittest.skipIf(os.name == "nt", "POSIX世代実行bit専用")
    def test_executable_mode_failure_keeps_allocation_and_unpublished_generation(self):
        self.executable_runtime()
        before = self.references()
        with patch("dev_server.postgresql_runtime.make_private", side_effect=OSError("実行bit設定失敗")):
            with self.assertRaisesRegex(OSError, "実行bit設定失敗"):
                self.prepare()
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
        self.assertEqual("RECOVERY_REQUIRED", self.operation()["status"])
        self.assertEqual(before, self.references())
        self.assertTrue((self.destination / "runtime/jdk/bin/java").is_file())
        self.assertFalse((self.destination.parent.parent / "active.json").exists())

    def test_restore_prepare_preserves_portable_seed_and_replaces_only_registered_active(self):
        self.adopted_restore_fixture()
        active = self.destination.parent.parent / "active.json"
        old = self.destination.parent / "old-generation"
        old.mkdir()
        (old / "retained").write_bytes(b"old-world")
        active.write_bytes(canonical(dict(version=1, generationId="old-generation", artifactId="a"*64)))
        make_private(active)
        old_raw = active.read_bytes()
        with self.registry.transaction() as c:
            c.execute("UPDATE instances SET generation='old-generation',artifact=?,run_id='old-run',runtime_proof='old-proof',clean_proof='old-clean' WHERE id='persistent-01'", ("a"*64,))
        self.token["expectedGeneration"] = self.payload["expectedGeneration"] = "old-generation"
        journal = self.root / "manager/operations" / ("pg-" + self.request["operationId"])
        receipt = json.loads((journal / "adopted-receipt.json").read_bytes())
        receipt["token"] = deepcopy(self.token)
        raw = canonical(receipt)
        (journal / "adopted-receipt.json").write_bytes(raw)
        with self.registry.transaction() as c:
            row = c.execute("SELECT response FROM runtime_operations WHERE id=?", (self.request["operationId"],)).fetchone()
            response = json.loads(row["response"]); response["receiptSha256"] = digest(raw)
            fingerprint = digest(canonical(dict(requestSha256=digest((journal / "request.json").read_bytes()),
                token=self.token, capacityConfirmationSha256=receipt["capacityConfirmationSha256"])))
            c.execute("UPDATE runtime_operations SET response=?,fingerprint=? WHERE id=?", (json.dumps(response), fingerprint, self.request["operationId"]))
        with patch.object(self.registry.runtime, "_active_generation", return_value=old):
            result = self.pg.prepare(self.payload, self.prepare_id, initial_data={
                "server.properties": b"level-name=world\nlevel-seed=123\nmotd=restored\n", "ops.json": b"[]"})
        self.assertTrue(result["prepared"])
        self.assertNotEqual(old_raw, active.read_bytes())
        self.assertEqual(b"old-world", (old / "retained").read_bytes())
        self.assertIn(b"level-seed=123", (self.destination / "server.properties").read_bytes())
        self.assertEqual(b"[]", (self.destination / "ops.json").read_bytes())
        for field in ("run_id", "runtime_proof", "clean_proof"): self.assertIsNone(self.row()[field])

    def test_restore_prepare_requires_leased_stopped_even_with_adopted_receipt(self):
        self.adopted_restore_fixture()
        with self.registry.transaction() as c:
            c.execute("UPDATE instances SET state='READY' WHERE id='persistent-01'")
        with self.assertRaisesRegex(ContractError, "停止済み"):
            self.pg.prepare(self.payload, self.prepare_id, initial_data={})
        self.assertIsNone(self.operation())
        self.assertFalse((self.destination / "runtime").exists())

    def test_restore_prepare_respects_shorter_parent_deadline_before_io(self):
        self.adopted_restore_fixture()
        with self.assertRaises(ContractError):
            self.pg.prepare(self.payload, self.prepare_id, initial_data={}, deadline=time.monotonic()-1)
        self.assertFalse((self.destination / "runtime").exists())
        self.assertIsNone(self.operation())

    def adopted_restore_fixture(self):
        journal = self.root / "manager/operations" / ("pg-" + self.request["operationId"])
        receipt = json.loads((journal / "receipt.json").read_bytes())
        self.request.update(purpose="RESTORE_EMPTY", snapshotSha256="b"*64)
        raw = canonical(self.request)
        metadata = {k:self.request[k] for k in ("purpose","operationId","target","snapshotSha256")}
        metadata["requestSha256"] = digest(raw)
        capacity = json.loads((journal / "capacity.json").read_bytes())
        capacity["operation"] = metadata
        cap = canonical(capacity)
        receipt.update(state="ADOPTED", operation=metadata, capacityConfirmationSha256=digest(cap))
        self.backend.state["phase"] = dict(type="game_saved")
        receipt["data"]["status"]["state"] = deepcopy(self.backend.state)
        adopted = canonical(receipt)
        (journal / "request.json").write_bytes(raw)
        (journal / "capacity.json").write_bytes(cap)
        (journal / "adopted-receipt.json").write_bytes(adopted)
        fingerprint = digest(canonical(dict(requestSha256=digest(raw),token=self.token,capacityConfirmationSha256=digest(cap))))
        with self.registry.transaction() as c:
            c.execute("UPDATE runtime_operations SET command='pg-allocate-RESTORE_EMPTY',fingerprint=?,response=? WHERE id=?",
                (fingerprint,json.dumps(dict(receiptSha256=digest(adopted),journal=str(journal),receiptFile="adopted-receipt.json")),self.request["operationId"]))
        shop = self.destination / "config/SushiEricServerMod/shop_data"
        shop.mkdir(parents=True)
    def test_adopted_restore_receipt_prepares_and_admits_initial_saved_state(self):
        self.adopted_restore_fixture()
        self.assertTrue(self.prepare()["prepared"])
        self.assertEqual("game_saved",self.pg.stopped(self.row(),self.destination,time.monotonic()+20)["phase"]["type"])
        self.assertEqual({"pg-database:fixture_cluster:fixture_db"},self.references())

    def test_prepare_consumes_only_generation_and_completed_reply_is_read_back(self):
        result = self.prepare()
        self.assertTrue(result["prepared"])
        self.assertEqual("READY", self.row()["state"])
        self.assertEqual({"pg-database:fixture_cluster:fixture_db"}, self.references())
        self.assertEqual("COMPLETED", self.operation()["status"])
        self.assertTrue((self.destination / "generation.json").is_file())
        before = list(self.backend.calls)
        self.assertTrue(self.prepare()["replayed"])
        self.assertEqual(before, self.backend.calls)
        self.assertEqual(self.destination, self.registry.runtime._active_generation(self.row()))

    def test_dry_run_does_not_consume_or_publish(self):
        references = self.references()
        self.assertTrue(self.prepare(dry=True)["dryRun"])
        self.assertEqual(references, self.references())
        self.assertIsNone(self.operation())
        self.assertFalse((self.destination / "generation.json").exists())
        self.assertNotIn("lookup", self.backend.calls)

    def test_mutated_allocation_database_reservation_is_rejected_before_prepare_io(self):
        with self.registry.transaction() as connection:
            connection.execute("UPDATE reservations SET reference='pg-database:other:other' WHERE reference LIKE 'pg-database:%'")
        with self.assertRaisesRegex(ContractError, "予約"):
            self.prepare()
        self.assertFalse(self.backend.calls)

    def test_sql_failure_retains_target_and_both_reservations(self):
        self.backend.fault = lambda stage: (_ for _ in ()).throw(OSError("catalog response lost")) if stage == "observe" else None
        with self.assertRaises(OSError):
            self.prepare()
        self.assertTrue(self.backend.created)
        self.assertEqual(2, len(self.references()))
        self.assertEqual("RECOVERY_REQUIRED", self.operation()["status"])
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
        with self.assertRaises((ContractError, RegistryError)):
            self.prepare()

    def test_legacy_recover_cannot_reuse_or_remove_failed_pg_target(self):
        self.backend.fault = lambda stage: (_ for _ in ()).throw(OSError("catalog lost")) if stage == "observe" else None
        with self.assertRaises(OSError):
            self.prepare()
        references = self.references()
        for action in ("resume", "rollback"):
            with self.subTest(action=action), self.assertRaisesRegex(RegistryError, "PG target"):
                self.registry.execute("recover", dict(self.token, action=action,
                    targetOperationId=self.prepare_id, ttlSeconds=10), operation_id="recover-pg-" + action)
            self.assertEqual(references, self.references())
            self.assertTrue(self.destination.exists())

    def test_oid_changed_before_switch_is_not_published(self):
        observe = self.backend.observe
        def changed(*args, **kwargs):
            value = observe(*args, **kwargs)
            if self.backend.calls.count("observe") > 1:
                value["oid"] = 99
            return value
        self.backend.observe = changed
        with self.assertRaisesRegex(ContractError, "OID"):
            self.prepare()
        self.assertIsNone(self.row()["generation"])
        self.assertEqual(2, len(self.references()))

    def test_capacity_drop_during_data_io_retains_generation(self):
        def fault(stage):
            if stage == "lookup":
                for volume in self.live.values():
                    volume.update(freeBytes=0, usedBytes=1000)
        self.backend.fault = fault
        with self.assertRaisesRegex(ContractError, "空き容量"):
            self.prepare()
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
        self.assertEqual(2, len(self.references()))

    def test_expired_capacity_or_deadline_cannot_publish(self):
        with patch("dev_server.postgresql_runtime.time.time", return_value=time.time() + 120):
            with self.assertRaisesRegex(ContractError, "期限切れ"):
                self.prepare()
        self.assertEqual(2, len(self.references()))

    def test_registry_changes_during_io_are_detected(self):
        def fault(stage):
            if stage == "lookup":
                with self.registry.transaction() as connection:
                    connection.execute("UPDATE instances SET pending=2 WHERE id='persistent-01'")
        self.backend.fault = fault
        with self.assertRaisesRegex(ContractError, "pending"):
            self.prepare()
        self.assertIsNone(self.row()["generation"])
        self.assertEqual(2, len(self.references()))

    def test_request_fingerprint_changes_during_io_are_detected(self):
        def fault(stage):
            if stage == "lookup":
                with self.registry.transaction() as connection:
                    connection.execute("UPDATE runtime_operations SET fingerprint=? WHERE id=?", ("f" * 64, self.prepare_id))
        self.backend.fault = fault
        with self.assertRaisesRegex(ContractError, "操作"):
            self.prepare()
        self.assertIsNone(self.row()["generation"])
        self.assertEqual(2, len(self.references()))

    def test_recorded_result_then_marker_failure_keeps_db_and_generation(self):
        marker = self.registry.generation._marker
        def fail(journal, name, value):
            if name == "committed":
                raise OSError("recorded result reply lost")
            return marker(journal, name, value)
        with patch.object(self.registry.generation, "_marker", side_effect=fail):
            with self.assertRaises(OSError):
                self.prepare()
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
        self.assertEqual("RECOVERY_REQUIRED", self.operation()["status"])
        self.assertTrue((self.destination / "generation.json").exists())
        self.assertEqual(1, len(self.references()))
        with self.assertRaises((ContractError, RegistryError)):
            self.prepare()

    def test_deadline_after_completion_record_is_retained_not_reported_success(self):
        clock = time.monotonic
        expired = False
        marker = self.registry.generation._marker
        def delayed(journal, name, value):
            nonlocal expired
            marker(journal, name, value)
            expired = expired or name == "committed"
        with patch.object(self.registry.generation, "_marker", side_effect=delayed):
            with patch("dev_server.postgresql_runtime.time.monotonic", side_effect=lambda: clock() + (120 if expired else 0)):
                with self.assertRaisesRegex(ContractError, "期限"):
                    self.prepare()
        self.assertEqual("RECOVERY_REQUIRED", self.operation()["status"])
        self.assertEqual(1, len(self.references()))
        self.assertTrue((self.destination / "generation.json").exists())

    def test_live_writer_and_dirty_record_block_start(self):
        self.prepare()
        row = self.row()
        for kind in ("live", "dirty"):
            self.backend.live_writer = kind == "live"
            if kind == "dirty":
                self.backend.state["phase"] = dict(type="game_dirty")
            with self.subTest(kind=kind), self.assertRaises(ContractError):
                self.pg.stopped(row, self.destination, time.monotonic() + 20)
        self.assertNotIn("grant", self.backend.calls)


    def mutation_during_prepare(self, column, value):
        def fault(stage):
            if stage == "lookup":
                with self.registry.transaction() as connection:
                    connection.execute("UPDATE instances SET " + column + "=? WHERE id='persistent-01'", (value,))
        self.backend.fault = fault
        with self.assertRaises((ContractError, RegistryError)):
            self.prepare()
        self.assertEqual(2, len(self.references()))
        self.assertTrue(self.backend.created)

    def test_lease_changed_during_io_is_rejected(self): self.mutation_during_prepare("lease", "other")
    def test_epoch_changed_during_io_is_rejected(self): self.mutation_during_prepare("epoch", 99)
    def test_run_changed_during_io_is_rejected(self): self.mutation_during_prepare("run_id", "other-run")
    def test_generation_changed_during_io_is_rejected(self): self.mutation_during_prepare("generation", "other-generation")

    def test_deadline_exceeded_during_io_retains_pending_target(self):
        clock = time.monotonic
        expired = False
        def fault(stage):
            nonlocal expired
            expired = expired or stage == "lookup"
        self.backend.fault = fault
        with patch("dev_server.postgresql_runtime.time.monotonic", side_effect=lambda: clock() + (120 if expired else 0)):
            with self.assertRaisesRegex(ContractError, "期限"):
                self.prepare()
        self.assertEqual("RECOVERY_REQUIRED", self.operation()["status"])
        self.assertEqual(2, len(self.references()))

    def test_mutated_original_request_during_io_is_not_published(self):
        def fault(stage):
            if stage == "lookup":
                journal = self.root / "manager/operations" / ("pg-" + self.request["operationId"])
                request = json.loads((journal / "request.json").read_bytes())
                request["databaseName"] = "other_database"
                (journal / "request.json").write_bytes(canonical(request))
        self.backend.fault = fault
        with self.assertRaises(ContractError):
            self.prepare()
        self.assertIsNone(self.row()["generation"])
        self.assertEqual(2, len(self.references()))

    def test_registry_change_after_active_switch_is_retained_as_unknown(self):
        switch = self.registry.generation._switch
        def changed(*args):
            switch(*args)
            with self.registry.transaction() as connection:
                connection.execute("UPDATE instances SET pending=2 WHERE id='persistent-01'")
        with patch.object(self.registry.generation, "_switch", side_effect=changed):
            with self.assertRaisesRegex(ContractError, "pending"):
                self.prepare()
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
        self.assertIsNone(self.row()["generation"])
        self.assertTrue((self.destination.parent.parent / "active.json").exists())
        self.assertEqual(2, len(self.references()))

    def test_saved_point_can_restart_but_new_game_mutation_is_rejected(self):
        self.prepare()
        self.backend.state.update(stateRevision=1, phase=dict(type="game_saved"))
        self.pg.stopped(self.row(), self.destination, time.monotonic() + 20)
        self.backend.state["phase"] = dict(type="new_game")
        with self.assertRaisesRegex(ContractError, "初回"):
            self.pg.stopped(self.row(), self.destination, time.monotonic() + 20)

    def test_capacity_drop_after_grant_retains_unconfirmed_attempt(self):
        context = self.start_context()
        def fault(stage):
            if stage == "grant":
                for volume in self.live.values():
                    volume.update(freeBytes=0, usedBytes=1000)
        self.backend.fault = fault
        with self.assertRaisesRegex(ContractError, "空き容量"):
            self.grant(context)
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
        self.assertTrue((self.leaf / "postgresql-connect-attempt.json").exists())
        self.assertFalse((self.leaf / "postgresql-connect-confirmed.json").exists())
        self.assertEqual(1, self.backend.calls.count("grant"))

    def test_finish_stop_requires_original_saved_request_and_ignores_allocation_expiry(self):
        self.prepare()
        request = dict(binding=self.backend.binding, saveUuid="fixture-save", runUuid="fixture-run")
        with self.assertRaisesRegex(ContractError, "正常保存"):
            self.pg.finish_stop(self.row(), self.destination, time.monotonic() + 20, request)
        self.backend.state.update(stateRevision=1,
            phase=dict(type="game_saved", evidence=dict(request=deepcopy(request))))
        with patch("dev_server.postgresql_runtime.time.time", return_value=time.time() + 120):
            self.pg.finish_stop(self.row(), self.destination, time.monotonic() + 20, request)
        with self.assertRaisesRegex(ContractError, "正常保存"):
            self.pg.finish_stop(self.row(), self.destination, time.monotonic() + 20, dict(request, saveUuid="other"))

    def start_context(self):
        self.prepare()
        self.run = "run-pg-fixture"
        self.start_token = dict(self.token, expectedGeneration=self.generation)
        context = {k:deepcopy(v) for k,v in vectors()["contexts"]["Windows" if os.name == "nt" else "Darwin"].items()
                   if k in {"descriptorJson", "owner", "management", "expectedEvidence"}}
        descriptor = json.loads(context["descriptorJson"])
        settings = json.loads((self.destination / "postgresql.json").read_bytes())
        descriptor.update(managementRoot=str(self.root), instanceId="persistent-01", leaseId=self.token["leaseId"],
            epoch=self.token["epoch"], generationId=self.generation, runtimeRunId=self.run, startNonce="nonce-pg-fixture",
            artifactId="a" * 64, runtimeManifestHash="c" * 64, worldRoot=self.request["worldRoot"],
            shopDirectory=settings["shop"]["root"], database=settings["binding"], postgresSettingsSha256=digest(canonical(settings)))
        if os.name != "nt":
            descriptor["endpoint"] = dict(transport="macos-unix",
                address=str(self.root/"manager/control"/self.run/"mod-control.sock"))
        context["descriptorJson"] = canonical(descriptor).decode()
        context["management"].update(leaseId=descriptor["leaseId"], epoch=descriptor["epoch"],
                                     generation=descriptor["generationId"], controller=descriptor["controller"])
        if os.name == "nt":
            from .postgresql_native import SHA256
            context["expectedEvidence"]["nativeSources"][0]["identity"]["sha256"] = SHA256
        fingerprint = digest(canonical(dict(command="start", payload=self.start_token)))
        with self.registry.transaction() as connection:
            connection.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                ("pg-start-fixture", fingerprint, "start", "persistent-01", "PENDING", "{}"))
            record = dict(nonce=descriptor["startNonce"], startOperationId="pg-start-fixture",
                          startRequestHash=fingerprint, manifestHash="c" * 64)
            connection.execute("INSERT INTO runs VALUES(?,?,?,?)", (self.run, "persistent-01", self.generation, canonical(record).decode()))
            connection.execute("UPDATE instances SET state='STARTING',pending=1,run_id=? WHERE id='persistent-01'", (self.run,))
            connection.execute("INSERT INTO run_admission VALUES(?,?,?,?,?,?,?,?,?,?)",
                (self.run,"persistent-01",self.token["leaseId"],self.token["epoch"],self.generation,
                 descriptor["startNonce"],"CLOSED",0,digest(canonical(descriptor)),"pg-start-fixture"))
            connection.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                ("pg-start-fixture","artifact:"+"a"*64,"persistent-01",self.token["leaseId"],self.token["epoch"]))
        from .mod_control_startup import _Startup
        startup = object.__new__(_Startup)
        startup.registry, startup.version = self.registry, 3
        self.guard = lambda c: startup._row(c, self.start_token, context, 0)[3]
        leaf = self.root / "manager/control" / self.run
        leaf.mkdir(parents=True)
        self.leaf = leaf
        return context

    def grant(self, context):
        self.pg.grant(self.start_token, context, time.monotonic() + 20, verify=self.guard)

    def test_grant_records_origin_and_revoke_uses_original_stopping_gate(self):
        context = self.start_context()
        self.grant(context)
        self.assertTrue(self.backend.connected)
        self.assertTrue((self.leaf / "postgresql-connect-attempt.json").exists())
        self.assertTrue((self.leaf / "postgresql-connect-confirmed.json").exists())
        with self.registry.transaction() as connection:
            connection.execute("UPDATE instances SET state='STOPPING' WHERE id='persistent-01'")
            connection.execute("UPDATE run_admission SET gate='BLOCKED',revision=1 WHERE run=?", (self.run,))
        with patch("dev_server.postgresql_runtime.time.time", return_value=time.time() + 120):
            self.pg.revoke(self.row(), self.destination, time.monotonic() + 20)
        self.assertFalse(self.backend.connected)

    def test_grant_reply_loss_is_unknown_and_cannot_be_reapplied(self):
        context = self.start_context()
        self.backend.fault = lambda stage: (_ for _ in ()).throw(OSError("grant response lost")) if stage == "grant" else None
        with self.assertRaises(OSError):
            self.grant(context)
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
        self.assertTrue(self.backend.created)
        self.assertTrue((self.leaf / "postgresql-connect-attempt.json").exists())
        self.assertFalse((self.leaf / "postgresql-connect-confirmed.json").exists())
        with self.assertRaises((ContractError, RegistryError)):
            self.grant(context)
        self.assertEqual(1, self.backend.calls.count("grant"))

    def test_start_request_change_after_connect_blocks_confirmation(self):
        context = self.start_context()
        def fault(stage):
            if stage == "grant":
                with self.registry.transaction() as connection:
                    connection.execute("UPDATE runtime_operations SET fingerprint=? WHERE id='pg-start-fixture'", ("f"*64,))
        self.backend.fault = fault
        with self.assertRaises(RegistryError):
            self.grant(context)
        self.assertFalse((self.leaf / "postgresql-connect-confirmed.json").exists())
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])


class ConnectTransactionTests(unittest.TestCase):
    def setUp(self):
        self.backend = object.__new__(PostgresqlBackend)
        self.request = dict(databaseName="fixture_db", ownerRole="fixture_owner", runtimeRole="fixture_game")
        self.database = dict(oid="42",name="fixture_db",owner="fixture_owner",tablespace="1663",cluster="123456",runtimeConnect=False)

    def test_noncanonical_oid_is_rejected_before_observation_or_acl_sql(self):
        self.backend.observe = Mock()
        self.backend._sql = Mock()
        for key in ("oid", "tablespace"):
            for value in (42, True, "0", "042", "-1", "42; SELECT 1", "４２", "4294967296"):
                database = dict(self.database, **{key:value})
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ContractError, "生成識別"):
                    self.backend.runtime_connect(self.request, True, expected_database=database, deadline=time.monotonic()+20)
        self.backend.observe.assert_not_called()
        self.backend._sql.assert_not_called()

    def test_oid_change_rejects_before_any_acl_sql(self):
        self.backend.observe = Mock(return_value=dict(self.database,oid="99"))
        self.backend._sql = Mock()
        with self.assertRaisesRegex(ContractError,"元DB"):
            self.backend.runtime_connect(self.request,True,expected_database=self.database,deadline=time.monotonic()+20)
        self.backend._sql.assert_not_called()

    def test_acl_is_guarded_inside_one_transaction(self):
        self.backend.observe = Mock(side_effect=[self.database,dict(self.database,runtimeConnect=True)])
        self.backend._sql = Mock(return_value="")
        self.backend.runtime_connect(self.request,True,expected_database=self.database,deadline=time.monotonic()+20)
        sql = self.backend._sql.call_args.args[1]
        self.assertTrue(sql.startswith("BEGIN;"))
        self.assertTrue(sql.endswith("COMMIT;"))
        self.assertEqual(2,sql.count("oid=42"))
        self.assertIn("GRANT CONNECT",sql)

    def test_sql_unknown_is_not_retried(self):
        self.backend.observe = Mock(return_value=self.database)
        self.backend._sql = Mock(side_effect=OSError("unknown"))
        with self.assertRaises(OSError):
            self.backend.runtime_connect(self.request,True,expected_database=self.database,deadline=time.monotonic()+20)
        self.backend._sql.assert_called_once()

    def test_close_database_revokes_connect_and_rejects_remaining_backends(self):
        request = dict(self.request, maintenanceRole="fixture_maint")
        self.backend.cluster_identity = "123456"
        self.backend._sql = Mock(side_effect=[
            json.dumps(dict(self.database, runtimeConnect=True, maintenanceConnect=True, backends=0, prepared=0)),
            "",
            json.dumps(dict(self.database, runtimeConnect=False, maintenanceConnect=False, backends=0, prepared=0)),
        ])
        closed = self.backend.close_database(request, expected_database=self.database, deadline=time.monotonic() + 20)
        self.assertFalse(closed["runtimeConnect"])
        self.assertFalse(closed["maintenanceConnect"])
        self.assertEqual(0, closed["backends"])
        self.assertIn("REVOKE CONNECT ON DATABASE", self.backend._sql.call_args_list[1].args[1])

        # revoke=False, require_closed=False (dry_run)はREVOKE SQLを発行せず読み取り観測のみ行う。
        self.backend._sql = Mock(return_value=json.dumps(
            dict(self.database, runtimeConnect=True, maintenanceConnect=False, backends=0, prepared=0)))
        observed = self.backend.close_database(request, expected_database=self.database, deadline=time.monotonic() + 20,
                                               revoke=False, require_closed=False)
        self.assertTrue(observed["runtimeConnect"])
        self.backend._sql.assert_called_once()

        # revoke=False, require_closed=True (restore直前再確認)は閉門再開放を拒否する。
        self.backend._sql = Mock(return_value=json.dumps(
            dict(self.database, runtimeConnect=True, maintenanceConnect=False, backends=0, prepared=0)))
        with self.assertRaisesRegex(ContractError, "閉門"):
            self.backend.close_database(request, expected_database=self.database, deadline=time.monotonic() + 20,
                                        revoke=False, require_closed=True)
        self.backend._sql.assert_called_once()

        self.backend._sql = Mock(return_value=json.dumps(
            dict(self.database, runtimeConnect=False, maintenanceConnect=False, backends=2, prepared=0)))
        with self.assertRaisesRegex(ContractError, "backend"):
            self.backend.close_database(request, expected_database=self.database, deadline=time.monotonic() + 20)

        self.backend._sql = Mock(return_value=json.dumps(
            dict(self.database, runtimeConnect=False, maintenanceConnect=False, backends=0, prepared=1)))
        with self.assertRaisesRegex(ContractError, "2PC"):
            self.backend.close_database(request, expected_database=self.database, deadline=time.monotonic() + 20)


class AbnormalPrepareTests(RegistryFixture, unittest.TestCase):
    setUp = PostgresqlRuntimeTests.setUp
    prepare = PostgresqlRuntimeTests.prepare
    row = PostgresqlRuntimeTests.row
    adopted_restore_fixture = PostgresqlRuntimeTests.adopted_restore_fixture

    def test_restore_prepare_allow_recovery_requires_recovery_required_and_completes_ready(self):
        self.adopted_restore_fixture()
        active = self.destination.parent.parent / "active.json"
        old = self.destination.parent / "old-generation"
        old.mkdir()
        active.write_bytes(canonical(dict(version=1, generationId="old-generation", artifactId="a"*64)))
        make_private(active)
        self.token["expectedGeneration"] = self.payload["expectedGeneration"] = "old-generation"
        journal = self.root / "manager/operations" / ("pg-" + self.request["operationId"])
        receipt = json.loads((journal / "adopted-receipt.json").read_bytes())
        receipt["token"] = deepcopy(self.token)
        raw = canonical(receipt)
        (journal / "adopted-receipt.json").write_bytes(raw)
        with self.registry.transaction() as c:
            row = c.execute("SELECT response FROM runtime_operations WHERE id=?", (self.request["operationId"],)).fetchone()
            response = json.loads(row["response"]); response["receiptSha256"] = digest(raw)
            fingerprint = digest(canonical(dict(requestSha256=digest((journal / "request.json").read_bytes()),
                token=self.token, capacityConfirmationSha256=receipt["capacityConfirmationSha256"])))
            c.execute("UPDATE runtime_operations SET response=?,fingerprint=? WHERE id=?", (json.dumps(response), fingerprint, self.request["operationId"]))
            c.execute("UPDATE instances SET state='LEASED_STOPPED',pending=1,generation='old-generation',artifact=?,run_id='old-run' WHERE id='persistent-01'", ("a"*64,))
        # allow_recovery=TrueでもLEASED_STOPPED+pending=1は拒否される。
        with patch.object(self.registry.runtime, "_active_generation", return_value=old), \
                self.assertRaises(ContractError):
            self.pg.prepare(self.payload, self.prepare_id, initial_data={
                "server.properties": b"level-name=world\nlevel-seed=123\n", "ops.json": b"[]"}, allow_recovery=True)
        with self.registry.transaction() as c:
            c.execute("UPDATE instances SET state='RECOVERY_REQUIRED',pending=1 WHERE id='persistent-01'")
        with patch.object(self.registry.runtime, "_active_generation", return_value=old):
            result = self.pg.prepare(self.payload, self.prepare_id, initial_data={
                "server.properties": b"level-name=world\nlevel-seed=123\n", "ops.json": b"[]"}, allow_recovery=True)
        self.assertTrue(result["prepared"])
        self.assertEqual("READY", self.row()["state"])
        self.assertEqual(0, self.row()["pending"])


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(__import__("os").name == "nt", "Windowsの実descriptor保持が必要です")
class PinnedPostgresqlRecordTests(unittest.TestCase):
    def test_settings_and_connect_receipts_are_exclusive_and_durable_under_pinned_parents(self):
        from .mod_control_transport import _WindowsNative
        from .runtime_control import write_json
        from .local_ipc import make_private
        import tempfile
        with tempfile.TemporaryDirectory(prefix="pg-record-pin-") as temporary:
            root = Path(temporary)
            make_private(root, directory=True)
            descriptor = root / "manager/control/run-fixture/mod-control.json"
            pin = _WindowsNative().descriptor(descriptor, b"{}")
            pin.create(b"{}")
            try:
                for name in ("postgresql.json", "postgresql-connect-attempt.json", "postgresql-connect-confirmed.json"):
                    path = descriptor.parent / name
                    write_json(path, {"fixture": name})
                    self.assertEqual(canonical({"fixture": name}), path.read_bytes())
                    with self.assertRaises(FileExistsError):
                        write_json(path, {"fixture": "replacement"})
                    pin.check(b"{}")
            finally:
                pin.close()
