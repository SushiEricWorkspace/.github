"""固定Snapshot helperとlibpqだけを実行する採取backend。"""

from contextlib import contextmanager, suppress
from copy import deepcopy
import json
import hashlib
import os
from pathlib import Path
from queue import Queue, Empty
import re
import subprocess
from threading import Thread
import time
import uuid

from .build_inputs import canonical, digest, regular_bytes
from .local_ipc import plain_path
from .postgresql_backend import child_environment
from .postgresql_context import approve_settings, canonical_uuid, require, require_outside, validate_libpq_request
from .postgresql_secrets import credentials, private_file
from . import storage


MAX_RECORD = 16 * 1024 * 1024


class PostgresqlSnapshotBackend:
    """settings/hashはPの独立承認。要求から接続先・秘密・tool・helperを受け取らない。"""

    def __init__(self, backend, settings, settings_sha256):
        self.backend = backend
        self.settings = approve_settings(canonical(settings), settings_sha256, binding=settings["binding"],
            connection=backend.profiles["maintenance"]["connection"], data_roots=backend.data_roots)
        self.settings_sha256 = settings_sha256
        self.data_roots = list(backend.data_roots)
        self.source = backend.session_source.with_name("PostgresSnapshotSession.java")
        require(str(self.source) in backend.host_files, "固定bundleにSnapshot helperがありません")
        profile = backend.profiles["maintenance"]
        require(all(settings[key] == profile[key] for key in ("connection", "secretRoot", "secretFile")),
                "採取設定と独立maintenance profileが一致しません")
        self.profile = deepcopy(profile)
        self._verify()

    def approve_roots(self, data_roots):
        """採取側が把握する実管理rootを、秘密と固定設定の分離・保持条件へ加える。"""
        roots = list(dict.fromkeys(map(str, [*self.data_roots, *self.backend.data_roots, *data_roots,
            self.settings["binding"]["worldRoot"], self.settings["shop"]["root"]])))
        require_outside(self.backend.settings_root, roots)
        for profile in self.backend.profiles.values():
            for name in ("secretRoot", "secretFile", "passfile"):
                require_outside(profile[name], roots)
        approve_settings(canonical(self.settings), self.settings_sha256, binding=self.settings["binding"],
            connection=self.backend.profiles["maintenance"]["connection"], data_roots=roots)
        self.data_roots = roots

    def _verify(self):
        self.backend._verify_files()
        require(digest(canonical(self.settings)) == self.settings_sha256
                and self.backend.profiles["maintenance"] == self.profile, "採取設定/profileが承認後に変更されました")
        self.approve_roots(self.data_roots)
        validate_libpq_request(self.profile["connection"], self.settings["connection"],
            passfile=self.profile["passfile"], requested_passfile=self.profile["passfile"], environment=dict(os.environ))
        self.dump = Path(self.backend.tools["directory"]) / ("pg_dump.exe" if os.name == "nt" else "pg_dump")
        self.restore = self.dump.with_name("pg_restore.exe" if os.name == "nt" else "pg_restore")
        require(all(path.name in self.backend.tools["files"] for path in (self.dump, self.restore)),
                "固定pg_dump/pg_restoreが必要です")

    def _remaining(self, deadline):
        remaining = deadline - time.monotonic()
        require(remaining > 0, "snapshot操作の期限を超過しました")
        return remaining

    def runtime(self, deadline):
        self._verify()
        versions = []
        for tool in (self.dump, self.restore):
            result = subprocess.run([str(tool), "--version"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=child_environment(tool.parent), timeout=self._remaining(deadline),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            match = re.fullmatch(rb"pg_(?:dump|restore) \(PostgreSQL\) (18(?:\.[0-9]+)+)\s*", result.stdout)
            require(result.returncode == 0 and match is not None, "固定PG18 toolの版を確認できません")
            versions.append(match[1].decode("ascii"))
        return dict(self.backend.model_runtime, pgDumpVersion=versions[0], pgRestoreVersion=versions[1])

    def _arguments(self, mode, args, runtime):
        extra = []
        if os.name == "nt":
            from .postgresql_native import NATIVE, SHA256
            native = self.source.parent.parent / NATIVE
            require(digest(regular_bytes(native)) == SHA256, "固定JNA nativeが一致しません")
            temporary = self.backend.settings_root / ("snapshot-tmp-" + uuid.uuid4().hex)
            storage.mkdir(temporary)
            extra = ["-Djna.boot.library.path=" + str(native.parent), "-Djna.nosys=true",
                     "-Djna.noclasspath=true", "-Djava.io.tmpdir=" + str(temporary)]
        return [str(self.backend.java), *extra, "-cp", os.pathsep.join(map(str, self.backend.classpath)),
                "--source", "21", str(self.source), mode, *map(str, args),
                *[runtime[key] for key in ("gav", "sha256", "pgDumpVersion", "pgRestoreVersion")]]

    @contextmanager
    def session(self, directory, expected, operation, request_hash, runtime, *, deadline):
        """新規空媒体と正常記録原文を公開APIへ渡し、planとhashを返すscopeを保持する。"""
        canonical_uuid(operation)
        require(type(request_hash) is str and re.fullmatch("[0-9a-f]{64}", request_hash) is not None,
                "元採取要求hashが不正です")
        require(all(runtime.get(key) == value for key, value in self.backend.model_runtime.items()),
                "採取runtimeが固定Dataと一致しません")
        self._remaining(deadline)
        self._verify()
        path = self.backend.settings_root / (operation + "-snapshot.json")
        point = self.backend.settings_root / (operation + "-snapshot-point.json")
        storage.write(path, canonical(self.settings))
        storage.write(point, expected)
        roots = [*self.data_roots, directory]
        with credentials(self.settings, self.profile["passfile"], data_roots=roots), \
                private_file(self.backend.settings_root, path, data_roots=roots), \
                private_file(self.backend.settings_root, point, data_roots=roots):
            process = subprocess.Popen(self._arguments("capture",
                [path, point, directory, operation, request_hash], runtime),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=child_environment(self.backend.java.parent),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                umask=0o077 if os.name != "nt" else -1)
            self.process, self.readers = process, []
            self.completed = False
            try:
                raw = self._line(deadline)
                plan = json.loads(raw)
                require(digest(regular_bytes(directory / ".snapshot-operation/plan.json")) == digest(raw),
                        "公開planの原bytesが一致しません")
                self.check(deadline)
                yield plan, digest(raw)
                require(self.completed, "Snapshotの完了が確認できません")
                process.stdin.write(b"close\n")
                process.stdin.flush()
                require(process.wait(timeout=self._remaining(deadline)) == 0, "Snapshot helperの正常closeを確認できません")
            finally:
                try:
                    if process.poll() is None:
                        with suppress(OSError): process.stdin.close()
                        try: process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                    else:
                        process.wait()
                finally:
                    with suppress(OSError): process.stdin.close()
                    process.stdout.close()
                    for reader in self.readers: reader.join(timeout=1)

    def check(self, deadline):
        self._remaining(deadline)
        require(self.process.poll() is None, "Snapshot本人が終了しています")

    def _line(self, deadline):
        result = Queue()
        def read():
            try: result.put(self.process.stdout.readline(MAX_RECORD + 2))
            except (OSError, ValueError): result.put(b"")
        reader = Thread(target=read, daemon=True)
        self.readers.append(reader)
        reader.start()
        try: raw = result.get(timeout=self._remaining(deadline))
        except Empty: raise TimeoutError("Snapshot helper応答が未確定です") from None
        require(0 < len(raw) <= MAX_RECORD + 1 and raw.endswith(b"\n"), "Snapshot helper応答が不正です")
        return raw[:-1]

    def complete(self, tool_hash, *, deadline):
        """完了hashを一度だけ送り、manifestと新正常記録の原文を返す。応答不明も再送しない。"""
        self.check(deadline)
        require(not self.completed and re.fullmatch("[0-9a-f]{64}", tool_hash) is not None,
                "完了証拠が不正又は送信済みです")
        self.completed = True  # 応答喪失時も再送しない。
        self.process.stdin.write(("complete " + tool_hash + "\n").encode("ascii"))
        self.process.stdin.flush()
        manifest = self._line(deadline)
        state = self._line(deadline)
        self.check(deadline)
        return manifest, state

    def verify(self, directory, expected_hash, runtime, *, deadline):
        """承認hash/runtimeを公開APIと媒体へ非変更照合し、Data manifestを返す。"""
        self._verify()
        result = subprocess.run(self._arguments("verify", [directory, expected_hash], runtime),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child_environment(self.backend.java.parent),
            timeout=self._remaining(deadline), creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        require(result.returncode == 0 and 0 < len(result.stdout) <= MAX_RECORD + 1,
                "公開Snapshot検証が媒体を拒否しました")
        raw = regular_bytes(directory / "manifest.json", maximum=MAX_RECORD)
        require(digest(raw) == expected_hash and result.stdout == raw + b"\n", "検証済みmanifestが一致しません")
        return json.loads(raw)

    def _tool(self, arguments, *, deadline, output=None):
        self._verify()
        self.check(deadline)
        process = subprocess.Popen(list(map(str, arguments)), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if output is not None else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=self.backend._environment(self.profile),
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        proof, errors, reader = {}, [], None
        def consume():
            sha, size = hashlib.sha256(), 0
            try:
                while chunk := process.stdout.read(65536):
                    output.write(chunk)
                    sha.update(chunk)
                    size += len(chunk)
                proof.update(type="file", sha256=sha.hexdigest(), bytes=size)
            except BaseException as failure:
                errors.append(failure)
        if output is not None:
            reader = Thread(target=consume, daemon=True)
            reader.start()
        try:
            while process.poll() is None:
                self.check(deadline)
                require(not errors, "dump保存に失敗しました。途中媒体を保持してください")
                time.sleep(.05)
            self.check(deadline)
            require(process.wait() == 0, "固定媒体toolが失敗しました。途中媒体を保持してください")
            if reader is not None:
                reader.join(timeout=self._remaining(deadline))
                require(not reader.is_alive() and not errors and bool(proof), "dumpの全出力を保存できません")
        finally:
            try:
                if process.poll() is None:
                    process.terminate()
                    try: process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            finally:
                if process.stdout is not None: process.stdout.close()
                if reader is not None: reader.join(timeout=1)
        self._verify()
        return proof

    def archive(self, directory, *, deadline):
        """固定DB全体をcustom dumpへ保存し、全出力hash/sizeを返す。途中fileも削除しない。"""
        connection = self.profile["connection"]
        dump = directory / "database.dump"
        plain_path(dump)
        require(not dump.exists(), "既存dumpを上書きしません")
        arguments = [self.dump, "--no-password", "--format=custom", "--no-owner", "--no-privileges",
            "--host=" + connection["host"], "--port=" + connection["port"],
            "--username=" + connection["role"], "--dbname=" + connection["database"]]
        from .local_ipc import make_private
        from .postgresql_media import _file
        with dump.open("xb") as output:
            make_private(dump)
            proof = self._tool(arguments, deadline=deadline, output=output)
            output.flush()
            os.fsync(output.fileno())
        storage.flush(dump)
        require(_file(dump) == proof, "dump fileが固定toolの全出力と一致しません")
        self._tool([self.restore, "--no-password", "--file=-", dump], deadline=deadline)
        require(_file(dump) == proof, "dump検証中に全出力fileが変更されました")
        return proof
