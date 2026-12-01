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
from . import storage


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
        row = self.control._row(payload)
        require(row["state"] == "LEASED_STOPPED" and not row["pending"], "停止済み枠が必要です")
        require(command != "template-init" or row["generation"] is None, "template-initは初回の空枠だけに使用できます")
        self.control._stopped(row)
        old_active = None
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
            registry._token(current, payload)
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
            media = RestoreMedia(self.backend, request, check_source=source_check, check_capacity=capacity_check)
            receipt = PostgresqlRestore(registry, self.backend, **media.callbacks()).restore(
                {k: payload[k] for k in ("instanceId", "leaseId", "epoch", "expectedGeneration")},
                self.request_raw, self.capacity_raw, self.capacity_sha256, capacity_approval=self.approval, deadline=deadline)
            storage.write(journal / "adopted.json", canonical(receipt))
            require(source_check(deadline) == source, "採用後に元媒体が変更されました")
            initial_data = {item["path"]: regular_bytes(snapshot / "data" / item["path"]) for item in source["files"]}
            require(all(digest(initial_data[item["path"]]) == item["sha256"] for item in source["files"]), "追加fileが変更されました")
            token = {k: payload[k] for k in ("instanceId", "leaseId", "epoch", "expectedGeneration")}
            current = self.control._row(token)
            require(all(current[k] == row[k] for k in ("lease", "epoch", "generation", "run_id", "artifact"))
                    and current["state"] == row["state"] and current["pending"] == 0, "採用後に元枠が変更されました")
            active = registry.runtime._paths(row["id"]) / "active.json"
            require((regular_bytes(active) if active.exists() else None) == old_active, "採用後に元activeが変更されました")
            registry.runtime.configure_postgresql(row["id"], self.backend, self.game,
                capacity_approval=self.approval, prepare_timeout_seconds=self.timeout_seconds)
            pg = registry.runtime.postgresql[row["id"]]
            prepared = pg.prepare(dict(token, artifactId=request["artifactId"], generationId=request["target"]["generation"],
                acceptEula=payload["acceptEula"], allocationOperationId=request["operationId"]),
                "pg-media-prepare-" + operation, initial_data=initial_data, deadline=deadline)
            require(source_check(deadline) == source, "世代構築後に元媒体が変更されました")
            pg._unchanged_allocation(request, receipt)
            pg._capacity(request, receipt, deadline)
            pg._catalog(request, receipt, deadline)
            current = self.control._row(dict(token, expectedGeneration=payload["generationId"]))
            registry.runtime._active_generation(current)
            require(current["state"] == "READY" and not current["pending"] and not current["run_id"], "復元世代の正常確定がありません")
            result = dict(prepared, operationId=operation, restored=True, snapshotId=snapshot_id)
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
                c.execute("UPDATE runtime_operations SET status='COMPLETED',response=? WHERE id=? AND fingerprint=?",
                          (json.dumps(result), operation, fingerprint))
                c.execute("DELETE FROM reservations WHERE operation=?", (operation,))
            return result
        except BaseException:
            with registry.transaction() as c:
                c.execute("UPDATE runtime_operations SET status='RECOVERY_REQUIRED' WHERE id=? AND fingerprint=?", (operation, fingerprint))
                current = dict(registry._instance(c, row["id"]))
                if all(current[k] == row[k] for k in ("lease", "epoch")) and current["generation"] in (row["generation"], payload["generationId"]):
                    c.execute("UPDATE instances SET state='RECOVERY_REQUIRED',pending=MAX(pending,1) WHERE id=?", (row["id"],))
            raise
