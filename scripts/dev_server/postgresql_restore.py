"""RESTORE_EMPTYの同一sessionへ限定媒体callerを接続する。媒体CLIは実装しない。"""
from copy import deepcopy
import json
from pathlib import Path
import time

from .build_inputs import canonical, digest, regular_bytes
from .postgresql_allocation import PostgresqlAllocation, allocation_request
from .postgresql_context import require
from .mod_control_wire import _hash
from . import storage


class PostgresqlRestore:
    """媒体callbackはPの独立依存。管理要求からSQL・path・任意optionを受け取らない。

    各callbackは実処理の全終端後だけ証拠hashを返す。実schema/ACL/identity検証は公開adoptが担う。
    """
    def __init__(self, registry, backend, *, restore_media, verify_contents, set_permissions, configure_runtime, before_adopt=None):
        self.registry, self.backend = registry, backend
        self.configure_runtime = configure_runtime
        self.before_adopt = before_adopt
        self.steps = (("restore", restore_media), ("contents", verify_contents), ("permissions", set_permissions))

    def restore(self, token, request_raw, capacity_raw, capacity_sha256, *, capacity_approval, deadline, allow_recovery=False):
        request, metadata = allocation_request(request_raw)
        require(request["purpose"] == "RESTORE_EMPTY", "復元にはRESTORE_EMPTYが必要です")
        allocation = PostgresqlAllocation(self.registry, self.backend)
        result = None
        final = None
        def confirm_adoption():
            nonlocal final
            try:
                final = allocation.receipt(request["operationId"])
                require(final["state"] == "ADOPTED" and final["data"]["status"] == result["status"], "採用完了receiptが一致しません")
                require(time.monotonic() < deadline, "採用結果返却前に期限を超過しました")
            except BaseException:
                with self.registry.transaction() as c:
                    c.execute("UPDATE runtime_operations SET status='RECOVERY_REQUIRED' WHERE id=?", (request["operationId"],))
                    current = self.registry._instance(c, token["instanceId"])
                    if current["lease"] == token["leaseId"] and current["epoch"] == token["epoch"]:
                        c.execute("UPDATE instances SET state='RECOVERY_REQUIRED',pending=MAX(pending,1) WHERE id=?", (token["instanceId"],))
                raise
        with allocation.allocate(token, request_raw, capacity_raw, capacity_sha256,
                capacity_approval=capacity_approval, deadline=deadline, confirm_adoption=confirm_adoption,
                allow_recovery=allow_recovery) as receipt:
            original = deepcopy(receipt)
            journal = self.registry.root / "manager/operations" / ("pg-" + request["operationId"])
            reservation = json.loads(regular_bytes(journal / "reservation.json"))
            cluster = "pg-cluster:" + capacity_approval["cluster_reference"]
            refs = {cluster, "pg-database:" + capacity_approval["cluster_reference"] + ":" + request["databaseName"],
                    "pg-generation:" + token["instanceId"] + ":" + request["target"]["generation"]}
            def check():
                require(time.monotonic() < deadline, "復元の操作期限を超過しました")
                self.backend.check_session(request)
                allocation._capacity(capacity_raw, capacity_sha256, metadata, capacity_approval)
                self.backend.verify_placement(capacity_approval["placements"], deadline=deadline)
                observed = self.backend.observe(request, deadline=deadline)
                require(all(observed[k] == original["database"][k] for k in ("oid", "name", "owner", "tablespace", "cluster"))
                        and observed["runtimeConnect"] is False, "復元target又はCONNECTが変更されました")
                require(regular_bytes(journal / "request.json") == request_raw
                        and regular_bytes(journal / "capacity.json") == capacity_raw
                        and regular_bytes(journal / "receipt.json") == canonical(original), "復元の元原文が変更されました")
                with self.registry.transaction(read_only=True) as c:
                    allocation._row(c, token, reservation["row"], allow_recovery=allow_recovery)
                    row = allocation._operation(c, request["operationId"], reservation["fingerprint"], "ALLOCATED", token, refs)
                    require(json.loads(row["response"])["receiptSha256"] == digest(canonical(original)), "元receipt参照が変更されました")
                require(time.monotonic() < deadline, "復元の再照合後に期限を超過しました")
            hashes = {}
            for stage, callback in self.steps:
                check()
                storage.write(journal / (stage + "-attempt.json"), canonical(dict(
                    operation=metadata, allocationReceiptSha256=digest(canonical(original)))))
                proof = callback(deepcopy(original), deadline)
                _hash(proof)
                check()
                storage.write(journal / (stage + "-complete.json"), canonical(dict(proofSha256=proof)))
                hashes[stage] = proof
            check()
            snapshot = json.loads(regular_bytes(Path(self.backend.restore_settings["snapshotDirectory"]) / "manifest.json"))
            require(digest(regular_bytes(Path(self.backend.restore_settings["snapshotDirectory"]) / "manifest.json"))
                    == request["snapshotSha256"], "元snapshot manifestが変更されました")
            evidence = dict(receiptSha256=self.backend._restore_receipt_hash, archiveSha256=snapshot["dumpSha256"],
                pgRestoreVersion=snapshot["plan"]["runtime"]["pgRestoreVersion"],
                wholeDatabase="COMPLETE", contents="COMPLETE", permissions="COMPLETE",
                toolResultSha256=digest(canonical(hashes)))
            if self.before_adopt is not None:
                self.before_adopt(deepcopy(original), deepcopy(evidence), deadline)
                check()
            storage.write(journal / "adopt-attempt.json", canonical(evidence))
            result = self.backend.adopt(evidence, deadline=deadline)
            check()
            storage.write(journal / "adopt-complete.json", canonical(result))
            # 公開Restore契約の閉鎖ACLを通過してから、同session内でruntime権限を整える。
            storage.write(journal / "runtime-permissions-attempt.json", canonical(dict(
                adoptedStatusSha256=result["status"]["sha256"])))
            runtime_proof = self.configure_runtime(deepcopy(original), deadline)
            _hash(runtime_proof)
            check()
            storage.write(journal / "runtime-permissions-complete.json", canonical(dict(proofSha256=runtime_proof)))
        return final
