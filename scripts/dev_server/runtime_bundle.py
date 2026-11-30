"""Loomの取得済みレシピを不変bundleへ変換する。世代・サーバーの管理は行わない。"""

import json
import os
import platform
import re
import shutil
import stat
import tempfile
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath

from .build_inputs import canonical, digest, portable_lock, regular_bytes, verify_sources
from .contracts import ContractError, LAYOUT_ID, POSTGRESQL_LAYOUT_ID, POSTGRESQL_ADAPTER, validate, validate_relative_path


def _require(condition: bool, message: str):
    if not condition:
        raise ContractError(message)


def require_data_generation(manifest: dict, generation: str) -> None:
    """verify_bundle済みDataModel runtime（v2/v3）の管理世代だけをcanonical UUIDへ限定する。

    旧Common runtime（v1）やtemplateId等の名前は対象にせず、既存値を変換しない。
    """
    if manifest["schemaVersion"] not in (2, 3):
        return
    message = "DataModel runtimeの管理世代はcanonical UUIDで指定してください"
    _require(type(generation) is str, message)
    try:
        canonical = str(uuid.UUID(generation))
    except ValueError:
        raise ContractError(message) from None
    _require(canonical == generation, message)


def _managed_argfile(arguments: list[str], encoding: str) -> bytes:
    codec = {"utf-8": "utf-8", "windows-31j": "cp932"}.get(encoding)
    _require(codec is not None, "managed launch: 未対応のencodingです")
    lines = []
    for argument in arguments:
        _require(type(argument) is str and argument and not any((ord(c) < 32 or ord(c) == 127) for c in argument),
                 "managed launch: 引数が不正です")
        try:
            raw = argument.encode(codec)
            _require(raw.decode(codec) == argument, "managed launch: encodingが往復一致しません")
        except UnicodeError:
            raise ContractError("managed launch: 引数をencodingで表現できません") from None
        lines.append(json.dumps(raw.decode("latin-1"), ensure_ascii=False).encode("latin-1"))
    return b"\n".join(lines) + b"\n"


_MANAGED_CANDIDATE = "launch/managed-server-candidate.json"
_POSTGRESQL_CANDIDATE = "launch/managed-postgresql-candidate.json"
_MANAGED_PATHS = ("bundle", "run", "auxiliary", "privateTmp", "controlDescriptor", "runtimeManifest", "proofPath")
_MANAGED_PROPERTIES = {"sushieric.managed." + name: name for name in
                       ("instanceId", "generationId", "startNonce", "proofPath", "runtimeManifest",
                        "controlDescriptor", "controlDescriptorSha256")}
_MANAGED_PROPERTIES.update({"java.io.tmpdir": "privateTmp", "fabric.dli.config": "auxiliary"})


def _managed_fields(value, names):
    _require(type(value) is dict and value.keys() == set(names), "managed launch: field集合が不正です")


def _managed_text(value, multiline=False):
    _require(type(value) is str and bool(value) and not any(
        (ord(c) < 32 or ord(c) == 127) and not (multiline and c in "\n\t") for c in value),
        "managed launch: textが不正です")
    try:
        _require(len(value.encode("utf-8")) <= 65532, "managed launch: textが上限外です")
    except UnicodeError:
        raise ContractError("managed launch: UTF-8 textが不正です") from None


def _managed_tokens(value, allowed):
    _managed_text(value, multiline=True)
    tokens = re.findall(r"\$\{([^{}]+)\}", value)
    _require(all(name in allowed for name in tokens), "managed launch: tokenのslotが不正です")
    _require("${" not in re.sub(r"\$\{[^{}]+\}", "", value), "managed launch: token構文が不正です")


def _managed_environment(value):
    _require(type(value) is dict, "managed launch: envはmappingが必要です")
    for key, item in value.items():
        _managed_text(key)
        _managed_text(item)
        _require(key.isascii() and "=" not in key and "${" not in key, "managed launch: env keyが不正です")


