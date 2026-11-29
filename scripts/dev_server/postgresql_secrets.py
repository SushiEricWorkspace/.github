"""root外の承認済みsettings/secret/passfileを保持して検査する。権限は変更しない。"""

from contextlib import contextmanager, ExitStack
import ctypes
import os
from pathlib import Path
import stat
import subprocess
import sys

from .local_ipc import supported_os
from .contracts import path_identity
from .postgresql_context import approve_context, require, require_outside, validate_connection, validate_libpq_request


def _mac_private(path, info, directory):
    require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600),
            "秘密slotの所有者・modeが不正です")
    process = subprocess.run(["/bin/ls", "-lde", str(path)], capture_output=True, timeout=10)
    lines = process.stdout.splitlines()
    require(process.returncode == 0 and len(lines) == 1 and lines[0].split()
            and not lines[0].split()[0].endswith(b"+"), "秘密slotの拡張ACLを確認できません")


@contextmanager
def private_file(root, path, *, data_roots):
    """承認slotを同handle/fdで最大64KiB読む。保持中の差替え・過大ACLを拒否する。

    rootは運用者が保護した信頼の基点。rootからfileまで所有者限定とし、祖先を含む
    link/reparseを拒否する。返すbytesをlog/Registry/bundleへ保存してはならない。
    """
    supported_os()
    root, path = Path(root), Path(path)
    require(bool(data_roots), "保護対象のデータrootが必要です")
    require_outside(root, data_roots)
    root_key, path_key = path_identity(root), path_identity(path)
    require(path_key != root_key and path_key.is_relative_to(root_key), "秘密slotが固定root外です")
    from .contracts import absolute_path
    absolute_path(str(path))
    if os.name == "nt":
        from .mod_control_transport import _WindowsNative
        native = _WindowsNative()
        handles, private = [], []
        try:
            handles.append(native.open_anchor(path.anchor))
            current = Path(path.anchor)
            for name in path.parent.parts[1:]:
                current /= name
                handles.append(native.relative(handles[-1], name, directory=True))
                native.metadata(handles[-1], directory=True)
                if path_identity(current).is_relative_to(root_key):
                    native.private(handles[-1])
                    private.append(handles[-1])
            handles.append(native.relative(handles[-1], path.name))
            native.private(handles[-1])
            before = native.metadata(handles[-1])
            require(0 <= before[1] <= 65536, "秘密slotのサイズが上限外です")
            buffer, count = ctypes.create_string_buffer(65537), ctypes.c_uint32()
            native.check(native.kernel.ReadFile(handles[-1], buffer, len(buffer), ctypes.byref(count), None))
            raw = buffer.raw[:count.value]
            require(len(raw) == before[1] and native.metadata(handles[-1]) == before,
                    "秘密slotの実体が読取中に変更されました")
            native.private(handles[-1])
            yield raw
            require(native.metadata(handles[-1]) == before, "保持中に秘密slotが変更されました")
            for handle in [*private, handles[-1]]:
                native.private(handle)
        finally:
            for handle in reversed(handles):
                native.close_handle(handle)
    else:
        require(sys.platform == "darwin", "秘密slotはWindows/macOSだけを扱います")
        handles, parents = [], []
        try:
            handles.append(os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY))
            current = Path(path.anchor)
            for name in path.parent.parts[1:]:
                current /= name
                handles.append(os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=handles[-1]))
                info = os.fstat(handles[-1])
                parents.append((current, handles[-1], (info.st_dev, info.st_ino)))
                if path_identity(current).is_relative_to(root_key):
                    _mac_private(current, info, True)
            handles.append(os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=handles[-1]))
            before = os.fstat(handles[-1])
            unchanged = lambda info: all(getattr(info, name) == getattr(before, name) for name in
                ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns"))
            require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_size <= 65536,
                    "秘密slotは有限の通常fileだけを扱います")
            _mac_private(path, before, False)
            raw = os.read(handles[-1], 65537)
            require(len(raw) == before.st_size and unchanged(os.fstat(handles[-1])),
                    "秘密slotが読取中に変更されました")
            def check_paths():
                require(unchanged(os.stat(path, follow_symlinks=False)) and unchanged(os.fstat(handles[-1])),
                        "保持中に秘密slotが変更されました")
                _mac_private(path, os.fstat(handles[-1]), False)
                for name, handle, identity in parents:
                    info, held = os.stat(name, follow_symlinks=False), os.fstat(handle)
                    require((info.st_dev, info.st_ino) == identity == (held.st_dev, held.st_ino),
                            "秘密slotの親が変更されました")
                    if path_identity(name).is_relative_to(root_key):
                        _mac_private(name, held, True)
            check_paths()
            yield raw
            check_paths()
        finally:
            for handle in reversed(handles):
                os.close(handle)


