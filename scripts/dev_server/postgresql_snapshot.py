"""正常停止したPG世代からData媒体とportable追加fileを一組で採取する。"""

from copy import deepcopy
import json
import os
from pathlib import Path
import time

from .build_inputs import canonical, digest, regular_bytes
from .contracts import POSTGRESQL_LAYOUT_ID, ROOT_FILES, _unique_files, validate
from .local_ipc import make_private, plain_path, require_private
from .postgresql_context import canonical_uuid, fields, require
from .postgresql_media import verify_snapshot_files, _file
from .postgresql_snapshot_capacity import verify_snapshot_capacity
from .registry import identifier
from .runtime_bundle import verify_bundle, _files
from .snapshot_data import collect, entry, transform
from . import storage


def verify_pg_snapshot(path, backend, *, expected_hash, deadline):
    """登録hashと公開Data検証を両方要求する。旧snapshotとは別の媒体版を使う。"""
    require_private(path, directory=True)
    require({p.name for p in path.iterdir()} == {"data", "evidence", "postgresql", "manifest.json", "COMPLETE"},
            "PG媒体のroot集合が一致しません")
    raw = regular_bytes(path / "manifest.json", maximum=16 * 1024 * 1024)
    require(digest(raw) == expected_hash and regular_bytes(path / "COMPLETE") == expected_hash.encode("ascii"),
            "PG媒体の完成hashが一致しません")
    from .mod_control_wire import _json
    manifest = _json(raw)
    fields(manifest, {"schemaVersion", "snapshotId", "operationId", "requestSha256", "generation", "artifactId",
                      "layout", "cleanStop", "postgresql", "files", "evidence"})
    require(type(manifest["schemaVersion"]) is int and manifest["schemaVersion"] == 2
            and manifest["layout"]["layoutId"] == POSTGRESQL_LAYOUT_ID, "PG媒体版が一致しません")
    validate("dataLayout", manifest["layout"])
    identifier(manifest["snapshotId"], "snapshotId")
    canonical_uuid(manifest["operationId"])
    pg = manifest["postgresql"]
    fields(pg, {"manifestSha256", "planSha256", "capacityConfirmationSha256", "runtime", "tools", "database", "completedStatusSha256"})
    require(pg["runtime"] == backend.runtime(deadline) and pg["tools"] == backend.backend.tools["files"]
            and manifest["artifactId"] == backend.backend.artifact_id, "媒体の固定runtime/toolが一致しません")
    _unique_files(manifest["files"], "files")
    require({item["path"] for item in manifest["files"]} >= ROOT_FILES, "必須のroot fileが欠落しています")
    require(_files(path / "data") == manifest["files"], "追加fileの集合・hashが一致しません")
    for item in manifest["files"]:
        require(item["path"] in ROOT_FILES
                or item["path"].startswith("config/SushiEricServerMod/"), "追加fileのrootが不正です")
        require(not item["path"].startswith("config/SushiEricServerMod/shop_data/"), "shopを追加fileへ混在できません")
    inner = backend.verify(path / "postgresql", pg["manifestSha256"], pg["runtime"], deadline=deadline)
    operation = path / "postgresql/.snapshot-operation"
    plain_path(operation)
    require({p.name for p in operation.iterdir()} == {"plan.json"}
            and digest(regular_bytes(operation / "plan.json")) == pg["planSha256"], "公開plan参照が一致しません")
    plan = inner["plan"]
    require(plan["source"]["state"]["binding"]["generation"] == manifest["generation"]
            and plan["source"]["state"]["phase"]["request"]["operationId"] == manifest["operationId"]
            and plan["source"]["state"]["phase"]["request"]["requestSha256"] == manifest["requestSha256"],
            "媒体の元要求・世代が一致しません")
    require(_files(path / "evidence") == manifest["evidence"]
            and {item["path"] for item in manifest["evidence"]}
            == {"source-point.json", "completed-point.json", "stop-proof.json", "save-request.json", "save-response.json"},
            "正常停止の不変証拠が一致しません")
    source_raw = regular_bytes(path / "evidence/source-point.json")
    completed_raw = regular_bytes(path / "evidence/completed-point.json")
    completed = json.loads(completed_raw)
    request = plan["source"]["state"]["phase"]["request"]
    require(digest(source_raw) == request["sourceSha256"]
            and digest(completed_raw) == pg["completedStatusSha256"]
            and completed["binding"] == plan["source"]["state"]["binding"]
            and completed["phase"]["type"] == "maintenance_complete"
            and completed["phase"]["request"] == request
            and completed["phase"]["resultSha256"] == pg["manifestSha256"]
            and digest(regular_bytes(path / "evidence/stop-proof.json")) == manifest["cleanStop"]["proofHash"],
            "正常停止点・採取完了記録の束縛が一致しません")
    for directory, dirs, names in os.walk(path, followlinks=False):
        require_private(Path(directory), directory=True)
        for name in dirs:
            require_private(Path(directory) / name, directory=True)
        for name in names:
            file = Path(directory) / name
            plain_path(file)
            require(file.is_file() and file.stat().st_nlink == 1, "媒体は独立通常fileだけを扱います")
            require_private(file)
    return manifest