def _validate_managed_profile(profile):
    postgresql = type(profile) is dict and type(profile.get("version")) is int and profile["version"] == 2
    _managed_fields(profile, {"version", "purpose", "role", "platform", "argfileEncoding", "mainClass", "classpath",
                              "jvmArgs", "args", "environment", "dliText", "remapClasspath"}
                    | ({"storageContractVersion"} if postgresql else set()))
    _require(type(profile["version"]) is int and profile["version"] in (1, 2)
             and profile["purpose"] == "managed-launch-exact" and profile["role"] == "M",
             "managed launch: version/purpose/roleが不正です")
    properties = dict(_MANAGED_PROPERTIES)
    if postgresql:
        _require(type(profile["storageContractVersion"]) is int and profile["storageContractVersion"] == 2,
                 "managed launch: PG storage contract v2が必要です")
        properties["sushieric.postgresql.settings"] = "postgresSettings"
    _require(type(profile["platform"]) is str and profile["platform"] in ("Windows", "Darwin"),
             "managed launch: OSが不正です")
    _require(type(profile["argfileEncoding"]) is str and profile["argfileEncoding"] in
             (("utf-8", "windows-31j") if profile["platform"] == "Windows" else ("utf-8",)),
             "managed launch: encodingがOSと一致しません")
    _managed_environment(profile["environment"])
    if postgresql:
        _require(not any(key.upper().startswith("PG") for key in profile["environment"]),
                 "managed launch: PG環境上書きは禁止です")
    keys = [key.casefold() if profile["platform"] == "Windows" else key for key in profile["environment"]]
    _require(len(keys) == len(set(keys)), "managed launch: env keyが重複しています")
    for value in profile["environment"].values():
        _managed_tokens(value, {"privateTmp"})
    _managed_text(profile["mainClass"])
    _managed_tokens(profile["mainClass"], set())
    for name in ("jvmArgs", "args", "classpath", "remapClasspath"):
        _require(type(profile[name]) is list, "managed launch: 引数/pathはlistが必要です")
        for value in profile[name]:
            _managed_text(value)
    for name in ("classpath", "remapClasspath"):
        _require(bool(profile[name]) and len(profile[name]) == len(set(profile[name])),
                 "managed launch: classpathが空又は重複しています")
        for value in profile[name]:
            validate_relative_path(value)
            _managed_tokens(value, set())
    for value in profile["args"]:
        _managed_tokens(value, set())
        _require(not value.startswith("@"), "managed launch: 追加argfileは禁止です")
    expected_properties = {key: "${" + name + "}" for key, name in properties.items()}
    expected_properties["fabric.dli.config"] += "/server-launch.cfg"
    flags, actual_properties = set(), {}
    for argument in profile["jvmArgs"]:
        _require(not argument.startswith("@") and argument not in ("-cp", "-classpath", "--class-path")
                 and not argument.startswith("--class-path="), "managed launch: classpath/argfile混入は禁止です")
        allowed = set()
        if argument.startswith("-D"):
            key, separator, value = argument[2:].partition("=")
            _require(bool(key), "managed launch: propertyが不正です")
            flag = "property:" + key
            actual_properties[key] = value
            _require(not postgresql or not key.startswith("org.sqlite."), "managed launch: PGにSQLite propertyは使用できません")
            if key in properties:
                allowed.add(properties[key])
            elif key == "org.sqlite.tmpdir":
                _require(value == "${privateTmp}", "managed launch: SQLite temp slotが不正です")
                allowed.add("privateTmp")
        elif argument.startswith(("-Xms", "-Xmx")):
            flag = argument[:4]
        elif argument.startswith("-XX:"):
            flag = "XX:" + argument[4:].lstrip("+-").split("=", 1)[0]
        else:
            flag = argument
        _require(flag not in flags, "managed launch: JVM flag/propertyが重複しています")
        flags.add(flag)
        _managed_tokens(argument, allowed)
    _require(all(actual_properties.get(key) == value for key, value in expected_properties.items()),
             "managed launch: 必須propertyのtokenが一致しません")
    _require("-XX:+DisableAttachMechanism" in profile["jvmArgs"], "managed launch: attach禁止が必要です")
    _managed_text(profile["dliText"], multiline=True)
    _require("\ufeff" not in profile["dliText"], "managed launch: DLIのBOMは禁止です")
    _managed_tokens(profile["dliText"], {"bundle", "auxiliary"})


def validate_managed_launch(profile: dict, context: dict, observed: dict) -> None:
    """承認済みM/server templateとP正本値から展開済み起動入力の完全一致を純粋に検査する。

    file/OS/環境を読み取らず、引数も変更しない。不一致はContractError。
    通常launchでも使用する。profile承認・native本人・実起動は呼出側で別途検証する。
    """
    _validate_managed_profile(profile)
    paths = (*_MANAGED_PATHS, "postgresSettings") if profile["version"] == 2 else _MANAGED_PATHS
    _managed_fields(context, (*paths, "instanceId", "generationId", "startNonce", "controlDescriptorSha256"))
    path_type = PureWindowsPath if profile["platform"] == "Windows" else PurePosixPath
    for name, value in context.items():
        _managed_text(value)
        _require("${" not in value, "managed launch: context内のtokenは禁止です")
        if name in paths:
            _require(path_type(value).is_absolute(), "managed launch: 絶対pathが必要です")
    for name in ("instanceId", "startNonce"):
        _require(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", context[name]) is not None,
                 "managed launch: 識別子が不正です")
    require_data_generation({"schemaVersion": 2}, context["generationId"])
    _require(re.fullmatch(r"[0-9a-f]{64}", context["controlDescriptorSha256"]) is not None,
             "managed launch: descriptor hashが不正です")
    _managed_fields(observed, ("argv", "cwd", "environment", "auxiliaryFiles"))
    _managed_text(observed["cwd"])
    _require(path_type(observed["cwd"]).is_absolute(), "managed launch: cwdが不正です")
    _managed_environment(observed["environment"])
    keys = [key.casefold() if profile["platform"] == "Windows" else key for key in observed["environment"]]
    _require(len(keys) == len(set(keys)), "managed launch: env keyが重複しています")
    expected = _expand_managed_launch(profile, context)
    _managed_fields(observed["auxiliaryFiles"], expected["auxiliaryFiles"])
    _require(all(type(value) is bytes for value in observed["auxiliaryFiles"].values()),
             "managed launch: 補助fileはbytesが必要です")
    _require(observed == expected, "managed launch: 展開後の起動入力が一致しません")


