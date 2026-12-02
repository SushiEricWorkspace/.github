"""新規専用PGでPの単一H/lookup/先開け窓を検証する。#54媒体moduleは変更しない。"""

import argparse
from contextlib import contextmanager
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
from queue import Queue, Empty
import shutil
import subprocess
import threading
import time
from unittest.mock import patch
import uuid

from dev_server.build_inputs import canonical, digest
from dev_server.local_ipc import request as ipc_request
from dev_server.postgresql_backend import child_environment
from dev_server.postgresql_writer_process import PostgresWriterProcess
from dev_server.registry import Registry, RegistryError
from dev_server.supervisor import new_request, supervise
from dev_server import runtime_process, storage


def run(args):
    spec = importlib.util.spec_from_file_location("allocation_accept", Path(__file__).with_name("accept-postgresql-allocation.py"))
    base = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(base)
    state = {}
    original = base.PostgresqlAllocation

    class Allocation(original):
        @contextmanager
        def allocate(self, token, raw, capacity, capacity_hash, **kwargs):
            with super().allocate(token, raw, capacity, capacity_hash, **kwargs) as receipt:
                yield receipt
            if state or json.loads(raw)["purpose"] != "NEW_GAME":
                return
            request = json.loads(raw)
            game = deepcopy(self.backend.profiles["maintenance"])
            game["connection"]["role"] = request["runtimeRole"]
            game.update(secretFile=str(args.root / "vault/game.secret"), passfile=str(args.root / "vault/game.pass"))
            artifact = self.registry.root / "artifacts" / self.backend.artifact_id
            shutil.copytree(args.bundle, artifact)
            self.registry.runtime.configure_postgresql(token["instanceId"], self.backend, game,
                capacity_approval=kwargs["capacity_approval"], prepare_timeout_seconds=600)
            self.registry.execute("prepare", dict(token, generationId=request["target"]["generation"],
                artifactId=self.backend.artifact_id, allocationOperationId=request["operationId"], acceptEula=True, seed=7),
                operation_id=str(uuid.uuid4()))
            state.update(registry=self.registry, token=dict(token, expectedGeneration=request["target"]["generation"]))

    def exercise(_args, backend, _lookup, _capacity, _approval, sql, results, resource_gate):
        resource_gate()
        registry, token = state["registry"], state["token"]
        errors = Queue()
        state["serverErrors"] = errors
        def serve():
            try:
                supervise(registry.root, registry=registry)
            except BaseException as error:
                errors.put(error)
        server = threading.Thread(target=serve)
        state["server"] = server
        server.start()
        ready_deadline = time.monotonic() + 10
        while True:
            if not errors.empty():
                raise errors.get()
            try:
                ready = ipc_request(registry.root, new_request("status", dict(instanceId=token["instanceId"])), timeout=2)
                assert ready["ok"], ready
                break
            except OSError:
                assert time.monotonic() < ready_deadline, "専用PのIPC受付期限"
                time.sleep(0.1)
        generation = registry.runtime._paths(token["instanceId"]) / "generations" / token["expectedGeneration"]
        pg = registry.runtime.postgresql[token["instanceId"]]
        with registry.transaction(read_only=True) as connection:
            row = dict(registry._instance(connection, token["instanceId"]))
        settings, _ = pg.settings(row, generation)
        settings_path = backend.settings_root / "outside-game.json"
        storage.write(settings_path, canonical(settings))
        who = runtime_process.identity(os.getpid())
        control = registry.writer.postgresql
        source = Path(__file__).parent / "dev_server/PostgresOutsideGameFixture.java"
        native = generation / "runtime/native/jna/win32-x86-64"
        args_java = [str(args.java), "-Djna.boot.library.path=" + str(native), "-Djna.nosys=true", "-Djna.noclasspath=true",
                     "-cp", os.pathsep.join(map(str, backend.classpath)), "--source", "21", str(source), str(settings_path)]
        normal_number = 0

        def normal(expected):
            nonlocal normal_number
            normal_number += 1
            log = (args.root / ("outside-%d.log" % normal_number)).open("xb")
            process = subprocess.Popen(args_java, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                env=child_environment(args.java.parent), creationflags=subprocess.CREATE_NO_WINDOW)
            state.setdefault("outside", []).append(process)
            log.close()
            queue = Queue()
            reader = threading.Thread(target=lambda: queue.put(process.stdout.readline()), daemon=True)
            reader.start()
            try:
                value = queue.get(timeout=45).strip().decode()
                assert value == expected, (value, expected)
                reader.join(timeout=5)
                return process
            except BaseException:
                process.stdin.close()
                process.wait(timeout=30)
                reader.join(timeout=5)
                process.stdout.close()
                raise

        def finish_normal(process, expected=0):
            if expected == 0:
                process.stdin.write(b"s")
                process.stdin.flush()
            process.stdin.close()
            assert process.wait(timeout=45) == expected
            process.stdout.close()

        def invoke(command, payload, operation=None):
            return ipc_request(registry.root, new_request(command, payload, operation_id=operation or str(uuid.uuid4())), timeout=135)

        def opening():
            binding = dict(token, writerMode="offline-pg", storageContractVersion=2, sessionId=str(uuid.uuid4()))
            payload = dict(binding, intent="edit", pid=who["pid"], startMillis=who["startMillis"], cwd=who["cwd"])
            return binding, payload

        # ready前: P予約/GRANT後、本人生成前に通常ゲーム入口が先取りする。
        outside = []
        child = control._child
        def preempt(meta, deadline, **kwargs):
            outside.append(normal("OPENED"))
            return child(meta, deadline, **kwargs)
        binding, payload = opening()
        with patch.object(control, "_child", side_effect=preempt):
            rejected = invoke("writer-open", payload)
        assert not rejected["ok"] and rejected["error"]["code"] == "HOST_OPEN_REJECTED", rejected
        assert sql("SELECT NOT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
        with registry.transaction(read_only=True) as connection:
            record = control._get(connection, binding["sessionId"])
        assert record["creation"] and record["gateState"] == "CLOSED"
        finish_normal(outside.pop())

        # 実GRANT中の失効ではHを生成せず、同じ元予約でREVOKEする。
        binding, payload = opening()
        connect_sql = backend.runtime_connect
        clock = registry.clock
        def expire_grant(request, enabled, **kwargs):
            result = connect_sql(request, enabled, **kwargs)
            if enabled:
                with registry.transaction(read_only=True) as connection:
                    expires = registry._instance(connection, token["instanceId"])["expires"]
                registry.clock = lambda: expires + 1
            return result
        try:
            with patch.object(backend, "runtime_connect", side_effect=expire_grant), \
                    patch.object(control, "_child", wraps=control._child) as spawn:
                expired = invoke("writer-open", payload)
            assert not expired["ok"] and expired["error"]["code"] == "LEASE_EXPIRED", expired
            spawn.assert_not_called()
            assert sql("SELECT NOT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
            with registry.transaction(read_only=True) as connection:
                assert registry._instance(connection, token["instanceId"])["writers"] == 0
                record = control._get(connection, binding["sessionId"])
            assert record["failure"] == "LEASE_EXPIRED" and record["creation"] is None and record["gateState"] == "CLOSED"
        finally:
            registry.clock = clock

        # 生成直前の照合中に期限を跨いでも、native本人を作らない。
        binding, payload = opening()
        start = PostgresWriterProcess.start
        created_pids = []
        def delayed_start(self, deadline, *, lookup=False, before_create=None):
            clocks = []
            def verify():
                before_create()
                clock = patch("dev_server.postgresql_writer_process.time.monotonic", return_value=deadline + 1)
                clock.start()
                clocks.append(clock)
            try:
                return start(self, deadline, lookup=lookup, before_create=verify)
            finally:
                for clock in reversed(clocks):
                    clock.stop()
                created_pids.append(self.process.pid)
                assert len(clocks) == 1
        with patch.object(PostgresWriterProcess, "start", delayed_start):
            late = invoke("writer-open", payload)
        assert not late["ok"] and late["error"]["code"] == "UNKNOWN", late
        assert created_pids == [None], created_pids
        assert sql("SELECT NOT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
        with registry.transaction(read_only=True) as connection:
            assert registry._instance(connection, token["instanceId"])["writers"] == 0

        binding, payload = opening()
        opened = invoke("writer-open", payload)
        assert opened["ok"], opened
        point = json.loads(opened["result"]["hostResponseJson"])
        with registry.transaction(read_only=True) as connection:
            original_h = control._get(connection, binding["sessionId"])["writerProcess"]
        finish_normal(normal("REJECTED"), 2)

        def reject_direct_writes(*, before_effect=True):
            before = sql("SELECT count(*)||':'||coalesce(sum(revision),0) FROM shop_stocks;", "allocation_new")
            for request in (dict(action="write", path="shop_data/fixture/apple.yml", text="changed"),
                            dict(action="write", path="item_data/new.yml", text="changed"),
                            dict(action="move", path="item_data", destination="shop_data/other"),
                            dict(action="delete", path="shop_data/fixture/apple.yml"),
                            dict(action="mkdir", path="shop_data/new"),
                            dict(action="api", message={}), dict(action="database", message={}),
                            dict(action="read", path="shop_data/fixture/apple.yml")):
                result = invoke("writer-io", dict(binding, request=request))
                assert not result["ok"], result
                if before_effect:
                    assert result["error"]["rejectedBeforeEffect"], result
            assert before == sql("SELECT count(*)||':'||coalesce(sum(revision),0) FROM shop_stocks;", "allocation_new")

        reject_direct_writes()
        # 同じHで二度保存し、Readでも正常点を変えない。
        latest = None
        baseline = None
        for kind in ("edit", "read", "edit"):
            operation = str(uuid.uuid4())
            prefix = "io.github.sushiericworkspace.sushiericdatamodel.database.host."
            if kind == "edit":
                stock = dict(type=prefix + "HostStockEdit.Unchanged") if baseline else dict(
                    type=prefix + "HostStockEdit.Register", quantity=7, revision=None)
                product = dict(type=prefix + "HostProductChange.Save", id="fixture.apple",
                    expectedHash=baseline["definitionSha256"] if baseline else None,
                    definition=dict(itemInternalId="missing-item", purchasePrice=11 if baseline else 10,
                                    salePrice=5, increaseStockOnSale=False, displayOrder=0), stock=stock)
                action = dict(type=prefix + "HostAdapterAction.Edit", products=[product], directories=[], scopes=[])
            else:
                action = dict(type=prefix + "HostAdapterAction.Products", ids=["fixture.apple"])
            request = dict(version=1, requestId=operation, worldUuid=settings["binding"]["worldUuid"], action=action, deadlineEpochMillis=None)
            body = canonical(request).decode()
            result = invoke("writer-io", dict(binding, request=dict(action="host", kind=kind, requestJson=body,
                expectedRunSha256=point["runSha256"], expectedStateRevision=point["stateRevision"])), operation)
            assert result["ok"], result
            point = json.loads(result["result"]["hostResponseJson"])
            assert point["status"] == ("SAVED" if kind == "edit" else "READ"), point
            if kind == "read":
                baseline = point["result"]["products"][0]
            if kind == "edit":
                latest = (operation, body)
        assert sql("SELECT quantity||':'||revision FROM shop_stocks WHERE product_id='fixture.apple';", "allocation_new") == (
            str(baseline["stock"]["quantity"]) + ":" + str(baseline["stock"]["revision"]))

        def host(action, kind="read"):
            nonlocal point, latest
            operation = str(uuid.uuid4())
            body = canonical(dict(version=1, requestId=operation, worldUuid=settings["binding"]["worldUuid"],
                                  action=action, deadlineEpochMillis=None)).decode()
            result = invoke("writer-io", dict(binding, request=dict(action="host", kind=kind, requestJson=body,
                expectedRunSha256=point["runSha256"], expectedStateRevision=point["stateRevision"])), operation)
            assert result["ok"], result
            point = json.loads(result["result"]["hostResponseJson"])
            assert point["status"] == ("SAVED" if kind == "edit" else "READ"), point
            if kind == "edit":
                latest = operation, body
            return point.get("result")

        product = host(dict(type=prefix + "HostAdapterAction.Products", ids=["fixture.apple"]))["products"][0]
        host(dict(type=prefix + "HostAdapterAction.Edit", products=[dict(type=prefix + "HostProductChange.Save",
            id="fixture.apple", expectedHash=product["definitionSha256"], definition=product["definition"],
            stock=dict(type=prefix + "HostStockEdit.Set", quantity=9, revision=product["stock"]["revision"]))]), "edit")
        product = host(dict(type=prefix + "HostAdapterAction.Products", ids=["fixture.apple"]))["products"][0]
        assert product["stock"]["quantity"] == 9
        host(dict(type=prefix + "HostAdapterAction.Edit", products=[dict(type=prefix + "HostProductChange.Move",
            sourceId="fixture.apple", targetId="fixture.pear", sourceHash=product["definitionSha256"],
            sourceRevision=product["stock"]["revision"], targetRevision=None)]), "edit")
        moved = host(dict(type=prefix + "HostAdapterAction.Products", ids=["fixture.pear"]))["products"][0]
        assert moved["stock"]["quantity"] == 9
        snapshot = host(dict(type=prefix + "HostAdapterAction.HistoryStart"))["snapshot"]
        assert "rows" in host(dict(type=prefix + "HostAdapterAction.HistoryPage", snapshot=snapshot))
        assert "names" in host(dict(type=prefix + "HostAdapterAction.HistoryNames", snapshot=snapshot))
        assert host(dict(type=prefix + "HostAdapterAction.DirectoryManifests", ids=["fixture"]))["scopes"]
        lookup = invoke("writer-io", dict(binding, request=dict(action="host-lookup", originalOperationId=latest[0], requestJson=latest[1])))
        assert lookup["ok"], lookup
        assert json.loads(lookup["result"]["lookupResponseJson"])["outcome"] == "COMPLETE"
        with registry.transaction(read_only=True) as connection:
            observed = control._get(connection, binding["sessionId"])
        assert observed["writerProcess"] == dict(original_h, closed=True)
        assert observed["processNonce"] != original_h["processNonce"]
        assert sql("SELECT NOT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
        attached = invoke("writer-open", dict(payload, intent="lookup", originalOperationId=latest[0]))
        assert attached["ok"], attached
        reject_direct_writes()

        # 解放後: 本人終端からREVOKEまでの窓に通常ゲーム入口が先取りする。
        binding, payload = opening()
        assert invoke("writer-open", payload)["ok"]
        connect = control._connect
        def after_unlock(meta, enabled, deadline):
            if not enabled:
                outside.append(normal("OPENED"))
            return connect(meta, enabled, deadline)
        with patch.object(control, "_connect", side_effect=after_unlock):
            closed = invoke("writer-close", dict(binding, drained=True, disconnected=True))
        assert closed["ok"], closed
        assert sql("SELECT NOT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
        finish_normal(outside.pop())

        # P監督の中断とHのEOF終端を分け、未回収行を新Registryの標準起動で回収する。
        binding, payload = opening()
        opened = invoke("writer-open", payload)
        assert opened["ok"], opened
        point = json.loads(opened["result"]["hostResponseJson"])
        product = host(dict(type=prefix + "HostAdapterAction.Products", ids=["fixture.pear"]))["products"][0]
        host(dict(type=prefix + "HostAdapterAction.Edit", products=[dict(type=prefix + "HostProductChange.Save",
            id="fixture.pear", expectedHash=product["definitionSha256"], definition=product["definition"],
            stock=dict(type=prefix + "HostStockEdit.Unchanged"))]), "edit")
        original = latest
        blocked = invoke("recover", dict(token, action="resume", targetOperationId=None, ttlSeconds=3600))
        assert not blocked["ok"] and blocked["error"]["code"] == "PROOF_REQUIRED", blocked
        abandoned = control.processes[binding["sessionId"]]
        class Interrupted(Exception):
            pass
        with patch.object(control, "refresh", side_effect=Interrupted("fixture P interruption")):
            server.join(timeout=10)
            assert not server.is_alive(), "旧P監督が終了していません"
        state["server"] = None
        abandoned.finish(time.monotonic() + 60)
        del control.processes[binding["sessionId"]]
        assert isinstance(errors.get(timeout=2), Interrupted)
        assert errors.empty()
        with registry.transaction(read_only=True) as connection:
            abandoned_row = dict(registry._instance(connection, token["instanceId"]))
            original_record = control._get(connection, binding["sessionId"])
        assert abandoned_row["state"] == "READY" and abandoned_row["writers"] == 1
        assert original_record["gateState"] == "OPEN" and not original_record["writerProcess"]["closed"]
        assert sql("SELECT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
        fresh = Registry(registry.root)
        fresh.runtime.configure_postgresql(token["instanceId"], backend, pg.game,
            capacity_approval=pg.capacity_approval, prepare_timeout_seconds=600)
        assert sql("SELECT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
        registry = fresh
        state["registry"] = registry
        errors = Queue()
        state["serverErrors"] = errors
        server = threading.Thread(target=serve)
        state["server"] = server
        server.start()
        ready_deadline = time.monotonic() + 10
        while True:
            if not errors.empty():
                raise errors.get()
            try:
                ready = ipc_request(registry.root, new_request("status", dict(instanceId=token["instanceId"])), timeout=2)
                assert ready["ok"], ready
                break
            except OSError:
                assert time.monotonic() < ready_deadline, "再起動PのIPC受付期限"
                time.sleep(0.1)
        assert sql("SELECT NOT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
        with registry.transaction(read_only=True) as connection:
            recovered_row = dict(registry._instance(connection, token["instanceId"]))
            recovered = registry.writer.postgresql._get(connection, binding["sessionId"])
        assert recovered_row["state"] == "RECOVERY_REQUIRED" and recovered_row["writers"] == 0
        assert recovered["gateState"] == "CLOSED" and recovered["writerProcess"]["closed"]
        assert recovered["writerProcess"]["creation"] == original_record["writerProcess"]["creation"]
        checked = invoke("writer-check", dict(binding, originalOperationId=original[0]))
        assert checked["ok"], checked
        attached = invoke("writer-open", dict(payload, intent="lookup", originalOperationId=original[0]))
        assert attached["ok"] and attached["result"]["context"]["access"] == "lookup", attached
        reject_direct_writes(before_effect=False)
        denied_list = invoke("writer-io", dict(binding, request=dict(action="list", path="shop_data")))
        assert not denied_list["ok"], denied_list
        lookup = invoke("writer-io", dict(binding, request=dict(action="host-lookup",
            originalOperationId=original[0], requestJson=original[1])))
        assert lookup["ok"], lookup
        assert json.loads(lookup["result"]["lookupResponseJson"])["outcome"] == "COMPLETE", lookup
        with registry.transaction(read_only=True) as connection:
            assert registry._instance(connection, token["instanceId"])["state"] == "RECOVERY_REQUIRED"
        assert invoke("writer-close", dict(binding, drained=True, disconnected=True))["ok"]
        resumed = invoke("recover", dict(token, action="resume", targetOperationId=None, ttlSeconds=3600))
        assert resumed["ok"] and resumed["result"]["recovered"], resumed
        with registry.transaction(read_only=True) as connection:
            restored = dict(registry._instance(connection, token["instanceId"]))
        assert restored["state"] == "READY" and restored["lease"] == token["leaseId"]
        assert restored["epoch"] == token["epoch"] and restored["generation"] == token["expectedGeneration"]
        assert sql("SELECT NOT has_database_privilege('allocation_game','allocation_new','CONNECT');") == "t"
        results["writerSession"] = dict(singleH=True, repeatedSave=True, readOnlyLookup=True,
            beforeReadyRejectedAndClosed=True, whileHeldGameRejected=True, afterUnlockGameAccepted=True,
            grantExpiryRejectedAndClosed=True, freshRegistryBootRecoveredBeforeAccept=True,
            expiredCreationGuardDidNotSpawn=True,
            liveHRecoverRejected=True, originalLookupAfterRestart=True, normalPgRecoverPreservesLease=True,
            competitionEntry="PostgresWriterHost.beginGame（Minecraft server本体の起動は対象外）")
        print("単一H連続保存・正式lookup・通常ゲームadmission競合3境界・実CONNECT閉門: 成功", flush=True)

    def accept(*values):
        try:
            return exercise(*values)
        finally:
            for process in state.get("outside", []):
                if not process.stdin.closed:
                    try:
                        if process.poll() is None:
                            process.stdin.write(b"s")
                            process.stdin.flush()
                    except OSError:
                        pass
                    process.stdin.close()
                process.wait(timeout=45)
                process.stdout.close()
            server = state.get("server")
            if server is not None:
                registry = state["registry"]
                try:
                    response = ipc_request(registry.root, new_request("shutdown", {}), timeout=10)
                    assert response["ok"], response
                finally:
                    server.join(timeout=20)
                    assert not server.is_alive(), "自己Pの終端を確認できません"
                    if not state["serverErrors"].empty():
                        raise state["serverErrors"].get()

    args.snapshot_media = True
    args.restore_adopt = args.media_restore = args.media_restore_normal = False
    # 専用fixture準備だけを再利用し、媒体受入の代わりにこのtaskの受入を実行する。
    with patch.object(base, "PostgresqlAllocation", Allocation), patch("dev_server.postgresql_snapshot_fixture.accept_snapshot", accept):
        base.run(args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "pg-archive", "pg-lock", "host-archive", "release-inputs", "java", "bundle"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--prepared-tools", type=Path)
    run(parser.parse_args())