class PostgresqlSnapshot:
    """独立承認されたbackend/容量だけを使用する。I/OはRegistry transaction外で実行する。"""

    def __init__(self, control, backend, *, capacity_raw, capacity_sha256, capacity_approval, timeout_seconds, backup_directory=None):
        self.control, self.registry, self.backend = control, control.registry, backend
        self.capacity_raw, self.capacity_sha256 = capacity_raw, capacity_sha256
        self.capacity_approval = deepcopy(capacity_approval)
        require(type(timeout_seconds) is int and 0 < timeout_seconds <= 2147483647, "採取期限の独立指定が必要です")
        self.timeout_seconds = timeout_seconds
        self.backup_directory = Path(backup_directory) if backup_directory is not None else None

    def _capacity(self, operation, size):
        verify_snapshot_capacity(self.capacity_raw, self.capacity_sha256, operation=operation,
            media_root=self.registry.root / "snapshots", minimum_file_bytes=size,
            now_ms=int(time.time() * 1000), approval=self.capacity_approval)

    def _saved(self, row, state):
        from . import mod_control_wire as wire
        from .mod_control_operations import _frame
        proof = json.loads(row["runtime_proof"])
        saved = proof.get("managedSave")
        require(saved is not None, "PGの認証済み正常保存要求が必要です")
        with self.registry.transaction(read_only=True) as c:
            record = c.execute("SELECT * FROM runtime_operations WHERE id=?", (saved["operationId"],)).fetchone()
            require(record is not None and record["command"] == "mod-control/SAVE_REQUESTED"
                    and record["instance"] == row["id"] and record["status"] == "COMPLETED"
                    and record["fingerprint"] == saved["requestBodySha256"], "元Mの保存原文正本が一致しません")
            raw = json.loads(record["response"])
        request_raw, response_raw = raw["requestBodyUtf8"].encode(), raw["responseBodyUtf8"].encode()
        require(digest(request_raw) == saved["requestBodySha256"] and digest(response_raw) == saved["responseBodySha256"],
                "元Mの保存要求/応答hashが一致しません")
        message = wire.decode_frame_v3(_frame(raw["requestBodyUtf8"]))
        response = wire.correlate_response_v3(_frame(raw["requestBodyUtf8"]), _frame(raw["responseBodyUtf8"]))
        require(message["phase"] == "SAVE_REQUESTED" and response["phase"] == "COMPLETION"
                and message["descriptorSha256"] == saved["descriptorSha256"], "元Mの保存相関が一致しません")
        requested = wire._inner(message["payload"], "requestJson", "requestSha256")["request"]
        phase = state["phase"]
        game = phase if phase["type"] == "game_saved" else (
            phase["gameSaved"] if phase["type"] == "offline_edited" else phase["request"]["gameSaved"])
        require(game["evidence"]["request"] == requested, "元Mの正常保存と採取元正常点が一致しません")
        return request_raw, response_raw

    def capture(self, payload, operation_id, *, dry_run=False):
        """元正常点から新規媒体を採取して登録結果を返す。失敗時は原本/途中媒体/予約を保持する。"""
        canonical_uuid(operation_id)
        require(payload["action"] == "create", "PG媒体のcandidateは未対応です")
        identifier(payload["snapshotId"], "snapshotId")
        deadline = time.monotonic() + self.timeout_seconds
        row, generation, run, saved = self.control._clean(payload)
        pg = self.registry.runtime.postgresql[row["id"]]
        settings, request = pg.settings(row, generation)
        require(all(settings[key] == self.backend.settings[key] for key in
                    ("binding", "shop", "allocationOperationId", "allocationRequestSha256", "capacityConfirmationSha256")),
                "停止世代/由来と独立採取設定が一致しません")
        require(self.backend.settings["connection"]["database"] == request["databaseName"]
                and self.backend.settings["connection"]["role"] == request["maintenanceRole"],
                "採取先DB/roleが元割当と一致しません")
        self.backend.approve_roots([self.registry.root, generation])
        runtime = self.backend.runtime(deadline)
        point = regular_bytes(Path(settings["binding"]["worldRoot"]) / "sushieric/run-state-v2/current.json",
                              maximum=16 * 1024 * 1024)
        from .mod_control_wire import _json
        state = _json(point) if dry_run else pg.stopped(row, generation, deadline, capacity=False)
        require(state["binding"] == settings["binding"] and _json(point) == state, "元currentと公開停止点が一致しません")
        require(state["phase"]["type"] in ("game_saved", "offline_edited", "maintenance_complete"),
                "正常ゲーム保存前から採取できません")
        save_request, save_response = self._saved(row, state)
        layout, sources = collect(generation, postgresql=True)
        _unique_files(sources, "source")
        require(generation / layout["roots"]["world"] == Path(settings["binding"]["worldRoot"])
                and Path(settings["shop"]["root"]) == generation / "config/SushiEricServerMod/shop_data",
                "PG媒体のworld/shop rootが一致しません")
        artifact = verify_bundle(generation / "runtime")
        require(artifact["schemaVersion"] == 3 and artifact["layoutId"] == POSTGRESQL_LAYOUT_ID
                and artifact == verify_bundle(self.registry.root / "artifacts" / row["artifact"])
                and artifact["artifactId"] == row["artifact"] == self.backend.backend.artifact_id
                and digest(regular_bytes(generation / "runtime/runtime.json")) == run["manifestHash"],
                "元停止runtimeが変更されています")
        fingerprint = digest(canonical(payload))
        binding = settings["binding"]
        operation = dict(purpose="SNAPSHOT", operationId=operation_id, requestSha256=fingerprint,
            target={k: binding[k] for k in ("deploymentUuid", "databaseUuid", "worldUuid", "generation")}, snapshotSha256=None)
        self._capacity(operation, sum(item["size"] for item in sources))
        self.backend.backend.verify_placement(self.capacity_approval["placements"], deadline=deadline)
        catalog = self.backend.backend.observe(request, deadline=deadline)
        _, receipt = pg._allocation(settings["allocationOperationId"])
        require(all(catalog[k] == receipt["database"][k] for k in ("oid", "name", "owner", "tablespace", "cluster")),
                "採取DBが元割当と一致しません")
        if dry_run:
            return dict(dryRun=True, wouldExecute="postgresql-snapshot-create", snapshotId=payload["snapshotId"])
        root = self.registry.root / "snapshots"
        staging, destination = root / (".staging-" + operation_id), root / payload["snapshotId"]
        journal = self.registry.root / "manager/operations" / ("snapshot-" + operation_id)
        for path in (staging, destination, journal):
            plain_path(path)
            require(not path.exists(), "既存又は失敗した媒体/journalを再利用できません")
        references = {"artifact:" + row["artifact"], "generation:" + row["generation"], "snapshot:" + payload["snapshotId"],
                      "pg-cluster:" + self.capacity_approval["cluster_reference"],
                      "pg-generation:" + row["id"] + ":" + row["generation"]}

        def check():
            require(time.monotonic() < deadline, "採取期限を超過しました")
            current, actual_generation, actual_run, actual_saved = self.control._clean(payload, copying=True)
            require(all(current[k] == row[k] for k in ("lease", "epoch", "generation", "run_id", "artifact"))
                    and actual_generation == generation and actual_run == run and actual_saved == saved,
                    "元lease/epoch/run/generation又は正常保存証拠が変更されました")
            with self.registry.transaction(read_only=True) as c:
                held = c.execute("SELECT * FROM reservations WHERE operation=?", (operation_id,)).fetchall()
                item = c.execute("SELECT * FROM snapshot_operations WHERE id=?", (operation_id,)).fetchone()
                require(item is not None and item["status"] == "PENDING" and item["fingerprint"] == fingerprint
                        and {r["reference"] for r in held} == references and len(held) == len(references)
                        and all(r["instance"] == row["id"] and r["lease"] == row["lease"] and r["epoch"] == row["epoch"] for r in held),
                        "元採取操作又は予約が変更されました")
            require(regular_bytes(journal / "request.json") == canonical(payload)
                    and regular_bytes(journal / "capacity.json") == self.capacity_raw
                    and regular_bytes(journal / "source-point.json") == point, "元要求・容量・正常点の原bytesが変更されました")
            self._capacity(operation, sum(item["size"] for item in sources))
            self.backend.backend.verify_placement(self.capacity_approval["placements"], deadline=deadline)
            require(self.backend.backend.observe(request, deadline=deadline) == catalog, "採取DBの実体/CONNECTが変更されました")
            require(collect(generation, postgresql=True) == (layout, sources), "採取中に追加fileが変更されました")
            require(self._saved(current, state) == (save_request, save_response), "採取中に元Mの保存原文が変更されました")

        with self.registry.transaction() as c:
            current = dict(self.registry._instance(c, row["id"]))
            self.registry._token(current, payload)
            require(all(current[k] == row[k] for k in ("state", "pending", "generation", "run_id", "artifact"))
                    and not current["writers"] and not current["children"], "採取予約前に元rowが変更されました")
            for table in ("operations", "runtime_operations", "writer_operations", "reference_operations", "snapshot_operations"):
                require(not c.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation_id,)).fetchone(), "記録済み操作は再実行できません")
            require(not c.execute("SELECT 1 FROM snapshots WHERE id=?", (payload["snapshotId"],)).fetchone(), "既存snapshotです")
            for reference in sorted(references):
                require(not c.execute("SELECT 1 FROM reservations WHERE reference=?", (reference,)).fetchone(), "媒体又はclusterが使用中です")
                c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)", (operation_id, reference, row["id"], row["lease"], row["epoch"]))
            c.execute("INSERT INTO snapshot_operations VALUES(?,?,?,?,?)", (operation_id, fingerprint, row["id"], "PENDING", "{}"))
            c.execute("UPDATE instances SET state='SNAPSHOTTING',pending=1,clean_proof=NULL WHERE id=?", (row["id"],))
        try:
            storage.mkdir(journal)
            storage.write(journal / "request.json", canonical(payload))
            storage.write(journal / "capacity.json", self.capacity_raw)
            storage.write(journal / "source-point.json", point)
            storage.mkdir(staging)
            storage.mkdir(staging / "data")
            storage.mkdir(staging / "evidence")
            proof_raw = regular_bytes(Path(run["proofPath"]))
            require(digest(proof_raw) == run["proofHash"], "元Mの正常保存proofが一致しません")
            evidence = {"source-point.json": point, "stop-proof.json": proof_raw,
                        "save-request.json": save_request, "save-response.json": save_response}
            for name, raw in evidence.items(): storage.write(staging / "evidence" / name, raw)
            storage.mkdir(staging / "postgresql")
            maintenance = dict(request, runtimeRole=request["maintenanceRole"])
            # 元OIDを照合する既存CONNECT境界をmaintenance roleだけへ適用する。
            self.backend.backend.runtime_connect(maintenance, True, expected_database=catalog, deadline=deadline)
            try:
                with self.backend.session(staging / "postgresql", point, operation_id, fingerprint, runtime, deadline=deadline) as (plan, plan_hash):
                    require(plan["source"]["state"]["binding"] == binding and plan["shop"] == settings["shop"],
                            "公開planのworld/shopが独立設定と一致しません")
                    check()
                    self._capacity(operation, sum(item["size"] for item in sources) +
                        sum(item.get("bytes", 0) for files in (plan["worldFiles"], plan["shopFiles"]) for item in files.values()))
                    verify_snapshot_files(Path(binding["worldRoot"]), Path(settings["shop"]["root"]), plan)
                    for name, source, entries in (("world", Path(binding["worldRoot"]), plan["worldFiles"]),
                                                   ("shop_data", Path(settings["shop"]["root"]), plan["shopFiles"])):
                        target = staging / "postgresql" / name
                        storage.mkdir(target)
                        for relative, item in sorted(entries.items()):
                            self.backend.check(deadline)
                            if item["type"] == "directory":
                                storage.mkdir(target / relative)
                            else:
                                storage.copy(source / relative, target / relative)
                                make_private(target / relative)
                                require(_file(target / relative) == item, "コピー後のfileが公開planと一致しません")
                    copied = []
                    for item in sources:
                        self.backend.check(deadline)
                        raw = regular_bytes(generation / item["path"])
                        require(entry(item["path"], raw) == item, "元追加fileが変更されました")
                        raw = transform(item["path"], raw)
                        target = staging / "data" / item["path"]
                        missing, parent = [], target.parent
                        while not parent.exists():
                            missing.append(parent)
                            parent = parent.parent
                        for parent in reversed(missing): storage.mkdir(parent)
                        storage.write(target, raw)
                        copied.append(entry(item["path"], raw))
                    check()
                    self._capacity(operation, sum(item["size"] for item in sources) +
                        sum(item.get("bytes", 0) for files in (plan["worldFiles"], plan["shopFiles"]) for item in files.values()))
                    archive_proof = self.backend.archive(staging / "postgresql", deadline=deadline)
                    check()
                    tool_hash = digest(canonical(dict(tool="pg_dump", runtime=runtime, tools=self.backend.backend.tools["files"],
                        exitCode=0, archive=archive_proof)))
                    require(_file(staging / "postgresql/database.dump") == archive_proof, "採取直後のdumpが変更されました")
                    storage.write(journal / "tools.json", canonical(dict(toolResultSha256=tool_hash)))
                    inner_raw, completed_raw = self.backend.complete(tool_hash, deadline=deadline)
                    completed = json.loads(completed_raw)
                    inner = json.loads(inner_raw)
                    require(inner["dumpSha256"] == archive_proof["sha256"] and inner["dumpBytes"] == archive_proof["bytes"]
                            and inner["toolResultSha256"] == tool_hash, "Data manifestと固定toolの全出力が一致しません")
                    require(completed["binding"] == binding and completed["phase"]["type"] == "maintenance_complete"
                            and completed["phase"]["resultSha256"] == digest(inner_raw)
                            and completed["phase"]["request"] == plan["source"]["state"]["phase"]["request"],
                            "採取完了の正常記録が公開planと一致しません")
                    storage.write(journal / "completed-point.json", completed_raw)
                    storage.write(staging / "evidence/completed-point.json", completed_raw)
                    manifest = dict(schemaVersion=2, snapshotId=payload["snapshotId"], operationId=operation_id,
                        requestSha256=fingerprint, generation=row["generation"], artifactId=row["artifact"], layout=layout,
                        cleanStop=dict(instanceId=row["id"], runId=run["runId"], nonce=run["nonce"], proofHash=run["proofHash"]),
                        postgresql=dict(manifestSha256=digest(inner_raw), planSha256=plan_hash,
                            capacityConfirmationSha256=self.capacity_sha256, runtime=runtime,
                            tools=self.backend.backend.tools["files"], database=catalog, completedStatusSha256=digest(completed_raw)),
                        files=copied, evidence=_files(staging / "evidence"))
                    storage.write(staging / "manifest.json", canonical(manifest))
                    manifest_hash = digest(canonical(manifest))
                    storage.write(staging / "COMPLETE", manifest_hash.encode("ascii"))
                    verify_pg_snapshot(staging, self.backend, expected_hash=manifest_hash, deadline=deadline)
                    check()
            finally:
                self.backend.backend.runtime_connect(maintenance, False, expected_database=catalog, deadline=deadline)
            check()
            require(regular_bytes(Path(binding["worldRoot"]) / "sushieric/run-state-v2/current.json") == completed_raw,
                    "正常完了点がclose後に変更されました")
            require(verify_bundle(generation / "runtime") == artifact
                    and verify_bundle(self.registry.root / "artifacts" / row["artifact"]) == artifact, "採取中にruntimeが変更されました")
            storage.move(staging, destination)
            verify_pg_snapshot(destination, self.backend, expected_hash=manifest_hash, deadline=deadline)
            check()
            result = dict(snapshotId=payload["snapshotId"], artifactId=row["artifact"], manifestHash=manifest_hash, created=True, verified=True)
            storage.write(journal / "prepared.json", canonical(result))
            with self.registry.transaction() as c:
                current = dict(self.registry._instance(c, row["id"]))
                self.registry._token(current, payload)
                require(all(current[k] == row[k] for k in ("generation", "run_id", "artifact"))
                        and current["state"] == "SNAPSHOTTING" and current["pending"] == 1
                        and time.monotonic() < deadline, "媒体の正常確定前に元row又は期限が変更されました")
                item = c.execute("SELECT * FROM snapshot_operations WHERE id=?", (operation_id,)).fetchone()
                held = c.execute("SELECT * FROM reservations WHERE operation=?", (operation_id,)).fetchall()
                require(item is not None and item["status"] == "PENDING" and item["fingerprint"] == fingerprint
                        and {r["reference"] for r in held} == references and len(held) == len(references)
                        and all(r["instance"] == row["id"] and r["lease"] == row["lease"] and r["epoch"] == row["epoch"] for r in held),
                        "正常確定前に元操作又は予約が変更されました")
                c.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)", (payload["snapshotId"], row["artifact"], manifest_hash, operation_id, self.registry.clock()))
                c.execute("UPDATE snapshot_operations SET status='COMPLETED',response=? WHERE id=?", (json.dumps(result), operation_id))
                c.execute("UPDATE instances SET state='LEASED_STOPPED',pending=0,clean_proof=? WHERE id=?", (json.dumps(manifest["cleanStop"]), row["id"]))
                c.execute("DELETE FROM reservations WHERE operation=?", (operation_id,))
            return result
        except BaseException:
            with self.registry.transaction() as c:
                c.execute("UPDATE snapshot_operations SET status='RECOVERY_REQUIRED' WHERE id=?", (operation_id,))
                current = self.registry._instance(c, row["id"])
                if current["lease"] == row["lease"] and current["epoch"] == row["epoch"]:
                    c.execute("UPDATE instances SET state='RECOVERY_REQUIRED',pending=MAX(pending,1) WHERE id=?", (row["id"],))
            raise