def _expand_managed_launch(profile, context):
    path_type = PureWindowsPath if profile["platform"] == "Windows" else PurePosixPath
    expand = lambda value: re.sub(r"\$\{([^{}]+)\}", lambda match: context[match[1]], value)
    expected_env = {key: expand(value) for key, value in profile["environment"].items()}
    dli = expand(profile["dliText"])
    if profile["platform"] == "Windows":
        dli = dli.replace("\n", "\r\n")
    separator = ";" if profile["platform"] == "Windows" else ":"
    bundle = path_type(context["bundle"])
    classpath = separator.join(str(bundle / value) for value in profile["classpath"])
    remap = separator.join(str(bundle / value) for value in profile["remapClasspath"])
    arguments = [*map(expand, profile["jvmArgs"]), "-cp", classpath, profile["mainClass"], *profile["args"]]
    expected_files = {"java.args": _managed_argfile(arguments, profile["argfileEncoding"]),
                      "server-launch.cfg": dli.encode("utf-8"),
                      "server-remap-classpath.txt": remap.encode("utf-8")}
    java = bundle / "jdk/bin" / ("java.exe" if profile["platform"] == "Windows" else "java")
    expected_argv = [str(java), "@" + str(path_type(context["auxiliary"]) / "java.args")]
    _require(all(len(raw) <= 65532 for raw in expected_files.values())
             and len(canonical(expected_argv)) <= 65532 and len(canonical(expected_env)) <= 65532,
             "managed launch: 補助file/argv/envが上限外です")
    return {"argv": expected_argv, "cwd": context["run"], "environment": expected_env, "auxiliaryFiles": expected_files}


def _read_managed_profile(data: bytes) -> dict:
    _require(type(data) is bytes and 0 < len(data) <= 65532, "managed candidate: サイズが上限外です")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _require(key not in result, "managed candidate: JSON keyが重複しています")
            result[key] = value
        return result
    try:
        profile = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except (UnicodeError, json.JSONDecodeError):
        raise ContractError("managed candidate: UTF-8 JSONが必要です") from None
    _validate_managed_profile(profile)
    return profile


def _match_managed_candidate(root: Path, profile: dict):
    descriptor = json.loads(regular_bytes(root / "launch/profiles.json"))
    _require(profile["platform"] == descriptor["platform"], "managed candidate: 作成OSが一致しません")
    source = descriptor["profiles"]["server"]
    for key in ("mainClass", "classpath", "args"):
        _require(profile[key] == source[key], "managed candidate: exportのmain/classpath/argsが一致しません")
    _require((root / "launch/server-launch.cfg").exists()
             and (root / "launch/server-remap-classpath.txt").exists(),
             "managed candidate: 実DLI/remap入力がありません")
    dli = regular_bytes(root / "launch/server-launch.cfg").decode("utf-8")
    _require(profile["dliText"] == dli.replace("${run}/.launch", "${auxiliary}"),
             "managed candidate: exportのDLI bytesが一致しません")
    separator = ";" if profile["platform"] == "Windows" else ":"
    remap = regular_bytes(root / "launch/server-remap-classpath.txt").decode("utf-8").split(separator)
    _require(all(value.startswith("${bundle}/") for value in remap)
             and profile["remapClasspath"] == [value[len("${bundle}/"):] for value in remap],
             "managed candidate: exportのremap bytesが一致しません")
    additions = {"-D" + key + "=${" + value + "}" for key, value in _MANAGED_PROPERTIES.items()
                 if key != "fabric.dli.config"}
    additions.update({"-XX:+DisableAttachMechanism", "-Dorg.sqlite.tmpdir=${privateTmp}"})
    if profile["version"] == 2:
        additions.discard("-Dorg.sqlite.tmpdir=${privateTmp}")
        additions.add("-Dsushieric.postgresql.settings=${postgresSettings}")
        if profile["platform"] in {"Windows", "Darwin"}:
            if profile["platform"] == "Darwin":
                from .postgresql_darwin import JVM_ARGS
            else:
                from .postgresql_native import JVM_ARGS
            additions.update(JVM_ARGS)
            _require(all(argument in profile["jvmArgs"] for argument in JVM_ARGS),
                     "managed candidate: 固定JNA nativeの設定が必要です")
    original = [value.replace("${run}/.launch", "${auxiliary}") for value in source["jvmArgs"]]
    if profile["version"] == 2:
        original = [value + "=" if value.startswith("-D") and "=" not in value else value
                    for value in original]
    index = 0
    for argument in profile["jvmArgs"]:
        if index < len(original) and argument == original[index]:
            index += 1
        else:
            _require(argument in additions, "managed candidate: export外のJVM差分は未対応です")
    _require(index == len(original), "managed candidate: exportのJVM引数が欠落又は変更されています")


def validate_bundle_managed_launch(root: Path, context: dict, observed: dict) -> None:
    """検証済みbundleの候補を読み、caller独立のContext/Observedと既exact契約で照合する。

    candidate不在・bytes改変・束縛不一致はContractError。入力を生成せず、通常launchも呼ばない。
    candidate承認、native由来、P正本contextの真正性や管理受付の保証は行わない。
    """
    root = root.absolute()
    manifest = verify_bundle(root)
    _validate_verified_managed_launch(root, context, observed, manifest)


def _validate_verified_managed_launch(root, context, observed, manifest):
    """同じ承認処理で直前に検証したbundleのmanifestを再利用する。"""
    candidate_path = _POSTGRESQL_CANDIDATE if manifest["schemaVersion"] == 3 else _MANAGED_CANDIDATE
    entries = [entry for entry in manifest["files"] if entry["path"] == candidate_path]
    _require(len(entries) == 1, "managed candidate: bundleに候補がありません")
    data = regular_bytes(root / candidate_path)
    _require(digest(data) == entries[0]["sha256"], "managed candidate: raw hashが一致しません")
    _require(type(context) is dict and context.get("bundle") == str(root)
             and context.get("runtimeManifest") == str(root / "runtime.json"),
             "managed candidate: Contextのbundle/runtimeManifestが一致しません")
    validate_managed_launch(_read_managed_profile(data), context, observed)


