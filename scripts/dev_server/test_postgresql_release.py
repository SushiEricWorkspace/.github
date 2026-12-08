"""未起動PGの返却を実Registryの監査・予約・H終端へ束縛する。"""
import json
import unittest
import uuid
from unittest.mock import patch

from . import test_postgresql_runtime as runtime_fixture
from . import test_postgresql_writer_control as writer_fixture
from .build_inputs import canonical
from .test_supervisor import RegistryFixture
from .supervisor import dispatch, new_request


class ReleaseTests(RegistryFixture, unittest.TestCase):
    setUp = runtime_fixture.PostgresqlRuntimeTests.setUp
    prepare = runtime_fixture.PostgresqlRuntimeTests.prepare
    row = runtime_fixture.PostgresqlRuntimeTests.row

    def ready(self):
        self.prepare()
        self.token["expectedGeneration"] = self.generation

    def invoke(self, command="release", payload=None, operation=None, dry=False):
        return dispatch(self.registry, new_request(command, self.token if payload is None else payload,
                        operation_id=operation or str(uuid.uuid4()), dry_run=dry))

    def release_ok(self, **kwargs):
        before = self.row()
        result = self.invoke(**kwargs)
        self.assertTrue(result["ok"], result)
        self.assertEqual(dict(instanceId=before["id"], released=True, epoch=before["epoch"]), result["result"])
        after = self.row()
        self.assertEqual("AVAILABLE", after["state"])
        self.assertIsNone(after["lease"])
        self.assertEqual(before["generation"], after["generation"])
        self.assertEqual(before["runtime_proof"], after["runtime_proof"])
        self.assertEqual(before["clean_proof"], after["clean_proof"])
        return result

    def rejected(self, code, **kwargs):
        before = self.row()
        result = self.invoke(**kwargs)
        self.assertFalse(result["ok"], result)
        self.assertEqual(code, result["error"]["code"], result)
        self.assertEqual(before, self.row())
        return result

    def test_prepared_new_game_release_preserves_database_reservation(self):
        self.ready()
        before = self.pg.settings(self.row(), self.destination)
        self.release_ok()
        self.assertEqual(before, self.pg.settings(self.row(), self.destination))
        self.assertIsNone(self.row()["runtime_proof"])

    def test_reborrowed_unbound_generation_can_cancel_without_prepare(self):
        self.ready()
        self.release_ok()
        lease = self.registry.execute("acquire", dict(instanceId=self.token["instanceId"], owner="other-owner",
                                      ttlSeconds=100), operation_id="acquire-other")
        self.token.update(leaseId=lease["leaseId"], epoch=lease["epoch"])
        self.assertFalse(self.row()["generation_bound"])
        self.release_ok()

    def test_direct_registry_release_and_public_replay_do_not_probe_twice(self):
        self.ready()
        operation = "release-direct"
        result = self.registry.execute("release", self.token, operation_id=operation)
        self.assertTrue(result["released"])
        with patch.object(self.backend, "runtime_host", side_effect=AssertionError("再probe禁止")):
            replay = self.invoke(operation=operation)
        self.assertTrue(replay["ok"], replay)
        self.assertTrue(replay["result"]["replayed"])
        self.rejected("OPERATION_CONFLICT", operation=operation, payload=dict(self.token, epoch=9))

    def test_dry_run_checks_without_recording_or_releasing(self):
        self.ready()
        before = self.row()
        operation = "preview-return"
        preview = self.invoke(operation=operation, dry=True)
        self.assertTrue(preview["ok"], preview)
        self.assertEqual("release", preview["result"]["wouldExecute"])
        self.assertEqual(before, self.row())
        with self.registry.transaction(read_only=True) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM operations WHERE id=?", (operation,)).fetchone())
        self.release_ok(operation=operation)

    def test_expired_and_other_epoch_and_generation_are_rejected(self):
        self.ready()
        self.rejected("STALE_LEASE", payload=dict(self.token, epoch=self.token["epoch"] + 1))
        self.rejected("STALE_LEASE", payload=dict(self.token, leaseId=str(uuid.uuid4())))
        self.rejected("STALE_GENERATION", payload=dict(self.token, expectedGeneration="other"))
        self.now = self.row()["expires"]
        self.rejected("LEASE_EXPIRED")

    def test_other_owner_lease_check_is_rejected(self):
        self.ready()
        self.rejected("OWNER_MISMATCH", command="lease-check", payload=dict(self.token, owner="foreign"))

    def test_pending_children_and_writers_block_release(self):
        self.ready()
        for field in ("pending", "children", "writers"):
            with self.subTest(field=field):
                with self.registry.transaction() as c:
                    c.execute("UPDATE instances SET " + field + "=1 WHERE id=?", (self.token["instanceId"],))
                self.rejected("BUSY")
                with self.registry.transaction() as c:
                    c.execute("UPDATE instances SET " + field + "=0 WHERE id=?", (self.token["instanceId"],))

    def test_recovery_and_running_are_not_stopped(self):
        self.ready()
        for state, code in (("RECOVERY_REQUIRED", "RECOVERY_REQUIRED"), ("RUNNING", "NOT_STOPPED"),
                            ("STARTING", "NOT_STOPPED"), ("STOPPING", "NOT_STOPPED")):
            with self.subTest(state=state):
                with self.registry.transaction() as c:
                    c.execute("UPDATE instances SET state=? WHERE id=?", (state, self.token["instanceId"]))
                self.rejected(code)

    def test_current_epoch_start_history_cannot_be_hidden_by_generation_switch(self):
        self.ready()
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("old-start", "f"*64, "start", self.token["instanceId"], "COMPLETED", "{}"))
            c.execute("INSERT INTO audit(at,operation,command) VALUES(?,?,?)", (self.now, "old-start", "start"))
        self.rejected("PROOF_REQUIRED")
        self.assertIsNone(self.row()["run_id"])

    def test_missing_acquire_audit_is_not_unstarted_proof(self):
        self.ready()
        with self.registry.transaction() as c:
            c.execute("DELETE FROM audit WHERE command='acquire'")
        self.rejected("PROOF_REQUIRED")

    def test_unknown_runtime_and_reference_operation_block_release(self):
        self.ready()
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("unknown-op", "f"*64, "restore", self.token["instanceId"], "RECOVERY_REQUIRED", "{}"))
        self.rejected("RECOVERY_REQUIRED")
        with self.registry.transaction() as c:
            c.execute("DELETE FROM runtime_operations WHERE id='unknown-op'")
            c.execute("INSERT INTO reference_operations VALUES(?,?,?,?,?,0)",
                      ("lost-reservation", "f"*64, self.token["instanceId"], self.token["leaseId"], self.token["epoch"]))
        self.rejected("BUSY")

    def test_unfinished_allocation_and_unknown_database_reservation_block_release(self):
        self.ready()
        with self.registry.transaction() as c:
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                      ("unknown-db", "pg-database:unknown:db", self.token["instanceId"],
                       self.token["leaseId"], self.token["epoch"]))
        self.rejected("BUSY")

    def test_dirty_and_live_pg_and_open_connect_block_release(self):
        self.ready()
        self.backend.live_writer = True
        self.rejected("RECOVERY_REQUIRED")
        self.backend.live_writer = False
        self.backend.connected = True
        self.rejected("RECOVERY_REQUIRED")
        self.backend.connected = False
        self.backend.state["phase"]["type"] = "offline_pending"
        self.rejected("RECOVERY_REQUIRED")

    def test_probe_rechecks_owner_state_and_expiration(self):
        self.ready()
        original = self.backend.runtime_host
        def change(*args, **kwargs):
            result = original(*args, **kwargs)
            with self.registry.transaction() as c:
                c.execute("UPDATE instances SET owner='changed-owner' WHERE id=?", (self.token["instanceId"],))
            return result
        with patch.object(self.backend, "runtime_host", side_effect=change):
            result = self.invoke()
        self.assertFalse(result["ok"], result)
        self.assertEqual("STALE_OPERATION", result["error"]["code"])
        self.assertIsNotNone(self.row()["lease"])

    def test_h_lock_busy_and_unapproved_pg_are_rejected(self):
        self.ready()
        with self.registry.writer.postgresql.locks[self.token["instanceId"]]:
            self.rejected("WRITER_PENDING")
        self.registry.runtime.postgresql.clear()
        self.rejected("NOT_STOPPED")


    def test_duplicate_acquire_audit_is_rejected(self):
        self.ready()
        with self.registry.transaction() as c:
            acquire = c.execute("SELECT operation FROM audit WHERE command='acquire'").fetchone()[0]
            c.execute("INSERT INTO audit(at,operation,command) VALUES(?,?,?)", (self.now, acquire, "acquire"))
        self.rejected("PROOF_REQUIRED")

    def test_start_without_audit_is_not_unstarted_proof(self):
        self.ready()
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("orphan-start", "f"*64, "start", self.token["instanceId"], "COMPLETED", "{}"))
        self.rejected("RECOVERY_REQUIRED")

    def test_start_audit_without_operation_is_not_unstarted_proof(self):
        self.ready()
        with self.registry.transaction() as c:
            c.execute("INSERT INTO audit(at,operation,command) VALUES(?,?,?)", (self.now, "lost-start", "start"))
        self.rejected("RECOVERY_REQUIRED")

    def test_current_epoch_admission_blocks_even_without_current_run(self):
        self.ready()
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("gate-start", "f"*64, "start", self.token["instanceId"], "COMPLETED", "{}"))
            c.execute("INSERT INTO audit(sequence,at,operation,command) VALUES(0,?,?,?)", (self.now, "gate-start", "start"))
            c.execute("INSERT INTO runs VALUES(?,?,?,?)", ("old-run", self.token["instanceId"], "old-generation", "{}"))
            c.execute("INSERT INTO run_admission VALUES(?,?,?,?,?,?,?,?,?,?)",
                      ("old-run", self.token["instanceId"], self.token["leaseId"], self.token["epoch"],
                       "old-generation", "nonce", "BLOCKED", 0, None, "gate-start"))
        self.rejected("PROOF_REQUIRED")

    def test_prepared_but_unbound_ready_is_not_a_completed_lease(self):
        self.ready()
        with self.registry.transaction() as c:
            c.execute("UPDATE instances SET generation_bound=0")
        self.rejected("PROOF_REQUIRED")

    def test_generationless_allocated_database_cannot_be_cancelled_as_empty(self):
        self.rejected("BUSY")

    def test_old_release_replay_cannot_apply_to_next_epoch(self):
        self.ready()
        self.release_ok(operation="first-return")
        lease = self.registry.execute("acquire", dict(instanceId=self.token["instanceId"], owner="next-owner",
                                      ttlSeconds=100), operation_id="next-lease")
        self.rejected("STALE_LEASE", operation="first-return")
        self.token.update(leaseId=lease["leaseId"], epoch=lease["epoch"])
        self.release_ok()

    def test_probe_rechecks_expiry_and_reservation(self):
        self.ready()
        original = self.backend.runtime_host
        def expire(*args, **kwargs):
            result = original(*args, **kwargs)
            self.now = self.row()["expires"]
            return result
        with patch.object(self.backend, "runtime_host", side_effect=expire):
            result = self.invoke()
        self.assertFalse(result["ok"])
        self.assertEqual("LEASE_EXPIRED", result["error"]["code"])
        self.assertIsNotNone(self.row()["lease"])

    def test_commit_failure_rolls_back_release_result_and_lease(self):
        self.ready()
        from contextlib import contextmanager
        import sqlite3
        original = self.registry.transaction
        @contextmanager
        def fail(*, read_only=False):
            with original(read_only=read_only) as c:
                yield c
                if not read_only:
                    raise sqlite3.OperationalError("commit fixture")
        before = self.row()
        with patch.object(self.registry, "transaction", fail):
            result = self.invoke(operation="failed-commit")
        self.assertFalse(result["ok"])
        self.assertEqual("DB_FAILURE", result["error"]["code"])
        self.assertEqual(before, self.row())
        with self.registry.transaction(read_only=True) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM operations WHERE id='failed-commit'").fetchone())


    def prior_run(self, *, saved=True):
        record = dict(runId="prior-run", nonce="prior-nonce", generationId=self.generation,
                      startOperationId="prior-start", startRequestHash="f"*64, jvmAndChildrenExited=True,
                      runtimeSaveCompleted=saved, creation=dict(pid=12345), identity=dict(pid=12345), endpoints=dict(management=None))
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("prior-start", "f"*64, "start", self.token["instanceId"], "COMPLETED", "{}"))
            c.execute("INSERT INTO audit(sequence,at,operation,command) VALUES(0,?,?,?)", (self.now, "prior-start", "start"))
            c.execute("INSERT INTO runs VALUES(?,?,?,?)",
                      ("prior-run", self.token["instanceId"], self.generation, canonical(record).decode()))
            c.execute("INSERT INTO run_admission VALUES(?,?,?,?,?,?,?,?,?,?)",
                      ("prior-run", self.token["instanceId"], "prior-lease", 0,
                       self.generation, "prior-nonce", "BLOCKED", 0, None, "prior-start"))
            c.execute("UPDATE instances SET state='LEASED_STOPPED',generation_bound=0,run_id='prior-run'")
        return record

    def test_previous_epoch_normal_m_does_not_make_current_lease_started(self):
        self.ready()
        self.prior_run()
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            self.release_ok()

    def test_previous_epoch_unproven_save_blocks_unprepared_cancel(self):
        self.ready()
        self.prior_run(saved=False)
        self.rejected("PROOF_REQUIRED")

    def test_final_probe_reservation_change_is_rejected(self):
        self.ready()
        original = self.backend.runtime_host
        def change(*args, **kwargs):
            result = original(*args, **kwargs)
            with self.registry.transaction() as c:
                c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                          ("during-probe", "artifact:"+"a"*64, self.token["instanceId"],
                           self.token["leaseId"], self.token["epoch"]))
            return result
        with patch.object(self.backend, "runtime_host", side_effect=change):
            result = self.invoke()
        self.assertFalse(result["ok"])
        self.assertEqual("STALE_OPERATION", result["error"]["code"])
        self.assertIsNotNone(self.row()["lease"])


    def retained_database(self):
        from copy import deepcopy
        from .build_inputs import digest, regular_bytes
        from . import storage
        from .local_ipc import make_private
        operation = str(uuid.uuid4())
        journal = self.root / "manager/operations" / ("pg-" + operation)
        generation = str(uuid.uuid4())
        request = deepcopy(self.request)
        request.update(operationId=operation, databaseName="retained_database", artifactId="b"*64)
        request["target"]["generation"] = generation
        request["worldRoot"] = str(self.root / "instances" / self.token["instanceId"] / "generations" / generation / "world")
        request_raw = canonical(request)
        from .postgresql_allocation import allocation_request
        metadata = allocation_request(request_raw)[1]
        original_journal = self.root / "manager/operations" / ("pg-" + self.request["operationId"])
        capacity = json.loads(regular_bytes(original_journal / "capacity.json"))
        capacity["operation"] = metadata
        cap_raw = canonical(capacity)
        receipt = deepcopy(self.pg._allocation(self.request["operationId"])[1])
        receipt.update(operation=metadata, artifactId=request["artifactId"], capacityConfirmationSha256=digest(cap_raw))
        receipt["token"].update(leaseId="previous-lease", epoch=0)
        receipt["data"]["status"]["state"]["binding"]["generation"] = generation
        receipt["data"]["status"]["state"]["binding"]["worldRoot"] = request["worldRoot"]
        raw = canonical(receipt)
        journal.mkdir()
        make_private(journal,directory=True)
        storage.write(journal / "request.json", request_raw)
        storage.write(journal / "capacity.json", cap_raw)
        storage.write(journal / "receipt.json", raw)
        record = json.loads(regular_bytes(self.destination / "generation.json"))
        record.update(generationId=generation, artifactId=request["artifactId"], operationId="retained-prepare",
                      allocationOperationId=operation, allocationReceiptSha256=digest(raw))
        target = self.destination.parent / generation
        target.mkdir()
        make_private(target,directory=True)
        storage.write(target / "generation.json", canonical(record))
        prepared = self.root / "manager/operations/generation-retained-prepare"
        prepared.mkdir()
        make_private(prepared,directory=True)
        result = dict(instanceId=self.token["instanceId"],generation=generation,prepared=True)
        storage.write(prepared / "prepared.json",canonical(dict(recordHash=digest(canonical(record)))))
        storage.write(prepared / "committed.json",canonical(result))
        fingerprint = digest(canonical(dict(requestSha256=metadata["requestSha256"],token=receipt["token"],
                                  capacityConfirmationSha256=digest(cap_raw))))
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",(operation,fingerprint,
                "pg-allocate-NEW_GAME",self.token["instanceId"],"COMPLETED",
                canonical(dict(receiptSha256=digest(raw),journal=str(journal))).decode()))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",("retained-prepare","f"*64,"prepare",
                self.token["instanceId"],"COMPLETED",canonical(result).decode()))
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",(operation,
                "pg-database:"+capacity["clusterReference"]+":retained_database",
                self.token["instanceId"],"previous-lease",0))
        return journal

    def test_completed_old_database_protection_is_preserved_without_using_current_profile(self):
        self.ready()
        self.retained_database()
        with self.registry.transaction(read_only=True) as c:
            before = [tuple(r) for r in c.execute("SELECT * FROM reservations ORDER BY operation")]
        self.release_ok()
        with self.registry.transaction(read_only=True) as c:
            self.assertEqual(before,[tuple(r) for r in c.execute("SELECT * FROM reservations ORDER BY operation")])

    def test_tampered_retained_receipt_is_not_a_database_protection_exception(self):
        self.ready()
        journal = self.retained_database()
        (journal / "receipt.json").write_bytes(b"{}")
        self.rejected("INVALID_STATE")


    def test_direct_and_public_release_share_instance_os_lock(self):
        self.ready()
        from .supervisor import private_lock
        from .build_lock import BuildLockError
        with private_lock(self.root / "manager/locks" / ("instance-" + self.token["instanceId"] + ".lock")):
            self.rejected("LOCK_BUSY")
            with self.assertRaises(BuildLockError):
                self.registry.execute("release", self.token, operation_id="direct-locked")


    def test_prior_run_admission_nonce_mismatch_is_not_normal_exit_proof(self):
        self.ready()
        self.prior_run()
        with self.registry.transaction() as c:
            c.execute("UPDATE run_admission SET nonce='different'")
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            self.rejected("PROOF_REQUIRED")


    def gc_generation(self, journal):
        request = json.loads((journal / "request.json").read_bytes())
        generation = self.root / "instances" / self.token["instanceId"] / "generations" / request["target"]["generation"]
        return generation, "generation:" + self.token["instanceId"] + "/" + generation.name

    def gc_unrelated_generation(self, source):
        from .build_inputs import digest
        from . import storage
        from .local_ipc import make_private
        record = json.loads((source / "generation.json").read_bytes())
        record.update(generationId=str(uuid.uuid4()), operationId="unrelated-prepare",
                      allocationOperationId=str(uuid.uuid4()))
        target = source.parent / record["generationId"]
        target.mkdir()
        make_private(target,directory=True)
        storage.write(target / "generation.json",canonical(record))
        journal = self.root / "manager/operations/generation-unrelated-prepare"
        journal.mkdir()
        make_private(journal,directory=True)
        result = dict(instanceId=self.token["instanceId"],generation=record["generationId"],prepared=True)
        storage.write(journal / "prepared.json",canonical(dict(recordHash=digest(canonical(record)))))
        storage.write(journal / "committed.json",canonical(result))
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",("unrelated-prepare","f"*64,"prepare",
                self.token["instanceId"],"COMPLETED",canonical(result).decode()))
        return target, "generation:" + self.token["instanceId"] + "/" + target.name

    def test_gc_then_release_preserves_retained_database_completion_evidence(self):
        self.ready()
        retained, reference = self.gc_generation(self.retained_database())
        unrelated, removable = self.gc_unrelated_generation(retained)
        before = self.pg.settings(self.row(), self.destination)
        with self.registry.transaction(read_only=True) as c:
            reservations = [tuple(r) for r in c.execute("SELECT * FROM reservations ORDER BY operation,reference")]
        plan = self.registry.execute("gc",dict(action="plan"),operation_id="retained-gc-plan")
        candidates = [r["reference"] for r in plan["candidates"]]
        self.assertIn(removable,candidates)
        self.registry.execute("gc",dict(action="apply",planId="retained-gc-plan",references=candidates,
                              approvedBy=self.registry.inventory["operator"]),operation_id="retained-gc-apply")
        self.assertFalse(unrelated.exists())
        self.release_ok()
        self.assertTrue(retained.is_dir())
        self.assertNotIn(reference,candidates)
        self.assertEqual(before,self.pg.settings(self.row(),self.destination))
        with self.registry.transaction(read_only=True) as c:
            self.assertEqual(reservations,[tuple(r) for r in c.execute("SELECT * FROM reservations ORDER BY operation,reference")])

    def test_new_database_reservation_invalidates_previously_unprotected_gc_plan(self):
        self.ready()
        journal = self.retained_database()
        generation, reference = self.gc_generation(journal)
        operation = json.loads((journal / "request.json").read_bytes())["operationId"]
        with self.registry.transaction() as c:
            held = tuple(c.execute("SELECT * FROM reservations WHERE operation=?",(operation,)).fetchone())
            c.execute("DELETE FROM reservations WHERE operation=?",(operation,))
        plan = self.registry.execute("gc",dict(action="plan"),operation_id="old-gc-plan")
        self.assertIn(reference,[r["reference"] for r in plan["candidates"]])
        with self.registry.transaction() as c:
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",held)
        from .registry import RegistryError
        with self.assertRaises(RegistryError) as caught:
            self.registry.execute("gc",dict(action="apply",planId="old-gc-plan",references=[reference],
                                  approvedBy=self.registry.inventory["operator"]),operation_id="stale-gc-apply")
        self.assertEqual("GC_CHANGED",caught.exception.code)
        self.assertTrue(generation.exists())
        self.release_ok()

    def test_database_generation_gc_protection_does_not_require_current_profile(self):
        self.ready()
        generation, reference = self.gc_generation(self.retained_database())
        self.registry.runtime.postgresql.clear()
        plan = self.registry.execute("gc",dict(action="plan"),operation_id="profile-free-plan")
        self.assertNotIn(reference,[r["reference"] for r in plan["candidates"]])
        self.assertTrue(generation.exists())

    def test_other_instance_database_reservation_does_not_protect_generation(self):
        self.ready()
        journal = self.retained_database()
        generation, reference = self.gc_generation(journal)
        operation = json.loads((journal / "request.json").read_bytes())["operationId"]
        with self.registry.transaction() as c:
            c.execute("UPDATE reservations SET instance='persistent-02' WHERE operation=?",(operation,))
        plan = self.registry.execute("gc",dict(action="plan"),operation_id="other-instance-plan")
        self.assertIn(reference,[r["reference"] for r in plan["candidates"]])
        self.assertTrue(generation.exists())


