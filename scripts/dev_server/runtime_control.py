"""固定bundleの起動/停止。世代構築はGenerationControlで行う。"""
from contextlib import ExitStack, contextmanager, nullcontext
import errno
import json
import os
from pathlib import Path
import shutil
import stat
import time
import threading
import uuid

from .build_inputs import canonical, digest, regular_bytes
from .contracts import LAYOUT_ID
from .local_ipc import decode, make_private, plain_path, require_private
from .registry import RegistryError, fields, identifier, require, ttl
from .runtime_bundle import launch_command, verify_bundle, require_data_generation
from .runtime_ports import instance_endpoints, reserve, prebind, require_listeners, socket_keys
from . import runtime_process, runtime_rcon
from . import mod_control_wire
from .mod_control_startup import _admission, _change, _Startup

TOKEN = {"instanceId", "leaseId", "epoch", "expectedGeneration"}


def write_json(path: Path, value: dict, *, observe=None, retain=None) -> None:
    """新規記録だけを作る。observeは全I/O正常完了後に実write原文を受け取る。

    retainには実write前とI/O正常完了を同じfileと段階名で通知する。
    closedはwrite通知後、未closeの同じstreamからbufferのflushを含むcloseが正常復帰した場合に通知する。
    通知の例外でも作成済み証跡を上書き・再試行しない。既定の戻り値はNone。
    """
    plain_path(path)
    with ExitStack() as cleanup:
        if retain is None:
            handle = cleanup.enter_context(path.open("xb"))
        else:
            manager = path.open("x+b")
            close = manager.__exit__
            handle = manager.__enter__()
            written = False

            def closed(kind, error, trace):
                closing = written and not handle.closed
                result = close(kind, error, trace)
                if closing:
                    retain(handle, 'closed')
                return result

            cleanup.push(closed)
        data = canonical(value)
        if retain is not None:
            retain(handle, 'opened')
        handle.write(data)
        if retain is not None:
            retain(handle, 'written')
            written = True
        handle.flush()
        if retain is not None:
            retain(handle, 'flushed')
        os.fsync(handle.fileno())
        if retain is not None:
            retain(handle, 'synced')
    make_private(path)
    if observe is not None:
        observe(data)


def read_json(path: Path) -> dict:
    plain_path(path)
    require(path.is_file(), "PROOF_REQUIRED", "必要な管理記録がありません")
    return decode(path.read_bytes())


