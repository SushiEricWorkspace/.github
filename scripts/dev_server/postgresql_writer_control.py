"""停止中PGの単一H session。Mのrun/受付gateとは混在させない。"""

from copy import deepcopy
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid

from .build_inputs import canonical, digest, regular_bytes
from .contracts import ContractError
from .local_ipc import decode, encode, plain_path
from .registry import RegistryError, fields, identifier, require
from .runtime_control import TOKEN
from .postgresql_writer_process import PostgresWriterProcess
from .postgresql_writer import operation_timeout
from . import runtime_process


COMMON = TOKEN | {"writerMode", "storageContractVersion", "sessionId"}
EDIT = "io.github.sushiericworkspace.sushiericdatamodel.database.host.HostAdapterAction.Edit"
READS = {"io.github.sushiericworkspace.sushiericdatamodel.database.host.HostAdapterAction." + name
         for name in ("Products", "DirectoryManifests", "HistoryStart", "HistoryPage", "HistoryNames")}
COMMAND = "offline-h-session"


def host_uuid(value):
    try:
        valid = type(value) is str and str(uuid.UUID(value)) == value
    except ValueError:
        valid = False
    require(valid, "INVALID_INPUT", "正規UUIDが必要です")
    return value


class PostgresqlWriterControl:
    def __init__(self, writer):
        self.writer, self.registry = writer, writer.registry
        self.processes = {}
        self.responses = {}
        self.cleanup_after = {}
        self.locks = {item["instanceId"]: threading.Lock() for item in self.registry.inventory["instances"]}

    @staticmethod
    def key(session):
        return "offline-h:" + session

    def _get(self, connection, session):
        row = connection.execute("SELECT response FROM runtime_operations WHERE id=? AND command=?",
                                 (self.key(session), COMMAND)).fetchone()
        require(row is not None, "STALE_WRITER", "元H sessionがありません")
        return json.loads(row[0])

    def _save(self, meta):
        with self.registry.transaction() as connection:
            old = self._get(connection, meta["sessionId"])
            require(old["revision"] == meta["revision"], "STALE_WRITER", "H予約revisionが変更されました")
            meta["revision"] += 1
            connection.execute("UPDATE runtime_operations SET response=? WHERE id=?",
                               (json.dumps(meta), self.key(meta["sessionId"])))

    def _bound(self, payload, *, closing=False, observing=False):
        with self.registry.transaction(read_only=True) as connection:
            row = dict(self.registry._instance(connection, payload["instanceId"]))
            self.registry._token(row, payload, allow_expired=closing, allow_recovery=closing or observing)
        require(row["generation_bound"] and row["generation"] is not None
                and row["state"] in ({"READY", "LEASED_STOPPED", "RECOVERY_REQUIRED"} if closing or observing
                                     else {"READY", "LEASED_STOPPED"}) and not row["pending"] and not row["children"],
                "INVALID_STATE", "停止済みPG世代と未完了操作不在が必要です")
        require(row["id"] in self.registry.runtime.postgresql, "PROFILE_REQUIRED", "独立承認PG設定が必要です")
        return row

    def _session(self, payload, *, closing=False, observing=False):
        row = self._bound(payload, closing=closing, observing=observing)
        with self.registry.transaction(read_only=True) as connection:
            meta = self._get(connection, payload["sessionId"])
        require(meta["instanceId"] == row["id"] and meta["leaseId"] == row["lease"]
                and meta["epoch"] == row["epoch"] and meta["generation"] == row["generation"]
                and meta["artifactId"] == row["artifact"], "STALE_WRITER", "元Hの貸出/世代が一致しません")
        return row, meta

    @staticmethod
    def context(meta):
        return {key: meta[key] for key in ("writerMode", "storageContractVersion", "instanceId", "epoch",
                                          "generation", "artifactId", "sessionId", "binding", "access", "resourceState")}

    def _pg(self, meta, *, advancing=False):
        require(meta["instanceId"] in self.registry.runtime.postgresql,
                "PROFILE_REQUIRED", "元Hの独立承認PG設定が必要です")
        pg = self.registry.runtime.postgresql[meta["instanceId"]]
        with self.registry.transaction(read_only=True) as connection:
            row = dict(self.registry._instance(connection, meta["instanceId"]))
            require(all(row[k] == meta[v] for k, v in (("lease", "leaseId"), ("epoch", "epoch"),
                    ("generation", "generation"), ("artifact", "artifactId"))), "STALE_WRITER", "閉門の元世代が変更されました")
            require(row["state"] in {"READY", "LEASED_STOPPED", "RECOVERY_REQUIRED"}
                    and row["run_id"] == meta["priorRunId"], "STALE_WRITER", "後継Mへ旧Hの閉門を適用しません")
            held = connection.execute("SELECT 1 FROM reservations WHERE operation=? AND instance=?",
                                      (self.key(meta["sessionId"]), row["id"])).fetchone()
            require(held is not None, "STALE_WRITER", "元Hの排他予約がありません")
        generation = self.registry.runtime._paths(row["id"]) / "generations" / row["generation"]
        settings, request = pg.settings(row, generation)
        require(digest(canonical(settings)) == meta["settingsSha256"] and settings["binding"] == meta["binding"],
                "STALE_WRITER", "Hの承認設定が変更されました")
        _, receipt = pg._allocation(settings["allocationOperationId"])
        require(receipt["database"] == meta["database"], "STALE_WRITER", "元DB実体が一致しません")
        if advancing:
            with self.registry.transaction(read_only=True) as connection:
                self.registry._token(self.registry._instance(connection, meta["instanceId"]),
                                     dict(leaseId=meta["leaseId"], epoch=meta["epoch"],
                                          expectedGeneration=meta["generation"]),
                                     allow_recovery=meta["access"] == "lookup")
        return pg, generation, settings, request

    def _connect(self, meta, enabled, deadline):
        pg, _, _, request = self._pg(meta, advancing=enabled)
        if enabled:
            pg._catalog(request, dict(database=meta["database"]), deadline)
        meta["gateState"] = "OPENING" if enabled else "CLOSING"
        self._save(meta)
        try:
            if enabled:
                self._pg(meta, advancing=True)
            pg.backend.runtime_connect(request, enabled, expected_database=meta["database"], deadline=deadline)
            self._pg(meta, advancing=enabled)
        except BaseException:
            meta["gateState"] = "UNKNOWN"
            self._save(meta)
            raise
        meta["gateState"] = "OPEN" if enabled else "CLOSED"
        self._save(meta)

    def _finish(self, meta, deadline):
        child = self.processes.get(meta["sessionId"])
        if meta["resourceState"] != "CLOSED":
            meta["resourceState"] = "CLOSING"
            self._save(meta)
            if child is not None:
                child.finish(deadline)
                meta["cleanupFailed"] = child.cleanup_failed
                del self.processes[meta["sessionId"]]
            elif meta.get("creation"):
                # 再起動時は記録済みgroupを観測するだけで、引継ぎ/killを行わない。
                while True:
                    if runtime_process.recorded_gone(meta["creation"], meta["identity"], meta["processNonce"]):
                        break
                    require(time.monotonic() < deadline, "WRITER_PENDING", "元Hの所有processが残っています")
                    time.sleep(0.01)
            else:
                require(not meta.get("spawnPending"), "WRITER_PENDING", "生成試行済みHの本人を特定できません")
            if "writerProcess" in meta and meta["writerProcess"]["processNonce"] == meta["processNonce"]:
                meta["writerProcess"]["closed"] = True
            meta["resourceState"] = "CLOSED"
            self._save(meta)
        if meta["gateState"] != "CLOSED":
            self._connect(meta, False, deadline)
        with self.registry.transaction() as connection:
            current = self._get(connection, meta["sessionId"])
            require(current["revision"] == meta["revision"], "STALE_WRITER", "元閉門予約が変わりました")
            removed = connection.execute("DELETE FROM reservations WHERE operation=?", (self.key(meta["sessionId"]),)).rowcount
            if removed:
                connection.execute("UPDATE instances SET writers=writers-1 WHERE id=?", (meta["instanceId"],))
            connection.execute("UPDATE runtime_operations SET status='COMPLETED' WHERE id=?", (self.key(meta["sessionId"]),))

    def _child(self, meta, deadline, *, lookup=False):
        pg, generation, settings, _ = self._pg(meta, advancing=True)
        nonce = str(uuid.uuid4())
        meta["processNonce"] = nonce
        meta["creation"] = meta["identity"] = None
        meta["spawnPending"] = False
        meta["resourceState"] = "UNKNOWN"
        if not lookup:
            meta["writerProcess"] = dict(processNonce=nonce, creation=None, identity=None, closed=False)
        self._save(meta)

        def created(creation, identity):
            meta["creation"], meta["identity"] = creation, identity
            if not lookup:
                meta["writerProcess"].update(creation=creation, identity=identity)
            self._save(meta)

        child = PostgresWriterProcess(pg, generation, settings, nonce, created=created)
        self.processes[meta["sessionId"]] = child
        meta["spawnPending"] = True
        self._save(meta)
        child.start(deadline, lookup=lookup, before_create=lambda: self._pg(meta, advancing=True))
        return child

    def _operation(self, meta, operation, fingerprint, command, detail, *, connection=None):
        if connection is None:
            with self.registry.transaction() as held:
                return self._operation(meta, operation, fingerprint, command, detail, connection=held)
        for table in ("operations", "runtime_operations", "reference_operations", "snapshot_operations", "writer_operations"):
            require(not connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation,)).fetchone(),
                    "OPERATION_CONFLICT", "操作IDが使用済みです")
        connection.execute("INSERT INTO writer_operations VALUES(?,?,?,?,?,?)",
                           (operation, fingerprint, meta["sessionId"], command, "PENDING", json.dumps(detail)))

    def _complete(self, meta, operation, response):
        # 応答本文はRegistryに保存しない。最新の1件だけを再読込可能にする。
        with self.registry.transaction() as connection:
            connection.execute("UPDATE writer_operations SET status='COMPLETED' WHERE id=?", (operation,))
        with self.writer.database_lock:
            self.responses.pop(meta["sessionId"], None)
            if len(self.responses) == 4:
                self.responses.pop(next(iter(self.responses)))
            self.responses[meta["sessionId"]] = (operation, deepcopy(response))
        return response

    def _open(self, payload, operation, fingerprint, deadline, dry):
        row = self._bound(payload, observing=payload["intent"] == "lookup")
        if payload["intent"] == "lookup":
            _, meta = self._session(payload, observing=True)
            self._original(meta, payload["originalOperationId"])
            if dry:
                return dict(dryRun=True, wouldExecute="writer-open")
            meta["access"] = "lookup"
            meta["caller"] = self._caller(payload)
            self._save(meta)
            return dict(context=self.context(meta), originalOperationId=payload["originalOperationId"])
        require(payload["intent"] == "edit", "INVALID_INPUT", "edit/lookupだけを受け付けます")
        require(not row["writers"], "WRITER_PENDING", "同worldのwriterが残っています")
        caller = self._caller(payload)
        with self.registry.transaction(read_only=True) as connection:
            if row["run_id"]:
                gate = connection.execute("SELECT gate FROM run_admission WHERE run=?", (row["run_id"],)).fetchone()
                require(gate is not None and gate[0] == "BLOCKED", "CONTROL_BLOCKED", "元Mの受付閉鎖が必要です")
        pg = self.registry.runtime.postgresql[row["id"]]
        generation = self.registry.runtime._paths(row["id"]) / "generations" / row["generation"]
        settings, request = pg.settings(row, generation)
        _, receipt = pg._allocation(settings["allocationOperationId"])
        current = regular_bytes(Path(settings["binding"]["worldRoot"]) / "sushieric/run-state-v2/current.json")
        require(len(current) <= 1048576, "INVALID_STATE", "正常記録の上限を超えています")
        state = decode(current)
        require(type(state.get("format")) is int and state["format"] == 2
                and type(state.get("storageContractVersion")) is int and state["storageContractVersion"] == 2
                and state.get("backend") == "postgresql" and state.get("binding") == settings["binding"]
                and type(state.get("stateRevision")) is int and state["stateRevision"] >= 0
                and type(state.get("phase")) is dict
                and state["phase"].get("type") in {"game_saved", "offline_edited", "maintenance_complete"},
                "INVALID_STATE", "H編集には同じPG世代の正常ゲーム保存記録が必要です")
        # world lock/admissionの先行helperは作らず、正式Hが実PG点を最終検証する。
        pg._capacity(request, receipt, deadline)
        pg._catalog(request, receipt, deadline)
        meta = dict(writerMode="offline-pg", storageContractVersion=2, instanceId=row["id"], leaseId=row["lease"],
                    epoch=row["epoch"], generation=row["generation"], artifactId=row["artifact"], sessionId=payload["sessionId"],
                    binding=settings["binding"], database=receipt["database"], settingsSha256=digest(canonical(settings)),
                    caller=caller, access="edit", resourceState="UNKNOWN", gateState="CLOSED", revision=0,
                    runSha256=digest(current), stateRevision=state["stateRevision"], pending=None,
                    creation=None, identity=None, processNonce=None)
        meta["priorRunId"] = row["run_id"]
        if dry:
            return dict(dryRun=True, wouldExecute="writer-open")
        with self.registry.transaction(read_only=True) as connection:
            held_reservations = [dict(r) for r in connection.execute(
                "SELECT * FROM reservations WHERE instance=? ORDER BY operation,reference", (row["id"],))]
        from .postgresql_release import verify_database_reservations
        verify_database_reservations(self.registry, pg, row, held_reservations, request["operationId"], conflict_code="WRITER_PENDING")
        with self.registry.transaction() as connection:
            checked = dict(self.registry._instance(connection, row["id"]))
            self.registry._token(checked, payload)
            require(all(checked[k] == row[k] for k in ("state", "generation", "artifact", "pending"))
                    and not any(checked[k] for k in ("writers", "children", "pending")), "WRITER_PENDING", "競合する所有者がいます")
            current_reservations = [dict(r) for r in connection.execute(
                "SELECT * FROM reservations WHERE instance=? ORDER BY operation,reference", (row["id"],))]
            require(current_reservations == held_reservations, "WRITER_PENDING", "競合する予約があります")
            require(connection.execute("SELECT count(*) FROM runtime_operations WHERE command=? AND status!='COMPLETED'",
                                       (COMMAND,)).fetchone()[0] < 4, "WRITER_PENDING", "H session上限です")
            self._operation(meta, operation, fingerprint, "writer-open", {}, connection=connection)
            connection.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)",
                (self.key(meta["sessionId"]), fingerprint, COMMAND, row["id"], "PENDING", json.dumps(meta)))
            connection.execute("INSERT INTO reservations VALUES(?,?,?,?,?)", (self.key(meta["sessionId"]),
                               "offline-h:" + settings["binding"]["worldUuid"], row["id"], row["lease"], row["epoch"]))
            connection.execute("UPDATE instances SET writers=writers+1,clean_proof=NULL WHERE id=?", (row["id"],))
        try:
            self._connect(meta, True, deadline)
            child = self._child(meta, deadline)
            self._pg(meta, advancing=True)
            raw = child.exchange(dict(type="open", expectedRunSha256=meta["runSha256"], sessionUuid=meta["sessionId"]), deadline)
            response = decode(raw)
            meta["openResponseSha256"] = digest(raw)
            status = response.get("status")
            meta["openStatus"] = status if type(status) is str and status in {"OPENED", "REJECTED", "UNKNOWN"} else "INVALID_RESPONSE"
            self._save(meta)
            require(response.get("status") == "OPENED", "HOST_OPEN_REJECTED", "正式HのOpenを拒否されました")
            self._pg(meta, advancing=True)
            self._reply(meta, response, None, "OPENED")
            meta["resourceState"] = "OPEN"
            self._save(meta)
            self._pg(meta, advancing=True)
            return self._complete(meta, operation, dict(context=self.context(meta), hostResponseJson=raw.decode(), hostResponseSha256=digest(raw)))
        except BaseException as error:
            meta["failure"] = getattr(error, "code", "UNKNOWN")
            self._save(meta)
            try:
                self._finish(meta, deadline)
            except (OSError, ValueError, RegistryError, TimeoutError):
                pass
            raise

    def _caller(self, payload):
        actual = self.writer.process_adapter.identity(payload["pid"])
        owner = self.writer.process_adapter.identity(os.getpid())
        require(actual is not None and owner is not None and actual["startMillis"] == payload["startMillis"]
                and actual["cwd"] == str(Path(payload["cwd"]).resolve()) and actual["owner"] == owner["owner"],
                "PROCESS_MISMATCH", "同じOS ownerのnative呼出し元が必要です")
        return actual

    @staticmethod
    def _request(text):
        require(type(text) is str and len(text.encode("utf-8")) <= 56 * 1024, "INVALID_INPUT", "Host本文上限です")
        try:
            request = decode(text.encode("utf-8"))
            canonical(request)
        except (ValueError, UnicodeError):
            raise RegistryError("INVALID_INPUT", "Host本文は厳格なUTF-8 JSON objectが必要です") from None
        fields(request, {"version", "requestId", "worldUuid", "action"} | ({"deadlineEpochMillis"} if "deadlineEpochMillis" in request else set()))
        require(type(request["version"]) is int and request["version"] == 1, "INVALID_INPUT", "Host version=1が必要です")
        host_uuid(request["requestId"])
        host_uuid(request["worldUuid"])
        require(request.get("deadlineEpochMillis") is None or type(request["deadlineEpochMillis"]) is int,
                "INVALID_INPUT", "期限形式が不正です")
        require(type(request["action"]) is dict and request["action"].get("type") in READS | {EDIT},
                "INVALID_INPUT", "正式の型付きRead/Editだけを受け付けます")
        canonical(request)
        return request

    @staticmethod
    def _reply(meta, response, request_id, status):
        require(type(response.get("version")) is int and response["version"] == 1
                and response.get("sessionUuid") == meta["sessionId"] and response.get("requestId") == request_id
                and response.get("status") == status and type(response.get("stateRevision")) is int
                and type(response.get("runSha256")) is str and re.fullmatch("[0-9a-f]{64}", response["runSha256"]),
                "INVALID_RESPONSE", "H応答の相関が不正です")
        if status == "READ":
            require(response["stateRevision"] == meta["stateRevision"] and response["runSha256"] == meta["runSha256"],
                    "INVALID_RESPONSE", "Readで保存点が変わりました")
        elif status == "SAVED":
            require(response["stateRevision"] > meta["stateRevision"], "INVALID_RESPONSE", "保存revisionが進んでいません")
        else:
            require(response["stateRevision"] == meta["stateRevision"] and response["runSha256"] == meta["runSha256"],
                    "INVALID_RESPONSE", "Open保存点が変更されました")

    def _original(self, meta, original):
        host_uuid(original)
        with self.registry.transaction(read_only=True) as connection:
            item = connection.execute("SELECT * FROM writer_operations WHERE id=?", (original,)).fetchone()
        require(item is not None and item["session"] == meta["sessionId"] and item["command"] == "host-edit",
                "OPERATION_CONFLICT", "同じsessionの元Editが必要です")
        return json.loads(item["response"])

    def _list_shop(self, settings, path):
        parts = path.split("/")[1:]
        target = Path(settings["shop"]["root"]).joinpath(*parts)
        try:
            plain_path(target)
        except OSError:
            raise RegistryError("PATH_DENIED", "shop一覧のリンク経路は使用できません") from None
        require(str(target.resolve()) == str(target), "PATH_DENIED", "shop一覧の別名経路は使用できません")
        if not target.exists():
            return dict(entries=[])
        require(target.is_dir(), "PATH_DENIED", "shop一覧はdirectoryだけが対象です")
        entries = []
        for child in sorted(target.iterdir()):
            try:
                self.writer._allowed_path(path + "/" + child.name)
                plain_path(child)
            except (ContractError, OSError, RegistryError):
                continue
            directory = child.is_dir()
            if not directory and not (parts and child.is_file() and child.suffix == ".yml" and child.stat().st_nlink == 1):
                continue
            name = child.name if directory else child.stem
            if re.fullmatch(r"[a-z0-9_]+", name) and len(".".join([*parts, name])) <= 256:
                entries.append(dict(name=child.name, isDirectory=directory))
        response = dict(entries=entries)
        encode(response)
        return response

    def _io(self, payload, operation, fingerprint, deadline, dry):
        req = payload["request"]
        row, meta = self._session(payload, observing=req.get("action") == "host-lookup")
        require(type(req.get("action")) is str, "INVALID_INPUT", "actionが必要です")
        if req["action"] in {"read", "list", "server-read"}:
            require(meta["access"] == "edit" and meta["resourceState"] == "OPEN" and not meta["pending"],
                    "WRITER_PENDING", "bootstrap読取はOPEN編集接続だけです")
            self.writer._offline_read(req)
            _, _, settings, _ = self._pg(meta)
            if dry:
                return dict(dryRun=True, wouldExecute="writer-io")
            if req["action"] == "list" and req["path"].split("/")[0] == "shop_data":
                self.registry.runtime._active_generation(row)
                return self._list_shop(settings, req["path"])
            response = self.writer._io(row, req, operation)
            if req["action"] == "list" and req["path"] == "":
                response["entries"] = [e for e in response["entries"] if e["name"] in
                    {"item_data", "ore_data", "recipe_data", "shop_data", "config.yml", "manager-compat.json"}]
            return response
        require(req["action"] in {"host", "host-lookup"}, "PATH_DENIED", "停止中は型付きHost要求だけです")
        fields(req, {"action", "originalOperationId", "requestJson"} if req["action"] == "host-lookup" else
               {"action", "kind", "requestJson", "expectedRunSha256", "expectedStateRevision"})
        request = self._request(req["requestJson"])
        require(request["worldUuid"] == meta["binding"]["worldUuid"], "STALE_WRITER", "worldが一致しません")
        if req["action"] == "host-lookup":
            return self._lookup(meta, req, request, operation, fingerprint, deadline, dry)
        require(meta["access"] == "edit" and meta["resourceState"] == "OPEN" and not meta["pending"],
                "WRITER_PENDING", "新規Host要求を受け付けられません")
        self._pg(meta)
        runtime_process.require_identity(meta["caller"], self.writer.process_adapter.identity(meta["caller"]["pid"]))
        require(req["kind"] in {"read", "edit"} and (req["kind"] == "edit") == (request["action"]["type"] == EDIT)
                and request["requestId"] == operation, "INVALID_INPUT", "外側ID/要求種別が一致しません")
        require(type(req["expectedStateRevision"]) is int and req["expectedStateRevision"] == meta["stateRevision"]
                and req["expectedRunSha256"] == meta["runSha256"], "STALE_WRITER", "期待保存点が古いです")
        if dry:
            return dict(dryRun=True, wouldExecute="writer-io")
        detail = dict(requestBodySha256=digest(req["requestJson"].encode()), kind=req["kind"])
        self._operation(meta, operation, fingerprint, "host-" + req["kind"], detail)
        meta["pending"] = operation
        self._save(meta)
        try:
            self._pg(meta, advancing=True)
            raw = self.processes[meta["sessionId"]].exchange(dict(type=req["kind"], request=request), deadline)
            response = decode(raw)
            self._pg(meta)
            if response.get("status") in {"REJECTED", "UNKNOWN"}:
                meta["resourceState"] = "UNKNOWN"
                self._save(meta)
                self._finish(meta, deadline)
                return self._complete(meta, operation, dict(hostResponseJson=raw.decode(), hostResponseSha256=digest(raw), responseAvailable=True))
            status = "SAVED" if req["kind"] == "edit" else "READ"
            self._reply(meta, response, operation, status)
            meta["runSha256"], meta["stateRevision"] = response["runSha256"], response["stateRevision"]
            meta["pending"] = None
            self._save(meta)
            public = dict(hostResponseJson=raw.decode(), hostResponseSha256=digest(raw), responseAvailable=True)
            try:
                encode(dict(ok=True, operationId=operation, result=public))
            except ValueError:
                require(req["kind"] == "read", "INVALID_RESPONSE", "Editの公開応答を確認できません")
                public = dict(code="RESPONSE_TOO_LARGE", completed=True, responseAvailable=False)
            return self._complete(meta, operation, public)
        except BaseException:
            meta["resourceState"] = "UNKNOWN"
            self._save(meta)
            raise

    def _lookup(self, meta, req, request, operation, fingerprint, deadline, dry):
        fields(req, {"action", "originalOperationId", "requestJson"})
        require(meta["resourceState"] != "CLOSING" and
                (meta["resourceState"] != "CLOSED" or meta["access"] == "lookup"),
                "WRITER_PENDING", "終了後の照合は明示lookup attachが必要です")
        original = self._original(meta, req["originalOperationId"])
        require(request["requestId"] == req["originalOperationId"] and request["action"]["type"] == EDIT
                and digest(req["requestJson"].encode()) == original["requestBodySha256"],
                "OPERATION_CONFLICT", "元要求本文/hashが一致しません")
        if dry:
            return dict(dryRun=True, wouldExecute="host-lookup")
        self._operation(meta, operation, fingerprint, "host-lookup", dict(originalOperationId=req["originalOperationId"]))
        self._finish(meta, deadline)
        pg = self.registry.runtime.postgresql[meta["instanceId"]]
        row = self._bound(dict(instanceId=meta["instanceId"], leaseId=meta["leaseId"],
                               epoch=meta["epoch"], expectedGeneration=meta["generation"]), observing=True)
        _, allocation = pg.settings(row, self.registry.runtime._paths(row["id"]) / "generations" / row["generation"])
        with self.registry.transaction(read_only=True) as connection:
            held_reservations = [dict(r) for r in connection.execute(
                "SELECT * FROM reservations WHERE instance=? ORDER BY operation,reference", (row["id"],))]
        from .postgresql_release import verify_database_reservations
        verify_database_reservations(self.registry, pg, row, held_reservations, allocation["operationId"], conflict_code="WRITER_PENDING")
        # 閉じた元sessionの同一予約だけを再取得し、書込Hは生成しない。
        with self.registry.transaction() as connection:
            row = self.registry._instance(connection, meta["instanceId"])
            require(not any(row[k] for k in ("writers", "children", "pending"))
                    and row["state"] in {"READY", "LEASED_STOPPED", "RECOVERY_REQUIRED"}, "WRITER_PENDING", "lookup開始前に枠が変わりました")
            self.registry._token(row, dict(instanceId=meta["instanceId"], leaseId=meta["leaseId"], epoch=meta["epoch"], expectedGeneration=meta["generation"]),
                                 allow_recovery=True)
            current_reservations = [dict(r) for r in connection.execute(
                "SELECT * FROM reservations WHERE instance=? ORDER BY operation,reference", (row["id"],))]
            require(current_reservations == held_reservations,
                    "WRITER_PENDING", "lookup開始前に競合する予約があります")
            require(connection.execute("SELECT count(*) FROM runtime_operations WHERE command=? AND status!='COMPLETED'",
                                       (COMMAND,)).fetchone()[0] < 4, "WRITER_PENDING", "H session上限です")
            connection.execute("INSERT INTO reservations VALUES(?,?,?,?,?)", (self.key(meta["sessionId"]),
                               "offline-h:" + meta["binding"]["worldUuid"], row["id"], row["lease"], row["epoch"]))
            connection.execute("UPDATE instances SET writers=writers+1 WHERE id=?", (row["id"],))
            connection.execute("UPDATE runtime_operations SET status='PENDING' WHERE id=?", (self.key(meta["sessionId"]),))
            meta["priorRunId"] = row["run_id"]
        meta["access"] = "lookup"
        self._save(meta)
        try:
            _, _, settings, _ = self._pg(meta)
            current = Path(settings["binding"]["worldRoot"]) / "sushieric/run-state-v2/current.json"
            before = digest(regular_bytes(current))
            pg.backend.verify_placement(pg.capacity_approval["placements"], deadline=deadline)
            self._connect(meta, True, deadline)
            child = self._child(meta, deadline, lookup=True)
            self._pg(meta, advancing=True)
            request = dict(request, deadlineEpochMillis=None)
            child.send(canonical(request), deadline, framed=False)
            child._close_fd("output")
            raw = child.receive(deadline, framed=False)
            code = child.finish(deadline)
            response = decode(raw)
            self._pg(meta)
            expected = {"COMPLETE": 0, "NOT_FOUND": 2, "REJECTED": 2, "INCOMPLETE": 3, "UNAVAILABLE": 3, "CONFLICT": 4}
            require(response.get("outcome") in expected and code == expected[response["outcome"]]
                    and response.get("requestId") == req["originalOperationId"], "INVALID_RESPONSE", "lookup相関/終了値が不正です")
            require(digest(regular_bytes(current)) == before, "INVALID_RESPONSE", "lookup中にrun記録が変更されました")
            if response["outcome"] == "COMPLETE":
                require(response.get("runSha256") == before and all(type(response.get(k)) is str
                        and re.fullmatch("[0-9a-f]{64}", response[k]) for k in ("requestSha256", "journalSha256"))
                        and type(response.get("database")) is dict and response["database"].get("fenced") is True,
                        "INVALID_RESPONSE", "COMPLETEの証拠が不足しています")
                meta["pending"] = None
                self._save(meta)
            self._finish(meta, deadline)
            public = dict(lookupResponseJson=raw.decode(), lookupResponseSha256=digest(raw), responseAvailable=True)
            encode(dict(ok=True, operationId=operation, result=public))
            return self._complete(meta, operation, public)
        except BaseException:
            try:
                self._finish(meta, deadline)
            except (OSError, ValueError, RegistryError, TimeoutError):
                pass
            raise

    def execute(self, command, payload, operation, dry):
        require(payload.get("writerMode") == "offline-pg" and type(payload.get("storageContractVersion")) is int
                and payload["storageContractVersion"] == 2, "INVALID_INPUT", "offline-pg / PG契約2が必要です")
        if command == "writer-io":
            require(type(payload.get("request")) is dict, "INVALID_INPUT", "request objectが必要です")
        if command == "writer-open":
            require(payload.get("intent") in {"edit", "lookup"} and type(payload.get("pid")) is int
                    and payload["pid"] > 0 and type(payload.get("startMillis")) is int
                    and type(payload.get("cwd")) is str and Path(payload["cwd"]).is_absolute(),
                    "INVALID_INPUT", "開始意図とnative identityが必要です")
        extra = {"intent", "pid", "startMillis", "cwd"} if command == "writer-open" else {"request"} if command == "writer-io" else {"drained", "disconnected"} if command == "writer-close" else set()
        optional = {k for k in ("timeoutSeconds", "originalOperationId") if k in payload}
        require("originalOperationId" not in optional or command == "writer-check"
                or command == "writer-open" and payload["intent"] == "lookup", "INVALID_INPUT", "元操作指定の対象外です")
        fields(payload, COMMON | extra | optional)
        host_uuid(payload["sessionId"])
        timeout = operation_timeout(command, payload)
        seconds = payload.get("timeoutSeconds", timeout)
        require(type(seconds) is int and 0 < seconds <= timeout, "INVALID_INPUT", "H期限が範囲外です")
        deadline = time.monotonic() + seconds
        encode(dict(version=1, command=command, operationId=operation, payload=payload, dryRun=dry))
        fingerprint = digest(canonical(dict(command=command, payload=payload)))
        observing = (command == "writer-check" or command == "writer-open" and payload["intent"] == "lookup"
                     or command == "writer-io" and payload["request"].get("action") == "host-lookup")
        require(type(payload["instanceId"]) is str and payload["instanceId"] in self.locks,
                "INVALID_INPUT", "既知のinstanceIdが必要です")
        lock = self.locks[payload["instanceId"]]
        require(lock.acquire(blocking=False), "WRITER_PENDING", "同枠のH要求が進行中です")
        try:
            with self.registry.transaction(read_only=True) as connection:
                cached = connection.execute("SELECT * FROM writer_operations WHERE id=?", (operation,)).fetchone()
                for table in ("operations", "runtime_operations", "reference_operations", "snapshot_operations"):
                    require(not connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (operation,)).fetchone(),
                            "OPERATION_CONFLICT", "操作IDが他の入口で使用されています")
                if command == "writer-open" and payload["intent"] == "edit" and not cached:
                    require(not connection.execute("SELECT 1 FROM runtime_operations WHERE id=?", (self.key(payload["sessionId"]),)).fetchone(),
                            "STALE_WRITER", "H sessionIdは再利用しません")
            if cached:
                self._session(payload, closing=command == "writer-close", observing=observing)
                require(cached["session"] == payload["sessionId"] and cached["fingerprint"] == fingerprint,
                        "OPERATION_CONFLICT", "同IDへ別の要求を指定できません")
                with self.writer.database_lock:
                    retained = self.responses.get(payload["sessionId"])
                return dict(retained[1], replayed=True) if cached["status"] == "COMPLETED" and retained and retained[0] == operation else dict(responseAvailable=False)
            if command == "writer-open":
                require(payload["intent"] != "lookup" or "originalOperationId" in payload,
                        "INVALID_INPUT", "lookup attachには元Edit IDが必要です")
                return self._open(payload, operation, fingerprint, deadline, dry)
            _, meta = self._session(payload, closing=command == "writer-close", observing=observing)
            if command == "writer-io":
                return self._io(payload, operation, fingerprint, deadline, dry)
            if command == "writer-close":
                require(payload["drained"] is True and payload["disconnected"] is True,
                        "INVALID_INPUT", "受理済み処理のdrainと切断確認が必要です")
                if not dry:
                    self._operation(meta, operation, fingerprint, command, {})
                    self._finish(meta, deadline)
                return self._complete(meta, operation, dict(closed=True, resourceState="CLOSED", gateState="CLOSED")) if not dry else dict(dryRun=True)
            require(command == "writer-check", "INVALID_INPUT", "未知のwriter操作です")
            with self.writer.database_lock:
                retained = self.responses.get(meta["sessionId"])
            original = payload.get("originalOperationId")
            status = None
            if "originalOperationId" in payload:
                identifier(original, "originalOperationId")
                with self.registry.transaction(read_only=True) as connection:
                    item = connection.execute("SELECT session,status FROM writer_operations WHERE id=?", (original,)).fetchone()
                require(item is not None and item["session"] == meta["sessionId"], "OPERATION_CONFLICT", "元sessionの操作ではありません")
                status = item["status"]
            return dict(context=self.context(meta), gateState=meta["gateState"], pending=meta["pending"],
                        operationStatus=status, responseAvailable=bool(retained and (original is None or retained[0] == original)))
        except (OSError, EOFError) as error:
            raise RegistryError("UNKNOWN", "Hの接続/終端結果を確認できません。元要求を保全します") from error
        finally:
            lock.release()

    def refresh(self):
        with self.registry.transaction(read_only=True) as connection:
            rows = connection.execute("SELECT response FROM runtime_operations WHERE command=? AND status!='COMPLETED'", (COMMAND,)).fetchall()
        for recorded in rows:
            meta = json.loads(recorded[0])
            session = meta["sessionId"]
            if time.monotonic() < self.cleanup_after.get(session, 0):
                continue
            if meta["instanceId"] not in self.registry.runtime.postgresql:
                self.cleanup_after[session] = time.monotonic() + 5
                continue
            try:
                child = self.processes.get(session)
                with self.registry.transaction(read_only=True) as connection:
                    expires = self.registry._instance(connection, meta["instanceId"])["expires"]
                alive = child is not None and not child.closed and child.process.pid is not None and child.process.poll() is None
                if alive and meta["resourceState"] == "OPEN" and expires > self.registry.clock():
                    caller = self.writer.process_adapter.identity(meta["caller"]["pid"])
                    if caller == meta["caller"]:
                        continue
            except (OSError, ValueError, RegistryError, TimeoutError):
                self.cleanup_after[session] = time.monotonic() + 5
                continue
            lock = self.locks[meta["instanceId"]]
            if not lock.acquire(blocking=False):
                continue
            try:
                with self.registry.transaction(read_only=True) as connection:
                    current = self._get(connection, session)
                    row = self.registry._instance(connection, meta["instanceId"])
                    if current["revision"] != meta["revision"] or row["expires"] != expires:
                        continue
                self._finish(current, time.monotonic() + 5)
                self.cleanup_after.pop(session, None)
            except (OSError, ValueError, RegistryError, TimeoutError):
                self.cleanup_after[session] = time.monotonic() + 5
            finally:
                lock.release()
            return

    def recover(self, instance=None, *, strict=True):
        with self.registry.transaction(read_only=True) as connection:
            rows = connection.execute("SELECT response FROM runtime_operations WHERE command=? AND status!='COMPLETED'", (COMMAND,)).fetchall()
        for row in rows:
            meta = json.loads(row[0])
            if instance is not None and meta["instanceId"] != instance:
                continue
            try:
                require(meta["instanceId"] in self.registry.runtime.postgresql, "PROFILE_REQUIRED", "未閉門Hの承認PG設定が必要です")
                self._finish(meta, time.monotonic() + 5)
            except (OSError, ValueError, RegistryError, TimeoutError):
                self.cleanup_after[meta["sessionId"]] = time.monotonic() + 5
                if strict:
                    raise