class WriterReleaseTests(RegistryFixture, unittest.TestCase):
    setUp = writer_fixture.WriterTests.setUp
    prepare = writer_fixture.WriterTests.prepare
    row = writer_fixture.WriterTests.row
    cleanup_writer = writer_fixture.WriterTests.cleanup_writer
    invoke = writer_fixture.WriterTests.invoke
    open = writer_fixture.WriterTests.open
    host_request = writer_fixture.WriterTests.host_request

    def test_multiple_edits_and_close_then_release_without_runtime_proof(self):
        self.open()
        for kind in ("read", "edit", "read", "edit"):
            operation, request = self.host_request(kind)
            self.assertTrue(self.invoke("writer-io", dict(self.binding, request=request), operation)["ok"])
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            result = self.invoke("release", self.token)
        self.assertTrue(result["ok"], result)
        self.assertEqual("AVAILABLE", self.row()["state"])
        self.assertIsNone(self.row()["runtime_proof"])

    def test_idle_h_and_closed_unknown_edit_block_release(self):
        self.open()
        result = self.invoke("release", self.token)
        self.assertFalse(result["ok"], result)
        self.failure = "reply"
        operation, request = self.host_request()
        self.assertFalse(self.invoke("writer-io", dict(self.binding, request=request), operation)["ok"])
        self.failure = None
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        result = self.invoke("release", self.token)
        self.assertFalse(result["ok"], result)
        self.assertEqual("RECOVERY_REQUIRED", result["error"]["code"])
        self.assertIsNotNone(self.row()["lease"])

    def test_new_game_never_opens_h(self):
        self.backend.state["phase"]["type"] = "new_game"
        self.current.write_bytes(canonical(self.backend.state))
        result = self.invoke("writer-open", self.payload)
        self.assertFalse(result["ok"], result)
        self.assertEqual("INVALID_STATE", result["error"]["code"])
        self.assertEqual([], self.children)


    def test_closed_h_with_live_original_group_is_rejected(self):
        self.open()
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=False):
            result = self.invoke("release", self.token)
        self.assertFalse(result["ok"])
        self.assertEqual("PROCESS_MISMATCH", result["error"]["code"])
        self.assertIsNotNone(self.row()["lease"])


    def test_cleanup_error_history_does_not_permanently_block_closed_resources(self):
        self.open()
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        control = self.registry.writer.postgresql
        with self.registry.transaction(read_only=True) as c:
            meta = control._get(c, self.payload["sessionId"])
        meta["cleanupFailed"] = True
        control._save(meta)
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            result = self.invoke("release", self.token)
        self.assertTrue(result["ok"], result)

