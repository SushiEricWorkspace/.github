"""Darwin arm64の固定JNAと独立probeのFILE/cache出典を承認する。"""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import uuid

from .build_inputs import canonical, digest, regular_bytes
from .contracts import absolute_path, validate_relative_path
from .postgresql_native import COORDINATE, DESCRIPTOR, HELPER, _require, _source

RESOURCE = "com/sun/jna/darwin-aarch64/libjnidispatch.jnilib"
SHA256 = "70c9af22ba3ce12128881b4654422ce69a6f96fc238333731cf718601b536245"
DIRECTORY = "native/jna/darwin-aarch64"
NATIVE = DIRECTORY + "/libjnidispatch.jnilib"
CACHE = "native/jna/darwin-cache"
SOURCES = ("PostgresNativeClosure.java", "PostgresDarwinClosure.java", "PostgresDarwinCache.c")
JVM_ARGS = ("-Djna.boot.library.path=runtime/" + DIRECTORY, "-Djna.nosys=true", "-Djna.noclasspath=true")


def _payload(raw):
    from io import BytesIO
    from zipfile import ZipFile
    with ZipFile(BytesIO(raw)) as archive:
        _require(archive.namelist().count(RESOURCE) == 1, "Darwin固定JNA resourceが一意ではありません")
        data = archive.read(RESOURCE)
    _require(digest(data) == SHA256, "Darwin固定JNA hashが一致しません")
    return data


def _descriptor(root, source):
    return dict(version=1, coordinate=COORDINATE, source=source,
        sourceSha256=digest(regular_bytes(root/source)), resource=RESOURCE, path=NATIVE, sha256=SHA256,
        helpers={name: digest(regular_bytes(root/"native/jna"/name)) for name in SOURCES},
        cacheToolSha256=digest(regular_bytes(root/CACHE)))


def freeze_native(freezer, dependencies, machine):
    """固定JARのJNAと、実OS索引だけを返す限定helperを凍結する。"""
    _require(machine in {"arm64", "aarch64"}, "Darwin arm64以外は未対応です")
    source = _source(dependencies)
    freezer.write(NATIVE, _payload(regular_bytes(freezer.root/source)))
    for name in SOURCES:
        freezer.write("native/jna/"+name, freezer.read(Path(__file__).with_name(name)).replace(b"\r\n", b"\n"))
    with tempfile.TemporaryDirectory(dir=freezer.root.parent, prefix="darwin-cache-") as temporary:
        output = Path(temporary)/"cache"
        subprocess.run(["/usr/bin/xcrun", "clang", "-arch", "arm64", "-fblocks", "-Wall", "-Werror",
            str(freezer.root/"native/jna/PostgresDarwinCache.c"), "-o", str(output)],
            capture_output=True, check=True, timeout=60)
        freezer.write(CACHE, regular_bytes(output))
    (freezer.root/CACHE).chmod(0o700)
    freezer.write(DESCRIPTOR, canonical(_descriptor(freezer.root, source)))


def verify_native(root, dependencies, machine):
    _require(machine in {"arm64", "aarch64"}, "Darwin arm64以外は未対応です")
    source = _source(dependencies)
    _require(regular_bytes(root/NATIVE) == _payload(regular_bytes(root/source)), "Darwin固定JNA bytesが変わりました")
    _require(json.loads(regular_bytes(root/DESCRIPTOR)) == _descriptor(root, source), "Darwin native出典が一致しません")


def _image(path):
    """親とFILEのfdを保持し、読取後もpath/実体/内容を照合する。"""
    import fcntl
    path = Path(path)
    _require(path.is_absolute() and str(path) == str(absolute_path(str(path))), "Darwin正規絶対pathが必要です")
    handles = []
    try:
        current = Path("/")
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK)
        handles.append((fd, current, os.fstat(fd)))
        for part in path.parts[1:]:
            current /= part
            fd = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_DIRECTORY if current != path else 0), dir_fd=fd)
            handles.append((fd, current, os.fstat(fd)))
        before = handles[-1][2]
        _require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and 0 < before.st_size <= 64*1024*1024
                 and before.st_uid == os.getuid() and before.st_mode & 0o022 == 0, "Darwin FILEの所有者/mode/link/サイズが不正です")
        chunks, remaining = [], before.st_size
        while remaining:
            block = os.read(fd, min(remaining, 1024*1024))
            _require(bool(block), "Darwin FILEが途中で終端しました")
            chunks.append(block)
            remaining -= len(block)
        _require(os.read(fd, 1) == b"", "Darwin FILEが増加しました")
        for handle, logical, original in handles:
            actual, named = os.fstat(handle), logical.lstat()
            resolved = os.fsdecode(fcntl.fcntl(handle, 50, bytes(1024))).split("\0", 1)[0]
            _require(resolved == str(logical) and (actual.st_dev, actual.st_ino) == (named.st_dev, named.st_ino)
                     == (original.st_dev, original.st_ino), "Darwin FILE又は親pathが変わりました")
        after = os.fstat(fd)
        _require((before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_nlink) ==
                 (after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_nlink), "Darwin FILE内容が変わりました")
        return dict(kind="FILE", volumeId=str(before.st_dev & 0xffffffff), fileId=str(before.st_ino),
                    sha256=digest(b"".join(chunks)))
    finally:
        for fd, _, _ in reversed(handles):
            os.close(fd)


