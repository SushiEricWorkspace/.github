"""固定JNA nativeの出典とPG launch profileを検査する。"""

from io import BytesIO
import json
from zipfile import ZipFile

from .build_inputs import canonical, digest, regular_bytes
from .contracts import ContractError


COORDINATE = "net.java.dev.jna:jna:5.17.0"
RESOURCE = "com/sun/jna/win32-x86-64/jnidispatch.dll"
SHA256 = "5a7ff949f6d93d86491eb5b26b1cfc60051168a60622650224b89995ac420023"
DIRECTORY = "native/jna/win32-x86-64"
NATIVE = DIRECTORY + "/jnidispatch.dll"
DESCRIPTOR = "native/jna/source.json"
HELPER = "native/jna/PostgresNativeClosure.java"
JVM_ARGS = ("-Djna.boot.library.path=runtime/" + DIRECTORY,
            "-Djna.nosys=true", "-Djna.noclasspath=true")


def _require(condition, message):
    if not condition:
        raise ContractError("postgresql native: " + message)


def _source(dependencies):
    jars = [entry["file"] for entry in dependencies if entry["coordinate"] == COORDINATE
            and entry["file"].endswith(".jar")]
    _require(len(jars) == 1, "固定JNA 5.17.0 JARが一意ではありません")
    return jars[0]


def _payload(raw):
    with ZipFile(BytesIO(raw)) as archive:
        _require(archive.namelist().count(RESOURCE) == 1, "固定native resourceが一意ではありません")
        payload = archive.read(RESOURCE)
    _require(digest(payload) == SHA256, "固定JNA nativeのhashが一致しません")
    return payload


def freeze_native(freezer, dependencies, platform, machine):
    """固定JARのnativeをOS別に収録する。未知platformには適用しない。"""
    if platform == "Darwin":
        from .postgresql_darwin import freeze_native as darwin_freeze
        return darwin_freeze(freezer, dependencies, machine)
    if platform != "Windows":
        return
    _require(machine.lower() in {"amd64", "x86_64"}, "未対応のWindows machineです")
    source = _source(dependencies)
    raw = regular_bytes(freezer.root / source)
    payload = _payload(raw)
    freezer.write(NATIVE, payload)
    from pathlib import Path
    helper = freezer.read(Path(__file__).with_name("PostgresNativeClosure.java")).replace(b"\r\n", b"\n")
    freezer.write(HELPER, helper)
    freezer.write("native/jna/PostgresDarwinClosure.java",
        freezer.read(Path(__file__).with_name("PostgresDarwinClosure.java")).replace(b"\r\n", b"\n"))
    freezer.write(DESCRIPTOR, canonical(dict(version=1, coordinate=COORDINATE, source=source,
        sourceSha256=digest(raw), resource=RESOURCE, path=NATIVE, sha256=SHA256,
        helper=HELPER, helperSha256=digest(helper))))


def verify_native(root, dependencies, platform, machine):
    """bundle内のJAR/resource/nativeを再照合する。Mの観測値は利用しない。"""
    if platform == "Darwin":
        from .postgresql_darwin import verify_native as darwin_verify
        return darwin_verify(root, dependencies, machine)
    if platform != "Windows":
        return
    _require(machine.lower() in {"amd64", "x86_64"}, "未対応のWindows machineです")
    source = _source(dependencies)
    raw = regular_bytes(root / source)
    payload = _payload(raw)
    expected = dict(version=1, coordinate=COORDINATE, source=source, sourceSha256=digest(raw),
                    resource=RESOURCE, path=NATIVE, sha256=SHA256,
                    helper=HELPER, helperSha256=digest(regular_bytes(root / HELPER)))
    _require(json.loads(regular_bytes(root / DESCRIPTOR)) == expected,
             "nativeの出典記録が一致しません")
    _require(regular_bytes(root / NATIVE) == payload, "固定nativeのbytesが一致しません")


def require_jna(inventory):
    """wireの構文検査後に、固定JNAのFILE証拠を要求する。"""
    if inventory.get("platform", {}).get("os") == "Darwin":
        from .postgresql_darwin import require_jna as darwin_jna
        return darwin_jna(inventory)
    natives = inventory["nativeSources"]
    matches = [item for item in natives
               if item["identity"].get("kind") == "FILE" and item["identity"]["sha256"] == SHA256]
    _require(len(matches) == 1, "固定JNA nativeのFILE証拠が必要です")


