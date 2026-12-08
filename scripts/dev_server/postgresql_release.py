"""PG貸出を、正式正常点・永続履歴・所有資源の照合後に返却する。"""
import hashlib
import json
import time

from .build_inputs import canonical, digest, regular_bytes
from .contracts import ContractError
from .postgresql_allocation import PostgresqlAllocation, allocation_request
from .registry import RegistryError, require
from . import runtime_process


SUPERSEDABLE_COMMANDS = frozenset({"start", "stop", "mod-control/STOP_BLOCK", "mod-control/SAVE_REQUESTED"})


def _history(connection, row, *, with_starts=False):
    acquired = []
    for item in connection.execute("SELECT id,response FROM operations"):
        value = json.loads(item["response"])
        if all(value.get(k) == row[v] for k, v in
               (("instanceId", "id"), ("leaseId", "lease"), ("epoch", "epoch"))):
            audits = connection.execute("SELECT sequence,command FROM audit WHERE operation=?", (item["id"],)).fetchall()
            require(len(audits) == 1 and audits[0]["command"] == "acquire",
                    "PROOF_REQUIRED", "元貸出の取得監査が必要です")
            acquired.append(audits[0]["sequence"])
    require(len(acquired) == 1, "PROOF_REQUIRED", "元貸出の取得記録が一意ではありません")
    starts = connection.execute(
        "SELECT a.operation,r.instance,r.command FROM audit a LEFT JOIN runtime_operations r ON r.id=a.operation "
        "WHERE a.command='start' AND a.sequence>?", (acquired[0],)).fetchall()
    require(all(item["instance"] is not None and item["command"] == "start" for item in starts),
            "RECOVERY_REQUIRED", "起動監査と操作正本が一致しません")
    for item in connection.execute("SELECT id FROM runtime_operations WHERE instance=? AND command='start'", (row["id"],)):
        require(connection.execute("SELECT count(*) FROM audit WHERE operation=? AND command='start'", (item["id"],)).fetchone()[0] == 1,
                "RECOVERY_REQUIRED", "元起動の監査記録が一意ではありません")
    instance_starts = [item["operation"] for item in starts if item["instance"] == row["id"]]
    started = bool(instance_starts) or connection.execute(
        "SELECT 1 FROM run_admission WHERE instance=? AND lease=? AND epoch=?",
        (row["id"], row["lease"], row["epoch"])).fetchone() is not None
    return (started, instance_starts) if with_starts else started


def superseded_entries(registry, row, operations):
    """完了済みPG restore/resetのjournalと照合し、正式な世代交代記録一覧を返す。"""
    entries = []
    for op in operations:
        if op["status"] != "COMPLETED" or op["command"] not in {"restore", "reset"}:
            continue
        journal = registry.generation._journal(op["id"])
        requested_path = journal / "requested.json"
        completed_path = journal / "completed.json"
        if not requested_path.exists() or not completed_path.exists():
            continue
        try:
            requested = json.loads(regular_bytes(requested_path))
            completed = json.loads(regular_bytes(completed_path))
        except (ContractError, OSError, ValueError):
            continue
        if not requested.get("postgresqlMediaRestore"):
            continue
        old = requested.get("old")
        if type(old) is not dict:
            continue
        old_gen = old.get("generation")
        new_gen = completed.get("generation")
        if (type(old_gen) is not str or not old_gen or old_gen == row["generation"]
                or type(new_gen) is not str or not new_gen or new_gen == old_gen
                or requested.get("operationId") != op["id"]
                or requested.get("fingerprint") != op["fingerprint"]
                or requested.get("command") != op["command"]
                or old.get("id") != row["id"]
                or completed != json.loads(op["response"])
                or completed.get("restored") is not True
                or completed.get("prepared") is not True):
            continue
        if "supersededGeneration" in completed and completed["supersededGeneration"] != old_gen:
            continue
        entries.append(dict(operationId=op["id"], old=old_gen, new=new_gen,
                            lease=old.get("lease"), epoch=old.get("epoch")))
    return entries


def superseded_generations(registry, row, operations):
    """完了済みPG restore/resetのjournalと照合し、正式に世代交代された旧世代ID集合を返す。"""
    return frozenset(entry["old"] for entry in superseded_entries(registry, row, operations))


