"""合成bundle/Mod証跡の失敗注入。実Minecraft保存往復とは区別する。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from .build_inputs import canonical, digest
from .local_ipc import make_private, UnixListener
from .mod_control_transport import ModControlTransport
from .registry import Registry, RegistryError
from .runtime_control import RuntimeControl
from .runtime_ports import instance_endpoints
from . import runtime_process
from .runtime_process import command_hash
from .supervisor import dispatch, new_request
from . import test_runtime_bundle as bundle_tests
from .test_supervisor import RegistryFixture


BOOT_ID = "00000000-0000-4000-8000-000000000001"


class FakeProcess:
    def __init__(self, adapter):
        self.adapter = adapter
        self.pid = self.group = None
        self.stage = "NOT_CREATED"

    def start(self, arguments, cwd, log, nonce, created, *, environment=None, before_create=None):
        if before_create is not None:
            before_create()
        adapter = self.adapter
        self.pid = adapter.next_pid
        self.group = nonce
        self.stage = "CREATED"
        adapter.next_pid += 1
        self.exit_code = None
        self.children = []
        self.closed = False
        self.environment = environment
        values = [json.loads(line) for line in Path(arguments[1][1:]).read_text().splitlines()]
        self.props = dict(value.removeprefix("-Dsushieric.managed.").split("=", 1)
                          for value in values if value.startswith("-Dsushieric.managed."))
        self.identity = {"pid": self.pid, "startId": str(self.pid), "startMillis": self.pid,
                         "bootId": BOOT_ID, "cwd": str(cwd.resolve()), "executable": arguments[0],
                         "commandHash": command_hash(arguments), "owner": "native-owner"}
        self.endpoints = instance_endpoints(next(item for item in adapter.inventory["instances"]
                                                 if item["instanceId"] == self.props["instanceId"]))
        self.proof = {"schemaVersion": 1, "instanceId": self.props["instanceId"], "generationId": self.props["generationId"],
                      "startNonce": nonce, "phase": "STARTED",
                      "identity": {"pid": self.pid, "processStartedAt": datetime.fromtimestamp(self.pid / 1000, timezone.utc).isoformat(),
                                   "cwd": str(cwd), "artifactId": cwd.joinpath("runtime").name,
                                   "runtimeManifestSha256": digest((cwd / "runtime/runtime.json").read_bytes()),
                                   "runtimeManifest": str(cwd / "runtime/runtime.json")},
                      "startup": {"ready": True, "managementEnabled": True, "managementStarted": True, "unknownWriters": [],
                                  "roots": {"world": str(cwd / "world"), "config": str(cwd / "config"),
                                            "modConfig": str(cwd / "config/SushiEricServerMod")},
                                  "listeners": [dict(service=service, **{key: value[key] for key in ("protocol", "address", "port")})
                                                for service, value in self.endpoints.items()]},
                      "requiresSupervisorProcessExit": True, "requiresExternalWriterDrain": True}
        self.proof["identity"]["artifactId"] = json.loads((cwd / "runtime/runtime.json").read_text())["artifactId"]
        adapter.created.append(self)
        created()
        self.stage = "VERIFIED"
        if adapter.creation_fault:
            adapter.creation_fault(self)
        self.stage = "RUNNING"
        if adapter.start_fault:
            adapter.start_fault(self)
        self.save_proof()

    def save_proof(self):
        Path(self.props["proofPath"]).write_text(json.dumps(self.proof), encoding="utf-8")

    def poll(self):
        return self.exit_code

    def members(self):
        return self.children[:]

    def close(self):
        self.closed = True

    def stopped_proof(self):
        self.proof.update(phase="STOPPED", modSaveCompleted=True, vanillaShutdownTailReached=True,
                          saves={"failures": [], "pendingWriters": 0, "drained": True, "success": True,
                                 "results": {key: True for key in ("management-drain", "money-history", "shop-history",
                                                                  "shop-stocks", "player-data")}})
        self.save_proof()


class FakeAdapter:
    def __init__(self, inventory):
        self.inventory = inventory
        self.next_pid = 10001
        self.created = []
        self.start_fault = None
        self.creation_fault = None
        self.identity_fault = None
        self.socket_fault = None

    def OwnedProcess(self):
        return FakeProcess(self)

    def identity(self, pid):
        process = next((item for item in self.created if item.pid == pid), None)
        if process is None or process.poll() is not None:
            return None
        result = process.identity.copy()
        if self.identity_fault:
            self.identity_fault(result)
        return result

    def boot_id(self):
        return BOOT_ID

    def recorded_members(self, creation, nonce):
        process = next(item for item in self.created if item.pid == creation["pid"])
        return process.members()

    def recorded_gone(self, creation, expected, nonce):
        if type(creation.get("pid")) is not int or creation["pid"] <= 0:
            raise RegistryError("PROCESS_UNVERIFIED", "元processの開始記録が一致しません")
        if expected is not None and expected.get("bootId") is not None and expected["bootId"] != self.boot_id():
            return True
        actual = self.identity(creation["pid"])
        return (actual is None or expected is not None and actual != expected) and not self.recorded_members(creation, nonce)

    def sockets(self, pid):
        process = next(item for item in self.created if item.pid == pid)
        result = deepcopy(list(process.endpoints.values()))
        if self.socket_fault:
            self.socket_fault(result)
        return result


class FakeManaged:
    """既存runtime試験の通信境界。wire/native自体は専用試験で検証する。"""
    def __init__(self, runtime):
        self.runtime = runtime
        self.sessions = {}
        self.lock = threading.Lock()
        self.transport = SimpleNamespace(native=SimpleNamespace(transport='windows-pipe', host_boot=lambda: ('a' * 64, BOOT_ID)))

    def owns_socket(self, path, info):
        return False

    def approved(self, row, generation):
        pass

    def prepare(self, row, run, generation):
        from .runtime_bundle import _expand_managed_launch
        leaf = self.runtime.registry.root / 'manager/control' / run['runId']
        leaf.mkdir(parents=True)
        make_private(leaf, directory=True)
        launch = dict(bundle=str(generation / 'runtime'), run=str(generation), auxiliary=str(leaf / 'auxiliary'),
                      privateTmp=str(leaf / 'private-tmp'), controlDescriptor=str(leaf / 'mod-control.json'),
                      controlDescriptorSha256='a' * 64, runtimeManifest=str(generation / 'runtime/runtime.json'),
                      proofPath=run['proofPath'], instanceId=row['id'], generationId=row['generation'], startNonce=run['nonce'])
        profile = json.loads((generation / 'runtime/launch/managed-server-candidate.json').read_bytes())
        session = dict(launch=launch, observed=_expand_managed_launch(profile, launch),
                       stop=threading.Event(), done=threading.Event(), error=None)
        session['done'].set()
        self.sessions[row['id']] = session
        return session

    def handshake(self, token, run, session, deadline):
        pass

    def ready(self, row, connection):
        pass

    def listen(self, instance):
        pass

    def drain(self, instance, session, deadline):
        with self.runtime._transaction(instance, read_only=True) as connection:
            pending = connection.execute("SELECT 1 FROM writer_sessions WHERE instance=? AND pending!=0", (instance,)).fetchone()
            claim = connection.execute("SELECT 1 FROM reservations WHERE instance=? AND reference LIKE 'writer-call:%'", (instance,)).fetchone()
            if pending or claim:
                raise RegistryError("WRITER_PENDING", "合成drainも未確定writerを成功化しません")

    def release(self, instance, run):
        self.sessions.pop(instance)

@unittest.skipUnless(sys.platform in ("darwin", "win32"), "対象OSのprivate rootを使う試験")
class RuntimeControlTests(RegistryFixture, unittest.TestCase):
    quota_bytes = 10000000

    def setUp(self):
        RegistryFixture.setUp(self)
        self.bundle_fixture = bundle_tests.RuntimeBundleTests("test_launch_has_no_source_cache_or_gradle_dependency")
        self.bundle_fixture.setUp()
        self.addCleanup(self.bundle_fixture.doCleanups)
        if getattr(self, "bundle_version", 2) == 1:
            source = bundle_tests.saved_v1_bundle(self.bundle_fixture.store)
        else:
            _, _, candidate = self.bundle_fixture.managed_candidate()
            source = self.bundle_fixture.freeze_managed(candidate)
        self.artifact = source.name
        shutil.copytree(source, self.root / "artifacts" / self.artifact)
        self.adapter = FakeAdapter(self.inventory)
        self.registry.runtime = RuntimeControl(self.registry, process_adapter=self.adapter)
        self.registry.runtime.managed = FakeManaged(self.registry.runtime)
        self.token = self.acquire()
        self.prepare_payload = dict(self.token, artifactId=self.artifact, generationId=("generation-01" if getattr(self, "bundle_version", 2) == 1
                                                                 else "00000000-0000-4000-8000-000000000001"), seed=17, acceptEula=True)
        self.stop_fault = None
        self.rcon_calls = 0
        self.rcon = patch("dev_server.runtime_control.runtime_rcon.stop", side_effect=self.rcon_stop)
        self.rcon.start()
        self.addCleanup(self.rcon.stop)
        probes = patch("dev_server.runtime_control.prebind", side_effect=lambda endpoints: nullcontext())
        probes.start()
        self.addCleanup(probes.stop)

    def rcon_stop(self, address, port, password, timeout, *, verify):
        verify()
        self.rcon_calls += 1
        self.assertNotEqual("", password)
        process = next(item for item in self.adapter.created if item.endpoints["rcon"]["port"] == port and item.poll() is None)
        process.stopped_proof()
        process.exit_code = 0
        if self.stop_fault:
            self.stop_fault(process)

    def prepare(self):
        result = self.command("prepare", self.prepare_payload, "prepare-01")
        self.token["expectedGeneration"] = result["generation"]
        return self.root / "instances/persistent-01/generations" / self.prepare_payload["generationId"]

    def start(self, operation="start-01"):
        return self.command("start", dict(self.token, timeoutSeconds=2), operation)

    def stop(self, operation="stop-01", *, timeout=2):
        return self.command("stop", dict(self.token, timeoutSeconds=timeout), operation)

    def state(self):
        with self.registry.transaction(read_only=True) as connection:
            return dict(connection.execute("SELECT * FROM instances WHERE id='persistent-01'").fetchone())

    def test_start_io_releases_locks_and_same_request_never_respawns(self):
        from .supervisor import private_lock
        self.prepare()
        entered, finish = threading.Event(), threading.Event()
        from .runtime_bundle import launch_command
        def launch(*args, **kwargs):
            entered.set()
            self.assertTrue(finish.wait(5))
            return launch_command(*args, **kwargs)
        with patch("dev_server.runtime_control.launch_command", side_effect=launch), ThreadPoolExecutor() as workers:
            future = workers.submit(self.start)
            try:
                self.assertTrue(entered.wait(5))
                with private_lock(self.root / "manager/locks/instance-persistent-01.lock"):
                    with self.registry.transaction(read_only=True) as connection:
                        self.assertEqual("STARTING", connection.execute("SELECT state FROM instances WHERE id='persistent-01'").fetchone()[0])
                self.assert_code("RECOVERY_REQUIRED", self.start)
                self.assertEqual([], self.adapter.created)
            finally:
                finish.set()
            self.assertTrue(future.result()["running"])
        self.assertEqual(1, len(self.adapter.created))

    def test_run_record_cas_preserves_competing_stop_record(self):
        self.prepare()
        self.start()
        original_stop = self.rcon_stop
        def stop(*args, **kwargs):
            original_stop(*args, **kwargs)
            with self.registry.transaction() as connection:
                row = connection.execute("SELECT id,record FROM runs").fetchone()
                record = json.loads(row["record"])
                record["competingRecord"] = True
                connection.execute("UPDATE runs SET record=? WHERE id=?", (json.dumps(record), row["id"]))
        with patch("dev_server.runtime_control.runtime_rcon.stop", side_effect=stop):
            self.assert_code("STALE_OPERATION", self.stop)
        run = self.registry.runtime._load_run(self.state())
        self.assertTrue(run["competingRecord"])
        self.assertNotIn("stopAcknowledged", run)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])

    def test_start_result_does_not_overwrite_changed_run_binding(self):
        from .runtime_control import write_json
        self.prepare()
        def save(path, value):
            write_json(path, value)
            if path.name == "startup-proof.json":
                with self.registry.transaction() as connection:
                    connection.execute("UPDATE instances SET run_id='newer-run' WHERE id='persistent-01'")
        with patch("dev_server.runtime_control.write_json", side_effect=save):
            self.assert_code("STALE_OPERATION", self.start)
        state = self.state()
        self.assertEqual(("newer-run", "STARTING", 1), (state["run_id"], state["state"], state["pending"]))
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual("PENDING", connection.execute("SELECT status FROM runtime_operations WHERE id='start-01'").fetchone()[0])
        self.assertEqual(1, len(self.adapter.created))
        self.assertEqual(0, self.rcon_calls)

    def test_prepare_start_stop_replay_restart_and_no_snapshot_clean(self):
        generation = self.prepare()
        saved = (generation / "server.properties").read_bytes()
        self.assertTrue(self.command("prepare", self.prepare_payload, "prepare-01")["replayed"])
        first = self.start()
        self.assertTrue(self.start()["replayed"])
        self.assertEqual(1, len(self.adapter.created))
        stopped = self.stop()
        self.assertTrue(stopped["jvmAndChildrenExited"])
        self.assertFalse(stopped["snapshotClean"])
        self.assertFalse(stopped["externalWritersVerified"])
        self.assertTrue(self.stop()["replayed"])
        self.assertEqual(1, self.rcon_calls)
        self.assert_code("STALE_OPERATION", self.start)
        second = self.start("start-02")
        self.assertNotEqual(first["runId"], second["runId"])
        self.assertEqual(saved, (generation / "server.properties").read_bytes())
        self.assertEqual(self.adapter.created[0].identity["cwd"], self.adapter.created[1].identity["cwd"])
        self.assertEqual(2, len(list((generation.parents[1] / "diagnostics").iterdir())))
        self.stop("stop-02")
        self.assertTrue(self.state()["runtime_proof"])
        self.assertTrue(self.command("release", self.token, "release-prepared")["released"])
        self.token = self.acquire(operation="acquire-next-owner")
        self.assert_code("INVALID_STATE", lambda: self.start("start-next-owner"))

    def test_stopping_proof_keeps_existing_database_drain_on_management_listener(self):
        self.prepare()
        self.start()
        runtime = self.registry.runtime
        process = self.adapter.created[0]
        with runtime._transaction(self.token["instanceId"]) as connection:
            connection.execute("UPDATE instances SET state='STOPPING',pending=1")
            connection.execute("UPDATE run_admission SET gate='BLOCKED',revision=revision+1")
        process.proof["phase"] = "STOPPING"
        process.save_proof()
        self.adapter.socket_fault = lambda sockets: sockets.__setitem__(slice(None), [process.endpoints["management"]])
        runtime._running(self.state(), closing=True)
        self.assert_code("PROOF_MISMATCH", lambda: runtime._running(self.state()))
        self.adapter.socket_fault = lambda sockets: sockets.clear()
        self.assert_code("LISTENER_MISMATCH", lambda: runtime._running(self.state(), closing=True))

    def test_direct_stop_can_confirm_owned_exit_that_precedes_observer(self):
        self.prepare()
        started = self.start()
        runtime = self.registry.runtime
        session = runtime.managed.sessions[self.token["instanceId"]]
        session.update(run=started["runId"], raw=b"held-descriptor", token=self.token.copy())
        session["stop"].set()
        with runtime._transaction(self.token["instanceId"]) as connection:
            connection.execute("UPDATE instances SET state='STOPPING',pending=1")
            connection.execute("UPDATE run_admission SET gate='BLOCKED',revision=revision+1")
        process = self.adapter.created[0]
        process.stopped_proof()
        process.exit_code = 0
        runtime._direct_stop(self.token["instanceId"], session)
        self.assertEqual("LEASED_STOPPED", self.state()["state"])
        self.assertFalse(self.state()["pending"])
        self.assertTrue(process.closed)
        self.assertEqual(0, self.rcon_calls)
        self.assertNotIn(started["runId"], runtime.processes)

    def test_expired_stop_preserves_lease_and_replay_then_explicit_recover_renews(self):
        self.prepare()
        self.start()
        before = self.state()
        self.now = before["expires"]
        dry = self.command("stop", dict(self.token, timeoutSeconds=2), "stop-dry", True)
        self.assertTrue(dry["dryRun"])
        self.assertEqual("RUNNING", self.state()["state"])
        self.assertEqual(0, self.rcon_calls)
        result = self.stop()
        self.assertTrue(result["jvmAndChildrenExited"])
        self.assertTrue(result["modSaveCompleted"])
        after = self.state()
        self.assertEqual("LEASED_STOPPED", after["state"])
        for key in ("expires", "owner", "lease", "epoch", "generation"):
            self.assertEqual(before[key], after[key], key)
        self.assertTrue(self.stop()["replayed"])
        self.assertEqual(1, self.rcon_calls)
        for command, payload in (("start", dict(self.token, timeoutSeconds=2)),
                                 ("renew", dict(self.token, ttlSeconds=60)), ("release", self.token)):
            with self.subTest(command=command):
                self.assert_code("LEASE_EXPIRED", lambda: self.command(command, payload, command + "-expired"))
        recovered = self.command("recover", dict(self.token, action="resume", targetOperationId=None, ttlSeconds=60), "recover-expired")
        self.assertTrue(recovered["recovered"])
        self.assertEqual(self.now + 60, self.state()["expires"])
        self.assertEqual(before["epoch"], self.state()["epoch"])
        self.assertEqual(before["owner"], self.state()["owner"])
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(0, connection.execute("SELECT count(*) FROM endpoint_reservations").fetchone()[0])
        self.start("next-start")
        self.assert_code("STALE_OPERATION", self.stop)
        self.assertEqual(1, self.rcon_calls)
        self.stop("next-stop")

    def test_stop_can_cross_expiration_before_registration_and_during_shutdown(self):
        self.prepare()
        self.start()
        expires = self.state()["expires"]
        original = self.registry.runtime._active
        def expire_after_initial_check(row):
            result = original(row)
            self.now = expires
            return result
        self.stop_fault = lambda process: setattr(self, "now", expires + 1)
        with patch.object(self.registry.runtime, "_active", side_effect=expire_after_initial_check):
            self.stop()
        self.assertEqual("LEASED_STOPPED", self.state()["state"])
        self.assertEqual(expires, self.state()["expires"])
        self.assertTrue(self.state()["runtime_proof"])

    def test_expired_stop_rejects_stale_tokens_without_operation_or_rcon(self):
        self.prepare()
        self.start()
        self.now = self.state()["expires"]
        for key, value, code in (("leaseId", "old", "STALE_LEASE"), ("epoch", 0, "STALE_LEASE"),
                                 ("expectedGeneration", "old", "STALE_GENERATION")):
            with self.subTest(key=key):
                self.assert_code(code, lambda: self.command("stop", dict(self.token, timeoutSeconds=2, **{key: value}), "stale-" + key.lower()))
        self.assertEqual(0, self.rcon_calls)
        self.assertEqual("RUNNING", self.state()["state"])
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(0, connection.execute("SELECT count(*) FROM runtime_operations WHERE command='stop'").fetchone()[0])

    def test_expired_stop_identity_mismatch_requires_recovery(self):
        self.prepare()
        self.start()
        self.now = self.state()["expires"]
        self.adapter.identity_fault = lambda identity: identity.update(bootId="different-boot")
        self.assert_code("RECOVERY_REQUIRED", self.stop)
        self.assertEqual(0, self.rcon_calls)
        self.assertIsNone(self.adapter.created[0].poll())
        self.assertFalse(self.adapter.created[0].closed)

    def test_expired_stop_socket_mismatch_does_not_send_rcon(self):
        self.prepare()
        self.start()
        self.now = self.state()["expires"]
        self.adapter.socket_fault = lambda values: values.clear()
        self.assert_code("RECOVERY_REQUIRED", self.stop)
        self.assertEqual(0, self.rcon_calls)
        self.assertIsNone(self.adapter.created[0].poll())
        self.assertFalse(self.adapter.created[0].closed)

    def test_expired_stop_save_failure_keeps_recovery_and_no_success_proof(self):
        self.prepare()
        self.start()
        self.now = self.state()["expires"]
        def failed(process):
            process.proof["saves"]["results"]["player-data"] = False
            process.save_proof()
        self.stop_fault = failed
        self.assert_code("SAVE_FAILED", self.stop)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        self.assertIsNone(self.state()["runtime_proof"])
        with self.registry.transaction(read_only=True) as connection:
            operation = connection.execute("SELECT status FROM runtime_operations WHERE id='stop-01'").fetchone()
            self.assertEqual("RECOVERY_REQUIRED", operation[0])
            self.assertEqual(1, connection.execute("SELECT count(*) FROM reservations WHERE operation='stop-01'").fetchone()[0])

    def test_expired_stop_child_timeout_preserves_owned_group_and_reservations(self):
        self.prepare()
        self.start()
        self.now = self.state()["expires"]
        self.stop_fault = lambda process: process.children.append(22001)
        clock = [0.0]

        def advance(seconds):
            clock[0] += seconds

        with patch("dev_server.runtime_control.time.monotonic", side_effect=lambda: clock[0]), \
                patch("dev_server.runtime_control.time.sleep", side_effect=advance):
            self.assert_code("STOP_TIMEOUT", self.stop)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        self.assertFalse(self.adapter.created[0].closed)
        self.assertFalse(self.registry.runtime._load_run(self.state())["jvmAndChildrenExited"])
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(3, connection.execute("SELECT count(*) FROM endpoint_reservations").fetchone()[0])

    def test_prepare_preserves_existing_data_and_requires_empty_slot(self):
        root = self.root / "instances/persistent-01"
        root.mkdir()
        (root / "human-data").write_bytes(b"preserve")
        self.assert_code("EXISTING_DATA", self.prepare)
        self.assertEqual(b"preserve", (root / "human-data").read_bytes())
        self.assertEqual("LEASED_STOPPED", self.state()["state"])

    def test_dry_run_no_database_files_reservation_or_process_side_effect(self):
        def counts():
            with self.registry.transaction(read_only=True) as connection:
                return [connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                        for table in ("runtime_operations", "runs", "reservations", "endpoint_reservations")]
        before = counts()
        self.command("prepare", self.prepare_payload, "prepare-dry", True)
        self.assertFalse((self.root / "instances/persistent-01").exists())
        generation = self.prepare()
        entries = list(generation.rglob("*"))
        before_start = counts()
        with patch("dev_server.runtime_control.prebind") as probe:
            self.command("start", dict(self.token, timeoutSeconds=2), "start-dry", True)
            probe.assert_not_called()
        self.assertEqual(before_start, counts())
        self.assertEqual(entries, list(generation.rglob("*")))
        self.assertFalse(self.adapter.created)
        self.assertEqual([0, 0, 0, 0], before)

    def test_prepare_partial_failure_is_fenced_and_never_overwritten(self):
        with patch.object(self.registry.generation, "_write_tree", side_effect=OSError("secret-path")):
            self.assert_code("GENERATION_FAILED", self.prepare)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        self.assertTrue((self.root / "instances/persistent-01/staging/prepare-01").exists())
        self.assert_code("RECOVERY_REQUIRED", self.prepare)
        self.assert_code("UNAVAILABLE", lambda: self.acquire(operation="reacquire"))
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(2, connection.execute("SELECT count(*) FROM reservations").fetchone()[0])

    def test_lease_epoch_generation_and_operation_payload_fences(self):
        self.prepare()
        for fields, code in (({"leaseId": "old"}, "STALE_LEASE"), ({"epoch": 0}, "STALE_LEASE"),
                             ({"expectedGeneration": "old"}, "STALE_GENERATION")):
            self.assert_code(code, lambda: self.command("start", dict(self.token, timeoutSeconds=2, **fields), "fenced-start"))
        self.assert_code("OPERATION_CONFLICT", lambda: self.command("prepare", dict(self.prepare_payload, seed=18), "prepare-01"))
        self.now = 121
        self.assert_code("LEASE_EXPIRED", self.start)
        self.assertFalse(self.adapter.created)

    def test_start_nonce_mismatch_is_not_running(self):
        self.prepare()
        self.adapter.start_fault = lambda process: process.proof.update(startNonce="previous-run")
        self.assert_code("PROOF_MISMATCH", self.start)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        self.assertEqual(0, self.rcon_calls)
        self.assertFalse(self.adapter.created[0].closed)
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(3, connection.execute("SELECT count(*) FROM endpoint_reservations").fetchone()[0])

    def test_effective_root_mismatch_is_not_running(self):
        self.prepare()
        self.adapter.start_fault = lambda process: process.proof["startup"]["roots"].update(world=str(self.root / "wrong-world"))
        self.assert_code("ROOT_MISMATCH", self.start)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        self.assertEqual(0, self.rcon_calls)

    def test_management_bind_failure_is_not_running(self):
        self.prepare()
        self.adapter.start_fault = lambda process: process.proof["startup"].update(ready=False, managementStarted=False)
        self.assert_code("START_REJECTED", self.start)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        self.assertEqual(0, self.rcon_calls)

    def test_runtime_hash_mismatch_is_not_running(self):
        self.prepare()
        self.adapter.start_fault = lambda process: process.proof["identity"].update(runtimeManifestSha256="0" * 64)
        self.assert_code("PROOF_MISMATCH", self.start)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])

    def test_quota_refusal_creates_no_partial_generation(self):
        self.registry.inventory["quotaBytes"] = 1
        self.assert_code("NO_SPACE", self.prepare)
        self.assertFalse((self.root / "instances/persistent-01").exists())
        self.assertEqual("LEASED_STOPPED", self.state()["state"])

    def test_space_accepts_only_private_supervisor_socket(self):
        control = self.registry.runtime
        ipc = self.root / "manager/supervisor.sock"
        ipc.write_bytes(b"fixture")
        original = Path.lstat
        info = SimpleNamespace(st_mode=0o140600, st_uid=17)
        def lstat(path):
            return info if path == ipc else original(path)
        with patch("dev_server.runtime_control.os", SimpleNamespace(name="posix", getuid=lambda: 17, scandir=os.scandir)), \
                patch.object(Path, "lstat", lstat):
            control._space()
            for mode, owner in ((0o140666, 17), (0o140600, 18), (0o120600, 17), (0o100600, 17)):
                info.st_mode, info.st_uid = mode, owner
                self.assert_code("IPC_UNVERIFIED", control._space)
            info.st_mode, info.st_uid = 0o140600, 17
            other = self.root / "instances/unknown.sock"
            other.write_bytes(b"preserve")
            def unknown(path):
                return info if path in (ipc, other) else original(path)
            with patch.object(Path, "lstat", unknown), self.assertRaises(OSError):
                control._space()

    @unittest.skipUnless(sys.platform == "darwin", "macOS実Unix socketのquota走査")
    def test_live_supervisor_socket_does_not_block_prepare_or_start(self):
        listener = UnixListener(str(self.root / "manager/supervisor.sock"))
        try:
            self.prepare()
            self.start()
            self.stop()
        finally:
            listener.close()

    def test_operation_id_renew_race_is_rejected_at_registration(self):
        entered, proceed = threading.Event(), threading.Event()
        original = self.registry.runtime._space
        def space(required_bytes=0):
            original(required_bytes)
            entered.set()
            if not proceed.wait(3):
                raise AssertionError("試験同期期限超過")
        with patch.object(self.registry.runtime, "_space", side_effect=space), ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(dispatch, self.registry, new_request("prepare", self.prepare_payload, operation_id="shared-operation"))
            self.assertTrue(entered.wait(2))
            try:
                result = dispatch(self.registry, new_request("renew", dict(self.token, ttlSeconds=60), operation_id="shared-operation"))
                self.assertTrue(result["ok"], result)
            finally:
                proceed.set()
            self.assertEqual("OPERATION_CONFLICT", pending.result()["error"]["code"])
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(0, connection.execute("SELECT count(*) FROM runtime_operations").fetchone()[0])
        self.assertFalse((self.root / "instances/persistent-01").exists())
        self.assertEqual("LEASED_STOPPED", self.state()["state"])

    def test_operation_id_reference_race_is_rejected_at_registration(self):
        original = self.registry.runtime._space
        def space(required_bytes=0):
            original(required_bytes)
            self.registry.reserve_references(self.token, "prepare-01", ["artifact:fixture"])
        with patch.object(self.registry.runtime, "_space", side_effect=space):
            self.assert_code("OPERATION_CONFLICT", self.prepare)
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(0, connection.execute("SELECT count(*) FROM runtime_operations").fetchone()[0])
        self.assertFalse((self.root / "instances/persistent-01").exists())

    def assert_creation_preserved(self, stage):
        self.assert_code("RUNTIME_FAILED", self.start)
        run = self.registry.runtime._load_run(self.state())
        process = self.registry.runtime.processes[run["runId"]]
        self.assertIs(process, self.adapter.created[0])
        self.assertEqual(stage, process.stage)
        self.assertEqual(process.pid, run["creation"]["pid"])
        self.assertEqual(stage, run["creation"]["stage"])
        self.assertEqual(0, self.rcon_calls)
        self.assertFalse(process.closed)
        self.assertFalse(run["jvmAndChildrenExited"])
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(3, connection.execute("SELECT count(*) FROM endpoint_reservations").fetchone()[0])

    def test_identity_read_failure_preserves_created_owner(self):
        self.prepare()
        def fail(identity):
            raise OSError("識別取得失敗")
        self.adapter.identity_fault = fail
        self.assert_creation_preserved("CREATED")

    def test_creation_record_failure_preserves_created_owner(self):
        self.prepare()
        with patch("dev_server.runtime_control.write_json", side_effect=OSError("記録失敗")):
            self.assert_creation_preserved("CREATED")

    def test_creation_db_failure_preserves_created_owner(self):
        self.prepare()
        record = self.registry.runtime._record
        failed = []
        def fail_once(run, **kwargs):
            if run.get("creation") and not failed:
                failed.append(True)
                raise OSError("作成記録DB失敗")
            return record(run, **kwargs)
        with patch.object(self.registry.runtime, "_record", side_effect=fail_once):
            self.assert_creation_preserved("CREATED")

    def test_persistent_creation_db_failure_keeps_memory_owner_and_reservations(self):
        self.prepare()
        record = self.registry.runtime._record
        def fail(run, **kwargs):
            if run.get("creation"):
                raise OSError("作成記録DB継続失敗")
            return record(run, **kwargs)
        with patch.object(self.registry.runtime, "_record", side_effect=fail):
            self.assert_code("RUNTIME_FAILED", self.start)
        run = self.registry.runtime._load_run(self.state())
        process = self.registry.runtime.processes[run["runId"]]
        self.assertIs(process, self.adapter.created[0])
        self.assertEqual("CREATED", process.stage)
        self.assertFalse(process.closed)
        creation = json.loads((Path(run["proofPath"]).parent / "creation.json").read_text())
        self.assertEqual({"pid": process.pid, "stage": "CREATED", "ownerGroup": process.group}, creation)
        self.assertEqual(0, self.rcon_calls)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(3, connection.execute("SELECT count(*) FROM endpoint_reservations").fetchone()[0])

    def test_job_assignment_failure_preserves_verified_owner(self):
        self.prepare()
        def fail(process):
            raise OSError("Job割当失敗")
        self.adapter.creation_fault = fail
        self.assert_creation_preserved("VERIFIED")

    def test_start_timeout_preserves_owned_process_and_original_reservations(self):
        self.prepare()
        clock = [0.0]
        def started(process):
            process.proof.update(phase="INITIALIZING")
            clock[0] = 3.0
        self.adapter.start_fault = started
        with patch("dev_server.runtime_control.time.monotonic", side_effect=lambda: clock[0]):
            self.assert_code("START_TIMEOUT", self.start)
        self.assertEqual(0, self.rcon_calls)
        self.assertFalse(self.adapter.created[0].closed)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])

    def test_crash_does_not_replay_fake_running(self):
        self.prepare()
        self.start()
        self.adapter.created[0].exit_code = 1
        before = self.state()
        self.assert_code("PROCESS_MISMATCH", lambda: self.command("start", dict(self.token, timeoutSeconds=2), "start-01", True))
        self.assertEqual(before, self.state())
        self.assert_code("RECOVERY_REQUIRED", self.start)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])

    def test_bind_race_unknown_socket_does_not_stop_unrelated_rcon(self):
        self.prepare()
        self.adapter.socket_fault = lambda values: values.clear()
        self.assert_code("LISTENER_MISMATCH", self.start)
        self.assertEqual(0, self.rcon_calls)
        self.assertIsNone(self.adapter.created[0].poll())
        self.assertFalse(self.adapter.created[0].closed)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(3, connection.execute("SELECT count(*) FROM endpoint_reservations").fetchone()[0])

    def test_save_boolean_failure_rejects_stopped_proof(self):
        self.prepare()
        self.start()
        def failed(process):
            process.proof["saves"]["results"]["player-data"] = False
            process.save_proof()
        self.stop_fault = failed
        self.assert_code("SAVE_FAILED", self.stop)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        self.assertIsNone(self.state()["runtime_proof"])
        self.assertTrue(self.registry.runtime._load_run(self.state())["jvmAndChildrenExited"])
        self.assertFalse(self.registry.runtime._load_run(self.state())["runtimeSaveCompleted"])

    def test_nonzero_exit_is_not_saved(self):
        self.prepare()
        self.start()
        def failed(process):
            process.exit_code = 1
        self.stop_fault = failed
        self.assert_code("SAVE_FAILED", self.stop)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        self.assertIsNone(self.state()["runtime_proof"])

    def test_save_exception_rejects_zero_exit_and_completed_flag(self):
        self.prepare()
        self.start()
        def failed(process):
            process.proof["saves"]["failures"].append("vanilla-player-json")
            process.save_proof()
        self.stop_fault = failed
        self.assert_code("SAVE_FAILED", self.stop)
        self.assertEqual(0, self.adapter.created[0].poll())
        self.assertIsNone(self.state()["runtime_proof"])

    def test_pending_background_writer_rejects_zero_exit_and_completed_flag(self):
        self.prepare()
        self.start()
        def failed(process):
            process.proof["saves"]["pendingWriters"] = 1
            process.save_proof()
        self.stop_fault = failed
        self.assert_code("SAVE_FAILED", self.stop)
        self.assertEqual(0, self.adapter.created[0].poll())
        self.assertIsNone(self.state()["runtime_proof"])

    def test_rcon_failure_keeps_live_process_and_port_reservation(self):
        self.prepare()
        self.start()
        with patch("dev_server.runtime_control.runtime_rcon.stop", side_effect=RegistryError("RCON_FAILED", "認証失敗")):
            self.assert_code("RCON_FAILED", self.stop)
        self.assertIsNone(self.adapter.created[0].poll())
        self.assertFalse(self.adapter.created[0].closed)
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(3, connection.execute("SELECT count(*) FROM endpoint_reservations").fetchone()[0])

    def test_stop_timeout_keeps_child_reservation_and_never_kills(self):
        self.prepare()
        self.start()
        self.stop_fault = lambda process: process.children.append(22001)
        clock = [0.0]

        def advance(seconds):
            clock[0] += seconds

        with patch("dev_server.runtime_control.time.monotonic", side_effect=lambda: clock[0]), \
                patch("dev_server.runtime_control.time.sleep", side_effect=advance):
            self.assert_code("STOP_TIMEOUT", self.stop)
        self.assertFalse(self.adapter.created[0].closed)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(3, connection.execute("SELECT count(*) FROM endpoint_reservations").fetchone()[0])
        self.assertFalse(self.registry.runtime._load_run(self.state())["jvmAndChildrenExited"])

    def test_live_identity_mismatch_and_crash_replay_require_recovery(self):
        self.prepare()
        self.start()
        self.adapter.identity_fault = lambda identity: identity.update(bootId="another-boot")
        self.assert_code("RECOVERY_REQUIRED", self.stop)
        self.assertEqual(0, self.rcon_calls)
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])

    def test_supervisor_restart_keeps_generation_and_reservations_without_reloan(self):
        self.prepare()
        self.start()
        restarted = Registry(self.root, clock=lambda: self.now)
        restarted.begin_supervision()
        self.assert_code("RECOVERY_REQUIRED", lambda: restarted.execute("start", dict(self.token, timeoutSeconds=2), operation_id="start-02"))
        self.assertEqual("RECOVERY_REQUIRED", self.state()["state"])
        self.assertTrue((self.root / "instances/persistent-01/active.json").exists())
        with self.registry.transaction(read_only=True) as connection:
            self.assertEqual(3, connection.execute("SELECT count(*) FROM endpoint_reservations").fetchone()[0])

    def test_long_operation_has_no_db_lock_and_can_renew_and_read_other_slot(self):
        entered, proceed = threading.Event(), threading.Event()
        original = self.registry.generation._build
        def prepare(request, bundle, manifest, staging):
            entered.set()
            if not proceed.wait(3):
                raise AssertionError("試験同期期限超過")
            return original(request, bundle, manifest, staging)
        with patch.object(self.registry.generation, "_build", side_effect=prepare), ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(dispatch, self.registry, new_request("prepare", self.prepare_payload, operation_id="prepare-01"))
            self.assertTrue(entered.wait(2))
            try:
                renewed = dispatch(self.registry, new_request("renew", dict(self.token, ttlSeconds=60), operation_id="renew-during-prepare"))
                self.assertTrue(renewed["ok"], renewed)
                self.assertTrue(dispatch(self.registry, new_request("status", {"instanceId": "persistent-02"}))["ok"])
                busy = dispatch(self.registry, new_request("prepare", self.prepare_payload, operation_id="prepare-other"))
                self.assertEqual("LOCK_BUSY", busy["error"]["code"])
                second_token = self.acquire("persistent-02", "acquire-second-slot")
                second = dict(second_token, artifactId=self.artifact, generationId="00000000-0000-4000-8000-000000000002", seed=17, acceptEula=True)
                competing = dispatch(self.registry, new_request("prepare", second, operation_id="prepare-second-slot"))
                self.assertEqual("LOCK_BUSY", competing["error"]["code"])
                self.assertEqual("BUSY", dispatch(self.registry, new_request("shutdown", {}))["error"]["code"])
            finally:
                proceed.set()
            self.assertTrue(pending.result()["ok"])

    def _stale_socket_descriptor(self, run, generation, sock, *, controller_pid=99999):
        descriptor = {
            "version": 1,
            "purpose": "mod-control",
            "descriptorId": "desc-" + run["nonce"],
            "managementRoot": str(self.root),
            "instanceId": run["instanceId"],
            "leaseId": self.token["leaseId"],
            "epoch": self.token["epoch"],
            "generationId": run["generationId"],
            "runtimeRunId": run["runId"],
            "startNonce": run["nonce"],
            "artifactId": run["artifactId"],
            "runtimeManifestHash": run["manifestHash"],
            "worldRoot": str(generation / "world"),
            "shopDirectory": str(generation / "config/SushiEricServerMod/shop_data"),
            "controller": {"hostHash": "a" * 64, "bootId": BOOT_ID, "pid": controller_pid, "startId": "ctrl-1"},
            "endpoint": {"transport": "macos-unix", "address": str(sock)},
        }
        return canonical(descriptor)

    def test_stale_control_socket_cleanup_and_c5_c6_guards(self):
        generation = self.prepare()
        started = self.start()
        run_id = started["runId"]
        process = self.adapter.created[0]
        leaf = self.root / "manager/control" / run_id
        sock = leaf / "mod-control.sock"
        desc_path = leaf / "mod-control.json"
        pg_path = leaf / "postgresql.json"
        with self.registry.transaction() as connection:
            run = json.loads(connection.execute("SELECT record FROM runs WHERE id=?", (run_id,)).fetchone()[0])
            raw_desc = self._stale_socket_descriptor(run, generation, sock)
            desc_path.write_bytes(raw_desc)
            pg_raw = b'{"binding":{"database":"db_gen1"}}\n'
            pg_path.write_bytes(pg_raw)
            connection.execute("UPDATE run_admission SET descriptor_hash=? WHERE run=?", (digest(raw_desc), run_id))
        sock.write_bytes(b"")

        original_lstat = Path.lstat
        stat_overrides = {}
        unlinked = []
        fds = {}
        next_fd = [1000]

        def resolve_path(target, dir_fd=None):
            if dir_fd is None:
                return Path(target)
            base, _ = fds[dir_fd]
            return base / target

        def stat_for(target):
            real = original_lstat(target)
            if target in stat_overrides:
                return stat_overrides[target]
            mode = 0o40700 if target.is_dir() else 0o100600
            return SimpleNamespace(st_mode=mode, st_uid=17, st_dev=1, st_ino=real.st_ino,
                                   st_size=real.st_size, st_nlink=1, st_file_attributes=0)

        def fake_lstat(path):
            real = original_lstat(path)
            if path in stat_overrides:
                return stat_overrides[path]
            return real

        def fake_open(target, flags, mode=0o777, *, dir_fd=None):
            resolved = resolve_path(target, dir_fd)
            info = stat_for(resolved)
            if flags & 0x20000 and (info.st_mode & 0o170000) == 0o120000:
                raise OSError("symlink")
            if flags & 0x10000 and (info.st_mode & 0o170000) != 0o040000:
                raise NotADirectoryError(str(resolved))
            fd = next_fd[0]
            next_fd[0] += 1
            data = None if resolved.is_dir() else resolved.read_bytes()
            fds[fd] = (resolved, [data, 0])
            return fd

        def fake_fstat(fd):
            resolved, _ = fds[fd]
            return stat_for(resolved)

        def fake_stat(target, *, dir_fd=None, follow_symlinks=True):
            return stat_for(resolve_path(target, dir_fd))

        def fake_read(fd, size):
            _, state = fds[fd]
            data, pos = state
            chunk = data[pos:pos + size]
            state[1] = pos + len(chunk)
            return chunk

        def fake_close(fd):
            fds.pop(fd, None)

        def fake_unlink(target, *, dir_fd=None):
            resolved = resolve_path(target, dir_fd)
            unlinked.append(resolved)
            resolved.unlink()

        fake_os = SimpleNamespace(
            name="posix",
            O_RDONLY=0,
            O_DIRECTORY=0x10000,
            O_NOFOLLOW=0x20000,
            getuid=lambda: 17,
            scandir=os.scandir,
            open=fake_open,
            fstat=fake_fstat,
            stat=fake_stat,
            read=fake_read,
            close=fake_close,
            unlink=fake_unlink,
            fsync=lambda fd: None,
        )

        sock_info = SimpleNamespace(st_mode=0o140600, st_uid=17, st_dev=1, st_ino=9001,
                                    st_size=0, st_nlink=1, st_file_attributes=0)
        stat_overrides[sock] = sock_info

        # P再起動相当の新規Registry/RuntimeControl（sessions空）
        restarted = Registry(self.root, clock=lambda: self.now)
        restarted.runtime = RuntimeControl(restarted, process_adapter=self.adapter)
        restarted.runtime.managed = FakeManaged(restarted.runtime)

        with patch("dev_server.runtime_control.os", fake_os), patch.object(Path, "lstat", fake_lstat):
            # 正例: 終端確認済み旧runは_space()（unlink=False）で削除せず通過（修正前はOSErrorで失敗）
            process.exit_code = -9
            restarted.runtime._space()
            self.assertEqual([], unlinked)
            self.assertTrue(sock.exists())

            # 負例1: 旧M生存中はunlinkせず_space()でOSError拒否
            process.exit_code = None
            restarted.runtime.reap_control_sockets()
            self.assertEqual([], unlinked)
            self.assertTrue(sock.exists())
            with self.assertRaises(OSError):
                restarted.runtime._space()

            # 負例1b: 旧M終了済みでもownerGroup子プロセス残存中はunlinkせず拒否
            process.exit_code = -9
            process.children = [22001]
            restarted.runtime.reap_control_sockets()
            self.assertEqual([], unlinked)
            self.assertTrue(sock.exists())
            with self.assertRaises(OSError):
                restarted.runtime._space()
            process.children = []

            # 既存保持整合: 現ManagedRuntime.sessionsに保持中の異常slotはunlink/closeしない
            closed_endpoint = []
            restarted.runtime.managed.sessions["persistent-01"] = {
                "run": run_id,
                "endpoint": SimpleNamespace(listener=None, close=lambda *a: closed_endpoint.append(a)),
            }
            restarted.runtime.reap_control_sockets()
            self.assertEqual([], unlinked)
            self.assertEqual([], closed_endpoint)
            self.assertTrue(sock.exists())
            restarted.runtime.managed.sessions.clear()

            # 正例: refresh()でmod-control.sockのみunlinkし証拠ファイル・runsは不変
            restarted.runtime.refresh()
            self.assertEqual([sock], unlinked)
            self.assertFalse(sock.exists())
            self.assertEqual(raw_desc, desc_path.read_bytes())
            self.assertEqual(pg_raw, pg_path.read_bytes())
            with restarted.transaction(read_only=True) as connection:
                saved_run = json.loads(connection.execute("SELECT record FROM runs WHERE id=?", (run_id,)).fetchone()[0])
            self.assertFalse(saved_run["runtimeSaveCompleted"])
            self.assertFalse(saved_run["jvmAndChildrenExited"])

            # 正例: begin_supervision()でもmod-control.sockのみunlink
            sock.write_bytes(b"")
            unlinked.clear()
            restarted.begin_supervision()
            self.assertEqual([sock], unlinked)
            self.assertFalse(sock.exists())
            self.assertEqual(raw_desc, desc_path.read_bytes())

            # 負例2: runs未登録runId・別パスsocketはunlinkせずOSError拒否
            unknown_leaf = self.root / "manager/control/run-00000000000000000000000000000000"
            unknown_leaf.mkdir(parents=True)
            unknown_sock = unknown_leaf / "mod-control.sock"
            unknown_sock.write_bytes(b"")
            stat_overrides[unknown_sock] = SimpleNamespace(st_mode=0o140600, st_uid=17, st_dev=1, st_ino=9002,
                                                           st_size=0, st_nlink=1, st_file_attributes=0)
            unlinked.clear()
            restarted.runtime.reap_control_sockets()
            self.assertEqual([], unlinked)
            self.assertTrue(unknown_sock.exists())
            with self.assertRaises(OSError):
                restarted.runtime._space()
            unknown_sock.unlink()
            stat_overrides.pop(unknown_sock)

            other_sock = self.root / "instances/unknown.sock"
            other_sock.write_bytes(b"")
            stat_overrides[other_sock] = SimpleNamespace(st_mode=0o140600, st_uid=17, st_dev=1, st_ino=9003,
                                                         st_size=0, st_nlink=1, st_file_attributes=0)
            with self.assertRaises(OSError):
                restarted.runtime._space()
            other_sock.unlink()
            stat_overrides.pop(other_sock)

            # 負例3: 登録済みrunId配下でソケット権限0666・別UID・通常ファイル・symlink差替えはIPC_UNVERIFIED
            sock.write_bytes(b"")
            for bad_mode, bad_uid in ((0o140666, 17), (0o140600, 18), (0o100600, 17), (0o120600, 17)):
                stat_overrides[sock] = SimpleNamespace(st_mode=bad_mode, st_uid=bad_uid, st_dev=1, st_ino=9001,
                                                       st_size=0, st_nlink=1, st_file_attributes=0)
                unlinked.clear()
                restarted.runtime.reap_control_sockets()
                self.assertEqual([], unlinked)
                self.assertTrue(sock.exists())
                self.assert_code("IPC_UNVERIFIED", restarted.runtime._space)

            # 負例4: mod-control.json hash不一致はunlinkせずIPC_UNVERIFIED
            stat_overrides[sock] = sock_info
            desc_path.write_bytes(raw_desc[:-1] + b" ")
            unlinked.clear()
            restarted.runtime.reap_control_sockets()
            self.assertEqual([], unlinked)
            self.assertTrue(sock.exists())
            self.assert_code("IPC_UNVERIFIED", restarted.runtime._space)
            desc_path.write_bytes(raw_desc)

            # 負例5: 親directory（権限/symlink）とmod-control.json（symlink/hardlink/権限）
            for bad_target, bad_stat, space_is_oserror in (
                (self.root / "manager/control", SimpleNamespace(st_mode=0o40755, st_uid=17, st_dev=1, st_ino=9010, st_size=0, st_nlink=1, st_file_attributes=0), False),
                (leaf, SimpleNamespace(st_mode=0o120700, st_uid=17, st_dev=1, st_ino=9011, st_size=0, st_nlink=1, st_file_attributes=0), True),
                (desc_path, SimpleNamespace(st_mode=0o120600, st_uid=17, st_dev=1, st_ino=9012, st_size=len(raw_desc), st_nlink=1, st_file_attributes=0), True),
                (desc_path, SimpleNamespace(st_mode=0o100600, st_uid=17, st_dev=1, st_ino=9013, st_size=len(raw_desc), st_nlink=2, st_file_attributes=0), False),
                (desc_path, SimpleNamespace(st_mode=0o100644, st_uid=17, st_dev=1, st_ino=9014, st_size=len(raw_desc), st_nlink=1, st_file_attributes=0), False),
            ):
                stat_overrides[bad_target] = bad_stat
                unlinked.clear()
                restarted.runtime.reap_control_sockets()
                self.assertEqual([], unlinked)
                self.assertTrue(sock.exists())
                self.assert_code("IPC_UNVERIFIED", lambda: restarted.runtime._stale_control_socket(sock, sock_info, unlink=False))
                if space_is_oserror:
                    with self.assertRaises((OSError, RegistryError)) as space_error:
                        restarted.runtime._space()
                    if isinstance(space_error.exception, RegistryError):
                        self.assertEqual("IPC_UNVERIFIED", space_error.exception.code)
                else:
                    self.assert_code("IPC_UNVERIFIED", restarted.runtime._space)
                stat_overrides.pop(bad_target)

            # TOCTOU: unlink直前の再statでinode差替えを検出したらIPC_UNVERIFIEDでunlinkしない
            stat_calls = [0]
            base_stat = fake_os.stat
            def swapped_on_second_stat(target, *, dir_fd=None, follow_symlinks=True):
                result = base_stat(target, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
                if target == "mod-control.sock":
                    stat_calls[0] += 1
                    if stat_calls[0] >= 2:
                        return SimpleNamespace(st_mode=0o140600, st_uid=17, st_dev=1, st_ino=9999,
                                               st_size=0, st_nlink=1, st_file_attributes=0)
                return result
            fake_os.stat = swapped_on_second_stat
            unlinked.clear()
            self.assert_code("IPC_UNVERIFIED", lambda: restarted.runtime._stale_control_socket(sock, sock_info, unlink=True))
            self.assertEqual([], unlinked)
            self.assertTrue(sock.exists())
            fake_os.stat = base_stat

            # 並列競合: _space()のlstat時点でmod-control.sockが消えていても走査継続する
            def vanished_lstat(path):
                if path == sock:
                    raise FileNotFoundError(str(path))
                return fake_lstat(path)
            with patch.object(Path, "lstat", vanished_lstat):
                restarted.runtime._space()

    def test_stale_control_socket_precreate_boot_id_case_and_not_created(self):
        generation = self.prepare()
        started = self.start()
        run_id = started["runId"]
        ctrl_process = self.adapter.created[0]
        leaf = self.root / "manager/control" / run_id
        sock = leaf / "mod-control.sock"
        desc_path = leaf / "mod-control.json"

        # P1: creation is None、controller生存中、bootIdが大文字/小文字差のある同一UUID
        mixed_boot = "00000000-0000-4000-8000-abcdef000001"
        ctrl_process.identity["bootId"] = mixed_boot
        self.adapter.boot_id = lambda: mixed_boot
        with self.registry.transaction() as connection:
            run = json.loads(connection.execute("SELECT record FROM runs WHERE id=?", (run_id,)).fetchone()[0])
            run.pop("creation", None)
            run["identity"] = None
            raw_desc = self._stale_socket_descriptor(run, generation, sock, controller_pid=ctrl_process.pid)
            desc_obj = json.loads(raw_desc)
            desc_obj["controller"]["bootId"] = mixed_boot.upper()
            desc_obj["controller"]["startId"] = ctrl_process.identity["startId"]
            raw_desc = canonical(desc_obj)
            desc_path.write_bytes(raw_desc)
            connection.execute("UPDATE runs SET record=? WHERE id=?", (json.dumps(run), run_id))
            connection.execute("UPDATE run_admission SET gate='CLOSED', descriptor_hash=? WHERE run=?",
                               (digest(raw_desc), run_id))
            connection.execute("UPDATE runtime_operations SET status='PENDING' WHERE id=?", (run["startOperationId"],))
        sock.write_bytes(b"")

        original_lstat = Path.lstat
        sock_info = SimpleNamespace(st_mode=0o140600, st_uid=17, st_dev=1, st_ino=9101,
                                    st_size=0, st_nlink=1, st_file_attributes=0)
        unlinked = []
        fds = {}
        next_fd = [2000]

        def resolve_path(target, dir_fd=None):
            return Path(target) if dir_fd is None else fds[dir_fd][0] / target

        def stat_for(target):
            real = original_lstat(target)
            if target == sock:
                return sock_info
            return SimpleNamespace(st_mode=0o40700 if target.is_dir() else 0o100600, st_uid=17, st_dev=1,
                                   st_ino=real.st_ino, st_size=real.st_size, st_nlink=1, st_file_attributes=0)

        def fake_lstat(path):
            real = original_lstat(path)
            return sock_info if path == sock else real

        def fake_open(target, flags, mode=0o777, *, dir_fd=None):
            resolved = resolve_path(target, dir_fd)
            fd = next_fd[0]
            next_fd[0] += 1
            fds[fd] = (resolved, [None if resolved.is_dir() else resolved.read_bytes(), 0])
            return fd

        def fake_read(fd, size):
            _, state = fds[fd]
            chunk = state[0][state[1]:state[1] + size]
            state[1] += len(chunk)
            return chunk

        def fake_unlink(target, *, dir_fd=None):
            resolved = resolve_path(target, dir_fd)
            unlinked.append(resolved)
            resolved.unlink()

        fake_os = SimpleNamespace(
            name="posix", O_RDONLY=0, O_DIRECTORY=0x10000, O_NOFOLLOW=0x20000,
            getuid=lambda: 17, scandir=os.scandir, open=fake_open,
            fstat=lambda fd: stat_for(fds[fd][0]),
            stat=lambda target, *, dir_fd=None, follow_symlinks=True: stat_for(resolve_path(target, dir_fd)),
            read=fake_read, close=lambda fd: fds.pop(fd, None), unlink=fake_unlink, fsync=lambda fd: None,
        )

        restarted = Registry(self.root, clock=lambda: self.now)
        restarted.runtime = RuntimeControl(restarted, process_adapter=self.adapter)
        restarted.runtime.managed = FakeManaged(restarted.runtime)

        with patch("dev_server.runtime_control.os", fake_os), patch.object(Path, "lstat", fake_lstat):
            # P1: controller生存中はbootId大小文字差があってもunlinkせず_space()でOSError拒否
            restarted.runtime.reap_control_sockets()
            self.assertEqual([], unlinked)
            self.assertTrue(sock.exists())
            with self.assertRaises(OSError):
                restarted.runtime._space()

            # P2-1: creation={"pid": None, "stage": "NOT_CREATED", "ownerGroup": None} + gate=BLOCKED は後始末可能
            with restarted.transaction() as connection:
                run["creation"] = {"pid": None, "stage": "NOT_CREATED", "ownerGroup": None}
                connection.execute("UPDATE runs SET record=? WHERE id=?", (json.dumps(run), run_id))
                connection.execute("UPDATE run_admission SET gate='BLOCKED' WHERE run=?", (run_id,))
            restarted.runtime._space()
            self.assertEqual([], unlinked)
            restarted.runtime.reap_control_sockets()
            self.assertEqual([sock], unlinked)
            self.assertFalse(sock.exists())

    @unittest.skipUnless(sys.platform == "darwin", "macOS実AF_UNIX socketと実子プロセスSIGKILLの検証")
    def test_macos_real_unix_socket_sigkill_cleanup_and_restart(self):
        import signal
        import subprocess
        import uuid

        generation = self.prepare()
        second_token = self.acquire("persistent-02", "acquire-second-mac")
        second_prepare = dict(second_token, artifactId=self.artifact,
                              generationId="00000000-0000-4000-8000-000000000002", seed=17, acceptEula=True)
        self.command("prepare", second_prepare, "prepare-second-mac")
        second_token["expectedGeneration"] = second_prepare["generationId"]

        nonce = uuid.uuid4().hex
        run_id = "run-" + nonce
        leaf = self.root / "manager/control" / run_id
        sock = leaf / "mod-control.sock"
        desc_path = leaf / "mod-control.json"
        diagnostics = self.root / "instances/persistent-01/diagnostics" / run_id
        diagnostics.mkdir(parents=True)
        make_private(diagnostics, directory=True)

        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=str(generation),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (child.kill(), child.wait()) if child.poll() is None else None)
        child_identity = runtime_process.identity(child.pid)
        self.assertIsNotNone(child_identity)
        creation = {"pid": child.pid, "ownerGroup": child.pid, "stage": "RUNNING"}
        run = {
            "runId": run_id,
            "instanceId": "persistent-01",
            "generationId": self.prepare_payload["generationId"],
            "startOperationId": "start-mac-sigkill",
            "startRequestHash": "0" * 64,
            "artifactId": self.artifact,
            "nonce": nonce,
            "creation": creation,
            "identity": child_identity,
            "proofPath": str(diagnostics / "proof.json"),
            "cwd": str(generation.resolve()),
            "manifestHash": digest((generation / "runtime/runtime.json").read_bytes()),
            "endpoints": instance_endpoints(self.inventory["instances"][0]),
            "stopRequested": False,
            "jvmAndChildrenExited": False,
            "runtimeSaveCompleted": False,
        }
        from .mod_control_runtime import process_identity
        transport = ModControlTransport(["persistent-01"], wire_version=3)
        controller = process_identity(transport.native, runtime_process, os.getpid())
        descriptor = {
            "version": 1,
            "purpose": "mod-control",
            "descriptorId": uuid.uuid4().hex,
            "managementRoot": str(self.root),
            "instanceId": "persistent-01",
            "leaseId": self.token["leaseId"],
            "epoch": self.token["epoch"],
            "generationId": self.prepare_payload["generationId"],
            "runtimeRunId": run_id,
            "startNonce": nonce,
            "artifactId": self.artifact,
            "runtimeManifestHash": run["manifestHash"],
            "worldRoot": str(generation / "world"),
            "shopDirectory": str(generation / "config/SushiEricServerMod/shop_data"),
            "controller": controller,
            "endpoint": {"transport": "macos-unix", "address": str(sock)},
        }
        raw_desc = canonical(descriptor)
        context = {k: descriptor[k] for k in ("managementRoot", "instanceId", "leaseId", "epoch",
                                              "generationId", "runtimeRunId", "controller")}
        context["descriptorSha256"] = digest(raw_desc)
        endpoint = transport.create(context, raw_desc)
        # 異常終了相当: listenerをunlinkせずsocket fdだけ閉じて実AF_UNIXソケットを残す
        endpoint.listener.stream.close()
        endpoint.pin.close()
        endpoint.controller.close()
        self.assertTrue(sock.exists())

        with self.registry.transaction() as connection:
            connection.execute("INSERT INTO runtime_operations VALUES (?,?,?,?,?,?)",
                               ("start-mac-sigkill", "0" * 64, "start", "persistent-01", "RECOVERY_REQUIRED", "{}"))
            connection.execute("INSERT INTO runs VALUES (?,?,?,?)",
                               (run_id, "persistent-01", run["generationId"], json.dumps(run)))
            connection.execute("INSERT INTO run_admission VALUES (?,?,?,?,?,?,'BLOCKED',1,?,?)",
                               (run_id, "persistent-01", self.token["leaseId"], self.token["epoch"],
                                run["generationId"], nonce, digest(raw_desc), "start-mac-sigkill"))
            connection.execute("UPDATE instances SET state='RECOVERY_REQUIRED', run_id=? WHERE id='persistent-01'", (run_id,))

        desc_before = desc_path.read_bytes()
        desc_stat_before = desc_path.lstat()

        # 子プロセス生存中は_space()が拒否する
        restarted = Registry(self.root, clock=lambda: self.now)
        with self.assertRaises(OSError):
            restarted.runtime._space()

        # SIGKILLで異常終了させる
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=5)

        # 1. dry_run相当の_space()はunlinkせずに通過（修正前はOSErrorで失敗）
        restarted.runtime._space()
        self.assertTrue(sock.exists())

        # 2. begin_supervision()で実mod-control.sockのみunlinkし証拠は不変
        restarted.begin_supervision()
        self.assertFalse(sock.exists())
        self.assertEqual(desc_before, desc_path.read_bytes())
        desc_stat_after = desc_path.lstat()
        self.assertEqual((desc_stat_before.st_dev, desc_stat_before.st_ino),
                         (desc_stat_after.st_dev, desc_stat_after.st_ino))
        with restarted.transaction(read_only=True) as connection:
            saved_run = json.loads(connection.execute("SELECT record FROM runs WHERE id=?", (run_id,)).fetchone()[0])
        self.assertFalse(saved_run["runtimeSaveCompleted"])
        self.assertFalse(saved_run["jvmAndChildrenExited"])

        # 3. 別枠の復旧後startが成功する
        restarted.runtime = RuntimeControl(restarted, process_adapter=self.adapter)
        restarted.runtime.managed = FakeManaged(restarted.runtime)
        with restarted.transaction() as connection:
            connection.execute("UPDATE instances SET state='LEASED_STOPPED' WHERE id='persistent-02'")
        result = restarted.execute("start", dict(second_token, timeoutSeconds=2), operation_id="start-second-after-reap")
        self.assertTrue(result["running"])
