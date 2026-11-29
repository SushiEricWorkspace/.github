"""固定DataのPG設定・非秘密bindingを監督側の独立承認へ結ぶ。DBへは接続しない。"""

from copy import deepcopy
import re
import uuid

from .build_inputs import digest
from .contracts import ContractError, absolute_path, path_identity


def require(condition, message):
    if not condition:
        raise ContractError("postgresql: " + message)


def fields(value, expected):
    require(type(value) is dict and value.keys() == set(expected), "必須項目の欠落または未知項目があります")


def identifier(value):
    require(type(value) is str and re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value) is not None,
            "生成識別子が不正です")


def canonical_uuid(value):
    require(type(value) is str, "canonical UUIDが必要です")
    try:
        require(str(uuid.UUID(value)) == value, "canonical UUIDが必要です")
    except ValueError:
        raise ContractError("postgresql: canonical UUIDが必要です") from None


def validate_binding(value):
    """PostgresRunBindingの9欄を検査する。identityの実測・OS lock取得は行わない。"""
    fields(value, ("connectionReference", "deploymentUuid", "databaseUuid", "worldUuid", "generation",
                   "worldRoot", "worldIdentity", "ownershipDirectory", "ownershipIdentity"))
    identifier(value["connectionReference"])
    for name in ("deploymentUuid", "databaseUuid", "worldUuid", "generation"):
        canonical_uuid(value[name])
    world, ownership = (path_identity(value[name]) for name in ("worldRoot", "ownershipDirectory"))
    require(type(world) is type(ownership) and not world.is_relative_to(ownership)
            and not ownership.is_relative_to(world), "worldと所有境界を分離してください")
    for name in ("worldIdentity", "ownershipIdentity"):
        require(type(value[name]) is str and bool(value[name]) and all(ord(c) >= 32 for c in value[name]),
                "実測identityが必要です")


def require_same_world(previous, current):
    """generation/DB差替え時も同worldの所有境界を変更しない。移行処理は行わない。"""
    validate_binding(previous)
    validate_binding(current)
    require(all(previous[name] == current[name] for name in
                ("worldUuid", "ownershipDirectory", "ownershipIdentity")), "world所有境界が変更されています")


def validate_connection(value):
    """Data#142のfromSettingsと同じ許可欄だけを受付。JDBC URL/Propertiesを生成しない。"""
    required = {"host", "port", "database", "role", "sslMode", "connectTimeoutSeconds", "socketTimeoutSeconds"}
    require(type(value) is dict and required <= value.keys() <= required | {"sslRootCert"},
            "接続設定の項目が不正です")
    require(all(type(item) is str for item in value.values()), "接続設定は文字列だけを指定してください")
    require(value["host"] in ("127.0.0.1", "::1"), "単一数値loopbackが必要です")
    for name, maximum in (("port", 65535), ("connectTimeoutSeconds", 2147483), ("socketTimeoutSeconds", 2147483)):
        require(re.fullmatch(r"[1-9][0-9]{0,9}", value[name]) is not None
                and int(value[name]) <= maximum, "port/timeoutが範囲外です")
    for name in ("database", "role"):
        identifier(value[name])
    require(value["sslMode"] in ("disable", "allow", "prefer", "require", "verify-ca", "verify-full"),
            "明示したTLS modeが必要です")
    require(value["sslMode"] not in ("verify-ca", "verify-full") or "sslRootCert" in value,
            "承認済みCA参照が必要です")
    if "sslRootCert" in value:
        absolute_path(value["sslRootCert"])


def require_outside(path, data_roots):
    """管理root/bundle/snapshot等の指定rootと包含関係のない絶対pathだけを許可する。"""
    parsed = path_identity(path)
    for root in data_roots:
        root = path_identity(root)
        require(type(parsed) is type(root) and not parsed.is_relative_to(root) and not root.is_relative_to(parsed),
                "秘密・固定設定の領域をデータrootから分離してください")


