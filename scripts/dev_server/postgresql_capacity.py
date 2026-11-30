"""PG容量の運用確認を操作へ束縛する。割当・容量予約・削除は行わない。"""

from pathlib import Path
import shutil

from .build_inputs import digest
from .contracts import absolute_path
from .local_ipc import plain_path, supported_os
from .postgresql_context import canonical_uuid, fields, identifier, require


ROLES = {"data", "wal", "database"}
ESTIMATES = {"dataBytes", "databaseBytes", "indexBytes", "restoreWalBytes", "runtimeWalBytes",
             "concurrentBytes", "marginBytes"}


def _integer(value, minimum=0):
    require(type(value) is int and value >= minimum, "容量・時刻は範囲内の整数で指定してください")


def _hash(value):
    require(type(value) is str and len(value) == 64 and all(c in "0123456789abcdef" for c in value),
            "容量確認のhash参照が不正です")


def validate_operation(value):
    """元要求のhashはcallerの正本から渡す。割当先又は採取元の4 UUIDと用途を固定する。"""
    fields(value, {"purpose", "operationId", "requestSha256", "target", "snapshotSha256"})
    require(value["purpose"] in ("NEW_GAME", "RESTORE_EMPTY", "SNAPSHOT"), "未対応の容量確認用途です")
    canonical_uuid(value["operationId"])
    _hash(value["requestSha256"])
    fields(value["target"], {"deploymentUuid", "databaseUuid", "worldUuid", "generation"})
    for item in value["target"].values():
        canonical_uuid(item)
    if value["purpose"] != "RESTORE_EMPTY":
        require(value["snapshotSha256"] is None, "割当前・採取前のsnapshotは指定できません")
    else:
        _hash(value["snapshotSha256"])


def _placement(value):
    fields(value, {"path", "device"})
    absolute_path(value["path"])
    _integer(value["device"])


def _measurement(value):
    fields(value, {"device", "totalBytes", "usedBytes", "freeBytes"})
    for name in value:
        _integer(value[name], 1 if name == "totalBytes" else 0)
    require(value["usedBytes"] + value["freeBytes"] <= value["totalBytes"], "volume測定値が矛盾しています")


def measure_volume(path):
    """同hostの通常directoryで実deviceと使用量/空きを測る。PG内の配置判定は代替しない。"""
    supported_os()
    path = Path(path)
    absolute_path(str(path))
    plain_path(path)
    require(path.is_dir() and path.resolve(strict=True) == path, "PG実配置のcanonical directoryが必要です")
    before = path.stat()
    usage = shutil.disk_usage(path)
    plain_path(path)
    after = path.stat()
    require((before.st_dev, before.st_ino) == (after.st_dev, after.st_ino), "測定中にPG実配置が変更されました")
    return dict(device=before.st_dev, totalBytes=usage.total, usedBytes=usage.used, freeBytes=usage.free)


def verify_capacity(raw, expected_sha256, *, operation, host_reference, cluster_reference, placements,
                    confirmed_by, concurrency, now_ms, maximum_age_ms, measure=measure_volume):
    """独立承認と記録・現volumeを照合し、元bytesのhashを返す。DB開始許可ではない。

    placementsはPG側で確認した物理配置、concurrencyは運用の直列化又は全操作込みの承認。
    now_msは現在のUTC epochミリ秒。最大経過時間・全必要量・余裕は運用入力で、既定値はない。
    measure差替えは専用fixture用。実利用時はmeasure_volumeを使い、PG実配置も別途再照合する。
    """
    from .mod_control_wire import _json
    require(type(raw) is bytes and 0 < len(raw) <= 65536, "容量確認記録のサイズが不正です")
    _hash(expected_sha256)
    require(digest(raw) == expected_sha256, "容量確認の元bytesが承認hashと一致しません")
    value = _json(raw)
    fields(value, {"format", "operation", "hostReference", "clusterReference", "placements", "volumes",
                   "measuredAtMs", "expiresAtMs", "confirmedBy", "retainedDatabasesIncluded", "estimateMethod",
                   "estimateBasis", "concurrency"})
    require(type(value["format"]) is int and value["format"] == 1, "未知のPG容量記録形式です")
    validate_operation(operation)
    require(value["operation"] == operation, "容量確認の用途・操作・元要求・world/新generationが一致しません")
    for reference in (host_reference, cluster_reference):
        identifier(reference)
    require(value["hostReference"] == host_reference and value["clusterReference"] == cluster_reference,
            "容量確認のhost/clusterが一致しません")
    fields(placements, ROLES)
    for placement in placements.values():
        _placement(placement)
    require(value["placements"] == placements, "容量確認のPG data/WAL/DB実配置が一致しません")
    for stamp in (now_ms, maximum_age_ms, value["measuredAtMs"], value["expiresAtMs"]):
        _integer(stamp, 1)
    require(value["measuredAtMs"] <= now_ms < value["expiresAtMs"]
            and now_ms - value["measuredAtMs"] <= maximum_age_ms, "容量確認が古い・未来又は期限切れです")
    require(type(confirmed_by) is str and bool(confirmed_by) and value["confirmedBy"] == confirmed_by,
            "運用者の容量確認が一致しません")
    require(value["retainedDatabasesIncluded"] is True and value["estimateMethod"] == "expanded-database-index-wal"
            and type(value["estimateBasis"]) is str and bool(value["estimateBasis"].strip()),
            "保持DB込みの使用量とDB/index/WALの見積根拠が必要です")
    fields(concurrency, {"mode", "reference"})
    require(concurrency["mode"] in ("serialized", "included") and type(concurrency["reference"]) is str
            and bool(concurrency["reference"]) and value["concurrency"] == concurrency,
            "共有clusterの直列化又は全並行操作の確認が必要です")
    devices = {str(placement["device"]) for placement in placements.values()}
    fields(value["volumes"], devices)
    for device, volume in value["volumes"].items():
        fields(volume, {"measurement", "estimates"})
        recorded, estimates = volume["measurement"], volume["estimates"]
        _measurement(recorded)
        require(str(recorded["device"]) == device, "容量記録のvolume deviceが一致しません")
        fields(estimates, ESTIMATES)
        for amount in estimates.values():
            _integer(amount)
        roles = {role for role, placement in placements.items() if str(placement["device"]) == device}
        for role, names in (("data", ("dataBytes",)), ("database", ("databaseBytes", "indexBytes")),
                            ("wal", ("restoreWalBytes", "runtimeWalBytes"))):
            require(role in roles or all(estimates[name] == 0 for name in names), "必要量のvolume割当が不正です")
        require((estimates["concurrentBytes"] == 0) if concurrency["mode"] == "serialized"
                else estimates["concurrentBytes"] > 0, "並行操作の見積りが確認方式と一致しません")
        needed = sum(estimates.values())
        require(needed > 0 and recorded["freeBytes"] >= needed, "PG volumeの確認済み空き容量が不足しています")
        for role in roles:
            current = measure(placements[role]["path"])
            _measurement(current)
            require(current["device"] == recorded["device"] and current["totalBytes"] == recorded["totalBytes"],
                    "PGの実volumeが確認時と異なります")
            require(current["freeBytes"] >= needed, "PG volumeの現在の空き容量が不足しています")
    return expected_sha256
