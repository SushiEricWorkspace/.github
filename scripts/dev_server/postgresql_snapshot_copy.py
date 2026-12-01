"""登録済みPG媒体の候補化・別保存先コピー。全体コピーは既存の耐久コピーを使う。"""

from copy import deepcopy
import json
import time

from .backup_verification import copy_verified_tree
from .build_inputs import canonical, digest, regular_bytes
from .local_ipc import plain_path, require_private
from .postgresql_context import require, require_outside
from .postgresql_snapshot import verify_pg_snapshot
from .registry import identifier
from .runtime_bundle import _files
from .template_data import shared_data
from . import storage


def copy_snapshot(control, payload, operation, *, dry_run):
    """copy元は登録hashへ固定する。失敗コピー・元媒体・予約は削除/解除しない。"""
    registry, backend = control.registry, control.backend
    candidate = payload["action"] == "candidate"
    source_id = identifier(payload["sourceSnapshotId"] if candidate else payload["snapshotId"], "snapshotId")
    destination_id = identifier(payload["snapshotId"] if candidate else payload["backupId"], "destinationId")
    source_path = registry.root / "snapshots" / source_id
    deadline = time.monotonic() + control.timeout_seconds
    row, generation, run, _ = control.control._clean(payload)
    roots = [registry.root, generation]
    if candidate:
        staging = registry.root / "snapshots" / (".staging-" + operation)
        destination = registry.root / "snapshots" / destination_id
    else:
        require(control.backup_directory is not None, "別保存先の独立承認がありません")
        parent = control.backup_directory
        require(parent.is_absolute(), "別保存先は承認した絶対pathが必要です")
        require_private(parent, directory=True)
        require_outside(parent, [registry.root])
        staging, destination = parent / (".staging-" + operation), parent / destination_id
        roots.append(parent)
    backend.approve_roots(roots)
    with registry.transaction(read_only=True) as c:
        registered = c.execute("SELECT * FROM snapshots WHERE id=?", (source_id,)).fetchone()
        require(registered is not None, "登録済み媒体がありません")
        source_hash = registered["manifest_hash"]
    def source_check():
        require(time.monotonic() < deadline, "媒体コピー期限を超過しました")
        value = verify_pg_snapshot(source_path, backend, expected_hash=source_hash, deadline=deadline)
        require(value["snapshotId"] == source_id and value["artifactId"] == row["artifact"]
                and value["generation"] == row["generation"] and value["cleanStop"]["instanceId"] == row["id"],
                "元媒体と停止世代が一致しません")
        with registry.transaction(read_only=True) as c:
            registered = c.execute("SELECT * FROM snapshots WHERE id=?", (source_id,)).fetchone()
            require(registered is not None and registered["manifest_hash"] == source_hash
                    and registered["artifact"] == row["artifact"], "元媒体の登録が変更されました")
        return value
    source = source_check()
    fingerprint = digest(canonical(payload))
    with registry.transaction(read_only=True) as c:
        for table in ("operations", "runtime_operations", "writer_operations", "reference_operations"):
            require(not c.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation,)).fetchone(), "他用途の操作IDです")
        cached = c.execute("SELECT * FROM snapshot_operations WHERE id=?", (operation,)).fetchone()
    if cached:
        previous = json.loads(regular_bytes(registry.root / "manager/operations" / ("pg-media-copy-" + operation) / "requested.json"))
        require(previous["payload"] == payload and previous["destination"] == str(destination)
                and previous["sourceManifestHash"] == source_hash, "コピーの元承認が変更されました")
        require(cached["fingerprint"] == fingerprint and cached["status"] == "COMPLETED", "未完了又は別要求のコピーを再利用できません")
        result = json.loads(cached["response"])
        verify_pg_snapshot(destination, backend, expected_hash=result["manifestHash"], deadline=deadline)
        return dict(result, replayed=True, dryRun=dry_run)
    journal = registry.root / "manager/operations" / ("pg-media-copy-" + operation)
    for path in (staging, destination, journal):
        plain_path(path)
        require(not path.exists(), "既存又は失敗した保存先を再使用できません")
    if dry_run:
        return dict(dryRun=True, wouldExecute=payload["action"], manifestHash=source_hash)
    refs = {"snapshot:" + source_id, "artifact:" + row["artifact"], "generation:" + row["generation"],
            ("snapshot:" if candidate else "backup:") + destination_id}
    intent = canonical(dict(payload=payload, fingerprint=fingerprint, row=row, sourceManifestHash=source_hash,
                            destination=str(destination), postgresqlMediaCopy=True))
    with registry.transaction() as c:
        current = dict(registry._instance(c, row["id"]))
        require(current == row, "コピー予約前に元枠が変更されました")
        c.execute("INSERT INTO snapshot_operations VALUES(?,?,?,?,?)", (operation, fingerprint, row["id"], "PENDING", json.dumps(dict(postgresqlMediaCopy=True))))
        c.execute("UPDATE instances SET state='SNAPSHOTTING',pending=1 WHERE id=?", (row["id"],))
        for ref in refs:
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)", (operation, ref, row["id"], row["lease"], row["epoch"]))
    def check():
        current, _, current_run, _ = control.control._clean(payload, copying=True)
        require(all(current[k] == row[k] for k in ("lease", "epoch", "generation", "run_id", "artifact", "owner"))
                and current_run == run, "コピー中に元の停止識別が変更されました")
        require(regular_bytes(journal / "requested.json") == intent, "コピー元要求が変更されました")
        with registry.transaction(read_only=True) as c:
            record = c.execute("SELECT * FROM snapshot_operations WHERE id=?", (operation,)).fetchone()
            held = list(c.execute("SELECT * FROM reservations WHERE operation=?", (operation,)))
            require(record is not None and record["fingerprint"] == fingerprint and record["status"] == "PENDING"
                    and record["instance"] == row["id"], "コピーの元操作が変更されました")
            require(len(held) == len(refs) and {r["reference"] for r in held} == refs
                    and all(r["instance"] == row["id"] and r["lease"] == row["lease"] and r["epoch"] == row["epoch"] for r in held),
                    "コピーの予約所有者が変更されました")
        backend.approve_roots(roots)
        require(source_check() == source, "コピー中に元媒体が変更されました")
    try:
        storage.mkdir(journal)
        storage.write(journal / "requested.json", intent)
        check()
        copied = copy_verified_tree(source_path, staging)
        manifest = deepcopy(source)
        if candidate:
            for item in source["files"]:
                path = staging / "data" / item["path"]
                raw = shared_data(item["path"], regular_bytes(path))
                if raw != regular_bytes(path):
                    temporary = staging / ".normalized"
                    storage.write(temporary, raw)
                    storage.move(temporary, path, replace=True)
            manifest.update(snapshotId=destination_id, files=_files(staging / "data"))
            raw = canonical(manifest)
            for name, data in (("manifest.json", raw), ("COMPLETE", digest(raw).encode("ascii"))):
                temporary = staging / ".normalized"
                storage.write(temporary, data)
                storage.move(temporary, staging / name, replace=True)
        manifest_hash = digest(regular_bytes(staging / "manifest.json"))
        require(verify_pg_snapshot(staging, backend, expected_hash=manifest_hash, deadline=deadline) == manifest,
                "コピー先媒体が一致しません")
        check()
        storage.move(staging, destination)
        require(verify_pg_snapshot(destination, backend, expected_hash=manifest_hash, deadline=deadline) == manifest,
                "公開した媒体が一致しません")
        result = dict(snapshotId=manifest["snapshotId"], artifactId=row["artifact"], manifestHash=manifest_hash,
            verified=True, sourceSnapshotId=source_id, sourceManifestHash=source_hash,
            candidate=candidate, backupId=None if candidate else destination_id, copy=copied, postgresqlMediaCopy=True)
        storage.write(journal / "completed.json", canonical(result))
        check()
        with registry.transaction() as c:
            current = dict(registry._instance(c, row["id"]))
            registry._token(current, payload)
            require(current["state"] == "SNAPSHOTTING" and current["pending"] == 1
                    and current["run_id"] == row["run_id"] and current["artifact"] == row["artifact"]
                    and time.monotonic() < deadline, "コピー確定前に停止枠又は期限が変更されました")
            record = c.execute("SELECT * FROM snapshot_operations WHERE id=?", (operation,)).fetchone()
            held = list(c.execute("SELECT * FROM reservations WHERE operation=?", (operation,)))
            require(record["fingerprint"] == fingerprint and record["status"] == "PENDING"
                    and len(held) == len(refs) and {r["reference"] for r in held} == refs
                    and all(r["instance"] == row["id"] and r["lease"] == row["lease"] and r["epoch"] == row["epoch"] for r in held),
                    "コピー確定対象又は保持参照が変更されました")
            if candidate:
                c.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)", (destination_id, row["artifact"], manifest_hash, operation, registry.clock()))
            c.execute("UPDATE snapshot_operations SET status='COMPLETED',response=? WHERE id=?", (json.dumps(result), operation))
            c.execute("UPDATE instances SET state='LEASED_STOPPED',pending=0 WHERE id=?", (row["id"],))
            c.execute("DELETE FROM reservations WHERE operation=?", (operation,))
        return result
    except BaseException:
        with registry.transaction() as c:
            changed = c.execute("UPDATE snapshot_operations SET status='RECOVERY_REQUIRED' WHERE id=? AND fingerprint=? AND status='PENDING'",
                                (operation, fingerprint)).rowcount
            current = dict(registry._instance(c, row["id"]))
            if changed and all(current[k] == row[k] for k in ("lease", "epoch", "generation", "run_id")):
                c.execute("UPDATE instances SET state='RECOVERY_REQUIRED',pending=MAX(pending,1) WHERE id=?", (row["id"],))
        raise