CLOSURE = "native/jna/windows-closure.json"


def _key(path):
    return str(path).replace("\\", "/").lower().rstrip("/")


def _image(path, *, unique_root=None):
    from .mod_control_transport import _WindowsNative
    native = _WindowsNative()
    path = __import__("pathlib").Path(path)
    handles = []
    try:
        handle = native.open_anchor(path.anchor)
        handles.append(handle)
        parents = [(handle, native.metadata(handle, directory=True)[0])]
        current = __import__("pathlib").Path(path.anchor)
        root_volume = parents[0][1][0] if unique_root is not None and _key(current) == _key(unique_root) else None
        for part in path.parts[1:-1]:
            current /= part
            handle = native.relative(handle, part, directory=True)
            handles.append(handle)
            parents.append((handle, native.metadata(handle, directory=True)[0]))
            if unique_root is not None and _key(current) == _key(unique_root):
                root_volume = parents[-1][1][0]
        handle = native.relative(handle, path.name)
        handles.append(handle)
        identity, size, _, _ = native.metadata(handle, image=unique_root is None)
        if unique_root is not None:
            _require(root_volume is not None and identity[0] == root_volume, "Defender FILEのvolumeがProgramDataと異なります")
        _require(0 < size <= 64 * 1024 * 1024, "native FILEのサイズが上限外です")
        raw = regular_bytes(path)
        _require(len(raw) == size and native.metadata(handle, image=unique_root is None)[0] == identity
                 and all(native.metadata(h, directory=True)[0] == i for h, i in parents),
                 "native FILE又は親実体が変わりました")
        return dict(kind="FILE", volumeId=str(identity[0]), fileId=identity[1].hex(), sha256=digest(raw))
    finally:
        for handle in reversed(handles):
            native.close_handle(handle)


def _system_directory():
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    _require(0 < size < len(buffer), "実System32を取得できません")
    from pathlib import Path
    return Path(buffer.value)



def _windows_directory():
    import ctypes
    from pathlib import Path
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetWindowsDirectoryW(buffer, len(buffer))
    _require(0 < size < len(buffer), "実Windows directoryを取得できません")
    return Path(buffer.value)


def _program_data_directory():
    import ctypes
    import uuid
    from ctypes import wintypes
    from pathlib import Path
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    ole = ctypes.WinDLL("ole32")
    shell.SHGetKnownFolderPath.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE,
                                          ctypes.POINTER(ctypes.c_void_p)]
    shell.SHGetKnownFolderPath.restype = ctypes.c_long
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole.CoTaskMemFree.restype = None
    folder = ctypes.create_string_buffer(uuid.UUID("62ab5d82-fdc1-4dc3-a9dd-070d1d495d97").bytes_le)
    result = ctypes.c_void_p()
    try:
        _require(shell.SHGetKnownFolderPath(folder, 0, None, ctypes.byref(result)) == 0 and result.value,
                 "ProgramData Known Folderを取得できません")
        path = Path(ctypes.wstring_at(result))
        _require(path.is_absolute(), "ProgramDataの実絶対pathが必要です")
        return path
    finally:
        if result.value:
            ole.CoTaskMemFree(result)


def _defender_image(path):
    """Known Folder直下の指定platform/versionの通常FILEだけを個別に承認する。"""
    from pathlib import Path, PureWindowsPath
    from .contracts import absolute_path
    target = PureWindowsPath(absolute_path(path))
    root = PureWindowsPath(_program_data_directory())
    _require(target.is_absolute() and _key(target) == path and ".." not in target.parts,
             "Defenderの正規絶対pathが必要です")
    try:
        parts = target.relative_to(root).parts
    except ValueError:
        raise ContractError("postgresql native: 実ProgramData外です") from None
    _require(len(parts) == 5 and tuple(p.casefold() for p in parts[:3]) ==
             ("microsoft", "windows defender", "platform"), "Defender platform/version直下FILEではありません")
    identity = _image(Path(path), unique_root=Path(root))
    return dict(source="windows-defender", path=path, sha256=identity["sha256"], identity=identity)