def _passfile_fields(raw):
    require(type(raw) is bytes and raw.endswith(b"\n") and raw.count(b"\n") == 1 and b"\r" not in raw
            and b"\0" not in raw, "passfileは固定対象1件のLF行だけを指定してください")
    try:
        text = raw[:-1].decode("utf-8")
    except UnicodeError:
        raise ValueError("passfileはUTF-8で指定してください") from None
    result, part, escaped = [], [], False
    for char in text:
        if escaped:
            require(char in (":", "\\"), "passfileのescapeが不正です")
            part.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            result.append("".join(part))
            part = []
        else:
            part.append(char)
    require(not escaped, "passfileのescapeが未完了です")
    result.append("".join(part))
    require(len(result) == 5, "passfileの項目数が不正です")
    return result


@contextmanager
def credentials(settings, passfile, *, data_roots):
    """Dataの秘密slotと単一対象passfileを同時保持する。秘密本文を呼出元へ返さない。"""
    validate_connection(settings["connection"])
    root, secret, passfile = Path(settings["secretRoot"]), Path(settings["secretFile"]), Path(passfile)
    require(path_identity(passfile) != path_identity(secret), "secretとpassfileは別slotが必要です")
    with ExitStack() as stack:
        raw = stack.enter_context(private_file(root, secret, data_roots=data_roots))
        password_file = stack.enter_context(private_file(root, passfile, data_roots=data_roots))
        try:
            password = raw.decode("utf-8")
        except UnicodeError:
            raise ValueError("secretはUTF-8で指定してください") from None
        require(not any(char in password for char in ("\r", "\n", "\0")),
                "このsecretはlibpq passfileで表現できません")
        connection = settings["connection"]
        values = _passfile_fields(password_file)
        require(values[:4] == [connection[name] for name in ("host", "port", "database", "role")]
                and values[4] == password, "passfileの固定対象・秘密slotが一致しません")
        yield


@contextmanager
def approved_inputs(descriptor_raw, *, settings_root, settings_path, binding, connection,
                    passfile, requested, requested_passfile, environment, data_roots):
    """独立承認に束縛した設定・secret・passfileを同時保持するS2受付境界。

    要求/環境をfile読取より先に検査する。呼出元は設定の非秘密コピーだけを受け取る。
    DB接続・割当・起動・媒体操作は行わず、Data側の実体identity/所有lock検証を代替しない。
    """
    from .mod_control_wire import decode_descriptor
    descriptor = decode_descriptor(descriptor_raw)
    roots = [*data_roots, descriptor["managementRoot"], binding["worldRoot"], descriptor["shopDirectory"]]
    validate_libpq_request(connection, requested, passfile=passfile,
                           requested_passfile=requested_passfile, environment=environment)
    with private_file(settings_root, settings_path, data_roots=roots) as raw:
        settings = approve_context(descriptor_raw, raw, binding=binding, connection=connection, data_roots=roots)
        with credentials(settings, passfile, data_roots=roots):
            yield settings


@contextmanager
def approved_launch_inputs(root, context, observed, descriptor_raw, **approval):
    """PG bundleのexact起動入力と、同descriptor/settingsの保持受付を一つに結ぶ。

    approvalはapproved_inputsのkeyword引数。作用は保護fileの読取だけで、起動許可や
    DB admissionを発行しない。保持scope内でS3/S4のData本人検証を別途行う必要がある。
    """
    from .build_inputs import digest
    from .contracts import absolute_path
    from .mod_control_wire import decode_descriptor
    from .runtime_bundle import regular_bytes, _validate_verified_managed_launch, verify_bundle
    root = root.absolute()
    manifest = verify_bundle(root)
    require(manifest["schemaVersion"] == 3, "PG固定bundleが必要です")
    _validate_verified_managed_launch(root, context, observed, manifest)
    descriptor = decode_descriptor(descriptor_raw)
    require(descriptor["version"] == 2 and descriptor["artifactId"] == manifest["artifactId"]
            and descriptor["runtimeManifestHash"] == digest(regular_bytes(root / "runtime.json"))
            and context["controlDescriptorSha256"] == digest(descriptor_raw), "起動bundle/descriptorが一致しません")
    require(all(context[key] == descriptor[key] for key in ("instanceId", "generationId", "startNonce"))
            and absolute_path(context["run"]) == absolute_path(descriptor["worldRoot"]).parent
            and str(approval["settings_path"]) == context["postgresSettings"], "起動context/settings slotが一致しません")
    approval["data_roots"] = [*approval["data_roots"], root, context["privateTmp"]]
    with approved_inputs(descriptor_raw, **approval) as settings:
        yield settings