def _directory(path: Path):
    """既存の親も含めてリンク・reparse pointを拒否する。"""
    for parent in [path, *path.parents]:
        if parent.exists() or parent.is_symlink():
            info = parent.lstat()
            _require(stat.S_ISDIR(info.st_mode) and not
                     getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                     "directory: 通常ディレクトリ以外は使用できません")


def _files(root: Path) -> list[dict]:
    entries = []
    def fail(error):
        raise error
    for directory, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        _directory(Path(directory))
        for name in dirs:
            _directory(Path(directory) / name)
        for name in names:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            validate_relative_path(relative)
            data = regular_bytes(path)
            entries.append({"path": relative, "kind": "regular", "size": len(data), "sha256": digest(data)})
    return sorted(entries, key=lambda entry: entry["path"])


def _assert_portable(value: str):
    # bundle/runのプレースホルダー以外に、絶対パスを隠した起動引数を許さない。
    remainder = value.replace("${bundle}", "BUNDLE").replace("${run}", "RUN")
    _require(not re.search(r"[A-Za-z]:[\\/]|(?:^|[=;: ])/", remainder),
             "launch: 未分類の外部パスが残っています")


def _artifact(recipe: dict, group: str, module: str, version: str) -> Path:
    candidates = []
    for item in recipe["artifacts"]:
        resolved_group, resolved_module, resolved_version = item["coordinate"].split(":")
        original = resolved_group == group and resolved_module == module
        remapped = resolved_group == "remapped." + group and re.fullmatch(re.escape(module) + r"-[0-9a-f]+", resolved_module)
        if (original or remapped) and resolved_version == version:
            candidates.append(Path(item["path"]))
    if len(candidates) > 1:
        runtime_paths = {Path(path) for path in recipe["profiles"]["server"]["classpath"]}
        candidates = [path for path in candidates if path in runtime_paths]
    _require(len(candidates) == 1, f"tool: {module}の解決済み実体が一意ではありません")
    return candidates[0]


class Freezer:
    """コピー元の全入力hashを記録し、公開前に再照合する。"""

    def __init__(self, staging: Path):
        self.root = staging
        self.references = {}
        self.inputs = {}

    def write(self, name: str, data: bytes):
        validate_relative_path(name)
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as output:
            output.write(data)

    def read(self, path: Path) -> bytes:
        data = regular_bytes(path)
        _require(path not in self.inputs or self.inputs[path] == digest(data), "input: コピー中に変更されました")
        self.inputs[path] = digest(data)
        return data

    def copy(self, path: Path) -> str:
        path = path.absolute()
        if path in self.references:
            return self.references[path]
        if path.is_dir():
            _directory(path)
            entries = _files(path)
            # 空のクラスディレクトリもclasspathの順序を変えず記録する。
            fingerprint = digest(canonical(entries))
            name = f"classes/{fingerprint}"
            self.references[path] = name
            self.inputs[path] = entries
            if not (self.root / name).exists():
                if not entries:
                    self.write(name + "/.runtime-empty", b"")
                for entry in entries:
                    data = self.read(path / entry["path"])
                    _require(digest(data) == entry["sha256"], "input: ディレクトリがコピー中に変更されました")
                    self.write(name + "/" + entry["path"], data)
        else:
            data = self.read(path)
            name = f"files/{digest(data)}/{path.name}"
            validate_relative_path(name)
            if not (self.root / name).exists():
                self.write(name, data)
            self.references[path] = name
        return name

    def copy_tree(self, source: Path, prefix: str):
        _directory(source)
        entries = _files(source)
        self.inputs[source] = entries
        for entry in entries:
            path = source / entry["path"]
            data = self.read(path)
            _require(digest(data) == entry["sha256"], "tool: コピー中に変更されました")
            self.write(prefix + "/" + entry["path"], data)
            shutil.copymode(path, self.root / prefix / entry["path"])
        return digest(canonical(entries))

    def recheck(self):
        for path, expected in self.inputs.items():
            observed = _files(path) if isinstance(expected, list) else digest(regular_bytes(path))
            _require(observed == expected, "input: 出力の確定前に入力が変更されました")

    def config(self, path: Path, profile: str) -> str:
        section = None
        lines = []
        for line in self.read(path).decode("utf-8").splitlines():
            if line and not line.startswith(("\t", " ")):
                section = line
            if section not in {"commonProperties", "serverProperties", "serverArgs"}:
                # clientのassets参照はサーバーレシピでは読まれない。
                continue
            if line.startswith("\t") and "=" in line:
                key, value = line[1:].split("=", 1)
                if key == "log4j.configurationFile":
                    value = "${bundle}/" + self.copy(Path(value))
                elif key == "fabric.remapClasspathFile":
                    paths = self.read(Path(value)).decode("utf-8").strip().split(os.pathsep)
                    remapped = os.pathsep.join("${bundle}/" + self.copy(Path(item)) for item in paths)
                    name = f"launch/{profile}-remap-classpath.txt"
                    self.write(name, remapped.encode())
                    value = f"${{run}}/.launch/{profile}-remap-classpath.txt"
                elif key == "fabric.classPathGroups":
                    groups = []
                    for group in value.split(os.pathsep * 2):
                        groups.append(os.pathsep.join("${bundle}/" + self.copy(Path(item))
                                                     for item in group.split(os.pathsep) if item))
                    value = (os.pathsep * 2).join(groups)
                _assert_portable(value)
                line = f"\t{key}={value}"
            lines.append(line)
        _require("\tfabric.development=true" in lines, "launch: 開発環境ではありません")
        name = f"launch/{profile}-launch.cfg"
        self.write(name, ("\n".join(lines) + "\n").encode())
        return f"${{run}}/.launch/{profile}-launch.cfg"

    def profile(self, name: str, recipe: dict, *, postgresql=False) -> dict:
        _require(recipe["environment"] == {}, "launch: 明示環境変数のadapterが未定義です")
        pg_settings = [value for value in recipe["jvmArgs"] if value.startswith("-Dsushieric.postgresql.settings=")]
        _require(len(pg_settings) <= 1, "launch: PG設定slotが重複しています")
        classpath = [self.copy(Path(path)) for path in recipe["classpath"]]
        jvm = []
        config_count = 0
        for argument in recipe["jvmArgs"]:
            if argument.startswith("@"):
                # Java argfileのclasspathだけを展開。未知のargfileは救済しない。
                lines = self.read(Path(argument[1:])).decode("utf-8").splitlines()
                _require(len(lines) == 2 and lines[0] == "-classpath", "launch: 未知のLoom argfileです")
                # Javaの非引用引数にあるWindowsのbackslashはshell escapeではない。
                value = json.loads(lines[1]) if lines[1].startswith('"') else lines[1]
                _require([os.path.normcase(os.path.normpath(item)) for item in value.split(os.pathsep)] ==
                         [os.path.normcase(os.path.normpath(item)) for item in recipe["classpath"]],
                         "launch: argfileとJavaExecのclasspathが一致しません")
                continue
            if argument.startswith("-Dfabric.dli.config="):
                argument = "-Dfabric.dli.config=" + self.config(Path(argument.split("=", 1)[1]), name)
                config_count += 1
            elif argument.startswith("-Dfabric-api.gametest.report-file="):
                argument = "-Dfabric-api.gametest.report-file=${run}/report.xml"
            elif argument.startswith("-Dsushieric.postgresql.settings="):
                _require(postgresql and name == "gameTest", "launch: PG設定slotはPG GameTest専用です")
                run = Path(recipe["runDirectory"])
                expected = run / "postgresql.json"
                supplied = Path(argument.split("=", 1)[1])
                _require(run.is_absolute() and supplied.is_absolute() and supplied == expected
                         and str(run) == os.path.normpath(str(run))
                         and str(supplied) == os.path.normpath(str(supplied)),
                         "launch: GameTest PG設定は宣言runDirectory直下だけです")
                _directory(run)
                argument = "-Dsushieric.postgresql.settings=${run}/postgresql.json"
            _assert_portable(argument)
            jvm.append(argument)
        _require(config_count == 1, "launch: Loomの設定ファイルが一意ではありません")
        for argument in recipe["args"]:
            _assert_portable(argument)
        if name == "gameTest":
            _require("-Dsushieric.management.disabled=true" in jvm, "launch: GameTestのManagement APIは禁止です")
        return {"mainClass": recipe["mainClass"], "classpath": classpath, "jvmArgs": jvm, "args": recipe["args"]}


