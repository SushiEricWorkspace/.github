"""PG候補の独立復元・実fixture結果・公開adoptの由来を既存template検証へ結ぶ。"""

import json

from .build_inputs import canonical, digest, regular_bytes
from .contracts import validate
from .fixtures import FIXTURES
from .registry import require
from .snapshot_data import entry


def validate_template(control, payload, row, manifest, root):
    registry = control.registry
    clean = manifest["cleanStop"]
    fixture = payload["fixture"]
    require(fixture in {value["name"] for value in FIXTURES}, "INVALID_INPUT", "PG検証には固定の実API fixtureが必要です")
    require(clean["instanceId"] != row["id"] and manifest["artifactId"] == row["artifact"],
            "VALIDATION_REQUIRED", "同じPG artifactを独立instanceへ復元してください")
    generation = registry.runtime._active_generation(row)
    record = json.loads(regular_bytes(generation / "generation.json"))
    require(record["version"] == 2 and record["operationId"].startswith("pg-media-prepare-"),
            "VALIDATION_REQUIRED", "PG媒体の採用済み世代が必要です")
    operation_id = record["operationId"].removeprefix("pg-media-prepare-")
    journal = registry.generation._journal(operation_id)
    intent = json.loads(regular_bytes(journal / "requested.json"))
    require(intent["command"] == "restore" and intent["payload"]["snapshotId"] == payload["snapshotId"]
            and intent["payload"]["generationId"] == row["generation"]
            and intent["sourceManifestSha256"] == digest(canonical(manifest))
            and intent["postgresqlMediaRestore"] is True, "PROOF_MISMATCH", "独立復元の元媒体/要求が一致しません")
    with registry.transaction(read_only=True) as c:
        operation = c.execute("SELECT * FROM runtime_operations WHERE id=?", (operation_id,)).fetchone()
        require(operation is not None and operation["command"] == "restore" and operation["status"] == "COMPLETED"
                and operation["instance"] == row["id"] and operation["fingerprint"] == intent["fingerprint"]
                == digest(canonical(dict(command=intent["command"], payload=intent["payload"]))),
                "PROOF_MISMATCH", "PG復元の登録要求が一致しません")
    pg = registry.runtime.postgresql.get(row["id"])
    require(pg is not None, "PROOF_REQUIRED", "独立PG起動承認がありません")
    request, receipt = pg._allocation(record["allocationOperationId"])
    require(receipt["state"] == "ADOPTED" and canonical(receipt) == regular_bytes(journal / "adopted.json")
            and record["allocationReceiptSha256"] == digest(canonical(receipt))
            and request["target"]["generation"] == row["generation"], "PROOF_MISMATCH", "公開adopt receiptが一致しません")
    spec = next(value for value in FIXTURES if value["name"] == fixture)
    source_run, _, created = control._report(clean["instanceId"], clean["runId"], fixture, "create")
    run, report_path, observed = control._report(row["id"], row["run_id"], fixture, "verify")
    require(source_run["artifactId"] == run["artifactId"] == manifest["artifactId"]
            and created["files"] == observed["files"], "PROOF_MISMATCH", "PG生成/復元の実fixture結果が一致しません")
    media = root.parent / "postgresql"
    plan = json.loads(regular_bytes(media / "manifest.json"))["plan"]
    for item in created["files"]:
        name = item["path"]
        if name.startswith("world/"):
            relative = name.removeprefix("world/")
            expected = plan["worldFiles"].get(relative)
            require(expected is not None and expected["type"] == "file"
                    and expected["sha256"] == item["sha256"] and expected["bytes"] == item["size"],
                    "PROOF_MISMATCH", "fixture worldとData planが一致しません")
            source = media / "world" / relative
        elif name.startswith("config/SushiEricServerMod/shop_data/"):
            source = media / "shop_data" / name.removeprefix("config/SushiEricServerMod/shop_data/")
        else:
            source = root / name
        require(item == entry(name, regular_bytes(source)) == entry(name, regular_bytes(generation / name)),
                "SOURCE_CHANGED", "PG fixtureの保存値が一致しません")
    stopped_run, saved = registry.snapshot.stopped(row, generation)
    require(stopped_run.get("stopRequested") is True and stopped_run.get("stopAcknowledged") is True,
            "PROOF_REQUIRED", "template昇格には確認済みの正常停止要求/応答が必要です")
    # _clean/stoppedの正常停止証拠を既存cleanStop契約へ射影する。
    proof = dict(instanceId=row["id"], generation=row["generation"], runId=stopped_run["runId"], nonce=stopped_run["nonce"],
        stopRequested=True, jvmAndChildrenExited=True, externalWritersExited=True, backgroundWritersDrained=True,
        saveResults=[dict(writer=key, success=value, pendingCount=0) for key, value in sorted(saved["saves"]["results"].items())])
    document = dict(schemaVersion=1, validationId=payload["validationId"], snapshotId=payload["snapshotId"],
        artifactId=manifest["artifactId"], fixture=fixture, sourceInstanceId=clean["instanceId"],
        restoredInstanceId=row["id"], runId=stopped_run["runId"], nonce=stopped_run["nonce"], cleanStop=proof,
        passedChecks=spec["expected"]["checks"],
        reportFiles=[entry(report_path.name, regular_bytes(report_path)), entry("pg-adopted.json", canonical(receipt))])
    validate("validation", document)
    return document