def approve_settings(raw, expected_sha256, *, binding, connection, data_roots):
    """独立承認hash・binding・接続設定とData公開settingsを照合し、非秘密のコピーを返す。

    秘密本文は読まない。binding/connectionは要求から生成せず、運用者の固定登録から渡す。
    設定のFS/ACL検査はpostgresql_secretsの保持slotで行う。
    """
    from .mod_control_wire import _json

    require(bool(data_roots), "保護対象rootの独立指定が必要です")
    require(type(raw) is bytes and 0 < len(raw) <= 65536 and digest(raw) == expected_sha256,
            "設定原bytesの承認hashが一致しません")
    value = _json(raw)
    fields(value, ("format", "binding", "shop", "allocationOperationId", "allocationRequestSha256",
                   "capacityConfirmationSha256", "connection", "secretRoot", "secretFile"))
    require(type(value["format"]) is int and value["format"] == 1, "未知のData設定形式です")
    validate_binding(value["binding"])
    validate_connection(value["connection"])
    require(value["binding"] == binding and value["connection"] == connection,
            "独立承認のDB参照・接続先と一致しません")
    fields(value["shop"], ("root", "identity"))
    shop = absolute_path(value["shop"]["root"])
    require(shop.name == "shop_data" and type(value["shop"]["identity"]) is str
            and bool(value["shop"]["identity"]), "固定shop実体が必要です")
    canonical_uuid(value["allocationOperationId"])
    for name in ("allocationRequestSha256", "capacityConfirmationSha256"):
        require(type(value[name]) is str and re.fullmatch(r"[0-9a-f]{64}", value[name]) is not None,
                "割当・容量確認参照が不正です")
    secret_root, secret_file = (absolute_path(value[name]) for name in ("secretRoot", "secretFile"))
    require(secret_file != secret_root and secret_file.is_relative_to(secret_root), "秘密slotが固定root外です")
    require_outside(secret_root, [*data_roots, value["binding"]["worldRoot"], value["shop"]["root"]])
    return deepcopy(value)


def validate_descriptor_database(descriptor):
    """Mod#631 descriptor v2のPG欄を検査し、world/generationと所有境界を結ぶ。"""
    require(type(descriptor["storageContractVersion"]) is int and descriptor["storageContractVersion"] == 2,
            "PG storage contract v2が必要です")
    require(type(descriptor["postgresSettingsSha256"]) is str
            and re.fullmatch(r"[0-9a-f]{64}", descriptor["postgresSettingsSha256"]) is not None,
            "PG設定hashが不正です")
    binding = descriptor["database"]
    validate_binding(binding)
    require(binding["generation"] == descriptor["generationId"] and binding["worldRoot"] == descriptor["worldRoot"],
            "descriptorのPG world/generationが一致しません")
    root = path_identity(descriptor["managementRoot"])
    owner = path_identity(binding["ownershipDirectory"])
    require(not owner.is_relative_to(root / "instances") and not owner.is_relative_to(root / "snapshots"),
            "所有境界をgeneration/snapshotの外へ固定してください")


def approve_context(descriptor_raw, settings_raw, *, binding, connection, data_roots):
    """固定descriptor/settingsのPG参照を照合する。割当・所有lock・起動許可は発行しない。"""
    from .mod_control_wire import decode_descriptor
    descriptor = decode_descriptor(descriptor_raw)
    require(descriptor["version"] == 2, "PG descriptor v2が必要です")
    require(descriptor["database"] == binding, "承認bindingとdescriptorが一致しません")
    settings = approve_settings(settings_raw, descriptor["postgresSettingsSha256"], binding=binding,
                                connection=connection, data_roots=[*data_roots, descriptor["managementRoot"]])
    require(settings["shop"]["root"] == descriptor["shopDirectory"], "descriptorと承認shopが一致しません")
    return settings


def validate_libpq_request(connection, requested, *, passfile, requested_passfile, environment):
    """作用前に構造化したlibpq要求を独立承認と照合する。URI/conninfoは受け付けない。

    environmentは親環境の全体を渡す。PG*を除去して続行せず上書きの試行を拒否する。
    passfileは運用者が指定した固定slot。パスワード、argv、子プロセスは生成しない。
    """
    validate_connection(connection)
    validate_connection(requested)
    require(requested == connection, "libpqの接続先が独立承認と一致しません")
    absolute_path(passfile)
    absolute_path(requested_passfile)
    require(requested_passfile == passfile, "libpqのpassfileが独立承認と一致しません")
    require(type(environment) is dict and all(type(key) is str and type(value) is str
                                            for key, value in environment.items()), "親環境が不正です")
    require(not any(key.upper().startswith("PG") for key in environment), "PG環境上書きは禁止です")
