"""PG採取と媒体保存先の必要量を、同一操作の独立確認へ束縛する。"""

from pathlib import Path

from .build_inputs import canonical, digest
from .mod_control_wire import _json
from .postgresql_capacity import verify_capacity, measure_volume, _integer, _measurement
from .postgresql_context import fields, require


def verify_snapshot_capacity(raw, expected_sha256, *, operation, media_root, minimum_file_bytes, now_ms, approval):
    """新規媒体を置く既存rootを測定する。PGと同一volumeなら両方の必要量を合算する。"""
    require(type(raw) is bytes and 0 < len(raw) <= 65536 and digest(raw) == expected_sha256,
            "採取容量確認の承認hashが一致しません")
    value = _json(raw)
    fields(value, {"format", "postgresql", "media"})
    require(type(value["format"]) is int and value["format"] == 1 and operation["purpose"] == "SNAPSHOT",
            "採取用の容量確認が必要です")
    pg = canonical(value["postgresql"])
    verify_capacity(pg, digest(pg), operation=operation, now_ms=now_ms, **approval)
    media = value["media"]
    fields(media, {"path", "measurement", "estimates"})
    require(media["path"] == str(media_root), "媒体保存先が容量確認と一致しません")
    recorded = media["measurement"]
    _measurement(recorded)
    estimates = media["estimates"]
    fields(estimates, {"fileBytes", "archiveBytes", "concurrentBytes", "marginBytes"})
    for amount in estimates.values():
        _integer(amount)
    _integer(minimum_file_bytes)
    require(estimates["fileBytes"] >= minimum_file_bytes, "全fileの必要量が容量確認を超えています")
    require((estimates["concurrentBytes"] == 0) if approval["concurrency"]["mode"] == "serialized"
            else estimates["concurrentBytes"] > 0, "媒体volumeの並行必要量が確認方式と一致しません")
    pg_volumes = value["postgresql"]["volumes"]
    expanded = sum(v["estimates"]["databaseBytes"] + v["estimates"]["indexBytes"] for v in pg_volumes.values())
    require(estimates["archiveBytes"] >= expanded and estimates["archiveBytes"] > 0,
            "dump圧縮後サイズではなく展開DB/index由来の媒体見積りが必要です")
    same_volume = pg_volumes.get(str(recorded["device"]))
    needed = sum(estimates.values()) + (sum(same_volume["estimates"].values()) if same_volume else 0)
    require(recorded["freeBytes"] >= needed, "確認済み媒体volumeの空き容量が不足しています")
    current = approval.get("measure", measure_volume)(Path(media_root))
    _measurement(current)
    require(current["device"] == recorded["device"] and current["totalBytes"] == recorded["totalBytes"]
            and current["freeBytes"] >= needed, "媒体volumeの実配置又は現在の空き容量が一致しません")
    return expected_sha256
