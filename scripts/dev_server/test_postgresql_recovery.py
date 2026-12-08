"""停止中PGの再照合を元sessionと正常点へ限定する直接要求試験。"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from .build_inputs import canonical
from .contracts import ContractError
from .registry import Registry, RegistryError
from .supervisor import supervise
from .ssh_broker import Broker
from .test_connection_profiles import example_profile
from . import test_postgresql_writer_control as writer_fixture
from . import runtime_process
from .runtime_control import RuntimeControl


class RecoveryTests(writer_fixture.RegistryFixture, unittest.TestCase):
    setUp = writer_fixture.WriterTests.setUp
    prepare = writer_fixture.WriterTests.prepare
    row = writer_fixture.WriterTests.row
    cleanup_writer = writer_fixture.WriterTests.cleanup_writer
    invoke = writer_fixture.WriterTests.invoke
    open = writer_fixture.WriterTests.open
    host_request = writer_fixture.WriterTests.host_request

    def restart(self):
        self.registry.writer.postgresql.processes.clear()
        self.registry = Registry(self.root, clock=lambda: self.now)
        self.registry.runtime.configure_postgresql("persistent-01", self.backend, self.backend.game,
            capacity_approval=self.approval, prepare_timeout_seconds=60)
        self.registry.begin_supervision()

    def recover(self, **extra):
        return self.invoke("recover", dict(self.token, action="resume", targetOperationId=None,
                                          ttlSeconds=100, **extra))

    def test_normal_recover_probes_pg_and_preserves_original_lease(self):
        self.restart()
        before = self.row()
        result = self.recover()
        self.assertTrue(result["ok"], result)
        self.assertIn("probe", self.backend.calls)
        after = self.row()
        self.assertEqual("READY", after["state"])
        self.assertEqual((before["lease"], before["epoch"], before["generation"]),
                         (after["lease"], after["epoch"], after["generation"]))

    def test_ended_h_allows_profile_registration_after_p_process_restart(self):
        self.open()
        original, request = self.host_request()
        self.assertTrue(self.invoke("writer-io", dict(self.binding, request=request), original)["ok"])
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        with self.registry.transaction() as connection:
            connection.execute("UPDATE instances SET state='RECOVERY_REQUIRED' WHERE id='persistent-01'")
        self.registry = Registry(self.root, clock=lambda: self.now)
        before, calls = self.row(), list(self.backend.calls)
        self.registry.runtime.configure_postgresql("persistent-01", self.backend, self.backend.game,
            capacity_approval=self.approval, prepare_timeout_seconds=60)
        self.assertEqual(calls, self.backend.calls)
        self.assertEqual(before, self.row())
        self.assertFalse(self.invoke("writer-open", self.payload)["ok"])
        with patch.object(self.backend, "runtime_host", side_effect=ContractError("dirty")):
            self.assertEqual("RECOVERY_REQUIRED", self.recover()["error"]["code"])
        self.assertEqual(before, self.row())
        self.assertTrue(self.recover()["ok"])
        self.assertEqual("READY", self.row()["state"])

    def test_profile_registration_without_pending_h_keeps_live_and_incomplete_guards(self):
        for state, writers, children, pending, bound in (
            ("RUNNING", 0, 0, 0, 1), ("STARTING", 0, 0, 0, 1), ("STOPPING", 0, 0, 0, 1),
            ("RECOVERY_REQUIRED", 1, 0, 0, 1), ("RECOVERY_REQUIRED", 0, 1, 0, 1),
            ("RECOVERY_REQUIRED", 0, 0, 1, 1), ("RECOVERY_REQUIRED", 0, 0, 0, 0),
        ):
            with self.subTest(state=state, writers=writers, children=children, pending=pending, bound=bound):
                with self.registry.transaction() as connection:
                    connection.execute("UPDATE instances SET state=?,writers=?,children=?,pending=?,generation_bound=? WHERE id='persistent-01'",
                                       (state, writers, children, pending, bound))
                runtime = RuntimeControl(self.registry)
                with self.assertRaises(RegistryError) as caught:
                    runtime.configure_postgresql("persistent-01", self.backend, self.backend.game,
                        capacity_approval=self.approval, prepare_timeout_seconds=60)
                self.assertEqual("PROFILE_REQUIRED", caught.exception.code)
                self.assertEqual({}, runtime.postgresql)

    def test_recover_rejects_dirty_live_and_old_backend_without_normalizing(self):
        self.restart()
        for error in ("dirty", "live", "old backend", "DB/file conflict"):
            with self.subTest(error=error), patch.object(self.backend, "runtime_host", side_effect=ContractError(error)):
                before = self.row()
                result = self.recover()
                self.assertFalse(result["ok"], result)
                self.assertEqual("RECOVERY_REQUIRED", result["error"]["code"], result)
                self.assertEqual(before, self.row())

    def test_original_lookup_after_p_restart_uses_saved_bytes_and_stays_read_only(self):
        self.open()
        original, request = self.host_request()
        self.failure = "reply"
        self.assertFalse(self.invoke("writer-io", dict(self.binding, request=request), original)["ok"])
        self.failure = None
        self.children[0].code = 0
        self.restart()
        with patch("dev_server.runtime_process.identity", return_value=None), \
                patch("dev_server.runtime_process.recorded_members", return_value=[]):
            self.registry.writer.postgresql.recover()
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
        check = self.invoke("writer-check", dict(self.binding, originalOperationId=original))
        self.assertTrue(check["ok"], check)
        attached = self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=original))
        self.assertTrue(attached["ok"], attached)
        self.assertEqual("lookup", attached["result"]["context"]["access"])
        result = self.invoke("writer-io", dict(self.binding, request=dict(action="host-lookup",
            originalOperationId=original, requestJson=request["requestJson"])))
        self.assertTrue(result["ok"], result)
        self.assertEqual("COMPLETE", json.loads(result["result"]["lookupResponseJson"])["outcome"])
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
        self.assertEqual(2, len(self.children))
        self.assertTrue(self.children[-1].lookup)
        self.assertEqual([], self.children[-1].sent)
        self.assertFalse(self.backend.connected)
        for req in (dict(action="list", path="shop_data"), request):
            denied = self.invoke("writer-io", dict(self.binding, request=req))
            self.assertFalse(denied["ok"], denied)
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])

    def test_original_lookup_initializes_cold_backend_placement_before_catalog(self):
        self.open()
        original, request = self.host_request()
        self.assertTrue(self.invoke("writer-io", dict(self.binding, request=request), original)["ok"])
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        self.restart()
        prepared = False
        placement, observe = self.backend.verify_placement, self.backend.observe

        def verify_placement(*args, **kwargs):
            nonlocal prepared
            result = placement(*args, **kwargs)
            prepared = True
            return result

        def cold_catalog(*args, **kwargs):
            if not prepared:
                raise AttributeError('cluster_identity')
            return observe(*args, **kwargs)

        self.assertTrue(self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=original))["ok"])
        with patch.object(self.backend, "verify_placement", side_effect=verify_placement) as checked, \
                patch.object(self.backend, "observe", side_effect=cold_catalog):
            result = self.invoke("writer-io", dict(self.binding, request=dict(action="host-lookup",
                originalOperationId=original, requestJson=request["requestJson"])))
        self.assertTrue(result["ok"], result)
        checked.assert_called_once()
        self.assertEqual("COMPLETE", json.loads(result["result"]["lookupResponseJson"])["outcome"])
        self.assertTrue(self.children[-1].lookup)
        self.assertEqual([], self.children[-1].sent)
        self.assertFalse(self.backend.connected)

    def test_lookup_recovery_still_rejects_wrong_token_body_and_expiry(self):
        self.open()
        original, request = self.host_request()
        self.invoke("writer-io", dict(self.binding, request=request), original)
        self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))
        self.restart()
        for extra in (dict(epoch=self.token["epoch"] + 1), dict(expectedGeneration="other")):
            result = self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=original, **extra))
            self.assertFalse(result["ok"], result)
        self.now += 100
        result = self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=original))
        self.assertEqual("LEASE_EXPIRED", result["error"]["code"], result)
        recovered = self.recover()
        self.assertTrue(recovered["ok"], recovered)
        self.assertTrue(self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=original))["ok"])
        changed = request["requestJson"] + " "
        result = self.invoke("writer-io", dict(self.binding, request=dict(action="host-lookup",
            originalOperationId=original, requestJson=changed)))
        self.assertEqual("OPERATION_CONFLICT", result["error"]["code"], result)
        self.assertEqual(1, len(self.children))

    def test_live_h_failure_does_not_stop_supervisor_accepting_other_requests(self):
        self.open()
        self.restart()
        class Accepted(Exception):
            pass
        def accept(**kwargs):
            self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
            self.assertEqual(1, self.row()["writers"])
            result = self.invoke("status", dict(instanceId="persistent-01"))
            self.assertTrue(result["ok"], result)
            raise Accepted()
        @contextmanager
        def listener(root):
            yield SimpleNamespace(accept=accept)
        control = self.registry.writer.postgresql
        with patch("dev_server.supervisor.listener", listener), \
                patch.object(control, "_finish", side_effect=RegistryError("WRITER_PENDING", "live H")):
            with self.assertRaises(Accepted):
                supervise(self.root, registry=self.registry)

    def test_old_os_boot_does_not_observe_current_pid_or_group(self):
        self.open()
        control = self.registry.writer.postgresql
        with self.registry.transaction(read_only=True) as connection:
            meta = control._get(connection, self.payload["sessionId"])
        meta["identity"] = dict(pid=meta["creation"]["pid"], bootId="old-boot")
        control._save(meta)
        control.processes.clear()
        with patch("dev_server.runtime_process.boot_id", return_value="new-boot"), \
                patch("dev_server.runtime_process.identity", side_effect=AssertionError("別bootのPIDを採用した")), \
                patch("dev_server.runtime_process.recorded_members", side_effect=AssertionError("別bootのgroupを採用した")):
            control._finish(meta, time.monotonic() + 1)
        self.assertEqual("CLOSED", meta["resourceState"])
        self.assertEqual("CLOSED", meta["gateState"])
        self.assertEqual(0, self.row()["writers"])

    def test_pg_start_ignores_legacy_closed_packet_and_rejects_legacy_entry(self):
        with self.registry.transaction() as connection:
            connection.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                ("legacy-open", "f" * 64, "offline-open", "persistent-01", "COMPLETED",
                 json.dumps(dict(termination=dict(generationId=self.generation)))))
        with self.registry.transaction(read_only=True) as connection:
            self.registry.runtime._start_guard(connection, self.row())
        result = self.invoke("offline-start", dict(self.token, timeoutSeconds=2,
            openOperationId="legacy-open", readOperationId="legacy-read", ready={}))
        self.assertEqual("NOT_IMPLEMENTED", result["error"]["code"], result)

    def test_recover_rejects_unknown_runtime_and_preserves_data_operation(self):
        self.restart()
        with self.registry.transaction() as connection:
            connection.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                ("old-transaction", "f" * 64, "offline-open", "persistent-01", "PENDING", "{}"))
        result = self.recover()
        self.assertFalse(result["ok"], result)
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])

    def test_normal_recover_dry_run_replay_and_operation_conflict(self):
        self.restart()
        request = dict(self.token, action="resume", targetOperationId=None, ttlSeconds=100)
        before = self.row()
        preview = self.invoke("recover", request, dry=True)
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(before, self.row())
        operation = str(uuid.uuid4())
        first = self.invoke("recover", request, operation)
        self.assertTrue(first["ok"], first)
        self.now += 1
        before = self.row()
        replay = self.invoke("recover", request, operation)
        self.assertTrue(replay["ok"], replay)
        self.assertTrue(replay["result"]["replayed"])
        self.assertEqual(before, self.row())
        conflict = self.invoke("recover", dict(request, ttlSeconds=101), operation)
        self.assertEqual("OPERATION_CONFLICT", conflict["error"]["code"], conflict)

    def test_recover_rechecks_foreign_reservation_after_pg_probe(self):
        self.restart()
        original = self.backend.runtime_host
        def change(*args, **kwargs):
            result = original(*args, **kwargs)
            with self.registry.transaction() as connection:
                connection.execute("UPDATE instances SET pending=1 WHERE id=?", (self.token["instanceId"],))
            return result
        with patch.object(self.backend, "runtime_host", side_effect=change):
            result = self.recover()
        self.assertFalse(result["ok"], result)
        self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])

    def test_refresh_uses_metadata_after_acquiring_session_lock(self):
        self.open()
        control = self.registry.writer.postgresql
        session = self.payload["sessionId"]
        original_lock = control.locks[self.token["instanceId"]]
        with self.registry.transaction(read_only=True) as connection:
            meta = control._get(connection, session)
        caller = dict(meta["caller"])
        meta["caller"]["startMillis"] += 1
        control._save(meta)
        class ChangedLock:
            def acquire(inner, **kwargs):
                acquired = original_lock.acquire(**kwargs)
                if acquired:
                    meta["caller"] = caller
                    control._save(meta)
                return acquired
            def release(inner):
                original_lock.release()
        with patch.dict(control.locks, {self.token["instanceId"]: ChangedLock()}):
            control.refresh()
        self.assertEqual(1, self.row()["writers"])
        self.assertFalse(self.children[0].closed)
        self.assertNotIn(session, control.cleanup_after)

    def test_native_caller_probe_does_not_starve_session_requests(self):
        self.open()
        entered, release = threading.Event(), threading.Event()
        errors = []
        def identity(pid):
            if threading.current_thread() is not thread:
                return self.caller
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            return self.caller
        def refresh():
            try:
                self.registry.writer.postgresql.refresh()
            except BaseException as error:
                errors.append(error)
        with self.registry.transaction(read_only=True) as connection:
            self.caller = self.registry.writer.postgresql._get(connection, self.payload["sessionId"])["caller"]
        with patch.object(self.registry.writer.process_adapter, "identity", side_effect=identity):
            thread = threading.Thread(target=refresh)
            thread.start()
            try:
                self.assertTrue(entered.wait(timeout=5))
                operation, request = self.host_request("read")
                result = self.invoke("writer-io", dict(self.binding, request=request), operation)
                self.assertTrue(result["ok"], result)
            finally:
                release.set()
                thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(1, self.row()["writers"])

    def test_refresh_without_profile_preserves_target_and_accepts_status(self):
        self.open()
        self.registry.runtime.postgresql.clear()
        self.registry.writer.postgresql.locks.clear()
        self.registry.writer.postgresql.refresh()
        result = self.invoke("status", dict(instanceId=self.token["instanceId"]))
        self.assertTrue(result["ok"], result)
        self.assertEqual(1, self.row()["writers"])

    def test_idle_caller_loss_and_lease_expiry_close_only_original_h(self):
        self.open()
        with patch.object(self.registry.writer.process_adapter, "identity", return_value=None):
            self.registry.writer.postgresql.refresh()
        self.assertTrue(self.children[0].closed)
        self.assertEqual(0, self.row()["writers"])
        self.payload["sessionId"] = str(uuid.uuid4())
        self.open()
        self.now += 100
        self.registry.writer.postgresql.refresh()
        self.assertTrue(self.children[1].closed)
        self.assertEqual(0, self.row()["writers"])
        self.assertFalse(self.backend.connected)

    def test_prior_m_recover_requires_saved_exit_and_original_group_gone(self):
        self.restart()
        with self.registry.transaction() as connection:
            connection.execute("UPDATE instances SET run_id='prior-m' WHERE id=?", (self.token["instanceId"],))
        run = dict(jvmAndChildrenExited=True, runtimeSaveCompleted=True,
                   identity=dict(pid=12345, bootId="same-boot"), creation=dict(pid=12345), nonce="prior-m")
        with patch.object(self.registry.runtime, "_load_run", return_value=run), \
                patch("dev_server.runtime_process.boot_id", return_value="same-boot"), \
                patch("dev_server.runtime_process.identity", return_value=None), \
                patch("dev_server.runtime_process.recorded_members", return_value=[12346]):
            blocked = self.recover()
        self.assertEqual("PROCESS_MISMATCH", blocked["error"]["code"], blocked)
        run["runtimeSaveCompleted"] = False
        with patch.object(self.registry.runtime, "_load_run", return_value=run):
            blocked = self.recover()
        self.assertEqual("PROOF_REQUIRED", blocked["error"]["code"], blocked)
        run["runtimeSaveCompleted"] = True
        with patch.object(self.registry.runtime, "_load_run", return_value=run), \
                patch("dev_server.runtime_process.boot_id", return_value="new-boot"), \
                patch("dev_server.runtime_process.identity", side_effect=AssertionError("別bootのPID照会")):
            result = self.recover()
        self.assertTrue(result["ok"], result)
        self.assertEqual("LEASED_STOPPED", self.row()["state"])
        self.assertEqual("prior-m", self.row()["run_id"])

    def test_pg_start_reuses_normal_point_after_old_boot_without_adopting_pid(self):
        with self.registry.transaction() as connection:
            connection.execute("UPDATE instances SET run_id='prior-m' WHERE id=?", (self.token["instanceId"],))
        run = dict(jvmAndChildrenExited=True, runtimeSaveCompleted=True,
                   identity=dict(pid=12345, bootId="old-boot"), creation=dict(pid=12345), nonce="prior-m")
        class AdmissionReached(Exception):
            pass
        with patch.object(self.registry.runtime, "_active", return_value=self.destination), \
                patch.object(self.registry.runtime, "_load_run", return_value=run), \
                patch.object(self.registry.runtime.process_adapter, "identity", return_value=dict(pid=12345)), \
                patch("dev_server.runtime_process.boot_id", return_value="new-boot"), \
                patch("dev_server.runtime_process.identity", side_effect=AssertionError("別bootのPID照会")), \
                patch("dev_server.runtime_control.verify_bundle", side_effect=AdmissionReached):
            with self.assertRaises(AdmissionReached):
                self.invoke("start", dict(self.token, timeoutSeconds=2))
        self.assertEqual("READY", self.row()["state"])

    def test_ssh_lookup_after_restart_keeps_owner_and_new_edit_checks(self):
        self.open()
        original, request = self.host_request()
        self.assertTrue(self.invoke("writer-io", dict(self.binding, request=request), original)["ok"])
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        self.restart()
        profile = example_profile("windows" if os.name == "nt" else "macos", "ssh")
        profile.update(managementRoot=str(self.root), python=sys.executable,
                       cli=str(Path(__file__).parents[1] / "dev-server.py"))
        calls = []
        def call(command, payload, operation):
            calls.append(command)
            return self.invoke(command, payload, operation)
        def send(broker, command, payload):
            return broker.execute(dict(version=1, command=command, operationId=str(uuid.uuid4()), payload=payload))
        owner = self.row()["owner"]
        bad = Broker(self.root, profile, self.token["instanceId"], "bad-lookup", call=call)
        denied = send(bad, "open", dict(self.binding, owner="other-owner", intent="lookup", originalOperationId=original))
        self.assertFalse(denied["ok"], denied)
        self.assertEqual("OWNER_MISMATCH", denied["error"]["code"], denied)
        self.assertNotIn("writer-open", calls)
        for index, changed in enumerate((dict(epoch=self.token["epoch"] + 1), dict(expectedGeneration="other"))):
            with self.subTest(changed=changed):
                bad = Broker(self.root, profile, self.token["instanceId"], "bad-token-" + str(index), call=call)
                denied = send(bad, "open", dict(self.binding, owner=owner, intent="lookup",
                                                originalOperationId=original, **changed))
                self.assertFalse(denied["ok"], denied)
                self.assertEqual(1, len(self.children))
        calls.clear()
        broker = Broker(self.root, profile, self.token["instanceId"], "restored-lookup", call=call)
        attached = send(broker, "open", dict(self.binding, owner=owner, intent="lookup", originalOperationId=original))
        self.assertTrue(attached["ok"], attached)
        self.assertNotIn("lease-check", calls)
        checked = send(broker, "check", dict(originalOperationId=original))
        self.assertTrue(checked["ok"], checked)
        found = send(broker, "io", dict(request=dict(action="host-lookup", originalOperationId=original,
                                                     requestJson=request["requestJson"])))
        self.assertTrue(found["ok"], found)
        self.assertEqual("COMPLETE", json.loads(found["result"]["lookupResponseJson"])["outcome"])
        self.assertTrue(send(broker, "close", {})["ok"])
        self.now += 100
        expired = Broker(self.root, profile, self.token["instanceId"], "expired-lookup", call=call)
        denied = send(expired, "open", dict(self.binding, owner=owner, intent="lookup", originalOperationId=original))
        self.assertEqual("LEASE_EXPIRED", denied["error"]["code"], denied)
        editor = Broker(self.root, profile, self.token["instanceId"], "new-edit", call=call)
        denied = send(editor, "open", dict(self.binding, sessionId=str(uuid.uuid4()), owner=owner, intent="edit"))
        self.assertFalse(denied["ok"], denied)
        self.assertEqual("RECOVERY_REQUIRED", denied["error"]["code"], denied)
        self.assertEqual(2, len(self.children))

    def test_recover_and_start_guard_allow_retained_databases_and_superseded_ops(self):
        from . import test_postgresql_release as release_fixture
        from .build_inputs import digest
        from .local_ipc import make_private
        from . import storage
        old_journal = release_fixture.ReleaseTests.retained_database(self)
        old_gen = json.loads((old_journal / "request.json").read_bytes())["target"]["generation"]
        restore_op = "pg-media-restore-recovery"
        restore_payload = dict(self.token, expectedGeneration=old_gen, snapshotId="snap-1",
                               artifactId=self.request["artifactId"], generationId=self.generation, acceptEula=True)
        restore_fp = digest(canonical(dict(command="restore", payload=restore_payload)))
        restore_result = dict(instanceId="persistent-01", generation=self.generation,
                              artifactId=self.request["artifactId"], prepared=True, restored=True,
                              snapshotId="snap-1", operationId=restore_op, supersededGeneration=old_gen)
        restore_journal = self.root / "manager/operations" / ("generation-" + restore_op)
        restore_journal.mkdir(parents=True)
        make_private(restore_journal, directory=True)
        storage.write(restore_journal / "requested.json", canonical(dict(
            operationId=restore_op, fingerprint=restore_fp, command="restore", payload=restore_payload,
            old=dict(id="persistent-01", generation=old_gen, lease=self.token["leaseId"], epoch=self.token["epoch"]),
            postgresqlMediaRestore=True)))
        storage.write(restore_journal / "completed.json", canonical(restore_result))
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      (restore_op, restore_fp, "restore", "persistent-01", "COMPLETED",
                       canonical(restore_result).decode()))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("old-failed-stop", "f"*64, "stop", "persistent-01", "SUPERSEDED", '{"error":"STOP_TIMEOUT"}'))
        self.restart()
        result = self.recover()
        self.assertTrue(result["ok"], result)
        self.assertEqual("READY", self.row()["state"])
        with self.registry.transaction(read_only=True) as c:
            self.registry.runtime._start_guard(c, self.row())

    def test_recover_still_rejects_incomplete_database_reservation_and_unbacked_superseded(self):
        from . import test_postgresql_release as release_fixture
        journal = release_fixture.ReleaseTests.retained_database(self)
        op = json.loads((journal / "request.json").read_bytes())["operationId"]
        self.restart()
        with self.registry.transaction() as c:
            c.execute("UPDATE runtime_operations SET status='PENDING' WHERE id=?", (op,))
        denied = self.recover()
        self.assertFalse(denied["ok"], denied)
        self.assertEqual("RECOVERY_REQUIRED", denied["error"]["code"])
        # 裏付けとなる完了済みrestore journalなしの偽SUPERSEDED操作は拒否される。
        with self.registry.transaction() as c:
            c.execute("UPDATE runtime_operations SET status='COMPLETED' WHERE id=?", (op,))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("fake-superseded-stop", "e"*64, "stop", "persistent-01", "SUPERSEDED", "{}"))
        denied = self.recover()
        self.assertFalse(denied["ok"], denied)
        self.assertEqual("RECOVERY_REQUIRED", denied["error"]["code"])
        with self.registry.transaction(read_only=True) as c:
            with self.assertRaises(RegistryError):
                self.registry.runtime._start_guard(c, self.row())

    def test_new_p1_public_stop_joins_direct_stop_with_backed_superseded_stop_and_rejects_unbacked(self):
        from . import test_postgresql_release as release_fixture
        from .build_inputs import digest
        from .local_ipc import make_private
        from . import storage
        old_journal = release_fixture.ReleaseTests.retained_database(self)
        old_gen = json.loads((old_journal / "request.json").read_bytes())["target"]["generation"]
        restore_op = "pg-media-restore-stop-join"
        restore_payload = dict(self.token, expectedGeneration=old_gen, snapshotId="snap-1",
                               artifactId=self.request["artifactId"], generationId=self.generation, acceptEula=True)
        restore_fp = digest(canonical(dict(command="restore", payload=restore_payload)))
        restore_result = dict(instanceId="persistent-01", generation=self.generation,
                              artifactId=self.request["artifactId"], prepared=True, restored=True,
                              snapshotId="snap-1", operationId=restore_op, supersededGeneration=old_gen)
        restore_journal = self.root / "manager/operations" / ("generation-" + restore_op)
        restore_journal.mkdir(parents=True)
        make_private(restore_journal, directory=True)
        storage.write(restore_journal / "requested.json", canonical(dict(
            operationId=restore_op, fingerprint=restore_fp, command="restore", payload=restore_payload,
            old=dict(id="persistent-01", generation=old_gen, lease=self.token["leaseId"], epoch=self.token["epoch"]),
            postgresqlMediaRestore=True)))
        storage.write(restore_journal / "completed.json", canonical(restore_result))
        run_id = "run-current-stop-join"
        direct_stop_id = "direct-stop-current"
        run_record = dict(runId=run_id, instanceId="persistent-01", generationId=self.generation,
                          artifactId=self.request["artifactId"], nonce="cur-nonce",
                          startOperationId="cur-start", startRequestHash="a"*64,
                          endpoints=dict(management=None), jvmAndChildrenExited=False, runtimeSaveCompleted=False)
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      (restore_op, restore_fp, "restore", "persistent-01", "COMPLETED", canonical(restore_result).decode()))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("old-failed-stop", "f"*64, "stop", "persistent-01", "SUPERSEDED", '{"error":"STOP_TIMEOUT"}'))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("cur-start", "a"*64, "start", "persistent-01", "COMPLETED", "{}"))
            c.execute("INSERT INTO runs VALUES(?,?,?,?)",
                      (run_id, "persistent-01", self.generation, canonical(run_record).decode()))
            c.execute("INSERT INTO run_admission VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (run_id, "persistent-01", self.token["leaseId"], self.token["epoch"],
                       self.generation, "cur-nonce", "OPEN", 1, None, "cur-start"))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      (direct_stop_id, "b"*64, "stop", "persistent-01", "PENDING", json.dumps(dict(runId=run_id))))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("cur-ctrl-stop", "c"*64, "mod-control/STOP_BLOCK", "persistent-01", "PENDING", "{}"))
            c.execute("UPDATE instances SET state='RUNNING',run_id=?,pending=0 WHERE id='persistent-01'", (run_id,))
        self.registry.runtime.processes[run_id] = object()
        self.registry.runtime.managed = SimpleNamespace(sessions={
            "persistent-01": dict(direct_stop=True, stop_operation=direct_stop_id, run=run_id)})
        joined_result = dict(instanceId="persistent-01", generation=self.generation, runId=run_id, runtimeStopped=True)
        with patch.object(self.registry.runtime, "refresh"), \
                patch.object(self.registry.runtime, "_active", return_value=self.destination), \
                patch.object(self.registry.runtime, "_join_direct_stop", return_value=joined_result) as joined:
            res = self.registry.execute("stop", dict(self.token, timeoutSeconds=10), operation_id="pub-stop-join")
        self.assertEqual(joined_result, res)
        joined.assert_called_once()
        # 裏付けとなるrestore記録を消した偽SUPERSEDED旧stopは公開stopでRECOVERY_REQUIRED拒否される。
        with self.registry.transaction() as c:
            c.execute("DELETE FROM runtime_operations WHERE id=?", (restore_op,))
        with patch.object(self.registry.runtime, "refresh"), \
                patch.object(self.registry.runtime, "_active", return_value=self.destination), \
                patch.object(self.registry.runtime, "_join_direct_stop", return_value=joined_result) as joined2:
            with self.assertRaises(RegistryError) as caught:
                self.registry.execute("stop", dict(self.token, timeoutSeconds=10), operation_id="pub-stop-unbacked")
        self.assertEqual("RECOVERY_REQUIRED", caught.exception.code)
        joined2.assert_not_called()


class RecordedProcessTests(unittest.TestCase):
    def test_same_boot_live_unknown_reused_pid_and_group_are_distinguished(self):
        creation = dict(pid=12345)
        expected = dict(pid=12345, bootId="same-boot")
        for actual, members, gone in ((expected, [], False), (None, [12346], False),
                                      (dict(pid=12345, bootId="same-boot", startMillis=2), [], True),
                                      (None, [], True)):
            with self.subTest(actual=actual, members=members), \
                    patch("dev_server.runtime_process.boot_id", return_value="same-boot"), \
                    patch("dev_server.runtime_process.identity", return_value=actual), \
                    patch("dev_server.runtime_process.recorded_members", return_value=members):
                self.assertEqual(gone, runtime_process.recorded_gone(creation, expected, "nonce"))
        with patch("dev_server.runtime_process.identity", return_value=dict(pid=12345)), \
                patch("dev_server.runtime_process.recorded_members", return_value=[]):
            self.assertFalse(runtime_process.recorded_gone(creation, None, "nonce"))