def _sxs_image(path):
    """実Windows配下のassembly直下FILEを、対応manifestのidentityへ結ぶ。"""
    from pathlib import Path, PureWindowsPath
    import re
    import xml.etree.ElementTree as ET
    target = PureWindowsPath(path)
    windows = PureWindowsPath(_windows_directory())
    _require(target.is_absolute() and _key(target) == path and ".." not in target.parts,
             "SxSの正規絶対pathが必要です")
    try:
        parts = target.relative_to(windows).parts
    except ValueError:
        raise ContractError("postgresql native: 実Windows directory外のSxSです") from None
    _require(len(parts) == 3 and parts[0].casefold() == "winsxs", "SxS assembly直下fileではありません")
    match = re.fullmatch(r"([a-z0-9]+)_([a-z0-9.-]+)_([0-9a-f]{16})_([0-9]+(?:[.][0-9]+){3})_[a-z0-9-]+_[0-9a-f]{16}",
                         parts[1])
    _require(match is not None, "SxS assembly directoryのidentityが不正です")
    assembly = dict(zip(("arch", "name", "publicKeyToken", "version"), match.groups()))
    manifest_path = Path(windows) / "WinSxS" / "Manifests" / (parts[1] + ".manifest")
    try:
        raw = regular_bytes(manifest_path)
        manifest_hash = _image(manifest_path)["sha256"]
    except OSError:
        raise ContractError("postgresql native: 対応するSxS manifestがありません") from None
    _require(digest(raw) == manifest_hash, "SxS manifestが読取中に変わりました")
    try:
        manifest = ET.fromstring(raw)
    except ET.ParseError:
        raise ContractError("postgresql native: SxS manifestの形式が不正です") from None
    identities = manifest.findall("{urn:schemas-microsoft-com:asm.v1}assemblyIdentity")
    _require(len(identities) == 1, "SxS manifestのidentityが一意ではありません")
    identity = identities[0].attrib
    actual = dict(arch=identity.get("processorArchitecture", "").casefold(),
                  name=identity.get("name", "").casefold(),
                  publicKeyToken=identity.get("publicKeyToken", "").casefold(),
                  version=identity.get("version", ""))
    _require(actual == assembly, "SxS assemblyとmanifestのidentityが一致しません")
    image = _image(Path(path))
    return dict(source="windows-sxs", path=path, sha256=image["sha256"], identity=image,
                assembly=assembly, manifest=dict(path=_key(manifest_path), sha256=manifest_hash))