def verify_superseded_operations(registry, connection, row, operations=None, *, ignore_id=None):
    """未完了runtime操作の不在を検証する。裏付けある旧世代のSUPERSEDED操作のみ除外する。"""
    if operations is None:
        operations = [dict(s) for s in connection.execute(
            "SELECT * FROM runtime_operations WHERE instance=? ORDER BY id", (row["id"],))]
    non_completed = [s for s in operations if s["status"] != "COMPLETED" and s["id"] != ignore_id]
    if not non_completed:
        return frozenset()
    superseded = superseded_generations(registry, row, operations)
    admissions = [dict(a) for a in connection.execute(
        "SELECT * FROM run_admission WHERE instance=?", (row["id"],))]
    runs = {r["id"]: r["generation"] for r in connection.execute(
        "SELECT id,generation FROM runs WHERE instance=?", (row["id"],))}
    for s in non_completed:
        require(s["status"] == "SUPERSEDED" and s["command"] in SUPERSEDABLE_COMMANDS and bool(superseded),
                "RECOVERY_REQUIRED", "未照合のruntime操作があります")
        if s["command"] == "start":
            linked = [a["generation"] for a in admissions if a["start_operation"] == s["id"]]
            require(all(gen in superseded and gen != row["generation"] for gen in linked),
                    "RECOVERY_REQUIRED", "現在世代の未照合起動操作があります")
        elif s["command"] == "stop":
            try:
                body = json.loads(s["response"])
            except ValueError:
                body = {}
            run_id = body.get("runId") if type(body) is dict else None
            if run_id is not None:
                require(run_id != row["run_id"] and runs.get(run_id) in superseded,
                        "RECOVERY_REQUIRED", "現在世代の未照合停止操作があります")
    return superseded


def _checked(registry, connection, payload):
    row = dict(registry._instance(connection, payload["instanceId"]))
    registry._token(row, payload)
    require(row["state"] in {"READY", "LEASED_STOPPED"}, "NOT_STOPPED", "停止中の貸出だけ返却できます")
    require(row["generation_bound"] or row["state"] == "LEASED_STOPPED", "PROOF_REQUIRED", "完成PG世代の貸出束縛がありません")
    require(row["owner"] is not None, "PROOF_REQUIRED", "元貸出のownerがありません")
    require(not any(row[k] for k in ("writers", "children", "pending")), "BUSY", "未終端の資源があります")
    require(registry.writer.summary(connection, row)["externalWritersVerified"],
            "PROOF_REQUIRED", "writer終端の確認が必要です")
    require(not connection.execute("SELECT 1 FROM endpoint_reservations WHERE instance=?", (row["id"],)).fetchone(),
            "BUSY", "待受予約が残っています")
    require(not connection.execute("SELECT 1 FROM reference_operations WHERE instance=? AND completed=0", (row["id"],)).fetchone(),
            "BUSY", "未完了の参照操作があります")
    require(not connection.execute("SELECT 1 FROM snapshot_operations WHERE instance=? AND status!='COMPLETED'", (row["id"],)).fetchone(),
            "RECOVERY_REQUIRED", "未照合のsnapshot操作があります")
    sessions = [dict(s) for s in connection.execute("SELECT * FROM writer_sessions WHERE instance=?", (row["id"],))]
    require(all(s["status"] == "CLOSED" and not s["pending"] for s in sessions),
            "RECOVERY_REQUIRED", "旧writerの不明状態を保持します")
    operations = [dict(s) for s in connection.execute("SELECT * FROM runtime_operations WHERE instance=? ORDER BY id", (row["id"],))]
    entries = superseded_entries(registry, row, operations)
    superseded = frozenset(e["old"] for e in entries)
    verify_superseded_operations(registry, connection, row, operations)
    runs = [dict(s) for s in connection.execute("SELECT * FROM runs WHERE instance=? ORDER BY id", (row["id"],))]
    admissions = [dict(s) for s in connection.execute("SELECT * FROM run_admission WHERE instance=? ORDER BY run", (row["id"],))]
    hosts = [json.loads(s["response"]) for s in operations if s["command"] == "offline-h-session"]
    superseded_host_sessions = set()
    for meta in hosts:
        is_superseded_host = meta.get("generation") in superseded
        require(meta["resourceState"] == "CLOSED" and meta["gateState"] == "CLOSED"
                and (is_superseded_host or meta["pending"] is None),
                "RECOVERY_REQUIRED", "元Hの終端・閉門・操作結果が未確定です")
        require(meta["sessionId"] not in registry.writer.postgresql.processes,
                "PROOF_REQUIRED", "元Hの所有資源が残っています")
        if is_superseded_host:
            superseded_host_sessions.add(meta["sessionId"])
    writer_ids = {s["id"] for s in sessions} | {m["sessionId"] for m in hosts}
    writer_ops = [dict(s) for s in connection.execute("SELECT * FROM writer_operations ORDER BY id") if s["session"] in writer_ids]
    require(all(s["status"] == "COMPLETED" or s["session"] in superseded_host_sessions for s in writer_ops),
            "RECOVERY_REQUIRED", "元writer要求の不明結果を保持します")
    reservations = [dict(s) for s in connection.execute("SELECT * FROM reservations WHERE instance=? ORDER BY operation,reference", (row["id"],))]
    return row, dict(operations=operations, sessions=sessions, hosts=hosts, writerOperations=writer_ops,
                     reservations=reservations, runs=runs, admissions=admissions,
                     superseded=sorted(superseded), supersededEntries=entries)


