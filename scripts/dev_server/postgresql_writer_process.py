"""正式0.5.0 H/lookupの所有stdio。本文は有界なメモリだけに保持する。"""

from contextlib import ExitStack
import errno
import os
from pathlib import Path
import struct
import time

from .build_inputs import canonical
from .local_ipc import decode
from .postgresql_backend import child_environment
from .postgresql_secrets import credentials, private_file
from .postgresql_writer import writer_command
from .registry import require
from . import runtime_process, storage


MAX_HOST = 1048576
LOOKUP_MAIN = "io.github.sushiericworkspace.sushiericdatamodel.database.host.PostgresOfflineLookupCli"


class PostgresWriterProcess:
    def __init__(self, pg, generation, settings, session_id, *, created):
        self.pg, self.generation, self.settings = pg, generation, settings
        self.session_id, self.created = session_id, created
        self.process = runtime_process.OwnedProcess()
        self.input = self.output = self.child_input = self.child_output = None
        self.guards = ExitStack()
        self.incoming = bytearray()
        self.identity = None
        self.started = False
        self.closed = False
        self.cleanup_failed = False

    def start(self, deadline, *, lookup=False, before_create=None):
        backend = self.pg.backend
        path = backend.settings_root / ("writer-" + self.session_id + ".json")
        require(not path.exists(), "EXISTING_DATA", "保持したH設定は再利用しません")
        storage.write(path, canonical(self.settings))
        roots = [self.pg.registry.root, self.settings["binding"]["worldRoot"], self.settings["shop"]["root"]]
        self.guards.enter_context(private_file(backend.settings_root, path, data_roots=roots))
        self.guards.enter_context(credentials(self.settings, self.pg.game["passfile"], data_roots=roots))
        bundle = self.generation / "runtime"
        arguments = writer_command(bundle, path)
        from . import postgresql_native
        if os.name == "nt":
            native = bundle / postgresql_native.NATIVE
        else:
            from . import postgresql_darwin
            native = bundle / postgresql_darwin.NATIVE
        require(native.is_file(), "PROFILE_REQUIRED", "固定bundleのJNA nativeが必要です")
        private_tmp = backend.settings_root / ("writer-tmp-" + self.session_id)
        storage.mkdir(private_tmp)
        arguments[1:1] = ["-Djna.boot.library.path=" + str(native.parent), "-Djna.nosys=true",
                          "-Djna.noclasspath=true", "-Djava.io.tmpdir=" + str(private_tmp)]
        if lookup:
            arguments[arguments.index("io.github.sushiericworkspace.sushiericdatamodel.database.host.PostgresWriterCli")] = LOOKUP_MAIN
        require(not any(os.environ.get(k) for k in ("JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS", "CLASSPATH")),
                "UNREPRODUCIBLE_ENVIRONMENT", "暗黙のJVM入力は使用できません")
        self.child_input, self.output = os.pipe()
        self.input, self.child_output = os.pipe()
        os.set_blocking(self.input, False)
        os.set_blocking(self.output, False)

        def created():
            creation = dict(pid=self.process.pid, ownerGroup=self.process.group)
            # suspended生成直後も、失敗前に元生成objectを記録する。
            self.created(creation, None)
            self.identity = runtime_process.identity(self.process.pid)
            owner = runtime_process.identity(os.getpid())
            require(self.identity is not None and owner is not None
                    and self.identity["owner"] == owner["owner"]
                    and Path(self.identity["cwd"]).resolve() == bundle.resolve()
                    and Path(self.identity["executable"]).resolve() == Path(arguments[0]).resolve()
                    and self.identity["commandHash"] == runtime_process.command_hash(arguments),
                    "PROCESS_MISMATCH", "H生成本人を確認できません")
            self.created(creation, self.identity)

        self._active(deadline)

        def active():
            self._active(deadline)
            if before_create is not None:
                before_create()
            self._active(deadline)

        with open(os.devnull, "wb") as log:
            self.process.start(arguments, bundle, log, self.session_id, created,
                               input_fd=self.child_input, output_fd=self.child_output,
                               environment=child_environment(Path(arguments[0]).parent),
                               before_create=active)
        self.started = True
        self._close_fd("child_input")
        self._close_fd("child_output")

    @staticmethod
    def _active(deadline):
        if time.monotonic() >= deadline:
            raise TimeoutError("Host待機期限を超過しました")

    @staticmethod
    def _blocked(error):
        return error.errno in (errno.EAGAIN, errno.EWOULDBLOCK) or getattr(error, "winerror", None) == 232

    def _close_fd(self, name):
        fd = getattr(self, name)
        if fd is not None:
            setattr(self, name, None)
            os.close(fd)

    def send(self, body, deadline, *, framed=True):
        require(len(body) <= MAX_HOST, "MESSAGE_TOO_LARGE", "Host入力上限です")
        data = struct.pack("!I", len(body)) + body if framed else body
        offset = 0
        while offset < len(data):
            self._active(deadline)
            try:
                offset += os.write(self.output, data[offset:])
            except OSError as error:
                if not self._blocked(error):
                    raise
                time.sleep(0.01)

    def receive(self, deadline, *, framed=True):
        while True:
            if framed and len(self.incoming) >= 4:
                length = struct.unpack("!I", self.incoming[:4])[0]
                require(0 < length <= MAX_HOST, "INVALID_RESPONSE", "Host frame長が不正です")
                if len(self.incoming) >= length + 4:
                    require(len(self.incoming) == length + 4, "INVALID_RESPONSE", "未要求のHost応答です")
                    body = bytes(self.incoming[4:])
                    self.incoming.clear()
                    decode(body.decode("utf-8", errors="strict"))
                    return body
            self._active(deadline)
            try:
                chunk = os.read(self.input, min(65536, MAX_HOST + 5 - len(self.incoming)))
            except OSError as error:
                if not self._blocked(error):
                    raise
                time.sleep(0.01)
                continue
            if not chunk:
                if not framed:
                    body = bytes(self.incoming)
                    require(0 < len(body) <= MAX_HOST, "INVALID_RESPONSE", "lookup応答上限です")
                    decode(body.decode("utf-8", errors="strict"))
                    return body
                raise EOFError("Host応答が終了しました")
            self.incoming.extend(chunk)
            require(len(self.incoming) <= MAX_HOST + (4 if framed else 0), "INVALID_RESPONSE", "Host応答上限です")

    def exchange(self, command, deadline):
        self.send(canonical(dict(version=1, command=command)), deadline)
        return self.receive(deadline)

    def finish(self, deadline):
        if self.closed:
            return self.exit_code
        for name in ("output", "child_input", "child_output"):
            try:
                self._close_fd(name)
            except OSError:
                self.cleanup_failed = True
        if self.process.pid is not None:
            if os.name == "nt" and not self.started and self.process.stage != "RUNNING":
                # resume前の生成失敗だけを、保持した本人handleで終了させる。
                from ctypes import wintypes
                kernel = runtime_process.kernel
                runtime_process.function(kernel, "TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL)
                if self.process.poll() is None:
                    runtime_process._check(kernel.TerminateProcess(self.process.handle, 3))
                if self.process.thread is not None:
                    runtime_process._winapi.CloseHandle(self.process.thread)
                    self.process.thread = None
            drained = 0
            while self.process.poll() is None or self.process.members():
                self._active(deadline)
                try:
                    chunk = os.read(self.input, 65536)
                    drained += len(chunk)
                    require(drained <= 2 * MAX_HOST + 8, "INVALID_RESPONSE", "終端時のHost出力が上限を超えています")
                except OSError as error:
                    if not self._blocked(error) and getattr(error, "winerror", None) != 109:
                        raise
                time.sleep(0.01)
            code = self.process.poll()
        else:
            code = None
        # 本人/全member終端の事実は、空のhandleやsecret guardのcleanupと分ける。
        self.closed = True
        self.exit_code = code
        try:
            if self.process.pid is not None:
                self.process.close()
            elif os.name == "nt" and self.process.job is not None:
                runtime_process._check(runtime_process.kernel.CloseHandle(self.process.job))
                self.process.job = None
        except OSError:
            self.cleanup_failed = True
        try:
            self._close_fd("input")
        except OSError:
            self.cleanup_failed = True
        try:
            self.guards.close()
        except (OSError, ValueError):
            self.cleanup_failed = True
        return code
