"""用途別PG割当。Registryの短い予約と実DB I/Oを分け、失敗targetを保持する。"""

from contextlib import contextmanager
from copy import deepcopy
import json
import math
from pathlib import Path
import time

from .build_inputs import canonical, digest, regular_bytes
from .contracts import absolute_path
from .local_ipc import plain_path
from .postgresql_capacity import verify_capacity, validate_operation
from .postgresql_context import canonical_uuid, fields, identifier, require, require_outside
from . import storage


def allocation_request(raw):
    """操作要求は接続参照を持たず、固定設定のDB/roleと完全照合する。"""
    from .mod_control_wire import _json
    require(type(raw) is bytes and 0 < len(raw) <= 65536, "割当要求のサイズが不正です")
    value = _json(raw)
    fields(value, {"format", "purpose", "operationId", "target", "snapshotSha256", "databaseName", "ownerRole",
                   "maintenanceRole", "runtimeRole", "worldRoot", "ownershipDirectory", "artifactId"})
    require(type(value["format"]) is int and value["format"] == 1, "未知の割当形式です")
    metadata = {name: value[name] for name in ("purpose", "operationId", "target", "snapshotSha256")}
    metadata["requestSha256"] = digest(raw)
    validate_operation(metadata)
    require(value["purpose"] in {"NEW_GAME", "RESTORE_EMPTY"}, "DB割当の用途はNEW_GAME/RESTORE_EMPTYだけです")
    for name in ("databaseName", "ownerRole", "maintenanceRole", "runtimeRole"):
        identifier(value[name])
    require(len({value[name] for name in ("ownerRole", "maintenanceRole", "runtimeRole")}) == 3,
            "所有・maintenance・game roleを分離してください")
    require(type(value["artifactId"]) is str and len(value["artifactId"]) == 64
            and all(c in "0123456789abcdef" for c in value["artifactId"]), "固定artifact参照が必要です")
    absolute_path(value["worldRoot"])
    absolute_path(value["ownershipDirectory"])
    require_outside(value["ownershipDirectory"], [value["worldRoot"]])
    return value, metadata


