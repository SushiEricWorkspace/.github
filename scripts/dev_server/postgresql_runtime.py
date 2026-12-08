"""NEW_GAME割当を世代と通常Mへ接続する。接続設定は要求ではなくPの独立承認で固定する。"""

from copy import deepcopy
from contextlib import contextmanager
from pathlib import Path
import json
import math
import os
import time

from .build_inputs import canonical, digest, regular_bytes
from .contracts import POSTGRESQL_LAYOUT_ID
from .postgresql_allocation import allocation_request
from .postgresql_capacity import verify_capacity
from .local_ipc import make_private, plain_path
from .postgresql_context import approve_settings, canonical_uuid, require, validate_libpq_request
from .registry import fields
from .runtime_bundle import verify_bundle, _files
from . import storage


class PostgresqlRuntime:
    """instanceごとのbackend/game profileを独立に渡す。任意SQLや設定生成は提供しない。"""

    def __init__(self, registry, backend, game_profile, *, capacity_approval, prepare_timeout_seconds):
        self.registry, self.backend = registry, backend
        self.game = deepcopy(game_profile)
        self.capacity_approval = deepcopy(capacity_approval)
        expected = {"host_reference", "cluster_reference", "placements", "confirmed_by",
                    "concurrency", "maximum_age_ms"}
        fields(self.capacity_approval, expected | ({"measure"} if "measure" in self.capacity_approval else set()))
        require(type(prepare_timeout_seconds) is int and 0 < prepare_timeout_seconds <= 2147483647,
                "prepareの独立した期限設定が必要です")
        self.prepare_timeout_seconds = prepare_timeout_seconds
        fields(self.game, {"connection", "secretRoot", "secretFile", "passfile"})

    def _allocation(self, operation):
        canonical_uuid(operation)
        journal = self.registry.root / "manager/operations" / ("pg-" + operation)
        with self.registry.transaction(read_only=True) as connection:
            record = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation,)).fetchone()
            require(record is not None and record["status"] == "COMPLETED"
                    and record["command"] in {"pg-allocate-NEW_GAME", "pg-allocate-RESTORE_EMPTY"}, "完了した割当が必要です")
            response = json.loads(record["response"])
        require(response["journal"] == str(journal), "割当journal参照が変更されました")
        name = response.get("receiptFile", "receipt.json")
        require(name in {"receipt.json", "adopted-receipt.json"}, "未対応のreceipt参照です")
        raw = regular_bytes(journal / name)
        require(digest(raw) == response["receiptSha256"], "元割当receiptが変更されました")
        receipt = json.loads(raw)
        require((receipt["state"], receipt["operation"]["purpose"]) in
                {("INITIALIZED", "NEW_GAME"), ("ADOPTED", "RESTORE_EMPTY")}
                and record["command"] == "pg-allocate-" + receipt["operation"]["purpose"],
                "初期化又は採用完了receiptが必要です")
        request, metadata = allocation_request(regular_bytes(journal / "request.json"))
        require(metadata == receipt["operation"] and digest(regular_bytes(journal / "capacity.json")) == receipt["capacityConfirmationSha256"],
                "割当の元要求/容量が変更されています")
        require(request["operationId"] == operation and receipt["artifactId"] == request["artifactId"],
                "割当の操作/artifactが一致しません")
        expected = self.registry.root / "instances" / receipt["token"]["instanceId"] / "generations" / request["target"]["generation"] / "world"
        require(Path(request["worldRoot"]) == expected, "元割当のworld実行先が一致しません")
        plain_path(expected)
        connection = self.game["connection"]
        maintenance = self.backend.profiles["maintenance"]["connection"]
        require(connection["role"] == request["runtimeRole"]
                and all(connection[k] == maintenance[k] for k in maintenance if k != "role"), "独立game profileが割当先と一致しません")
        validate_libpq_request(connection, connection, passfile=self.game["passfile"],
            requested_passfile=self.game["passfile"], environment=__import__("os").environ.copy())
        require(self.backend.artifact_id == request["artifactId"], "固定bundleが割当と一致しません")
        return request, receipt

    def _deadline(self, deadline):
        require(type(deadline) in (int, float) and math.isfinite(deadline) and time.monotonic() < deadline,
                "PG世代操作の期限を超過しました")

    def _capacity(self, request, receipt, deadline):
        self._deadline(deadline)
        raw = regular_bytes(self.registry.root / "manager/operations" / ("pg-" + request["operationId"]) / "capacity.json")
        verify_capacity(raw, receipt["capacityConfirmationSha256"], operation=receipt["operation"],
                        now_ms=int(time.time() * 1000), **self.capacity_approval)
        self.backend.verify_placement(self.capacity_approval["placements"], deadline=deadline)
        self._deadline(deadline)

    def _catalog(self, request, receipt, deadline, *, connected=False):
        self._deadline(deadline)
        value = self.backend.observe(request, deadline=deadline, connected=connected)
        require(all(value[k] == receipt["database"][k] for k in ("oid", "name", "owner", "tablespace", "cluster")),
                "割当DBのOID/生成識別が変更されました")
        self._deadline(deadline)
        return value

    def _allocated(self, connection, request, receipt, *, generation_held):
        operation = request["operationId"]
        token = receipt["token"]
        fingerprint = digest(canonical(dict(requestSha256=receipt["operation"]["requestSha256"],
            token=token, capacityConfirmationSha256=receipt["capacityConfirmationSha256"])))
        allocated = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation,)).fetchone()
        journal = self.registry.root / "manager/operations" / ("pg-" + operation)
        require(allocated is not None and allocated["command"] == "pg-allocate-" + request["purpose"]
                and allocated["instance"] == token["instanceId"] and allocated["fingerprint"] == fingerprint
                and allocated["status"] == "COMPLETED"
                and json.loads(allocated["response"]) == dict(receiptSha256=digest(canonical(receipt)), journal=str(journal),
                    **({"receiptFile": "adopted-receipt.json"} if receipt["state"] == "ADOPTED" else {})),
                "元の完了済み割当/receipt参照が変更されました")
        references = {"pg-database:" + self.capacity_approval["cluster_reference"] + ":" + request["databaseName"]}
        if generation_held:
            references.add("pg-generation:" + token["instanceId"] + ":" + request["target"]["generation"])
        held = connection.execute("SELECT * FROM reservations WHERE operation=?", (operation,)).fetchall()
        require({r["reference"] for r in held} == references and len(held) == len(references)
                and all(r["instance"] == token["instanceId"] and r["lease"] == token["leaseId"]
                        and r["epoch"] == token["epoch"] for r in held), "元のDB/generation予約が変更されました")

    def _preparing(self, connection, token, old, operation, fingerprint, request, receipt, *, allow_recovery=False):
        row = self._row(connection, token, old, allow_recovery=allow_recovery)
        require(row["state"] == "PREPARING" and row["pending"] == old["pending"] + 1, "元prepareのstate/pendingが変更されました")
        item = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation,)).fetchone()
        require(item is not None and item["command"] == "prepare" and item["instance"] == old["id"]
                and item["fingerprint"] == fingerprint and item["status"] == "PENDING", "元prepare操作が変更されました")
        self._allocated(connection, request, receipt, generation_held=True)
        return row

    def _unchanged_allocation(self, request, receipt):
        current_request, current_receipt = self._allocation(request["operationId"])
        require(current_request == request and current_receipt == receipt, "元割当の要求/receiptがI/O中に変更されました")

    def _row(self, connection, token, original=None, *, allow_recovery=False):
        row = dict(self.registry._instance(connection, token["instanceId"]))
        self.registry._token(row, token, allow_recovery=allow_recovery)
        if original is not None:
            require(all(row[k] == original[k] for k in ("lease", "epoch", "generation", "run_id", "artifact")), "元の世代/貸出が変更されました")
        require(not row["writers"] and not row["children"], "writer/childが残っています")
        return row

    def prepare(self, payload, operation, *, dry_run=False, initial_data=None, deadline=None, allow_recovery=False):
        """既存generationは上書きせず、S3のworld実体を移動せずに世代を完成させる。"""
        allocation = payload["allocationOperationId"]
        request, receipt = self._allocation(allocation)
        token = {k: payload[k] for k in ("instanceId", "leaseId", "epoch", "expectedGeneration")}
        require(token == receipt["token"] and payload["generationId"] == request["target"]["generation"]
                and payload["artifactId"] == request["artifactId"], "元割当のtoken/世代と一致しません")
        generation = Path(request["worldRoot"]).parent
        active = generation.parent.parent / "active.json"
        plain_path(active)
        with self.registry.transaction(read_only=True) as connection:
            old = self._row(connection, token, allow_recovery=allow_recovery)
            if allow_recovery:
                require(request["purpose"] == "RESTORE_EMPTY" and old["generation"] is not None
                        and old["state"] == "RECOVERY_REQUIRED" and old["pending"] in (0, 1),
                        "異常枠復旧のprepareは既存世代のRESTORE_EMPTYだけです")
            else:
                require(old["state"] == "LEASED_STOPPED" and not old["pending"], "停止済み枠が必要です")
        replacing = old["generation"] is not None
        require(not replacing or request["purpose"] == "RESTORE_EMPTY", "既存世代の置換はRESTORE_EMPTYだけです")
        if replacing:
            self.registry.runtime._active_generation(old)
        else:
            require(not active.exists(), "未登録のactive世代を上書きできません")
        old_active = regular_bytes(active) if replacing else None
        bundle = self.registry.root / "artifacts" / request["artifactId"]
        manifest = verify_bundle(bundle)
        require(manifest["layoutId"] == POSTGRESQL_LAYOUT_ID and manifest["schemaVersion"] == 3, "PG bundleが必要です")
        require(payload["acceptEula"] is True, "EULA同意が必要です")
        local_deadline = time.monotonic() + self.prepare_timeout_seconds
        deadline = local_deadline if deadline is None else min(local_deadline, deadline)
        self._deadline(deadline)
        if dry_run: return dict(dryRun=True, wouldExecute="prepare", instanceId=old["id"])
        journal = self.registry.generation._journal(operation)
        require(not journal.exists() and not (generation / "generation.json").exists(), "既存又は失敗世代を再使用できません")
        fingerprint = digest(canonical(dict(command="prepare", payload=payload)))
        intent = dict(operationId=operation, command="prepare", fingerprint=fingerprint,
                      payload=payload, old=old, allocationReceiptSha256=digest(canonical(receipt)))
        with self.registry.resource_use():
            with self.registry.transaction() as connection:
                current = self._row(connection, token, old, allow_recovery=allow_recovery)
                require(current["state"] == old["state"] and current["pending"] == old["pending"],
                        "prepare予約前に停止状態が変わりました")
                self._allocated(connection, request, receipt, generation_held=True)
                connection.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)", (operation, fingerprint, "prepare", old["id"], "PENDING", json.dumps(intent)))
                connection.execute("UPDATE instances SET pending=pending+1,state='PREPARING' WHERE id=?", (old["id"],))
            try:
                storage.mkdir(journal)
                storage.write(journal / "requested.json", canonical(intent))
                self._capacity(request, receipt, deadline)
                self._catalog(request, receipt, deadline)
                for item in manifest["files"]:
                    raw = regular_bytes(bundle / item["path"])
                    require(digest(raw) == item["sha256"], "runtimeコピー元が変更されました")
                    self.registry.generation._write_tree(generation, "runtime/" + item["path"], raw)
                    if os.name != "nt" and (bundle / item["path"]).stat().st_mode & 0o100:
                        make_private(generation / "runtime" / item["path"], executable=True)
                        storage.flush(generation / "runtime" / item["path"])
                for name in ("runtime.json", "COMPLETE"):
                    self.registry.generation._write_tree(generation, "runtime/" + name, regular_bytes(bundle / name))
                declaration = next(d for d in self.registry.inventory["instances"] if d["instanceId"] == old["id"])
                import secrets
                from .snapshot_data import properties
                values = properties(initial_data["server.properties"]) if initial_data is not None else {"level-seed": payload["seed"]}
                require(values.get("level-name", "world") == "world", "復元設定のworld名が一致しません")
                values.update({"level-name": "world", "server-ip": declaration["minecraftBind"],
                    "server-port": declaration["ports"]["minecraft"], "enable-rcon": "true", "rcon.port": declaration["ports"]["rcon"],
                    "rcon.password": secrets.token_hex(24), "online-mode": "true", "enable-query": "false"})
                write = self.registry.generation._write_tree
                write(generation, "server.properties", "".join(f"{k}={v}\n" for k,v in sorted(values.items())).encode())
                write(generation, "eula.txt", b"eula=true\n")
                write(generation, "config/SushiEricServerMod/management/config.yml", f"port: {declaration['ports']['management']}\n".encode())
                if initial_data is not None:
                    for name, raw in initial_data.items():
                        if name not in {"server.properties", "config/SushiEricServerMod/management/config.yml"}:
                            write(generation, name, raw)
                shop = generation / "config/SushiEricServerMod/shop_data"
                if request["purpose"] == "NEW_GAME": storage.mkdir(shop)
                else: require(shop.is_dir(), "採用済みshopがありません")
                settings = dict(format=1, connectionReference=self.backend.connection_reference, **request["target"],
                    worldRoot=request["worldRoot"], ownershipDirectory=request["ownershipDirectory"], operationId=allocation,
                    requestSha256=receipt["operation"]["requestSha256"], capacityConfirmationSha256=receipt["capacityConfirmationSha256"],
                    ownerRole=request["ownerRole"], connection=self.game["connection"], secretRoot=self.game["secretRoot"], secretFile=self.game["secretFile"])
                lookup = self.backend.runtime_host("lookup", settings, shop=shop, deadline=deadline)
                approve_settings(canonical(lookup), digest(canonical(lookup)), binding=receipt["data"]["status"]["state"]["binding"],
                    connection=self.game["connection"], data_roots=[self.registry.root])
                observed = self.backend.runtime_host("probe", lookup, deadline=deadline)
                require(observed["phase"]["type"] == ("new_game" if request["purpose"] == "NEW_GAME" else "game_saved")
                        and observed == receipt["data"]["status"]["state"], "初回記録が変更されています")
                self._capacity(request, receipt, deadline)
                self._catalog(request, receipt, deadline)
                require(verify_bundle(generation / "runtime") == manifest, "配置したruntimeが元bundleと一致しません")
                write(generation, "postgresql.json", canonical(lookup))
                record = dict(version=2, generationId=payload["generationId"], artifactId=payload["artifactId"], layoutId=POSTGRESQL_LAYOUT_ID,
                    operationId=operation, allocationOperationId=allocation, allocationReceiptSha256=digest(canonical(receipt)),
                    database=lookup["binding"], postgresSettingsSha256=digest(canonical(lookup)), files=_files(generation))
                write(generation, "generation.json", canonical(record))
                self.registry.generation._marker(journal, "prepared", dict(recordHash=digest(canonical(record))))
                root = generation.parent.parent
                if not (root / "staging").exists(): storage.mkdir(root / "staging")
                result = dict(instanceId=old["id"], generation=payload["generationId"], artifactId=payload["artifactId"],
                    prepared=True, snapshotClean=False, operationId=operation)
                self._unchanged_allocation(request, receipt)
                require((regular_bytes(active) if active.exists() else None) == old_active, "切替前に別activeが公開されました")
                with self.registry.transaction() as connection:
                    self._preparing(connection, token, old, operation, fingerprint, request, receipt, allow_recovery=allow_recovery)
                self._deadline(deadline)
                self.registry.generation._switch(root, operation, dict(version=1, generationId=payload["generationId"], artifactId=payload["artifactId"]))
                self._capacity(request, receipt, deadline)
                self._catalog(request, receipt, deadline)
                self._unchanged_allocation(request, receipt)
                with self.registry.transaction() as connection:
                    self._preparing(connection, token, old, operation, fingerprint, request, receipt, allow_recovery=allow_recovery)
                    self._deadline(deadline)
                    connection.execute("UPDATE instances SET generation=?,artifact=?,generation_bound=1,state='READY',pending=0,run_id=NULL,runtime_proof=NULL,clean_proof=NULL WHERE id=?",
                                       (payload["generationId"], payload["artifactId"], old["id"]))
                    connection.execute("UPDATE runtime_operations SET status='COMPLETED',response=? WHERE id=?", (json.dumps(result), operation))
                    connection.execute("DELETE FROM reservations WHERE operation=? AND reference=?",
                        (allocation, "pg-generation:" + old["id"] + ":" + payload["generationId"]))
                self.registry.generation._marker(journal, "committed", result)
                self._deadline(deadline)
                return result
            except BaseException:
                with self.registry.transaction() as connection:
                    connection.execute("UPDATE runtime_operations SET status='RECOVERY_REQUIRED' WHERE id=? AND fingerprint=?",
                                       (operation, fingerprint))
                    current = dict(self.registry._instance(connection, old["id"]))
                    if (all(current[k] == old[k] for k in ("lease", "epoch")) and current["run_id"] in (old["run_id"], None)
                            and current["generation"] in (old["generation"], payload["generationId"])):
                        connection.execute("UPDATE instances SET state='RECOVERY_REQUIRED',pending=MAX(pending,1) WHERE id=?", (old["id"],))
                raise

    def settings(self, row, generation):
        require(generation == self.registry.runtime._paths(row["id"]) / "generations" / row["generation"],
                "PG世代の実行rootが一致しません")
        record = json.loads(regular_bytes(generation / "generation.json"))
        self.registry.generation.check_active(row, record)
        require(record["version"] == 2 and record["layoutId"] == POSTGRESQL_LAYOUT_ID, "PG世代が必要です")
        raw = regular_bytes(generation / "postgresql.json")
        value = approve_settings(raw, record["postgresSettingsSha256"], binding=record["database"],
            connection=self.game["connection"], data_roots=[self.registry.root])
        request, receipt = self._allocation(record["allocationOperationId"])
        require(digest(canonical(receipt)) == record["allocationReceiptSha256"] and request["artifactId"] == row["artifact"]
                and row["generation"] == request["target"]["generation"] == record["generationId"]
                and value["allocationOperationId"] == request["operationId"]
                and value["allocationRequestSha256"] == receipt["operation"]["requestSha256"]
                and value["capacityConfirmationSha256"] == receipt["capacityConfirmationSha256"]
                and value["secretRoot"] == self.game["secretRoot"] and value["secretFile"] == self.game["secretFile"]
                and value["binding"] == receipt["data"]["status"]["state"]["binding"]
                and value["shop"]["root"] == str(generation / "config/SushiEricServerMod/shop_data"),
                "世代と割当/独立接続slotが一致しません")
        with self.registry.transaction(read_only=True) as connection:
            self._allocated(connection, request, receipt, generation_held=False)
        return value, request

    def stopped(self, row, generation, deadline, *, capacity=True):
        settings, request = self.settings(row, generation)
        state = self.backend.runtime_host("probe", settings, deadline=deadline)
        require(state["phase"]["type"] in ("new_game", "game_saved", "offline_edited", "maintenance_complete"), "dirty/live worldは開始できません")
        _, receipt = self._allocation(settings["allocationOperationId"])
        require(state["binding"] == settings["binding"], "正常記録のbindingが変更されました")
        if state["phase"]["type"] == "new_game":
            require(state == receipt["data"]["status"]["state"], "初回記録が元割当から変更されました")
        else:
            require((receipt["state"] == "ADOPTED" and state == receipt["data"]["status"]["state"])
                    or state["stateRevision"] > receipt["data"]["status"]["state"]["stateRevision"],
                    "正常保存のrevisionが進んでいません")
        if capacity:
            self._capacity(request, receipt, deadline)
        else:
            self._deadline(deadline)
            self.backend.verify_placement(self.capacity_approval["placements"], deadline=deadline)
        self._catalog(request, receipt, deadline)
        return state

    def finish_stop(self, row, generation, deadline, expected_save_request):
        """終了した元Mの保存要求と公開正常保存記録を一致させる。"""
        state = self.stopped(row, generation, deadline, capacity=False)
        require(state["phase"]["type"] == "game_saved"
                and state["phase"]["evidence"]["request"] == expected_save_request,
                "PG正常保存が元Mの保存要求と一致しません")
        return state

    def grant(self, token, context, deadline, *, verify):
        """認証済みHELLOと独立承認の照合後にのみ、元STARTINGへのCONNECTを解放する。"""
        with self.registry.transaction(read_only=True) as connection:
            old = self._row(connection, token)
            gate = verify(connection)
            require(old["state"] == "STARTING" and old["pending"] == 1 and gate["gate"] == "CLOSED", "元の閉門start予約が必要です")
        generation = self.registry.runtime._paths(old["id"]) / "generations" / old["generation"]
        self.stopped(old, generation, deadline)
        settings, request = self.settings(old, generation)
        from .mod_control_wire import decode_descriptor
        descriptor_raw = context["descriptorJson"].encode("utf-8")
        descriptor = decode_descriptor(descriptor_raw)
        require(descriptor["database"] == settings["binding"] and descriptor["postgresSettingsSha256"] == digest(canonical(settings))
                and descriptor["managementRoot"] == str(self.registry.root)
                and descriptor["instanceId"] == old["id"] and descriptor["leaseId"] == old["lease"]
                and descriptor["epoch"] == old["epoch"] and descriptor["generationId"] == old["generation"]
                and descriptor["runtimeRunId"] == old["run_id"] and gate["descriptor_hash"] == digest(descriptor_raw),
                "startの元descriptorと独立PG設定が一致しません")
        with self.registry.transaction(read_only=True) as connection:
            self._row(connection, token, old)
            require(verify(connection) == gate, "元start予約が変更されました")
        _, receipt = self._allocation(settings["allocationOperationId"])
        self._capacity(request, receipt, deadline)
        self._catalog(request, receipt, deadline)
        leaf = self.registry.root / "manager/control" / old["run_id"]
        intent = dict(version=1, token=token, runId=old["run_id"], descriptorSha256=digest(descriptor_raw),
            allocationOperationId=request["operationId"], allocationRequestSha256=receipt["operation"]["requestSha256"],
            capacityConfirmationSha256=receipt["capacityConfirmationSha256"], database=receipt["database"])
        # 一度でも送信を試みたrunは再適用しない。完了応答前の失敗も原本を残す。
        from .runtime_control import write_json
        write_json(leaf / "postgresql-connect-attempt.json", intent)
        try:
            observed = self.backend.runtime_connect(request, True, expected_database=receipt["database"], deadline=deadline)
            self._capacity(request, receipt, deadline)
            self._catalog(request, receipt, deadline, connected=True)
            self._unchanged_allocation(request, receipt)
            require(all(observed[k] == receipt["database"][k] for k in ("oid", "name", "owner", "tablespace", "cluster")),
                    "CONNECT解放先が元割当と一致しません")
            with self.registry.transaction(read_only=True) as connection:
                current = self._row(connection, token, old)
                require(current["state"] == "STARTING" and current["pending"] == 1
                        and verify(connection) == gate, "CONNECT後の元start予約が変更されました")
                self._allocated(connection, request, receipt, generation_held=False)
                self._deadline(deadline)
            write_json(leaf / "postgresql-connect-confirmed.json", dict(intent, database=observed))
            self._deadline(deadline)
        except BaseException:
            with self.registry.transaction() as connection:
                connection.execute("UPDATE runtime_operations SET status='RECOVERY_REQUIRED' WHERE id=? AND fingerprint=? AND status='PENDING'",
                    (gate["start_operation"], gate["start_fingerprint"]))
                current = dict(self.registry._instance(connection, old["id"]))
                if all(current[k] == old[k] for k in ("lease", "epoch", "generation", "run_id", "artifact")):
                    connection.execute("UPDATE instances SET state='RECOVERY_REQUIRED',pending=MAX(pending,1) WHERE id=?", (old["id"],))
            raise

    def revoke(self, row, generation, deadline):
        """元DBの同一性を確認して閉門する。停止は古い容量確認で妨げない。"""
        from .mod_control_startup import _admission
        def held(connection):
            current = dict(self.registry._instance(connection, row["id"]))
            require(all(current[k] == row[k] for k in ("lease", "epoch", "generation", "run_id", "artifact"))
                    and current["state"] == "STOPPING" and current["pending"] == 1,
                    "閉門の元run/停止予約が変更されました")
            gate = _admission(connection, current)
            require(gate["gate"] == "BLOCKED", "閉門の受付gateが変更されました")
            return gate
        with self.registry.transaction(read_only=True) as connection:
            gate = held(connection)
        settings, request = self.settings(row, generation)
        _, receipt = self._allocation(settings["allocationOperationId"])
        self._deadline(deadline)
        self.backend.verify_placement(self.capacity_approval["placements"], deadline=deadline)
        self._catalog(request, receipt, deadline, connected=None)
        self.backend.runtime_connect(request, False, expected_database=receipt["database"], deadline=deadline)
        self._catalog(request, receipt, deadline)
        with self.registry.transaction(read_only=True) as connection:
            require(held(connection) == gate, "閉門後の元gateが変更されました")
            self._deadline(deadline)

    @contextmanager
    def launch_guard(self, session):
        """非秘密settingsコピーとroot外secret/passfileをM生成・BOUNDまで保持する。"""
        from .postgresql_context import approve_context
        from .postgresql_secrets import private_file, credentials
        descriptor = session["descriptor"]
        path = Path(session["launch"]["postgresSettings"])
        roots = [self.registry.root, descriptor["worldRoot"], descriptor["shopDirectory"], session["launch"]["bundle"]]
        # control leafは非秘密参照の公開slot。秘密readerのroot外制約は秘密本体へ適用する。
        with private_file(path.parent, path, data_roots=roots[1:]) as raw:
            settings = approve_context(session["raw"], raw, binding=descriptor["database"], connection=self.game["connection"], data_roots=roots)
            require(settings["secretRoot"] == self.game["secretRoot"] and settings["secretFile"] == self.game["secretFile"],
                    "独立game秘密slotが一致しません")
            with credentials(settings, self.game["passfile"], data_roots=roots):
                yield
