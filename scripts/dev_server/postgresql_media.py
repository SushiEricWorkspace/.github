"""公開Snapshot APIのplanとworld/shopの実file集合を照合する。"""

import hashlib
import os
from pathlib import Path
import stat
import unicodedata

from .contracts import absolute_path, path_identity
from .local_ipc import plain_path
from .registry import require


def _file(path: Path) -> dict:
    plain_path(path)
    before = path.stat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1,
            "UNSUPPORTED_FILE", "媒体には独立した通常ファイルが必要です")
    with path.open("rb") as reader:
        opened = os.fstat(reader.fileno())
        require(os.path.samestat(before, opened), "PROOF_MISMATCH", "読取対象が差し替えられました")
        sha256 = hashlib.file_digest(reader, "sha256").hexdigest()
        held = os.fstat(reader.fileno())
    plain_path(path)
    after = path.stat()
    require(os.path.samestat(opened, after) and after.st_nlink == 1
            and (before.st_size, before.st_mtime_ns)
            == (opened.st_size, opened.st_mtime_ns)
            == (held.st_size, held.st_mtime_ns)
            == (after.st_size, after.st_mtime_ns),
            "PROOF_MISMATCH", "読取中にファイルが変更されました")
    return {"type": "file", "sha256": sha256, "bytes": after.st_size}


def _inventory(root: Path, *, world=False, excluded_shop: Path | None = None) -> dict:
    entries = {}
    identities = set()

    def fail(error):
        raise error

    before = root.stat()
    for directory, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        plain_path(Path(directory))
        for name in sorted([*dirs, *names]):
            path = Path(directory) / name
            plain_path(path)
            relative = path.relative_to(root).as_posix()
            absolute_path("C:/snapshot/" + relative)
            identity = unicodedata.normalize("NFC", relative).casefold()
            require(identity not in identities, "UNSUPPORTED_FILE", "媒体内のパス表記が衝突しています")
            identities.add(identity)
            if path == excluded_shop:
                dirs.remove(name)
                continue
            if world and relative == "sushieric/db-access.lock":
                continue
            entries[relative] = {"type": "directory"} if path.is_dir() else _file(path)
    plain_path(root)
    require(os.path.samestat(before, root.stat()), "PROOF_MISMATCH", "媒体rootが差し替えられました")
    return entries


def verify_snapshot_files(world: Path, shop: Path, plan: dict) -> None:
    """公開codecで検証済みのplanにworld/shopの全file・directoryを照合する。

    呼出元がSnapshotSessionのOS lockとmaintenance fenceを保持して使用する。
    本関数は正常停止・DB内容・planの真正性を証明せず、読取以外の作用も行わない。
    元worldでは本人のdb-access.lockとworld内shopを除外し、session.lockは含める。
    """
    for root in (world, shop):
        require(root.is_absolute(), "INVALID_INPUT", "絶対パスを指定してください")
        plain_path(root)
        require(root.is_dir(), "INVALID_INPUT", "通常directoryが必要です")
    world_key, shop_key = path_identity(world), path_identity(shop)
    require(not world_key.is_relative_to(shop_key), "INVALID_INPUT", "worldをshop内に配置できません")
    excluded_shop = shop if shop.is_relative_to(world) else None
    require(not shop_key.is_relative_to(world_key) or excluded_shop is not None,
            "INVALID_INPUT", "別表記のrootをworld内として扱えません")
    require(_inventory(world, world=True, excluded_shop=excluded_shop) == plan["worldFiles"],
            "PROOF_MISMATCH", "worldのfile集合・directory・サイズ・hashがplanと一致しません")
    require(_inventory(shop) == plan["shopFiles"],
            "PROOF_MISMATCH", "shopのfile集合・directory・サイズ・hashがplanと一致しません")