class StoppedReleaseTests(RegistryFixture, unittest.TestCase):
    setUp = ReleaseTests.setUp
    prepare = ReleaseTests.prepare
    row = ReleaseTests.row
    ready = ReleaseTests.ready
    invoke = ReleaseTests.invoke
    release_ok = ReleaseTests.release_ok
    rejected = ReleaseTests.rejected
    retained_database = ReleaseTests.retained_database

    def stopped(self):
        from datetime import datetime, timezone
        from .build_inputs import digest
        from . import storage
        from unittest.mock import Mock
        self.ready()
        self.backend.state.update(stateRevision=1, phase=dict(type="game_saved"))
        self.registry.runtime.process_adapter = Mock()
        self.registry.runtime.process_adapter.identity.return_value = None
        self.registry.runtime.process_adapter.recorded_members.return_value = []
        gone = patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True)
        self.gone = gone.start()
        self.addCleanup(gone.stop)
        self.proof_path = self.root / "instances/persistent-01/diagnostics/normal-run/proof.json"
        self.proof_path.parent.mkdir(parents=True)
        manifest = self.destination / "runtime/runtime.json"
        identity = dict(pid=424242, startMillis=1000, startId="1000", bootId="fixture-boot")
        proof = dict(schemaVersion=1, instanceId=self.token["instanceId"], generationId=self.generation,
            startNonce="normal-nonce", phase="STOPPED", requiresSupervisorProcessExit=True,
            requiresExternalWriterDrain=True, modSaveCompleted=True, vanillaShutdownTailReached=True,
            identity=dict(pid=identity["pid"], processStartedAt=datetime.fromtimestamp(1,timezone.utc).isoformat(),
                cwd=str(self.destination), artifactId=self.request["artifactId"],
                runtimeManifestSha256=digest(manifest.read_bytes()), runtimeManifest=str(manifest)),
            startup=dict(ready=True,managementEnabled=True,managementStarted=True,unknownWriters=[],
                roots=dict(world=str(self.destination/"world"),config=str(self.destination/"config"),
                    modConfig=str(self.destination/"config/SushiEricServerMod"))),
            saves=dict(failures=[],pendingWriters=0,drained=True,success=True,
                results={k:True for k in ("management-drain","money-history","shop-history","shop-stocks","player-data")}))
        raw = canonical(proof)
        storage.write(self.proof_path,raw)
        self.run = dict(runId="normal-run",instanceId=self.token["instanceId"],generationId=self.generation,
            artifactId=self.request["artifactId"],nonce="normal-nonce",endpoints=dict(management=None),startOperationId="normal-start",
            startRequestHash="f"*64,creation=dict(pid=identity["pid"]),identity=identity,
            proofPath=str(self.proof_path),manifestHash=digest(manifest.read_bytes()),proofHash=digest(raw),
            stopRequested=True,stopAcknowledged=True,jvmAndChildrenExited=True,runtimeSaveCompleted=True,exitCode=0)
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                ("normal-start","f"*64,"start",self.token["instanceId"],"COMPLETED","{}"))
            c.execute("INSERT INTO audit(at,operation,command) VALUES(?,?,?)",(self.now,"normal-start","start"))
            c.execute("INSERT INTO runs VALUES(?,?,?,?)",("normal-run",self.token["instanceId"],self.generation,canonical(self.run).decode()))
            c.execute("INSERT INTO run_admission VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("normal-run",self.token["instanceId"],self.token["leaseId"],self.token["epoch"],
                 self.generation,"normal-nonce","BLOCKED",0,None,"normal-start"))
            c.execute("UPDATE instances SET state='LEASED_STOPPED',run_id='normal-run',runtime_proof=? WHERE id=?",
                (canonical(dict(runId="normal-run",nonce="normal-nonce",proofHash=digest(raw))).decode(),self.token["instanceId"]))

    def reservations(self):
        with self.registry.transaction(read_only=True) as c:
            return [tuple(r) for r in c.execute("SELECT * FROM reservations ORDER BY operation,reference")]

    def test_normal_m_stop_keeps_database_reservation_and_point(self):
        self.stopped()
        before = self.reservations()
        state = canonical(self.backend.state)
        self.release_ok()
        self.assertEqual(before,self.reservations())
        self.assertEqual(state,canonical(self.backend.state))

    def test_after_offline_edits_and_old_database_reservation(self):
        self.stopped()
        self.retained_database()
        self.backend.state.update(stateRevision=3,phase=dict(type="offline_edited"))
        before = self.reservations()
        state = canonical(self.backend.state)
        self.release_ok()
        self.assertEqual(before,self.reservations())
        self.assertEqual(state,canonical(self.backend.state))

    def test_pending_reference_is_not_a_permanent_database_exception(self):
        self.stopped()
        with self.registry.transaction() as c:
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                ("pending-copy","artifact:"+"a"*64,self.token["instanceId"],self.token["leaseId"],self.token["epoch"]))
        self.rejected("BUSY")

    def test_other_instance_allocation_is_rejected(self):
        self.stopped()
        journal = self.retained_database()
        operation = json.loads((journal/"request.json").read_bytes())["operationId"]
        with self.registry.transaction() as c:
            c.execute("UPDATE runtime_operations SET instance='persistent-02' WHERE id=?",(operation,))
        self.rejected("BUSY")

    def test_other_generation_completion_is_rejected(self):
        self.stopped()
        journal = self.retained_database()
        request = json.loads((journal/"request.json").read_bytes())
        record = self.destination.parent/request["target"]["generation"]/"generation.json"
        value = json.loads(record.read_bytes());value["generationId"]=str(uuid.uuid4())
        record.write_bytes(canonical(value))
        self.rejected("PROOF_REQUIRED")

    def test_formal_point_binding_mismatch_is_rejected(self):
        self.stopped()
        self.backend.state["binding"]["worldUuid"]=str(uuid.uuid4())
        self.rejected("RECOVERY_REQUIRED")

    def test_new_game_is_not_normal_m_save(self):
        self.stopped()
        self.backend.state = json.loads(json.dumps(self.pg._allocation(self.request["operationId"])[1]["data"]["status"]["state"]))
        self.rejected("RECOVERY_REQUIRED")

    def test_m_group_exit_must_be_confirmed(self):
        self.stopped()
        self.gone.return_value=False
        self.rejected("PROCESS_MISMATCH")

    def test_current_admission_must_be_blocked_and_bound(self):
        self.stopped()
        for field,value,original in (("nonce","different","normal-nonce"),("gate","OPEN","BLOCKED")):
            with self.subTest(field=field):
                with self.registry.transaction() as c:
                    c.execute("UPDATE run_admission SET "+field+"=?",(value,))
                self.rejected("PROOF_REQUIRED")
                with self.registry.transaction() as c:
                    c.execute("UPDATE run_admission SET "+field+"=?",(original,))

    def test_incomplete_allocation_is_not_a_database_exception(self):
        self.stopped()
        journal=self.retained_database()
        operation=json.loads((journal/"request.json").read_bytes())["operationId"]
        with self.registry.transaction() as c:
            c.execute("UPDATE runtime_operations SET status='PENDING' WHERE id=?",(operation,))
        self.rejected("RECOVERY_REQUIRED")

    def test_normal_stop_proof_is_not_optional(self):
        self.stopped()
        proof=json.loads(self.proof_path.read_bytes());proof["modSaveCompleted"]=False
        self.proof_path.write_bytes(canonical(proof))
        self.rejected("PROOF_MISMATCH")

    def test_normal_dry_run_and_replay(self):
        self.stopped()
        before=self.row()
        self.assertTrue(self.invoke(operation="normal-preview",dry=True)["ok"])
        self.assertEqual(before,self.row())
        self.release_ok(operation="normal-release")
        with patch.object(self.backend,"runtime_host",side_effect=AssertionError("再probe")):
            response=self.invoke(operation="normal-release")
        self.assertTrue(response["ok"],response)
        self.assertTrue(response["result"]["replayed"])


