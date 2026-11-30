"""Loom生成resourceをcompile前lockと依存の出典へ結ぶ。"""

import json
from pathlib import Path
import re

from .build_inputs import canonical, digest, regular_bytes
from .contracts import ContractError, validate_relative_path


DESCRIPTOR = "inputs/generated-resources.json"


def _require(condition, message):
    if not condition:
        raise ContractError("generated resource: " + message)



def dli_inputs(raw):
    """実DLIの有効なserver設定から、group境界とremap参照を取り出す。"""
    section, values = None, {}
    for line in raw.decode("utf-8").splitlines():
        if line and not line.startswith((" ", "\t")):
            section = line
        if section in {"commonProperties", "serverProperties"} and line.startswith("\t"):
            key, separator, value = line[1:].partition("=")
            if separator and key in {"fabric.classPathGroups", "fabric.remapClasspathFile"}:
                _require(key not in values, "DLIのclasspath設定が重複しています")
                values[key] = value
    _require(values.keys() == {"fabric.classPathGroups", "fabric.remapClasspathFile"},
             "DLIのgroup/remap設定が不足しています")
    import os
    groups = ([group.split(os.pathsep) for group in values["fabric.classPathGroups"].split(os.pathsep * 2)]
              if values["fabric.classPathGroups"] else [])
    _require(all(group and all(group) for group in groups), "DLIに空のgroup/entryがあります")
    return groups, values["fabric.remapClasspathFile"]


def check_dli_groups(raw, declared, classpath, outputs, role):
    """宣言との完全一致を確認し、profile外・役割外のdirectoryを拒否する。"""
    groups, remap = dli_inputs(raw)
    _require(groups == declared, "DLIとlaunchConfigのgroupが一致しません")
    for group in groups:
        for path in group:
            _require(path in classpath, "DLIにprofile classpath外の未監査entryがあります")
            if path in outputs:
                _require(role == "gameTest" or outputs[path].endswith("/main"),
                         "起動classpathに未監査のMod出力（役割外）があります")
    return remap


def check_remap_order(freezer, path, entries, locked):
    """実remap fileと正規化済みの宣言を、順序/path/hash/compile前lockで照合する。"""
    import os
    raw = freezer.read(path)
    _require(locked.get(str(path)) == {digest(raw)}, "remap fileのcompile前lockが一致しません")
    paths = raw.decode("utf-8").strip().split(os.pathsep)
    _require(paths == [entry[0] for entry in entries], "remapInputsの順序/pathが一致しません")
    for source, sha256 in entries:
        _require(Path(source).is_absolute() and locked.get(source) == {sha256},
                 "remap entryのcompile前lockが一致しません")
        _require(digest(freezer.read(Path(source))) == sha256, "remap entryの実hashが一致しません")


def _intermediary_entry(raw, entry):
    from io import BytesIO
    from zipfile import ZipFile, BadZipFile
    _require(entry == "mappings/mappings.tiny", "intermediaryのentryが一致しません")
    try:
        with ZipFile(BytesIO(raw)) as archive:
            _require(archive.namelist().count(entry) == 1, "intermediaryのentryが欠落または重複しています")
            return archive.read(entry)
    except (BadZipFile, KeyError):
        raise ContractError("generated resource: intermediary JAR/entryが不正です") from None


def _check_intermediary(root, origins, version):
    artifacts = [origin for origin in origins if origin["source"] == "artifact"
                 and origin["coordinate"] == "net.fabricmc:intermediary:" + version]
    tiny = [origin for origin in origins if origin["source"] == "loom-intermediary-tiny"]
    _require(len(artifacts) == 1 and len(tiny) == 1, "v2.2のintermediary artifact/tinyが必要です")
    artifact, tiny = artifacts[0], tiny[0]
    _require(artifact.keys() == {"source", "coordinate", "file", "sha256", "entry", "entrySha256"}
             and type(artifact["entrySha256"]) is str
             and artifact["entrySha256"] == tiny["sha256"], "intermediary entrySha256/tinyが一致しません")
    entry = _intermediary_entry(regular_bytes(root / artifact["file"]), artifact["entry"])
    raw = regular_bytes(root / tiny["file"])
    _require(digest(entry) == artifact["entrySha256"] and digest(raw) == tiny["sha256"] and entry == raw,
             "intermediary JAR entry/tinyのbytesが一致しません")