class RuntimeControl:
    """instance lock→短いtransactionで予約・確定し、外部I/Oは両方の外で行う。"""
    def __init__(self, registry, *, process_adapter=runtime_process):
        self.registry = registry
        self.process_adapter = process_adapter
        self.processes = {}
        self.game_processes = {}
        self.managed = None
        self.postgresql = {}
        self._control = None
        self._control_lock = threading.Lock()
        self._lock_deadline = threading.local()

    def configure_postgresql(self, instance, backend, game_profile, *, capacity_approval, prepare_timeout_seconds, allow_recovery=False):
        """Pの独立設定をメモリへ登録する。未完了Hの回収はsingleton起動後に行う。"""
        from .postgresql_runtime import PostgresqlRuntime
        identifier(instance, "instanceId")
        with self.registry.transaction(read_only=True) as connection:
            row = self.registry._instance(connection, instance)
            recovery = row["state"] in {"READY", "LEASED_STOPPED", "RECOVERY_REQUIRED"} and connection.execute(
                "SELECT 1 FROM runtime_operations WHERE instance=? AND command='offline-h-session' AND status!='COMPLETED'",
                (instance,)).fetchone() is not None
            stopped = row["state"] in {"FREE", "READY", "LEASED_STOPPED"} or (
                row["state"] == "RECOVERY_REQUIRED" and row["generation_bound"] and row["generation"] is not None)
            restore_recovery = (allow_recovery and row["state"] == "RECOVERY_REQUIRED"
                                and row["generation_bound"] and row["generation"] is not None
                                and row["pending"] in (0, 1) and not row["writers"] and not row["children"])
            require(recovery or restore_recovery or stopped and not row["pending"]
                    and not row["writers"] and not row["children"], "PROFILE_REQUIRED", "稼働中のPG設定を登録できません")
        require(instance not in self.postgresql,
                "PROFILE_REQUIRED", "PG設定を稼働中又は重複登録できません")
        self.postgresql[instance] = PostgresqlRuntime(self.registry, backend, game_profile, capacity_approval=capacity_approval,
                                                     prepare_timeout_seconds=prepare_timeout_seconds)


    def _managed_startup(self, token, *, transport, **inputs):
        """独立P入力のprivate受付。通常start/実承認供給元には未接続。"""
        with self._control_lock:
            if self._control is None:
                self._control = _Startup(self, transport)
            require(self._control.transport is transport, "CONTROL_BUSY", "保持transportを置換しません")
        return self._control.start(token, **inputs)

    def _managed_readback(self, token, *, deadline):
        """既認証sessionの同BOUND原文へ保存ACKだけを返す。起動完成・再OPENは行わない。"""
        require(self._control is not None, "CONTROL_PENDING", "保持した認証sessionがありません")
        return self._control.readback(token, deadline=deadline)

    def _reserve_managed_stop(self, payload, *, operation_id, revision):
        """専用runを短txで閉門/停止予約する。drain・保存・実停止を代行しない。"""
        identifier(operation_id, "operationId")
        fields(payload, TOKEN | {"timeoutSeconds"})
        ttl(payload["timeoutSeconds"])
        fingerprint = digest(canonical({"command": "stop", "payload": payload}))
        with self._transaction(payload["instanceId"]) as connection:
            row = dict(self.registry._instance(connection, payload["instanceId"]))
            self.registry._token(row, payload, allow_expired=True)
            gate = _admission(connection, row)
            require(gate["descriptor_hash"] is not None and gate["gate"] == "OPEN"
                    and row["state"] == "RUNNING" and not row["pending"],
                    "CONTROL_BLOCKED", "同じ専用runのOPEN受付だけを停止予約します")
            for table in ("operations", "runtime_operations", "reference_operations", "writer_operations", "snapshot_operations"):
                require(not connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation_id,)).fetchone(),
                        "OPERATION_CONFLICT", "停止要求は自動再実行しません")
            next_revision = _change(connection, row, revision, "BLOCKED")
            response = {"instanceId": row["id"], "runId": row["run_id"], "pending": True}
            connection.execute("INSERT INTO runtime_operations VALUES (?,?,?,?,?,?)",
                (operation_id, fingerprint, "stop", row["id"], "PENDING", json.dumps(response)))
            connection.execute("UPDATE instances SET state='STOPPING',pending=1,runtime_proof=NULL,clean_proof=NULL WHERE id=?", (row["id"],))
            connection.execute("INSERT INTO reservations VALUES (?,?,?,?,?)",
                (operation_id, "artifact:" + row["artifact"], row["id"], row["lease"], row["epoch"]))
        return next_revision

    def _paths(self, instance):
        root = self.registry.root / "instances" / instance
        plain_path(root)
        return root

    def _active(self, row):
        generation = self._active_generation(row)
        for path in generation.rglob("*"):
            plain_path(path)
        return generation

    def _active_generation(self, row):
        """常用照合は世代の正本とpath chainに限定し、無関係な保存treeを列挙しない。"""
        root = self._paths(row["id"])
        require_private(root / "active.json")
        active = read_json(root / "active.json")
        require(active == {"version": 1, "generationId": row["generation"], "artifactId": row["artifact"]},
                "RECOVERY_REQUIRED", "activeとRegistryが一致しません")
        generation = root / "generations" / row["generation"]
        require_private(generation, directory=True)
        require_private(generation / "generation.json")
        record = read_json(generation / "generation.json")
        from .contracts import POSTGRESQL_LAYOUT_ID
        require((record["version"], record["layoutId"]) in ((1, LAYOUT_ID), (2, POSTGRESQL_LAYOUT_ID))
                and record["generationId"] == row["generation"] and record["artifactId"] == row["artifact"],
                "RECOVERY_REQUIRED", "世代の完成記録が一致しません")
        self.registry.generation.check_active(row, record)
        staging = root / "staging"
        require(staging.is_dir(), "RECOVERY_REQUIRED", "世代作業領域が通常directoryではありません")
        require_private(staging, directory=True)
        return generation

    def _row(self, payload, *, allow_expired=False):
        with self.registry.transaction(read_only=True) as connection:
            row = dict(self.registry._instance(connection, payload["instanceId"]))
            self.registry._token(row, payload, allow_expired=allow_expired)
            return row

    def _space(self, required_bytes=0):
        used_bytes = 0
        plain_path(self.registry.root)
        roots = [self.registry.root]
        area = self.registry.root.with_name(self.registry.root.name + "-gametest-private")
        try:
            area.lstat()
        except FileNotFoundError:
            pass
        else:
            roots.append(self.registry.gametest._area())
        directories = roots.copy()
        while directories:
            directory = directories.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        if os.name != "nt" and path.name == "mod-control.sock":
                            continue
                        raise
                    if os.name != "nt" and path.name == "mod-control.sock":
                        if self.managed is not None and self.managed.owns_socket(path, info):
                            require(stat.S_ISSOCK(info.st_mode), "IPC_UNVERIFIED", "所有control socket実体がsocketではありません")
                            continue
                        if self._stale_control_socket(path, info, unlink=False):
                            continue
                    if os.name != "nt" and path == self.registry.root / "manager/supervisor.sock":
                        require_private(directory, directory=True)
                        require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
                                and stat.S_IMODE(info.st_mode) == 0o600,
                                "IPC_UNVERIFIED", "管理socketの実体・所有権が一致しません")
                        continue
                    if getattr(info, "st_file_attributes", 0) & 0x400 or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                        raise OSError("管理パスは通常ファイル・ディレクトリに限定します")
                    if stat.S_ISDIR(info.st_mode):
                        directories.append(path)
                    else:
                        used_bytes += info.st_size
        margin = self.registry.inventory["reserveBytes"]
        require(used_bytes + required_bytes + margin <= self.registry.inventory["quotaBytes"]
                and all(shutil.disk_usage(root).free >= required_bytes + margin for root in roots),
                "NO_SPACE", "runtime配備と起動余裕を確保できません。自動削除しません")

    def copy_space(self, size):
        """コピー中の物理空き減少を各書込前に検査する。削除で空きを作らない。"""
        require(shutil.disk_usage(self.registry.root).free >= size + self.registry.inventory["reserveBytes"],
                "NO_SPACE", "コピー中に物理空き容量が減少しました。旧データを保持します")

    @contextmanager
    def _lock_wait(self, deadline):
        previous = getattr(self._lock_deadline, "value", None)
        self._lock_deadline.value = deadline if previous is None else min(previous, deadline)
        try:
            yield
        finally:
            self._lock_deadline.value = previous

    @contextmanager
    def _transaction(self, instance, *, read_only=False):
        from .build_lock import BuildLockError
        from .supervisor import private_lock
        deadline = getattr(self._lock_deadline, "value", None)
        while True:
            lock = private_lock(self.registry.root / "manager/locks" / f"instance-{instance}.lock")
            try:
                lock.__enter__()
                break
            except BuildLockError as error:
                if deadline is None or not isinstance(error.__cause__, OSError) \
                        or error.__cause__.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                remaining = deadline - time.monotonic()
                require(remaining > 0, "CONTROL_LOCK", "instance lockの待機期限を超過しました")
                time.sleep(min(0.01, remaining))
        try:
            with self.registry.transaction(read_only=read_only) as connection:
                yield connection
        finally:
            lock.__exit__(None, None, None)

    @staticmethod
    def _binding(current, previous, *, run_id=None):
        require(all(current[key] == previous[key] for key in ("id", "lease", "epoch", "generation", "artifact"))
                and current["run_id"] == (previous["run_id"] if run_id is None else run_id),
                "STALE_OPERATION", "予約したlease・世代・runが変更されました")

    def _record(self, run, *, expected=None, verify=None):
        """verifyを指定した場合、同じwrite内で保存原文を渡して純比較する。"""
        record = json.dumps(run)
        transaction = (self.registry.transaction() if run.get("kind") == "gametest"
                       else self._transaction(run["instanceId"]))
        with transaction as connection:
            if verify is not None:
                verify(connection, record)
            if run.get("kind") != "gametest":
                current = self.registry._instance(connection, run["instanceId"])
                require(current["generation"] == run["generationId"] and current["artifact"] == run["artifactId"]
                        and current["pending"] and (expected is None or current["run_id"] == run["runId"]),
                        "STALE_OPERATION", "runを更新する世代・予約が変更されました")
            if expected is None:
                require(not connection.execute("SELECT 1 FROM runs WHERE id=?", (run["runId"],)).fetchone(),
                        "STALE_OPERATION", "既存runを置換しません")
                connection.execute("INSERT INTO runs VALUES (?,?,?,?)",
                                   (run["runId"], run["instanceId"], run["generationId"], record))
                if run.get("kind") != "gametest":
                    operation = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (run["startOperationId"],)).fetchone()
                    require(operation is not None and operation["instance"] == current["id"]
                            and operation["command"] == "start" and operation["status"] == "PENDING"
                            and operation["fingerprint"] == run["startRequestHash"],
                            "STALE_OPERATION", "Pの元起動予約が一致しません")
                    connection.execute("INSERT INTO run_admission VALUES (?,?,?,?,?,?,'CLOSED',0,NULL,?)",
                        (run["runId"], current["id"], current["lease"], current["epoch"], current["generation"], run["nonce"], run["startOperationId"]))
            else:
                changed = connection.execute("UPDATE runs SET record=? WHERE id=? AND instance=? AND generation=? AND record=?",
                                             (record, run["runId"], run["instanceId"], run["generationId"], expected))
                require(changed.rowcount == 1, "STALE_OPERATION", "runの読取元が変更されました")
            if verify is not None:
                verify(connection, record)
        return record

    def _load_run(self, row, *, with_record=False):
        with self.registry.transaction(read_only=True) as connection:
            value = connection.execute("SELECT record FROM runs WHERE id=?", (row["run_id"],)).fetchone()
            require(value is not None, "PROOF_REQUIRED", "起動記録がありません")
            return (json.loads(value[0]), value[0]) if with_record else json.loads(value[0])

    def _start_guard(self, connection, row):
        if row["id"] in self.postgresql:
            from .postgresql_release import verify_superseded_operations
            verify_superseded_operations(self.registry, connection, row)

    def execute(self, command, payload, *, operation_id, dry_run=False):
        identifier(operation_id, "operationId")
        require(command in {"start", "stop"}, "INVALID_INPUT", "runtime制御はstart/stopだけです")
        fields(payload, TOKEN | {"timeoutSeconds"})
        identifier(payload["instanceId"], "instanceId")
        ttl(payload["timeoutSeconds"])
        deadline = time.monotonic() + payload["timeoutSeconds"]
        wait = self._lock_wait(deadline) if command == "stop" and self.managed is not None else nullcontext()
        with wait:
            if not dry_run:
                self.refresh()
            fingerprint = digest(canonical({"command": command, "payload": payload}))
            replay = None
            with self._transaction(payload["instanceId"], read_only=True) as connection:
                for table in ("operations", "reference_operations", "writer_operations", "snapshot_operations"):
                    require(not connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation_id,)).fetchone(),
                            "OPERATION_CONFLICT", "operationIdが他の操作で使用されています")
                cached = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation_id,)).fetchone()
                if cached:
                    require(cached["fingerprint"] == fingerprint, "OPERATION_CONFLICT", "operationIdに異なる要求を指定できません")
                    row = self.registry._instance(connection, payload["instanceId"])
                    self.registry._token(row, payload, allow_expired=command == "stop")
                    require(cached["status"] == "COMPLETED", "RECOVERY_REQUIRED", "未確定の操作は自動再実行しません")
                    response = json.loads(cached["response"])
                    require(row["run_id"] == response["runId"] and row["state"] == ("RUNNING" if command == "start" else "LEASED_STOPPED"),
                            "STALE_OPERATION", "別runまたは停止後へ古い結果を適用できません")
                    replay = (dict(row), response)
            if replay:
                row, response = replay
                if command == "start":
                    self._active(row)
                    self._running(row)
                with self._transaction(row["id"], read_only=True) as connection:
                    current = self.registry._instance(connection, row["id"])
                    self.registry._token(current, payload, allow_expired=command == "stop")
                    self._binding(current, row)
                    require(current["state"] == row["state"] and not current["pending"], "STALE_OPERATION", "再提示中にrunが変更されました")
                if command == "start":
                    require(time.monotonic() < deadline, "START_TIMEOUT", "起動結果の再提示前に期限を超過しました")
                return dict(response, replayed=True, dryRun=dry_run)
            row = self._row(payload, allow_expired=command == "stop")
            joining_stop = command == "stop" and self.managed is not None and row["state"] == "STOPPING"
            require(row["generation_bound"] and row["generation"] is not None and (not row["pending"] or joining_stop),
                    "INVALID_STATE", "このleaseへ完成generationが結び付いていません")
            if command == "start":
                with self._transaction(row["id"], read_only=True) as connection:
                    self._start_guard(connection, row)
            generation = self._active(row)
            if command == "start":
                require(row["state"] in ("READY", "LEASED_STOPPED") and not row["writers"] and not row["children"],
                        "NOT_STOPPED", "停止・writer/child不在を確認できません")
                if row["run_id"]:
                    previous = self._load_run(row)
                    require(previous.get("jvmAndChildrenExited") and previous.get("runtimeSaveCompleted"),
                            "PROOF_REQUIRED", "前runの正常停止・保存終了を確認できません")
                    gone = (runtime_process.recorded_gone(previous["creation"], previous["identity"], previous["nonce"])
                            if row["id"] in self.postgresql else self.process_adapter.identity(previous["identity"]["pid"]) is None)
                    require(gone,
                            "PROCESS_MISMATCH", "前runのPIDが存在します。PID再利用も自動許可しません")
                manifest = verify_bundle(generation / "runtime")
                require_data_generation(manifest, row["generation"])
                require(self.managed is not None, "PROFILE_REQUIRED", "通常起動の独立承認入力がありません")
                self.managed.approved(row, generation)
                if row["id"] in self.postgresql:
                    self.postgresql[row["id"]].stopped(row, generation, deadline)
                self._space()
            else:
                require(row["state"] in ({"RUNNING", "STOPPING"} if self.managed is not None else {"RUNNING"}) and row["run_id"] in self.processes,
                        "NOT_RUNNING", "監督が所有するRUNNING runだけを停止します")
            endpoints = instance_endpoints(next(item for item in self.registry.inventory["instances"] if item["instanceId"] == row["id"]))
            if dry_run:
                if command == "stop":
                    self._running(row)
                else:
                    require(time.monotonic() < deadline, "START_TIMEOUT", "起動事前確認中に期限を超過しました")
                return {"dryRun": True, "wouldExecute": command, "instanceId": row["id"]}
            session = self.managed.sessions.get(row["id"]) if self.managed is not None else None
            if joining_stop and session is not None and session.get("direct_stop"):
                return self._join_direct_stop(row, payload, operation_id, fingerprint, session, deadline)
            join_direct = False
            with self._transaction(row["id"]) as connection:
                for table in ("operations", "reference_operations", "writer_operations", "snapshot_operations"):
                    require(not connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation_id,)).fetchone(),
                            "OPERATION_CONFLICT", "operationIdが他の操作で使用されています")
                current = self.registry._instance(connection, row["id"])
                self.registry._token(current, payload, allow_expired=command == "stop")
                self._binding(current, row)
                joining_current = command == "stop" and self.managed is not None and current["state"] == "STOPPING" and current["pending"]
                joining_current = joining_current or (command == "stop" and session is not None and session.get("direct_stop")
                    and current["run_id"] == session["run"] and current["state"] == "LEASED_STOPPED" and not current["pending"])
                require((current["state"] == row["state"] or joining_current) and (not current["pending"] or joining_current),
                        "BUSY", "枠の状態が変更されました")
                if command == "start":
                    self._start_guard(connection, current)
                pending_writers = connection.execute("SELECT id FROM writer_sessions WHERE instance=? AND pending!=0", (row["id"],)).fetchall()
                calls = connection.execute("SELECT w.session FROM reservations r LEFT JOIN writer_operations w ON w.id=r.operation WHERE r.instance=? AND r.reference LIKE 'writer-call:%'", (row["id"],)).fetchall()
                drainable = self.managed is not None and command == "stop" and all(
                    value[0] in self.registry.writer.database_proxies for value in [*pending_writers, *calls])
                require(drainable or not pending_writers,
                        "WRITER_PENDING", "writer保存の完了が不明なため停止・再起動を開始できません")
                require(drainable or not calls, "WRITER_PENDING", "writer callが実行中です")
                if command == "stop":
                    gate = _admission(connection, current)
                    if row["id"] in self.postgresql and connection.execute(
                            "SELECT 1 FROM runtime_operations WHERE instance=? AND command='stop' AND status='SUPERSEDED'", (row["id"],)).fetchone():
                        from .postgresql_release import verify_superseded_operations
                        superseded_ops = [dict(r) for r in connection.execute(
                            "SELECT * FROM runtime_operations WHERE instance=? AND (status='COMPLETED' OR (command='stop' AND status='SUPERSEDED')) ORDER BY id",
                            (row["id"],))]
                        verify_superseded_operations(self.registry, connection, current, superseded_ops)
                    parent = connection.execute("SELECT id FROM runtime_operations WHERE instance=? AND command='stop' AND status NOT IN ('COMPLETED','SUPERSEDED')", (row["id"],)).fetchone()
                    if session is not None and session.get("direct_stop"):
                        parent = connection.execute("SELECT id FROM runtime_operations WHERE id=? AND instance=? AND command='stop'", (session["stop_operation"], row["id"])).fetchone()
                    join_direct = bool(parent and session is not None and session.get("direct_stop")
                                       and parent[0] == session["stop_operation"] and current["run_id"] == session["run"])
                    require(parent is None or join_direct, "CONTROL_PENDING", "元stop要求を保持します")
                    if not join_direct and gate["gate"] != "BLOCKED":
                        _change(connection, current, gate["revision"], "BLOCKED")
                if not join_direct:
                    if command == "start":
                        require(time.monotonic() < deadline, "START_TIMEOUT", "起動予約前に期限を超過しました")
                    response = {"instanceId": row["id"], "pending": True}
                    connection.execute("INSERT INTO runtime_operations VALUES (?,?,?,?,?,?)",
                                       (operation_id, fingerprint, command, row["id"], "PENDING", json.dumps(response)))
                    connection.execute("UPDATE instances SET state=?,pending=1,runtime_proof=NULL,clean_proof=NULL WHERE id=?",
                                       ({"start": "STARTING", "stop": "STOPPING"}[command], row["id"]))
                    connection.execute("INSERT INTO audit(at,operation,command) VALUES (?,?,?)", (self.registry.clock(), operation_id, command))
                    connection.execute("INSERT INTO reservations VALUES (?,?,?,?,?)",
                                       (operation_id, "artifact:" + row["artifact"],
                                         row["id"], row["lease"], row["epoch"]))
            if join_direct:
                return self._join_direct_stop(row, payload, operation_id, fingerprint, session, deadline)
            committed = False
            try:
                if command == "start":
                    result = self._start(row, payload, generation, endpoints, operation_id, deadline)
                else:
                    result = self._stop(row, payload, generation, deadline)
                with self._transaction(row["id"]) as connection:
                    current = self.registry._instance(connection, row["id"])
                    self.registry._token(current, payload, allow_expired=command == "stop")
                    operation = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation_id,)).fetchone()
                    self._binding(current, row, run_id=result["runId"])
                    require(current["pending"] and current["state"] == {"start": "STARTING", "stop": "STOPPING"}[command]
                            and operation is not None and operation["fingerprint"] == fingerprint
                            and operation["instance"] == row["id"] and operation["command"] == command
                            and operation["status"] == "PENDING", "STALE_OPERATION", "同じ未完了操作ではありません")
                    if command == "start":
                        gate = _admission(connection, current)
                        if self.managed is not None:
                            self.managed.ready(current, connection)
                        else:
                            require(gate["descriptor_hash"] is None and gate["gate"] == "CLOSED",
                                    "CONTROL_BLOCKED", "専用startupの受付を通常proofで開けません")
                        require(time.monotonic() < deadline, "START_TIMEOUT", "起動結果の確定前に期限を超過しました")
                        _change(connection, current, gate["revision"], "OPEN")
                        connection.execute("UPDATE instances SET state='RUNNING',pending=0 WHERE id=?", (row["id"],))
                    else:
                        if session is not None and "control_operation" in session:
                            deadline = min(deadline, session["stop_deadline"])
                            evidence, pending = self.managed.save_evidence(connection, row["id"], session, deadline)
                            require(evidence == result["managedSave"] == pending.get("managedSave"),
                                    "STALE_OPERATION", "確定前に元保存原文の記録が変更されました")
                            require(time.monotonic() < deadline, "STOP_TIMEOUT", "stop結果の最終照合後に期限を超過しました")
                        connection.execute("UPDATE instances SET state='LEASED_STOPPED',pending=0,runtime_proof=? WHERE id=?",
                                           (json.dumps(result), row["id"]))
                    encoded = json.dumps(result)
                    if command == "start":
                        require(time.monotonic() < deadline, "START_TIMEOUT", "起動結果の記録前に期限を超過しました")
                    connection.execute("UPDATE runtime_operations SET status='COMPLETED',response=? WHERE id=?", (encoded, operation_id))
                    connection.execute("DELETE FROM reservations WHERE operation=?", (operation_id,))
                    if command == "stop":
                        connection.execute("DELETE FROM reservations WHERE reference=?", ("stop:" + operation_id,))
                committed = True
                if command == "start":
                    require(time.monotonic() < deadline, "START_TIMEOUT", "起動結果の返却前に期限を超過しました")
                if command == "stop" and self.managed is not None:
                    try:
                        if "managedSave" in result:
                            require(time.monotonic() < deadline, "STOP_TIMEOUT", "stop結果記録後に期限を超過しました")
                    finally:
                        self.managed.release(row["id"], result["runId"])
                if command == "stop" and "managedSave" in result:
                    require(time.monotonic() < deadline, "STOP_TIMEOUT", "stop返却前に期限を超過しました")
                return result
            except BaseException as error:
                if committed and (command == "start" or "managedSave" in result):
                    raise
                code = error.code if isinstance(error, RegistryError) else "RUNTIME_FAILED"
                with self._transaction(row["id"]) as connection:
                    current = self.registry._instance(connection, row["id"])
                    operation = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation_id,)).fetchone()
                    self._binding(current, row, run_id=row.get("reserved_run_id", row["run_id"]))
                    require(current["pending"] and operation is not None and operation["status"] in {"PENDING", "RECOVERY_REQUIRED"}
                            and operation["fingerprint"] == fingerprint and operation["instance"] == row["id"],
                            "STALE_OPERATION", "変更済みの操作を失敗へ上書きしません")
                    connection.execute("UPDATE instances SET state='RECOVERY_REQUIRED' WHERE id=?", (row["id"],))
                    gate = connection.execute("SELECT * FROM run_admission WHERE run=?", (current["run_id"],)).fetchone()
                    if gate is not None and gate["gate"] != "BLOCKED":
                        _change(connection, current, gate["revision"], "BLOCKED")
                    failure = {"error": code}
                    pending = json.loads(operation["response"])
                    if command == "stop" and "managedSave" in pending:
                        failure = dict(pending, error=code)
                    connection.execute("UPDATE runtime_operations SET status='RECOVERY_REQUIRED',response=? WHERE id=?",
                                       (json.dumps(failure), operation_id))
                if isinstance(error, RegistryError):
                    raise
                raise RegistryError(code, "runtime操作に失敗しました。保全し、自動kill/再送しません") from None

    def _proof(self, run, generation, *, stopped=False, stopping=False, proof=None, initializing=False, deadline=None):
        def checked(action, *args):
            require(deadline is None or time.monotonic() < deadline,
                    "START_TIMEOUT", "起動proofの次の実体確認前に期限を超過しました")
            return action(*args)

        proof = checked(read_json, Path(run["proofPath"])) if proof is None else proof
        require(proof.get("saveScope", "run") == "run", "PROOF_MISMATCH", "GameTestの終了証跡を永続データの正常保存へ流用できません")
        require(proof.get("schemaVersion") == 1 and proof.get("instanceId") == run["instanceId"]
                and proof.get("generationId") == run["generationId"] and proof.get("startNonce") == run["nonce"],
                "PROOF_MISMATCH", "Mod証跡のrun識別が一致しません")
        require(proof.get("requiresSupervisorProcessExit") is True and proof.get("requiresExternalWriterDrain") is True,
                "PROOF_MISMATCH", "Mod証跡の責務境界が一致しません")
        identity = proof["identity"]
        checked(plain_path, Path(identity["cwd"]))
        checked(plain_path, Path(identity["runtimeManifest"]))
        require(identity["pid"] == run["identity"]["pid"]
                and runtime_process.proof_start_millis(identity["processStartedAt"]) == run["identity"]["startMillis"]
                and checked(Path(identity["cwd"]).resolve) == checked(generation.resolve)
                and identity["artifactId"] == run["artifactId"]
                and identity["runtimeManifestSha256"] == run["manifestHash"]
                and checked(Path(identity["runtimeManifest"]).resolve) == checked((generation / "runtime/runtime.json").resolve),
                "PROOF_MISMATCH", "Mod証跡のプロセス・runtime識別が一致しません")
        if initializing:
            require(proof.get('phase') == 'INITIALIZING' and proof.get('startup') == {},
                    'PROOF_MISMATCH', '初期proofのphase又は空startupが一致しません')
            return proof
        from .snapshot_data import properties
        world = properties(checked((generation / "server.properties").read_bytes))["level-name"]
        expected_roots = {"world": generation / world, "config": generation / "config",
                          "modConfig": generation / "config/SushiEricServerMod"}
        roots = proof["startup"]["roots"]
        require(roots.keys() == expected_roots.keys(), "ROOT_MISMATCH", "保存root集合が一致しません")
        for key, path in expected_roots.items():
            checked(plain_path, Path(roots[key]))
            require(checked(Path(roots[key]).resolve) == checked(path.resolve), "ROOT_MISMATCH", "実保存rootが一致しません")
        startup = proof["startup"]
        require(startup["ready"] is True and startup["managementEnabled"] is True
                and startup["managementStarted"] is True and startup["unknownWriters"] == [],
                "START_REJECTED", "Modの起動・保存構成が拒否されました")
        if stopped:
            saved = proof["saves"]
            require(proof["phase"] == "STOPPED" and proof["modSaveCompleted"] is True
                    and proof["vanillaShutdownTailReached"] is True and saved["failures"] == []
                    and saved["pendingWriters"] == 0 and saved["drained"] is True and saved["success"] is True
                    and all(saved["results"].get(key) is True for key in
                            ("management-drain", "money-history", "shop-history", "shop-stocks", "player-data")),
                    "SAVE_FAILED", "Mod/バニラ保存またはwriter drainが完了していません")
        else:
            require(proof["phase"] in ({"STARTED", "STOPPING"} if stopping else {"STARTED"}),
                    "PROOF_MISMATCH", "起動完了phaseが一致しません")
        return proof

    def _start(self, row, payload, generation, endpoints, operation_id, deadline):
        nonce = uuid.uuid4().hex
        run_id = "run-" + nonce
        diagnostics = self._paths(row["id"]) / "diagnostics" / run_id
        diagnostics.mkdir(parents=True)
        make_private(diagnostics, directory=True)
        run = {"runId": run_id, "instanceId": row["id"], "generationId": row["generation"],
               "startOperationId": operation_id, "startRequestHash": digest(canonical({"command": "start", "payload": payload})),
               "artifactId": row["artifact"], "nonce": nonce, "identity": None,
               "proofPath": str(diagnostics / "proof.json"), "cwd": str(generation.resolve()),
               "manifestHash": digest((generation / "runtime/runtime.json").read_bytes()), "endpoints": endpoints,
               "stopRequested": False, "jvmAndChildrenExited": False, "runtimeSaveCompleted": False}
        require(time.monotonic() < deadline, "START_TIMEOUT", "起動記録前に期限を超過しました")
        expected = self._record(run)
        with self._transaction(row["id"]) as connection:
            current = self.registry._instance(connection, row["id"])
            self._binding(current, row)
            operation = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation_id,)).fetchone()
            require(current["pending"] and current["state"] == "STARTING" and operation is not None
                    and operation["status"] == "PENDING" and operation["instance"] == row["id"]
                    and operation["command"] == "start"
                    and operation["fingerprint"] == digest(canonical({"command": "start", "payload": payload})),
                    "STALE_OPERATION", "起動予約が変更されました")
            reserve(connection, row["id"], run_id, endpoints)
            connection.execute("UPDATE instances SET run_id=? WHERE id=?", (run_id, row["id"]))
        row["reserved_run_id"] = run_id
        with self._create(row, run, generation, diagnostics, endpoints, nonce, run_id, expected, deadline) as (session, process):
            self.managed.handshake({key: payload[key] for key in TOKEN}, run, session, deadline)
            require(time.monotonic() < deadline, "START_TIMEOUT", "起動ACK後に期限を超過しました")
            self.managed.listen(row["id"])
            while True:
                require(process.poll() is None, "START_FAILED", "起動途中でJVMが終了しました")
                runtime_process.require_identity(run["identity"], self.process_adapter.identity(process.pid))
                if Path(run["proofPath"]).exists():
                    phase = read_json(Path(run["proofPath"]))["phase"]
                    if phase != "INITIALIZING":
                        proof = self._proof(run, generation)
                        require_listeners(endpoints, proof["startup"]["listeners"], self.process_adapter.sockets(process.pid))
                        runtime_process.require_identity(run["identity"], self.process_adapter.identity(process.pid))
                        require(time.monotonic() < deadline, "START_TIMEOUT", "起動proof記録前に期限を超過しました")
                        write_json(diagnostics / "startup-proof.json", proof)
                        break
                require(time.monotonic() < deadline, "START_TIMEOUT", "起動期限を超過しました。自動killしません")
                time.sleep(0.1)
        require(time.monotonic() < deadline, "START_TIMEOUT", "起動proof返却前に期限を超過しました")
        return {"instanceId": row["id"], "generation": row["generation"], "runId": run_id, "running": True, "snapshotClean": False}

    @contextmanager
    def _create(self, row, run, generation, diagnostics, endpoints, nonce, run_id, expected, deadline,
                *, prepared=None, record=None):
        """同じrunのM生成資源を保持する。予約・再採番・handshake・正常終了扱いは行わない。"""
        session = self.managed.prepare(row, run, generation) if prepared is None else prepared[0]
        record = self._record if record is None else record
        adapter = self.process_adapter
        if prepared is not None:
            prepared[1]()
            pin, descriptor_raw, expected_command, files, environment_items, cwd = prepared[2]
            environment = dict(environment_items)
            require(str(generation) == cwd, 'PROOF_MISMATCH', '固定launchのcwdが一致しません')
        properties = {"instanceId": row["id"], "generationId": row["generation"], "startNonce": nonce,
                      "proofPath": run["proofPath"], "runtimeManifest": str(generation / "runtime/runtime.json")}
        properties.update({key: session["launch"][key] for key in ("controlDescriptor", "controlDescriptorSha256")})
        require(not any(os.environ.get(key) for key in ("JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "CLASSPATH")),
                "UNREPRODUCIBLE_ENVIRONMENT", "暗黙のJVM環境入力を使用できません")
        arguments = launch_command(generation / "runtime", "server", generation,
                                   jvm_properties=properties, managed_context=session["launch"])
        command = tuple(arguments)
        if prepared is not None:
            require(command == expected_command, 'PROOF_MISMATCH', '固定launchのcommandが一致しません')
        run["commandHash"] = runtime_process.command_hash(arguments)
        expected = record(run, expected=expected)
        origin = observed_identity = None

        def created():
            nonlocal expected, origin, observed_identity
            if prepared is not None:
                origin = (process.pid, process.group, getattr(process, 'handle', None),
                          getattr(process, 'job', None), getattr(process, 'process', None))
            run["creation"] = {"pid": process.pid, "stage": process.stage, "ownerGroup": process.group}
            write_json(diagnostics / "creation.json", run["creation"])
            expected = record(run, expected=expected)
            identity = self.process_adapter.identity(process.pid)
            if prepared is not None:
                observed_identity = identity, canonical(identity)
            run["identity"] = identity
            expected = record(run, expected=expected)
            write_json(diagnostics / "process.json", {"runId": run_id, "nonce": nonce, "identity": identity})
            require(identity is not None and Path(identity["cwd"]).resolve() == generation.resolve()
                    and Path(identity["executable"]).resolve() == Path(arguments[0]).resolve()
                    and identity["commandHash"] == run["commandHash"], "PROCESS_MISMATCH", "作成したプロセス識別が一致しません")

        # probesを閉じる瞬間のraceは、後段の実PID/socket・nonce照合で検出する。
        with prebind(endpoints):
            pass
        with (diagnostics / "console.log").open("xb") as log, ExitStack() as guards:
            pg = self.postgresql.get(row["id"])
            if pg is not None:
                guards.enter_context(pg.launch_guard(session))
            make_private(diagnostics / "console.log")
            process = self.process_adapter.OwnedProcess()
            self.processes[run_id] = process

            def before_create():
                require(time.monotonic() < deadline, "START_TIMEOUT", "OS生成直前に起動期限を超過しました")
                if prepared is not None:
                    auxiliary = Path(expected_command[1][1:]).parent
                    for name, raw in files:
                        require(regular_bytes(auxiliary / name, maximum=65532) == raw,
                                'PROOF_MISMATCH', '固定launchの補助file原文が変更されました')
                    pin.check(descriptor_raw)
                    prepared[1]()
                    require(self.process_adapter is adapter and self.processes.get(run_id) is process
                            and tuple(arguments) == command
                            and tuple(environment.items()) == environment_items
                            and runtime_process.command_hash(command) == run['commandHash'],
                            'PROCESS_MISMATCH', '生成commandが固定記録と一致しません')
                    require(time.monotonic() < deadline, 'START_TIMEOUT', '生成binding照合後に起動期限を超過しました')

            try:
                before_create()
                process.start(arguments, generation, log, nonce, created,
                              environment=session["observed"]["environment"] if prepared is None else environment,
                              before_create=before_create)
            finally:
                run["creation"] = {"pid": process.pid, "stage": process.stage, "ownerGroup": process.group}
                expected = record(run, expected=expected)
            if prepared is None:
                yield session, process
            else:
                before_create()
                names = ('pid', 'stage', 'group', 'handle', 'job', 'thread')
                values = tuple(getattr(process, name, None) for name in names)
                child = getattr(process, 'process', None)
                identity, creation = run['identity'], run['creation']
                raw = canonical(run)
                require(values[:3] == (identity['pid'], 'RUNNING', creation['ownerGroup'])
                        and creation == dict(pid=process.pid, stage=process.stage, ownerGroup=process.group)
                        and origin == (process.pid, process.group, getattr(process, 'handle', None),
                                       getattr(process, 'job', None), child)
                        and identity is observed_identity[0] and canonical(identity) == observed_identity[1]
                        and runtime_process.command_hash(command) == run['commandHash'],
                        'PROCESS_MISMATCH', '生成完了の元process識別とrun記録が一致しません')

                def check():
                    prepared[1](memory_only=True)
                    require(self.process_adapter is adapter and self.processes.get(run_id) is process
                            and getattr(process, 'process', None) is child
                            and tuple(getattr(process, name, None) for name in names) == values
                            and run['identity'] is identity and run['creation'] is creation
                            and canonical(run) == raw and tuple(arguments) == command
                            and tuple(environment.items()) == environment_items,
                            'PROCESS_MISMATCH', '生成済み元processとcommand/識別の保持bindingが変更されました')
                    require(time.monotonic() < deadline, 'START_TIMEOUT', '生成結果の最終比較後に期限を超過しました')

                check()
                yield session, process, check

    def _rcon_stop(self, run, generation, process, timeout, *, expected):
        def verify():
            runtime_process.require_identity(run["identity"], self.process_adapter.identity(process.pid))
            expected = run["endpoints"]["rcon"]
            require(socket_keys([expected]) <= socket_keys(self.process_adapter.sockets(process.pid)),
                    "LISTENER_MISMATCH", "自身のRCON待受を確認できません")
        verify()
        require_private(generation / "server.properties")
        entries = [line.split("=", 1)[1].strip() for line in (generation / "server.properties").read_text(encoding="utf-8").splitlines()
                   if line.startswith("rcon.password=")]
        require(len(entries) == 1 and entries[0], "RCON_FAILED", "RCON秘密を一意に取得できません")
        run["stopRequested"] = True
        expected = self._record(run, expected=expected)
        endpoint = run["endpoints"]["rcon"]
        runtime_rcon.stop(endpoint["address"], endpoint["port"], entries[0], timeout, verify=verify)
        run["stopAcknowledged"] = True
        expected = self._record(run, expected=expected)

        return expected

    def _remember_game_process(self, run, session):
        """認証済Mの元handleと生成snapshotを保持する。退出確定・Readyを表さない。"""
        process = self.processes[run["runId"]]
        fixed = {key: run[key] for key in ("runId", "instanceId", "generationId", "artifactId", "nonce", "identity", "creation")}
        owner = session["context"]["owner"]
        boot = owner["bootId"] if os.name == "nt" else str(uuid.UUID(owner["bootId"]))
        require(process.pid == fixed["creation"]["pid"] == fixed["identity"]["pid"] == owner["pid"]
                and process.group == fixed["creation"]["ownerGroup"] and process.group is not None
                and fixed["creation"]["stage"] == "RUNNING"
                and fixed["identity"]["startId"] == owner["startId"]
                and fixed["identity"]["bootId"] == boot,
                "PROCESS_MISMATCH", "認証済Mと元生成snapshotが一致しません")
        snapshot = canonical({"run": fixed, "owner": owner,
                              "descriptorSha256": digest(session["raw"])})
        with self._control_lock:
            require(run["runId"] not in self.game_processes, "STALE_RUN", "元Mの保持資源を差し替えません")
            held = process, snapshot
            self.game_processes[run["runId"]] = held
            return held

    def _game_process(self, run):
        """元runの保持Mと生成snapshotのcopyを返す。台帳/候補/Readyの認証は呼出元で行う。"""
        with self._control_lock:
            held = self.game_processes.get(run["runId"])
            require(held is not None, "PROCESS_UNVERIFIED", "元Mの生成handleを保持していません")
            process, raw = held
            snapshot = json.loads(raw)
            fixed = snapshot["run"]
            require(all(run.get(key) == value for key, value in fixed.items())
                    and process.pid == fixed["creation"]["pid"] == fixed["identity"]["pid"]
                    and process.group == fixed["creation"]["ownerGroup"],
                    "PROCESS_MISMATCH", "元Mの生成handleまたはsnapshotが変更されました")
            return process, snapshot


    def _wait_exit(self, run, process, timeout, *, expected, verify=None):
        with self._control_lock:
            retained = run["runId"] in self.game_processes
            require(retained or not any(held is process for held, _ in self.game_processes.values()),
                    "PROCESS_MISMATCH", "元Mのrun識別が変更されました")
        if retained:
            require(self._game_process(run)[0] is process, "PROCESS_MISMATCH", "別handleで元Mの終了を記録しません")
        deadline = time.monotonic() + timeout
        while True:
            running = process.poll() is None
            members = process.members()
            if verify is not None:
                verify(set(members) | ({process.pid} if running else set()))
            if not running and not members:
                break
            require(time.monotonic() < deadline, "STOP_TIMEOUT", "JVM/child終了期限を超過しました。自動killしません")
            time.sleep(0.1)
        run["exitCode"] = process.poll()
        if retained:
            require(self._game_process(run)[0] is process, "PROCESS_MISMATCH", "終了観測中に元Mの保持資源が変更されました")
        run["jvmAndChildrenExited"] = True
        run["exitedAt"] = self.registry.clock()
        try:
            process.close()
        except OSError:
            run["cleanupFailed"] = True
        expected = self._record(run, expected=expected)
        transaction = (self.registry.transaction() if run.get("kind") == "gametest"
                       else self._transaction(run["instanceId"]))
        with transaction as connection:
            connection.execute("DELETE FROM endpoint_reservations WHERE run=?", (run["runId"],))
        self.processes.pop(run["runId"], None)
        return expected


    def _stop(self, row, payload, generation, deadline=None):
        run, expected = self._load_run(row, with_record=True)
        process = self.processes[row["run_id"]]
        if self.managed is None or process.poll() is None:
            runtime_process.require_identity(run["identity"], self.process_adapter.identity(process.pid))
        if self.managed is not None:
            session = self.managed.sessions[row["id"]]
            if deadline is None:
                deadline = time.monotonic() + payload["timeoutSeconds"]
            deadline = min(deadline, session.get("stop_deadline", deadline))
            require(time.monotonic() < deadline, "STOP_TIMEOUT", "stop待機前に期限を超過しました")
            self.managed.drain(row["id"], session, deadline)
            require(session["error"] is None, "CONTROL_UNKNOWN", "元停止制御が不明です")
            deadline = min(deadline, session.get("stop_deadline", deadline))
            require(time.monotonic() < deadline, "STOP_TIMEOUT", "stop drain後に期限を超過しました")
            if not session["stop"].is_set():
                expected = self._rcon_stop(run, generation, process, max(0.001, deadline - time.monotonic()), expected=expected)
            completed = session["done"].wait(max(0, deadline - time.monotonic()))
            require(session["error"] is None, "CONTROL_UNKNOWN", "元停止制御が不明です")
            deadline = min(deadline, session.get("stop_deadline", deadline))
            require(time.monotonic() < deadline, "STOP_TIMEOUT", "stop保存待機中に期限を超過しました")
            require(completed, "CONTROL_UNKNOWN", "MのRequested/COMPLETION/closeが未完了です")
            remaining = max(0.001, deadline - time.monotonic())
        else:
            expected = self._rcon_stop(run, generation, process, payload["timeoutSeconds"], expected=expected)
            remaining = payload["timeoutSeconds"]
        expected = self._wait_exit(run, process, remaining, expected=expected)
        require(run["exitCode"] == 0, "SAVE_FAILED", "JVMが正常終了していません")
        proof = self._proof(run, generation, stopped=True)
        if row["id"] in self.postgresql:
            require(proof["saves"]["results"].get("world-database") is True,
                    "SAVE_FAILED", "PGの正常保存が完了していません")
            from . import mod_control_wire as wire
            message = wire.decode_frame_v3(session["save_request"])
            requested = wire._inner(message["payload"], "requestJson", "requestSha256")["request"]
            self.postgresql[row["id"]].finish_stop(row, generation, deadline, requested)
        run["runtimeSaveCompleted"] = True
        run["proofHash"] = digest(Path(run["proofPath"]).read_bytes())
        expected = self._record(run, expected=expected)
        result = {"instanceId": row["id"], "generation": row["generation"], "runId": run["runId"],
                  "nonce": run["nonce"], "runtimeStopped": True, "modSaveCompleted": True,
                   "stopRequested": run["stopRequested"], "stopAcknowledged": run.get("stopAcknowledged", False), "exitCode": run["exitCode"],
                  "jvmAndChildrenExited": True, "externalWritersVerified": False, "snapshotClean": False,
                  "proofHash": run["proofHash"]}
        if self.managed is not None and "control_operation" in session:
            result.update(stopOperationId=session["stop_operation"], controlOperationId=session["control_operation"],
                          managedSave=dict(session["save_evidence"]))
        write_json(Path(run["proofPath"]).parent / "runtime-stop.json", result)
        return result

    def _direct_stop(self, instance, session):
        """外部停止も元runへ予約し、保存proofと実exit後にだけ停止確定する。"""
        deadline = session["stop_deadline"] if "control_operation" in session else time.monotonic() + 30
        operation_id = session.get("stop_operation", "direct-stop-" + uuid.uuid4().hex)
        with self._transaction(instance) as connection:
            row = dict(self.registry._instance(connection, instance))
            if row["run_id"] == session["run"] and row["state"] == "LEASED_STOPPED" and not row["pending"]:
                return
            if "stop_operation" in session and not session["direct_stop"]:
                return
            if connection.execute("SELECT 1 FROM runtime_operations WHERE instance=? AND command='stop' AND status='PENDING' AND id!=?", (instance, operation_id)).fetchone() and not session.get("direct_stop"):
                return
            require(time.monotonic() < deadline, "STOP_TIMEOUT", "元stopの期限を超過しました")
            require(row["run_id"] == session["run"] and row["state"] == "STOPPING" and row["pending"],
                    "STALE_RUN", "直接停止した元runではありません")
            if "stop_operation" not in session:
                connection.execute("INSERT INTO runtime_operations VALUES (?,?, 'stop',?,'PENDING','{}')",
                                   (operation_id, digest(session["raw"]), instance))
        generation = self._active_generation(row)
        # RCON再送を避け、受信済みSTOP_BLOCKと同Requestedだけから保存終端を照合する。
        result = self._stop(row, dict(session["token"], timeoutSeconds=max(0.001, deadline - time.monotonic())), generation, deadline)
        deadline = min(deadline, session.get("stop_deadline", deadline))
        with self._transaction(instance) as connection:
            current = self.registry._instance(connection, instance)
            self._binding(current, row)
            if "control_operation" in session:
                evidence, pending = self.managed.save_evidence(connection, instance, session, deadline)
                require(evidence == result["managedSave"] == pending.get("managedSave"),
                        "STALE_OPERATION", "直接stopの保存原文記録が変更されました")
                require(time.monotonic() < deadline, "STOP_TIMEOUT", "直接stopの最終照合後に期限を超過しました")
            waiters = connection.execute("""SELECT r.*,o.instance AS operation_instance,o.command,o.status,o.response
                FROM reservations r LEFT JOIN runtime_operations o ON o.id=r.operation
                WHERE r.instance=? AND r.reference=? AND r.operation!=?""",
                (instance, "stop:" + operation_id, session.get("control_operation"))).fetchall()
            for waiter in waiters:
                require(waiter["lease"] == row["lease"] and waiter["epoch"] == row["epoch"]
                        and waiter["operation_instance"] == instance and waiter["command"] == "stop"
                        and waiter["status"] == "PENDING" and json.loads(waiter["response"]) == {
                            "runId": session["run"], "stopOperationId": operation_id},
                        "STALE_OPERATION", "合流予約と元stopのbindingが一致しません")
            require(time.monotonic() < deadline, "STOP_TIMEOUT", "合流予約の最終照合後に期限を超過しました")
            connection.execute("UPDATE instances SET state='LEASED_STOPPED',pending=0,runtime_proof=? WHERE id=?", (json.dumps(result), instance))
            for waiter in waiters:
                connection.execute("UPDATE runtime_operations SET status='COMPLETED',response=? WHERE id=?",
                                   (json.dumps(result), waiter["operation"]))
                connection.execute("DELETE FROM reservations WHERE operation=? AND reference=?",
                                   (waiter["operation"], "stop:" + operation_id))
            connection.execute("UPDATE runtime_operations SET status='COMPLETED',response=? WHERE id=?", (json.dumps(result), operation_id))
            connection.execute("DELETE FROM reservations WHERE reference=? AND operation=?",
                               ("stop:" + operation_id, session.get("control_operation")))
        try:
            if "managedSave" in result:
                require(time.monotonic() < deadline, "STOP_TIMEOUT", "直接stop結果記録後に期限を超過しました")
        finally:
            self.managed.release(instance, session["run"])
        if "managedSave" in result:
            require(time.monotonic() < deadline, "STOP_TIMEOUT", "直接stop返却前に期限を超過しました")

    def _join_direct_stop(self, row, payload, operation_id, fingerprint, session, deadline=None):
        """元stopの確定で待機予約を終端し、同じ結果だけを期限内に返す。"""
        if deadline is None:
            deadline = time.monotonic() + payload["timeoutSeconds"]
        deadline = min(deadline, session.get("stop_deadline", deadline))
        require(time.monotonic() < deadline, "STOP_TIMEOUT", "合流受付前に期限を超過しました")
        parent = session["stop_operation"]
        pending = {"runId": row["run_id"], "stopOperationId": parent}
        with self._lock_wait(deadline):
            with self._transaction(row["id"]) as connection:
                current = self.registry._instance(connection, row["id"])
                self.registry._token(current, payload, allow_expired=True)
                self._binding(current, row)
                require(current["state"] in {"STOPPING", "LEASED_STOPPED"}, "STALE_RUN", "直接停止の元runではありません")
                for table in ("operations", "runtime_operations", "reference_operations", "writer_operations", "snapshot_operations"):
                    require(not connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation_id,)).fetchone(),
                            "OPERATION_CONFLICT", "operationIdが他の操作に使用されています")
                saved = connection.execute("SELECT * FROM runtime_operations WHERE id=? AND instance=? AND command='stop'",
                                           (parent, row["id"])).fetchone()
                require(saved is not None and saved["status"] in {"PENDING", "COMPLETED"},
                        "CONTROL_UNKNOWN", "元停止予約がありません")
                completed = saved["status"] == "COMPLETED"
                if completed:
                    result = json.loads(saved["response"])
                    require(current["state"] == "LEASED_STOPPED"
                            and not current["pending"]
                            and result.get("runId") == session["run"] and result.get("stopOperationId") == parent
                            and current["runtime_proof"] is not None and json.loads(current["runtime_proof"]) == result,
                            "CONTROL_UNKNOWN", "元停止の確定証拠が一致しません")
                else:
                    require(current["state"] == "STOPPING" and current["pending"],
                            "CONTROL_UNKNOWN", "元停止が未確定です")
                require(time.monotonic() < deadline, "STOP_TIMEOUT", "合流予約前に期限を超過しました")
                connection.execute("INSERT INTO runtime_operations VALUES (?,?, 'stop',?,?,?)",
                    (operation_id, fingerprint, row["id"], "COMPLETED" if completed else "PENDING",
                     saved["response"] if completed else json.dumps(pending)))
                if not completed:
                    connection.execute("INSERT INTO reservations VALUES (?,?,?,?,?)",
                        (operation_id, "stop:" + parent, row["id"], row["lease"], row["epoch"]))
            while True:
                result = None
                with self._transaction(row["id"], read_only=True) as connection:
                    current = self.registry._instance(connection, row["id"])
                    self.registry._token(current, payload, allow_expired=True)
                    self._binding(current, row)
                    saved = connection.execute("SELECT * FROM runtime_operations WHERE id=? AND instance=? AND command='stop'", (parent, row["id"])).fetchone()
                    waiter = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation_id,)).fetchone()
                    require(saved is not None and waiter is not None and waiter["instance"] == row["id"]
                            and waiter["command"] == "stop" and waiter["fingerprint"] == fingerprint,
                            "STALE_OPERATION", "元停止または合流要求が変更されました")
                    if saved["status"] == "COMPLETED":
                        require(current["state"] == "LEASED_STOPPED", "CONTROL_UNKNOWN", "元停止が未確定です")
                        result = json.loads(saved["response"])
                        require(result.get("runId") == session["run"] and result.get("stopOperationId") == parent
                                and current["runtime_proof"] is not None and json.loads(current["runtime_proof"]) == result and waiter["status"] == "COMPLETED"
                                and waiter["response"] == saved["response"]
                                and not connection.execute("SELECT 1 FROM reservations WHERE operation=?", (operation_id,)).fetchone(),
                                "STALE_OPERATION", "元stopと合流の確定結果が一致しません")
                        require(not current["pending"], "CONTROL_UNKNOWN", "元停止が未確定です")
                        require(time.monotonic() < deadline, "STOP_TIMEOUT", "合流結果の最終照合後に期限を超過しました")
                    else:
                        require(saved["status"] == "PENDING" and current["state"] == "STOPPING" and current["pending"]
                                and waiter["status"] == "PENDING" and json.loads(waiter["response"]) == pending,
                                "CONTROL_UNKNOWN", "元停止または合流が不明です")
                require(time.monotonic() < deadline, "STOP_TIMEOUT", "合流結果記録後に期限を超過しました")
                if result is not None:
                    break
                time.sleep(0.01)
        require(time.monotonic() < deadline, "STOP_TIMEOUT", "合流返却前に期限を超過しました")
        return result

    def _running(self, row, *, closing=False, observe_stop=False):
        run = self._load_run(row)
        process = self.processes.get(row["run_id"])
        require(process is not None and process.poll() is None, "PROCESS_MISMATCH", "JVMが監督下で稼働していません")
        runtime_process.require_identity(run["identity"], self.process_adapter.identity(process.pid))
        generation = self._active_generation(row)
        stopping = closing and self.managed is not None and row["state"] == "STOPPING"
        if stopping:
            with self._transaction(row["id"], read_only=True) as connection:
                current = self.registry._instance(connection, row["id"])
                self._binding(current, row)
                require(current["state"] == "STOPPING" and current["pending"]
                        and _admission(connection, current)["gate"] == "BLOCKED",
                        "CONTROL_BLOCKED", "元runの停止予約が必要です")
        proof = self._proof(run, generation, stopping=stopping or (observe_stop and self.managed is not None))
        if observe_stop and proof["phase"] == "STOPPING":
            session = self.managed.sessions.get(row["id"])
            startup = self.managed.startup.sessions.get(row["id"])
            require(session is not None and startup is not None and startup.get("acknowledged")
                    and session["context"]["owner"]["pid"] == process.pid
                    and session["context"]["owner"]["startId"] == run["identity"]["startId"],
                    "STALE_RUN", "同じ所有Mの停止制御sessionが必要です")
            self.managed.reserve_stop(row["id"], session)
            session["stop"].set()
            return
        endpoints = {"management": run["endpoints"]["management"]} if stopping else run["endpoints"]
        listeners = proof["startup"]["listeners"]
        actual = self.process_adapter.sockets(process.pid)
        if stopping:
            require(socket_keys(actual) <= socket_keys(list(run["endpoints"].values())),
                    "LISTENER_MISMATCH", "停止中に未知の待受があります")
            listeners = [item for item in listeners if item["service"] == "management"]
            actual = [item for item in actual if socket_keys([item]) == socket_keys(list(endpoints.values()))]
        require_listeners(endpoints, listeners, actual)

    def _stale_control_socket(self, path: Path, info, *, unlink: bool = False) -> bool:
        """終端確認済みの自己所有旧runソケットだけを検証し、要求時のみunlinkする。"""
        if os.name == "nt":
            return False
        if path.name != "mod-control.sock" or path.parent.parent != self.registry.root / "manager" / "control":
            return False
        run_id = path.parent.name
        try:
            identifier(run_id, "runId")
        except RegistryError:
            return False
        if self.managed is not None:
            with self.managed.lock:
                if any(session.get("run") == run_id for session in self.managed.sessions.values()):
                    return False
        if run_id in self.processes or run_id in self.game_processes:
            return False
        with self.registry.transaction(read_only=True) as connection:
            run_row = connection.execute("SELECT instance, generation, record FROM runs WHERE id=?", (run_id,)).fetchone()
            if run_row is None:
                return False
            admission = connection.execute("SELECT * FROM run_admission WHERE run=?", (run_id,)).fetchone()
            run = json.loads(run_row["record"])
            if run.get("kind") == "gametest":
                return False
            op_row = None
            if admission is not None:
                op_row = connection.execute(
                    "SELECT status FROM runtime_operations WHERE id=?", (admission["start_operation"],)).fetchone()
        require(admission is not None
                and run_row["instance"] == run["instanceId"] == admission["instance"]
                and run_row["generation"] == run["generationId"] == admission["generation"]
                and admission["nonce"] == run["nonce"]
                and admission["start_operation"] == run["startOperationId"],
                "IPC_UNVERIFIED", "旧run受付正本が一致しません")
        uid = os.getuid()
        with ExitStack() as stack:
            try:
                fd = os.open(self.registry.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, fd)
                st = os.fstat(fd)
                require(stat.S_ISDIR(st.st_mode) and st.st_uid == uid and stat.S_IMODE(st.st_mode) == 0o700,
                        "IPC_UNVERIFIED", "管理rootの権限が一致しません")
                for name in ("manager", "control", run_id):
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    stack.callback(os.close, fd)
                    st = os.fstat(fd)
                    require(stat.S_ISDIR(st.st_mode) and st.st_uid == uid and stat.S_IMODE(st.st_mode) == 0o700,
                            "IPC_UNVERIFIED", "control親directoryの権限が一致しません")
                leaf_fd = fd
                try:
                    sock_info = os.stat("mod-control.sock", dir_fd=leaf_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return True
                require(stat.S_ISSOCK(info.st_mode) and stat.S_ISSOCK(sock_info.st_mode)
                        and sock_info.st_uid == uid and stat.S_IMODE(sock_info.st_mode) == 0o600
                        and (sock_info.st_dev, sock_info.st_ino) == (info.st_dev, info.st_ino),
                        "IPC_UNVERIFIED", "旧control socketの実体・所有権が一致しません")
                desc_fd = os.open("mod-control.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=leaf_fd)
                stack.callback(os.close, desc_fd)
                desc_before = os.fstat(desc_fd)
                require(stat.S_ISREG(desc_before.st_mode) and desc_before.st_nlink == 1
                        and desc_before.st_uid == uid and stat.S_IMODE(desc_before.st_mode) == 0o600
                        and 0 < desc_before.st_size <= mod_control_wire.MAX_FRAME - 4,
                        "IPC_UNVERIFIED", "旧mod-control.jsonの実体・所有権が一致しません")
                raw = bytearray()
                while len(raw) <= desc_before.st_size:
                    chunk = os.read(desc_fd, desc_before.st_size + 1 - len(raw))
                    if not chunk:
                        break
                    raw.extend(chunk)
                desc_after = os.fstat(desc_fd)
            except OSError as error:
                raise RegistryError("IPC_UNVERIFIED", "旧control資源の実体・親階層を検証できません") from error
            require(len(raw) == desc_before.st_size
                    and (desc_before.st_dev, desc_before.st_ino, desc_before.st_size,
                         desc_before.st_uid, desc_before.st_mode, desc_before.st_nlink)
                    == (desc_after.st_dev, desc_after.st_ino, desc_after.st_size,
                        desc_after.st_uid, desc_after.st_mode, desc_after.st_nlink),
                    "IPC_UNVERIFIED", "旧mod-control.jsonが読取中に変化しました")
            raw_bytes = bytes(raw)
            if admission["descriptor_hash"] is not None:
                require(digest(raw_bytes) == admission["descriptor_hash"],
                        "IPC_UNVERIFIED", "旧mod-control.jsonのhashが正本と一致しません")
            try:
                descriptor = decode(raw_bytes)
                mod_control_wire._identity(descriptor.get("controller"))
            except (ValueError, UnicodeDecodeError) as error:
                raise RegistryError("IPC_UNVERIFIED", "旧mod-control.jsonの形式が不正です") from error
            require(
                descriptor.get("purpose") == "mod-control"
                and descriptor.get("managementRoot") == str(self.registry.root)
                and descriptor.get("runtimeRunId") == run_id
                and descriptor.get("instanceId") == run["instanceId"]
                and descriptor.get("leaseId") == admission["lease"]
                and type(descriptor.get("epoch")) is int and descriptor["epoch"] == admission["epoch"]
                and descriptor.get("generationId") == run["generationId"]
                and descriptor.get("startNonce") == run["nonce"]
                and descriptor.get("artifactId") == run["artifactId"]
                and descriptor.get("runtimeManifestHash") == run["manifestHash"]
                and descriptor.get("endpoint") == {"transport": "macos-unix", "address": str(path)},
                "IPC_UNVERIFIED", "旧mod-control.jsonの束縛値が正本と一致しません")
            creation = run.get("creation")
            not_created = (
                creation is None
                or (creation.get("pid") is None and creation.get("stage") == "NOT_CREATED"
                    and creation.get("ownerGroup") is None)
            )
            if not not_created:
                if not self.process_adapter.recorded_gone(creation, run.get("identity"), run["nonce"]):
                    return False
            else:
                controller = descriptor["controller"]
                if controller["bootId"].lower() != self.process_adapter.boot_id().lower():
                    controller_gone = True
                else:
                    actual_ctrl = self.process_adapter.identity(controller["pid"])
                    controller_gone = (
                        actual_ctrl is None
                        or actual_ctrl.get("startId") != controller["startId"]
                        or str(actual_ctrl.get("bootId", "")).lower() != controller["bootId"].lower()
                    )
                if not (admission["gate"] == "BLOCKED"
                        or (op_row is not None and op_row["status"] in {"RECOVERY_REQUIRED", "SUPERSEDED"})
                        or controller_gone):
                    return False
            if unlink:
                try:
                    again = os.stat("mod-control.sock", dir_fd=leaf_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return True
                except OSError as error:
                    raise RegistryError("IPC_UNVERIFIED", "削除直前に旧control socketを再検証できません") from error
                require(stat.S_ISSOCK(again.st_mode) and again.st_uid == uid
                        and stat.S_IMODE(again.st_mode) == 0o600
                        and (again.st_dev, again.st_ino) == (info.st_dev, info.st_ino),
                        "IPC_UNVERIFIED", "削除直前に旧control socket実体が変化しました")
                try:
                    os.unlink("mod-control.sock", dir_fd=leaf_fd)
                except FileNotFoundError:
                    pass
                os.fsync(leaf_fd)
        return True

    def reap_control_sockets(self) -> None:
        """終端確認済みの旧runが残したmod-control.sockだけを安全に後始末する。"""
        if os.name == "nt":
            return
        control = self.registry.root / "manager" / "control"
        try:
            with os.scandir(control) as entries:
                candidates = [Path(entry.path) / "mod-control.sock" for entry in entries if entry.is_dir(follow_symlinks=False)]
        except OSError:
            return
        for sock in candidates:
            try:
                info = sock.lstat()
            except OSError:
                continue
            try:
                self._stale_control_socket(sock, info, unlink=True)
            except (RegistryError, OSError):
                continue

    def refresh(self):
        """異常終了をRUNNINGのまま返さない。予約/データは復旧照合まで保留する。"""
        with self.registry.transaction(read_only=True) as connection:
            rows = [dict(row) for row in connection.execute("SELECT * FROM instances WHERE state='RUNNING'")]
        for row in rows:
            try:
                self._running(row, observe_stop=True)
            except (RegistryError, OSError, ValueError, KeyError):
                with self._transaction(row["id"]) as connection:
                    current = self.registry._instance(connection, row["id"])
                    if any(current[key] != row[key] for key in ("lease", "epoch", "generation", "run_id", "state", "pending")):
                        continue
                    connection.execute("UPDATE instances SET state='RECOVERY_REQUIRED' WHERE id=? AND state='RUNNING' AND run_id=?",
                                       (row["id"], row["run_id"]))
        self.reap_control_sockets()
