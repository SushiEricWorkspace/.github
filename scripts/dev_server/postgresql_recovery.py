"""媒体を変更せず、正常PG点と元所有資源だけを再照合する。"""

import json
import time

from .build_inputs import canonical, digest
from .contracts import ContractError
from .registry import fields, identifier, require, RegistryError, ttl
from .runtime_control import TOKEN
from . import runtime_process


def recover(runtime, payload, operation, dry_run):
    started = time.monotonic()
    fields(payload, TOKEN | {"action", "targetOperationId", "ttlSeconds"})
    identifier(operation, "operationId")
    require(payload["action"] == "resume" and payload["targetOperationId"] is None,
            "INVALID_INPUT", "正常PG点の再照合だけを受け付けます")
    lifetime = ttl(payload["ttlSeconds"])
    registry = runtime.registry
    identifier(payload["instanceId"], "instanceId")
    pg = runtime.postgresql[payload["instanceId"]]
    deadline = started + min(30, pg.prepare_timeout_seconds)
    fingerprint = digest(canonical(dict(command="recover", payload=payload)))
    lock = registry.writer.postgresql.locks[payload["instanceId"]]
    require(lock.acquire(blocking=False), "WRITER_PENDING", "元Hの照合/終了が進行中です")
    try:
        def checked(connection, *, reservations=None, previous=None):
            row = dict(registry._instance(connection, payload["instanceId"]))
            registry._token(row, payload, allow_expired=True, allow_recovery=True)
            require(row["state"] in {"READY", "LEASED_STOPPED", "RECOVERY_REQUIRED"}
                    and row["generation_bound"] and row["generation"] is not None
                    and not any(row[k] for k in ("writers", "children", "pending")),
                    "PROOF_REQUIRED", "完成PG世代と未終端資源不在が必要です")
            require(not connection.execute("SELECT 1 FROM writer_sessions WHERE instance=? AND (status!='CLOSED' OR pending!=0)",
                                           (row["id"],)).fetchone(), "PROOF_REQUIRED", "旧writerの未照合状態を保持します")
            from .postgresql_release import verify_superseded_operations
            verify_superseded_operations(registry, connection, row)
            require(not connection.execute("SELECT 1 FROM endpoint_reservations WHERE instance=? AND run!=?",
                                           (row["id"], row["run_id"] or "")).fetchone(),
                    "RECOVERY_REQUIRED", "元run以外のendpoint予約があります")
            if reservations is not None:
                current_reservations = [dict(r) for r in connection.execute(
                    "SELECT * FROM reservations WHERE instance=? ORDER BY operation,reference", (row["id"],))]
                require(current_reservations == reservations,
                        "RECOVERY_REQUIRED", "元割当以外の未照合予約があります")
            if previous is not None:
                runtime._binding(row, previous)
                require(row["state"] == previous["state"], "STALE_OPERATION", "再照合中に対象状態が変わりました")
            return row

        with registry.transaction(read_only=True) as connection:
            for table in ("operations", "writer_operations", "reference_operations", "snapshot_operations"):
                require(not connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation,)).fetchone(),
                        "OPERATION_CONFLICT", "operationIdが他の操作で使用されています")
            cached = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation,)).fetchone()
            if cached:
                require(cached["command"] == "recover" and cached["fingerprint"] == fingerprint,
                        "OPERATION_CONFLICT", "復旧IDの元要求が一致しません")
                require(cached["status"] == "COMPLETED", "RECOVERY_REQUIRED", "未確定の復旧を再実行しません")
            row = checked(connection)
        generation = runtime._active_generation(row)
        _, allocation = pg.settings(row, generation)
        with registry.transaction(read_only=True) as connection:
            checked(connection, previous=row)
            held_reservations = [dict(r) for r in connection.execute(
                "SELECT * FROM reservations WHERE instance=? ORDER BY operation,reference", (row["id"],))]
        from .postgresql_release import verify_database_reservations
        verify_database_reservations(registry, pg, row, held_reservations, allocation["operationId"], conflict_code="RECOVERY_REQUIRED")
        if row["run_id"]:
            run = runtime._load_run(row)
            require(run.get("jvmAndChildrenExited") is True and run.get("runtimeSaveCompleted") is True
                    and run.get("identity") is not None and run.get("creation") is not None,
                    "PROOF_REQUIRED", "元Mの正常保存/終了証拠が必要です")
            require(runtime_process.recorded_gone(run["creation"], run["identity"], run["nonce"]),
                    "PROCESS_MISMATCH", "元M/所有groupの終端を確認できません")
        try:
            pg.stopped(row, generation, deadline, capacity=False)
        except (ContractError, OSError, ValueError):
            raise RegistryError("RECOVERY_REQUIRED", "PGの正常点/DB/排他を確認できません") from None
        require(time.monotonic() < deadline, "RECOVERY_REQUIRED", "PG再照合の期限を超過しました")
        if cached:
            result = json.loads(cached["response"])
            require(row["state"] != "RECOVERY_REQUIRED" and result["generation"] == row["generation"]
                    and result["runId"] == row["run_id"], "STALE_OPERATION", "別起動の復旧結果を再適用しません")
            return dict(result, replayed=True, dryRun=dry_run)
        if dry_run:
            return dict(dryRun=True, wouldExecute="recover-resume", instanceId=row["id"])
        with registry.transaction() as connection:
            checked(connection, reservations=held_reservations, previous=row)
            result = dict(instanceId=row["id"], generation=row["generation"], runId=row["run_id"], recovered=True, action="resume")
            connection.execute("UPDATE instances SET state=?,expires=? WHERE id=?",
                               ("LEASED_STOPPED" if row["run_id"] else "READY", registry.clock() + lifetime, row["id"]))
            connection.execute("DELETE FROM endpoint_reservations WHERE instance=? AND run=?", (row["id"], row["run_id"]))
            connection.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                               (operation, fingerprint, "recover", row["id"], "COMPLETED", json.dumps(result)))
        return result
    finally:
        lock.release()