def _cache(root):
    """OS全cache索引は照合だけに使い、独立観測の候補を増やさない。"""
    output = subprocess.run([str(root/CACHE)], capture_output=True, check=True, timeout=30)
    _require(len(output.stdout) <= 8*1024*1024, "cache索引の上限超過です")
    lines = output.stdout.decode("utf-8").splitlines()
    _require(lines and str(uuid.UUID(lines[0])) == lines[0], "cache UUIDが不正です")
    images = {}
    for line in lines[1:]:
        image, path = line.split("\t")
        _require(str(uuid.UUID(image)) == image and path.startswith("/") and path not in images, "cache索引が不正です")
        images[path] = image
    build = subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.osversion"], text=True).strip()
    machine = subprocess.check_output(["/usr/sbin/sysctl", "-n", "hw.machine"], text=True).strip()
    _require(machine == "arm64", "Darwin実machineが一致しません")
    return dict(os="Darwin", machine=machine, osBuild=build), lines[0], images


def require_jna(inventory):
    matches = [item for item in inventory["nativeSources"]
               if item["identity"].get("kind") == "FILE" and item["identity"].get("sha256") == SHA256]
    _require(len(matches) == 1, "Darwin固定JNAのFILE証拠が必要です")


def expected_native(root, closure):
    """独立cache索引と配置先FILEへ承認を束縛する。M証拠を使わない。"""
    _require(type(closure) is dict and closure.keys() == {"version", "platform", "images", "unapproved"}
             and type(closure["version"]) is int and closure["version"] == 2, "Darwin閉包の形式が不正です")
    _require(closure["platform"].get("os") == "Darwin" and closure["platform"].get("machine") == "arm64",
             "Darwin閉包のOS/machineが不正です")
    platform, cache_uuid, cache = _cache(root)
    _require(closure["platform"] == platform, "Darwin OS/buildが変わりました")
    _require(type(closure["images"]) is list and 2 <= len(closure["images"]) <= 1024
             and type(closure["unapproved"]) is list and len(closure["unapproved"]) <= 1024, "Darwin閉包件数が不正です")
    for item in closure["unapproved"]:
        _require(type(item) is dict and item.keys() == {"path", "reason"}
                 and type(item["path"]) is str and 0 < len(item["path"]) <= 32768
                 and type(item["reason"]) is str and 0 < len(item["reason"]) <= 65536, "未承認Darwin記録が不正です")
    result, seen = [], set()
    for item in closure["images"]:
        _require(type(item) is dict and item.get("source") in {"bundle", "darwin-cache"}, "Darwinの出典が不正です")
        path = item["path"]
        if item["source"] == "bundle":
            _require(item.keys() == {"source", "path", "sha256"}, "Darwin FILE出典の形式が不正です")
            validate_relative_path(path)
            _require(path.startswith("jdk/") or path == NATIVE, "Darwin固定JDK/JNA外のFILEです")
            identity = _image(root/path)
            _require(identity["sha256"] == item["sha256"], "Darwin FILE hashが変わりました")
            origin = str(root/path)
            seen.add(path)
        else:
            _require(item.keys() == {"source", "path", "identity"} and path in cache, "実OS cache外です")
            identity = dict(kind="OS_CACHE_IMAGE", cacheUuid=cache_uuid, imageUuid=cache[path], osBuild=platform["osBuild"])
            _require(item["identity"] == identity, "cache path/UUID/buildが一致しません")
            origin = path
        result.append(dict(id=digest(origin.encode("utf-8")), origin=origin, identity=identity))
    _require({"jdk/bin/java", NATIVE} <= seen, "Darwin固定JDK/JNAがありません")
    _require(len(result) == len({i["id"] for i in result}), "Darwin閉包が重複しています")
    result.sort(key=lambda item: item["id"])
    require_jna(dict(nativeSources=result))
    return platform, result