def freeze(recipe_path: Path, source_lock_path: Path, store: Path, *, managed_profile_path: Path | None = None) -> Path:
    """完成したbundleだけをhash名で公開する。失敗stagingは診断用に残す。

    managed_profile_pathは既exact Profileの完全な明示候補。未指定時は候補を生成しない。
    指定時は実export入力との不整合を拒否し、元UTF-8 bytesをbundleへ保存する。承認や起動は行わない。
    """
    recipe = json.loads(regular_bytes(recipe_path))
    lock = json.loads(regular_bytes(source_lock_path))
    _require(type(recipe.get("recipeVersion")) is int and recipe["recipeVersion"] in (2, 3)
             and recipe["development"] is True and "dataModelCoordinate" in recipe
             and "commonCoordinate" not in recipe, "recipe: 未知の起動レシピです")
    _require(recipe["javaVersion"].startswith("21."), "jdk: JDK 21が必要です")
    verify_sources(lock)
    release = recipe["recipeVersion"] == 3
    from .postgresql_bundle import MODEL_COORDINATE, freeze_inputs
    postgresql = recipe["dataModelCoordinate"] == MODEL_COORDINATE
    _require(not postgresql or release,
             "recipe: PGは正式入力専用です。旧managed候補は使用できません")
    if managed_profile_path is not None:
        candidate = _read_managed_profile(regular_bytes(managed_profile_path))
        _require((candidate["version"] == 2) == postgresql, "managed candidate: PG/旧profileが混在しています")
    _require((lock["sourceLockVersion"] == 2) == release, "recipe: 入力lockとrecipeの版が一致しません")
    if release:
        _require(all(recipe.get(key) == lock[key] for key in
                     ("librarySelection", "publicationEvidence", "publications")),
                 "recipe: 正式版の監査入力が一致しません")
        _require(recipe["dataModelCoordinate"] == lock["librarySelection"]["dataModelCoordinate"],
                 "recipe: 正式DataModelの選択が一致しません")
    else:
        _require(":sushieric-datamodel-mod-dev:" in recipe["dataModelCoordinate"],
                 "recipe: 正式版には監査済みrecipe v3が必要です")
    data_model = [item for item in recipe["artifacts"] if item["coordinate"] == recipe["dataModelCoordinate"]]
    _require(len(data_model) == 1, "recipe: DataModelの解決済みJARが一意ではありません")
    data_model_jar = Path(data_model[0]["path"])
    dependency_paths = {entry["path"] for entry in recipe.get("dependencyInputs", [])}
    model_pom = (Path(next(item["path"] for item in lock["publications"] if
                     item["coordinate"] == recipe["dataModelCoordinate"] and item["extension"] == "pom"))
                 if release else data_model_jar.with_suffix(".pom"))
    _require({str(data_model_jar), str(model_pom)} <= dependency_paths,
             "recipe: DataModelのJAR/POMのコンパイル前lockが必要です")
    store = store.absolute()
    _directory(store)
    _require(not any(store == Path(source["root"]) or Path(source["root"]) in store.parents
                     for source in lock["sources"]), "store: worktreeの外へ保存してください")
    store.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=store))
    freezer = Freezer(staging)
    if postgresql:
        freeze_inputs(freezer, lock)
        from .postgresql_bundle import verify_dependency_selection
        verify_dependency_selection(recipe["artifacts"] + recipe["plugins"], lock["librarySelection"])
    _require(bool(recipe.get("dependencyInputs")), "recipe: コンパイル前の依存lockがありません")
    for entry in recipe["dependencyInputs"]:
        _require(digest(freezer.read(Path(entry["path"]))) == entry["sha256"],
                 "dependency: コンパイル前から依存・ツールが変更されています")
    if release:
        locked_inputs = {entry["path"]: entry["sha256"] for entry in recipe["dependencyInputs"]}
        _require(all(locked_inputs.get(entry["path"]) == entry["sha256"] for entry in
                     lock["publications"] + lock["publicationEvidence"]), "dependency: 正式入力のcompile前lockが不足しています")
        for name in ("dataModelCoordinate", "combatCoreCoordinate"):
            coordinate = lock["librarySelection"][name]
            jars = [entry for entry in recipe["artifacts"] if entry["coordinate"] == coordinate]
            published = next(entry for entry in lock["publications"] if
                             entry["coordinate"] == coordinate and entry["extension"] == "jar")
            _require(len(jars) == 1 and digest(freezer.read(Path(jars[0]["path"]))) == published["sha256"],
                     "dependency: 実解決JARと発行hashが一致しません")
    profiles = {name: freezer.profile(name, recipe["profiles"][name], postgresql=postgresql)
                for name in ("server", "gameTest")}
    freezer.write("launch/profiles.json", canonical({"version": 1, "platform": platform.system(),
                                                   "machine": platform.machine(), "profiles": profiles}))
    if managed_profile_path is not None:
        data = freezer.read(managed_profile_path)
        candidate = _read_managed_profile(data)
        _require((candidate["version"] == 2) == postgresql, "managed candidate: PG/旧profileが混在しています")
        _match_managed_candidate(staging, candidate)
        freezer.write(_POSTGRESQL_CANDIDATE if postgresql else _MANAGED_CANDIDATE, data)
    freezer.write("inputs/source-lock.json", canonical(portable_lock(lock)))
    # 未追跡の実入力も保存して、hashだけでは再現不能にならないようにする。
    for source in lock["sources"]:
        for entry in source["record"]["untrackedInputs"]:
            data = freezer.read(Path(source["root"]) / entry["path"])
            _require(digest(data) == entry["sha256"], "source: 未追跡入力が変更されています")
            freezer.write(f"inputs/{source['record']['repo']}/{entry['path']}", data)
    dependencies = []
    for artifact in recipe["artifacts"] + recipe["plugins"]:
        path = Path(artifact["path"])
        dependencies.append({"coordinate": artifact["coordinate"], "file": freezer.copy(path)})
        # 公開したSushiEricDataModelのPOM/JARは双方必須。動的metadataでは代用しない。
        if artifact["coordinate"] == recipe["dataModelCoordinate"]:
            pom = model_pom
            dependencies.append({"coordinate": artifact["coordinate"], "file": freezer.copy(pom)})
    freezer.write("inputs/dependencies.json", canonical(dependencies))
    if postgresql:
        from .postgresql_bundle import freeze_mod_outputs
        freeze_mod_outputs(freezer, lock)
        from .generated_resources import freeze_generated_resources
        freeze_generated_resources(freezer, recipe, lock)
        from .postgresql_native import freeze_native
        freeze_native(freezer, dependencies, platform.system(), platform.machine())
    publications = []
    for item in lock.get("publications", []):
        path = Path(item["path"])
        _require(digest(freezer.read(path)) == item["sha256"], "publication: 発行直後から変更されています")
        if release:
            from .release_inputs import portable_publication
            publication = portable_publication(item)
            _require(publication["file"] == freezer.copy(path), "publication: 固定先が一致しません")
            publications.append(publication)
        else:
            publications.append({"coordinate": item["coordinate"], "sha256": item["sha256"], "file": freezer.copy(path)})
    if release:
        for entry in lock["publicationEvidence"]:
            freezer.copy(Path(entry["path"]))
    freezer.write("inputs/publications.json", canonical(publications))
    from .database_adapter import freeze_host_adapter
    freeze_host_adapter(freezer, lock, recipe["dataModelCoordinate"], data_model_jar)
    if not postgresql:
        from .offline_controller_bundle import freeze_offline_controller
        freeze_offline_controller(freezer, lock, recipe)
        from .database_proxy_bundle import freeze_proxy
        freeze_proxy(freezer, lock, recipe, profiles)
    tools = [{"name": "jdk", "version": recipe["javaVersion"],
              "sha256": freezer.copy_tree(Path(recipe["javaHome"]), "jdk")},
             {"name": "gradle", "version": recipe["gradleVersion"],
              "sha256": freezer.copy_tree(Path(recipe["gradleHome"]) / "lib", "tools/gradle")}]
    _require(recipe["loomJar"], "loom: 解決済みpluginがありません")
    loom_path = recipe["loomJar"]
    if os.name == "nt" and re.match(r"^/[A-Za-z]:", loom_path):
        loom_path = loom_path[1:]
    loom = Path(loom_path)
    loom_version = re.search(r"fabric-loom-([0-9.]+)\.jar$", loom.name)
    _require(loom_version is not None, "loom: 実体のバージョンを取得できません")
    tool_files = {"loom": (loom, loom_version.group(1)),
                  "minecraft": (next(Path(item["path"]) for item in recipe["artifacts"]
                                     if item["coordinate"].startswith("net.minecraft:")), recipe["minecraftVersion"]),
                  "yarn": (next(Path(item["path"]) for item in recipe["artifacts"]
                                if item["coordinate"].startswith("net.fabricmc:yarn:")), recipe["yarnVersion"])}
    for name, group, module, version in (("fabric-loader", "net.fabricmc", "fabric-loader", recipe["loaderVersion"]),
                                         ("fabric-api", "net.fabricmc.fabric-api", "fabric-api", recipe["fabricApiVersion"]),
                                         ("kotlin", "org.jetbrains.kotlin", "kotlin-stdlib", recipe["kotlinVersion"])):
        tool_files[name] = (_artifact(recipe, group, module, version), version)
    for name, (path, version) in tool_files.items():
        freezer.copy(path)
        tools.append({"name": name, "version": version, "sha256": digest(freezer.read(path))})
    freezer.recheck()
    verify_sources(lock)
    manifest = {"schemaVersion": 2, "artifactId": "0" * 64, "layoutId": LAYOUT_ID, "development": True,
                "javaVersion": recipe["javaVersion"], "dataModelCoordinate": recipe["dataModelCoordinate"],
                "files": _files(staging), "sources": [source["record"] for source in lock["sources"]],
                "tools": tools, "launch": {key: profiles["server"][key] for key in ("mainClass", "classpath", "jvmArgs")}}
    if postgresql:
        manifest.update(schemaVersion=3, layoutId=POSTGRESQL_LAYOUT_ID,
                        storageContractVersion=2, databaseAdapter=POSTGRESQL_ADAPTER)
    manifest["artifactId"] = digest(canonical({key: value for key, value in manifest.items() if key != "artifactId"}))
    validate("runtime", manifest)
    freezer.write("runtime.json", canonical(manifest))
    freezer.write("COMPLETE", manifest["artifactId"].encode())
    verify_bundle(staging)
    destination = store / manifest["artifactId"]
    _require(not destination.exists(), "store: 同じartifactを上書きしません")
    staging.rename(destination)
    return destination