def _modules(pid):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.K32EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                               ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
    kernel.K32GetModuleFileNameExW.argtypes = [wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    handle = kernel.OpenProcess(0x410, False, pid)
    _require(bool(handle), "独立観測processを保持できません")
    try:
        items = (wintypes.HMODULE * 256)()
        needed = wintypes.DWORD()
        _require(kernel.K32EnumProcessModulesEx(handle, items, ctypes.sizeof(items), ctypes.byref(needed), 3),
                 "独立module集合を取得できません")
        _require(0 < needed.value <= ctypes.sizeof(items) and needed.value % ctypes.sizeof(wintypes.HMODULE) == 0,
                 "独立module集合の件数が上限外です")
        result = []
        for module in items[:needed.value // ctypes.sizeof(wintypes.HMODULE)]:
            text = ctypes.create_unicode_buffer(32768)
            length = kernel.K32GetModuleFileNameExW(handle, module, text, len(text))
            _require(0 < length < len(text), "独立moduleのpathを取得できません")
            result.append(_key(text.value))
        _require(len(result) == len(set(result)), "独立moduleのpathが重複しています")
        return sorted(result)
    finally:
        kernel.CloseHandle(handle)


def observe_closure(root, profiles):
    """Mを起動せず、固定入力だけの独立loader/JNA processの閉包を記録する。"""
    import sys
    if sys.platform == "darwin":
        from .postgresql_darwin import observe_closure as darwin_observe
        return darwin_observe(root, profiles)
    import ctypes
    import os
    from pathlib import Path
    from queue import Queue
    import shutil
    import subprocess
    import sys
    import tempfile
    from threading import Thread
    class Memory(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                    ("total", ctypes.c_ulonglong), ("available", ctypes.c_ulonglong),
                    ("rest", ctypes.c_ulonglong * 5)]
    memory = Memory()
    memory.length = ctypes.sizeof(memory)
    _require(ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)), "空きRAMを取得できません")
    ram, disk = memory.available / 1073741824, shutil.disk_usage(root.anchor).free / 1073741824
    _require(ram >= 16 and disk >= 100, f"Java実行資源が不足しています RAM={ram:.6f} C={disk:.6f}")
    java = root / "jdk/bin/java.exe"
    profile = profiles["server"]
    cp = os.pathsep.join(str(root / path) for path in profile["classpath"])
    source = root / HELPER
    system = _system_directory()
    env = {name: value for name, value in os.environ.items() if name.upper() in
           {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}}
    with tempfile.TemporaryDirectory(prefix="pg-native-closure-") as temporary:
        work = Path(temporary)
        env.update(TEMP=str(work), TMP=str(work), PATH=str(java.parent) + os.pathsep + str(system))
        compiled = work / "classes"
        compiled.mkdir()
        from .runtime_bundle import _managed_argfile
        compile_args = work / "javac.args"
        compile_args.write_bytes(_managed_argfile(["-proc:none", "-encoding", "UTF-8", "-cp", cp,
                                                   "-d", str(compiled), str(source),
                                                   str(root / "native/jna/PostgresDarwinClosure.java")], "utf-8"))
        subprocess.run([str(java.with_name("javac.exe")), "@" + str(compile_args)],
                       env=env, capture_output=True, timeout=60, check=True)
        auxiliary = work / ".launch"
        auxiliary.mkdir()
        def expand(value):
            return value.replace("${bundle}", str(root)).replace("${run}", str(work))
        for name in ("server-launch.cfg", "server-remap-classpath.txt"):
            (auxiliary / name).write_text(expand(regular_bytes(root / "launch" / name).decode("utf-8")),
                                         encoding="utf-8")
        args = [expand(a) for a in profile["jvmArgs"] if not a.startswith("-Dfabric.dli.main=")]
        args += ["-Dfabric.dli.main=PostgresNativeClosure", "-Djna.boot.library.path=" + str(root / DIRECTORY),
                 "-Djna.nosys=true", "-Djna.noclasspath=true", "-Djava.io.tmpdir=" + str(work)]
        launch_args = work / "java.args"
        launch_args.write_bytes(_managed_argfile([*args, "-cp", str(compiled) + os.pathsep + cp,
                                                 profile["mainClass"]], "utf-8"))
        process = subprocess.Popen([str(java), "@" + str(launch_args)], cwd=work, env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        ready = Queue()
        def reader():
            used = 0
            for line in iter(lambda: process.stdout.readline(65537), b""):
                used += len(line)
                if len(line) > 65536 or used > 1024 * 1024:
                    ready.put(False)
                    return
                if line.strip() == b"POSTGRES_NATIVE_CLOSURE_READY":
                    ready.put(True)
                    return
            ready.put(False)
        thread = Thread(target=reader, daemon=True)
        thread.start()
        try:
            _require(ready.get(timeout=60), "独立native閉包の準備に失敗しました")
            paths = _modules(process.pid)
            records, unapproved = _observed_images(root, system, paths)
            _require(_modules(process.pid) == paths, "独立module集合が変わりました")
            version = sys.getwindowsversion()
            return dict(version=2, unapproved=unapproved, platform=dict(os="Windows", machine="AMD64",
                osBuild=f"{version.major}.{version.minor}.{version.build}"),
                images=sorted(records, key=lambda item: (item["source"], item["path"])))
        finally:
            if process.poll() is None:
                try:
                    process.stdin.write(b"close\n")
                    process.stdin.flush()
                    process.wait(timeout=15)
                except (OSError, subprocess.TimeoutExpired):
                    process.kill()
                    process.wait()
            process.stdin.close()
            process.stdout.close()
            thread.join(timeout=2)
            _require(process.returncode == 0 and not thread.is_alive(), "独立native processが正常終了しませんでした")


def expected_native(root, closure):
    """凍結した独立閉包を世代配置先のFILE identityへ結ぶ。Mの実測は参照しない。"""
    if closure.get("platform", {}).get("os") == "Darwin":
        from .postgresql_darwin import expected_native as darwin_expected
        return darwin_expected(root, closure)
    from pathlib import Path, PureWindowsPath
    record = _closure(root, closure)
    result = []
    for item in record["images"]:
        if item["source"] == "bundle":
            from .contracts import validate_relative_path
            validate_relative_path(item["path"])
            _require(item["path"].startswith("jdk/") or item["path"] == NATIVE, "閉包のbundle出典が不正です")
            path = root / item["path"]
        else:
            path = Path(item["path"])
            _require(PureWindowsPath(item["path"]).is_absolute(), "OS閉包の絶対pathが必要です")
        identity = (_image(path, unique_root=_program_data_directory())
                    if item["source"] == "windows-defender" else _image(path))
        _require(identity["sha256"] == item["sha256"], "独立閉包のnative bytesが変わりました")
        if item["source"] != "bundle":
            _require(identity == item["identity"], "OS nativeのFILE identityが変わりました")
        origin = _key(path)
        result.append(dict(id=digest(origin.encode("utf-8")), origin=origin, identity=identity))
    result.sort(key=lambda item: item["id"])
    _require(len(result) == len({item["id"] for item in result}), "独立閉包の重複があります")
    require_jna(dict(nativeSources=result))
    return record["platform"], result



def expected_jdk(root):
    """bundle固定JDKのrelease・実file hashだけから独立期待値を構成する。"""
    import re
    release = regular_bytes(root / "jdk/release")
    versions = [line.split("=", 1)[1].strip('"') for line in release.decode("utf-8").splitlines()
                if line.startswith("JAVA_VERSION=")]
    _require(len(versions) == 1 and re.fullmatch(r"21[.][0-9]+[.][0-9]+(?:[.][0-9]+)?", versions[0]),
             "固定JDK releaseの完全versionが不正です")
    darwin = (root / "jdk/bin/java").is_file() and not (root / "jdk/bin/java.exe").exists()
    return dict(version=versions[0], home=str(root / "jdk") if darwin else _key(root / "jdk"),
                javaSha256=digest(regular_bytes(root / ("jdk/bin/java" if darwin else "jdk/bin/java.exe"))), releaseSha256=digest(release))


def verify_java_runtime(root, inventory):
    """Java builtin予約要素とJDKを独立固定し、別JDK・予約値の流用を拒否する。"""
    expected = expected_jdk(root)
    _require(inventory.get("jdk") == expected, "正式bundleのJDK home/version/hashと一致しません")
    sources, mods = inventory.get("codeSources", []), inventory.get("mods", [])
    reserved = [source for source in sources if source.get("id") == "java-runtime"
                or source.get("origin") == "java-home" or source.get("loaderId") == "java"]
    _require(reserved == [dict(id="java-runtime", loaderId="java", origin="java-home")],
             "java-runtime予約要素が固定形と一致しません")
    java = [mod for mod in mods if mod.get("id") == "java"]
    _require(java == [dict(id="java", version=expected["version"].split(".")[0], sourceIds=["java-runtime"])]
             and all("java-runtime" not in mod.get("sourceIds", []) for mod in mods if mod.get("id") != "java"),
             "java builtin/sourceIdsの固定形が一致しません")

def verify_approval(root, inventory, closure):
    """P寿命前の承認を固定閉包へ一致させ、追加nativeの自動承認を拒否する。"""
    verify_java_runtime(root, inventory)
    platform, sources = expected_native(root, closure)
    _require(inventory["platform"] == platform and inventory["nativeSources"] == sources,
             "独立JDK/JNA閉包とnative承認が一致しません")


def _closure(root, record):
    import re
    from pathlib import PureWindowsPath
    _require(type(record) is dict and record.keys() == {"version", "platform", "images", "unapproved"}
             and type(record["version"]) is int and record["version"] == 2, "独立閉包の形式が一致しません")
    platform = record["platform"]
    _require(type(platform) is dict and platform.keys() == {"os", "machine", "osBuild"}
             and platform["os"] == "Windows" and platform["machine"] == "AMD64"
             and type(platform["osBuild"]) is str and bool(platform["osBuild"]), "独立閉包のOSが不正です")
    unapproved = record["unapproved"]
    _require(type(unapproved) is list and len(unapproved) <= 256, "未承認module記録が不正です")
    for item in unapproved:
        _require(type(item) is dict and item.keys() == {"path", "reason"}
                 and type(item["path"]) is str and 0 < len(item["path"]) <= 32768
                 and type(item["reason"]) is str and 0 < len(item["reason"]) <= 65536,
                 "未承認moduleの監査記録が不正です")
    images = record["images"]
    _require(type(images) is list and 2 <= len(images) <= 256, "独立閉包の件数が上限外です")
    seen = set()
    for item in images:
        _require(type(item) is dict and item.get("source") in {"bundle", "os", "windows-sxs", "windows-defender"},
                 "独立閉包の出典kindが不正です")
        keys = {"source", "path", "sha256"}
        if item["source"] != "bundle":
            keys.add("identity")
        if item["source"] == "windows-sxs":
            keys.update(("assembly", "manifest"))
        _require(item.keys() == keys and type(item["path"]) is str
                 and type(item["sha256"]) is str and re.fullmatch("[0-9a-f]{64}", item["sha256"]) is not None,
                 "独立閉包の出典が不正です")
        key = (item["source"], item["path"])
        _require(key not in seen, "独立閉包の出典が重複しています")
        seen.add(key)
        if item["source"] == "bundle":
            from .contracts import validate_relative_path
            validate_relative_path(item["path"])
            _require(item["path"].startswith("jdk/") or item["path"] == NATIVE, "閉包のbundle出典が不正です")
            _require(digest(regular_bytes(root / item["path"])) == item["sha256"],
                     "独立閉包とbundle nativeのhashが一致しません")
        elif item["source"] == "windows-sxs":
            _require(_sxs_image(item["path"]) == item, "SxSの出典/hash/FILEが一致しません")
        elif item["source"] == "windows-defender":
            _require(_defender_image(item["path"]) == item, "Defenderの出典/hash/FILEが一致しません")
        else:
            path = PureWindowsPath(item["path"])
            _require(path.is_absolute() and re.match("^[a-z]:/", item["path"])
                     and _key(path) == item["path"] and ".." not in path.parts, "OS閉包のpathが不正です")
            _require(item["path"].startswith(_key(_system_directory()) + "/"),
                     "OS閉包に出典不明のnativeが含まれています")
            from pathlib import Path
            identity = _image(Path(item["path"]))
            _require(identity == item["identity"] and identity["sha256"] == item["sha256"],
                     "OS nativeのhash/FILEが一致しません")
    _require(("bundle", "jdk/bin/java.exe") in seen and ("bundle", NATIVE) in seen,
             "独立閉包に固定JDK/JNAがありません")
    return record


def _closure_image(root, system, path):
    from pathlib import Path
    if path.startswith(_key(root) + "/"):
        relative = path[len(_key(root)) + 1:]
        _require(relative.startswith("jdk/") or relative == NATIVE,
                 "固定JDK/JNA以外のnativeが独立閉包にあります")
        return dict(source="bundle", path=relative, sha256=_image(Path(path))["sha256"])
    if path.startswith(_key(system) + "/"):
        identity = _image(Path(path))
        return dict(source="os", path=path, sha256=identity["sha256"], identity=identity)
    if path.startswith(_key(_windows_directory()) + "/winsxs/"):
        return _sxs_image(path)
    if path.startswith(_key(_program_data_directory()) + "/microsoft/windows defender/platform/"):
        return _defender_image(path)
    raise ContractError("postgresql native: 出典不明のnativeが独立閉包にあります: " + path)


def _observed_images(root, system, paths):
    images, unapproved = [], []
    for path in paths:
        try:
            images.append(_closure_image(root, system, path))
        except (ContractError, OSError) as error:
            unapproved.append(dict(path=path, reason=str(error)))
    return images, unapproved