def freeze_generated_resources(freezer, recipe, lock):
    """追補v2の生成物・DLI・remap入力を監査し、外部pathなしで収録する。"""
    import hashlib
    import os
    from .postgresql_bundle import MOD_OUTPUTS
    resources = recipe.get("generatedResources", [])
    _require(type(resources) is list, "配列が必要です")
    classpath = {path for profile in recipe["profiles"].values() for path in profile["classpath"]}
    locked = {}
    for entry in recipe["dependencyInputs"]:
        locked.setdefault(entry["path"], set()).add(entry["sha256"])

    def file_record(entry, candidates=None):
        _require(type(entry) is dict and entry.keys() == {"coordinate", "path", "sha256"},
                 "由来の形式が一致しません")
        _require(all(type(entry[name]) is str for name in entry)
                 and Path(entry["path"]).is_absolute()
                 and re.fullmatch("[0-9a-f]{64}", entry["sha256"]) is not None,
                 "由来のpath/hashが不正です")
        _require(locked.get(entry["path"]) == {entry["sha256"]}, "未監査入力のcompile前lockが一致しません")
        if candidates is not None:
            _require(any(item["coordinate"] == entry["coordinate"] and item["path"] == entry["path"]
                         and item.get("sha256", entry["sha256"]) == entry["sha256"] for item in candidates),
                     "未監査のgenerator/pluginまたはorigin/artifactです")
        _require(digest(freezer.read(Path(entry["path"]))) == entry["sha256"], "実入力hashが一致しません")
        return dict(coordinate=entry["coordinate"], file=freezer.copy(Path(entry["path"])), sha256=entry["sha256"])

    downloads = {}
    _require(type(recipe.get("mojangDownloads", [])) is list, "Mojang download一覧が不正です")
    for entry in recipe.get("mojangDownloads", []):
        _require(type(entry) is dict and entry.keys() == {"id", "path", "sha256", "sha1"}
                 and entry["id"] in {"client", "server"} and entry["id"] not in downloads
                 and type(entry["sha1"]) is str and re.fullmatch("[0-9a-f]{40}", entry["sha1"]),
                 "Mojang downloadの形式/IDが不正です")
        frozen = file_record(dict(coordinate="", path=entry["path"], sha256=entry["sha256"]))
        _require(hashlib.sha1(freezer.read(Path(entry["path"]))).hexdigest() == entry["sha1"],
                 "Mojang version metadataのsha1と一致しません")
        downloads[entry["id"]] = dict(id=entry["id"], file=frozen["file"], sha256=entry["sha256"], sha1=entry["sha1"])

    generated, used_downloads = {}, set()
    remap_refs = [(item.get("kind"), item.get("path"), item.get("sha256"))
                  for profile in recipe["profiles"].values() for item in profile.get("remapInputs", [])
                  if type(item) is dict and item.get("source") == "generated"]
    for entry in resources:
        _require(type(entry) is dict and entry.keys() ==
                 {"kind", "path", "sha256", "generator", "origins", "minecraftVersion"}
                 and entry["kind"] in {"loom-mappings", "loom-minecraft"}, "未知のkindまたは形式です")
        _require(type(entry["path"]) is str and entry["path"] not in generated, "重複した生成resourceです")
        if entry["kind"] == "loom-mappings":
            _require(entry["path"] in classpath, "classpath外の生成mappingです")
        else:
            _require((entry["kind"], entry["path"], entry["sha256"]) in remap_refs,
                     "loom-minecraftにremapInputs参照がありません")
        _require(entry["minecraftVersion"] == recipe["minecraftVersion"], "Minecraft versionが一致しません")
        generator = file_record(entry["generator"], recipe["plugins"])
        _require(generator["coordinate"].startswith("net.fabricmc:fabric-loom:"), "generatorはLoomではありません")
        _require(type(entry["origins"]) is list and bool(entry["origins"]), "生成元入力が必要です")
        origins = []
        for origin in entry["origins"]:
            _require(type(origin) is dict, "生成元入力の形式が不正です")
            source = origin.get("source", "artifact")
            if source == "mojang":
                _require(entry["kind"] == "loom-minecraft" and origin.keys() == {"source", "id"}
                         and origin["id"] in downloads, "未記録のMojang download参照です")
                used_downloads.add(origin["id"])
                origins.append(dict(source="mojang", id=origin["id"]))
            elif source == "loom-intermediary-tiny":
                _require(entry["kind"] == "loom-minecraft" and origin.keys() == {"source", "path", "sha256"},
                         "intermediary tinyの形式が不正です")
                frozen = file_record(dict(coordinate="", path=origin["path"], sha256=origin["sha256"]))
                origins.append(dict(source=source, file=frozen["file"], sha256=frozen["sha256"]))
            else:
                _require(source == "artifact", "未知の生成元出典です")
                extras = {key: value for key, value in origin.items() if key in {"entry", "entrySha256"}}
                _require(not extras or entry["kind"] == "loom-minecraft", "mapping originに未知のentry欄があります")
                raw = {key: value for key, value in origin.items() if key not in {"source", "entry", "entrySha256"}}
                origins.append(dict(source="artifact", **file_record(raw, recipe["artifacts"]), **extras))
        _require(len({canonical(origin) for origin in origins}) == len(origins), "生成元入力が重複しています")
        if entry["kind"] == "loom-minecraft":
            _require(any(o["source"] == "mojang" for o in origins), "Minecraft download入力が必要です")
            _check_intermediary(freezer.root, origins, recipe["minecraftVersion"])
        file = file_record(dict(coordinate="", path=entry["path"], sha256=entry["sha256"]))
        generated[entry["path"]] = dict(kind=entry["kind"], file=file["file"], sha256=file["sha256"],
            generator=generator, origins=origins, minecraftVersion=entry["minecraftVersion"])
    _require(used_downloads == downloads.keys(), "未使用のMojang download宣言があります")

    mod = Path(next(source["root"] for source in lock["sources"] if source["record"]["repo"] == "SushiEricServerMod"))
    outputs = {str(mod / item["path"]): item["path"]
               for item in json.loads(regular_bytes(freezer.root / MOD_OUTPUTS))["outputs"]}
    profiles = {}
    for role in ("server", "gameTest"):
        profile = recipe["profiles"][role]
        config = profile.get("launchConfig")
        _require(type(config) is dict and config.keys() == {"originalSha256", "classPathGroups", "removedEntries"}
                 and type(config["originalSha256"]) is str and re.fullmatch("[0-9a-f]{64}", config["originalSha256"])
                 and type(config["classPathGroups"]) is str and type(config["removedEntries"]) is list,
                 "launchConfigの形式が不正です")
        removed = config["removedEntries"]
        _require(all(type(path) is str and Path(path).is_absolute() and path not in profile["classpath"] for path in removed)
                 and len(set(removed)) == len(removed), "removedEntriesが不正です")
        configs = [arg.split("=", 1)[1] for arg in profile["jvmArgs"] if arg.startswith("-Dfabric.dli.config=")]
        _require(len(configs) == 1, "DLI設定が一意ではありません")
        raw = freezer.read(Path(configs[0]))
        groups, _ = dli_inputs(raw)
        group_text = (os.pathsep * 2).join(os.pathsep.join(group) for group in groups)
        _require(group_text == config["classPathGroups"], "DLIとlaunchConfigの文字列が一致しません")
        remap_path = Path(check_dli_groups(raw, groups, profile["classpath"], outputs, role))
        entries = profile.get("remapInputs")
        _require(type(entries) is list, "remapInputsが必要です")
        ordered, frozen_inputs = [], []
        for entry in entries:
            _require(type(entry) is dict and entry.get("source") in {"artifact", "generated"},
                     "未知のremapInputs出典です")
            if entry["source"] == "artifact":
                frozen = dict(source="artifact", **file_record(
                    {key: value for key, value in entry.items() if key != "source"}, recipe["artifacts"]))
            else:
                _require(entry.keys() == {"source", "kind", "path", "sha256"}
                         and type(entry["path"]) is str and entry["path"] in generated, "未記録のremap生成物です")
                resource = generated[entry["path"]]
                _require(entry["kind"] == resource["kind"] and entry["sha256"] == resource["sha256"],
                         "remapInputsと生成物のkind/hashが一致しません")
                frozen = dict(source="generated", **{key: resource[key] for key in ("kind", "file", "sha256")})
            ordered.append((entry["path"], entry["sha256"]))
            frozen_inputs.append(frozen)
        check_remap_order(freezer, remap_path, ordered, locked)
        frozen_remap = regular_bytes(freezer.root / ("launch/" + role + "-remap-classpath.txt"))
        profiles[role] = dict(launchConfig=dict(originalSha256=config["originalSha256"],
            classPathGroups=[[freezer.copy(Path(path)) for path in group] for group in groups],
            removedEntriesSha256=[digest(path.encode("utf-8")) for path in removed]),
            remap=dict(sourceSha256=digest(freezer.read(remap_path)), sha256=digest(frozen_remap), inputs=frozen_inputs))
    freezer.write(DESCRIPTOR, canonical(dict(version=2, resources=list(generated.values()),
                                            mojangDownloads=list(downloads.values()), profiles=profiles)))