def verify_bundle(root: Path) -> dict:
    """起動前にbundle全体を検査する。Gradle・worktreeは参照しない。"""
    _directory(root)
    manifest = json.loads(regular_bytes(root / "runtime.json"))
    validate("runtime", manifest)
    expected_id = digest(canonical({key: value for key, value in manifest.items() if key != "artifactId"}))
    _require(manifest["artifactId"] == expected_id and regular_bytes(root / "COMPLETE").decode() == expected_id,
             "runtime: artifactIdまたはCOMPLETEが一致しません")
    observed = [entry for entry in _files(root) if entry["path"] not in {"runtime.json", "COMPLETE"}]
    _require(observed == manifest["files"], "runtime: ファイル集合・サイズ・hashが一致しません")
    if manifest["schemaVersion"] >= 2 and ":sushieric-datamodel:" in manifest["dataModelCoordinate"]:
        from .release_inputs import verify_libraries
        lock = json.loads(regular_bytes(root / "inputs/source-lock.json"))
        verify_libraries(lock, root)
        _require(lock["librarySelection"]["dataModelCoordinate"] == manifest["dataModelCoordinate"],
                 "runtime: 正式版の選択GAVが一致しません")
        _require(json.loads(regular_bytes(root / "inputs/publications.json")) == lock["publications"],
                 "runtime: 正式版の発行監査が一致しません")
        dependencies = json.loads(regular_bytes(root / "inputs/dependencies.json"))
        for name in ("dataModelCoordinate", "combatCoreCoordinate"):
            coordinate = lock["librarySelection"][name]
            jars = [entry for entry in dependencies if entry["coordinate"] == coordinate and entry["file"].endswith(".jar")]
            publication = next(entry for entry in lock["publications"] if
                               entry["coordinate"] == coordinate and entry["extension"] == "jar")
            _require(len(jars) == 1, "runtime: 正式ライブラリJARが一意ではありません")
            validate_relative_path(jars[0]["file"])
            _require(digest(regular_bytes(root / jars[0]["file"])) == publication["sha256"],
                     "runtime: 解決JARと正式発行hashが一致しません")
        if manifest["schemaVersion"] == 3:
            from .postgresql_bundle import verify_postgresql_bundle
            verify_postgresql_bundle(root, manifest, lock)
    from .database_adapter import DESCRIPTOR, verify_host_adapter
    _require(manifest["schemaVersion"] != 3 or (root / DESCRIPTOR).exists(),
             "runtime: PGには固定Host配布が必要です")
    if (root / DESCRIPTOR).exists():
        verify_host_adapter(root)
    from .offline_controller_bundle import DESCRIPTOR as OFFLINE_DESCRIPTOR, DIRECTORY as OFFLINE_DIRECTORY, verify_offline_controller
    if (root / OFFLINE_DIRECTORY).exists() or (root / OFFLINE_DESCRIPTOR).exists():
        verify_offline_controller(root)
    from .database_proxy_bundle import DESCRIPTOR as PROXY_DESCRIPTOR, DIRECTORY as PROXY_DIRECTORY, verify_proxy
    if (root / PROXY_DIRECTORY).exists() or (root / PROXY_DESCRIPTOR).exists():
        verify_proxy(root)
    candidate_path = _POSTGRESQL_CANDIDATE if manifest["schemaVersion"] == 3 else _MANAGED_CANDIDATE
    wrong_path = _MANAGED_CANDIDATE if manifest["schemaVersion"] == 3 else _POSTGRESQL_CANDIDATE
    _require(not any(entry["path"].casefold() == wrong_path.casefold() for entry in manifest["files"]),
             "managed candidate: PG/旧profileが混在しています")
    if any(entry["path"] == candidate_path for entry in manifest["files"]):
        candidate = _read_managed_profile(regular_bytes(root / candidate_path))
        _require((candidate["version"] == 2) == (manifest["schemaVersion"] == 3),
                 "managed candidate: PG/旧profileが混在しています")
        _match_managed_candidate(root, candidate)
    return manifest


