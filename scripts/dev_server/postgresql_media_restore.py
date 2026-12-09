"""登録PG媒体から新DB/新generationを構築し、公開adopt後だけactiveを切り替える。"""

from copy import deepcopy
import json
from pathlib import Path
import time

from .build_inputs import canonical, digest, regular_bytes
from .postgresql_allocation import PostgresqlAllocation, allocation_request
from .postgresql_context import require
from .postgresql_restore import PostgresqlRestore
from .postgresql_restore_media import RestoreMedia
from .postgresql_snapshot import verify_pg_snapshot
from . import runtime_process, storage


class PostgresqlMediaRestore:
    """Pの独立承認だけを受け取る。管理要求にはsnapshotIdと通常の世代tokenだけを許す。"""

    def __init__(self, control, backend, game_profile, *, snapshot_backend, request_raw,
                 capacity_raw, capacity_sha256, capacity_approval, timeout_seconds, media_directory=None):
        require(type(timeout_seconds) is int and 0 < timeout_seconds <= 2147483647, "復元期限の独立承認が必要です")
        self.control, self.registry, self.backend = control, control.registry, backend
        self.game, self.snapshot_backend = deepcopy(game_profile), snapshot_backend
        self.request_raw, self.capacity_raw, self.capacity_sha256 = request_raw, capacity_raw, capacity_sha256
        self.approval, self.timeout_seconds = deepcopy(capacity_approval), timeout_seconds
        self.media_directory = Path(media_directory) if media_directory is not None else None
        self.request, self.metadata = allocation_request(request_raw)
        require(self.request["purpose"] == "RESTORE_EMPTY", "PG媒体復元にはRESTORE_EMPTYが必要です")

    @staticmethod
    def _is_recoverable_failure(op):
        if op["status"] == "RECOVERY_REQUIRED" and op["command"] in {
                "start", "stop", "mod-control/STOP_BLOCK", "mod-control/SAVE_REQUESTED"}:
            return True
        if op["status"] == "PENDING" and op["command"] == "stop" and op["id"].startswith("direct-stop-"):
            return True
        return False

    def _old_allocation(self, row, old_generation):
        """旧世代のgeneration.json・postgresql.json・完了済み割当正本を完全照合する。"""
        old_record = json.loads(regular_bytes(old_generation / "generation.json"))
        old_settings_raw = regular_bytes(old_generation / "postgresql.json")
        require(digest(old_settings_raw) == old_record["postgresSettingsSha256"],
                "旧世代のPG設定hashが一致しません")
        old_settings = json.loads(old_settings_raw)
        old_op = old_settings["allocationOperationId"]
        require(old_record["allocationOperationId"] == old_op and old_record["generationId"] == row["generation"],
                "旧世代の割当ID/世代IDが一致しません")
        self.registry.generation.check_active(row, old_record)
        old_journal = self.registry.root / "manager/operations" / ("pg-" + old_op)
        with self.registry.transaction(read_only=True) as c:
            item = c.execute("SELECT * FROM runtime_operations WHERE id=?", (old_op,)).fetchone()
        require(item is not None and item["instance"] == row["id"] and item["status"] == "COMPLETED"
                and item["command"] in {"pg-allocate-NEW_GAME", "pg-allocate-RESTORE_EMPTY"}
                and json.loads(item["response"])["journal"] == str(old_journal),
                "旧世代の完了済み割当正本が一致しません")
        old_request, old_metadata = allocation_request(regular_bytes(old_journal / "request.json"))
        old_receipt = PostgresqlAllocation(self.registry, self.backend).receipt(old_op)
        require(old_metadata == old_receipt["operation"] and old_request["operationId"] == old_op
                and old_request["target"]["generation"] == row["generation"]
                and old_receipt["token"]["instanceId"] == row["id"]
                and digest(canonical(old_receipt)) == old_record["allocationReceiptSha256"]
                and old_receipt["data"]["status"]["state"]["binding"] == old_settings["binding"],
                "旧世代の割当要求・receipt・bindingが一致しません")
        return old_settings, old_request, old_receipt

    def _recovery_row(self, payload, *, old_op=None, self_operation=None, allocation_operation=None):
        """異常終了した既存PG世代を新世代へ置換するための厳格な事前検査を行う。"""
        with self.registry.transaction(read_only=True) as c:
            row = dict(self.registry._instance(c, payload["instanceId"]))
            self.registry._token(row, payload, allow_expired=False, allow_recovery=True)
            require(row["state"] == "RECOVERY_REQUIRED" and row["generation"] is not None
                    and row["generation_bound"] and not row["writers"] and not row["children"],
                    "異常枠復旧には既存PG世代とwriter/child不在が必要です")
            require(self.registry.writer.summary(c, row)["externalWritersVerified"],
                    "外部writerの終端確認が必要です")
            require(not c.execute("SELECT 1 FROM writer_sessions WHERE instance=? AND (status!='CLOSED' OR pending!=0)",
                                  (row["id"],)).fetchone(), "未終了または結果不明のwriter sessionが残っています")
            require(not c.execute("SELECT 1 FROM reference_operations WHERE instance=? AND completed=0",
                                  (row["id"],)).fetchone(), "未完了の参照操作が残っています")
            require(not c.execute("SELECT 1 FROM snapshot_operations WHERE instance=? AND status!='COMPLETED'",
                                  (row["id"],)).fetchone(), "未完了のsnapshot操作が残っています")
            incomplete = [dict(r) for r in c.execute(
                "SELECT * FROM runtime_operations WHERE instance=? AND status NOT IN ('COMPLETED','SUPERSEDED')",
                (row["id"],)) if r["id"] != self_operation]
            require(all(self._is_recoverable_failure(r) for r in incomplete),
                    "未完了の割当・復元・H等の操作があるため復元できません")
            require(row["pending"] in ((0, 1) if incomplete else (0,)),
                    "想定外のpending操作が残っています")
            incomplete_ids = {r["id"] for r in incomplete}
            stop_refs = {"stop:" + r["id"] for r in incomplete if r["command"] == "stop"}
            target_gen_ref = "pg-generation:" + row["id"] + ":" + self.request["target"]["generation"]
            target_db_ref = "pg-database:" + self.approval["cluster_reference"] + ":" + self.request["databaseName"]
            db_reservations = []
            for held in c.execute("SELECT * FROM reservations WHERE instance=? ORDER BY operation,reference", (row["id"],)):
                held = dict(held)
                if self_operation is not None and held["operation"] == self_operation:
                    continue
                if allocation_operation is not None and held["operation"] == allocation_operation and held["reference"] in {target_gen_ref, target_db_ref}:
                    continue
                if held["operation"] in incomplete_ids and (
                        held["reference"].startswith("artifact:") or held["reference"].startswith("stop:")):
                    continue
                if held["reference"] in stop_refs:
                    holder = c.execute("SELECT instance,command,status FROM runtime_operations WHERE id=?",
                                       (held["operation"],)).fetchone()
                    require(holder is not None and holder["instance"] == row["id"]
                            and holder["command"] in {"mod-control/STOP_BLOCK", "stop"}
                            and holder["status"] in {"COMPLETED", "RECOVERY_REQUIRED", "PENDING"},
                            "未照合のstop予約が残っています")
                    continue
                db_reservations.append(held)
            hosts = [json.loads(r[0]) for r in c.execute(
                "SELECT response FROM runtime_operations WHERE instance=? AND command='offline-h-session'",
                (row["id"],))]
            runs = [json.loads(r[0]) for r in c.execute(
                "SELECT record FROM runs WHERE instance=?", (row["id"],))]
        for meta in hosts:
            require(meta["resourceState"] == "CLOSED" and meta["gateState"] == "CLOSED"
                    and meta["sessionId"] not in self.registry.writer.postgresql.processes,
                    "未閉門または所有中のHが残っています")
            if meta.get("creation"):
                require(meta.get("identity") is not None
                        and runtime_process.recorded_gone(meta["creation"], meta["identity"], meta["processNonce"]),
                        "旧Hのprocess/groupが未終端です")
            else:
                require(not meta.get("spawnPending"), "生成試行した旧Hの本人が不明です")
            writer = meta.get("writerProcess")
            if writer:
                require(writer.get("creation") is not None and writer.get("identity") is not None
                        and runtime_process.recorded_gone(writer["creation"], writer["identity"], writer["processNonce"]),
                        "旧writer process/groupが未終端です")
        for run in runs:
            if run.get("kind") == "gametest":
                continue
            require(run.get("runId") not in self.registry.runtime.processes, "所有中のMが稼働中です")
            require(run.get("creation") is not None and run.get("identity") is not None,
                    "旧Mのprocess本人記録がありません")
            require(runtime_process.recorded_gone(run["creation"], run["identity"], run["nonce"]),
                    "旧Mまたは所有groupが未終端です")
        if old_op is not None:
            from .postgresql_release import verify_database_reservations
            verify_database_reservations(self.registry, self.backend, row, db_reservations, old_op, conflict_code="BUSY")
        return row

    def execute(self, payload, operation, fingerprint, *, dry_run, command="restore"):
        request, registry = self.request, self.registry
        require(allocation_request(self.request_raw) == (request, self.metadata), "独立承認の元要求が変更されました")
        require(operation != request["operationId"] and payload["artifactId"] == request["artifactId"]
                and payload["generationId"] == request["target"]["generation"], "復元の割当/世代/artifactが一致しません")
        deadline = time.monotonic() + self.timeout_seconds
        require(payload["instanceId"] not in registry.runtime.postgresql,
                "新DB/新世代には未登録のP承認scopeが必要です")
        source_registry = registry
        snapshot_id = payload.get("snapshotId")
        template = None
        if command in {"reset", "template-init"}:
            from .registry import Registry, identifier
            identifier(payload["templateId"], "templateId")
            from .template_control import TemplateControl
            if command == "template-init":
                source_registry = registry if Path(payload["sourceRoot"]) == registry.root else Registry(Path(payload["sourceRoot"]))
            template = TemplateControl(source_registry, postgresql_backend=self.snapshot_backend, deadline=deadline).registered(payload["templateId"])
            snapshot_id = template["snapshotId"]
            if command == "template-init":
                require((dry_run and payload["templateHash"] is None) or payload["templateHash"] == digest(canonical(template)), "独立承認のtemplate hashが一致しません")
            else:
                require(self.media_directory is None, "resetは登録templateの媒体だけを使用します")
        with registry.transaction(read_only=True) as c:
            probe_row = dict(registry._instance(c, payload["instanceId"]))
        recovering = (command in {"restore", "reset"} and probe_row["generation"] is not None
                      and probe_row["state"] == "RECOVERY_REQUIRED")
        old_active = None
        old_request = old_receipt = old_op = None
        if recovering:
            row = self._recovery_row(payload)
            old_generation = registry.runtime._active_generation(row)
            old_active = regular_bytes(old_generation.parent.parent / "active.json")
            old_settings, old_request, old_receipt = self._old_allocation(row, old_generation)
            old_op = old_request["operationId"]
            require(old_settings["binding"] == self.backend.restore_settings["failed"]["binding"],
                    "保持する元世代と公開failureの対象が一致しません")
            row = self._recovery_row(payload, old_op=old_op)
        else:
            row = self.control._row(payload)
            require(row["state"] == "LEASED_STOPPED" and not row["pending"], "停止済み枠が必要です")
            require(command != "template-init" or row["generation"] is None, "template-initは初回の空枠だけに使用できます")
            self.control._stopped(row)
            if row["generation"] is not None:
                old_generation = registry.runtime._active_generation(row)
                old_active = regular_bytes(old_generation.parent.parent / "active.json")
                old_settings = json.loads(regular_bytes(old_generation / "postgresql.json"))
                require(old_settings["binding"] == self.backend.restore_settings["failed"]["binding"],
                        "保持する元世代と公開failureの対象が一致しません")
        check_operation = None
        snapshot = self.media_directory if self.media_directory is not None else source_registry.root / "snapshots" / snapshot_id
        require(snapshot.is_absolute(), "復元媒体は承認した絶対pathが必要です")
        if command == "template-init":
            require(self.media_directory is None, "template-initは承認元rootの媒体だけを使用します")
        if template is not None:
            from .runtime_bundle import verify_bundle
            from .template_initialization import check_runtime
            source_runtime = verify_bundle(source_registry.root / "artifacts" / template["artifactId"])
            target_runtime = verify_bundle(registry.root / "artifacts" / request["artifactId"])
            check_runtime(dict(sourceRuntime=source_runtime, layout={"layoutId": source_runtime["layoutId"]}), target_runtime,
                          registry.root / "artifacts" / request["artifactId"],
                          source_bundle=source_registry.root / "artifacts" / template["artifactId"])
        with source_registry.transaction(read_only=True) as c:
            registered = c.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
            require(registered is not None, "登録PG媒体がありません")
            source_hash = registered["manifest_hash"]
        def source_check(limit):
            require(time.monotonic() < limit, "媒体照合期限を超過しました")
            if check_operation is not None:
                check_operation()
            value = verify_pg_snapshot(snapshot, self.snapshot_backend, expected_hash=source_hash, deadline=limit)
            with source_registry.transaction(read_only=True) as c:
                registered = c.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
                require(registered is not None and registered["manifest_hash"] == source_hash
                        and registered["artifact"] == value["artifactId"], "媒体Registry参照が変更されました")
            require(value["snapshotId"] == snapshot_id
                    and value["artifactId"] == (template["artifactId"] if template else request["artifactId"])
                    and value["postgresql"]["manifestSha256"] == request["snapshotSha256"]
                    and value["postgresql"]["tools"] == self.backend.tools["files"]
                    and all(value["postgresql"]["runtime"][key] == val for key, val in self.backend.model_runtime.items())
                    and Path(self.backend.restore_settings["snapshotDirectory"]) == snapshot / "postgresql",
                    "復元媒体の内外manifest/固定artifactが一致しません")
            return value
        source = source_check(deadline)
        if template is not None:
            require(template["manifestHash"] == source_hash, "templateと媒体hashが一致しません")
        allocation = PostgresqlAllocation(registry, self.backend)
        def capacity_check(limit):
            require(time.monotonic() < limit, "復元容量確認期限を超過しました")
            allocation._capacity(self.capacity_raw, self.capacity_sha256, self.metadata, self.approval)
            self.backend.verify_placement(self.approval["placements"], deadline=limit)
        capacity_check(deadline)
        if recovering:
            self.backend.close_database(old_request, expected_database=old_receipt["database"],
                                        deadline=deadline, revoke=not dry_run, require_closed=not dry_run)
        if dry_run:
            return dict(dryRun=True, wouldExecute=command, instanceId=row["id"],
                        templateHash=digest(canonical(template)) if template is not None else None, sourceManifestHash=source_hash)
        journal = self.control._journal(operation)
        require(not journal.exists(), "記録済み又は失敗した媒体復元を再使用できません")
        references = {"snapshot:" + snapshot_id, "artifact:" + request["artifactId"],
                      "generation:" + request["target"]["generation"]}
        if template is not None:
            references.update({"template:" + payload["templateId"], "artifact:" + template["artifactId"]})
        if row["generation"] is not None:
            references.add("generation:" + row["generation"])
        with registry.transaction() as c:
            current = dict(registry._instance(c, row["id"]))
            registry._token(current, payload, allow_recovery=recovering)
            require(current == row, "復元予約前に元枠が変更されました")
            require(not c.execute("SELECT 1 FROM runtime_operations WHERE id=?", (operation,)).fetchone(), "操作IDが使用されました")
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                      (operation, fingerprint, command, row["id"], "PENDING", "{}"))
            for reference in references:
                c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)", (operation, reference, row["id"], row["lease"], row["epoch"]))
        try:
            storage.mkdir(journal)
            intent = canonical(dict(operationId=operation, fingerprint=fingerprint, command=command, payload=payload, old=row, postgresqlMediaRestore=True,
                snapshotId=snapshot_id, mediaDirectory=str(snapshot), sourceRoot=str(source_registry.root),
                sourceManifestSha256=source_hash, allocationRequestSha256=digest(self.request_raw),
                capacityConfirmationSha256=self.capacity_sha256))
            storage.write(journal / "requested.json", intent)
            def check_operation():
                require(regular_bytes(journal / "requested.json") == intent, "媒体復元の元要求journalが変更されました")
                with registry.transaction(read_only=True) as c:
                    parent = c.execute("SELECT * FROM runtime_operations WHERE id=?", (operation,)).fetchone()
                    held = list(c.execute("SELECT * FROM reservations WHERE operation=?", (operation,)))
                    require(parent is not None and parent["fingerprint"] == fingerprint and parent["status"] == "PENDING"
                            and parent["command"] == command and parent["instance"] == row["id"],
                            "媒体復元の元操作が変更されました")
                    require(len(held) == len(references) and {r["reference"] for r in held} == references
                            and all(r["instance"] == row["id"] and r["lease"] == row["lease"] and r["epoch"] == row["epoch"] for r in held),
                            "媒体復元の保持参照又は所有者が変更されました")
            if recovering:
                self.backend.close_database(old_request, expected_database=old_receipt["database"],
                                            deadline=deadline, revoke=False, require_closed=True)
            media = RestoreMedia(self.backend, request, check_source=source_check, check_capacity=capacity_check)
            receipt = PostgresqlRestore(registry, self.backend, **media.callbacks()).restore(
                {k: payload[k] for k in ("instanceId", "leaseId", "epoch", "expectedGeneration")},
                self.request_raw, self.capacity_raw, self.capacity_sha256, capacity_approval=self.approval,
                deadline=deadline, allow_recovery=recovering)
            storage.write(journal / "adopted.json", canonical(receipt))
            require(source_check(deadline) == source, "採用後に元媒体が変更されました")
            initial_data = {item["path"]: regular_bytes(snapshot / "data" / item["path"]) for item in source["files"]}
            require(all(digest(initial_data[item["path"]]) == item["sha256"] for item in source["files"]), "追加fileが変更されました")
            token = {k: payload[k] for k in ("instanceId", "leaseId", "epoch", "expectedGeneration")}
            current = (self._recovery_row(token, old_op=old_op, self_operation=operation, allocation_operation=request["operationId"])
                       if recovering else self.control._row(token))
            require(all(current[k] == row[k] for k in ("lease", "epoch", "generation", "run_id", "artifact"))
                    and current["state"] == row["state"] and current["pending"] == row["pending"], "採用後に元枠が変更されました")
            active = registry.runtime._paths(row["id"]) / "active.json"
            require((regular_bytes(active) if active.exists() else None) == old_active, "採用後に元activeが変更されました")
            lock = registry.writer.postgresql.locks[row["id"]]
            require(lock.acquire(blocking=False), "元Hの照合/終了が進行中です")
            try:
                configure_kwargs = dict(capacity_approval=self.approval, prepare_timeout_seconds=self.timeout_seconds)
                if recovering:
                    configure_kwargs["allow_recovery"] = True
                registry.runtime.configure_postgresql(row["id"], self.backend, self.game, **configure_kwargs)
                pg = registry.runtime.postgresql[row["id"]]
                prepare_kwargs = dict(initial_data=initial_data, deadline=deadline)
                if recovering:
                    prepare_kwargs["allow_recovery"] = True
                prepared = pg.prepare(dict(token, artifactId=request["artifactId"], generationId=request["target"]["generation"],
                    acceptEula=payload["acceptEula"], allocationOperationId=request["operationId"]),
                    "pg-media-prepare-" + operation, **prepare_kwargs)
                require(source_check(deadline) == source, "世代構築後に元媒体が変更されました")
                pg._unchanged_allocation(request, receipt)
                pg._capacity(request, receipt, deadline)
                pg._catalog(request, receipt, deadline)
                if recovering:
                    with registry.transaction(read_only=True) as c:
                        current = dict(registry._instance(c, row["id"]))
                        registry._token(current, dict(token, expectedGeneration=payload["generationId"]))
                        require(not c.execute(
                            "SELECT 1 FROM endpoint_reservations WHERE instance=? AND run NOT IN (SELECT id FROM runs WHERE instance=? AND generation=?)",
                            (row["id"], row["id"], row["generation"])).fetchone(),
                            "旧世代以外の待受予約が残っています")
                else:
                    current = self.control._row(dict(token, expectedGeneration=payload["generationId"]))
                registry.runtime._active_generation(current)
                require(current["state"] == "READY" and not current["pending"] and not current["run_id"], "復元世代の正常確定がありません")
                result = dict(prepared, operationId=operation, restored=True, snapshotId=snapshot_id)
                if row["generation"] is not None:
                    result["supersededGeneration"] = row["generation"]
                storage.write(journal / "completed.json", canonical(result))
                check_operation()
                with registry.transaction() as c:
                    final = dict(registry._instance(c, row["id"]))
                    registry._token(final, dict(token, expectedGeneration=payload["generationId"]))
                    require(final == current and time.monotonic() < deadline, "復元確定前に枠又は期限が変更されました")
                    parent = c.execute("SELECT * FROM runtime_operations WHERE id=?", (operation,)).fetchone()
                    held = list(c.execute("SELECT * FROM reservations WHERE operation=?", (operation,)))
                    require(parent is not None and parent["fingerprint"] == fingerprint and parent["status"] == "PENDING"
                            and parent["command"] == command and parent["instance"] == row["id"],
                            "媒体復元の確定対象が変更されました")
                    require(len(held) == len(references) and {r["reference"] for r in held} == references
                            and all(r["instance"] == row["id"] and r["lease"] == row["lease"] and r["epoch"] == row["epoch"] for r in held),
                            "媒体復元の保持参照が変更されました")
                    if recovering:
                        require(not c.execute("SELECT 1 FROM writer_sessions WHERE instance=? AND (status!='CLOSED' OR pending!=0)",
                                              (row["id"],)).fetchone()
                                and not c.execute("SELECT 1 FROM reference_operations WHERE instance=? AND completed=0",
                                                  (row["id"],)).fetchone()
                                and not c.execute("SELECT 1 FROM snapshot_operations WHERE instance=? AND status!='COMPLETED'",
                                                  (row["id"],)).fetchone(),
                                "復元確定前に未完了のwriter・参照・snapshot操作が検出されました")
                        c.execute("UPDATE run_admission SET gate='BLOCKED',revision=revision+1 WHERE instance=? AND generation=? AND gate!='BLOCKED'",
                                  (row["id"], row["generation"]))
                        c.execute("DELETE FROM endpoint_reservations WHERE instance=? AND run IN (SELECT id FROM runs WHERE instance=? AND generation=?)",
                                  (row["id"], row["id"], row["generation"]))
                        incomplete = [dict(r) for r in c.execute(
                            "SELECT * FROM runtime_operations WHERE instance=? AND status NOT IN ('COMPLETED','SUPERSEDED') AND id!=?",
                            (row["id"], operation))]
                        require(all(self._is_recoverable_failure(r) for r in incomplete),
                                "復元確定前に想定外の未完了runtime操作が検出されました")
                        for failed_op in incomplete:
                            c.execute("UPDATE runtime_operations SET status='SUPERSEDED' WHERE id=?", (failed_op["id"],))
                            c.execute("DELETE FROM reservations WHERE operation=? AND (reference LIKE 'artifact:%' OR reference LIKE 'stop:%')",
                                      (failed_op["id"],))
                            if failed_op["command"] == "stop":
                                c.execute("DELETE FROM reservations WHERE reference=?", ("stop:" + failed_op["id"],))
                    c.execute("UPDATE runtime_operations SET status='COMPLETED',response=? WHERE id=? AND fingerprint=?",
                              (json.dumps(result), operation, fingerprint))
                    c.execute("DELETE FROM reservations WHERE operation=?", (operation,))
            finally:
                lock.release()
        except BaseException:
            with registry.transaction() as c:
                c.execute("UPDATE runtime_operations SET status='RECOVERY_REQUIRED' WHERE id=? AND fingerprint=?", (operation, fingerprint))
                current = dict(registry._instance(c, row["id"]))
                if all(current[k] == row[k] for k in ("lease", "epoch")) and current["generation"] in (row["generation"], payload["generationId"]):
                    c.execute("UPDATE instances SET state='RECOVERY_REQUIRED',pending=MAX(pending,1) WHERE id=?", (row["id"],))
            raise
        if recovering:
            try:
                registry.runtime.reap_control_sockets()
            except Exception:
                pass
        return result
