"""固定ModのPG wire3から、監督の相関に必要な部分を取り出す。Dataの保存検証は代行しない。"""

from .postgresql_context import fields, require, validate_binding, canonical_uuid


def status(value):
    from .mod_control_wire import _hash, _identity, _management, _integer
    fields(value, {"storageContractVersion", "owner", "management", "status", "shop"})
    require(type(value["storageContractVersion"]) is int and value["storageContractVersion"] == 2, "PG status版が不正です")
    _identity(value["owner"])
    _management(value["management"])
    fields(value["status"], {"sha256", "state"})
    _hash(value["status"]["sha256"])
    state = value["status"]["state"]
    fields(state, {"format", "backend", "storageContractVersion", "binding", "stateRevision", "schemaVersion", "phase"})
    require(state["format"] == 2 and state["backend"] == "postgresql" and state["storageContractVersion"] == 2,
            "PG run形式が不正です")
    validate_binding(state["binding"])
    _integer(state["stateRevision"])
    phase = state["phase"]
    fields(phase, {"type", "runUuid", "sourceSha256", "previousDatabase"})
    require(phase["type"] == "game_dirty", "PGのGameDirtyが必要です")
    canonical_uuid(phase["runUuid"])
    _hash(phase["sourceSha256"])
    fields(value["shop"], {"root", "identity"})
    require(state["binding"]["generation"] == value["management"]["generation"], "PG世代が一致しません")
    # Pの共通照合欄と元PG statusを保持する。
    return dict(worldUuid=state["binding"]["worldUuid"], runUuid=phase["runUuid"],
        generation=state["binding"]["generation"], stateRevision=state["stateRevision"],
        paths=dict(worldRoot=state["binding"]["worldRoot"], shopDirectory=value["shop"]["root"]),
        payload=dict(owner=value["owner"], management=value["management"]), postgresql=value)


def requested(value):
    from .mod_control_wire import _hash, _integer
    fields(value, {"storageContractVersion", "status", "request"})
    require(type(value["storageContractVersion"]) is int and value["storageContractVersion"] == 2, "PG保存要求版が不正です")
    current = status(value["status"])
    request = value["request"]
    fields(request, {"binding", "runUuid", "stateSha256", "stateRevision", "saveUuid", "database"})
    canonical_uuid(request["saveUuid"])
    _hash(request["stateSha256"])
    state = value["status"]["status"]
    require(request["binding"] == state["state"]["binding"] and request["runUuid"] == current["runUuid"]
            and request["stateSha256"] == state["sha256"] and request["stateRevision"] == current["stateRevision"],
            "元PG dirtyと保存要求が一致しません")
    db = request["database"]
    fields(db, {"owner", "fenced", "revision", "marker"})
    fields(db["owner"], {"uuid", "epoch"})
    _integer(db["revision"])
    previous = state["state"]["phase"]["previousDatabase"]
    require(db["fenced"] is False and db["owner"]["uuid"] == request["runUuid"]
            and db["owner"]["epoch"] == previous["owner"]["epoch"] + 1
            and db["revision"] > previous["revision"] and db["marker"] == previous["marker"],
            "PG保存要求のowner/fence/DB点が一致しません")
    return current