def verify_generated_resources(root, manifest, launch, dependencies):
    """収録由来とDLI/remapを、外部pathや元worktreeを読まずに再検証する。"""
    import hashlib
    record = json.loads(regular_bytes(root / DESCRIPTOR))
    _require(type(record) is dict and record.keys() == {"version", "resources", "mojangDownloads", "profiles"}
             and type(record["version"]) is int and record["version"] == 2
             and type(record["resources"]) is list and type(record["mojangDownloads"]) is list
             and type(record["profiles"]) is dict and record["profiles"].keys() == {"server", "gameTest"},
             "記録の形式が一致しません")
    classpath = {path for profile in launch["profiles"].values() for path in profile["classpath"]}
    minecraft = next(tool["version"] for tool in manifest["tools"] if tool["name"] == "minecraft")
    loom = next(tool for tool in manifest["tools"] if tool["name"] == "loom")

    def check_file(entry, dependency=False):
        keys = {"file", "sha256", "coordinate"} if dependency else {"file", "sha256"}
        _require(type(entry) is dict and entry.keys() == keys
                 and type(entry["file"]) is str and type(entry["sha256"]) is str
                 and re.fullmatch("[0-9a-f]{64}", entry["sha256"]) is not None, "収録由来の形式が不正です")
        validate_relative_path(entry["file"])
        _require(entry["file"].startswith("files/" + entry["sha256"] + "/")
                 and digest(regular_bytes(root / entry["file"])) == entry["sha256"], "収録hashが一致しません")
        if dependency:
            _require(dict(coordinate=entry["coordinate"], file=entry["file"]) in dependencies,
                     "監査済み依存に由来がありません")

    downloads = {}
    for entry in record["mojangDownloads"]:
        _require(type(entry) is dict and entry.keys() == {"id", "file", "sha256", "sha1"}
                 and entry["id"] in {"client", "server"} and entry["id"] not in downloads
                 and type(entry["sha1"]) is str and re.fullmatch("[0-9a-f]{40}", entry["sha1"]),
                 "収録Mojang downloadが不正です")
        check_file({key: entry[key] for key in ("file", "sha256")})
        _require(hashlib.sha1(regular_bytes(root / entry["file"])).hexdigest() == entry["sha1"],
                 "収録downloadのsha1が一致しません")
        downloads[entry["id"]] = entry
    generated, used_downloads = {}, set()
    for entry in record["resources"]:
        _require(type(entry) is dict and entry.keys() ==
                 {"kind", "file", "sha256", "generator", "origins", "minecraftVersion"}
                 and entry["kind"] in {"loom-mappings", "loom-minecraft"}, "未知の収録kindまたは形式です")
        _require(type(entry["file"]) is str and entry["file"] not in generated, "重複した収録生成resourceです")
        check_file({key: entry[key] for key in ("file", "sha256")})
        _require(entry["minecraftVersion"] == minecraft, "収録Minecraft versionが一致しません")
        check_file(entry["generator"], True)
        _require(entry["generator"]["coordinate"] == "net.fabricmc:fabric-loom:" + loom["version"]
                 and entry["generator"]["sha256"] == loom["sha256"], "固定Loomとgeneratorが一致しません")
        origins = entry["origins"]
        _require(type(origins) is list and bool(origins), "収録生成元入力が必要です")
        for origin in origins:
            _require(type(origin) is dict and origin.get("source") in {"artifact", "mojang", "loom-intermediary-tiny"}, "収録生成元出典が不正です")
            if origin["source"] == "artifact":
                _require(not any(key in origin for key in ("entry", "entrySha256")) or entry["kind"] == "loom-minecraft",
                         "収録mapping originに未知のentry欄があります")
                check_file({key: value for key, value in origin.items() if key not in {"source", "entry", "entrySha256"}}, True)
            elif origin["source"] == "loom-intermediary-tiny":
                _require(entry["kind"] == "loom-minecraft" and origin.keys() == {"source", "file", "sha256"},
                         "収録tinyの形式が不正です")
                check_file({key: origin[key] for key in ("file", "sha256")})
            else:
                _require(entry["kind"] == "loom-minecraft" and origin.keys() == {"source", "id"}
                         and origin["id"] in downloads, "未記録の収録Mojang参照です")
                used_downloads.add(origin["id"])
        _require(len({canonical(origin) for origin in origins}) == len(origins), "収録生成元入力が重複しています")
        if entry["kind"] == "loom-mappings":
            _require(entry["file"] in classpath, "収録classpath外の生成mappingです")
        else:
            _require(any(o["source"] == "mojang" for o in origins), "収録Minecraft downloadが不足しています")
            _check_intermediary(root, origins, minecraft)
        generated[entry["file"]] = entry
    _require(used_downloads == downloads.keys(), "未使用の収録downloadがあります")
    referenced = set()
    separator = ";" if launch["platform"] == "Windows" else ":"
    for role in ("server", "gameTest"):
        profile = record["profiles"][role]
        _require(type(profile) is dict and profile.keys() == {"launchConfig", "remap"}, "収録launch監査が不正です")
        config, remap = profile["launchConfig"], profile["remap"]
        _require(type(config) is dict and config.keys() == {"originalSha256", "classPathGroups", "removedEntriesSha256"}
                 and type(config["originalSha256"]) is str and re.fullmatch("[0-9a-f]{64}", config["originalSha256"])
                 and type(config["classPathGroups"]) is list
                 and all(type(group) is list and bool(group) and all(type(path) is str for path in group)
                         for group in config["classPathGroups"])
                 and type(config["removedEntriesSha256"]) is list
                 and all(type(sha) is str and re.fullmatch("[0-9a-f]{64}", sha) for sha in config["removedEntriesSha256"]),
                 "収録launchConfigが不正です")
        dli = regular_bytes(root / ("launch/" + role + "-launch.cfg")).decode("utf-8")
        observed = [line.strip().split("=", 1)[1] for line in dli.splitlines()
                    if line.strip().startswith("fabric.classPathGroups=")]
        expected = (separator * 2).join(separator.join("$" + "{bundle}/" + path for path in group)
                                      for group in config["classPathGroups"])
        _require(observed == [expected], "収録DLIと宣言groupが一致しません")
        references = [line.strip().split("=", 1)[1] for line in dli.splitlines()
                      if line.strip().startswith("fabric.remapClasspathFile=")]
        _require(references == ["$" + "{run}/.launch/" + role + "-remap-classpath.txt"],
                 "収録DLIのremap参照が一致しません")
        _require(all(path in launch["profiles"][role]["classpath"] for group in config["classPathGroups"] for path in group),
                 "収録DLIにprofile外entryがあります")
        _require(type(remap) is dict and remap.keys() == {"sourceSha256", "sha256", "inputs"}
                 and type(remap["inputs"]) is list and type(remap["sourceSha256"]) is str
                 and re.fullmatch("[0-9a-f]{64}", remap["sourceSha256"]), "収録remapInputsが不正です")
        raw = regular_bytes(root / ("launch/" + role + "-remap-classpath.txt"))
        _require(digest(raw) == remap["sha256"], "収録remap fileのhashが一致しません")
        ordered = []
        for entry in remap["inputs"]:
            _require(type(entry) is dict and entry.get("source") in {"artifact", "generated"}, "収録remap出典が不正です")
            if entry["source"] == "artifact":
                check_file({key: value for key, value in entry.items() if key != "source"}, True)
            else:
                _require(entry.keys() == {"source", "kind", "file", "sha256"}
                         and type(entry["file"]) is str and entry["file"] in generated, "収録remapの生成物がありません")
                resource = generated[entry["file"]]
                _require(entry["kind"] == resource["kind"] and entry["sha256"] == resource["sha256"],
                         "収録remapの生成物kind/hashが一致しません")
                referenced.add(entry["file"])
            ordered.append("$" + "{bundle}/" + entry["file"])
        _require(raw.decode("utf-8").split(separator) == ordered, "収録remapInputsの順序/pathが一致しません")
    _require(all(entry["kind"] != "loom-minecraft" or file in referenced for file, entry in generated.items()),
             "収録loom-minecraftにremap参照がありません")
    return set(generated)
