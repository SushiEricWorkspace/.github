"""案BのH本人を正式Hostの固定stdio入口から起動する。"""

import os
from pathlib import Path
import platform

from .contracts import ContractError
from .database_adapter import verify_host_adapter
from .database_proxy_bundle import _classpath


MAIN = "io.github.sushiericworkspace.sushiericdatamodel.database.host.PostgresWriterCli"


def writer_command(root: Path, settings: Path):
    """検証済みPG bundleのJDK/Hostと、Pが承認した設定fileだけを選ぶ。

    設定の生成・ACL/hash/binding照合、子環境の制限、Job/groupへの所属と
    stdio/session寿命は呼出元が保証する。要求や秘密本文はargvへ渡さない。
    返却したコマンドの生成はHの起動・OS lock取得・PG admissionを意味しない。
    旧bundle、別OS/architecture、相対設定pathはContractErrorで拒否する。
    """
    from .runtime_bundle import verify_bundle

    runtime = verify_bundle(root)
    if runtime["schemaVersion"] != 3:
        raise ContractError("writer: PG固定bundleが必要です")
    host = verify_host_adapter(root)
    if host["platform"] != platform.system() or host["machine"] != platform.machine():
        raise ContractError("writer: 作成OS/アーキテクチャが異なります")
    if not settings.is_absolute():
        raise ContractError("writer: 承認済み設定fileの絶対pathが必要です")
    java = root / "jdk/bin" / ("java.exe" if os.name == "nt" else "java")
    return [str(java), "-cp", _classpath(root, host["classpath"]), MAIN, "--settings", str(settings)]
