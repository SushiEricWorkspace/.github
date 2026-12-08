"""実RegistryからPを直接呼び、単一H・非再送・閉門と型付き境界を検証する。"""

from copy import deepcopy
from contextlib import contextmanager
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from .build_inputs import canonical, digest
from .postgresql_writer_control import PostgresqlWriterControl
from .registry import Registry, RegistryError
from .supervisor import dispatch, new_request, supervise
from . import test_postgresql_runtime as runtime_fixture
from .test_supervisor import RegistryFixture
from . import runtime_process
from .ssh_broker import Broker
from .test_connection_profiles import example_profile


class WriterTests(RegistryFixture, unittest.TestCase):
    prepare = runtime_fixture.PostgresqlRuntimeTests.prepare
    row = runtime_fixture.PostgresqlRuntimeTests.row

    def setUp(self):
        # 容量承認の壁時計を固定し、lease時計と実待機期限は進められるままにする。
        wall_clock = patch("dev_server.postgresql_runtime.time.time", return_value=time.time())
        wall_clock.start()
        self.addCleanup(wall_clock.stop)
        runtime_fixture.PostgresqlRuntimeTests.setUp(self)
        self.prepare()
        self.token["expectedGeneration"] = self.generation
        self.backend.state.update(stateRevision=1, phase=dict(type="game_saved", database=dict(revision=1)))
        self.current = self.destination / "world/sushieric/run-state-v2/current.json"
        self.current.parent.mkdir(parents=True, exist_ok=True)
        self.current.write_bytes(canonical(self.backend.state))
        who = runtime_process.identity(os.getpid())
        self.payload = dict(self.token, writerMode="offline-pg", storageContractVersion=2,
                            sessionId=str(uuid.uuid4()), intent="edit", pid=who["pid"],
                            startMillis=who["startMillis"], cwd=who["cwd"])
        self.binding = {k: v for k, v in self.payload.items() if k not in {"intent", "pid", "startMillis", "cwd"}}
        self.children = []
        self.failure = None
        fixture = self

        class Child:
            def __init__(self, pg, generation, settings, nonce, *, created):
                self.created, self.code = created, None
                self.lookup = False
                self.closed = False
                self.cleanup_failed = False
                self.sent = []
                self.process = SimpleNamespace(pid=12345, poll=lambda: self.code)
                fixture.children.append(self)

            def start(self, deadline, *, lookup=False, before_create=None):
                self.lookup = lookup
                if before_create is not None:
                    before_create()
                self.created(dict(pid=12345, ownerGroup="fake"), dict(pid=12345))
                fixture.assertTrue(fixture.backend.connected)
                if fixture.failure == "start":
                    self.code = 2
                    raise OSError("fixture start failure")

            def exchange(self, command, deadline):
                self.sent.append(deepcopy(command))
                if fixture.failure == "open" and command["type"] == "open":
                    return canonical(dict(version=1, status="REJECTED"))
                if fixture.failure == "reply" and command["type"] == "edit":
                    raise EOFError("fixture lost reply")
                request = command.get("request")
                if command["type"] == "edit":
                    fixture.backend.state["stateRevision"] += 2
                    fixture.current.write_bytes(canonical(fixture.backend.state))
                return canonical(dict(version=1, status={"open": "OPENED", "edit": "SAVED", "read": "READ"}[command["type"]],
                    sessionUuid=fixture.payload["sessionId"], requestId=request["requestId"] if request else None,
                    runSha256=digest(fixture.current.read_bytes()), stateRevision=fixture.backend.state["stateRevision"],
                    result=dict(type="Products", products=[]) if command["type"] == "read" else None))

            def send(self, body, deadline, *, framed):
                self.lookup_request = json.loads(body)

            def _close_fd(self, name):
                pass

            def receive(self, deadline, *, framed):
                return canonical(dict(outcome="COMPLETE", requestId=self.lookup_request["requestId"],
                                      requestSha256="d" * 64, journalSha256="e" * 64,
                                      runSha256=digest(fixture.current.read_bytes()), database=dict(fenced=True), transactionIds=[]))

            def finish(self, deadline):
                self.code = 0
                self.closed = True
                return 0

        mock = patch("dev_server.postgresql_writer_control.PostgresWriterProcess", Child)
        mock.start()
        self.addCleanup(mock.stop)
        self.addCleanup(self.cleanup_writer)

    def cleanup_writer(self):
        self.failure = None
        control = self.registry.writer.postgresql
        for session in list(control.processes):
            with self.registry.transaction(read_only=True) as connection:
                meta = control._get(connection, session)
            try:
                control._finish(meta, __import__("time").monotonic() + 5)
            except (RegistryError, OSError, ValueError):
                pass

    def invoke(self, command, payload, operation=None, dry=False):
        return dispatch(self.registry, new_request(command, payload, operation_id=operation or str(uuid.uuid4()), dry_run=dry))

    def open(self):
        response = self.invoke("writer-open", self.payload)
        self.assertTrue(response["ok"], response)
        return response["result"]

    def host_request(self, kind="edit"):
        operation = str(uuid.uuid4())
        action = (dict(type="io.github.sushiericworkspace.sushiericdatamodel.database.host.HostAdapterAction.Edit",
                       products=[], directories=[]) if kind == "edit" else
                  dict(type="io.github.sushiericworkspace.sushiericdatamodel.database.host.HostAdapterAction.Products", ids=[]))
        body = dict(version=1, requestId=operation, worldUuid=self.backend.binding["worldUuid"], action=action, deadlineEpochMillis=1)
        with self.registry.transaction(read_only=True) as connection:
            meta = self.registry.writer.postgresql._get(connection, self.payload["sessionId"])
        req = dict(action="host", kind=kind, requestJson=canonical(body).decode(), expectedRunSha256=meta["runSha256"],
                   expectedStateRevision=meta["stateRevision"])
        return operation, req

    def test_one_h_for_reads_and_multiple_saves_then_close(self):
        self.open()
        for kind in ("read", "edit", "read", "edit"):
            operation, req = self.host_request(kind)
            result = self.invoke("writer-io", dict(self.binding, request=req), operation)
            self.assertTrue(result["ok"], result)
        self.assertEqual(1, len(self.children))
        self.assertEqual(5, len(self.children[0].sent))
        close = self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))
        self.assertTrue(close["result"]["closed"])
        self.assertFalse(self.backend.connected)
        self.assertEqual(0, self.row()["writers"])

    def test_formal_edit_discriminator_is_accepted(self):
        request = canonical(dict(version=1, requestId=str(uuid.uuid4()), worldUuid=self.backend.binding["worldUuid"],
            action=dict(type="io.github.sushiericworkspace.sushiericdatamodel.database.host.HostAdapterAction.Edit",
                        products=[], directories=[]))).decode()
        self.assertEqual(json.loads(request), PostgresqlWriterControl._request(request))

    def test_ssh_failed_open_retains_only_session_binding(self):
        for failure in ("rejected", "timeout", "eof"):
            with self.subTest(failure=failure):
                self.cleanup_writer()
                self.payload["sessionId"] = str(uuid.uuid4())
                binding = dict(self.binding, sessionId=self.payload["sessionId"])
                profile = example_profile("windows" if os.name == "nt" else "macos", "ssh")
                profile.update(managementRoot=str(self.root), python=sys.executable,
                               cli=str(Path(__file__).parents[1] / "dev-server.py"))
                calls = []
                def call(command, payload, operation):
                    calls.append((command, deepcopy(payload)))
                    response = self.invoke(command, payload, operation)
                    if command == "writer-open" and failure != "rejected":
                        self.assertTrue(response["ok"], response)
                        raise TimeoutError("fixture lost Open") if failure == "timeout" else EOFError("fixture lost Open")
                    return response
                broker = Broker(self.root, profile, "persistent-01", "pg-open-" + failure, call=call)
                def send(command, payload):
                    return broker.execute(dict(version=1, command=command, operationId=str(uuid.uuid4()), payload=payload))
                self.failure = "open" if failure == "rejected" else None
                with patch.object(self.registry.writer.postgresql, "_finish", side_effect=TimeoutError("fixture pending")):
                    response = send("open", dict(binding, intent="edit", timeoutSeconds=30, owner=self.row()["owner"]))
                self.failure = None
                self.assertFalse(response["ok"], response)
                self.assertEqual("UNKNOWN", broker.state)
                self.assertEqual(1, self.row()["writers"])
                before = len(calls)
                self.assertFalse(send("io", dict(request=dict(action="host", kind="edit")))["ok"])
                self.assertEqual(before, len(calls))
                checked = send("check", {})
                self.assertTrue(checked["ok"], checked)
                closed = send("close", {})
                self.assertTrue(closed["ok"], closed)
                self.assertFalse(self.backend.connected)
                self.assertEqual(0, self.row()["writers"])
                for command, payload in calls:
                    if command in {"writer-check", "writer-close"}:
                        self.assertFalse({"intent", "originalOperationId", "timeoutSeconds"} & payload.keys())

    def test_fresh_registry_registers_before_singleton_boot_recovery(self):
        self.open()
        self.children[0].code = 0
        fresh = Registry(self.root, clock=lambda: self.now)
        before = list(self.backend.calls)
        fresh.runtime.configure_postgresql("persistent-01", self.backend, self.backend.game,
            capacity_approval=self.approval, prepare_timeout_seconds=60)
        self.assertEqual(before, self.backend.calls)
        self.assertEqual("READY", self.row()["state"])
        class Accepted(Exception):
            pass
        def accept(**kwargs):
            self.assertFalse(self.backend.connected)
            self.assertEqual(0, self.row()["writers"])
            self.assertEqual("RECOVERY_REQUIRED", self.row()["state"])
            raise Accepted()
        @contextmanager
        def listener(root):
            yield SimpleNamespace(accept=accept)
        with patch("dev_server.supervisor.listener", listener), \
                patch("dev_server.runtime_process.recorded_members", return_value=[]), \
                patch("dev_server.runtime_process.identity", return_value=None):
            with self.assertRaises(Accepted):
                supervise(self.root, registry=fresh)
        self.registry.writer.postgresql.processes.clear()

    def test_busy_non_h_registry_cannot_register_profile(self):
        with self.registry.transaction() as connection:
            connection.execute("UPDATE instances SET writers=1 WHERE id='persistent-01'")
        try:
            fresh = Registry(self.root, clock=lambda: self.now)
            before = list(self.backend.calls)
            with self.assertRaises(RegistryError) as error:
                fresh.runtime.configure_postgresql("persistent-01", self.backend, self.backend.game,
                    capacity_approval=self.approval, prepare_timeout_seconds=60)
            self.assertEqual("PROFILE_REQUIRED", error.exception.code)
            self.assertEqual(before, self.backend.calls)
        finally:
            with self.registry.transaction() as connection:
                connection.execute("UPDATE instances SET writers=0 WHERE id='persistent-01'")

    def test_expiry_during_grant_never_creates_h(self):
        real = self.backend.runtime_connect
        def expired(request, enabled, **kwargs):
            result = real(request, enabled, **kwargs)
            if enabled:
                self.now += 100
            return result
        with patch.object(self.backend, "runtime_connect", side_effect=expired):
            result = self.invoke("writer-open", self.payload)
        self.assertFalse(result["ok"], result)
        self.assertEqual("LEASE_EXPIRED", result["error"]["code"])
        self.assertEqual([], self.children)
        self.assertFalse(self.backend.connected)
        self.assertEqual(0, self.row()["writers"])
        self.assertEqual(1, self.backend.calls.count("grant"))

    def test_expiry_before_grant_does_not_open_connect(self):
        control = self.registry.writer.postgresql
        catalog = self.pg._catalog
        def expired(*args, **kwargs):
            result = catalog(*args, **kwargs)
            with self.registry.transaction(read_only=True) as connection:
                held = connection.execute("SELECT 1 FROM reservations WHERE operation=?",
                                          (control.key(self.payload["sessionId"]),)).fetchone()
            if held:
                self.now += 100
            return result
        with patch.object(self.pg, "_catalog", side_effect=expired):
            result = self.invoke("writer-open", self.payload)
        self.assertFalse(result["ok"], result)
        self.assertEqual("LEASE_EXPIRED", result["error"]["code"])
        self.assertNotIn("grant", self.backend.calls)
        self.assertEqual([], self.children)
        self.assertFalse(self.backend.connected)
        self.assertEqual(0, self.row()["writers"])

    def test_expiry_at_open_reply_is_not_published(self):
        real = self.registry.writer.postgresql._child
        def child(meta, deadline, **kwargs):
            value = real(meta, deadline, **kwargs)
            exchange = value.exchange
            def expired(command, deadline):
                result = exchange(command, deadline)
                self.now += 100
                return result
            value.exchange = expired
            return value
        with patch.object(self.registry.writer.postgresql, "_child", side_effect=child):
            result = self.invoke("writer-open", self.payload)
        self.assertFalse(result["ok"], result)
        self.assertEqual("LEASE_EXPIRED", result["error"]["code"])
        self.assertTrue(self.children[0].closed)
        self.assertFalse(self.backend.connected)
        self.assertEqual(0, self.row()["writers"])

    def test_expiry_at_native_create_boundary_never_creates_process(self):
        control = self.registry.writer.postgresql
        save = control._save
        settings = self.pg.settings
        for boundary in ("before-check", "during-check"):
            with self.subTest(boundary=boundary):
                self.cleanup_writer()
                self.now = 100
                self.payload["sessionId"] = str(uuid.uuid4())
                def expired_save(meta):
                    save(meta)
                    if boundary == "before-check" and meta.get("spawnPending"):
                        self.now += 100
                def expired_settings(*args):
                    value = settings(*args)
                    if boundary == "during-check":
                        with self.registry.transaction(read_only=True) as connection:
                            row = connection.execute("SELECT response FROM runtime_operations WHERE id=?",
                                                     (control.key(self.payload["sessionId"]),)).fetchone()
                        if row and json.loads(row[0]).get("spawnPending"):
                            self.now += 100
                    return value
                with patch.object(control, "_save", side_effect=expired_save), \
                        patch.object(self.pg, "settings", side_effect=expired_settings):
                    result = self.invoke("writer-open", self.payload)
                self.assertFalse(result["ok"], result)
                self.assertEqual("LEASE_EXPIRED", result["error"]["code"])
                child = self.children[-1]
                self.assertFalse(child.lookup)
                self.assertEqual([], child.sent)
                self.assertTrue(child.closed)
                with self.registry.transaction(read_only=True) as connection:
                    meta = control._get(connection, self.payload["sessionId"])
                self.assertIsNone(meta["creation"])
                self.assertFalse(self.backend.connected)
                self.assertEqual(0, self.row()["writers"])

    def test_expiry_during_lookup_grant_never_creates_lookup(self):
        self.open()
        operation, req = self.host_request()
        self.assertTrue(self.invoke("writer-io", dict(self.binding, request=req), operation)["ok"])
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        self.assertTrue(self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=operation))["ok"])
        real = self.backend.runtime_connect
        def expired(request, enabled, **kwargs):
            result = real(request, enabled, **kwargs)
            if enabled:
                self.now += 100
            return result
        lookup = dict(action="host-lookup", originalOperationId=operation, requestJson=req["requestJson"])
        with patch.object(self.backend, "runtime_connect", side_effect=expired):
            result = self.invoke("writer-io", dict(self.binding, request=lookup))
        self.assertFalse(result["ok"], result)
        self.assertEqual("LEASE_EXPIRED", result["error"]["code"])
        self.assertEqual(1, len(self.children))
        self.assertFalse(self.backend.connected)
        self.assertEqual(0, self.row()["writers"])

    def test_accepted_edit_can_drain_after_expiry(self):
        self.open()
        operation, req = self.host_request()
        exchange = self.children[0].exchange
        def expired(command, deadline):
            result = exchange(command, deadline)
            self.now += 100
            return result
        with patch.object(self.children[0], "exchange", side_effect=expired):
            result = self.invoke("writer-io", dict(self.binding, request=req), operation)
        self.assertTrue(result["ok"], result)
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        self.assertFalse(self.backend.connected)

    def test_expiry_before_lookup_send_does_not_forward_original(self):
        self.open()
        operation, req = self.host_request()
        self.assertTrue(self.invoke("writer-io", dict(self.binding, request=req), operation)["ok"])
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        self.assertTrue(self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=operation))["ok"])
        control = self.registry.writer.postgresql
        create = control._child
        def expired(*args, **kwargs):
            child = create(*args, **kwargs)
            self.now += 100
            return child
        lookup = dict(action="host-lookup", originalOperationId=operation, requestJson=req["requestJson"])
        with patch.object(control, "_child", side_effect=expired):
            result = self.invoke("writer-io", dict(self.binding, request=lookup))
        self.assertFalse(result["ok"], result)
        self.assertEqual("LEASE_EXPIRED", result["error"]["code"])
        self.assertTrue(self.children[-1].lookup)
        self.assertFalse(hasattr(self.children[-1], "lookup_request"))
        self.assertTrue(self.children[-1].closed)
        self.assertFalse(self.backend.connected)
        self.assertEqual(0, self.row()["writers"])

    def test_same_id_reads_retained_reply_without_resending(self):
        self.open()
        operation, req = self.host_request()
        payload = dict(self.binding, request=req)
        first = self.invoke("writer-io", payload, operation)
        replay = self.invoke("writer-io", payload, operation)
        self.assertTrue(first["ok"], first)
        self.assertTrue(replay["result"]["replayed"])
        self.assertEqual(2, len(self.children[0].sent))
        changed = deepcopy(payload)
        changed["request"]["requestJson"] += " "
        self.assertEqual("OPERATION_CONFLICT", self.invoke("writer-io", changed, operation)["error"]["code"])

    def test_lost_save_reply_freezes_new_edit_and_lookup_is_readonly(self):
        self.open()
        control = self.registry.writer.postgresql
        with self.registry.transaction(read_only=True) as connection:
            original = control._get(connection, self.payload["sessionId"])["writerProcess"]
        operation, req = self.host_request()
        self.failure = "reply"
        self.assertFalse(self.invoke("writer-io", dict(self.binding, request=req), operation)["ok"])
        self.failure = None
        other, new_req = self.host_request()
        self.assertEqual("WRITER_PENDING", self.invoke("writer-io", dict(self.binding, request=new_req), other)["error"]["code"])
        lookup = dict(action="host-lookup", originalOperationId=operation, requestJson=req["requestJson"])
        response = self.invoke("writer-io", dict(self.binding, request=lookup))
        self.assertTrue(response["ok"], response)
        self.assertTrue(self.children[-1].lookup)
        self.assertIsNone(self.children[-1].lookup_request["deadlineEpochMillis"])
        self.assertEqual(operation, self.children[-1].lookup_request["requestId"])
        self.assertFalse(self.backend.connected)
        self.assertEqual(0, self.row()["writers"])
        with self.registry.transaction(read_only=True) as connection:
            meta = control._get(connection, self.payload["sessionId"])
        self.assertEqual(dict(original, closed=True), meta["writerProcess"])
        self.assertNotEqual(original["processNonce"], meta["processNonce"])

    def test_open_lock_rejection_and_spawn_failure_close_connect(self):
        for failure in ("open", "start"):
            with self.subTest(failure=failure):
                self.payload["sessionId"] = str(uuid.uuid4())
                self.failure = failure
                response = self.invoke("writer-open", self.payload)
                self.assertFalse(response["ok"])
                self.assertFalse(self.backend.connected)
                self.assertEqual(0, self.row()["writers"])

    def test_direct_fs_and_management_bypass_rejected_before_effect(self):
        self.open()
        requests = [dict(action="write", path="shop_data/a.yml", text="changed"),
                    dict(action="move", path="item_data/a.yml", destination="shop_data/a.yml"),
                    dict(action="delete", path="shop_data/a.yml"), dict(action="mkdir", path="shop_data/a"),
                    dict(action="delete-directory", path="shop_data"),
                    dict(action="write", path="item_data/a.yml", text="changed"),
                    dict(action="api", message=dict(type="command_execute", command="unsafe"), timeoutSeconds=30),
                    dict(action="database", message=dict(type="database_context_request"), timeoutSeconds=30),
                    dict(action="read", path="shop_data/a.yml"), dict(action="server-read", path="usercache.json")]
        for req in requests:
            with self.subTest(req=req):
                result = self.invoke("writer-io", dict(self.binding, request=req))
                self.assertFalse(result["ok"])
                self.assertTrue(result["error"].get("rejectedBeforeEffect"), result)
        self.assertEqual(1, len(self.children[0].sent))

    def test_wrong_version_bool_uuid_and_stale_point_never_sent(self):
        for value in (1, "2", True, 2.0):
            result = self.invoke("writer-open", dict(self.payload, storageContractVersion=value))
            self.assertFalse(result["ok"])
        self.assertFalse(self.invoke("writer-open", dict(self.payload, sessionId="invalid"))["ok"])
        self.assertEqual([], self.children)
        self.open()
        operation, req = self.host_request()
        req["expectedStateRevision"] = True
        self.assertFalse(self.invoke("writer-io", dict(self.binding, request=req), operation)["ok"])
        self.assertEqual(1, len(self.children[0].sent))

    def test_missing_common_fields_are_structured_rejections(self):
        for name in self.payload:
            payload = dict(self.payload)
            del payload[name]
            with self.subTest(field=name):
                response = self.invoke("writer-open", payload)
                self.assertFalse(response["ok"], response)
        self.assertEqual([], self.children)
        self.assertFalse(self.backend.connected)

    def test_sql_result_unknown_keeps_reservation_and_does_not_regrant(self):
        real = self.backend.runtime_connect
        def lost(request, enabled, **kwargs):
            value = real(request, enabled, **kwargs)
            raise TimeoutError("fixture unknown SQL")
        with patch.object(self.backend, "runtime_connect", side_effect=lost):
            response = self.invoke("writer-open", self.payload)
        self.assertFalse(response["ok"])
        with self.registry.transaction(read_only=True) as c:
            meta = self.registry.writer.postgresql._get(c, self.payload["sessionId"])
        self.assertEqual("UNKNOWN", meta["gateState"])
        self.assertEqual(1, self.row()["writers"])
        self.assertEqual([], self.children)
        close = self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))
        self.assertTrue(close["ok"], close)
        self.assertEqual(0, self.row()["writers"])
        self.assertFalse(self.backend.connected)

    def test_dead_h_refresh_and_restart_close_original_gate(self):
        self.open()
        self.children[0].code = 3
        self.registry.writer.postgresql.refresh()
        self.assertFalse(self.backend.connected)
        self.assertEqual(0, self.row()["writers"])
        self.payload["sessionId"] = str(uuid.uuid4())
        self.open()
        self.registry.writer.postgresql.processes.clear()
        with patch("dev_server.runtime_process.recorded_members", return_value=[]):
            PostgresqlWriterControl(self.registry.writer).recover()
        self.assertFalse(self.backend.connected)
        self.assertEqual(0, self.row()["writers"])

    def test_pg_running_rejects_both_shop_move_paths_and_selects_v2(self):
        writer = self.registry.writer
        for req in (dict(action="move", path="item_data/a.yml", destination="shop_data/a.yml"),
                    dict(action="move", path="shop_data/a.yml", destination="item_data/a.yml", text="changed"),
                    dict(action="read", path=None),
                    dict(action="move", path="item_data/a.yml", destination=True),
                    dict(action="read", path="shop_history/2026-12-01.yml"),
                    dict(action="list", path="shop_data"),
                    dict(action="list", path="shop_data/weapons"),
                    dict(action="list", path="player_data"),
                    dict(action="delete-directory", path="shop_data")):
            with self.assertRaises(RegistryError):
                writer._validate_request(req, pg=True)
        message = dict(type="database_context_request", storageContractVersion=2)
        writer._validate_database_message(message, 30, pg=True)
        with self.assertRaises(RegistryError):
            writer._validate_database_message(message, 30)
        with self.assertRaises(RegistryError):
            writer._validate_database_message(dict(message, storageContractVersion=True), 30, pg=True)

    def test_second_h_dry_run_and_expired_close(self):
        dry = self.invoke("writer-open", self.payload, dry=True)
        self.assertTrue(dry["ok"], dry)
        self.assertEqual([], self.children)
        self.assertEqual(0, self.row()["writers"])
        self.open()
        second = self.invoke("writer-open", dict(self.payload, sessionId=str(uuid.uuid4())))
        self.assertEqual("WRITER_PENDING", second["error"]["code"])
        self.assertEqual(1, len(self.children))
        self.now += 100
        closed = self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))
        self.assertTrue(closed["ok"], closed)
        self.assertFalse(self.backend.connected)

    def test_closed_lookup_requires_attach_and_never_restarts_writer(self):
        self.open()
        operation, req = self.host_request()
        self.assertTrue(self.invoke("writer-io", dict(self.binding, request=req), operation)["ok"])
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        lookup = dict(action="host-lookup", originalOperationId=operation, requestJson=req["requestJson"])
        self.assertEqual("WRITER_PENDING", self.invoke("writer-io", dict(self.binding, request=lookup))["error"]["code"])
        attached = self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=operation))
        self.assertTrue(attached["ok"], attached)
        self.assertEqual(1, len(self.children))
        other, new_req = self.host_request()
        self.assertEqual("WRITER_PENDING", self.invoke("writer-io", dict(self.binding, request=new_req), other)["error"]["code"])
        self.assertTrue(self.invoke("writer-io", dict(self.binding, request=lookup))["ok"])
        self.assertEqual(2, len(self.children))
        self.assertTrue(self.children[-1].lookup)

    def test_unknown_sql_is_reobserved_by_refresh_without_regrant(self):
        real = self.backend.runtime_connect
        def lost(request, enabled, **kwargs):
            real(request, enabled, **kwargs)
            raise TimeoutError("fixture SQL unknown")
        with patch.object(self.backend, "runtime_connect", side_effect=lost):
            self.assertFalse(self.invoke("writer-open", self.payload)["ok"])
        self.assertEqual(1, self.row()["writers"])
        self.registry.writer.postgresql.refresh()
        self.assertEqual(0, self.row()["writers"])
        self.assertFalse(self.backend.connected)
        self.assertEqual(1, self.backend.calls.count("grant"))

    def test_bootstrap_root_is_filtered_and_forbidden_after_unknown(self):
        self.open()
        result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path="")))
        self.assertTrue(result["ok"], result)
        self.assertIn("shop_data", {e["name"] for e in result["result"]["entries"]})
        operation, req = self.host_request()
        self.failure = "reply"
        self.assertFalse(self.invoke("writer-io", dict(self.binding, request=req), operation)["ok"])
        result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path="")))
        self.assertFalse(result["ok"])

    def test_shop_list_returns_only_public_ids_without_reading_definitions(self):
        self.open()
        shop = self.destination / "config/SushiEricServerMod/shop_data"
        weapons = shop / "weapons"
        (weapons / "blades").mkdir(parents=True)
        for name in ("sword_01.yml", "directory-data.yml", ".shop-writing-test.tmp",
                     "Bad.yml", "two.parts.yml", "bad-name.yml", "note.txt", "upper.YML"):
            (weapons / name).write_text("本文はHだけが読む", encoding="utf-8")
        for name in ("Bad", ".private", "bad-name"):
            (weapons / name).mkdir()
        (shop / "orphan.yml").write_text("タブ外の商品は無効", encoding="utf-8")
        original_open = Path.open

        def no_definition_read(path, *args, **kwargs):
            self.assertFalse(path.is_relative_to(shop), "listがshop本文を開きました")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", no_definition_read):
            for path, entries in (("shop_data", [dict(name="weapons", isDirectory=True)]),
                                  ("shop_data/weapons", [dict(name="blades", isDirectory=True),
                                                         dict(name="sword_01.yml", isDirectory=False)]),
                                  ("shop_data/weapons/blades", []), ("shop_data/missing", [])):
                with self.subTest(path=path):
                    result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path=path)))
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(dict(entries=entries), result["result"])
        self.assertEqual(1, len(self.children[0].sent))

    def test_shop_list_filters_links_and_refuses_link_targets(self):
        self.open()
        shop = self.destination / "config/SushiEricServerMod/shop_data"
        (shop / "weapons").mkdir()
        outside = self.destination / "outside"
        outside.mkdir()
        original = outside / "hidden.yml"
        original.write_text("秘密", encoding="utf-8")
        os.link(original, shop / "weapons/linked.yml")
        link = shop / "linked"
        if os.name == "nt":
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                                    capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
        else:
            link.symlink_to(outside, target_is_directory=True)
        try:
            for path, entries in (("shop_data", [dict(name="weapons", isDirectory=True)]),
                                  ("shop_data/weapons", [])):
                result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path=path)))
                self.assertTrue(result["ok"], result)
                self.assertEqual(dict(entries=entries), result["result"])
            for path in ("shop_data/linked", "shop_data/linked/sub"):
                result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path=path)))
                self.assertEqual("PATH_DENIED", result["error"]["code"], result)
                self.assertTrue(result["error"]["rejectedBeforeEffect"])
        finally:
            link.rmdir() if os.name == "nt" else link.unlink()

    def test_shop_list_filters_names_rejected_by_relative_path_contract(self):
        self.open()
        directory = self.destination / "config/SushiEricServerMod/shop_data/weapons"
        directory.mkdir()
        product = directory / "sword.yml"
        product.write_text("price: 1", encoding="utf-8")
        entries = [product, directory / "bad:name.yml", directory / "bad\nname.yml"]
        with patch.object(Path, "iterdir", return_value=iter(entries)):
            result = self.invoke("writer-io", dict(self.binding,
                                 request=dict(action="list", path="shop_data/weapons")))
        self.assertTrue(result["ok"], result)
        self.assertEqual([dict(name="sword.yml", isDirectory=False)], result["result"]["entries"])
        self.assertEqual(1, len(self.children[0].sent))

    def test_shop_list_rejects_aliases_generation_and_caller_root_before_listing(self):
        self.open()
        requests = [dict(action="list", path=path) for path in (
            "Shop_data", "shop_data/../item_data", "shop_data//weapons", "shop_data/./weapons",
            "shop_data\\weapons", "shop_data/Weapons", "shop_data/weapons.", "shop_data/con",
            "shop_data/two.parts", "shop_data/" + "a" * 257,
            "generations/other/config/SushiEricServerMod/shop_data", "shop_data/weapons/sword.yml")]
        requests += [dict(action="list", path="shop_data", root=str(self.destination)),
                     dict(action="read", path="shop_data/weapons/sword.yml"),
                     dict(action="server-read", path="config/SushiEricServerMod/shop_data/weapons/sword.yml")]
        with patch.object(Path, "iterdir", side_effect=AssertionError("拒否前に列挙しました")):
            for req in requests:
                with self.subTest(req=req):
                    result = self.invoke("writer-io", dict(self.binding, request=req))
                    self.assertFalse(result["ok"], result)
                    self.assertTrue(result["error"].get("rejectedBeforeEffect"), result)
            result = self.invoke("writer-io", dict(self.binding, expectedGeneration="other",
                                                 request=dict(action="list", path="shop_data")))
            self.assertFalse(result["ok"], result)
        self.assertEqual(1, len(self.children[0].sent))

    def test_shop_list_requires_active_generation_and_approved_settings(self):
        self.open()
        active = self.destination.parent.parent / "active.json"
        original = active.read_bytes()
        active.write_bytes(canonical(dict(version=1, generationId="other", artifactId=self.request["artifactId"])))
        try:
            with patch.object(Path, "iterdir", side_effect=AssertionError("別世代を列挙しました")):
                result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path="shop_data")))
            self.assertEqual("RECOVERY_REQUIRED", result["error"]["code"], result)
        finally:
            active.write_bytes(original)
        settings = self.destination / "postgresql.json"
        original = settings.read_bytes()
        changed = json.loads(original)
        changed["shop"]["root"] = str(self.destination / "other")
        settings.write_bytes(canonical(changed))
        try:
            with patch.object(Path, "iterdir", side_effect=AssertionError("未承認rootを列挙しました")):
                result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path="shop_data")))
            self.assertFalse(result["ok"], result)
        finally:
            settings.write_bytes(original)

    def test_shop_list_rejects_lookup_unknown_closing_closed_and_pending(self):
        self.open()
        control = self.registry.writer.postgresql
        with self.registry.transaction(read_only=True) as connection:
            meta = control._get(connection, self.payload["sessionId"])
        original = deepcopy(meta)
        for change in (dict(access="lookup"), dict(resourceState="UNKNOWN"), dict(resourceState="CLOSING"),
                       dict(resourceState="CLOSED"), dict(pending=str(uuid.uuid4()))):
            with self.subTest(change=change):
                meta.update(change)
                control._save(meta)
                try:
                    with patch.object(Path, "iterdir", side_effect=AssertionError("状態拒否前に列挙しました")):
                        result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path="shop_data")))
                    self.assertEqual("WRITER_PENDING", result["error"]["code"], result)
                    self.assertTrue(result["error"]["rejectedBeforeEffect"])
                finally:
                    meta.update({k: original[k] for k in change})
                    control._save(meta)

    def test_shop_list_filters_ids_over_host_limit(self):
        self.open()
        shop = self.destination / "config/SushiEricServerMod/shop_data"
        parent = "a" * 128
        directory = shop / parent
        directory.mkdir()
        valid = "b" * 127
        (directory / (valid + ".yml")).write_text("商品", encoding="utf-8")
        (directory / (valid + "b.yml")).write_text("長すぎる商品ID", encoding="utf-8")
        (directory / valid).mkdir()
        (directory / (valid + "b")).mkdir()
        result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path="shop_data/" + parent)))
        self.assertTrue(result["ok"], result)
        self.assertEqual([dict(name=valid, isDirectory=True), dict(name=valid + ".yml", isDirectory=False)],
                         result["result"]["entries"])
    def test_shop_list_expired_lease_is_rejected_before_listing(self):
        self.open()
        self.now += 100
        with patch.object(Path, "iterdir", side_effect=AssertionError("失効後に列挙しました")):
            result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path="shop_data")))
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["error"]["rejectedBeforeEffect"])

    @unittest.skipUnless(os.name == "nt", "Windowsの大文字小文字alias検査")
    def test_shop_list_rejects_case_alias_to_existing_directory(self):
        self.open()
        (self.destination / "config/SushiEricServerMod/shop_data/Weapons").mkdir()
        result = self.invoke("writer-io", dict(self.binding, request=dict(action="list", path="shop_data/weapons")))
        self.assertEqual("PATH_DENIED", result["error"]["code"], result)
        self.assertTrue(result["error"]["rejectedBeforeEffect"])

    def test_old_cleanup_cannot_close_successor_m_gate(self):
        self.open()
        with self.registry.transaction() as connection:
            connection.execute("UPDATE instances SET run_id='successor',state='RUNNING' WHERE id='persistent-01'")
        try:
            before = self.backend.calls.count("revoke")
            response = self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))
            self.assertFalse(response["ok"])
            self.assertEqual(before, self.backend.calls.count("revoke"))
        finally:
            with self.registry.transaction() as connection:
                connection.execute("UPDATE instances SET run_id=NULL,state='READY' WHERE id='persistent-01'")

    def test_epoch_change_after_save_is_not_published_to_old_lease(self):
        self.open()
        operation, req = self.host_request()
        exchange = self.children[0].exchange
        def changed(command, deadline):
            value = exchange(command, deadline)
            with self.registry.transaction() as connection:
                connection.execute("UPDATE instances SET epoch=epoch+1 WHERE id='persistent-01'")
            return value
        try:
            with patch.object(self.children[0], "exchange", side_effect=changed):
                response = self.invoke("writer-io", dict(self.binding, request=req), operation)
            self.assertFalse(response["ok"])
            self.assertEqual("STALE_WRITER", response["error"]["code"])
            self.assertNotIn("rejectedBeforeEffect", response["error"])
        finally:
            with self.registry.transaction() as connection:
                connection.execute("UPDATE instances SET epoch=epoch-1 WHERE id='persistent-01'")

    def test_cleanup_warning_is_not_a_permanent_world_gate(self):
        self.open()
        self.children[0].cleanup_failed = True
        result = self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))
        self.assertTrue(result["ok"], result)
        with self.registry.transaction(read_only=True) as connection:
            meta = self.registry.writer.postgresql._get(connection, self.payload["sessionId"])
        self.assertTrue(meta["cleanupFailed"])
        self.assertEqual("CLOSED", meta["gateState"])
        self.payload["sessionId"] = str(uuid.uuid4())
        self.open()
        self.assertEqual(2, len(self.children))

    def test_restart_without_creation_identity_keeps_gate_evidence(self):
        self.open()
        control = self.registry.writer.postgresql
        with self.registry.transaction(read_only=True) as connection:
            meta = control._get(connection, self.payload["sessionId"])
        meta["creation"] = meta["identity"] = None
        meta["writerProcess"].update(creation=None, identity=None)
        control._save(meta)
        child = control.processes.pop(meta["sessionId"])
        before = self.backend.calls.count("revoke")
        try:
            with self.assertRaises(RegistryError) as caught:
                PostgresqlWriterControl(self.registry.writer).recover()
            self.assertEqual("WRITER_PENDING", caught.exception.code)
            self.assertEqual(before, self.backend.calls.count("revoke"))
            self.assertEqual(1, self.row()["writers"])
        finally:
            control.processes[meta["sessionId"]] = child

    def test_open_timeout_does_not_add_a_new_cleanup_deadline(self):
        control = self.registry.writer.postgresql
        clocks, deadlines = [], []
        def expired(child, command, deadline):
            deadlines.append(deadline)
            clock = patch("dev_server.postgresql_writer_control.time.monotonic", return_value=deadline + 1)
            clock.start()
            clocks.append(clock)
            raise TimeoutError("fixture Open deadline")
        try:
            with patch("dev_server.postgresql_writer_control.PostgresWriterProcess.exchange", expired), \
                    patch.object(control, "_finish", side_effect=TimeoutError("pending")) as finish:
                response = self.invoke("writer-open", self.payload)
            self.assertFalse(response["ok"])
            self.assertEqual(deadlines[0], finish.call_args.args[1])
            self.assertEqual(1, self.row()["writers"])
            self.assertEqual(0, self.backend.calls.count("revoke"))
        finally:
            for clock in clocks:
                clock.stop()
        control.refresh()
        self.assertEqual(0, self.row()["writers"])
        self.assertFalse(self.backend.connected)

    def test_malformed_host_envelope_is_rejected_without_send(self):
        self.open()
        for request in ({}, {"action": "host"}, {"action": "host-lookup"}):
            with self.subTest(request=request):
                response = self.invoke("writer-io", dict(self.binding, request=request))
                self.assertEqual("INVALID_INPUT", response["error"]["code"])
                self.assertTrue(response["error"]["rejectedBeforeEffect"])
        self.assertEqual(1, len(self.children[0].sent))

    def test_original_operation_id_type_is_rejected_before_database_lookup(self):
        self.open()
        operation, req = self.host_request()
        self.assertTrue(self.invoke("writer-io", dict(self.binding, request=req), operation)["ok"])
        for value in (None, [], {}, True, 7):
            lookup = dict(action="host-lookup", originalOperationId=value, requestJson=req["requestJson"])
            requests = (("writer-open", dict(self.payload, intent="lookup", originalOperationId=value)),
                        ("writer-check", dict(self.binding, originalOperationId=value)),
                        ("writer-io", dict(self.binding, request=lookup)))
            for command, payload in requests:
                with self.subTest(command=command, original=value):
                    response = self.invoke(command, payload)
                    self.assertEqual("INVALID_INPUT", response["error"]["code"])
                    self.assertTrue(response["error"]["rejectedBeforeEffect"])
        self.assertEqual(1, len(self.children))
        self.assertEqual(2, len(self.children[0].sent))

    def test_limited_states_reject_new_actions_without_io(self):
        self.open()
        _, host = self.host_request()
        control = self.registry.writer.postgresql
        with self.registry.transaction(read_only=True) as connection:
            meta = control._get(connection, self.payload["sessionId"])
        requests = (dict(action="write", path="item_data/a.yml", text="changed"),
                    dict(action="move", path="item_data/a.yml", destination="item_data/b.yml"),
                    dict(action="delete", path="item_data/a.yml"), dict(action="mkdir", path="item_data/a"),
                    dict(action="api", message={}, timeoutSeconds=30),
                    dict(action="database", message={}, timeoutSeconds=30),
                    dict(action="list", path=""), host)
        try:
            for state, access in (("OPEN", "lookup"), ("UNKNOWN", "edit"),
                                  ("CLOSING", "edit"), ("CLOSED", "lookup")):
                meta.update(resourceState=state, access=access)
                control._save(meta)
                for request in requests:
                    with self.subTest(state=state, access=access, action=request["action"]):
                        response = self.invoke("writer-io", dict(self.binding, request=request))
                        self.assertFalse(response["ok"], response)
                        self.assertTrue(response["error"]["rejectedBeforeEffect"], response)
            self.assertEqual(1, len(self.children))
            self.assertEqual(1, len(self.children[0].sent))
        finally:
            meta.update(resourceState="OPEN", access="edit")
            control._save(meta)

    def test_unrelated_host_reply_never_advances_session(self):
        for field, value in (("version", 2), ("sessionUuid", str(uuid.uuid4())),
                             ("requestId", str(uuid.uuid4())), ("runSha256", "f" * 64), ("stateRevision", 999)):
            with self.subTest(field=field):
                self.payload["sessionId"] = self.binding["sessionId"] = str(uuid.uuid4())
                self.open()
                operation, req = self.host_request("read")
                child = self.children[-1]
                exchange = child.exchange
                def unrelated(command, deadline):
                    response = json.loads(exchange(command, deadline))
                    response[field] = value
                    return canonical(response)
                with patch.object(child, "exchange", side_effect=unrelated):
                    result = self.invoke("writer-io", dict(self.binding, request=req), operation)
                self.assertEqual("INVALID_RESPONSE", result["error"]["code"])
                self.assertNotIn("rejectedBeforeEffect", result["error"])
                other, edit = self.host_request()
                self.assertFalse(self.invoke("writer-io", dict(self.binding, request=edit), other)["ok"])
                self.assertEqual(2, len(child.sent))
                self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])

    def test_lookup_rechecks_reservation_and_global_session_limit(self):
        self.open()
        operation, req = self.host_request()
        self.assertTrue(self.invoke("writer-io", dict(self.binding, request=req), operation)["ok"])
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        self.assertTrue(self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=operation))["ok"])
        lookup = dict(action="host-lookup", originalOperationId=operation, requestJson=req["requestJson"])
        for busy in ("reservation", "limit"):
            with self.subTest(busy=busy):
                try:
                    with self.registry.transaction() as connection:
                        if busy == "reservation":
                            connection.execute("INSERT INTO reservations VALUES('maintenance','maintenance','persistent-01',?,?)",
                                               (self.token["leaseId"], self.token["epoch"]))
                        else:
                            for i in range(4):
                                connection.execute("INSERT INTO runtime_operations VALUES(?,?,'offline-h-session','persistent-01','PENDING','{}')",
                                                   ("occupied-" + str(i), "fixture"))
                    response = self.invoke("writer-io", dict(self.binding, request=lookup))
                    self.assertEqual("WRITER_PENDING", response["error"]["code"])
                    self.assertEqual(1, len(self.children))
                    self.assertFalse(self.backend.connected)
                finally:
                    with self.registry.transaction() as connection:
                        connection.execute("DELETE FROM reservations WHERE operation='maintenance'")
                        connection.execute("DELETE FROM runtime_operations WHERE id LIKE 'occupied-%'")

    def test_ssh_unknown_allows_only_original_lookup_and_no_monitor(self):
        profile = example_profile("windows" if os.name == "nt" else "macos", "ssh")
        profile.update(managementRoot=str(self.root), python=sys.executable,
                       cli=str(Path(__file__).parents[1] / "dev-server.py"))
        calls = []
        def call(command, payload, operation):
            calls.append(command)
            return self.invoke(command, payload, operation)
        broker = Broker(self.root, profile, "persistent-01", "pg-manager", call=call)
        def send(command, payload):
            return broker.execute(dict(version=1, command=command, operationId=str(uuid.uuid4()), payload=payload))
        opening = dict(self.binding, intent="edit", owner=self.row()["owner"])
        self.assertTrue(send("open", opening)["ok"])
        self.assertFalse(send("monitor-open", dict(intervalTicks=20))["ok"])
        operation, req = self.host_request()
        self.failure = "reply"
        lost = broker.execute(dict(version=1, command="io", operationId=operation, payload=dict(request=req)))
        self.assertFalse(lost["ok"])
        self.assertEqual("UNKNOWN", broker.state)
        self.failure = None
        count = len(calls)
        other, new_req = self.host_request()
        self.assertFalse(send("io", dict(request=new_req))["ok"])
        self.assertEqual(count, len(calls))
        checked = send("check", dict(originalOperationId=operation))
        self.assertTrue(checked["ok"], checked)
        self.assertEqual("PENDING", checked["result"]["operationStatus"])
        result = send("io", dict(request=dict(action="host-lookup", originalOperationId=operation, requestJson=req["requestJson"])))
        self.assertTrue(result["ok"], result)
        self.assertEqual(2, len(self.children))
        self.assertTrue(self.children[-1].lookup)

    def test_multiple_completed_database_reservations_allow_open_and_lookup(self):
        from . import test_postgresql_release as release_fixture
        release_fixture.ReleaseTests.retained_database(self)
        self.open()
        original, req = self.host_request()
        self.failure = "reply"
        self.assertFalse(self.invoke("writer-io", dict(self.binding, request=req), original)["ok"])
        self.failure = None
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])
        attached = self.invoke("writer-open", dict(self.payload, intent="lookup", originalOperationId=original))
        self.assertTrue(attached["ok"], attached)
        lookup = self.invoke("writer-io", dict(self.binding, request=dict(action="host-lookup",
            originalOperationId=original, requestJson=req["requestJson"])))
        self.assertTrue(lookup["ok"], lookup)
        self.assertEqual("COMPLETE", json.loads(lookup["result"]["lookupResponseJson"])["outcome"])
        self.assertTrue(self.invoke("writer-close", dict(self.binding, drained=True, disconnected=True))["ok"])

    def test_incomplete_extra_database_reservation_still_blocks_open(self):
        from . import test_postgresql_release as release_fixture
        journal = release_fixture.ReleaseTests.retained_database(self)
        op = json.loads((journal / "request.json").read_bytes())["operationId"]
        with self.registry.transaction() as c:
            c.execute("UPDATE runtime_operations SET status='PENDING' WHERE id=?", (op,))
        denied = self.invoke("writer-open", self.payload)
        self.assertFalse(denied["ok"], denied)
        self.assertEqual("WRITER_PENDING", denied["error"]["code"])
