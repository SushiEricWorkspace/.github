"""RUNNING論理接続の正規closeと停止失敗の通知を検証する。"""
import unittest

from . import test_writer_control as writers
from . import test_mod_control_runtime as managed
from .mod_control_runtime import _closed_writers


class StopProofTests(unittest.TestCase):
    def test_closed_logical_writer_needs_no_proxy_exit(self):
        f = writers.WriterControlTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.open()
        result = f.command("writer-close", dict(f.binding, drained=True, disconnected=True))
        self.assertTrue(result["ok"], result)
        with f.registry.transaction(read_only=True) as connection:
            self.assertEqual([], _closed_writers(connection, f.binding["instanceId"], f.binding["runId"], f.registry.writer.database_proxies))

    def test_inner_failure_notifies_original_stop(self):
        f = managed.ManagedRuntimeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        actor = f.running()
        actor.writer_session(pending=1, status="UNKNOWN")
        actor.channel.receive_frame.side_effect = lambda *args, **kwargs: f.stop_frames()[0]
        actor.channel.send_frame.reset_mock()
        f.managed._serve("slot-a", f.session)
        self.assertIsNotNone(f.session["error"])
        self.assertTrue(f.session["done"].is_set())
        self.assertEqual("RECOVERY_REQUIRED", actor.row()["state"])
        actor.channel.send_frame.assert_not_called()

    def closed_fixture(self):
        f = writers.WriterControlTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.open()
        self.assertTrue(f.command("writer-close", dict(f.binding, drained=True, disconnected=True))["ok"])
        return f

    def test_logical_close_rejects_conflicting_or_incomplete_evidence(self):
        import json
        from .registry import RegistryError
        f = self.closed_fixture()
        changes = [
            ("UPDATE writer_sessions SET status='OPEN'", ()),
            ("UPDATE writer_sessions SET pending=1", ()),
            ("UPDATE writer_sessions SET resource_kind='UNKNOWN'", ()),
            ("UPDATE writer_sessions SET lease='other'", ()),
            ("UPDATE writer_sessions SET epoch=epoch+1", ()),
            ("UPDATE writer_sessions SET generation='other'", ()),
            ("UPDATE writer_sessions SET nonce='other'", ()),
            ("UPDATE writer_sessions SET instance='other'", ()),
            ("UPDATE writer_sessions SET id='other'", ()),
            ("UPDATE writer_sessions SET pid=pid+1", ()),
            ("UPDATE writer_operations SET status='PENDING' WHERE command='writer-open'", ()),
            ("UPDATE writer_operations SET fingerprint='wrong' WHERE command='writer-close'", ()),
            ("UPDATE writer_operations SET response=? WHERE command='writer-close'",
             (json.dumps(dict(sessionId=f.binding["sessionId"], closed=True, proxyExited=True)),)),
            ("INSERT INTO writer_operations SELECT 'duplicate',fingerprint,session,command,status,response FROM writer_operations WHERE command='writer-close'", ()),
            ("INSERT INTO reservations VALUES ('active','writer-call:active',?,?,?)",
             (f.binding["instanceId"], f.binding["leaseId"], f.binding["epoch"])),
        ]
        with f.registry.transaction() as db:
            for sql, args in changes:
                with self.subTest(sql=sql):
                    db.execute("SAVEPOINT corrupt")
                    # 破損行の拒否検証だけでは外部キーの受付検査を対象としない。
                    if "SET instance='other'" in sql:
                        db.execute("INSERT INTO instances(id,state) VALUES ('other','AVAILABLE')")
                    db.execute(sql, args)
                    with self.assertRaises(RegistryError):
                        _closed_writers(db, f.binding["instanceId"], f.binding["runId"], {})
                    db.execute("ROLLBACK TO corrupt")
                    db.execute("RELEASE corrupt")
            with self.assertRaises(RegistryError):
                _closed_writers(db, f.binding["instanceId"], "other-run", {})

    def test_physical_writer_requires_exit_proof_and_no_live_proxy(self):
        import json
        from types import SimpleNamespace
        from .registry import RegistryError
        f = self.closed_fixture()
        actor = dict(hostHash="a" * 64, bootId="11111111-1111-4111-8111-111111111111", pid=321, startId="proxy")
        closed = dict(sessionId=f.binding["sessionId"], closed=True, proxyExited=True,
                      proxyChildrenExited=True, proxyIdentity=actor)
        proxy = SimpleNamespace(exited=True, data_identity=actor)
        with f.registry.transaction() as db:
            db.execute("UPDATE writer_sessions SET resource_kind='DATABASE_PROXY'")
            db.execute("UPDATE writer_operations SET response=? WHERE command='writer-close'", (json.dumps(closed),))
            peers = {}
            expected = [{"identity": actor, "state": "CLOSED", "children": []}]
            self.assertEqual(expected, _closed_writers(db, f.binding["instanceId"], f.binding["runId"], peers))
            for missing in ["proxyExited", "proxyChildrenExited", "proxyIdentity"]:
                with self.subTest(missing=missing):
                    invalid = dict(closed); invalid.pop(missing)
                    db.execute("UPDATE writer_operations SET response=? WHERE command='writer-close'", (json.dumps(invalid),))
                    with self.assertRaises(RegistryError):
                        _closed_writers(db, f.binding["instanceId"], f.binding["runId"], peers)
            db.execute("UPDATE writer_operations SET response=? WHERE command='writer-close'", (json.dumps(closed),))
            with self.assertRaises(RegistryError):
                _closed_writers(db, f.binding["instanceId"], f.binding["runId"], {f.binding["sessionId"]: proxy})

    def test_v5_registry_is_rejected_without_database_change(self):
        import hashlib
        from .registry import Registry, RegistryError
        f = self.closed_fixture()
        root = f.registry.root
        db = root / "manager/registry.sqlite"
        marker = root / "manager/INITIALIZED"
        self.assertEqual("registry-v6\n", marker.read_text(encoding="utf-8"))
        with f.registry.transaction() as connection:
            self.assertEqual("6", connection.execute("SELECT value FROM meta WHERE key='schemaVersion'").fetchone()[0])
            connection.execute("ALTER TABLE writer_sessions DROP COLUMN resource_kind")
            connection.execute("UPDATE meta SET value='5' WHERE key='schemaVersion'")
        marker.write_text("registry-v5\n", encoding="utf-8")
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        with self.assertRaises(RegistryError) as caught:
            Registry(root)
        self.assertEqual("RECOVERY_REQUIRED", caught.exception.code)
        self.assertEqual(before, hashlib.sha256(db.read_bytes()).hexdigest())
        self.assertEqual("registry-v5\n", marker.read_text(encoding="utf-8"))

    def test_database_kind_is_durable_before_proxy_start_and_never_downgrades(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from . import test_writer_database as database
        f = database.WriterDatabaseTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        entered, release = threading.Event(), threading.Event()
        def configure(proxy):
            def paused():
                entered.set()
                self.assertTrue(release.wait(5))
                raise OSError("bootstrap unknown")
            proxy.start = paused
        f.configure = configure
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(f.database)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual("DATABASE_PROXY", f.session()["resource_kind"])
                self.assertEqual("PENDING", f.operation()["status"])
            finally:
                release.set()
            self.assertFalse(future.result()["ok"])
        self.assertEqual("DATABASE_PROXY", f.session()["resource_kind"])
        self.assertNotEqual("COMPLETED", f.operation()["status"])

    def test_unknown_kind_cannot_be_promoted_by_database_request(self):
        from . import test_writer_database as database
        f = database.WriterDatabaseTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        with f.registry.transaction() as db:
            db.execute("UPDATE writer_sessions SET resource_kind='UNKNOWN'")
        self.assertFalse(f.database()["ok"])
        self.assertEqual("UNKNOWN", f.session()["resource_kind"])
        self.assertIsNone(f.operation())

    def test_original_stop_gets_control_unknown_before_timeout_without_resend(self):
        from unittest.mock import Mock, patch
        from .registry import RegistryError
        f = managed.ManagedRuntimeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        actor = f.running()
        f.session["stop"].set()
        f.session["error"] = RegistryError("PROOF_REQUIRED", "private detail")
        f.session["done"].set()
        actor.runtime._load_run = Mock(return_value=({}, {}))
        actor.runtime.processes[f.session["run"]].poll.return_value = 0
        actor.runtime._rcon_stop = Mock()
        f.managed.drain = Mock()
        clock = iter([0, 0, 100])
        with patch("dev_server.runtime_control.time.monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(RegistryError) as caught:
                actor.runtime._stop(actor.row(), dict(actor.token, timeoutSeconds=1), None, deadline=1)
        self.assertEqual("CONTROL_UNKNOWN", caught.exception.code)
        self.assertNotIn("private detail", str(caught.exception))
        actor.runtime._rcon_stop.assert_not_called()

    def test_failure_during_preservation_still_notifies_and_keeps_original(self):
        from unittest.mock import Mock
        f = managed.ManagedRuntimeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        actor = f.running()
        original, preserve = EOFError("unknown IO"), OSError("cannot preserve")
        actor.channel.receive_frame.side_effect = original
        actor.channel.send_frame.reset_mock()
        actor.runtime._lock_wait = Mock(side_effect=preserve)
        f.managed._serve("slot-a", f.session)
        self.assertIs(original, f.session["error"])
        self.assertIs(preserve, f.session["preservationError"])
        self.assertTrue(f.session["done"].is_set())
        actor.channel.send_frame.assert_not_called()

    def test_late_control_exception_cannot_demote_completed_stop(self):
        from unittest.mock import Mock
        import json
        f = managed.ManagedRuntimeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        actor = f.running()
        actor.channel.receive_frame.side_effect = iter(f.stop_frames())
        actor.channel.send_frame.side_effect = lambda raw, deadline: len(raw)
        def committed(instance, session):
            result = dict(runId=session["run"], stopOperationId=session["stop_operation"],
                          controlOperationId=session["control_operation"])
            with actor.transaction() as db:
                db.execute("UPDATE instances SET state='LEASED_STOPPED',pending=0,runtime_proof=?", (json.dumps(result),))
                db.execute("UPDATE runtime_operations SET status='COMPLETED',response=? WHERE id=?",
                           (json.dumps(result), session["stop_operation"]))
            raise EOFError("late callback")
        actor.runtime._direct_stop = Mock(side_effect=committed)
        f.managed._serve("slot-a", f.session)
        self.assertIsInstance(f.session["error"], EOFError)
        self.assertTrue(f.session["done"].is_set())
        self.assertEqual("LEASED_STOPPED", actor.row()["state"])
        self.assertEqual("COMPLETED", actor.db.execute("SELECT status FROM runtime_operations WHERE id=?", (f.session["stop_operation"],)).fetchone()[0])

    def test_database_close_rejects_other_proxy_identity_before_recording(self):
        from unittest.mock import Mock
        from .registry import RegistryError
        f = managed.ManagedRuntimeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        actor = f.fixture
        actor.start = f.running
        payload, proxy, fingerprint = actor.pending_database()
        response = dict(status="CLOSED", operationId="close-a", requestHash="close-hash")
        actor.writer._database_accept(payload, "close-a", "close-hash", "writer-close")
        identity = dict(f.session["context"]["owner"], pid=300, startId="proxy")
        proxy.exited = True
        proxy.data_identity = identity
        for proof in [
            dict(proxyExited=True, proxyChildrenExited=True, proxyIdentity=dict(identity, pid=999)),
            dict(proxyExited=True, proxyChildrenExited=False, proxyIdentity=identity),
            dict(proxyExited=False, proxyChildrenExited=True, proxyIdentity=identity),
        ]:
            with self.subTest(proof=proof), self.assertRaises(RegistryError):
                actor.writer._database_record(payload, response, phase="close", exit_proof=proof)
        self.assertEqual("PENDING", actor.db.execute("SELECT status FROM writer_operations WHERE id='close-a'").fetchone()[0])
        self.assertNotEqual("CLOSED", actor.db.execute("SELECT status FROM writer_sessions").fetchone()[0])

    def test_waiting_stop_is_awakened_by_inner_failure(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from unittest.mock import Mock
        from .registry import RegistryError
        f = managed.ManagedRuntimeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        actor = f.running()
        waiting = threading.Event()
        class Terminal(threading.Event):
            def wait(self, timeout=None):
                waiting.set()
                return super().wait(timeout)
        f.session["done"] = Terminal()
        f.session["stop"].set()
        actor.runtime._load_run = Mock(return_value=({}, {}))
        actor.runtime.processes[f.session["run"]].poll.return_value = 0
        actor.runtime._rcon_stop = Mock()
        f.managed.drain = Mock()
        actor.channel.receive_frame.side_effect = EOFError("unknown IO")
        actor.channel.send_frame.reset_mock()
        def stop():
            with self.assertRaises(RegistryError) as caught:
                actor.runtime._stop(actor.row(), dict(actor.token, timeoutSeconds=120), None)
            return caught.exception.code
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(stop)
            try:
                self.assertTrue(waiting.wait(5))
                self.assertFalse(future.done())
                f.managed._serve("slot-a", f.session)
                self.assertEqual("CONTROL_UNKNOWN", future.result(timeout=5))
            finally:
                f.session["done"].set()
        self.assertEqual("RECOVERY_REQUIRED", actor.row()["state"])
        actor.channel.send_frame.assert_not_called()
        actor.runtime._rcon_stop.assert_not_called()

    def test_lost_or_conflicting_proxy_kind_cannot_start_new_database_effect(self):
        from unittest.mock import Mock
        from . import test_writer_database as database
        f = database.WriterDatabaseTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.assertTrue(f.database()["ok"])
        proxy = f.instances[0]
        before = len(proxy.frames)
        f.writer.database_proxies.clear()
        path = Mock()
        path.exists.return_value = False
        f.writer._database_path = Mock(return_value=path)
        self.assertFalse(f.database(operation="lost-owner")["ok"])
        self.assertIsNone(f.operation("lost-owner"))
        self.assertEqual(1, len(f.instances))
        f.writer.database_proxies[f.binding["sessionId"]] = proxy
        with f.registry.transaction() as db:
            db.execute("UPDATE writer_sessions SET resource_kind='LOGICAL'")
        self.assertFalse(f.database(operation="conflict")["ok"])
        self.assertIsNone(f.operation("conflict"))
        self.assertEqual(before, len(proxy.frames))

    def test_logical_close_rechecks_kind_after_concurrent_database_accept(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from . import test_writer_database as database
        f = database.WriterDatabaseTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        checked, release = threading.Event(), threading.Event()
        original = f.writer._has_database
        def paused(*args, **kwargs):
            result = original(*args, **kwargs)
            checked.set()
            self.assertTrue(release.wait(5))
            return result
        f.writer._has_database = paused
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(f.close, "racing-close")
            try:
                self.assertTrue(checked.wait(5))
                self.assertTrue(f.database()["ok"])
            finally:
                release.set()
            self.assertFalse(future.result()["ok"])
        self.assertEqual(("OPEN", "DATABASE_PROXY"), (f.session()["status"], f.session()["resource_kind"]))
        self.assertIsNone(f.operation("racing-close"))
        self.assertFalse(f.instances[0].exited)

    def assert_open_proof_rejected(self, change):
        import json
        from .registry import RegistryError
        f = self.closed_fixture()
        with f.registry.transaction() as db:
            row = db.execute("SELECT * FROM writer_sessions").fetchone()
            identity = json.loads(row["identity"])
            change(db, row, identity)
            with self.assertRaises(RegistryError):
                _closed_writers(db, f.binding["instanceId"], f.binding["runId"], {})

    def test_open_fingerprint_corruption_is_rejected(self):
        self.assert_open_proof_rejected(lambda db, row, identity:
            db.execute("UPDATE writer_operations SET fingerprint=? WHERE command='writer-open'", ("0" * 64,)))

    def test_open_start_millis_corruption_is_rejected(self):
        import json
        def change(db, row, identity):
            identity["startMillis"] += 1
            db.execute("UPDATE writer_sessions SET identity=?", (json.dumps(identity),))
        self.assert_open_proof_rejected(change)

    def test_open_cwd_corruption_is_rejected(self):
        import json
        def change(db, row, identity):
            identity["cwd"] += "/other"
            db.execute("UPDATE writer_sessions SET identity=?", (json.dumps(identity),))
        self.assert_open_proof_rejected(change)

    def test_open_pid_and_identity_pid_corruption_is_rejected(self):
        import json
        def change(db, row, identity):
            identity["pid"] += 1
            db.execute("UPDATE writer_sessions SET pid=?,identity=?", (identity["pid"], json.dumps(identity)))
        self.assert_open_proof_rejected(change)

    def test_open_cwd_alias_and_replay_keep_wire_and_need_no_live_manager(self):
        import os
        from unittest.mock import patch
        f = writers.WriterControlTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        if os.name == "nt":
            f.payload["cwd"] = f.payload["cwd"].replace("\\", "/")
        else:
            alias = f.registry.root / "cwd-alias"
            alias.symlink_to(f.payload["cwd"], target_is_directory=True)
            f.payload["cwd"] = str(alias)
        opened = f.open()["result"]
        self.assertEqual({"sessionId", "closed"}, set(opened))
        replay = f.command("writer-open", f.payload, "writer-open-01")["result"]
        self.assertEqual(dict(opened, replayed=True, dryRun=False), replay)
        dry = f.registry.writer.execute("writer-open", f.payload, operation_id="writer-open-01", dry_run=True)
        self.assertEqual(dict(opened, replayed=True, dryRun=True), dry)
        self.assertTrue(f.command("writer-close", dict(f.binding, drained=True, disconnected=True))["ok"])
        with patch.object(f.registry.writer.process_adapter, "identity", side_effect=AssertionError("現在の生存を照会しません")):
            with f.registry.transaction(read_only=True) as db:
                self.assertEqual([], _closed_writers(db, f.binding["instanceId"], f.binding["runId"], {}))

    def test_drain_boundary_error_precedes_expired_deadline(self):
        from unittest.mock import Mock, patch
        from .registry import RegistryError
        f = managed.ManagedRuntimeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        actor = f.running()
        actor.runtime._load_run = Mock(return_value=({}, {}))
        actor.runtime.processes[f.session["run"]].poll.return_value = 0
        actor.runtime._rcon_stop = Mock()
        actor.runtime._wait_exit = Mock()
        clock = [0]
        original = f.managed.drain
        def boundary(instance, session, deadline):
            original(instance, session, deadline)
            session["error"] = RegistryError("PROOF_REQUIRED", "確定した内側失敗")
            session["done"].set()
            clock[0] = deadline + 1
        f.managed.drain = boundary
        with patch("dev_server.runtime_control.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(RegistryError) as caught:
                actor.runtime._stop(actor.row(), dict(actor.token, timeoutSeconds=120), None)
        self.assertEqual("CONTROL_UNKNOWN", caught.exception.code)
        actor.runtime._rcon_stop.assert_not_called()
        actor.runtime._wait_exit.assert_not_called()