def _gone(record):
    creation, identity = record.get("creation"), record.get("identity")
    require(creation is not None and identity is not None, "PROCESS_UNVERIFIED", "元processの本人記録がありません")
    nonce = record["processNonce"] if "processNonce" in record else record["nonce"]
    require(runtime_process.recorded_gone(creation, identity, nonce),
            "PROCESS_MISMATCH", "元process/groupの終端を確認できません")


def _resources(row, snapshot, *, started=False):
    superseded = set(snapshot.get("superseded", ()))
    for meta in snapshot["hosts"]:
        if meta.get("creation"):
            _gone(meta)
        else:
            require(not meta.get("spawnPending"), "PROCESS_UNVERIFIED", "生成試行したHの本人が不明です")
        writer = meta.get("writerProcess")
        if writer:
            _gone(writer)
    for item in snapshot["runs"]:
        run = json.loads(item["record"])
        is_superseded = item["generation"] in superseded and item["generation"] != row["generation"]
        if not is_superseded:
            require(run.get("jvmAndChildrenExited") is True, "PROOF_REQUIRED", "旧runの終端証拠が必要です")
        if run.get("kind") != "gametest":
            if not is_superseded:
                require(run.get("runtimeSaveCompleted") is True, "PROOF_REQUIRED", "旧Mの正常保存証拠が必要です")
            gates = [a for a in snapshot["admissions"] if a["run"] == item["id"]]
            require(len(gates) == 1, "PROOF_REQUIRED", "旧Mの受付正本が一意ではありません")
            gate = gates[0]
            prior = gate["epoch"] < row["epoch"] and gate["lease"] != row["lease"]
            current = started and gate["epoch"] == row["epoch"] and gate["lease"] == row["lease"]
            require((prior or current)
                    and gate["generation"] == item["generation"] == run.get("generationId")
                    and gate["nonce"] == run["nonce"] and gate["gate"] == "BLOCKED"
                    and gate["start_operation"] == run.get("startOperationId")
                    and any(op["id"] == gate["start_operation"] and op["command"] == "start"
                            and op["fingerprint"] == run.get("startRequestHash") for op in snapshot["operations"]),
                    "PROOF_REQUIRED", "旧Mの貸出・世代・起動予約が一致しません")
        _gone(run)


