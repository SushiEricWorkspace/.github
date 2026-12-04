"""Modの正式入力正本を固定し、PG bundleの旧runtime混入を拒否する。"""

import json
from pathlib import Path
import unicodedata

from .build_inputs import canonical, digest, regular_bytes
from .contracts import ContractError, validate_relative_path


MOD_COMMIT = "6c51e2f5ae46969b30bd5c1dc2c734809966837d"
INPUTS_SHA256 = "1e0c4b3de0928c419baed0a378983b11f58e977cff505d6c77bc28bcbe15d560"
SOURCE_INPUTS = "gradle/postgresql-release-inputs.json"
BUNDLE_INPUTS = "inputs/postgresql-release-inputs.json"
MODEL_COORDINATE = "io.github.sushiericworkspace:sushieric-datamodel:0.5.0"
MOD_OUTPUTS = "inputs/mod-outputs.json"
MOD_OUTPUT_PATHS = {f"build/{kind}/{source_set}"
                    for kind in ("classes/java", "classes/kotlin", "resources")
                    for source_set in ("main", "gametest", "postgresFixture")}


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
    from .release_inputs import publication_inputs, verify_publication_layout
    verify_publication_layout(lock)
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


def _path_key(value):
    return unicodedata.normalize("NFC", value).casefold()


def freeze_mod_outputs(freezer, lock):
    """固定Mod配下のsource set出力だけを、相対pathと全file hashで記録する。"""
    source = next(source for source in lock["sources"] if source["record"]["repo"] == "SushiEricServerMod")
    root = Path(source["root"]).absolute()
    outputs = []
    for path, directory in freezer.references.items():
        if not path.is_dir():
            continue
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            raise ContractError("postgresql bundle: 固定Mod外の未記録directoryです") from None
        _require(relative in MOD_OUTPUT_PATHS, "固定Modのsource set出力ではないdirectoryです")
        outputs.append(dict(path=relative, directory=directory, files=freezer.inputs[path]))
    freezer.write(MOD_OUTPUTS, canonical(dict(version=1, sourceCommit=source["record"]["commit"],
                                             outputs=sorted(outputs, key=lambda entry: entry["path"]))))


def _verify_mod_outputs(root, manifest):
    record = json.loads(regular_bytes(root / MOD_OUTPUTS))
    _require(record.keys() == {"version", "sourceCommit", "outputs"}
             and type(record["version"]) is int and record["version"] == 1
             and record["sourceCommit"] == MOD_COMMIT, "Mod出力の契約・source commitが一致しません")
    directories = {"server": set(), "gameTest": set()}
    paths = set()
    for output in record["outputs"]:
        _require(output.keys() == {"path", "directory", "files"} and output["path"] in MOD_OUTPUT_PATHS
                 and output["path"] not in paths, "Mod出力の相対pathが未登録または重複しています")
        paths.add(output["path"])
        directory = "classes/" + digest(canonical(output["files"]))
        _require(output["directory"] == directory, "Mod出力のdirectory hashが一致しません")
        prefix = directory + "/"
        observed = [dict(entry, path=entry["path"][len(prefix):]) for entry in manifest["files"]
                    if entry["path"].startswith(prefix)]
        expected = output["files"] or [dict(path=".runtime-empty", kind="regular", size=0, sha256=digest(b""))]
        _require(observed == expected, "Mod出力のfile集合・hashが一致しません")
        directories["gameTest"].add(_path_key(directory))
        if output["path"].endswith("/main"):
            directories["server"].add(_path_key(directory))
    return directories


def _verify_launch_inputs(root, manifest, launch, dependencies):
    from .generated_resources import verify_generated_resources
    generated = verify_generated_resources(root, manifest, launch, dependencies)
    audited = {_path_key(entry["file"]) for entry in dependencies} | {_path_key(path) for path in generated}
    files = {_path_key(entry["path"]) for entry in manifest["files"]}
    directories = _verify_mod_outputs(root, manifest)
    separator = ";" if launch["platform"] == "Windows" else ":"

    def check(name, role):
        validate_relative_path(name)
        key = _path_key(name)
        _require(key in audited and key in files or key in directories[role],
                 "起動classpathに未監査の入力があります")

    def check_tokens(value, role):
        for item in filter(None, value.split(separator)):
            _require(item.startswith("${bundle}/"), "起動classpathに外部参照があります")
            check(item[len("${bundle}/"):], role)

    for role in ("server", "gameTest"):
        for name in launch["profiles"][role]["classpath"]:
            check(name, role)
        config = regular_bytes(root / f"launch/{role}-launch.cfg").decode("utf-8")
        for line in config.splitlines():
            key, _, value = line.strip().partition("=")
            if key.strip() == "fabric.classPathGroups":
                check_tokens(value, role)
            if key.strip() == "fabric.remapClasspathFile":
                _require(value == f"${{run}}/.launch/{role}-remap-classpath.txt",
                         "remap classpathの参照先が一致しません")
        check_tokens(regular_bytes(root / f"launch/{role}-remap-classpath.txt").decode("utf-8"), role)


def verify_postgresql_bundle(root, manifest, lock):
    """外部worktreeや通信を使わずPG固定入力と旧helper不在を検査する。"""
    verify_inputs(regular_bytes(root / BUNDLE_INPUTS), lock, manifest["sources"])
    dependencies = json.loads(regular_bytes(root / "inputs/dependencies.json"))
    selected = lock["librarySelection"]
    verify_dependency_selection(dependencies, selected)
    launch = json.loads(regular_bytes(root / "launch/profiles.json"))
    profiles = launch["profiles"]
    _verify_launch_inputs(root, manifest, launch, dependencies)
    pg_property = "-Dsushieric.postgresql.settings="
    _require([arg for arg in profiles["gameTest"]["jvmArgs"] if arg.startswith(pg_property)]
             == [pg_property + "${run}/postgresql.json"], "GameTestのPG設定slotが一致しません")
    _require(not any(arg.startswith(pg_property) for arg in profiles["server"]["jvmArgs"]),
             "通常exportにGameTest PG設定を混在できません")
    from .postgresql_native import verify_native
    verify_native(root, dependencies, launch["platform"], launch["machine"])
    _require(manifest["launch"] == {key: profiles["server"][key] for key in ("mainClass", "classpath", "jvmArgs")},
             "runtimeとserver profileが一致しません")
    for name in ("dataModelCoordinate", "combatCoreCoordinate"):
        jars = [entry["file"] for entry in dependencies if entry["coordinate"] == selected[name]
                and entry["file"].endswith(".jar")]
        _require(len(jars) == 1 and all(profiles[role]["classpath"].count(jars[0]) == 1 for role in ("server", "gameTest")),
                 "起動classpathが固定DataModel/Coreを参照していません")
    _require([source["record"] for source in lock["sources"]] == manifest["sources"],
             "source lockとruntimeの入力記録が一致しません")
    offline, offline_descriptor = "adapter/offline-controller", "adapter/offline-controller.json"
    from .database_proxy_bundle import DIRECTORY as proxy, DESCRIPTOR as proxy_descriptor
    paths = {_path_key(entry["path"]) for entry in manifest["files"]}
    _require(not any(path in (offline_descriptor, proxy_descriptor)
                     or path.startswith((offline + "/", proxy + "/")) for path in paths),
             "旧C/W helperはPG bundleへ収録できません")
    _require("launch/managed-server-candidate.json" not in paths,
             "旧managed承認候補はPG bundleへ収録できません")
