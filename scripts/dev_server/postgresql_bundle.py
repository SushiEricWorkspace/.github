"""Modの正式入力正本を固定し、PG bundleの旧runtime混入を拒否する。"""

import json
from pathlib import Path

from .build_inputs import digest, regular_bytes
from .contracts import ContractError


MOD_COMMIT = "667d858c4f4388156daf042421a2f4f7a1033db1"
INPUTS_SHA256 = "8660ee977f3b3b435881f0326942b8fd01aebd93412b9e3fc6760fb08ebb65d2"
SOURCE_INPUTS = "gradle/postgresql-release-inputs.json"
BUNDLE_INPUTS = "inputs/postgresql-release-inputs.json"
MODEL_COORDINATE = "io.github.sushiericworkspace:sushieric-datamodel:0.4.0"


def _require(condition, message):
    if not condition:
        raise ContractError("postgresql bundle: " + message)


def verify_inputs(data, lock, sources):
    """固定Mod正本のbytesと正式成果物のhash/originを検査する。I/Oは行わない。

    sourcesはruntimeへ記録するsource record列。成果物本体/POMの検証は
    release_inputs.verify_librariesが担当し、不一致はContractErrorで拒否する。
    """
    _require(digest(data) == INPUTS_SHA256, "Modの正式入力正本が一致しません")
    inputs = json.loads(data)
    _require(lock.get("sourceLockVersion") == 2, "正式source lock v2が必要です")
    mod = [source for source in sources if source["repo"] == "SushiEricServerMod"]
    _require(len(mod) == 1 and mod[0]["commit"] == MOD_COMMIT
             and mod[0]["dirtyPatchSha256"] == digest(b"") and mod[0]["untrackedInputs"] == [],
             "固定したclean Mod commitが必要です")
    selected = lock["librarySelection"]
    _require(selected == dict(mode="release", dataModelCoordinate=inputs["dataModel"]["coordinate"],
                              hostAdapterCoordinate=inputs["host"]["coordinate"],
                              combatCoreCoordinate=inputs["core"]["coordinate"]),
             "release/devまたは正式GAVが混在しています")
    from .release_inputs import publication_inputs
    publications = publication_inputs(lock)
    _require(len(publications) == 7, "Core moduleを含む正式7成果物が必要です")
    for name in ("dataModel", "host", "core"):
        expected = inputs[name]
        entries = [entry for entry in publications if entry["coordinate"] == expected["coordinate"]]
        suffixes = {"zip": "-runtime.zip", "jar": ".jar", "pom": ".pom", "module": ".module"}
        extensions = {"host": {"zip", "pom"}, "core": {"jar", "pom", "module"}, "dataModel": {"jar", "pom"}}[name]
        _require(len(entries) == len(extensions) and {entry["extension"] for entry in entries} == extensions,
                 "成果物の種別が一致しません")
        for entry in entries:
            _require(entry["sha256"] == expected["sha256"][suffixes[entry["extension"]]]
                     and entry["origin"] == dict(mode="release", repository=expected["repository"],
                         sourceRepository=expected["sourceRepository"], sourceCommit=expected["sourceCommit"],
                         evidenceSha256=expected["publicationEvidenceSha256"]),
                     "正式成果物のhash/originが一致しません")
    for source in sources:
        name = {"SushiEricDataModel": "dataModel", "SushiEricCombatCore": "core"}.get(source["repo"])
        if name:
            _require(source["commit"] == inputs[name]["sourceCommit"]
                     and source["dirtyPatchSha256"] == digest(b"") and source["untrackedInputs"] == [],
                     "正式ライブラリとsource commitが一致しません")


def freeze_inputs(freezer, lock):
    """固定Mod worktreeから正本を収録する。hash定義を複製しない。"""
    sources = [source for source in lock["sources"] if source["record"]["repo"] == "SushiEricServerMod"]
    _require(len(sources) == 1, "Mod sourceが一意ではありません")
    data = freezer.read(Path(sources[0]["root"]) / SOURCE_INPUTS).replace(b"\r\n", b"\n")
    verify_inputs(data, lock, [source["record"] for source in lock["sources"]])
    freezer.write(BUNDLE_INPUTS, data)
    freezer.copy(Path(lock["postgresqlCoreModule"]["path"]))


def verify_dependency_selection(dependencies, selected):
    """PGの解決済み依存へ旧版・dev版の同居を許可しない。"""
    for entry in dependencies:
        group, module, _ = entry["coordinate"].split(":")
        if group.removeprefix("remapped.") == "io.github.sushiericworkspace" and module.startswith(
                ("sushieric-datamodel", "sushieric-combat-core")):
            _require(entry["coordinate"] in (selected["dataModelCoordinate"], selected["combatCoreCoordinate"]),
                     "解決依存へrelease/devまたは旧版が混在しています")


def verify_postgresql_bundle(root, manifest, lock):
    """外部worktreeや通信を使わずPG固定入力と旧helper不在を検査する。"""
    verify_inputs(regular_bytes(root / BUNDLE_INPUTS), lock, manifest["sources"])
    dependencies = json.loads(regular_bytes(root / "inputs/dependencies.json"))
    selected = lock["librarySelection"]
    verify_dependency_selection(dependencies, selected)
    profiles = json.loads(regular_bytes(root / "launch/profiles.json"))["profiles"]
    _require(manifest["launch"] == {key: profiles["server"][key] for key in ("mainClass", "classpath", "jvmArgs")},
             "runtimeとserver profileが一致しません")
    for name in ("dataModelCoordinate", "combatCoreCoordinate"):
        jars = [entry["file"] for entry in dependencies if entry["coordinate"] == selected[name]
                and entry["file"].endswith(".jar")]
        _require(len(jars) == 1 and all(profiles[role]["classpath"].count(jars[0]) == 1 for role in ("server", "gameTest")),
                 "起動classpathが固定DataModel/Coreを参照していません")
    _require([source["record"] for source in lock["sources"]] == manifest["sources"],
             "source lockとruntimeの入力記録が一致しません")
    from .offline_controller_bundle import DIRECTORY as offline, DESCRIPTOR as offline_descriptor
    from .database_proxy_bundle import DIRECTORY as proxy, DESCRIPTOR as proxy_descriptor
    _require(not any(entry["path"] in (offline_descriptor, proxy_descriptor)
                     or entry["path"].startswith((offline + "/", proxy + "/")) for entry in manifest["files"]),
             "旧C/W helperはPG bundleへ収録できません")
    _require(not any(entry["path"] == "launch/managed-server-candidate.json" for entry in manifest["files"]),
             "旧managed承認候補はPG bundleへ収録できません")