def verify_database_reservations(registry, pg, row, reservations, current_operation_id, *, conflict_code="BUSY"):
    """複数世代の完了済みPG割当が保持するpg-database:*永久予約を検証する。"""
    backend = getattr(pg, "backend", pg)
    for held in reservations:
        operation = held["operation"]
        require(held["reference"].startswith("pg-database:"), conflict_code, "操作中の予約が残っています")
        with registry.transaction(read_only=True) as connection:
            item = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation,)).fetchone()
        require(item is not None and item["instance"] == row["id"] and item["status"] == "COMPLETED"
                and item["command"] in {"pg-allocate-NEW_GAME", "pg-allocate-RESTORE_EMPTY"},
                conflict_code, "確認済みDB保護予約ではありません")
        journal = registry.root / "manager/operations" / ("pg-" + operation)
        require(json.loads(item["response"])["journal"] == str(journal),
                "PROOF_REQUIRED", "元割当journalの参照が一致しません")
        try:
            receipt = PostgresqlAllocation(registry, backend).receipt(operation)
            capacity_raw = regular_bytes(journal / "capacity.json")
            request, metadata = allocation_request(regular_bytes(journal / "request.json"))
            token = receipt["token"]
            require(metadata == receipt["operation"] and request["operationId"] == operation
                    and (receipt["state"], metadata["purpose"]) in {("INITIALIZED", "NEW_GAME"), ("ADOPTED", "RESTORE_EMPTY")}
                    and item["command"] == "pg-allocate-" + metadata["purpose"]
                    and receipt["artifactId"] == request["artifactId"]
                    and digest(capacity_raw) == receipt["capacityConfirmationSha256"]
                    and item["fingerprint"] == digest(canonical(dict(requestSha256=metadata["requestSha256"],
                        token=token, capacityConfirmationSha256=receipt["capacityConfirmationSha256"]))),
                    "PROOF_REQUIRED", "元割当とDB保護予約が一致しません")
            require(token["instanceId"] == held["instance"] == row["id"] and token["leaseId"] == held["lease"]
                    and token["epoch"] == held["epoch"]
                    and held["reference"] == "pg-database:" + json.loads(capacity_raw)["clusterReference"] + ":" + request["databaseName"],
                    "PROOF_REQUIRED", "DB保護予約の所有者・対象が一致しません")
            generation = registry.root / "instances" / row["id"] / "generations" / request["target"]["generation"]
            require(request["worldRoot"] == str(generation / "world"), "PROOF_REQUIRED", "元world実行先が一致しません")
            record = json.loads(regular_bytes(generation / "generation.json"))
            require(record["allocationOperationId"] == operation
                    and record["allocationReceiptSha256"] == digest(canonical(receipt))
                    and record["artifactId"] == receipt["artifactId"]
                    and record["generationId"] == request["target"]["generation"],
                    "PROOF_REQUIRED", "DB保護予約の完成世代が一致しません")
            registry.generation.check_active(dict(row, generation=record["generationId"]), record)
        except (ContractError, OSError, ValueError, KeyError):
            raise RegistryError("INVALID_STATE", "DB保護予約の元割当または完成世代を検証できません") from None
    require(any(r["operation"] == current_operation_id for r in reservations),
            "PROOF_REQUIRED", "現PGのDB保護予約がありません")


def _reservations(registry, pg, row, snapshot, current):
    verify_database_reservations(registry, pg, row, snapshot["reservations"], current["operationId"], conflict_code="BUSY")


def _restored_ready_allowed(row, snapshot, current, start_ops):
    """同一貸出でRESTORE_EMPTYにより現在世代へ交代した直後のM未起動READY返却を許可できるか判定する。"""
    superseded = set(snapshot.get("superseded", ()))
    entries = snapshot.get("supersededEntries", ())
    if not (row["state"] == "READY" and row["generation_bound"] and row["run_id"] is None
            and current["purpose"] == "RESTORE_EMPTY" and superseded):
        return False
    if not any(e["new"] == row["generation"] and e["old"] in superseded
               and e["lease"] == row["lease"] and e["epoch"] == row["epoch"] for e in entries):
        return False
    current_lease_admissions = [a for a in snapshot["admissions"]
                                if a["lease"] == row["lease"] and a["epoch"] == row["epoch"]]
    if not all(a["generation"] in superseded and a["generation"] != row["generation"]
               for a in current_lease_admissions):
        return False
    superseded_starts = ({a["start_operation"] for a in current_lease_admissions if a["generation"] in superseded}
                         | {op["id"] for op in snapshot["operations"]
                            if op["command"] == "start" and op["status"] == "SUPERSEDED"})
    return all(op_id in superseded_starts for op_id in start_ops)