class SupersededReleaseTests(RegistryFixture, unittest.TestCase):
    setUp = ReleaseTests.setUp
    prepare = ReleaseTests.prepare
    row = ReleaseTests.row
    ready = ReleaseTests.ready
    invoke = ReleaseTests.invoke
    release_ok = ReleaseTests.release_ok
    rejected = ReleaseTests.rejected
    retained_database = ReleaseTests.retained_database

    def _setup_superseded_restore_ready(self):
        from .build_inputs import digest, regular_bytes
        from .local_ipc import make_private
        from . import storage
        self.adopted_restore_fixture = runtime_fixture.PostgresqlRuntimeTests.adopted_restore_fixture.__get__(self)
        self.adopted_restore_fixture()
        self.prepare()
        self.token["expectedGeneration"] = self.generation
        # 旧世代の完了済みNEW_GAME割当とpg-database永久予約を構成する。
        old_gen = str(uuid.uuid4())
        old_op = str(uuid.uuid4())
        old_journal = self.root / "manager/operations" / ("pg-" + old_op)
        old_journal.mkdir(parents=True)
        make_private(old_journal, directory=True)
        base_journal = self.root / "manager/operations" / ("pg-" + self.request["operationId"])
        old_req = json.loads(regular_bytes(base_journal / "request.json"))
        old_req.update(operationId=old_op, purpose="NEW_GAME", snapshotSha256=None, databaseName="old_retained_db",
                       target=dict(old_req["target"], generation=old_gen),
                       worldRoot=str(self.root / "instances" / self.token["instanceId"] / "generations" / old_gen / "world"))
        old_req_raw = canonical(old_req)
        old_meta = {k: old_req[k] for k in ("purpose", "operationId", "target", "snapshotSha256")}
        old_meta["requestSha256"] = digest(old_req_raw)
        old_cap = json.loads(regular_bytes(base_journal / "capacity.json"))
        old_cap["operation"] = old_meta
        old_cap_raw = canonical(old_cap)
        old_receipt = json.loads(regular_bytes(base_journal / "receipt.json"))
        old_receipt.update(state="INITIALIZED", operation=old_meta, capacityConfirmationSha256=digest(old_cap_raw),
                           token=dict(self.token, expectedGeneration=None))
        old_receipt_raw = canonical(old_receipt)
        storage.write(old_journal / "request.json", old_req_raw)
        storage.write(old_journal / "capacity.json", old_cap_raw)
        storage.write(old_journal / "receipt.json", old_receipt_raw)
        old_target = self.destination.parent / old_gen
        old_target.mkdir()
        make_private(old_target, directory=True)
        old_record = json.loads(regular_bytes(self.destination / "generation.json"))
        old_record.update(generationId=old_gen, operationId="old-gen-prepare",
                          allocationOperationId=old_op, allocationReceiptSha256=digest(old_receipt_raw))
        storage.write(old_target / "generation.json", canonical(old_record))
        old_prep_journal = self.root / "manager/operations/generation-old-gen-prepare"
        old_prep_journal.mkdir()
        make_private(old_prep_journal, directory=True)
        old_prep_result = dict(instanceId=self.token["instanceId"], generation=old_gen, prepared=True)
        storage.write(old_prep_journal / "prepared.json", canonical(dict(recordHash=digest(canonical(old_record)))))
        storage.write(old_prep_journal / "committed.json", canonical(old_prep_result))
        old_alloc_fp = digest(canonical(dict(requestSha256=old_meta["requestSha256"], token=old_receipt["token"],
                                             capacityConfirmationSha256=digest(old_cap_raw))))
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      (old_op, old_alloc_fp, "pg-allocate-NEW_GAME", self.token["instanceId"], "COMPLETED",
                       canonical(dict(receiptSha256=digest(old_receipt_raw), journal=str(old_journal))).decode()))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("old-gen-prepare", "f"*64, "prepare", self.token["instanceId"], "COMPLETED",
                       canonical(old_prep_result).decode()))
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                      (old_op, "pg-database:" + old_cap["clusterReference"] + ":old_retained_db",
                       self.token["instanceId"], self.token["leaseId"], self.token["epoch"]))
        old_run = dict(runId="ab-run", instanceId=self.token["instanceId"], generationId=old_gen,
                       artifactId=self.request["artifactId"], nonce="ab-nonce",
                       startOperationId="ab-start", startRequestHash="a"*64,
                       creation=dict(pid=77771), identity=dict(pid=77771, bootId="boot-1"),
                       jvmAndChildrenExited=False, runtimeSaveCompleted=False)
        old_h_session = str(uuid.uuid4())
        old_h_meta = dict(writerMode="offline-pg", storageContractVersion=2, instanceId=self.token["instanceId"],
                          leaseId=self.token["leaseId"], epoch=self.token["epoch"], generation=old_gen,
                          artifactId=self.request["artifactId"], sessionId=old_h_session,
                          resourceState="CLOSED", gateState="CLOSED", pending="unresolved-edit",
                          creation=dict(pid=77772), identity=dict(pid=77772, bootId="boot-1"), processNonce="h-nonce")
        restore_op = "pg-media-restore-op"
        restore_payload = dict(self.token, expectedGeneration=old_gen, snapshotId="snap-1",
                               artifactId=self.request["artifactId"], generationId=self.generation, acceptEula=True)
        restore_fp = digest(canonical(dict(command="restore", payload=restore_payload)))
        restore_result = dict(instanceId=self.token["instanceId"], generation=self.generation,
                              artifactId=self.request["artifactId"], prepared=True, restored=True,
                              snapshotId="snap-1", operationId=restore_op, supersededGeneration=old_gen)
        restore_journal = self.root / "manager/operations" / ("generation-" + restore_op)
        restore_journal.mkdir(parents=True)
        make_private(restore_journal, directory=True)
        storage.write(restore_journal / "requested.json", canonical(dict(
            operationId=restore_op, fingerprint=restore_fp, command="restore", payload=restore_payload,
            old=dict(id=self.token["instanceId"], generation=old_gen,
                     lease=self.token["leaseId"], epoch=self.token["epoch"]), postgresqlMediaRestore=True)))
        storage.write(restore_journal / "completed.json", canonical(restore_result))
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("ab-start", "a"*64, "start", self.token["instanceId"], "COMPLETED", "{}"))
            c.execute("INSERT INTO audit(at,operation,command) VALUES(?,?,?)", (self.now, "ab-start", "start"))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("ab-stop", "b"*64, "stop", self.token["instanceId"], "SUPERSEDED", '{"error":"STOP_TIMEOUT"}'))
            c.execute("INSERT INTO runs VALUES(?,?,?,?)",
                      ("ab-run", self.token["instanceId"], old_gen, canonical(old_run).decode()))
            c.execute("INSERT INTO run_admission VALUES(?,?,?,?,?,?,?,?,?,?)",
                      ("ab-run", self.token["instanceId"], self.token["leaseId"], self.token["epoch"],
                       old_gen, "ab-nonce", "BLOCKED", 1, None, "ab-start"))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("offline-h:" + old_h_session, "c"*64, "offline-h-session", self.token["instanceId"],
                       "COMPLETED", canonical(old_h_meta).decode()))
            c.execute("INSERT INTO writer_operations VALUES(?,?,?,?,?,?)",
                      ("unresolved-edit", "d"*64, old_h_session, "host-edit", "PENDING", "{}"))
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      (restore_op, restore_fp, "restore", self.token["instanceId"], "COMPLETED",
                       canonical(restore_result).decode()))
        return old_gen, old_run

    def test_restored_ready_release_succeeds_and_preserves_old_abnormal_records(self):
        _, old_run = self._setup_superseded_restore_ready()
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            self.release_ok()
        with self.registry.transaction(read_only=True) as c:
            self.assertEqual(old_run, json.loads(c.execute("SELECT record FROM runs WHERE id='ab-run'").fetchone()[0]))
            self.assertEqual("SUPERSEDED", c.execute("SELECT status FROM runtime_operations WHERE id='ab-stop'").fetchone()[0])

    def test_superseded_old_run_live_process_still_blocks_release(self):
        self._setup_superseded_restore_ready()
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=False):
            self.rejected("PROCESS_MISMATCH")

    def test_superseded_old_run_unblocked_admission_still_blocks_release(self):
        self._setup_superseded_restore_ready()
        with self.registry.transaction() as c:
            c.execute("UPDATE run_admission SET gate='OPEN' WHERE run='ab-run'")
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            self.rejected("PROOF_REQUIRED")

    def test_new_game_disguised_as_restored_ready_is_rejected(self):
        self._setup_superseded_restore_ready()
        self.backend.state["phase"] = dict(type="new_game")
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            self.rejected("RECOVERY_REQUIRED")

    def test_current_generation_unresolved_h_still_blocks_release_even_with_superseded_history(self):
        self._setup_superseded_restore_ready()
        current_h = str(uuid.uuid4())
        meta = dict(writerMode="offline-pg", storageContractVersion=2, instanceId=self.token["instanceId"],
                    leaseId=self.token["leaseId"], epoch=self.token["epoch"], generation=self.generation,
                    artifactId=self.request["artifactId"], sessionId=current_h,
                    resourceState="CLOSED", gateState="CLOSED", pending="current-edit",
                    creation=dict(pid=77773), identity=dict(pid=77773, bootId="boot-1"), processNonce="cur-nonce")
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      ("offline-h:" + current_h, "e"*64, "offline-h-session", self.token["instanceId"],
                       "COMPLETED", canonical(meta).decode()))
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            self.rejected("RECOVERY_REQUIRED")

    def test_p1_4_ready_release_rejects_past_lease_restore_without_current_lease_restore(self):
        old_gen, _ = self._setup_superseded_restore_ready()
        # restore記録を過去lease/epochのものに書き換え、現在leaseではrestoreしていないのにstart監査がある状態を作る。
        restore_journal = self.root / "manager/operations/generation-pg-media-restore-op"
        requested = json.loads((restore_journal / "requested.json").read_bytes())
        requested["old"]["lease"] = "previous-lease"
        requested["old"]["epoch"] = 0
        (restore_journal / "requested.json").write_bytes(canonical(requested))
        with self.registry.transaction() as c:
            c.execute("DELETE FROM run_admission WHERE run='ab-run'")
            c.execute("DELETE FROM runs WHERE id='ab-run'")
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            self.rejected("PROOF_REQUIRED")

    def test_restored_new_generation_normal_stop_release_succeeds_with_old_abnormal_run(self):
        from datetime import datetime, timezone
        from .build_inputs import digest
        from . import storage
        from unittest.mock import Mock
        _, old_run = self._setup_superseded_restore_ready()
        self.backend.state.update(stateRevision=2, phase=dict(type="game_saved"))
        self.registry.runtime.process_adapter = Mock()
        self.registry.runtime.process_adapter.identity.return_value = None
        self.registry.runtime.process_adapter.recorded_members.return_value = []
        proof_path = self.root / "instances/persistent-01/diagnostics/new-normal-run/proof.json"
        proof_path.parent.mkdir(parents=True)
        manifest = self.destination / "runtime/runtime.json"
        identity = dict(pid=525252, startMillis=2000, startId="2000", bootId="fixture-boot")
        proof = dict(schemaVersion=1, instanceId=self.token["instanceId"], generationId=self.generation,
            startNonce="new-nonce", phase="STOPPED", requiresSupervisorProcessExit=True,
            requiresExternalWriterDrain=True, modSaveCompleted=True, vanillaShutdownTailReached=True,
            identity=dict(pid=identity["pid"], processStartedAt=datetime.fromtimestamp(2, timezone.utc).isoformat(),
                cwd=str(self.destination), artifactId=self.request["artifactId"],
                runtimeManifestSha256=digest(manifest.read_bytes()), runtimeManifest=str(manifest)),
            startup=dict(ready=True, managementEnabled=True, managementStarted=True, unknownWriters=[],
                roots=dict(world=str(self.destination / "world"), config=str(self.destination / "config"),
                    modConfig=str(self.destination / "config/SushiEricServerMod"))),
            saves=dict(failures=[], pendingWriters=0, drained=True, success=True,
                results={k: True for k in ("management-drain", "money-history", "shop-history", "shop-stocks", "player-data")}))
        raw = canonical(proof)
        storage.write(proof_path, raw)
        new_run = dict(runId="new-normal-run", instanceId=self.token["instanceId"], generationId=self.generation,
            artifactId=self.request["artifactId"], nonce="new-nonce", endpoints=dict(management=None),
            startOperationId="new-start", startRequestHash="9"*64, creation=dict(pid=identity["pid"]),
            identity=identity, proofPath=str(proof_path), manifestHash=digest(manifest.read_bytes()),
            proofHash=digest(raw), stopRequested=True, stopAcknowledged=True,
            jvmAndChildrenExited=True, runtimeSaveCompleted=True, exitCode=0)
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                ("new-start", "9"*64, "start", self.token["instanceId"], "COMPLETED", "{}"))
            c.execute("INSERT INTO audit(at,operation,command) VALUES(?,?,?)", (self.now, "new-start", "start"))
            c.execute("INSERT INTO runs VALUES(?,?,?,?)",
                ("new-normal-run", self.token["instanceId"], self.generation, canonical(new_run).decode()))
            c.execute("INSERT INTO run_admission VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("new-normal-run", self.token["instanceId"], self.token["leaseId"], self.token["epoch"],
                 self.generation, "new-nonce", "BLOCKED", 0, None, "new-start"))
            c.execute("UPDATE instances SET state='LEASED_STOPPED',run_id='new-normal-run',runtime_proof=? WHERE id=?",
                (canonical(dict(runId="new-normal-run", nonce="new-nonce", proofHash=digest(raw))).decode(), self.token["instanceId"]))
        with patch("dev_server.postgresql_release.runtime_process.recorded_gone", return_value=True):
            self.release_ok()
        with self.registry.transaction(read_only=True) as c:
            self.assertEqual(old_run, json.loads(c.execute("SELECT record FROM runs WHERE id='ab-run'").fetchone()[0]))