def launch_command(root: Path, profile: str, run: Path, *, auxiliary: Path | None = None,
                   jvm_properties: dict[str, str] | None = None, managed_context: dict | None = None) -> list[str]:
    """補助設定だけを新規auxiliaryへ出力し、runのcwd/rootは変更しない。

    通常Mはmanaged_contextと全7項目、GTは既5項目。承認・JVM開始は呼出側の責務。
    """
    manifest = verify_bundle(root)
    _require(manifest["schemaVersion"] != 3 or managed_context is not None,
             "launch: PGの割当・承認・start gateが必要です")
    if managed_context is not None:
        _require(profile == "server" and jvm_properties is not None
                 and jvm_properties.keys() == {"instanceId", "generationId", "startNonce", "proofPath", "runtimeManifest",
                                               "controlDescriptor", "controlDescriptorSha256"}
                 and all(managed_context[key] == value for key, value in jvm_properties.items()),
                 "launch: 通常managed serverは全7項目が必要です")
        candidate = _read_managed_profile(regular_bytes(root / (_POSTGRESQL_CANDIDATE if manifest["schemaVersion"] == 3 else _MANAGED_CANDIDATE)))
        observed = _expand_managed_launch(candidate, managed_context)
        validate_managed_launch(candidate, managed_context, observed)
        validate_bundle_managed_launch(root, managed_context, observed)
        from .local_ipc import make_private, plain_path
        auxiliary = Path(managed_context["auxiliary"])
        private_tmp = Path(managed_context["privateTmp"])
        for directory in (auxiliary, private_tmp):
            plain_path(directory)
            directory.mkdir(exist_ok=False)
            make_private(directory, directory=True)
        for name, raw in observed["auxiliaryFiles"].items():
            path = auxiliary / name
            with path.open("xb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            make_private(path)
        return observed["argv"]
    descriptor = json.loads(regular_bytes(root / "launch/profiles.json"))
    _require(descriptor["version"] == 1 and descriptor["platform"] == platform.system()
             and descriptor["machine"] == platform.machine(), "launch: 作成OS/アーキテクチャと一致しません")
    recipe = descriptor["profiles"][profile]
    _directory(run)
    _require(root != run and root not in run.parents, "launch: bundle内へ実行データを置けません")
    auxiliary = auxiliary if auxiliary is not None else run / ".launch"
    properties = jvm_properties if jvm_properties is not None else {}
    _require(not properties or profile == "gameTest" and properties.keys() == {
        "instanceId", "generationId", "startNonce", "proofPath", "runtimeManifest"},
        "launch: 旧5項目の管理propertyはGameTest専用です。通常Mには承認済みcontextと7項目が必要です")
    _require(all(type(value) is str and value for value in properties.values()), "launch: 管理propertyが不正です")
    _require(auxiliary.is_absolute() and not auxiliary.exists(), "launch: 新しい絶対補助pathが必要です")
    _require(root != auxiliary and root not in auxiliary.parents, "launch: bundleへ起動補助を書き込めません")
    # 古い起動設定を上書きしない。ハーネスがrun-idごとの新規ディレクトリを用意する。
    auxiliary.mkdir(parents=True, exist_ok=False)
    replace = lambda value: value.replace("${run}/.launch", str(auxiliary)).replace("${bundle}", str(root.absolute())).replace("${run}", str(run.absolute()))
    for suffix in ("launch.cfg", "remap-classpath.txt"):
        source = root / f"launch/{profile}-{suffix}"
        data = replace(regular_bytes(source).decode())
        (auxiliary / f"{profile}-{suffix}").write_text(data, encoding="utf-8")
    java = root / "jdk/bin" / ("java.exe" if os.name == "nt" else "java")
    additions = ["-Dsushieric.managed." + key + "=" + value for key, value in properties.items()]
    arguments = [*additions, *map(replace, recipe["jvmArgs"]), "-cp",
                 os.pathsep.join(str(root / entry) for entry in recipe["classpath"]), recipe["mainClass"], *recipe["args"]]
    # Windowsのコマンド長上限を避ける。Javaの引用内ではbackslashをescapeする。
    argfile = auxiliary / "java.args"
    encoding = "mbcs" if os.name == "nt" else "utf-8"
    # Javaのbyte単位lexerに合わせ、DBCSの末尾backslashも引用してから書き込む。
    quoted = [json.dumps(arg.encode(encoding).decode("latin-1"), ensure_ascii=False).encode("latin-1")
              for arg in arguments]
    argfile.write_bytes(b"\n".join(quoted) + b"\n")
    return [str(java), "@" + str(argfile)]