def release(registry, payload, operation, dry_run):
    """既存releaseのPG経路。起動済み貸出は実Mの正常停止証拠またはRESTORE_EMPTY復元済み正常点を要求する。"""
    received = time.monotonic()
    fingerprint = hashlib.sha256(json.dumps(dict(command="release", payload=payload), sort_keys=True).encode()).hexdigest()
    with registry.transaction(read_only=True) as connection:
        for table in ("runtime_operations", "writer_operations", "reference_operations", "snapshot_operations"):
            require(not connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation,)).fetchone(),
                    "OPERATION_CONFLICT", "操作IDが他の入口で使用されています")
        cached = connection.execute("SELECT * FROM operations WHERE id=?", (operation,)).fetchone()
        if cached:
            require(cached["fingerprint"] == fingerprint, "OPERATION_CONFLICT", "元release要求が一致しません")
            result = json.loads(cached["response"])
            registry._cached_valid(connection, "release", payload, result)
            return dict(result, replayed=True, dryRun=dry_run)
        row = dict(registry._instance(connection, payload["instanceId"]))
        registry._token(row, payload)
        require(row["state"] in {"READY", "LEASED_STOPPED"}, "NOT_STOPPED", "停止中の貸出だけ返却できます")
        started, start_ops = _history(connection, row, with_starts=True)
        if started and row["state"] != "READY":
            require(row["state"] == "LEASED_STOPPED" and row["generation_bound"]
                    and row["run_id"] is not None and row["runtime_proof"],
                    "PROOF_REQUIRED", "現在貸出のM正常停止証拠が必要です")
    pg = registry.runtime.postgresql[row["id"]]
    deadline = received + min(30, pg.prepare_timeout_seconds)
    lock = registry.writer.postgresql.locks[row["id"]]
    require(lock.acquire(blocking=False), "WRITER_PENDING", "元Hの照合/終了が進行中です")
    try:
        with registry.transaction(read_only=True) as connection:
            row, snapshot = _checked(registry, connection, payload)
        generation = registry.runtime._active_generation(row)
        _, current = pg.settings(row, generation)
        if started:
            if row["state"] == "READY":
                require(_restored_ready_allowed(row, snapshot, current, start_ops),
                        "PROOF_REQUIRED", "現在貸出のM正常停止証拠が必要です")
            else:
                require(row["state"] == "LEASED_STOPPED" and row["generation_bound"]
                        and row["run_id"] is not None and row["runtime_proof"],
                        "PROOF_REQUIRED", "現在貸出のM正常停止証拠が必要です")
                registry.generation._stopped(row)
        _reservations(registry, pg, row, snapshot, current)
        _resources(row, snapshot, started=started)
        try:
            state = pg.stopped(row, generation, deadline, capacity=False)
            require(not started or state["phase"]["type"] != "new_game",
                    "RECOVERY_REQUIRED", "M正常保存後のPG正常点が必要です")
        except (ContractError, OSError, ValueError):
            raise RegistryError("RECOVERY_REQUIRED", "PGの正常点/DB/排他を確認できません") from None
        require(time.monotonic() < deadline, "RECOVERY_REQUIRED", "PG返却の照合期限を超過しました")
        with registry.transaction(read_only=dry_run) as connection:
            checked, observed = _checked(registry, connection, payload)
            require(checked == row and observed == snapshot, "STALE_OPERATION", "返却照合中に元貸出・資源が変更されました")
            require(_history(connection, checked, with_starts=True) == (started, start_ops), "PROOF_REQUIRED", "返却照合中にM起動履歴が変更されました")
            require(time.monotonic() < deadline, "RECOVERY_REQUIRED", "PG返却の確定期限を超過しました")
            if dry_run:
                return dict(dryRun=True, wouldExecute="release", instanceId=row["id"])
            result = dict(instanceId=row["id"], released=True, epoch=row["epoch"])
            connection.execute("UPDATE instances SET state='AVAILABLE',lease=NULL,owner=NULL,expires=NULL,generation_bound=0 WHERE id=?", (row["id"],))
            connection.execute("INSERT INTO operations VALUES(?,?,?)", (operation, fingerprint, json.dumps(result)))
            connection.execute("INSERT INTO audit(at,operation,command) VALUES(?,?,?)", (registry.clock(), operation, "release"))
        return result
    finally:
        lock.release()
