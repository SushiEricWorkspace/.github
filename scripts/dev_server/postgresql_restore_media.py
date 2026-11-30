"""固定custom archiveとData planをRESTORE_EMPTYの同一sessionへ復元する。"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from .build_inputs import canonical, digest, regular_bytes
from .local_ipc import plain_path
from .postgresql_backend import runtime_grants
from .postgresql_context import require, validate_libpq_request
from .postgresql_secrets import credentials
from .postgresql_media import _file, verify_snapshot_files
from . import storage


class RestoreToolFailure(RuntimeError):
    def __init__(self, phase):
        super().__init__("固定pg_restoreが失敗しました")
        self.phase = phase


def _guarded_restore_tool(backend, request, argv, deadline, stdout, stderr, *, stdin=subprocess.DEVNULL):
    """媒体toolの全寿命でRestore本人の失効を監督する。自己tool以外は停止しない。"""
    backend.check_session(request)
    require(time.monotonic() < deadline, "復元tool期限を超過しました")
    process = subprocess.Popen(argv, stdin=stdin, stdout=stdout, stderr=stderr,
        env=backend._environment(backend.profiles["maintenance"]),
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        while process.poll() is None:
            backend.check_session(request)
            require(time.monotonic() < deadline, "復元tool期限を超過しました")
            time.sleep(.05)
        backend.check_session(request)
        require(time.monotonic() < deadline, "復元tool期限を超過しました")
        return process.wait()
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def restore_archive(backend, request, deadline):
    """固定tool/profileと保持したarchive fdで全schema/data/post-dataを一括復元する。"""
    backend._verify_files()
    media = Path(backend.restore_settings["snapshotDirectory"])
    manifest_raw = regular_bytes(media / "manifest.json")
    manifest = json.loads(manifest_raw)
    require(digest(manifest_raw) == request["snapshotSha256"], "元Data manifestが変更されました")
    archive = media / "database.dump"
    expected = dict(type="file", sha256=manifest["dumpSha256"], bytes=archive.stat().st_size)
    require(_file(archive) == expected, "復元archiveのhashが一致しません")
    profile = backend.profiles["maintenance"]
    conn = profile["connection"]
    validate_libpq_request(conn, conn, passfile=profile["passfile"],
        requested_passfile=profile["passfile"], environment=os.environ.copy())
    require(conn["database"] == request["databaseName"] and conn["role"] == request["maintenanceRole"],
            "復元profileのDB/roleが割当と一致しません")
    tool = Path(backend.tools["directory"]) / ("pg_restore.exe" if os.name == "nt" else "pg_restore")
    require(tool.name in backend.tools["files"], "固定pg_restoreがありません")
    argv = [str(tool), "--no-password", "--format=custom", "--no-owner", "--no-privileges", "--no-tablespaces",
        "--exit-on-error", "--single-transaction", "--host=" + conn["host"], "--port=" + conn["port"],
        "--username=" + conn["role"], "--dbname=" + conn["database"], "--role=" + request["ownerRole"]]
    plain_path(archive)
    before = archive.stat()
    with credentials(profile, profile["passfile"], data_roots=backend.data_roots), archive.open("rb") as reader, tempfile.TemporaryFile() as diagnostic:
        opened = os.fstat(reader.fileno())
        require(os.path.samestat(before, opened), "復元archiveが差し替えられました")
        code = _guarded_restore_tool(backend, request, argv, deadline, subprocess.DEVNULL, diagnostic, stdin=reader)
        held = os.fstat(reader.fileno())
        diagnostic.seek(0)
        error = diagnostic.read(1048576).decode(errors="replace")
    plain_path(archive)
    after = archive.stat()
    require(os.path.samestat(opened, after) and before.st_ctime_ns == after.st_ctime_ns
            and opened.st_ctime_ns == held.st_ctime_ns and before.st_mtime_ns == after.st_mtime_ns
            and _file(archive) == expected and regular_bytes(media / "manifest.json") == manifest_raw,
            "復元中にarchiveが変更されました")
    if code:
        raise RestoreToolFailure(dict(copy="COPY " in error, alter="ALTER TABLE" in error, create="CREATE TABLE" in error))
    return digest(canonical(dict(toolSha256=backend.tools["files"][tool.name], archiveSha256=manifest["dumpSha256"],
                                 connection=conn, ownerRole=request["ownerRole"], exitCode=0)))


class RestoreMedia:
    """承認済み媒体の完全一致・処理順序を保証し、DB検証は公開adoptへ委ねる。"""

    def __init__(self, backend, request, *, check_source, check_capacity):
        self.backend, self.request = backend, request
        self.check_source, self.check_capacity = check_source, check_capacity
        self.media = Path(backend.restore_settings["snapshotDirectory"])
        self.manifest = json.loads(regular_bytes(self.media / "manifest.json"))
        self.proofs = {}
        self.receipt = None

    def _check(self, receipt, deadline, stage):
        require(list(self.proofs) == stage, "復元段階の順序が一致しません")
        if self.receipt is None:
            self.receipt = canonical(receipt)
        require(canonical(receipt) == self.receipt, "復元receiptが変更されました")
        self.backend.check_session(self.request)
        require(time.monotonic() < deadline, "媒体復元期限を超過しました")
        self.check_source(deadline)

    def restore(self, receipt, deadline):
        self._check(receipt, deadline, [])
        self.check_capacity(deadline)
        proof = restore_archive(self.backend, self.request, deadline)
        world = Path(self.request["worldRoot"])
        shop = Path(self.backend.restore_settings["target"]["shop"]["root"])
        for source, target, entries in ((self.media / "world", world, self.manifest["plan"]["worldFiles"]),
                                        (self.media / "shop_data", shop, self.manifest["plan"]["shopFiles"])):
            for name, item in sorted(entries.items(), key=lambda pair: (pair[0].count("/"), pair[0])):
                self.backend.check_session(self.request)
                require(time.monotonic() < deadline, "file復元期限を超過しました")
                destination = target / name
                plain_path(destination)
                require(destination.resolve().is_relative_to(target.resolve()), "復元fileがtarget外を参照しています")
                if item["type"] == "directory":
                    if not destination.exists():
                        storage.mkdir(destination)
                    require(destination.is_dir(), "復元directoryの型が異なります")
                else:
                    require(_file(source / name) == item, "復元fileの元hashが変更されました")
                    require(not destination.exists(), "既存target fileを上書きできません")
                    storage.copy(source / name, destination)
        self.proofs["restore"] = proof
        return proof

    def contents(self, receipt, deadline):
        self._check(receipt, deadline, ["restore"])
        verify_snapshot_files(Path(self.request["worldRoot"]),
            Path(self.backend.restore_settings["target"]["shop"]["root"]), self.manifest["plan"])
        proof = digest(canonical(dict(plan=self.manifest["plan"], archiveSha256=self.manifest["dumpSha256"])))
        self.proofs["contents"] = proof
        return proof

    def permissions(self, receipt, deadline):
        self._check(receipt, deadline, ["restore", "contents"])
        script = ('SET ROLE "' + self.request["ownerRole"] + '";'
            ' REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;'
            ' REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC;'
            ' REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC;'
            + runtime_grants(self.request["maintenanceRole"]))
        self.backend._sql("maintenance", script, deadline=deadline)
        proof = digest(script.encode())
        self.proofs["permissions"] = proof
        return proof

    def before_adopt(self, receipt, evidence, deadline):
        self._check(receipt, deadline, ["restore", "contents", "permissions"])
        require(evidence["toolResultSha256"] == digest(canonical(self.proofs)), "復元段階の完了証拠が一致しません")
        verify_snapshot_files(Path(self.request["worldRoot"]),
            Path(self.backend.restore_settings["target"]["shop"]["root"]), self.manifest["plan"])

    def runtime(self, receipt, deadline):
        self._check(receipt, deadline, ["restore", "contents", "permissions"])
        require(self.backend._adopted is not None, "公開adopt完了前にruntime権限を設定できません")
        owner, maintenance = self.request["ownerRole"], self.request["maintenanceRole"]
        script = 'SET ROLE "' + owner + '";' + runtime_grants(self.request["runtimeRole"])
        self.backend._sql("maintenance", script, deadline=deadline)
        self.backend._sql("admin", 'REVOKE "' + owner + '" FROM "' + maintenance + '";'
            ' SET ROLE "' + owner + '"; REVOKE CONNECT ON DATABASE "' + self.request["databaseName"]
            + '" FROM "' + maintenance + '";', deadline=deadline)
        self.proofs["runtime"] = digest(script.encode())
        return self.proofs["runtime"]

    def callbacks(self):
        return dict(restore_media=self.restore, verify_contents=self.contents, set_permissions=self.permissions,
                    before_adopt=self.before_adopt, configure_runtime=self.runtime)