def observe_closure(root, profiles):
    """固定Main前処理の独立processを観測し、許可出典だけを記録する。"""
    from queue import Queue
    from threading import Thread
    from .runtime_bundle import _managed_argfile
    from .macos_resources import require_resources
    require_resources()
    profile = profiles["server"]
    cp = os.pathsep.join(str(root/path) for path in profile["classpath"])
    java = root/"jdk/bin/java"
    with tempfile.TemporaryDirectory(dir=root.parent, prefix="darwin-probe-") as temporary:
        work = Path(temporary)
        compiled = work/"classes"
        compiled.mkdir()
        env = dict(PATH=str(java.parent)+":/usr/bin:/bin", TMPDIR=str(work))
        subprocess.run([str(java.with_name("javac")), "-proc:none", "-encoding", "UTF-8", "-cp", cp,
            "-d", str(compiled), str(root/HELPER), str(root/"native/jna/PostgresDarwinClosure.java")],
            env=env, capture_output=True, check=True, timeout=60)
        (work/".launch").mkdir()
        def expand(value):
            return value.replace("${bundle}", str(root)).replace("${run}", str(work))
        for name in ("server-launch.cfg", "server-remap-classpath.txt"):
            (work/".launch"/name).write_text(expand(regular_bytes(root/"launch"/name).decode("utf-8")), encoding="utf-8")
        args = [expand(a) for a in profile["jvmArgs"] if not a.startswith("-Dfabric.dli.main=")]
        args += ["-Dfabric.dli.main=PostgresNativeClosure", "-Djna.boot.library.path="+str(root/DIRECTORY),
                 "-Djna.nosys=true", "-Djna.noclasspath=true", "-Djava.io.tmpdir="+str(work),
                 "-Dsushieric.native.snapshot="+str(work/"snapshot.json")]
        argfile = work/"java.args"
        argfile.write_bytes(_managed_argfile([*args, "-cp", str(compiled)+os.pathsep+cp, profile["mainClass"]], "utf-8"))
        process = subprocess.Popen([str(java), "@"+str(argfile)], cwd=work, env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        ready = Queue()
        def read():
            used = 0
            for line in iter(lambda: process.stdout.readline(65537), b""):
                used += len(line)
                if len(line) > 65536 or used > 1024*1024:
                    break
                if line.strip() == b"POSTGRES_NATIVE_CLOSURE_READY":
                    ready.put(True)
                    return
            ready.put(False)
        thread = Thread(target=read, daemon=True)
        thread.start()
        try:
            _require(ready.get(timeout=120), "独立Darwin probeが準備できません")
            raw = json.loads(regular_bytes(work/"snapshot.json", maximum=1024*1024))
            platform, cache_uuid, cache = _cache(root)
            _require(raw["cacheUuid"] == cache_uuid, "独立観測cacheが実OSと一致しません")
            images, unapproved = [], []
            for item in raw["images"]:
                path = item["path"]
                if item["cached"]:
                    _require(cache.get(path) == item["imageUuid"], "独立観測のcache UUID/path不一致")
                    images.append(dict(source="darwin-cache", path=path, identity=dict(
                        kind="OS_CACHE_IMAGE", cacheUuid=cache_uuid, imageUuid=cache[path], osBuild=platform["osBuild"])))
                elif path.startswith(str(root)+"/") and (path.startswith(str(root/"jdk")+"/") or path == str(root/NATIVE)):
                    images.append(dict(source="bundle", path=Path(path).relative_to(root).as_posix(), sha256=_image(Path(path))["sha256"]))
                else:
                    unapproved.append(dict(path=path, reason="固定bundle JDK/JNA又は実OS cache以外"))
            record = dict(version=2, platform=platform, images=sorted(images, key=lambda i:(i["source"], i["path"])), unapproved=unapproved)
            expected_native(root, record)
            return record
        finally:
            try:
                if process.poll() is None:
                    try:
                        process.stdin.write(b"close\n")
                        process.stdin.flush()
                        process.wait(timeout=30)
                    except (OSError, subprocess.TimeoutExpired):
                        process.terminate()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
            finally:
                process.stdin.close()
                process.stdout.close()
                thread.join(timeout=2)
            _require(process.returncode == 0 and not thread.is_alive(), "Darwin probeが正常終了しませんでした")