class PostgresqlAllocation:
    """P内部の限定入口。backendは固定公開Data/固定libpqだけを使う。

    allocateはcontext managerであり、RESTORE_EMPTYのData sessionをscope全体で保持する。
    成功receiptもstart/Ready許可ではない。close/失敗後の同target再利用は拒否する。
    """

    def __init__(self, registry, backend):
        self.registry, self.backend = registry, backend

    def _row(self, connection, token, original=None, *, allow_recovery=False):
        fields(token, {"instanceId", "leaseId", "epoch", "expectedGeneration"})
        row = self.registry._instance(connection, token["instanceId"])
        self.registry._token(row, token, allow_recovery=allow_recovery)
        allowed_states = {"RECOVERY_REQUIRED"} if allow_recovery else {"LEASED_STOPPED"}
        require(row["state"] in allowed_states and not row["writers"] and not row["children"],
                "停止済み・writerなしの貸出が必要です")
        if original is not None:
            require(all(row[name] == original[name] for name in ("lease", "epoch", "generation", "run_id", "artifact")),
                    "割当前後でRegistry正本が変更されました")
            require(row["pending"] == original["pending"] + 1, "割当のpending正本が変更されました")
        return row

    def _operation(self, connection, operation, fingerprint, status, token, references):
        row = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation,)).fetchone()
        require(row is not None and row["fingerprint"] == fingerprint and row["status"] == status,
                "元の割当操作が変更されました")
        held = connection.execute("SELECT * FROM reservations WHERE operation=?", (operation,)).fetchall()
        require({item["reference"] for item in held} == references and len(held) == 3
                and all(item["instance"] == token["instanceId"] and item["lease"] == token["leaseId"]
                        and item["epoch"] == token["epoch"] for item in held), "元の割当予約が変更されました")
        return row

    def _capacity(self, raw, sha, metadata, approval):
        return verify_capacity(raw, sha, operation=metadata, now_ms=int(time.time() * 1000), **approval)

    @contextmanager
    def allocate(self, token, request_raw, capacity_raw, capacity_sha256, *, capacity_approval, deadline, confirm_adoption=None, allow_recovery=False):
        """独立承認→Registry予約→DB作成→公開Data→前後照合→不変receipt。再試行しない。

        confirm_adoptionはRESTORE_EMPTY採用後、3予約を保持したまま最終receiptを確認する。
        例外時は正常確定・cluster解放を行わず、予約とtargetを保持する。
        """
        request, metadata = allocation_request(request_raw)
        token, approval = deepcopy(token), deepcopy(capacity_approval)
        require(confirm_adoption is None or request["purpose"] == "RESTORE_EMPTY", "採用確認はRESTORE_EMPTY専用です")
        require(not allow_recovery or request["purpose"] == "RESTORE_EMPTY", "異常枠復旧の割当はRESTORE_EMPTY専用です")
        require(type(deadline) in (int, float) and math.isfinite(deadline) and time.monotonic() < deadline, "割当期限が必要です")
        self.backend.approve(request, metadata=metadata, capacity_hash=capacity_sha256,
                             data_roots=[self.registry.root, request["worldRoot"], request["ownershipDirectory"]], deadline=deadline)
        self._capacity(capacity_raw, capacity_sha256, metadata, approval)
        world = Path(request["worldRoot"])
        expected = self.registry.root / "instances" / token["instanceId"] / "generations" / request["target"]["generation"] / "world"
        require(world == expected, "新generationのworld rootが一致しません")
        plain_path(world)
        if request["purpose"] == "NEW_GAME":
            require(not world.parent.exists(), "既存generation/失敗targetは再利用できません")
        require_outside(request["ownershipDirectory"], [self.registry.root / "instances", self.registry.root / "snapshots"])
        operation = request["operationId"]
        cluster = "pg-cluster:" + approval["cluster_reference"]
        database = "pg-database:" + approval["cluster_reference"] + ":" + request["databaseName"]
        generation = "pg-generation:" + token["instanceId"] + ":" + request["target"]["generation"]
        journal = self.registry.root / "manager" / "operations" / ("pg-" + operation)
        fingerprint = digest(canonical(dict(requestSha256=digest(request_raw), token=token,
                                             capacityConfirmationSha256=capacity_sha256)))
        with self.registry.resource_use():
            with self.registry.transaction() as connection:
                row = dict(self._row(connection, token, allow_recovery=allow_recovery))
                require(row["pending"] in (0, 1) if allow_recovery else not row["pending"], "未完了操作が残っています")
                require(not connection.execute("SELECT 1 FROM runtime_operations WHERE id=?", (operation,)).fetchone(),
                        "記録済みの割当は再実行できません")
                require(not connection.execute("SELECT 1 FROM reservations WHERE reference IN (?,?,?)",
                                               (cluster, database, generation)).fetchone(), "PG cluster/targetは予約中です")
                connection.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)", (operation, fingerprint,
                    "pg-allocate-" + request["purpose"], token["instanceId"], "PENDING", "{}"))
                for reference in (cluster, database, generation):
                    connection.execute("INSERT INTO reservations VALUES(?,?,?,?,?)",
                        (operation, reference, token["instanceId"], token["leaseId"], token["epoch"]))
                connection.execute("UPDATE instances SET pending=pending+1 WHERE id=?", (token["instanceId"],))
            completed = False
            try:
                storage.mkdir(journal)
                storage.write(journal / "request.json", request_raw)
                storage.write(journal / "capacity.json", capacity_raw)
                storage.write(journal / "reservation.json", canonical(dict(token=token, row=row, fingerprint=fingerprint)))
                self._capacity(capacity_raw, capacity_sha256, metadata, approval)
                self.backend.verify_placement(approval["placements"], deadline=deadline)
                before = self.backend.before_create(request, deadline=deadline)
                storage.write(journal / "before.json", canonical(before))
                self.backend.create_closed(request, deadline=deadline)
                created = self.backend.observe(request, deadline=deadline)
                storage.write(journal / "created.json", canonical(created))
                if request["purpose"] == "NEW_GAME":
                    for directory in (world.parent.parent.parent, world.parent.parent, world.parent):
                        if not directory.exists():
                            storage.mkdir(directory)
                    storage.mkdir(world)
                owner = Path(request["ownershipDirectory"])
                plain_path(owner)
                if not owner.exists():
                    storage.mkdir(owner)
                adopted = None
                with self.backend.initialize(request, metadata, capacity_sha256, journal, deadline=deadline) as data:
                    storage.write(journal / "data.json", canonical(data))
                    after = self.backend.observe(request, deadline=deadline)
                    require(all(created[name] == after[name] for name in ("oid", "name", "owner", "tablespace", "cluster")),
                            "割当DBの生成識別/所有者が変わっています")
                    require(after["runtimeConnect"] is False, "ゲームroleのCONNECTが開いています")
                    self._capacity(capacity_raw, capacity_sha256, metadata, approval)
                    receipt = dict(format=1, operation=metadata, artifactId=request["artifactId"], token=token,
                        capacityConfirmationSha256=capacity_sha256, database=after, data=data,
                        state="INITIALIZED" if request["purpose"] == "NEW_GAME" else "ALLOCATED_EMPTY")
                    raw = canonical(receipt)
                    storage.write(journal / "receipt.json", raw)
                    with self.registry.transaction() as connection:
                        self._row(connection, token, row, allow_recovery=allow_recovery)
                        self._operation(connection, operation, fingerprint, "PENDING", token, {cluster, database, generation})
                        connection.execute("UPDATE runtime_operations SET status='ALLOCATED',response=? WHERE id=?",
                            (canonical(dict(receiptSha256=digest(raw), journal=str(journal))).decode(), operation))
                    # 呼出元への返却前に、耐久記録と同じbytesだけを採用する。
                    require(regular_bytes(journal / "receipt.json") == raw, "割当receiptのreadbackが一致しません")
                    self.backend.check_session(request)
                    require(time.monotonic() < deadline, "割当期限を超過しました")
                    yield json.loads(raw)
                    self.backend.check_session(request)
                    if request["purpose"] == "RESTORE_EMPTY":
                        adopted = getattr(self.backend, "_adopted", None)
                require(regular_bytes(journal / "receipt.json") == raw, "保持中に割当receiptが変更されました")
                require(time.monotonic() < deadline, "割当期限を超過しました")
                self.backend.verify_placement(approval["placements"], deadline=deadline)
                final = self.backend.observe(request, deadline=deadline)
                require(all(after[name] == final[name] for name in ("oid", "name", "owner", "tablespace", "cluster")),
                        "scope終了時に割当DBの生成識別/所有者が変わっています")
                require(final["runtimeConnect"] is False, "scope終了時にゲームroleのCONNECTが開いています")
                self._capacity(capacity_raw, capacity_sha256, metadata, approval)
                require(time.monotonic() < deadline, "割当期限を超過しました")
                require(confirm_adoption is None or adopted is not None, "採用確認に正常なadopt結果が必要です")
                response = dict(receiptSha256=digest(raw), journal=str(journal))
                if adopted is not None:
                    adopted_receipt = dict(receipt, state="ADOPTED", data=dict(data, **adopted))
                    adopted_raw = canonical(adopted_receipt)
                    storage.write(journal / "adopted-receipt.json", adopted_raw)
                    require(regular_bytes(journal / "adopted-receipt.json") == adopted_raw, "採用receiptが変更されました")
                    adopted_response = dict(receiptSha256=digest(adopted_raw), journal=str(journal),
                                            receiptFile="adopted-receipt.json")
                    # 最終readback用の参照だけを準備する。3予約とpendingはまだ解放しない。
                    with self.registry.transaction() as connection:
                        self._row(connection, token, row, allow_recovery=allow_recovery)
                        staged = self._operation(connection, operation, fingerprint, "ALLOCATED", token, {cluster, database, generation})
                        require(json.loads(staged["response"]) == response, "元のreceipt参照が変更されました")
                        connection.execute("UPDATE runtime_operations SET response=? WHERE id=?",
                                           (canonical(adopted_response).decode(), operation))
                    response = adopted_response
                    if confirm_adoption is not None:
                        confirm_adoption()
                with self.registry.transaction() as connection:
                    self._row(connection, token, row, allow_recovery=allow_recovery)
                    recorded = self._operation(connection, operation, fingerprint, "ALLOCATED", token, {cluster, database, generation})
                    require(json.loads(recorded["response"]) == response, "元のreceipt参照が変更されました")
                    require(time.monotonic() < deadline, "割当の正常確定前に期限を超過しました")
                    connection.execute("UPDATE runtime_operations SET status=? WHERE id=?",
                        ("COMPLETED" if request["purpose"] == "NEW_GAME" or adopted is not None else "CLOSED_RETAINED", operation))
                    connection.execute("DELETE FROM reservations WHERE operation=? AND reference=?", (operation, cluster))
                    connection.execute("UPDATE instances SET pending=pending-1 WHERE id=?", (token["instanceId"],))
                completed = True
            finally:
                if not completed:
                    # DB・原本・予約を残す。応答喪失を未適用へ読み替えない。
                    with self.registry.transaction() as connection:
                        connection.execute("UPDATE runtime_operations SET status='RECOVERY_REQUIRED' WHERE id=?", (operation,))

    def receipt(self, operation_id):
        """再実行せず記録済みreceiptを読む。失敗中のreceiptはstart許可にしない。"""
        canonical_uuid(operation_id)
        with self.registry.transaction(read_only=True) as connection:
            row = connection.execute("SELECT * FROM runtime_operations WHERE id=?", (operation_id,)).fetchone()
            require(row is not None and row["command"] in ("pg-allocate-NEW_GAME", "pg-allocate-RESTORE_EMPTY")
                    and row["status"] in ("ALLOCATED", "COMPLETED", "CLOSED_RETAINED"),
                    "未確定の割当はreadback成功にできません")
            response = json.loads(row["response"])
        name = response.get("receiptFile", "receipt.json")
        require(name in {"receipt.json", "adopted-receipt.json"}, "未対応のreceipt参照です")
        raw = regular_bytes(Path(response["journal"]) / name)
        require(digest(raw) == response["receiptSha256"], "記録済みreceiptが変更されています")
        return json.loads(raw)
